"""API routes: /projects/{ref}/delivery-quality（最终交付文件独立质检，P0-02）。

端点（均挂在既有 ``/projects`` 命名空间下，由 app 的鉴权中间件覆盖）：

- ``POST /projects/{ref}/delivery-quality/checks``：发起一次文件级质检。
  请求体两种形态：
    1. multipart/form-data 上传 ``file``（DOCX/PDF，≤50MB）→ 复制到项目交付目录
       并登记 artifact（sha256/size/format），同步解析；
    2. application/json：
       - ``{"delivery_id": ...}``：对项目的 Delivery 行文件发起质检；
       - ``{"artifact_id": ...}``：对已登记 artifact 发起质检（可重复复检）；
       - ``{"source_file_id": ...}``：对项目 SourceFile 发起质检；
       - ``{"from_export": true}``：对项目最近导出的 ``output/bid.docx``（或 ``bid.pdf``）发起质检；
       - 可选 ``report_type``（full|critical|scoring|commercial|format|anonymization），
         默认 full；``async: true`` 时走后台 Job（kind='delivery_qa'）返回 202。
- ``GET  /projects/{ref}/delivery-quality/checks``：检查历史（最新在前）。
- ``GET  /projects/{ref}/delivery-quality/checks/{check_id}``：单次检查详情（含 findings）。
- ``GET  /projects/{ref}/delivery-quality/checks/{check_id}/report?type=``：按报告类型视图
  （type 缺省为检查的 report_type；支持再按 full/critical/scoring/commercial/format/
  anonymization/recommendation 过滤/汇总，并附最终交付建议）。
- ``POST /projects/{ref}/delivery-quality/checks/{check_id}/waive``：owner/admin 豁免
  （原因 ≥4 字，写 waiver 行 + ``delivery_qa.waive`` 完整审计）。
- ``GET  /projects/{ref}/delivery-quality/status``：导出门禁读取的当前状态。

鉴权：``_project``（非成员/不存在 → 404），写操作 ``_require_write``，
豁免 ``_require_owner``。响应不返回服务器内部路径，异常映射为稳定中文文案。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

_core = sys.modules["bidcraft.api.app"]  # 运行期查找，保持 monkeypatch 生效

from sqlalchemy import select  # noqa: E402

from ... import jobs  # noqa: E402
from ...evaluation.delivery_quality import (  # noqa: E402
    MAX_ARTIFACT_BYTES,
    REPORT_TYPES,
    DeliveryQaError,
    check_is_stale,
    detect_format,
    gate_status,
    sha256_file,
)
from ...export_gate import (  # noqa: E402
    ExportGateError,
    waive_delivery_qa,
)
from ...models import (  # noqa: E402
    Delivery,
    DeliveryArtifact,
    DeliveryQaCheck,
    DeliveryQaWaiver,
    Job,
    Project,
    QualityFinding,
    QualityReport,
    SourceFile,
)
from ..shared import (  # noqa: E402
    Any,
    _cancel_stale_jobs,
    _project,
    _require_owner,
    _require_write,
    _safe_filename,
    audit,
    clock,
    current_user,
    jobqueue,
    session_scope,
    settings,
)

router = APIRouter()

#: multipart 上传字段名
_UPLOAD_FIELD = "file"
#: 同步上传体积上限（≤50MB；更大走异步或拒绝）
_UPLOAD_CHUNK = 1024 * 1024
#: 检查阶段的 Job 消息（异步模式）
_JOB_KIND = "delivery_qa"


def _actor() -> str:
    return str((current_user() or {}).get("username") or "system")


def _user_id() -> str:
    return str((current_user() or {}).get("id") or "")


def _http_error(exc: DeliveryQaError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


# --------------------------------------------------------------------------- #
# 载荷
# --------------------------------------------------------------------------- #


def _artifact_payload(artifact: DeliveryArtifact) -> dict[str, Any]:
    return {
        "id": artifact.id,
        "project_id": artifact.project_id,
        "filename": artifact.filename,
        "sha256": artifact.sha256,
        "size": artifact.size,
        "file_format": artifact.file_format,
        "source_delivery_id": artifact.source_delivery_id,
        "uploaded_by": artifact.uploaded_by,
        "created_at": clock.iso_beijing(artifact.created_at),
    }


def _finding_payload(row: QualityFinding) -> dict[str, Any]:
    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    return {
        "id": row.id,
        "rule_id": evidence.get("rule_id") or "",
        "level": row.level,
        "category": row.category,
        "title": row.title,
        "description": row.description,
        "tender_basis": evidence.get("tender_basis") or "",
        "evidence_quote": evidence.get("evidence_quote") or "",
        "sha256": evidence.get("sha256") or "",
        "page": evidence.get("page"),
        "location": evidence.get("location") or "",
        "confidence": evidence.get("confidence"),
        "needs_manual": bool(evidence.get("needs_manual")),
        "recommendation": row.recommendation,
        "status": row.status,
    }


def _report_payload(report: QualityReport, findings: list[QualityFinding]) -> dict[str, Any]:
    return {
        "id": report.id,
        "project_id": report.project_id,
        "report_version": report.report_version,
        "source": report.source or "project",
        "artifact_id": report.artifact_id,
        "artifact_sha256": report.artifact_sha256,
        "previous_report_id": report.previous_report_id,
        "overall_score": report.overall_score,
        "grade": report.grade,
        "verdict": report.verdict,
        "summary": report.summary or {},
        "risk_summary": report.risk_summary or {},
        "created_by": report.created_by,
        "created_at": clock.iso_beijing(report.created_at),
        "findings": [_finding_payload(row) for row in findings],
    }


def _check_payload(
    db, check: DeliveryQaCheck, *, include_findings: bool = True
) -> dict[str, Any]:
    artifact = db.get(DeliveryArtifact, check.artifact_id)
    stale = False
    stale_reason = ""
    if artifact is not None:
        stale, stale_reason = check_is_stale(db, check, artifact)
    waiver = db.scalar(
        select(DeliveryQaWaiver)
        .where(DeliveryQaWaiver.check_id == check.id)
        .order_by(DeliveryQaWaiver.waived_at.desc(), DeliveryQaWaiver.id.desc())
    )
    if stale:
        # 文件已变更：旧报告与旧豁免一并失效（不能代表当前文件）。
        state = "blocked"
    elif waiver is not None:
        state = "waived"
    else:
        state = check.status or "unchecked"
    payload: dict[str, Any] = {
        "id": check.id,
        "project_id": check.project_id,
        "artifact_id": check.artifact_id,
        "artifact_sha256": check.artifact_sha256,
        "status": check.status,
        "state": state,
        "stale": bool(stale),
        "stale_reason": stale_reason,
        "report_type": check.report_type,
        "report_id": check.report_id,
        "error": check.error or "",
        "created_by": check.created_by,
        "created_at": clock.iso_beijing(check.created_at),
        "waiver": {
            "id": waiver.id,
            "reason": waiver.reason,
            "waived_by": waiver.waived_by,
            "waived_at": clock.iso_beijing(waiver.waived_at),
        }
        if waiver is not None
        else None,
        "artifact": _artifact_payload(artifact) if artifact is not None else None,
    }
    if include_findings:
        report = db.get(QualityReport, check.report_id) if check.report_id else None
        findings = (
            list(
                db.scalars(
                    select(QualityFinding)
                    .where(QualityFinding.report_id == report.id)
                    .order_by(QualityFinding.id)
                )
            )
            if report is not None
            else []
        )
        payload["findings"] = [_finding_payload(row) for row in findings]
        payload["report"] = _report_payload(report, findings) if report is not None else None
    return payload


# --------------------------------------------------------------------------- #
# artifact / check 解析
# --------------------------------------------------------------------------- #


def _check_for_project(db, project_id: str, check_id: str) -> DeliveryQaCheck:
    check = db.get(DeliveryQaCheck, check_id)
    if check is None or check.project_id != project_id:
        raise LookupError("质检记录不存在")
    return check


def _artifact_for_project(db, project_id: str, artifact_id: str) -> DeliveryArtifact:
    artifact = db.get(DeliveryArtifact, artifact_id)
    if artifact is None or artifact.project_id != project_id:
        raise LookupError("交付文件不存在")
    return artifact


def _register_artifact(
    db,
    project,
    *,
    path: Path,
    filename: str,
    file_format: str,
    uploaded_by: str,
    source_delivery_id: str | None = None,
) -> DeliveryArtifact:
    """登记一份交付文件；同一 sha256 重复登记复用同一 artifact 行（更新路径）。"""
    digest = sha256_file(path)
    size = path.stat().st_size
    existing = db.scalar(
        select(DeliveryArtifact).where(
            DeliveryArtifact.project_id == project.id,
            DeliveryArtifact.sha256 == digest,
            DeliveryArtifact.file_format == file_format,
        )
    )
    if existing is not None:
        existing.stored_path = str(path)
        existing.size = size
        if filename:
            existing.filename = filename
        if source_delivery_id:
            existing.source_delivery_id = source_delivery_id
        db.flush()
        return existing
    artifact = DeliveryArtifact(
        project_id=project.id,
        filename=filename,
        stored_path=str(path),
        sha256=digest,
        size=size,
        file_format=file_format,
        source_delivery_id=source_delivery_id,
        uploaded_by=uploaded_by,
    )
    db.add(artifact)
    db.flush()
    return artifact


def _persist_upload(project_id: str, filename: str, data: bytes) -> Path:
    """把上传字节流写入项目交付目录（不覆盖旧文件，文件名带短哈希）。"""
    folder = settings.project_dir(project_id) / "deliverables"
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()[:12]
    target = folder / f"{digest}-{filename}"
    index = 1
    while target.exists() and target.stat().st_size != len(data):
        target = folder / f"{digest}-{index}-{filename}"
        index += 1
    if not target.exists():
        staged = target.with_suffix(target.suffix + ".part")
        staged.write_bytes(data)
        staged.replace(target)
    return target


async def _read_request_payload(request: Request) -> tuple[dict[str, Any], bytes, str]:
    """解析请求：返回 (json 字段, 上传字节, 上传文件名)。上传文件在内存校验后落盘。"""

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get(_UPLOAD_FIELD)
        if upload is None or not getattr(upload, "filename", ""):
            raise HTTPException(status_code=400, detail="请上传 DOCX/PDF 文件或提供 JSON 引用")
        filename = _safe_filename(getattr(upload, "filename", ""), "delivery.bin")
        total = 0
        chunks: list[bytes] = []
        while True:
            chunk = await upload.read(_UPLOAD_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ARTIFACT_BYTES:
                raise HTTPException(status_code=413, detail="交付文件不能超过 50MB")
            chunks.append(chunk)
        return {}, b"".join(chunks), filename
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="请上传 DOCX/PDF 文件或提供 JSON 引用")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="请求体格式不正确") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return payload, b"", ""


def _resolve_json_artifact(db, project, payload: dict[str, Any]) -> DeliveryArtifact:
    """按 JSON 引用解析 artifact：delivery_id / artifact_id / source_file_id / from_export。"""
    report_type = str(payload.get("report_type") or "full").strip().lower()
    if report_type not in REPORT_TYPES:
        raise HTTPException(status_code=400, detail=f"report_type 只能是 {'/'.join(REPORT_TYPES)}")
    delivery_id = str(payload.get("delivery_id") or "").strip()
    artifact_id = str(payload.get("artifact_id") or "").strip()
    source_file_id = str(payload.get("source_file_id") or "").strip()
    from_export = bool(payload.get("from_export"))
    if artifact_id:
        return _artifact_for_project(db, project.id, artifact_id)
    if delivery_id:
        delivery = db.get(Delivery, delivery_id)
        if delivery is None or delivery.project_id != project.id:
            raise LookupError("交付记录不存在")
        path = Path(delivery.file_path or "")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="交付文件不存在或已被移动，无法质检")
        fmt = detect_format(path.name, path.open("rb").read(8))
        if not fmt:
            raise HTTPException(status_code=400, detail="交付记录的文件不是 DOCX/PDF")
        return _register_artifact(
            db,
            project,
            path=path,
            filename=path.name,
            file_format=fmt,
            uploaded_by=_actor(),
            source_delivery_id=delivery.id,
        )
    if source_file_id:
        source = db.get(SourceFile, source_file_id)
        if source is None or source.project_id != project.id:
            raise LookupError("源文件不存在")
        path = Path(source.stored_path or "")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="源文件不存在或已被移动，无法质检")
        fmt = detect_format(source.filename or path.name, path.open("rb").read(8))
        if not fmt:
            raise HTTPException(status_code=400, detail="源文件不是 DOCX/PDF")
        return _register_artifact(
            db,
            project,
            path=path,
            filename=source.filename or path.name,
            file_format=fmt,
            uploaded_by=_actor(),
        )
    if from_export:
        output_dir = settings.project_dir(project.id) / "output"
        candidates = []
        for name in ("bid.docx", "bid.pdf"):
            candidate = output_dir / name
            if candidate.is_file():
                candidates.append(candidate)
        if not candidates:
            raise HTTPException(
                status_code=404,
                detail="还没有导出的交付文件，请先导出 DOCX/PDF 后再质检",
            )
        path = max(candidates, key=lambda item: item.stat().st_mtime)
        fmt = detect_format(path.name, path.open("rb").read(8))
        if not fmt:
            raise HTTPException(status_code=400, detail="最近导出的文件不是 DOCX/PDF")
        return _register_artifact(
            db,
            project,
            path=path,
            filename=path.name,
            file_format=fmt,
            uploaded_by=_actor(),
        )
    raise HTTPException(
        status_code=400,
        detail="请提供 delivery_id、artifact_id、source_file_id、from_export 之一，或上传文件",
    )


def _run_check(db, project, artifact: DeliveryArtifact, *, report_type: str):
    """同步执行质检并写审计；返回 (check, report, findings)。"""
    from ...evaluation.delivery_quality import build_delivery_report

    previous = db.scalar(
        select(QualityReport)
        .where(
            QualityReport.project_id == project.id,
            QualityReport.source == "delivery",
        )
        .order_by(QualityReport.report_version.desc())
    )
    report, check = build_delivery_report(
        db,
        project,
        artifact,
        report_type=report_type,
        created_by=_actor(),
        previous_report_id=previous.id if previous is not None else None,
    )
    audit(
        db,
        project.id,
        "delivery_qa.run",
        {
            "check_id": check.id,
            "report_id": report.id,
            "artifact_id": artifact.id,
            "artifact_sha256": artifact.sha256,
            "report_type": report_type,
            "status": check.status,
            "verdict": report.verdict,
        },
    )
    return check, report


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #


@router.post("/projects/{ref}/delivery-quality/checks", status_code=201)
async def delivery_quality_create(ref: str, request: Request) -> Any:
    """发起文件级质检（multipart 上传 DOCX/PDF ≤50MB 或 JSON 引用）。"""

    payload, data, filename = await _read_request_payload(request)
    report_type = str(payload.get("report_type") or "full").strip().lower()
    if report_type not in REPORT_TYPES:
        raise HTTPException(status_code=400, detail=f"report_type 只能是 {'/'.join(REPORT_TYPES)}")
    async_mode = bool(payload.get("async"))
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        if data:
            fmt = detect_format(filename, data[:8])
            if not fmt:
                raise HTTPException(status_code=400, detail="只支持 DOCX/PDF 交付文件")
            path = _persist_upload(project.id, filename, data)
            artifact = _register_artifact(
                db,
                project,
                path=path,
                filename=filename,
                file_format=fmt,
                uploaded_by=_actor(),
            )
        else:
            artifact = _resolve_json_artifact(db, project, payload)
        artifact_id = artifact.id
        project_id = project.id
        if async_mode:
            if _cancel_stale_jobs(
                db,
                [_JOB_KIND],
                _core.BATCH_STALE_SECONDS,
                project_id=project_id,
                stale_message="交付质检任务超时中断，已允许重新提交",
            ) is not None:
                raise HTTPException(status_code=409, detail="已有交付质检任务在运行")
            user = current_user() or {}
            error = jobqueue.check_backpressure(db, user.get("id") or "")
            if error:
                raise HTTPException(status_code=429, detail=error)
            job = Job(
                project_id=project_id,
                kind=_JOB_KIND,
                status="queued",
                message="交付质检排队中…",
                payload={
                    "owner_id": user.get("id") or "",
                    "artifact_id": artifact_id,
                    "report_type": report_type,
                    "created_by": _actor(),
                },
            )
            db.add(job)
            db.flush()
            job_id = job.id
            jobs.publish_event(job_id, "queued", jobs.job_payload(job), db=db)
            audit(
                db,
                project_id,
                "delivery_qa.queued",
                {"job_id": job_id, "artifact_id": artifact_id, "report_type": report_type},
            )
        else:
            job_id = ""
    if async_mode:
        jobqueue.submit(job_id=job_id)
        return {"job_id": job_id, "status": "queued", "artifact_id": artifact_id}
    with session_scope() as db:
        project, _role = _project(db, ref)
        artifact = db.get(DeliveryArtifact, artifact_id)
        try:
            check, _report = _run_check(db, project, artifact, report_type=report_type)
        except DeliveryQaError as exc:
            raise _http_error(exc) from exc
        return _check_payload(db, check)


@router.get("/projects/{ref}/delivery-quality/checks")
def delivery_quality_list(ref: str, limit: int = 20) -> list[dict[str, Any]]:
    """项目交付质检历史（最新在前）。"""
    capped = max(1, min(int(limit), 100))
    with session_scope() as db:
        project, _role = _project(db, ref)
        rows = db.scalars(
            select(DeliveryQaCheck)
            .where(DeliveryQaCheck.project_id == project.id)
            .order_by(DeliveryQaCheck.created_at.desc(), DeliveryQaCheck.id.desc())
            .limit(capped)
        )
        return [_check_payload(db, row, include_findings=False) for row in rows]


@router.get("/projects/{ref}/delivery-quality/checks/{check_id}")
def delivery_quality_detail(ref: str, check_id: str) -> dict[str, Any]:
    with session_scope() as db:
        project, _role = _project(db, ref)
        check = _check_for_project(db, project.id, check_id)
        return _check_payload(db, check)


@router.get("/projects/{ref}/delivery-quality/checks/{check_id}/report")
def delivery_quality_report(ref: str, check_id: str, type: str = "") -> dict[str, Any]:
    """报告视图：``?type=`` 支持 full/critical/scoring/commercial/format/anonymization/recommendation。"""

    with session_scope() as db:
        project, _role = _project(db, ref)
        check = _check_for_project(db, project.id, check_id)
        requested = (type or "").strip().lower()
        if requested == "recommendation":
            state = gate_status(db, project.id)
            payload = _check_payload(db, check)
            payload["recommendation"] = _delivery_recommendation(db, check, state)
            return payload
        if requested and requested not in REPORT_TYPES:
            raise HTTPException(
                status_code=400,
                detail="type 只能是 full/critical/scoring/commercial/format/anonymization/recommendation",
            )
        baseline = _check_payload(db, check)
        if not requested or requested == (check.report_type or "full"):
            report = baseline.get("report") or {}
            findings = baseline.get("findings") or []
        else:
            # 其它报告类型：对同一 artifact 现场按该类型重算（不落库、不改当前 check 状态）。
            artifact = db.get(DeliveryArtifact, check.artifact_id)
            if artifact is None:
                raise LookupError("交付文件不存在")
            # 不写库：用独立 session 计算后丢弃，只返回视图结果。
            from ...db import get_session_factory
            from ...evaluation.delivery_quality import build_delivery_report

            scratch = get_session_factory()()
            try:
                project_obj = scratch.get(Project, project.id)
                report_obj, _scratch_check = build_delivery_report(
                    scratch,
                    project_obj,
                    scratch.get(DeliveryArtifact, artifact.id),
                    report_type=requested,
                    created_by=_actor(),
                )
                scope_findings = list(
                    scratch.scalars(
                        select(QualityFinding)
                        .where(QualityFinding.report_id == report_obj.id)
                        .order_by(QualityFinding.id)
                    )
                )
                report = _report_payload(report_obj, scope_findings)
                findings = [_finding_payload(row) for row in scope_findings]
            finally:
                scratch.rollback()
                scratch.close()
        report["report_type"] = requested or (check.report_type or "full")
        report["findings"] = findings
        report["recommendation"] = _delivery_recommendation(db, check, gate_status(db, project.id))
        return report


def _delivery_recommendation(db, check: DeliveryQaCheck, state: dict[str, Any]) -> dict[str, Any]:
    """最终交付建议：完全由当前状态与真实 finding 计数推导，不做主观打分。"""
    counts = dict((check.report_id and (
        db.get(QualityReport, check.report_id).risk_summary or {}
    ) or {}).get("by_level") or {})
    report = db.get(QualityReport, check.report_id) if check.report_id else None
    counts = dict((report.risk_summary or {}).get("by_level") or {}) if report is not None else counts
    code = str(state.get("state") or "unchecked")
    if code == "passed":
        decision = "deliver"
        message = "交付质检通过，可按流程交付"
    elif code == "waived":
        decision = "deliver_waived"
        message = "交付质检已由负责人豁免放行（豁免原因已留痕）"
    elif code == "needs_fix":
        decision = "fix_first"
        message = "存在需整改问题，修复并复检后再交付"
    elif code == "blocked":
        decision = "stop"
        message = "存在阻断问题或报告已失效（文件已变更），修复后重新质检"
    elif code == "checking":
        decision = "wait"
        message = "质检仍在进行，请等待完成"
    else:
        decision = "check_first"
        message = "尚未对最终交付文件质检，请先完成质检"
    return {
        "decision": decision,
        "message": message,
        "state": code,
        "check_id": check.id,
        "report_id": check.report_id,
        "counts": counts,
        "can_waive": code in {"needs_fix", "blocked"},
    }


@router.post("/projects/{ref}/delivery-quality/checks/{check_id}/waive")
def delivery_quality_waive(
    ref: str, check_id: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """owner/admin 豁免一次交付质检（原因 ≥4 字，写完整审计）。"""

    reason = str((payload or {}).get("reason") or "") if payload else ""
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_owner(role)
        check = _check_for_project(db, project.id, check_id)
        try:
            waiver = waive_delivery_qa(
                db,
                project_id=project.id,
                check_id=check.id,
                reason=reason,
                actor=_actor(),
                actor_role=role,
            )
        except ExportGateError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        returned = {
            "id": waiver["id"],
            "check_id": waiver["check_id"],
            "report_id": waiver["report_id"],
            "reason": waiver["reason"],
            "waived_by": waiver["waived_by"],
            "waived_at": clock.iso_beijing(waiver["waived_at"]),
            "sha256": waiver["sha256"],
        }
        return returned


@router.get("/projects/{ref}/delivery-quality/status")
def delivery_quality_status(ref: str) -> dict[str, Any]:
    with session_scope() as db:
        project, _role = _project(db, ref)
        return gate_status(db, project.id)


__all__ = ["router"]
