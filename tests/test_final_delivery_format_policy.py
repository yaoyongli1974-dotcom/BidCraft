"""v0.35.3 RC2 P0：PDF 最终交付能力边界。

在具备 PDF 原生暗标脱敏与证据绑定能力之前：
* DOCX final 正常进入统一最终交付服务；
* PDF draft / preview 正常工作；
* PDF final 在 HTTP / CLI / MCP 三个入口统一拒绝（稳定文案 + 状态码）；
* 直接调用交付服务也不能绕过格式策略。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

import sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

from sqlalchemy import select  # noqa: E402

from bidcraft.db import session_scope  # noqa: E402
from bidcraft.final_delivery import (  # noqa: E402
    FINAL_FORMATS,
    PDF_FINAL_MESSAGE,
    UNSUPPORTED_FINAL_FORMATS,
    FinalDeliveryError,
    deliver_final,
)
from bidcraft.models import FinalDelivery  # noqa: E402

sys.path.insert(0, str(_Path(__file__).resolve().parent))
from test_v0353_export_purpose_channels import (  # noqa: E402
    _draft_digest,
    _published_rows,
    _seed_final_evidence,
    ctx,  # noqa: F401 - pytest fixture
)


def _pdf_draft_supported(client, project: str) -> bool:
    resp = client.post(f"/projects/{project}/export", json={"format": "pdf", "purpose": "draft"})
    if resp.status_code == 200:
        return resp.content[:4] == b"%PDF"
    assert resp.status_code == 500 and ("LibreOffice" in resp.text or "转换" in resp.text), resp.text
    return False


def test_format_policy_constants():
    assert FINAL_FORMATS == ("docx",)
    assert "pdf" in UNSUPPORTED_FINAL_FORMATS
    assert "PDF 暂不支持作为正式最终交付件" in PDF_FINAL_MESSAGE


def test_docx_final_enters_unified_service(ctx):  # noqa: F811
    project = ctx["project"]
    digest = _draft_digest(ctx)
    _seed_final_evidence(project, digest)
    resp = ctx["client"].post(f"/projects/{project}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 200, resp.text
    rows = _published_rows(project)
    assert len(rows) == 1 and rows[0].published_sha256 == digest


def test_pdf_draft_and_preview_still_work(ctx):  # noqa: F811
    project = ctx["project"]
    # draft 可用（真实 PDF 或明确提示缺少 LibreOffice，两种环境都不得被格式策略拦截）
    pdf_draft = _pdf_draft_supported(ctx["client"], project)
    preview = ctx["client"].post(
        f"/projects/{project}/export", json={"format": "pdf", "purpose": "preview"}
    )
    if pdf_draft:
        assert preview.status_code == 200, preview.text
        assert preview.content[:4] == b"%PDF"
    else:
        assert preview.status_code == 500, preview.text
    assert _published_rows(project) == [], "draft/preview 不得产生正式交付件"


def test_pdf_final_rejected_http_with_stable_message(ctx):  # noqa: F811
    project = ctx["project"]
    digest = _draft_digest(ctx)
    _seed_final_evidence(project, digest)
    for force in (False, True):
        body = {"format": "pdf", "purpose": "final"}
        if force:
            body.update({"force": True, "force_reason": "客户要求 PDF 正式交付"})
        resp = ctx["client"].post(f"/projects/{project}/export", json=body)
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == PDF_FINAL_MESSAGE
    assert _published_rows(project) == []


def test_pdf_final_rejected_cli(ctx):  # noqa: F811
    from typer.testing import CliRunner

    from bidcraft.cli import app

    project = ctx["project"]
    digest = _draft_digest(ctx)
    _seed_final_evidence(project, digest)
    runner = CliRunner()
    result = runner.invoke(app, ["export", project, "--format", "pdf", "--purpose", "final"])
    assert result.exit_code == 1
    assert "PDF 暂不支持作为正式最终交付件" in result.output
    assert _published_rows(project) == []
    # CLI 的 draft PDF 不被格式策略拦截
    draft = runner.invoke(app, ["export", project, "--format", "pdf"])
    assert "暂不支持作为正式最终交付件" not in draft.output


def test_pdf_final_rejected_mcp(ctx):  # noqa: F811
    from bidcraft.mcp import handle_message

    project = ctx["project"]
    digest = _draft_digest(ctx)
    _seed_final_evidence(project, digest)
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "export_document",
                "arguments": {"ref": project, "format": "pdf", "purpose": "final"},
            },
        }
    )
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert "PDF" in text
    assert _published_rows(project) == []


def test_direct_service_call_cannot_bypass_pdf_policy(db):
    """直接调用 deliver_final(fmt='pdf') 同样被拒绝（策略在服务层，不在路由层）。"""

    with pytest.raises(FinalDeliveryError) as exc:
        deliver_final(project_id="any-project", fmt="pdf", actor="tester", source="test")
    assert exc.value.status == 400
    assert exc.value.message == PDF_FINAL_MESSAGE
    with session_scope() as s:
        assert list(s.scalars(select(FinalDelivery))) == []
