"""交付硬门禁：HTTP / MCP / CLI 三条导出路径共用同一口径。

依赖方向：本模块只依赖 ``models`` / ``context`` / ``audit`` 这些底层模块，
``api.py``、``mcp.py``、``cli.py`` 单向 import 本模块，因此 MCP / CLI 不需要
（也不允许）import ``api.py``，避免循环依赖。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import provenance
from .audit import record_audit
from .models import Issue, OutlineNode, Section

# 被强制导出越过的「实质性条款」问题类别（SUB-* 的 category）。
SUBSTANTIVE_ISSUE_CATEGORY = "实质性响应"

#: 视为「已处置」的 Issue 状态；resolved/closed 是历史值，读侧兼容。
ISSUE_RESOLVED_STATUSES = {"handled", "ignored", "resolved", "closed"}
#: 受导出硬门禁约束的格式；xlsx（事实台账）不受限。
EXPORT_GATE_FORMATS = {"docx", "pdf", "md", "markdown"}
#: 章节复核状态；只有 confirmed / locked 的正文才算「已确认的版本」。
CHAPTER_CONFIRMED_STATUSES = {"confirmed", "locked"}
CHAPTER_STATUS_LABELS = {
    "draft": "草稿",
    "review": "待复核",
    "confirmed": "已确认",
    "locked": "已锁定",
}
#: 强制导出原因的净长度下限（去空白后按字符计）。
FORCE_REASON_MIN_CHARS = 4
FORCE_REASON_REQUIRED = "强制导出必须填写不少于 4 个字的原因"

#: 导出用途（P0-03）：区分草稿/内部预览/最终交付。
#: * ``draft``   —— 草稿导出：只走既有章节门禁与风险门禁（不要求交付质检/暗标绑定）。
#: * ``preview`` —— 内部预览：同草稿（未登记交付件时与历史行为一致）。
#: * ``final``   —— 最终交付：必须同时满足交付质检通过 + 暗标副本指纹绑定 + 交付里程碑。
EXPORT_PURPOSES = ("draft", "preview", "final")
DEFAULT_EXPORT_PURPOSE = "draft"
#: 需要交付证据链（交付质检 + 暗标副本绑定）的用途。
FINAL_PURPOSES = frozenset({"final"})

# --------------------------------------------------------------------------- #
# v0.35.0 P0-02：最终交付文件质检门禁（delivery QA）
# 状态机：unchecked → checking → passed / needs_fix / blocked；owner/admin 可 waived。
# 与上面的项目过程门禁并列：本门禁只约束需要「最终交付文件」语义的导出入口
# （HTTP / MCP / CLI 的单项目导出），快照型/批量通道保持原口径不变。
# --------------------------------------------------------------------------- #
#: 交付质检状态（check.status + 派生 stale/waived）。
DELIVERY_QA_STATES = (
    "unchecked",
    "checking",
    "passed",
    "needs_fix",
    "blocked",
    "waived",
)
#: 需要交付文件质检通过的导出格式（docx/pdf 是最终交付件；md 也属正文类）。
DELIVERY_QA_GATE_FORMATS = {"docx", "pdf", "md", "markdown"}
#: 豁免原因的净长度下限；与强制导出同口径。
QA_WAIVE_REASON_MIN_CHARS = 4
QA_WAIVE_REASON_REQUIRED = "交付质检豁免必须填写不少于 4 个字的原因"
#: 高风险的 finding 级别：普通成员任何时候都不能用 force 越过，只能 owner/admin 豁免。
QA_HIGH_RISK_LEVELS = {"blocking", "critical"}


def delivery_qa_state(
    db: Session, project_id: str
) -> dict[str, Any]:
    """读取项目最近的交付质检状态（``evaluation.delivery_quality.gate_status`` 的薄封装）。"""

    from .evaluation.delivery_quality import gate_status

    return gate_status(db, project_id)


def delivery_qa_blocked_message(state: dict[str, Any]) -> str:
    """按状态给出可操作的中文拦截文案（不泄露路径/异常细节）。"""
    code = str(state.get("state") or "unchecked")
    if code == "checking":
        return "最终交付文件质检尚未完成，请等待质检结束后再导出"
    if code == "needs_fix":
        return (
            "最终交付文件质检发现需整改问题，请按质检报告修复后重新导出并复检；"
            "确需导出请由项目负责人豁免并填写原因"
        )
    if code == "blocked":
        reason = str(state.get("stale_reason") or state.get("reason") or "").strip()
        if reason:
            return f"最终交付文件质检未通过：{reason}；请修复后重新质检再导出"
        return (
            "最终交付文件质检存在阻断问题，不能导出；"
            "请按质检报告修复后重新质检，确需导出请由项目负责人豁免并填写原因"
        )
    return "最终交付文件尚未质检，请先对最终交付文件完成质检再导出"


def enforce_delivery_qa_gate(
    db: Session,
    project_id: str,
    fmt: str,
    *,
    force: bool = False,
    force_reason: str = "",
    source: str | None = None,
    authorize_force: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """最终交付文件质检门禁；通过时返回状态快照。

    判定基准是「当前交付件」= 项目最近登记的 artifact（交付质检状态机
    unchecked/checking/passed/needs_fix/blocked/waived）：

    * 项目从未登记交付件 → 门禁不适用（``state='not_required'``），保持历史
      导出行为；这是「必须存在当前交付件」这一前提的自然结果。
    * 当前交付件的最新有效质检必须为 passed，或存在 owner/admin 豁免（waived）。
      文件被替换（sha256 不再匹配）时报告失效，按 blocked 拦截。
    * ``force=True``：先调 ``authorize_force``（HTTP 传 owner/admin 校验），再校验
      原因去空白后 ≥4 字（否则 400），通过后逐条写出被越过的 finding 并记
      ``delivery_qa.force`` 审计。普通成员（无 owner/admin 权限）连 force 都
      调不进来（authorize_force 先抛 403），因此高风险 finding 不可被普通成员
      绕过；要长期放行请走豁免流程（waiver 行 + ``delivery_qa.waive`` 审计）。
    """

    if fmt not in DELIVERY_QA_GATE_FORMATS:
        return {"state": "not_required", "enforced": False, "engaged": False}
    state = delivery_qa_state(db, project_id)
    code = str(state.get("state") or "unchecked")
    if not state.get("engaged"):
        # 项目还没接入交付质检（没有登记过交付件）：不改变历史导出语义。
        return {**state, "enforced": False}
    if code in {"passed", "waived"}:
        return {**state, "enforced": True}
    if not force:
        raise ExportGateError(409, delivery_qa_blocked_message(state))
    if authorize_force is not None:
        authorize_force()
    reason = (force_reason or "").strip()
    if len(reason) < FORCE_REASON_MIN_CHARS:
        raise ExportGateError(400, FORCE_REASON_REQUIRED)
    # 逐条记录被越过的 finding（含高风险项）：owner/admin 明确担责，完整留痕。
    overridden = _qa_overridden_findings(db, state.get("report_id"))
    detail: dict[str, Any] = {
        "format": fmt,
        "reason": reason,
        "state": code,
        "check_id": state.get("check_id"),
        "report_id": state.get("report_id"),
        "artifact_id": state.get("artifact_id"),
        "artifact_sha256": state.get("artifact_sha256"),
        "stale": bool(state.get("stale")),
        "stale_reason": state.get("stale_reason") or "",
        "overridden_findings": overridden,
    }
    if source:
        detail["source"] = source
    record_audit(db, project_id, "delivery_qa.force", detail)
    return {**state, "enforced": True, "forced": True}


def _qa_overridden_findings(db: Session, report_id: str | None) -> list[dict[str, Any]]:
    """读取被越过报告的 finding 摘要（rule_id/level/title/evidence/page）。"""

    if not report_id:
        return []
    from .models import QualityFinding

    rows = db.scalars(
        select(QualityFinding)
        .where(QualityFinding.report_id == report_id)
        .order_by(QualityFinding.id)
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        evidence = row.evidence if isinstance(row.evidence, dict) else {}
        out.append(
            {
                "finding_id": row.id,
                "rule_id": evidence.get("rule_id") or "",
                "level": row.level,
                "title": row.title,
                "description": row.description,
                "evidence": str(evidence.get("evidence_quote") or "")[:300],
                "page": evidence.get("page"),
                "location": evidence.get("location") or "",
                "needs_manual": bool(evidence.get("needs_manual")),
            }
        )
    return out


def waive_delivery_qa(
    db: Session,
    *,
    project_id: str,
    check_id: str,
    reason: str,
    actor: str,
    actor_role: str,
) -> dict[str, Any]:
    """豁免一次交付质检（owner/admin + 原因 + 完整审计）。

    - 仅 owner/admin（``actor_role in {"owner","admin"}``）可豁免，否则 403；
    - 原因去空白后 ≥4 字，否则 400；
    - 记录写 ``delivery_qa_waivers``，并在 ``delivery_qa.waive`` 审计里记录
      被豁免报告的全部 finding（rule_id/level/证据/页码/位置），供追溯；
    - 豁免绑定到 check 的 artifact_sha256：文件被替换后豁免同样失效。
    """
    from .models import DeliveryQaCheck, DeliveryQaWaiver, QualityReport

    if actor_role not in {"owner", "admin"}:
        raise ExportGateError(403, "仅项目负责人可豁免交付质检")
    note = (reason or "").strip()
    if len(note) < QA_WAIVE_REASON_MIN_CHARS:
        raise ExportGateError(400, QA_WAIVE_REASON_REQUIRED)
    check = db.get(DeliveryQaCheck, check_id)
    if check is None or check.project_id != project_id:
        raise ExportGateError(404, "质检记录不存在")
    report = db.get(QualityReport, check.report_id) if check.report_id else None
    if report is None or report.project_id != project_id:
        raise ExportGateError(404, "质检报告不存在")
    from .evaluation.delivery_quality import check_is_stale
    from .models import DeliveryArtifact

    artifact = db.get(DeliveryArtifact, check.artifact_id)
    stale, stale_reason = check_is_stale(db, check, artifact)
    if stale:
        # 文件已变更时不允许给旧报告豁免：必须先对新文件重新质检。
        raise ExportGateError(409, f"交付文件已变更，不能豁免旧报告：{stale_reason}")
    waiver = DeliveryQaWaiver(
        project_id=project_id,
        check_id=check.id,
        reason=note,
        waived_by=actor or "system",
    )
    db.add(waiver)
    db.flush()
    check.status = "waived"
    detail = {
        "check_id": check.id,
        "report_id": check.report_id,
        "artifact_id": check.artifact_id,
        "artifact_sha256": check.artifact_sha256,
        "reason": note,
        "waiver_id": waiver.id,
        "overridden_findings": _qa_overridden_findings(db, check.report_id),
    }
    record_audit(db, project_id, "delivery_qa.waive", detail, actor={"username": actor or "system"})
    return {
        "id": waiver.id,
        "check_id": check.id,
        "report_id": check.report_id,
        "reason": waiver.reason,
        "waived_by": waiver.waived_by,
        "waived_at": waiver.waived_at,
        "sha256": check.artifact_sha256,
    }


class ExportGateError(Exception):
    """门禁拒绝；``status`` 沿用 HTTP 语义（409 未处置 / 400 原因不合规）。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def issue_is_open(issue: Issue) -> bool:
    return issue.status not in ISSUE_RESOLVED_STATUSES


