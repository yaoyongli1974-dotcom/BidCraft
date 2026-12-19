"""脱敏安全测试：权限、数据隔离、内部路径不泄漏、审计与原文件不可变。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

PASSWORD = "anon-sec-pass"
ADMIN = ("admin", "test-admin")


def _login(username, password=PASSWORD):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def _make_docx(path, company="北京华宇建设有限公司", secret="机密联系人：周秘密 13900000001"):
    from docx import Document

    d = Document()
    d.add_paragraph(f"投标人名称：{company}")
    d.add_paragraph("联系人：王五 13812345678")
    d.add_paragraph(secret)
    d.save(str(path))
    return path


@pytest.fixture()
def ctx(db, tmp_path):
    admin = _login(*ADMIN)
    for name in ("sec-owner", "sec-viewer", "sec-outsider", "sec-editor"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("sec-owner")
    project = owner.post(
        "/projects", json={"name": "安全项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    ctx = {
        "admin": admin,
        "owner": owner,
        "viewer": _login("sec-viewer"),
        "outsider": _login("sec-outsider"),
        "editor": _login("sec-editor"),
        "project": project,
    }
    ctx["owner"].post(f"/projects/{project}/members", json={"username": "sec-editor", "role": "editor"})
    ctx["owner"].post(f"/projects/{project}/members", json={"username": "sec-viewer", "role": "viewer"})
    return ctx


def _upload(ctx, docx, filename="标书.docx"):
    with open(docx, "rb") as handle:
        return ctx["owner"].post(
            f"/projects/{ctx['project']}/anonymization/scan",
            files={"file": (filename, handle, "application/octet-stream")},
        )


def test_outsider_never_sees_project_or_jobs(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    job = _upload(ctx, docx).json()
    outsider = ctx["outsider"]
    assert outsider.get(
        f"/projects/{ctx['project']}/anonymization/{job['id']}"
    ).status_code == 404
    assert outsider.get(f"/projects/{ctx['project']}/anonymization").status_code == 404
    assert outsider.get(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/report"
    ).status_code == 404
    # outsider 对 job_id 做 confirm/apply/cancel 也必须 404
    assert outsider.post(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/confirm", json={"verdicts": []}
    ).status_code == 404
    assert outsider.post(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/apply", json={}
    ).status_code == 404
    assert outsider.delete(
        f"/projects/{ctx['project']}/anonymization/{job['id']}"
    ).status_code == 404


def test_viewer_write_ops_rejected(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    job = _upload(ctx, docx).json()
    viewer = ctx["viewer"]
    assert viewer.post(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/confirm", json={"verdicts": []}
    ).status_code == 403
    assert viewer.post(
        f"/projects/{ctx['project']}/anonymization/{job['id']}/apply", json={}
    ).status_code == 403
    assert viewer.delete(
        f"/projects/{ctx['project']}/anonymization/{job['id']}"
    ).status_code == 403
    # viewer 可读
    assert viewer.get(
        f"/projects/{ctx['project']}/anonymization/{job['id']}"
    ).status_code == 200


def test_responses_never_leak_internal_paths(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    project = ctx["project"]
    scan = _upload(ctx, docx)
    body = scan.text
    project_dir = f"projects/{project}"
    assert str(docx) not in body
    # 项目目录 / anonymized 子目录路径不得出现
    assert "anonymized/" not in body
    assert project_dir not in body.replace("/projects/" + project, "")
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{scan.json()['id']}")
    assert str(docx) not in detail.text
    assert "/.bidcraft" not in detail.text
    ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan.json()['id']}/confirm",
        json={"verdicts": [{"id": f["id"], "verdict": "confirmed"} for f in scan.json()["findings"]]},
    )
    applied = ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan.json()['id']}/apply", json={}
    )
    assert applied.status_code == 200
    assert str(docx) not in applied.text
    assert "/.bidcraft" not in applied.text
    report = ctx["owner"].get(f"/projects/{project}/anonymization/{scan.json()['id']}/report")
    assert str(docx) not in report.text
    md = ctx["owner"].get(f"/projects/{project}/anonymization/{scan.json()['id']}/report?format=markdown")
    assert str(docx) not in md.text
    # 解析失败的异常类型也不泄漏
    bad = tmp_path / "broken.docx"
    bad.write_bytes(b"PK\x03\x04 not really a zip")
    with open(bad, "rb") as handle:
        resp = ctx["owner"].post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("broken.docx", handle, "application/octet-stream")},
        )
    assert resp.status_code == 500
    assert "BadZipFile" not in resp.text and "RuntimeError" not in resp.text
    assert "Traceback" not in resp.text


def test_sanitized_copy_is_new_file_original_immutable(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    original_sha = hashlib.sha256(docx.read_bytes()).hexdigest()
    project = ctx["project"]
    scan = _upload(ctx, docx).json()
    ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/confirm",
        json={"verdicts": [{"id": f["id"], "verdict": "confirmed"} for f in scan["findings"]]},
    )
    applied = ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/apply", json={}
    ).json()
    assert hashlib.sha256(docx.read_bytes()).hexdigest() == original_sha
    # 脱敏副本是另一个文件：SHA256 与原件不同且已登记
    assert applied["sanitized_sha256"] not in {"", original_sha}
    # 清洗后的内容不含身份信息
    from docx import Document

    from bidcraft.config import settings

    sanitized = settings.project_dir(project) / "anonymized" / scan["id"] / applied["sanitized_filename"]
    assert sanitized.exists()
    body = "\n".join(p.text for p in Document(str(sanitized)).paragraphs)
    assert "北京华宇建设有限公司" not in body
    assert "王五" not in body
    assert "13900000001" not in body


def test_unconfirmed_high_risk_never_shown_passed(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    project = ctx["project"]
    scan = _upload(ctx, docx).json()
    # 只确认低风险项
    verdicts = [
        {"id": f["id"], "verdict": "confirmed"}
        for f in scan["findings"]
        if f["risk"] != "high"
    ]
    ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/confirm", json={"verdicts": verdicts}
    )
    applied = ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/apply", json={}
    ).json()
    assert applied["passed"] is False
    assert applied["high_risk_unconfirmed"] >= 1
    report = ctx["owner"].get(
        f"/projects/{project}/anonymization/{scan['id']}/report"
    ).json()
    assert report["passed"] is False
    md = ctx["owner"].get(
        f"/projects/{project}/anonymization/{scan['id']}/report?format=markdown"
    ).text
    assert "未通过" in md


def test_every_mutation_is_audited(ctx, tmp_path):
    docx = _make_docx(tmp_path / "bid.docx")
    project = ctx["project"]
    scan = _upload(ctx, docx).json()
    ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/confirm",
        json={"verdicts": [{"id": f["id"], "verdict": "confirmed"} for f in scan["findings"]]},
    )
    ctx["owner"].post(f"/projects/{project}/anonymization/{scan['id']}/apply", json={})
    ctx["owner"].get(f"/projects/{project}/anonymization/{scan['id']}/report")
    with open(docx, "rb") as handle:
        ctx["owner"].post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("second.docx", handle, "application/octet-stream")},
        )
    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.models import AuditLog

    with session_scope() as db:
        actions = {
            row.action
            for row in db.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == project,
                    AuditLog.action.like("anonymization.%"),
                )
            )
        }
    assert {"anonymization.scan", "anonymization.confirm", "anonymization.apply"} <= actions


def test_failed_apply_leaves_no_partial_deliverable(ctx, tmp_path, monkeypatch):
    docx = _make_docx(tmp_path / "bid.docx")
    project = ctx["project"]
    scan = _upload(ctx, docx).json()
    ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/confirm",
        json={"verdicts": [{"id": f["id"], "verdict": "confirmed"} for f in scan["findings"]]},
    )
    import bidcraft.documents.anonymize as anon_core

    def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(anon_core, "_rewrite_document_part", _boom)
    resp = ctx["owner"].post(
        f"/projects/{project}/anonymization/{scan['id']}/apply", json={}
    )
    assert resp.status_code == 500
    job_dir = Path(
        str(__import__("bidcraft.config", fromlist=["settings"]).settings.project_dir(project))
    ) / "anonymized" / scan["id"]
    # 目录不存在或没有成品文件
    assert not job_dir.exists() or not any(job_dir.glob("*.docx"))
    # 任务状态为 failed
    detail = ctx["owner"].get(f"/projects/{project}/anonymization/{scan['id']}").json()
    assert detail["status"] == "failed"
    assert not detail.get("sanitized_sha256")


def test_worker_registered_and_runnable(db, tmp_path):
    """Job kind='anonymize' 已注册，runner 可按 payload 执行 scan。"""
    from bidcraft import jobqueue
    from bidcraft.db import session_scope
    from bidcraft.documents.anonymize_rules import RULES_VERSION
    from bidcraft.models import AnonymizationJob, Job, Project
    from bidcraft.workers.anonymize import _run_anonymize_job

    assert jobqueue._API_RUNNER_NAMES["anonymize"] == "_run_anonymize_job"
    docx = _make_docx(tmp_path / "w.docx")
    with session_scope() as session:
        project = Project(name="worker项目")
        session.add(project)
        session.flush()
        source = {
            "source_kind": "upload",
            "source_file_id": "",
            "source_filename": "w.docx",
            "source_stored_path": str(docx),
            "source_sha256": hashlib.sha256(docx.read_bytes()).hexdigest(),
            "source_size": docx.stat().st_size,
        }
        anon_job = AnonymizationJob(project_id=project.id, created_by="tester", **source)
        session.add(anon_job)
        session.flush()
        anon_job_id = anon_job.id
        project_id = project.id
        job = Job(
            project_id=project_id,
            kind="anonymize",
            status="queued",
            payload={"anonymization_job_id": anon_job_id, "phase": "scan", "created_by": "tester"},
        )
        session.add(job)
        session.flush()
        job_id = job.id
    with session_scope() as session:
        row = session.get(Job, job_id)
        row.status = "running"
        row.claim_token = "test-token"
        import datetime as _dt

        row.lease_expires_at = (
            _dt.datetime.now(_dt.UTC).replace(tzinfo=None) + _dt.timedelta(seconds=300)
        )
        session.flush()
    with jobqueue.claim_context("test-token"):
        _run_anonymize_job(job_id)
    with session_scope() as session:
        job = session.get(Job, job_id)
        assert job.status == "done", job.message
        anon_job = session.get(AnonymizationJob, anon_job_id)
        assert anon_job.status == "scanned"
        assert anon_job.rules_version == RULES_VERSION
        assert anon_job.counts.get("unique", 0) >= 1


# --------------------------------------------------------------------------- #
# v0.35.0 RC1：图片替换接口的安全校验
# --------------------------------------------------------------------------- #


def test_image_replacement_rejects_non_image_and_oversized(ctx, tmp_path):
    from bidcraft.anonymization import MAX_IMAGE_REPLACEMENT_BYTES

    project = ctx["project"]
    scan = _upload(ctx, _make_docx(tmp_path / "bid.docx")).json()
    job_id = scan["id"]
    url = f"/projects/{project}/anonymization/{job_id}/images/replace"
    # 可执行文件伪装图片
    exe = ctx["owner"].post(
        url,
        files={"file": ("evil.png", b"MZ\x90\x00binary", "image/png")},
        data={"part": "word/media/x.png"},
    )
    assert exe.status_code == 400
    # 扩展名不在白名单
    bad_ext = ctx["owner"].post(
        url,
        files={"file": ("evil.svg", b"<svg/>", "image/svg+xml")},
        data={"part": "word/media/x.png"},
    )
    assert bad_ext.status_code == 400
    # 非图片二进制
    not_image = ctx["owner"].post(
        url,
        files={"file": ("fake.png", b"not-an-image", "image/png")},
        data={"part": "word/media/x.png"},
    )
    assert not_image.status_code == 400
    # 超限
    too_big = ctx["owner"].post(
        url,
        files={
            "file": (
                "big.png",
                b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_IMAGE_REPLACEMENT_BYTES + 10),
                "image/png",
            )
        },
        data={"part": "word/media/x.png"},
    )
    assert too_big.status_code == 413
    # 非当前任务/跨项目
    other = ctx["owner"].post(
        "/projects", json={"name": "越权项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    cross = ctx["owner"].post(
        f"/projects/{other}/anonymization/{job_id}/images/replace",
        files={"file": ("ok.png", _png_bytes(), "image/png")},
        data={"part": "word/media/x.png"},
    )
    assert cross.status_code == 404
    # 不存在的图片发现
    missing = ctx["owner"].post(
        url,
        files={"file": ("ok.png", _png_bytes(), "image/png")},
        data={"part": "word/media/nope.png"},
    )
    assert missing.status_code == 404


def _png_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buf, format="PNG")
    return buf.getvalue()


def test_image_replacement_requires_write_role(ctx, tmp_path):
    project = ctx["project"]
    scan = _upload(ctx, _make_docx(tmp_path / "bid.docx")).json()
    job_id = scan["id"]
    url = f"/projects/{project}/anonymization/{job_id}/images/replace"
    responder = ctx["owner"].post(
        "/projects", json={"name": "只读项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    ctx["owner"].post(
        f"/projects/{responder}/members", json={"username": "anon-viewer", "role": "viewer"}
    )
    # viewer 写操作由认证中间件/写权限拒绝（403）或不可见（404），二者都不允许写入
    outsider_file = ctx["viewer"].post(
        url, files={"file": ("ok.png", _png_bytes(), "image/png")}
    )
    assert outsider_file.status_code in {403, 404}
