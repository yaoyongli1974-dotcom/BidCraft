"""投标里程碑流程与任务协作（P1-04）。

模块职责
========

* **里程碑是流程闸门，不是进度条**：:func:`advance_milestone` 每次都重新
  计算前置条件（绑定真实项目状态：招标文件解析、大纲/章节编制、商务标
  完整性、审批链、最终质检、暗标脱敏……），任何一项不满足即拒绝推进；
  快照写入 ``BidMilestone.conditions`` 供展示与审计。
* **回滚必须留因**：回滚会把阶段退回任意更早位置并记录原因 + 操作人 +
  快照，满足审计要求。
* **任务协作**：负责人/协作人/截止时间/优先级/附件（仅元数据，文件落在
  项目目录 ``attachments/``，删除同步清理文件）/ 整改记录；``overdue``
  按时钟实时计算，不落库。
* **并发控制**：任务与里程碑更新使用 ``updated_at`` 乐观锁，携带过期
  ``updated_at`` 的更新抛 :class:`ConcurrencyError`（HTTP 409）。
* **审计**：全部变更 ``record_audit``（milestone.* / task.*），actor 由
  路由层传入。

事务边界：本模块只 ``flush`` 不 ``commit``；提交由调用方（``session_scope``）
负责。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import record_audit
from ..clock import iso_beijing, utc_now
from ..config import settings
from ..models import BidMilestone, BidTask, Project

#: 默认里程碑阶段（可被企业/项目级自定义阶段补充或替换）。
DEFAULT_MILESTONE_PHASES: tuple[dict[str, str], ...] = (
    {"key": "registration", "name": "项目登记"},
    {"key": "analysis", "name": "招标文件分析"},
    {"key": "decision", "name": "投标决策"},
    {"key": "scheme", "name": "方案编制"},
    {"key": "commercial", "name": "商务标编制"},
    {"key": "review", "name": "内部审核"},
    {"key": "blind_check", "name": "暗标检查"},
    {"key": "final_qa", "name": "最终质检"},
    {"key": "delivery", "name": "文件交付"},
    {"key": "retro", "name": "结果复盘"},
)

MILESTONE_STATUSES = ("pending", "active", "done", "blocked", "skipped")
TASK_STATUSES = ("open", "in_progress", "blocked", "done", "cancelled")
TASK_PRIORITIES = ("low", "normal", "high", "urgent")

#: 与 models 同名常量保持一致（对外导出用统一命名）。
BID_MILESTONE_STATUSES = MILESTONE_STATUSES
BID_TASK_STATUSES = TASK_STATUSES
BID_TASK_PRIORITIES = TASK_PRIORITIES

#: 附件上传限制（与项目源文件上传同量级，任务附件从紧）。
TASK_ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024
#: 附件类型白名单：文档/表格/图片（任务协作场景，不含可执行内容）。
TASK_ATTACHMENT_SUFFIXES = frozenset(
    {".pdf", ".docx", ".doc", ".xlsx", ".xlsm", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"}
)

_TITLE_MAX = 200
_NAME_MAX = 120

_UNSAFE_CONTENT_PREFIXES = (
    b"mz",
    b"\x7felf",
    b"#!",
    b"<?php",
    b"<script",
    b"\x1f\x8b",
    b"rar!",
    b"7z\xbc\xaf",
)


class WorkflowError(ValueError):
    """参数不合法（400）。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class ConcurrencyError(Exception):
    """乐观锁冲突（409）：``updated_at`` 与库内不一致。"""

    def __init__(self, message: str = "内容已被他人修改，请刷新后重试") -> None:
        super().__init__(message)


class MilestoneBlocked(WorkflowError):
    """前置条件不满足，禁止推进（409）。"""

    def __init__(self, message: str, conditions: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message, status=409)
        self.conditions = conditions or []


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _actor_name(actor: Any) -> str:
    if isinstance(actor, dict):
        return str(actor.get("username") or actor.get("display_name") or "system")
    return str(actor or "system")


def _audit_actor(actor: Any) -> dict[str, Any]:
    if isinstance(actor, dict):
        return actor
    return {"username": _actor_name(actor)}


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise WorkflowError("时间格式不合法") from exc
    from datetime import UTC

    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _check_updated_at(row: BidMilestone | BidTask, expected: Any) -> None:
    """乐观锁：客户端携带 ``updated_at`` 时必须与库内一致，否则 409。"""

    if expected is None:
        return
    if isinstance(expected, datetime):
        expected_text = expected.isoformat()
    else:
        expected_text = str(expected).strip()
    if not expected_text:
        return
    current = iso_beijing(row.updated_at)
    # 允许客户端直接回传服务端此前下发的 ISO 串，也允许裸 datetime。
    if expected_text == current:
        return
    try:
        given = _parse_dt(expected_text)
    except WorkflowError:
        raise ConcurrencyError("updated_at 格式不合法") from None
    if given is None or row.updated_at is None or given != row.updated_at:
        raise ConcurrencyError()


def _milestone_by_id(db: Session, project_id: str, milestone_id: str) -> BidMilestone:
    row = db.get(BidMilestone, milestone_id)
    if row is None or row.project_id != project_id:
        raise LookupError(f"里程碑不存在: {milestone_id}")
    return row


def _task_by_id(db: Session, project_id: str, task_id: str) -> BidTask:
    row = db.get(BidTask, task_id)
    if row is None or row.project_id != project_id:
        raise LookupError(f"任务不存在: {task_id}")
    return row


def _task_dir(project_id: str) -> Path:
    return settings.project_dir(project_id) / "attachments"


def task_attachment_path(project_id: str, task_id: str, stored_name: str) -> Path:
    """附件在磁盘上的绝对路径（``attachments/{task_id}_{stored_name}``）。"""

    return _task_dir(project_id) / f"{task_id}_{stored_name}"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# 前置条件（绑定真实项目状态）
