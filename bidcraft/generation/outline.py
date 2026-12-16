from __future__ import annotations

import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import OutlineNode, Project, ScoringItem, Section
from ..rules.loader import Package
from ..schemas import FactLedger, OutlineItem, OutlineSpec

NEED_RULES: list[tuple[str, list[str]]] = [
    (r"资格|资质|证明", ["qualification.requirements", "bidder.name"]),
    (r"报价|价格|开标一览|分项报价", ["bidder.price", "project.budget"]),
    (r"技术|方案|施工|实施|服务|设计", ["tech.requirements", "project.content"]),
    (r"商务|合同|付款|偏离", ["project.duration", "project.warranty", "project.payment", "project.bid_validity"]),
    (r"工期|进度|计划", ["project.duration"]),
    (r"质保|售后|运维", ["project.warranty"]),
    (r"参数|清单|点位|设备|材料", ["tech.requirements"]),
]

BASE_NEEDS = ["project.name", "project.number"]


def _bigrams(text: str) -> set[str]:
    value = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", text or "")
    return {value[i : i + 2] for i in range(len(value) - 1)}


def similarity(a: str, b: str) -> float:
    left, right = _bigrams(a), _bigrams(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


SCORE_NOISE_RE = re.compile(
    r"小写|大写|金额小|报价金额|合计|总分|满分|^\d+(?:\.\d+)?\s*(?:J|日|天|分|个月|路|项|元)?$"
)


def is_scoring_noise(name: Any) -> bool:
    """识别招标文件抽取常见碎片（金额/日期/单位残留），不把它当评分点。"""

    value = str(name or "").strip()
    return not value or len(value) < 2 or bool(SCORE_NOISE_RE.search(value))


def _score_name_key(name: Any) -> str:
    """Normalize a scoring-item name so spacing/punctuation variants collapse."""

    return re.sub(r"[\s\u3000()（）\[\]【】{}：:、，,。．.\-_/\\]", "", str(name or "")).lower()


def _score_as_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    keys = ("id", "name", "score", "criteria", "category", "section_hint", "source_quote")
    return {key: getattr(item, key, "") for key in keys}


def normalize_scoring(items: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Dedupe scoring items by normalized name, keeping the maximum score.

    Returns the merged list (original order preserved) and validation issues.
    Both outline construction and the coverage matrix use this single policy so
    a duplicated scoring row cannot double-count the total score.
    """

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    issues: list[str] = []
    total_before = 0.0
    for raw in items:
        data = _score_as_dict(raw)
        name = str(data.get("name") or "").strip()
        if not name:
            continue
        try:
            score = float(data.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        total_before += max(score, 0.0)
        key = _score_name_key(name)
        if key not in merged:
            record = dict(data)
            record["name"] = name
            record["score"] = score
            merged[key] = record
            order.append(key)
            continue
        existing = merged[key]
        previous_score = float(existing.get("score") or 0)
        existing["score"] = max(previous_score, score)
        criteria = [
            part
            for part in (str(existing.get("criteria") or ""), str(data.get("criteria") or ""))
            if part.strip()
        ]
        merged_criteria = "；".join(dict.fromkeys(criteria))
        if merged_criteria:
            existing["criteria"] = merged_criteria
        issues.append(
            f"评分项「{name}」重复（已合并，保留最高分 {existing['score']:g} 分）"
        )
    result = [merged[key] for key in order]
    total_after = sum(max(float(row.get("score") or 0), 0.0) for row in result)
    if issues and abs(total_after - total_before) > 1e-6:
        issues.append(
            f"评分项去重后总分由 {total_before:g} 变为 {total_after:g} 分，"
            "请核对原始评分办法"
        )
    return result, issues


def _needs_for(heading: str, package: Package) -> list[str]:
    needs: list[str] = list(BASE_NEEDS)
    for pattern, keys in NEED_RULES:
        if re.search(pattern, heading):
            needs.extend(keys)
    for item in package.outline:
        if similarity(heading, item.heading) >= 0.25:
            needs.extend(item.needs)
    return list(dict.fromkeys(needs))


def _package_items(package: Package) -> list[OutlineItem]:
    return [
        OutlineItem(
            heading=item.heading,
            intent=item.intent,
            target_words=item.target_words,
            needs=list(item.needs),
        )
        for item in package.outline
    ]


def _scoring_outline(
    ledger: FactLedger, package: Package, total_words: int
) -> list[OutlineItem]:
    package_items = _package_items(package)
    essentials = [
        OutlineItem(
            heading="投标函及投标函附录",
            intent="按招标文件格式填写，承诺报价、工期与投标有效期",
            target_words=1000,
            needs=["project.name", "project.number", "bidder.name", "project.bid_validity"],
        ),
        OutlineItem(
            heading="法定代表人身份证明及授权委托书",
            intent="提供法定代表人与授权代表信息、签字盖章",
            target_words=800,
            needs=["bidder.name"],
        ),
        OutlineItem(
            heading="投标人资格证明文件",
            intent="逐项响应资格条件并附证明材料清单",
            target_words=1800,
            needs=["qualification.requirements", "bidder.name"],
        ),
        OutlineItem(
            heading="商务响应与偏离说明",
            intent="响应付款、工期、质保、有效期等商务条款",
            target_words=1600,
            needs=[
                "project.duration",
                "project.warranty",
                "project.bid_validity",
                "project.payment",
            ],
        ),
    ]
    fixed = [
        item
        for item in package_items
        if re.search(r"投标函|资格|商务响应|报价文件", item.heading)
        and not any(similarity(item.heading, e.heading) > 0.6 for e in essentials)
    ]
    scoring, _issues = normalize_scoring(
        [item.model_dump() for item in ledger.scoring if item.name and (item.score or 0) > 0]
    )
    if not scoring:
        return package_items
    total_score = sum(float(item.get("score") or 0) for item in scoring) or 1
    items: list[OutlineItem] = list(essentials) + list(fixed)
    for score_item in scoring:
        score_value = float(score_item.get("score") or 0)
        name = str(score_item.get("name") or "")
        weight = score_value / total_score
        target = max(800, min(6000, int(total_words * weight)))
        best = max(package_items, key=lambda item: similarity(item.heading, name))
        intent = score_item.get("criteria") or best.intent
        items.append(
            OutlineItem(
                heading=name,
                intent=f"评分为 {score_value:g} 分。{intent}".strip(),
                target_words=target,
                needs=_needs_for(name, package),
            )
        )
    return items


def _tender_format_outline(ledger: FactLedger, package: Package) -> list[OutlineItem]:
    sections = [s for s in ledger.template_sections if len(s) >= 2]
    if not sections:
        return _package_items(package)
    items: list[OutlineItem] = []
    for section in sections[:40]:
        items.append(
            OutlineItem(
                heading=section[:120],
                intent="按招标文件规定的投标文件格式章编制，保持顺序与名称一致",
                target_words=1600,
                needs=_needs_for(section, package),
            )
        )
    return items


def _scale_target_words(
    items: list[OutlineItem], total_words: int
) -> list[OutlineItem]:
    """按用户给定的总字数等比缩放各章目标字数（保留规则包的相对权重）。"""
    flat = [item for _path, item, _parent in _flatten_outline_items(items)]
    current = sum(max(0, int(item.target_words or 0)) for item in flat)
    if current <= 0 or total_words <= 0:
        return items
    ratio = total_words / current
    for item in flat:
        item.target_words = max(100, min(50000, round(item.target_words * ratio)))
    return items


def _clean_text(value: Any, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _custom_outline(
    ledger: FactLedger,
    package: Package,
    custom_chapters: list[Any],
    instructions: str = "",
    total_words: int | None = None,
) -> tuple[list[OutlineItem], list[str]]:
    """用户指定章节的定制大纲（模式 custom）。

    接受 ``OutlineSave`` 风格或 ``dict`` 列表：``heading``（必填）、``intent`` /
    ``requirements`` / ``instruction``（写作要求）、``target_words``、``technical_focus``
    （技术要点，并入章节意图）、``constraints``（约束，并入意图末尾）。
    ``instructions`` 是整份大纲的补充指令，写入首章意图，提醒正文写作时遵守。
    没有可用章节时回退规则包骨架，不伪造空大纲。
    """

    items: list[OutlineItem] = []
    notes: list[str] = []
    for raw in custom_chapters or []:
        if isinstance(raw, dict):
            heading = _clean_text(raw.get("heading"), 200)
            intent = raw.get("intent") or raw.get("requirements") or raw.get("instruction") or ""
            focus = raw.get("technical_focus") or ""
            constraints = raw.get("constraints") or ""
            try:
                target = int(raw.get("target_words") or 0)
            except (TypeError, ValueError):
                target = 0
        else:
            heading = _clean_text(getattr(raw, "heading", ""), 200)
            intent = getattr(raw, "intent", "") or ""
            focus = getattr(raw, "technical_focus", "") or ""
            constraints = getattr(raw, "constraints", "") or ""
            try:
                target = int(getattr(raw, "target_words", 0) or 0)
            except (TypeError, ValueError):
                target = 0
        if not heading:
            continue
        parts = [_clean_text(intent, 400)]
        focus_text = _clean_text(focus, 300)
        if focus_text:
            parts.append(f"技术要点：{focus_text}")
        constraint_text = _clean_text(constraints, 300)
        if constraint_text:
            parts.append(f"约束：{constraint_text}")
        combined = "；".join(part for part in parts if part)
        items.append(
            OutlineItem(
                heading=heading,
                intent=combined,
                target_words=max(100, min(50000, target or 1600)),
                needs=_needs_for(f"{heading} {combined}", package),
            )
        )
        if len(items) >= 40:
            break
    if not items:
        notes.append("未提供有效的自定义章节，已回退规则包章节骨架")
        return _package_items(package), notes
    global_note = _clean_text(instructions, 300)
    if global_note:
        first = items[0]
        first.intent = f"{first.intent}；全局要求：{global_note}".strip("；")
    if total_words is not None and total_words > 0:
        items = _scale_target_words(items, total_words)
    return items, notes


def _quick_outline(
    ledger: FactLedger, package: Package, total_words: int | None = None
) -> tuple[list[OutlineItem], list[str]]:
    """快速编制（模式 quick）：根据采购/技术需求与项目事实生成精简大纲。

    固定四段式：项目理解与需求响应 → 技术方案与实施安排 → 商务条款与承诺 →
    资格与证明材料；每段目标字数按台账规模（评分项/要求/材料）分配，并把
    对应的事实字段（needs）与待补事实提示写入意图，供正文与章节规划复用同一
    事实台账。没有需求的空项目仍产出四段结构，缺失事实提醒写占位符。
    """

    scoring_names = [item.name for item in ledger.scoring if item.name][:4]
    mandatory = [item.text for item in ledger.requirements if item.mandatory][:3]
    requirement_text = "；".join(_clean_text(text, 80) for text in mandatory)
    scoring_text = "、".join(scoring_names)
    materials_count = len(ledger.materials)
    parameters_count = len(ledger.parameters)
    notes: list[str] = []

    def _intent(base: str, extra: list[str]) -> str:
        parts = [base]
        parts.extend(part for part in extra if part)
        return "；".join(parts)

    content_hint = _clean_text(ledger.value("project.content"), 120)
    duration = _clean_text(ledger.value("project.duration"), 40)
    warranty = _clean_text(ledger.value("project.warranty"), 40)

    items = [
        OutlineItem(
            heading="项目理解与采购需求响应",
            intent=_intent(
                "引用招标项目身份、范围与建设目标，逐条对应采购需求",
                [
                    f"项目概况：{content_hint}" if content_hint else "",
                    f"重点需求：{requirement_text}" if requirement_text else "",
                    f"评分关注：{scoring_text}" if scoring_text else "",
                ],
            ),
            target_words=2200,
            needs=_needs_for("项目理解 需求 技术", package),
        ),
        OutlineItem(
            heading="技术方案与实施安排",
            intent=_intent(
                "按技术需求逐项给出响应值、实施流程与进度安排",
                [
                    f"材料 {materials_count} 项、参数 {parameters_count} 项按台账口径响应"
                    if (materials_count or parameters_count)
                    else "清单与参数待导入后逐项响应，不自行估算",
                    f"工期：{duration}" if duration else "",
                ],
            ),
            target_words=3000,
            needs=_needs_for("技术方案 实施 参数 清单", package),
        ),
        OutlineItem(
            heading="商务条款响应与承诺",
            intent=_intent(
                "逐项响应工期、质保、投标有效期与付款条款",
                [f"质保期：{warranty}" if warranty else ""],
            ),
            target_words=1600,
            needs=_needs_for("商务 工期 质保 付款", package),
        ),
        OutlineItem(
            heading="资格证明与投标文件响应",
            intent="逐项响应资格条件与实质性条款，附证明材料清单与格式要求",
            target_words=1400,
            needs=_needs_for("资格 资质 证明", package),
        ),
    ]
    if total_words is not None and total_words > 0:
        items = _scale_target_words(items, total_words)
    missing = [item.label or item.key for item in ledger.missing_required()]
    if missing:
        notes.append("必填事实待补：" + "、".join(missing[:8]))
    return items, notes


def _history_outline(
    ledger: FactLedger, package: Package, references: list[dict[str, Any]] | None = None
) -> tuple[list[OutlineItem], list[dict[str, Any]], list[str]]:
    """历史复用（模式 history）：在规则包骨架上挂历史方案/案例/设备线索。

    历史资料只作为**建议参考**（带来源/范围/可信度/有效期/引用位置），绝不
    并入事实台账、也不写成当前项目的事实；正文仍需以台账为准，未核实的数据
    只能使用占位符。推荐来自调用方注入的 ``references``（真实检索/资产，
    已做范围校验），这里不自行检索、不编造。
    """

    items = _package_items(package)
    refs = [dict(row) for row in (references or []) if isinstance(row, dict)]
    notes: list[str] = []
    if refs:
        notes.append(
            "历史资料为未核实参考（非当前项目事实），正文不得将其作为已核实事实引用；"
            "涉及资质、业绩、价格、人员与参数仍以事实台账为准"
        )
        # 把匹配度最高的历史引用挂到章节意图里，提示可参考的历史做法（不影响 needs）。
        for row in refs[:6]:
            heading = str(row.get("heading") or "").strip()
            if not heading:
                continue
            best = max(items, key=lambda item: similarity(item.heading, heading))
            label = str(row.get("title") or row.get("source") or heading)[:60]
            score = row.get("score")
            suffix = f"（参考分 {float(score):.2f}）" if isinstance(score, (int, float)) else ""
            note = f"可参考历史资料：{label}{suffix}；须按台账核实后再引用"
            best.intent = f"{best.intent}；{note}".strip("；")
    else:
        notes.append("企业知识资产中暂无可复用的历史资料，已按规则包骨架生成")
    return items, refs, notes


def build_outline(
    ledger: FactLedger,
    package: Package,
    *,
    mode: str = "auto",
    total_words: int | None = None,
    custom_chapters: list[Any] | None = None,
    instructions: str = "",
    references: list[dict[str, Any]] | None = None,
) -> OutlineSpec:
    """构建大纲（多模式）。既有模式语义完全不变，新增模式为加法：

    - ``quick``：由采购/技术需求与项目事实生成精简四段式大纲；
    - ``scoring-driven``：与 ``scoring`` 共用评分导向逻辑，按评分分值分配篇幅；
    - ``custom``：接受用户指定章节（``custom_chapters`` + ``instructions``）；
    - ``history``：在规则包骨架上挂历史方案/案例/设备线索（``references``），
      只作带溯源的参考，不写入事实台账。
    """

    if mode == "auto":
        # The industry package skeleton is the product's moat: it is already
        # weighted for scoring and contains the domain chapters. Tender-format
        # and scoring-aligned outlines stay explicit choices.
        mode = "package"

    notes: list[str] = []
    references_out: list[dict[str, Any]] = []
    if mode == "scoring":
        items = _scoring_outline(ledger, package, total_words or 30000)
        effective_mode = "scoring"
    elif mode == "scoring-driven":
        items = _scoring_outline(ledger, package, total_words or 30000)
        effective_mode = "scoring-driven"
    elif mode == "tender-format":
        items = _tender_format_outline(ledger, package)
        effective_mode = "tender-format"
    elif mode == "quick":
        items, notes = _quick_outline(ledger, package, total_words)
        effective_mode = "quick"
    elif mode == "custom":
        items, notes = _custom_outline(
            ledger, package, list(custom_chapters or []), instructions, total_words
        )
        effective_mode = "custom"
    elif mode == "history":
        items, references_out, notes = _history_outline(ledger, package, references)
        effective_mode = "history"
    else:
        items = _package_items(package)
        effective_mode = "package"

    # 规则包模式不依赖字数；显式传 words 时按比例缩放，保证总篇幅参数真正生效。
    # scoring / scoring-driven 已按评分权重分配篇幅；quick / custom 内部已缩放。
    if total_words is not None and effective_mode not in {
        "scoring",
        "scoring-driven",
        "quick",
        "custom",
    }:
        items = _scale_target_words(items, total_words)

    return OutlineSpec(
        title=ledger.value("project.name") or "投标文件",
        mode=effective_mode,  # type: ignore[arg-type]
        items=items,
        notes=notes,
        references=references_out,
    )


def _flatten_outline_items(
    items: list[OutlineItem], parent_path: tuple[int, ...] | None = None
) -> list[tuple[tuple[int, ...], OutlineItem, tuple[int, ...] | None]]:
    """Flatten the nested outline spec; parents always precede their children."""

    plan: list[tuple[tuple[int, ...], OutlineItem, tuple[int, ...] | None]] = []
    for index, item in enumerate(items):
        path = (index,) if parent_path is None else parent_path + (index,)
        plan.append((path, item, parent_path))
        plan.extend(_flatten_outline_items(item.children, path))
    return plan


def save_outline(db: Session, project_id: str, spec: OutlineSpec) -> list[OutlineNode]:
    """Upsert an outline, preserving section bodies for unchanged headings.

    Mode and hierarchy were previously discarded (all rows were deleted and
    recreated): mode now lives in ``Project.meta`` and each child keeps a
    ``parent_id``.  Rebuilding the same spec is idempotent and does not wipe
    already drafted chapters.
    """

    old_nodes = list(db.scalars(select(OutlineNode).where(OutlineNode.project_id == project_id)))
    old_by_key: dict[tuple[str, str | None], list[OutlineNode]] = {}
    for node in old_nodes:
        old_by_key.setdefault((node.heading, node.parent_id), []).append(node)

    plan = _flatten_outline_items(spec.items)
    reused: set[str] = set()
    resolved: dict[tuple[int, ...], str] = {}
    for path, item, parent_path in plan:
        parent_id = resolved.get(parent_path) if parent_path is not None else None
        candidates = [
            node for node in old_by_key.get((item.heading, parent_id), []) if node.id not in reused
        ]
        node = candidates[0] if candidates else None
        if node is None:
            node = OutlineNode(project_id=project_id, heading=item.heading)
            db.add(node)
            db.flush()  # Python-side id default must be assigned before children can reference it
        reused.add(node.id)
        resolved[path] = node.id
        node.parent_id = parent_id
        node.position = len(resolved) - 1
        node.heading = item.heading
        node.intent = item.intent
        node.target_words = item.target_words
        node.needs = list(item.needs)
        node.status = node.status or "pending"

    obsolete_ids = [node.id for node in old_nodes if node.id not in reused]
    if obsolete_ids:
        db.execute(delete(Section).where(Section.node_id.in_(obsolete_ids)))
        db.execute(delete(OutlineNode).where(OutlineNode.id.in_(obsolete_ids)))

    for node_id in resolved.values():
        exists = db.scalar(select(Section.id).where(Section.node_id == node_id))
        if exists is None:
            db.add(Section(node_id=node_id, body="", status="pending", words=0))

    project = db.get(Project, project_id)
    if project is not None:
        meta = dict(project.meta or {})
        meta["outline_mode"] = spec.mode
        # v0.35.0 P1-01：模式附带的提示与历史参考（带溯源）写回项目 meta，
        # 供后续章节规划/正文/审计读取；不进入事实台账。
        if spec.notes:
            meta["outline_notes"] = list(spec.notes)
        else:
            meta.pop("outline_notes", None)
        if spec.references:
            meta["outline_references"] = [dict(row) for row in spec.references]
        else:
            meta.pop("outline_references", None)
        scoring_rows = list(
            db.scalars(select(ScoringItem).where(ScoringItem.project_id == project_id))
        )
        _scoring, issues = normalize_scoring(scoring_rows)
        if issues:
            meta["scoring_validation"] = issues
        else:
            meta.pop("scoring_validation", None)
        project.meta = meta

    db.flush()
    # Keep outline order (parent before children) — the old sort by generated UUID
    # returned a random order and broke callers that capture ids from this list.
    nodes = [db.get(OutlineNode, resolved[path]) for path, _item, _parent in plan]
    return [node for node in nodes if node is not None]


def load_outline(db: Session, project_id: str) -> list[dict[str, Any]]:
    nodes = list(
        db.scalars(
            select(OutlineNode)
            .where(OutlineNode.project_id == project_id)
            .order_by(OutlineNode.position)
        )
    )
    sections = {
        row.node_id: row
        for row in db.scalars(
            select(Section).where(Section.node_id.in_([node.id for node in nodes] or [""]))
        )
    }
    out = []
    for node in nodes:
        section = sections.get(node.id)
        out.append(
            {
                "id": node.id,
                "parent_id": node.parent_id,
                "heading": node.heading,
                "intent": node.intent,
                "target_words": node.target_words,
                "needs": node.needs or [],
                "status": node.status,
                "body": section.body if section else "",
                "words": section.words if section else 0,
                "section_id": section.id if section else None,
                "section_status": (section.status if section else "pending") or "pending",
                "review_status": (section.review_status if section else "draft") or "draft",
            }
        )
    return out


def outline_text(items: list[dict[str, Any]] | list[OutlineItem]) -> str:
    lines = []
    for index, item in enumerate(items, start=1):
        heading = item["heading"] if isinstance(item, dict) else item.heading
        target = item["target_words"] if isinstance(item, dict) else item.target_words
        lines.append(f"{index}. {heading}（约 {target} 字）")
    return "\n".join(lines)
