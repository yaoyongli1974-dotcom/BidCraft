"""企业经营数据分析（v0.35.0 P1-05）：投标结果口径与运营指标。

数据事实
--------
* 项目本身**没有**中标/未中标字段；结果只来自 :class:`bidcraft.models.BidOutcome`
  （每项目至多一条，可人工登记/修改）。未登记结果的项目在指标里计入
  ``outcomes.unrecorded``，**绝不**被推断为中标或未中标，也不拉低中标率。
* 中标率 = ``won / (won + lost)``；流标（failed）与废标（cancelled）不进入
  分母。分母为 0 时返回 ``None`` 并置 ``measured`` 为 False，不返回 0%。
* 任何缺数据的效率指标都返回 ``None`` + 样本数 0，由调用方按「未测量」展示。

企业范围（严格隔离，SQL 层过滤）
--------------------------------
项目归属企业按以下**确定性规则**判定（见 :func:`enterprise_scope_condition`）：

1. ``project.meta["enterprise_id"]`` 非空 → 项目只归属该企业（显式关联优先，
   即使项目 owner 同时属于多家企业也不会串到别家）；
2. ``meta["enterprise_id"]`` 为空/缺失 → 按项目 ``owner_id`` 的企业成员关系
   归属（企业 owner 或 ``enterprise_members`` 成员）；
3. 无显式关联又不属于任何成员的项目不归属该企业。

所有指标查询都带这条 SQL 条件；非企业成员在路由层得到 404（不泄露企业是否存在）。
模板项目（``is_template``）不是真实投标，不纳入任何统计。

效率指标口径（全部取自真实行，不估算）
--------------------------------------
* ``avg_compilation_seconds``：项目 ``created_at`` → 最早的真实交付信号
  （``deliveries.created_at`` / ``delivery_artifacts.created_at`` / 第一份
  ``quality_reports.created_at`` 三者取最早）。
* ``avg_generation_seconds``：优先取 ``job_events`` 的 ``ai_usage`` 事件里
  记录的真实生成耗时（``duration_seconds``）；没有用量事件时回退到已完成
  ``generate`` 任务的墙钟时长（``jobs.updated_at - created_at``，含排队等待，
  ``generation_source`` 明确标注来源）。
* ``avg_rectification_hours``：质量 finding 的处置时间戳（
  ``evidence["resolved_at"]``，处置时由服务端盖章）减去该 finding 所在报告的
  ``created_at``；只统计已处置（handled/ignored/resolved）且时间可解析的行。
* ``manual_edits``：``section_revisions`` 中 ``change_type='edit'`` 的人工修订
  条数与去重编辑人；``edit_ratio`` 为人工修订 / 总修订（无修订时为 None）。
* ``asset_reuse``：本项目范围内章节规划 ``knowledge_refs`` 中，命中的知识库
  属于**本企业**（``knowledge_bases.options.enterprise_id``）的引用占比；
  没有引用时为 None（``measured=False``），不伪造 0%。
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from ..models import (
    BID_OUTCOME_RESULTS,
    BidOutcome,
    ChapterPlan,
    Delivery,
    DeliveryArtifact,
    Enterprise,
    EnterpriseMember,
    Fact,
    Job,
    JobEvent,
    KbChunk,
    KbDocument,
    KnowledgeBase,
    OutlineNode,
    Project,
    QualityFinding,
    QualityReport,
    Section,
    SectionRevision,
)

#: 结果口径的中文标签（只用于展示，不参与计算）。
RESULT_LABELS = {
    "won": "中标",
    "lost": "未中标",
    "failed": "流标",
    "cancelled": "废标",
}

#: 失标原因分布统计的结果集合（非中标即视为失标原因样本）。
_LOSS_RESULTS = ("lost", "failed", "cancelled")

#: 已处置的质量 finding 状态（处置时间戳由 report.update_finding 盖章）。
_RESOLVED_FINDING_STATUSES = ("handled", "ignored", "resolved")

#: 明确写明企业范围规则，随响应返回给前端，避免口径漂移。
SCOPE_RULE = (
    "显式 project.meta.enterprise_id 优先；未显式关联时按项目 owner 的企业成员关系归属；"
    "模板项目不计入"
)

_UNSET = object()


# ------------------------------------------------------------------ 企业范围


def enterprise_scope_condition(enterprise: Enterprise):
    """返回「项目属于该企业」的 SQL 条件（跨库通用的 JSON 文本比较）。

    显式关联优先：``meta.enterprise_id`` 非空时只认该企业；为空/缺失时才按
    项目 owner 的企业成员关系归属。这样同一项目不会因为 owner 属于多家企业
    而被重复计入别家。
    """

    meta_enterprise = Project.meta["enterprise_id"].as_string()
    member_user_ids = select(EnterpriseMember.user_id).where(
        EnterpriseMember.enterprise_id == enterprise.id
    )
    owner_belongs = Project.owner_id.is_not(None) & (
        (Project.owner_id == enterprise.owner_id)
        | Project.owner_id.in_(member_user_ids)
    )
    return and_(
        Project.is_template.is_(False),
        (
            (meta_enterprise == enterprise.id)
            | (
                owner_belongs
                & (meta_enterprise.is_(None) | (meta_enterprise == ""))
            )
        ),
    )


def scoped_projects(db: Session, enterprise: Enterprise) -> list[Project]:
    """企业范围内的项目（排除模板），按创建时间升序，便于时间序列复用。"""

    return list(
        db.scalars(
            select(Project)
            .where(enterprise_scope_condition(enterprise))
            .order_by(Project.created_at, Project.id)
        )
    )


# ------------------------------------------------------------------ 结果记录


def outcome_payload(row: BidOutcome) -> dict[str, Any]:
    from .. import clock

    return {
        "id": row.id,
        "project_id": row.project_id,
        "enterprise_id": row.enterprise_id,
        "result": row.result,
        "result_label": RESULT_LABELS.get(row.result, row.result),
        "reason_code": row.reason_code or "",
        "reason_text": row.reason_text or "",
        "contract_amount": row.contract_amount,
        "recorded_by": row.recorded_by or "",
        "recorded_at": clock.iso_beijing(row.recorded_at),
        "note": row.note or "",
    }


def derive_enterprise_id(db: Session, project: Project) -> str | None:
    """为结果记录派生企业口径（不接受客户端随便指定，防跨企业串数）。

    规则与指标范围一致：项目显式 ``meta.enterprise_id`` 优先；否则若项目
    owner 只属于一家企业，记该企业；owner 属于多家或不属于任何企业时不记录。
    """

    meta = project.meta if isinstance(project.meta, dict) else {}
    explicit = str(meta.get("enterprise_id") or "").strip()
    if explicit:
        return explicit
    if not project.owner_id:
        return None
    rows = list(
        db.scalars(
            select(Enterprise).where(
                (Enterprise.owner_id == project.owner_id)
                | Enterprise.id.in_(
                    select(EnterpriseMember.enterprise_id).where(
                        EnterpriseMember.user_id == project.owner_id
                    )
                )
            )
        )
    )
    return rows[0].id if len(rows) == 1 else None


def _validate_contract_amount(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("合同金额必须是数字")  # noqa: TRY004 - 接口层统一 400 语义
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("合同金额必须是数字") from exc
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("合同金额必须是非负有限数字")
    return round(amount, 2)


def record_outcome(
    db: Session,
    project: Project,
    user: dict[str, Any] | None,
    *,
    result: str | None = None,
    reason_code: str | None = None,
    reason_text: str | None = None,
    contract_amount: Any = _UNSET,
    note: str | None = None,
) -> tuple[BidOutcome, bool]:
    """登记或更新项目结果，返回 ``(row, created)``。

    参数为 ``None`` 表示「本次不修改该字段」（PATCH 语义）；创建时 ``result``
    必填（否则抛 ``ValueError``）。写入人/时间由服务端盖章，不接受客户端传入。
    """

    row = db.scalar(select(BidOutcome).where(BidOutcome.project_id == project.id))
    created = row is None
    if row is None:
        if not result:
            raise ValueError("登记投标结果必须给出 result（won/lost/failed/cancelled）")
        row = BidOutcome(project_id=project.id, enterprise_id=derive_enterprise_id(db, project))
        db.add(row)

    if result is not None:
        value = str(result).strip()
        if value not in BID_OUTCOME_RESULTS:
            raise ValueError(
                "result 只能是 " + "/".join(BID_OUTCOME_RESULTS)
            )
        row.result = value
    if reason_code is not None:
        code = str(reason_code).strip()
        if len(code) > 40:
            raise ValueError("失标原因编码不超过 40 个字符")
        row.reason_code = code
    if reason_text is not None:
        row.reason_text = str(reason_text).strip()
    if contract_amount is not _UNSET:
        row.contract_amount = _validate_contract_amount(contract_amount)
    if note is not None:
        text = str(note).strip()
        if len(text) > 2000:
            raise ValueError("备注不超过 2000 个字符")
        row.note = text

    user = user or {}
    row.recorded_by = str(user.get("username") or user.get("display_name") or "system")
    from .. import clock

    row.recorded_at = clock.utc_now()
    db.flush()
    return row, created


def get_outcome(db: Session, project: Project) -> BidOutcome | None:
    return db.scalar(select(BidOutcome).where(BidOutcome.project_id == project.id))


def delete_outcome(db: Session, project: Project) -> bool:
    """删除项目结果（录错时人工纠正），返回是否有行被删。"""

    row = get_outcome(db, project)
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


# ------------------------------------------------------------------ 指标计算


def _rate(numerator: int, denominator: int) -> float | None:
    """比率：分母为 0 返回 ``None``（不伪造 0%）。"""

    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    delta = (end - start).total_seconds()
    return delta if delta >= 0 else None


def _parse_iso(value: Any) -> datetime | None:
    """解析处置时间戳（服务端盖章的 ISO 字符串，带 +08:00 偏移）。"""

    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _package_labels() -> dict[str, tuple[str, str]]:
    """规则包名 → (行业标签, 类型标签)。读内置/用户规则包的真实配置。"""

    from ..rules.loader import list_packages

    labels: dict[str, tuple[str, str]] = {}
    try:
        for item in list_packages(include_hidden=True):
            name = str(item.get("name") or "")
            if not name:
                continue
            industry = str(item.get("project_type_label") or "") or name
            package_type = str(item.get("title") or "") or name
            labels[name] = (industry, package_type)
    except Exception:  # noqa: BLE001 - 规则包读取失败不阻断指标，按包名兜底
        return {}
    return labels


def _breakdown(
    projects: list[Project],
    outcomes: dict[str, BidOutcome],
    key_of,
    *,
    label_of=None,
    empty_label: str = "未填写",
) -> list[dict[str, Any]]:
    """按 ``key_of(project)`` 分组统计项目数与结果分布（含分组中标率）。"""

    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for project in projects:
        raw_key = key_of(project)
        key = str(raw_key or "").strip() or empty_label
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "key": key,
                "label": (label_of(project, key) if label_of else key),
                "projects": 0,
                "outcomes": 0,
                "won": 0,
                "lost": 0,
                "failed": 0,
                "cancelled": 0,
                "decided": 0,
                "win_rate": None,
            }
            buckets[key] = bucket
            order.append(key)
        bucket["projects"] += 1
        outcome = outcomes.get(project.id)
        if outcome is None:
            continue
        bucket["outcomes"] += 1
        field = outcome.result if outcome.result in BID_OUTCOME_RESULTS else None
        if field:
            bucket[field] += 1
    for bucket in buckets.values():
        bucket["decided"] = bucket["won"] + bucket["lost"]
        bucket["win_rate"] = _rate(bucket["won"], bucket["decided"])
    return [buckets[key] for key in order]


def _month_key(value: datetime | None) -> str:
    from ..clock import local_date

    day = local_date(value)
    return day.strftime("%Y-%m") if day else ""


def _monthly_series(
    projects: list[Project],
    outcomes: dict[str, BidOutcome],
    delivered_ids: set[str],
) -> list[dict[str, Any]]:
    """按项目创建月份分桶：项目数、交付数、已登记结果与中标率。"""

    buckets: dict[str, dict[str, Any]] = {}
    for project in projects:
        key = _month_key(project.created_at) or "未填写"
        bucket = buckets.setdefault(
            key,
            {
                "month": key,
                "projects": 0,
                "delivered": 0,
                "outcomes": 0,
                "won": 0,
                "lost": 0,
                "failed": 0,
                "cancelled": 0,
                "decided": 0,
                "win_rate": None,
            },
        )
        bucket["projects"] += 1
        if project.id in delivered_ids:
            bucket["delivered"] += 1
        outcome = outcomes.get(project.id)
        if outcome is None:
            continue
        bucket["outcomes"] += 1
        if outcome.result in BID_OUTCOME_RESULTS:
            bucket[outcome.result] += 1
    for bucket in buckets.values():
        bucket["decided"] = bucket["won"] + bucket["lost"]
        bucket["win_rate"] = _rate(bucket["won"], bucket["decided"])
    return [buckets[key] for key in sorted(buckets)]


def _compiled_project_ids(db: Session, project_ids: list[str]) -> set[str]:
    """完成编制的项目：大纲全部节点都已有非空正文（无节点的项目不算完成）。"""

    from sqlalchemy import case, func

    if not project_ids:
        return set()
    rows = db.execute(
        select(
            OutlineNode.project_id,
            func.count(OutlineNode.id),
            func.sum(
                case(
                    (
                        (Section.body.is_not(None))
                        & (func.length(func.trim(Section.body)) > 0),
                        1,
                    ),
                    else_=0,
                )
            ),
        )
        .join(Section, Section.node_id == OutlineNode.id, isouter=True)
        .where(OutlineNode.project_id.in_(project_ids))
        .group_by(OutlineNode.project_id)
    ).all()
    compiled: set[str] = set()
    for project_id, total, written in rows:
        if int(total or 0) > 0 and int(written or 0) == int(total or 0):
            compiled.add(str(project_id))
    return compiled


def _delivered_project_ids(db: Session, project_ids: list[str]) -> set[str]:
    """已有真实交付产物的项目：Delivery 行或 DeliveryArtifact 行任一即可。"""

    if not project_ids:
        return set()
    delivered = set(
        db.scalars(
            select(Delivery.project_id).where(Delivery.project_id.in_(project_ids))
        )
    )
    delivered |= set(
        db.scalars(
            select(DeliveryArtifact.project_id).where(
                DeliveryArtifact.project_id.in_(project_ids)
            )
        )
    )
    return {str(item) for item in delivered}


def _first_by_project(db: Session, column, model, project_ids: list[str]) -> dict[str, Any]:
    from sqlalchemy import func

    if not project_ids:
        return {}
    rows = db.execute(
        select(model.project_id, func.min(column))
        .where(model.project_id.in_(project_ids))
        .group_by(model.project_id)
    ).all()
    return {str(project_id): value for project_id, value in rows}


def _efficiency(
    db: Session,
    projects: list[Project],
    project_ids: list[str],
    enterprise: Enterprise,
) -> dict[str, Any]:
    """效率指标：全部只读真实行，缺样本返回 None + measured=False。"""

    # --- 平均编制时长：project.created_at → 最早的真实交付/报告时间。
    starts = {project.id: project.created_at for project in projects}
    delivered_at: dict[str, datetime | None] = {}
    for source in (
        _first_by_project(db, Delivery.created_at, Delivery, project_ids),
        _first_by_project(db, DeliveryArtifact.created_at, DeliveryArtifact, project_ids),
        _first_by_project(db, QualityReport.created_at, QualityReport, project_ids),
    ):
        for project_id, stamp in source.items():
            if stamp is None:
                continue
            current = delivered_at.get(project_id)
            if current is None or stamp < current:
                delivered_at[project_id] = stamp
    compilation_samples = [
        seconds
        for project_id, stamp in delivered_at.items()
        if (seconds := _seconds_between(starts.get(project_id), stamp)) is not None
    ]

    # --- 平均生成耗时：ai_usage 事件优先，缺失时回退 generate 任务墙钟。
    generation_samples: list[float] = []
    generation_source: str | None = None
    if project_ids:
        usage_rows = db.execute(
            select(JobEvent.data)
            .join(Job, Job.id == JobEvent.job_id)
            .where(
                Job.kind == "generate",
                Job.project_id.in_(project_ids),
                JobEvent.kind == "ai_usage",
            )
        ).all()
        for (data,) in usage_rows:
            payload = data if isinstance(data, dict) else {}
            try:
                seconds = float(payload.get("duration_seconds"))
            except (TypeError, ValueError):
                continue
            if seconds >= 0:
                generation_samples.append(seconds)
        if generation_samples:
            generation_source = "ai_usage"
    if not generation_samples and project_ids:
        wall_rows = db.execute(
            select(Job.created_at, Job.updated_at).where(
                Job.kind == "generate",
                Job.status == "done",
                Job.project_id.in_(project_ids),
            )
        ).all()
        for created_at, updated_at in wall_rows:
            seconds = _seconds_between(created_at, updated_at)
            if seconds is not None:
                generation_samples.append(seconds)
        if generation_samples:
            generation_source = "job_wall_clock"

    # --- 质量 finding 整改时长：处置盖章时间 - 所属报告生成时间。
    rectification_samples: list[float] = []
    if project_ids:
        finding_rows = db.execute(
            select(QualityFinding.evidence, QualityReport.created_at)
            .join(QualityReport, QualityReport.id == QualityFinding.report_id)
            .where(
                QualityReport.project_id.in_(project_ids),
                QualityFinding.status.in_(_RESOLVED_FINDING_STATUSES),
            )
        ).all()
        for evidence, report_created_at in finding_rows:
            payload = evidence if isinstance(evidence, dict) else {}
            resolved_at = _parse_iso(payload.get("resolved_at"))
            seconds = _seconds_between(report_created_at, resolved_at)
            if seconds is not None:
                rectification_samples.append(seconds / 3600)

    # --- 人工修订：只认 change_type='edit' 的修订快照。
    manual_edits: dict[str, Any] = {
        "revisions": 0,
        "edits": 0,
        "editors": 0,
        "edit_ratio": None,
    }
    if project_ids:
        revision_rows = db.execute(
            select(SectionRevision.change_type, SectionRevision.changed_by).where(
                SectionRevision.project_id.in_(project_ids)
            )
        ).all()
        revisions = len(revision_rows)
        edits = [row for row in revision_rows if str(row.change_type or "") == "edit"]
        editors = {
            str(row.changed_by)
            for row in edits
            if str(row.changed_by or "").strip().lower() not in ("", "system")
        }
        manual_edits = {
            "revisions": revisions,
            "edits": len(edits),
            "editors": len(editors),
            "edit_ratio": _rate(len(edits), revisions),
        }

    # --- 企业资产复用率：章节规划 knowledge_refs 命中本企业知识库的占比。
    enterprise_kb_ids = set(
        db.scalars(
            select(KnowledgeBase.id).where(
                KnowledgeBase.enabled.is_(True),
                KnowledgeBase.options["enterprise_id"].as_string() == enterprise.id,
            )
        )
    )
    refs_total = 0
    refs_enterprise = 0
    if project_ids:
        plan_refs = db.scalars(
            select(ChapterPlan.knowledge_refs).where(
                ChapterPlan.project_id.in_(project_ids)
            )
        ).all()
        refs = [
            ref
            for group in plan_refs
            for ref in (group or [])
            if isinstance(ref, dict)
        ]
        refs_total = len(refs)
        if refs_total:
            unknown_doc_ids = {
                str(ref.get("document_id"))
                for ref in refs
                if not str(ref.get("kb_id") or "") and ref.get("document_id")
            }
            unknown_chunk_ids = {
                str(ref.get("chunk_id") or ref.get("id"))
                for ref in refs
                if not str(ref.get("kb_id") or "")
                and not ref.get("document_id")
                and (ref.get("chunk_id") or ref.get("id"))
            }
            doc_kb = (
                {
                    str(doc_id): str(kb_id)
                    for doc_id, kb_id in db.execute(
                        select(KbDocument.id, KbDocument.kb_id).where(
                            KbDocument.id.in_(unknown_doc_ids)
                        )
                    ).all()
                }
                if unknown_doc_ids
                else {}
            )
            chunk_kb = (
                {
                    str(chunk_id): str(kb_id)
                    for chunk_id, kb_id in db.execute(
                        select(KbChunk.id, KbChunk.kb_id).where(
                            KbChunk.id.in_(unknown_chunk_ids)
                        )
                    ).all()
                }
                if unknown_chunk_ids
                else {}
            )
            for ref in refs:
                kb_id = str(ref.get("kb_id") or "")
                if not kb_id:
                    document_id = str(ref.get("document_id") or "")
                    chunk_id = str(ref.get("chunk_id") or ref.get("id") or "")
                    kb_id = doc_kb.get(document_id) or chunk_kb.get(chunk_id) or ""
                if kb_id and kb_id in enterprise_kb_ids:
                    refs_enterprise += 1

    return {
        "avg_compilation_seconds": _mean(compilation_samples),
        "compilation_samples": len(compilation_samples),
        "avg_generation_seconds": _mean(generation_samples),
        "generation_samples": len(generation_samples),
        "generation_source": generation_source,
        "avg_rectification_hours": _mean(rectification_samples),
        "rectification_samples": len(rectification_samples),
        "manual_edits": manual_edits,
        "asset_reuse": {
            "references": refs_total,
            "enterprise_references": refs_enterprise,
            "rate": _rate(refs_enterprise, refs_total),
            "enterprise_knowledge_bases": len(enterprise_kb_ids),
        },
    }


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 2)


def enterprise_metrics(db: Session, enterprise: Enterprise) -> dict[str, Any]:
    """汇总企业范围内的投标结果、分布与效率指标（只读，不写库）。"""

    from .. import clock

    projects = scoped_projects(db, enterprise)
    project_ids = [project.id for project in projects]
    outcomes = {
        str(row.project_id): row
        for row in db.scalars(
            select(BidOutcome).where(
                BidOutcome.project_id.in_(project_ids or [""])
            )
        )
    }
    # 结果行理论上只落在范围内，但跨企业残留行绝不能被计入（SQL 再校验一次）。
    outcomes = {
        project_id: row
        for project_id, row in outcomes.items()
        if project_id in set(project_ids)
    }

    counts = {result: 0 for result in BID_OUTCOME_RESULTS}
    for row in outcomes.values():
        if row.result in counts:
            counts[row.result] += 1
    decided = counts["won"] + counts["lost"]
    recorded = len(outcomes)

    delivered_ids = _delivered_project_ids(db, project_ids)
    compiled_ids = _compiled_project_ids(db, project_ids)

    labels = _package_labels()

    def industry_of(project: Project) -> str:
        return labels.get(project.package or "", ("", ""))[0] or project.package or ""

    def package_type_of(project: Project) -> str:
        return labels.get(project.package or "", ("", ""))[1] or project.package or ""

    # 地区画像：meta.region 显式优先，回退台账事实 project.location（真实解析值）。
    location_facts: dict[str, str] = {}
    if project_ids:
        location_facts = {
            str(project_id): str(value or "")
            for project_id, value in db.execute(
                select(Fact.project_id, Fact.value).where(
                    Fact.project_id.in_(project_ids),
                    Fact.key == "project.location",
                )
            ).all()
        }

    def region_of(project: Project) -> str:
        meta = project.meta if isinstance(project.meta, dict) else {}
        explicit = str(meta.get("region") or "").strip()
        return explicit or location_facts.get(project.id, "")

    def customer_of(project: Project) -> str:
        return str(project.buyer or "").strip()

    loss_reasons: dict[str, int] = {}
    for row in outcomes.values():
        if row.result not in _LOSS_RESULTS:
            continue
        code = str(row.reason_code or "").strip() or "未填写"
        loss_reasons[code] = loss_reasons.get(code, 0) + 1

    efficiency = _efficiency(db, projects, project_ids, enterprise)

    return {
        "enterprise_id": enterprise.id,
        "scope": {
            "rule": SCOPE_RULE,
            "projects": len(projects),
            "member_ids": sorted(
                {
                    str(item)
                    for item in db.scalars(
                        select(EnterpriseMember.user_id).where(
                            EnterpriseMember.enterprise_id == enterprise.id
                        )
                    )
                    if item
                }
            ),
        },
        "projects": {
            "total": len(projects),
            "compiled": len(compiled_ids),
            "delivered": len(delivered_ids),
        },
        "outcomes": {
            "recorded": recorded,
            "unrecorded": max(0, len(projects) - recorded),
            "won": counts["won"],
            "lost": counts["lost"],
            "failed": counts["failed"],
            "cancelled": counts["cancelled"],
            "decided": decided,
            "win_rate": _rate(counts["won"], decided),
            "measured": decided > 0,
        },
        "by_industry": _breakdown(projects, outcomes, industry_of),
        "by_project_type": _breakdown(projects, outcomes, package_type_of),
        "by_region": _breakdown(projects, outcomes, region_of),
        "by_customer": _breakdown(projects, outcomes, customer_of),
        "by_month": _monthly_series(projects, outcomes, delivered_ids),
        "loss_reasons": [
            {"reason_code": code, "count": count}
            for code, count in sorted(
                loss_reasons.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "efficiency": efficiency,
        "measured": {
            "win_rate": decided > 0,
            "avg_compilation_seconds": efficiency["compilation_samples"] > 0,
            "avg_generation_seconds": efficiency["generation_samples"] > 0,
            "avg_rectification_hours": efficiency["rectification_samples"] > 0,
            "manual_edits": efficiency["manual_edits"]["revisions"] > 0,
            "asset_reuse": efficiency["asset_reuse"]["references"] > 0,
        },
        "generated_at": clock.iso_beijing(clock.utc_now()),
    }


__all__ = [
    "RESULT_LABELS",
    "SCOPE_RULE",
    "delete_outcome",
    "derive_enterprise_id",
    "enterprise_metrics",
    "enterprise_scope_condition",
    "get_outcome",
    "outcome_payload",
    "record_outcome",
    "scoped_projects",
]
