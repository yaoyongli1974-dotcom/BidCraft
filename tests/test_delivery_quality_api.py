"""P0-02 API：交付质检上传/历史/报告/异步任务/权限。"""

from __future__ import annotations

import hashlib
import io

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from bidcraft.api import create_app  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "dq-api-pass-1"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def make_docx_bytes(paragraphs: list[str], heading: str = "第一章 技术方案") -> bytes:
    from docx import Document

    document = Document()
    document.add_heading(heading, level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.fixture()
def ctx(db):
    admin = _login(*ADMIN)
    for name in ("dq-owner", "dq-editor", "dq-viewer", "dq-outsider"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("dq-owner")
    p = owner.post(
        "/projects", json={"name": "交付质检API项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    for username, role in (("dq-editor", "editor"), ("dq-viewer", "viewer")):
        assert (
            owner.post(f"/projects/{p}/members", json={"username": username, "role": role}).status_code
            == 201
        )
    return {
        "owner": owner,
        "editor": _login("dq-editor"),
        "viewer": _login("dq-viewer"),
        "outsider": _login("dq-outsider"),
        "project": p,
    }


def _upload(client: TestClient, project: str, data: bytes, name: str = "bid.docx"):
    return client.post(
        f"/projects/{project}/delivery-quality/checks",
        files={"file": (name, data, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )


def test_upload_check_list_detail_report_and_status(ctx):
    p = ctx["project"]
    owner = ctx["owner"]
    data = make_docx_bytes(["本项目建设内容完整。", "占位：{{待填:投标人名称}}"])
    resp = _upload(owner, p, data)
    assert resp.status_code == 201, resp.text
    check = resp.json()
    assert check["artifact_sha256"] == hashlib.sha256(data).hexdigest()
    assert check["status"] in {"needs_fix", "blocked"}
    assert check["report_id"]
    assert check["artifact"]["filename"] == "bid.docx"
    assert check["report"]["source"] == "delivery"
    assert check["report"]["artifact_sha256"] == check["artifact_sha256"]
    assert check["findings"], "真实文件问题必须产出 finding"
    for finding in check["findings"]:
        assert finding["rule_id"]
        assert finding["sha256"] == check["artifact_sha256"]
        assert "needs_manual" in finding
        assert finding["evidence_quote"]

    listed = owner.get(f"/projects/{p}/delivery-quality/checks")
    assert listed.status_code == 200 and len(listed.json()) == 1
    detail = owner.get(f"/projects/{p}/delivery-quality/checks/{check['id']}")
    assert detail.status_code == 200 and detail.json()["id"] == check["id"]

    fmt_report = owner.get(f"/projects/{p}/delivery-quality/checks/{check['id']}/report?type=format")
    assert fmt_report.status_code == 200
    body = fmt_report.json()
    assert body["report_type"] == "format"
    assert "findings" in body or "report" in body

    status = owner.get(f"/projects/{p}/delivery-quality/status")
    assert status.status_code == 200
    assert status.json()["state"] in {"needs_fix", "blocked"}
    assert status.json()["engaged"] is True

    # JSON 引用同一 artifact 再次质检 → 新检查记录，旧记录保留
    artifact_id = check["artifact_id"]
    again = owner.post(
        f"/projects/{p}/delivery-quality/checks",
        json={"artifact_id": artifact_id, "report_type": "full"},
    )
    assert again.status_code == 201, again.text
    assert again.json()["id"] != check["id"]
    assert len(owner.get(f"/projects/{p}/delivery-quality/checks").json()) == 2


def test_upload_validation_and_permissions(ctx):
    p = ctx["project"]
    owner, viewer, outsider, editor = ctx["owner"], ctx["viewer"], ctx["outsider"], ctx["editor"]
    assert _upload(owner, p, b"not a docx", "evil.txt").status_code == 400
    assert _upload(owner, p, b"plain text", "fake.docx").status_code in {400, 422}
    assert owner.post(f"/projects/{p}/delivery-quality/checks", json={}).status_code == 400
    assert owner.post(f"/projects/{p}/delivery-quality/checks", json={"from_export": True}).status_code == 404
    data = make_docx_bytes(["正常内容"])
    assert _upload(viewer, p, data).status_code == 403
    assert _upload(outsider, p, data).status_code == 404
    # editor 可写
    created = _upload(editor, p, data)
    assert created.status_code == 201
    check_id = created.json()["id"]
    assert viewer.get(f"/projects/{p}/delivery-quality/checks").status_code == 200
    assert outsider.get(f"/projects/{p}/delivery-quality/checks").status_code == 404
    assert outsider.get(f"/projects/{p}/delivery-quality/checks/{check_id}").status_code == 404
    # 错误请求体
    assert editor.post(f"/projects/{p}/delivery-quality/checks", json={"report_type": "bogus"}).status_code == 400


def test_async_delivery_qa_job(db, monkeypatch):
    from sqlalchemy import select

    from bidcraft import workers  # noqa: F401
    from bidcraft.config import settings
    from bidcraft.db import session_scope
    from bidcraft.jobqueue import claim_context, claim_next
    from bidcraft.models import DeliveryQaCheck, Job
    from bidcraft.workers import delivery_quality as worker

    monkeypatch.setattr(settings, "embedded_workers", False)
    owner = _login(*ADMIN)
    p = owner.post(
        "/projects", json={"name": "异步质检项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    data = make_docx_bytes(["异步质检内容"])
    sync = _upload(owner, p, data)
    assert sync.status_code == 201
    artifact_id = sync.json()["artifact_id"]
    resp = owner.post(
        f"/projects/{p}/delivery-quality/checks",
        json={"artifact_id": artifact_id, "async": True},
    )
    assert resp.status_code in {201, 202}, resp.text
    job_id = resp.json()["job_id"]
    claimed = claim_next()
    assert claimed is not None and claimed.id == job_id
    with claim_context(claimed.claim_token or ""):
        worker._run_delivery_qa_job(job_id)
    with session_scope() as s:
        job = s.get(Job, job_id)
        assert job.status == "done", job.message
        assert job.result.get("check_id")
        assert job.result.get("report_id")
        checks = list(
            s.scalars(select(DeliveryQaCheck).where(DeliveryQaCheck.project_id == p))
        )
    assert len(checks) == 2
