"""P0-02 导出门禁：交付质检状态机、强制导出与豁免审计、文件变更失效。"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AuditLog, DeliveryArtifact, OutlineNode, Section  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "dq-gate-pass-1"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def make_docx_bytes(paragraphs: list[str]) -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("第一章 技术方案", level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.fixture()
def ctx(db):
    admin = _login(*ADMIN)
    for name in ("dg-owner", "dg-editor", "dg-viewer"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("dg-owner")
    p = owner.post(
        "/projects", json={"name": "交付门禁项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    owner.post(f"/projects/{p}/members", json={"username": "dg-editor", "role": "editor"})
    owner.post(f"/projects/{p}/members", json={"username": "dg-viewer", "role": "viewer"})
    with session_scope() as ses:
        node = OutlineNode(project_id=p, heading="技术方案", position=1)
        ses.add(node)
        ses.flush()
        body = "本项目技术方案完整，施工组织合理，质量保证措施到位。"
        ses.add(
            Section(
                node_id=node.id,
                body=body,
                status="written",
                words=len(body),
                review_status="confirmed",
            )
        )
    return {
        "owner": owner,
        "editor": _login("dg-editor"),
        "viewer": _login("dg-viewer"),
        "project": p,
    }


def _upload(client: TestClient, project: str, data: bytes):
    return client.post(
        f"/projects/{project}/delivery-quality/checks",
        files={"file": ("bid.docx", data, "application/octet-stream")},
    )


def test_export_unchanged_without_artifact_and_blocked_with_failed_check(ctx):
    p, owner, editor = ctx["project"], ctx["owner"], ctx["editor"]
    # 尚未登记交付件：历史导出行为不变
    baseline = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert baseline.status_code == 200, baseline.text
    assert baseline.content[:2] == b"PK"

    check = _upload(owner, p, make_docx_bytes(["占位：{{待填:投标人名称}}"]))
    assert check.status_code == 201
    assert check.json()["status"] in {"needs_fix", "blocked"}

    blocked = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert blocked.status_code == 409
    assert "质检" in blocked.json()["detail"] or "交付" in blocked.json()["detail"]

    # 普通成员 force 被拒（owner/admin 权限校验），不产生 force 审计
    forced_editor = editor.post(
        f"/projects/{p}/export",
        json={"format": "docx", "force": True, "force_reason": "赶时间先交付"},
    )
    assert forced_editor.status_code == 403
    with session_scope() as s:
        assert not list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery_qa.force"))
        )
    # owner 强制导出必须填写足够长的原因
    short = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "force": True, "force_reason": "急"},
    )
    assert short.status_code == 400
    forced = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "force": True, "force_reason": "客户书面确认可按现稿交付"},
    )
    assert forced.status_code == 200, forced.text
    with session_scope() as s:
        logs = list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery_qa.force"))
        )
    assert len(logs) == 1
    detail = logs[0].detail
    assert detail["artifact_sha256"] == check.json()["artifact_sha256"]
    assert detail["reason"] == "客户书面确认可按现稿交付"
    assert isinstance(detail["overridden_findings"], list)
    assert detail["overridden_findings"], "被越过的 finding 必须逐条留痕"


def test_waiver_permissions_audit_and_stale_invalidation(ctx):
    p, owner, editor = ctx["project"], ctx["owner"], ctx["editor"]
    data = make_docx_bytes(["占位：{{待填:投标人名称}}"])
    check = _upload(owner, p, data)
    assert check.status_code == 201
    check_id = check.json()["id"]
    artifact_id = check.json()["artifact_id"]

    # 普通成员不能豁免
    denied = editor.post(
        f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
        json={"reason": "我认为可以交付"},
    )
    assert denied.status_code == 403
    # 原因过短
    assert (
        owner.post(
            f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
            json={"reason": "ok"},
        ).status_code
        == 400
    )
    # owner 豁免成功，写 waived 行与完整审计
    waived = owner.post(
        f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
        json={"reason": "客户确认保留占位由人工线下补齐"},
    )
    assert waived.status_code == 200, waived.text
    assert waived.json()["waived_by"] == "dg-owner"
    with session_scope() as s:
        logs = list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery_qa.waive"))
        )
    assert len(logs) == 1
    assert logs[0].detail["waiver_id"] == waived.json()["id"]
    assert logs[0].detail["artifact_sha256"] == check.json()["artifact_sha256"]
    assert logs[0].detail["overridden_findings"]

    status = owner.get(f"/projects/{p}/delivery-quality/status").json()
    assert status["state"] == "waived"
    exported = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert exported.status_code == 200, exported.text

    # 磁盘文件被替换 → 豁免失效、旧报告不再代表新文件
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        path = artifact.stored_path
    with open(path, "wb") as handle:
        handle.write(make_docx_bytes(["内容已被替换的新版本"]))
    blocked = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert blocked.status_code == 409
    stale_waive = owner.post(
        f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
        json={"reason": "再豁免一次旧报告"},
    )
    assert stale_waive.status_code == 409
    detail = owner.get(f"/projects/{p}/delivery-quality/checks/{check_id}").json()
    assert detail["stale"] is True
    assert detail["state"] == "blocked"


def test_cross_project_check_isolation(ctx, db):
    p, owner = ctx["project"], ctx["owner"]
    admin = _login(*ADMIN)
    other = owner.post(
        "/projects", json={"name": "另一个门禁项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    check = _upload(owner, p, make_docx_bytes(["正常内容"]))
    assert check.status_code == 201
    check_id = check.json()["id"]
    # 用另一个项目的 ref 访问该 check → 404
    assert owner.get(f"/projects/{other}/delivery-quality/checks/{check_id}").status_code == 404
    assert (
        owner.post(
            f"/projects/{other}/delivery-quality/checks/{check_id}/waive",
            json={"reason": "跨项目豁免尝试"},
        ).status_code
        == 404
    )
    _ = admin
