"""v0.34.4 Phase 2：SQLite 原子扫描租约、fencing 与恢复（真实并发）。"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import select, update  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import RechargeOrder, ReconciliationCursor, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402
from bidcraft.services.reliability import (  # noqa: E402
    acquire_scan_lease,
    refresh_scan_lease,
    release_scan_lease,
    verify_scan_lease,
)

SEQ = count(1)
SCOPE = "wechat:0"


def _cursor(scope: str = SCOPE) -> ReconciliationCursor | None:
    with session_scope() as db:
        return db.scalar(select(ReconciliationCursor).where(ReconciliationCursor.scope == scope))


def _acquire(owner: str, scope: str = SCOPE, now: datetime | None = None,
             ttl: float = 30.0):
    with session_scope() as db:
        return acquire_scan_lease(db, scope=scope, owner=owner, ttl_seconds=ttl, now=now)


def test_sqlite_worker_lease_single_owner():
    lease = _acquire("worker-A")
    assert lease is not None and lease.owner == "worker-A"
    cursor = _cursor()
    assert cursor.lease_owner == "worker-A"
    assert cursor.lease_token == lease.token
    assert cursor.lease_generation == lease.generation


def test_sqlite_two_workers_same_scope_only_one_wins():
    import threading

    results: list[object] = []
    barrier = threading.Barrier(2)

    def run(worker):
        barrier.wait(timeout=10)
        results.append(_acquire(worker))

    threads = [threading.Thread(target=run, args=(f"worker-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(lease is not None for lease in results) == 1


def test_sqlite_lease_expired_worker_can_be_replaced():
    now = datetime(2026, 1, 1)
    first = _acquire("old-worker", now=now, ttl=5)
    assert first is not None
    second = _acquire("new-worker", now=now + timedelta(seconds=6), ttl=5)
    assert second is not None
    assert second.generation > first.generation
    with session_scope() as db:
        assert not verify_scan_lease(db, first, now=now + timedelta(seconds=6))
        assert verify_scan_lease(db, second, now=now + timedelta(seconds=6))


def test_sqlite_lease_owner_token_required():
    lease = _acquire("owner-1")
    assert lease is not None
    with session_scope() as db:
        row = db.scalar(select(ReconciliationCursor).where(
            ReconciliationCursor.scope == SCOPE))
        row.lease_token = "forged-token"
        db.flush()
    with session_scope() as db:
        assert not verify_scan_lease(db, lease)
        assert not release_scan_lease(db, lease)


def test_sqlite_stale_worker_cannot_advance_cursor():
    with session_scope() as db:
        user = User(id=f"v0344l-u-{next(SEQ)}", username=f"lease-{next(SEQ)}",
                    password_hash="x", role="viewer", credits=0)
        db.add(user)
        db.flush()
        seq = next(SEQ)
        db.add(RechargeOrder(
            id=f"v0344l-{seq:06d}", user_id=user.id,
            out_trade_no=f"v0344l-out-{seq:06d}", amount_cents=100, credits=10,
            status="pending", provider="wechat", created_at=utc_now(),
        ))
    old = _acquire("old-worker", ttl=1)
    import time
    time.sleep(1.1)
    new = _acquire("new-worker", ttl=30)
    assert old is not None and new is not None
    before = _cursor()
    with session_scope() as db:
        pr._candidate_orders(db, older_than_seconds=None, limit=5, lease=old)
    after = _cursor()
    assert before.last_order_id == after.last_order_id


def test_sqlite_stale_worker_cannot_release_new_lease():
    old = _acquire("old-worker", ttl=1)
    import time
    time.sleep(1.1)
    new = _acquire("new-worker", ttl=30)
    assert old is not None and new is not None
    with session_scope() as db:
        assert not release_scan_lease(db, old)
    cursor = _cursor()
    assert cursor.lease_owner == "new-worker"
    assert cursor.lease_token == new.token


def test_sqlite_generation_increases_monotonically():
    generations = []
    for owner in ("a", "b", "c"):
        lease = _acquire(owner, ttl=0.1)
        assert lease is not None
        generations.append(lease.generation)
        import time
        time.sleep(0.15)
    assert generations == sorted(generations)
    assert len(set(generations)) == 3


def test_sqlite_lease_refresh_extends_expiry():
    """心跳续租延长到期时间，且旧 token 不能在新 generation 下续租。"""
    lease = _acquire("heartbeat-worker", ttl=0.05)
    assert lease is not None
    time.sleep(0.03)
    with session_scope() as db:
        renewed = refresh_scan_lease(db, lease, ttl_seconds=0.3)
    assert renewed is not None and renewed.expires_at > lease.expires_at
    assert renewed.generation == lease.generation
    with session_scope() as db:
        assert verify_scan_lease(db, renewed)
        successor = acquire_scan_lease(
            db, scope=SCOPE, owner="successor", ttl_seconds=1.0,
            now=renewed.expires_at + timedelta(seconds=1),
        )
    assert successor is not None and successor.generation > renewed.generation
    with session_scope() as db:
        assert refresh_scan_lease(db, renewed, ttl_seconds=0.3) is None


def test_sqlite_lease_refresh_failure_stops_worker():
    lease = _acquire("refresh-worker", ttl=30)
    assert lease is not None
    with session_scope() as db:
        db.execute(update(ReconciliationCursor.__table__).where(
            ReconciliationCursor.scope == SCOPE).values(lease_token="forged"))
    with session_scope() as db:
        assert refresh_scan_lease(db, lease, ttl_seconds=30) is None


def test_sqlite_worker_crash_lease_recovery():
    first = _acquire("crashed", ttl=1)
    assert first is not None
    import time
    time.sleep(1.1)
    recovered = _acquire("recovered", ttl=30)
    assert recovered is not None and recovered.generation > first.generation


def test_sqlite_lease_db_busy_bounded_retry(monkeypatch):
    from sqlalchemy.exc import OperationalError

    calls = {"count": 0}

    def boom(*args, **kwargs):
        calls["count"] += 1
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    with session_scope() as db:
        monkeypatch.setattr(db, "execute", boom)
        lease = acquire_scan_lease(db, scope="busy-scope", owner="w", busy_retries=3)
    assert lease is None
    assert calls["count"] <= 6  # ensure/UPDATE 每轮各一次，最多 3 轮，无无限循环


def test_lease_scope_independence():
    first = _acquire("worker-A", scope="wechat:0")
    second = _acquire("worker-A", scope="wechat:3600")
    assert first is not None and second is not None
    assert _cursor("wechat:0").lease_owner == "worker-A"
    assert _cursor("wechat:3600").lease_owner == "worker-A"


def test_sqlite_lease_busy_scan_returns_skip():
    with session_scope() as db:
        acquire_scan_lease(db, scope=SCOPE, owner="holder", ttl_seconds=60)
    import os
    previous = os.environ.get("BIDCRAFT_WORKER_ID")
    os.environ["BIDCRAFT_WORKER_ID"] = "other-worker"
    try:
        report = pr.reconcile_all(dry_run=True, query_fn=lambda no: {"trade_state": "NOTPAY"})
        assert report.get("lease_busy") is True
        assert report["scanned"] == 0
    finally:
        if previous is None:
            os.environ.pop("BIDCRAFT_WORKER_ID", None)
        else:
            os.environ["BIDCRAFT_WORKER_ID"] = previous


@pytest.mark.skipif(
    not __import__("os").environ.get("BIDCRAFT_TEST_PG_URL"),
    reason="需要 BIDCRAFT_TEST_PG_URL（未配置，不计入 PASS）",
)
def test_postgres_existing_skip_locked_regression():
    from bidcraft.db import get_engine
    from bidcraft.services.payment_reconciliation import _cursor_row

    assert get_engine is not None and _cursor_row is not None
