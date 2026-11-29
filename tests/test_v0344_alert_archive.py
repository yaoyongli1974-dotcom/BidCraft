"""v0.34.4 Phase 4：告警历史归档、完整性校验与安全裁剪。"""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import insert, select  # noqa: E402

from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AlertArchive, AlertEventRow  # noqa: E402
from bidcraft.services.alert_archive import (  # noqa: E402
    archive_alerts,
    archive_stats,
    query_archive,
    verify_archive,
)

SEQ = count(1)
NOW = datetime(2026, 5, 1)


def _seed(total: int, fingerprint: str = "fp-archive") -> list[int]:
    ids: list[int] = []
    with session_scope() as db:
        rows = []
        for i in range(total):
            rows.append({
                "fingerprint": fingerprint,
                "name": "cpu", "severity": "WARN", "event_type": "FIRING",
                "message": f"cpu high {i}", "metric": "cpu_percent",
                "value": 90.0 + i, "threshold": 80.0,
                "notification_owner": "worker", "created_at": NOW - timedelta(days=400),
                "event_id": f"archive-evt-{next(SEQ):06d}",
            })
        db.execute(insert(AlertEventRow), rows)
        ids = [int(row.id) for row in db.scalars(
            select(AlertEventRow).where(AlertEventRow.fingerprint == fingerprint)
        )]
    assert len(ids) == total
    return ids


def test_alert_archive_idempotent():
    _seed(3)
    with session_scope() as db:
        first = archive_alerts(db, now=NOW, retention=0, batch_id="batch-1")
        second = archive_alerts(db, now=NOW, retention=0, batch_id="batch-2")
    assert first["archived"] == 3
    assert second["archived"] == 0


def test_alert_archive_checksum():
    _seed(2)
    with session_scope() as db:
        archive_alerts(db, now=NOW, retention=0, batch_id="checksum-batch")
        rows = db.scalars(select(AlertArchive)).all()
    assert len(rows) == 2
    assert all(len(row.archive_checksum) == 64 for row in rows)
    assert all(row.archive_batch_id == "checksum-batch" for row in rows)


def test_alert_archive_before_prune():
    ids = _seed(8)
    with session_scope() as db:
        result = archive_alerts(db, now=NOW, retention=0,
                                max_per_fingerprint=3, max_total=1000)
        remaining = db.scalars(
            select(AlertEventRow).where(AlertEventRow.id.in_(ids))
        ).all()
    assert result["archived"] >= 5
    assert len(remaining) == 3


def test_alert_archive_failure_blocks_prune():
    ids = _seed(8)
    with session_scope() as db:
        archive_alerts(db, now=NOW, retention=0, max_per_fingerprint=3, max_total=1000)
        # 破坏 checksum 后再次执行：校验失败，不得继续裁剪。
        row = db.scalars(select(AlertArchive)).first()
        row.archive_checksum = "0" * 64
        db.flush()
        with pytest.raises(RuntimeError):
            archive_alerts(db, now=NOW, retention=0,
                           max_per_fingerprint=1, max_total=1000)
    with session_scope() as db:
        assert db.scalar(select(AlertEventRow).where(AlertEventRow.id.in_(ids))) is not None


def test_alert_archive_batch_recovery():
    _seed(4)
    with session_scope() as db:
        archive_alerts(db, now=NOW, retention=0, batch_id="recovery-batch")
    with session_scope() as db:
        rows = db.scalars(select(AlertArchive).where(
            AlertArchive.archive_batch_id == "recovery-batch"
        )).all()
        assert len(rows) == 4
        assert all(verify_archive(db, row.event_id) for row in rows)


def test_alert_archive_query():
    _seed(3, fingerprint="fp-query")
    with session_scope() as db:
        archive_alerts(db, now=NOW, retention=0)
    with session_scope() as db:
        rows = query_archive(db, fingerprint="fp-query", limit=10)
    assert len(rows) == 3
    assert all(row.fingerprint == "fp-query" for row in rows)


def test_alert_archive_retention_policy():
    _seed(2)
    with session_scope() as db:
        for recent in db.scalars(select(AlertEventRow)):
            recent.created_at = NOW - timedelta(days=10)
    with session_scope() as db:
        result = archive_alerts(db, now=NOW, retention=30)
    assert result["archived"] == 0  # 未到保留期，不归档


def test_alert_archive_migration():
    with session_scope() as db:
        stats = archive_stats(db)
    assert stats["total"] >= 0 and stats["invalid"] == 0


def test_alert_archive_verify_detects_tampering():
    _seed(1)
    with session_scope() as db:
        archive_alerts(db, now=NOW, retention=0, batch_id="tamper")
        row = db.scalars(select(AlertArchive)).first()
        assert verify_archive(db, row.event_id)
        row.message = "modified"
        db.flush()
        assert not verify_archive(db, row.event_id)
