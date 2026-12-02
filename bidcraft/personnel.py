"""投标人员台账：校验、CRUD 与素材元数据要求。

人员是资格自查与素材登记的共同基础：同一名人员既有职务/注册专业，也有
证书号、社保缴纳月份和在建锁定状态。本模块只做 owner 私有的结构化台账，
不联网核验证书，也不推断在建状态。
"""

from __future__ import annotations

import hashlib
import mimetypes
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import or_, select

from . import material_policy
from .models import Personnel, utcnow
from .pipeline import defer_unlink, stage_file, validate_declared_type
from .qualifications import (
    DuplicateRecord,
    _as_datetime,
    _iso_date,
    evidence_dir,
    normalize_cert_no,
    normalize_text,
)

MAX_NAME = 80
MAX_TITLE = 80
MAX_SPECIALTY = 80
MAX_CERT_NAME = 120
MAX_ISSUER = 120
MAX_CERT_NO = 80
MAX_NOTE = 200
SOCIAL_MIN = 0
SOCIAL_MAX = 600
EVIDENCE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".pdf", ".webp"})
MAX_EVIDENCE_BYTES = 10 * 1024 * 1024


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.replace(microsecond=0).isoformat()


def _user_id(value) -> str:
    if isinstance(value, dict):
        raw = value.get("id")
    else:
        raw = getattr(value, "id", None)
    return str(raw or "")


