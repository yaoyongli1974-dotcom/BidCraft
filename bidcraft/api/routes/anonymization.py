"""API routes: /projects/{ref}/anonymization（文档脱敏 v0.35.0 P0-01）。

工作流：POST /scan（上传或引用已有源文件）→ GET /{job_id} 查看发现 →
POST /{job_id}/confirm 逐条/批量人工裁决 → POST /{job_id}/images/replace
替换图片（图片内文字/Logo）→ POST /{job_id}/apply 生成脱敏副本 →
GET /{job_id}/report 读取 JSON / Markdown 报告。

异步：大文件（> 8MB）或显式 ``?async=1`` 时，上传/创建 AnonymizationJob 后
创建 Job(kind='anonymize') 入队并返回 202 + ``job_id``（队列 Job id）；
apply 同样支持 ``?async=1``。

鉴权：所有端点走 ``_project``（非成员/不存在一律 404，不泄露存在性）；
写操作追加 ``_require_write``（viewer 403）。响应不返回服务器内部路径。
"""

from __future__ import annotations

import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

_core = sys.modules["bidcraft.api.app"]  # 运行期查找，保持 monkeypatch 生效

from ... import anonymization as anon_service  # noqa: E402
from ...anonymization import AnonymizationError  # noqa: E402
from ...documents.anonymize_report import render_markdown  # noqa: E402
from ...models import AnonymizationJob, Job  # noqa: F401,E402
from ..schemas import (  # noqa: E402
    AnonymizationApplyRequest,
    AnonymizationConfirmRequest,
    AnonymizationImageReview,
    AnonymizationScanRequest,
)
from ..shared import (  # noqa: F401,E402
    BATCH_STALE_SECONDS,
    Response,
    _cancel_stale_jobs,
    _project,
    _require_write,
    audit,
    billing,
    current_user,
    jobqueue,
    jobs,
    session_scope,
)

logger = logging.getLogger("bidcraft.api.anonymization")

router = APIRouter()

#: 扫描/脱敏超过该体积走后台任务（Job kind='anonymize'），小文件仍同步完成。
_SYNC_SCAN_LIMIT_BYTES = 8 * 1024 * 1024
_JOB_KIND = "anonymize"


def _actor() -> str:
    return str((current_user() or {}).get("username") or "system")


def _user_id() -> str:
    return str((current_user() or {}).get("id") or "")


