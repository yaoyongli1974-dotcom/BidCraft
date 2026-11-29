"""v0.34.3 Phase 4：告警持久化在真实 PostgreSQL 上的租约/并发验证（opt-in）。

未设置 ``BIDCRAFT_TEST_PG_URL`` 时整目录跳过；设置后只连专用测试库。
状态、租约与事件均由生产代码的条件 UPDATE / INSERT ... ON CONFLICT 完成，
只 mock HTTP 发送层。
"""

from __future__ import annotations

import os
import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, inspect, select, text

PG_URL = os.getenv("BIDCRAFT_TEST_PG_URL", "").strip()
pytestmark = pytest.mark.skipif(not PG_URL, reason="需要 BIDCRAFT_TEST_PG_URL（专用测试库）")

pytest.importorskip("psycopg")

from bidcraft import observability as obs  # noqa: E402
from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import get_session_factory, session_scope  # noqa: E402
from bidcraft.models import AlertEventRow, AlertStateRow  # noqa: E402

WORKERS = 6


@pytest.fixture(autouse=True)
def _clean():
    from bidcraft import jobqueue

    jobqueue._reset()
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _alert() -> dict:
    item = {
        "name": "queue_backlog",
        "severity": "WARN",
        "message": "排队积压",
        "metric": "queued_jobs",
        "value": 60,
        "threshold": 50,
        "labels": {"rule": "queue_backlog"},
    }
    item["fingerprint"] = obs.alert_fingerprint(item)
    return item


def test_pg_schema_and_persisted_lifecycle(pg_engine, monkeypatch):
    inspector = inspect(pg_engine)
    assert {"alert_states", "alert_events"} <= set(inspector.get_table_names())
    state_indexes = {i["name"] for i in inspector.get_indexes("alert_states")}
    assert {"ix_alert_states_lease", "ix_alert_states_last_notified_at"} <= state_indexes

    alert = _alert()
    emitted: list[dict] = []
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        # 重启模拟：内存清空、换 Session，已发送的状态不能重复通知。
        obs.reset_for_tests()
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == ["alert.firing"]
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.status == "FIRING"
        assert row.notification_status == "SUCCESS"
        types = list(
            db.scalars(
                select(AlertEventRow.event_type)
                .where(AlertEventRow.fingerprint == alert["fingerprint"])
                .order_by(AlertEventRow.id)
            )
        )
        assert types == ["FIRING"]


def test_pg_multiworker_single_notification(pg_engine, monkeypatch):
    alert = _alert()
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    barrier = threading.Barrier(WORKERS)
    emitted: list[dict] = []
    guard = threading.Lock()

    def emit(item: dict) -> bool:
        with guard:
            emitted.append(item)
        return True

    def worker() -> None:
        session = get_session_factory()()
        try:
            barrier.wait(timeout=10)
            obs.check_alerts(db=session, repeat_interval_seconds=9999)
        finally:
            session.close()

    original = obs.emit_alert
    obs.emit_alert = emit
    try:
        threads = [threading.Thread(target=worker) for _ in range(WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(not thread.is_alive() for thread in threads)
    finally:
        obs.emit_alert = original

    assert [item["event"] for item in emitted] == ["alert.firing"]
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(AlertStateRow)) == 1
        assert db.scalar(
            select(func.count())
            .select_from(AlertEventRow)
            .where(AlertEventRow.event_type == "FIRING")
        ) == 1


def test_pg_lease_expiry_takeover(pg_engine, monkeypatch):
    alert = _alert()
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "")
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    monkeypatch.setattr(obs, "_worker_id", lambda: "dead-worker")
    monkeypatch.setattr(obs, "emit_alert", lambda item: (_ for _ in ()).throw(RuntimeError("crash")))

    with session_scope() as db, pytest.raises(RuntimeError):
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_owner == "dead-worker"
        assert row.notification_status == "PENDING"

    emitted: list[dict] = []
    monkeypatch.setattr(obs, "_worker_id", lambda: "live-worker")
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    assert emitted == []  # 有效租约仍被占用

    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        row.notification_lease_until = utc_now() - timedelta(seconds=1)
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == ["alert.firing"]
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_owner == ""
        assert row.notification_status == "SUCCESS"


def test_pg_migration_head_is_dynamic(pg_engine):
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from bidcraft.migrations import __file__ as migrations_init

    config = Config()
    config.set_main_option("script_location", str(Path(migrations_init).parent))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1
    with pg_engine.connect() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert version == heads[0]