def person_payload(row: Personnel) -> dict:
    """Flatten one personnel row for the API/SPA."""

    evidence = [
        entry
        for entry in (row.evidence or [])
        if isinstance(entry, dict) and entry.get("filename")
    ]
    return {
        "id": row.id,
        "name": row.name or "",
        "title": row.title or "",
        "specialty": row.specialty or "",
        "cert_name": row.cert_name or "",
        "cert_no": row.cert_no or "",
        "issuer": row.issuer or "",
        "valid_from": _iso_date(row.valid_from),
        "valid_to": _iso_date(row.valid_to),
        "social_months": int(row.social_months or 0),
        "locked": bool(row.locked),
        "note": row.note or "",
        "evidence": evidence,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


#: 契约里的短名别名。
payload = person_payload


def enterprise_person_payload(row: Personnel) -> dict:
    """企业视图：在既有 payload 上补共享标记，不改动 ``person_payload``。"""

    return {
        **person_payload(row),
        "enterprise_id": row.enterprise_id or None,
        "shared": bool(row.enterprise_id),
    }


def policies() -> dict:
    """素材元数据对 ``personnel`` 的要求字段（复用默认策略）。"""

    spec = material_policy.DEFAULT_POLICY.get("personnel", {})
    return {
        "label": str(spec.get("label") or ""),
        "required": list(spec.get("required") or []),
        "hint": str(spec.get("hint") or ""),
    }


def _check_text(value, label: str, limit: int) -> str:
    text = str(value if value is not None else "").strip()
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 字")
    return text


def _check_social_months(value) -> int:
    if isinstance(value, bool):
        raise ValueError("社保缴纳月份必须为整数")  # noqa: TRY004 - API 统一转 400
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("社保缴纳月份必须为整数")
        value = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError("社保缴纳月份必须为整数") from exc
    elif not isinstance(value, int):
        raise ValueError("社保缴纳月份必须为整数")  # noqa: TRY004 - API 统一转 400
    if value < SOCIAL_MIN or value > SOCIAL_MAX:
        raise ValueError(f"社保缴纳月份应在 {SOCIAL_MIN}–{SOCIAL_MAX} 之间")
    return value


def _check_locked(value) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError("在建锁定必须为布尔值")


def _values(data: dict, *, existing: Personnel | None) -> dict:
    """Validate a create/update payload and return column values to assign."""

    values: dict = {}
    if existing is None or "name" in data:
        name = _check_text(data.get("name"), "姓名", MAX_NAME)
        if not name:
            raise ValueError("姓名不能为空")
        values["name"] = name
    for field, label, limit in (
        ("title", "职务", MAX_TITLE),
        ("specialty", "注册专业", MAX_SPECIALTY),
        ("cert_name", "证书名称", MAX_CERT_NAME),
        ("cert_no", "证书号", MAX_CERT_NO),
        ("issuer", "发证机关", MAX_ISSUER),
        ("note", "备注", MAX_NOTE),
    ):
        if field in data:
            values[field] = _check_text(data.get(field), label, limit)
    for field in ("valid_from", "valid_to"):
        if field in data:
            values[field] = _as_datetime(data.get(field))
    start = values.get("valid_from", existing.valid_from if existing else None)
    end = values.get("valid_to", existing.valid_to if existing else None)
    if start is not None and end is not None and end < start:
        raise ValueError("到期日不能早于起始日")
    if "social_months" in data:
        values["social_months"] = _check_social_months(data.get("social_months"))
    if "locked" in data:
        values["locked"] = _check_locked(data.get("locked"))
    return values


def _check_duplicate(
    db,
    *,
    owner_id: str,
    enterprise_id: str | None,
    cert_no,
    name,
    exclude_id: str | None = None,
) -> None:
    """同 scope 内按证书号（或姓名）硬拦截重复人员证书。"""

    if enterprise_id:
        stmt = select(Personnel).where(Personnel.enterprise_id == enterprise_id)
    else:
        stmt = select(Personnel).where(
            Personnel.owner_id == owner_id,
            Personnel.enterprise_id.is_(None),
        )
    wanted_cert = normalize_cert_no(cert_no)
    wanted_name = normalize_text(name)
    for row in db.scalars(stmt):
        if exclude_id and row.id == exclude_id:
            continue
        if wanted_cert:
            if normalize_cert_no(row.cert_no) == wanted_cert:
                raise DuplicateRecord(row.id, "cert_no")
            continue
        if normalize_text(row.name) == wanted_name:
            raise DuplicateRecord(row.id, "name_holder")


def list_personnel(db, owner_id, *, enterprise_id: str | None = None) -> list[Personnel]:
    """Owner-scoped list ordered by ``name`` ascending.

    ``enterprise_id`` 传入时走企业共享视图；默认保持 owner 私有语义不变。
    """

    if enterprise_id:
        return list_enterprise_personnel(db, owner_id, enterprise_id)
    uid = _user_id(owner_id) if not isinstance(owner_id, str) else str(owner_id)
    stmt = select(Personnel).where(Personnel.owner_id == uid).order_by(
        Personnel.name.asc(), Personnel.created_at.asc()
    )
    return list(db.scalars(stmt))


def _accessible_enterprises(db, user) -> set[str]:
    from .enterprise.assets import accessible_enterprise_ids

    return set(accessible_enterprise_ids(db, user))


def _require_shared_owner(db, user, enterprise_id: str) -> str:
    from .enterprise.assets import get_owned_enterprise

    return get_owned_enterprise(db, user, enterprise_id).id


def list_enterprise_personnel(
    db, user, enterprise_id: str = ""
) -> list[Personnel]:
    """Enterprise-shared personnel visible to one member."""

    eids = _accessible_enterprises(db, user)
    if enterprise_id:
        if str(enterprise_id) not in eids:
            raise LookupError("企业不存在或无权访问")
        scoped = {str(enterprise_id)}
    else:
        scoped = eids
    if not scoped:
        return []
    return list(
        db.scalars(
            select(Personnel)
            .where(Personnel.enterprise_id.in_(scoped))
            .order_by(Personnel.name.asc(), Personnel.created_at.asc())
        )
    )


#: 「企业视图」的短名别名。
list_shared_personnel = list_enterprise_personnel


def list_visible_personnel(db, user, enterprise_id: str = "") -> list[Personnel]:
    """Owner-private personnel + enterprise-shared rows visible to the caller."""

    eids = _accessible_enterprises(db, user)
    if enterprise_id:
        if str(enterprise_id) not in eids:
            raise LookupError("企业不存在或无权访问")
        scoped = {str(enterprise_id)}
    else:
        scoped = eids
    conditions = [Personnel.owner_id == _user_id(user)]
    if scoped:
        conditions.append(Personnel.enterprise_id.in_(scoped))
    return list(
        db.scalars(
            select(Personnel)
            .where(or_(*conditions))
            .order_by(Personnel.name.asc(), Personnel.created_at.asc())
        )
    )


def find_visible_personnel(db, user, person_id: str) -> Personnel:
    row = db.get(Personnel, str(person_id or ""))
    if row is None:
        raise LookupError("人员不存在")
    if row.owner_id == _user_id(user):
        return row
    if row.enterprise_id and row.enterprise_id in _accessible_enterprises(db, user):
        return row
    raise LookupError("人员不存在")


def find_personnel(db, owner_id, person_id: str) -> Personnel:
    uid = _user_id(owner_id) if not isinstance(owner_id, str) else str(owner_id)
    row = db.get(Personnel, str(person_id or ""))
    if row is None or row.owner_id != uid:
        raise LookupError("人员不存在")
    return row


#: ``find_personnel`` 的短名别名。
get_personnel = find_personnel


def create_personnel(db, owner_id, data: dict, *, enterprise_id: str | None = None) -> Personnel:
    uid = _user_id(owner_id) if not isinstance(owner_id, str) else str(owner_id)
    payload = dict(data or {})
    eid = payload.pop("enterprise_id", None)
    if enterprise_id:
        eid = enterprise_id
    if eid:
        from .enterprise.assets import get_owned_enterprise

        eid = get_owned_enterprise(db, {"id": uid}, str(eid)).id
    values = _values(payload, existing=None)
    _check_duplicate(
        db,
        owner_id=uid,
        enterprise_id=eid or None,
        cert_no=values.get("cert_no", ""),
        name=values.get("name", ""),
    )
    row = Personnel(owner_id=uid, enterprise_id=eid or None, **values)
    db.add(row)
    db.flush()
    return row


def create_enterprise_personnel(
    db, user, enterprise_id: str, data: dict
) -> Personnel:
    """Owner-only: register a person shared inside one enterprise."""

    eid = _require_shared_owner(db, user, enterprise_id)
    values = _values(data, existing=None)
    _check_duplicate(
        db,
        owner_id=_user_id(user),
        enterprise_id=eid,
        cert_no=values.get("cert_no", ""),
        name=values.get("name", ""),
    )
    row = Personnel(owner_id=_user_id(user), enterprise_id=eid, **values)
    db.add(row)
    db.flush()
    return row


def update_enterprise_personnel(
    db, user, person_id: str, data: dict
) -> Personnel:
    row = find_visible_personnel(db, user, person_id)
    if not row.enterprise_id:
        raise LookupError("人员不存在")
    _require_shared_owner(db, user, row.enterprise_id)
    payload = dict(data or {})
    payload.pop("enterprise_id", None)
    values = _values(payload, existing=row)
    _check_duplicate(
        db,
        owner_id=row.owner_id,
        enterprise_id=row.enterprise_id,
        cert_no=values.get("cert_no", row.cert_no),
        name=values.get("name", row.name),
        exclude_id=row.id,
    )
    for field, value in values.items():
        setattr(row, field, value)
    db.flush()
    return row


def delete_enterprise_personnel(db, user, person_id: str) -> Personnel:
    row = find_visible_personnel(db, user, person_id)
    if not row.enterprise_id:
        raise LookupError("人员不存在")
    _require_shared_owner(db, user, row.enterprise_id)
    db.delete(row)
    db.flush()
    return row


def update_personnel(db, owner_id, person_id: str, data: dict) -> Personnel:
    row = find_personnel(db, owner_id, person_id)
    payload = dict(data or {})
    target_eid = row.enterprise_id
    if "enterprise_id" in payload:
        eid = payload.pop("enterprise_id")
        if eid:
            target_eid = _require_shared_owner(db, {"id": row.owner_id}, str(eid))
        else:
            target_eid = None
    values = _values(payload, existing=row)
    _check_duplicate(
        db,
        owner_id=row.owner_id,
        enterprise_id=target_eid,
        cert_no=values.get("cert_no", row.cert_no),
        name=values.get("name", row.name),
        exclude_id=row.id,
    )
    row.enterprise_id = target_eid
    for field, value in values.items():
        setattr(row, field, value)
    db.flush()
    return row


def delete_personnel(db, owner_id, person_id: str) -> Personnel:
    row = find_personnel(db, owner_id, person_id)
    db.delete(row)
    db.flush()
    return row


def _safe_filename(filename: str | None) -> str:
    value = Path((filename or "").replace("\\", "/")).name.strip()
    if not value or value in {".", ".."}:
        raise ValueError("文件名不能为空")
    return value


def _unique_path(root: Path, filename: str) -> Path:
    target = root / filename
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    for index in range(1, 1000):
        candidate = root / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise ValueError("同名文件过多，请先删除旧文件")


def add_evidence(db, row: Personnel, filename: str | None, content: bytes) -> dict:
    """Store one personnel certificate and append it to ``row.evidence``."""

    name = _safe_filename(filename)
    suffix = Path(name).suffix.lower()
    if suffix not in EVIDENCE_SUFFIXES:
        raise ValueError("证据仅支持 PNG/JPG/JPEG/WEBP/PDF 格式")
    data = content or b""
    if not data:
        raise ValueError("证据文件不能为空")
    if len(data) > MAX_EVIDENCE_BYTES:
        raise ValueError("证据文件不能超过 10MB")
    validate_declared_type(data, suffix, allow_text_fallback=True)

    digest = hashlib.sha256(data).hexdigest()
    for entry in row.evidence or []:
        if isinstance(entry, dict) and str(entry.get("sha256") or "") == digest:
            raise DuplicateRecord(row.id, "evidence_sha256")

    root = evidence_dir(row.owner_id)
    target = _unique_path(root, name)
    staged = stage_file(db, target, data)
    entry = {
        "filename": target.name,
        "path": str(target),
        "size": len(data),
        "mime": mimetypes.guess_type(name)[0] or "",
        "sha256": staged,
        "uploaded_at": _iso(utcnow()),
    }
    row.evidence = list(row.evidence or []) + [entry]
    db.flush()
    return entry


def evidence_path(db, row: Personnel, filename: str) -> Path:
    """Resolve one personnel evidence file, rejecting unknown names/escapes."""

    name = Path(str(filename or "").replace("\\", "/")).name
    known = {
        str(entry.get("filename"))
        for entry in (row.evidence or [])
        if isinstance(entry, dict)
    }
    if not name or name not in known:
        raise LookupError("证据文件不存在")
    root = evidence_dir(row.owner_id).resolve()
    target = (root / name).resolve()
    if root not in target.parents or not target.is_file():
        raise LookupError("证据文件不存在")
    entry = next(
        (
            item
            for item in (row.evidence or [])
            if isinstance(item, dict) and str(item.get("filename")) == name
        ),
        None,
    )
    expected = str((entry or {}).get("sha256") or "")
    if expected and hashlib.sha256(target.read_bytes()).hexdigest() != expected:
        raise LookupError("证据文件校验失败")
    return target


def delete_evidence(db, row: Personnel, filename: str) -> str:
    """Remove one personnel evidence entry and its file."""

    name = Path(str(filename or "").replace("\\", "/")).name
    items = list(row.evidence or [])
    known = {
        str(entry.get("filename"))
        for entry in items
        if isinstance(entry, dict)
    }
    if not name or name not in known:
        raise LookupError("证据文件不存在")
    root = evidence_dir(row.owner_id).resolve()
    target = (root / name).resolve()
    if root not in target.parents:
        raise LookupError("证据文件不存在")
    defer_unlink(db, target)
    row.evidence = [
        entry
        for entry in items
        if not (isinstance(entry, dict) and entry.get("filename") == name)
    ]
    db.flush()
    return name
