"""投标里程碑流程（P1-04）：默认阶段播种、编辑、前置条件闸门、回滚留因、审计。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

ADMIN = ("admin", "test-admin")
PASSWORD = "milestone-pass-1"


def _login(username: str, password: str = PASSWORD):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    response = client.post("/auth/login", json={"username": username, "password": password})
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


def _user_id(admin, username: str) -> str:
    for item in admin.get("/admin/users").json():
        if item["username"] == username:
            return item["id"]
    raise AssertionError(f"user not found: {username}")


@pytest.fixture()
def team(db):
    admin = _login(*ADMIN)
    for username in ("ms-owner", "ms-editor", "ms-viewer", "ms-outsider"):
        _make_user(admin, username)
    owner = _login("ms-owner")
    project = owner.post(
        "/projects", json={"name": "里程碑项目", "package": "weakcurrent-cabling"}
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    for username, role in (("ms-editor", "editor"), ("ms-viewer", "viewer")):
        assert owner.post(
            f"/projects/{project_id}/members",
            json={"username": username, "role": role},
        ).status_code == 201
    return {
        "admin": admin,
        "owner": owner,
        "editor": _login("ms-editor"),
        "viewer": _login("ms-viewer"),
        "outsider": _login("ms-outsider"),
        "project_id": project_id,
    }


def _milestones(client, project_id: str) -> list[dict]:
    response = client.get(f"/projects/{project_id}/milestones")
    assert response.status_code == 200, response.text
    return response.json()["milestones"]


def _by_key(rows: list[dict], key: str) -> dict:
    return next(row for row in rows if row["key"] == key)


def _audit_actions(client, project_id: str) -> list[str]:
    return [
        item["action"]
        for item in client.get(f"/projects/{project_id}/audit").json()["items"]
    ]


def test_seed_creates_default_phases_and_is_idempotent(team):
    seeded = team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    assert seeded.status_code == 201, seeded.text
    rows = seeded.json()["milestones"]
    assert [row["name"] for row in rows] == [
        "项目登记",
        "招标文件分析",
        "投标决策",
        "方案编制",
        "商务标编制",
        "内部审核",
        "暗标检查",
        "最终质检",
        "文件交付",
        "结果复盘",
    ]
    assert [row["position"] for row in rows] == list(range(10))
    # 首个阶段自动处于 active，其余 pending。
    assert rows[0]["status"] == "active"
    assert all(row["status"] == "pending" for row in rows[1:])

    again = team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    assert again.status_code == 201
    assert len(again.json()["milestones"]) == 10
    # 视图与播种同源；viewer 只读可见
    assert len(_milestones(team["viewer"], team["project_id"])) == 10


def test_list_returns_empty_before_seed(team):
    assert _milestones(team["owner"], team["project_id"]) == []
    # 未播种时 advance 一个不存在的里程碑是 404
    assert team["owner"].post(
        f"/projects/{team['project_id']}/milestones/no-such/advance", json={}
    ).status_code == 404


def test_custom_milestone_crud_and_permissions(team):
    team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")

    # viewer 不能新增，outsider 看不到
    payload = {"key": "custom_qa", "name": "自定义阶段", "note": "附加阶段"}
    assert team["viewer"].post(
        f"/projects/{team['project_id']}/milestones", json=payload
    ).status_code == 403
    assert team["outsider"].post(
        f"/projects/{team['project_id']}/milestones", json=payload
    ).status_code == 404
    assert team["outsider"].get(f"/projects/{team['project_id']}/milestones").status_code == 404

    created = team["editor"].post(
        f"/projects/{team['project_id']}/milestones", json=payload
    )
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["key"] == "custom_qa"
    assert row["status"] == "pending"
    assert row["position"] == 10

    # 重复 key 拒绝
    assert team["editor"].post(
        f"/projects/{team['project_id']}/milestones", json=payload
    ).status_code == 400

    # 编辑字段（name/requirements/owner/due）
    owner_id = _user_id(team["admin"], "ms-owner")
    edited = team["editor"].put(
        f"/projects/{team['project_id']}/milestones/{row['id']}",
        json={
            "name": "自定义阶段（修订）",
            "requirements": [{"type": "manual", "label": "外审通过"}],
            "owner_id": owner_id,
            "due_at": "2027-01-20T12:00:00+08:00",
            "note": "补充要求",
        },
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["name"] == "自定义阶段（修订）"
    assert body["requirements"] == [{"type": "manual", "label": "外审通过"}]
    assert body["owner_id"] == owner_id
    assert body["owner_username"] == "ms-owner"
    assert body["due_at"] == "2027-01-20T12:00:00+08:00"

    # 不允许通过 update 直接置 done（必须走 advance 前置条件）
    denied = team["editor"].put(
        f"/projects/{team['project_id']}/milestones/{row['id']}",
        json={"status": "done"},
    )
    assert denied.status_code == 400

    # 删除
    assert team["viewer"].delete(
        f"/projects/{team['project_id']}/milestones/{row['id']}"
    ).status_code == 403
    assert team["editor"].delete(
        f"/projects/{team['project_id']}/milestones/{row['id']}"
    ).status_code == 200
    assert all(m["key"] != "custom_qa" for m in _milestones(team["editor"], team["project_id"]))

    actions = _audit_actions(team["owner"], team["project_id"])
    assert "milestone.seed" in actions
    assert "milestone.create" in actions
    assert "milestone.update" in actions
    assert "milestone.delete" in actions


def test_advance_requires_real_preconditions_for_analysis(team):
    """招标文件分析阶段必须有已解析的招标文件，不能直接推成 done。"""
    team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    rows = _milestones(team["owner"], team["project_id"])
    analysis = _by_key(rows, "analysis")

    blocked = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{analysis['id']}/advance", json={}
    )
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert isinstance(detail, dict)
    conditions = detail["conditions"]
    tender = next(c for c in conditions if c["code"] == "tender_parsed")
    assert tender["ok"] is False
    assert "招标文件" in tender["detail"]
    # 失败的推进不改变状态，不写成功审计
    still = _by_key(_milestones(team["owner"], team["project_id"]), "analysis")
    assert still["status"] == "pending"
    assert "milestone.advance" not in _audit_actions(team["owner"], team["project_id"])

    # 上传并标记招标文件已解析
    from bidcraft.db import session_scope
    from bidcraft.models import SourceFile

    with session_scope() as session:
        session.add(
            SourceFile(
                project_id=team["project_id"],
                role="tender",
                filename="tender.txt",
                stored_path="/tmp/tender.txt",
                parse_state="parsed",
            )
        )

    advanced = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{analysis['id']}/advance",
        json={"note": "解析完成，进入分析"},
    )
    assert advanced.status_code == 200, advanced.text
    body = advanced.json()
    assert body["status"] == "done"
    assert body["completed_by"] == "ms-owner"
    assert body["completed_at"] is not None
    assert all(c["ok"] for c in body["conditions"])
    # 下一个 pending 阶段被置为 active
    after = _by_key(_milestones(team["owner"], team["project_id"]), "decision")
    assert after["status"] == "active"
    assert "milestone.advance" in _audit_actions(team["owner"], team["project_id"])


def test_scheme_stage_needs_outline_and_written_chapters(team):
    team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    rows = _milestones(team["owner"], team["project_id"])
    scheme = _by_key(rows, "scheme")

    blocked = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{scheme['id']}/advance", json={}
    )
    assert blocked.status_code == 409
    condition = next(c for c in blocked.json()["detail"]["conditions"] if c["code"] == "outline_ready")
    assert condition["ok"] is False
    assert "大纲" in condition["detail"]

    # 写入大纲：3 章中 2 章有正文 → 达到 ≥60%
    from bidcraft.db import session_scope
    from bidcraft.models import OutlineNode, Section

    with session_scope() as session:
        for index, heading in enumerate(("概述", "总体方案", "实施计划")):
            node = OutlineNode(project_id=team["project_id"], heading=heading, position=index)
            session.add(node)
            session.flush()
            session.add(
                Section(
                    node_id=node.id,
                    body="正文内容" if index < 2 else "",
                    status="edited" if index < 2 else "pending",
                    words=4 if index < 2 else 0,
                )
            )

    advanced = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{scheme['id']}/advance", json={}
    )
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["status"] == "done"


def test_rollback_requires_reason_and_records_audit(team):
    team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    rows = _milestones(team["owner"], team["project_id"])
    registration = _by_key(rows, "registration")

    done = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{registration['id']}/advance", json={}
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done"

    # 缺原因 / 原因太短 → 400
    for reason in ("", "短"):
        bad = team["owner"].post(
            f"/projects/{team['project_id']}/milestones/{registration['id']}/rollback",
            json={"reason": reason},
        )
        assert bad.status_code in (400, 422), bad.text

    rolled = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{registration['id']}/rollback",
        json={"reason": "登记信息有误，需重新核对", "to_status": "active"},
    )
    assert rolled.status_code == 200, rolled.text
    body = rolled.json()
    assert body["status"] == "active"
    assert body["completed_at"] is None
    assert body["completed_by"] == ""
    assert "登记信息有误" in body["note"]

    # 回滚记录审计含原因与前后状态
    logs = team["owner"].get(f"/projects/{team['project_id']}/audit").json()["items"]
    rollback_logs = [item for item in logs if item["action"] == "milestone.rollback"]
    assert len(rollback_logs) == 1
    detail = rollback_logs[0]["detail"]
    assert detail["from_status"] == "done"
    assert detail["to_status"] == "active"
    assert "登记信息有误" in detail["reason"]
    assert detail["key"] == "registration"

    # 回滚后可以再次推进（前置条件为空，只要无未完结任务）
    again = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{registration['id']}/advance", json={}
    )
    assert again.status_code == 200, again.text


def test_advance_blocked_by_open_tasks_and_status_transitions(team):
    team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    rows = _milestones(team["owner"], team["project_id"])
    registration = _by_key(rows, "registration")
    owner_id = _user_id(team["admin"], "ms-owner")

    task = team["owner"].post(
        f"/projects/{team['project_id']}/tasks",
        json={
            "title": "补录项目登记信息",
            "milestone_id": registration["id"],
            "assignee_id": owner_id,
        },
    )
    assert task.status_code == 201, task.text
    task_id = task.json()["id"]

    blocked = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{registration['id']}/advance", json={}
    )
    assert blocked.status_code == 409
    cond = next(
        c for c in blocked.json()["detail"]["conditions"] if c["code"] == "tasks_settled"
    )
    assert cond["ok"] is False
    assert "1" in cond["detail"]

    # 完成任务后即可推进
    done = team["editor"].put(
        f"/projects/{team['project_id']}/tasks/{task_id}", json={"status": "done"}
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done"
    assert done.json()["completed_at"] is not None

    advanced = team["owner"].post(
        f"/projects/{team['project_id']}/milestones/{registration['id']}/advance", json={}
    )
    assert advanced.status_code == 200, advanced.text


def test_concurrent_milestone_update_returns_409(team):
    team["owner"].post(f"/projects/{team['project_id']}/milestones/seed")
    rows = _milestones(team["owner"], team["project_id"])
    registration = _by_key(rows, "registration")
    stale = registration["updated_at"]

    # 另一人先改
    first = team["editor"].put(
        f"/projects/{team['project_id']}/milestones/{registration['id']}",
        json={"note": "第一次修改", "updated_at": stale},
    )
    assert first.status_code == 200, first.text
    fresh_stamp = first.json()["updated_at"]
    assert fresh_stamp != stale

    # 用过期 updated_at 再改 → 409
    stale_attempt = team["owner"].put(
        f"/projects/{team['project_id']}/milestones/{registration['id']}",
        json={"note": "并发修改", "updated_at": stale},
    )
    assert stale_attempt.status_code == 409, stale_attempt.text

    # 用最新 updated_at 成功
    ok = team["owner"].put(
        f"/projects/{team['project_id']}/milestones/{registration['id']}",
        json={"note": "第二次修改", "updated_at": fresh_stamp},
    )
    assert ok.status_code == 200, ok.text
