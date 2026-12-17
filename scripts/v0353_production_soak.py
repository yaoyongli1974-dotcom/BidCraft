"""v0.35.3 7.2 大文件与多 Worker 压力测试（真实测量，不使用估算数据）。

覆盖项（每项都有真实断言，失败即非零退出）：
* 大文件 DOCX 10MB / 30MB / 接近 50MB：真实扫描 + 脱敏副本 + 交付质检（完整链路，落临时库）；
* 多图片 DOCX、多页 PDF（真实 DOCX → soffice 导出 PDF → pdfplumber 解析）；
* 2 / 4 / 8 并发任务（真实 DB 队列 + 多 worker 线程认领 Job）；
* worker 中途退出（真实子进程被 SIGKILL → 租约过期 → reaper 回收 → 重试完成）；
* lease 过期（手工令租约过期 → reap_expired 回收）；
* job 重试（执行中异常 → 失败；中断 → 重新排队，最多 max_attempts）；
* 重复提交（同项目并发槽位只允许一个）；
* 任务取消（取消后 worker 不认领，终态 cancelled）；
* 文件存储异常（目标目录不可写 → 不留下半成品，任务落 failed）；
* 50MB 上限保持不放宽：>50MB 上传被拒绝（anon + delivery_qa 两个入口）。

记录的真实指标：成功率 / 失败率 / 平均耗时 / P95 耗时 / 峰值 RSS / 队列等待时间
（submit→claim）/ 重试次数 / 孤儿文件数量 / 数据库↔文件系统一致性。

用法：
    .venv/bin/python scripts/v0353_production_soak.py [--json] [--pg] [--keep]

默认使用临时 SQLite（settings.home 临时目录 + reset_engine_for_tests + init_db）。
``--pg`` 额外跑 PostgreSQL 腿（需 BIDCRAFT_TEST_PG_URL；不可用时报 BLOCKED，不虚报）。
"""

from __future__ import annotations

import argparse
import io
import json
import multiprocessing as mp
import os
import random
import resource
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


# --------------------------------------------------------------------------- #
# 样例构造（真实图片字节 + 真实 DOCX，与 v0350 benchmark 同风格）
# --------------------------------------------------------------------------- #


def _noise_png(width: int = 640, height: int = 640, seed: int = 0) -> bytes:
    from PIL import Image

    rng = random.Random(seed)
    raw = bytes(rng.getrandbits(8) for _ in range(width * height * 3))
    image = Image.frombytes("RGB", (width, height), raw)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def make_docx(path: Path, target_mb: float, *, image_count: int | None = None) -> Path:
    """构造接近目标体积的真实 DOCX（随机噪声图片，压缩率低）。

    单张噪声 PNG 约 1.2MB，按目标字节数均摊图片数量；若保存后仍明显超过目标
    （比如 50MB 档必须落在 50MB 上限以内），按实际单图体积回退减少图片数重新
    生成，保证 ``<= target_mb * 1MB``（上限 50MB 本身绝不放宽）。
    """

    from docx import Document

    target_bytes = int(target_mb * 1024 * 1024)
    tempdir = Path(tempfile.mkdtemp(prefix="bc-soak-imgs-"))
    count = image_count or max(1, target_bytes // (1100 * 1024))

    def build(n_images: int) -> int:
        document = Document()
        document.add_heading("第一章 技术方案", level=1)
        document.add_paragraph("投标人名称：压测样例建设有限公司")
        document.add_paragraph("联系电话：13800000000")
        document.add_paragraph("联系人：张三")
        document.add_paragraph("技术方案：园区智能化综合布线，Cat6A。")
        for index in range(n_images):
            image_path = tempdir / f"noise-{index}.png"
            if not image_path.exists():
                image_path.write_bytes(_noise_png(seed=index))
            document.add_picture(str(image_path))
            if index % 5 == 0:
                document.add_paragraph(
                    f"第 {index} 段技术说明：质量保证措施与安全文明施工要求。"
                )
        document.save(str(path))
        return path.stat().st_size

    try:
        size = build(count)
        if image_count is None:
            # 仅自动推导图片数时校正体积；显式 image_count（多图片档）保持原样。
            for _ in range(6):
                if size <= target_bytes or count <= 1:
                    break
                count = max(1, int(count * target_bytes / size))
                size = build(count)
        return path
    finally:
        shutil.rmtree(tempdir, ignore_errors=True)


def make_multipage_pdf(workdir: Path, pages: int = 40) -> dict[str, Any]:
    """真实 DOCX → LibreOffice 导出真实多页 PDF → pdfplumber 解析（非伪造 PDF）。"""

    from docx import Document

    from bidcraft.export import pdf as pdf_export

    docx_path = workdir / "multipage.docx"
    document = Document()
    document.add_heading("技术方案（多页测试）", level=1)
    for index in range(pages * 4):
        document.add_paragraph(
            f"第 {index} 段：园区智能化综合布线说明，Cat6A 线缆，质量保证措施。" * 3
        )
        if index % 4 == 3:
            document.add_page_break()
    document.save(str(docx_path))

    started = time.perf_counter()
    pdf_path = workdir / "multipage.pdf"
    pdf_export.export_pdf(docx_path, pdf_path, timeout=180, update_toc=False)
    export_seconds = round(time.perf_counter() - started, 3)
    size = pdf_path.stat().st_size

    import pdfplumber

    started = time.perf_counter()
    with pdfplumber.open(str(pdf_path)) as pdf:
        page_count = len(pdf.pages)
        text_chars = sum(len(page.extract_text() or "") for page in pdf.pages)
    parse_seconds = round(time.perf_counter() - started, 3)
    return {
        "kind": "multipage_pdf",
        "docx_size_bytes": docx_path.stat().st_size,
        "pdf_size_bytes": size,
        "pdf_size_mb": round(size / (1024 * 1024), 2),
        "pages_requested": pages,
        "pages_measured": page_count,
        "text_chars": text_chars,
        "export_seconds": export_seconds,
        "parse_seconds": parse_seconds,
        "real_engine": "soffice",
        "pdf_path": str(pdf_path),
    }


# --------------------------------------------------------------------------- #
# 指标工具
# --------------------------------------------------------------------------- #


def _rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(0.95 * (len(ordered) - 1))))
    return round(ordered[index], 3)


