"""PDF CVE-2026-150312 安全边界与回归测试（本地构造样本，不访问网络/生产）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bidcraft.config import settings
from bidcraft.parsing.loader import (
    OversizedUploadError,
    PdfParseError,
    PdfParseTimeout,
    load_document,
)

TENDER_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tender_cabling.txt"


@pytest.fixture(autouse=True)
def _disable_ocr_for_pdf_security_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ocr_enabled", False)


def _build_pdf_bytes(
    pages: list[str],
    *,
    info_object: bytes | None = None,
    malformed_pages: bool = False,
) -> bytes:
    """构造最小可用 PDF（Type0 + ToUnicode，支持中文文本提取）。"""
    chars = sorted({ch for page in pages for ch in page})
    cid_map = {ch: index + 1 for index, ch in enumerate(chars)}
    cmap_lines = [f"<{cid:04X}> <{ord(ch):04X}>" for ch, cid in cid_map.items()]
    cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Adobe-Identity-UCS def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        f"{len(cmap_lines)} beginbfchar\n"
        + "\n".join(cmap_lines)
        + "\nendbfchar\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    ).encode()

    contents: list[bytes] = []
    for text in pages:
        if text:
            hex_codes = "".join(f"{cid_map[ch]:04X}" for ch in text)
            contents.append(f"BT /F1 12 Tf 72 720 Td <{hex_codes}> Tj ET".encode())
        else:
            contents.append(b"")

    page_ids = [6 + 2 * index for index in range(len(pages))]
    content_ids = [7 + 2 * index for index in range(len(pages))]
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: (
            b"<< /Type /Pages /Kids ["
            + b" ".join(f"{page_id} 0 R".encode() for page_id in page_ids)
            + f"] /Count {len(page_ids)} >>".encode()
        ),
        3: (
            b"<< /Type /Font /Subtype /Type0 /BaseFont /BidCraftTest "
            b"/Encoding /Identity-H /ToUnicode 5 0 R /DescendantFonts [4 0 R] >>"
        ),
        4: (
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /BidCraftTest "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            b"/DW 1000 >>"
        ),
        5: b"<< /Length "
        + str(len(cmap)).encode()
        + b" >>\nstream\n"
        + cmap
        + b"\nendstream",
    }
    for index in range(len(pages)):
        objects[page_ids[index]] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_ids[index]} 0 R >>"
        ).encode()
        objects[content_ids[index]] = (
            b"<< /Length "
            + str(len(contents[index])).encode()
            + b" >>\nstream\n"
            + contents[index]
            + b"\nendstream"
        )
    info_id: int | None = None
    if info_object is not None:
        info_id = max(objects) + 1
        objects[info_id] = info_object
    if malformed_pages:
        objects[2] = b"<< /Type /Pages /Kids [2 0 R] /Count 1 >>"

    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode() + objects[number] + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for number in sorted(objects):
        out += f"{offsets[number]:010d} 00000 n \n".encode()
    info_part = f" /Info {info_id} 0 R" if info_id is not None else ""
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R{info_part} >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _write_pdf(path: Path, pages: list[str], **kwargs) -> Path:
    path.write_bytes(_build_pdf_bytes(pages, **kwargs))
    return path


def test_pdf_normal_multipage_chinese_and_blank_page(tmp_path: Path) -> None:
    path = _write_pdf(
        tmp_path / "normal.pdf",
        ["第一页 项目名称 测试工程", "", "第三页 Page three"],
    )
    parsed = load_document(path)
    assert parsed.meta.get("pdf_engine") == "pypdf"
    assert len(parsed.pages) == 3
    assert "第一页" in parsed.pages[0]
    assert parsed.pages[1] == ""
    assert "Page three" in parsed.pages[2]
    assert parsed.meta.get("blank_pages") == 1
    assert "测试工程" in parsed.text


def test_pdf_malformed_metadata_does_not_crash(tmp_path: Path) -> None:
    path = _write_pdf(
        tmp_path / "weird-metadata.pdf",
        ["正文仍然可提取"],
        info_object=b"<< /Title 123 /Author [1 2] /Producer (\\xff) >>",
    )
    parsed = load_document(path)
    assert "正文仍然可提取" in parsed.text


def test_encrypted_pdf_and_wrong_password_fail_safely(tmp_path: Path) -> None:
    from pypdf import PdfReader, PdfWriter

    path = _write_pdf(tmp_path / "encrypted.pdf", ["加密内容"])
    reader = PdfReader(str(path))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password="secret", owner_password="owner")
    with path.open("wb") as handle:
        writer.write(handle)

    assert int(PdfReader(str(path)).decrypt("wrong-password")) == 0
    parsed = load_document(path)
    assert parsed.text == ""
    assert parsed.meta.get("pdf_error")
    assert parsed.meta.get("needs_ocr") is True


def test_corrupted_and_truncated_pdf_fail_safely(tmp_path: Path) -> None:
    raw = _build_pdf_bytes(["会被截断的 PDF"])
    truncated = tmp_path / "truncated.pdf"
    truncated.write_bytes(raw[: max(24, len(raw) // 3)])
    parsed = load_document(truncated)
    assert parsed.text == ""
    assert parsed.meta.get("pdf_error")
    assert parsed.meta.get("needs_ocr") is True

    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\n\x00\x01not a real pdf object\n")
    parsed2 = load_document(corrupt)
    assert parsed2.text == ""
    assert parsed2.meta.get("pdf_error")


def test_disguised_non_pdf_is_rejected(tmp_path: Path) -> None:
    for name, payload in {
        "fake.pdf": b"MZ\x90\x00PE\x00\x00 not a pdf",
        "zip.pdf": b"PK\x03\x04not a pdf",
        "empty.pdf": b"",
    }.items():
        path = tmp_path / name
        path.write_bytes(payload)
        with pytest.raises(PdfParseError):
            load_document(path)


def test_pdf_size_limit_rejects_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_pdf(tmp_path / "oversized.pdf", ["大小限制测试"])
    monkeypatch.setattr(settings, "max_pdf_upload_bytes", 64)
    with pytest.raises(OversizedUploadError, match="PDF 文件|安全上限"):
        load_document(path)


def test_pdf_page_limit_truncates_and_records_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_pdf(
        tmp_path / "many-pages.pdf",
        [f"第{i}页 内容" for i in range(1, 6)],
    )
    monkeypatch.setattr(settings, "pdf_max_pages", 2)
    parsed = load_document(path)
    assert len(parsed.pages) == 2
    assert parsed.meta.get("pdf_total_pages") == 5
    assert parsed.meta.get("pdf_pages_truncated") is True
    assert "第1页" in parsed.text and "第2页" in parsed.text
    assert "第5页" not in parsed.text


def test_pdf_parse_timeout_is_isolated_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_pdf(tmp_path / "slow.pdf", ["超时测试"])
    monkeypatch.setattr(settings, "pdf_parse_timeout", 0.001)
    with pytest.raises(PdfParseTimeout, match="超时"):
        load_document(path)


def test_malicious_pdf_object_structure_is_contained(tmp_path: Path) -> None:
    path = tmp_path / "recursive.pdf"
    path.write_bytes(_build_pdf_bytes(["递归页树"], malformed_pages=True))
    parsed = load_document(path)
    assert parsed.meta.get("source") == "recursive.pdf"
    assert isinstance(parsed.text, str)
    assert "pdf_error" in parsed.meta or parsed.text


def test_parse_documents_pdf_timeout_isolated_and_other_sources_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bidcraft import pipeline

    pdf_path = _write_pdf(tmp_path / "slow.pdf", ["超时测试"])
    monkeypatch.setattr(settings, "pdf_parse_timeout", 0.001)
    ledger, info, updates = pipeline.parse_documents(
        "weakcurrent-cabling",
        [
            {"id": "pdf-1", "filename": "slow.pdf", "stored_path": str(pdf_path)},
            {
                "id": "txt-1",
                "filename": "tender.txt",
                "stored_path": str(TENDER_FIXTURE),
            },
        ],
    )
    assert ledger is not None
    assert updates["pdf-1"]["parse_state"] == "failed"
    assert "超时" in updates["pdf-1"]["parse_note"]
    assert updates["txt-1"]["parse_state"] == "parsed"
    assert any("slow.pdf" in note and "超时" in note for note in info["notes"])


def test_batch_ingestion_file_caps_and_size_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bidcraft import knowledge

    for index in range(3):
        (tmp_path / f"tender-{index}.pdf").write_bytes(b"%PDF-1.4 small")
    (tmp_path / "oversized.pdf").write_bytes(b"x" * 64)
    monkeypatch.setattr(knowledge, "MAX_FILES", 2)
    monkeypatch.setattr(knowledge, "MAX_FILE_BYTES", 32)
    files = list(knowledge._iter_files(tmp_path))
    assert len(files) == 2
    assert all(path.name != "oversized.pdf" for path in files)


def test_delivery_quality_pdf_page_limit_fails_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bidcraft.evaluation.delivery_quality import DeliveryQaError, _PdfDocument

    path = _write_pdf(tmp_path / "delivery-many.pdf", ["一", "二", "三"])
    monkeypatch.setattr(settings, "pdf_max_pages", 2)
    with pytest.raises(DeliveryQaError) as excinfo:
        _PdfDocument(path)
    assert excinfo.value.status == 422
    assert "页数" in str(excinfo.value)


def test_upload_disguised_pdf_rejected_and_no_orphan(db) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app
    from bidcraft.config import settings as current_settings

    client = TestClient(create_app())
    login = client.post("/auth/login", json={"username": "admin", "password": "test-admin"})
    assert login.status_code == 200, login.text
    created = client.post(
        "/projects", json={"name": "PDF 伪装上传测试", "package": "weakcurrent-cabling"}
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    response = client.post(
        f"/projects/{project_id}/sources",
        files={"file": ("fake.pdf", b"MZ\x90\x00PE\x00\x00", "application/pdf")},
    )
    assert response.status_code == 400, response.text
    assert client.get(f"/projects/{project_id}/sources").json() == []
    sources_dir = current_settings.project_dir(project_id) / "sources"
    assert not sources_dir.exists() or not list(sources_dir.iterdir())


def test_cross_tenant_pdf_source_access_is_isolated(db) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    owner = TestClient(create_app())
    login = owner.post("/auth/login", json={"username": "admin", "password": "test-admin"})
    assert login.status_code == 200, login.text
    created = owner.post(
        "/projects", json={"name": "跨租户 PDF 隔离", "package": "weakcurrent-cabling"}
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]

    outsider = TestClient(create_app())
    registered = outsider.post(
        "/auth/register",
        json={
            "username": "pypdf-outsider",
            "password": "pypdf-pass-1",
            "display_name": "outsider",
            "accept_terms": True,
        },
    )
    assert registered.status_code == 201, registered.text
    assert outsider.get(f"/projects/{project_id}/sources").status_code in {403, 404}
    upload = outsider.post(
        f"/projects/{project_id}/sources",
        files={"file": ("x.pdf", _build_pdf_bytes(["越权 PDF"]), "application/pdf")},
    )
    assert upload.status_code in {403, 404}