def gate_blocked_message(blocking_open: int) -> str:
    return (
        f"存在 {blocking_open} 项未处置的废标/阻断风险，"
        "请先在风险总览中处置；确需导出请强制导出并填写原因"
    )


def unconfirmed_chapters(
    db: Session, project_id: str
) -> list[tuple[str, str]]:
    """返回「有正文但尚未确认」的章节：[(heading, review_status)]。

    空章节不参与（还没写的章不该拦住整份交付）；已确认/已锁定视为可导出。
    """

    rows = db.execute(
        select(OutlineNode.heading, Section.body, Section.review_status)
        .join(Section, Section.node_id == OutlineNode.id, isouter=True)
        .where(OutlineNode.project_id == project_id)
        .order_by(OutlineNode.position)
    ).all()
    pending: list[tuple[str, str]] = []
    for heading, body, review_status in rows:
        if not (body or "").strip():
            continue
        status = review_status or "draft"
        if status not in CHAPTER_CONFIRMED_STATUSES:
            pending.append((heading, status))
    return pending


def chapter_gate_message(pending: list[tuple[str, str]]) -> str:
    counts: dict[str, int] = {}
    for _heading, status in pending:
        counts[status] = counts.get(status, 0) + 1
    parts = [
        f"{CHAPTER_STATUS_LABELS.get(status, status)} {count} 章"
        for status, count in sorted(counts.items())
    ]
    names = "、".join(f"《{heading}》" for heading, _status in pending[:3])
    suffix = " 等" if len(pending) > 3 else ""
    return (
        f"还有 {len(pending)} 章未确认（{' / '.join(parts)}）：{names}{suffix}。"
        "导出只读取已确认的章节，请先完成复核确认"
    )


