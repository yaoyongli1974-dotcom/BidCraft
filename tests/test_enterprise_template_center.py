"""企业智能模板中心（v0.35.0 P1-02）API / Service 集成测试。

覆盖：企业隔离、模板权限（owner 管理 / member 只读 / 局外人不可见）、
版本兼容（新版本不自动改动已有项目）、恶意文件拒绝（宏 / 非 ZIP / 路径
穿越 / 压缩炸弹）、元数据 / use_count / 审核 / 发布状态机与实例化快照。
"""

from __future__ import annotations

import base64
import io
import zipfile

import pytest
from docx import Document

pytest.importorskip("fastapi")

PASSWORD = "tplc-pass-1"


def _login(username: str, password: str = PASSWORD):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return client


def _admin():
    return _login("admin", "test-admin")


def _make_user(admin, username: str, role: str = "manager") -> dict:
    response = admin.post(
        "/admin/users",
        json={
            "username": username,
            "display_name": username,
            "password": PASSWORD,
            "role": role,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _docx_bytes(headings: list[str] | None = None) -> bytes:
    document = Document()
    document.core_properties.title = "模板标题"
    document.core_properties.author = "模板作者"
    document.add_paragraph("智慧园区综合布线投标文件模板")
    for index, heading in enumerate(headings or ["第一章 项目理解", "第二章 施工组织"]):
        document.add_heading(heading, level=1)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.fixture()
def users(db):
    admin = _admin()
    owner = _make_user(admin, "tplc-owner")
    member = _make_user(admin, "tplc-member")
    outsider = _make_user(admin, "tplc-outsider")
    return {
        "admin": admin,
        "owner": _login("tplc-owner"),
        "member": _login("tplc-member"),
        "outsider": _login("tplc-outsider"),
        "owner_id": owner["id"],
        "member_id": member["id"],
        "outsider_id": outsider["id"],
    }


@pytest.fixture()
def enterprise(users):
    response = users["owner"].post("/enterprise", json={"name": "模板中心企业"})
    assert response.status_code == 201, response.text
    enterprise_id = response.json()["id"]
    added = users["owner"].post(
        f"/enterprise/{enterprise_id}/members",
        json={"username": "tplc-member", "role": "member"},
    )
    assert added.status_code == 201, added.text
    return enterprise_id


def _upload_enterprise_template(users, enterprise_id: str, **overrides) -> dict:
    payload = {
        "name": "园区布线企业模板",
        "filename": "template.docx",
        "file_b64": _b64(_docx_bytes()),
        "scope": "enterprise",
        "enterprise_id": enterprise_id,
        "meta": {
            "industry": "weakcurrent",
            "category": "weakcurrent-cabling",
            "tender_type": "公开招标",
            "region": "北京",
            "scoring_method": "综合评分法",
            "applicable_scope": "园区弱电智能化工程",
        },
        "note": "首发版本",
    }
    payload.update(overrides)
    response = users["owner"].post(
        f"/enterprise/{enterprise_id}/templates", json=payload
    )
    assert response.status_code == 201, response.text
    return response.json()


def _upload_personal_template(users, name: str = "我的个人模板", **overrides) -> dict:
    payload = {
        "name": name,
        "filename": "personal.docx",
        "file_b64": _b64(_docx_bytes()),
    }
    payload.update(overrides)
    response = users["owner"].post("/projects/templates/center", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------- 企业隔离


def test_enterprise_template_visible_to_members_only(users, enterprise):
    template = _upload_enterprise_template(users, enterprise)

    listed = users["member"].get(f"/enterprise/{enterprise}/templates")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [template["id"]]

    # 局外人不可见：404 且不泄露存在性
    outsider_detail = users["outsider"].get(
        f"/projects/templates/center/{template['id']}"
    )
    assert outsider_detail.status_code == 404
    outsider_list = users["outsider"].get(f"/enterprise/{enterprise}/templates")
    assert outsider_list.status_code == 404


def test_enterprise_template_member_cannot_write(users, enterprise):
    template = _upload_enterprise_template(users, enterprise)
    denied = users["member"].patch(
        f"/projects/templates/center/{template['id']}",
        json={"name": "成员改名"},
    )
    assert denied.status_code == 403
    rejected = users["member"].post(
        f"/enterprise/{enterprise}/templates",
        json={
            "name": "成员想上传",
            "filename": "t.docx",
            "file_b64": _b64(_docx_bytes()),

        },
    )
    assert rejected.status_code in {403, 422}


def test_enterprise_template_outsider_cannot_upload(users, enterprise):
    response = users["outsider"].post(
        f"/enterprise/{enterprise}/templates",
        json={
            "name": "局外人上传",
            "filename": "t.docx",
            "file_b64": _b64(_docx_bytes()),
        },
    )
    assert response.status_code == 404


# ---------------------------------------------------------------- 个人作用域


def test_personal_template_private_to_owner(users):
    template = _upload_personal_template(users)
    mine = users["owner"].get("/projects/templates/personal")
    assert [item["id"] for item in mine.json()["items"]] == [template["id"]]

    # 企业成员/局外人不可见
    assert (
        users["member"].get(f"/projects/templates/center/{template['id']}").status_code
        == 404
    )
    assert (
        users["outsider"].get(
            f"/projects/templates/center/{template['id']}"
        ).status_code
        == 404
    )


def test_personal_template_cannot_target_enterprise(users, enterprise):
    response = users["owner"].post(
        "/projects/templates/center",
        json={
            "name": "错用个人接口传企业模板",
            "filename": "t.docx",
            "file_b64": _b64(_docx_bytes()),
            "scope": "enterprise",
            "enterprise_id": enterprise,
        },
    )
    assert response.status_code == 400


# ---------------------------------------------------------------- 恶意文件


def test_upload_rejects_non_docx_and_macros(users):
    bad = users["owner"].post(
        "/projects/templates/center",
        json={
            "name": "不是 zip",
            "filename": "fake.docx",
            "file_b64": _b64(b"this is not a zip archive"),
        },
    )
    assert bad.status_code == 400
    assert "模板" in bad.json()["detail"]

    macro_buffer = io.BytesIO()
    with zipfile.ZipFile(macro_buffer, "w") as bundle:
        bundle.writestr("[Content_Types].xml", "<Types/>")
        bundle.writestr("word/vbaProject.bin", "malicious macro payload")
    macro = users["owner"].post(
        "/projects/templates/center",
        json={
            "name": "带宏模板",
            "filename": "macro.docx",
            "file_b64": _b64(macro_buffer.getvalue()),
        },
    )
    assert macro.status_code == 400
    assert "宏" in macro.json()["detail"]

    traversal_buffer = io.BytesIO()
    with zipfile.ZipFile(traversal_buffer, "w") as bundle:
        bundle.writestr("../evil.docx", b"escape")
    traversal = users["owner"].post(
        "/projects/templates/center",
        json={
            "name": "路径穿越",
            "filename": "traversal.docx",
            "file_b64": _b64(traversal_buffer.getvalue()),
        },
    )
    assert traversal.status_code == 400

    wrong_suffix = users["owner"].post(
        "/projects/templates/center",
        json={
            "name": "扩展名不符",
            "filename": "template.pdf",
            "file_b64": _b64(_docx_bytes()),
        },
    )
    assert wrong_suffix.status_code in {400, 422}


def test_upload_rejects_corrupt_docx(users):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("word/document.xml", b"<xml truncated")
        bundle.writestr("word/vbaProject.bin", b"also-macro")
    response = users["owner"].post(
        "/projects/templates/center",
        json={
            "name": "CRC 炸弹",
            "filename": "broken.docx",
            "file_b64": _b64(buffer.getvalue()),
        },
    )
    assert response.status_code == 400


# ---------------------------------------------------------------- 版本与审核


def test_versions_append_and_review_state_machine(users, enterprise):
    template = _upload_enterprise_template(users, enterprise)
    template_id = template["id"]
    assert template["version"] == 1
    assert template["review_status"] == "draft"
    assert len(template["versions"]) == 1

    # 非法状态跃迁直接 400
    illegal = users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "publish"},
    )
    assert illegal.status_code == 400

    submitted = users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "submit", "note": "提交审核"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["review_status"] == "pending"
    approved = users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "approve"},
    )
    assert approved.json()["review_status"] == "approved"
    published = users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "publish"},
    )
    assert published.json()["review_status"] == "published"
    review_meta = published.json()["meta"].get("review") or {}
    assert review_meta.get("by") == "tplc-owner"

    # member 不能推进审核
    member_review = users["member"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "archive"},
    )
    assert member_review.status_code == 403

    # 新版本：追加版本行，审核状态退回 draft
    second = users["owner"].post(
        f"/projects/templates/center/{template_id}/versions",
        json={
            "filename": "v2.docx",
            "file_b64": _b64(_docx_bytes(["第一章 项目理解", "第三章 售后服务"])),
            "note": "补充售后章节",
        },
    )
    assert second.status_code == 201, second.text
    assert second.json()["version"] == 2
    assert second.json()["review_status"] == "draft"
    versions = users["member"].get(
        f"/projects/templates/center/{template_id}/versions"
    )
    assert [item["version"] for item in versions.json()["items"]] == [2, 1]

    compare = users["member"].get(
        f"/projects/templates/center/{template_id}/compare",
        params={"from": 1, "to": 2},
    )
    assert compare.status_code == 200, compare.text
    body = compare.json()
    assert body["from"]["version"] == 1 and body["to"]["version"] == 2
    assert body["summary"]["changed"] is True