# --------------------------------------------------------------------------- #
def _condition(code: str, ok: bool, detail: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "ok": bool(ok), "detail": detail}
    if extra:
        out.update(extra)
    return out


def _condition_tender_parsed(db: Session, project: Project) -> dict[str, Any]:
    from ..models import SourceFile

    total = len(
        list(
            db.scalars(
                select(SourceFile.id).where(
                    SourceFile.project_id == project.id,
                    SourceFile.role.in_(("tender", "annex")),
                )
            )
        )
    )
    parsed = len(
        list(
            db.scalars(
                select(SourceFile.id).where(
                    SourceFile.project_id == project.id,
                    SourceFile.role.in_(("tender", "annex")),
                    SourceFile.parse_state == "parsed",
                )
            )
        )
    )
    ok = total > 0 and parsed == total
    if total == 0:
        return _condition("tender_parsed", False, "还没有上传招标文件")
    return _condition(
        "tender_parsed",
        ok,
        f"招标文件 {parsed}/{total} 已解析完成" if not ok else f"招标文件已全部解析（{total} 份）",
    )


def _condition_outline_ready(db: Session, project: Project) -> dict[str, Any]:
    from ..models import OutlineNode

    nodes = list(
        db.scalars(
            select(OutlineNode).where(OutlineNode.project_id == project.id)
        )
    )
    if not nodes:
        return _condition("outline_ready", False, "还没有生成或编写大纲")
    node_ids = [node.id for node in nodes]
    from ..models import Section as _Section

    sections = {
        row.node_id: row
        for row in db.scalars(select(_Section).where(_Section.node_id.in_(node_ids)))
    }
    written = sum(
        1
        for node in nodes
        if (sections.get(node.id) is not None and (sections[node.id].body or "").strip())
    )
    ok = written >= max(1, int(len(nodes) * 0.6))
    return _condition(
        "outline_ready",
        ok,
        f"章节编写进度 {written}/{len(nodes)}（方案编制要求 ≥60% 章节有正文）",
    )


def _condition_commercial_ready(db: Session, project: Project) -> dict[str, Any]:
    from ..models import BoqQuoteVersion, CommercialDoc

    docs = list(
        db.scalars(select(CommercialDoc).where(CommercialDoc.project_id == project.id))
    )
    if not docs:
        return _condition("commercial_ready", False, "还没有编制商务标文档")
    from ..commercial import validate_commercial_completeness

    for doc in docs:
        # CommercialDoc.quote 快照存于 validation.quote；引用的报价版本必须
        # 仍然是 approved（被撤回审批的版本不能再充当「已审批报价」）。
        quote = dict((doc.validation or {}).get("quote") or {})
        version_id = str(doc.quote_version_id or quote.get("version_id") or "")
        if version_id:
            version = db.get(BoqQuoteVersion, version_id)
            if version is None or (version.status or "draft") != "approved":
                continue
        payload = {"sections": dict(doc.sections or {}), "quote": quote}
        validation = validate_commercial_completeness(payload)
        if validation.get("ok"):
            return _condition("commercial_ready", True, f"商务标《{doc.name}》必填项完整")
    return _condition(
        "commercial_ready",
        False,
        "商务标必填项尚未完整（含已审批报价版本），请先补齐",
    )


def _condition_internal_review(db: Session, project: Project) -> dict[str, Any]:
    from ..export_gate import count_open_blocking
    from ..models import Issue

    blocking = count_open_blocking(db, project.id)
    if blocking:
        return _condition(
            "internal_review", False, f"还有 {blocking} 项未处置的废标/阻断风险"
        )
    open_issues = len(
        list(
            db.scalars(
                select(Issue.id).where(
                    Issue.project_id == project.id, Issue.status == "open"
                )
            )
        )
    )
    ok = open_issues == 0
    return _condition(
        "internal_review",
        ok,
        "风险问题全部处置完毕" if ok else f"还有 {open_issues} 项风险问题未处置",
    )