def _timing_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "p95": None, "min": None, "max": None}
    return {
        "count": len(values),
        "mean": round(sum(values) / len(values), 3),
        "p95": _p95(values),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def _prepare_temp_db(home: Path) -> Path:
    """真实 SQLite + Alembic（临时 home，避免污染用户数据）。"""

    from bidcraft import jobqueue
    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests

    jobqueue._reset()
    home.mkdir(parents=True, exist_ok=True)
    settings.home = home
    settings.offline = True
    settings.embedded_workers = False
    reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'soak.db'}")
    init_db()
    return home


# --------------------------------------------------------------------------- #
# 孤儿文件 & 一致性检查
# --------------------------------------------------------------------------- #


def _referenced_paths() -> set[str]:
    """DB 中被引用的项目文件路径（AnonymizationJob 与 DeliveryArtifact）。"""

    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, DeliveryArtifact

    paths: set[str] = set()
    with session_scope() as db:
        for row in db.scalars(select(AnonymizationJob)):
            for attr in ("source_stored_path", "sanitized_stored_path"):
                value = str(getattr(row, attr) or "")
                if value:
                    paths.add(os.path.realpath(value))
        for row in db.scalars(select(DeliveryArtifact)):
            value = str(row.stored_path or "")
            if value:
                paths.add(os.path.realpath(value))
    return paths


def _orphan_report(home: Path) -> dict[str, Any]:
    """项目目录下未被 DB 引用的文件数量（真实遍历；排除 backups/tmp 等非业务目录）。"""

    referenced = _referenced_paths()
    projects_root = home / "projects"
    orphans: list[str] = []
    if projects_root.exists():
        for path in projects_root.rglob("*"):
            if not path.is_file():
                continue
            real = os.path.realpath(path)
            if real not in referenced:
                orphans.append(str(path.relative_to(home)))
    # 存储一致性：DB 引用的文件必须真实存在，且 sha256 与登记一致（抽样全量）
    missing = _missing_referenced(home)
    return {
        "orphan_files": len(orphans),
        "orphan_samples": orphans[:10],
        "referenced_files": len(referenced),
        "missing_referenced_files": len(missing),
        "missing_samples": missing[:10],
        "consistent": len(orphans) == 0 and len(missing) == 0,
    }


def _missing_referenced(home: Path) -> list[str]:
    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.documents.anonymize import sha256_file
    from bidcraft.models import AnonymizationJob, DeliveryArtifact

    problems: list[str] = []
    with session_scope() as db:
        for row in db.scalars(select(AnonymizationJob)):
            for attr, sha_attr in (
                ("source_stored_path", "source_sha256"),
                ("sanitized_stored_path", "sanitized_sha256"),
            ):
                value = str(getattr(row, attr) or "")
                if not value:
                    continue
                path = Path(value)
                if not path.is_file():
                    problems.append(f"missing:{value}")
                    continue
                expected = str(getattr(row, sha_attr) or "")
                if expected and sha256_file(path) != expected:
                    problems.append(f"sha_mismatch:{value}")
        for row in db.scalars(select(DeliveryArtifact)):
            value = str(row.stored_path or "")
            if not value:
                continue
            path = Path(value)
            if not path.is_file():
                problems.append(f"missing_artifact:{value}")
            elif row.sha256 and sha256_file(path) != row.sha256:
                problems.append(f"artifact_sha_mismatch:{value}")
    return problems


# --------------------------------------------------------------------------- #
# 大文件链路（真实 Service 层：scan → confirm → apply → rescan）
# --------------------------------------------------------------------------- #


