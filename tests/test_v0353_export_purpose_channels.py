"""v0.35.3 P2-01：HTTP / CLI / MCP 导出 purpose 语义统一。"""

from __future__ import annotations

import hashlib

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import (  # noqa: E402
    AnonymizationJob,
    AuditLog,
    BidMilestone,
    Fact,
    FinalDelivery,
    OutlineNode,
    Section,
)

ADMIN = ("admin", "test-admin")
PROJECT_NAME = "purpose 统一项目"


def _login() -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
    assert resp.status_code == 200, resp.text
    return client


@pytest.fixture()
def ctx(db):
    client = _login()
    project_id = client.post(
        "/projects", json={"name": PROJECT_NAME, "package": "weakcurrent-cabling"}
    ).json()["id"]
    with session_scope() as s:
        node = OutlineNode(project_id=project_id, heading="技术方案", position=1)
        s.add(node)
        s.flush()
        body = (
            f"投标人名称：某某建设有限公司，项目名称：{PROJECT_NAME}。\n\n"
            "本方案技术完整、施工组织合理、质量保证措施到位。"
            "投标报价：人民币 1000000 元（大写：壹佰万元整）。\n\n"
            "| 序号 | 分项名称 | 金额（元） |\n| --- | --- | --- |\n| 1 | 技术方案实施 | 1000000 |"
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
            ("project.name", PROJECT_NAME),
            ("project.number", "PP-001"),
            ("project.buyer", "业主单位"),
            ("bidder.name", "某某建设有限公司"),
        ):
            s.add(
                Fact(
                    project_id=project_id,
                    key=key,
                    value=value,
                    status="manual",
                    confidence=1.0,
                    source_quote="test fixture",
                )
            )
    return {"client": client, "project": project_id}


def _draft_digest(ctx) -> str:
    draft = ctx["client"].post(
        f"/projects/{ctx['project']}/export", json={"format": "docx", "purpose": "draft"}
    )
    assert draft.status_code == 200, draft.text
    return hashlib.sha256(draft.content).hexdigest()


def _seed_final_evidence(project: str, digest: str) -> None:
    from bidcraft.collaboration import workflow as wf

    with session_scope() as s:
        s.add(
            AnonymizationJob(
                project_id=project,
                source_kind="upload",
                source_filename="original.docx",
                source_sha256="f" * 64,
                status="applied",
                passed=True,
                sanitized_filename="sanitized.docx",
                sanitized_sha256=digest,
                sanitized_stored_path="",
                rules_version="anonymize-v1",
                applied_by="system",
            )
        )
        wf.seed_default_milestones(s, project, actor={"username": "system"})
        s.flush()
        for key in (
            "registration",
            "analysis",
            "decision",
            "scheme",
            "commercial",
            "review",
            "blind_check",
            "final_qa",
            "delivery",
        ):
            row = s.scalar(
                select(BidMilestone).where(
                    BidMilestone.project_id == project, BidMilestone.key == key
                )
            )
            if row is not None:
                row.status = "done"


def _published_rows(project: str) -> list[FinalDelivery]:
    with session_scope() as s:
        return list(
            s.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == project,
                    FinalDelivery.status == "published",
                )
            )
        )


def test_http_and_mcp_final_share_same_semantics_and_document(ctx):
    """HTTP purpose=final 与 MCP purpose=final 走同一最终交付服务，输出相同指纹。"""

    from bidcraft.mcp import handle_message

    project = ctx["project"]
    # 无暗标证据：MCP final 被拦（不得把 draft 包成 final 成功）
    denied = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "export_document",
                "arguments": {"ref": project, "format": "docx", "purpose": "final"},
            },
        }
    )
    assert denied["result"]["isError"] is True
    assert _published_rows(project) == []

    digest = _draft_digest(ctx)
    _seed_final_evidence(project, digest)

    # MCP final → 200/成功，指纹与 draft 渲染一致，写 export.final 审计 source=mcp
    ok = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "export_document",
                "arguments": {"ref": project, "format": "docx", "purpose": "final"},
            },
        }
    )
    assert ok["result"]["isError"] is False
    import json

    payload = json.loads(ok["result"]["content"][0]["text"])
    assert payload["purpose"] == "final"
    assert payload["sha256"] == digest
    assert payload["path"].endswith(".docx")

    # HTTP final 与 MCP final 结果一致（同一 SHA256、同一发布语义）
    http_final = ctx["client"].post(
        f"/projects/{project}/export", json={"format": "docx", "purpose": "final"}
    )
    assert http_final.status_code == 200, http_final.text
    assert hashlib.sha256(http_final.content).hexdigest() == digest
    rows = _published_rows(project)
    assert len(rows) >= 2
    assert {row.published_sha256 for row in rows} == {digest}
    with session_scope() as s:
        sources = [
            row.detail.get("source")
            for row in s.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == project, AuditLog.action == "export.final"
                )
            )
        ]
    assert "mcp" in sources and "http" in sources


def test_cli_purpose_draft_preview_final(ctx):
    from typer.testing import CliRunner

    from bidcraft.cli import app

    project = ctx["project"]
    runner = CliRunner()
    # 默认 draft：写 output/bid.docx；显式 preview 等价（不生成 final 交付）
    draft = runner.invoke(app, ["export", project, "--format", "docx"])
    assert draft.exit_code == 0, draft.output
    preview = runner.invoke(app, ["export", project, "--format", "docx", "--purpose", "preview"])
    assert preview.exit_code == 0, preview.output
    assert _published_rows(project) == []

    # final 无证据被拦
    blocked = runner.invoke(app, ["export", project, "--format", "docx", "--purpose", "final"])
    assert blocked.exit_code == 1
    assert "最终交付" in blocked.output or "暗标" in blocked.output or "质检" in blocked.output
    assert _published_rows(project) == []

    digest = _draft_digest(ctx)
    _seed_final_evidence(project, digest)
    final = runner.invoke(app, ["export", project, "--format", "docx", "--purpose", "final"])
    assert final.exit_code == 0, final.output
    rows = _published_rows(project)
    assert len(rows) == 1
    assert rows[0].published_sha256 == digest
    with session_scope() as s:
        audit_row = s.scalar(
            select(AuditLog).where(
                AuditLog.project_id == project, AuditLog.action == "export.final"
            )
        )
        assert audit_row is not None and audit_row.detail.get("source") == "cli"

    # 非法 purpose
    bad = runner.invoke(app, ["export", project, "--format", "docx", "--purpose", "bogus"])
    assert bad.exit_code == 1


def test_mcp_default_purpose_is_draft_and_xlsx_final_rejected(ctx):
    import json

    from bidcraft.mcp import handle_message

    project = ctx["project"]
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "export_document",
                "arguments": {"ref": project, "format": "docx"},
            },
        }
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert "purpose" not in payload or payload.get("purpose") == "draft"
    assert _published_rows(project) == []

    # xlsx 不支持 final（final 只支持 docx/pdf）
    xlsx_final = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "export_document",
                "arguments": {"ref": project, "format": "xlsx", "purpose": "final"},
            },
        }
    )
    assert xlsx_final["result"]["isError"] is True
    assert "docx" in xlsx_final["result"]["content"][0]["text"]