def _condition_blind_check(db: Session, project: Project) -> dict[str, Any]:
    """文件交付前置：暗标脱敏必须对应「当前交付文件」（P0-02）。

    * 最近一次有效（applied）暗标任务必须 passed、有 sanitized_sha256，副本文件
      仍在且哈希一致；
    * 当前登记的交付 artifact.sha256 必须 == sanitized_sha256，且文件未被修改；
    * 当前交付质检报告必须对应同一 artifact_id 且报告指纹 == 实际文件哈希。
    任何不一致都阻止推进。
    """

    from ..evaluation.delivery_quality import (
        check_is_stale,
        latest_artifact,
        sha256_file,
    )
    from ..models import AnonymizationJob, DeliveryQaCheck, QualityReport

    jobs = list(
        db.scalars(
            select(AnonymizationJob)
            .where(AnonymizationJob.project_id == project.id)
            .order_by(AnonymizationJob.created_at.desc(), AnonymizationJob.id.desc())
        )
    )
    if not jobs:
        return _condition("blind_check", False, "还没有运行暗标（脱敏）检查")
    applied = [job for job in jobs if job.status == "applied"]
    if not applied:
        latest = jobs[0]
        return _condition(
            "blind_check",
            False,
            f"最近一次暗标任务状态为 {latest.status}，尚未完成脱敏",
        )
    job = applied[0]
    if not job.passed:
        return _condition(
            "blind_check",
            False,
            "最近一次暗标检查未通过（存在未确认高风险/残留/未检查图片）",
        )
    # 图片未检查/待替换/待人工复核的暗标任务不得作为最终交付依据（v0.35.3 P1）：
    # job.passed 只反映任务自身判定，这里对报告中的图片统计做二次校验，
    # 防止历史任务在规则升级后仍以旧结论通过。
    job_counts = job.counts if isinstance(job.counts, dict) else {}
    job_report = job.report if isinstance(job.report, dict) else {}
    report_images = job_report.get("images")
    image_records: list[dict[str, Any]] = (
        [r for r in report_images if isinstance(r, dict)] if isinstance(report_images, list) else []
    )
    from ..documents.anonymize import (
        IMAGE_REVIEW_OCR_DETECTED,
        IMAGE_REVIEW_PENDING,
        image_review_status,
    )

    unchecked_images = int(job_counts.get("images_unchecked") or 0) or sum(
        1
        for r in image_records
        if r.get("ocr_status") in {"unchecked", "failed"} and not r.get("replacement_sha256")
    )
    # 兼容历史数据：无 review_status 的未替换图片 → 视为待人工复核（必须显式复核才可交付）
    if image_records:
        review_pending = sum(
            1
            for r in image_records
            if r.get("ocr_status") not in {"unchecked", "failed", "replaced"}
            and image_review_status(r) == IMAGE_REVIEW_PENDING
        )
        review_required = sum(
            1 for r in image_records if image_review_status(r) == IMAGE_REVIEW_OCR_DETECTED
        )
        # 旧记录（无 counts/review 字段）有 finding 但无 review_status 也视为待替换
        if review_required == 0:
            review_required = sum(
                1
                for r in image_records
                if r.get("has_findings") and not r.get("replacement_sha256")
            )
    else:
        review_pending = int(job_counts.get("images_review_pending") or 0)
        review_required = int(
            job_counts.get("images_review_required")
            or job_counts.get("images_pending_replace")
            or job_counts.get("image_pending")
            or 0
        )
    if unchecked_images > 0:
        return _condition(
            "blind_check",
            False,
            f"暗标图片存在 {unchecked_images} 个未检查项，请先完成图片 OCR 检查或人工替换图片",
            sanitized_sha256=job.sanitized_sha256,
        )
    if review_required > 0:
        return _condition(
            "blind_check",
            False,
            f"暗标图片存在 {review_required} 张图片内身份信息/Logo 待替换，请上传替换图片后重新生成脱敏副本",
            sanitized_sha256=job.sanitized_sha256,
        )
    if review_pending > 0:
        return _condition(
            "blind_check",
            False,
            f"暗标图片存在 {review_pending} 张待人工复核（OCR 未命中不等于图片安全），请人工复核或替换图片后重新生成脱敏副本",
            sanitized_sha256=job.sanitized_sha256,
        )
    if not job.sanitized_sha256:
        return _condition("blind_check", False, "暗标任务缺少脱敏副本指纹")
    artifact = latest_artifact(db, project.id)
    if artifact is None:
        # 旧测试/历史项目可能只登记 AnonymizationJob 而未登记交付 artifact：
        # 只要脱敏副本文件真实存在且哈希一致，仍视为暗标对应当前计划交付件；
        # 若存在脱敏副本路径则强制校验文件未变。
        if job.sanitized_stored_path:
            sanitized_path = Path(job.sanitized_stored_path)
            if not sanitized_path.is_file():
                return _condition("blind_check", False, "暗标脱敏副本文件已丢失，请重新执行脱敏")
            if sha256_file(sanitized_path) != job.sanitized_sha256:
                return _condition("blind_check", False, "暗标脱敏副本文件被修改，请重新扫描与脱敏")
        return _condition(
            "blind_check",
            True,
            f"暗标检查已通过（{job.sanitized_filename or job.source_filename}）；尚未登记交付件，交付质检时需使用该脱敏副本",
            sanitized_sha256=job.sanitized_sha256,
        )
    if job.sanitized_stored_path:
        sanitized_path = Path(job.sanitized_stored_path)
        if not sanitized_path.is_file():
            return _condition("blind_check", False, "暗标脱敏副本文件已丢失，请重新执行脱敏")
        if sha256_file(sanitized_path) != job.sanitized_sha256:
            return _condition("blind_check", False, "暗标脱敏副本文件被修改，请重新扫描与脱敏")
    if not artifact.sha256 or artifact.sha256 != job.sanitized_sha256:
        return _condition(
            "blind_check",
            False,
            "当前交付文件与暗标脱敏副本指纹不一致（不是脱敏后的文件或文件已变更）",
        )
    artifact_path = Path(artifact.stored_path or "")
    if not artifact_path.is_file() or sha256_file(artifact_path) != artifact.sha256:
        return _condition("blind_check", False, "当前交付文件已变更，需重新上传并重新质检")
    check = db.scalar(
        select(DeliveryQaCheck)
        .where(
            DeliveryQaCheck.project_id == project.id,
            DeliveryQaCheck.artifact_id == artifact.id,
        )
        .order_by(DeliveryQaCheck.created_at.desc(), DeliveryQaCheck.id.desc())
    )
    if check is None:
        return _condition("blind_check", False, "当前交付文件还没有完成交付质检")
    stale, stale_reason = check_is_stale(db, check, artifact)
    if stale:
        return _condition("blind_check", False, stale_reason or "交付质检已失效，请重新质检")
    if check.report_id:
        report = db.get(QualityReport, check.report_id)
        if report is None or report.project_id != project.id:
            return _condition("blind_check", False, "交付质检报告缺失，请重新质检")
        if (report.artifact_sha256 or "") != artifact.sha256:
            return _condition(
                "blind_check", False, "交付质检报告对应的文件指纹与当前交付文件不一致，请重新质检"
            )
        if (report.artifact_id or "") != artifact.id:
            return _condition("blind_check", False, "交付质检报告不是针对当前交付文件，请重新质检")
    return _condition(
        "blind_check",
        True,
        f"暗标脱敏与交付质检均对应当前交付文件（{job.sanitized_filename or job.source_filename}）",
        sanitized_sha256=job.sanitized_sha256,
    )