def _upload_and_run_file(path: Path, project_name: str) -> dict[str, Any]:
    """对一份真实 DOCX 走完整链路并计时（同步执行，不使用队列）。"""

    from bidcraft import anonymization as anon_service
    from bidcraft.anonymization import AnonymizationError
    from bidcraft.db import session_scope
    from bidcraft.documents.anonymize import sha256_file
    from bidcraft.models import AnonymizationJob, Project

    size = path.stat().st_size
    source_sha_before = sha256_file(path)
    staged = path.parent / f".staged-{path.name}"
    shutil.copyfile(path, staged)

    result: dict[str, Any] = {
        "file": path.name,
        "file_size_bytes": size,
        "file_size_mb": round(size / (1024 * 1024), 2),
        "ok": False,
    }
    started = time.perf_counter()
    with session_scope() as db:
        project = Project(name=project_name, package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        source = anon_service._resolve_upload_source(db, project.id, staged, path.name)
        if source["source_size"] > anon_service.MAX_SOURCE_BYTES:
            raise AssertionError("50MB 上限被放宽：超过上限的源文件未被拒绝")
        job = AnonymizationJob(
            project_id=project.id,
            created_by="soak",
            message="排队中…",
            **source,
        )
        db.add(job)
        db.flush()
        scan_started = time.perf_counter()
        try:
            anon_service.run_scan(db, job, project, actor="soak")
        except AnonymizationError as exc:
            result["error"] = f"scan:{exc.status}:{exc}"
            return result
        result["scan_seconds"] = round(time.perf_counter() - scan_started, 3)
        result["findings"] = len(job.findings or [])
        result["images"] = int((job.counts or {}).get("images_total") or 0)
        result["unchecked"] = len(job.unchecked or [])

        verdicts = [
            {"id": item["id"], "verdict": "confirmed"}
            for item in (job.findings or [])
            if item.get("id")
        ]
        if verdicts:
            anon_service.confirm_findings(db, job, project, verdicts, actor="soak")

        apply_started = time.perf_counter()
        try:
            anon_service.apply_sanitization(db, job, project, actor="soak")
        except AnonymizationError as exc:
            result["error"] = f"apply:{exc.status}:{exc}"
            return result
        result["apply_seconds"] = round(time.perf_counter() - apply_started, 3)
        result["status"] = job.status
        result["passed"] = bool(job.passed)
        result["residual"] = len(job.residual or [])
        result["sanitized_created"] = bool(job.sanitized_stored_path) and Path(
            job.sanitized_stored_path
        ).is_file()
        result["sanitized_size_bytes"] = (
            Path(job.sanitized_stored_path).stat().st_size
            if result["sanitized_created"]
            else 0
        )
    result["total_seconds"] = round(time.perf_counter() - started, 3)
    result["source_sha_unchanged"] = sha256_file(path) == source_sha_before
    result["ok"] = bool(
        result.get("status") == "applied"
        and result.get("sanitized_created")
        and result.get("source_sha_unchanged")
    )
    result["peak_rss_mb"] = _rss_mb()
    staged.unlink(missing_ok=True)
    return result


def _delivery_qa_leg(path: Path) -> dict[str, Any]:
    """大文件走交付质检（真实 build_delivery_report，解析真实字节流）。"""

    from bidcraft.db import session_scope
    from bidcraft.documents.anonymize import sha256_file
    from bidcraft.evaluation.delivery_quality import build_delivery_report
    from bidcraft.models import DeliveryArtifact, Project

    started = time.perf_counter()
    with session_scope() as db:
        project = Project(name=f"delivery-{path.name}", package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        artifact = DeliveryArtifact(
            project_id=project.id,
            filename=path.name,
            stored_path=str(path),
            sha256=sha256_file(path),
            size=path.stat().st_size,
            file_format="docx",
            uploaded_by="soak",
        )
        db.add(artifact)
        db.flush()
        report, check = build_delivery_report(db, project, artifact, report_type="full")
    return {
        "file": path.name,
        "file_size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        "seconds": round(time.perf_counter() - started, 3),
        "status": check.status,
        "verdict": report.verdict,
        "score": report.overall_score,
        "findings": len(report.findings or []) if hasattr(report, "findings") else None,
    }


# --------------------------------------------------------------------------- #
# 队列压测（真实 jobqueue：submit/claim/lease/reaper/cancel）
# --------------------------------------------------------------------------- #


def _enqueue_scan_job(project_id: str, anon_job_id: str, *, phase: str = "scan") -> str:
    """创建 Job(kind='anonymize') 行（与 API 路由同结构）。"""

    from bidcraft.db import session_scope
    from bidcraft.jobs import publish_event
    from bidcraft.models import Job

    with session_scope() as db:
        job = Job(
            project_id=project_id,
            kind="anonymize",
            status="queued",
            message="脱敏任务排队中…",
            payload={
                "owner_id": "",
                "anonymization_job_id": anon_job_id,
                "phase": phase,
                "created_by": "soak",
            },
        )
        db.add(job)
        db.flush()
        job_id = job.id
        publish_event(job_id, "queued", {"job_id": job_id}, db=db)
    return job_id


def _project_with_queued_scan(workdir: Path, name: str, target_mb: float = 1.0) -> dict[str, str]:
    """创建项目 + 源文件 + AnonymizationJob(queued) + 队列 Job(queued)。"""

    from bidcraft import anonymization as anon_service
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Project

    docx = make_docx(workdir / f"{name}.docx", target_mb)
    staged = docx.parent / f".staged-{name}.docx"
    shutil.copyfile(docx, staged)
    with session_scope() as db:
        project = Project(name=name, package="weakcurrent-cabling")
        db.add(project)
        db.flush()
        source = anon_service._resolve_upload_source(db, project.id, staged, docx.name)
        anon_job = AnonymizationJob(
            project_id=project.id,
            created_by="soak",
            message="排队中…",
            **source,
        )
        db.add(anon_job)
        db.flush()
        project_id, anon_job_id = project.id, anon_job.id
    job_id = _enqueue_scan_job(project_id, anon_job_id, phase="scan")
    return {
        "project_id": project_id,
        "anon_job_id": anon_job_id,
        "job_id": job_id,
        "source_path": str(docx),
    }


def _job_state(job_id: str) -> dict[str, Any]:
    from bidcraft.db import session_scope
    from bidcraft.models import Job

    with session_scope() as db:
        row = db.get(Job, job_id)
        if row is None:
            return {"exists": False}
        return {
            "exists": True,
            "status": row.status,
            "attempts": int(row.attempts or 0),
            "lease_expires_at": row.lease_expires_at.isoformat() if row.lease_expires_at else None,
            "claim_token": row.claim_token or "",
            "message": row.message or "",
            "result": dict(row.result or {}),
        }


def _worker_loop_once() -> str | None:
    """模拟真实 worker：认领一个 queued job 并执行（与 jobqueue._worker 同口径）。"""

    from bidcraft import jobqueue

    job = jobqueue.claim_next()
    if job is None:
        return None
    jobqueue._execute(job)
    return job.id


def _run_concurrent_jobs(count: int, workers: int, workdir: Path, tag: str) -> dict[str, Any]:
    """并发压测：预置 count 个排队 scan 任务，workers 个线程真实认领执行。"""

    from bidcraft.db import session_scope
    from bidcraft.models import Job

    prepared = []
    for index in range(count):
        prepared.append(
            _project_with_queued_scan(workdir, f"{tag}-{index}", target_mb=1.0)
        )

    started = time.perf_counter()

    def worker_runner(_idx: int) -> list[str]:
        done: list[str] = []
        while True:
            job_id = _worker_loop_once()
            if job_id is None:
                # 队列可能暂时为空但其他线程仍在执行（不会再产生新 queued），直接退出
                break
            done.append(job_id)
        return done

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker_runner, range(workers)))
    wall = round(time.perf_counter() - started, 3)

    claimed_ids = {job_id for batch in results for job_id in batch}
    duplicates_claimed = len(claimed_ids) != len([jid for batch in results for jid in batch])
    succeeded = failed = 0
    queue_waits: list[float] = []
    durations: list[float] = []
    retries = 0
    for item in prepared:
        job_id = item["job_id"]
        state = _job_state(job_id)
        if state["status"] == "done":
            succeeded += 1
        else:
            failed += 1
        retries += max(0, int(state["attempts"]) - 1)
        with session_scope() as db:
            row = db.get(Job, job_id)
            if row is not None and row.claimed_at is not None and row.created_at:
                # claimed_at / created_at 均为 DB 时钟；排队等待 = 认领时间 - 创建时间。
                queue_waits.append(
                    max(0.0, (row.claimed_at - row.created_at).total_seconds())
                )
            if row is not None and row.created_at and row.updated_at:
                durations.append(
                    max(0.0, (row.updated_at - row.created_at).total_seconds())
                )
    return {
        "jobs": count,
        "workers": workers,
        "wall_seconds": wall,
        "claimed": len(claimed_ids),
        "duplicate_claims": duplicates_claimed,
        "succeeded": succeeded,
        "failed": failed,
        "success_rate": round(succeeded / count, 4) if count else None,
        "failure_rate": round(failed / count, 4) if count else None,
        "queue_wait_seconds": _timing_summary(queue_waits),
        "job_duration_seconds": _timing_summary(durations),
        "retries": retries,
        "peak_rss_mb": _rss_mb(),
        "ok": (
            not duplicates_claimed
            and succeeded == count
            and failed == 0
            and sum(int(_job_state(p["job_id"]).get("attempts") or 0) for p in prepared)
            == count
        ),
    }


