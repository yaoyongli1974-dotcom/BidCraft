"""v0.35.3 7.3 DOCX 安全测试（pytest 版）：恶意样本走真实入口。

与 ``scripts/v0353_docx_security.py`` 同一批样本与断言，便于纳入回归测试。
样本全部程序化构造（真实图片/真实 ZIP/真实 XML），不使用预置二进制或 mock 结果。
"""

from __future__ import annotations

import hashlib
import io
import resource
import zipfile
from pathlib import Path

import pytest

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _base_entries(paragraph: str = "投标人名称：北京华宇建设有限公司") -> dict[str, bytes]:
    from docx import Document

    document = Document()
    document.add_paragraph(paragraph)
    buf = io.BytesIO()
    document.save(buf)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as archive:
        return {info.filename: archive.read(info.filename) for info in archive.infolist()}


def _splice(path: Path, mutate) -> Path:
    entries = _base_entries()
    mutate(entries)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_listing(root: Path) -> set[str]:
    return {str(p) for p in root.rglob("*")} if root.exists() else set()


# --------------------------------------------------------------------------- #
# samples
# --------------------------------------------------------------------------- #


def make_zip_bomb(path: Path) -> Path:
    base = _base_entries()
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in base.items():
            archive.writestr(name, data)
        with archive.open("word/media/bomb.png", "w") as handle:
            chunk = b"\x00" * (4 * 1024 * 1024)
            for _ in range(4):  # 16MB declared uncompressed
                handle.write(chunk)
    return path


def make_malformed_xml(path: Path) -> Path:
    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = (
            f"<w:document xmlns:w='{_W}'><w:body><w:p><w:r><w:t>broken".encode()
        )

    return _splice(path, mutate)


def make_oversized_image(path: Path) -> Path:
    from docx import Document
    from PIL import Image

    image = Image.new("RGB", (9000, 9000), (250, 250, 250))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    document = Document()
    document.add_paragraph("投标人名称：北京华宇建设有限公司")
    document.add_picture(io.BytesIO(buf.getvalue()))
    document.save(str(path))
    return path


def make_bad_relationships(path: Path) -> Path:
    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/_rels/document.xml.rels"] = (
            f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
            f"<Relationships xmlns='{_PKG}'>"
            f"<Relationship Id='rId1' Type='{_R}/officeDocument' Target='document.xml'/>"
            f"<Relationship Id='rId9' Type='{_R}/image' Target='file:///etc/passwd' "
            "TargetMode='External'/>"
            f"<Relationship Id='rId10' Type='{_R}/image' Target='/etc/shadow' "
            "TargetMode='External'/>"
            "</Relationships>"
        ).encode()

    return _splice(path, mutate)


def make_path_traversal(path: Path) -> Path:
    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/media/../../escape.txt"] = b"pwned"

    return _splice(path, mutate)


def make_embedded_object(path: Path) -> Path:
    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = (
            f"<w:document xmlns:w='{_W}' xmlns:o='urn:schemas-microsoft-com:office:office' "
            f"xmlns:r='{_R}'><w:body><w:p><w:r><w:t>doc</w:t></w:r>"
            "<w:r><o:OLEObject Type='Embed' ProgID='Word.Document.12' ShapeID='x' "
            "DrawAspect='Content' ObjectID='_1' r:id='rId5'/></w:r></w:p></w:body></w:document>"
        ).encode()
        entries["word/_rels/document.xml.rels"] = (
            f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
            f"<Relationships xmlns='{_PKG}'>"
            f"<Relationship Id='rId1' Type='{_R}/officeDocument' Target='document.xml'/>"
            f"<Relationship Id='rId5' Type='{_R}/oleObject' "
            "Target='embeddings/oleObject1.bin'/></Relationships>"
        ).encode()
        ct = entries["[Content_Types].xml"].decode().replace(
            "</Types>",
            "<Default Extension='bin' ContentType='application/vnd.openxmlformats-"
            "officedocument.oleObject'/></Types>",
        )
        entries["[Content_Types].xml"] = ct.encode()
        entries["word/embeddings/oleObject1.bin"] = b"MZ\x90\x00" + b"A" * 2000

    return _splice(path, mutate)


