"""v0.34.3 Phase 4：多 Worker 真实 DB 并发——同一告警只通知一次。

用独立线程 + 独立 Session + Barrier 同步起跑；租约完全由生产代码的条件 UPDATE
完成，测试只 mock HTTP 发送层，不 mock 数据库操作。
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import func, select

from bidcraft import observability as obs
from bidcraft.db import get_session_factory, session_scope
from bidcraft.models import AlertEventRow, AlertStateRow

pytestmark = pytest.mark.usefixtures("db")

WORKERS = 8


@pytest.fixture(autouse=True)
def _clean():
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


def _run_workers(*, repeat: float) -> list[dict]:
    barrier = threading.Barrier(WORKERS)
    emitted: list[dict] = []
    guard = threading.Lock()

    def worker() -> None:
        session = get_session_factory()()
        try:
            barrier.wait(timeout=10)
            obs.check_alerts(db=session, repeat_interval_seconds=repeat)
        finally:
            session.close()

    def emit(item: dict) -> bool:
        with guard:
            emitted.append(item)
        return True

    # 在起跑前装好 HTTP 层替身，避免第一个线程先跑完再被替换。
    original_emit = obs.emit_alert
    obs.emit_alert = emit
    try:
        threads = [threading.Thread(target=worker) for _ in range(WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(not thread.is_alive() for thread in threads)
    finally:
        obs.emit_alert = original_emit
    return emitted


def test_parallel_workers_fire_once(monkeypatch):
    alert = _alert()
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    emitted = _run_workers(repeat=9999)
    assert [item["event"] for item in emitted] == ["alert.firing"]

    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(AlertStateRow)) == 1
        assert db.scalar(
            select(func.count())
            .select_from(AlertEventRow)
            .where(AlertEventRow.event_type == "FIRING")
        ) == 1


def test_parallel_workers_resolve_once(monkeypatch):
    alert = _alert()
    monkeypatch.setattr(obs, "emit_alert", lambda item: True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)

    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [])
    emitted = _run_workers(repeat=9999)
    assert [item["event"] for item in emitted] == ["alert.resolved"]
    with session_scope() as db:
        state = db.get(AlertStateRow, alert["fingerprint"])
        assert state.status == "RESOLVED"
        assert db.scalar(
            select(func.count())
            .select_from(AlertEventRow)
            .where(AlertEventRow.event_type == "RESOLVED")
        ) == 1


def test_parallel_workers_repeat_at_most_once(monkeypatch):
    from datetime import timedelta

    from bidcraft.clock import utc_now

    alert = _alert()
    monkeypatch.setattr(obs, "emit_alert", lambda item: True)
    monkeypatch.setattr(obs, "evaluate_alerts", lambda **kwargs: [alert])
    with session_scope() as db:
        obs.check_alerts(db=db, repeat_interval_seconds=9999)
        # 人为把上次通知推到一小时前：所有 Worker 都看到「已到期」。
        state = db.get(AlertStateRow, alert["fingerprint"])
        state.last_notified_at = utc_now() - timedelta(hours=1)

    emitted = _run_workers(repeat=60)
    assert [item["event"] for item in emitted] == ["alert.repeat"]
    with session_scope() as db:
        state = db.get(AlertStateRow, alert["fingerprint"])
        assert state.notification_status == "SUCCESS"
        assert state.last_notified_at > utc_now() - timedelta(minutes=1)
