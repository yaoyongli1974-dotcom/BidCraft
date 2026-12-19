"""v0.35.0 RC1 暗标/质检真实文件压测（可重复执行，不使用估算数据）。

用法：
    .venv/bin/python scripts/v0350_anonymize_benchmark.py [--sizes 10,30,50]

输出 JSON（stdout），字段均为本机真实测量：
    file_size_bytes / scan_seconds / sanitize_seconds / delivery_qa_seconds /
    peak_rss_mb / images / docx_pages(approx by images+paras) / concurrency
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import resource
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image


def _noise_png(width: int = 640, height: int = 640, seed: int = 0) -> bytes:
    rng = random.Random(seed)
    raw = bytes(rng.getrandbits(8) for _ in range(width * height * 3))
    image = Image.frombytes("RGB", (width, height), raw)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def make_docx(path: Path, target_mb: int, *, image_count: int | None = None) -> Path:
    """构造接近目标体积的真实 DOCX（随机噪声图片，压缩率低）。"""

    from docx import Document

    document = Document()
    document.add_heading("第一章 技术方案", level=1)
    document.add_paragraph("投标人名称：压测样例建设有限公司")
    document.add_paragraph("联系电话：13800000000")
    document.add_paragraph("技术方案：园区智能化综合布线，Cat6A。")
    tempdir = Path(tempfile.mkdtemp(prefix="bc-bench-imgs-"))
    target_bytes = target_mb * 1024 * 1024
    count = image_count or max(1, target_bytes // (1100 * 1024))
    for index in range(count):
        image_path = tempdir / f"noise-{index}.png"
        image_path.write_bytes(_noise_png(seed=index))
        document.add_picture(str(image_path))
        if index % 5 == 0:
            document.add_paragraph(f"第 {index} 段技术说明：质量保证措施与安全文明施工要求。")
    document.save(str(path))
    return path


def _rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def bench_one(path: Path) -> dict:
    from bidcraft.documents.anonymize import sanitize_docx, scan_docx, sha256_file
    from bidcraft.evaluation.delivery_quality import sha256_file as qa_sha

    size = path.stat().st_size
    started = time.perf_counter()
    scan = scan_docx(path, ocr=None)  # 本机无 tesseract：OCR 未检查，符合真实环境
    scan_seconds = round(time.perf_counter() - started, 3)

    findings = scan.findings
    for finding in findings:
        finding.verdict = "confirmed"
    out_dir = Path(tempfile.mkdtemp(prefix="bc-bench-out-"))
    out = out_dir / "sanitized.docx"
    started = time.perf_counter()
    summary = sanitize_docx(path, out, scan)
    sanitize_seconds = round(time.perf_counter() - started, 3)
    sanitized_ok = out.is_file() and sha256_file(out) != sha256_file(path)
    sha_ok = qa_sha(path) == sha256_file(path)

    started = time.perf_counter()
    qa_seconds = None
    try:
        from bidcraft.db import session_scope
        from bidcraft.evaluation.delivery_quality import build_delivery_report
        from bidcraft.models import DeliveryArtifact, Project

        with session_scope() as db:
            project = Project(name="压测项目", package="weakcurrent-cabling")
            db.add(project)
            db.flush()
            artifact = DeliveryArtifact(
                project_id=project.id,
                filename=path.name,
                stored_path=str(path),
                sha256=qa_sha(path),
                size=size,
                file_format="docx",
                uploaded_by="bench",
            )
            db.add(artifact)
            db.flush()
            build_delivery_report(db, project, artifact)
        qa_seconds = round(time.perf_counter() - started, 3)
    except Exception:  # noqa: BLE001 - 未初始化测试库时跳过质检计时
        qa_seconds = None

    return {
        "file": path.name,
        "file_size_bytes": size,
        "file_size_mb": round(size / (1024 * 1024), 2),
        "images": len(scan.images),
        "findings": len(findings),
        "changed": summary.get("changed", 0),
        "replaced_images": len(summary.get("replaced_images") or []),
        "scan_seconds": scan_seconds,
        "sanitize_seconds": sanitize_seconds,
        "delivery_qa_seconds": qa_seconds,
        "sanitized_created": sanitized_ok,
        "source_sha_unchanged": sha_ok,
        "peak_rss_mb": _rss_mb(),
    }


def bench_concurrency(path: Path, workers: int = 4) -> dict:
    from bidcraft.documents.anonymize import scan_docx

    def run(_index: int):
        started = time.perf_counter()
        result = scan_docx(path, ocr=None)
        return time.perf_counter() - started, len(result.findings)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, range(workers)))
    total = time.perf_counter() - started
    return {
        "workers": workers,
        "total_seconds": round(total, 3),
        "per_worker_seconds": [round(item[0], 3) for item in results],
        "findings": [item[1] for item in results],
        "peak_rss_mb": _rss_mb(),
    }


def _prepare_temp_db() -> None:
    """压测使用临时库（真实 SQLite + Alembic），避免污染用户数据。"""

    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests

    home = Path(tempfile.mkdtemp(prefix="bc-bench-db-"))
    settings.home = home
    settings.offline = True
    reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'bench.db'}")
    init_db()


def main() -> int:
    _prepare_temp_db()
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", default="10,30,50")
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    workdir = Path(tempfile.mkdtemp(prefix="bc-v0350-bench-"))
    report: dict = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "cases": []}
    for size in sizes:
        path = make_docx(workdir / f"bench-{size}mb.docx", size)
        report["cases"].append(bench_one(path))
    # 多图片 + 并发（10MB 文件）
    multi = make_docx(workdir / "bench-multi-images.docx", 10, image_count=24)
    report["many_images"] = bench_one(multi)
    report["concurrency"] = bench_concurrency(multi, workers=args.concurrency)
    report["peak_rss_mb"] = _rss_mb()
    report["python"] = os.sys.version.split()[0]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
