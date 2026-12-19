"""企业智能模板中心（v0.35.0 P1-02）。

模板是受控资产：个人（仅创建人）/ 企业（成员可见，owner 管理）/ 平台（受控
扩展位，仅超管可写）。每个模板有元数据（名称、行业类型、工程类别、招标类型、
地区、适用评分方法、来源、版本、创建人、审核状态、适用范围、使用次数）、
版本链（每次上传新版本追加，不覆盖旧版本）与审核发布状态机。

核心约定：

* 上传必须通过 ``documents.template_parser.validate_template`` 与 ZIP 安全校验
  （宏 / 嵌入对象 / 路径穿越 / 解压炸弹一律拒绝），并重新计算 SHA256；
* 企业作用域严格隔离：非成员得到 ``LookupError``（→404），不泄露存在性；
* 企业模板的写操作需企业 owner 权限（``assets.get_owned_enterprise``）；
* 新版本不会自动改动已有项目：实例化在新项目 ``meta["template_source"]``
  记录模板与版本引用（可追溯），之后模板升级不影响已创建项目；
* 使用次数 ``use_count`` 仅在成功实例化时 +1，并写审计；
* 智能匹配 ``match_templates`` 读项目画像（规则包 / 台账 / 评分项 / profile /
  特性）按维度打分并返回依据，不只按名称关键词。
"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from .. import clock
from ..config import settings
from ..documents.template_parser import parse_docx_template, validate_template
from ..duplicate import duplicate_project
from ..models import (
    BidTemplate,
    BidTemplateVersion,
    Enterprise,
    Project,
    ScoringItem,
    User,
)
from ..parsing.loader import OversizedUploadError
from ..rules.loader import load_package
from . import assets

#: 模板上传白名单与大小上限。
TEMPLATE_SUFFIXES = frozenset({".docx"})
MAX_TEMPLATE_BYTES = 20 * 1024 * 1024
#: 可解压体积上限（按更严格的值取小），防解压炸弹。
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
#: ZIP 内不允许出现的高风险部件（宏 / 嵌入可执行 / ActiveX / 外部模板）。
_FORBIDDEN_PARTS: tuple[tuple[str, str], ...] = (
    ("vbaProject", "模板包含宏（vbaProject），已拒绝"),
    ("word/vbaData", "模板包含宏数据，已拒绝"),
    ("activeX", "模板包含 ActiveX 控件，已拒绝"),
    ("embeddings/", "模板包含嵌入对象（embeddings），已拒绝"),
    ("attachedTemplate", "模板包含外部模板链接，已拒绝"),
    ("w:altChunk", "模板包含外部内容块（altChunk），已拒绝"),
)

SCOPES = ("personal", "enterprise", "platform")
DRAFT = "draft"
PENDING = "pending"
APPROVED = "approved"
PUBLISHED = "published"
REJECTED = "rejected"
ARCHIVED = "archived"
STATES = (DRAFT, PENDING, APPROVED, PUBLISHED, REJECTED, ARCHIVED)

#: 审核发布状态机：draft → pending → approved/rejected/draft；
#: approved → published/rejected；published → archived；任意可撤回/归档。
VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    DRAFT: frozenset({PENDING, ARCHIVED}),
    PENDING: frozenset({APPROVED, REJECTED, DRAFT}),
    APPROVED: frozenset({PUBLISHED, REJECTED}),
    PUBLISHED: frozenset({ARCHIVED}),
    REJECTED: frozenset({DRAFT}),
    ARCHIVED: frozenset({DRAFT}),
}
_DECISION_ALIASES = {
    "submit": PENDING,
    "submit_review": PENDING,
    "for_review": PENDING,
    "approve": APPROVED,
    "publish": PUBLISHED,
    "reject": REJECTED,
    "archive": ARCHIVED,
    "reopen": DRAFT,
    "draft": DRAFT,
    "withdraw": DRAFT,
}

#: 匹配维度权重（行业最重，其次工程类别 / 评分方法 / 招标类型 / 地区）。
DIMENSION_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("industry", 3.0),
    ("category", 2.5),
    ("scoring_method", 2.0),
    ("tender_type", 1.5),
    ("region", 1.2),
    ("features", 1.5),
    ("requirements", 1.5),
)
DIMENSION_LABELS: dict[str, str] = {
    "industry": "行业类型",
    "category": "工程类别",
    "scoring_method": "评分方法",
    "tender_type": "招标类型",
    "region": "地区",
    "features": "项目特征",
    "requirements": "技术/服务要求",
}
#: 评分 / 招标类型 / 地区的可识别写法（中文标签 → 归一化 code）。
_SCORING_METHODS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("comprehensive", ("综合评分", "综合评估", "综合打分", "综合评分法")),
    ("lowest_price", ("最低评标价", "最低价", "经评审的最低", "最低投标价", "低价")),
    ("reviewed", ("评审最低", "合理低价", "性价比", "二次平均", "基准价")),
)
_TENDER_TYPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("public", ("公开招标", "公开")),
    ("invited", ("邀请招标", "邀请")),
    ("consult", ("竞争性磋商", "磋商", "竞争性谈判", "谈判")),
    ("single", ("单一来源", "询价", "其他方式")),
)
_REGIONS: tuple[str, ...] = (
    "北京", "上海", "天津", "重庆", "广东", "江苏", "浙江", "山东", "河南", "河北",
    "湖北", "湖南", "四川", "福建", "安徽", "陕西", "辽宁", "吉林", "黑龙江", "江西",
    "山西", "云南", "贵州", "广西", "海南", "甘肃", "内蒙古", "新疆", "宁夏", "青海",
    "西藏", "深圳", "广州", "成都", "武汉", "杭州", "南京", "苏州", "西安",
)
_PUNCT = re.compile(r"[\s\-—_/\\,，。；;：:、（）()【】\[\]{}<>《》'\"“”‘’]+")


class TemplateError(ValueError):
    """模板输入不合法（文件类型/体积/内容校验/状态跃迁等）。"""


# ------------------------------------------------------------------ 基础工具


def _uid(user) -> str:
    if isinstance(user, str):
        return user
    if isinstance(user, dict):
        return str(user.get("id") or "")
    return str(getattr(user, "id", None) or "")


def _role(user) -> str:
    if isinstance(user, dict):
        return str(user.get("role") or "")
    return str(getattr(user, "role", "") or "")


def _actor(user) -> dict[str, Any]:
    if isinstance(user, dict):
        return {
            "id": user.get("id"),
            "username": user.get("username") or "system",
            "display_name": user.get("display_name") or user.get("username") or "system",
        }
    if user is None:
        return {"id": None, "username": "system", "display_name": "system"}
    return {
        "id": getattr(user, "id", None),
        "username": getattr(user, "username", None) or "system",
        "display_name": getattr(user, "display_name", None)
        or getattr(user, "username", None)
        or "system",
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.replace(microsecond=0).isoformat()


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _norm(value: Any) -> str:
    return _PUNCT.sub("", str(value or "").lower())


def _template_root() -> Path:
    return Path(settings.home) / "templates"


def _template_dir(template_id: str) -> Path:
    safe = Path(str(template_id or "")).name
    return _template_root() / safe


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode_template_content(encoded: str | None) -> bytes:
    """把 base64（可带 data URL 前缀）解码成文件字节；空输入抛 TemplateError。"""

    import base64
    import binascii

    value = str(encoded or "").strip()
    if not value:
        raise TemplateError("模板文件内容不能为空")
    if value.startswith("data:"):
        _, _, value = value.partition(",")
    try:
        data = base64.b64decode(value, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise TemplateError("模板文件内容不是有效的 base64 数据") from exc
    if not data:
        raise TemplateError("模板文件为空")
    return data


def _audit(db, template: BidTemplate | None, action: str, detail: dict, user=None) -> None:
    from ..audit import record_audit

    record_audit(db, None, action, detail, actor=_actor(user))


# ------------------------------------------------------------- 文件安全校验


def _check_docx_package(data: bytes) -> dict[str, Any]:
    """ZIP 层安全校验：宏/嵌入对象/路径穿越/压缩炸弹/CRC 一律拒绝。

    返回解析摘要（段落数/表格数等）供模板元数据留痕；任何异常统一抛
    :class:`TemplateError`，由 API 映射为 400。
    """

    if not data:
        raise TemplateError("模板文件为空")
    if len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateError(f"模板文件不能超过 {MAX_TEMPLATE_BYTES // 1024 // 1024}MB")
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as archive:
            infos = archive.infolist()
            if len(infos) > 5000:
                raise TemplateError("模板包内条目过多，已拒绝")
            total = 0
            for info in infos:
                name = str(info.filename or "")
                if "\x00" in name:
                    raise TemplateError("模板包内条目名包含非法字符，已拒绝")
                norm = name.replace("\\", "/")
                if norm.startswith("/") or ".." in norm.split("/"):
                    raise TemplateError("模板包内条目路径越界，已拒绝")
                if info.file_size < 0:
                    raise TemplateError("模板包含非法条目，已拒绝")
                total += info.file_size
                if total > MAX_UNCOMPRESSED_BYTES:
                    raise TemplateError("模板解压后体积超过安全上限，已拒绝")
                if info.compress_size > 0 and info.file_size // info.compress_size > 500:
                    raise TemplateError("模板压缩比异常，疑似解压炸弹，已拒绝")
                lowered = norm.lower()
                for marker, message in _FORBIDDEN_PARTS:
                    if marker.lower() in lowered:
                        raise TemplateError(message)
            broken = archive.testzip()
            if broken is not None:
                raise TemplateError(f"模板包 CRC 校验失败：{broken}")
    except zipfile.BadZipFile as exc:
        raise TemplateError(f"模板不是有效的 DOCX（ZIP）文件：{exc}") from exc
    except OSError as exc:
        raise TemplateError(f"读取模板失败：{exc}") from exc

    # 扩展名/magic 一致性：DOCX 必须是 ZIP 且可被 python-docx 打开。
    with _temp_file(data) as tmp_path:
        try:
            parsed = parse_docx_template(tmp_path)
            if "error" in parsed:
                raise TemplateError(f"无法解析 DOCX 模板：{parsed['error']}")
        except OversizedUploadError as exc:
            raise TemplateError(str(exc)) from exc
        validation = validate_template(tmp_path)
        if not validation.get("valid"):
            errors = [
                issue.get("message", "")
                for issue in validation.get("issues", [])
                if issue.get("severity") == "error"
            ]
            raise TemplateError("模板校验未通过：" + "；".join(errors or ["未知错误"]))
        outline = _docx_outline(tmp_path)
    headings = [item for item in outline.get("headings", []) if item]
    body = [item for item in outline.get("paragraphs", []) if item]
    header_footer = parsed.get("header_footer", {}) or {}
    return {
        "parsed": {
            "styles": sorted(parsed.get("styles", {}).keys()),
            "sections": len(parsed.get("sections", []) or []),
            "tables": int(parsed.get("tables", 0) or 0),
            "paragraphs": int(parsed.get("paragraphs", 0) or 0),
            "header_footer": {
                "header_text": str(header_footer.get("header_text") or "")[:300],
                "footer_text": str(header_footer.get("footer_text") or "")[:300],
            },
            "page_layout": (parsed.get("sections") or [{}])[0],
            "core_properties": parsed.get("core_properties", {}),
            # 模板正文结构摘要：供智能匹配按「标题/段落」与项目要求比对。
            "headings_with_text": headings[:80],
            "body_samples": body[:20],
        },
        "issues": validation.get("issues", []),
    }


class _temp_file:
    """把字节写进临时 docx 供 template_parser 校验，退出即清理。"""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._dir = tempfile.TemporaryDirectory(prefix="bidcraft-template-")
        self.path = Path(self._dir.name) / "template.docx"

    def __enter__(self) -> Path:
        self.path.write_bytes(self._data)
        return self.path

    def __exit__(self, *exc) -> None:
        self._dir.cleanup()


def _write_template_file(db, template_id: str, version: int, filename: str, data: bytes) -> Path:
    """把模板字节落到模板目录；阶段文件与事务绑定，失败不留孤儿文件。"""

    from ..pipeline import stage_file

    root = _template_dir(template_id)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"v{version}-{filename}"
    if target.exists():
        target = root / f"v{version}-{template_id[:8]}-{filename}"
    stage_file(db, target, data)
    return target


# ------------------------------------------------------------------ 权限判定


def _normalize_scope(scope: str | None, enterprise_id: str | None) -> str:
    value = str(scope or "").strip().lower()
    if not value:
        value = "enterprise" if enterprise_id else "personal"
    if value not in SCOPES:
        raise TemplateError("模板作用域只能是 personal / enterprise / platform")
    return value


def _is_admin(user) -> bool:
    return _role(user) in {"super_admin", "admin"}


def _is_owner(row: BidTemplate, user) -> bool:
    return bool(_uid(user) and row.owner_id == _uid(user))


def _is_enterprise_owner(db, user, enterprise_id: str | None) -> bool:
    if not enterprise_id:
        return False
    try:
        assets.get_owned_enterprise(db, user, enterprise_id)
    except (LookupError, PermissionError):
        return False
    return True


def _enterprise_member(db, user, enterprise_id: str | None) -> bool:
    if not enterprise_id:
        return False
    try:
        assets.membership(db, user, enterprise_id)
    except LookupError:
        return False
    return True


def can_read(db, row: BidTemplate, user) -> bool:
    """模板可见性：个人仅创建人；企业成员；平台公开（启用/已发布）。"""

    if _is_admin(user):
        return True
    scope = row.scope or "personal"
    if scope == "personal":
        return _is_owner(row, user)
    if scope == "enterprise":
        return _enterprise_member(db, user, row.enterprise_id)
    if scope == "platform":
        # 严格发布规则（v0.35.0 RC1 P1-02）：普通用户只能读取已发布且启用的平台模板；
        # 草稿/待审核/已审核未发布/已停用/归档一律不可读。管理员由上方 _is_admin 放行。
        return bool(row.enabled) and row.review_status == PUBLISHED
    return False


def can_write(db, row: BidTemplate, user) -> bool:
    """模板管理权限：个人创建人；企业 owner；平台超管。"""

    if _is_admin(user):
        return True
    scope = row.scope or "personal"
    if scope == "personal":
        return _is_owner(row, user)
    if scope == "enterprise":
        return _is_enterprise_owner(db, user, row.enterprise_id)
    return False


def get_visible_template(db, user, template_id: str) -> BidTemplate:
    """读取可见模板；不可见抛 ``LookupError``（→404，不泄露存在性）。"""

    row = db.get(BidTemplate, str(template_id or ""))
    if row is None or not can_read(db, row, user):
        raise LookupError("模板不存在")
    return row


def get_manageable_template(db, user, template_id: str) -> BidTemplate:
    """读取可管理模板；可见但无权限抛 ``PermissionError``（→403）。"""

    row = db.get(BidTemplate, str(template_id or ""))
    if row is None:
        raise LookupError("模板不存在")
    if not can_read(db, row, user):
        raise LookupError("模板不存在")
    if not can_write(db, row, user):
        raise PermissionError("只有模板所有者或企业所有者可以管理该模板")
    return row


# ------------------------------------------------------------------ 序列化


def version_payload(row: BidTemplateVersion) -> dict[str, Any]:
    meta = row.meta if isinstance(row.meta, dict) else {}
    return {
        "id": row.id,
        "template_id": row.template_id,
        "version": int(row.version or 1),
        "filename": row.filename or "",
        "size": int(row.size or 0),
        "file_sha256": row.file_sha256 or "",
        "created_by": row.created_by or "",
        "created_at": _iso(row.created_at),
        "note": row.note or "",
        "issues": meta.get("issues", []),
        "summary": meta.get("summary", {}),
    }


def template_payload(
    db, row: BidTemplate, user=None, *, include_versions: bool = False
) -> dict[str, Any]:
    """模板元数据载荷；不暴露 stored_path / file_path 等内部路径。"""

    creator = row.created_by or ""
    if not creator:
        creator_row = db.get(User, row.owner_id) if row.owner_id else None
        creator = (
            (creator_row.display_name or creator_row.username) if creator_row else ""
        )
    enterprise_name = ""
    if row.enterprise_id:
        enterprise = db.get(Enterprise, row.enterprise_id)
        if enterprise is not None:
            enterprise_name = enterprise.name
    payload: dict[str, Any] = {
        "id": row.id,
        "name": row.name,
        "scope": row.scope or "personal",
        "enterprise_id": row.enterprise_id,
        "enterprise_name": enterprise_name,
        "owner_id": row.owner_id,
        "industry": row.industry or "",
        "category": row.category or "",
        "tender_type": row.tender_type or "",
        "region": row.region or "",
        "scoring_method": row.scoring_method or "",
        "source": row.source or "upload",
        "version": int(row.version or 1),
        "created_by": creator,
        "review_status": row.review_status or DRAFT,
        "applicable_scope": row.applicable_scope or "",
        "use_count": int(row.use_count or 0),
        "enabled": bool(row.enabled),
        "file_sha256": row.file_sha256 or "",
        "filename": row.filename or "",
        "size": int(row.size or 0),
        "parent_id": row.parent_id,
        "meta": row.meta if isinstance(row.meta, dict) else {},
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
    if user is not None:
        payload["can_edit"] = can_write(db, row, user)
        payload["is_owner"] = _is_owner(row, user)
    if include_versions:
        versions = list(
            db.scalars(
                select(BidTemplateVersion)
                .where(BidTemplateVersion.template_id == row.id)
                .order_by(BidTemplateVersion.version.desc(), BidTemplateVersion.id)
            )
        )
        payload["versions"] = [version_payload(item) for item in versions]
    return payload


# ------------------------------------------------------------------ 上传/版本


def _clean_metadata(meta: dict[str, Any] | None) -> dict[str, Any]:
    data = meta or {}
    return {
        "industry": _text(data.get("industry"), 40),
        "category": _text(data.get("category"), 80),
        "tender_type": _text(data.get("tender_type"), 40),
        "region": _text(data.get("region"), 80),
        "scoring_method": _text(data.get("scoring_method"), 80),
        "applicable_scope": _text(data.get("applicable_scope"), 255),
        "source": _text(data.get("source"), 24) or "upload",
    }


def _validate_name(name: str | None) -> str:
    value = str(name or "").strip()
    if not value:
        raise TemplateError("模板名称不能为空")
    if len(value) > 120:
        raise TemplateError("模板名称不能超过 120 字")
    return value


def _filename(raw: str | None) -> str:
    value = Path((raw or "").replace("\\", "/")).name.strip()
    if not value or value in {".", ".."}:
        raise TemplateError("模板文件名不能为空")
    if Path(value).suffix.lower() not in TEMPLATE_SUFFIXES:
        raise TemplateError("模板仅支持 DOCX 格式")
    return value[:255]


def create_template(
    db,
    user,
    *,
    name: str,
    filename: str | None,
    content: bytes,
    scope: str | None = "personal",
    enterprise_id: str | None = None,
    meta: dict[str, Any] | None = None,
    note: str = "",
    review_status: str | None = None,
) -> BidTemplate:
    """上传新模板（v1）：校验文件 → 落盘 → 建模板与 v1 版本行 → 审计。"""

    uid = _uid(user)
    if not uid:
        raise ValueError("缺少模板创建人")
    scope_value = _normalize_scope(scope, enterprise_id)
    if scope_value == "enterprise":
        if not enterprise_id:
            raise TemplateError("企业模板必须指定企业")
        # 非成员/不存在 → LookupError（404）；成员非 owner → PermissionError（403）
        assets.get_owned_enterprise(db, user, enterprise_id)
    elif scope_value == "platform":
        if not _is_admin(user):
            raise PermissionError("平台公共模板仅超级管理员可维护")
    else:
        if enterprise_id:
            raise TemplateError("个人模板不能指定企业")
        enterprise_id = None

    clean_name = _validate_name(name)
    file_name = _filename(filename)
    data = content or b""
    summary = _check_docx_package(data)
    digest = _sha256(data)

    initial_status = str(review_status or DRAFT).strip().lower()
    if initial_status != DRAFT:
        raise TemplateError("新上传模板的审核状态必须为 draft，审核请走状态流转")

    clean_meta = _clean_metadata(meta)
    row = BidTemplate(
        name=clean_name,
        scope=scope_value,
        enterprise_id=enterprise_id,
        owner_id=uid,
        industry=clean_meta["industry"],
        category=clean_meta["category"],
        tender_type=clean_meta["tender_type"],
        region=clean_meta["region"],
        scoring_method=clean_meta["scoring_method"],
        source=clean_meta["source"],
        version=1,
        created_by=_actor(user).get("display_name") or _actor(user).get("username") or "",
        review_status=DRAFT,
        applicable_scope=clean_meta["applicable_scope"],
        use_count=0,
        enabled=True,
        file_sha256=digest,
        filename=file_name,
        size=len(data),
    )
    db.add(row)
    db.flush()
    stored = _write_template_file(db, row.id, 1, file_name, data)
    row.stored_path = str(stored)
    version = BidTemplateVersion(
        template_id=row.id,
        version=1,
        file_path=str(stored),
        file_sha256=digest,
        filename=file_name,
        size=len(data),
        meta={"summary": summary["parsed"], "issues": summary["issues"]},
        created_by=_actor(user).get("username") or "system",
        note=_text(note, 255),
    )
    db.add(version)
    # 模板行 meta 存当前版本的文档结构摘要，供智能匹配读取标题/样式/页眉页脚。
    row.meta = {
        **(row.meta if isinstance(row.meta, dict) else {}),
        "summary": summary["parsed"],
        "issues": summary["issues"],
    }
    db.flush()
    _audit(
        db,
        row,
        "template.create",
        {
            "template_id": row.id,
            "name": row.name,
            "scope": row.scope,
            "enterprise_id": row.enterprise_id,
            "version": row.version,
            "sha256": digest,
            "size": len(data),
        },
        user,
    )
    return row


def add_version(
    db,
    user,
    template_id: str,
    *,
    filename: str | None,
    content: bytes,
    note: str = "",
) -> BidTemplateVersion:
    """上传新版本：追加版本行、更新模板当前文件/版本，不改动已有项目。"""

    row = get_manageable_template(db, user, template_id)
    file_name = _filename(filename)
    data = content or b""
    summary = _check_docx_package(data)
    digest = _sha256(data)

    latest = db.scalar(
        select(BidTemplateVersion)
        .where(BidTemplateVersion.template_id == row.id)
        .order_by(BidTemplateVersion.version.desc())
        .limit(1)
    )
    next_version = max(int(row.version or 1), int(latest.version if latest else 0)) + 1
    stored = _write_template_file(db, row.id, next_version, file_name, data)
    version = BidTemplateVersion(
        template_id=row.id,
        version=next_version,
        file_path=str(stored),
        file_sha256=digest,
        filename=file_name,
        size=len(data),
        meta={"summary": summary["parsed"], "issues": summary["issues"]},
        created_by=_actor(user).get("username") or "system",
        note=_text(note, 255),
    )
    db.add(version)
    row.meta = {
        **(row.meta if isinstance(row.meta, dict) else {}),
        "summary": summary["parsed"],
        "issues": summary["issues"],
    }
    row.version = next_version
    row.file_sha256 = digest
    row.stored_path = str(stored)
    row.filename = file_name
    row.size = len(data)
    # 新版本内容变化 → 审核状态退回 draft（需要重新审核发布），但不触碰已有项目。
    if row.review_status in {APPROVED, PUBLISHED}:
        row.review_status = DRAFT
    db.flush()
    _audit(
        db,
        row,
        "template.version_add",
        {
            "template_id": row.id,
            "version": next_version,
            "sha256": digest,
            "size": len(data),
        },
        user,
    )
    return version


def list_versions(db, user, template_id: str) -> list[BidTemplateVersion]:
    row = get_visible_template(db, user, template_id)
    return list(
        db.scalars(
            select(BidTemplateVersion)
            .where(BidTemplateVersion.template_id == row.id)
            .order_by(BidTemplateVersion.version.desc(), BidTemplateVersion.id)
        )
    )


def _locate_version(db, template_id: str, version: str | int | None) -> BidTemplateVersion:
    statement = (
        select(BidTemplateVersion)
        .where(BidTemplateVersion.template_id == template_id)
        .order_by(BidTemplateVersion.version.desc())
    )
    value = str(version or "").strip()
    if value:
        try:
            wanted = int(value)
        except ValueError:
            wanted = 0
        if wanted <= 0:
            raise LookupError(f"版本不存在：{version}")
        statement = statement.where(BidTemplateVersion.version == wanted)
    row = db.scalar(statement.limit(1))
    if row is None:
        raise LookupError("模板版本不存在")
    return row


def _version_path(row: BidTemplateVersion) -> Path:
    path = Path(row.file_path or "")
    if not path.is_file():
        raise TemplateError("模板版本文件不存在或已损坏")
    return path


def _docx_outline(path: Path) -> dict[str, Any]:
    """提取用于版本对比的文档结构摘要（标题/段落/表格/页眉页脚/样式）。"""

    from docx import Document

    document = Document(str(path))
    headings: list[str] = []
    paragraphs: list[str] = []
    for paragraph in document.paragraphs:
        text = (paragraph.text or "").strip()
        if not text:
            continue
        style_name = (paragraph.style.name if paragraph.style else "") or ""
        if style_name.lower().startswith(("heading", "标题")):
            headings.append(text[:200])
        else:
            paragraphs.append(text[:200])
    tables: list[list[list[str]]] = []
    for table in document.tables:
        rows: list[list[str]] = []
        for row in table.rows:
            cells = [(cell.text or "").strip()[:100] for cell in row.cells]
            if any(cells):
                rows.append(cells)
        tables.append(rows)
    header_footer: dict[str, str] = {}
    for index, section in enumerate(document.sections):
        header = "" if section.header.is_linked_to_previous else " ".join(
            p.text.strip() for p in section.header.paragraphs if p.text.strip()
        )
        footer = "" if section.footer.is_linked_to_previous else " ".join(
            p.text.strip() for p in section.footer.paragraphs if p.text.strip()
        )
        header_footer[f"section:{index}:header"] = header
        header_footer[f"section:{index}:footer"] = footer
    styles: dict[str, str] = {}
    for name in ("Normal", "Heading 1", "Heading 2", "Heading 3"):
        style = document.styles[name] if name in [s.name for s in document.styles] else None
        if style is not None and style.font.size is not None:
            styles[name] = str(style.font.size.pt)
    return {
        "headings": headings,
        "paragraphs": paragraphs,
        "tables": tables,
        "header_footer": header_footer,
        "styles": styles,
    }


def _diff_list(old: list[str], new: list[str]) -> dict[str, Any]:
    old_set = set(old)
    new_set = set(new)
    return {
        "added": [item for item in new if item not in old_set],
        "removed": [item for item in old if item not in new_set],
        "changed": [],
    }


def compare_versions(
    db, user, template_id: str, *, from_version: str | int | None, to_version: str | int | None
) -> dict[str, Any]:
    """版本对比：复用文档结构摘要给出标题/段落/表格/页眉页脚/样式的差异。"""

    row = get_visible_template(db, user, template_id)
    source = _locate_version(db, row.id, from_version)
    target = _locate_version(db, row.id, to_version)
    old = _docx_outline(_version_path(source))
    new = _docx_outline(_version_path(target))

    headings = _diff_list(old["headings"], new["headings"])
    paragraphs = _diff_list(old["paragraphs"], new["paragraphs"])
    old_tables = [["|".join(cells) for cells in table] for table in old["tables"]]
    new_tables = [["|".join(cells) for cells in table] for table in new["tables"]]
    tables = _diff_list(
        ["\n".join(row) for row in old_tables], ["\n".join(row) for row in new_tables]
    )
    header_footer: list[dict[str, Any]] = []
    for key in sorted(set(old["header_footer"]) | set(new["header_footer"])):
        before = old["header_footer"].get(key, "")
        after = new["header_footer"].get(key, "")
        if before != after:
            header_footer.append({"key": key, "before": before, "after": after})
    styles: list[dict[str, Any]] = []
    for key in sorted(set(old["styles"]) | set(new["styles"])):
        before = old["styles"].get(key, "")
        after = new["styles"].get(key, "")
        if before != after:
            styles.append({"style": key, "before": before, "after": after})

    changes = {
        "headings": headings,
        "paragraphs": paragraphs,
        "tables": tables,
        "header_footer": header_footer,
        "styles": styles,
    }
    summary = {
        "headings_added": len(headings["added"]),
        "headings_removed": len(headings["removed"]),
        "paragraphs_added": len(paragraphs["added"]),
        "paragraphs_removed": len(paragraphs["removed"]),
        "tables_added": len(tables["added"]),
        "tables_removed": len(tables["removed"]),
        "header_footer_changed": len(header_footer),
        "styles_changed": len(styles),
    }
    summary["changed"] = any(value > 0 for value in summary.values())
    return {
        "template_id": row.id,
        "name": row.name,
        "from": {
            "id": source.id,
            "version": int(source.version or 1),
            "file_sha256": source.file_sha256 or "",
            "created_at": _iso(source.created_at),
        },
        "to": {
            "id": target.id,
            "version": int(target.version or 1),
            "file_sha256": target.file_sha256 or "",
            "created_at": _iso(target.created_at),
        },
        "identifiers": {
            "same_file": bool(source.file_sha256 and source.file_sha256 == target.file_sha256),
            "hash_changed": bool(source.file_sha256 != target.file_sha256),
        },
        "summary": summary,
        "changes": changes,
    }


# ------------------------------------------------------------------ 元数据/状态


def _apply_metadata(row: BidTemplate, meta: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    fields = {
        "industry": 40,
        "category": 80,
        "tender_type": 40,
        "region": 80,
        "scoring_method": 80,
        "applicable_scope": 255,
        "source": 24,
    }
    for key, limit in fields.items():
        if key in meta and meta[key] is not None:
            value = _text(meta[key], limit)
            if getattr(row, key) != value:
                setattr(row, key, value)
                changed.append(key)
    return changed


def _review_status(decision: str | None) -> str:
    value = str(decision or "").strip().lower()
    value = _DECISION_ALIASES.get(value, value)
    if value not in STATES:
        raise TemplateError(f"未知审核动作：{decision}")
    return value


def update_template(
    db,
    user,
    template_id: str,
    *,
    name: str | None = None,
    meta: dict[str, Any] | None = None,
    enabled: bool | None = None,
    review_status: str | None = None,
    note: str = "",
) -> BidTemplate:
    """PATCH 模板：元数据、启用/停用、审核发布状态流转；全部写审计。"""

    row = get_manageable_template(db, user, template_id)
    changes: list[str] = []
    if name is not None:
        clean = _validate_name(name)
        if clean != row.name:
            row.name = clean
            changes.append("name")
    if meta:
        changes.extend(_apply_metadata(row, meta))
    if enabled is not None:
        value = bool(enabled)
        if row.enabled != value:
            row.enabled = value
            changes.append("enabled")

    if review_status is not None:
        target = _review_status(review_status)
        current = row.review_status or DRAFT
        if target != current:
            if target not in VALID_TRANSITIONS.get(current, frozenset()):
                raise TemplateError(f"非法模板状态转换：{current} -> {target}")
            row.review_status = target
            changes.append("review_status")
            row.meta = {
                **(row.meta or {}),
                "review": {
                    "decision": target,
                    "note": _text(note, 255),
                    "by": _actor(user).get("username") or "system",
                    "at": _iso(clock.utc_now()),
                },
            }
    if changes:
        db.flush()
        _audit(
            db,
            row,
            "template.update",
            {
                "template_id": row.id,
                "name": row.name,
                "changes": changes,
                "review_status": row.review_status,
                "enabled": bool(row.enabled),
                "note": _text(note, 255),
            },
            user,
        )
    return row


def delete_template(db, user, template_id: str) -> BidTemplate:
    """删除模板：版本行级联删除，物理文件在事务提交后清理（写审计留痕）。"""

    from ..pipeline import defer_unlink

    row = get_manageable_template(db, user, template_id)
    versions = list(
        db.scalars(select(BidTemplateVersion).where(BidTemplateVersion.template_id == row.id))
    )
    paths = [Path(row.stored_path or "")] + [Path(item.file_path or "") for item in versions]
    for version in versions:
        db.delete(version)
    payload = {
        "template_id": row.id,
        "name": row.name,
        "scope": row.scope,
        "versions": len(versions),
        "use_count": int(row.use_count or 0),
    }
    db.delete(row)
    db.flush()
    for path in paths:
        if str(path or "") and path.parent.is_relative_to(_template_root()):
            defer_unlink(db, path)
    _audit(db, None, "template.delete", payload, user)
    return row


# ------------------------------------------------------------------ 列表


def _visible_scope_clause(db, user, scope: str | None):
    uid = _uid(user)
    scope_value = str(scope or "").strip().lower()
    admin = _is_admin(user)
    enterprise_ids = set(assets.accessible_enterprise_ids(db, user))
    if scope_value == "personal":
        return [BidTemplate.scope == "personal", BidTemplate.owner_id == uid]
    if scope_value == "enterprise":
        if not enterprise_ids:
            return None
        return [
            BidTemplate.scope == "enterprise",
            BidTemplate.enterprise_id.in_(sorted(enterprise_ids)),
        ]
    if scope_value == "platform":
        if admin:
            return [BidTemplate.scope == "platform"]
        return [
            BidTemplate.scope == "platform",
            BidTemplate.enabled.is_(True),
            BidTemplate.review_status == PUBLISHED,
        ]
    # 未指定 scope：个人 + 参与企业 + 平台（仅启用或超管）
    if admin:
        return None
    personal = (BidTemplate.scope == "personal") & (BidTemplate.owner_id == uid)
    platform = (
        (BidTemplate.scope == "platform")
        & (BidTemplate.enabled.is_(True))
        & (BidTemplate.review_status == PUBLISHED)
    )
    if enterprise_ids:
        enterprise = (BidTemplate.scope == "enterprise") & (
            BidTemplate.enterprise_id.in_(sorted(enterprise_ids))
        )
        return personal | enterprise | platform
    return personal | platform


def list_templates(
    db,
    user,
    *,
    scope: str | None = None,
    enterprise_id: str | None = None,
    include_disabled: bool = False,
    keyword: str = "",
    industry: str = "",
    category: str = "",
    limit: int = 200,
) -> list[BidTemplate]:
    """按作用域列出可见模板；企业模板严格按成员关系过滤。"""

    statement = select(BidTemplate)
    if enterprise_id:
        # 显式企业过滤：非成员直接 LookupError（→404），不泄露企业是否存在
        assets.get_enterprise(db, user, enterprise_id)
        clause = [BidTemplate.scope == "enterprise", BidTemplate.enterprise_id == enterprise_id]
        if not include_disabled:
            clause.append(BidTemplate.enabled.is_(True))
        statement = statement.where(*clause)
    else:
        clause = _visible_scope_clause(db, user, scope)
        if clause is None:
            return []
        if isinstance(clause, list):
            statement = statement.where(*clause)
        else:
            statement = statement.where(clause)
        if not include_disabled:
            statement = statement.where(BidTemplate.enabled.is_(True))
    if industry:
        statement = statement.where(BidTemplate.industry == _text(industry, 40))
    if category:
        statement = statement.where(BidTemplate.category == _text(category, 80))
    keyword_value = _text(keyword, 60)
    rows = list(
        db.scalars(
            statement.order_by(
                BidTemplate.use_count.desc(), BidTemplate.updated_at.desc(), BidTemplate.id
            ).limit(max(1, min(int(limit or 200), 500)))
        )
    )
    if keyword_value:
        needle = _norm(keyword_value)
        rows = [
            row
            for row in rows
            if needle in _norm(row.name)
            or needle in _norm(row.applicable_scope)
            or needle in _norm(row.category)
        ]
    return rows


# ------------------------------------------------------------------ 智能匹配


def _scoring_method_code(value: Any) -> str:
    text = _norm(value)
    if not text:
        return ""
    for code, aliases in _SCORING_METHODS:
        if any(alias in text for alias in aliases):
            return code
    return text[:40]


def _tender_type_code(value: Any) -> str:
    text = _norm(value)
    if not text:
        return ""
    for code, aliases in _TENDER_TYPES:
        if any(alias in text for alias in aliases):
            return code
    return text[:40]


def _region_code(value: Any) -> str:
    text = str(value or "").strip()
    for region in _REGIONS:
        if region in text:
            return region
    return text[:40]


def _package_industry(package_name: str) -> tuple[str, str]:
    """(industry, title) for a rule package; unknown packages degrade to other."""

    try:
        package = load_package(package_name)
    except Exception:  # noqa: BLE001 - 损坏/未知规则包不应阻断匹配
        return "", ""
    record = None
    try:
        from ..rules.loader import list_packages

        for item in list_packages(include_hidden=True):
            if item.get("name") == package.name:
                record = item
                break
    except Exception:  # noqa: BLE001 - 规则包列表不可用时按空行业处理
        record = None
    industry = str((record or {}).get("project_type") or "")
    title = str((record or {}).get("title") or package.title or "")
    return industry, title


def project_profile(db, project_ref_or_project) -> dict[str, Any]:
    """从项目真实数据构造匹配用画像（规则包 / 台账 / 评分 / profile / 特征）。"""

    from .. import profile as profile_module
    from ..ledger import load_ledger

    project = project_ref_or_project
    if not isinstance(project, Project):
        project = db.get(Project, str(project_ref_or_project))
    if project is None:
        raise LookupError("项目不存在")
    industry, package_title = _package_industry(project.package or "")
    ledger = load_ledger(db, project.id)
    facts = {item.key: (item.value or "") for item in ledger.facts if item.value}
    try:
        writing_profile = profile_module.load(project)
    except Exception:  # noqa: BLE001 - 损坏 profile 降级为空
        writing_profile = {}
    meta = dict(project.meta or {})

    # 真实文本：项目名 + 项目文号/标段 + 招标文件事实 + 技术/服务要求 + 评分项
    text_parts = [str(project.name or "")]
    for key in (
        "project.name", "project.number", "project.buyer", "project.location",
        "project.content",
    ):
        if facts.get(key):
            text_parts.append(str(facts[key]))
    for key in ("bid_section", "number", "tender_number", "region", "location"):
        if meta.get(key):
            text_parts.append(str(meta[key]))
    for item in ledger.requirements:
        if item.text:
            text_parts.append(str(item.text))
    for item in ledger.parameters:
        if item.name:
            text_parts.append(str(item.name))
        if getattr(item, "requirement", ""):
            text_parts.append(str(item.requirement))
    for item in ledger.materials:
        if item.name:
            text_parts.append(str(item.name))
    scoring_items = list(
        db.scalars(select(ScoringItem).where(ScoringItem.project_id == project.id))
    )
    for item in scoring_items:
        text_parts.append(str(item.name or ""))
        if item.criteria:
            text_parts.append(str(item.criteria))
    if writing_profile.get("project_name"):
        text_parts.append(str(writing_profile.get("project_name")))
    if writing_profile.get("owner_name"):
        text_parts.append(str(writing_profile.get("owner_name")))
    for extra in writing_profile.get("extra_facts") or []:
        text_parts.append(str(extra.get("value") or ""))
    full_text = "\n".join(part for part in text_parts if part)

    # 评分方法：meta / 评分项文本 / 台账事实 / 项目全文 依次推断
    scoring_method = ""
    for candidate in (
        meta.get("scoring_method"),
        facts.get("scoring.method"),
        facts.get("project.scoring_method"),
        full_text,
    ):
        code = _scoring_method_code(candidate)
        if code:
            scoring_method = code
            break
    tender_type = ""
    for candidate in (
        meta.get("tender_type"),
        facts.get("tender.type"),
        facts.get("project.tender_type"),
        full_text,
    ):
        code = _tender_type_code(candidate)
        if code:
            tender_type = code
            break
    region = ""
    for candidate in (
        meta.get("region"),
        meta.get("location"),
        facts.get("project.location"),
        full_text,
    ):
        code = _region_code(candidate)
        if code:
            region = code
            break

    features = _project_features(db, project, ledger, full_text)
    return {
        "project_id": project.id,
        "name": project.name,
        "package": project.package,
        "industry": industry,
        "category": project.package or "",
        "package_title": package_title,
        "scoring_method": scoring_method,
        "tender_type": tender_type,
        "region": region,
        "scoring_items": [str(item.name or "") for item in scoring_items if item.name],
        "requirements": [str(item.text or "") for item in ledger.requirements if item.text],
        "parameters": [str(item.name or "") for item in ledger.parameters if item.name],
        "facts": facts,
        "features": features,
        "text": full_text,
    }


def _project_features(db, project: Project, ledger, full_text: str) -> list[str]:
    """项目特征词：规则包关键词命中 + 参数/材料名称 + 评分项类别。"""

    keywords: list[str] = []
    try:
        package = load_package(project.package)
        keywords.extend(str(item) for item in package.keywords() if item)
    except Exception:  # noqa: BLE001 - 规则包缺失时仅用台账词
        keywords = []
    vocab: set[str] = set()
    for item in ledger.parameters:
        if item.name:
            vocab.add(str(item.name))
    for item in ledger.materials:
        if item.name:
            vocab.add(str(item.name))
    for item in ledger.scoring:
        if item.category:
            vocab.add(str(item.category))
    for item in ledger.scoring:
        if item.name:
            vocab.add(str(item.name))
    haystack = _norm(full_text)
    matched: list[str] = []
    for term in [*keywords, *sorted(vocab)]:
        key = str(term or "").strip()
        if not key or key in matched:
            continue
        if _norm(key) and _norm(key) in haystack:
            matched.append(key)
    return matched


def _template_terms(row: BidTemplate) -> str:
    meta = row.meta if isinstance(row.meta, dict) else {}
    parts = [row.name or "", row.category or "", row.applicable_scope or ""]
    summary = meta.get("summary") if isinstance(meta, dict) else {}
    if isinstance(summary, dict):
        for heading in summary.get("headings_with_text", []) or []:
            parts.append(str(heading))
        for style_name in summary.get("styles", []) or []:
            parts.append(str(style_name))
        header_footer = summary.get("header_footer") or {}
        if isinstance(header_footer, dict):
            parts.append(str(header_footer.get("header_text") or ""))
            parts.append(str(header_footer.get("footer_text") or ""))
    return "\n".join(part for part in parts if part)


def _match_dimensions(db, row: BidTemplate, profile: dict[str, Any]) -> dict[str, Any]:
    """每个维度返回 {matched: bool, basis: 文本, score: 0..1, value}。"""

    dims: dict[str, Any] = {}
    project_industry = str(profile.get("industry") or "")
    template_industry = str(row.industry or "")
    industry_hit = bool(template_industry and template_industry == project_industry)
    dims["industry"] = {
        "matched": industry_hit,
        "score": 1.0 if industry_hit else 0.0,
        "value": template_industry,
        "basis": (
            f"行业类型一致：{template_industry}"
            if industry_hit
            else ("模板未标注行业类型" if not template_industry else f"行业类型不同：模板 {template_industry} / 项目 {project_industry or '未识别'}")
        ),
    }

    template_category = str(row.category or "")
    project_category = str(profile.get("category") or "")
    package_title = str(profile.get("package_title") or "")
    category_hit = bool(
        template_category
        and (
            template_category == project_category
            or _norm(template_category) in _norm(package_title)
            or _norm(package_title) == _norm(template_category)
        )
    )
    dims["category"] = {
        "matched": category_hit,
        "score": 1.0 if category_hit else 0.0,
        "value": template_category,
        "basis": (
            f"工程类别匹配规则包：{template_category}"
            if category_hit
            else (
                "模板未标注工程类别"
                if not template_category
                else f"工程类别不同：模板 {template_category} / 项目 {project_category or '未识别'}"
            )
        ),
    }

    template_scoring = _scoring_method_code(row.scoring_method)
    project_scoring = str(profile.get("scoring_method") or "")
    scoring_hit = bool(template_scoring and project_scoring and template_scoring == project_scoring)
    dims["scoring_method"] = {
        "matched": scoring_hit,
        "score": 1.0 if scoring_hit else 0.0,
        "value": template_scoring,
        "basis": (
            f"适用评分方法一致：{row.scoring_method or template_scoring}"
            if scoring_hit
            else (
                "模板未标注评分方法"
                if not template_scoring
                else f"评分方法不同：模板 {row.scoring_method or template_scoring} / 项目 {project_scoring or '未识别'}"
            )
        ),
    }

    template_tender = _tender_type_code(row.tender_type)
    project_tender = str(profile.get("tender_type") or "")
    tender_hit = bool(template_tender and project_tender and _norm(template_tender) in _norm(project_tender) or (template_tender and project_tender and template_tender == project_tender))
    dims["tender_type"] = {
        "matched": tender_hit,
        "score": 1.0 if tender_hit else 0.0,
        "value": template_tender,
        "basis": (
            f"招标类型一致：{row.tender_type or template_tender}"
            if tender_hit
            else (
                "模板未标注招标类型"
                if not template_tender
                else f"招标类型不同：模板 {template_tender} / 项目 {project_tender or '未识别'}"
            )
        ),
    }

    template_region = _region_code(row.region)
    project_region = str(profile.get("region") or "")
    region_hit = bool(template_region and project_region and template_region == project_region)
    dims["region"] = {
        "matched": region_hit,
        "score": 1.0 if region_hit else 0.0,
        "value": template_region,
        "basis": (
            f"地区一致：{row.region or template_region}"
            if region_hit
            else (
                "模板不限地区"
                if not template_region
                else f"地区不同：模板 {template_region} / 项目 {project_region or '未识别'}"
            )
        ),
    }

    # 项目特征：模板名称/内容与项目特征词的重合（非仅名称关键词）
    features = [str(item) for item in profile.get("features") or []]
    template_text = _norm(_template_terms(row))
    matched_features = [
        item for item in features if _norm(item) and _norm(item) in template_text
    ]
    feature_ratio = (
        round(min(1.0, len(matched_features) / max(1, min(len(features), 5))), 3)
        if matched_features
        else 0.0
    )
    dims["features"] = {
        "matched": bool(matched_features),
        "score": feature_ratio,
        "value": matched_features[:8],
        "basis": (
            "命中项目特征词：" + "、".join(matched_features[:6])
            if matched_features
            else "未命中项目特征词"
        ),
    }

    # 技术/服务要求：评分项/参数与模板文档结构（标题/页眉页脚）重合
    requirements = [str(item) for item in profile.get("requirements") or []][:80]
    matched_requirements: list[str] = []
    for item in requirements:
        # 用 2-6 字滑窗片段与模板文本比对：整句要求几乎不可能在模板里逐字出现，
        # 但「综合布线」「信息点」这类关键词短语应能命中模板标题/页眉页脚。
        compact = _norm(item)
        if not compact:
            continue
        grams = {
            compact[start : start + size]
            for size in range(2, 7)
            for start in range(max(0, len(compact) - size + 1))
        }
        if any(gram in template_text for gram in grams):
            matched_requirements.append(item[:60])
        if len(matched_requirements) >= 8:
            break
    req_ratio = round(min(1.0, len(matched_requirements) / 2.0), 3) if matched_requirements else 0.0
    dims["requirements"] = {
        "matched": bool(matched_requirements),
        "score": req_ratio,
        "value": matched_requirements,
        "basis": (
            "命中技术/服务要求：" + "；".join(item[:24] for item in matched_requirements[:3])
            if matched_requirements
            else "技术/服务要求未与模板标题/页眉页脚重合"
        ),
    }
    return dims


def score_template(db, row: BidTemplate, profile: dict[str, Any]) -> dict[str, Any]:
    dims = _match_dimensions(db, row, profile)
    total_weight = sum(weight for _key, weight in DIMENSION_WEIGHTS) or 1.0
    raw = sum(float(dims[key]["score"]) * weight for key, weight in DIMENSION_WEIGHTS)
    score = round(100.0 * raw / total_weight, 1)
    basis = [
        {
            "dimension": key,
            "label": DIMENSION_LABELS.get(key, key),
            "matched": bool(dims[key]["matched"]),
            "score": float(dims[key]["score"]),
            "weight": weight,
            "value": dims[key]["value"],
            "reason": dims[key]["basis"],
        }
        for key, weight in DIMENSION_WEIGHTS
        if dims[key]["matched"] or key in {"industry", "category"}
    ]
    return {"score": score, "dimensions": dims, "basis": basis}


def match_templates(
    db,
    user,
    project_or_text,
    *,
    scope: str | None = None,
    enterprise_id: str | None = None,
    limit: int = 20,
    include_unpublished: bool = False,
) -> dict[str, Any]:
    """智能匹配：按项目画像（行业/类别/评分方法/招标类型/地区/特征/要求）
    给可见模板打分，返回匹配理由（basis）与维度明细。

    ``project_or_text`` 可为 :class:`Project`、项目 ID/ref（前缀/名称经
    ``pipeline.resolve_project``）或纯文本（关键词画像，不访问项目数据）。
    """

    from ..pipeline import resolve_project

    if isinstance(project_or_text, Project):
        profile = project_profile(db, project_or_text)
    elif isinstance(project_or_text, str):
        text = project_or_text.strip()
        if not text:
            raise TemplateError("匹配输入不能为空")
        project = None
        try:
            provider = resolve_project(db, text)
            # 仅当确实是项目 id / 名称时按项目画像匹配；否则按文本。
            if provider is not None:
                project = provider
        except Exception:  # noqa: BLE001 - 文本输入不一定是项目
            project = None
        if project is not None and project.id:
            profile = project_profile(db, project)
        else:
            profile = text_profile(text)
    else:
        raise TemplateError("匹配输入必须是项目或文本")

    rows = list_templates(
        db,
        user,
        scope=scope,
        enterprise_id=enterprise_id,
        include_disabled=False,
        limit=500,
    )
    scored: list[dict[str, Any]] = []
    for row in rows:
        if (
            not include_unpublished
            and row.scope == "enterprise"
            and row.review_status in {"rejected", "archived"}
        ):
            # 企业内草稿/待审核仍可用于匹配（成员可见），仅拒驳回/归档
            continue
        if (
            row.scope == "platform"
            and (not row.enabled or row.review_status != PUBLISHED)
            and not _is_admin(user)
        ):
            continue
        result = score_template(db, row, profile)
        # v0.35.0 RC1：平台发布模板即使未命中维度也应可被匹配到（说明未命中维度），
        # 否则已发布平台模板在无元数据或零命中场景下无法出现在匹配结果中。
        if (
            result["score"] <= 0
            and not result["basis"]
            and not (row.scope == "platform" and row.enabled and row.review_status == PUBLISHED)
        ):
            continue
        payload = template_payload(db, row, user)
        payload.update(
            {
                "score": result["score"],
                "match_score": result["score"],
                "basis": result["basis"],
                "dimensions": result["dimensions"],
            }
        )
        scored.append(payload)
    scored.sort(
        key=lambda item: (
            -float(item["score"]),
            -int(item.get("use_count") or 0),
            str(item.get("name") or ""),
        )
    )
    return {
        "profile": {
            "industry": profile.get("industry", ""),
            "category": profile.get("category", ""),
            "scoring_method": profile.get("scoring_method", ""),
            "tender_type": profile.get("tender_type", ""),
            "region": profile.get("region", ""),
            "features": list(profile.get("features") or [])[:20],
            "requirements": list(profile.get("requirements") or [])[:10],
        },
        "items": scored[: max(1, min(int(limit or 20), 100))],
    }


def text_profile(text: str) -> dict[str, Any]:
    """纯文本画像：从需求文本推断行业/评分方法/招标类型/地区/特征词。"""

    value = str(text or "").strip()
    industry = ""
    try:
        from ..rules.loader import list_packages

        best = 0
        for item in list_packages(include_hidden=True):
            if item.get("abstract") or item.get("error"):
                continue
            keywords = [
                str(keyword)
                for keyword in (item.get("keywords") or [])
                if keyword
            ]
            score = sum(len(keyword) for keyword in keywords if keyword in value)
            if score > best:
                best = score
                industry = str(item.get("project_type") or "")
    except Exception:  # noqa: BLE001
        industry = ""
    return {
        "project_id": "",
        "name": value[:120],
        "package": "",
        "industry": industry,
        "category": "",
        "package_title": "",
        "scoring_method": _scoring_method_code(value),
        "tender_type": _tender_type_code(value),
        "region": _region_code(value),
        "scoring_items": [],
        "requirements": [value[:200]] if value else [],
        "parameters": [],
        "facts": {},
        "features": _text_features(value),
        "text": value,
    }


def _text_features(text: str) -> list[str]:
    tokens = re.findall(r"[\u4e00-\u9fa5]{2,6}", text)
    seen: list[str] = []
    for token in tokens:
        if token not in seen:
            seen.append(token)
        if len(seen) >= 30:
            break
    return seen


# ------------------------------------------------------------------ 实例化


def instantiate_template(
    db,
    user,
    template_id: str,
    *,
    name: str | None = None,
    include_boq: bool = True,
    include_images: bool = True,
) -> Project:
    """从模板实例化新项目：复用 ``duplicate_project``，快照引用版本并计数。"""

    row = get_manageable_or_visible(db, user, template_id)
    if not row.enabled:
        raise TemplateError("模板已停用，不能用于创建项目")
    if row.scope == "platform" and row.review_status != PUBLISHED and not _is_admin(user):
        raise TemplateError("平台模板尚未发布，不能用于创建项目")
    if row.scope == "enterprise" and row.review_status in {REJECTED, ARCHIVED}:
        raise TemplateError("模板已驳回或归档，不能用于创建项目")

    source_project = _source_project(db, row)
    uid = _uid(user)
    try:
        new_project = duplicate_project(
            db,
            source_project,
            name=name,
            owner_id=uid or None,
            include_boq=include_boq,
            include_images=include_images,
        )
    except ValueError as exc:
        raise TemplateError(str(exc)) from exc
    except Exception as exc:
        new_id = getattr(exc, "duplicate_project_id", "")
        if new_id:
            shutil.rmtree(Path(settings.home) / "projects" / new_id, ignore_errors=True)
        raise

    version = db.scalar(
        select(BidTemplateVersion)
        .where(BidTemplateVersion.template_id == row.id)
        .order_by(BidTemplateVersion.version.desc())
        .limit(1)
    )
    meta = dict(new_project.meta or {})
    meta["template_source"] = {
        "template_id": row.id,
        "name": row.name,
        "scope": row.scope or "personal",
        "enterprise_id": row.enterprise_id,
        "version": int(row.version or 1),
        "version_id": version.id if version is not None else "",
        "file_sha256": row.file_sha256 or "",
        "source": "template_center",
    }
    new_project.meta = meta
    new_project.is_template = False
    row.use_count = int(row.use_count or 0) + 1
    db.flush()
    _audit(
        db,
        row,
        "template.instantiate",
        {
            "template_id": row.id,
            "template_version": int(row.version or 1),
            "version_id": version.id if version is not None else "",
            "project_id": new_project.id,
            "name": new_project.name,
            "include_boq": include_boq,
            "include_images": include_images,
        },
        user,
    )
    return new_project


def get_manageable_or_visible(db, user, template_id: str) -> BidTemplate:
    """实例化权限：可见即可用（个人仅创建人、企业成员、平台发布后公开）。"""

    row = get_visible_template(db, user, template_id)
    if row.scope == "personal" and not (_is_owner(row, user) or _is_admin(user)):
        raise LookupError("模板不存在")
    if (
        row.scope == "enterprise"
        and not _is_enterprise_owner(db, user, row.enterprise_id)
        and not _enterprise_member(db, user, row.enterprise_id)
    ):
        # 企业模板成员可读可用；仅 owner 可写，实例化属于使用。
        raise LookupError("模板不存在")
    return row


def _source_project(db, row: BidTemplate) -> Project:
    """模板对应的源项目：``meta.source_project_id``，否则生成一个承载结构的最小项目。

    实例化需要真实项目行作为深拷贝来源：优先使用模板登记的源项目（同一
    scope 可见）；没有时按模板文件建一个仅含元数据/占位大纲的基础项目，
    不伪造台账事实。
    """

    meta = row.meta if isinstance(row.meta, dict) else {}
    source_id = str(meta.get("source_project_id") or "")
    if source_id:
        origin = db.get(Project, source_id)
        if origin is not None:
            return origin
    # 模板中心上传的 docx 模板没有可复制的项目台账：创建一个带模板元数据
    # 的空项目作为复制源，模板文件路径写入 meta 供后续专业导出复用。
    base = Project(
        name=row.name,
        package=row.category or "weakcurrent-cabling",
        status="intake",
        owner_id=row.owner_id,
        meta={
            "template_center_source": {
                "template_id": row.id,
                "version": int(row.version or 1),
                "file_sha256": row.file_sha256 or "",
            }
        },
    )
    db.add(base)
    db.flush()
    return base


def version_summary(db, template_id: str) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(BidTemplateVersion)
            .where(BidTemplateVersion.template_id == template_id)
            .order_by(BidTemplateVersion.version.desc())
        )
    )
    return [version_payload(row) for row in rows]


def project_template_matches(db, user, project: Project, *, limit: int = 20) -> dict[str, Any]:
    """项目级模板匹配（只读）：画像来自真实台账/评分项，返回匹配理由。"""

    return match_templates(db, user, project, limit=limit)


__all__ = [
    "APPROVED",
    "ARCHIVED",
    "DIMENSION_LABELS",
    "DIMENSION_WEIGHTS",
    "DRAFT",
    "MAX_TEMPLATE_BYTES",
    "PENDING",
    "PUBLISHED",
    "REJECTED",
    "SCOPES",
    "STATES",
    "TEMPLATE_SUFFIXES",
    "VALID_TRANSITIONS",
    "TemplateError",
    "add_version",
    "can_read",
    "can_write",
    "compare_versions",
    "create_template",
    "decode_template_content",
    "delete_template",
    "get_manageable_or_visible",
    "get_manageable_template",
    "get_visible_template",
    "instantiate_template",
    "list_templates",
    "list_versions",
    "match_templates",
    "project_profile",
    "project_template_matches",
    "score_template",
    "template_payload",
    "text_profile",
    "update_template",
    "version_payload",
    "version_summary",
]
