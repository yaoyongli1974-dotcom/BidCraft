"""交付质检后台任务（Job kind='delivery_qa'，P0-02）。

HTTP 层在同步模式直接解析；``{"async": true}`` 时只登记 artifact + Job，
由本 runner 认领后解析真实交付文件、生成 ``source='delivery'`` 的 QualityReport
与 DeliveryQaCheck，并把 check/report 指针写回 ``Job.result``。

与 evaluation/similarity runner 一致：所有参数来自 Job.payload（artifact_id /
report_type / created_by）；终态写入走 ``commit_fenced_result``——条件 UPDATE
与业务写入在同一事务里，租约失效的旧 worker 无法覆盖新 owner 的结果。
"""

from __future__ import annotations

import logging
from typing import Any

from .. import jobqueue, jobs
from ..db import session_scope
from ..jobqueue import JobAborted, fenced_job
from ..services.job_support import _fail_job

logger = logging.getLogger("bidcraft.workers")


def _fail(job_id: str, message: str, error: str) -> None:
    with session_scope() as db:
        job = fenced_job(db, job_id)
        if job is not None:
            _fail_job(db, job, message, error)


def _run_delivery_qa_job(job_id: str) -> None:
    """执行一次交付质检：解析 Job.payload.artifact_id 指向的真实文件。"""

    from ..evaluation.delivery_quality import DeliveryQaError, build_delivery_report
    from ..models import DeliveryArtifact, Project

    try:
        jobqueue.raise_if_aborted()
        jobqueue.assert_claim_current(job_id)
        with session_scope() as db:
            job = fenced_job(db, job_id)
            if job is None or job.status != "running":
                return
            job.progress = 10
            job.message = "正在解析最终交付文件…"
            db.flush()
            jobs.publish_event(job_id, "status", jobs.job_payload(job), db=db)
        jobqueue.raise_if_aborted()
        try:
            with jobqueue.commit_fenced_result(job_id) as (db, row):
                payload = dict(row.payload or {})
                project_id = str(row.project_id or payload.get("project_id") or "")
                artifact_id = str(payload.get("artifact_id") or "")
                report_type = str(payload.get("report_type") or "full")
                created_by = str(payload.get("created_by") or "system")
                project = db.get(Project, project_id) if project_id else None
                artifact = db.get(DeliveryArtifact, artifact_id) if artifact_id else None
                if project is None or artifact is None or artifact.project_id != project.id:
                    raise DeliveryQaError(404, "交付文件或项目不存在")
                report, check = build_delivery_report(
                    db,
                    project,
                    artifact,
                    report_type=report_type,
                    created_by=created_by,
                )
                result: dict[str, Any] = {
                    "check_id": check.id,
                    "report_id": report.id,
                    "artifact_id": artifact.id,
                    "artifact_sha256": artifact.sha256,
                    "status": check.status,
                    "verdict": report.verdict,
                }
                row.status = "done"
                row.progress = 100
                row.message = f"交付质检完成：{check.status}"
                row.result = result
                row.payload = {
                    **payload,
                    "report_id": report.id,
                    "check_id": check.id,
                }
                jobs.publish_event(
                    job_id,
                    "done",
                    {**jobs.job_payload(row), "result": result},
                    db=db,
                )
                db.flush()
        except DeliveryQaError as exc:
            _fail(job_id, "交付质检失败", str(exc))
    except JobAborted:
        logger.info("交付质检任务 %s 已中止，等待重新排队", job_id)
    except Exception as exc:  # noqa: BLE001 - runner 自己落失败状态
        logger.exception("交付质检任务失败 job_id=%s", job_id)
        _fail(job_id, "交付质检失败", str(exc)[:300])


__all__ = ["_run_delivery_qa_job"]
