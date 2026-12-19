"""v0.35.0 P1-03 企业知识资产生命周期：状态机 + 审计 + 10 类资产分类（真库回归）。

覆盖：

* 10 类资产分类的落库与识别（``KbDocument.kind`` + ``structured["asset_type"]``）；
* 生命周期状态：draft / 待审核 / 已审核 / 已发布 / 已停用 / 已过期；
* ``expired`` 只由 ``valid_to`` 与当前日期实时计算，不落库；
* 过期资产的跃迁约束（只能重新起草或停用，不能审批/发布）；
* 每次跃迁写 ``knowledge_asset.<target>`` 审计（同事务，可追溯）；
* 企业命名空间 lifecycle API 的权限（member 可读 / member 不可写 / 局外人 404）。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.enterprise import assets  # noqa: E402
from bidcraft.knowledge import ingest_document  # noqa: E402
from bidcraft.knowledge_assets import (  # noqa: E402
    APPROVED,
    ARCHIVED,
    ASSET_TYPES,
    DRAFT,
    EXPIRED,
    LIFECYCLE_STATES,
    PUBLISHED,
    REJECTED,
    REVIEW,
    STATES,
    VALID_TRANSITIONS,
    asset_type_of,
    declare_asset_metadata,
    is_expired,
    lifecycle_state,
    normalize_asset_type,
    propose_document_assets,
    review_asset,
)
from bidcraft.models import AuditLog, KbDocument, KnowledgeBase, User  # noqa: E402

PASSWORD = "life-pass-1"


def _db_user(db, username: str) -> User:
    """直接建一个库内用户（不经 HTTP），供真库用例使用。"""

    from bidcraft.security import hash_password

    row = User(
        username=username,
        display_name=username,
        password_hash=hash_password(PASSWORD),
        role="manager",
    )
    db.add(row)
    db.flush()
    return row


def _login(username: str, password: str = PASSWORD):
    client = TestClient(create_app())
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return client


def _make_user(admin, username: str) -> None:
    response = admin.post(
        "/admin/users",
        json={
            "username": username,
            "display_name": username,
            "password": PASSWORD,
            "role": "manager",
        },
    )
    assert response.status_code == 201, response.text


@pytest.fixture()
def team(db):
    admin = _login("admin", "test-admin")
    _make_user(admin, "life-owner")
    _make_user(admin, "life-member")
    owner = _login("life-owner")
    member = _login("life-member")
    created = owner.post("/enterprise", json={"name": "生命周期企业"}).json()
    owner.post(
        f"/enterprise/{created['id']}/members",
        json={"username": "life-member", "role": "member"},
    )
    return {"admin": admin, "owner": owner, "member": member, "enterprise": created}


def _ingest(team, source: str, content: str, **kwargs) -> str:
    response = team["owner"].post(
        f"/enterprise/{team['enterprise']['id']}/documents",
        json={"source": source, "content": content, **kwargs},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_ten_asset_types_are_declared_and_resolved(db):
    """10 类资产分类固定声明；key/中文名/既有 kind 都能规范化。"""

    assert len(ASSET_TYPES) == 10
    assert ASSET_TYPES["technical_proposal"] == "优秀技术方案"
    assert ASSET_TYPES["project_case"] == "工程项目案例"
    assert ASSET_TYPES["construction_plan"] == "施工组织方案"
    assert ASSET_TYPES["equipment_spec"] == "设备技术参数"
    assert ASSET_TYPES["enterprise_qualification"] == "企业资质"
    assert ASSET_TYPES["personnel_certificate"] == "人员证书"
    assert ASSET_TYPES["service_commitment"] == "服务承诺"
    assert ASSET_TYPES["quality_management"] == "质量管理制度"
    assert ASSET_TYPES["safety_management"] == "安全管理制度"
    assert ASSET_TYPES["after_sales"] == "售后服务方案"
    assert normalize_asset_type("优秀技术方案") == "technical_proposal"
    assert normalize_asset_type("equipment") == "equipment_spec"
    assert normalize_asset_type("nope") == ""
    with session_scope() as session:
        kb = KnowledgeBase(
            name=f"life-kb-{date.today().isoformat()}", kind="local", enabled=True
        )
        session.add(kb)
        session.flush()
        doc = KbDocument(kb_id=kb.id, source="x.md", kind="equipment", status="ready")
        session.add(doc)
        session.flush()
        assert asset_type_of(doc) == "equipment_spec"
        doc.kind = "unknown-kind"
        assert asset_type_of(doc) == ""


def test_expired_is_computed_not_stored(db):
    """``expired`` 只按 valid_to 与当前日期实时计算，绝不写库。"""

    with session_scope() as session:
        owner = _db_user(session, "life-db-owner-1")
        enterprise = assets.create_enterprise(session, {"id": owner.id}, "过期计算企业")
        kb = assets.enterprise_kb(session, enterprise, create=True)
        expired = ingest_document(
            session,
            kb,
            "过期证书.md",
            "标题：过期证书\n安全生产许可证，已于 2020-01-01 到期。",
            kind="qualification",
            valid_to="2020-01-01",
        )
        fresh = ingest_document(
            session,
            kb,
            "有效证书.md",
            "标题：有效证书\n安全生产许可证，有效期至 2030-01-01。",
            kind="qualification",
            valid_to="2030-01-01",
        )
        undated = ingest_document(
            session,
            kb,
            "无有效期方案.md",
            "标题：无有效期方案\n施工组织方案正文。",
            kind="technical",
        )
        assert expired.review_status is None  # 历史口径未变
        assert is_expired(expired, today=date(2026, 1, 1)) is True
        assert is_expired(fresh, today=date(2026, 1, 1)) is False
        assert is_expired(undated, today=date(2026, 1, 1)) is False
        # 生命周期呈现为 expired，但库里的持久化状态不变（不落库）。
        assert lifecycle_state(expired, today=date(2026, 1, 1)) == EXPIRED
        assert expired.review_status is None
        assert lifecycle_state(fresh, today=date(2026, 1, 1)) in (DRAFT, REVIEW)
        # 边界：到期当日不算过期（valid_to >= today）。
        assert is_expired(fresh, today=date(2030, 1, 1)) is False
        assert is_expired(fresh, today=date(2030, 1, 2)) is True


def test_expired_document_cannot_be_republished_directly(db):
    """过期资产的派生状态 expired：不能审批/发布，只能重新起草或停用。"""

    with session_scope() as session:
        owner = _db_user(session, "life-db-owner-2")
        enterprise = assets.create_enterprise(session, {"id": owner.id}, "过期状态机企业")
        kb = assets.enterprise_kb(session, enterprise, create=True)
        doc = ingest_document(
            session,
            kb,
            "过期再发布.md",
            "标题：过期再发布\n有效期至 2020-01-01 的资质。",
            kind="qualification",
            valid_to="2020-01-01",
        )
        doc.review_status = PUBLISHED
        doc.published_at = datetime(2020, 1, 1)
        session.flush()
        for decision in (REVIEW, APPROVED, PUBLISHED):
            with pytest.raises(ValueError, match="非法资产状态转换：expired"):
                review_asset(session, kb, doc.id, decision, "", "life-admin")
        assert doc.review_status == PUBLISHED  # 未写库
        # 过期资产只能停用或重新起草。
        result = review_asset(session, kb, doc.id, ARCHIVED, "已停用", "life-admin")
        assert result["review_status"] == ARCHIVED
        # 有效期仍然已过：生命周期呈现 expired（持久化状态是 archived）。
        assert result["lifecycle_state"] == EXPIRED
        # 续期后重新走审核：draft → review → approved → publish。
        doc.valid_to = datetime(2030, 1, 1)
        session.flush()
        assert lifecycle_state(doc) == ARCHIVED  # 持久化状态仍是 archived
        review_asset(session, kb, doc.id, DRAFT, "续期重审", "life-admin")
        for decision in (REVIEW, APPROVED, PUBLISHED):
            review_asset(session, kb, doc.id, decision, "", "life-admin")
        assert doc.review_status == PUBLISHED
        assert lifecycle_state(doc) == PUBLISHED


def test_lifecycle_transitions_and_audit(db):
    """既有状态机保持；每次成功跃迁写 knowledge_asset.<target> 审计。"""

    with session_scope() as session:
        owner = _db_user(session, "life-db-owner-3")
        enterprise = assets.create_enterprise(session, {"id": owner.id}, "审计生命周期企业")
        kb = assets.enterprise_kb(session, enterprise, create=True)
        doc = ingest_document(
            session,
            kb,
            "全流程.md",
            "标题：全流程\n有效期至 2030-06-30 的设备参数。",
            kind="equipment",
            valid_to="2030-06-30",
        )
        propose_document_assets(session, kb.id, doc.id, actor="life-admin")
        assert doc.review_status == DRAFT
        for decision in (REVIEW, APPROVED, PUBLISHED, ARCHIVED, DRAFT, REJECTED, DRAFT):
            review_asset(session, kb, doc.id, decision, "说明", "life-admin")
        assert doc.review_status == DRAFT
        actions = {
            row.action
            for row in session.query(AuditLog)
            .filter(AuditLog.action.like("knowledge_asset.%"))
            .all()
        }
        assert {
            "knowledge_asset.extract",
            "knowledge_asset.review",
            "knowledge_asset.approved",
            "knowledge_asset.published",
            "knowledge_asset.archived",
            "knowledge_asset.rejected",
        } <= actions
        detail = (
            session.query(AuditLog)
            .filter(AuditLog.action == "knowledge_asset.published")
            .order_by(AuditLog.id.desc())
            .first()
            .detail
        )
        assert detail["document_id"] == doc.id
        assert detail["kb_id"] == kb.id
        assert detail["actor"] == "life-admin"
        assert detail["from_state"] == APPROVED
        assert detail["to_state"] == PUBLISHED

    with session_scope() as session:
        # 既有状态机与派生状态并存：持久化六态不变，expired 只在生命周期里出现。
        assert STATES == {DRAFT, REVIEW, APPROVED, PUBLISHED, REJECTED, ARCHIVED}
        assert "expired" in LIFECYCLE_STATES
        assert VALID_TRANSITIONS[DRAFT] == {REVIEW, REJECTED}
        assert VALID_TRANSITIONS[APPROVED] == {PUBLISHED, REJECTED}
        assert VALID_TRANSITIONS[PUBLISHED] == {ARCHIVED}


def test_declare_metadata_records_classification(db):
    """资产分类/行业/范围登记写入 structured，不改审核状态。"""

    with session_scope() as session:
        owner = _db_user(session, "life-db-owner-4")
        enterprise = assets.create_enterprise(session, {"id": owner.id}, "分类登记企业")
        kb = assets.enterprise_kb(session, enterprise, create=True)
        doc = ingest_document(
            session,
            kb,
            "售后方案.md",
            "标题：售后服务方案\n7×24 小时响应，2 小时到场。",
            kind="other",
        )
        review_asset(session, kb, doc.id, REVIEW, "", "life-admin")
        payload = declare_asset_metadata(
            session,
            kb.id,
            doc.id,
            asset_type="售后服务方案",
            industry="智能化",
            applicable_scope="园区类项目",
            actor="life-admin",
        )
        assert payload["asset_type"] == "after_sales"
        assert payload["asset_type_label"] == "售后服务方案"
        assert payload["industry"] == "智能化"
        assert payload["applicable_scope"] == "园区类项目"
        assert doc.review_status == REVIEW  # 不改变审核状态
        # 未知分类不改写已有值。
        payload = declare_asset_metadata(
            session, kb.id, doc.id, asset_type="不存在", actor="life-admin"
        )
        assert payload["asset_type"] == "after_sales"
        actions = {
            row.action
            for row in session.query(AuditLog)
            .filter(AuditLog.action.like("knowledge_asset.%"))
            .all()
        }
        assert "knowledge_asset.metadata" in actions


def test_lifecycle_api_permissions_and_contract(db, team):
    """企业 lifecycle API：owner 可写、member 只读、局外人 404；GET 契约完整。"""

    enterprise_id = team["enterprise"]["id"]
    doc_id = _ingest(
        team,
        "api生命周期.md",
        "标题：api生命周期\n有效期至 2030-01-01 的技术方案。",
        kind="technical",
        valid_to="2030-01-01",
    )
    base = f"/enterprise/{enterprise_id}/assets/{doc_id}/lifecycle"

    got = team["owner"].get(base)
    assert got.status_code == 200, got.text
    payload = got.json()
    assert payload["document_id"] == doc_id
    assert payload["lifecycle_state"] in LIFECYCLE_STATES
    assert payload["states"] == sorted(LIFECYCLE_STATES)
    assert payload["expired"] is False
    assert set(payload["asset_types"]) == set(ASSET_TYPES)
    assert "review" in payload["allowed_next"]

    # member 只读：GET 200，POST 403。
    assert team["member"].get(base).status_code == 200
    assert (
        team["member"].post(base, json={"decision": "review"}).status_code == 403
    )

    # owner 走 lifecycle 跃迁：draft → review。
    moved = team["owner"].post(base, json={"decision": "review", "note": "提交审核"})
    assert moved.status_code == 200, moved.text
    body = moved.json()
    assert body["lifecycle_state"] == REVIEW
    assert body["review_status"] == REVIEW
    assert body["asset"]["reviewed_by"] == "life-owner"

    # 非法跃迁 400（review → publish 不允许，必须经 approved）。
    illegal = team["owner"].post(
        f"/enterprise/{enterprise_id}/assets/{doc_id}/lifecycle",
        json={"decision": "publish"},
    )
    assert illegal.status_code == 400, illegal.text
    approved = team["owner"].post(
        f"/enterprise/{enterprise_id}/assets/{doc_id}/lifecycle",
        json={"decision": "approve"},
    )
    assert approved.status_code == 200, approved.text
    published = team["owner"].post(
        f"/enterprise/{enterprise_id}/assets/{doc_id}/lifecycle",
        json={"decision": "publish"},
    )
    assert published.status_code == 200, published.text
    again = team["owner"].post(
        f"/enterprise/{enterprise_id}/assets/{doc_id}/lifecycle",
        json={"decision": "publish"},
    )
    assert again.status_code == 400, again.text  # published -> publish 非法

    # 局外人 404，不泄露存在性。
    _make_user(team["admin"], "life-outsider")
    outsider_client = _login("life-outsider")
    assert outsider_client.get(base).status_code == 404
    assert outsider_client.post(base, json={"decision": "review"}).status_code == 404

    # metadata 端点（additive）：登记 10 类资产分类。
    meta = team["owner"].post(
        f"/enterprise/{enterprise_id}/assets/{doc_id}/metadata",
        json={"asset_type": "优秀技术方案", "industry": "智能化", "applicable_scope": "园区"},
    )
    assert meta.status_code == 200, meta.text
    body = meta.json()
    assert body["asset_type"] == "technical_proposal"
    assert body["asset_type_label"] == "优秀技术方案"
    assert team["member"].post(
        f"/enterprise/{enterprise_id}/assets/{doc_id}/metadata",
        json={"asset_type": "技术方案"},
    ).status_code == 403


def test_admin_lifecycle_endpoints_parity(db):
    """admin 命名空间的 metadata / lifecycle 端点语义一致（超管可用）。"""

    admin = _login("admin", "test-admin")
    created = admin.post(
        "/admin/kbs",
        json={"name": f"life-admin-{date.today().isoformat()}", "kind": "local", "provider": "local"},
    )
    assert created.status_code == 201, created.text
    kb_id = created.json()["id"]
    with session_scope() as session:
        from bidcraft.knowledge import ingest_document
        from bidcraft.models import KnowledgeBase as _KB

        kb = session.get(_KB, kb_id)
        doc = ingest_document(
            session,
            kb,
            "管理端方案.md",
            "标题：管理端方案\n有效期至 2030-01-01。",
            kind="technical",
            valid_to="2030-01-01",
        )
        doc_id = doc.id

    lifecycle = admin.get(f"/admin/kbs/{kb_id}/assets/{doc_id}/lifecycle")
    assert lifecycle.status_code == 200, lifecycle.text
    assert lifecycle.json()["lifecycle_state"] in LIFECYCLE_STATES

    meta = admin.post(
        f"/admin/kbs/{kb_id}/assets/{doc_id}/metadata",
        json={"asset_type": "设备技术参数"},
    )
    assert meta.status_code == 200, meta.text
    assert meta.json()["asset_type"] == "equipment_spec"

    moved = admin.post(
        f"/admin/kbs/{kb_id}/assets/{doc_id}/lifecycle",
        json={"decision": "review"},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["review_status"] == REVIEW
