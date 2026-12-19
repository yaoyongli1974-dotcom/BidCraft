"""v0.35.3 RC2 P0：HTTP / CLI / MCP 强制最终交付权限统一。

* HTTP：owner/admin 可强制（原因 ≥4 字 + 审计），editor/viewer → 403；
* CLI：本机管理员边界，显式 ``--force`` + 原因 + 审计（source=cli）；
* MCP：没有可信的项目角色上下文 → force=true 一律拒绝（fail-closed）；
* 直接调用交付服务：force=True 缺少 authorize_force 回调 → 403，原因过短 → 400。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.final_delivery import FinalDeliveryError, deliver_final  # noqa: E402
from bidcraft.models import AuditLog, FinalDelivery  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v0353_export_purpose_channels import (  # noqa: E402
    _draft_digest,
    _published_rows,
    _seed_final_evidence,
)

ADMIN = ("admin", "test-admin")
PASSWORD = "fd-auth-pass-1"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def build_ctx(db):
    """无交付证据的项目 + 四种角色（admin 自动为项目 owner；另有 super_admin 成员）。"""

    admin = _login(*ADMIN)
    for name in ("fa-owner", "fa-admin", "fa-editor", "fa-viewer"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("fa-owner")
    project = owner.post(
        "/projects", json={"name": "强制最终交付权限项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    owner.post(f"/projects/{project}/members", json={"username": "fa-editor", "role": "editor"})
    owner.post(f"/projects/{project}/members", json={"username": "fa-viewer", "role": "viewer"})
    # 系统超管（ROLE_SUPER_ADMIN，经 /admin/users role='admin' 创建）在任意项目上
    # 的 effective role 为 "admin"（authorization.resolve_role）→ 可强制最终交付。
    super_admin_resp = admin.post(
        "/admin/users",
        json={"username": "fa-superadmin", "display_name": "fa-superadmin", "password": PASSWORD, "role": "super_admin"},
    )
    assert super_admin_resp.status_code == 201, super_admin_resp.text
    from bidcraft.models import Fact, OutlineNode, Section

    with session_scope() as s:
        node = OutlineNode(project_id=project, heading="技术方案", position=1)
        s.add(node)
        s.flush()
        body = (
            "投标人名称：某某建设有限公司，项目名称：强制最终交付权限项目。\n\n"
            "本方案技术完整、施工组织合理、质量保证措施到位。"
            "投标报价：人民币 1500000 元（大写：壹佰伍拾万元整）。\n\n"
            "| 序号 | 分项名称 | 金额（元） |\n| --- | --- | --- |\n| 1 | 技术方案实施 | 1500000 |"
        )
        s.add(
            Section(
                node_id=node.id,
                body=body,
                status="written",
                words=len(body),
                review_status="confirmed",
            )
        )
        for key, value in (
            ("project.name", "强制最终交付权限项目"),
            ("project.number", "FA-001"),
            ("project.buyer", "业主单位"),
            ("bidder.name", "某某建设有限公司"),
        ):
            s.add(
                Fact(
                    project_id=project,
                    key=key,
                    value=value,
                    status="manual",
                    confidence=1.0,
                    source_quote="test fixture",
                )
            )
    return {
        "project": project,
        "owner": owner,
        "admin": _login("fa-superadmin"),
        "editor": _login("fa-editor"),
        "viewer": _login("fa-viewer"),
    }


@pytest.fixture()
def ctx(db):
    return build_ctx(db)


def _final_audit_rows(project: str, action: str = "export.final") -> list[AuditLog]:
    with session_scope() as s:
        return list(
            s.scalars(
                select(AuditLog)
                .where(AuditLog.project_id == project, AuditLog.action == action)
                .order_by(AuditLog.created_at, AuditLog.id)
            )
        )


def test_http_owner_force_final_with_reason_and_audit(ctx):
    p, owner = ctx["project"], ctx["owner"]
    # 无任何交付证据：普通 final 被 409 拦截；owner 强制需 ≥4 字原因
    short = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "急"},
    )
    assert short.status_code == 400, short.text
    assert _published_rows(p) == []
    forced = owner.post(
        f"/projects/{p}/export",
        json={
            "format": "docx",
            "purpose": "final",
            "force": True,
            "force_reason": "业主书面同意按现稿先行交付",
        },
    )
    assert forced.status_code == 200, forced.text
    rows = _published_rows(p)
    assert len(rows) == 1 and rows[0].forced is True
    assert rows[0].force_reason == "业主书面同意按现稿先行交付"
    logs = _final_audit_rows(p)
    assert logs, "强制最终交付必须写 export.final 审计"
    detail = logs[-1].detail
    assert detail["source"] == "http"
    assert detail["forced"] is True
    assert detail["force_reason"] == "业主书面同意按现稿先行交付"
    assert detail["actor"] == "fa-owner"
    assert detail["user_id"]
    assert detail["sha256"] == rows[0].published_sha256


def test_http_admin_force_final_allowed(ctx):
    p, admin_member = ctx["project"], ctx["admin"]
    forced = admin_member.post(
        f"/projects/{p}/export",
        json={
            "format": "docx",
            "purpose": "final",
            "force": True,
            "force_reason": "管理员依据客户确认强制交付",
        },
    )
    assert forced.status_code == 200, forced.text
    logs = _final_audit_rows(p)
    assert logs[-1].detail["forced"] is True and logs[-1].detail["source"] == "http"


def test_http_editor_and_viewer_force_final_rejected(ctx):
    p, project_roles = ctx["project"], ctx
    for role in ("editor", "viewer"):
        client = project_roles[role]
        resp = client.post(
            f"/projects/{p}/export",
            json={
                "format": "docx",
                "purpose": "final",
                "force": True,
                "force_reason": "普通成员试图强制最终交付",
            },
        )
        assert resp.status_code == 403, f"{role}: {resp.text}"
    assert _published_rows(p) == []
    assert _final_audit_rows(p) == [], "被拒绝的强制请求不得留下成功审计"


def test_cli_normal_and_force_final_with_audit(ctx, monkeypatch):
    from bidcraft.cli import app

    p = ctx["project"]
    digest = _draft_digest({"client": ctx["owner"], "project": p})
    _seed_final_evidence(p, digest)
    runner = CliRunner()
    # 正常 final（无 force）
    ok = runner.invoke(app, ["export", p, "--format", "docx", "--purpose", "final"])
    assert ok.exit_code == 0, ok.output
    rows = _published_rows(p)
    assert len(rows) == 1 and rows[0].forced is False and rows[0].published_sha256 == digest
    # CLI 强制 final：交给服务的 authorize_force 必须是显式的本机管理员回调
    seen: dict[str, object] = {}
    import bidcraft.cli as cli_module
    import bidcraft.final_delivery as fd_module

    real = fd_module.deliver_final

    def spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(fd_module, "deliver_final", spy)
    _ = cli_module
    forced = runner.invoke(
        app,
        [
            "export",
            p,
            "--format",
            "docx",
            "--purpose",
            "final",
            "--force",
            "--force-reason",
            "本机管理员确认按现稿交付",
        ],
    )
    assert forced.exit_code == 0, forced.output
    assert callable(seen.get("authorize_force")), "CLI 强制最终交付必须传入显式授权回调"
    assert seen.get("source") == "cli"
    forced_rows = [row for row in _published_rows(p) if row.forced]
    assert len(forced_rows) == 1
    logs = _final_audit_rows(p)
    assert logs[-1].detail["source"] == "cli"
    assert logs[-1].detail["forced"] is True
    assert logs[-1].detail["force_reason"] == "本机管理员确认按现稿交付"
    assert logs[-1].detail["actor"] == "system"
    # 原因过短 → 失败
    bad = runner.invoke(
        app,
        ["export", p, "--format", "docx", "--purpose", "final", "--force", "--force-reason", "急"],
    )
    assert bad.exit_code == 1
    assert "4 个字" in bad.output


def test_mcp_force_final_denied_by_default(ctx):
    from bidcraft.mcp import handle_message

    p = ctx["project"]
    digest = _draft_digest({"client": ctx["owner"], "project": p})
    _seed_final_evidence(p, digest)
    for readonly in (False, True):
        resp = handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "export_document",
                    "arguments": {
                        "ref": p,
                        "format": "docx",
                        "purpose": "final",
                        "force": True,
                        "force_reason": "MCP 试图强制最终交付",
                    },
                },
            },
            readonly=readonly,
        )
        assert resp["result"]["isError"] is True
        text = resp["result"]["content"][0]["text"]
        assert "强制" in text or "只读" in text or "MCP" in text
    assert _published_rows(p) == []
    # MCP 无 force 的 normal final 仍可用
    ok = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "export_document",
                "arguments": {"ref": p, "format": "docx", "purpose": "final"},
            },
        }
    )
    assert ok["result"]["isError"] is False, ok
    assert len(_published_rows(p)) == 1


def test_deliver_final_force_without_context_fails_closed(db):
    """服务层：force=True 但没有 authorize_force 回调 → 403，且不建记录。"""

    with pytest.raises(FinalDeliveryError) as exc:
        deliver_final(
            project_id="any-project",
            fmt="docx",
            actor="tester",
            source="mcp",
            force=True,
            force_reason="缺少授权上下文",
        )
    assert exc.value.status == 403
    assert "授权上下文" in exc.value.message
    # 即使有回调，原因过短也拒绝（400）
    with pytest.raises(FinalDeliveryError) as exc2:
        deliver_final(
            project_id="any-project",
            fmt="docx",
            actor="tester",
            source="http",
            force=True,
            force_reason="急",
            authorize_force=lambda: None,
        )
    assert exc2.value.status == 400
    with session_scope() as s:
        assert list(s.scalars(select(FinalDelivery))) == []
