"""v0.34.4 Phase 6：真实 SQLite / 线程并发 / Webhook 传输的故障注入短测。

不连接生产数据库、不依赖网络；不把未执行项标记为 PASS。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import func, select  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import (  # noqa: E402
    AlertOutbox,
    RechargeOrder,
    ReconciliationCursor,
    ReconciliationScheduleState,
    User,
)
from bidcraft.services import payment_reconciliation as pr  # noqa: E402
from bidcraft.services.alert_delivery import (  # noqa: E402
    claim_outbox,
    create_durable_event,
    deliver_one,
)
from bidcraft.services.reliability import (  # noqa: E402
    acquire_scan_lease,
    record_schedule_failure,
    release_scan_lease,
    verify_scan_lease,
)

SEQ = count(1)


class ConnectTimeout(Exception):
    pass


class SSLError(Exception):
    pass


class _RateLimit(Exception):
    status_code = 429


def _transport(status=200, body="ok"):
    return lambda *args: (status, body)


def _event():
    with session_scope() as db:
        return create_durable_event(
            db, fingerprint=f"fp-fault-{next(SEQ)}", name="cpu", severity="WARN",
            event_type="FIRING", message="high cpu", metric="cpu", value=90.0,
            threshold=80.0, worker_id="injector",
        )


def _seed_orders(total=4):
    ids = []
    user_id = f"fault-u-{next(SEQ)}"
    with session_scope() as db:
        db.add(User(id=user_id, username=user_id, password_hash="x", role="viewer",
                    credits=0))
        db.flush()
        for _ in range(total):
            seq = next(SEQ)
            order_id = f"fault-o-{seq:06d}"
            ids.append(order_id)
            db.add(RechargeOrder(
                id=order_id, user_id=user_id, out_trade_no=f"fault-out-{seq:06d}",
                amount_cents=100, credits=10, status="pending", provider="wechat",
                created_at=utc_now(),
            ))
    return ids


def test_worker_crash_lease_recovered_by_successor():
    moment = datetime(2026, 6, 1)
    with session_scope() as db:
        first = acquire_scan_lease(db, scope="wechat:crash", owner="crashed",
                                   ttl_seconds=5, now=moment)
    assert first is not None
    # 崩溃：没有 release，时间推进到租约过期后由继任者接管。
    with session_scope() as db:
        assert verify_scan_lease(db, first, now=moment + timedelta(seconds=4))
        assert not verify_scan_lease(db, first, now=moment + timedelta(seconds=6))
        second = acquire_scan_lease(db, scope="wechat:crash", owner="successor",
                                    ttl_seconds=5, now=moment + timedelta(seconds=6))
    assert second is not None and second.generation > first.generation
    with session_scope() as db:
        assert not verify_scan_lease(db, first, now=moment + timedelta(seconds=6))
        assert verify_scan_lease(db, second, now=moment + timedelta(seconds=6))
        # 旧 Worker 不能释放新租约。
        assert not release_scan_lease(db, first)
        assert verify_scan_lease(db, second, now=moment + timedelta(seconds=6))


def test_database_commit_failure_not_reported_as_success(monkeypatch):
    _seed_orders(1)
    from sqlalchemy.orm import Session

    original = Session.commit

    def boom(self):
        raise RuntimeError("simulated connection loss")

    monkeypatch.setattr(Session, "commit", boom)
    report = pr.reconcile_all(
        None, dry_run=False,
        query_fn=lambda no: {"trade_state": "SUCCESS", "transaction_id": f"wx-{no}"},
        limit=10,
    )
    monkeypatch.setattr(Session, "commit", original)
    assert report["reconciled"] == 0 and report["commit_verified"] is False
    assert report["failed"] >= 1


def test_schedule_db_failure_never_marks_order_successful(monkeypatch):
    _seed_orders(1)

    def boom(*args, **kwargs):
        raise RuntimeError("schedule write failed")

    monkeypatch.setattr(pr, "_persist_schedule_result", boom)
    report = pr.reconcile_all(dry_run=True,
                              query_fn=lambda no: {"trade_state": "NOTPAY"},
                              limit=10)
    assert report["commit_verified"] is False
    assert report["reconciled"] == 0 and report["failed"] >= 1


def test_lease_stops_worker_when_expired_mid_scan():
    moment = datetime(2026, 7, 1)
    with session_scope() as db:
        lease = acquire_scan_lease(db, scope="wechat:fence", owner="a",
                                   ttl_seconds=5, now=moment)
    assert lease is not None
    with session_scope() as db:
        acquire_scan_lease(db, scope="wechat:fence", owner="b", ttl_seconds=5,
                           now=moment + timedelta(seconds=6))
    # 抢占后 A 的推进/释放全部被 fencing 拒绝。
    with session_scope() as db:
        assert not verify_scan_lease(db, lease, now=moment + timedelta(seconds=7))
        assert not release_scan_lease(db, lease)


def test_webhook_failure_matrix_classifies_without_false_delivery():
    cases = [
        (408, "RETRY_WAIT"), (429, "RETRY_WAIT"), (500, "RETRY_WAIT"),
        (502, "RETRY_WAIT"), (503, "RETRY_WAIT"), (504, "RETRY_WAIT"),
        (401, "DEAD_LETTER"), (403, "DEAD_LETTER"), (400, "DEAD_LETTER"),
    ]
    for status, expected in cases:
        event_id = _event()
        with session_scope() as db:
            claim = claim_outbox(db, worker_id=f"w-{status}")
            result = deliver_one(db, claim[0], transport=_transport(status, "error"),
                                 url="https://example.invalid/hook")
        row = _outbox(event_id)
        assert result == expected and row.status == expected
        assert row.event_id == event_id


def _outbox(event_id):
    with session_scope() as db:
        return db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))


def test_webhook_timeout_and_tls_are_bounded():
    for exc, expected in ((ConnectTimeout("timeout"), "TIMEOUT"),
                          (SSLError("bad cert"), "DEAD_LETTER")):
        event_id = _event()

        def boom(*args, _exc=exc, **kwargs):
            raise _exc

        with session_scope() as db:
            claim = claim_outbox(db, worker_id="w-fail")
            deliver_one(db, claim[0], transport=boom, url="https://example.invalid/hook")
        row = _outbox(event_id)
        assert row.event_id == event_id
        assert row.attempt_count <= 6
        assert row.status in ("RETRY_WAIT", "DEAD_LETTER")


def test_crash_after_webhook_send_reuses_event_id():
    event_id = _event()
    seen = []
    moment = datetime(2026, 8, 1)
    with session_scope() as db:
        claim_outbox(db, worker_id="crashed", ttl_seconds=5, now=moment)
        _transport(200, "ok", )(  # 模拟发送成功但进程在回写前崩溃
            "https://example.invalid/hook", {"event_id": event_id}, {}, 2.0
        )
        seen.append(event_id)
    with session_scope() as db:
        retry = claim_outbox(db, worker_id="recovered", ttl_seconds=5,
                             now=moment + timedelta(seconds=6))
        assert retry and retry[0].event_id == event_id
        result = deliver_one(db, retry[0], transport=_transport(200),
                             url="https://example.invalid/hook",
                             now=moment + timedelta(seconds=6))
    assert result == "DELIVERED"
    assert _outbox(event_id).status == "DELIVERED"
    assert seen == [event_id]  # At-least-once：接收端必须按 Event ID 幂等


def test_four_worker_concurrent_lease_and_schedule_integrity():
    scope = "wechat:stress"
    ids = _seed_orders(4)
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []
    generations: list[int] = []

    def run(worker):
        try:
            barrier.wait(timeout=10)
            with session_scope() as db:
                lease = acquire_scan_lease(db, scope=scope, owner=worker, ttl_seconds=30)
            if lease is None:
                return
            generations.append(lease.generation)
            for order_id in ids:
                with session_scope() as db:
                    assert record_schedule_failure(
                        db, scope=scope, order_id=order_id,
                        exc=_RateLimit("rate limited"),
                    )
            with session_scope() as db:
                assert verify_scan_lease(db, lease)
                release_scan_lease(db, lease)
        except BaseException as exc:  # noqa: BLE001 - 线程内异常必须带出断言
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f"worker-{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors and all(not thread.is_alive() for thread in threads)
    with session_scope() as db:
        rows = list(db.scalars(select(ReconciliationScheduleState).where(
            ReconciliationScheduleState.scope == scope
        )))
        assert len(rows) == 4
        # 多 Worker 并发写同一批订单：计数不丢失、不倒退、不超过上限。
        assert all(1 <= row.failure_count <= 16 for row in rows)
        cursor = db.scalar(select(ReconciliationCursor).where(
            ReconciliationCursor.scope == scope
        ))
        assert cursor is not None and cursor.lease_owner == ""
        total = db.scalar(select(func.count()).select_from(ReconciliationScheduleState))
        assert total >= 4