def count_open_blocking(db: Session, project_id: str) -> int:
    """统计项目内 level=="blocking" 且未处置的 Issue 数。"""

    return sum(
        1
        for row in db.scalars(
            select(Issue).where(Issue.project_id == project_id, Issue.level == "blocking")
        )
        if issue_is_open(row)
    )


def blocked_substantive_evidence(db: Session, project_id: str) -> list[dict[str, Any]]:
    """返回被门禁拦住的 ★/▲ 实质性条款证据，供强制导出审计留痕。

    每条给出问题编号、标记、原文、原始判定与原因。普通 blocking 风险不在此列，
    只有 category=="实质性响应" 的才记录——这些是"未确认不得交付"的人工检查点。
    """

    result: list[dict[str, Any]] = []
    for row in db.scalars(
        select(Issue).where(
            Issue.project_id == project_id,
            Issue.level == "blocking",
            Issue.category == SUBSTANTIVE_ISSUE_CATEGORY,
        )
    ):
        if not issue_is_open(row):
            continue
        evidence = row.evidence or {}
        result.append(
            {
                "code": row.code,
                "marker": evidence.get("marker", ""),
                "finding": (row.finding or "")[:200],
                "verdict": evidence.get("verdict", ""),
                "verdict_label": evidence.get("verdict_label", ""),
                "verdict_reason": evidence.get("verdict_reason", ""),
            }
        )
    return result


