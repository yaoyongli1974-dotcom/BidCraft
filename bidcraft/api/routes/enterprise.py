"""API routes: /enterprise（对标易标第二批 v0.25.0）。

企业容器、成员、企业文档与企业资产匹配。权限全部在后端 Service 层判定：
owner 才能管理成员 / 入库文档 / 删除文档；member 只读。全局 viewer 的写操作
由认证中间件统一拦截（403）。
"""

import sys

from fastapi import APIRouter

_core = sys.modules['bidcraft.api.app']  # noqa: F841 运行期查找，保持 monkeypatch 生效

from ...enterprise import assets, matching, recommendations  # noqa: E402
from ...knowledge import (  # noqa: E402
    KnowledgeError,
    delete_document,
    document_payload,
    ingest_document,
    list_documents,
)
from ...models import User  # noqa: E402
from ..schemas import (  # noqa: E402
    EnterpriseCreate,
    EnterpriseMatchRequest,
    EnterpriseMemberAdd,
    EnterpriseRecommendRequest,
    KbAssetMetadata,
    KbAssetReview,
    KbDocumentIngest,
    KbDuplicateGroupResolve,
)
from ..shared import (  # noqa: E402
    Any,
    HTTPException,
    _project,
    audit,
    billing_user,
    knowledge_assets,
    select,
    session_scope,
)

router = APIRouter()


def _forbidden(exc: Exception) -> HTTPException:
    return HTTPException(status_code=403, detail=str(exc) or "无权执行此操作")


def _enterprise_document(db, kb, document_id: str):
    """按 KB 归属取文档；不存在或不属于该企业 KB → 404，不泄露其他企业资产。"""

    from ...models import KbDocument

    row = db.get(KbDocument, str(document_id or ""))
    if row is None or row.kb_id != kb.id:
        raise HTTPException(status_code=404, detail="文档不存在")
    return row