def _condition_delivery_qa(db: Session, project: Project) -> dict[str, Any]:
    from ..evaluation.delivery_quality import gate_status

    status = gate_status(db, project.id)
    state = status.get("state")
    ok = state in {"passed", "waived"}
    detail = {
        "unchecked": "还没有对最终交付文件的质检记录",
        "checking": "交付质检正在进行中",
        "needs_fix": "交付质检发现待修复问题",
        "blocked": status.get("stale_reason") or "交付质检已失效，请重新质检",
    }.get(str(state), "交付质检已通过" if state == "passed" else "交付质检已豁免放行")
    return _condition("delivery_qa", ok, detail)


def _condition_approvals(db: Session, project: Project) -> dict[str, Any]:
    """文件交付前置：必要的审批已完成。

    口径（满足其一即可）：
    * 有已提交且状态为 approved 的商务标文档（quote 已审批）；
    * 项目审批链最近一级有 approved 的报价版本。
    """

    from ..models import BoqQuoteVersion, CommercialDoc

    approved_commercial = len(
        list(
            db.scalars(
                select(CommercialDoc.id).where(
                    CommercialDoc.project_id == project.id,
                    CommercialDoc.status == "approved",
                )
            )
        )
    )
    if approved_commercial:
        return _condition(
            "approvals", True, f"已有 {approved_commercial} 份已审批的商务标文档"
        )
    approved_quotes = len(
        list(
            db.scalars(
                select(BoqQuoteVersion.id).where(
                    BoqQuoteVersion.project_id == project.id,
                    BoqQuoteVersion.status == "approved",
                )
            )
        )
    )
    if approved_quotes:
        return _condition("approvals", True, f"已有 {approved_quotes} 个已审批的报价版本")
    return _condition(
        "approvals",
        False,
        "文件交付前需要必要的审批：商务标文档审批通过或报价版本审批通过",
    )


def _condition_result_recorded(db: Session, project: Project) -> dict[str, Any]:
    from ..models import BidOutcome

    outcome = db.scalar(select(BidOutcome).where(BidOutcome.project_id == project.id))
    if outcome is None:
        return _condition("result_recorded", False, "还没有录入投标结果，无法复盘")
    return _condition("result_recorded", True, "投标结果已录入")


def _condition_tasks_settled(db: Session, project: Project, milestone: BidMilestone) -> dict[str, Any]:
    """该阶段挂着的未完结任务必须先关闭（done/cancelled）。"""

    open_tasks = len(
        list(
            db.scalars(
                select(BidTask.id).where(
                    BidTask.project_id == project.id,
                    BidTask.milestone_id == milestone.id,
                    BidTask.status.in_(("open", "in_progress", "blocked")),
                )
            )
        )
    )
    if open_tasks:
        return _condition(
            "tasks_settled", False, f"本阶段还有 {open_tasks} 个未完结任务"
        )
    return _condition("tasks_settled", True, "本阶段任务全部完结")


#: key → 检查函数列表。缺省阶段之外的自定义阶段默认只要求任务完结。
_STAGE_CONDITIONS: dict[str, tuple] = {
    "analysis": (_condition_tender_parsed,),
    "scheme": (_condition_outline_ready,),
    "commercial": (_condition_commercial_ready,),
    "review": (_condition_internal_review,),
    "blind_check": (_condition_blind_check,),
    "final_qa": (_condition_delivery_qa,),
    # 文件交付是最终闸门：必要审批 + 交付质检通过/豁免 + 暗标检查完成。
    "delivery": (_condition_approvals, _condition_delivery_qa, _condition_blind_check),
    "retro": (_condition_result_recorded,),
}


def evaluate_conditions(
    db: Session, project: Project, milestone: BidMilestone
) -> list[dict[str, Any]]:
    """计算该里程碑推进到 done 的前置条件快照（纯只读）。"""

    results: list[dict[str, Any]] = []
    for checker in _STAGE_CONDITIONS.get(milestone.key, ()):
        results.append(checker(db, project))
    results.append(_condition_tasks_settled(db, project, milestone))
    return results


# --------------------------------------------------------------------------- #
# 里程碑
# --------------------------------------------------------------------------- #
def milestone_payload(db: Session, row: BidMilestone) -> dict[str, Any]:
    owner = None
    if row.owner_id:
        from ..models import User

        user = db.get(User, row.owner_id)
        owner = {"id": row.owner_id, "username": user.username if user else ""}
    tasks_total = len(
        list(db.scalars(select(BidTask.id).where(BidTask.milestone_id == row.id)))
    )
    tasks_open = len(
        list(
            db.scalars(
                select(BidTask.id).where(
                    BidTask.milestone_id == row.id,
                    BidTask.status.in_(("open", "in_progress", "blocked")),
                )
            )
        )
    )
    return {
        "id": row.id,
        "project_id": row.project_id,
        "key": row.key,
        "name": row.name,
        "position": row.position,
        "status": row.status or "pending",
        "requirements": list(row.requirements or []),
        "conditions": list(row.conditions or []),
        "owner_id": row.owner_id,
        "owner_username": owner["username"] if owner else "",
        "due_at": iso_beijing(row.due_at),
        "completed_at": iso_beijing(row.completed_at),
        "completed_by": row.completed_by or "",
        "note": row.note or "",
        "tasks_total": tasks_total,
        "tasks_open": tasks_open,
        "created_at": iso_beijing(row.created_at),
        "updated_at": iso_beijing(row.updated_at),
    }


