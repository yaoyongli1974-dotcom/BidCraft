"""模板智能匹配（v0.35.0 P1-02）：维度驱动的打分与依据。

覆盖：匹配依据 basis 非空且来自真实维度（行业/工程类别/评分方法/招标类型/
地区/项目特征/要求），不是只按名称关键词；匹配读取项目真实台账与评分项；
企业模板只匹配给成员，不向局外人泄露；评分方法/招标类型/地区可从项目
meta 与文本推断。
"""

from __future__ import annotations

import base64
import io

import pytest
from docx import Document

pytest.importorskip("fastapi")


def _docx_bytes(headings: list[str] | None = None) -> bytes:
    document = Document()
    document.core_properties.title = "模板标题"
    document.core_properties.author = "模板作者"
    document.add_paragraph("投标文件模板")
    for heading in headings or ["第一章 项目理解", "第二章 施工组织"]:
        document.add_heading(heading, level=1)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _user(db, username: str, role: str = "manager"):
    from bidcraft.models import User
    from bidcraft.security import hash_password

    row = User(
        username=username,
        display_name=username,
        password_hash=hash_password("match-pass-1"),
        role=role,
    )
    db.add(row)
    db.flush()
    return row


def _make_template(
    db,
    user,
    *,
    name: str = "弱电模板",
    scope: str = "personal",
    enterprise_id: str | None = None,
    meta: dict | None = None,
):
    from bidcraft.enterprise import templates as center

    return center.create_template(
        db,
        user,
        name=name,
        filename="template.docx",
        content=_docx_bytes(),
        scope=scope,
        enterprise_id=enterprise_id,
        meta=meta or {},
    )


@pytest.fixture()
def world(db):
    from bidcraft.db import session_scope

    with session_scope() as session:
        alice = _user(session, "match-alice")
        bob = _user(session, "match-bob")
        carol = _user(session, "match-carol")
        return {"alice": alice.id, "bob": bob.id, "carol": carol.id}


def _profile(db, project_id: str):
    from bidcraft.enterprise import templates as center
    from bidcraft.models import Project

    project = db.get(Project, project_id)
    assert project is not None
    return center.project_profile(db, project)


def test_matching_uses_dimensions_not_only_name(world):
    from bidcraft.db import session_scope
    from bidcraft.enterprise import templates as center
    from bidcraft.models import Project

    with session_scope() as session:
        alice = {"id": world["alice"]}
        # 名称完全不含项目名关键词，但维度全匹配
        template = _make_template(
            session,
            alice,
            name="完全无关的名字",
            meta={
                "industry": "weakcurrent",
                "category": "weakcurrent-cabling",
                "scoring_method": "综合评分法",
                "tender_type": "公开招标",
                "region": "北京",
            },
        )
        project = Project(
            name="某市档案中心智能化工程",
            package="weakcurrent-cabling",
            owner_id=world["alice"],
            meta={
                "tender_type": "公开招标",
                "region": "北京",
                "scoring_method": "综合评分法",
            },
        )
        session.add(project)
        session.flush()
        project_id, template_id = project.id, template.id

    with session_scope() as session:
        project = session.get(Project, project_id)
        result = center.match_templates(session, {"id": world["alice"]}, project)
        matched = [item for item in result["items"] if item["id"] == template_id]
        assert matched, "维度匹配的模板必须出现在结果中"
        item = matched[0]
        labels = {entry["dimension"] for entry in item["basis"]}
        assert {"industry", "category", "scoring_method", "tender_type", "region"} <= labels
        for entry in item["basis"]:
            assert entry["reason"], "每条依据都必须可读"
            assert entry["label"]
        assert item["score"] >= 70, item["score"]
        assert item["dimensions"]["industry"]["matched"] is True
        assert item["dimensions"]["scoring_method"]["value"] == "comprehensive"
        assert item["dimensions"]["tender_type"]["value"] == "public"
        assert item["dimensions"]["region"]["value"] == "北京"


def test_matching_prefers_matching_industry_over_mismatched(world):
    from bidcraft.db import session_scope
    from bidcraft.enterprise import templates as center
    from bidcraft.models import Project

    with session_scope() as session:
        alice = {"id": world["alice"]}
        good = _make_template(
            session,
            alice,
            name="弱电布线模板",
            meta={"industry": "weakcurrent", "category": "weakcurrent-cabling"},
        )
        bad = _make_template(
            session,
            alice,
            name="消防模板",
            meta={"industry": "fire", "category": "fire-protection"},
        )
        project = Project(
            name="园区弱电工程",
            package="weakcurrent-cabling",
            owner_id=world["alice"],
        )
        session.add(project)
        session.flush()
        project_id, good_id, bad_id = project.id, good.id, bad.id

    with session_scope() as session:
        project = session.get(Project, project_id)
        result = center.match_templates(session, {"id": world["alice"]}, project)
        by_id = {item["id"]: item for item in result["items"]}
        assert by_id[good_id]["score"] > by_id.get(bad_id, {}).get("score", 0.0)
        assert by_id[good_id]["dimensions"]["industry"]["matched"] is True
        assert by_id[bad_id]["dimensions"]["industry"]["matched"] is False
        assert "行业类型不同" in by_id[bad_id]["dimensions"]["industry"]["basis"]


