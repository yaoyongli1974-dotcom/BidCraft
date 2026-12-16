"""v0.35.0 P1-03：企业知识资产智能推荐（只读、带溯源、绝不自动晋升为事实）。

复用既有检索与可信度分级，不新建检索链路：

* 召回：``knowledge.search_local``（带 ``KbDocument`` 生命周期门禁）只搜索**当前企业
  自己的知识库**（``enterprise_kb_ids`` / ``accessible_enterprise_ids`` 显式限定），
  跨企业绝不串库；
* 排序：``knowledge.rerank_hybrid``（RRF 融合价）；
* 可信度：``material_policy.passage_verdict`` 的 ``tier`` / ``ok`` / ``reason``；
* 有效期：``knowledge_assets.lifecycle_state`` 与 ``valid_to`` 实时计算
  （``expired`` 不落库，过期资产不进入推荐为「有效」）。

四类推荐目标共用同一 payload 结构（见 :data:`RECOMMENDATION_FIELDS`）：

- ``scoring``：按评分项（``ScoringItem``）推荐匹配资产；
- ``chapter``：按章节标题/意图（``OutlineNode`` 或自由 q）推荐可参考资产；
- ``equipment``：按设备/技术参数（自由 q 或设备清单）推荐设备参数资产；
- ``case``：按项目类型（项目名 / ``project.package`` / 历史业绩）推荐工程项目案例。

推荐只作「带溯源的参考」：``reference_only=True``，不会写 ``Fact``、不会改资产审核
状态、不会把未审核资产当作企业正式事实。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock, knowledge, knowledge_assets, material_policy
from ..models import KbDocument, KnowledgeBase, OutlineNode, Project, ScoringItem
from . import assets

#: 推荐目标（对外 id 与中文名）。
TARGETS: dict[str, str] = {
    "scoring": "按评分项推荐",
    "chapter": "按章节推荐",
    "equipment": "按设备技术参数推荐",
    "case": "按项目类型推荐",
}

#: 推荐条目的固定字段集合（每条恰好这些键，便于契约测试）。
RECOMMENDATION_FIELDS = frozenset(
    {
        "id",
        "document_id",
        "kb_id",
        "enterprise_id",
        "source",
        "title",
        "snippet",
        "asset_type",
        "asset_type_label",
        "kind",
        "applicable_scope",
        "industry",
        "source_scope",
        "score",
        "rerank_score",
        "credibility",
        "trust_tier",
        "valid_to",
        "expired",
        "lifecycle_state",
        "lifecycle_label",
        "review_status",
        "citation",
        "reference_only",
    }
)

#: 资产分类 → 推荐目标适用范围（哪些目标会倾向这类资产，仅作加分提示）。
_TARGET_ASSET_TYPES: dict[str, tuple[str, ...]] = {
    "scoring": (
        "technical_proposal",
        "construction_plan",
        "service_commitment",
        "after_sales",
        "quality_management",
    ),
    "chapter": tuple(knowledge_assets.ASSET_TYPES.keys()),
    "equipment": ("equipment_spec",),
    "case": ("project_case",),
}


def _today(today: date | datetime | None = None) -> date:
    if today is None:
        return clock.today()
    if isinstance(today, datetime):
        return today.date()
    return today


def _scope_kb_ids(db: Session, enterprise_ids: list[str]) -> list[str]:
    """当前企业（及用户可访问企业）的知识库 ID；不含任何其他企业的库。"""

    allowed = {str(item) for item in enterprise_ids if item}
    if not allowed:
        return []
    rows = list(db.scalars(select(KnowledgeBase).where(KnowledgeBase.enabled.is_(True))))
    return [
        row.id
        for row in rows
        if str((row.options or {}).get("enterprise_id") or "") in allowed
    ]


def _credibility(verdict) -> dict[str, Any]:
    tier = str(getattr(verdict, "tier", "") or "")
    if tier not in material_policy.TIERS:
        tier = "title_only"
    return {
        "tier": tier,
        "ok": bool(getattr(verdict, "ok", False)),
        "reason": str(getattr(verdict, "reason", "") or ""),
        "downgraded": bool(getattr(verdict, "downgraded", False)),
    }


def _recommendation(
    db: Session,
    row: KbDocument | None,
    passage,
    verdict,
    *,
    enterprise_id: str,
    today: date,
) -> dict[str, Any]:
    """把一条真实 passage 与其所属文档拍平成固定契约的推荐条目。"""

    meta = {}
    if row is not None:
        meta = knowledge_assets.asset_payload(row, db, today=today)
    asset_type = knowledge_assets.asset_type_of(row) if row is not None else ""
    lifecycle = knowledge_assets.lifecycle_state(row, today=today) if row is not None else ""
    valid_to = knowledge_assets._effective_valid_to(row) if row is not None else None
    expired = bool(knowledge_assets.is_expired(row, today=today)) if row is not None else False
    scope_text = (
        str(meta.get("applicable_scope") or "")
        or str(meta.get("industry") or "")
        or str(passage.kb or "")
    )
    credibility = _credibility(verdict)
    return {
        "id": passage.chunk_id or passage.document_id or "",
        "document_id": passage.document_id or "",
        "kb_id": passage.kb_id or "",
        "enterprise_id": enterprise_id,
        "source": passage.source or "",
        "title": str(
            (meta.get("fields") or {}).get("title")
            if isinstance(meta.get("fields"), dict)
            else ""
        )
        or passage.heading
        or passage.source
        or "",
        "snippet": str(passage.text or "")[:300],
        "asset_type": asset_type,
        "asset_type_label": knowledge_assets.ASSET_TYPES.get(asset_type, ""),
        "kind": str(getattr(row, "kind", "") or "other") if row is not None else "other",
        "applicable_scope": str(meta.get("applicable_scope") or ""),
        "industry": str(meta.get("industry") or ""),
        "source_scope": scope_text,
        "score": float(getattr(passage, "score", 0.0) or 0.0),
        "rerank_score": getattr(passage, "rerank_score", None),
        "credibility": credibility,
        "trust_tier": credibility["tier"],
        "valid_to": valid_to.isoformat() if valid_to is not None else None,
        "expired": expired,
        "lifecycle_state": lifecycle,
        "lifecycle_label": knowledge_assets.STATUS_LABELS.get(lifecycle, lifecycle),
        "review_status": getattr(row, "review_status", None) if row is not None else None,
        "citation": {
            "trace": knowledge.trace_label(passage),
            "document_id": passage.document_id or "",
            "chunk_id": passage.chunk_id or "",
            "chunk_index": getattr(passage, "chunk_index", None),
            "page": passage.page or 0,
            "heading": passage.heading or "",
            "source": passage.source or "",
        },
        "reference_only": True,
    }


def _search_scope(
    db: Session,
    enterprise_id: str,
    query: str,
    *,
    limit: int,
    today: date,
    prefer_asset_types: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """在**指定企业**的知识库里检索并按可信度/有效期排序。

    过期文档（``valid_to`` 已过）**不进入推荐结果**：过期资料不得作为有效资格
    或有效参数被复用；未审核（非 published/legacy）文档由 ``search_local`` 的
    生命周期门禁拦截，草稿/待审核/已审核/已驳回/已停用一律不出现。
    """

    if not enterprise_id or not query.strip():
        return []
    kb_ids = _scope_kb_ids(db, [enterprise_id])
    if not kb_ids:
        return []
    passages = []
    for kb_id in kb_ids:
        kb = db.get(KnowledgeBase, kb_id)
        if kb is None or kb.kind != "local":
            continue
        try:
            found = knowledge.search_local(db, kb, query, max(1, int(limit)) * 4)
        except Exception:  # noqa: BLE001 - 检索失败不阻断其他企业/其他目标
            found = []
        passages.extend(found)
    if not passages:
        return []
    ranked = knowledge.rerank_hybrid(passages)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for passage in ranked:
        row = db.get(KbDocument, passage.document_id) if passage.document_id else None
        # 过期资产不作为有效推荐注入；过期由 valid_to 与当前日期实时判定。
        if row is not None and knowledge_assets.is_expired(row, today=today):
            continue
        # 未审核/已驳回资产不得升级为「正式事实」推荐：只推荐 legacy 与 published。
        if row is not None and (row.review_status or "") not in ("", "published"):
            continue
        _meta, verdict = material_policy.passage_verdict(db, passage)
        item = _recommendation(
            db, row, passage, verdict, enterprise_id=enterprise_id, today=today
        )
        key = item["citation"]["chunk_id"] or item["document_id"]
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        if prefer_asset_types and item["asset_type"] in prefer_asset_types:
            item = {**item, "score": round(min(1.0, float(item["score"]) + 0.05), 3)}
        items.append(item)
        if len(items) >= max(1, int(limit)):
            break
    return items


def _query_text(
    db: Session,
    project: Project,
    target: str,
    q: str,
) -> tuple[str, dict[str, Any]]:
    """按目标构造检索 query，返回 ``(query, context)``（context 仅作说明，不编造）。"""

    forced = str(q or "").strip()
    context: dict[str, Any] = {"target": target, "explicit_query": forced}
    if target == "scoring":
        scoring = list(
            db.scalars(
                select(ScoringItem)
                .where(ScoringItem.project_id == project.id)
                .order_by(ScoringItem.score.desc().nullslast(), ScoringItem.name)
            )
        )
        names = [
            " ".join(
                part
                for part in (
                    str(item.name or "").strip(),
                    str(item.criteria or "").strip()[:80],
                )
                if part
            )
            for item in scoring[:12]
        ]
        context["scoring_items"] = [item.id for item in scoring[:12]]
        query = forced or " ".join(part for part in names if part).strip()
    elif target == "chapter":
        query = forced
        if not query:
            node = None
            if q:
                node = db.scalar(
                    select(OutlineNode).where(
                        OutlineNode.project_id == project.id,
                        OutlineNode.id == str(q),
                    )
                )
            if node is not None:
                query = " ".join(
                    part for part in (node.heading or "", node.intent or "") if part
                ).strip()
                context["node_id"] = node.id
            else:
                nodes = list(
                    db.scalars(
                        select(OutlineNode)
                        .where(OutlineNode.project_id == project.id)
                        .order_by(OutlineNode.position, OutlineNode.id)
                        .limit(20)
                    )
                )
                context["node_ids"] = [item.id for item in nodes]
                query = " ".join(
                    part for part in (project.name or "", *[item.heading or "" for item in nodes[:8]])
                    if part
                ).strip()
    elif target == "equipment":
        query = forced
        if not query:
            query = " ".join(
                part for part in (project.name or "", "设备 参数 型号 规格") if part
            ).strip()
            context["note"] = "未提供 q，使用项目名与设备参数关键词检索"
    elif target == "case":
        package = str((project.meta or {}).get("package_id") or "") or str(
            getattr(project, "package", "") or ""
        )
        query = forced or " ".join(
            part for part in (package, project.name or "", "工程项目 案例 业绩") if part
        ).strip()
        context["package"] = getattr(project, "package", "") or ""
        context["package_id"] = package
    else:
        query = forced or project.name or ""
    context["query"] = query[:300]
    return query, context


def recommend_for_project(
    db: Session,
    user,
    project: Project,
    *,
    target: str = "scoring",
    q: str = "",
    limit: int = 8,
    today: date | datetime | None = None,
) -> dict[str, Any]:
    """项目级企业资产推荐：跨当前用户可见的企业做隔离检索，逐条带溯源。

    ``target`` ∈ ``TARGETS``；``q`` 是可选显式检索词（例如设备参数/章节标题）。
    返回 ``items`` 恰好是 :data:`RECOMMENDATION_FIELDS` 字段；``reference_only``
    恒为 True，绝不写入事实台账或修改资产审核状态。
    """

    wanted = str(target or "").strip().lower()
    if wanted not in TARGETS:
        raise ValueError(f"未知推荐目标：{target}")
    if isinstance(project, str):
        loaded = db.get(Project, project)
        if loaded is None:
            raise LookupError("项目不存在")
        project = loaded
    current = _today(today)
    enterprise_ids = assets.accessible_enterprise_ids(db, user)
    query, context = _query_text(db, project, wanted, q)
    cap = max(1, min(30, int(limit or 8)))
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    per_enterprise = max(1, cap)
    for enterprise_id in enterprise_ids:
        found = _search_scope(
            db,
            enterprise_id,
            query,
            limit=per_enterprise,
            today=current,
            prefer_asset_types=_TARGET_ASSET_TYPES.get(wanted, ()),
        )
        for item in found:
            key = (item["enterprise_id"], item["citation"]["chunk_id"] or item["document_id"])
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
    items.sort(
        key=lambda item: (
            item["expired"],
            item["trust_tier"] != "full",
            -(float(item.get("rerank_score") or 0.0)),
            -(float(item.get("score") or 0.0)),
            item["document_id"],
            item["citation"].get("chunk_id") or "",
        )
    )
    items = items[:cap]
    return {
        "project_id": project.id,
        "target": wanted,
        "target_label": TARGETS[wanted],
        "query": query[:300],
        "context": context,
        "items": items,
        "reference_only": True,
        "count": len(items),
    }


def recommend_for_enterprise(
    db: Session,
    user,
    enterprise_id: str,
    *,
    ref: str = "",
    target: str = "",
    q: str = "",
    limit: int = 8,
    today: date | datetime | None = None,
) -> dict[str, Any]:
    """企业在「某项目 ref」语境下的资产推荐（企业命名空间端点）。

    先做企业成员校验（非成员 ``LookupError`` → 404，不泄露存在性），再只在该企业
    自己的知识库内检索；``ref`` 为空时按自由检索 ``q`` 工作。
    """

    enterprise = assets.get_enterprise(db, user, enterprise_id)
    wanted = str(target or "").strip().lower()
    if wanted and wanted not in TARGETS:
        raise ValueError(f"未知推荐目标：{target}")
    query_text = str(q or "").strip()
    context: dict[str, Any] = {"enterprise_id": enterprise.id, "ref": str(ref or "")}
    if ref:
        project = None
        try:
            from ..pipeline import resolve_project

            project = resolve_project(db, ref)
        except ValueError as exc:
            raise LookupError(str(exc)) from exc
        # 项目可见性：调用方必须是项目 owner/成员或超管。
        from ..authorization import authorize_project

        authorize_project(db, project.id)
        selected = wanted or "chapter"
        query, target_context = _query_text(db, project, selected, query_text)
        context = {**context, "project_id": project.id, **target_context}
    else:
        selected = wanted or "chapter"
        query = query_text or enterprise.name or ""
        context["query"] = query[:300]
    current = _today(today)
    cap = max(1, min(30, int(limit or 8)))
    items = _search_scope(
        db,
        enterprise.id,
        query,
        limit=cap,
        today=current,
        prefer_asset_types=_TARGET_ASSET_TYPES.get(selected, ()),
    )
    return {
        "enterprise_id": enterprise.id,
        "enterprise_name": enterprise.name,
        "target": selected,
        "target_label": TARGETS[selected],
        "query": query[:300],
        "context": context,
        "items": items,
        "reference_only": True,
        "count": len(items),
    }


__all__ = [
    "RECOMMENDATION_FIELDS",
    "TARGETS",
    "recommend_for_enterprise",
    "recommend_for_project",
]
