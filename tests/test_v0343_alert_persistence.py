"""v0.34.3 Phase 4：告警状态的真实 DB 持久化、去重/恢复闭环与管理端只读接口。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bidcraft import observability as obs
from bidcraft.db import session_scope
from bidcraft.models import AlertEventRow, AlertStateRow, AuditLog

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def _clean():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _alert(name: str = "queue_backlog", value: float = 60.0) -> dict:
    item = {
        "name": name,
        "severity": "WARN",
        "message": "排队任务积压",
        "metric": "queued_jobs",
        "value": value,
        "threshold": 50,
        "labels": {"rule": name, "severity": "WARN"},
        "status": "FIRING",
        "event": "alert.firing",
    }
    item["fingerprint"] = obs.alert_fingerprint(item)
    return item


def _events(fingerprint: str) -> list[AlertEventRow]:
    with session_scope() as db:
        from sqlalchemy import select

        return list(
            db.scalars(
                select(AlertEventRow)
                .where(AlertEventRow.fingerprint == fingerprint)
                .order_by(AlertEventRow.id)
            )
        )


def test_state_survives_new_session_and_in_memory_reset(monkeypatch):
    alert = _alert()
    emitted: list[dict] = []
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    # 模拟进程重启：清空内存状态，换一个 Session（另一个 Worker 的视角）。
    obs.reset_for_tests()
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == ["alert.firing"]
    rows = _events(alert["fingerprint"])
    assert [row.event_type for row in rows] == ["FIRING"]
    with session_scope() as db:
        state = db.get(AlertStateRow, alert["fingerprint"])
        assert state is not None
        assert state.status == "FIRING"
        assert state.last_notified_at is not None
        assert state.notification_status == "SUCCESS"
        assert state.notification_owner == ""  # 通知完成后释放租约
        assert state.labels == {"rule": "queue_backlog", "severity": "WARN"}


def test_dedup_repeat_resolved_and_refire_are_persisted(monkeypatch):
    alert = _alert()
    emitted: list[dict] = []
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        obs.check_alerts(db=db, repeat_interval_seconds=0)
    assert [item["event"] for item in emitted] == ["alert.firing", "alert.repeat"]

    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [])
    with session_scope() as db:
        obs.check_alerts(db=db)

    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == [
        "alert.firing", "alert.repeat", "alert.resolved", "alert.firing"
    ]
    types = [row.event_type for row in _events(alert["fingerprint"])]
    assert types == ["FIRING", "REPEAT", "RESOLVED", "FIRING"]
    with session_scope() as db:
        state = db.get(AlertStateRow, alert["fingerprint"])
        assert state.status == "FIRING"
        assert state.first_seen >= state.created_at


def test_no_webhook_is_success_and_bounded_fields(monkeypatch):
    monkeypatch.delenv("BIDCRAFT_ALERT_WEBHOOK", raising=False)
    monkeypatch.setattr(obs, "emit_alert", lambda item: False)  # 未配置通道
    long_alert = _alert(name="x" * 500)
    long_alert["message"] = "m" * 2000
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [long_alert])

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    with session_scope() as db:
        state = db.get(AlertStateRow, long_alert["fingerprint"])
        event = db.query(AlertEventRow).one()
        assert state.name == "x" * 128
        assert state.message == "m" * 512
        assert event.name == "x" * 128
        assert event.message == "m" * 512
        assert state.notification_status == "SUCCESS"


def test_admin_alert_routes_rbac_pagination_and_ack_audit(monkeypatch):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    emitted: list[dict] = []
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [_alert()])

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    anonymous = TestClient(create_app())
    assert anonymous.get("/admin/alerts").status_code in (401, 403)

    client = TestClient(create_app())
    assert client.post(
        "/auth/login", json={"username": "admin", "password": "test-admin"}
    ).status_code == 200
    listing = client.get("/admin/alerts", params={"limit": 1, "offset": 0})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 1
    assert body["items"][0]["status"] == "FIRING"
    fingerprint = body["items"][0]["fingerprint"]

    detail = client.get(f"/admin/alerts/{fingerprint}")
    assert detail.status_code == 200
    assert detail.json()["fingerprint"] == fingerprint
    assert client.get("/admin/alerts/does-not-exist").status_code == 404

    events = client.get(f"/admin/alerts/{fingerprint}/events", params={"limit": 1})
    assert events.status_code == 200
    assert events.json()["total"] == 1
    assert events.json()["items"][0]["event_type"] == "FIRING"

    ack = client.post(f"/admin/alerts/{fingerprint}/acknowledge")
    assert ack.status_code == 200
    assert ack.json()["ack_by"] == "admin"
    assert ack.json()["ack_at"]
    with session_scope() as db:
        types = [
            row.event_type
            for row in db.query(AlertEventRow)
            .filter(AlertEventRow.fingerprint == fingerprint)
            .all()
        ]
        assert "ACKNOWLEDGED" in types
        audit_rows = db.query(AuditLog).filter(AuditLog.action == "alert.acknowledge").all()
        assert len(audit_rows) == 1
        assert audit_rows[0].username == "admin"
        assert audit_rows[0].detail == {"fingerprint": fingerprint}


def test_migration_tables_and_dynamic_head(db):
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect, text

    from bidcraft.db import get_engine
    from bidcraft.migrations import __file__ as migrations_init

    engine = get_engine()
    inspector = inspect(engine)
    assert {"alert_states", "alert_events"} <= set(inspector.get_table_names())
    state_indexes = {i["name"] for i in inspector.get_indexes("alert_states")}
    event_indexes = {i["name"] for i in inspector.get_indexes("alert_events")}
    assert "ix_alert_states_lease" in state_indexes
    assert "ix_alert_events_fp_id" in event_indexes

    config = Config()
    config.set_main_option("script_location", str(Path(migrations_init).parent))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1
    with engine.connect() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert version == heads[0]


def test_migration_0019_downgrade_upgrade_is_reversible(monkeypatch):
    """0019 单独升降级可重复执行；不依赖其他 phase 的 head。"""

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from bidcraft.config import settings
    from bidcraft.db import get_engine, init_db, reset_engine_for_tests
    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import Base

    old_home = settings.home
    old_url = get_engine().url.render_as_string(hide_password=False)
    home = Path(str(old_home) + "-alert-migration")
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    url = f"sqlite+pysqlite:///{home / 'migration.sqlite'}"
    reset_engine_for_tests(url)
    try:
        engine = get_engine()
        Base.metadata.create_all(engine)  # create_all 先建表，Alembic 负责记账/降级
        config = Config()
        config.set_main_option("script_location", str(Path(migrations_init).parent))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        command.stamp(config, "0019_alert_lifecycle")

        command.downgrade(config, "0018_file_checksums")
        assert not {"alert_states", "alert_events"} & set(inspect(engine).get_table_names())

        command.upgrade(config, "0019_alert_lifecycle")
        command.upgrade(config, "0019_alert_lifecycle")  # 幂等
        assert {"alert_states", "alert_events"} <= set(inspect(engine).get_table_names())
        indexes = {i["name"] for i in inspect(engine).get_indexes("alert_events")}
        assert "ix_alert_events_fp_id" in indexes
    finally:
        monkeypatch.setattr(settings, "home", old_home)
        reset_engine_for_tests(old_url)
        init_db()