def task_payload(row: BidTask, *, overdue: bool | None = None) -> dict[str, Any]:
    now = utc_now()
    is_overdue = (
        row.due_at is not None
        and row.status in ("open", "in_progress", "blocked")
        and row.due_at < now
        if overdue is None
        else overdue
    )
    return {
        "id": row.id,
        "project_id": row.project_id,
        "milestone_id": row.milestone_id,
        "title": row.title,
        "description": row.description or "",
        "assignee_id": row.assignee_id,
        "collaborators": list(row.collaborators or []),
        "due_at": iso_beijing(row.due_at),
        "status": row.status or "open",
        "priority": row.priority or "normal",
        "attachments": [dict(item) for item in (row.attachments or [])],
        "rectifications": [dict(item) for item in (row.rectifications or [])],
        "created_by": row.created_by or "",
        "created_at": iso_beijing(row.created_at),
        "updated_at": iso_beijing(row.updated_at),
        "completed_at": iso_beijing(row.completed_at),
        "overdue": bool(is_overdue),
    }


def seed_default_milestones(db: Session, project_id: str, *, actor: Any = None) -> list[BidMilestone]:
    """按 DEFAULT_MILESTONE_PHASES 初始化项目里程碑（幂等）。"""

    existing = list(
        db.scalars(
            select(BidMilestone)
            .where(BidMilestone.project_id == project_id)
            .order_by(BidMilestone.position, BidMilestone.created_at, BidMilestone.id)
        )
    )
    if existing:
        return existing
    rows: list[BidMilestone] = []
    for index, phase in enumerate(DEFAULT_MILESTONE_PHASES):
        row = BidMilestone(
            project_id=project_id,
            key=str(phase["key"]),
            name=str(phase["name"]),
            position=index,
            status="active" if index == 0 else "pending",
            requirements=[],
            conditions=[],
        )
        db.add(row)
        rows.append(row)
    db.flush()
    record_audit(
        db,
        project_id,
        "milestone.seed",
        {"phases": [phase["key"] for phase in DEFAULT_MILESTONE_PHASES]},
        actor=_audit_actor(actor),
    )
    return rows


def list_milestones(db: Session, project_id: str) -> list[BidMilestone]:
    return list(
        db.scalars(
            select(BidMilestone)
            .where(BidMilestone.project_id == project_id)
            .order_by(BidMilestone.position, BidMilestone.created_at, BidMilestone.id)
        )
    )


def _validate_status(value: Any, allowed: tuple[str, ...], label: str) -> str:
    cleaned = str(value or "").strip()
    if cleaned not in allowed:
        raise WorkflowError(f"{label}只能是 {'/'.join(allowed)}")
    return cleaned


def create_milestone(
    db: Session,
    project_id: str,
    *,
    key: str,
    name: str,
    position: int | None = None,
    owner_id: str | None = None,
    due_at: Any = None,
    requirements: list | None = None,
    note: str = "",
    actor: Any = None,
) -> BidMilestone:
    """新增自定义里程碑（seed 过的项目可继续追加）。"""

    key = str(key or "").strip()
    name = str(name or "").strip()
    if not key or len(key) > 60:
        raise WorkflowError("里程碑 key 需为 1–60 个字符")
    if not name or len(name) > _NAME_MAX:
        raise WorkflowError(f"里程碑名称需为 1–{_NAME_MAX} 个字符")
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", key):
        raise WorkflowError("里程碑 key 只能包含字母/数字/下划线/连字符")
    rows = list_milestones(db, project_id)
    if any(row.key == key for row in rows):
        raise WorkflowError(f"里程碑 key 已存在: {key}")
    if position is None:
        position = max((row.position for row in rows), default=-1) + 1
    row = BidMilestone(
        project_id=project_id,
        key=key,
        name=name,
        position=int(position),
        status="pending",
        requirements=list(requirements or []),
        conditions=[],
        owner_id=owner_id or None,
        due_at=_parse_dt(due_at),
        note=note or "",
    )
    db.add(row)
    db.flush()
    record_audit(
        db,
        project_id,
        "milestone.create",
        {"milestone_id": row.id, "key": key, "name": name, "position": row.position},
        actor=_audit_actor(actor),
    )
    db.flush()
    return row


def update_milestone(
    db: Session,
    project_id: str,
    milestone_id: str,
    *,
    updates: dict[str, Any] | None = None,
    updated_at: Any = None,
    actor: Any = None,
) -> BidMilestone:
    """编辑里程碑字段（name/owner/due/requirements/note/status）。

    ``status`` 允许人工设置 pending/active/blocked/skipped；``done`` 必须走
    :func:`advance_milestone`（前置条件校验）。``updated_at`` 乐观锁。
    """

    updates = dict(updates or {})
    row = _milestone_by_id(db, project_id, milestone_id)
    _check_updated_at(row, updated_at)
    changes: dict[str, Any] = {}
    if updates.get("name") is not None:
        cleaned = str(updates["name"]).strip()
        if not cleaned or len(cleaned) > _NAME_MAX:
            raise WorkflowError(f"里程碑名称需为 1–{_NAME_MAX} 个字符")
        row.name = cleaned
        changes["name"] = cleaned
    if "owner_id" in updates:
        row.owner_id = updates["owner_id"] or None
        changes["owner_id"] = row.owner_id
    if "due_at" in updates:
        row.due_at = _parse_dt(updates["due_at"])
        changes["due_at"] = iso_beijing(row.due_at)
    if "requirements" in updates:
        requirements = updates["requirements"]
        if requirements is not None and not isinstance(requirements, list):
            raise WorkflowError("requirements 必须是数组")
        row.requirements = list(requirements or [])
        changes["requirements"] = row.requirements
    if updates.get("note") is not None:
        row.note = updates["note"]
        changes["note"] = row.note
    if updates.get("status") is not None:
        validated = _validate_status(updates["status"], MILESTONE_STATUSES, "里程碑状态")
        if validated == "done":
            raise WorkflowError("完成里程碑必须通过推进接口校验前置条件")
        if row.status == "done":
            raise WorkflowError("里程碑已完成，请先回滚再修改状态")
        row.status = validated
        changes["status"] = row.status
    row.updated_at = utc_now()
    db.flush()
    record_audit(
        db,
        project_id,
        "milestone.update",
        {"milestone_id": row.id, "key": row.key, "changes": changes},
        actor=_audit_actor(actor),
    )
    db.flush()
    return row


