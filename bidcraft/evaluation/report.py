"""质量报告编排：聚合各维度结果 → 评分 → 落库不可变快照 + finding 明细。

报告快照不可变：每次运行 report_version = 当前最大 + 1；已生成的报告/发现
不因后续核对而改写（finding 的 status 是可人工处置的动作字段，单独更新）。
"""

from __future__ import annotations

import re
from datetime import UTC
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import clock
from ..audit import record_audit
from ..models import (
    QualityFinding,
    QualityReport,
)
from .commercial import collect_commercial_completeness
from .coverage import (
    calculate_chapter_coverage,
    calculate_evidence_coverage,
    calculate_plan_coverage,
    calculate_requirement_coverage,
    calculate_scoring_coverage,
    collect_coverage_findings,
)
from .quality_calibration import collect_quality_calibration
from .quality_metrics import collect_quality_metrics
from .retrieval_metrics import collect_retrieval_metrics
from .risk import (
    build_risk_recommendations,
    calculate_risk_summary,
    classify_quality_risks,
    collect_project_risks,
)
from .scorer import evaluate_project_quality
from .tender_quality import collect_tender_quality

#: 报告摘要里的后台 Job 标识，用于重跑时复用同一份报告（避免重复版本）。
EVALUATION_JOB_ID_KEY = "evaluation_job_id"


def _next_version(db: Session, project_id: str) -> int:
    current = db.scalar(
        select(QualityReport.report_version)
        .where(QualityReport.project_id == project_id)
        .order_by(QualityReport.report_version.desc())
    )
    return (current or 0) + 1


def _lineage_condition(source: Any):
    """同一报告谱系的过滤条件：delivery=文件级质检；其余按「项目过程质量」。"""

    if str(source or "").strip().lower() == "delivery":
        return QualityReport.source == "delivery"
    return or_(QualityReport.source.is_(None), QualityReport.source == "project")


def _prior_process_report_id(db: Session, project_id: str) -> str | None:
    """同一项目「过程质量」谱系的上一份报告 id（首份/历史库为 None）。"""

    return db.scalar(
        select(QualityReport.id)
        .where(
            QualityReport.project_id == project_id,
            _lineage_condition(None),
        )
        .order_by(QualityReport.report_version.desc())
    )


#: 已处置状态（含界面中文写法）；重新评估时这些处置结论必须被沿用。
_DISPOSED_FINDING_STATUSES = frozenset(
    {"handled", "ignored", "resolved", "closed", "已处理", "已忽略", "已解决", "已关闭"}
)
#: 随 finding 一起结转的人工处置字段（存在 evidence JSON 里）。
_DISPOSITION_FIELDS = ("resolution_note", "resolved_by", "resolved_at")


def _finding_keys(
    node_id: Any, category: Any, title: Any, evidence: dict[str, Any] | None
) -> set[tuple[str, str, str]]:
    """finding 的稳定键：node_id + category + title（有指纹则同时按指纹匹配）。"""

    def normalized(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or "")).strip().lower()

    base = (str(node_id or ""), str(category or ""))
    keys = {(*base, normalized(title))}
    source = (evidence or {}).get("fingerprint") or (evidence or {}).get("stable_key")
    if source:
        keys.add((*base, normalized(source)))
    return keys


