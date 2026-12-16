"""API routes: /projects/{ref}/anonymization（文档脱敏 v0.35.0 P0-01）。

工作流：POST /scan（上传或引用已有源文件）→ GET /{job_id} 查看发现 →
POST /{job_id}/confirm 逐条/批量人工裁决 → POST /{job_id}/apply 生成脱敏
副本 → GET /{job_id}/report 读取 JSON / Markdown 报告。

鉴权：所有端点走 ``_project``（非成员/不存在一律 404，不泄露存在性）；
写操作追加 ``_require_write``（viewer 403）。响应不返回服务器内部路径。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, UploadFile

_core = sys.modules["bidcraft.api.app"]  # 运行期查找，保持 monkeypatch 生效

from ... import anonymization as anon_service  # noqa: E402
from ...anonymization import AnonymizationError  # noqa: E402
from ...documents.anonymize_report import render_markdown  # noqa: E402
from ...models import Job  # noqa: F401,E402
from ..schemas import (  # noqa: E402
    AnonymizationApplyRequest,
    AnonymizationConfirmRequest,
    AnonymizationScanRequest,
)
from ..shared import (  # noqa: F401,E402
    _project,
    _require_write,
    audit,
    current_user,
    session_scope,
)

router = APIRouter()

#: 扫描 >5MB 或图片多时较慢；超过该体积走异步（Job kind='anonymize'）。
_SYNC_SCAN_LIMIT_BYTES = 8 * 1024 * 1024


def _actor() -> str:
    return str((current_user() or {}).get("username") or "system")


def _user_id() -> str:
    return str((current_user() or {}).get("id") or "")


def _error(exc: AnonymizationError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _run_service(action):
    """执行 Service 调用并映射非 404 业务异常（404 交给全局 LookupError handler）。"""

    try:
        return action()
    except AnonymizationError as exc:
        if exc.status == 404:
            raise
        raise _error(exc) from exc


@router.post("/projects/{ref}/anonymization/scan", status_code=201)
async def anonymization_scan(
    ref: str,
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    """发起脱敏扫描：multipart 上传 DOCX（≤50MB），同步完成扫描并返回发现。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        running = anon_service.active_job(db, project.id)
        if running is not None:
            raise HTTPException(
                status_code=409,
                detail=f"已有脱敏任务在进行中（{running.id[:8]}），请先完成或等待其结束",
            )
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
            from ...models import AnonymizationJob

            source = anon_service._resolve_upload_source(db, project.id, staged, filename)
            job = AnonymizationJob(
                project_id=project.id,
                created_by=_actor(),
                message="排队中…",
                **source,
            )
            db.add(job)
            db.flush()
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
            return anon_service.job_payload(job)


@router.post("/projects/{ref}/anonymization/scan-ref", status_code=201)
def anonymization_scan_ref(ref: str, payload: AnonymizationScanRequest) -> dict[str, Any]:
    """对既有 SourceFile / 交付件（DOCX）发起脱敏扫描（JSON 引用，不上传文件）。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        running = anon_service.active_job(db, project.id)
        if running is not None:
            raise HTTPException(
                status_code=409,
                detail=f"已有脱敏任务在进行中（{running.id[:8]}），请先完成或等待其结束",
            )
        if not payload.source_file_id and not payload.delivery_id:
            raise HTTPException(status_code=400, detail="请提供 source_file_id 或 delivery_id")
        from ...models import AnonymizationJob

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
        return anon_service.job_payload(job)


@router.get("/projects/{ref}/anonymization/{job_id}")
def anonymization_job_detail(ref: str, job_id: str) -> dict[str, Any]:
    """任务详情（含发现与裁决状态；viewer 可读）。"""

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

        from ...models import AnonymizationJob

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


@router.post("/projects/{ref}/anonymization/{job_id}/apply")
def anonymization_apply(
    ref: str, job_id: str, payload: AnonymizationApplyRequest | None = None
) -> dict[str, Any]:
    """执行脱敏：生成脱敏副本（新文件，不覆盖原件）+ 复扫 + 报告。

    高风险发现必须先逐条 confirmed；存在未确认高风险时仍可执行（未确认项
    原文保留），但任务 ``passed=False``，绝不显示为通过。
    """

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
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
        return anon_service.job_payload(job)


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
    """取消未完成的任务（进行中不允许 apply/scan 复用同一项目时也会被拒）。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        job = anon_service.load_job(db, project.id, job_id)
        if job.status in {"applied", "failed", "cancelled"}:
            raise HTTPException(status_code=409, detail="任务已结束，不能取消")
        job.status = "cancelled"
        job.message = "已人工取消"
        audit(db, project.id, "anonymization.cancel", {"job_id": job.id})
        return anon_service.job_payload(job, include_findings=False)
