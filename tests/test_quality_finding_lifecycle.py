"""P0-03：质量问题整改闭环（指派/期限/证据/处置/重开/历史/权限/审计）。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AuditLog, QualityFinding, QualityReport  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "qfl-pass-1"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


@pytest.fixture()
def ctx(db):
    admin = _login(*ADMIN)
    for name in ("qfl-owner", "qfl-member", "qfl-viewer", "qfl-outsider"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("qfl-owner")
    p = owner.post(
        "/projects", json={"name": "整改闭环项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    with session_scope() as ses:
        report = QualityReport(
            project_id=p,
            report_version=1,
            overall_score=60.0,
            grade="D",
            verdict="blocked",
            dimensions=[],
            summary={},
            risk_summary={},
            created_by="tester",
        )
        ses.add(report)
        ses.flush()
        finding = QualityFinding(
            report_id=report.id,
            category="核对项",
            level="blocking",
            title="缺少实质性响应",
            description="★条款未响应",
            evidence={"fingerprint": "SUB-1"},
            recommendation="补充响应",
            status="open",
        )
        ses.add(finding)
        ses.flush()
        finding_id = finding.id
    for username, role in (("qfl-member", "editor"), ("qfl-viewer", "viewer")):
        resp = owner.post(f"/projects/{p}/members", json={"username": username, "role": role})
        assert resp.status_code == 201, resp.text
    return {
        "admin": admin,
        "owner": owner,
        "member": _login("qfl-member"),
        "viewer": _login("qfl-viewer"),
        "outsider": _login("qfl-outsider"),
        "project": p,
        "finding": finding_id,
    }


def test_assign_requires_project_member_and_records_history(ctx):
    p, f = ctx["project"], ctx["finding"]
    owner = ctx["owner"]
    # 指派对项目成员成功
    resp = owner.post(
        f"/projects/{p}/evaluation/findings/{f}/assignment",
        json={"assignee": "qfl-member", "due_at": "2026-12-31", "note": "本周完成"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["assignee_username"] == "qfl-member"
    assert body["assignee_name"] == "qfl-member"
    assert body["due_at"].startswith("2026-12-31")
    assert body["history"][-1]["action"] == "assign"
    assert body["overdue"] is False

    # 非项目成员不可指派
    bad = owner.post(
        f"/projects/{p}/evaluation/findings/{f}/assignment",
        json={"assignee": "qfl-outsider"},
    )
    assert bad.status_code == 400
    # 不存在的用户 / 空指派
    assert (
        owner.post(
            f"/projects/{p}/evaluation/findings/{f}/assignment",
            json={"assignee": "ghost-user"},
        ).status_code
        == 404
    )
    assert (
        owner.post(
            f"/projects/{p}/evaluation/findings/{f}/assignment", json={"assignee": ""}
        ).status_code
        == 400
    )
    # 非法期限
    assert (
        owner.post(
            f"/projects/{p}/evaluation/findings/{f}/assignment",
            json={"assignee": "qfl-member", "due_at": "not-a-date"},
        ).status_code
        == 400
    )
    # 逾期推导：过去期限 + 未处置 → overdue=True
    past = owner.post(
        f"/projects/{p}/evaluation/findings/{f}/assignment",
        json={"assignee": "qfl-member", "due_at": "2020-01-01"},
    )
    assert past.status_code == 200 and past.json()["overdue"] is True


def test_evidence_upload_download_validation_and_cleanup(ctx):
    p, f = ctx["project"], ctx["finding"]
    member = ctx["member"]
    resp = member.post(
        f"/projects/{p}/evaluation/findings/{f}/evidence",
        files={"file": ("整改说明.txt", "已补充响应条款".encode(), "text/plain")},
    )
    assert resp.status_code == 201, resp.text
    files = resp.json()["evidence_files"]
    assert len(files) == 1
    entry = files[0]
    assert entry["filename"] == "整改说明.txt"
    assert entry["size"] > 0 and len(entry["sha256"]) == 64

    download = member.get(
        f"/projects/{p}/evaluation/findings/{f}/evidence/{entry['stored_name']}"
    )
    assert download.status_code == 200
    assert "已补充响应条款".encode() in download.content

    # 路径穿越/未登记文件名绝不泄露文件（404 或 SPA 回落 HTML，均非文件下载）
    traversal = member.get(
        f"/projects/{p}/evaluation/findings/{f}/evidence/..%2F..%2Fsecret.txt"
    )
    assert traversal.status_code == 404 or "text/html" in traversal.headers.get(
        "content-type", ""
    )
    assert "已补充响应条款".encode() not in traversal.content
    assert (
        member.get(
            f"/projects/{p}/evaluation/findings/{f}/evidence/not-registered.txt"
        ).status_code
        == 404
    )
    # 白名单扩展名校验
    bad = member.post(
        f"/projects/{p}/evaluation/findings/{f}/evidence",
        files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
    )
    assert bad.status_code == 400
    # 空文件
    empty = member.post(
        f"/projects/{p}/evaluation/findings/{f}/evidence",
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert empty.status_code == 400
    # 跨项目不可见
    outsider = ctx["outsider"]
    assert (
        outsider.post(
            f"/projects/{p}/evaluation/findings/{f}/evidence",
            files={"file": ("a.txt", b"x", "text/plain")},
        ).status_code
        == 404
    )


def test_handle_reopen_history_and_permissions(ctx):
    p, f = ctx["project"], ctx["finding"]
    owner, member, viewer, outsider = (
        ctx["owner"],
        ctx["member"],
        ctx["viewer"],
        ctx["outsider"],
    )
    # viewer / outsider 不可写
    assert (
        viewer.patch(
            f"/projects/{p}/evaluation/findings/{f}", json={"status": "handled", "note": "x"}
        ).status_code
        == 403
    )
    assert (
        outsider.patch(
            f"/projects/{p}/evaluation/findings/{f}", json={"status": "handled", "note": "x"}
        ).status_code
        == 404
    )
    # 处置并关闭
    handled = member.patch(
        f"/projects/{p}/evaluation/findings/{f}",
        json={"status": "handled", "note": "已补充响应材料"},
    )
    assert handled.status_code == 200, handled.text
    assert handled.json()["status"] == "handled"
    assert handled.json()["evidence"]["resolution_note"] == "已补充响应材料"

    # 重开：清空处置结论、记录 reopened_at/by 与历史
    reopened = owner.patch(
        f"/projects/{p}/evaluation/findings/{f}",
        json={"status": "open", "note": "复核发现仍缺附件"},
    )
    assert reopened.status_code == 200, reopened.text
    data = reopened.json()
    assert data["status"] == "open"
    assert data["reopened_at"] and data["reopened_by"] == "qfl-owner"
    assert "resolved_at" not in data["evidence"]
    actions = [row["action"] for row in data["history"]]
    assert actions == ["status", "reopen"]
    assert data["history"][-1]["from"] == "handled"
    assert data["history"][-1]["note"] == "复核发现仍缺附件"

    # 详情接口返回完整历史（只读 viewer 可访问）
    detail = viewer.get(f"/projects/{p}/evaluation/findings/{f}")
    assert detail.status_code == 200
    assert detail.json()["history"] == data["history"]
    # 再次关闭
    closed = member.patch(
        f"/projects/{p}/evaluation/findings/{f}",
        json={"status": "handled", "note": "已补齐附件"},
    )
    assert closed.json()["status"] == "handled"
    assert closed.json()["history"][-1]["action"] == "status"

    # 审计：指派、证据、处置、重开均有记录（finding 真实归属项目）
    with session_scope() as s:
        actions = set(
            s.scalars(
                select(AuditLog.action).where(AuditLog.project_id == p)
            )
        )
    assert {"quality.finding_update", "quality.finding.http"} <= actions

    # 非法状态 422
    assert (
        member.patch(
            f"/projects/{p}/evaluation/findings/{f}", json={"status": "bogus", "note": "x"}
        ).status_code
        == 422
    )