def _prior_dispositions(
    db: Session, project_id: str
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """快照本项目历史报告里已处置 finding 的结论（新报告版本优先）。"""

    rows = db.execute(
        select(QualityFinding, QualityReport)
        .join(QualityReport, QualityReport.id == QualityFinding.report_id)
        .where(QualityReport.project_id == project_id)
        .order_by(QualityReport.report_version.desc(), QualityFinding.id.desc())
    ).all()
    prior: dict[tuple[str, str, str], dict[str, Any]] = {}
    for finding, _report in rows:
        if str(finding.status or "").strip().lower() not in _DISPOSED_FINDING_STATUSES:
            continue
        evidence = finding.evidence if isinstance(finding.evidence, dict) else {}
        carried: dict[str, Any] = {
            "status": finding.status,
            "disposition_from_finding_id": finding.id,
        }
        for field in _DISPOSITION_FIELDS:
            value = evidence.get(field)
            if value not in (None, ""):
                carried[field] = value
        # 历史处置若没有 resolved_at 盖章，沿用其所在报告的真实 created_at，
        # 而不是在结转时新造一个「刚刚处置」的时间。
        if "resolved_at" not in carried and _report.created_at is not None:
            carried["resolved_at"] = clock.iso_beijing(_report.created_at)
        for key in _finding_keys(finding.node_id, finding.category, finding.title, evidence):
            prior.setdefault(key, carried)
    return prior


def find_report_for_job(
    db: Session, project_id: str, job_id: str
) -> QualityReport | None:
    """Find the report already produced by an evaluation Job (retry-safe)."""

    if not job_id:
        return None
    rows = db.scalars(
        select(QualityReport)
        .where(QualityReport.project_id == project_id)
        .order_by(QualityReport.report_version.desc())
    )
    for row in rows:
        if (row.summary or {}).get(EVALUATION_JOB_ID_KEY) == job_id:
            return row
    return None


def build_quality_report(
    db: Session,
    project_id: str,
    *,
    created_by: str = "",
    note: str = "",
    weights: dict[str, float] | None = None,
    commercial_info: dict[str, Any] | None = None,
    job_id: str = "",
) -> QualityReport:
    """生成并落库一份质量报告（含 finding 明细）。与调用方同事务。

    传入 ``job_id`` 时先查同 Job 已提交的报告；命中则直接返回，使后台任务在
    「报告已落库但 Job 未标记完成」的崩溃重试中不会生成第二个版本。
    """

    if job_id:
        existing = find_report_for_job(db, project_id, job_id)
        if existing is not None:
            return existing
    if commercial_info is None:
        commercial_info = collect_commercial_completeness(db, project_id)
    coverage = {
        "requirement": calculate_requirement_coverage(db, project_id),
        "scoring": calculate_scoring_coverage(db, project_id),
        "evidence": calculate_evidence_coverage(db, project_id),
        "chapter": calculate_chapter_coverage(db, project_id),
        "plan": calculate_plan_coverage(db, project_id),
    }
    risks = collect_project_risks(db, project_id)
    risk_summary = calculate_risk_summary(risks)
    if commercial_info is not None:
        # 商务标必填项未完成计入 major，既反映在结论也进入 finding 清单。
        risk_summary = dict(risk_summary)
        by_level = dict(risk_summary.get("by_level") or {})
        if not commercial_info.get("ok"):
            by_level["major"] = int(by_level.get("major") or 0) + 1
        risk_summary["by_level"] = by_level
        risk_summary["commercial_incomplete"] = not commercial_info.get("ok")
    quality = evaluate_project_quality(
        coverage,
        {**risks, "risk_summary": risk_summary},
        weights=weights,
        commercial_info=commercial_info,
    )

    findings = classify_quality_risks(risks)
    # 规划/知识引用/事实确认类 finding 全部来自真实 ChapterPlan / Fact 行。
    findings.extend(collect_coverage_findings(db, project_id))
    # 覆盖类维度也生成 finding（非硬性，level=info/major）
    if coverage["requirement"]["star_unconfirmed"]:
        pass  # 已在 classify_quality_risks 生成（★ 硬风险）
    if coverage["evidence"]["stale"]:
        findings.append(
            {
                "category": "来源追溯",
                "level": "major",
                "node_id": None,
                "requirement_id": None,
                "scoring_item_id": None,
                "title": "正文引用与事实台账不一致",
                "description": f"{coverage['evidence']['stale']} 处引用已过期（台账取值已变更）",
                "recommendation": "在正文中核对并更新相关事实引用",
                "evidence": {"stale": coverage["evidence"]["stale"]},
            }
        )
    if commercial_info is not None and not commercial_info.get("ok"):
        missing = commercial_info.get("missing") or []
        labels = "、".join(str(item.get("label") or item.get("field") or "") for item in missing[:6])
        findings.append(
            {
                "category": "商务完整性",
                "level": "major",
                "node_id": None,
                "requirement_id": None,
                "scoring_item_id": None,
                "title": "商务标必填项未完成",
                "description": (
                    f"已检查 {commercial_info.get('checked', 0)} 项，"
                    f"缺失 {len(missing)} 项：{labels or '详见商务标校验详情'}"
                ),
                "recommendation": "补齐商务标必填字段、确认已审批报价版本与分项报价明细后重新评估",
                "evidence": commercial_info,
            }
        )

    # 重新评估会生成全新的 finding 行；人工处置状态/意见按稳定键结转，
    # 不因「报告快照不可变」而丢失（原处置审计仍指向旧 finding id）。
    prior_dispositions = _prior_dispositions(db, project_id)
    summary: dict[str, Any] = {
        "coverage": coverage,
        "recommendations": build_risk_recommendations(risk_summary),
        "note": note,
    }
    if job_id:
        summary[EVALUATION_JOB_ID_KEY] = job_id
    if commercial_info is not None:
        summary["commercial"] = commercial_info

    report = QualityReport(
        project_id=project_id,
        report_version=_next_version(db, project_id),
        overall_score=quality["overall_score"],
        grade=quality["grade"],
        verdict=quality["verdict"],
        dimensions=quality["dimensions"],
        summary=summary,
        risk_summary=risk_summary,
        created_by=created_by or "system",
        created_at=clock.utc_now(),
        # 版本链：只链接同一「项目过程质量」谱系的上一份报告（文件级交付质检
        # 报告 source='delivery' 不参与），历史行/首份报告为 NULL。
        previous_report_id=_prior_process_report_id(db, project_id),
    )
    db.add(report)
    db.flush()

    for item in findings:
        evidence = dict(item.get("evidence") or {})
        status = "open"
        keys = _finding_keys(
            item.get("node_id"), item.get("category"), item.get("title"), evidence
        )
        carried = next(
            (prior_dispositions[key] for key in sorted(keys) if key in prior_dispositions),
            None,
        )
        if carried is not None:
            status = carried["status"]
            for field in (*_DISPOSITION_FIELDS, "disposition_from_finding_id"):
                if field in carried:
                    evidence[field] = carried[field]
        db.add(
            QualityFinding(
                report_id=report.id,
                category=item.get("category", ""),
                level=item.get("level", "major"),
                node_id=item.get("node_id"),
                scoring_item_id=item.get("scoring_item_id"),
                requirement_id=item.get("requirement_id"),
                title=item.get("title", ""),
                description=item.get("description", ""),
                evidence=evidence,
                recommendation=item.get("recommendation", ""),
                status=status,
            )
        )
    db.flush()

    # 指标在本报告的 finding 落库后采集（自身的 finding 也计入密度）；
    # 重新赋值整个 summary 以触发 JSON 字段变更追踪，保留全部既有键。
    report.summary = {
        **summary,
        "metrics": collect_quality_metrics(db, project_id),
        "tender_quality": collect_tender_quality(),
        # RC-06/RC-07：无真实 qrels / 专家评分时两项均为「未测量」全 None。
        "retrieval_benchmark": collect_retrieval_metrics(),
        "calibration": collect_quality_calibration(),
    }
    db.flush()

    record_audit(
        db,
        project_id,
        "quality.run",
        {
            "report_id": report.id,
            "report_version": report.report_version,
            "verdict": report.verdict,
            "overall_score": report.overall_score,
        },
        actor={"username": created_by or "system"},
    )
    return report


def load_report(db: Session, report_id: str) -> QualityReport | None:
    return db.get(QualityReport, report_id)


def list_reports(db: Session, project_id: str, limit: int = 20) -> list[QualityReport]:
    return list(
        db.scalars(
            select(QualityReport)
            .where(QualityReport.project_id == project_id)
            .order_by(QualityReport.report_version.desc())
            .limit(limit)
        )
    )


def report_payload(report: QualityReport, findings: list[QualityFinding] | None = None) -> dict[str, Any]:
    return {
        "id": report.id,
        "project_id": report.project_id,
        "report_version": report.report_version,
        "overall_score": report.overall_score,
        "grade": report.grade,
        "verdict": report.verdict,
        "dimensions": report.dimensions or {},
        "summary": report.summary or {},
        "risk_summary": report.risk_summary or {},
        "created_by": report.created_by,
        "created_at": clock.iso_beijing(report.created_at),
        # v0.35.0 P0-02/P0-03：谱系与文件指纹（历史行为 NULL，读取端按空值兼容）。
        "previous_report_id": getattr(report, "previous_report_id", None),
        "source": getattr(report, "source", None),
        "artifact_id": getattr(report, "artifact_id", None),
        "artifact_sha256": getattr(report, "artifact_sha256", None),
        "findings": [finding_payload(row) for row in (findings or [])],
    }


def _finding_overdue(row: QualityFinding) -> bool:
    """未处置且已过整改期限的 finding 视为逾期（历史行 due_at=NULL → False）。"""

    if row.status != "open" or row.due_at is None:
        return False
    due = row.due_at
    if due.tzinfo is not None:
        due = due.astimezone(UTC).replace(tzinfo=None)
    return due < clock.utc_now()


def finding_payload(row: QualityFinding) -> dict[str, Any]:
    return {
        "id": row.id,
        "report_id": row.report_id,
        "category": row.category,
        "level": row.level,
        "node_id": row.node_id,
        "scoring_item_id": row.scoring_item_id,
        "requirement_id": row.requirement_id,
        "title": row.title,
        "description": row.description,
        "evidence": row.evidence or {},
        "recommendation": row.recommendation,
        "status": row.status,
        # v0.35.0 P0-03：整改闭环字段（历史行 NULL/空列表）。
        "assignee_id": row.assignee_id,
        "due_at": clock.iso_beijing(row.due_at),
        "evidence_files": (
            list(row.evidence_files) if isinstance(row.evidence_files, list) else []
        ),
        "reopened_at": clock.iso_beijing(row.reopened_at),
        "reopened_by": row.reopened_by or "",
        "history": list(row.history) if isinstance(row.history, list) else [],
        "overdue": _finding_overdue(row),
    }


#: finding 人工处置的合法状态（API schema 仅开放前三种；服务层兼容历史 resolved）。
FINDING_STATUSES = ("open", "handled", "ignored", "resolved")


def finding_for_project(
    db: Session, finding_id: str, project_id: str | None = None
) -> tuple[QualityFinding, QualityReport] | None:
    """Resolve a finding together with its report.

    ``project_id`` is authoritative when supplied: a finding that belongs to a
    different project is indistinguishable from a missing one (no cross-project
    data leak).  The joined report also supplies the real project id for audit.
    """

    result = db.execute(
        select(QualityFinding, QualityReport)
        .join(QualityReport, QualityReport.id == QualityFinding.report_id)
        .where(QualityFinding.id == finding_id)
    ).one_or_none()
    if result is None:
        return None
    row, report = result
    if project_id is not None and report.project_id != project_id:
        return None
    return row, report


def update_finding(
    db: Session,
    finding_id: str,
    status: str,
    note: str,
    actor: str = "system",
    *,
    project_id: str | None = None,
) -> QualityFinding | None:
    """Update one finding's disposition, scoped to its owning project.

    Returns ``None`` for an unknown finding or a cross-project mismatch.  The
    audit row always carries the real ``QualityReport.project_id`` (never a
    caller-supplied or null value).
    """

    if status is not None and status not in FINDING_STATUSES:
        raise ValueError(f"非法的质量问题状态: {status}")
    found = finding_for_project(db, finding_id, project_id)
    if found is None:
        return None
    row, report = found
    previous = row.status or "open"
    row.status = status or "handled"
    evidence = dict(row.evidence or {})
    now = clock.utc_now()
    history = list(row.history) if isinstance(row.history, list) else []
    if row.status == "open":
        # 重开：处置结论必须整体清空，避免旧意见/盖章「复活」。
        for field in ("resolution_note", "resolved_by", "resolved_at", "disposition_from_finding_id"):
            evidence.pop(field, None)
        # v0.35.0 P0-03：重开留痕（历史 append-only，不覆盖既有结论）。
        if previous != "open":
            row.reopened_at = now
            row.reopened_by = actor
        history.append(
            {
                "at": clock.iso_beijing(now),
                "by": actor,
                "action": "reopen",
                "from": previous,
                "to": "open",
                "note": note or "",
            }
        )
    else:
        # 处置：盖章时间只取服务端当前时间，不接受调用方传入。
        if note:
            evidence["resolution_note"] = note
        evidence["resolved_by"] = actor
        evidence["resolved_at"] = clock.iso_beijing(now)
        history.append(
            {
                "at": clock.iso_beijing(now),
                "by": actor,
                "action": "status",
                "from": previous,
                "to": row.status,
                "note": note or "",
            }
        )
    row.evidence = evidence
    row.history = history
    db.flush()
    record_audit(
        db,
        report.project_id,
        "quality.finding_update",
        {
            "finding_id": finding_id,
            "report_id": report.id,
            "status": row.status,
            "previous_status": previous,
            "note": note,
            "resolved_at": evidence.get("resolved_at"),
            "reopened": row.status == "open",
        },
        actor={"username": actor},
    )
    return row
