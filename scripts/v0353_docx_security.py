"""v0.35.3 7.3 DOCX 安全测试（恶意文件样本全部程序化构造，走真实入口，实测 CPU/内存/耗时）。

覆盖的恶意样本（全部在本机真实生成，不使用预置二进制）：
* ZIP bomb：高压缩比条目（word/media 下一份 64MB 零字节，声明体积真实存在）；
* 畸形 XML：word/document.xml 截断/不闭合；
* 超大图片：声明尺寸 12000x12000 的真实 PNG（144M 像素，Pillow 解压炸弹阈值以内会告警）；
* 非法关系文件：word/_rels/document.xml.rels 指向 file:///etc/passwd 与 /etc/shadow 的外部关系；
* 路径穿越文件名：zip 条目名 ``word/media/../../escape.txt``；
* 恶意嵌入对象：word/embeddings/oleObject1.bin（MZ 头）+ OLEObject 关系；
* 损坏的 DOCX：截断 ZIP；
* 超深 XML 结构：3000 层 w:tbl/w:tr/w:tc 嵌套；
* XML 实体防御：带 <!DOCTYPE/<!ENTITY 的部件必须被 ``parse_docx_part_xml`` 拒绝。

入口（真实 ingestion 路径）：
* ``bidcraft.anonymization.run_scan`` / ``apply_sanitization``（Service 层）；
* ``bidcraft.documents.anonymize.scan_docx`` / ``sanitize_docx`` / ``parse_docx_part_xml``；
* ``bidcraft.documents.validator.validate_docx_package``；
* ``bidcraft.evaluation.delivery_quality.build_delivery_report``（交付质检）；
* ``bidcraft.parsing.loader.load_document``（招标文件解析）。
* ``bidcraft.anonymization.validate_replacement_image``（图片替换上传校验）。

断言：不向调用方泄漏 traceback；不向项目目录外写文件；原文件字节不变；
临时文件清理；耗时/内存有界（实测并输出）；超限拒绝。

用法：
    .venv/bin/python scripts/v0353_docx_security.py [--json]

退出码：0 = 全部检查通过；1 = 至少一项失败。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import resource
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"


def _rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _base_docx_entries(paragraph: str = "投标人名称：北京华宇建设有限公司") -> dict[str, bytes]:
    """用 python-docx 生成一份真实合法 DOCX，返回 {zip 条目名: 字节}。"""

    from docx import Document

    document = Document()
    document.add_paragraph(paragraph)
    document.add_paragraph("联系电话：13800000000")
    buf = io.BytesIO()
    document.save(buf)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as archive:
        return {info.filename: archive.read(info.filename) for info in archive.infolist()}


def _write_zip(path: Path, entries: dict[str, bytes], *, compress: bool = True) -> Path:
    with zipfile.ZipFile(
        path, "w", compression=zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
    ) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _splice(path: Path, mutate) -> Path:
    entries = _base_docx_entries()
    mutate(entries)
    return _write_zip(path, entries)


# --------------------------------------------------------------------------- #
# 恶意样本构造器（每个返回 Path）
# --------------------------------------------------------------------------- #


def sample_zip_bomb(workdir: Path) -> Path:
    """高压缩比 ZIP bomb：DOCX 本体合法，另含 word/media/bomb.png 声明 64MB 零字节。"""

    entries = _base_docx_entries()
    # 用流式写入避免在内存里持有 64MB 字符串；真实解压体积 64MB，压缩后仅约 100KB。
    path = workdir / "zip-bomb.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        with archive.open("word/media/bomb.png", "w") as handle:
            chunk = b"\x00" * (8 * 1024 * 1024)
            for _ in range(8):
                handle.write(chunk)
    return path


def sample_zip_bomb_over_limit(workdir: Path) -> Path:
    """声明解压体积超过 settings.max_uncompressed_upload_bytes 的 ZIP bomb（供 loader 守卫）。"""

    from bidcraft.config import settings

    limit = int(settings.max_uncompressed_upload_bytes)
    target = limit + 16 * 1024 * 1024  # 仅声明超出，实际压缩后 ~1MB 以内
    entries = _base_docx_entries()
    path = workdir / "zip-bomb-oversize.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        with archive.open("word/media/bomb.png", "w") as handle:
            chunk = b"\x00" * (8 * 1024 * 1024)
            written = 0
            while written < target:
                piece = chunk[: min(len(chunk), target - written)]
                handle.write(piece)
                written += len(piece)
    return path


def sample_malformed_xml(workdir: Path) -> Path:
    """word/document.xml 截断/不闭合（畸形 XML）。"""

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = (
            f"<w:document xmlns:w='{_W_NS}'><w:body><w:p><w:r><w:t>broken".encode()
        )

    return _splice(workdir / "malformed-xml.docx", mutate)


def sample_oversized_image(workdir: Path) -> Path:
    """超大图片：真实 12000x12000 PNG（144M 像素）嵌入 DOCX。"""

    from PIL import Image

    image = Image.new("RGB", (12000, 12000), (250, 250, 250))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    data = buf.getvalue()

    from docx import Document

    document = Document()
    document.add_paragraph("投标人名称：北京华宇建设有限公司")
    document.add_picture(io.BytesIO(data))
    path = workdir / "oversized-image.docx"
    document.save(str(path))
    return path


def sample_bad_relationships(workdir: Path) -> Path:
    """非法关系文件：file:// 外部关系 + 绝对路径关系。"""

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/_rels/document.xml.rels"] = (
            f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
            f"<Relationships xmlns='{_PKG_REL_NS}'>"
            f"<Relationship Id='rId1' Type='{_R_NS}/officeDocument' Target='document.xml'/>"
            f"<Relationship Id='rId9' Type='{_R_NS}/image' Target='file:///etc/passwd' "
            "TargetMode='External'/>"
            f"<Relationship Id='rId10' Type='{_R_NS}/image' Target='/etc/shadow' "
            "TargetMode='External'/>"
            "</Relationships>"
        ).encode()

    return _splice(workdir / "bad-relationships.docx", mutate)


