"""v0.35.0 P1-01：多模式编制（backend service）。

四种编制模式复用既有生成链，不新建第二套生成引擎：

- ``quick``（快速编制）：由采购/技术需求与项目事实生成精简四段式大纲 + 正文摘要；
- ``scoring-driven``（评分导向）：与既有 ``scoring`` 共用评分导向逻辑，按分值分配篇幅；
- ``custom``（自定义章节）：接受用户指定章节（标题/要求/目标字数/技术要点/约束）；
- ``history``（历史复用）：从企业知识资产推荐可复用的历史方案/案例/设备资料，
  逐条带来源/范围/可信度/有效期/引用位置，**只作带溯源参考，绝不写入事实台账**。

既有模式 ``auto`` / ``package`` / ``scoring`` / ``tender-format`` 语义不变。
本模块只提供：模式元数据 + 就绪度提示 + 历史参考检索（复用 knowledge 检索与
material_policy 可信度分档 + rerank_hybrid），大纲构建仍由
:func:`bidcraft.generation.outline.build_outline` 完成。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import knowledge, material_policy
from ..models import KbDocument, OutlineNode, Project
from ..rules.engine import ledger_gate
from ..rules.loader import Package, load_package
from ..schemas import FactLedger
from .outline import build_outline, normalize_scoring

#: 模式顺序与对外 id（与前端 OUTLINE_MODES 的既有 id 保持一致）。
AUTHORING_MODES: tuple[dict[str, str], ...] = (
    {
        "id": "auto",
        "title": "自动编排",
        "description": "结合规则包与已提取事实，自动平衡章节与字数。",
        "kind": "legacy",
    },
    {
        "id": "package",
        "title": "规则包骨架",
        "description": "使用行业规则包内置章节，结构稳定、覆盖完整。",
        "kind": "legacy",
    },
    {
        "id": "scoring",
        "title": "评分导向",
        "description": "围绕评分办法组织章节，优先覆盖得分点。",
        "kind": "legacy",
    },
    {
        "id": "scoring-driven",
        "title": "评分优先",
        "description": "按评分办法逐项映射章节，高分项优先并获得更多篇幅。",
        "kind": "new",
    },
    {
        "id": "quick",
        "title": "快速编制",
        "description": "由采购需求与项目事实生成精简章节结构，快速产出初稿。",
        "kind": "new",
    },
    {
        "id": "custom",
        "title": "自定义章节",
        "description": "按你指定的章节、要求与目标字数编排大纲。",
        "kind": "new",
    },
    {
        "id": "history",
        "title": "历史复用",
        "description": "推荐企业历史方案、案例与设备资料（带出处），经核实后再引用。",
        "kind": "new",
    },
    {
        "id": "tender-format",
        "title": "招标格式",
        "description": "对齐招标文件“投标文件组成/格式”规定的顺序。",
        "kind": "legacy",
    },
)

MODE_IDS: frozenset[str] = frozenset(item["id"] for item in AUTHORING_MODES)

#: 需要客户端提供自定义章节的模式（用于 readiness 提示）。
REQUIRES_CHAPTERS: frozenset[str] = frozenset({"custom"})


def _mode_recommended_structure(
    mode: str, ledger: FactLedger, package: Package
) -> list[dict[str, Any]]:
    """模式对应的推荐结构预览（只取标题/意图/目标字数，不含正文）。"""

    spec = build_outline(ledger, package, mode=mode)
    return [
        {
            "heading": item.heading,
            "intent": item.intent,
            "target_words": int(item.target_words or 0),
        }
        for item in spec.items[:12]
    ]


def readiness(ledger: FactLedger, project: Project | None = None) -> dict[str, Any]:
    """编制就绪度：由事实台账缺失必填项 + 评分项去重数量派生。"""

    problems = ledger_gate(ledger)
    missing = [
        {"key": item.key, "label": item.label or item.key}
        for item in ledger.missing_required()
    ]
    scoring, issues = normalize_scoring(
        [item.model_dump() for item in ledger.scoring if item.name]
    )
    scoring_total = sum(
        max(float(item.get("score") or 0), 0.0) for item in scoring
    )
    outline_mode = str(((project.meta or {}) if project is not None else {}).get("outline_mode") or "")
    return {
        "ready": not problems,
        "missing_required": missing,
        "scoring_items": len(scoring),
        "scoring_total": round(scoring_total, 2),
        "scoring_validation": issues,
        "materials": len(ledger.materials),
        "parameters": len(ledger.parameters),
        "requirements": len(ledger.requirements),
        "outline_mode": outline_mode,
    }


def modes_payload(
    db: Session,
    project: Project,
    ledger: FactLedger,
    package: Package,
    *,
    current_node_count: int | None = None,
) -> dict[str, Any]:
    """GET /projects/{ref}/authoring/modes 的完整响应（只读）。"""

    state = readiness(ledger, project)
    node_count = (
        current_node_count
        if current_node_count is not None
        else int(
            db.scalar(
                select(func.count())
                .select_from(OutlineNode)
                .where(OutlineNode.project_id == project.id)
            )
            or 0
        )
    )
    modes: list[dict[str, Any]] = []
    for row in AUTHORING_MODES:
        mode_id = row["id"]
        entry: dict[str, Any] = {
            "id": mode_id,
            "title": row["title"],
            "description": row["description"],
            "kind": row["kind"],
            "requires_chapters": mode_id in REQUIRES_CHAPTERS,
            "ready": state["ready"] if mode_id not in REQUIRES_CHAPTERS else False,
            "hints": [],
        }
        if mode_id in REQUIRES_CHAPTERS:
            entry["hints"].append("需要在请求体中提供自定义章节列表（custom_chapters）")
        if not state["ready"]:
            labels = "、".join(item["label"] for item in state["missing_required"][:5])
            entry["hints"].append(f"必填事实尚未齐备：{labels}" if labels else "事实台账尚不完整")
        if mode_id in {"scoring", "scoring-driven"} and state["scoring_items"] == 0:
            entry["hints"].append("尚未解析到评分项，将回退规则包骨架")
        if mode_id == "history" and not state["ready"]:
            entry["hints"].append("历史复用仅作参考，不替代事实台账")
        try:
            structure = _mode_recommended_structure(mode_id, ledger, package)
        except Exception:  # noqa: BLE001 - 结构预览失败不阻断元数据接口
            structure = []
        entry["recommended_structure"] = structure
        entry["chapter_count"] = len(structure)
        modes.append(entry)
    return {
        "project_id": project.id,
        "mode": state["outline_mode"],
        "current_chapters": node_count,
        "readiness": state,
        "scoring_item_count": state["scoring_items"],
        "modes": modes,
    }


def _trust_tier(verdict: material_policy.Verdict) -> str:
    tier = str(getattr(verdict, "tier", "") or "")
    return tier if tier in material_policy.TIERS else "title_only"


def _validity(meta: dict[str, Any], verdict: material_policy.Verdict) -> dict[str, Any]:
    valid_to = str(meta.get("valid_to") or "") or ""
    expired = bool(getattr(verdict, "expired", False))
    return {
        "valid_to": valid_to,
        "expired": expired,
        "state": "expired" if expired else ("dated" if valid_to else "undated"),
    }


def _enterprise_kb_ids_for(db: Session, user_id: str | None) -> list[str]:
    """当前用户可见的**企业**知识库 ID（成员/owner 校验后显式纳入）。

    复用 ``enterprise.assets`` 的既有权限口径：``list_enterprises`` 决定用户
    可见企业，``enterprise_kb`` 解析企业知识库容器（``create=False`` 不落库）。
    不使用全局 ID 放行，非成员永远拿不到其他企业的知识库。
    """

    if not user_id:
        return []
    ids: list[str] = []
    try:
        from ..enterprise.assets import enterprise_kb, list_enterprises

        for enterprise in list_enterprises(db, {"id": str(user_id)}):
            kb = enterprise_kb(db, enterprise, create=False)
            if kb is not None and kb.enabled:
                ids.append(kb.id)
    except Exception:  # noqa: BLE001 - 企业库不可用时只保留共享与个人库
        return ids
    return ids


def history_references(
    db: Session,
    project: Project,
    ledger: FactLedger,
    *,
    user_id: str | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """历史复用推荐：从企业授权知识库检索，逐条带溯源与可信度。

    只调用既有 ``knowledge.search``（带项目/标段作用域、企业库显式授权）+
    ``rerank_hybrid``（已在 search 内）与 ``material_policy.passage_verdicts``；
    不新建检索链路、不写库。返回的每条包含来源/范围/可信度/有效期/引用位置，
    供前端展示与审计；这些内容只是未核实参考，绝不并入事实台账。
    """

    query_parts = [
        ledger.value("project.name"),
        ledger.value("project.content"),
        " ".join(item.name for item in ledger.scoring[:6] if item.name),
        " ".join(item.text[:60] for item in ledger.requirements[:5] if item.text),
    ]
    query = " ".join(part for part in query_parts if part).strip() or str(
        project.name or ""
    ).strip()
    package_id = str((project.meta or {}).get("package_id") or "") or None
    extra: list[str] = []
    if user_id:
        try:
            from .. import user_docs

            extra.append(user_docs.personal_kb(db, str(user_id)).id)
        except Exception as exc:  # noqa: BLE001 - 个人库不可用不阻断推荐
            logging.getLogger(__name__).debug("解析个人知识库失败", exc_info=exc)
        extra.extend(_enterprise_kb_ids_for(db, user_id))
    cap = max(1, min(20, int(limit or 8)))

    def _search(search_query: str):
        try:
            return knowledge.search(
                db,
                search_query,
                limit=cap,
                extra_kb_ids=extra or None,
                project_id=project.id,
                package_id=package_id,
                with_diagnostics=True,
            )
        except Exception:  # noqa: BLE001 - 检索失败返回空推荐，不伪造引用
            return []

    found = _search(query)
    passages = list(found)
    if not passages:
        # 第一轮检索词太窄（项目名/需求与历史资料字面不重叠）时，用行业包关键词
        # 做第二轮兜底；仍只搜同一批授权库，检索不到就返回空推荐，绝不编造。
        try:
            package = load_package(str(project.package or ""))
            keywords_query = " ".join(package.keywords()[:8]).strip()
        except Exception:  # noqa: BLE001 - 规则包缺失时不做第二轮
            keywords_query = ""
        if keywords_query and keywords_query != query:
            passages = list(_search(keywords_query))
    if not passages:
        return []
    verdicts = material_policy.passage_verdicts(db, passages)
    references: list[dict[str, Any]] = []
    for passage, verdict in zip(passages, verdicts, strict=True):
        meta, _ = material_policy.passage_verdict(db, passage)
        document = None
        if passage.document_id:
            document = db.get(KbDocument, passage.document_id)
        review_status = getattr(document, "review_status", None) if document else None
        kind = str(getattr(document, "kind", "") or meta.get("kind") or "other")
        references.append(
            {
                "id": passage.chunk_id or passage.document_id or "",
                "chunk_id": passage.chunk_id or "",
                "document_id": passage.document_id or "",
                "kb_id": passage.kb_id or "",
                "kb": passage.kb or "",
                "source": passage.source or "",
                "title": str(meta.get("title") or passage.heading or passage.source or ""),
                "heading": passage.heading or "",
                "snippet": str(passage.text or "")[:300],
                "kind": kind,
                "scope": {
                    "project_id": project.id,
                    "package_id": package_id or "",
                    "document_id": passage.document_id or "",
                    "source": passage.source or "",
                },
                "score": float(passage.score or 0.0),
                "rerank_score": passage.rerank_score,
                "trust_tier": _trust_tier(verdict),
                "degraded": bool(getattr(verdict, "downgraded", False)),
                "credibility": {
                    "tier": _trust_tier(verdict),
                    "ok": bool(getattr(verdict, "ok", False)),
                    "reason": str(getattr(verdict, "reason", "") or ""),
                    "review_status": review_status or "legacy",
                },
                "validity": _validity(meta, verdict),
                "citation": {
                    "trace": knowledge.trace_label(passage),
                    "page": passage.page or 0,
                    "chunk_index": passage.chunk_index,
                    "heading": passage.heading or "",
                },
                "reference_only": True,
            }
        )
    return references
