"""v0.35.3 RC2 合并验证（OCR-1）：图片人工复核门禁。

OCR「已执行但未命中」不等于「图片安全」——真实环境 OCR 召回并非 100%
（RC2 实测把「林若川」识别成「林若咱」）。因此：

* 未替换图片必须人工复核（reviewed_clean）或替换（replaced）后才可视为通过；
* 扫描报告 / apply 报告 / job.passed / 交付质检 / 最终导出门禁全部联动拦截；
* 新增 API ``POST /projects/{ref}/anonymization/{job_id}/images/review``
  支持逐张复核（reviewed_clean / flagged）。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("docx")

from fastapi.testclient import TestClient  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.documents import anonymize  # noqa: E402
from bidcraft.documents.anonymize_report import build_apply_report, build_scan_report  # noqa: E402
from bidcraft.models import AnonymizationJob, Project  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "img-review-" + "pass-1"


def _png(color: str = "gray", size: tuple[int, int] = (8, 8)) -> bytes:
    import struct
    import zlib

    width, height = size

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    palette = {"gray": (128, 128, 128), "red": (200, 30, 30), "blue": (30, 30, 200)}
    r, g, b = palette.get(color, (128, 128, 128))
    raw = b"".join(b"\x00" + bytes([r, g, b]) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _make_image_docx(path: Path, images: list[tuple[str, bytes]], *, text: str = "") -> Path:
    from docx import Document

    document = Document()
    if text:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    base = buffer.getvalue()
    with zipfile.ZipFile(io.BytesIO(base)) as src, zipfile.ZipFile(
        path, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.namelist():
            dst.writestr(item, src.read(item))
        for name, data in images:
            dst.writestr(f"word/media/{name}", data)
    return path


def _ocr(text: str):
    def run(data: bytes, name: str) -> str:
        return text

    return run


@pytest.fixture()
def client(db, monkeypatch):
    app = create_app()
    with TestClient(app) as test_client:
        resp = test_client.post(
            "/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]}
        )
        assert resp.status_code == 200
        owner = test_client.post(
            "/projects", json={"name": "图片复核门禁项目", "package": "weakcurrent-cabling"}
        ).json()["id"]
        # 本文件验证的是「OCR 执行后未命中 / 人工复核」路径，固定确定性 stub OCR
        # （不依赖执行环境是否安装 tesseract；CI runner 无 tesseract 时真实 probe 会
        # 返回 None 导致图片计入 unchecked 而非 pending_review）。
        monkeypatch.setattr(
            "bidcraft.anonymization._ocr_runner",
            lambda: _ocr(""),
        )
        yield test_client, owner


def _scan_job(client: TestClient, project_id: str, docx: Path) -> dict:
    resp = client.post(
        f"/projects/{project_id}/anonymization/scan",
        files={"file": ("bid.docx", docx.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------- 单元层


def test_scan_report_blocks_until_reviewed(tmp_path):
    docx = _make_image_docx(tmp_path / "bid.docx", [("photo.png", _png())])
    scan = anonymize.scan_docx(docx, ocr=_ocr("施工方案正文，无身份信息"))
    stats = scan.image_stats()
    assert stats["total"] == 1
    assert stats["unchecked"] == 0  # OCR 已执行
    assert stats["review_pending"] == 1  # 但必须人工复核
    report = build_scan_report(scan, source_sha256="x" * 64)
    assert report["passed"] is False
    assert report["review_pending_images"] == 1


def test_reviewed_clean_or_replaced_unblocks_scan_report(tmp_path):
    docx = _make_image_docx(tmp_path / "bid.docx", [("photo.png", _png())])
    scan = anonymize.scan_docx(docx, ocr=_ocr("无身份信息"))
    scan.images[0]["review_status"] = anonymize.IMAGE_REVIEW_REVIEWED_CLEAN
    report = build_scan_report(scan, source_sha256="x" * 64)
    assert report["passed"] is True
    assert report["review_pending_images"] == 0

    # 替换路径：replacement 复核成功
    scan2 = anonymize.scan_docx(
        docx, ocr=_ocr("无身份信息"), image_replacements={"photo.png": "a" * 64}
    )
    report2 = build_scan_report(scan2, source_sha256="x" * 64)
    assert report2["passed"] is True


def test_apply_report_blocks_pending_review(tmp_path):
    images = [
        {
            "part": "word/media/image1.png",
            "media": "image1.png",
            "ocr_status": "no_text",
            "has_findings": False,
        }
    ]
    findings: list[dict] = []
    report = build_apply_report(
        job={"source_filename": "a.docx"},
        findings=findings,
        residual=[],
        validation={"valid": True, "issues": []},
        sanitized_sha256="b" * 64,
        images=images,
        unchecked=[],
    )
    assert report["passed"] is False
    assert report["review_pending_images"] == 1

    images[0]["review_status"] = anonymize.IMAGE_REVIEW_REVIEWED_CLEAN
    report2 = build_apply_report(
        job={"source_filename": "a.docx"},
        findings=findings,
        residual=[],
        validation={"valid": True, "issues": []},
        sanitized_sha256="b" * 64,
        images=images,
        unchecked=[],
    )
    assert report2["passed"] is True


def test_replacement_recheck_failure_keeps_blocking(tmp_path):
    docx = _make_image_docx(
        tmp_path / "bid.docx",
        [("company-logo.png", _png())],
        text="投标人名称：北京华宇建设有限公司",
    )
    replacement = _png("blue")
    scan = anonymize.scan_docx(
        docx,
        ocr=_ocr("北京华宇建设有限公司"),
        image_replacements={"company-logo.png": "c" * 64},
        image_replacement_bytes={"company-logo.png": replacement},
    )
    # 替换图 OCR 仍命中身份信息 → 该图片必须继续替换，不能通过
    record = next(r for r in scan.images if r.get("media") == "company-logo.png")
    assert record["replacement_recheck"] == "failed"
    assert anonymize.image_review_status(record) == anonymize.IMAGE_REVIEW_OCR_DETECTED
    report = build_scan_report(scan, source_sha256="x" * 64)
    assert report["passed"] is False


# ---------------------------------------------------------------- API / 门禁


def test_job_passed_false_until_images_reviewed_and_apply_blocks(client, tmp_path):
    test_client, project_id = client
    docx = _make_image_docx(
        tmp_path / "bid.docx", [("scene.png", _png())], text="施工组织方案正文"
    )
    job = _scan_job(test_client, project_id, docx)
    assert job["status"] == "scanned"
    assert job["counts"]["images_review_pending"] == 1
    assert job["passed"] is False

    # apply 允许执行但绝不通过（passed=False，message 明示原因）
    resp = test_client.post(f"/projects/{project_id}/anonymization/{job['id']}/apply", json={})
    assert resp.status_code == 200, resp.text
    applied = resp.json()
    assert applied["passed"] is False
    assert applied["counts"]["images_review_pending"] == 1
    assert "不能视为通过" in applied["message"]

    # API 复核 → reviewed_clean 后重新扫描生成的新任务可被确认通过
    # （该 job 已 applied；新建扫描任务验证复核 API 契约）
    job = _scan_job(test_client, project_id, docx)
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"part": "word/media/scene.png", "decision": "reviewed_clean", "note": "目测无身份信息"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["counts"]["images_review_pending"] == 0
    assert body["images"][0]["review_status"] == "reviewed_clean"
    assert body["images"][0]["reviewed_by"] == "admin"

    # 复核结论落库（最新任务的 images_review_pending == 0）
    with session_scope() as db:
        from sqlalchemy import select

        row = db.scalar(
            select(AnonymizationJob)
            .where(AnonymizationJob.project_id == project_id)
            .order_by(AnonymizationJob.created_at.desc())
        )
        assert row is not None
        assert (row.counts or {}).get("images_review_pending") == 0
        report_images = (row.report or {}).get("images") or []
        assert report_images and report_images[0]["review_status"] == "reviewed_clean"


def test_image_review_flagged_requires_replacement(client, tmp_path):
    test_client, project_id = client
    docx = _make_image_docx(tmp_path / "bid.docx", [("photo1.png", _png())])
    job = _scan_job(test_client, project_id, docx)
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"media": "photo1.png", "decision": "flagged", "note": "图里有项目章"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["images"][0]["review_status"] == "ocr_detected"
    assert body["counts"]["images_review_required"] == 1
    # apply 允许执行（历史兼容），但绝不能 passed=True：门禁在下游（质检/交付/里程碑）拦截
    resp2 = test_client.post(f"/projects/{project_id}/anonymization/{job['id']}/apply", json={})
    assert resp2.status_code == 200, resp2.text
    applied_body = resp2.json()
    assert applied_body["passed"] is False
    assert "未确认高风险" in applied_body["message"] or "不能视为通过" in applied_body["message"]


def test_image_review_validation_errors(client, tmp_path):
    test_client, project_id = client
    docx = _make_image_docx(tmp_path / "bid.docx", [("p.png", _png())])
    job = _scan_job(test_client, project_id, docx)
    # 缺 part/media
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"decision": "reviewed_clean"},
    )
    assert resp.status_code == 400
    # 非法 decision
    resp2 = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"media": "p.png", "decision": "nope"},
    )
    assert resp2.status_code in (400, 422)
    # 不存在的图片
    resp3 = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"media": "missing.png", "decision": "reviewed_clean"},
    )
    assert resp3.status_code == 404


def test_workflow_blind_check_blocks_pending_review(client, tmp_path):
    _test_client, project_id = client
    from bidcraft.collaboration.workflow import _condition_blind_check

    # 模拟一个 passed=True 但图片未复核的历史任务（规则升级前遗留）
    with session_scope() as db:
        job = AnonymizationJob(
            project_id=project_id,
            source_kind="upload",
            source_filename="old.docx",
            source_sha256="d" * 64,
            status="applied",
            passed=True,
            rules_version="anonymize-v0",
            applied_by="admin",
            sanitized_filename="old-脱敏.docx",
            sanitized_sha256="e" * 64,
            counts={"images_total": 1, "images_checked": 1, "images_unchecked": 0},
            report={
                "passed": True,
                "images": [
                    {
                        "part": "word/media/photo.png",
                        "media": "photo.png",
                        "ocr_status": "no_text",
                        "has_findings": False,
                    }
                ],
            },
        )
        db.add(job)
        db.flush()

    with session_scope() as db:
        project = db.get(Project, project_id)
        condition = _condition_blind_check(db, project)
    assert condition["ok"] is False, condition
    assert "复核" in condition["detail"]

    # 人工复核后放行
    with session_scope() as db:
        row = db.query(AnonymizationJob).filter(AnonymizationJob.project_id == project_id).first()
        report = dict(row.report or {})
        images = [dict(r) for r in (report.get("images") or [])]
        for item in images:
            item["review_status"] = anonymize.IMAGE_REVIEW_REVIEWED_CLEAN
        report["images"] = images
        row.report = report
    with session_scope() as db:
        project = db.get(Project, project_id)
        condition = _condition_blind_check(db, project)
    assert condition["ok"] is True, condition


def test_delivery_qa_surfaces_review_pending(client, tmp_path):
    """交付质检把「待复核图片」列为未完成脱敏证据（不虚假通过）。"""

    test_client, project_id = client
    docx = _make_image_docx(
        tmp_path / "bid.docx", [("photo.png", _png())], text="施工组织方案正文"
    )
    job = _scan_job(test_client, project_id, docx)
    # 确认文字项、复核完成一张图 → apply
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/confirm",
        json={"verdicts": [{"id": item["id"], "verdict": "confirmed"} for item in job["findings"]]},
    )
    assert resp.status_code == 200, resp.text
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"part": "word/media/photo.png", "decision": "reviewed_clean"},
    )
    assert resp.status_code == 200, resp.text
    resp = test_client.post(f"/projects/{project_id}/anonymization/{job['id']}/apply", json={})
    assert resp.status_code == 200, resp.text
    applied = resp.json()
    assert applied["status"] == "applied"
    assert applied["passed"] is True

    with session_scope() as db:
        from sqlalchemy import select

        row = db.scalar(
            select(AnonymizationJob).where(AnonymizationJob.id == applied["id"])
        )
        assert row is not None
        # 模拟：脱敏副本仍含待复核图片（历史数据 / counts 缺失场景下质检必须拦截）
        row.counts = dict(row.counts or {})
        row.counts["images_review_pending"] = 1

    # 通过交付质检服务验证：伪造 counts.images_review_pending=1 的已 applied 任务
    # （模拟历史数据），_anonymization_findings 必须给出 DQ-ANONYMIZATION-UNCHECKED。
    with session_scope() as db:
        from bidcraft.evaluation.delivery_quality import _anonymization_findings

        findings, stats = _anonymization_findings(db, project_id, applied["sanitized_sha256"] or "")
    rule_ids = {item.get("rule_id") for item in findings}
    assert "DQ-ANONYMIZATION-UNCHECKED" in rule_ids, findings
    assert stats.get("measured") is True


# ---------------------------------------------------------------- apply 重建保留复核结论


def test_apply_preserves_reviewed_clean_and_passes(client, tmp_path):
    """人工复核 reviewed_clean 后 apply 不得把结论丢回 pending_review。"""

    test_client, project_id = client
    docx = _make_image_docx(
        tmp_path / "bid.docx", [("scene.png", _png())], text="施工组织方案正文"
    )
    job = _scan_job(test_client, project_id, docx)
    assert job["counts"]["images_review_pending"] == 1
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"part": "word/media/scene.png", "decision": "reviewed_clean", "note": "目测无身份信息"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["counts"]["images_review_pending"] == 0
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/confirm",
        json={"verdicts": [{"id": item["id"], "verdict": "confirmed"} for item in job["findings"]]},
    )
    assert resp.status_code == 200, resp.text
    resp = test_client.post(f"/projects/{project_id}/anonymization/{job['id']}/apply", json={})
    assert resp.status_code == 200, resp.text
    applied = resp.json()
    assert applied["status"] == "applied"
    assert applied["passed"] is True, applied.get("message")
    assert applied["counts"].get("images_review_pending", 0) == 0
    assert applied["counts"].get("images_reviewed_clean", 0) >= 1
    assert applied["sanitized_sha256"]
    assert applied["images"][0]["review_status"] == "reviewed_clean"


def test_apply_keeps_flagged_image_blocking(client, tmp_path):
    """人工复核 flagged（图片含身份信息）后 apply 不得通过，且保留拦截证据。"""

    test_client, project_id = client
    docx = _make_image_docx(
        tmp_path / "bid.docx", [("scene.png", _png())], text="施工组织方案正文"
    )
    job = _scan_job(test_client, project_id, docx)
    resp = test_client.post(
        f"/projects/{project_id}/anonymization/{job['id']}/images/review",
        json={"part": "word/media/scene.png", "decision": "flagged", "note": "含公司盖章"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["counts"]["images_review_required"] == 1
    resp = test_client.post(f"/projects/{project_id}/anonymization/{job['id']}/apply", json={})
    assert resp.status_code == 200, resp.text
    applied = resp.json()
    assert applied["passed"] is False
    assert applied["counts"].get("images_review_required", 0) == 1
    assert applied["images"][0]["review_status"] == "ocr_detected"
    flagged = [f for f in applied["findings"] if f["category"] == "image_review"]
    assert flagged and flagged[0]["risk"] == "high"
