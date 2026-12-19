"""质量问题整改闭环：指派 / 期限 / 整改证据 / 历史留痕（v0.35.0 P0-03）。

所有写入都以 ``QualityReport.project_id`` 为归属范围；跨项目 finding 与不存在
完全等价（返回 ``None`` / 抛 404）。历史 ``QualityFinding.history`` 为
append-only 列表，每条形如 ``{at, by, action, from, to, note, ...}``；旧 finding
行的 ``history`` 为 NULL 时按空列表读取。
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..audit import record_audit
from ..config import settings
from ..models import Project, ProjectMember, QualityFinding, User
from .report import finding_for_project

#: 单个整改证据文件大小上限（与普通上传同量级，避免把项目目录写爆）。
MAX_EVIDENCE_BYTES = 20 * 1024 * 1024
#: 允许的整改证据扩展名（截图/证书/整改说明/扫描件）。
EVIDENCE_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".bmp",
        ".webp",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".txt",
        ".md",
        ".zip",
    }
)


class RemediationError(Exception):
    """整改闭环业务错误；``status`` 沿用 HTTP 语义。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _now_iso() -> str:
    return clock.iso_beijing(clock.utc_now()) or ""


def _safe_name(name: str | None, fallback: str = "evidence.bin") -> str:
    value = Path((name or "").replace("\\", "/")).name.strip()
    if not value or value in {".", ".."}:
        return fallback
    # 去掉控制字符与路径分隔符，保留中文/字母数字/常见标点。
    cleaned = "".join(ch for ch in value if ch.isprintable() and ch not in '/\\:*?"<>|')
    return cleaned[:120] or fallback


def finding_history(row: QualityFinding) -> list[dict[str, Any]]:
    value = row.history
    return list(value) if isinstance(value, list) else []


def append_history(row: QualityFinding, entry: dict[str, Any]) -> None:
    """把一条整改历史追加到 finding（JSON 列需整体赋值才能触发变更追踪）。"""

    row.history = [*finding_history(row), entry]


def is_overdue(row: QualityFinding) -> bool:
    """未处置且已过整改期限的问题视为逾期（只对 open 生效）。"""

    if row.status != "open" or row.due_at is None:
        return False
    due = row.due_at
    if due.tzinfo is not None:
        due = due.astimezone(UTC).replace(tzinfo=None)
    return due < clock.utc_now()


def parse_due_at(value: Any) -> datetime | None:
    """解析整改期限：支持 ``YYYY-MM-DD`` 与 ISO 时间，统一存 naive UTC。"""

    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise RemediationError(400, "整改期限格式不正确，应为 YYYY-MM-DD 或 ISO 时间") from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _resolve_assignee(
    db: Session, project: Project, assignee: str
) -> tuple[User, str]:
    """解析被指派人：必须是项目 owner 或项目成员（不能指派给外部用户）。"""

    key = (assignee or "").strip()
    if not key:
        raise RemediationError(400, "必须指定整改负责人")
    user = db.scalar(
        select(User).where((User.id == key) | (User.username == key))
    ) or db.scalar(select(User).where(User.display_name == key))
    if user is None:
        raise RemediationError(404, "被指派用户不存在")
    is_owner = project.owner_id == user.id
    is_member = (
        db.scalar(
            select(ProjectMember.id).where(
                ProjectMember.project_id == project.id,
                ProjectMember.user_id == user.id,
            )
        )
        is not None
    )
    if not (is_owner or is_member):
        raise RemediationError(400, "只能指派给项目成员")
    return user, ("owner" if is_owner else "member")


def assign_finding(
    db: Session,
    *,
    project: Project,
    finding_id: str,
    assignee: str,
    due_at: Any = None,
    note: str = "",
    actor: str = "system",
) -> QualityFinding | None:
    """指派整改负责人并设置整改期限；写历史与审计。"""

    found = finding_for_project(db, finding_id, project.id)
    if found is None:
        return None
    row, report = found
    user, member_role = _resolve_assignee(db, project, assignee)
    due = parse_due_at(due_at)
    previous = row.assignee_id
    previous_due = row.due_at
    row.assignee_id = user.id
    row.due_at = due
    append_history(
        row,
        {
            "at": _now_iso(),
            "by": actor,
            "action": "assign",
            "from": previous or "",
            "to": user.id,
            "assignee_id": user.id,
            "assignee_name": user.display_name or user.username,
            "due_at": clock.iso_beijing(due),
            "note": (note or "").strip(),
        },
    )
    db.flush()
    record_audit(
        db,
        report.project_id,
        "quality.finding_assign",
        {
            "finding_id": finding_id,
            "report_id": report.id,
            "assignee_id": user.id,
            "assignee_name": user.display_name or user.username,
            "assignee_role": member_role,
            "previous_assignee_id": previous or "",
            "due_at": clock.iso_beijing(due),
            "previous_due_at": clock.iso_beijing(previous_due),
            "note": (note or "").strip(),
        },
        actor={"username": actor},
    )
    return row


