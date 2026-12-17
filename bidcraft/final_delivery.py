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

#: final 交付支持的格式（最终交付件必须是可独立质检的二进制文档）。
FINAL_FORMATS = ("docx", "pdf")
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


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover - best effort cleanup
                pass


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
    raise FinalDeliveryError(400, "final 最终交付只支持 docx / pdf")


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

    folder = settings.project_dir(project_id) / "deliverables"
    folder.mkdir(parents=True, exist_ok=True)
    safe = _safe_filename(filename, f"bid.{fmt}")
    target = folder / f"{sha256[:12]}-{safe}"
    index = 1
    while target.exists() and _sha256_file(target) != sha256:
        target = folder / f"{sha256[:12]}-{index}-{safe}"
        index += 1
    return target


def _publish_file(project_id: str, fmt: str, sha256: str, filename: str, candidate_path: Path) -> Path:
    """把候选文件原子发布到 deliverables/（不可变：同 sha 同名幂等复用，异内容换名）。"""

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
    if fmt not in FINAL_FORMATS:
        raise FinalDeliveryError(400, "final 最终交付只支持 docx / pdf")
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
    published: Path | None = None
    try:
        published = _publish_file(project_id, fmt, digest, filename, Path(rendered))
    except FinalDeliveryError as exc:
        _mark_failed(delivery_id, exc.message)
        raise
    except Exception as exc:  # noqa: BLE001
        _mark_failed(delivery_id, f"发布失败：{type(exc).__name__}")
        raise FinalDeliveryError(500, "发布最终交付文件失败", delivery_id=delivery_id) from exc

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
        try:
            if published is not None and published.exists():
                published.unlink()
        except OSError:  # pragma: no cover
            pass
        _mark_failed(delivery_id, f"发布记录提交失败：{type(exc).__name__}")
        raise FinalDeliveryError(500, "最终交付记录提交失败，未生成正式交付件", delivery_id=delivery_id) from exc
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

    规则：
    * ``published``：published_path 必须存在且 sha256 == published_sha256；否则改标
      ``recovery_required`` 并记 ``delivery.reconcile`` 审计；
    * 长期停在非终态（仅对调用方传入的过期判定）由重复调用发现：不自动删数据；
    * 物理发布目录里没有任何 FinalDelivery / DeliveryArtifact 引用的孤儿文件计数。
    """

    query = select(FinalDelivery)
    if project_id:
        query = query.where(FinalDelivery.project_id == project_id)
    issues: list[dict[str, Any]] = []
    for row in db.scalars(query):
        if row.status == STATUS_PUBLISHED:
            path = Path(row.published_path or "")
            if not path.is_file():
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
    """deliverables/ 下不被任何 DeliveryArtifact/FinalDelivery 引用的文件（按文件名计数）。"""

    referenced: set[str] = set()
    for artifact in db.scalars(select(DeliveryArtifact)):
        if artifact.stored_path:
            referenced.add(Path(artifact.stored_path).name)
    for row in db.scalars(select(FinalDelivery)):
        if row.published_path:
            referenced.add(Path(row.published_path).name)
    root = settings.home / "projects"
    if not root.is_dir():
        return []
    folders = [root / project_id / "deliverables"] if project_id else [
        path / "deliverables" for path in root.iterdir() if path.is_dir()
    ]
    orphans: list[str] = []
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if path.is_file() and path.name not in referenced:
                orphans.append(str(path.name))
    return sorted(orphans)


__all__ = [
    "ACTIVE_STATUSES",
    "FINAL_FORMATS",
    "STATUS_APPROVED",
    "STATUS_CANDIDATE",
    "STATUS_FAILED",
    "STATUS_GENERATING",
    "STATUS_PUBLISHED",
    "STATUS_RECOVERY_REQUIRED",
    "STATUS_REJECTED",
    "STATUS_VALIDATING",
    "FinalDeliveryError",
    "deliver_final",
    "delivery_payload",
    "get_delivery",
    "list_deliveries",
    "reconcile_final_deliveries",
]