def stale_section_evidence(db: Session, project_id: str) -> list[dict[str, Any]]:
    """正文仍引用旧台账取值的章节证据（来自 provenance 的真实引用行）。

    事实台账改写后，正文里的旧值不会自动更新；这些段落必须人工复核后才能
    进入交付件。返回逐条证据供门禁提示与强制导出审计留痕。
    """

    report = provenance.report(db, project_id)
    citations = [item for item in report.get("citations") or [] if item.get("stale")]
    if not citations:
        return []
    grouped: dict[str, dict[str, Any]] = {}
    for item in citations:
        node_id = str(item.get("node_id") or "")
        chapter = grouped.setdefault(
            node_id,
            {
                "node_id": node_id,
                "heading": item.get("heading") or "",
                "stale": 0,
                "evidence": [],
            },
        )
        chapter["stale"] += 1
        chapter["evidence"].append(
            {
                "fact_key": item.get("fact_key"),
                "value": item.get("value"),
                "current_value": item.get("current_value"),
            }
        )
    return sorted(grouped.values(), key=lambda item: (item["heading"], item["node_id"]))


def stale_gate_message(stale: list[dict[str, Any]]) -> str:
    names = "、".join(f"《{item['heading']}》" for item in stale[:3])
    suffix = " 等" if len(stale) > 3 else ""
    count = sum(int(item["stale"]) for item in stale)
    return (
        f"有 {count} 处正文仍引用已变更的台账取值（涉及 {len(stale)} 章）：{names}{suffix}。"
        "请先复核并更新正文后导出"
    )