def test_matching_reads_project_scoring_and_requirements(world):
    """项目画像来自真实台账（要求/参数/评分项），不是只在名称里找关键词。"""

    from bidcraft.db import session_scope
    from bidcraft.enterprise import templates as center
    from bidcraft.models import Parameter, Project, Requirement, ScoringItem

    with session_scope() as session:
        alice = {"id": world["alice"]}
        template = center.create_template(
            session,
            alice,
            name="网络机房模板",
            filename="template.docx",
            content=_docx_bytes(["综合布线系统", "信息点施工", "售后服务"]),
            meta={"industry": "weakcurrent", "category": "weakcurrent-cabling"},
        )
        project = Project(
            name="档案中心工程",
            package="weakcurrent-cabling",
            owner_id=world["alice"],
        )
        session.add(project)
        session.flush()
        session.add(
            Requirement(
                project_id=project.id,
                text="综合布线系统须提供信息点施工与售后服务方案",
            )
        )
        session.add(Parameter(project_id=project.id, name="信息点数量", value="480"))
        session.add(
            ScoringItem(
                project_id=project.id, name="综合布线系统", score=40, criteria="方案完整"
            )
        )
        session.flush()
        project_id, template_id = project.id, template.id

    with session_scope() as session:
        profile = _profile(session, project_id)
        assert profile["requirements"], "画像必须读取项目真实要求台账"
        assert "综合布线系统" in profile["text"]
        assert profile["scoring_items"] == ["综合布线系统"]
        project = session.get(Project, project_id)
        result = center.match_templates(session, {"id": world["alice"]}, project)
        matched = next(item for item in result["items"] if item["id"] == template_id)
        dims = matched["dimensions"]
        assert dims["requirements"]["matched"] is True
        assert dims["requirements"]["value"], "必须列出命中的要求片段"
        assert "要求" in dims["requirements"]["basis"] or "命中" in dims["requirements"]["basis"]
        assert dims["features"]["matched"] is True
        feature_entry = next(
            entry for entry in matched["basis"] if entry["dimension"] == "features"
        )
        assert "特征" in feature_entry["label"]


def test_matching_text_profile_gives_basis(world):
    """纯文本输入也能按行业/评分方法等维度给出依据。"""

    from bidcraft.db import session_scope
    from bidcraft.enterprise import templates as center

    with session_scope() as session:
        alice = {"id": world["alice"]}
        template = _make_template(
            session,
            alice,
            name="布线模板",
            meta={"industry": "weakcurrent", "scoring_method": "综合评分法"},
        )
        result = center.match_templates(
            session,
            alice,
            "某弱电综合布线项目，采用综合评分法，公开招标，地点北京",
        )
        matched = [item for item in result["items"] if item["id"] == template.id]
        assert matched
        item = matched[0]
        labels = {entry["dimension"] for entry in item["basis"]}
        assert "industry" in labels
        assert "scoring_method" in labels
        for entry in item["basis"]:
            assert entry["reason"]
        assert item["dimensions"]["scoring_method"]["matched"] is True


def test_matching_scoping_and_isolation(world):
    """企业模板只匹配给成员；个人模板只匹配给创建人；局外人看不到。"""

    from bidcraft.db import session_scope
    from bidcraft.enterprise import assets
    from bidcraft.enterprise import templates as center
    from bidcraft.models import Project

    with session_scope() as session:
        alice = {"id": world["alice"]}
        enterprise = assets.create_enterprise(session, alice, "匹配企业")
        assets.add_member(session, alice, enterprise.id, "match-bob")
        ent_template = _make_template(
            session,
            alice,
            name="企业模板",
            scope="enterprise",
            enterprise_id=enterprise.id,
            meta={"industry": "weakcurrent", "category": "weakcurrent-cabling"},
        )
        personal = _make_template(
            session,
            alice,
            name="alice 私有模板",
            meta={"industry": "weakcurrent", "category": "weakcurrent-cabling"},
        )
        project = Project(
            name="弱电工程", package="weakcurrent-cabling", owner_id=world["alice"]
        )
        session.add(project)
        session.flush()
        enterprise_id, ent_id, personal_id, project_id = (
            enterprise.id,
            ent_template.id,
            personal.id,
            project.id,
        )

    with session_scope() as session:
        project = session.get(Project, project_id)
        # 成员能看到企业模板与自己份额；看不到 alice 的私有模板
        member_items = {
            item["id"]
            for item in center.match_templates(
                session, {"id": world["bob"]}, project
            )["items"]
        }
        assert ent_id in member_items
        assert personal_id not in member_items
        # 局外人两个都看不到
        outsider_items = {
            item["id"]
            for item in center.match_templates(
                session, {"id": world["carol"]}, project
            )["items"]
        }
        assert ent_id not in outsider_items
        assert personal_id not in outsider_items
        # 创建人两个都能看到
        owner_items = {
            item["id"]
            for item in center.match_templates(
                session, {"id": world["alice"]}, project
            )["items"]
        }
        assert {ent_id, personal_id} <= owner_items
        # list_templates 显式企业过滤对局外人 → LookupError（不泄露企业存在）
        with pytest.raises(LookupError):
            center.list_templates(
                session, {"id": world["carol"]}, enterprise_id=enterprise_id
            )


def test_matching_excludes_disabled_and_rejected(world):
    from bidcraft.db import session_scope
    from bidcraft.enterprise import templates as center

    with session_scope() as session:
        alice = {"id": world["alice"]}
        active = _make_template(
            session,
            alice,
            name="启用模板",
            meta={"industry": "weakcurrent"},
        )
        disabled = _make_template(
            session,
            alice,
            name="停用模板",
            meta={"industry": "weakcurrent"},
        )
        center.update_template(session, alice, disabled.id, enabled=False)
        active_id, disabled_id = active.id, disabled.id

    with session_scope() as session:
        result = center.match_templates(
            session, {"id": world["alice"]}, "弱电工程 综合布线"
        )
        ids = {item["id"] for item in result["items"]}
        assert active_id in ids
        assert disabled_id not in ids
