"""v0.34.3 Phase 4：告警恢复闭环与 db=None 的 v0.34.2 兼容行为。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from bidcraft import observability as obs
from bidcraft.db import session_scope
from bidcraft.models import AlertEventRow, AlertStateRow

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def _clean():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _alert() -> dict:
    item = {
        "name": "stale_running_jobs",
        "severity": "ERROR",
        "message": "租约过期任务",
        "metric": "stale_running_jobs",
        "value": 2,
        "threshold": 1,
        "labels": {"rule": "stale_running_jobs"},
    }
    item["fingerprint"] = obs.alert_fingerprint(item)
    return item


def test_recovery_and_refire_multiple_cycles(monkeypatch):
    alert = _alert()
    emitted: list[dict] = []
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)
    active = [alert]
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: active)

    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        with session_scope() as db2:
            first_seen = db2.get(AlertStateRow, alert["fingerprint"]).first_seen

        active.clear()
        obs.check_alerts(db=db)
        with session_scope() as db2:
            resolved_seen = db2.get(AlertStateRow, alert["fingerprint"]).first_seen
        assert resolved_seen == first_seen

        active.append(alert)
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        with session_scope() as db2:
            refired_seen = db2.get(AlertStateRow, alert["fingerprint"]).first_seen
        assert refired_seen > first_seen

        active.clear()
        obs.check_alerts(db=db)
        active.append(alert)
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == [
        "alert.firing", "alert.resolved", "alert.firing", "alert.resolved", "alert.firing"
    ]
    with session_scope() as db:
        types = list(
            db.scalars(
                select(AlertEventRow.event_type)
                .where(AlertEventRow.fingerprint == alert["fingerprint"])
                .order_by(AlertEventRow.id)
            )
        )
        assert types == ["FIRING", "RESOLVED", "FIRING", "RESOLVED", "FIRING"]


def test_resolution_is_emitted_once(monkeypatch):
    alert = _alert()
    emitted: list[dict] = []
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [])
    with session_scope() as db:
        for _ in range(3):
            obs.check_alerts(db=db)

    assert [item["event"] for item in emitted] == ["alert.firing", "alert.resolved"]
    with session_scope() as db:
        assert db.get(AlertStateRow, alert["fingerprint"]).status == "RESOLVED"


def test_db_none_keeps_legacy_in_memory_behavior(monkeypatch):
    """v0.34.1/0.34.2 调用约定：不传 db 时完全不碰数据库。"""

    alert = _alert()
    emitted: list[dict] = []
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)
    active = [alert]
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: active)

    obs.check_alerts(repeat_interval_seconds=9999)
    obs.check_alerts(repeat_interval_seconds=9999)
    assert list(obs._ALERT_STATES) == [alert["fingerprint"]]
    assert [item["event"] for item in emitted] == ["alert.firing"]

    active.clear()
    obs.check_alerts()
    assert obs._ALERT_STATES[alert["fingerprint"]].status == "RESOLVED"

    active.append(alert)
    obs.check_alerts(repeat_interval_seconds=9999)
    assert [item["event"] for item in emitted] == [
        "alert.firing", "alert.resolved", "alert.firing"
    ]

    with session_scope() as db:
        from sqlalchemy import func

        assert db.scalar(select(func.count()).select_from(AlertStateRow)) == 0
        assert db.scalar(select(func.count()).select_from(AlertEventRow)) == 0


def test_resolution_notification_failure_does_not_repeat_resolve(monkeypatch):
    alert = _alert()
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "https://example.invalid/hook")
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    monkeypatch.setattr(obs, "emit_alert", lambda item: True)
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    def failing(item: dict) -> bool:
        return False

    monkeypatch.setattr(obs, "emit_alert", failing)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [])
    with session_scope() as db:
        obs.check_alerts(db=db)

    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.status == "RESOLVED"
        assert row.notification_status == "NOTIFICATION_FAILED"
        types = list(
            db.scalars(
                select(AlertEventRow.event_type)
                .where(AlertEventRow.fingerprint == alert["fingerprint"])
                .order_by(AlertEventRow.id)
            )
        )
        assert types == ["FIRING", "NOTIFICATION_FAILED"]
