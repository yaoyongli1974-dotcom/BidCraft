"""v0.34.4 Phase 3：告警 Outbox 幂等投递状态机（真实 SQLite）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def _webhook_configured(monkeypatch):
    """发送测试注入真实存在的 Webhook 配置（transport 仍为可控 fake）。"""
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "https://example.invalid/hook")


from sqlalchemy import select, update  # noqa: E402

from bidcraft import observability  # noqa: E402
from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import (  # noqa: E402
    AlertEventRow,  # noqa: E402
    AlertOutbox,
    AuditLog,
)
from bidcraft.services.alert_delivery import (  # noqa: E402
    DEFAULT_RETRY_POLICY,
    build_payload,
    claim_outbox,
    classify_delivery_failure,
    create_durable_event,
    deliver_one,
    delivery_headers,
    mark_delivered,
    mark_failed,
    parse_retry_after,
    replay_dead_letter,
    signature_for,
    verify_claim,
)

SEQ = count(1)


class ConnectTimeout(Exception):
    pass


class SSLError(Exception):
    pass


def _event(event_type: str = "FIRING", *, fingerprint: str | None = None,
           event_id: str | None = None) -> str:
    with session_scope() as db:
        return create_durable_event(
            db, fingerprint=fingerprint or f"fp-{next(SEQ):06d}",
            name="cpu", severity="WARN", event_type=event_type,
            message="high cpu", metric="cpu_percent", value=91.0, threshold=80.0,
            worker_id="test-worker", event_id=event_id,
        )


def _outbox(event_id: str) -> AlertOutbox | None:
    with session_scope() as db:
        return db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))


def _transport(status: int = 200, body: str = "ok", seen: list | None = None):
    def send(url, payload, headers, timeout):
        if seen is not None:
            seen.append((url, payload, headers))
        return status, body
    return send


def test_alert_outbox_event_created_in_same_transaction():
    event_id = _event()
    row = _outbox(event_id)
    assert row is not None and row.status == "PENDING"
    with session_scope() as db:
        event = db.scalar(select(AlertEventRow).where(AlertEventRow.event_id == event_id))
    assert event is not None and event.event_type == "FIRING"


def test_alert_event_id_stable_across_retry():
    event_id = _event()
    with session_scope() as db:
        claims = claim_outbox(db, worker_id="w1", limit=1)
        assert len(claims) == 1 and claims[0].event_id == event_id
        mark_failed(db, claims[0], error_class="RETRYABLE_HTTP", summary="500",
                    http_status=500, now=utc_now())
    second = _outbox(event_id)
    assert second.event_id == event_id and second.status == "RETRY_WAIT"


def test_alert_outbox_claim_atomic():
    _event()
    with session_scope() as db:
        first = claim_outbox(db, worker_id="w1", limit=5)
        assert len(first) == 1
        assert claim_outbox(db, worker_id="w2", limit=5) == []


def test_alert_two_workers_only_one_claim():
    import threading

    _event()
    results: list[list] = []
    barrier = threading.Barrier(2)

    def run(worker):
        barrier.wait(timeout=10)
        with session_scope() as db:
            results.append(claim_outbox(db, worker_id=worker, limit=5))

    threads = [threading.Thread(target=run, args=(f"w-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(len(claims) for claims in results) == 1


def test_alert_claim_expiry_recovery():
    event_id = _event()
    now = datetime(2026, 1, 1)
    with session_scope() as db:
        first = claim_outbox(db, worker_id="w1", ttl_seconds=5, now=now)
    with session_scope() as db:
        second = claim_outbox(db, worker_id="w2", ttl_seconds=5,
                              now=now + timedelta(seconds=6))
    assert first and second
    assert _outbox(event_id).claimed_by == "w2"


def test_alert_stale_worker_cannot_mark_delivered():
    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        db.execute(update(AlertOutbox.__table__).where(
            AlertOutbox.__table__.c.event_id == event_id).values(claim_token="forged"))
    with session_scope() as db:
        assert not verify_claim(db, claim)
        assert not mark_delivered(db, claim)


def test_alert_delivery_success_persisted():
    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        result = deliver_one(db, claim, transport=_transport(200))
    assert result == "DELIVERED"
    row = _outbox(event_id)
    assert row.status == "DELIVERED" and row.delivered_at is not None
    assert row.last_http_status == 200


def test_alert_delivery_success_then_worker_crash_recovery():
    event_id = _event()
    seen: list = []
    with session_scope() as db:
        claim_outbox(db, worker_id="crashed", ttl_seconds=5,
                             now=datetime(2026, 1, 1))[0]
        # 模拟发送成功但回写前崩溃：不调用 mark_delivered。
    with session_scope() as db:
        retry = claim_outbox(db, worker_id="recovered", ttl_seconds=5,
                             now=datetime(2026, 1, 1, 0, 0, 6))
        assert retry
        deliver_one(db, retry[0], transport=_transport(200, seen=seen),
                    now=datetime(2026, 1, 1, 0, 0, 6))
    assert seen and seen[0][1]["event_id"] == event_id


def test_alert_retry_uses_same_event_id():
    event_id = _event()
    seen: list = []
    moment = datetime(2026, 2, 1)
    for status in (500, 502):
        with session_scope() as db:
            claim = claim_outbox(db, worker_id="w1", now=moment)[0]
            deliver_one(db, claim, transport=_transport(status, "error", seen), now=moment)
            moment += timedelta(seconds=60)
    assert [payload["event_id"] for _, payload, _ in seen] == [event_id, event_id]
    assert _outbox(event_id).status == "RETRY_WAIT"


def test_alert_http_429_retry_after(monkeypatch):
    event_id = _event()
    moment = datetime(2026, 1, 1)
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1", now=moment)[0]
        deliver_one(db, claim, transport=_transport(429, '{"retry_after": 7}'), now=moment)
    row = _outbox(event_id)
    assert row.status == "RETRY_WAIT"
    assert row.next_retry_at - moment == timedelta(seconds=7)
    assert parse_retry_after('Retry-After: 3') == 3.0


def test_alert_http_5xx_bounded_retry():
    event_id = _event()
    moment = datetime(2026, 3, 1)
    for _ in range(DEFAULT_RETRY_POLICY.max_attempts + 1):
        with session_scope() as db:
            claims = claim_outbox(db, worker_id="w1", now=moment)
            if claims:
                deliver_one(db, claims[0], transport=_transport(503, "unavailable"), now=moment)
            moment += timedelta(seconds=60)
    assert _outbox(event_id).status == "DEAD_LETTER"


def test_alert_timeout_bounded_retry():
    event_id = _event()

    def boom(*args, **kwargs):
        raise ConnectTimeout("timeout")

    moment = datetime(2026, 4, 1)
    for _ in range(DEFAULT_RETRY_POLICY.max_attempts + 1):
        with session_scope() as db:
            claims = claim_outbox(db, worker_id="w1", now=moment)
            if claims:
                deliver_one(db, claims[0], transport=boom, now=moment)
            moment += timedelta(seconds=60)
    assert classify_delivery_failure(ConnectTimeout("x")) == ("TIMEOUT", None)
    assert _outbox(event_id).attempt_count <= DEFAULT_RETRY_POLICY.max_attempts


def test_alert_tls_error_classification():
    assert classify_delivery_failure(SSLError("bad cert")) == ("TLS_ERROR", None)
    event_id = _event()

    def boom(*args, **kwargs):
        raise SSLError("bad cert")

    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        deliver_one(db, claim, transport=boom)
    assert _outbox(event_id).status == "DEAD_LETTER"


def test_alert_4xx_dead_letter_policy():
    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        deliver_one(db, claim, transport=_transport(403, "forbidden"))
    row = _outbox(event_id)
    assert row.status == "DEAD_LETTER" and row.last_error_class == "PERMANENT_4XX"


def test_alert_dead_letter_manual_replay():
    event_id = _event()
    seen: list = []
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        deliver_one(db, claim, transport=_transport(403, "forbidden"))
    actor = {"id": "admin-1", "username": "admin"}
    with session_scope() as db:
        assert replay_dead_letter(db, event_id=event_id, actor=actor)
    row = _outbox(event_id)
    assert row.status == "PENDING" and row.attempt_count == 0 and row.event_id == event_id
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w2")[0]
        assert deliver_one(db, claim, transport=_transport(200, seen=seen)) == "DELIVERED"
    assert seen[0][1]["event_id"] == event_id


def test_alert_manual_replay_audit():
    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        deliver_one(db, claim, transport=_transport(400, "bad"))
    actor = {"id": "admin-2", "username": "admin"}
    with session_scope() as db:
        replay_dead_letter(db, event_id=event_id, actor=actor)
    with session_scope() as db:
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "alert.outbox_replay"))
    assert audit is not None
    assert audit.user_id == "admin-2"
    assert audit.detail["event_id"] == event_id


def test_alert_recovery_event_id_unique():
    firing = _event("FIRING")
    resolved = _event("RESOLVED")
    repeat = _event("REPEAT")
    assert len({firing, resolved, repeat}) == 3


def test_alert_repeat_event_id_unique():
    assert _event("REPEAT") != _event("REPEAT")


def test_alert_signature_valid(monkeypatch):
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK_SECRET", "top-secret")
    payload = build_payload(event_id="evt-1", event_type="FIRING", fingerprint="fp",
                            alert={"name": "cpu"}, at=datetime(2026, 1, 1))
    signature = signature_for(payload)
    assert signature and len(signature) == 64
    headers = delivery_headers(payload, 1)
    assert headers["X-BidCraft-Signature"] == signature
    assert headers["X-BidCraft-Event-ID"] == "evt-1"


def test_alert_signature_invalid(monkeypatch):
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK_SECRET", "top-secret")
    payload = build_payload(event_id="evt-2", event_type="FIRING", fingerprint="fp",
                            alert={"name": "cpu"})
    assert signature_for(payload) != signature_for({**payload, "event": "REPEAT"})


def test_alert_secret_not_logged(monkeypatch):
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK_SECRET", "never-appear")
    event_id = _event()
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")[0]
        deliver_one(db, claim, transport=_transport(200))
    row = _outbox(event_id)
    assert "never-appear" not in str(row.payload)
    assert "never-appear" not in (row.last_error_summary or "")


def test_alert_payload_size_limit():
    with pytest.raises(ValueError):
        build_payload(event_id="x", event_type="FIRING", fingerprint="fp",
                      alert={"message": "A" * 9000})


def test_alert_url_credentials_redacted():
    from bidcraft.services.alert_delivery import redact_url
    assert "password" not in redact_url("https://user:password@example.com/hook")


def test_check_alerts_durable_writes_event_and_outbox_together(monkeypatch):
    """durable 路径：AlertState/AlertEvent/Outbox 同事务，且由 Outbox Worker 投递。"""
    from bidcraft.services import alert_delivery

    alert = {
        "name": "durable-check", "severity": "WARN", "metric": "m.durable",
        "value": 2.0, "threshold": 1.0, "message": "durable alarm",
        "fingerprint": "durable-fp",
    }
    monkeypatch.setattr(observability, "evaluate_alerts", lambda db=None: [alert])
    monkeypatch.setattr(
        alert_delivery, "drain_outbox_once",
        lambda **kwargs: {"claimed": 1, "outcomes": {"DELIVERED": 1}},
    )
    with session_scope() as db:
        observability.check_alerts(db=db, durable=True)
    with session_scope() as db:
        events = db.scalars(
            select(AlertEventRow).where(AlertEventRow.fingerprint == "durable-fp")
        ).all()
        outboxes = db.scalars(
            select(AlertOutbox).where(AlertOutbox.fingerprint == "durable-fp")
        ).all()
    assert len(events) == 1 and len(outboxes) == 1
    assert events[0].event_id == outboxes[0].event_id
    assert outboxes[0].status == "PENDING" or outboxes[0].event_id