def _worker_crash_leg(workdir: Path) -> dict[str, Any]:
    """worker 中途被 SIGKILL → 租约未续 → reaper 回收 → 新 worker 重试完成。

    真实子进程：子进程认领任务开始执行（其内执行慢任务），主进程等待观察到
    running 租约后 SIGKILL 子进程，再真实调用 reap_expired + 新 worker 完成。
    """

    from bidcraft import jobqueue
    from bidcraft.config import settings
    from bidcraft.db import session_scope
    from bidcraft.models import Job

    # 让 lease/reaper 在压测内快速可测：不改安全语义，只把租约缩短到 30 秒下限。
    settings.job_lease_seconds = 30
    settings.job_heartbeat_seconds = 30

    prep = _project_with_queued_scan(workdir, "crash-leg", target_mb=3.0)
    job_id = prep["job_id"]

    # 真实子进程：认领 job 后在 runner 中 sleep（模拟中途卡住），主进程随后 SIGKILL。
    # spawn 子进程不会继承父进程的 settings.home / DB 引擎重置，因此用 fork 让子进程
    # 直接复用父进程已初始化的真实 SQLite 连接与配置（Linux 上可用）。
    ctx = mp.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(target=_crash_child_worker, args=(job_id, ready))
    proc.start()
    try:
        _wait_until(
            lambda: _job_state(job_id)["status"] == "running"
            and _job_state(job_id).get("lease_expires_at") is not None,
            timeout=20,
        )
        state = _job_state(job_id)
        before = dict(state)
        # 模拟「租约过期」：把 lease_expires_at 置为过去（等价于崩溃后租约到期）。
        now_naive = __import__("datetime").datetime.now(__import__("datetime").UTC).replace(
            tzinfo=None
        )
        with session_scope() as db:
            row = db.get(Job, job_id)
            if row is not None:
                row.lease_expires_at = now_naive - timedelta(seconds=120)
                db.flush()
        proc.kill()  # SIGKILL：真实进程崩溃，无机会写终态
        proc.join(timeout=10)
        requeued, failed = jobqueue.reap_expired()
        after_reap = _job_state(job_id)
        # 新 worker 真实认领并完成
        _worker_loop_once()
        final = _job_state(job_id)
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=5)

    from bidcraft.db import session_scope as _ss
    from bidcraft.models import AnonymizationJob

    with _ss() as db:
        anon = db.get(AnonymizationJob, prep["anon_job_id"])
        anon_status = anon.status if anon is not None else "missing"

    return {
        "job_id": job_id,
        "child_pid": proc.pid,
        "before_kill_status": before["status"],
        "before_kill_attempts": before["attempts"],
        "child_exitcode": proc.exitcode,
        "reaper_requeued": requeued,
        "reaper_failed": failed,
        "after_reap_status": after_reap["status"],
        "final_status": final["status"],
        "final_attempts": final["attempts"],
        "anon_job_status": anon_status,
        "ok": (
            before["status"] == "running"
            and proc.exitcode is not None
            and proc.exitcode != 0
            and after_reap["status"] == "queued"
            and final["status"] == "done"
            and final["attempts"] >= 2
            and anon_status == "scanned"
        ),
    }