def delete_milestone(
    db: Session, project_id: str, milestone_id: str, *, actor: Any = None
) -> None:
    row = _milestone_by_id(db, project_id, milestone_id)
    record_audit(
        db,
        project_id,
        "milestone.delete",
        {"milestone_id": row.id, "key": row.key, "name": row.name},
        actor=_audit_actor(actor),
    )
    db.delete(row)
    db.flush()


def advance_milestone(
    db: Session,
    project_id: str,
    milestone_id: str,
    *,
    note: str = "",
    updated_at: Any = None,
    actor: Any = None,
) -> BidMilestone:
    """推进里程碑：前置条件全部满足才置为 done，并把下一阶段置为 active。

    前置条件每次实时计算（绑定真实项目状态），快照写入 ``conditions``；
    任一不满足抛 :class:`MilestoneBlocked`（HTTP 409，携带逐项快照）。
    """

    row = _milestone_by_id(db, project_id, milestone_id)
    _check_updated_at(row, updated_at)
    if row.status == "done":
        raise WorkflowError("里程碑已处于完成状态")
    if row.status == "skipped":
        raise WorkflowError("里程碑已跳过，请先回滚再推进")
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(f"项目不存在: {project_id}")

    conditions = evaluate_conditions(db, project, row)
    failed = [item for item in conditions if not item["ok"]]
    row.conditions = conditions
    row.updated_at = utc_now()
    if failed:
        db.flush()
        names = "；".join(item["detail"] for item in failed)
        raise MilestoneBlocked(f"无法推进「{row.name}」：{names}", conditions)

    actor_name = _actor_name(actor)
    row.status = "done"
    row.completed_at = utc_now()
    row.completed_by = actor_name
    if note:
        row.note = note
    db.flush()

    # 把首个 pending 的后续阶段置为 active（作为当前阶段指针）。
    following = (
        db.scalars(
            select(BidMilestone)
            .where(
                BidMilestone.project_id == project_id,
                BidMilestone.position > row.position,
                BidMilestone.status == "pending",
            )
            .order_by(BidMilestone.position, BidMilestone.created_at, BidMilestone.id)
            .limit(1)
        )
    ).first()
    if following is not None:
        following.status = "active"

    record_audit(
        db,
        project_id,
        "milestone.advance",
        {
            "milestone_id": row.id,
            "key": row.key,
            "name": row.name,
            "note": note or "",
            "conditions": conditions,
        },
        actor=_audit_actor(actor),
    )
    db.flush()
    return row


def rollback_milestone(
    db: Session,
    project_id: str,
    milestone_id: str,
    *,
    reason: str = "",
    to_status: str = "active",
    updated_at: Any = None,
    actor: Any = None,
) -> BidMilestone:
    """回滚里程碑（必须留因）：done → active/pending/blocked/skipped。

    回滚是显式的人工担责动作：原因（去空白 ≥4 字）+ 操作人 + 时间写入
    审计，并把后续已完成阶段一并退回 active（保持单一 active 指针）。
    """

    reason = (reason or "").strip()
    if len(reason) < 4:
        raise WorkflowError("回滚必须填写不少于 4 个字的原因")
    row = _milestone_by_id(db, project_id, milestone_id)
    _check_updated_at(row, updated_at)
    target = _validate_status(to_status, ("active", "pending", "blocked", "skipped"), "回滚目标状态")
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(f"项目不存在: {project_id}")

    previous_status = row.status
    row.status = target
    row.completed_at = None
    row.completed_by = ""
    row.updated_at = utc_now()
    row.note = reason
    db.flush()

    # 后续已完成的阶段也退回，保持流程指针单调：回滚的阶段成为当前 active。
    if target in {"active", "pending"}:
        for later in db.scalars(
            select(BidMilestone).where(
                BidMilestone.project_id == project_id,
                BidMilestone.position > row.position,
                BidMilestone.status == "done",
            )
        ):
            later.status = "pending"
            later.completed_at = None
            later.completed_by = ""

    record_audit(
        db,
        project_id,
        "milestone.rollback",
        {
            "milestone_id": row.id,
            "key": row.key,
            "name": row.name,
            "from_status": previous_status,
            "to_status": target,
            "reason": reason,
        },
        actor=_audit_actor(actor),
    )
    db.flush()
    return row


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #
def _validate_members(
    db: Session, project_id: str, assignee_id: Any, collaborators: Any
) -> tuple[str | None, list[str]]:
    from ..models import ProjectMember, User

    def _exists(user_id: Any) -> bool:
        if not user_id:
            return False
        user = db.get(User, str(user_id))
        return user is not None

    def _member(user_id: str) -> bool:
        project = db.get(Project, project_id)
        if project is not None and project.owner_id and project.owner_id == user_id:
            return True
        member = db.scalar(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
            )
        )
        return member is not None

    cleaned_assignee: str | None = None
    if assignee_id:
        cleaned_assignee = str(assignee_id).strip() or None
        if cleaned_assignee and not _exists(cleaned_assignee):
            raise WorkflowError("负责人用户不存在")
        if cleaned_assignee and not _member(cleaned_assignee):
            raise WorkflowError("负责人必须是项目成员")

    cleaned_collaborators: list[str] = []
    if collaborators:
        if not isinstance(collaborators, list):
            raise WorkflowError("协作人必须是用户 ID 数组")
        for item in collaborators:
            user_id = str(item or "").strip()
            if not user_id:
                continue
            if user_id in cleaned_collaborators:
                continue
            if not _exists(user_id):
                raise WorkflowError("协作人用户不存在")
            if not _member(user_id):
                raise WorkflowError("协作人必须是项目成员")
            cleaned_collaborators.append(user_id)
    return cleaned_assignee, cleaned_collaborators


