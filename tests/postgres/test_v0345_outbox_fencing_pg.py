"""v0.34.5：Outbox 回写 fencing 在真实 PostgreSQL 上的并发验证（opt-in）。

未设置 ``BIDCRAFT_TEST_PG_URL`` 时跳过；设置后连接专用测试库，不 mock 数据库、
不 mock 条件 UPDATE，只验证生产代码在 PG 上与 SQLite 行为一致。
"""

from __future__ import annotations

import threading
import time
from itertools import count

import pytest

pytest.importorskip("psycopg")
pytestmark = pytest.mark.usefixtures("pg_engine")

from sqlalchemy import select, update  # noqa: E402

from bidcraft import observability as obs  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AlertOutbox  # noqa: E402
from bidcraft.services.alert_delivery import (  # noqa: E402
    claim_outbox,
    create_durable_event,
    mark_delivered,
    mark_failed,
    release_claim,
)

SEQ = count(1)


def _metric(name: str) -> int:
    return obs._COUNTERS.get(f"{name}|", 0)


@pytest.fixture(autouse=True)
def _clean_metrics():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _event() -> str:
    with session_scope() as db:
        return create_durable_event(
            db, fingerprint=f"pg-fp-{next(SEQ):06d}", name="cpu", severity="WARN",
            event_type="FIRING", message="high cpu", metric="cpu_percent",
            value=91.0, threshold=80.0, worker_id="test-worker",
        )


def _row(event_id: str) -> AlertOutbox:
    with session_scope() as db:
        return db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))


def _takeover():
    event_id = _event()
    with session_scope() as db:
        a = claim_outbox(db, worker_id="A", limit=1, ttl_seconds=0.01)[0]
    time.sleep(0.05)
    with session_scope() as db:
        b = claim_outbox(db, worker_id="B", limit=1, ttl_seconds=60)[0]
    assert a.token != b.token
    return event_id, a, b


def test_pg_stale_success_writeback_returns_false():
    event_id, a, b = _takeover()
    obs.reset_for_tests()
    with session_scope() as db:
        assert mark_delivered(db, a, http_status=200) is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "B" and row.claim_token == b.token
    assert row.delivered_at is None
    assert _metric("bidcraft_alert_outbox_delivered_total") == 0
    assert _metric("bidcraft_alert_outbox_stale_writeback_prevented_total") >= 1


def test_pg_stale_failure_writeback_cannot_override_successor():
    event_id, a, b = _takeover()
    obs.reset_for_tests()
    with session_scope() as db:
        assert mark_failed(db, a, error_class="NETWORK", summary="stale") is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "B" and row.claim_token == b.token
    assert _metric("bidcraft_alert_outbox_retry_total") == 0


def test_pg_stale_release_keeps_successor_lease():
    event_id, a, b = _takeover()
    with session_scope() as db:
        assert release_claim(db, a) is False
    row = _row(event_id)
    assert row.status == "CLAIMED" and row.claimed_by == "B"
    assert row.claim_token == b.token and row.claim_expires_at is not None


def test_pg_real_concurrency_single_claim_and_writeback():
    event_id = _event()
    workers = 6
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
        thread.join(timeout=20)
        assert not thread.is_alive()
    assert len(claims) == 1
    with session_scope() as db:
        assert db.get(AlertOutbox, claims[0].id).claim_token == claims[0].token

    obs.reset_for_tests()
    barrier = threading.Barrier(workers)
    results: list[bool] = []

    def write_back(claim):
        barrier.wait(timeout=10)
        with session_scope() as db:
            ok = mark_delivered(db, claim, http_status=200)
        with guard:
            results.append(ok)

    forged = [
        type(claims[0])(claims[0].id, claims[0].event_id, f"fake{i}", f"f{i:064x}",
                        claims[0].expires_at, claims[0].attempt_count)
        for i in range(workers - 1)
    ]
    threads = [threading.Thread(target=write_back, args=(c,)) for c in [claims[0], *forged]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()
    assert sorted(results) == [False] * (workers - 1) + [True]
    row = _row(event_id)
    assert row.status == "DELIVERED"
    assert _metric("bidcraft_alert_outbox_delivered_total") == 1
    assert _metric("bidcraft_alert_outbox_stale_writeback_prevented_total") == workers - 1


def test_pg_status_transition_guarded_by_token():
    """成功回写后，旧 Token 不可能再把数据库状态改回 CLAIMED。"""

    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="A", limit=1)[0]
        assert mark_delivered(db, claim, http_status=200) is True
    with session_scope() as db:
        row = db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))
        result = db.execute(
            update(AlertOutbox.__table__)
            .where(AlertOutbox.__table__.c.id == row.id)
            .where(AlertOutbox.__table__.c.claim_token == claim.token)
            .values(status="CLAIMED", claimed_by="fake")
        )
        assert int(result.rowcount or 0) == 0
    assert _row(event_id).status == "DELIVERED"
