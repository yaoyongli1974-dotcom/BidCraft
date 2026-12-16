"""文档脱敏后台任务（Job kind='anonymize'）。

HTTP 层在上传/扫描阶段同步完成（DOCX 解析通常秒级）；本 runner 服务于
``BIDCRAFT_EMBEDDED_WORKERS=0`` 的分离部署与未来的异步入口：payload 里带
``job_id``（AnonymizationJob.id）与 ``phase``（scan|apply），按序执行并回报。

与 evaluation/similarity runner 一致：所有参数来自 Job.payload，worker 用
fenced job 模式认领，租约失效时绝不写终态。
"""

from __future__ import annotations

import logging

from .. import jobqueue, jobs
from ..db import session_scope
from ..jobqueue import JobAborted, fenced_job
from ..services.job_support import _fail_job

logger = logging.getLogger("bidcraft.workers")


def _run_anonymize_job(job_id: str) -> None:
    """执行一个脱敏任务：phase=scan（扫描）或 apply（清洗+报告）。"""

    from ..anonymization import AnonymizationError, apply_sanitization, run_scan
    from ..models import AnonymizationJob, Project

    try:
        jobqueue.raise_if_aborted()
        with session_scope() as db:
            job = fenced_job(db, job_id)
            if job is None or job.status != "running":
                return
            job.progress = 10
            job.message = "脱敏任务开始…"
            db.flush()
            jobs.publish_event(job_id, "status", jobs.job_payload(job), db=db)
            payload = dict(job.payload or {})
            anon_job_id = str(payload.get("anonymization_job_id") or "")
            phase = str(payload.get("phase") or "scan")
            actor = str(payload.get("created_by") or "system")
            anon_job = db.get(AnonymizationJob, anon_job_id) if anon_job_id else None
            if anon_job is None:
                _fail_job(db, job, "脱敏任务失败", "找不到脱敏任务记录")
                return
            project = db.get(Project, anon_job.project_id)
            if project is None:
                _fail_job(db, job, "脱敏任务失败", "项目不存在")
                return
            try:
                if phase == "apply":
                    apply_sanitization(db, anon_job, project, actor=actor)
                else:
                    run_scan(db, anon_job, project, actor=actor)
            except AnonymizationError as exc:
                _fail_job(db, job, "脱敏任务失败", str(exc))
                return
            job.progress = 100
            job.message = anon_job.message or "脱敏任务完成"
            job.result = {
                "anonymization_job_id": anon_job.id,
                "status": anon_job.status,
                "passed": bool(anon_job.passed),
                "counts": anon_job.counts or {},
            }
            db.flush()
            jobs.publish_event(job_id, "status", jobs.job_payload(job), db=db)
        jobqueue.raise_if_aborted()
        jobqueue.finalize_job_result(
            job_id,
            result={"anonymization_job_id": str(anon_job_id)},
            message="脱敏任务完成",
        )
    except JobAborted:
        logger.info("脱敏任务 %s 已中止，等待重新排队", job_id)
    except Exception as exc:  # noqa: BLE001 - runner 自己落失败状态
        jobqueue.log_job_failure(logger)
        with session_scope() as db:
            job = fenced_job(db, job_id)
            if job is not None:
                _fail_job(db, job, "脱敏任务失败", str(exc))


__all__ = ["_run_anonymize_job"]
