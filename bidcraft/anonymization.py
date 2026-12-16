"""文档脱敏编排：扫描 → 人工确认 → 生成脱敏副本 → 复扫 → 报告。

本模块是 HTTP 路由与后台 worker 共用的 Service 层：只依赖
``documents.anonymize*`` / ``models`` / ``config``，不 import API 层。
所有写库动作都要求调用方已做项目鉴权（``_project`` + ``_require_write``）。

关键约束：
* 原始文件只读——``source_sha256`` 只记录；脱敏结果写到
  ``settings.project_dir(project_id)/anonymized/<job_id>/``，绝不覆盖原件。
* 高风险发现未逐条人工确认时绝不改写，也绝不显示为「已通过」。
* apply 原子落盘：临时文件 + 校验 + 重命名；失败清理，不留半成品。
* 同一项目并发扫描：用 DB 状态检查拒绝（queued/scanning 中不允许再发起）。
"""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import clock
from .config import settings
from .documents import anonymize, anonymize_report
from .documents.anonymize import (
    Finding,
    sanitize_docx,
    scan_docx,
    sha256_file,
)
from .documents.anonymize_rules import (
    ACTION_KEEP_FLAG,
    RISK_HIGH,
    RULES_VERSION,
    CustomTerm,
    normalize_custom_terms,
)
from .documents.validator import validate_docx_package
from .models import AnonymizationFinding, AnonymizationJob, Delivery, Project, SourceFile

logger = logging.getLogger("bidcraft.anonymization")

#: OCR 单图超时沿用 settings.ocr_timeout；OCR 不可用时报 unchecked 而不阻塞。
MAX_CUSTOM_TERMS = 200

#: 允许脱敏的源文件扩展名。
ANONYMIZE_SUFFIXES = frozenset({".docx"})

#: 上传体积上限（与招标文件一致：50MB）。
MAX_SOURCE_BYTES = 50 * 1024 * 1024


