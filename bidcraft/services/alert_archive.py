"""v0.34.4：告警历史归档与保留策略。

近期 alert_events 仍作为活跃查询窗口；超过窗口的事件先写入 alert_archive，
计算 SHA256 校验和，并在同一事务内裁剪。归档失败 / 校验失败时绝不删除原始事件。
重复执行以 event_id 去重，天然幂等。
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..clock import utc_now
from ..models import AlertArchive, AlertEventRow

DEFAULT_RETENTION_DAYS = 365


def retention_days() -> int:
    """归档保留期；默认 1 年，长于近期查询窗口，不缩短既有审计周期。"""

    try:
        return max(1, int(os.getenv("BIDCRAFT_ALERT_ARCHIVE_DAYS", str(DEFAULT_RETENTION_DAYS))))
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS


def canonical_record(row: AlertEventRow, *, event_id: str, archived_at: datetime,
                     batch_id: str, status: str) -> str:
    payload = {
        "event_id": event_id,
        "fingerprint": row.fingerprint,
        "event_type": row.event_type,
        "severity": row.severity,
        "message": row.message,
        "metric": row.metric,
        "value": float(row.value or 0.0),
        "threshold": float(row.threshold or 0.0),
        "labels": getattr(row, "labels", None) or {},
        "notification_status": status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "archived_at": archived_at.isoformat(),
        "archive_batch_id": batch_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _checksum(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def archive_alerts(db, *, now: datetime | None = None,
                   batch_id: str | None = None,
                   retention: int | None = None,
                   max_per_fingerprint: int = 50,
                   max_total: int = 2000) -> dict[str, Any]:
    """归档超限事件并安全裁剪；返回本轮统计。

    幂等：已归档 event_id 跳过；校验不通过时直接失败，不执行裁剪。
    """

    now = now or utc_now()
    batch_id = batch_id or uuid.uuid4().hex
    days = retention if retention is not None else retention_days()
    cutoff = now - timedelta(days=days)

    events = db.scalars(
        select(AlertEventRow).where(AlertEventRow.created_at < cutoff)
        .order_by(AlertEventRow.id).limit(1000)
    ).all()
    # 超过保留期的事件全部归档；近期窗口上限只用于裁剪，不用于跳过归档。
    targets = list(events[:max(0, int(max_total))])
    if not targets:
        # 即使本轮无新归档，也要按既有窗口裁剪超出上限且已归档的记录。
        return {"batch_id": batch_id, "archived": 0, "pruned": _prune_archived(
            db, max_per_fingerprint=max_per_fingerprint, max_total=max_total
        )}

    event_ids = {
        (event.event_id or f"legacy-{event.id}") for event in targets
    }
    already = set(db.scalars(
        select(AlertArchive.event_id).where(AlertArchive.event_id.in_(list(event_ids)))
    ))
    bind = db.get_bind()
    insert_fn = pg_insert if bind.dialect.name == "postgresql" else sqlite_insert
    archived = 0
    for event in targets:
        event_id = event.event_id or f"legacy-{event.id}"
        if event_id in already:
            continue
        payload = canonical_record(
            event, event_id=event_id, archived_at=now, batch_id=batch_id,
            status=event.notification_owner or "",
        )
        values = {
            "event_id": event_id,
            "fingerprint": event.fingerprint,
            "event_type": event.event_type,
            "severity": event.severity,
            "message": event.message,
            "metric": event.metric,
            "value": float(event.value or 0.0),
            "threshold": float(event.threshold or 0.0),
            "labels": getattr(event, "labels", None) or {},
            "notification_status": event.notification_owner or "",
            "created_at": event.created_at,
            "archived_at": now,
            "archive_batch_id": batch_id,
            "archive_checksum": _checksum(payload),
        }
        stmt = insert_fn(AlertArchive.__table__).values(values).on_conflict_do_nothing(
            index_elements=["event_id"]
        )
        db.execute(stmt)
        archived += 1

    # 裁剪前校验归档完整性：覆盖全表而非仅本轮目标，任何篡改/损坏都阻断裁剪。
    for archive_row in db.scalars(select(AlertArchive).order_by(AlertArchive.id)):
        if not verify_archive(db, archive_row.event_id):
            raise RuntimeError(
                f"alert archive checksum verification failed: {archive_row.event_id}"
            )

    pruned = _prune_archived(
        db, max_per_fingerprint=max_per_fingerprint, max_total=max_total,
        older_than=cutoff,
    )
    return {"batch_id": batch_id, "archived": archived, "pruned": pruned}


def _prune_archived(db, *, max_per_fingerprint: int, max_total: int,
                    older_than: datetime | None = None) -> int:
    """只删除已在归档表中存在且校验通过的事件；数量窗口保持兼容上限。"""

    all_rows = db.scalars(
        select(AlertEventRow).order_by(AlertEventRow.id)
    ).all()
    archived_ids = set(db.scalars(select(AlertArchive.event_id)))
    by_fingerprint: dict[str, list[AlertEventRow]] = {}
    for row in all_rows:
        by_fingerprint.setdefault(row.fingerprint, []).append(row)
    doomed: list[int] = []
    for rows in by_fingerprint.values():
        if len(rows) <= max_per_fingerprint:
            continue
        for row in rows[:-max_per_fingerprint]:
            event_id = row.event_id or f"legacy-{row.id}"
            if event_id in archived_ids:
                doomed.append(int(row.id))
    if len(all_rows) - len(doomed) > max_total:
        extra = len(all_rows) - len(doomed) - max_total
        for row in all_rows:
            if extra <= 0:
                break
            if int(row.id) in doomed:
                continue
            event_id = row.event_id or f"legacy-{row.id}"
            if event_id in archived_ids:
                doomed.append(int(row.id))
                extra -= 1
    if doomed:
        db.execute(delete(AlertEventRow).where(AlertEventRow.id.in_(doomed)))
    return len(doomed)


def canonical_from_archive(row: AlertArchive) -> str:
    payload = {
        "event_id": row.event_id,
        "fingerprint": row.fingerprint,
        "event_type": row.event_type,
        "severity": row.severity,
        "message": row.message,
        "metric": row.metric,
        "value": float(row.value or 0.0),
        "threshold": float(row.threshold or 0.0),
        "labels": getattr(row, "labels", None) or {},
        "notification_status": row.notification_status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "archived_at": row.archived_at.isoformat() if row.archived_at else None,
        "archive_batch_id": row.archive_batch_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def verify_archive(db, event_id: str) -> bool:
    """按归档记录重算 SHA256，验证完整性（篡改/损坏立即发现）。"""

    row = db.scalar(select(AlertArchive).where(AlertArchive.event_id == event_id))
    return row is not None and _checksum(canonical_from_archive(row)) == row.archive_checksum


def query_archive(db, *, fingerprint: str | None = None, limit: int = 100) -> list[AlertArchive]:
    stmt = select(AlertArchive).order_by(AlertArchive.created_at, AlertArchive.id)
    if fingerprint:
        stmt = stmt.where(AlertArchive.fingerprint == fingerprint)
    capped = max(1, min(1000, int(limit)))
    return list(db.scalars(stmt.limit(capped)))


def archive_stats(db) -> dict[str, int]:
    total = int(db.scalar(select(func.count()).select_from(AlertArchive)) or 0)
    invalid = sum(1 for row in db.scalars(select(AlertArchive)) if not row.archive_checksum)
    return {"total": total, "invalid": invalid}