def _delivery_final_gate(
    db: Session,
    project_id: str,
    fmt: str,
    *,
    force: bool,
    force_reason: str,
    source: str | None,
    authorize_force: Callable[[], None] | None,
) -> None:
    """最终交付门禁（P0-03）：暗标副本绑定 + 交付质检 + 交付里程碑。

    所有证据都基于真实业务数据，与 DeliveryQA/Anonymization/BidMilestone 共用
    同一口径：
    1. 最近登记交付 artifact 的文件哈希必须等于最近 applied+passed 暗标任务的
       ``sanitized_sha256``（source_sha256 不算脱敏证据）；
    2. 交付质检当前状态必须为 passed 或有效 waived（文件变化后自动失效）；
    3. 若项目已初始化里程碑，「文件交付」阶段必须满足全部前置条件（除非未做
       里程碑管理）。
    失败时：未 force → 409；force 需 owner/admin（authorize_force）+ 原因 + 审计
    ``delivery.final_force``（记录被越过的条件与文件指纹）。
    """

    from .collaboration.workflow import _condition_blind_check, _condition_delivery_qa
    from .models import BidMilestone, Project

    project = db.get(Project, project_id)
    conditions: list[dict[str, Any]] = []
    qa_state = delivery_qa_state(db, project_id)
    if not qa_state.get("engaged"):
        conditions.append(
            {
                "code": "delivery_qa",
                "ok": False,
                "detail": "还没有登记最终交付文件（请上传或引用导出文件进行交付质检）",
            }
        )
    elif str(qa_state.get("state") or "") not in {"passed", "waived"}:
        conditions.append(
            {
                "code": "delivery_qa",
                "ok": False,
                "detail": delivery_qa_blocked_message(qa_state),
                "state": qa_state.get("state"),
            }
        )
    if project is not None:
        blind = _condition_blind_check(db, project)
        if not blind.get("ok"):
            conditions.append(
                {
                    "code": "blind_check",
                    "ok": False,
                    "detail": blind.get("detail") or "暗标脱敏未通过",
                }
            )
        qa_condition = _condition_delivery_qa(db, project)
        # 该条件对"未登记交付件"的文案与 qa_state 一致，不重复追加。
        if not qa_condition.get("ok") and not any(
            item["code"] == "delivery_qa" for item in conditions
        ):
            conditions.append(
                {
                    "code": "delivery_qa",
                    "ok": False,
                    "detail": qa_condition.get("detail") or "交付质检未通过",
                }
            )
    delivery_milestone = db.scalar(
        select(BidMilestone).where(
            BidMilestone.project_id == project_id,
            BidMilestone.key == "delivery",
        )
    )
    if delivery_milestone is not None and delivery_milestone.status != "done":
        conditions.append(
            {
                "code": "delivery_milestone",
                "ok": False,
                "detail": "「文件交付」里程碑尚未完成全部前置条件并推进",
            }
        )
    if not conditions:
        return
    message = "最终交付门禁未通过：" + "；".join(str(item["detail"]) for item in conditions)
    if not force:
        raise ExportGateError(409, message)
    if authorize_force is not None:
        authorize_force()
    reason = (force_reason or "").strip()
    if len(reason) < FORCE_REASON_MIN_CHARS:
        raise ExportGateError(400, FORCE_REASON_REQUIRED)
    artifact_sha = qa_state.get("artifact_sha256") or ""
    detail = {
        "format": fmt,
        "reason": reason,
        "conditions": conditions,
        "qa_state": qa_state.get("state"),
        "artifact_sha256": artifact_sha,
        "check_id": qa_state.get("check_id"),
        "report_id": qa_state.get("report_id"),
        "overridden_findings": _qa_overridden_findings(db, qa_state.get("report_id")),
    }
    if source:
        detail["source"] = source
    record_audit(db, project_id, "delivery.final_force", detail)