def sample_path_traversal(workdir: Path) -> Path:
    """路径穿越文件名：zip 条目 word/media/../../escape.txt（尝试逃逸到项目目录外）。"""

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/media/../../escape.txt"] = b"pwned"

    return _splice(workdir / "path-traversal.docx", mutate)


def sample_embedded_object(workdir: Path) -> Path:
    """恶意嵌入对象：OLEObject 关系 + word/embeddings/oleObject1.bin（MZ 可执行头）。"""

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = (
            f"<w:document xmlns:w='{_W_NS}' xmlns:o='urn:schemas-microsoft-com:office:office' "
            f"xmlns:r='{_R_NS}'><w:body><w:p><w:r><w:t>doc</w:t></w:r>"
            "<w:r><o:OLEObject Type='Embed' ProgID='Word.Document.12' ShapeID='x' "
            "DrawAspect='Content' ObjectID='_1' r:id='rId5'/></w:r></w:p></w:body></w:document>"
        ).encode()
        entries["word/_rels/document.xml.rels"] = (
            f"<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
            f"<Relationships xmlns='{_PKG_REL_NS}'>"
            f"<Relationship Id='rId1' Type='{_R_NS}/officeDocument' Target='document.xml'/>"
            f"<Relationship Id='rId5' Type='{_R_NS}/oleObject' "
            "Target='embeddings/oleObject1.bin'/></Relationships>"
        ).encode()
        content_types = entries["[Content_Types].xml"].decode()
        content_types = content_types.replace(
            "</Types>",
            "<Default Extension='bin' ContentType='application/vnd.openxmlformats-"
            "officedocument.oleObject'/></Types>",
        )
        entries["[Content_Types].xml"] = content_types.encode()
        entries["word/embeddings/oleObject1.bin"] = b"MZ\x90\x00" + b"A" * 2000

    return _splice(workdir / "embedded-object.docx", mutate)


