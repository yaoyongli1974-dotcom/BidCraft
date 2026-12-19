"""P1-01：暗标扫描/脱敏的真实异步闭环（Job kind='anonymize'）。

* 小文件同步、超阈值/``async=true`` 返回 202 + 队列 Job；
* worker 可分 phase=scan/apply 执行，fencing/取消/重试幂等；
* 并发提交仅一个成功（原子槽位）；
* apply 并发只允许一次。
"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.config import settings  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AnonymizationJob, Job  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "anon-async-pass"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def _docx_bytes(company: str = "北京华宇建设有限公司") -> bytes:
    from docx import Document

    d = Document()
    d.add_paragraph(f"投标人名称：{company}")
    d.add_paragraph("联系电话：13812345678")
    d.add_paragraph("技术方案：Cat6A 布线。")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@pytest.fixture()
def ctx(db, monkeypatch):
    monkeypatch.setattr(settings, "embedded_workers", False)
    admin = _login(*ADMIN)
    resp = admin.post(
        "/admin/users",
        json={"username": "aa-owner", "display_name": "aa-owner", "password": PASSWORD, "role": "manager"},
    )
    assert resp.status_code == 201, resp.text
    owner = _login("aa-owner")
    project = owner.post(
        "/projects", json={"name": "异步脱敏项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    return {"admin": admin, "owner": owner, "project": project}


def _run_job(job_id: str) -> None:
    from bidcraft import workers  # noqa: F401
    from bidcraft.jobqueue import claim_context, claim_next

    claimed = claim_next()
    assert claimed is not None and claimed.id == job_id, "队列里应能认领到任务"
    with claim_context(claimed.claim_token or ""):
        workers._run_anonymize_job(job_id)


def test_async_scan_returns_202_and_worker_completes(ctx):
    project = ctx["project"]
    resp = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan?async=true",
        files={"file": ("bid.docx", _docx_bytes(), "application/octet-stream")},
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "queued" and body["phase"] == "scan"
    job_id = body["job_id"]
    anon_id = body["anonymization_job_id"]
    assert body["job_id"] != body["anonymization_job_id"]

    # 未执行前脱敏任务处于 queued
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{anon_id}").json()
    assert detail["status"] == "queued"

    _run_job(job_id)
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{anon_id}").json()
    assert detail["status"] == "scanned"
    assert detail["findings"]
    with session_scope() as s:
        job = s.get(Job, job_id)
        assert job.status == "done"
        assert job.result["anonymization_job_id"] == anon_id


def test_async_apply_phase_generates_sanitized_copy(ctx):
    project = ctx["project"]
    scan = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan",
        files={"file": ("bid.docx", _docx_bytes(), "application/octet-stream")},
    )
    assert scan.status_code == 201, scan.text
    anon_id = scan.json()["id"]
    verdicts = [{"id": f["id"], "verdict": "confirmed"} for f in scan.json()["findings"]]
    ctx["owner"].post(
        f"/projects/{project}/anonymization/{anon_id}/confirm", json={"verdicts": verdicts}
    )
    resp = ctx["owner"].post(
        f"/projects/{project}/anonymization/{anon_id}/apply?async=true", json={}
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["phase"] == "apply"
    # 占位状态为 applying
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{anon_id}").json()
    assert detail["status"] == "applying"
    _run_job(body["job_id"])
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{anon_id}").json()
    assert detail["status"] == "applied"
    assert detail["passed"] is True
    assert detail["sanitized_sha256"]
    # 再次运行同一 Job 是幂等的（不重新生成新副本/不报错）
    with session_scope() as s:
        job = s.get(Job, body["job_id"])
        job.status = "running"
        job.claim_token = "retry-token"
    from bidcraft.jobqueue import claim_context

    with claim_context("retry-token"):
        from bidcraft.workers import _run_anonymize_job

        _run_anonymize_job(body["job_id"])
    again = ctx["owner"].get(f"/projects/{project}/anonymization/{anon_id}").json()
    assert again["sanitized_sha256"] == detail["sanitized_sha256"]
    assert again["status"] == "applied"


def test_concurrent_scan_only_one_slot(ctx):
    project = ctx["project"]
    data = _docx_bytes()
    first = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan?async=true",
        files={"file": ("a.docx", data, "application/octet-stream")},
    )
    assert first.status_code == 202
    second = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan?async=true",
        files={"file": ("b.docx", data, "application/octet-stream")},
    )
    assert second.status_code == 409, second.text
    # 扫描完成后未确认时仍占槽
    _run_job(first.json()["job_id"])
    third = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan-ref",
        json={"source_file_id": "x"},
    )
    assert third.status_code == 409, third.text


def test_cancel_marks_queued_job_cancelled_and_worker_is_noop(ctx):
    project = ctx["project"]
    resp = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan?async=true",
        files={"file": ("bid.docx", _docx_bytes(), "application/octet-stream")},
    )
    assert resp.status_code == 202
    body = resp.json()
    cancel = ctx["owner"].delete(f"/projects/{project}/anonymization/{body['anonymization_job_id']}")
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "cancelled"
    with session_scope() as s:
        job = s.get(Job, body["job_id"])
        assert job.status == "cancelled"
    # worker 认领不到 cancelled 的 job（claim_next 只取 queued）
    from bidcraft.jobqueue import claim_next

    assert claim_next() is None
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{body['anonymization_job_id']}").json()
    assert detail["status"] == "cancelled"
    assert detail["passed"] is False


def test_worker_failure_marks_job_failed_without_partial_deliverable(ctx, monkeypatch):
    project = ctx["project"]
    resp = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan?async=true",
        files={"file": ("bid.docx", _docx_bytes(), "application/octet-stream")},
    )
    assert resp.status_code == 202
    body = resp.json()
    import bidcraft.anonymization as anon_service

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(anon_service, "run_scan", _boom)
    _run_job(body["job_id"])
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{body['anonymization_job_id']}").json()
    assert detail["status"] in {"queued", "failed"}
    with session_scope() as s:
        job = s.get(Job, body["job_id"])
        assert job.status == "failed"


def test_large_file_auto_enqueues(monkeypatch, ctx):
    """超过同步阈值（8MB）的文件自动走异步 202（不阻塞请求线程）。"""
    from bidcraft.api.routes import anonymization as route_module

    monkeypatch.setattr(route_module, "_SYNC_SCAN_LIMIT_BYTES", 16)  # 让样本超过阈值
    project = ctx["project"]
    resp = ctx["owner"].post(
        f"/projects/{project}/anonymization/scan",
        files={"file": ("bid.docx", _docx_bytes(), "application/octet-stream")},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["phase"] == "scan"
    _run_job(resp.json()["job_id"])
    with session_scope() as s:
        anon = s.get(AnonymizationJob, resp.json()["anonymization_job_id"])
        assert anon.status == "scanned"
