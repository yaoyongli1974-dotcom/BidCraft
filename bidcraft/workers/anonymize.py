"""文档脱敏后台任务（Job kind='anonymize'）。

HTTP 层在上传/扫描阶段：小文件同步完成；大文件（>8MB）或显式 async 时创建
``AnonymizationJob`` + 队列 ``Job`` 并通过本 runner 执行。payload 带
``anonymization_job_id`` 与 ``phase``（scan|apply）。

与 evaluation/similarity runner 一致：worker 用 fenced job 模式认领，租约失效时
绝不写终态；任务重试（同一 Job 重新认领）幂等：scan 已完成/apply 已 applied 时
直接回报结果，不重复生成副本。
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

    anon_job_id = ""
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
            if anon_job.status == "cancelled":
                job.result = {
                    "anonymization_job_id": anon_job.id,
                    "status": anon_job.status,
                    "cancelled": True,
                }
                job.progress = 100
                job.message = "脱敏任务已取消"
                db.flush()
                jobs.publish_event(job_id, "status", jobs.job_payload(job), db=db)
            else:
                project = db.get(Project, anon_job.project_id)
                if project is None:
                    _fail_job(db, job, "脱敏任务失败", "项目不存在")
                    return
                if phase == "apply" and anon_job.status == "applying":
                    # async apply 路由已把状态 CAS 为 applying；service 只在
                    # scanned/confirming 时允许执行，因此这里先临时回到 confirming
                    # 再让 service 正常走「抢占 applying → 提交 → 清洗」流程。
                    anon_job.status = "confirming"
                    db.flush()
                try:
                    if phase == "apply":
                        # 重试幂等：已 applied 且有副本则直接回报。
                        already = (
                            anon_job.status == "applied"
                            and bool(anon_job.sanitized_sha256)
                            and bool(anon_job.sanitized_stored_path)
                        )
                        if not already:
                            apply_sanitization(db, anon_job, project, actor=actor)
                    else:
                        already = anon_job.status in {"scanned", "confirming"}
                        if not already:
                            run_scan(db, anon_job, project, actor=actor)
                except AnonymizationError as exc:
                    _fail_job(db, job, "脱敏任务失败", str(exc))
                    return
                except Exception as exc:  # noqa: BLE001 - 失败落 Job 失败状态
                    logger.exception("脱敏任务执行异常 job=%s", job_id)
                    _fail_job(db, job, "脱敏任务失败", f"脱敏任务执行异常：{type(exc).__name__}")
                    return
                job.progress = 100
                job.message = anon_job.message or "脱敏任务完成"
                job.result = {
                    "anonymization_job_id": anon_job.id,
                    "status": anon_job.status,
                    "passed": bool(anon_job.passed),
                    "sanitized_sha256": anon_job.sanitized_sha256 or "",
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