class AnonymizationError(LookupError):
    """业务失败；``status`` 沿用 HTTP 语义。

    继承 ``LookupError``：404/410 一类的「不可见/不可用」会由 app 的全局
    handler 映射为 404（与其它资源同口径），路由层也可以显式映射其它状态码。
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def project_custom_terms(project: Project | None) -> list[CustomTerm]:
    """读取项目级自定义敏感词（project.meta['anonymize_terms']）。"""

    meta = (getattr(project, "meta", None) or {}) if project is not None else {}
    return normalize_custom_terms(meta.get("anonymize_terms"))


def enterprise_custom_terms(db: Session, project: Project | None) -> list[CustomTerm]:
    """企业级自定义敏感词占位：当前存放在 project.meta，与项目级合并去重。

    企业维度的规则存储（enterprises 表）尚未落地时，读取项目 meta 的
    ``anonymize_terms_enterprise`` 键；两者合并、按文本去重，均不抛异常。
    """

    meta = (getattr(project, "meta", None) or {}) if project is not None else {}
    terms = normalize_custom_terms(meta.get("anonymize_terms_enterprise"))
    seen = {term.text for term in terms}
    for term in project_custom_terms(project):
        if term.text not in seen:
            terms.append(term)
            seen.add(term.text)
    return terms[:MAX_CUSTOM_TERMS]


def _resolve_upload_source(
    db: Session,
    project_id: str,
    staged_path: Path,
    filename: str,
) -> dict[str, Any]:
    """把上传的临时文件复制进项目 anonymized/sources 目录并登记指纹。"""

    suffix = Path(filename).suffix.lower()
    if suffix != ".docx":
        raise AnonymizationError(400, "脱敏仅支持 DOCX 文件")
    size = staged_path.stat().st_size if staged_path.exists() else 0
    if size > MAX_SOURCE_BYTES:
        raise AnonymizationError(413, "DOCX 文件不能超过 50MB")
    target_dir = settings.project_dir(project_id) / "anonymized" / "sources"
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name or "source.docx"
    target = target_dir / safe_name
    index = 1
    while target.exists():
        target = target_dir / f"{Path(safe_name).stem}-{index}{Path(safe_name).suffix}"
        index += 1
    shutil.copyfile(staged_path, target)
    return {
        "source_kind": "upload",
        "source_file_id": "",
        "source_filename": safe_name,
        "source_stored_path": str(target),
        "source_sha256": sha256_file(target),
        "source_size": target.stat().st_size,
    }


def _resolve_source_file(db: Session, project_id: str, source_file_id: str) -> dict[str, Any]:
    source = db.get(SourceFile, source_file_id)
    if source is None or source.project_id != project_id:
        raise AnonymizationError(404, "源文件不存在")
    path = Path(source.stored_path or "")
    if not path.exists():
        raise AnonymizationError(410, "源文件已丢失，请重新上传")
    if path.suffix.lower() != ".docx":
        raise AnonymizationError(400, "脱敏仅支持 DOCX 文件")
    return {
        "source_kind": "source",
        "source_file_id": source.id,
        "source_filename": source.filename or path.name,
        "source_stored_path": str(path),
        "source_sha256": sha256_file(path),
        "source_size": path.stat().st_size,
    }


def _resolve_delivery(db: Session, project_id: str, delivery_id: str) -> dict[str, Any]:
    delivery = db.get(Delivery, delivery_id)
    if delivery is None or delivery.project_id != project_id:
        raise AnonymizationError(404, "交付件不存在")
    path = Path(delivery.file_path or "")
    if not path.exists():
        raise AnonymizationError(410, "交付件文件已丢失，请重新导出")
    if path.suffix.lower() != ".docx":
        raise AnonymizationError(400, "脱敏仅支持 DOCX 交付件")
    return {
        "source_kind": "delivery",
        "source_file_id": delivery.id,
        "source_filename": path.name,
        "source_stored_path": str(path),
        "source_sha256": sha256_file(path),
        "source_size": path.stat().st_size,
    }


def resolve_source(
    db: Session,
    project_id: str,
    *,
    source_file_id: str = "",
    delivery_id: str = "",
) -> dict[str, Any]:
    """按 JSON 引用解析既有源文件/交付件；两者都未给时报 400。"""

    if source_file_id:
        return _resolve_source_file(db, project_id, source_file_id)
    if delivery_id:
        return _resolve_delivery(db, project_id, delivery_id)
    raise AnonymizationError(400, "请上传 DOCX 文件或提供 source_file_id / delivery_id")


def _ocr_runner():
    """构造图片 OCR 回调；OCR 不可用时返回 None（报 unchecked，绝不通过）。"""

    try:
        from .parsing.ocr import ocr_image, probe_image_ocr
    except Exception:  # noqa: BLE001 - 可选依赖缺失时报 unchecked
        return None

    def run(data: bytes, name: str) -> str:
        import tempfile

        suffix = Path(name).suffix.lower() or ".png"
        with tempfile.TemporaryDirectory(prefix="bidcraft-anon-ocr-") as tmp:
            image = Path(tmp) / f"img{suffix}"
            image.write_bytes(data)
            return ocr_image(image)

    probe = probe_image_ocr()
    if not probe.available:
        return None
    return run


def run_scan(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    *,
    actor: str = "",
) -> AnonymizationJob:
    """执行一次扫描：解析 DOCX、登记发现、更新统计。"""

    terms = enterprise_custom_terms(db, project)
    job.custom_terms = [{"text": t.text, "action": t.action, "risk": t.risk, "placeholder": t.placeholder} for t in terms]
    job.status = "scanning"
    job.message = "正在扫描文档…"
    db.flush()
    try:
        scan = scan_docx(job.source_stored_path, custom_terms=terms, ocr=_ocr_runner())
    except Exception as exc:  # noqa: BLE001 - 扫描失败落 failed 状态
        job.status = "failed"
        job.message = "扫描失败：" + type(exc).__name__
        db.flush()
        raise AnonymizationError(500, "文档解析失败，请确认是有效的 DOCX 文件") from exc

    job.rules_version = RULES_VERSION
    # 重扫覆盖旧发现（同 job 复扫场景）：先清旧行再登记新行。
    db.query(AnonymizationFinding).filter(AnonymizationFinding.job_id == job.id).delete()
    snapshots: list[dict[str, Any]] = []
    for finding in scan.findings:
        row = AnonymizationFinding(
            job_id=job.id,
            project_id=job.project_id,
            finding_id=finding.finding_id,
            category=finding.category,
            risk=finding.risk,
            action=finding.action,
            matched_text=finding.matched_text[:2000],
            placeholder=finding.placeholder[:120],
            location=finding.location[:255],
            occurrences=finding.occurrences,
            rule_label=finding.rule_label[:120],
            context=finding.context[:500],
            verdict="pending",
        )
        db.add(row)
        snapshots.append(finding.to_dict())
    # JSON 列必须整块重新赋值：原地 append 不会进入 change history。
    job.findings = snapshots
    counts = scan.counts()
    job.counts = counts
    job.unchecked = scan.unchecked
    job.status = "scanned"
    job.message = _scan_message(counts)
    db.flush()
    return job


def _scan_message(counts: dict[str, Any]) -> str:
    high = int(counts.get("high_risk") or 0)
    total = int(counts.get("unique") or 0)
    unchecked = int(counts.get("unchecked") or 0)
    message = f"扫描完成：发现 {total} 类敏感信息（高风险 {high} 类）"
    if unchecked:
        message += f"；{unchecked} 张图片未检查（OCR 不可用）"
    return message


def active_job(db: Session, project_id: str) -> AnonymizationJob | None:
    """同项目进行中的任务（并发扫描拒绝依据）。"""

    return db.scalar(
        select(AnonymizationJob)
        .where(
            AnonymizationJob.project_id == project_id,
            # applied 之前的所有「未终态」状态都占用项目：同一项目同时只允许
            # 一条脱敏流水线，避免两个任务同时改同一份副本目录。
            AnonymizationJob.status.in_(["queued", "scanning", "scanned", "confirming"]),
        )
        .order_by(AnonymizationJob.created_at.desc())
    )


def load_job(db: Session, project_id: str, job_id: str) -> AnonymizationJob:
    job = db.get(AnonymizationJob, job_id)
    if job is None or job.project_id != project_id:
        raise AnonymizationError(404, "脱敏任务不存在")
    return job


def confirm_findings(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    verdicts: list[dict[str, Any]],
    *,
    actor: str = "",
) -> AnonymizationJob:
    """人工确认：逐条或批量设置 verdict/action/note。

    高风险发现必须显式 ``verdict=confirmed``（可带 action）；``rejected`` 表示
    「误报，不改写」；``kept`` 表示「保留原文并要求人工后续处理」。
    """

    if job.status not in {"scanned", "confirming"}:
        raise AnonymizationError(409, "当前状态不允许确认，请先完成扫描")
    rows = {
        row.finding_id: row
        for row in db.scalars(
            select(AnonymizationFinding).where(AnonymizationFinding.job_id == job.id)
        )
    }
    changed = 0
    for item in verdicts:
        if not isinstance(item, dict):
            item = {
                "id": getattr(item, "id", ""),
                "verdict": getattr(item, "verdict", ""),
                "action": getattr(item, "action", None),
                "note": getattr(item, "note", ""),
            }
        finding_id = str(item.get("id") or item.get("finding_id") or "")
        row = rows.get(finding_id)
        if row is None:
            raise AnonymizationError(404, f"发现不存在：{finding_id}")
        verdict = str(item.get("verdict") or "").strip()
        if verdict not in {"pending", "confirmed", "rejected", "kept"}:
            raise AnonymizationError(400, "verdict 只能是 pending/confirmed/rejected/kept")
        action = str(item.get("action") or "").strip()
        if action and action not in {"replace", "delete", "keep_flag"}:
            raise AnonymizationError(400, "action 只能是 replace/delete/keep_flag")
        row.verdict = verdict
        if action:
            row.action = action
        if "note" in item:
            row.note = str(item.get("note") or "")[:500]
        if verdict == "confirmed":
            row.confirmed_by = actor or "system"
            row.confirmed_at = _utcnow()
        else:
            row.confirmed_by = None
            row.confirmed_at = None
        changed += 1
    # 同步 job.findings 快照（报告与前端读快照）
    pending = 0
    by_id: dict[str, dict[str, Any]] = {
        str(item.get("id")): item for item in (job.findings or []) if item.get("id")
    }
    for row in db.scalars(
        select(AnonymizationFinding).where(AnonymizationFinding.job_id == job.id)
    ):
        snapshot = by_id.get(row.finding_id)
        if snapshot is None:
            continue
        snapshot["verdict"] = row.verdict
        snapshot["action"] = row.action
        snapshot["note"] = row.note or ""
        snapshot["confirmed"] = row.verdict == "confirmed"
        if row.verdict == "pending":
            pending += 1
    counts = dict(job.counts or {})
    counts["pending"] = pending
    counts["confirmed"] = sum(
        1 for item in (job.findings or []) if item.get("verdict") == "confirmed"
    )
    job.counts = counts
    job.status = "confirming" if job.status == "scanned" else job.status
    job.message = f"已确认 {changed} 条裁决" if changed else job.message
    db.flush()
    return job


def _mark_failed_in_new_txn(job_id: str, message: str) -> None:
    """在独立事务里把任务标记为 failed（调用方事务回滚也不影响这条状态）。"""

    from .db import session_scope as _session_scope

    try:
        with _session_scope() as db:
            failed = db.get(AnonymizationJob, job_id)
            if failed is not None and failed.status not in {"applied", "cancelled"}:
                failed.status = "failed"
                failed.message = message
    except Exception:  # noqa: BLE001 - 状态落库失败不掩盖原始异常
        logger.warning("脱敏失败状态落库失败 job=%s", job_id, exc_info=True)


def _high_risk_unconfirmed(job: AnonymizationJob) -> list[dict[str, Any]]:
    return [
        item
        for item in (job.findings or [])
        if item.get("risk") == RISK_HIGH and item.get("verdict") != "confirmed"
    ]


def apply_sanitization(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    *,
    actor: str = "",
) -> AnonymizationJob:
    """执行清洗：生成脱敏副本 + 复扫 + 格式校验 + 最终报告（原子）。"""

    if job.status not in {"scanned", "confirming"}:
        raise AnonymizationError(409, "当前状态不允许执行脱敏，请先完成扫描")
    terms = normalize_custom_terms(job.custom_terms)
    # 重建 ScanResult：从落库 findings 恢复 verdict/action
    scan = scan_docx(job.source_stored_path, custom_terms=terms)
    rows = {
        row.finding_id: row
        for row in db.scalars(
            select(AnonymizationFinding).where(AnonymizationFinding.job_id == job.id)
        )
    }
    finding_map: dict[tuple[str, str], Finding] = {
        (f.category, f.matched_text): f for f in scan.findings
    }
    for finding in finding_map.values():
        row = rows.get(finding.finding_id)
        if row is not None:
            finding.verdict = row.verdict
            finding.action = row.action if row.verdict == "confirmed" else finding.action
            if row.verdict == "rejected" or row.verdict == "kept":
                finding.action = ACTION_KEEP_FLAG
        else:
            finding.verdict = "pending"

    output_dir = settings.project_dir(job.project_id) / "anonymized" / job.id
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(job.source_filename or "document").stem or "document"
    output_path = output_dir / f"{stem}-脱敏.docx"
    try:
        sanitize_docx(job.source_stored_path, output_path, scan, custom_terms=terms)
    except Exception as exc:  # noqa: BLE001 - 失败不留半成品
        shutil.rmtree(output_dir, ignore_errors=True)
        # 失败状态用独立事务落库：调用方事务通常会被 HTTPException 回滚。
        _mark_failed_in_new_txn(job.id, "脱敏执行失败，原文件未受影响")
        raise AnonymizationError(500, "脱敏执行失败，原文件未受影响") from exc

    job.sanitized_stored_path = str(output_path)
    job.sanitized_filename = output_path.name
    job.sanitized_sha256 = sha256_file(output_path)
    job.applied_by = actor or "system"
    job.applied_at = _utcnow()

    # 复扫残留 + 格式校验
    residual = anonymize.rescan_residual(output_path, custom_terms=terms)
    validation = validate_docx_package(output_path)
    job.residual = residual
    job.validation = {"valid": bool(validation.get("valid")), "issues": validation.get("issues") or []}

    findings_payload: list[dict[str, Any]] = []
    for finding in scan.findings:
        item = finding.to_dict()
        item["applied_action"] = (
            finding.effective_action() if finding.verdict == "confirmed" else ACTION_KEEP_FLAG
        )
        findings_payload.append(item)
    job.findings = findings_payload

    high_unconfirmed = len(
        [
            item
            for item in findings_payload
            if item.get("risk") == RISK_HIGH and item.get("applied_action") == ACTION_KEEP_FLAG
        ]
    )
    counts = dict(job.counts or {})
    counts.update(
        {
            "found": sum(int(item.get("occurrences") or 1) for item in findings_payload),
            "unique": len(findings_payload),
            "residual": len(residual),
            "high_risk_unconfirmed": high_unconfirmed,
        }
    )
    job.counts = counts
    job.passed = bool(validation.get("valid")) and not residual and high_unconfirmed == 0
    job.status = "applied"
    job.message = (
        "脱敏完成，已生成脱敏副本" if job.passed else "脱敏完成，但仍有未确认高风险/残留项，不能视为通过"
    )
    report = anonymize_report.build_apply_report(
        job={
            "job_id": job.id,
            "project_id": job.project_id,
            "source_filename": job.source_filename,
            "source_sha256": job.source_sha256,
            "sanitized_filename": job.sanitized_filename,
            "applied_by": job.applied_by,
            "applied_at": clock.iso_beijing(job.applied_at) or "",
            "rules_version": job.rules_version or RULES_VERSION,
        },
        findings=findings_payload,
        residual=residual,
        validation=job.validation,
        sanitized_sha256=job.sanitized_sha256,
        rules_version=job.rules_version or RULES_VERSION,
    )
    job.report = report
    job.report_markdown = anonymize_report.render_markdown(report)
    db.flush()
    return job


def job_payload(job: AnonymizationJob, *, include_findings: bool = True) -> dict[str, Any]:
    """API 响应载荷：不泄漏服务器内部路径。"""

    payload: dict[str, Any] = {
        "id": job.id,
        "project_id": job.project_id,
        "source_kind": job.source_kind,
        "source_file_id": job.source_file_id or None,
        "source_filename": job.source_filename,
        "source_sha256": job.source_sha256,
        "source_size": job.source_size,
        "status": job.status,
        "message": job.message,
        "counts": job.counts or {},
        "unchecked": job.unchecked or [],
        "rules_version": job.rules_version,
        "sanitized_filename": job.sanitized_filename,
        "sanitized_sha256": job.sanitized_sha256,
        "residual": job.residual or [],
        "validation": job.validation or {},
        "passed": bool(job.passed),
        "created_by": job.created_by,
        "applied_by": job.applied_by,
        "applied_at": clock.iso_beijing(job.applied_at),
        "created_at": clock.iso_beijing(job.created_at),
        "updated_at": clock.iso_beijing(job.updated_at),
        "high_risk_unconfirmed": len(_high_risk_unconfirmed(job)),
    }
    if include_findings:
        payload["findings"] = job.findings or []
    return payload


__all__ = [
    "ANONYMIZE_SUFFIXES",
    "MAX_SOURCE_BYTES",
    "AnonymizationError",
    "active_job",
    "apply_sanitization",
    "confirm_findings",
    "enterprise_custom_terms",
    "job_payload",
    "load_job",
    "resolve_source",
    "run_scan",
]
