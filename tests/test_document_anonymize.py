"""文档脱敏核心：扫描覆盖面、规则动作、清洗与原子性。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from docx import Document

from bidcraft.documents.anonymize import (
    rescan_residual,
    sanitize_docx,
    scan_docx,
    sha256_file,
)
from bidcraft.documents.anonymize_report import build_scan_report, render_markdown
from bidcraft.documents.anonymize_rules import RULES_VERSION, normalize_custom_terms


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _make_docx(path, with_table=True):
    d = Document()
    d.add_paragraph("投标人名称：北京华宇建设有限公司")
    d.add_paragraph("法定代表人：李四 联系人：王五")
    d.add_paragraph("联系电话：13812345678 邮箱：zhang@huayu.com")
    d.add_paragraph("地址：北京市海淀区某某路100号")
    d.add_paragraph("统一社会信用代码：91110108MA01TQ8888")
    d.add_paragraph("技术方案：本工程采用全光网络，水平布线采用Cat6A线缆，机柜42U。")
    if with_table:
        table = d.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "名称"
        table.cell(0, 1).text = "联系人"
        table.cell(1, 0).text = "光缆"
        table.cell(1, 1).text = "联系人：赵六"
    d.core_properties.author = "北京华宇建设有限公司"
    d.save(str(path))
    return path


def test_scan_finds_all_identity_categories(tmp_path):
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    categories = {f.category for f in result.findings}
    assert {
        "company",
        "legal_rep",
        "contact",
        "mobile",
        "email",
        "address",
        "credit_code",
    } <= categories
    # 技术内容不应被误报
    for finding in result.findings:
        assert "Cat6A" not in finding.matched_text
        assert "42U" not in finding.matched_text
    counts = result.counts()
    assert counts["unique"] == len(result.findings)
    assert counts["high_risk"] >= 5
    assert counts["pending"] == counts["unique"]


def test_scan_tables_and_custom_terms(tmp_path):
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    table_hits = [f for f in result.findings if f.location.startswith("body") and "赵六" in f.matched_text]
    assert table_hits, "表格单元格里的联系人必须被发现"

    # 项目级自定义敏感词：replace + keep_flag
    result2 = scan_docx(docx, custom_terms=[{"text": "全光网络", "action": "replace"}])
    customs = [f for f in result2.findings if f.matched_text == "全光网络"]
    assert customs and customs[0].category == "custom"
    kept = scan_docx(docx, custom_terms=[{"text": "机柜42U", "action": "keep_flag"}]).findings
    assert any(f.matched_text == "机柜42U" and f.action == "keep_flag" for f in kept)


def test_normalize_custom_terms_accepts_shapes():
    terms = normalize_custom_terms(["甲项", {"text": "乙项", "action": "delete", "risk": "high"}])
    assert [t.text for t in terms] == ["甲项", "乙项"]
    assert terms[1].action == "delete" and terms[1].risk == "high"
    # 短词/重复被忽略，不抛异常
    assert normalize_custom_terms(["", "a", "甲项", "甲项"]) [0].text == "甲项"
    assert len(normalize_custom_terms(["", "a", "甲项", "甲项"])) == 1


def test_sanitize_creates_new_copy_and_original_untouched(tmp_path):
    docx = _make_docx(tmp_path / "sample.docx")
    before_sha = _sha(docx)
    result = scan_docx(docx)
    for finding in result.findings:
        finding.verdict = "confirmed"
    output = tmp_path / "out" / "sample-clean.docx"
    summary = sanitize_docx(docx, output, result)

    assert output.exists()
    assert _sha(docx) == before_sha, "原文件绝不能被改写"
    assert _sha(docx) != _sha(output)
    assert summary["changed"] == len(result.findings)

    document = Document(str(output))
    body = "\n".join(p.text for p in document.paragraphs)
    assert "[投标人名称]" in body
    assert "[法定代表人]" in body
    assert "北京华宇建设有限公司" not in body
    assert "13812345678" not in body
    assert "91110108MA01TQ8888" not in body
    # 技术内容保留
    assert "Cat6A" in body and "全光网络" in body
    assert document.core_properties.author == "[投标人名称]"


def test_high_risk_requires_confirmation(tmp_path):
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    # 只确认低风险项；高风险未确认必须保持原文
    for finding in result.findings:
        if finding.risk != "high":
            finding.verdict = "confirmed"
    output = tmp_path / "partial.docx"
    sanitize_docx(docx, output, result)
    body = "\n".join(p.text for p in Document(str(output)).paragraphs)
    assert "北京华宇建设有限公司" in body, "未确认高风险必须保留原文"
    assert "[联系人]" in body
    residual = rescan_residual(output)
    assert any(f["risk"] == "high" for f in residual)


def test_sanitize_preserves_list_keep_flag(tmp_path):
    """招标要求的资质/人员信息选择 keep_flag 时原文保留且需人工复核。"""
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    for finding in result.findings:
        finding.verdict = "confirmed"
        if finding.category in {"legal_rep", "project_manager"}:
            finding.action = "keep_flag"
    output = tmp_path / "keep.docx"
    sanitize_docx(docx, output, result)
    body = "\n".join(p.text for p in Document(str(output)).paragraphs)
    assert "李四" in body, "keep_flag 的资质人员信息必须保留"
    assert "[法定代表人]" not in body


def test_sanitize_delete_action_removes_text(tmp_path):
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    for finding in result.findings:
        finding.verdict = "confirmed"
        if finding.category == "email":
            finding.action = "delete"
    output = tmp_path / "deleted.docx"
    sanitize_docx(docx, output, result)
    body = "\n".join(p.text for p in Document(str(output)).paragraphs)
    assert "zhang@huayu.com" not in body
    assert "[电子邮箱]" not in body


def test_scan_covers_headers_textbox_and_revisions(tmp_path):
    import lxml.etree as le

    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    docx = _make_docx(tmp_path / "rich.docx", with_table=False)
    d = Document(str(docx))
    section = d.sections[0]
    header_p = section.header.paragraphs[0]
    header_p.text = "页眉联系人：钱七"
    r = d.add_paragraph("").add_run("隐藏联系人：孙八")
    r.font.hidden = True
    body = d.element.body
    txbx = le.fromstring(
        f'<w:p xmlns:w="{W}"'
        ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
        ' xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
        ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<w:r><w:rPr><w:noProof/></w:rPr><mc:AlternateContent>"
        '<mc:Choice Requires="wps"><w:drawing><wp:anchor><wp:extent cx="100" cy="100"/>'
        "<a:graphic><a:graphicData uri=\"http://schemas.microsoft.com/office/word/2010/wordprocessingShape\">"
        "<wps:wsp><wps:txbx><w:txbxContent><w:p><w:r>"
        "<w:t>文本框内邮箱 txbx@corp.com</w:t>"
        "</w:r></w:p></w:txbxContent></wps:txbx></wps:wsp>"
        "</a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>"
        "</mc:AlternateContent></w:r></w:p>"
    )
    body.append(txbx)
    ins = le.fromstring(
        f'<w:p xmlns:w="{W}"><w:ins w:id="1" w:author="赵修订" w:date="2026-01-01">'
        "<w:r><w:t>修订插入的邮箱 ins@corp.com</w:t></w:r></w:ins></w:p>"
    )
    body.append(ins)
    d.save(str(docx))

    result = scan_docx(docx)
    texts = {f.matched_text: f for f in result.findings}
    assert "钱七" in texts, "页眉文本必须被扫描"
    assert "txbx@corp.com" in texts, "文本框内文本必须被扫描"
    assert "孙八" in texts, "隐藏文字必须被扫描"
    assert "ins@corp.com" in texts, "修订插入的文本必须被扫描"
    assert "赵修订" in texts, "修订作者必须作为身份信息被记录"
    codes = {issue["code"] for issue in result.issues}
    assert "hidden_text" in codes
    assert "tracked_changes" in codes

    # 全部确认后清洗：隐藏/文本框/修订文本都要被改写
    for finding in result.findings:
        finding.verdict = "confirmed"
    output = tmp_path / "rich-clean.docx"
    sanitize_docx(docx, output, result)
    residual = rescan_residual(output)
    residual_texts = {f["matched_text"] for f in residual}
    assert "txbx@corp.com" not in residual_texts
    assert "ins@corp.com" not in residual_texts
    assert "赵修订" not in residual_texts


def test_images_report_unchecked_without_ocr(tmp_path):
    """无 OCR 时图片必须报 unchecked，绝不视为通过。"""
    docx = tmp_path / "img.docx"
    d = Document()
    d.add_paragraph("联系人：王五")
    image = tmp_path / "company-logo.png"
    try:
        from PIL import Image

        Image.new("RGB", (12, 12), "red").save(image)
    except ImportError:  # pragma: no cover - Pillow 是基础依赖
        pytest.skip("Pillow 不可用")
    d.add_picture(str(image))
    d.save(str(docx))

    result = scan_docx(docx)
    unchecked_kinds = [item for item in result.unchecked if item.get("kind") == "image_ocr"]
    assert unchecked_kinds, "图片必须登记为未检查"
    assert all(item.get("unchecked") for item in unchecked_kinds)

    report = build_scan_report(result, ocr_enabled=False)
    assert report["counts"]["unchecked"] >= 1


def test_image_logo_detected_by_filename(tmp_path):
    docx = tmp_path / "logo.docx"
    d = Document()
    d.add_paragraph("联系人：王五")
    image = tmp_path / "company-logo.png"
    try:
        from PIL import Image

        Image.new("RGB", (12, 12), "red").save(image)
    except ImportError:  # pragma: no cover
        pytest.skip("Pillow 不可用")
    d.add_picture(str(image))
    d.save(str(docx))

    result = scan_docx(docx)
    logos = [f for f in result.findings if f.category == "logo"]
    assert logos, "文件名含 logo 的图片必须被识别为企业标识"
    assert all(f.risk == "high" for f in logos)


def test_report_passed_requires_no_unconfirmed_high_risk(tmp_path):
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    report = build_scan_report(result, source_sha256=sha256_file(docx))
    assert report["passed"] is False, "存在未确认高风险时绝不能显示通过"
    assert report["rules_version"] == RULES_VERSION
    for finding in result.findings:
        finding.verdict = "confirmed"
    report2 = build_scan_report(result, source_sha256=sha256_file(docx))
    assert report2["passed"] is True
    markdown = render_markdown({**report2, "job": {"source_filename": "sample.docx"}})
    assert "文档脱敏报告" in markdown
    assert "北京华宇建设有限公司" in markdown, "发现明细必须列出原始命中内容"


def test_sanitize_failure_leaves_no_partial_output(tmp_path, monkeypatch):
    docx = _make_docx(tmp_path / "sample.docx")
    result = scan_docx(docx)
    for finding in result.findings:
        finding.verdict = "confirmed"
    output = tmp_path / "never.docx"

    import bidcraft.documents.anonymize as anon

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(anon, "_rewrite_document_part", _boom)
    with pytest.raises(RuntimeError):
        sanitize_docx(docx, output, result)
    assert not output.exists()
    assert _sha(docx) == sha256_file(docx)
    # 失败后临时目录被清理
    leftovers = [p for p in tmp_path.rglob(".*.tmp")]
    assert not leftovers