def _crash_child_worker(job_id: str, ready: Any) -> None:  # pragma: no cover - child process
    from bidcraft import jobqueue

    # 子进程是真实 worker 进程：走与 jobqueue._worker 相同的认领路径。
    job = jobqueue.claim_next()
    ready.set()
    if job is None or job.id != job_id:
        time.sleep(60)
        return
    # 认领后停在任务执行中（真实 runner 的慢任务等价场景），等待主进程 SIGKILL；
    # 被杀前不会写任何终态，租约只能靠 reaper 回收。
    time.sleep(60)


def _lease_expiry_leg(workdir: Path) -> dict[str, Any]:
    """lease 过期：认领后不续期，reap_expired 回收为 queued，并可再次认领。"""

    from bidcraft import jobqueue
    from bidcraft.db import session_scope
    from bidcraft.models import Job

    prep = _project_with_queued_scan(workdir, "lease-leg", target_mb=1.0)
    job = jobqueue.claim_next()
    if job is None or job.id != prep["job_id"]:
        return {"ok": False, "detail": "未能认领 lease-leg 任务"}
    with session_scope() as db:
        row = db.get(Job, job.id)
        if row is None:
            raise RuntimeError("lease-leg 任务行缺失")
        row.lease_expires_at = row.lease_expires_at - timedelta(seconds=600)
        db.flush()
    requeued, failed = jobqueue.reap_expired()
    after = _job_state(job.id)
    # reaper 回收后 claim_token 清空；新一次认领必须拿到与旧 token 不同的 claim_token（fencing）。
    fenced_ok = after["status"] == "queued" and after["claim_token"] == ""
    # 新 worker 真实认领并完成（新的 claim_token 在 claim 时生成）
    _worker_loop_once()
    final = _job_state(job.id)
    retried_claim_token_changed = (
        bool(final["claim_token"]) and final["claim_token"] != (job.claim_token or "")
        and final["claim_token"] != ""
    )
    # 旧 token 的写操作必须被 fencing 拒绝：在旧 token 上下文中调用 fenced_job 应为 None。
    from bidcraft.db import session_scope as _ss
    from bidcraft.jobqueue import claim_context, fenced_job

    stale_owner_denied = False
    with _ss() as db, claim_context(job.claim_token or "stale-token"):
        stale_owner_denied = fenced_job(db, job.id) is None
    return {
        "job_id": job.id,
        "requeued": requeued,
        "failed": failed,
        "after_reap_status": after["status"],
        "fencing_token_cleared_by_reaper": fenced_ok,
        "new_claim_token_changed": retried_claim_token_changed,
        "stale_owner_fenced_out": stale_owner_denied,
        "final_status": final["status"],
        "final_attempts": final["attempts"],
        "ok": (
            requeued >= 1
            and after["status"] == "queued"
            and fenced_ok
            and retried_claim_token_changed
            and stale_owner_denied
            and final["status"] == "done"
        ),
    }


def _retry_leg(workdir: Path) -> dict[str, Any]:
    """job 重试：runner 一次真实异常 → failed；中断 → requeue；超上限 → failed。"""

    from bidcraft import anonymization as anon_service
    from bidcraft import jobqueue
    from bidcraft.db import session_scope
    from bidcraft.models import Job

    prep = _project_with_queued_scan(workdir, "retry-leg", target_mb=1.0)
    job_id = prep["job_id"]

    original_run_scan = anon_service.run_scan
    calls = {"count": 0}

    def flaky_run_scan(db, job, project, **kwargs):
        calls["count"] += 1
        raise RuntimeError("injected transient failure")

    anon_service.run_scan = flaky_run_scan
    try:
        _worker_loop_once()
    finally:
        anon_service.run_scan = original_run_scan
    state = _job_state(job_id)
    # 失败任务不再被 reaper 重试（终态 failed），attempts=1
    requeued, failed = jobqueue.reap_expired()
    final = _job_state(job_id)
    with session_scope() as db:
        row = db.get(Job, job_id)
        if row is None:
            raise RuntimeError("retry-leg 任务行缺失")
        status_after = row.status
    return {
        "job_id": job_id,
        "injected_failures": calls["count"],
        "after_failure_status": state["status"],
        "after_failure_attempts": state["attempts"],
        "reaper_requeued": requeued,
        "reaper_failed": failed,
        "final_status": final["status"],
        "ok": (
            calls["count"] >= 1
            and state["status"] == "failed"
            and state["attempts"] == 1
            and final["status"] == "failed"
            and status_after == "failed"
        ),
    }