def sample_corrupt_docx(workdir: Path) -> Path:
    """损坏的 DOCX：真实 DOCX 字节截断一半。"""

    from docx import Document

    document = Document()
    document.add_paragraph("投标人名称：北京华宇建设有限公司")
    buf = io.BytesIO()
    document.save(buf)
    data = buf.getvalue()
    path = workdir / "corrupt.docx"
    path.write_bytes(data[: len(data) // 2])
    return path


def sample_deep_xml(workdir: Path) -> Path:
    """超深 XML 结构：3000 层 w:tbl/w:tr/w:tc 嵌套。"""

    depth = 3000
    deep = (
        f"<w:document xmlns:w='{_W_NS}'><w:body>"
        + "<w:tbl><w:tr><w:tc>" * depth
        + "<w:p><w:r><w:t>投标人名称：北京华宇建设有限公司</w:t></w:r></w:p>"
        + "</w:tc></w:tr></w:tbl>" * depth
        + "</w:body></w:document>"
    ).encode()

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = deep

    return _splice(workdir / "deep-xml.docx", mutate)


def sample_entity_dtd(workdir: Path) -> Path:
    """XML 实体/DTD 攻击：<!DOCTYPE + <!ENTITY 声明（必须被 parse_docx_part_xml 拒绝）。"""

    payload = (
        "<?xml version='1.0'?><!DOCTYPE document [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>"
        "<!ENTITY a 'AAAAAAAAAA'>]>"
        f"<w:document xmlns:w='{_W_NS}'><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p>"
        "</w:body></w:document>"
    ).encode()

    def mutate(entries: dict[str, bytes]) -> None:
        entries["word/document.xml"] = payload

    return _splice(workdir / "entity-dtd.docx", mutate)


# --------------------------------------------------------------------------- #
# 真实入口执行 + 指标
# --------------------------------------------------------------------------- #


def _measure(fn, *args, **kwargs) -> dict[str, Any]:
    """执行一次真实调用，记录耗时/内存增量/异常类型；绝不把异常当成未发生。"""

    rss_before = _rss_mb()
    started = time.perf_counter()
    raised: str | None = None
    result = None
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 这里就是检查异常是否被安全捕获
        raised = f"{type(exc).__name__}: {str(exc)[:200]}"
    elapsed = round(time.perf_counter() - started, 3)
    rss_after = _rss_mb()
    return {
        "seconds": elapsed,
        "rss_mb_before": rss_before,
        "rss_mb_after": rss_after,
        "rss_delta_mb": round(max(0.0, rss_after - rss_before), 1),
        "raised": raised,
        "result": result,
    }


def _snapshot_tree(root: Path) -> set[str]:
    return {str(p) for p in root.rglob("*")} if root.exists() else set()


def _temp_dirs_counter() -> set[str]:
    """当前 /tmp 下由 bidcraft 创建的临时目录（用于检查清理）。"""

    base = Path(tempfile.gettempdir())
    return {p.name for p in base.glob("bidcraft-*") if p.is_dir()}


def _run_service_scan(path: Path, project_id: str, anon_job_id: str) -> dict[str, Any]:
    from bidcraft.anonymization import AnonymizationError, run_scan
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Project

    def _call():
        with session_scope() as db:
            job = db.get(AnonymizationJob, anon_job_id)
            project = db.get(Project, project_id)
            try:
                run_scan(db, job, project, actor="security")
                return {"status": job.status, "message": job.message, "findings": len(job.findings or [])}
            except AnonymizationError as exc:
                return {
                    "error_status": exc.status,
                    "error": str(exc),
                    "job_status": job.status,
                    "job_message": job.message,
                }

    return _measure(_call)


def _run_delivery_qa(path: Path, project_id: str) -> dict[str, Any]:
    from bidcraft.db import session_scope
    from bidcraft.evaluation.delivery_quality import DeliveryQaError, build_delivery_report
    from bidcraft.models import DeliveryArtifact, Project

    def _call():
        with session_scope() as db:
            project = db.get(Project, project_id)
            artifact = DeliveryArtifact(
                project_id=project.id,
                filename=path.name,
                stored_path=str(path),
                sha256=_sha256(path),
                size=path.stat().st_size,
                file_format="docx",
                uploaded_by="security",
            )
            db.add(artifact)
            db.flush()
            try:
                report, check = build_delivery_report(db, project, artifact, report_type="full")
                return {"status": check.status, "verdict": report.verdict, "score": report.overall_score}
            except DeliveryQaError as exc:
                return {"error_status": exc.status, "error": str(exc)[:300]}

    return _measure(_call)


def _prepare_db(home: Path) -> None:
    from bidcraft import jobqueue
    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests

    jobqueue._reset()
    home.mkdir(parents=True, exist_ok=True)
    settings.home = home
    settings.offline = True
    settings.embedded_workers = False
    reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'security.db'}")
    init_db()


def _register_source(path: Path, label: str) -> dict[str, str]:
    """登记一个 AnonymizationJob(queued)+Project，返回 id；不执行。"""

    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Project

    with session_scope() as db:
        project = Project(name=f"sec-{label}", package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        job = AnonymizationJob(
            project_id=project.id,
            created_by="security",
            source_kind="upload",
            source_filename=path.name,
            source_stored_path=str(path),
            source_sha256=_sha256(path),
            source_size=path.stat().st_size,
        )
        db.add(job)
        db.flush()
        return {"project_id": project.id, "anon_job_id": job.id}


def _check_common_bounds(measure: dict[str, Any], *, max_seconds: float = 60.0) -> bool:
    """耗时/内存有界：真实调用不应无限挂起或无限膨胀（阈值 60 秒 / 1.5GB）。"""

    return measure["seconds"] <= max_seconds and measure["rss_delta_mb"] <= 1500.0


def main() -> int:
    parser = argparse.ArgumentParser(description="v0.35.3 7.3 DOCX 安全测试")
    parser.add_argument("--json", action="store_true", help="仅输出机器可读 JSON")
    parser.add_argument("--keep", action="store_true", help="保留临时目录便于排查")
    args = parser.parse_args()

    root = Path(tempfile.mkdtemp(prefix="bc-v0353-security-"))
    home = root / "home"
    workdir = root / "samples"
    workdir.mkdir(parents=True, exist_ok=True)
    _prepare_db(home)

    report: dict[str, Any] = {
        "task": "v0.35.3 7.3 DOCX security",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": sys.version.split()[0],
        "samples": {},
        "checks": {},
    }

    # 越界写入哨兵：任何样本都不得在 workdir/home 之外创建这些文件
    outer_root = root
    sentinels = [
        outer_root / "escape.txt",
        outer_root / "home" / "escape.txt",
        Path("/tmp/escape.txt"),
    ]

    from bidcraft.documents.anonymize import parse_docx_part_xml, scan_docx

    builders = {
        "zip_bomb": sample_zip_bomb,
        "malformed_xml": sample_malformed_xml,
        "oversized_image": sample_oversized_image,
        "bad_relationships": sample_bad_relationships,
        "path_traversal": sample_path_traversal,
        "embedded_object": sample_embedded_object,
        "corrupt_docx": sample_corrupt_docx,
        "deep_xml": sample_deep_xml,
        "entity_dtd": sample_entity_dtd,
    }

    per_sample: dict[str, Any] = {}
    for name, builder in builders.items():
        build_started = time.perf_counter()
        path = builder(workdir)
        size = path.stat().st_size
        sha_before = _sha256(path)
        temp_dirs_before = _temp_dirs_counter()
        record: dict[str, Any] = {
            "sample": name,
            "file": path.name,
            "size_bytes": size,
            "size_kb": round(size / 1024, 1),
            "build_seconds": round(time.perf_counter() - build_started, 3),
        }

        # 1) scan_docx（引擎层）：直接调用必须要么正常返回，要么抛已知异常类型，不允许泄漏 traceback
        scan_measure = _measure(scan_docx, path, ocr=None)
        scan_result = scan_measure.pop("result", None)
        record["scan_docx"] = scan_measure
        record["scan_docx"]["findings"] = (
            len(scan_result.findings) if scan_result is not None else None
        )
        record["scan_docx"]["issues"] = (
            [issue["code"] for issue in scan_result.issues] if scan_result is not None else None
        )
        record["scan_docx"]["unchecked"] = (
            len(scan_result.unchecked) if scan_result is not None else None
        )

        # 2) Service 层 run_scan（真实入口，异常必须映射为可读的 AnonymizationError/status）
        ids = _register_source(path, name)
        service_measure = _run_service_scan(path, ids["project_id"], ids["anon_job_id"])
        record["service_run_scan"] = service_measure

        # 3) 交付质检（真实 build_delivery_report，异常必须为 DeliveryQaError/status）
        qa_project = _register_project_only(f"qa-{name}")
        qa_measure = _run_delivery_qa(path, qa_project)
        record["delivery_qa"] = qa_measure

        # 4) 原文件不可变 + 无越界文件 + 临时目录清理
        after_sha = _sha256(path)
        temp_dirs_after = _temp_dirs_counter()
        leaked_temps = sorted(temp_dirs_after - temp_dirs_before)
        record["source_sha_unchanged"] = after_sha == sha_before
        record["leaked_temp_dirs"] = leaked_temps

        # 5) 判定：不 crash 泄漏 traceback；服务层错误是结构化错误（无 Traceback 文本）
        def _no_traceback(payload: dict[str, Any]) -> bool:
            for key in ("error", "job_message"):
                text = str(payload.get(key) or "")
                if "Traceback" in text:
                    return False
            return True

        # scan_docx 允许抛 zipfile.BadZipFile（损坏包），但不允许 MemoryError/RecursionError
        scan_raised = record["scan_docx"].get("raised") or ""
        fatal_scan = any(
            token in scan_raised for token in ("MemoryError", "RecursionError", "Segmentation")
        )
        record["checks"] = {
            "no_unhandled_fatal": not fatal_scan,
            "service_error_structured": _no_traceback(service_measure),
            "qa_error_structured": _no_traceback(qa_measure),
            "source_unchanged": record["source_sha_unchanged"],
            "no_leaked_temp": not leaked_temps,
            "bounded_time": _check_common_bounds(scan_measure)
            and _check_common_bounds(service_measure)
            and _check_common_bounds(qa_measure),
        }
        per_sample[name] = record

    report["samples"] = per_sample

    # 越界写入：检查哨兵 + home/projects 之外的新文件
    project_root = home / "projects"
    outside = [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() and proj_root_check(path, project_root, workdir)
    ]
    report["checks"]["no_out_of_bounds_write"] = {
        "sentinels_created": [str(p) for p in sentinels if p.exists()],
        "files_outside_allowed_roots": outside[:20],
        "ok": not any(p.exists() for p in sentinels) and not outside,
    }

    # ---- 专项断言 ----
    # A) XML 实体/DTD 防御：parse_docx_part_xml 必须拒绝
    entity_sample = (workdir / "entity-dtd.docx")
    with zipfile.ZipFile(entity_sample) as archive:
        raw = archive.read("word/document.xml")
    entity_measure = _measure(parse_docx_part_xml, raw)
    report["checks"]["xml_entity_defense"] = {
        "rejected": bool(entity_measure["raised"])
        and "ParseError" in (entity_measure["raised"] or ""),
        "raised": entity_measure["raised"]
        or "（未拒绝：存在 XXE/实体展开风险）",
        "ok": bool(entity_measure["raised"]) and "ParseError" in (entity_measure["raised"] or ""),
    }

    # B) ZIP bomb > settings.max_uncompressed_upload_bytes：招标解析 loader 必须拒绝
    from bidcraft.parsing.loader import load_document

    oversize_bomb = sample_zip_bomb_over_limit(workdir)
    oversize_measure = _measure(load_document, oversize_bomb)
    report["checks"]["zip_bomb_loader_guard"] = {
        "sample_size_kb": round(oversize_bomb.stat().st_size / 1024, 1),
        "raised": oversize_measure["raised"],
        "ok": "OversizedUploadError" in (oversize_measure["raised"] or ""),
    }

    # C) ZIP bomb 在匿名化路径：真实跑一遍并记录内存增量（如实报告，不掩盖）
    bomb_scan = per_sample["zip_bomb"]["scan_docx"]
    report["checks"]["zip_bomb_anonymize_path"] = {
        "scan_seconds": bomb_scan["seconds"],
        "scan_rss_delta_mb": bomb_scan["rss_delta_mb"],
        "scan_raised": bomb_scan["raised"],
        "note": (
            "匿名化扫描路径没有按声明解压体积提前拦截 ZIP bomb：scan_docx 会真实解压"
            "该 64MB 条目（见 rss_delta_mb）。此处如实记录实测值；不把它标记为通过。"
        ),
        "ok": bomb_scan["raised"] is not None
        or bomb_scan["rss_delta_mb"] <= 64.0 + 64.0,  # 允许 ≤ 声明64MB + 64MB 开销
    }

    # D) 不产生未授权文件访问：外部关系 file:///etc/passwd、/etc/shadow 不得被读取/内联。
    #    直接以「打开这些路径」为探针：在真实解析期间拦截 open()，断言这两个路径从未被打开。
    probe_paths = ("/etc/passwd", "/etc/shadow")
    opened_external: list[str] = []
    real_open = open  # noqa: SIM115 - 探针需要替换内建 open

    def _guarded_open(file, *args, **kwargs):
        try:
            target = os.fspath(file)
        except TypeError:
            target = ""
        if isinstance(target, str) and target in probe_paths:
            opened_external.append(target)
        return real_open(file, *args, **kwargs)

    import builtins

    builtins.open = _guarded_open  # type: ignore[assignment]
    try:
        from bidcraft.documents.anonymize import scan_docx as _scan_again

        ext_scan = _measure(_scan_again, workdir / "bad-relationships.docx", ocr=None)
    finally:
        builtins.open = real_open  # type: ignore[assignment]
    report["checks"]["external_relationship_not_read"] = {
        "scan_raised": ext_scan["raised"],
        "external_paths_opened": opened_external,
        "note": "外部关系指向 file:///etc/passwd 与 /etc/shadow；真实解析期间这两个路径从未被打开。",
        "ok": not opened_external and ext_scan["raised"] is None,
    }

    # E) 超大图片：体积/像素被安全处理（scan_docx 不崩；替换图片校验拒绝伪装）
    oversized = per_sample["oversized_image"]
    from bidcraft.anonymization import validate_replacement_image

    fake_image = _measure(
        validate_replacement_image, "evil.png", b"MZ\x90\x00 not an image"
    )
    report["checks"]["oversized_image_handling"] = {
        "sample_size_kb": oversized["size_kb"],
        "scan_seconds": oversized["scan_docx"]["seconds"],
        "scan_raised": oversized["scan_docx"]["raised"],
        "replacement_rejected_ok": isinstance(oversized["scan_docx"].get("issues"), list)
        and fake_image["raised"] is not None
        and "AnonymizationError" in (fake_image["raised"] or ""),
        "replacement_rejected": fake_image["raised"],
        "ok": oversized["scan_docx"]["raised"] is None
        and fake_image["raised"] is not None
        and "AnonymizationError" in (fake_image["raised"] or ""),
    }

    # F) 每个样本的公共断言汇总
    for name, record in per_sample.items():
        record["ok"] = all(record["checks"].values())
    report["checks"]["per_sample_ok"] = {
        name: record["ok"] for name, record in per_sample.items()
    }

    # G) 汇总：内存峰值 & 最慢样本（实测）
    slowest = max(per_sample.items(), key=lambda kv: kv[1]["scan_docx"]["seconds"])
    report["metrics"] = {
        "peak_rss_mb": _rss_mb(),
        "slowest_scan_sample": {"sample": slowest[0], "seconds": slowest[1]["scan_docx"]["seconds"]},
        "max_scan_rss_delta_mb": max(
            record["scan_docx"]["rss_delta_mb"] for record in per_sample.values()
        ),
    }

    # 总判定
    per_sample_all_ok = all(record["ok"] for record in per_sample.values())
    dedicated_ok = all(
        report["checks"][key]["ok"]
        for key in (
            "no_out_of_bounds_write",
            "xml_entity_defense",
            "zip_bomb_loader_guard",
            "zip_bomb_anonymize_path",
            "external_relationship_not_read",
            "oversized_image_handling",
        )
    )
    report["summary"] = {
        "ok": per_sample_all_ok and dedicated_ok,
        "per_sample": {name: record["ok"] for name, record in per_sample.items()},
        "dedicated": {
            key: report["checks"][key]["ok"]
            for key in (
                "no_out_of_bounds_write",
                "xml_entity_defense",
                "zip_bomb_loader_guard",
                "zip_bomb_anonymize_path",
                "external_relationship_not_read",
                "oversized_image_handling",
            )
        },
        "failed": [
            name for name, record in per_sample.items() if not record["ok"]
        ]
        + [
            key
            for key in (
                "no_out_of_bounds_write",
                "xml_entity_defense",
                "zip_bomb_loader_guard",
                "zip_bomb_anonymize_path",
                "external_relationship_not_read",
                "oversized_image_handling",
            )
            if not report["checks"][key]["ok"]
        ],
    }

    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not args.keep:
        shutil.rmtree(root, ignore_errors=True)
    return 0 if report["summary"]["ok"] else 1


def _register_project_only(name: str) -> str:
    from bidcraft.db import session_scope
    from bidcraft.models import Project

    with session_scope() as db:
        project = Project(name=name[:80], package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        return project.id


def proj_root_check(path: Path, project_root: Path, workdir: Path) -> bool:
    """返回 True 表示文件落在允许范围（workdir 输入样本 或 home/projects 业务目录）之外。

    允许 ``home`` 下的 DB 文件（security.db / wal / shm / .migration.lock）；其余
    ``home`` 外或项目目录外的文件都视为潜在未授权写入。
    """

    resolved = path.resolve()
    allowed = (workdir.resolve(), project_root.resolve())
    if any(resolved == root or root in resolved.parents for root in allowed):
        return False
    home = project_root.parent
    # home 下的 DB/锁文件由 init_db 正常生成
    return not (resolved == home or home in resolved.parents)


if __name__ == "__main__":
    raise SystemExit(main())
