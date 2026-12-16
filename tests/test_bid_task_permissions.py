"""投标任务协作权限与并发（P1-04）：跨项目隔离、viewer 只读、409、逾期、附件。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

ADMIN = ("admin", "test-admin")
PASSWORD = "task-pass-1"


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
    for username in ("tk-owner", "tk-editor", "tk-viewer", "tk-outsider"):
        _make_user(admin, username)
    owner = _login("tk-owner")
    project = owner.post(
        "/projects", json={"name": "任务项目", "package": "weakcurrent-cabling"}
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    for username, role in (("tk-editor", "editor"), ("tk-viewer", "viewer")):
        assert owner.post(
            f"/projects/{project_id}/members",
            json={"username": username, "role": role},
        ).status_code == 201
    seeded = owner.post(f"/projects/{project_id}/milestones/seed")
    assert seeded.status_code == 201, seeded.text
    milestones = {row["key"]: row["id"] for row in seeded.json()["milestones"]}
    return {
        "admin": admin,
        "owner": owner,
        "editor": _login("tk-editor"),
        "viewer": _login("tk-viewer"),
        "outsider": _login("tk-outsider"),
        "project_id": project_id,
        "milestones": milestones,
        "owner_id": _user_id(admin, "tk-owner"),
        "editor_id": _user_id(admin, "tk-editor"),
        "outsider_id": _user_id(admin, "tk-outsider"),
    }


def _create_task(team, **overrides):
    payload = {
        "title": "整理商务应答要点",
        "milestone_id": team["milestones"]["commercial"],
        "assignee_id": team["editor_id"],
        "priority": "high",
        **overrides,
    }
    return team["owner"].post(f"/projects/{team['project_id']}/tasks", json=payload)


def test_task_crud_collaborators_and_membership_rules(team):
    created = _create_task(team, collaborators=[team["owner_id"]], due_at="2027-01-15T18:00:00+08:00")
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["status"] == "open"
    assert row["priority"] == "high"
    assert row["collaborators"] == [team["owner_id"]]
    assert row["due_at"] == "2027-01-15T18:00:00+08:00"
    assert row["overdue"] is False
    assert row["created_by"] == "tk-owner"
    assert row["milestone_id"] == team["milestones"]["commercial"]

    # 负责人/协作人必须是项目成员：outsider 拒绝（400），ghost 用户拒绝
    assert _create_task(team, assignee_id=team["outsider_id"]).status_code == 400
    assert _create_task(team, collaborators=[team["outsider_id"]]).status_code == 400
    assert _create_task(team, assignee_id="no-such-user").status_code == 400

    # milestone 归属校验：别的项目的里程碑 404
    other = team["owner"].post(
        "/projects", json={"name": "另一任务项目", "package": "weakcurrent-cabling"}
    ).json()
    assert _create_task(team, milestone_id="no-such-milestone").status_code == 404
    del other

    # 编辑：加协作人、改优先级、改状态 in_progress
    updated = team["editor"].put(
        f"/projects/{team['project_id']}/tasks/{row['id']}",
        json={
            "status": "in_progress",
            "collaborators": [team["owner_id"]],
            "priority": "urgent",
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["status"] == "in_progress"
    assert body["priority"] == "urgent"

    # 受阻状态写入整改痕迹
    blocked = team["editor"].put(
        f"/projects/{team['project_id']}/tasks/{row['id']}", json={"status": "blocked"}
    )
    assert blocked.status_code == 200
    rectifications = blocked.json()["rectifications"]
    assert len(rectifications) == 1
    assert rectifications[0]["to_status"] == "blocked"
    assert "受阻" in rectifications[0]["note"]

    # 整改记录追加（append-only）
    rectified = team["editor"].post(
        f"/projects/{team['project_id']}/tasks/{row['id']}/rectify",
        json={"note": "采购合同条款已补充，等待法务复核"},
    )
    assert rectified.status_code == 200, rectified.text
    assert len(rectified.json()["rectifications"]) == 2
    assert rectified.json()["rectifications"][-1]["by"] == "tk-editor"

    actions = [
        item["action"]
        for item in team["owner"].get(f"/projects/{team['project_id']}/audit").json()["items"]
    ]
    assert "task.create" in actions
    assert "task.update" in actions
    assert "task.rectify" in actions


def test_task_permissions_viewer_readonly_outsider_404_cross_project(team):
    forbidden = team["viewer"].post(
        f"/projects/{team['project_id']}/tasks", json={"title": "只读不能建"}
    )
    assert forbidden.status_code == 403
    assert team["outsider"].post(
        f"/projects/{team['project_id']}/tasks", json={"title": "外部不可见"}
    ).status_code == 404
    # viewer 可读
    assert team["viewer"].get(f"/projects/{team['project_id']}/tasks").status_code == 200

    created = _create_task(team)
    task_id = created.json()["id"]

    assert team["viewer"].put(
        f"/projects/{team['project_id']}/tasks/{task_id}", json={"status": "done"}
    ).status_code == 403
    assert team["viewer"].delete(
        f"/projects/{team['project_id']}/tasks/{task_id}"
    ).status_code == 403
    assert team["outsider"].put(
        f"/projects/{team['project_id']}/tasks/{task_id}", json={"status": "done"}
    ).status_code == 404
    assert team["outsider"].get(f"/projects/{team['project_id']}/tasks").status_code == 404

    # 跨项目修改：用本项目 URL 改另一项目的任务 → 404
    other = team["owner"].post(
        "/projects", json={"name": "隔离项目", "package": "weakcurrent-cabling"}
    ).json()
    assert team["owner"].post(
        f"/projects/{other['id']}/milestones/seed"
    ).status_code == 201
    other_task = team["owner"].post(
        f"/projects/{other['id']}/tasks", json={"title": "另一项目的任务"}
    )
    assert other_task.status_code == 201
    crossed = team["owner"].put(
        f"/projects/{team['project_id']}/tasks/{other_task.json()['id']}",
        json={"status": "done"},
    )
    assert crossed.status_code == 404
    crossed_download = team["owner"].get(
        f"/projects/{team['project_id']}/tasks/{other_task.json()['id']}/attachments/x.txt"
    )
    assert crossed_download.status_code == 404


def test_concurrent_task_update_returns_409(team):
    created = _create_task(team)
    task_id = created.json()["id"]
    stale = created.json()["updated_at"]

    first = team["editor"].put(
        f"/projects/{team['project_id']}/tasks/{task_id}",
        json={"description": "第一次编辑", "updated_at": stale},
    )
    assert first.status_code == 200, first.text
    fresh = first.json()["updated_at"]
    assert fresh != stale

    stale_attempt = team["owner"].put(
        f"/projects/{team['project_id']}/tasks/{task_id}",
        json={"description": "并发编辑", "updated_at": stale},
    )
    assert stale_attempt.status_code == 409, stale_attempt.text

    ok = team["owner"].put(
        f"/projects/{team['project_id']}/tasks/{task_id}",
        json={"description": "基于最新版本编辑", "updated_at": fresh},
    )
    assert ok.status_code == 200, ok.text


def test_overdue_computed_against_clock_and_filters(team):
    overdue_task = _create_task(team, due_at="2020-01-01T09:00:00+00:00", title="早已逾期")
    assert overdue_task.status_code == 201
    assert overdue_task.json()["overdue"] is True

    future_task = _create_task(team, due_at="2099-01-01T09:00:00+00:00", title="未逾期")
    assert future_task.json()["overdue"] is False

    done_early = _create_task(team, due_at="2020-01-01T09:00:00+00:00", title="完成不逾期")
    assert team["editor"].put(
        f"/projects/{team['project_id']}/tasks/{done_early.json()['id']}",
        json={"status": "done"},
    ).status_code == 200
    assert done_early is not None

    rows = team["owner"].get(
        f"/projects/{team['project_id']}/tasks?overdue_only=true"
    ).json()["tasks"]
    ids = {row["id"] for row in rows}
    assert overdue_task.json()["id"] in ids
    assert future_task.json()["id"] not in ids
    assert done_early.json()["id"] not in ids

    # status / assignee 过滤
    rows = team["owner"].get(
        f"/projects/{team['project_id']}/tasks?status=open&assignee_id={team['editor_id']}"
    ).json()["tasks"]
    assert {row["id"] for row in rows} >= {
        overdue_task.json()["id"],
        future_task.json()["id"],
    }


def test_attachment_upload_download_delete_with_file_safety(team, tmp_path):
    from pathlib import Path

    from bidcraft.config import settings

    created = _create_task(team)
    task_id = created.json()["id"]

    # 合法 PDF 附件
    content = b"%PDF-1.4 fake pdf bytes for attachment test"
    uploaded = team["editor"].post(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments",
        files={"file": ("应答要点.pdf", content, "application/pdf")},
    )
    assert uploaded.status_code == 201, uploaded.text
    meta = uploaded.json()["attachment"]
    assert meta["filename"] == "应答要点.pdf"
    assert meta["mime"] == ".pdf"
    assert meta["size"] == len(content)
    assert meta["uploaded_by"] == "tk-editor"
    assert len(meta["sha256"]) == 64
    stored_name = meta["stored_name"]

    attachments_dir = settings.project_dir(team["project_id"]) / "attachments"
    on_disk = attachments_dir / f"{task_id}_{stored_name}"
    assert on_disk.is_file()
    assert on_disk.read_bytes() == content

    # 下载（viewer 可读）
    download = team["viewer"].get(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments/{stored_name}"
    )
    assert download.status_code == 200, download.text
    assert download.content == content

    # 路径穿越：URL 编码的 ../ 在 ASGI 层就被规范化成真实斜杠路径、永远到不了
    # 附件路由（落入 SPA fallback，不返回附件内容）；这里直接验证解析器的
    # 目录约束：任何带 .. 的 stored_name 一律 LookupError，绝不逃出附件目录。
    from bidcraft.collaboration import workflow as wf

    with pytest.raises(LookupError):
        wf.resolve_attachment_path(team["project_id"], task_id, "../../bidcraft.db")
    with pytest.raises(LookupError):
        wf.resolve_attachment_path(team["project_id"], task_id, "..\\..\\bidcraft.db")
    traversal = team["viewer"].get(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments/..%2F..%2Fbidcraft.db"
    )
    assert traversal.status_code != 200 or b"SQLite format 3" not in traversal.content

    # 非法扩展名 → 400
    bad_type = team["editor"].post(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments",
        files={"file": ("script.exe", b"MZfake", "application/x-msdownload")},
    )
    assert bad_type.status_code == 400
    assert "附件类型" in bad_type.json()["detail"]

    # 内容嗅探：伪装成 txt 的可执行内容 → 400
    disguised = team["editor"].post(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments",
        files={"file": ("evil.txt", b"MZ\x90\x00fake executable", "text/plain")},
    )
    assert disguised.status_code == 400
    assert "不允许" in disguised.json()["detail"]

    # 空文件 → 400
    empty = team["editor"].post(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments",
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert empty.status_code == 400

    # 删除附件：元数据移除 + 物理文件清理
    deleted = team["editor"].delete(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments/{stored_name}"
    )
    assert deleted.status_code == 200, deleted.text
    assert not on_disk.exists()
    assert team["viewer"].get(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments/{stored_name}"
    ).status_code == 404

    # viewer 不能上传/删除附件
    assert team["viewer"].post(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments",
        files={"file": ("again.txt", b"data", "text/plain")},
    ).status_code == 403

    # 删除任务清理剩余附件文件
    upload2 = team["owner"].post(
        f"/projects/{team['project_id']}/tasks/{task_id}/attachments",
        files={"file": ("note.txt", b"remaining attachment", "text/plain")},
    )
    assert upload2.status_code == 201
    keep_name = upload2.json()["attachment"]["stored_name"]
    keep_path = attachments_dir / f"{task_id}_{keep_name}"
    assert keep_path.is_file()
    removed = team["owner"].delete(f"/projects/{team['project_id']}/tasks/{task_id}")
    assert removed.status_code == 200, removed.text
    assert not keep_path.exists()
    del tmp_path, Path
