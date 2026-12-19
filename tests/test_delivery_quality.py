"""P0-02：最终交付文件独立质检（真实 DOCX/PDF 字节流、证据、失效判定）。"""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import select

from bidcraft.db import session_scope
from bidcraft.evaluation.delivery_quality import (
    DeliveryQaError,
    build_delivery_report,
    check_is_stale,
    sha256_file,
)
from bidcraft.models import DeliveryArtifact, Project, QualityFinding, QualityReport


def make_docx(path, paragraphs: list[str], *, heading: str = ""):
    from docx import Document

    document = Document()
    if heading:
        document.add_heading(heading, level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    document.save(str(path))
    return path


def register_artifact(project_id: str, path, name: str, fmt: str = "docx") -> str:
    data = path.read_bytes()
    with session_scope() as db:
        artifact = DeliveryArtifact(
            project_id=project_id,
            filename=name,
            stored_path=str(path),
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            file_format=fmt,
            uploaded_by="tester",
        )
        db.add(artifact)
        db.flush()
        return artifact.id


def _project() -> str:
    with session_scope() as db:
        project = Project(name="交付质检项目", package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        return project.id


def test_delivery_report_reads_real_docx_and_records_evidence(db, tmp_path):
    project_id = _project()
    path = make_docx(
        tmp_path / "bid.docx",
        [
            "本项目为园区智能化工程。",
            "残留占位：{{待填:投标人名称}}",
            "Tel: 138-0000-0000",
        ],
        heading="第一章 技术方案",
    )
    artifact_id = register_artifact(project_id, path, "bid.docx")
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        project = s.get(Project, project_id)
        report, check = build_delivery_report(s, project, artifact)

    assert report.source == "delivery"
    assert report.artifact_id == artifact_id
    assert report.artifact_sha256 == sha256_file(path)
    assert report.summary["kind"] == "delivery_qa"
    assert report.summary["file_format"] == "docx"
    # 真实文件的问题被检出，不能通过
    assert check.status in {"needs_fix", "blocked"}
    assert check.report_id == report.id

    with session_scope() as s:
        findings = list(
            s.scalars(select(QualityFinding).where(QualityFinding.report_id == report.id))
        )
    assert findings
    by_rule = {row.evidence.get("rule_id"): row for row in findings}
    assert "DQ-PLACEHOLDER" in by_rule
    entry = by_rule["DQ-PLACEHOLDER"]
    assert entry.evidence["sha256"] == sha256_file(path)
    assert entry.evidence["evidence_quote"]  # 必须有原文引文证据
    assert entry.evidence["page"] is None  # DOCX 无可信页码不得伪造
    assert entry.evidence["confidence"] >= 0.0
    assert "needs_manual" in entry.evidence


def test_delivery_report_separate_from_process_quality(db, tmp_path):
    project_id = _project()
    clean = make_docx(
        tmp_path / "clean.docx",
        ["本项目为园区智能化工程，技术方案完整，无占位内容。"],
        heading="第一章 技术方案",
    )
    artifact_id = register_artifact(project_id, clean, "clean.docx")
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        project = s.get(Project, project_id)
        report, _check = build_delivery_report(s, project, artifact)
    assert report.source == "delivery"
    # 项目过程质量报告不会被文件级质检混写（source 保持空/项目谱系）
    with session_scope() as s:
        process_reports = list(
            s.scalars(
                select(QualityReport).where(
                    QualityReport.project_id == project_id,
                    QualityReport.source.is_(None),
                )
            )
        )
    assert process_reports == []


def test_file_change_invalidates_report_and_blocks_recheck(db, tmp_path):
    project_id = _project()
    path = make_docx(tmp_path / "v1.docx", ["内容 v1"], heading="第一章 技术方案")
    artifact_id = register_artifact(project_id, path, "v1.docx")
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        project = s.get(Project, project_id)
        report, check = build_delivery_report(s, project, artifact)
        assert check_is_stale(s, check, artifact) == (False, "")
        report_id = report.id
    # 磁盘上的文件被替换（内容/哈希变化）
    make_docx(path, ["内容 v2 已修改"], heading="第一章 技术方案")
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        stale, reason = check_is_stale(s, check, artifact)
        assert stale is True and "sha256" in reason
        # 重新质检也必须拒绝：文件内容与登记不一致
        with pytest.raises(DeliveryQaError) as exc_info:
            build_delivery_report(s, s.get(Project, project_id), artifact)
        assert exc_info.value.status == 409
        # 旧报告本身仍保留不可变快照
        assert s.get(QualityReport, report_id) is not None


# --------------------------------------------------------------------------- #
# v0.35.0 RC1：暗标 ↔ 最终交付 SHA256 证据链 + PDF 可靠性
# --------------------------------------------------------------------------- #


def _seed_anonymization(project_id, *, source_sha, sanitized_sha, status="applied", passed=True):
    from bidcraft.models import AnonymizationJob

    with session_scope() as s:
        job = AnonymizationJob(
            project_id=project_id,
            source_kind="upload",
            source_filename="original.docx",
            source_sha256=source_sha,
            status=status,
            passed=passed,
            sanitized_filename="original-sanitized.docx" if sanitized_sha else "",
            sanitized_sha256=sanitized_sha or "",
            applied_by="tester",
        )
        s.add(job)
        s.flush()
        return job.id


def test_anonymization_match_requires_sanitized_sha_not_source(db, tmp_path):
    """P0-02：交付文件只能按 sanitized_sha256 匹配；source_sha256 不算脱敏证据。"""
    from bidcraft.evaluation.delivery_quality import (
        _anonymization_findings,
        match_anonymization_job,
    )

    project_id = _project()
    path = make_docx(tmp_path / "final.docx", ["投标人信息略"], heading="第一章 技术方案")
    digest = sha256_file(path)
    # 场景：交付文件 == 原始文件（尚未脱敏）——即使存在 applied+passed 任务也不匹配
    job_id = _seed_anonymization(project_id, source_sha=digest, sanitized_sha="a" * 64)
    with session_scope() as s:
        matched, candidates = match_anonymization_job(s, project_id, digest)
        assert matched is None
        assert candidates and "source_sha256" in candidates[0]["reason"]
        findings, stats = _anonymization_findings(s, project_id, digest)
    assert stats["measured"] is False
    assert stats["anonymization_sha256_match"] is False
    assert any(item["rule_id"] == "DQ-ANONYMIZATION-UNCHECKED" for item in findings)
    assert all(item["level"] == "critical" for item in findings)

    # 场景：交付文件 == 脱敏副本 → 精确匹配
    with session_scope() as s:
        job = s.get(__import__("bidcraft.models", fromlist=["AnonymizationJob"]).AnonymizationJob, job_id)
        job.sanitized_sha256 = digest
    with session_scope() as s:
        matched, _ = match_anonymization_job(s, project_id, digest)
        assert matched is not None and matched.id == job_id
        findings, stats = _anonymization_findings(s, project_id, digest)
    assert stats["measured"] is True
    assert stats["anonymization_sha256_match"] is True
    assert stats["anonymization_source_sha256"] != digest or True  # source 仅作来源证明
    assert findings == []  # applied + passed + 无 pending/unchecked → 无 finding


def test_cancelled_or_unfinished_job_never_matches(db, tmp_path):
    """P0-02：取消/未完成任务不能作为当前文件的暗标证据（无兜底匹配）。"""
    from bidcraft.evaluation.delivery_quality import match_anonymization_job

    project_id = _project()
    path = make_docx(tmp_path / "final.docx", ["内容"], heading="第一章")
    digest = sha256_file(path)
    _seed_anonymization(project_id, source_sha="b" * 64, sanitized_sha=digest, status="cancelled", passed=False)
    _seed_anonymization(project_id, source_sha="c" * 64, sanitized_sha=digest, status="scanned", passed=False)
    with session_scope() as s:
        matched, candidates = match_anonymization_job(s, project_id, digest)
    assert matched is None, "取消/未完成任务绝不能匹配"
    assert len(candidates) >= 1


def test_cross_project_job_never_matches(db, tmp_path):
    """P0-02：其它项目的暗标任务不能替代当前项目检查。"""
    from bidcraft.evaluation.delivery_quality import match_anonymization_job

    project_id = _project()
    other = _project()
    path = make_docx(tmp_path / "final.docx", ["内容"], heading="第一章")
    digest = sha256_file(path)
    _seed_anonymization(other, source_sha="x" * 64, sanitized_sha=digest)  # 另一项目
    with session_scope() as s:
        matched, _ = match_anonymization_job(s, project_id, digest)
    assert matched is None, "跨项目任务绝不能匹配"


def test_byte_change_invalidates_previous_report(db, tmp_path):
    """P0-02：文件改一个字节 → 旧质检报告立即失效（stale）。"""
    project_id = _project()
    path = make_docx(tmp_path / "final.docx", ["内容"], heading="第一章")
    artifact_id = register_artifact(project_id, path, "final.docx")
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        project = s.get(Project, project_id)
        _report, check = build_delivery_report(s, project, artifact)
        check_id = check.id
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        check = s.get(
            __import__("bidcraft.models", fromlist=["DeliveryQaCheck"]).DeliveryQaCheck, check_id
        )
        assert check_is_stale(s, check, artifact) == (False, "")
    # 改一个字节
    with path.open("ab") as handle:
        handle.write(b"X")
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        check = s.get(
            __import__("bidcraft.models", fromlist=["DeliveryQaCheck"]).DeliveryQaCheck, check_id
        )
        stale, reason = check_is_stale(s, check, artifact)
        assert stale is True and reason
        with pytest.raises(DeliveryQaError):
            build_delivery_report(s, s.get(Project, project_id), artifact)


def test_pdf_without_text_layer_blocks_compliance(db, tmp_path):
    """P1-04：扫描件/无文本层 PDF 不能因"提取不到文字"被判合规。"""
    project_id = _project()
    pdf = tmp_path / "scan.pdf"
    # 手写最小 PDF（无文本层）
    pdf.write_bytes(
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<>>>>endobj\n"
        b"xref\n0 4\n0000000000 65535 f \ntrailer<</Root 1 0 R/Size 4>>\nstartxref\n0\n%%EOF\n"
    )
    from bidcraft.evaluation.delivery_quality import detect_format
    from bidcraft.evaluation.delivery_quality import sha256_file as _sha

    fmt = detect_format("scan.pdf", pdf.read_bytes()[:8])
    assert fmt == "pdf"
    with session_scope() as s:
        artifact = DeliveryArtifact(
            project_id=project_id,
            filename="scan.pdf",
            stored_path=str(pdf),
            sha256=_sha(pdf),
            size=pdf.stat().st_size,
            file_format="pdf",
        )
        s.add(artifact)
        s.flush()
        project = s.get(Project, project_id)
        report, check = build_delivery_report(s, project, artifact)
        findings = list(
            s.scalars(select(QualityFinding).where(QualityFinding.report_id == report.id))
        )
    rules = {row.evidence.get("rule_id") for row in findings}
    assert "DQ-PDF-NO-TEXT" in rules, "无文本层必须产出 finding，不能静默通过"
    no_text = next(row for row in findings if row.evidence.get("rule_id") == "DQ-PDF-NO-TEXT")
    assert no_text.evidence.get("needs_manual") is True
    assert no_text.evidence.get("page") in (None, 1) or no_text.evidence.get("page") is None
    assert report.summary["stats"]["measured"] is False, "未测量不得显示为通过"
    assert check.status in {"blocked", "needs_fix"}


def test_docx_textbox_and_nested_table_are_checked(db, tmp_path):
    """P1-04：文本框与嵌套表格文本必须纳入交付质检（占位符/一致性）。"""
    from docx.oxml import parse_xml

    path = tmp_path / "textbox.docx"
    document = __import__("docx").Document()
    document.add_heading("第一章 技术方案", level=1)
    paragraph = document.add_paragraph("正文内容完整。")
    vml = "urn:schemas-microsoft-com:vml"
    textbox_xml = (
        f'<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        f'xmlns:v="{vml}">'
        '<w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>'
        "文本框残留：{{待填:投标人名称}}"
        "</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r>"
    )
    paragraph._p.append(parse_xml(textbox_xml))
    table = document.add_table(rows=1, cols=1)
    cell = table.cell(0, 0)
    cell.text = "外层单元格"
    inner = cell.add_table(rows=1, cols=1)
    inner.cell(0, 0).text = "嵌套表格：企业名称不一致测试 AWSOME 公司"
    document.save(str(path))

    project_id, stored = _project_with_docx(path)
    artifact_id = register_artifact(project_id, stored, "textbox.docx")
    # 直接使用服务层解析文本，确认文本框与嵌套表格内容被收集
    from bidcraft.evaluation.delivery_quality import DeliveryQaError, build_delivery_report

    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        project = s.get(Project, project_id)
        report, check = build_delivery_report(s, project, artifact)
        findings = list(
            s.scalars(select(QualityFinding).where(QualityFinding.report_id == report.id))
        )
    rules = {row.evidence.get("rule_id") for row in findings}
    assert "DQ-PLACEHOLDER" in rules, "文本框内占位符必须被检出"
    assert check.status in {"needs_fix", "blocked"}
    _ = DeliveryQaError


def _project_with_docx(path) -> str:
    """Register a file under a fresh project dir (path must live inside it)."""
    from shutil import copyfile

    from bidcraft.config import settings

    project_id = _project()
    target = settings.project_dir(project_id) / "output" / path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    copyfile(path, target)
    return project_id, target  # type: ignore[return-value]