def _evidence_dir(project_id: str, finding_id: str) -> Path:
    root = (settings.project_dir(project_id) / "finding-evidence" / finding_id).resolve()
    base = settings.project_dir(project_id).resolve()
    if base not in root.parents and root != base:
        raise RemediationError(400, "非法的证据存储路径")
    root.mkdir(parents=True, exist_ok=True)
    return root


def add_finding_evidence(
    db: Session,
    *,
    project: Project,
    finding_id: str,
    filename: str,
    data: bytes,
    actor: str = "system",
) -> dict[str, Any] | None:
    """保存整改证据文件（原子落盘 + sha256）；写 finding 历史与审计。"""

    found = finding_for_project(db, finding_id, project.id)
    if found is None:
        return None
    row, report = found
    if not data:
        raise RemediationError(400, "证据文件不能为空")
    if len(data) > MAX_EVIDENCE_BYTES:
        raise RemediationError(413, "证据文件不能超过 20MB")
    safe = _safe_name(filename)
    suffix = Path(safe).suffix.lower()
    if suffix not in EVIDENCE_EXTENSIONS:
        raise RemediationError(
            400,
            "证据文件仅支持 PDF/图片/Word/Excel/TXT/MD/ZIP 格式",
        )
    digest = hashlib.sha256(data).hexdigest()
    directory = _evidence_dir(project.id, finding_id)
    stored_name = f"{uuid.uuid4().hex[:12]}-{safe}"
    target = directory / stored_name
    tmp = directory / f".{stored_name}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    mime = mimetypes.guess_type(safe)[0] or "application/octet-stream"
    entry = {
        "id": uuid.uuid4().hex,
        "filename": safe,
        "stored_name": stored_name,
        "size": len(data),
        "sha256": digest,
        "mime": mime,
        "uploaded_by": actor,
        "uploaded_at": _now_iso(),
    }
    existing = list(row.evidence_files) if isinstance(row.evidence_files, list) else []
    try:
        row.evidence_files = [*existing, entry]
        append_history(
            row,
            {
                "at": entry["uploaded_at"],
                "by": actor,
                "action": "evidence",
                "filename": safe,
                "sha256": digest,
                "size": len(data),
                "note": "",
            },
        )
        db.flush()
        record_audit(
            db,
            report.project_id,
            "quality.finding_evidence",
            {
                "finding_id": finding_id,
                "report_id": report.id,
                "filename": safe,
                "size": len(data),
                "sha256": digest,
                "evidence_count": len(row.evidence_files),
            },
            actor={"username": actor},
        )
    except Exception:
        # 数据库写入失败时清理已落盘文件，避免孤儿文件。
        target.unlink(missing_ok=True)
        raise
    return entry


def evidence_file(
    db: Session, *, project_id: str, finding_id: str, stored_name: str
) -> tuple[Path, dict[str, Any]] | None:
    """按 stored_name 定位整改证据文件（只在 finding 登记列表内查找）。"""

    found = finding_for_project(db, finding_id, project_id)
    if found is None:
        return None
    row, _report = found
    files = row.evidence_files if isinstance(row.evidence_files, list) else []
    entry = next(
        (item for item in files if isinstance(item, dict) and item.get("stored_name") == stored_name),
        None,
    )
    if entry is None:
        return None
    directory = _evidence_dir(project_id, finding_id).resolve()
    path = (directory / Path(stored_name).name).resolve()
    if directory not in path.parents or not path.is_file():
        return None
    return path, entry


def finding_detail(
    db: Session, row: QualityFinding
) -> dict[str, Any]:
    """补齐 find 详情里的负责人用户名与历史。"""

    from .report import finding_payload

    payload = finding_payload(row)
    payload["history"] = finding_history(row)
    payload["overdue"] = is_overdue(row)
    if row.assignee_id:
        user = db.get(User, row.assignee_id)
        payload["assignee_name"] = (
            (user.display_name or user.username) if user is not None else ""
        )
        payload["assignee_username"] = user.username if user is not None else ""
    else:
        payload["assignee_name"] = ""
        payload["assignee_username"] = ""
    return payload


__all__ = [
    "EVIDENCE_EXTENSIONS",
    "MAX_EVIDENCE_BYTES",
    "RemediationError",
    "add_finding_evidence",
    "append_history",
    "assign_finding",
    "evidence_file",
    "finding_detail",
    "finding_history",
    "is_overdue",
    "parse_due_at",
]