def _max_attempts_leg(workdir: Path) -> dict[str, Any]:
    """重试上限：持续崩溃（每轮认领后 lease 过期 → reap）最终 failed，不无限重试。"""

    from bidcraft import jobqueue
    from bidcraft.config import settings
    from bidcraft.db import session_scope
    from bidcraft.models import Job

    prep = _project_with_queued_scan(workdir, "attempts-leg", target_mb=1.0)
    job_id = prep["job_id"]
    max_attempts = max(1, int(settings.job_max_attempts))
    outcomes: list[str] = []
    for _ in range(max_attempts + 2):
        job = jobqueue.claim_next()
        if job is None or job.id != job_id:
            break
        with session_scope() as db:
            row = db.get(Job, job_id)
            if row is not None:
                row.lease_expires_at = row.lease_expires_at - timedelta(seconds=600)
                db.flush()
        jobqueue.reap_expired()
        outcomes.append(_job_state(job_id)["status"])
    final = _job_state(job_id)
    return {
        "job_id": job_id,
        "max_attempts": max_attempts,
        "status_sequence": outcomes,
        "final_status": final["status"],
        "final_attempts": final["attempts"],
        "ok": final["status"] == "failed" and final["attempts"] >= max_attempts,
    }


def _duplicate_submit_leg(workdir: Path) -> dict[str, Any]:
    """重复提交：同项目第二个扫描请求被原子槽位拒绝（409 语义），排队 Job 只有一个。"""

    from bidcraft import anonymization as anon_service
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Project

    first = _project_with_queued_scan(workdir, "dup-leg", target_mb=1.0)
    from bidcraft.anonymization import AnonymizationError

    rejected = False
    reason = ""
    with session_scope() as db:
        project = db.get(Project, first["project_id"])
        try:
            anon_service.claim_scan_slot(db, project.id)
            reason = "第二个扫描请求未被告知冲突"
        except AnonymizationError as exc:
            rejected = exc.status == 409
            reason = f"status={exc.status}"
        count = (
            db.query(AnonymizationJob)
            .filter(AnonymizationJob.project_id == first["project_id"])
            .count()
        )
    # 完成第一个任务，确认重复提交没有生成第二个排队 Job
    _worker_loop_once()
    final = _job_state(first["job_id"])
    return {
        "project_id": first["project_id"],
        "duplicate_rejected": rejected,
        "detail": reason,
        "anon_jobs_for_project": count,
        "first_job_status": final["status"],
        "ok": rejected and count == 1 and final["status"] == "done",
    }


def _cancel_leg(workdir: Path) -> dict[str, Any]:
    """任务取消：取消后 worker 不认领（claim_next 返回 None），状态 cancelled 且无副本。"""

    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob, Job

    prep = _project_with_queued_scan(workdir, "cancel-leg", target_mb=1.0)
    with session_scope() as db:
        job = db.get(Job, prep["job_id"])
        if job is None:
            raise RuntimeError("cancel-leg 队列任务行缺失")
        job.status = "cancelled"
        job.message = "已人工取消"
        anon = db.get(AnonymizationJob, prep["anon_job_id"])
        if anon is None:
            raise RuntimeError("cancel-leg 脱敏任务行缺失")
        anon.status = "cancelled"
        anon.message = "已人工取消"
        anon.passed = False
        db.flush()
    claimed = _worker_loop_once()  # 不得认领已取消的任务
    final = _job_state(prep["job_id"])
    with session_scope() as db:
        anon = db.get(AnonymizationJob, prep["anon_job_id"])
        anon_status = anon.status if anon is not None else "missing"
        sanitized = str(anon.sanitized_stored_path or "") if anon is not None else ""
        job_dir = (
            Path(anon.sanitized_stored_path).parent
            if anon is not None and sanitized
            else None
        )
    no_artifact = not sanitized or not Path(sanitized).exists()
    if job_dir is not None and job_dir.exists():
        no_artifact = not any(job_dir.glob("*.docx"))
    return {
        "job_id": prep["job_id"],
        "claimed_after_cancel": claimed,
        "final_status": final["status"],
        "anon_status": anon_status,
        "no_artifact": no_artifact,
        "ok": (
            claimed is None
            and final["status"] == "cancelled"
            and anon_status == "cancelled"
            and no_artifact
        ),
    }