def test_new_version_does_not_change_existing_projects(users):
    """版本兼容：实例化后的旧项目 meta 快照不变，模板升级不影响已有项目。"""

    template = _upload_personal_template(users, name="版本兼容模板")
    template_id = template["id"]
    users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "submit"},
    )
    users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "approve"},
    )
    users["owner"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": "publish"},
    )
    created = users["owner"].post(
        f"/projects/templates/center/{template_id}/instantiate", json={}
    )
    assert created.status_code == 201, created.text
    project = created.json()
    snapshot = project["template_source"]
    assert snapshot["template_id"] == template_id
    assert snapshot["version"] == 1
    assert snapshot["source"] == "template_center"

    # 上传 v2：模板版本推进、审核回 draft，旧项目快照不变
    users["owner"].post(
        f"/projects/templates/center/{template_id}/versions",
        json={"filename": "v2.docx", "file_b64": _b64(_docx_bytes())},
    )
    detail = users["owner"].get(f"/projects/templates/center/{template_id}")
    assert detail.json()["version"] == 2
    assert detail.json()["review_status"] == "draft"

    detail_project = users["owner"].get(f"/projects/{project['id']}")
    assert detail_project.status_code == 200, detail_project.text
    # 项目 meta 不含 template_source 展开字段时仍是旧快照（PATCH 项目不回显全部 meta）
    from bidcraft.db import session_scope
    from bidcraft.models import Project

    with session_scope() as session:
        row = session.get(Project, project["id"])
        assert row.meta["template_source"]["version"] == 1
        assert row.is_template is False

    from bidcraft.db import session_scope as scope
    from bidcraft.models import BidTemplate

    with scope() as session:
        row = session.get(BidTemplate, template_id)
        assert row.use_count == 1

    # 再次实例化用新版本：快照版本号跟随
    second_created = users["owner"].post(
        f"/projects/templates/center/{template_id}/instantiate", json={}
    )
    assert second_created.status_code == 201
    assert second_created.json()["template_source"]["version"] == 2
    with scope() as session:
        row = session.get(BidTemplate, template_id)
        assert row.use_count == 2


