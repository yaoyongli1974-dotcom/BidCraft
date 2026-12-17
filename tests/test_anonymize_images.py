"""P0-01 图片脱敏闭环：OCR 发现、OCR 失败/不可用、人工替换图片、复扫一致性、
通过判定与 SHA256 记录。
"""

from __future__ import annotations

import hashlib
import io
import zipfile

import pytest
from docx import Document

from bidcraft.documents.anonymize import rescan_docx, sanitize_docx, scan_docx, sha256_file
from bidcraft.documents.anonymize_report import build_scan_report

pytest.importorskip("PIL")


def _png(color: str = "red", size=(24, 24)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_image_docx(path, images: list[tuple[str, bytes]], text: str = "技术方案：Cat6A 布线。"):
    from pathlib import Path

    d = Document()
    d.add_paragraph(text)
    for name, data in images:
        img_path = Path(path).with_name(name)
        img_path.write_bytes(data)
        d.add_picture(str(img_path))
    d.save(str(path))
    return path


def _image_parts(path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return sorted(n for n in archive.namelist() if n.startswith("word/media/"))


def _ok_ocr(text: str):
    def run(data: bytes, name: str) -> str:
        return text

    return run


def test_logo_image_detected_by_filename(tmp_path):
    docx = _make_image_docx(tmp_path / "logo.docx", [("company-logo.png", _png())])
    result = scan_docx(docx, ocr=_ok_ocr(""))
    logos = [f for f in result.findings if f.category == "logo"]
    assert logos and logos[0].risk == "high"
    assert logos[0].requires_image_replacement is True
    image = logos[0].image
    assert image["part"].startswith("word/media/")
    assert image["sha256"] == hashlib.sha256(_png()).hexdigest()
    assert image["rel_id"], "必须记录图片关系 ID"
    assert image["width"] == 24 and image["height"] == 24


def test_image_ocr_finds_company_name_and_requires_replacement(tmp_path):
    docx = _make_image_docx(tmp_path / "bid.docx", [("photo.png", _png())])
    result = scan_docx(docx, ocr=_ok_ocr("北京华宇建设有限公司\n联系电话 13812345678"))
    cats = {f.category for f in result.findings}
    assert "company" in cats and "mobile" in cats
    text_findings = [f for f in result.findings if f.category in {"company", "mobile"}]
    assert all(f.requires_image_replacement for f in text_findings)
    assert all(f.risk == "high" for f in text_findings)
    # 没有任何替换记录时，即使 verdict=confirmed 也不会被当作已处理。
    for f in result.findings:
        f.verdict = "confirmed"
    report = build_scan_report(result, source_sha256=sha256_file(docx))
    assert report["passed"] is False
    assert report["image_pending"] >= 1
    for f in text_findings:
        assert f.effective_action() == "keep_flag"


def test_ocr_unavailable_and_failure_marked_unchecked_and_never_passed(tmp_path):
    docx = _make_image_docx(tmp_path / "bid.docx", [("logo.png", _png())])

    unavailable = scan_docx(docx, ocr=None)
    stats = unavailable.image_stats()
    assert stats["total"] == 1 and stats["unchecked"] == 1 and stats["checked"] == 0

    def _fails(data, name):
        raise RuntimeError("tesseract crash")

    failed = scan_docx(docx, ocr=_fails)
    stats_failed = failed.image_stats()
    assert stats_failed["failed"] == 1 and stats_failed["unchecked"] == 1
    report = build_scan_report(failed, source_sha256=sha256_file(docx))
    assert report["passed"] is False
    assert report["unchecked_images"] == 1
    # 有 Logo finding 的图片被人工替换后，OCR 失败的另一张不影响>需单独验证
    result_ok_text = scan_docx(docx, ocr=_ok_ocr("无敏感文字"))
    report_ok = build_scan_report(result_ok_text, source_sha256=sha256_file(docx))
    # 仍存在 Logo（未替换）→ 不能通过
    assert report_ok["passed"] is False


def test_manual_image_replacement_yields_valid_docx_and_passed(tmp_path):
    original = _png("red")
    replacement = _png("blue", (32, 32))
    docx = _make_image_docx(
        tmp_path / "bid.docx",
        [("company-logo.png", original)],
        text="投标人名称：北京华宇建设有限公司",
    )
    before_sha = sha256_file(docx)
    scan = scan_docx(docx, ocr=_ok_ocr("北京华宇建设有限公司"))
    for finding in scan.findings:
        finding.verdict = "confirmed"
    # 为图片类发现登记人工替换
    for finding in scan.findings:
        if finding.requires_image_replacement:
            finding.replacement_sha256 = hashlib.sha256(replacement).hexdigest()
    output = tmp_path / "out" / "clean.docx"
    replacements = {}
    for finding in scan.findings:
        if finding.image and finding.replacement_sha256:
            replacements[finding.image["part"]] = (replacement, "tester")
    summary = sanitize_docx(docx, output, scan, image_replacements=replacements)
    assert summary["replaced_images"]
    assert sha256_file(docx) == before_sha, "原文件绝不能被改写"
    # 替换后的 DOCX 可以正常打开，图片关系仍然有效
    reopened = Document(str(output))
    assert len(reopened.inline_shapes) == 1
    with zipfile.ZipFile(output) as archive:
        parts = _image_parts(output)
        assert parts
        assert archive.read(parts[0]) == replacement
    # 内容哈希与记录一致
    assert hashlib.sha256(replacement).hexdigest() == summary["replaced_images"][0]["sha256"]


def test_sanitize_rejects_mismatched_replacement_bytes(tmp_path):
    original = _png("red")
    docx = _make_image_docx(tmp_path / "bid.docx", [("company-logo.png", original)])
    scan = scan_docx(docx, ocr=_ok_ocr(""))
    for finding in scan.findings:
        if finding.requires_image_replacement:
            finding.replacement_sha256 = "a" * 64
    part = next(f.image["part"] for f in scan.findings if f.image)
    with pytest.raises(ValueError):
        sanitize_docx(
            docx,
            tmp_path / "out.docx",
            scan,
            image_replacements={part: (_png("green"), "tester")},
        )
    assert not (tmp_path / "out.docx").exists()


def test_rescan_with_ocr_reports_residual_image_text(tmp_path):
    """脱敏副本中仍有图片内文字时，带 OCR 的复扫必须检出（与首次扫描能力一致）。"""
    docx = _make_image_docx(tmp_path / "bid.docx", [("photo.png", _png())])
    rescan = rescan_docx(docx, ocr=_ok_ocr("北京华宇建设有限公司"))
    assert any(f.category == "company" for f in rescan.findings)
    # OCR 第二次失败：复扫不视为通过
    calls = {"n": 0}

    def _flaky(data, name):
        calls["n"] += 1
        if calls["n"] == 1:
            return "北京华宇建设有限公司"
        raise RuntimeError("ocr unavailable on rescan")

    first = scan_docx(docx, ocr=_flaky)
    assert any(f.category == "company" for f in first.findings)
    second = rescan_docx(docx, ocr=_flaky)
    assert second.image_stats()["failed"] == 1
    report = build_scan_report(second, source_sha256=sha256_file(docx))
    assert report["passed"] is False


def test_replaced_image_is_skipped_on_rescan(tmp_path):
    original = _png("red")
    replacement = _png("blue")
    docx = _make_image_docx(tmp_path / "bid.docx", [("logo.png", original)])
    scan = scan_docx(docx, ocr=_ok_ocr("北京华宇建设有限公司"))
    for finding in scan.findings:
        finding.verdict = "confirmed"
        if finding.requires_image_replacement:
            finding.replacement_sha256 = hashlib.sha256(replacement).hexdigest()
    replacements = {
        f.image["part"]: (replacement, "tester")
        for f in scan.findings
        if f.image and f.replacement_sha256
    }
    out = tmp_path / "clean.docx"
    sanitize_docx(docx, out, scan, image_replacements=replacements)
    rescan = rescan_docx(
        out,
        ocr=_ok_ocr("北京华宇建设有限公司"),
        image_replacements={k.split("/")[-1]: v[0] for k, v in replacements.items()}
        | {k: v[0] for k, v in replacements.items()},
    )
    assert not any(f.requires_image_replacement for f in rescan.findings)
    stats = rescan.image_stats()
    assert stats["replaced"] == 1 and stats["unchecked"] == 0


def test_duplicate_image_reference_and_many_images(tmp_path):
    data = _png("green")
    images = [(f"img{i}.png", data) for i in range(6)]
    docx = _make_image_docx(tmp_path / "many.docx", images)
    result = scan_docx(docx, ocr=_ok_ocr(""))
    stats = result.image_stats()
    # python-docx 对相同字节图片可能复用同一 media part
    assert stats["total"] >= 1
    assert stats["checked"] == stats["total"]
    report = build_scan_report(result, source_sha256=sha256_file(docx))
    assert report["counts"]["images_pending_replace"] == 0