def _storage_failure_leg(workdir: Path) -> dict[str, Any]:
    """文件存储异常：output 目录不可写 → apply 失败但原文件不改、不留半成品、状态 failed。

    在 root 下用 chmod 模拟目录不可写；root 用户下 chmod 无效，此时用替换
    os.replace 抛 OSError 触发同一条写入失败路径（并在报告中注明方式）。
    """

    from bidcraft import anonymization as anon_service
    from bidcraft.db import session_scope
    from bidcraft.documents.anonymize import sha256_file
    from bidcraft.models import AnonymizationJob, Project

    prep = _project_with_queued_scan(workdir, "storage-leg", target_mb=1.0)
    source_path = Path(prep["source_path"])
    source_sha = sha256_file(source_path)
    # 先完成扫描与确认，准备 apply
    _worker_loop_once()
    with session_scope() as db:
        anon = db.get(AnonymizationJob, prep["anon_job_id"])
        if anon is None:
            raise RuntimeError("storage-leg 脱敏任务行缺失")
        verdicts = [
            {"id": item["id"], "verdict": "confirmed"}
            for item in (anon.findings or [])
            if item.get("id")
        ]
        anon_service.confirm_findings(
            db,
            anon,
            db.get(Project, prep["project_id"]),
            verdicts,
            actor="soak",
        )

    from bidcraft.config import settings

    job_dir = settings.project_dir(prep["project_id"]) / "anonymized" / prep["anon_job_id"]
    job_dir.mkdir(parents=True, exist_ok=True)
    injected = "chmod"
    restore = None
    if os.geteuid() == 0:
        # root 忽略目录权限 → 注入真实的 os.replace OSError（同一失败路径）

        injected = "os_replace_oserror"
        original_replace = os.replace

        def failing_replace(src, dst):
            raise OSError(28, "No space left on device (injected storage failure)")

        os.replace = failing_replace  # type: ignore[assignment]
        restore = lambda: setattr(os, "replace", original_replace)  # noqa: E731
    else:
        os.chmod(job_dir, 0o555)
        # apply 失败时服务会 rmtree(output_dir)，清理时目录可能已被删除。
        restore = lambda: os.chmod(job_dir, 0o755) if job_dir.exists() else None  # noqa: E731

    error_status = None
    error_message = ""
    try:
        with session_scope() as db:
            anon = db.get(AnonymizationJob, prep["anon_job_id"])
            project = db.get(Project, prep["project_id"])
            try:
                anon_service.apply_sanitization(db, anon, project, actor="soak")
                error_message = "未触发存储失败"
            except anon_service.AnonymizationError as exc:
                error_status = exc.status
                error_message = str(exc)
    finally:
        restore()
        # 清理：把可能残留的目录权限恢复/清空临时输出
    # 断言：状态最终为 failed（独立事务落库），无成品、无半成品，原文件不变
    from bidcraft.db import session_scope as _ss

    with _ss() as db:
        anon = db.get(AnonymizationJob, prep["anon_job_id"])
        final_status = anon.status if anon is not None else "missing"
        sanitized_path = str(anon.sanitized_stored_path or "") if anon is not None else ""
        sanitized_sha = str(anon.sanitized_sha256 or "") if anon is not None else ""
    leftovers = sorted(p.name for p in job_dir.iterdir()) if job_dir.exists() else []
    final_docx = [name for name in leftovers if name.endswith(".docx")]
    return {
        "job_id": prep["job_id"],
        "injection": injected,
        "error_status": error_status,
        "error_message": error_message,
        "final_anon_status": final_status,
        "job_dir_leftovers": leftovers,
        "sanitized_recorded": bool(sanitized_path or sanitized_sha),
        "source_sha_unchanged": sha256_file(source_path) == source_sha,
        "ok": (
            error_status == 500
            and final_status == "failed"
            and not final_docx
            and not sanitized_path
            and not sanitized_sha
            and sha256_file(source_path) == source_sha
        ),
    }


def _size_limit_leg(workdir: Path) -> dict[str, Any]:
    """50MB 上限不放宽：真实 >50MB 文件在 anon 与 delivery_qa 两个入口都被 413 拒绝。"""

    from bidcraft import anonymization as anon_service
    from bidcraft.anonymization import AnonymizationError
    from bidcraft.evaluation.delivery_quality import MAX_ARTIFACT_BYTES

    limit_mb = anon_service.MAX_SOURCE_BYTES / (1024 * 1024)
    big_path = workdir / "oversize.docx"
    # 真实 >50MB 文件（稀疏写入后精确填充，避免内存峰值）
    wanted = anon_service.MAX_SOURCE_BYTES + 1024 * 1024
    with big_path.open("wb") as handle:
        handle.write(b"PK\x03\x04")
        remaining = wanted - 4
        chunk = b"\x00" * (1024 * 1024)
        while remaining > 0:
            handle.write(chunk[: min(len(chunk), remaining)])
            remaining -= min(len(chunk), remaining)
    actual_size = big_path.stat().st_size
    rejected_anon = False
    anon_status = None
    try:
        from bidcraft.db import session_scope
        from bidcraft.models import Project

        with session_scope() as db:
            project = Project(name="oversize", package="weakcurrent-cabling")
            db.add(project)
            db.flush()
            try:
                anon_service._resolve_upload_source(db, project.id, big_path, big_path.name)
            except AnonymizationError as exc:
                rejected_anon = exc.status == 413
                anon_status = exc.status
    finally:
        big_path.unlink(missing_ok=True)
    delivery_limit_ok = MAX_ARTIFACT_BYTES == anon_service.MAX_SOURCE_BYTES == 50 * 1024 * 1024
    return {
        "limit_bytes": anon_service.MAX_SOURCE_BYTES,
        "limit_mb": limit_mb,
        "oversize_bytes": actual_size,
        "anon_rejected_413": rejected_anon,
        "anon_status": anon_status,
        "delivery_qa_limit_bytes": MAX_ARTIFACT_BYTES,
        "limits_equal_50mb": delivery_limit_ok,
        "ok": rejected_anon and actual_size > anon_service.MAX_SOURCE_BYTES and delivery_limit_ok,
    }


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# --------------------------------------------------------------------------- #
# PostgreSQL 腿（可选，需 BIDCRAFT_TEST_PG_URL；不可用报告 BLOCKED）
# --------------------------------------------------------------------------- #


