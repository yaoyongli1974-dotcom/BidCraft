"""脱敏 HTTP 端点：权限、扫描/确认/执行/报告工作流与并发约束。"""

from __future__ import annotations

import hashlib

import pytest

pytest.importorskip("fastapi")

PASSWORD = "anon-api-pass"
ADMIN = ("admin", "test-admin")


def _login(username, password=PASSWORD):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def _make_docx(path, company="北京华宇建设有限公司"):
    from docx import Document

    d = Document()
    d.add_paragraph(f"投标人名称：{company}")
    d.add_paragraph("联系人：王五")
    d.add_paragraph("联系电话：13812345678")
    d.add_paragraph("技术方案：水平布线采用Cat6A线缆。")
    d.save(str(path))
    return path


@pytest.fixture()
def ctx(db, tmp_path):
    admin = _login(*ADMIN)
    for name in ("anon-owner", "anon-viewer", "anon-outsider"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("anon-owner")
    project = owner.post(
        "/projects", json={"name": "脱敏项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    return {
        "admin": admin,
        "owner": owner,
        "viewer": _login("anon-viewer"),
        "outsider": _login("anon-outsider"),
        "project": project,
    }


def _upload_scan(ctx, docx_path):
    with open(docx_path, "rb") as handle:
        return ctx["owner"].post(
            f"/projects/{ctx['project']}/anonymization/scan",
            files={"file": ("标书.docx", handle, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )


def test_scan_confirm_apply_report_workflow(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    source_sha = hashlib.sha256(docx.read_bytes()).hexdigest()
    resp = _upload_scan(ctx, docx)
    assert resp.status_code == 201, resp.text
    job = resp.json()
    assert job["status"] == "scanned"
    assert job["source_sha256"] == source_sha
    findings = job["findings"]
    assert findings, "必须扫描到身份信息"
    assert any(f["category"] == "company" and f["risk"] == "high" for f in findings)
    assert job["counts"]["pending"] == len(findings)

    job_id = job["id"]
    detail = ctx["owner"].get(f"/projects/{ctx['project']}/anonymization/{job_id}")
    assert detail.status_code == 200
    assert len(detail.json()["findings"]) == len(findings)

    # 确认全部（高风险逐条显式 confirmed）
    verdicts = [{"id": f["id"], "verdict": "confirmed", "action": f["action"]} for f in findings]
    confirmed = ctx["owner"].post(
        f"/projects/{ctx['project']}/anonymization/{job_id}/confirm", json={"verdicts": verdicts}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["counts"]["pending"] == 0

    applied = ctx["owner"].post(f"/projects/{ctx['project']}/anonymization/{job_id}/apply", json={})
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["status"] == "applied"
    assert body["passed"] is True
    assert body["sanitized_sha256"] and body["sanitized_sha256"] != source_sha
    assert body["residual"] == []
    # 响应不泄漏服务器内部路径
    assert str(tmp_path) not in applied.text

    # 原文件指纹不变
    assert hashlib.sha256(docx.read_bytes()).hexdigest() == source_sha

    report = ctx["owner"].get(f"/projects/{ctx['project']}/anonymization/{job_id}/report")
    assert report.status_code == 200
    payload = report.json()
    assert payload["passed"] is True
    assert payload["counts"]["found"] >= 1

    md = ctx["owner"].get(f"/projects/{ctx['project']}/anonymization/{job_id}/report?format=markdown")
    assert md.status_code == 200
    assert "文档脱敏报告" in md.text


def test_apply_without_confirmation_marks_not_passed(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    resp = _upload_scan(ctx, docx)
    job = resp.json()
    job_id = job["id"]
    # 不做任何确认直接 apply：高风险保留原文，任务不能显示通过
    applied = ctx["owner"].post(f"/projects/{ctx['project']}/anonymization/{job_id}/apply", json={})
    assert applied.status_code == 200
    body = applied.json()
    assert body["passed"] is False
    assert body["high_risk_unconfirmed"] >= 1
    # 报告同样不能显示通过
    report = ctx["owner"].get(f"/projects/{ctx['project']}/anonymization/{job_id}/report").json()
    assert report["passed"] is False


def test_reject_and_keep_verdicts(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    job = _upload_scan(ctx, docx).json()
    findings = job["findings"]
    verdicts = []
    for f in findings:
        if f["category"] == "contact":
            verdicts.append({"id": f["id"], "verdict": "rejected", "note": "误报，招标方联系人"})
        else:
            verdicts.append({"id": f["id"], "verdict": "kept"})
    confirmed = ctx["owner"].post(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/confirm", json={"verdicts": verdicts}
    )
    assert confirmed.status_code == 200
    applied = ctx["owner"].post(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/apply", json={}
    )
    body = applied.json()
    assert body["status"] == "applied"
    # 全部 rejected/kept：没有任何改写，residual 仍在但不算通过
    assert body["passed"] is False


def test_viewer_and_outider_permissions(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    project = ctx["project"]
    # 项目外成员：404（不泄露存在性）
    with open(docx, "rb") as handle:
        resp = ctx["outsider"].post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("x.docx", handle, "application/octet-stream")},
        )
    assert resp.status_code == 404
    assert ctx["outsider"].get(f"/projects/{project}/anonymization").status_code == 404
    # viewer 加入项目：可读，不可写
    ctx["owner"].post(
        f"/projects/{project}/members", json={"username": "anon-viewer", "role": "viewer"}
    )
    assert ctx["viewer"].get(f"/projects/{project}/anonymization").status_code == 200
    with open(docx, "rb") as handle:
        resp = ctx["viewer"].post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("x.docx", handle, "application/octet-stream")},
        )
    assert resp.status_code == 403
    # 未登录：401
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    anon_client = TestClient(create_app())
    assert anon_client.get(f"/projects/{project}/anonymization").status_code == 401


def test_upload_validation(ctx, tmp_path):
    project = ctx["project"]
    # 非 DOCX 扩展名
    bad = tmp_path / "fake.txt"
    bad.write_text("hello")
    with open(bad, "rb") as handle:
        resp = ctx["owner"].post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("fake.txt", handle, "text/plain")},
        )
    assert resp.status_code == 400
    # 超过 50MB
    big = tmp_path / "big.docx"
    big.write_bytes(b"PK" + b"\x00" * (50 * 1024 * 1024 + 1))
    with open(big, "rb") as handle:
        resp = ctx["owner"].post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("big.docx", handle, "application/octet-stream")},
        )
    assert resp.status_code == 413


def test_concurrent_scan_rejected(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    first = _upload_scan(ctx, docx)
    assert first.status_code == 201
    # 同项目第一个任务还未 apply/cancel：再次扫描必须 409
    second = _upload_scan(ctx, docx)
    assert second.status_code == 409
    # 结束后（cancel）可再次发起
    cancelled = ctx["owner"].delete(
        f"/projects/{ctx['project']}/anonymization/{first.json()['id']}"
    )
    assert cancelled.status_code == 200
    third = _upload_scan(ctx, docx)
    assert third.status_code == 201


def test_scan_ref_source_file(ctx, tmp_path):
    from bidcraft.db import session_scope
    from bidcraft.models import SourceFile

    docx = _make_docx(tmp_path / "stored.docx")
    with session_scope() as db:
        source = SourceFile(
            project_id=ctx["project"],
            role="tender",
            filename="stored.docx",
            stored_path=str(docx),
            size=docx.stat().st_size,
            parse_state="ready",
        )
        db.add(source)
        db.flush()
        source_id = source.id
    resp = ctx["owner"].post(
        f"/projects/{ctx['project']}/anonymization/scan-ref",
        json={"source_file_id": source_id},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["source_kind"] == "source"
    # 结束第一个任务，避免并发约束拦截后续用例
    ctx["owner"].delete(f"/projects/{ctx['project']}/anonymization/{resp.json()['id']}")
    # 未知 source_file_id：404
    resp = ctx["owner"].post(
        f"/projects/{ctx['project']}/anonymization/scan-ref",
        json={"source_file_id": "no-such-id"},
    )
    assert resp.status_code == 404
    # 两者都缺：400
    resp = ctx["owner"].post(
        f"/projects/{ctx['project']}/anonymization/scan-ref", json={}
    )
    assert resp.status_code == 400


def test_cross_project_job_isolation(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    job = _upload_scan(ctx, docx).json()
    other = ctx["owner"].post(
        "/projects", json={"name": "另一项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    resp = ctx["owner"].get(f"/projects/{other}/anonymization/{job['id']}")
    assert resp.status_code == 404