def _validate_attachments_meta(attachments: Any) -> list[dict[str, Any]]:
    if attachments is None:
        return []
    if not isinstance(attachments, list):
        raise WorkflowError("附件必须是数组")
    cleaned: list[dict[str, Any]] = []
    for item in attachments:
        if not isinstance(item, dict):
            raise WorkflowError("附件元数据必须是对象")
        filename = str(item.get("filename") or "").strip()
        stored_name = str(item.get("stored_name") or "").strip()
        if not filename or not stored_name:
            raise WorkflowError("附件元数据缺少 filename/stored_name")
        cleaned.append(dict(item))
    return cleaned


def list_tasks(
    db: Session,
    project_id: str,
    *,
    milestone_id: str | None = None,
    status: str | None = None,
    assignee_id: str | None = None,
    overdue_only: bool = False,
) -> list[BidTask]:
    stmt = select(BidTask).where(BidTask.project_id == project_id)
    if milestone_id:
        stmt = stmt.where(BidTask.milestone_id == milestone_id)
    if status:
        stmt = stmt.where(BidTask.status == status)
    if assignee_id:
        stmt = stmt.where(BidTask.assignee_id == assignee_id)
    rows = list(db.scalars(stmt.order_by(BidTask.created_at, BidTask.id)))
    if overdue_only:
        now = utc_now()
        rows = [
            row
            for row in rows
            if row.due_at is not None
            and row.status in ("open", "in_progress", "blocked")
            and row.due_at < now
        ]
    return rows


def create_task(
    db: Session,
    project_id: str,
    *,
    title: str,
    description: str = "",
    milestone_id: str | None = None,
    assignee_id: Any = None,
    collaborators: Any = None,
    due_at: Any = None,
    priority: str = "normal",
    attachments: Any = None,
    created_by: str = "",
) -> BidTask:
    title = str(title or "").strip()
    if not title or len(title) > _TITLE_MAX:
        raise WorkflowError(f"任务标题需为 1–{_TITLE_MAX} 个字符")
    if milestone_id:
        _milestone_by_id(db, project_id, milestone_id)
    assignee, collabs = _validate_members(db, project_id, assignee_id, collaborators)
    validated_priority = _validate_status(priority, TASK_PRIORITIES, "优先级")
    row = BidTask(
        project_id=project_id,
        milestone_id=milestone_id or None,
        title=title,
        description=description or "",
        assignee_id=assignee,
        collaborators=collabs,
        due_at=_parse_dt(due_at),
        status="open",
        priority=validated_priority,
        attachments=_validate_attachments_meta(attachments),
        rectifications=[],
        created_by=created_by or "system",
    )
    db.add(row)
    db.flush()
    record_audit(
        db,
        project_id,
        "task.create",
        {
            "task_id": row.id,
            "title": row.title,
            "milestone_id": row.milestone_id,
            "assignee_id": row.assignee_id,
            "priority": row.priority,
          },
        actor={"username": created_by or "system"},
    )
    db.flush()
    return row


def update_task(
    db: Session,
    project_id: str,
    task_id: str,
    *,
    updates: dict[str, Any] | None = None,
    updated_at: Any = None,
    actor: Any = None,
) -> BidTask:
    """编辑任务；``status`` 流转记录整改痕迹（blocked / done / cancelled）。"""

    updates = dict(updates or {})
    row = _task_by_id(db, project_id, task_id)
    _check_updated_at(row, updated_at)
    changes: dict[str, Any] = {}

    if updates.get("title") is not None:
        cleaned = str(updates["title"]).strip()
        if not cleaned or len(cleaned) > _TITLE_MAX:
            raise WorkflowError(f"任务标题需为 1–{_TITLE_MAX} 个字符")
        row.title = cleaned
        changes["title"] = cleaned
    if updates.get("description") is not None:
        row.description = updates["description"]
        changes["description"] = row.description
    if "milestone_id" in updates:
        milestone_id = updates["milestone_id"]
        if milestone_id:
            _milestone_by_id(db, project_id, str(milestone_id))
        row.milestone_id = milestone_id or None
        changes["milestone_id"] = row.milestone_id
    if "assignee_id" in updates or "collaborators" in updates:
        base_assignee = updates.get("assignee_id", row.assignee_id)
        base_collabs = (
            updates["collaborators"]
            if "collaborators" in updates
            else list(row.collaborators or [])
        )
        assignee, collabs = _validate_members(db, project_id, base_assignee, base_collabs)
        row.assignee_id = assignee
        row.collaborators = collabs
        changes["assignee_id"] = row.assignee_id
        changes["collaborators"] = row.collaborators
    if "due_at" in updates:
        row.due_at = _parse_dt(updates["due_at"])
        changes["due_at"] = iso_beijing(row.due_at)
    if updates.get("priority") is not None:
        row.priority = _validate_status(updates["priority"], TASK_PRIORITIES, "优先级")
        changes["priority"] = row.priority

    if updates.get("status") is not None and updates["status"] != row.status:
        validated = _validate_status(updates["status"], TASK_STATUSES, "任务状态")
        from_status = row.status
        row.status = validated
        row.completed_at = utc_now() if validated == "done" else None
        if validated == "blocked":
            row.rectifications = [
                *(row.rectifications or []),
                {
                    "note": "任务被标记为受阻",
                    "by": _actor_name(actor),
                    "at": iso_beijing(utc_now()),
                    "from_status": from_status,
                    "to_status": validated,
                },
            ]
        changes["status"] = {"from": from_status, "to": validated}

    row.updated_at = utc_now()
    db.flush()
    record_audit(
        db,
        project_id,
        "task.update",
        {"task_id": row.id, "title": row.title, "changes": changes},
        actor=_audit_actor(actor),
    )
    db.flush()
    return row


