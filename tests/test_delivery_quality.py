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