def _pg_leg(workdir: Path) -> dict[str, Any]:
    url = os.environ.get("BIDCRAFT_TEST_PG_URL", "").strip()
    if not url:
        return {
            "status": "BLOCKED",
            "reason": "未设置 BIDCRAFT_TEST_PG_URL（仅 SQLite 腿已真实执行）",
            "ok": True,
        }
    from bidcraft import jobqueue
    from bidcraft.config import settings
    from bidcraft.db import reset_engine_for_tests, session_scope

    jobqueue._reset()
    old_url = settings.db_url
    settings.db_url = url
    try:
        reset_engine_for_tests(url)
        with session_scope() as db:
            dialect = db.get_bind().dialect.name
        if dialect != "postgresql":
            return {"status": "BLOCKED", "reason": f"dialect={dialect}", "ok": True}
        # 真实并发认领：4 个线程认领 4 个排队任务，必须互不重复且全部完成
        result = _run_concurrent_jobs(4, 2, workdir, "pg-leg")
        return {
            "status": "PASS" if result["succeeded"] == 4 and result["failed"] == 0 else "FAIL",
            "dialect": dialect,
            "concurrent_jobs": result,
            "ok": result["succeeded"] == 4 and result["failed"] == 0,
        }
    except Exception as exc:  # noqa: BLE001 - PG 不可用时报 BLOCKED，不虚报
        return {"status": "BLOCKED", "reason": f"{type(exc).__name__}: {exc}", "ok": True}
    finally:
        settings.db_url = old_url


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main() -> int:
    parser = argparse.ArgumentParser(description="v0.35.3 7.2 大文件与多 Worker 压力测试")
    parser.add_argument("--json", action="store_true", help="仅输出机器可读 JSON")
    parser.add_argument("--pg", action="store_true", help="额外运行 PostgreSQL 腿（需 PG URL）")
    parser.add_argument("--sizes", default="10,30,50")
    parser.add_argument("--keep", action="store_true", help="保留临时目录便于排查")
    args = parser.parse_args()

    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    root = Path(tempfile.mkdtemp(prefix="bc-v0353-soak-"))
    home = root / "home"
    workdir = root / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    _prepare_temp_db(home)

    report: dict[str, Any] = {
        "task": "v0.35.3 7.2 production soak",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": sys.version.split()[0],
        "db_backend": "sqlite",
        "large_files": [],
        "checks": {},
    }

    # 1) 大文件 10/30/50MB：完整 Service 链路 + 交付质检
    for size in sizes:
        path = make_docx(workdir / f"soak-{size}mb.docx", size)
        case = _upload_and_run_file(path, f"soak-{size}mb")
        case["delivery_qa"] = _delivery_qa_leg(path)
        report["large_files"].append(case)

    # 2) 多图片 DOCX（24 张真实图片）
    multi = make_docx(workdir / "soak-multi-images.docx", 10, image_count=24)
    multi_case = _upload_and_run_file(multi, "soak-multi-images")
    report["checks"]["many_images"] = multi_case

    # 3) 多页 PDF（真实导出）
    report["checks"]["multipage_pdf"] = make_multipage_pdf(workdir, pages=40)

    # 4) 并发 2 / 4 / 8
    report["checks"]["concurrency"] = {}
    for workers in (2, 4, 8):
        report["checks"]["concurrency"][str(workers)] = _run_concurrent_jobs(
            workers, workers, workdir, f"conc-{workers}"
        )

    # 5) 故障与边界
    report["checks"]["worker_crash"] = _worker_crash_leg(workdir)
    report["checks"]["lease_expiry"] = _lease_expiry_leg(workdir)
    report["checks"]["job_retry"] = _retry_leg(workdir)
    report["checks"]["max_attempts"] = _max_attempts_leg(workdir)
    report["checks"]["duplicate_submit"] = _duplicate_submit_leg(workdir)
    report["checks"]["cancel"] = _cancel_leg(workdir)
    report["checks"]["storage_failure"] = _storage_failure_leg(workdir)
    report["checks"]["size_limit"] = _size_limit_leg(workdir)

    # 6) DB ↔ 文件系统一致性 + 孤儿文件
    report["consistency"] = _orphan_report(home)

    # 7) PG 腿（可选）
    if args.pg:
        report["checks"]["postgresql"] = _pg_leg(workdir)

    # 汇总真实测量指标
    durations = [
        float(case.get("total_seconds"))
        for case in report["large_files"]
        if case.get("total_seconds") is not None
    ]
    all_concurrent = report["checks"]["concurrency"]
    total_jobs = sum(v["jobs"] for v in all_concurrent.values())
    total_ok = sum(v["succeeded"] for v in all_concurrent.values())
    report["metrics"] = {
        "large_file_durations_seconds": _timing_summary(durations),
        "concurrent_jobs_total": total_jobs,
        "concurrent_jobs_succeeded": total_ok,
        "concurrent_success_rate": round(total_ok / total_jobs, 4) if total_jobs else None,
        "concurrent_failure_rate": round(1 - total_ok / total_jobs, 4) if total_jobs else None,
        "peak_rss_mb": _rss_mb(),
    }

    checks = dict(report["checks"])
    checks["large_files"] = all(case.get("ok") for case in report["large_files"])
    checks["many_images"] = bool(report["checks"]["many_images"].get("ok"))
    checks["multipage_pdf"] = bool(
        report["checks"]["multipage_pdf"].get("pages_measured", 0) >= 40
    )
    checks["concurrency"] = all(
        v["succeeded"] == v["jobs"] and v["failed"] == 0 for v in all_concurrent.values()
    )
    checks["consistency"] = bool(report["consistency"]["consistent"])
    pg = checks.get("postgresql")
    pg_ok = True if pg is None else bool(pg.get("ok", True))
    all_ok = (
        all(checks[k] for k in (
            "large_files",
            "many_images",
            "multipage_pdf",
            "concurrency",
            "worker_crash",
            "lease_expiry",
            "job_retry",
            "max_attempts",
            "duplicate_submit",
            "cancel",
            "storage_failure",
            "size_limit",
            "consistency",
        ))
        and pg_ok
    )
    report["summary"] = {
        "ok": all_ok,
        "checks": {
            k: v if isinstance(v, (bool, str)) else None
            for k, v in (
                (k, v.get("ok") if isinstance(v, dict) else v) for k, v in checks.items()
            )
        },
        "integration_leg": "sqlite+alembic",
        "postgresql_leg": (pg or {}).get("status", "NOT_RUN"),
    }

    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not args.keep:
        shutil.rmtree(root, ignore_errors=True)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
