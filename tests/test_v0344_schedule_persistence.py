"""v0.34.4 Phase 1：持久化调度退避状态（真实 SQLite 事务）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import insert, select  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import RechargeOrder, ReconciliationScheduleState, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402
from bidcraft.services.reliability import (  # noqa: E402
    BackoffPolicy,
    classify_schedule_failure,
    compute_backoff,
    configure_backoff_policy,
    record_schedule_failure,
    reset_backoff_policy,
)

SEQ = count(1)


class _RateLimited(Exception):
    status_code = 429


def _seed(count_orders: int = 1) -> list[str]:
    ids: list[str] = []
    with session_scope() as db:
        user = User(id=f"v0344s-u-{next(SEQ)}", username=f"schedule-{next(SEQ)}",
                    password_hash="x", role="viewer", credits=0)
        db.add(user)
        db.flush()
        rows = []
        for _ in range(count_orders):
            seq = next(SEQ)
            order_id = f"v0344s-{seq:06d}"
            ids.append(order_id)
            rows.append({
                "id": order_id, "user_id": user.id,
                "out_trade_no": f"v0344s-out-{seq:06d}", "amount_cents": 100,
                "credits": 10, "status": "pending", "provider": "wechat",
                "created_at": utc_now(),
            })
        db.execute(insert(RechargeOrder), rows)
    return ids


def _failing(_no):
    raise TimeoutError("temporary outage")


def _state(order_id: str) -> ReconciliationScheduleState | None:
    with session_scope() as db:
        return db.scalar(
            select(ReconciliationScheduleState).where(
                ReconciliationScheduleState.order_id == order_id
            )
        )


def test_schedule_failure_state_persisted():
    (order_id,) = _seed()
    pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)
    state = _state(order_id)
    assert state is not None
    assert state.failure_count == 1
    assert state.last_failure_class == "UPSTREAM_TIMEOUT"
    assert state.next_retry_at is not None
    assert len(state.last_failure_reason or "") <= 256


def test_schedule_backoff_survives_worker_restart():
    (order_id,) = _seed()
    pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)
    # 新的 session / 模拟 Worker 重启后读取数据库
    first = _state(order_id)
    assert first is not None and first.failure_count == 1
    report = pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)
    assert report["scanned"] == 0
    second = _state(order_id)
    assert second is not None and second.failure_count == 1  # 退避期内不重复计数


def test_schedule_failure_count_increment_atomic():
    import threading

    failures = [SQLAlchemyErrorForTest("db down") for _ in range(20)]

    def worker(chunk):
        for exc in chunk:
            with session_scope() as db:
                ok = record_schedule_failure(
                    db, scope="wechat:0", order_id="atomic-order", exc=exc,
                    policy=BackoffPolicy(base_seconds=1, max_seconds=2, max_failures=100),
                )
                assert ok

    threads = [threading.Thread(target=worker, args=(failures[i::4],)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert _state("atomic-order").failure_count == 20


class SQLAlchemyErrorForTest(Exception):
    pass


def test_schedule_success_resets_backoff():
    (order_id,) = _seed()
    clock = {"now": datetime(2026, 1, 1)}
    configure_backoff_policy(base_seconds=30, max_seconds=300, jitter_ratio=0.0,
                             now_fn=lambda: clock["now"], random_fn=lambda: 0.0)
    try:
        pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)
        assert _state(order_id).failure_count == 1
        # 退避期结束后订单才重新进入扫描，成功后清除全部调度失败状态。
        clock["now"] += timedelta(seconds=31)
        pr.reconcile_all(dry_run=True, query_fn=lambda no: {"trade_state": "NOTPAY"}, limit=10)
        state = _state(order_id)
        assert state.failure_count == 0
        assert state.next_retry_at is None
        assert state.last_failure_class is None
        assert state.last_success_at is not None
    finally:
        reset_backoff_policy()


def test_schedule_next_retry_prevents_early_retry():
    (order_id,) = _seed()
    clock = {"now": datetime(2026, 1, 1, 0, 0, 0)}
    configure_backoff_policy(
        base_seconds=30, max_seconds=300, jitter_ratio=0.0,
        now_fn=lambda: clock["now"], random_fn=lambda: 0.0,
    )
    try:
        pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)
        clock["now"] += timedelta(seconds=10)
        assert pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)["scanned"] == 0
        clock["now"] += timedelta(seconds=25)
        assert pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)["scanned"] == 1
    finally:
        reset_backoff_policy()
    assert _state(order_id) is not None


def test_schedule_backoff_max_cap():
    policy = BackoffPolicy(base_seconds=30, max_seconds=120, jitter_ratio=0.5,
                           random_fn=lambda: 1.0)
    delay, _ = compute_backoff(policy, 10_000, "DATABASE_TRANSIENT")
    assert delay <= 120 * 1.5
    assert delay >= 120


def test_schedule_jitter_bounds():
    policy = BackoffPolicy(base_seconds=30, max_seconds=300, jitter_ratio=0.2,
                           random_fn=lambda: 0.0)
    low, _ = compute_backoff(policy, 1, "TRANSIENT_NETWORK")
    policy = BackoffPolicy(base_seconds=30, max_seconds=300, jitter_ratio=0.2,
                           random_fn=lambda: 1.0)
    high, _ = compute_backoff(policy, 1, "TRANSIENT_NETWORK")
    assert low == 30.0 and high == 36.0


def test_schedule_transient_error_classification():
    assert classify_schedule_failure(TimeoutError("slow")) == "UPSTREAM_TIMEOUT"
    assert classify_schedule_failure(_RateLimited()) == "UPSTREAM_RATE_LIMIT"
    assert classify_schedule_failure(Exception("network"), reason_code="DATABASE_ERROR") \
        == "DATABASE_TRANSIENT"


def test_schedule_permanent_error_classification():
    class _Result:
        error_class = "ValueError"
        reason_code = "VALIDATION_ERROR"
        retryable = False

    assert classify_schedule_failure(ValueError("bad"), _Result()) == "INVALID_ORDER_STATE"


def test_schedule_unknown_error_conservative_backoff():
    policy = BackoffPolicy(base_seconds=10, max_seconds=1000, jitter_ratio=0.0)
    unknown, _ = compute_backoff(policy, 1, "UNKNOWN")
    transient, _ = compute_backoff(policy, 1, "TRANSIENT_NETWORK")
    assert unknown >= transient * 2


def test_schedule_db_write_failure_not_reported_as_success(monkeypatch):
    (_order_id,) = _seed()

    def boom(*args, **kwargs):
        from sqlalchemy.exc import SQLAlchemyError
        raise SQLAlchemyError("write failed")

    monkeypatch.setattr(pr, "record_schedule_failure", boom)
    report = pr.reconcile_all(dry_run=True, query_fn=_failing, limit=10)
    assert report["retryable"] >= 1
    assert report["results"][0]["detail"].get("schedule_write_failed") is True


def test_schedule_state_multiple_workers_consistent():
    order_ids = _seed(2)
    for order_id in order_ids:
        with session_scope() as db:
            record_schedule_failure(db, scope="wechat:0", order_id=order_id,
                                    exc=TimeoutError("down"))
    with session_scope() as db:
        states = db.scalars(
            select(ReconciliationScheduleState).where(
                ReconciliationScheduleState.order_id.in_(order_ids)
            )
        ).all()
    assert len(states) == 2
    assert all(state.failure_count == 1 for state in states)