def delete_task(
    db: Session, project_id: str, task_id: str, *, actor: Any = None
) -> None:
    row = _task_by_id(db, project_id, task_id)
    record_audit(
        db,
        project_id,
        "task.delete",
        {"task_id": row.id, "title": row.title},
        actor=_audit_actor(actor),
    )
    # 附件物理文件清理放在事务外由调用方执行（见 routes：commit 后 unlink）。
    db.delete(row)
    db.flush()


def add_rectification(
    db: Session,
    project_id: str,
    task_id: str,
    *,
    note: str,
    actor: Any = None,
    updated_at: Any = None,
) -> BidTask:
    """追加整改记录（append-only）。"""

    note = (note or "").strip()
    if not note:
        raise WorkflowError("整改记录必须填写内容")
    row = _task_by_id(db, project_id, task_id)
    _check_updated_at(row, updated_at)
    row.rectifications = [
        *(row.rectifications or []),
        {
            "note": note,
            "by": _actor_name(actor),
            "at": iso_beijing(utc_now()),
            "from_status": row.status,
            "to_status": row.status,
        },
    ]
    row.updated_at = utc_now()
    db.flush()
    record_audit(
        db,
        project_id,
        "task.rectify",
        {"task_id": row.id, "title": row.title, "note": note},
        actor=_audit_actor(actor),
    )
    db.flush()
    return row


# --------------------------------------------------------------------------- #
# 附件（上传/下载/删除）
# --------------------------------------------------------------------------- #
def _guard_content(data: bytes, suffix: str) -> None:
    if suffix.lower() not in TASK_ATTACHMENT_SUFFIXES:
        raise WorkflowError(
            "附件类型只支持 " + "/".join(sorted(TASK_ATTACHMENT_SUFFIXES))
        )
    head = data[:16].lstrip()
    for prefix in _UNSAFE_CONTENT_PREFIXES:
        if head.lower().startswith(prefix):
            raise WorkflowError("附件内容类型不允许")


def upload_attachment(
    db: Session,
    project_id: str,
    task_id: str,
    *,
    filename: str,
    data: bytes,
    actor: Any = None,
) -> dict[str, Any]:
    """保存附件并追加元数据；文件写入 ``attachments/{task_id}_{stored_name}``。"""

    row = _task_by_id(db, project_id, task_id)
    safe = Path((filename or "").replace("\\", "/")).name.strip()
    if not safe or safe in {".", ".."}:
        raise WorkflowError("附件文件名不合法")
    suffix = Path(safe).suffix.lower()
    if len(data) == 0:
        raise WorkflowError("附件内容为空")
    if len(data) > TASK_ATTACHMENT_MAX_BYTES:
        raise WorkflowError(
            f"附件不能超过 {TASK_ATTACHMENT_MAX_BYTES // (1024 * 1024)}MB"
        )
    _guard_content(data, suffix)

    stored_name = f"{_sha256_bytes(data)[:16]}{suffix}"
    target = task_attachment_path(project_id, task_id, stored_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)

    meta = {
        "filename": safe,
        "stored_name": stored_name,
        "sha256": _sha256_bytes(data),
        "size": len(data),
        "mime": suffix,
        "uploaded_by": _actor_name(actor),
        "uploaded_at": iso_beijing(utc_now()),
    }
    row.attachments = [*(row.attachments or []), meta]
    row.updated_at = utc_now()
    db.flush()
    record_audit(
        db,
        project_id,
        "task.attachment.upload",
        {
            "task_id": row.id,
            "filename": safe,
            "stored_name": stored_name,
            "sha256": meta["sha256"],
            "size": meta["size"],
        },
        actor=_audit_actor(actor),
    )
    db.flush()
    return meta


def delete_attachment(
    db: Session, project_id: str, task_id: str, stored_name: str, *, actor: Any = None
) -> dict[str, Any]:
    """删除附件元数据；返回被删元数据（调用方 commit 后删除物理文件）。"""

    row = _task_by_id(db, project_id, task_id)
    stored_name = _safe_stored_name(stored_name)
    remaining: list[dict[str, Any]] = []
    removed: dict[str, Any] | None = None
    for item in row.attachments or []:
        if removed is None and str(item.get("stored_name") or "") == stored_name:
            removed = dict(item)
            continue
        remaining.append(dict(item))
    if removed is None:
        raise LookupError("附件不存在")
    row.attachments = remaining
    row.updated_at = utc_now()
    db.flush()
    record_audit(
        db,
        project_id,
        "task.attachment.delete",
        {"task_id": row.id, "stored_name": stored_name, "filename": removed.get("filename", "")},
        actor=_audit_actor(actor),
    )
    db.flush()
    return removed


def _safe_stored_name(stored_name: str) -> str:
    """附件存储名校验：只接受单段文件名，任何 ``..`` 路径片段直接拒绝。"""

    raw = (stored_name or "").replace("\\", "/").strip()
    if not raw or raw in {".", ".."}:
        raise LookupError("附件不存在")
    if "/" in raw or ".." in raw.split("/"):
        raise LookupError("附件不存在")
    if raw.startswith(".") and raw in {".", ".."}:
        raise LookupError("附件不存在")
    return raw


def resolve_attachment_path(
    project_id: str, task_id: str, stored_name: str
) -> Path:
    """把 ``stored_name`` 解析为项目附件目录内的真实路径（防穿越）。"""

    name = _safe_stored_name(stored_name)
    path = task_attachment_path(project_id, task_id, name)
    base = _task_dir(project_id).resolve()
    resolved = path.resolve()
    if base not in resolved.parents:
        raise LookupError("附件不存在")
    return resolved
