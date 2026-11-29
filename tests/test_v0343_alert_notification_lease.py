"""v0.34.3 Phase 4：通知租约、故障隔离与有界事件 retention。

webhook 用 httpx 层替身模拟超时/500；状态、租约、事件全部走真实 DB 事务。
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from bidcraft import observability as obs
from bidcraft.clock import utc_now
from bidcraft.db import get_session_factory, session_scope
from bidcraft.models import AlertEventRow, AlertStateRow

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def _clean():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def _alert(name: str = "queue_backlog") -> dict:
    item = {
        "name": name,
        "severity": "WARN",
        "message": "排队积压",
        "metric": "queued_jobs",
        "value": 60,
        "threshold": 50,
        "labels": {"rule": name},
    }
    item["fingerprint"] = obs.alert_fingerprint(item)
    return item


def _types(fingerprint: str) -> list[str]:
    with session_scope() as db:
        return list(
            db.scalars(
                select(AlertEventRow.event_type)
                .where(AlertEventRow.fingerprint == fingerprint)
                .order_by(AlertEventRow.id)
            )
        )


def test_emit_runs_outside_transaction_and_lease_committed(monkeypatch):
    alert = _alert()
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    session = get_session_factory()()

    def emit(item: dict) -> bool:
        # HTTP 发送时，本次检测的写事务必须已经提交，且租约已对其他连接可见。
        assert not session.in_transaction()
        with session_scope() as other:
            row = other.get(AlertStateRow, alert["fingerprint"])
            assert row.notification_owner
            assert row.notification_lease_until is not None
            assert row.notification_status == "PENDING"
        return True

    monkeypatch.setattr(obs, "emit_alert", emit)
    try:
        obs.check_alerts(db=session, repeat_interval_seconds=9999)
    finally:
        session.close()

    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_owner == ""
        assert row.notification_lease_until is None
        assert row.notification_status == "SUCCESS"
    assert _types(alert["fingerprint"]) == ["FIRING"]


def test_webhook_timeout_records_failure_and_retries(monkeypatch):
    alert = _alert()
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "https://example.invalid/hook")

    def timeout(*args, **kwargs):
        raise httpx.TimeoutException("timeout")

    monkeypatch.setattr("httpx.post", timeout)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert _types(alert["fingerprint"]) == ["NOTIFICATION_FAILED"]
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_status == "NOTIFICATION_FAILED"
        assert row.last_notified_at is None
        assert row.notification_owner == ""

    class _Ok:
        def raise_for_status(self):
            return None

    monkeypatch.setattr("httpx.post", lambda *args, **kwargs: _Ok())
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    assert _types(alert["fingerprint"]) == ["NOTIFICATION_FAILED", "FIRING"]
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_status == "SUCCESS"
        assert row.last_notified_at is not None


def test_webhook_500_records_failure(monkeypatch):
    alert = _alert()
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "https://example.invalid/hook")
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])

    def server_error(*args, **kwargs):
        request = httpx.Request("POST", "https://example.invalid/hook")
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError("500", request=request, response=response)

    monkeypatch.setattr("httpx.post", server_error)
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    assert _types(alert["fingerprint"]) == ["NOTIFICATION_FAILED"]
    with session_scope() as db:
        assert (
            db.get(AlertStateRow, alert["fingerprint"]).notification_status
            == "NOTIFICATION_FAILED"
        )


def test_crash_before_notify_lease_blocks_then_takeover(monkeypatch):
    alert = _alert()
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "")
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    monkeypatch.setattr(obs, "_worker_id", lambda: "dead-worker")

    def crash(item: dict) -> bool:
        raise RuntimeError("worker crashed before notify")

    monkeypatch.setattr(obs, "emit_alert", crash)
    with session_scope() as db, pytest.raises(RuntimeError):
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_owner == "dead-worker"
        assert row.notification_status == "PENDING"
        assert row.last_notified_at is None

    emitted: list[dict] = []
    monkeypatch.setattr(obs, "_worker_id", lambda: "live-worker")
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)

    # 租约仍有效：新 Worker 不能重复发送。
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    assert emitted == []

    # 租约过期：新 Worker 接管并补发（崩溃前没有写任何事件）。
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        row.notification_lease_until = utc_now() - timedelta(seconds=1)
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == ["alert.firing"]
    assert _types(alert["fingerprint"]) == ["FIRING"]
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_status == "SUCCESS"
        assert row.notification_owner == ""


def test_crash_after_notify_takeover_redelivers_at_least_once(monkeypatch):
    """通知已发出但结果未落库时接管会补发：明确为 at-least-once 语义。"""

    alert = _alert()
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "")
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    monkeypatch.setattr(obs, "_worker_id", lambda: "dead-worker")
    emitted: list[dict] = []

    def emit_then_crash(item: dict) -> bool:
        emitted.append(item)
        raise RuntimeError("crash after webhook accepted")

    monkeypatch.setattr(obs, "emit_alert", emit_then_crash)
    with session_scope() as db, pytest.raises(RuntimeError):
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    assert [item["event"] for item in emitted] == ["alert.firing"]

    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        assert row.notification_owner == "dead-worker"
        assert row.notification_status == "PENDING"
        assert row.last_notified_at is None

    monkeypatch.setattr(obs, "_worker_id", lambda: "live-worker")
    monkeypatch.setattr(obs, "emit_alert", lambda item: emitted.append(item) or True)
    with session_scope() as db:
        row = db.get(AlertStateRow, alert["fingerprint"])
        row.notification_lease_until = utc_now() - timedelta(seconds=1)
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    assert [item["event"] for item in emitted] == ["alert.firing", "alert.firing"]
    assert _types(alert["fingerprint"]) == ["FIRING"]
    with session_scope() as db:
        assert db.get(AlertStateRow, alert["fingerprint"]).notification_status == "SUCCESS"


def test_bounded_event_and_state_retention(monkeypatch):
    monkeypatch.setattr(obs, "_MAX_ALERT_EVENTS_PER_FINGERPRINT", 6)
    monkeypatch.setattr(obs, "_MAX_ALERT_EVENTS_TOTAL", 10)
    monkeypatch.setattr(obs, "emit_alert", lambda item: True)
    alert = _alert()
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])

    with session_scope() as db:
        for _ in range(30):
            obs.check_alerts(db=db, repeat_interval_seconds=0)

    with session_scope() as db:
        total = db.scalar(select(func.count()).select_from(AlertEventRow))
        per_fp = db.scalar(
            select(func.count())
            .select_from(AlertEventRow)
            .where(AlertEventRow.fingerprint == alert["fingerprint"])
        )
        assert total <= 10
        assert per_fp <= 6

    # 状态同样有界：超过上限的旧状态行（及其事件）被裁剪。
    monkeypatch.setattr(obs, "_MAX_ALERT_STATES", 2)
    alerts = [_alert(name=f"rule-{index}") for index in range(5)]
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: alerts)
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(AlertStateRow)) <= 2