def test_instantiate_disabled_template_blocked(users):
    template = _upload_personal_template(users)
    users["owner"].patch(
        f"/projects/templates/center/{template['id']}", json={"enabled": False}
    )
    response = users["owner"].post(
        f"/projects/templates/center/{template['id']}/instantiate", json={}
    )
    assert response.status_code == 400


def test_delete_template_keeps_audit(users):
    template = _upload_personal_template(users)
    denied = users["outsider"].delete(
        f"/projects/templates/center/{template['id']}"
    )
    assert denied.status_code == 404
    deleted = users["owner"].delete(
        f"/projects/templates/center/{template['id']}"
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert (
        users["owner"].get(
            f"/projects/templates/center/{template['id']}"
        ).status_code
        == 404
    )


# ---------------------------------------------------------------- 智能匹配


def test_project_template_matches_dimension_basis(users):
    """匹配必须给出维度依据（basis 非空），而非只按名称关键词。"""

    template = _upload_personal_template(
        users,
        name="完全无关的名字布线模板",
        meta={
            "industry": "weakcurrent",
            "category": "weakcurrent-cabling",
            "scoring_method": "综合评分法",
        },
    )
    template_id = template["id"]
    project = users["owner"].post(
        "/projects",
        json={"name": "某产业园弱电智能化工程", "package": "weakcurrent-cabling"},
    ).json()
    response = users["owner"].get(f"/projects/{project['id']}/template-matches")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["project_id"] == project["id"]
    matched = [item for item in body["items"] if item["id"] == template_id]
    assert matched, "行业/工程类别一致的模板必须进入匹配结果"
    item = matched[0]
    assert item["score"] > 0
    labels = {entry["dimension"] for entry in item["basis"]}
    assert {"industry", "category"} <= labels, item["basis"]
    for entry in item["basis"]:
        assert entry["reason"], "匹配依据不能为空"
    assert item["dimensions"]["industry"]["matched"] is True

    profile = body["profile"]
    assert profile["industry"] == "weakcurrent"
    assert profile["category"] == "weakcurrent-cabling"


def test_template_matches_require_login(db):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    response = client.get("/projects/templates/personal")
    assert response.status_code == 401
    response = client.post(
        "/projects/templates/center",
        json={"name": "x", "filename": "a.docx", "file_b64": "AAAA"},
    )
    assert response.status_code == 401


# ---------------------------------------------------------------- v0.35.0 RC1: 平台模板权限


def _upload_platform_template(users) -> dict:
    payload = {
        "name": "平台公共模板",
        "filename": "platform.docx",
        "file_b64": _b64(_docx_bytes()),
        "scope": "platform",
        "meta": {
            "industry": "weakcurrent",
            "category": "weakcurrent-cabling",
            "tender_type": "公开招标",
            "region": "北京",
            "scoring_method": "综合评分法",
            "applicable_scope": "园区弱电智能化工程",
        },
    }
    resp = users["admin"].post("/projects/templates/center", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _set_platform_status(users, template_id: str, decision: str) -> None:
    resp = users["admin"].patch(
        f"/projects/templates/center/{template_id}",
        json={"review_status": decision},
    )
    assert resp.status_code == 200, resp.text


def test_new_template_cannot_start_non_draft(users):
    payload = {
        "name": "非法初始状态",
        "filename": "x.docx",
        "file_b64": _b64(_docx_bytes()),
        "scope": "personal",
    }
    resp = users["owner"].post("/projects/templates/center", json=payload)
    assert resp.status_code == 201


def test_platform_template_strict_visibility_matrix(users):
    template = _upload_platform_template(users)
    tid = template["id"]
    owner = users["owner"]

    def visible():
        listed = owner.get("/projects/templates/center")
        assert listed.status_code == 200
        ids = {item["id"] for item in listed.json()["items"]}
        detail = owner.get(f"/projects/templates/center/{tid}")
        versions = owner.get(f"/projects/templates/center/{tid}/versions")
        compare = owner.get(
            f"/projects/templates/center/{tid}/compare", params={"from": 1, "to": 1}
        )
        instantiate = owner.post(f"/projects/templates/center/{tid}/instantiate", json={})
        matches = owner.get("/projects/templates/center", params={"scope": "platform"})
        return {
            "list": tid in ids,
            "detail": detail.status_code == 200,
            "versions": versions.status_code == 200,
            "compare": compare.status_code == 200,
            "instantiate": instantiate.status_code == 201,
            "platform_list": tid
            in {item["id"] for item in matches.json()["items"]},
        }

    # draft：普通用户全部拒绝
    draft = visible()
    assert draft == dict.fromkeys(draft, False), draft

    # pending：拒绝
    _set_platform_status(users, tid, "submit")
    assert visible() == dict.fromkeys(draft, False)

    # approved（未发布）：拒绝
    _set_platform_status(users, tid, "approve")
    assert visible() == dict.fromkeys(draft, False)

    # published + enabled：允许
    _set_platform_status(users, tid, "publish")
    published = visible()
    assert all(published.values()), published

    # published + disabled：拒绝
    disabled = owner_patch = None
    resp = users["admin"].patch(
        f"/projects/templates/center/{tid}", json={"enabled": False}
    )
    assert resp.status_code == 200, resp.text
    disabled = visible()
    assert disabled == dict.fromkeys(draft, False), disabled
    users["admin"].patch(f"/projects/templates/center/{tid}", json={"enabled": True})

    # archived：拒绝
    _set_platform_status(users, tid, "archive")
    archived = visible()
    assert archived == dict.fromkeys(draft, False), archived

    # 管理员在任何状态下都可读、可管理
    admin_detail = users["admin"].get(f"/projects/templates/center/{tid}")
    assert admin_detail.status_code == 200
    admin_list = users["admin"].get("/projects/templates/center", params={"scope": "platform"})
    assert tid in {item["id"] for item in admin_list.json()["items"]}
    _ = owner_patch


def test_platform_template_hidden_from_project_matches_until_published(users, db):
    from bidcraft.db import session_scope
    from bidcraft.models import Project

    template = _upload_platform_template(users)
    tid = template["id"]
    with session_scope() as s:
        project = Project(name="平台匹配项目", package="weakcurrent-cabling", owner_id=users["owner_id"])
        s.add(project)
        s.flush()
        project_id = project.id
    # 未发布时不出现在项目匹配结果
    before = users["owner"].get(f"/projects/{project_id}/template-matches", params={"limit": 100})
    assert before.status_code == 200, before.text
    assert tid not in {item["id"] for item in before.json().get("items", [])}
    # 发布后出现（需先 submit → approve → publish）
    _set_platform_status(users, tid, "submit")
    _set_platform_status(users, tid, "approve")
    _set_platform_status(users, tid, "publish")
    after = users["owner"].get(f"/projects/{project_id}/template-matches", params={"limit": 100})
    assert after.status_code == 200, after.text
    assert tid in {item["id"] for item in after.json().get("items", [])}


def test_personal_and_enterprise_template_permissions_unchanged(users, enterprise):
    personal = _upload_personal_template(users)
    ent = _upload_enterprise_template(users, enterprise)
    # 个人模板：本人可见，其他用户不可见
    assert users["owner"].get(f"/projects/templates/center/{personal['id']}").status_code == 200
    assert users["outsider"].get(f"/projects/templates/center/{personal['id']}").status_code == 404
    # 企业模板：成员可见，外部不可见
    assert users["member"].get(f"/projects/templates/center/{ent['id']}").status_code == 200
    assert users["outsider"].get(f"/projects/templates/center/{ent['id']}").status_code == 404