def make_corrupt_docx(path: Path) -> Path:
    from docx import Document

    document = Document()
    document.add_paragraph("投标人名称：北京华宇建设有限公司")
    buf = io.BytesIO()
    document.save(buf)
    data = buf.getvalue()
    path.write_bytes(data[: len(data) // 2])
    return path


def make_deep_xml(path: Path) -> Path:
    depth = 3000
    deep = (
        f"<w:document xmlns:w='{_W}'><w:body>"
        + "<w:tbl><w:tr><w:tc>" * depth
        + "<w:p><w:r><w:t>投标人名称：北京华宇建设有限公司</w:t></w:r></w:p>"
        + "</w:tc></w:tr></w:tbl>" * depth
        + "</w:body></w:document>"
    ).encode()

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = deep

    return _splice(path, mutate)


def make_entity_dtd(path: Path) -> Path:
    payload = (
        "<?xml version='1.0'?><!DOCTYPE document [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>"
        "<!ENTITY a 'AAAAAAAAAA'>]>"
        f"<w:document xmlns:w='{_W}'><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p>"
        "</w:body></w:document>"
    ).encode()

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = payload

    return _splice(path, mutate)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _register_source(path: Path, label: str = "sec") -> tuple[str, str]:
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Project

    with session_scope() as db:
        project = Project(name=f"sec-{label}", package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        job = AnonymizationJob(
            project_id=project.id,
            created_by="pytest",
            source_kind="upload",
            source_filename=path.name,
            source_stored_path=str(path),
            source_sha256=_sha(path),
            source_size=path.stat().st_size,
        )
        db.add(job)
        db.flush()
        return project.id, job.id


def _run_service_scan(path: Path, label: str) -> dict:
    from bidcraft.anonymization import AnonymizationError, run_scan
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob

    project_id, job_id = _register_source(path, label)
    with session_scope() as db:
        job = db.get(AnonymizationJob, job_id)
        project = job.project_id and db.get(
            __import__("bidcraft.models", fromlist=["Project"]).Project, project_id
        )
        try:
            run_scan(db, job, project, actor="pytest")
            return {"status": job.status, "findings": len(job.findings or [])}
        except AnonymizationError as exc:
            return {"status": "error", "http_status": exc.status, "message": str(exc)}


def _run_delivery_qa(path: Path, tmp_path: Path) -> dict:
    from bidcraft.db import session_scope
    from bidcraft.evaluation.delivery_quality import DeliveryQaError, build_delivery_report
    from bidcraft.models import DeliveryArtifact, Project

    with session_scope() as db:
        project = Project(name=f"qa-{path.stem}", package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        artifact = DeliveryArtifact(
            project_id=project.id,
            filename=path.name,
            stored_path=str(path),
            sha256=_sha(path),
            size=path.stat().st_size,
            file_format="docx",
            uploaded_by="pytest",
        )
        db.add(artifact)
        db.flush()
        try:
            report, check = build_delivery_report(db, project, artifact, report_type="full")
            return {"status": check.status, "verdict": report.verdict, "score": report.overall_score}
        except DeliveryQaError as exc:
            return {"status": "error", "http_status": exc.status, "message": str(exc)}


def _assert_no_traceback(payload: dict) -> None:
    for key in ("message", "error"):
        assert "Traceback" not in str(payload.get(key) or "")


# --------------------------------------------------------------------------- #
# tests (each: real ingestion paths + invariants)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "builder",
    [
        make_malformed_xml,
        make_bad_relationships,
        make_path_traversal,
        make_embedded_object,
        make_corrupt_docx,
        make_deep_xml,
        make_entity_dtd,
    ],
)
def test_malicious_sample_does_not_crash_service_or_qa(db, tmp_path, builder):
    sample = builder(tmp_path / f"{builder.__name__}.docx")
    before_sha = _sha(sample)
    before_files = _file_listing(tmp_path)

    scan = _run_service_scan(sample, builder.__name__)
    _assert_no_traceback(scan)
    assert scan["status"] in {"scanned", "error"}
    if scan["status"] == "error":
        assert scan["http_status"] in {400, 404, 409, 422, 500}

    qa = _run_delivery_qa(sample, tmp_path)
    _assert_no_traceback(qa)
    assert qa["status"] in {"passed", "needs_fix", "blocked", "error"}
    if qa["status"] == "error":
        assert qa["http_status"] in {400, 404, 409, 422}

    # 原文件不可变；没有向样本目录外写文件；没有残留临时目录（bidcraft-*）
    assert _sha(sample) == before_sha
    new_files = _file_listing(tmp_path) - before_files
    assert not any("escape" in name for name in new_files), "路径穿越文件被写出到样本目录"
    assert not Path("/tmp/escape.txt").exists()


def test_zip_bomb_sample_bounded_and_reported(db, tmp_path):
    """ZIP bomb：匿名化路径会真实解压条目（如实记录 RSS 增量），但耗时/内存不失控。"""

    sample = make_zip_bomb(tmp_path / "zip-bomb.docx")
    assert sample.stat().st_size < 2 * 1024 * 1024, "压缩后应很小（高压缩比炸弹）"
    with zipfile.ZipFile(sample) as archive:
        declared = archive.getinfo("word/media/bomb.png").file_size
    assert declared >= 16 * 1024 * 1024, "声明的解压体积必须大（真实炸弹）"

    rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    import time

    started = time.perf_counter()
    from bidcraft.documents.anonymize import scan_docx

    result = scan_docx(sample, ocr=None)
    elapsed = time.perf_counter() - started
    rss_delta = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0 - rss_before
    assert result.images, "炸弹中的图片条目应被真实扫描到"
    assert elapsed < 30.0, f"ZIP bomb 扫描耗时过长：{elapsed:.1f}s"
    assert rss_delta < 1024.0, f"ZIP bomb 内存增量过大：{rss_delta:.0f}MB"


def test_zip_bomb_over_uncompressed_limit_rejected_by_loader(tmp_path):
    """> settings.max_uncompressed_upload_bytes 的炸弹在招标解析入口被拒绝。"""

    from bidcraft.config import settings
    from bidcraft.parsing.loader import OversizedUploadError, load_document

    entries = _base_entries()
    path = tmp_path / "oversize-bomb.docx"
    target = int(settings.max_uncompressed_upload_bytes) + 8 * 1024 * 1024
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        with archive.open("word/media/bomb2.png", "w") as handle:
            written = 0
            chunk = b"\x00" * (8 * 1024 * 1024)
            while written < target:
                piece = chunk[: min(len(chunk), target - written)]
                handle.write(piece)
                written += len(piece)
    with pytest.raises(OversizedUploadError):
        load_document(path)


def test_external_entities_and_dtd_rejected(tmp_path):
    from bidcraft.documents.anonymize import parse_docx_part_xml

    sample = make_entity_dtd(tmp_path / "entity.docx")
    with zipfile.ZipFile(sample) as archive:
        raw = archive.read("word/document.xml")
    with pytest.raises(Exception) as excinfo:  # noqa: B017 - 明确断言解析失败
        parse_docx_part_xml(raw)
    assert "ParseError" in type(excinfo.value).__name__
    # 扫描把该部件登记为 xml_unreadable（不视为通过）
    from bidcraft.documents.anonymize import scan_docx

    result = scan_docx(sample, ocr=None)
    assert {"code": "xml_unreadable", "severity": "warning", "message": "word/document.xml 解析失败"} in result.issues


def test_oversized_image_and_fake_replacement_rejected(tmp_path):
    from bidcraft.anonymization import AnonymizationError, validate_replacement_image
    from bidcraft.documents.anonymize import scan_docx

    sample = make_oversized_image(tmp_path / "big-image.docx")
    result = scan_docx(sample, ocr=None)
    assert len(result.images) == 1
    assert result.images[0]["width"] >= 8000

    with pytest.raises(AnonymizationError):
        validate_replacement_image("evil.png", b"MZ\x90\x00 not an image")
    with pytest.raises(AnonymizationError):
        validate_replacement_image("evil.svg", b"<svg/>")


def test_bad_relationships_never_read_external_files(db, tmp_path):
    sample = make_bad_relationships(tmp_path / "bad-rels.docx")
    before = _sha(sample)
    # scan_docx 只解析包内部件，不会 follow file:// 外部关系
    from bidcraft.documents.anonymize import scan_docx

    result = scan_docx(sample, ocr=None)
    assert result.findings is not None
    # 外部关系未被内联成内容
    assert "root:x" not in json_dumps_safe(result.findings)
    assert _sha(sample) == before


def json_dumps_safe(obj) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, default=str)


def test_path_traversal_member_not_written_outside(db, tmp_path):
    """路径穿越条目名不应在样本目录之外产生文件。"""

    from bidcraft.documents.anonymize import sanitize_docx, scan_docx

    sample = make_path_traversal(tmp_path / "traversal.docx")
    before_sha = _sha(sample)
    outer = tmp_path.parent / "escape.txt"
    if outer.exists():
        outer.unlink()
    scan = scan_docx(sample, ocr=None)
    for finding in scan.findings:
        finding.verdict = "confirmed"
    output = tmp_path / "out.docx"
    sanitize_docx(sample, output, scan)
    assert not outer.exists(), "路径穿越文件名写出了样本目录"
    assert _sha(sample) == before_sha
    # 输出 DOCX 仍是合法 ZIP（只改写文档部件）
    with zipfile.ZipFile(output) as archive:
        assert archive.testzip() is None


def test_service_scan_corrupt_docx_maps_to_structured_error(db, tmp_path):
    """损坏 DOCX：Service 层必须是可读 AnonymizationError(500)，无 traceback 泄漏。"""

    from bidcraft.anonymization import AnonymizationError, run_scan
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Project

    sample = make_corrupt_docx(tmp_path / "corrupt.docx")
    before_sha = _sha(sample)
    project_id, job_id = _register_source(sample, "corrupt")
    with session_scope() as session:
        job = session.get(AnonymizationJob, job_id)
        project = session.get(Project, project_id)
        with pytest.raises(AnonymizationError) as excinfo:
            run_scan(session, job, project, actor="pytest")
        assert excinfo.value.status == 500
        assert "Traceback" not in str(excinfo.value)
        assert job.status == "failed"
    assert _sha(sample) == before_sha
