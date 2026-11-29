"""v0.34.4 真实 PostgreSQL 可靠性回归（opt-in）。

仅在 ``BIDCRAFT_TEST_PG_URL`` 指向专用测试库时执行；未设置时整目录跳过，
按任务书要求记录 SKIPPED，不能外推为 PASS。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("pg_engine")

from sqlalchemy import inspect, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from bidcraft.models import AlertOutbox, ReconciliationCursor, ReconciliationScheduleState  # noqa: E402
from bidcraft.services.reliability import (  # noqa: E402
    acquire_scan_lease,
    record_schedule_failure,
    release_scan_lease,
    verify_scan_lease,
)


def test_postgres_lease_fencing(pg_engine):
    """PG 同样遵守 token/generation fencing，旧 Worker 不能释放新租约。"""
    moment = datetime(2026, 11, 30)
    with Session(pg_engine) as db:
        old = acquire_scan_lease(
            db, scope="pg:fence", owner="a", ttl_seconds=5, now=moment
        )
        db.commit()
    assert old is not None
    with Session(pg_engine) as db:
        new = acquire_scan_lease(
            db, scope="pg:fence", owner="b", ttl_seconds=5,
            now=moment + timedelta(seconds=6),
        )
        db.commit()
    assert new is not None and new.generation > old.generation
    with Session(pg_engine) as db:
        assert not verify_scan_lease(db, old, now=moment + timedelta(seconds=7))
        assert not release_scan_lease(db, old)
        db.commit()
        assert db.scalar(
            select(ReconciliationCursor.lease_generation).where(
                ReconciliationCursor.scope == "pg:fence"
            )
        ) == new.generation


def test_postgres_two_workers_same_scope_only_one_wins(pg_engine):
    moment = datetime(2026, 11, 30, 12)
    with Session(pg_engine) as db:
        first = acquire_scan_lease(
            db, scope="pg:single", owner="a", ttl_seconds=30, now=moment
        )
        db.commit()
        second = acquire_scan_lease(
            db, scope="pg:single", owner="b", ttl_seconds=30, now=moment
        )
        db.commit()
    assert first is not None and second is None


def test_postgres_schedule_state_atomic_increment(pg_engine):
    """PG upsert 的 CASE 递增在同一语句内完成，不丢失并发失败计数。"""
    now = datetime(2026, 11, 30, 13)
    with Session(pg_engine) as db:
        for _ in range(5):
            assert record_schedule_failure(
                db, scope="pg:schedule", order_id="order-1",
                exc=RuntimeError("upstream unavailable"), now=now,
            )
        db.commit()
        state = db.scalar(
            select(ReconciliationScheduleState).where(
                ReconciliationScheduleState.scope == "pg:schedule",
                ReconciliationScheduleState.order_id == "order-1",
            )
        )
    assert state is not None and state.failure_count == 5


def test_alert_outbox_migration_postgres(pg_engine):
    """PG head 迁移必须包含 outbox 唯一 event_id 与归档表。"""
    inspector = inspect(pg_engine)
    assert AlertOutbox.__tablename__ == "alert_outbox"
    outbox_cols = {c["name"] for c in inspector.get_columns(AlertOutbox.__tablename__)}
    assert {
        "event_id", "status", "claim_token", "claim_expires_at",
        "attempt_count", "last_http_status",
    } <= outbox_cols
    indexes = inspector.get_indexes("alert_outbox")
    assert any(
        i["name"] == "ix_alert_outbox_event_id" and i["unique"] for i in indexes
    )
    assert "alert_archive" in inspector.get_table_names()
    assert "reconciliation_schedule_state" in inspector.get_table_names()
    assert "event_id" in {
        c["name"] for c in inspector.get_columns("alert_events")
    }


def test_postgres_v0344_downgrade_and_upgrade(pg_engine):
    """真实 PG 上 0023→0020→0023 往返：删除新增对象、恢复后结构完整。"""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[2] / "bidcraft" / "migrations")
    )
    cfg.set_main_option(
        "sqlalchemy.url",
        pg_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0020_reconciliation_scan_cursor")
    inspector = inspect(pg_engine)
    tables = set(inspector.get_table_names())
    assert "alert_outbox" not in tables and "alert_archive" not in tables
    assert "reconciliation_schedule_state" not in tables
    assert "event_id" not in {c["name"] for c in inspector.get_columns("alert_events")}
    assert "lease_owner" not in {
        c["name"] for c in inspector.get_columns("reconciliation_scan_cursors")
    }
    command.upgrade(cfg, "0023_v0344_alert_archive")
    with pg_engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one() == "0023_v0344_alert_archive"
    inspector = inspect(pg_engine)
    assert "alert_outbox" in inspector.get_table_names()
    assert "event_id" in {c["name"] for c in inspector.get_columns("alert_events")}


def test_postgres_lease_scope_independence(pg_engine):
    moment = datetime(2026, 11, 30, 14)
    with Session(pg_engine) as db:
        a = acquire_scan_lease(
            db, scope="pg:scope-a", owner="a", ttl_seconds=30, now=moment
        )
        b = acquire_scan_lease(
            db, scope="pg:scope-b", owner="b", ttl_seconds=30, now=moment
        )
        db.commit()
    assert a is not None and b is not None
    assert a.generation == 1 and b.generation == 1