def enforce_export_gate(
    db: Session,
    project_id: str,
    fmt: str,
    *,
    force: bool = False,
    force_reason: str = "",
    source: str | None = None,
    authorize_force: Callable[[], None] | None = None,
    require_confirmed_chapters: bool = True,
    purpose: str | None = None,
) -> int:
    """执行导出硬门禁；通过时返回未处置 blocking 数。

    受门禁格式且存在未处置 blocking 时：未 force → 抛 ``ExportGateError(409)``；
    force 为真则先调 ``authorize_force``（HTTP 用它做 owner/admin 校验，MCP/CLI
    按本地操作者处理不传），再校验原因去空白后 ≥4 字（否则 400），通过后写
    ``export.force`` 审计。``source`` 写入审计 detail，用于区分 mcp/cli 入口
    （HTTP 不传，保持既有 detail 结构不变）。

    章节确认是人工检查点，``require_confirmed_chapters=False`` 只给
    ``bidcraft run``（一条命令解析→生成→导出、没有复核环节）使用；
    其余入口一律强制。强制导出**不能**绕过章节确认。

    正文里仍引用旧台账取值的章节由 provenance 报告：普通导出直接拦截；
    强制导出允许越过，但逐条证据必须写入 ``export.force`` 审计。

    ``purpose``（v0.35.0 P0-03）：``draft``（默认，兼容历史请求）只执行过程门禁，
    已接入交付质检的项目在存在未通过/失效交付质检时仍会被拦截（P0-02 行为不变）；
    ``final`` 额外要求暗标副本指纹绑定、交付质检 passed/waived 与「文件交付」里程碑完成。
    """

    if fmt not in EXPORT_GATE_FORMATS:
        return 0
    normalized_purpose = (purpose or DEFAULT_EXPORT_PURPOSE).strip().lower()
    if normalized_purpose not in EXPORT_PURPOSES:
        raise ExportGateError(400, "export purpose 只能是 draft/preview/final")
    blocking_open = count_open_blocking(db, project_id)
    stale = stale_section_evidence(db, project_id)
    if not blocking_open and not stale:
        # 只剩章节确认这一道；未确认的正文不得进入交付件（xlsx 已在上方豁免）。
        if require_confirmed_chapters:
            pending = unconfirmed_chapters(db, project_id)
            if pending:
                raise ExportGateError(409, chapter_gate_message(pending))
        if normalized_purpose in FINAL_PURPOSES:
            _delivery_final_gate(
                db,
                project_id,
                fmt,
                force=force,
                force_reason=force_reason,
                source=source,
                authorize_force=authorize_force,
            )
        # v0.35.0 P0-02：最终交付文件质检门禁（项目接入交付质检后生效）。
        # 放在「所有过程门禁已通过」之后，失败不会留下 export.force 审计。
        enforce_delivery_qa_gate(
            db,
            project_id,
            fmt,
            force=force,
            force_reason=force_reason,
            source=source,
            authorize_force=authorize_force,
        )
        return 0
    if not force:
        if blocking_open:
            raise ExportGateError(409, gate_blocked_message(blocking_open))
        raise ExportGateError(409, stale_gate_message(stale))
    if authorize_force is not None:
        authorize_force()
    reason = (force_reason or "").strip()
    if len(reason) < FORCE_REASON_MIN_CHARS:
        raise ExportGateError(400, FORCE_REASON_REQUIRED)
    # 强制导出只覆盖「未处置阻断风险」和已留痕的过期引用；章节未确认仍然拦截。
    # 关键：所有门禁（含章节确认与交付质检）必须全部通过，才能写 export.force 审计。
    # 否则「导出因章节未确认/质检未通过而失败」仍会留下成功的强制导出审计（R07 事务边界 bug）。
    if require_confirmed_chapters:
        pending = unconfirmed_chapters(db, project_id)
        if pending:
            raise ExportGateError(409, chapter_gate_message(pending))
    if normalized_purpose in FINAL_PURPOSES:
        _delivery_final_gate(
            db,
            project_id,
            fmt,
            force=force,
            force_reason=force_reason,
            source=source,
            authorize_force=authorize_force,
        )
    enforce_delivery_qa_gate(
        db,
        project_id,
        fmt,
        force=force,
        force_reason=force_reason,
        source=source,
    )
    detail: dict[str, Any] = {
        "format": fmt,
        "blocking_open": blocking_open,
        "reason": reason,
    }
    if source:
        detail["source"] = source
    # 完整审计：记录被越过的实质性条款（★/▲）及其原始判定，满足
    # 「强制导出必须有独立权限和完整审计记录」——谁、何时、越过哪些条款、原判定。
    substantives = blocked_substantive_evidence(db, project_id)
    if substantives:
        detail["overridden_substantives"] = substantives
    if stale:
        detail["stale_sections"] = stale
    record_audit(db, project_id, "export.force", detail)
    return blocking_open
