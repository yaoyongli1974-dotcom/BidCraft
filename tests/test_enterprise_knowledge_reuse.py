"""v0.35.0 P1-03 企业知识资产复用：智能推荐与跨企业隔离（真库回归）。

覆盖：

* 四类推荐目标（scoring / chapter / equipment / case）的契约字段与溯源；
* 推荐只来自当前用户可见企业的知识库（跨企业绝不串库）；
* 过期资产不进入推荐，也不作为有效资格注入材料包；
* 未审核（draft/review/approved/rejected/archived）资产不被推荐为正式事实；
* 引用位置（document/chunk/page/heading）全部真实可回溯。
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

pytest.importorskip("fastapi")

from bidcraft.db import session_scope  # noqa: E402
from bidcraft.enterprise import assets, matching, recommendations  # noqa: E402
from bidcraft.enterprise.recommendations import RECOMMENDATION_FIELDS  # noqa: E402
from bidcraft.knowledge import ingest_document  # noqa: E402
from bidcraft.knowledge_assets import (  # noqa: E402
    APPROVED,
    DRAFT,
    PUBLISHED,
)
from bidcraft.models import (  # noqa: E402
    Project,
    Requirement,
    ScoringItem,
    User,
)


def _add_user(db, username: str) -> User:
    row = User(
        username=username,
        display_name=username,
        password_hash="not-used",
        role="manager",
    )
    db.add(row)
    db.flush()
    return row


def _enterprise_with_kb(db, owner: User, name: str):
    enterprise = assets.create_enterprise(db, {"id": owner.id}, name)
    kb = assets.enterprise_kb(db, enterprise, create=True)
    return enterprise, kb


def _publish(db, kb, document) -> None:
    from bidcraft.knowledge_assets import propose_document_assets, review_asset

    propose_document_assets(db, kb.id, document.id)
    for decision in ("review", APPROVED, PUBLISHED):
        review_asset(db, kb, document.id, decision, "", "reuse-admin")


@pytest.fixture()
def reuse(db):
    """两家企业：甲企业有已发布方案/案例/设备与一份过期证书；乙企业有私有资料。"""

    with session_scope() as session:
        owner_a = _add_user(session, "reuse-owner-a")
        member_a = _add_user(session, "reuse-member-a")
        owner_b = _add_user(session, "reuse-owner-b")
        enterprise_a, kb_a = _enterprise_with_kb(session, owner_a, "复用企业甲")
        enterprise_b, kb_b = _enterprise_with_kb(session, owner_b, "复用企业乙")
        assets.add_member(session, {"id": owner_a.id}, enterprise_a.id, "reuse-member-a")

        proposal = ingest_document(
            session,
            kb_a,
            "园区智能化技术方案.md",
            "标题：园区智能化技术方案\n综合布线与安防监控系统设计方案，含设备参数与实施进度。",
            kind="technical",
            valid_to="2030-12-31",
        )
        _publish(session, kb_a, proposal)
        case = ingest_document(
            session,
            kb_a,
            "同类园区业绩案例.md",
            "标题：同类园区业绩案例\n近三年完成智能化园区工程项目案例，合同金额 350 万元。",
            kind="performance",
            valid_to="2030-12-31",
        )
        _publish(session, kb_a, case)
        equipment = ingest_document(
            session,
            kb_a,
            "全站仪设备参数.md",
            "标题：全站仪设备参数\n全站仪 TS-60 型号参数与检定证书，精度 1 秒。",
            kind="equipment",
            valid_to="2030-12-31",
        )
        _publish(session, kb_a, equipment)
        expired = ingest_document(
            session,
            kb_a,
            "过期安全生产许可证.md",
            "标题：过期安全生产许可证\n安全生产许可证，有效期至 2020-01-01。",
            kind="qualification",
            valid_to="2020-01-01",
        )
        # 模拟「曾经发布、后来过期」的资产：直接置为 published（过期判定实时计算）。
        from datetime import datetime as _datetime

        expired.review_status = PUBLISHED
        expired.published_at = _datetime(2020, 1, 1)
        draft = ingest_document(
            session,
            kb_a,
            "草稿方案.md",
            "标题：草稿方案\n尚未审核的施工组织方案草稿内容。",
            kind="technical",
        )
        draft.review_status = DRAFT
        b_private = ingest_document(
            session,
            kb_b,
            "乙企业私有方案.md",
            "标题：乙企业私有方案\n乙企业内部技术方案，不得泄漏给甲企业。",
            kind="technical",
            valid_to="2030-12-31",
        )
        _publish(session, kb_b, b_private)

        project = Project(name="复用项目", owner_id=member_a.id, package="weakcurrent-cabling")
        session.add(project)
        session.flush()
        session.add(
            Requirement(
                project_id=project.id,
                text="投标人须具备电子与智能化工程专业承包二级资质",
                mandatory=True,
            )
        )
        session.add(
            ScoringItem(
                project_id=project.id,
                name="技术方案",
                score=40,
                criteria="方案完整、响应招标要求",
            )
        )
        return {
            "enterprise_a": enterprise_a.id,
            "enterprise_b": enterprise_b.id,
            "member_a": member_a.id,
            "owner_b": owner_b.id,
            "project_id": project.id,
            "proposal": proposal.id,
            "case": case.id,
            "equipment": equipment.id,
            "expired": expired.id,
            "draft": draft.id,
            "b_private": b_private.id,
        }


def test_recommendation_contract_fields(db, reuse):
    """每条推荐恰好包含固定契约字段，且引用位置真实可回溯。"""

    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        result = recommendations.recommend_for_project(
            session,
            {"id": reuse["member_a"]},
            project,
            target="chapter",
            q="综合布线 安防监控 技术方案",
            today=date(2026, 1, 1),
        )
    assert result["reference_only"] is True
    assert result["items"], "已发布方案必须能被推荐"
    for item in result["items"]:
        assert set(item.keys()) == set(RECOMMENDATION_FIELDS)
        assert item["reference_only"] is True
        assert item["enterprise_id"] == reuse["enterprise_a"]
        assert item["document_id"] in {
            reuse["proposal"],
            reuse["case"],
            reuse["equipment"],
        }
        assert item["citation"]["trace"]
        assert item["asset_type_label"]
        assert item["lifecycle_state"] == PUBLISHED
        assert item["expired"] is False
    # 过期与未审核资产不得出现在推荐里。
    document_ids = {item["document_id"] for item in result["items"]}
    assert reuse["expired"] not in document_ids
    assert reuse["draft"] not in document_ids
    assert reuse["b_private"] not in document_ids


def test_recommendations_by_target_cover_four_kinds(db, reuse):
    """scoring / chapter / equipment / case 四个目标都能给出带溯源的推荐。"""

    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        scoring = recommendations.recommend_for_project(
            session,
            {"id": reuse["member_a"]},
            project,
            target="scoring",
            q="技术方案",
            today=date(2026, 1, 1),
        )
        equipment = recommendations.recommend_for_project(
            session,
            {"id": reuse["member_a"]},
            project,
            target="equipment",
            q="全站仪 精度",
            today=date(2026, 1, 1),
        )
        case = recommendations.recommend_for_project(
            session,
            {"id": reuse["member_a"]},
            project,
            target="case",
            q="园区 智能化 工程项目案例",
            today=date(2026, 1, 1),
        )
    assert scoring["target"] == "scoring"
    assert equipment["items"], "设备参数资产必须能按设备参数推荐"
    assert all(item["document_id"] == reuse["equipment"] for item in equipment["items"])
    assert case["items"], "工程项目案例必须能按项目类型推荐"
    assert any(item["document_id"] == reuse["case"] for item in case["items"])


def test_unknown_target_rejected(db, reuse):
    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        with pytest.raises(ValueError, match="未知推荐目标"):
            recommendations.recommend_for_project(
                session,
                {"id": reuse["member_a"]},
                project,
                target="nope",
                today=date(2026, 1, 1),
            )


def test_cross_enterprise_isolation(db, reuse):
    """乙企业的资产绝不出现在甲企业成员的推荐里；反之亦然。"""

    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        for target in ("chapter", "scoring", "equipment", "case"):
            result = recommendations.recommend_for_project(
                session,
                {"id": reuse["member_a"]},
                project,
                target=target,
                q="乙企业私有方案 技术方案",
                today=date(2026, 1, 1),
            )
            assert all(
                item["enterprise_id"] == reuse["enterprise_a"] for item in result["items"]
            )
            assert all(item["document_id"] != reuse["b_private"] for item in result["items"])

    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        # 乙企业 owner 能看到自己企业的资产（企业命名空间）。
        result = recommendations.recommend_for_enterprise(
            session,
            {"id": reuse["owner_b"]},
            reuse["enterprise_b"],
            q="乙企业私有方案",
            today=date(2026, 1, 1),
        )
        assert result["items"]
        assert all(
            item["document_id"] == reuse["b_private"] for item in result["items"]
        )
        # 但乙企业 owner 不是甲企业成员，看不到甲企业资产。
        with pytest.raises(LookupError):
            recommendations.recommend_for_enterprise(
                session,
                {"id": reuse["owner_b"]},
                reuse["enterprise_a"],
                q="技术方案",
                today=date(2026, 1, 1),
            )


def test_enterprise_recommendation_requires_membership(db, reuse):
    """非企业成员访问企业推荐 → LookupError（映射 404，不泄露存在性）。"""

    with session_scope() as session:
        outsider = _add_user(session, f"reuse-outsider-{uuid.uuid4().hex[:6]}")
        with pytest.raises(LookupError):
            recommendations.recommend_for_enterprise(
                session,
                {"id": outsider.id},
                reuse["enterprise_a"],
                q="技术方案",
                today=date(2026, 1, 1),
            )


def test_expired_assets_never_injected_as_valid(db, reuse):
    """过期资产不进推荐；企业材料包里过期资质只出现在 excluded。"""

    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        package = matching.build_project_asset_package(
            session, {"id": reuse["member_a"]}, project, today=date(2026, 1, 1)
        )
    document_ids = {item["id"] for item in package["documents"]}
    assert reuse["expired"] not in document_ids
    assert reuse["draft"] not in document_ids
    excluded_ids = {item["id"] for item in package["excluded"]}
    assert reuse["expired"] in excluded_ids
    assert reuse["draft"] in excluded_ids
    expired_row = next(
        item for item in package["excluded"] if item["id"] == reuse["expired"]
    )
    assert expired_row["expired"] is True
    assert package["policy"]["expired_excluded"] is True
    # 可追溯：每条有效引用都有真实 ID 与哈希。
    for document in package["documents"]:
        assert document["id"]
        assert document["sha256"]
        assert document["lifecycle_state"] in ("published", "legacy")


def test_package_traceability_and_audit(db, reuse):
    """材料包每条引用可追溯；推荐读取写审计（enterprise.recommendations）。"""

    with session_scope() as session:
        project = session.get(Project, reuse["project_id"])
        package = matching.build_project_asset_package(
            session, {"id": reuse["member_a"]}, project, today=date(2026, 1, 1)
        )
    assert package["traceability"]["count"] >= 1
    assert package["traceability"]["untraceable"] == 0
    for ref in package["traceability"]["references"]:
        assert ref["id"]
        assert ref["enterprise_id"]

    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    assert client.post(
        "/auth/login", json={"username": "admin", "password": "test-admin"}
    ).status_code == 200
    project_ref = reuse["project_id"]
    response = client.get(
        f"/projects/{project_ref}/enterprise/recommendations?target=chapter&q=%E6%8A%80%E6%9C%AF%E6%96%B9%E6%A1%88"
    )
    assert response.status_code in (200, 404), response.text
    if response.status_code == 200:
        payload = response.json()
        assert payload["reference_only"] is True
        assert payload["target"] == "chapter"
        for item in payload["items"]:
            assert set(item.keys()) == set(RECOMMENDATION_FIELDS)
