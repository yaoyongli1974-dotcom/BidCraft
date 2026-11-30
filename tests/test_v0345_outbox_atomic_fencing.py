"""v0.34.5：Alert Outbox 回写原子性 / fencing（真实 SQLite，真实线程）。

只 mock HTTP 发送层，不 mock 数据库；用真实租约接管构造旧 Worker 回写，
验证函数返回值、数据库状态和监控指标三者一致。
"""

from __future__ import annotations

import threading
import time
from itertools import count

import pytest

pytest.importorskip("fastapi")
pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import select, update  # noqa: E402

from bidcraft import observability as obs  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AlertOutbox  # noqa: E402
from bidcraft.services.alert_delivery import (  # noqa: E402
    claim_outbox,
    create_durable_event,
    deliver_one,
    mark_delivered,
    mark_failed,
    release_claim,
    verify_claim,
)

SEQ = count(1)


def _metric(name: str) -> int:
    """observability 的无标签指标键带尾部分隔符。"""

    return obs._COUNTERS.get(f"{name}|", 0)


STALE_METRIC = "bidcraft_alert_outbox_stale_writeback_prevented_total"
DELIVERED_METRIC = "bidcraft_alert_outbox_delivered_total"
RETRY_METRIC = "bidcraft_alert_outbox_retry_total"


@pytest.fixture(autouse=True)
def _clean_metrics():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _event() -> str:
    with session_scope() as db:
        return create_durable_event(
            db, fingerprint=f"fp-{next(SEQ):06d}", name="cpu", severity="WARN",
            event_type="FIRING", message="high cpu", metric="cpu_percent",
            value=91.0, threshold=80.0, worker_id="test-worker",
        )


def _row(event_id: str) -> AlertOutbox:
    with session_scope() as db:
        return db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))


def _takeover(event_id: str, *, ttl_a: float = 0.01):
    """A 用极短 TTL 抢占，过期后 B 接管；返回 (A claim, B claim)。"""

    with session_scope() as db:
        a = claim_outbox(db, worker_id="A", limit=1, ttl_seconds=ttl_a)[0]
    time.sleep(0.05)
    with session_scope() as db:
        b = claim_outbox(db, worker_id="B", limit=1, ttl_seconds=60)[0]
    assert a.token != b.token
    return a, b


# 场景 A：旧 Worker 成功回写
def test_stale_worker_mark_delivered_returns_false_and_does_not_change_state():
    event_id = _event()
    a, b = _takeover(event_id)
    obs.reset_for_tests()
    with session_scope() as db:
        assert mark_delivered(db, a, http_status=200) is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "B"
    assert row.claim_token == b.token and row.delivered_at is None
    assert _metric(DELIVERED_METRIC) == 0
    assert _metric(STALE_METRIC) >= 1


# 场景 B：旧 Worker 失败回写
def test_stale_worker_mark_failed_cannot_override_new_worker():
    event_id = _event()
    a, b = _takeover(event_id)
    obs.reset_for_tests()
    with session_scope() as db:
        assert mark_failed(db, a, error_class="NETWORK", summary="stale") is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "B"
    assert row.claim_token == b.token
    assert _metric(RETRY_METRIC) == 0
    assert _metric(STALE_METRIC) >= 1


# 场景 C：旧 Worker 释放租约
def test_stale_worker_release_claim_keeps_new_worker_lease():
    event_id = _event()
    a, b = _takeover(event_id)
    with session_scope() as db:
        assert release_claim(db, a) is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "B"
    assert row.claim_token == b.token and row.claim_expires_at is not None
    with session_scope() as db:
        assert verify_claim(db, b) is not None


def test_expired_lease_cannot_be_released_by_owner():
    """租约已过期但没有接管者时，原 Worker 也不能再回写/释放。"""

    event_id = _event()
    with session_scope() as db:
        a = claim_outbox(db, worker_id="A", limit=1, ttl_seconds=0.01)[0]
    time.sleep(0.05)
    with session_scope() as db:
        assert verify_claim(db, a) is None
        assert mark_delivered(db, a, http_status=200) is False
        assert release_claim(db, a) is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "A"
    assert _metric(DELIVERED_METRIC) == 0


def test_deliver_one_does_not_report_false_delivery_after_takeover():
    event_id = _event()
    a, _ = _takeover(event_id)
    seen: list[str] = []

    def transport(url, payload, headers, timeout):
        seen.append(event_id)
        return 200, "ok"

    # 发送前的 verify 已失败，不应调用 HTTP，更不能报告 DELIVERED。
    with session_scope() as db:
        assert deliver_one(db, a, transport=transport,
                           url="https://example.invalid/hook") == "STALE_CLAIM"
    assert seen == []
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.delivered_at is None
    assert _metric(DELIVERED_METRIC) == 0


# 场景 D：真实并发竞争 + 旧 Token 不能完成状态转换
def test_real_concurrency_single_valid_claim_and_single_writeback():
    event_id = _event()
    workers = 8
    barrier = threading.Barrier(workers)
    claims: list = []
    guard = threading.Lock()

    def grab(worker_id: str):
        barrier.wait(timeout=10)
        with session_scope() as db:
            got = claim_outbox(db, worker_id=worker_id, limit=1, ttl_seconds=60)
        with guard:
            claims.extend(got)

    threads = [threading.Thread(target=grab, args=(f"w{i}",)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()
    assert len(claims) == 1
    winner = claims[0]
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claim_token == winner.token

    obs.reset_for_tests()
    barrier = threading.Barrier(workers)
    results: list[bool] = []

    def write_back(claim):
        barrier.wait(timeout=10)
        with session_scope() as db:
            ok = mark_delivered(db, claim, http_status=200)
        with guard:
            results.append(ok)

    # 其他 Worker 用伪造 token 同时回写，不允许改变状态。
    forged = [
        type(winner)(winner.id, winner.event_id, f"fake{i}", f"f{i:064x}",
                     winner.expires_at, winner.attempt_count)
        for i in range(workers - 1)
    ]
    threads = [threading.Thread(target=write_back, args=(claim,))
               for claim in [winner, *forged]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()
    assert sorted(results) == [False] * (workers - 1) + [True]
    row = _row(event_id)
    assert row.status == "DELIVERED" and row.claimed_by == "" and row.claim_token == ""
    assert _metric(DELIVERED_METRIC) == 1
    assert _metric(STALE_METRIC) == workers - 1


def test_forged_token_cannot_force_delivered_after_success():
    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="A", limit=1)[0]
        assert mark_delivered(db, claim, http_status=200) is True
    row = _row(event_id)
    with session_scope() as db:
        result = db.execute(
            update(AlertOutbox.__table__)
            .where(AlertOutbox.__table__.c.id == row.id)
            .where(AlertOutbox.__table__.c.claim_token == claim.token)
            .values(status="CLAIMED", claimed_by="fake")
        )
        assert int(result.rowcount or 0) == 0
    assert _row(event_id).status == "DELIVERED"
