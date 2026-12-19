"""最终交付服务（v0.35.3 P1-02）：不可变候选文件 → 独立质检 → 最终门禁 → 原子发布。

问题背景（v0.35.2）：HTTP ``POST /projects/{ref}/export`` 在短事务里过门禁、
事务外重新渲染 DOCX/PDF 并直接返回 —— 门禁检查的 artifact 与最终下载字节
不是同一份文件。本模块把 final 交付改为「先产候选、再检候选、过门禁、最后
原子发布并返回已发布文件」，保证：

    candidate.sha256 == quality_report.artifact_sha256 == published.sha256
    （适用暗标时）== anonymization_job.sanitized_sha256

状态机（``FinalDelivery.status``，落库 ``final_deliveries`` 表）：

    candidate -> validating -> approved -> published
                 |             |            |
                 v             v            v
              rejected      rejected     recovery_required（发布后核对失败）
    generating/failed：生成候选或发布 IO 失败（无任何正式交付件可下载）

并发：
* ``(project_id, version)`` 唯一约束 + 「每个项目只有一条非终态 release_key」
  的 ``(project_id, active_key)`` 唯一约束，两个并发 final 交付只有一个能建立
  候选（唯一冲突 → 409「另一个最终交付正在进行」）；
* 状态跃迁全部用条件 UPDATE（CAS）并检查受影响行数；
* 发布到 ``deliverables/<sha12>-<filename>`` 采用「先写唯一临时文件 → fsync →
  os.replace」；同名目标已存在且内容一致视为已发布（幂等重试），内容不一致则
  拒绝覆盖（不可变）；
* 文件已发布但 DB 提交失败时，下一次事务看到同一 sha256 已有 ``DeliveryArtifact``
  且候选/质检记录仍在 → 可恢复重试，或由 ``reconcile_final_deliveries`` 周期核对
  并把缺失的 artifact/发布记录补齐或标记 ``recovery_required``。

入口：``deliver_final(db_factory, ...)`` 供 HTTP（context 里带用户的 current_user）、
CLI 与 MCP 共用；三个入口不各自实现绕过逻辑。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from . import audit as audit_module
from .config import settings
from .db import session_scope
from .export_gate import (
    DEFAULT_EXPORT_PURPOSE,
    ExportGateError,
    delivery_qa_state,
    enforce_export_gate,
)
from .models import (
    DeliveryArtifact,
    DeliveryQaCheck,
    FinalDelivery,
    Project,
    QualityReport,
    new_id,
    utcnow,
)

logger = logging.getLogger("bidcraft.final_delivery")

#: final 交付支持的格式（仅 DOCX）。
#: v0.35.3 RC2：PDF 由 LibreOffice 转换生成且字节不确定（含时间戳/ID），当前
#: 暗标脱敏引擎仅覆盖 DOCX，无法保证 candidate.pdf.sha256 ==
#: anonymization.sanitized_sha256；在具备 PDF 原生脱敏/证据绑定能力前，PDF
#: 只能用于 draft/preview 导出，purpose=final 一律拒绝。未来 PDF final 准入
#: 要求见 docs/development/v0.35.3/rc2/PDF_FINAL_DELIVERY_POLICY_REPORT.md。
FINAL_FORMATS = ("docx",)
#: 已知但暂不支持正式最终交付的格式（给出稳定的错误文案而不是笼统的格式错误）。
UNSUPPORTED_FINAL_FORMATS = ("pdf",)
PDF_FINAL_MESSAGE = (
    "PDF 暂不支持作为正式最终交付件：暗标脱敏与最终交付复核目前基于 DOCX，"
    "PDF 转换结果不确定，无法完成脱敏副本 SHA256 证据绑定；请使用 format=docx "
    "完成最终交付，PDF 仅可用于 draft/preview 导出"
)
#: 状态机。
STATUS_GENERATING = "generating"
STATUS_CANDIDATE = "candidate"
STATUS_VALIDATING = "validating"
STATUS_APPROVED = "approved"
STATUS_PUBLISHED = "published"
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"
STATUS_RECOVERY_REQUIRED = "recovery_required"
ACTIVE_STATUSES = (
    STATUS_GENERATING,
    STATUS_CANDIDATE,
    STATUS_VALIDATING,
    STATUS_APPROVED,
)


class FinalDeliveryError(Exception):
    """最终交付失败；``status`` 沿用 HTTP 语义（409 门禁 / 400 参数 / 500 IO）。"""

    def __init__(self, status: int, message: str, *, delivery_id: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.delivery_id = delivery_id


def _safe_name(project_name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "", project_name or "").strip() or "BidCraft"


def _label(fmt: str) -> str:
    return "投标文件" if fmt in {"docx", "pdf"} else "事实台账"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_dir(folder: Path) -> None:
    """尽力把目录项变更刷盘（os.replace 后目录项持久化）；不支持的平台忽略。"""

    try:
        fd = os.open(str(folder), os.O_RDONLY)
    except OSError:  # pragma: no cover - 平台不支持目录打开
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - 某些文件系统/容器不支持目录 fsync
        pass
    finally:
        os.close(fd)


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        _fsync_dir(target.parent)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover - best effort cleanup
                pass


def _project_root(project_id: str) -> Path:
    return settings.project_dir(project_id).resolve()


def _safe_project_path(project_id: str, raw: str | Path | None, *, subdir: str = "") -> Path | None:
    """把数据库里的路径规范化为项目目录内的绝对路径；趁界（含符号链接逃逸）返回 None。

    所有「数据库记录里的文件路径 → 读写」都必须经过本函数：
    * 拒绝空值；
    * 相对路径按项目目录解析；
    * 解析符号链接后必须仍在项目目录（或指定子目录）之内。
    """

    text = str(raw or "").strip()
    if not text:
        return None
    root = _project_root(project_id)
    base = (root / subdir).resolve() if subdir else root
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):  # pragma: no cover - 循环符号链接等
        return None
    if resolved != base and base not in resolved.parents:
        return None
    return resolved


def _is_within(base: Path, target: Path) -> bool:
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError):  # pragma: no cover
        return False
    return resolved == base or base in resolved.parents


def _candidate_path_ok(project_id: str, delivery_id: str, raw: str | Path | None) -> Path | None:
    """候选文件必须位于 ``project_dir/final_delivery/<delivery_id>/`` 目录内。"""

    text = str(raw or "").strip()
    if not text:
        return None
    candidate_dir = (_project_root(project_id) / "final_delivery" / delivery_id).resolve()
    path = Path(text)
    if not path.is_absolute():
        path = _project_root(project_id) / path
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):  # pragma: no cover
        return None
    if candidate_dir not in resolved.parents:
        return None
    return resolved


def _delivery_payload(row: FinalDelivery) -> dict[str, Any]:
    from .clock import iso_beijing

    return {
        "id": row.id,
        "project_id": row.project_id,
        "status": row.status,
        "format": row.file_format,
        "version": row.version,
        "filename": row.filename,
        "sha256": row.sha256,
        "size": row.size,
        "candidate_path": row.candidate_path,
        "published_path": row.published_path,
        "artifact_id": row.artifact_id,
        "quality_report_id": row.quality_report_id,
        "qa_check_id": row.qa_check_id,
        "anonymization_sha256": row.anonymization_sha256,
        "forced": bool(row.forced),
        "force_reason": row.force_reason or "",
        "rejection_reason": row.rejection_reason or "",
        "actor": row.actor or "",
        "created_at": iso_beijing(row.created_at),
        "approved_at": iso_beijing(row.approved_at) if row.approved_at else None,
        "published_at": iso_beijing(row.published_at) if row.published_at else None,
    }


# --------------------------------------------------------------------------- #
# 候选生成 / 质检 / 门禁 / 发布
# --------------------------------------------------------------------------- #


def _render_candidate(
    fmt: str,
    target: Path,
    *,
    ledger,
    nodes: list[dict[str, Any]],
    image_resolver=None,
    image_policy=None,
    template=None,
    professional: bool = False,
    base_template=None,
) -> Path:
    """把「当前项目数据」渲染成候选文件（只写候选路径，不触碰 output/ 正式名）。"""

    from .export.docx import export_docx

    if fmt == "docx":
        path = export_docx(
            target,
            ledger,
            nodes,
            image_resolver=image_resolver,
            image_policy=image_policy,
            template=template,
            professional=professional,
            base_template=base_template,
        )
        _require_docx_integrity(path)
        return path
    if fmt == "pdf":
        from .export.pdf import PdfExportError, export_pdf

        docx_path = target.with_suffix(".docx")
        export_docx(
            docx_path,
            ledger,
            nodes,
            image_resolver=image_resolver,
            image_policy=image_policy,
            template=template,
            professional=professional,
            base_template=base_template,
        )
        _require_docx_integrity(docx_path)
        try:
            path = export_pdf(docx_path, target)
        except PdfExportError as exc:
            raise FinalDeliveryError(500, str(exc)) from exc
        return path
    raise FinalDeliveryError(400, "final 最终交付只支持 docx")


def _require_docx_integrity(path: Path) -> None:
    from .documents.validator import validate_docx_package

    report = validate_docx_package(path)
    errors = [item for item in report.get("issues", []) if item.get("severity") == "error"]
    if errors:
        raise FinalDeliveryError(
            500,
            "导出文档完整性校验失败：" + str(errors[0].get("message") or errors[0]),
        )


def _next_version(db, project_id: str) -> int:
    current = db.scalar(
        select(FinalDelivery.version)
        .where(FinalDelivery.project_id == project_id)
        .order_by(FinalDelivery.version.desc())
        .limit(1)
    )
    return int(current or 0) + 1


def _register_artifact(db, project_id: str, *, path: Path, filename: str, fmt: str, actor: str) -> DeliveryArtifact:
    """登记交付件（同 project+sha256+format 复用同一 artifact 行）。"""

    digest = _sha256_file(path)
    size = path.stat().st_size
    existing = db.scalar(
        select(DeliveryArtifact).where(
            DeliveryArtifact.project_id == project_id,
            DeliveryArtifact.sha256 == digest,
            DeliveryArtifact.file_format == fmt,
        )
    )
    if existing is not None:
        existing.stored_path = str(path)
        existing.size = size
        if filename:
            existing.filename = filename
        db.flush()
        return existing
    artifact = DeliveryArtifact(
        project_id=project_id,
        filename=filename,
        stored_path=str(path),
        sha256=digest,
        size=size,
        file_format=fmt,
        uploaded_by=actor,
    )
    db.add(artifact)
    db.flush()
    return artifact


def _run_candidate_qa(db, project: Project, artifact: DeliveryArtifact, *, actor: str) -> tuple[DeliveryQaCheck, QualityReport]:
    """对候选文件本身执行交付质检（真实解析候选字节流）。"""

    from .evaluation.delivery_quality import build_delivery_report

    previous = db.scalar(
        select(QualityReport)
        .where(QualityReport.project_id == project.id, QualityReport.source == "delivery")
        .order_by(QualityReport.report_version.desc())
        .limit(1)
    )
    report, check = build_delivery_report(
        db,
        project,
        artifact,
        report_type="full",
        created_by=actor or "system",
        previous_report_id=previous.id if previous is not None else None,
    )
    audit_module.record_audit(
        db,
        project.id,
        "delivery_qa.run",
        {
            "check_id": check.id,
            "report_id": report.id,
            "artifact_id": artifact.id,
            "artifact_sha256": artifact.sha256,
            "report_type": "full",
            "status": check.status,
            "verdict": report.verdict,
            "source": "final_delivery",
        },
    )
    return check, report


def _cas_status(db, delivery_id: str, from_statuses: tuple[str, ...], to_status: str, **fields: Any) -> bool:
    values: dict[str, Any] = {"status": to_status, "updated_at": utcnow(), **fields}
    result = db.execute(
        update(FinalDelivery)
        .where(FinalDelivery.id == delivery_id, FinalDelivery.status.in_(list(from_statuses)))
        .values(**values)
    )
    return bool(result.rowcount)


def _anonymization_sha_for(db, project_id: str) -> str:
    from .collaboration.workflow import _condition_blind_check

    project = db.get(Project, project_id)
    if project is None:
        return ""
    blind = _condition_blind_check(db, project)
    value = blind.get("sanitized_sha256") if isinstance(blind, dict) else ""
    return str(value or "")


def _fail_gate(
    db, delivery_id: str, message: str, *, status: int = 409
) -> FinalDeliveryError:
    """把候选标记 rejected 并释放 active claim（独立短事务，确保状态落库）。

    ``status`` 保留原始门禁语义（400 原因不合规 / 403 无权限 / 409 未处置）。
    """

    try:
        with session_scope() as cleanup_db:
            row = cleanup_db.get(FinalDelivery, delivery_id)
            if row is not None:
                cleanup_db.execute(
                    update(FinalDelivery)
                    .where(
                        FinalDelivery.id == delivery_id,
                        FinalDelivery.status.in_(
                            [STATUS_CANDIDATE, STATUS_VALIDATING, STATUS_APPROVED]
                        ),
                    )
                    .values(
                        status=STATUS_REJECTED,
                        rejection_reason=message[:1000],
                        active_key=None,
                        updated_at=utcnow(),
                    )
                )
    except Exception:  # noqa: BLE001 - 标记失败不得掩盖门禁错误
        logger.warning("标记最终交付 rejected 失败 delivery=%s", delivery_id, exc_info=True)
    return FinalDeliveryError(status, message, delivery_id=delivery_id)


def _resolve_publication_path(project_id: str, fmt: str, sha256: str, filename: str) -> Path:
    from .api.shared import _safe_filename

    root = _project_root(project_id)
    folder = (root / "deliverables").resolve()
    folder.mkdir(parents=True, exist_ok=True)
    if not _is_within(root, folder) or folder.is_symlink():
        raise FinalDeliveryError(500, "交付目录异常，已拒绝发布")
    safe = _safe_filename(filename, f"bid.{fmt}")
    target = folder / f"{sha256[:12]}-{safe}"
    index = 1
    while target.exists() and _sha256_file(target) != sha256:
        target = folder / f"{sha256[:12]}-{index}-{safe}"
        index += 1
    if not _is_within(folder, target):
        raise FinalDeliveryError(500, "交付文件路径越界，已拒绝发布")
    return target


def _publish_file(project_id: str, fmt: str, sha256: str, filename: str, candidate_path: Path) -> Path:
    """把候选文件原子发布到 deliverables/（不可变：同 sha 同名幂等复用，异内容换名）。"""

    if not candidate_path.is_file():
        raise FinalDeliveryError(409, "候选文件不存在，无法发布")
    if not _is_within(_project_root(project_id), candidate_path):
        raise FinalDeliveryError(409, "候选文件不在项目目录内，已拒绝发布")
    target = _resolve_publication_path(project_id, fmt, sha256, filename)
    if target.exists() and _sha256_file(target) == sha256:
        return target
    data = candidate_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise FinalDeliveryError(409, "候选文件在质检后被修改（sha256 不一致），已拒绝发布")
    _atomic_write(target, data)
    if _sha256_file(target) != sha256:
        # 极端 IO 故障：删掉坏文件再报错，绝不留可下载的坏交付件。
        try:
            target.unlink()
        except OSError:  # pragma: no cover
            pass
        raise FinalDeliveryError(500, "发布最终交付文件失败（写入后校验不一致）")
    return target


def deliver_final(
    *,
    project_id: str,
    fmt: str,
    actor: str = "",
    actor_user_id: str = "",
    force: bool = False,
    force_reason: str = "",
    authorize_force: Callable[[], None] | None = None,
    source: str = "http",
) -> dict[str, Any]:
    """执行一次完整的最终交付：候选 → 质检 → 门禁 → 原子发布 → 审计。

    返回 ``{"id", "status", "sha256", "path", "filename", "version", ...}``；
    调用方读取 ``path`` 返回给用户（与已质检文件字节一致）。
    门禁失败抛 ``FinalDeliveryError(409, ...)`` 且不留任何正式交付件。
    """

    fmt = (fmt or "").lower()
    if fmt in UNSUPPORTED_FINAL_FORMATS:
        raise FinalDeliveryError(400, PDF_FINAL_MESSAGE)
    if fmt not in FINAL_FORMATS:
        raise FinalDeliveryError(400, "final 最终交付只支持 docx")
    if force:
        # v0.35.3 RC2：强制最终交付必须携带明确的授权回调（HTTP 传入真实的
        # owner/admin 角色校验；CLI 传入显式的本机管理员边界；MCP 默认不传 →
        # 直接拒绝）。缺少授权上下文时 fail-closed，不允许「不传回调即放行」。
        if authorize_force is None:
            raise FinalDeliveryError(
                403,
                "强制最终交付缺少授权上下文：仅项目负责人/管理员可强制最终交付"
                + ("（当前入口不支持强制最终交付）" if source == "mcp" else ""),
            )
        reason = (force_reason or "").strip()
        if len(reason) < 4:
            raise FinalDeliveryError(400, "强制最终交付必须填写不少于 4 个字的原因")
    # ---- 1) 短事务：门禁预检 + 取渲染快照 + 建立候选行 ----
    with session_scope() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise FinalDeliveryError(404, "项目不存在")
        project_name = project.name
        # 过程门禁先行（未处置阻断/过期引用/章节未确认）；失败立即抛，不建候选。
        try:
            enforce_export_gate(
                db,
                project_id,
                fmt,
                force=force,
                force_reason=force_reason,
                source=source,
                authorize_force=authorize_force,
                require_confirmed_chapters=True,
                purpose=DEFAULT_EXPORT_PURPOSE,
            )
        except ExportGateError as exc:
            raise FinalDeliveryError(exc.status, str(exc)) from exc
        except HTTPException as exc:
            # authorize_force（如 _require_owner）抛出的 HTTP 权限异常：
            # 收敛为 FinalDeliveryError 并释放并发占位，保持原状态码。
            raise FinalDeliveryError(exc.status_code, str(exc.detail or "权限不足")) from exc
        from . import images
        from .export import templates as export_templates
        from .generation.outline import load_outline
        from .ledger import load_ledger

        ledger = load_ledger(db, project_id)
        nodes = load_outline(db, project_id)
        if not nodes or not any(node.get("body") for node in nodes):
            raise FinalDeliveryError(409, "还没有正文，请先生成或编写章节")
        image_resolver = images.url_resolver(project_id)
        image_policy = images.get_policy(project)
        template = export_templates.load(project)
        export_meta = dict(project.meta or {})
        professional = bool(export_meta.get("export_professional"))
        base_template = export_meta.get("export_base_template") or None
        # 并发保护：唯一约束 (project_id, active_key='active') —— 先 claim 抢占。
        delivery_id = new_id()
        version = _next_version(db, project_id)
        row = FinalDelivery(
            id=delivery_id,
            project_id=project_id,
            status=STATUS_GENERATING,
            file_format=fmt,
            version=version,
            actor=actor or "system",
            active_key="active",
        )
        db.add(row)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise FinalDeliveryError(409, "该项目已有另一个最终交付正在进行，请稍后重试") from exc
        # 候选目录：项目私有 tmp 目录，绝不覆盖 output/ 正式名。
        candidate_dir = settings.project_dir(project_id) / "final_delivery" / delivery_id
        candidate_dir.mkdir(parents=True, exist_ok=True)
        candidate_path = candidate_dir / f"candidate.{fmt}"
        row.candidate_path = str(candidate_path)
        db.flush()

    # ---- 2) 事务外渲染候选文件并计算指纹 ----
    try:
        rendered = _render_candidate(
            fmt,
            candidate_path,
            ledger=ledger,
            nodes=nodes,
            image_resolver=image_resolver,
            image_policy=image_policy,
            template=template,
            professional=professional,
            base_template=base_template,
        )
        digest = _sha256_file(rendered)
        size = rendered.stat().st_size
        filename = f"{_safe_name(project_name)[:60]}-{_label(fmt)}{rendered.suffix}"
    except FinalDeliveryError as exc:
        _mark_failed(delivery_id, str(exc))
        raise
    except Exception as exc:  # noqa: BLE001 - 渲染失败统一收敛，不留半成品
        _mark_failed(delivery_id, f"候选文件生成失败：{type(exc).__name__}")
        raise FinalDeliveryError(500, "候选文件生成失败，请稍后重试", delivery_id=delivery_id) from exc

    # ---- 3) 短事务：candidate → validating，登记候选 artifact 并对其质检 ----
    with session_scope() as db:
        row = db.get(FinalDelivery, delivery_id)
        if row is None or not _cas_status(
            db, delivery_id, (STATUS_GENERATING,), STATUS_CANDIDATE, sha256=digest, size=size, filename=filename
        ):
            raise FinalDeliveryError(409, "最终交付候选状态已变化，请重试", delivery_id=delivery_id)
        artifact = _register_artifact(
            db, project_id, path=rendered, filename=f"candidate-{delivery_id}.{fmt}", fmt=fmt, actor=actor or "system"
        )
        row = db.get(FinalDelivery, delivery_id)
        row.artifact_id = artifact.id
        db.flush()
        if not _cas_status(db, delivery_id, (STATUS_CANDIDATE,), STATUS_VALIDATING):
            raise FinalDeliveryError(409, "最终交付候选状态已变化，请重试", delivery_id=delivery_id)
        check, report = _run_candidate_qa(db, db.get(Project, project_id), artifact, actor=actor)
        row = db.get(FinalDelivery, delivery_id)
        row.qa_check_id = check.id
        row.quality_report_id = report.id
        db.flush()

    # ---- 4) 短事务：最终门禁校验（绑定候选指纹）+ approved 跃迁 ----
    with session_scope() as db:
        row = db.get(FinalDelivery, delivery_id)
        if row is None:
            raise FinalDeliveryError(409, "最终交付候选不存在", delivery_id=delivery_id)
        # 4.1 候选文件在质检后不得被改动
        current = _sha256_file(Path(row.candidate_path)) if Path(row.candidate_path).is_file() else ""
        if current != digest:
            raise _fail_gate(db, delivery_id, "候选文件在质检后被修改（sha256 不一致），请重新执行最终交付")
        # 4.2 报告必须绑定本候选 artifact 与指纹
        report = db.get(QualityReport, row.quality_report_id) if row.quality_report_id else None
        check = db.get(DeliveryQaCheck, row.qa_check_id) if row.qa_check_id else None
        if (
            report is None
            or check is None
            or report.project_id != project_id
            or (report.artifact_id or "") != (row.artifact_id or "")
            or (report.artifact_sha256 or "") != digest
            or (check.artifact_sha256 or "") != digest
        ):
            raise _fail_gate(db, delivery_id, "最终交付质检报告与候选文件指纹不一致，已拒绝发布")
        # 4.3 暗标绑定（仅当项目已运行过有效暗标任务时要求）
        expected_anon = _anonymization_sha_for(db, project_id)
        row.anonymization_sha256 = expected_anon or None
        try:
            # 4.4 统一最终门禁：delivery_qa passed/waived + 暗标条件 + 里程碑
            enforce_export_gate(
                db,
                project_id,
                fmt,
                force=force,
                force_reason=force_reason,
                source=source,
                authorize_force=authorize_force,
                require_confirmed_chapters=True,
                purpose="final",
            )
        except ExportGateError as exc:
            raise _fail_gate(db, delivery_id, str(exc), status=exc.status) from exc
        except HTTPException as exc:
            # authorize_force 抛出的权限异常：释放占位并保持原状态码。
            raise _fail_gate(
                db, delivery_id, str(exc.detail or "权限不足"), status=exc.status_code
            ) from exc
        # 4.5 暗标指纹一致性（若项目有暗标任务则必须 == 候选指纹）
        if expected_anon and expected_anon != digest:
            raise _fail_gate(
                db,
                delivery_id,
                "候选文件不是暗标脱敏副本（sha256 与 sanitized_sha256 不一致），请使用脱敏副本作为最终交付件",
            )
        # 4.6 门禁读取的当前交付质检报告必须就是本候选的报告（非其它历史报告）
        state = delivery_qa_state(db, project_id)
        if (state.get("artifact_sha256") or "") != digest or (state.get("report_id") or "") != (report.id if report else ""):
            raise _fail_gate(db, delivery_id, "当前交付质检状态不属于本次候选文件，请重新执行最终交付")
        if not _cas_status(
            db,
            delivery_id,
            (STATUS_VALIDATING,),
            STATUS_APPROVED,
            approved_at=utcnow(),
            forced=bool(force),
            force_reason=(force_reason or "").strip() if force else "",
        ):
            raise FinalDeliveryError(409, "最终交付候选状态已变化，请重试", delivery_id=delivery_id)

    # ---- 5) 发布文件（事务外 IO） + 短事务发布记录 ----
    # 5a) 发布前最后核对：项目仍在且候选仍在项目目录内（防止项目在 approved 后被删）
    try:
        with session_scope() as db:
            row = db.get(FinalDelivery, delivery_id)
            if row is None or row.status != STATUS_APPROVED:
                raise FinalDeliveryError(409, "最终交付候选状态已变化，请重试", delivery_id=delivery_id)
            if db.get(Project, project_id) is None:
                raise FinalDeliveryError(409, "项目已被删除，无法发布最终交付件", delivery_id=delivery_id)
    except FinalDeliveryError:
        _mark_failed(delivery_id, "发布前核对失败")
        raise
    published: Path | None = None
    try:
        published = _publish_file(project_id, fmt, digest, filename, Path(rendered))
    except FinalDeliveryError as exc:
        _mark_failed(delivery_id, exc.message)
        raise
    except Exception as exc:  # noqa: BLE001
        _mark_failed(delivery_id, f"发布失败：{type(exc).__name__}")
        raise FinalDeliveryError(500, "发布最终交付文件失败", delivery_id=delivery_id) from exc
    # 注：不在发布记录事务之前额外写库——单次提交成功语义保持「DB 提交失败即无确认发布」。
    # 若进程在「文件已落盘」与「发布记录提交」之间崩溃，记录停在 approved（recovery_required
    # 经对账后）且 deliverables/ 里存在 sha256 与候选一致的文件：recover_final_delivery 通过
    # 候选 SHA256、质检报告、artifact 证据一致时安全恢复发布记录；提交失败时直接清理文件。
    try:
        with session_scope() as db:
            row = db.get(FinalDelivery, delivery_id)
            if row is None:
                raise FinalDeliveryError(409, "最终交付候选不存在", delivery_id=delivery_id)
            # 发布后的正式 artifact：指向已发布文件（与候选 sha 相同）
            artifact = _register_artifact(
                db,
                project_id,
                path=published,
                filename=filename,
                fmt=fmt,
                actor=actor or "system",
            )
            row.published_path = str(published)
            row.published_sha256 = digest
            row.status = STATUS_PUBLISHED
            row.published_at = utcnow()
            row.active_key = None
            row.artifact_id = artifact.id
            db.flush()
            from .clock import iso_beijing

            audit_module.record_audit(
                db,
                project_id,
                "export.final",
                {
                    "delivery_id": delivery_id,
                    "candidate_id": delivery_id,
                    "quality_report_id": row.quality_report_id,
                    "qa_check_id": row.qa_check_id,
                    "artifact_id": artifact.id,
                    "sha256": digest,
                    "anonymization_sha256": row.anonymization_sha256 or "",
                    "format": fmt,
                    "version": row.version,
                    "filename": filename,
                    "gate": "passed",
                    "forced": bool(force),
                    "force_reason": row.force_reason or "",
                    "actor": actor or "system",
                    "user_id": actor_user_id or "",
                    "delivered_at": iso_beijing(row.published_at),
                    "source": source,
                },
                actor={"id": actor_user_id or None, "username": actor or "system"},
            )
            result = _delivery_payload(row)
            result["path"] = str(published)
    except FinalDeliveryError:
        raise
    except Exception as exc:  # noqa: BLE001 - DB 提交失败：删除已发布文件，避免留下无记录可下载件
        logger.exception("最终交付发布记录提交失败 delivery=%s", delivery_id)
        removed = True
        try:
            if published is not None and published.exists():
                published.unlink()
                _fsync_dir(published.parent)
        except OSError:  # pragma: no cover
            removed = False
        if removed:
            _mark_failed(delivery_id, f"发布记录提交失败：{type(exc).__name__}")
            raise FinalDeliveryError(500, "最终交付记录提交失败，未生成正式交付件", delivery_id=delivery_id) from exc
        # 删除失败：文件仍留在 deliverables/，不得静默伪造「无文件」——标 recovery_required
        # 供对账/恢复处理（文件指纹已记录，不会成为可下载的正式件）。
        _mark_recovery_required(delivery_id, f"发布记录提交失败且清理文件失败：{type(exc).__name__}")
        raise FinalDeliveryError(
            500, "最终交付记录提交失败且残留文件待人工核对（recovery_required）", delivery_id=delivery_id
        ) from exc
    return result


def _mark_failed(delivery_id: str, message: str) -> None:
    try:
        with session_scope() as db:
            row = db.get(FinalDelivery, delivery_id)
            if row is None:
                return
            row.status = STATUS_FAILED
            row.rejection_reason = message[:1000]
            row.active_key = None
            row.updated_at = utcnow()
    except Exception:  # noqa: BLE001 - 失败收尾不得掩盖原始异常
        logger.warning("标记最终交付失败状态出错 delivery=%s", delivery_id, exc_info=True)


def _record_published_path(delivery_id: str, published: Path) -> None:
    """记录「文件已发布到 deliverables/」的待提交标记（不改变状态；失败不致命）。"""

    try:
        with session_scope() as db:
            row = db.get(FinalDelivery, delivery_id)
            if row is None or row.status != STATUS_APPROVED:
                return
            row.published_path = str(published)
            row.published_sha256 = row.sha256
            row.updated_at = utcnow()
    except Exception:  # noqa: BLE001 - 标记失败不影响主流程（后续发布记录事务会写入）
        logger.warning("记录最终交付发布路径标记失败 delivery=%s", delivery_id, exc_info=True)


def _mark_recovery_required(delivery_id: str, message: str) -> None:
    try:
        with session_scope() as db:
            row = db.get(FinalDelivery, delivery_id)
            if row is None:
                return
            row.status = STATUS_RECOVERY_REQUIRED
            row.rejection_reason = message[:1000]
            row.active_key = None
            row.updated_at = utcnow()
    except Exception:  # noqa: BLE001
        logger.warning("标记最终交付 recovery_required 出错 delivery=%s", delivery_id, exc_info=True)


def get_delivery(db, project_id: str, delivery_id: str) -> FinalDelivery | None:
    row = db.get(FinalDelivery, delivery_id)
    if row is None or row.project_id != project_id:
        return None
    return row


def list_deliveries(db, project_id: str, limit: int = 20) -> list[FinalDelivery]:
    return list(
        db.scalars(
            select(FinalDelivery)
            .where(FinalDelivery.project_id == project_id)
            .order_by(FinalDelivery.version.desc(), FinalDelivery.id.desc())
            .limit(limit)
        )
    )


def delivery_payload(row: FinalDelivery) -> dict[str, Any]:
    return _delivery_payload(row)


# --------------------------------------------------------------------------- #
# 对账 / 恢复（周期核对：DB 记录 ↔ 物理文件一致）
# --------------------------------------------------------------------------- #


def reconcile_final_deliveries(db, project_id: str | None = None) -> dict[str, Any]:
    """核对最终交付记录与物理文件，发现不一致时告警并把记录标为 recovery_required。

    规则（只做标记与统计，不删除、不发布；安全恢复走 ``recover_final_delivery``）：
    * ``published``：published_path 必须位于项目 deliverables/ 内且存在、sha256 ==
      published_sha256；否则改标 ``recovery_required`` 并记 ``delivery.reconcile`` 审计；
    * 非终态记录长期停滞（> 3600s）→ ``recovery_required`` 并释放 active 占位；
    * 物理发布目录里不被本项目任何 FinalDelivery / DeliveryArtifact 引用的孤儿文件
      （按项目目录 + 物理路径规范化后比较，不依赖全局 basename）。
    """

    query = select(FinalDelivery)
    if project_id:
        query = query.where(FinalDelivery.project_id == project_id)
    issues: list[dict[str, Any]] = []
    for row in db.scalars(query):
        if row.status == STATUS_PUBLISHED:
            path = _safe_project_path(row.project_id, row.published_path, subdir="deliverables")
            if path is None or not path.is_file():
                issues.append({"id": row.id, "project_id": row.project_id, "reason": "published_file_missing"})
                row.status = STATUS_RECOVERY_REQUIRED
                row.updated_at = utcnow()
                audit_module.record_audit(db, row.project_id, "delivery.reconcile", dict(issues[-1]))
            elif row.published_sha256 and _sha256_file(path) != row.published_sha256:
                issues.append({"id": row.id, "project_id": row.project_id, "reason": "published_file_changed"})
                row.status = STATUS_RECOVERY_REQUIRED
                row.updated_at = utcnow()
                audit_module.record_audit(db, row.project_id, "delivery.reconcile", dict(issues[-1]))
        elif row.status in ACTIVE_STATUSES and row.created_at is not None:
            age = (utcnow() - row.created_at).total_seconds()
            if age > 3600:
                issues.append({"id": row.id, "project_id": row.project_id, "reason": "stalled_active_delivery"})
                row.status = STATUS_RECOVERY_REQUIRED
                row.active_key = None
                row.updated_at = utcnow()
                audit_module.record_audit(db, row.project_id, "delivery.reconcile", dict(issues[-1]))
    orphan_files = _orphan_deliverable_files(db, project_id)
    return {"issues": issues, "orphan_files": orphan_files}


def _orphan_deliverable_files(db, project_id: str | None = None) -> list[str]:
    """deliverables/ 下不被本项目任何 DeliveryArtifact/FinalDelivery 引用的文件。

    v0.35.3 RC2：按「项目目录 + 规范化物理路径」比较——不再用全局 basename 集合
    （两个项目存在同名文件时会互相被当成已引用而漏报）；也不跟随符号链接逃逸。
    """

    if project_id:
        project_ids = [project_id]
    else:
        rows = list(db.scalars(select(FinalDelivery.project_id).distinct()))
        ids = {str(item) for item in rows if item}
        arts = list(db.scalars(select(DeliveryArtifact.project_id).distinct()))
        ids |= {str(item) for item in arts if item}
        root = settings.home / "projects"
        if root.is_dir():
            ids |= {path.name for path in root.iterdir() if path.is_dir()}
        project_ids = sorted(ids)

    orphans: list[str] = []
    for pid in project_ids:
        folder = settings.project_dir(pid) / "deliverables"
        if not folder.is_dir() or folder.is_symlink():
            continue
        root = _project_root(pid)
        referenced: set[Path] = set()
        for artifact in db.scalars(
            select(DeliveryArtifact).where(DeliveryArtifact.project_id == pid)
        ):
            target = _safe_project_path(pid, artifact.stored_path)
            if target is not None:
                referenced.add(target)
        for row in db.scalars(select(FinalDelivery).where(FinalDelivery.project_id == pid)):
            for raw in (row.published_path, row.candidate_path):
                target = _safe_project_path(pid, raw)
                if target is not None:
                    referenced.add(target)
        for path in sorted(folder.iterdir()):
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                continue
            if path.is_symlink():
                orphans.append(f"{pid}/{path.name} (symlink)")
                continue
            resolved = path.resolve(strict=False)
            if not _is_within(root, resolved):
                orphans.append(f"{pid}/{path.name} (outside_project)")
                continue
            if path.is_file() and resolved not in referenced:
                orphans.append(f"{pid}/{path.name}")
    return sorted(orphans)


# --------------------------------------------------------------------------- #
# v0.35.3 RC2：安全恢复（进程中断 / DB 提交失败 / 发布后文件缺失或篡改）
# --------------------------------------------------------------------------- #


def _recovery_target(db, row: FinalDelivery) -> dict[str, Any]:
    """判断一条记录是否可以安全恢复发布（纯只读校验，不写库）。"""

    project_id = row.project_id
    digest = row.sha256 or ""
    if row.status == STATUS_FAILED:
        return {"recoverable": False, "action": "none", "reason": "记录已失败终态；如需重新交付请重新执行最终交付"}
    if row.status == STATUS_REJECTED:
        return {"recoverable": False, "action": "none", "reason": "记录已被门禁拒绝；需修复问题后重新执行最终交付"}
    if row.status == STATUS_PUBLISHED:
        path = _safe_project_path(project_id, row.published_path, subdir="deliverables")
        if path is not None and path.is_file() and (not row.published_sha256 or _sha256_file(path) == row.published_sha256):
            return {"recoverable": True, "action": "consistent", "reason": "正式交付件与记录一致，无需恢复"}
        return {
            "recoverable": False,
            "action": "mark_recovery_required",
            "reason": "正式交付文件缺失或指纹不一致，不能自动以其他文件替代；请人工核对",
        }
    if row.status == STATUS_GENERATING:
        return {
            "recoverable": False,
            "action": "mark_recovery_required",
            "reason": "候选文件尚未完成生成（无 SHA256/质检证据），不能发布；请重新执行最终交付",
        }
    if row.status in {STATUS_CANDIDATE, STATUS_VALIDATING}:
        return {
            "recoverable": False,
            "action": "mark_recovery_required",
            "reason": "候选文件尚未通过最终门禁（质检/暗标/里程碑证据未完成），不得发布；请重新执行最终交付",
        }
    # approved / recovery_required：核对候选、报告、artifact、门禁证据
    problems: list[str] = []
    candidate = _candidate_path_ok(project_id, row.id, row.candidate_path)
    if not digest:
        problems.append("记录缺少候选 SHA256")
    if candidate is None or not candidate.is_file():
        problems.append("候选文件缺失或路径越界")
    elif digest and _sha256_file(candidate) != digest:
        problems.append("候选文件 SHA256 与记录不一致")
    report = db.get(QualityReport, row.quality_report_id) if row.quality_report_id else None
    check = db.get(DeliveryQaCheck, row.qa_check_id) if row.qa_check_id else None
    if report is None or report.project_id != project_id or (report.artifact_sha256 or "") != digest:
        problems.append("交付质检报告缺失或指纹不一致")
    if check is None or check.project_id != project_id or (check.artifact_sha256 or "") != digest:
        problems.append("交付质检检查记录缺失或指纹不一致")
    artifact = db.get(DeliveryArtifact, row.artifact_id) if row.artifact_id else None
    if artifact is None or artifact.project_id != project_id or artifact.sha256 != digest:
        problems.append("候选 artifact 缺失或指纹不一致")
    if row.anonymization_sha256 and row.anonymization_sha256 != digest:
        problems.append("暗标脱敏副本指纹与候选不一致")
    if problems:
        return {"recoverable": False, "action": "mark_recovery_required", "reason": "；".join(problems)}
    return {"recoverable": True, "action": "publish", "reason": "候选、质检与门禁证据一致，可恢复发布"}


def recover_final_delivery(
    db,
    *,
    project_id: str,
    delivery_id: str,
    actor: str = "",
    actor_user_id: str = "",
    reason: str = "",
    authorize: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """v0.35.3 RC2：安全恢复一条中断/异常的最终交付记录（owner 权限 + 审计 + 幂等）。

    恢复策略（见 ``_recovery_target``）：
    * ``approved`` / ``recovery_required`` 且候选、质检报告、检查记录、artifact、暗标
      指纹全部一致 → 重新原子发布候选文件（幂等：已存在同 sha 文件直接复用）并完成
      发布记录与 ``export.final.recover`` 审计；
    * ``generating`` / ``candidate`` / ``validating``：证据不足，标 ``recovery_required``
      并释放占位（不发布任何文件）；
    * ``published`` 但文件缺失/篡改、或 ``failed``/``rejected``：不允许自动恢复（标
      ``recovery_required`` 或保持不变），返回明确原因；
    * 已有其它 ``published`` 记录且指纹不同 → 拒绝（不产生第二个不同的正式交付件）。

    调用方负责权限校验（HTTP 路由用 ``_require_owner``）；失败抛 ``FinalDeliveryError``。
    """

    if authorize is not None:
        authorize()
    row = get_delivery(db, project_id, delivery_id)
    if row is None:
        raise FinalDeliveryError(404, "最终交付记录不存在")
    decision = _recovery_target(db, row)
    from_status = row.status
    if decision["action"] == "consistent":
        audit_module.record_audit(
            db,
            project_id,
            "delivery.recover",
            {
                "delivery_id": delivery_id,
                "from_status": from_status,
                "to_status": row.status,
                "result": "noop_consistent",
                "sha256": row.published_sha256 or row.sha256 or "",
                "reason": (reason or "").strip()[:200],
                "actor": actor or "system",
                "user_id": actor_user_id or "",
            },
            actor={"id": actor_user_id or None, "username": actor or "system"},
        )
        return {"recovered": False, "action": "noop_consistent", "delivery": _delivery_payload(row)}
    if decision["action"] == "mark_recovery_required":
        if row.status != STATUS_RECOVERY_REQUIRED:
            row.status = STATUS_RECOVERY_REQUIRED
            row.rejection_reason = decision["reason"][:1000]
            row.active_key = None
            row.updated_at = utcnow()
        audit_module.record_audit(
            db,
            project_id,
            "delivery.recover",
            {
                "delivery_id": delivery_id,
                "from_status": from_status,
                "to_status": row.status,
                "result": "blocked",
                "reason": decision["reason"][:500],
                "note": (reason or "").strip()[:200],
                "sha256": row.sha256 or "",
                "actor": actor or "system",
                "user_id": actor_user_id or "",
            },
            actor={"id": actor_user_id or None, "username": actor or "system"},
        )
        # session_scope 在异常路径会回滚：先显式提交 recovery_required 标记与审计，再抛错。
        db.commit()
        raise FinalDeliveryError(409, f"无法恢复该最终交付记录：{decision['reason']}", delivery_id=delivery_id)

    # ---- action == publish：所有证据一致，重新发布候选文件 ----
    digest = row.sha256
    candidate = _candidate_path_ok(project_id, row.id, row.candidate_path)
    if candidate is None or not candidate.is_file() or _sha256_file(candidate) != digest:
        raise FinalDeliveryError(409, "候选文件已变化或缺失，无法恢复发布", delivery_id=delivery_id)
    other = db.scalar(
        select(FinalDelivery).where(
            FinalDelivery.project_id == project_id,
            FinalDelivery.status == STATUS_PUBLISHED,
            FinalDelivery.id != delivery_id,
        )
    )
    if other is not None and other.published_sha256 and other.published_sha256 != digest:
        raise FinalDeliveryError(409, "项目已存在不同指纹的正式交付件，拒绝恢复出第二个正式交付版本", delivery_id=delivery_id)
    # 并发保护：条件 UPDATE 抢占 active 占位（status 仍为 approved/recovery_required 且
    # active_key 为空的记录才能被一个恢复者认领；已有其它活动最终交付 → 唯一冲突 409）。
    claimed = db.execute(
        update(FinalDelivery)
        .where(
            FinalDelivery.id == delivery_id,
            FinalDelivery.status.in_([STATUS_APPROVED, STATUS_RECOVERY_REQUIRED]),
            FinalDelivery.active_key.is_(None),
        )
        .values(active_key="active", status=STATUS_APPROVED, updated_at=utcnow())
    )
    if not claimed.rowcount:
        # 可能已被其它恢复者/发布流程处理：重新读取判定（已 published 且一致 → noop）
        db.expire_all()
        fresh = db.get(FinalDelivery, delivery_id)
        if fresh is not None and fresh.status == STATUS_PUBLISHED:
            again = _recovery_target(db, fresh)
            if again["action"] == "consistent":
                return {"recovered": False, "action": "noop_consistent", "delivery": _delivery_payload(fresh)}
        db.rollback()
        raise FinalDeliveryError(409, "该项目已有另一个最终交付正在进行，请稍后重试", delivery_id=delivery_id)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise FinalDeliveryError(409, "该项目已有另一个最终交付正在进行，请稍后重试") from exc
    fmt = row.file_format
    filename = row.filename or candidate.name
    published = _publish_file(project_id, fmt, digest, filename, candidate)
    row.published_path = str(published)
    row.published_sha256 = digest
    row.status = STATUS_PUBLISHED
    row.published_at = utcnow()
    row.active_key = None
    row.rejection_reason = ""
    row.updated_at = utcnow()
    artifact = _register_artifact(
        db, project_id, path=published, filename=filename, fmt=fmt, actor=actor or "system"
    )
    row.artifact_id = artifact.id
    db.flush()
    audit_module.record_audit(
        db,
        project_id,
        "export.final.recover",
        {
            "delivery_id": delivery_id,
            "from_status": from_status,
            "to_status": STATUS_PUBLISHED,
            "sha256": digest,
            "published_path": str(published),
            "artifact_id": artifact.id,
            "quality_report_id": row.quality_report_id,
            "qa_check_id": row.qa_check_id,
            "reason": (reason or "").strip()[:500],
            "actor": actor or "system",
            "user_id": actor_user_id or "",
        },
        actor={"id": actor_user_id or None, "username": actor or "system"},
    )
    return {"recovered": True, "action": "publish", "delivery": _delivery_payload(row)}


__all__ = [
    "ACTIVE_STATUSES",
    "FINAL_FORMATS",
    "PDF_FINAL_MESSAGE",
    "STATUS_APPROVED",
    "STATUS_CANDIDATE",
    "STATUS_FAILED",
    "STATUS_GENERATING",
    "STATUS_PUBLISHED",
    "STATUS_RECOVERY_REQUIRED",
    "STATUS_REJECTED",
    "STATUS_VALIDATING",
    "UNSUPPORTED_FINAL_FORMATS",
    "FinalDeliveryError",
    "deliver_final",
    "delivery_payload",
    "get_delivery",
    "list_deliveries",
    "reconcile_final_deliveries",
    "recover_final_delivery",
]