def _error(exc: AnonymizationError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _enqueue_anonymize_job(
    db, project_id: str, anon_job_id: str, phase: str, *, actor: str
) -> tuple[str, int]:
    """创建 Job(kind='anonymize') 行并返回 Job id（与 AnonymizationJob 同事务）。"""

    user = current_user() or {}
    error = jobqueue.check_backpressure(db, user.get("id") or "")
    if error:
        raise HTTPException(status_code=429, detail=error)
    job = Job(
        project_id=project_id,
        kind=_JOB_KIND,
        status="queued",
        message="脱敏任务排队中…",
        payload={
            "owner_id": user.get("id") or "",
            "anonymization_job_id": anon_job_id,
            "phase": phase,
            "created_by": actor,
        },
    )
    db.add(job)
    db.flush()
    job_id = job.id
    owner_row = db.get(
        __import__("bidcraft.models", fromlist=["User"]).User, user.get("id") or ""
    )
    if owner_row is not None:
        try:
            job.priority = billing.queue_priority(db, owner_row)
        except Exception:  # noqa: BLE001 - 计费优先级失败不阻断
            logger.warning("脱敏任务优先级计算失败，使用默认优先级", exc_info=True)
    priority = job.priority
    jobs.publish_event(job_id, "queued", jobs.job_payload(job), db=db)
    return job_id, priority


def _cancel_stale_anonymize(db, project_id: str) -> None:
    stale = _cancel_stale_jobs(
        db,
        [_JOB_KIND],
        BATCH_STALE_SECONDS,
        project_id=project_id,
        stale_message="脱敏任务超时中断，已允许重新提交",
    )
    if stale is not None:
        raise HTTPException(status_code=409, detail="已有脱敏任务在运行")


def _submit_job(job_id: str, priority: int) -> None:
    jobqueue.submit(job_id=job_id, priority=priority)


@router.post("/projects/{ref}/anonymization/scan", status_code=201)
async def anonymization_scan(
    ref: str,
    request: Request,
    file: UploadFile | None = File(default=None),
    run_async: bool = Form(default=False, alias="async"),
    response: Response = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """发起脱敏扫描：multipart 上传 DOCX（≤50MB）。

    - 小文件（≤8MB）且未要求 async：同步返回 201 + 脱敏任务对象（含 findings）。
    - 大文件（>8MB）或 ``async=true``：持久化文件、创建脱敏任务与队列 Job，
      返回 202 + ``{"job_id": <队列Job id>, "anonymization_job_id": ...}``。
    """

    priority = 1
    enqueue_id = ""
    anon_job_id = ""
    payload: dict[str, Any] = {}
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        # 原子占用项目暗标流水线槽位（PG 用事务级咨询锁，SQLite 写事务串行）。
        try:
            anon_service.claim_scan_slot(db, project.id)
        except AnonymizationError as exc:
            raise _error(exc) from exc
        if file is None or not (file.filename or "").strip():
            raise HTTPException(status_code=400, detail="请上传 DOCX 文件")
        filename = Path((file.filename or "").replace("\\", "/")).name.strip() or "document.docx"
        if Path(filename).suffix.lower() != ".docx":
            raise HTTPException(status_code=400, detail="脱敏仅支持 DOCX 文件")
        with tempfile.TemporaryDirectory(prefix="bidcraft-anonymize-") as tmp:
            staged = Path(tmp) / filename
            total = 0
            with staged.open("wb") as handle:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > anon_service.MAX_SOURCE_BYTES:
                        handle.close()
                        staged.unlink(missing_ok=True)
                        raise HTTPException(status_code=413, detail="DOCX 文件不能超过 50MB")
                    handle.write(chunk)
            source = anon_service._resolve_upload_source(db, project.id, staged, filename)
            job = AnonymizationJob(
                project_id=project.id,
                created_by=_actor(),
                message="排队中…",
                **source,
            )
            db.add(job)
            db.flush()
            anon_job_id = job.id
            query_async = str(request.query_params.get("async") or "").strip().lower()
            use_async = (
                bool(run_async)
                or query_async in {"1", "true", "yes", "on"}
                or total > _SYNC_SCAN_LIMIT_BYTES
            )
            if use_async:
                _cancel_stale_anonymize(db, project.id)
                enqueue_id, priority = _enqueue_anonymize_job(
                    db, project.id, job.id, "scan", actor=_actor()
                )
                audit(
                    db,
                    project.id,
                    "anonymization.scan.async",
                    {
                        "job_id": enqueue_id,
                        "anonymization_job_id": job.id,
                        "source_filename": job.source_filename,
                        "source_sha256": job.source_sha256,
                        "source_size": total,
                    },
                )
            else:
                try:
                    anon_service.run_scan(db, job, project, actor=_actor())
                except AnonymizationError as exc:
                    if exc.status == 404:
                        raise
                    raise _error(exc) from exc
                audit(
                    db,
                    project.id,
                    "anonymization.scan",
                    {
                        "job_id": job.id,
                        "source_filename": job.source_filename,
                        "source_sha256": job.source_sha256,
                        "counts": job.counts,
                    },
                )
                payload = anon_service.job_payload(job)
    if enqueue_id:
        _submit_job(enqueue_id, priority)
        if response is not None:
            response.status_code = 202
        return {
            "job_id": enqueue_id,
            "anonymization_job_id": anon_job_id,
            "status": "queued",
            "phase": "scan",
        }
    return payload


@router.post("/projects/{ref}/anonymization/scan-ref", status_code=201)
def anonymization_scan_ref(
    ref: str,
    payload: AnonymizationScanRequest,
    request: Request,
    response: Response = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """对既有 SourceFile / 交付件（DOCX）发起脱敏扫描（JSON 引用，不上传文件）。"""

    enqueue_id = ""
    priority = 1
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            anon_service.claim_scan_slot(db, project.id)
        except AnonymizationError as exc:
            raise _error(exc) from exc
        if not payload.source_file_id and not payload.delivery_id:
            raise HTTPException(status_code=400, detail="请提供 source_file_id 或 delivery_id")
        source = anon_service.resolve_source(
            db,
            project.id,
            source_file_id=payload.source_file_id or "",
            delivery_id=payload.delivery_id or "",
        )
        job = AnonymizationJob(
            project_id=project.id,
            created_by=_actor(),
            message="排队中…",
            **source,
        )
        db.add(job)
        db.flush()
        query_async = str(request.query_params.get("async") or "").strip().lower()
        use_async = (
            query_async in {"1", "true", "yes", "on"}
            or int(source.get("source_size") or 0) > _SYNC_SCAN_LIMIT_BYTES
        )
        if use_async:
            _cancel_stale_anonymize(db, project.id)
            enqueue_id, priority = _enqueue_anonymize_job(
                db, project.id, job.id, "scan", actor=_actor()
            )
            audit(
                db,
                project.id,
                "anonymization.scan.async",
                {
                    "job_id": enqueue_id,
                    "anonymization_job_id": job.id,
                    "source_kind": job.source_kind,
                    "source_sha256": job.source_sha256,
                },
            )
            payload_out = anon_service.job_payload(job, include_findings=False)
        else:
            try:
                anon_service.run_scan(db, job, project, actor=_actor())
            except AnonymizationError as exc:
                if exc.status == 404:
                    raise
                raise _error(exc) from exc
            audit(
                db,
                project.id,
                "anonymization.scan",
                {
                    "job_id": job.id,
                    "source_kind": job.source_kind,
                    "source_file_id": job.source_file_id,
                    "source_sha256": job.source_sha256,
                    "counts": job.counts,
                },
            )
            payload_out = anon_service.job_payload(job)
    if enqueue_id:
        _submit_job(enqueue_id, priority)
        if response is not None:
            response.status_code = 202
        return {
            "job_id": enqueue_id,
            "anonymization_job_id": payload_out["id"],
            "status": "queued",
            "phase": "scan",
        }
    return payload_out


@router.get("/projects/{ref}/anonymization/{job_id}")
def anonymization_job_detail(ref: str, job_id: str) -> dict[str, Any]:
    """任务详情（含发现、图片记录与裁决状态；viewer 可读）。"""

    with session_scope() as db:
        project, _role = _project(db, ref)
        job = anon_service.load_job(db, project.id, job_id)
        return anon_service.job_payload(job)


@router.get("/projects/{ref}/anonymization")
def anonymization_job_list(ref: str, limit: int = 20) -> list[dict[str, Any]]:
    """历史脱敏任务列表（最新在前）。"""

    capped = max(1, min(int(limit), 100))
    with session_scope() as db:
        project, _role = _project(db, ref)
        from sqlalchemy import select

        rows = db.scalars(
            select(AnonymizationJob)
            .where(AnonymizationJob.project_id == project.id)
            .order_by(AnonymizationJob.created_at.desc())
            .limit(capped)
        )
        return [anon_service.job_payload(row, include_findings=False) for row in rows]


@router.post("/projects/{ref}/anonymization/{job_id}/confirm")
def anonymization_confirm(
    ref: str, job_id: str, payload: AnonymizationConfirmRequest
) -> dict[str, Any]:
    """逐条/批量确认：body.verdicts = [{id, verdict, action?, note?}]。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
        try:
            job = anon_service.confirm_findings(
                db, job, project, payload.verdicts or [], actor=_actor()
            )
        except AnonymizationError as exc:
            if exc.status == 404:
                raise
            raise _error(exc) from exc
        audit(
            db,
            project.id,
            "anonymization.confirm",
            {
                "job_id": job.id,
                "verdicts": len(payload.verdicts or []),
                "pending": int((job.counts or {}).get("pending") or 0),
            },
        )
        return anon_service.job_payload(job)


@router.post("/projects/{ref}/anonymization/{job_id}/images/replace")
async def anonymization_replace_image(
    ref: str,
    job_id: str,
    file: UploadFile = File(...),
    finding_id: str = Form(default=""),
    part: str = Form(default=""),
) -> dict[str, Any]:
    """人工上传替换图片（图片内 OCR 文字 / Logo 的唯一可靠脱敏路径）。

    校验类型/大小/真实可解码后保存到任务目录并登记替换 SHA256；原文件只读。
    """

    filename = Path((file.filename or "").replace("\\", "/")).name.strip() or "image.png"
    total = 0
    chunks: list[bytes] = []
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > anon_service.MAX_IMAGE_REPLACEMENT_BYTES:
            raise HTTPException(status_code=413, detail="替换图片不能超过 5MB")
        chunks.append(chunk)
    data = b"".join(chunks)
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
        try:
            job = anon_service.replace_image(
                db,
                job,
                project,
                finding_id=finding_id,
                part=part,
                filename=filename,
                data=data,
                actor=_actor(),
            )
        except AnonymizationError as exc:
            if exc.status == 404:
                raise
            raise _error(exc) from exc
        audit(
            db,
            project.id,
            "anonymization.image_replace",
            {
                "job_id": job.id,
                "finding_id": finding_id or None,
                "filename": filename,
                "size": len(data),
                "replacement_sha256": anon_service.anonymize._sha256_bytes(data),
            },
        )
        return anon_service.job_payload(job)


@router.post("/projects/{ref}/anonymization/{job_id}/images/review")
def anonymization_review_image(
    ref: str,
    job_id: str,
    payload: AnonymizationImageReview,
) -> dict[str, Any]:
    """人工复核图片：OCR 未命中不等于图片安全，必须显式确认或标记需替换。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
        try:
            job = anon_service.review_image(
                db,
                job,
                part=payload.part,
                media=payload.media,
                decision=payload.decision,
                note=payload.note,
                actor=_actor(),
            )
        except AnonymizationError as exc:
            if exc.status == 404:
                raise
            raise _error(exc) from exc
        audit(
            db,
            project.id,
            "anonymization.image_review",
            {
                "job_id": job.id,
                "part": payload.part or payload.media,
                "decision": payload.decision,
                "review_pending": int((job.counts or {}).get("images_review_pending") or 0),
            },
        )
        return anon_service.job_payload(job)


@router.post("/projects/{ref}/anonymization/{job_id}/apply")
def anonymization_apply(
    ref: str,
    job_id: str,
    payload: AnonymizationApplyRequest | None = None,
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """执行脱敏：生成脱敏副本（新文件，不覆盖原件）+ 复扫 + 报告。

    高风险发现必须先逐条 confirmed；图片内文字/Logo 必须人工替换图片。
    存在未确认/未替换项时仍可执行（原文保留），但任务 ``passed=False``。
    ``async=true`` 时创建 Job(kind='anonymize', phase='apply') 返回 202。
    """

    enqueue_id = ""
    priority = 1
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
        if job.status not in {"scanned", "confirming"}:
            raise HTTPException(status_code=409, detail="当前状态不允许执行脱敏，请先完成扫描")
        query_async = str(request.query_params.get("async") or "").strip().lower()
        if query_async in {"1", "true", "yes", "on"}:
            # 先 CAS 占位 applying，避免并发 apply；worker 执行前会再次校验状态。
            from sqlalchemy import update

            claimed = db.execute(
                update(AnonymizationJob)
                .where(
                    AnonymizationJob.id == job.id,
                    AnonymizationJob.status.in_(["scanned", "confirming"]),
                )
                .values(status="applying", message="脱敏执行排队中…")
            )
            if claimed.rowcount != 1:
                raise HTTPException(status_code=409, detail="脱敏任务正在执行或已完成，请勿重复提交")
            _cancel_stale_anonymize(db, project.id)
            enqueue_id, priority = _enqueue_anonymize_job(
                db, project.id, job.id, "apply", actor=_actor()
            )
            audit(
                db,
                project.id,
                "anonymization.apply.async",
                {"job_id": enqueue_id, "anonymization_job_id": job.id},
            )
        else:
            try:
                job = anon_service.apply_sanitization(db, job, project, actor=_actor())
            except AnonymizationError as exc:
                if exc.status == 404:
                    raise
                # 失败状态已由 Service 层在独立事务落库。
                raise _error(exc) from exc
            audit(
                db,
                project.id,
                "anonymization.apply",
                {
                    "job_id": job.id,
                    "passed": bool(job.passed),
                    "sanitized_sha256": job.sanitized_sha256,
                    "residual": len(job.residual or []),
                    "counts": job.counts,
                },
            )
            payload_out = anon_service.job_payload(job)
    if enqueue_id:
        _submit_job(enqueue_id, priority)
        if response is not None:
            response.status_code = 202
        return {
            "job_id": enqueue_id,
            "anonymization_job_id": job_id,
            "status": "queued",
            "phase": "apply",
        }
    return payload_out


@router.get("/projects/{ref}/anonymization/{job_id}/report")
def anonymization_report(ref: str, job_id: str, format: str = "json") -> Any:
    """读取报告：JSON（默认）或 ``?format=markdown`` 返回 Markdown 文本。"""

    with session_scope() as db:
        project, _role = _project(db, ref)
        job = anon_service.load_job(db, project.id, job_id)
        fmt = (format or "json").strip().lower()
        if fmt in {"md", "markdown", "text"}:
            markdown = job.report_markdown or render_markdown(job.report or {})
            from fastapi import Response

            return Response(
                content=markdown,
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="anonymization-{job.id[:8]}.md"'
                },
            )
        if fmt not in {"json", ""}:
            raise HTTPException(status_code=400, detail="format 只能是 json 或 markdown")
        report = dict(job.report or {})
        report.setdefault("job_id", job.id)
        report["passed"] = bool(job.passed)
        report["status"] = job.status
        return report


@router.delete("/projects/{ref}/anonymization/{job_id}")
def anonymization_cancel(ref: str, job_id: str) -> dict[str, Any]:
    """取消未完成的任务；同时把排队/运行中的队列 Job 置为 cancelled。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
        if job.status in {"applied", "failed", "cancelled"}:
            raise HTTPException(status_code=409, detail="任务已结束，不能取消")
        # 同步取消队列侧 Job（若存在），worker 认领时会因状态变了而跳过。
        from sqlalchemy import select

        queued = list(
            db.scalars(
                select(Job).where(
                    Job.project_id == project.id,
                    Job.kind == _JOB_KIND,
                    Job.status.in_(["queued", "running"]),
                )
            )
        )
        for row in queued:
            payload = dict(row.payload or {})
            if str(payload.get("anonymization_job_id") or "") == job.id:
                row.status = "cancelled"
                row.message = "已人工取消"
        job.status = "cancelled"
        job.message = "已人工取消"
        job.passed = False
        audit(db, project.id, "anonymization.cancel", {"job_id": job.id})
        return anon_service.job_payload(job, include_findings=False)