@router.post("/enterprise", status_code=201)
def enterprise_create(payload: EnterpriseCreate) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = assets.create_enterprise(db, user, payload.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return assets.enterprise_payload(db, row, user)


@router.get("/enterprise")
def enterprise_list() -> list[dict[str, Any]]:
    with session_scope() as db:
        user = billing_user(db)
        return [
            assets.enterprise_payload(db, row, user)
            for row in assets.list_enterprises(db, user)
        ]


@router.post("/enterprise/{enterprise_id}/members", status_code=201)
def enterprise_member_add(
    enterprise_id: str, payload: EnterpriseMemberAdd
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = assets.add_member(
                db, user, enterprise_id, payload.username, payload.role
            )
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = db.get(User, row.user_id)
        return assets.member_payload(row, target)


@router.get("/enterprise/{enterprise_id}/members")
def enterprise_member_list(enterprise_id: str) -> list[dict[str, Any]]:
    with session_scope() as db:
        user = billing_user(db)
        rows = assets.list_members(db, user, enterprise_id)
        user_ids = {row.user_id for row in rows}
        users = {
            item.id: item
            for item in db.scalars(select(User).where(User.id.in_(user_ids)))
        }
        return [assets.member_payload(row, users.get(row.user_id)) for row in rows]


@router.delete("/enterprise/{enterprise_id}/members/{user_id}")
def enterprise_member_remove(
    enterprise_id: str, user_id: str
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            assets.remove_member(db, user, enterprise_id, user_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"deleted": True, "user_id": user_id}


@router.get("/enterprise/{enterprise_id}/documents")
def enterprise_document_list(enterprise_id: str) -> list[dict[str, Any]]:
    with session_scope() as db:
        user = billing_user(db)
        enterprise = assets.get_enterprise(db, user, enterprise_id)
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            return []
        return [document_payload(row) for row in list_documents(db, kb)]


@router.post("/enterprise/{enterprise_id}/documents", status_code=201)
def enterprise_document_ingest(
    enterprise_id: str, payload: KbDocumentIngest
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=True)
        try:
            row = ingest_document(
                db,
                kb,
                payload.source,
                payload.content,
                kind=payload.kind,
                tags=payload.tags,
                valid_to=payload.valid_to,
            )
        except (KnowledgeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "enterprise.document_ingest",
            {
                "enterprise_id": enterprise.id,
                "document_id": row.id,
                "source": row.source,
                "sha256": row.sha256,
            },
        )
        return document_payload(row)


@router.delete("/enterprise/{enterprise_id}/documents/{document_id}")
def enterprise_document_delete(
    enterprise_id: str, document_id: str
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        row = delete_document(db, kb, document_id)
        audit(
            db,
            None,
            "enterprise.document_delete",
            {"enterprise_id": enterprise.id, "document_id": row.id, "source": row.source},
        )
        return {"deleted": True, "id": row.id}


# --- v0.32 Phase 2：知识资产引擎 -------------------------------------------
# 查重（静态）路由必须先于 /assets/{document_id} 动态路由注册，避免
# "duplicates" 被当成 document_id 捕获。KB 一律由企业容器解析，绝不信任调用方
# 传入的 kb_id。
@router.get("/enterprise/{enterprise_id}/assets")
def enterprise_asset_list(enterprise_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        enterprise = assets.get_enterprise(db, user, enterprise_id)
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            return {"items": []}
        return {
            "items": [
                knowledge_assets.asset_payload(doc, db)
                for doc in list_documents(db, kb)
            ]
        }


@router.get("/enterprise/{enterprise_id}/assets/duplicates")
def enterprise_asset_duplicates(enterprise_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        enterprise = assets.get_enterprise(db, user, enterprise_id)
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            return {"items": []}
        try:
            items = knowledge_assets.find_duplicate_candidates(db, kb.id)
        except (ValueError, KnowledgeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"items": items}


@router.post("/enterprise/{enterprise_id}/assets/duplicates/{group_id}/resolve")
def enterprise_asset_duplicate_resolve(
    enterprise_id: str, group_id: str, payload: KbDuplicateGroupResolve
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            result = knowledge_assets.resolve_duplicate_group(
                db, kb.id, group_id, payload.decision, payload.note, user.username
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, KnowledgeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "enterprise.duplicate_resolve",
            {
                "enterprise_id": enterprise.id,
                "kb_id": kb.id,
                "group_id": group_id,
                "decision": payload.decision,
                "actor": user.username,
            },
        )
        return result


@router.post("/enterprise/{enterprise_id}/assets/{document_id}/extract")
def enterprise_asset_extract(
    enterprise_id: str, document_id: str
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            payload = knowledge_assets.propose_document_assets(db, kb.id, document_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, KnowledgeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "enterprise.document_extract",
            {
                "enterprise_id": enterprise.id,
                "kb_id": kb.id,
                "document_id": document_id,
                "actor": user.username,
            },
        )
        return payload


@router.post("/enterprise/{enterprise_id}/assets/{document_id}/review")
def enterprise_asset_review(
    enterprise_id: str, document_id: str, payload: KbAssetReview
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            result = knowledge_assets.review_asset(
                db, kb, document_id, payload.decision, payload.note, user.username
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, KnowledgeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "enterprise.document_review",
            {
                "enterprise_id": enterprise.id,
                "kb_id": kb.id,
                "document_id": document_id,
                "decision": payload.decision,
                "actor": user.username,
            },
        )
        return result


# --- v0.35.0 P1-03：资产生命周期与智能推荐 -----------------------------------
@router.post("/enterprise/{enterprise_id}/assets/{document_id}/metadata")
def enterprise_asset_metadata(
    enterprise_id: str, document_id: str, payload: KbAssetMetadata
) -> dict[str, Any]:
    """登记 10 类资产分类 / 适用行业 / 适用范围（owner-only，不改审核状态）。"""

    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            result = knowledge_assets.declare_asset_metadata(
                db,
                kb.id,
                document_id,
                asset_type=payload.asset_type,
                industry=payload.industry,
                applicable_scope=payload.applicable_scope,
                actor=user.username,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, KnowledgeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "enterprise.asset_metadata",
            {
                "enterprise_id": enterprise.id,
                "kb_id": kb.id,
                "document_id": document_id,
                "asset_type": result.get("asset_type") or "",
                "actor": user.username,
            },
        )
        return result


@router.get("/enterprise/{enterprise_id}/assets/{document_id}/lifecycle")
def enterprise_asset_lifecycle(enterprise_id: str, document_id: str) -> dict[str, Any]:
    """单个资产的生命周期视图：状态机、跃迁表与实时过期判定（member 可读）。"""

    with session_scope() as db:
        user = billing_user(db)
        enterprise = assets.get_enterprise(db, user, enterprise_id)
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        row = _enterprise_document(db, kb, document_id)
        payload = knowledge_assets.asset_payload(row, db, enterprise_id=enterprise.id)
        current_state = knowledge_assets.lifecycle_state(row)
        return {
            "enterprise_id": enterprise.id,
            "kb_id": kb.id,
            "document_id": row.id,
            "asset": payload,
            "lifecycle_state": current_state,
            "lifecycle_label": knowledge_assets.STATUS_LABELS.get(
                current_state, current_state
            ),
            "expired": knowledge_assets.is_expired(row),
            "states": sorted(knowledge_assets.LIFECYCLE_STATES),
            "state_labels": dict(knowledge_assets.STATUS_LABELS),
            "transitions": {
                state: sorted(targets)
                for state, targets in knowledge_assets.VALID_TRANSITIONS.items()
            },
            "allowed_next": sorted(
                knowledge_assets.VALID_TRANSITIONS.get(current_state, frozenset())
            ),
            "asset_types": dict(knowledge_assets.ASSET_TYPES),
        }


@router.post("/enterprise/{enterprise_id}/assets/{document_id}/lifecycle")
def enterprise_asset_lifecycle_transition(
    enterprise_id: str, document_id: str, payload: KbAssetReview
) -> dict[str, Any]:
    """生命周期跃迁（与 /review 同一状态机，additive 入口；owner-only）。

    过期资产的实时派生状态为 expired，只能重新起草（reopen）或停用（archive）；
    非法跃迁 400 且不落库。跃迁与审计（``knowledge_asset.<target>``）同事务。
    """

    with session_scope() as db:
        user = billing_user(db)
        try:
            enterprise = assets.get_owned_enterprise(db, user, enterprise_id)
        except assets.EnterprisePermissionError as exc:
            raise _forbidden(exc) from exc
        kb = assets.enterprise_kb(db, enterprise, create=False)
        if kb is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            result = knowledge_assets.review_asset(
                db, kb, document_id, payload.decision, payload.note, user.username
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, KnowledgeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "enterprise.asset_lifecycle",
            {
                "enterprise_id": enterprise.id,
                "kb_id": kb.id,
                "document_id": document_id,
                "decision": payload.decision,
                "actor": user.username,
            },
        )
        return {
            "enterprise_id": enterprise.id,
            "document_id": result["document_id"],
            "lifecycle_state": result["lifecycle_state"],
            "lifecycle_label": result["lifecycle_label"],
            "review_status": result["review_status"],
            "expired": result["expired"],
            "asset": result,
        }


@router.get("/enterprise/{enterprise_id}/assets/recommendations")
def enterprise_asset_recommendations(
    enterprise_id: str,
    ref: str = "",
    target: str = "chapter",
    q: str = "",
    limit: int = 8,
) -> dict[str, Any]:
    """企业知识资产智能推荐（带溯源/可信度/有效期；只作参考不写入事实）。"""

    with session_scope() as db:
        user = billing_user(db)
        try:
            return recommendations.recommend_for_enterprise(
                db,
                user,
                enterprise_id,
                ref=ref,
                target=target,
                q=q,
                limit=limit,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/enterprise/{enterprise_id}/assets/recommendations")
def enterprise_asset_recommendations_post(
    enterprise_id: str, payload: EnterpriseRecommendRequest
) -> dict[str, Any]:
    """POST 版本：前端可传较长 q / 显式 ref；语义与 GET 一致。"""

    with session_scope() as db:
        user = billing_user(db)
        try:
            return recommendations.recommend_for_enterprise(
                db,
                user,
                enterprise_id,
                ref=payload.ref,
                target=payload.target,
                q=payload.q,
                limit=payload.limit,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/projects/{ref}/enterprise/match")
def project_enterprise_match(
    ref: str, payload: EnterpriseMatchRequest
) -> dict[str, Any]:
    with session_scope() as db:
        project, _role = _project(db, ref)
        user = billing_user(db)
        try:
            result = matching.match_any(
                db,
                user,
                payload.requirement,
                kind=payload.kind,
                enterprise_ids=assets.accessible_enterprise_ids(db, user),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"project_id": project.id, **result}


@router.get("/projects/{ref}/enterprise/package")
def project_enterprise_package(ref: str) -> dict[str, Any]:
    with session_scope() as db:
        project, _role = _project(db, ref)
        user = billing_user(db)
        return matching.build_project_asset_package(db, user, project)


@router.get("/projects/{ref}/enterprise/recommendations")
def project_enterprise_recommendations(
    ref: str,
    target: str = "scoring",
    q: str = "",
    limit: int = 8,
) -> dict[str, Any]:
    """项目视角的企业资产推荐：scoring|chapter|equipment|case，逐条带溯源。"""

    cap = max(1, min(30, int(limit or 8)))
    with session_scope() as db:
        project, _role = _project(db, ref)
        user = billing_user(db)
        try:
            result = recommendations.recommend_for_project(
                db, user, project, target=target, q=q, limit=cap
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            project.id,
            "enterprise.recommendations",
            {
                "target": result["target"],
                "q": (q or "")[:200],
                "limit": cap,
                "count": result["count"],
            },
        )
        return result
