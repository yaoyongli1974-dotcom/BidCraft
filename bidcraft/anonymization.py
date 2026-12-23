"""文档脱敏编排：扫描 → 人工确认 → 生成脱敏副本 → 复扫 → 报告。

本模块是 HTTP 路由与后台 worker 共用的 Service 层：只依赖
``documents.anonymize*`` / ``models`` / ``config``，不 import API 层。
所有写库动作都要求调用方已做项目鉴权（``_project`` + ``_require_write``）。

关键约束：
* 原始文件只读——``source_sha256`` 只记录；脱敏结果写到
  ``settings.project_dir(project_id)/anonymized/<job_id>/``，绝不覆盖原件。
* 高风险发现未逐条人工确认时绝不改写，也绝不显示为「已通过」。
* apply 原子落盘：临时文件 + 校验 + 重命名；失败清理，不留半成品。
* 同一项目并发扫描：用 DB 状态检查拒绝（queued/scanning 中不允许再发起）。
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import clock
from .config import settings
from .documents import anonymize, anonymize_report
from .documents.anonymize import (
    Finding,
    sanitize_docx,
    scan_docx,
    sha256_file,
)
from .documents.anonymize_rules import (
    ACTION_KEEP_FLAG,
    RISK_HIGH,
    RULES_VERSION,
    CustomTerm,
    normalize_custom_terms,
)
from .documents.validator import validate_docx_package
from .models import AnonymizationFinding, AnonymizationJob, Delivery, Project, SourceFile

logger = logging.getLogger("bidcraft.anonymization")

#: OCR 单图超时沿用 settings.ocr_timeout；OCR 不可用时报 unchecked 而不阻塞。
MAX_CUSTOM_TERMS = 200

#: 允许脱敏的源文件扩展名。
ANONYMIZE_SUFFIXES = frozenset({".docx"})

#: 上传体积上限（与招标文件一致：50MB）。
MAX_SOURCE_BYTES = 50 * 1024 * 1024


class AnonymizationError(LookupError):
    """业务失败；``status`` 沿用 HTTP 语义。

    继承 ``LookupError``：404/410 一类的「不可见/不可用」会由 app 的全局
    handler 映射为 404（与其它资源同口径），路由层也可以显式映射其它状态码。
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def project_custom_terms(project: Project | None) -> list[CustomTerm]:
    """读取项目级自定义敏感词（project.meta['anonymize_terms']）。"""

    meta = (getattr(project, "meta", None) or {}) if project is not None else {}
    return normalize_custom_terms(meta.get("anonymize_terms"))


def enterprise_custom_terms(db: Session, project: Project | None) -> list[CustomTerm]:
    """企业级自定义敏感词占位：当前存放在 project.meta，与项目级合并去重。

    企业维度的规则存储（enterprises 表）尚未落地时，读取项目 meta 的
    ``anonymize_terms_enterprise`` 键；两者合并、按文本去重，均不抛异常。
    """

    meta = (getattr(project, "meta", None) or {}) if project is not None else {}
    terms = normalize_custom_terms(meta.get("anonymize_terms_enterprise"))
    seen = {term.text for term in terms}
    for term in project_custom_terms(project):
        if term.text not in seen:
            terms.append(term)
            seen.add(term.text)
    return terms[:MAX_CUSTOM_TERMS]


def _resolve_upload_source(
    db: Session,
    project_id: str,
    staged_path: Path,
    filename: str,
) -> dict[str, Any]:
    """把上传的临时文件复制进项目 anonymized/sources 目录并登记指纹。"""

    suffix = Path(filename).suffix.lower()
    if suffix != ".docx":
        raise AnonymizationError(400, "脱敏仅支持 DOCX 文件")
    size = staged_path.stat().st_size if staged_path.exists() else 0
    if size > MAX_SOURCE_BYTES:
        raise AnonymizationError(413, "DOCX 文件不能超过 50MB")
    target_dir = settings.project_dir(project_id) / "anonymized" / "sources"
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name or "source.docx"
    target = target_dir / safe_name
    index = 1
    while target.exists():
        target = target_dir / f"{Path(safe_name).stem}-{index}{Path(safe_name).suffix}"
        index += 1
    shutil.copyfile(staged_path, target)
    return {
        "source_kind": "upload",
        "source_file_id": "",
        "source_filename": safe_name,
        "source_stored_path": str(target),
        "source_sha256": sha256_file(target),
        "source_size": target.stat().st_size,
    }


def _resolve_source_file(db: Session, project_id: str, source_file_id: str) -> dict[str, Any]:
    source = db.get(SourceFile, source_file_id)
    if source is None or source.project_id != project_id:
        raise AnonymizationError(404, "源文件不存在")
    path = Path(source.stored_path or "")
    if not path.exists():
        raise AnonymizationError(410, "源文件已丢失，请重新上传")
    if path.suffix.lower() != ".docx":
        raise AnonymizationError(400, "脱敏仅支持 DOCX 文件")
    return {
        "source_kind": "source",
        "source_file_id": source.id,
        "source_filename": source.filename or path.name,
        "source_stored_path": str(path),
        "source_sha256": sha256_file(path),
        "source_size": path.stat().st_size,
    }


def _resolve_delivery(db: Session, project_id: str, delivery_id: str) -> dict[str, Any]:
    delivery = db.get(Delivery, delivery_id)
    if delivery is None or delivery.project_id != project_id:
        raise AnonymizationError(404, "交付件不存在")
    path = Path(delivery.file_path or "")
    if not path.exists():
        raise AnonymizationError(410, "交付件文件已丢失，请重新导出")
    if path.suffix.lower() != ".docx":
        raise AnonymizationError(400, "脱敏仅支持 DOCX 交付件")
    return {
        "source_kind": "delivery",
        "source_file_id": delivery.id,
        "source_filename": path.name,
        "source_stored_path": str(path),
        "source_sha256": sha256_file(path),
        "source_size": path.stat().st_size,
    }


def resolve_source(
    db: Session,
    project_id: str,
    *,
    source_file_id: str = "",
    delivery_id: str = "",
) -> dict[str, Any]:
    """按 JSON 引用解析既有源文件/交付件；两者都未给时报 400。"""

    if source_file_id:
        return _resolve_source_file(db, project_id, source_file_id)
    if delivery_id:
        return _resolve_delivery(db, project_id, delivery_id)
    raise AnonymizationError(400, "请上传 DOCX 文件或提供 source_file_id / delivery_id")


def _ocr_runner():
    """构造图片 OCR 回调；OCR 不可用时返回 None（报 unchecked，绝不通过）。

    扫描与脱敏后复扫必须使用同一份 OCR 能力：统一由本函数构造，不各自
    决定是否启用 OCR。
    """

    try:
        from .parsing.ocr import ocr_image, probe_image_ocr
    except Exception:  # noqa: BLE001 - 可选依赖缺失时报 unchecked
        return None

    try:
        probe = probe_image_ocr()
    except Exception:  # noqa: BLE001 - 探测失败同样按不可用处理
        return None
    if not probe.available:
        return None

    def run(data: bytes, name: str) -> str:
        import tempfile

        suffix = Path(name).suffix.lower() or ".png"
        with tempfile.TemporaryDirectory(prefix="bidcraft-anon-ocr-") as tmp:
            image = Path(tmp) / f"img{suffix}"
            image.write_bytes(data)
            try:
                return ocr_image(image, probe=probe)
            except Exception as exc:  # noqa: BLE001 - 单图失败登记 unchecked
                raise RuntimeError(str(exc)) from exc

    return run


#: 人工替换图片允许的扩展名与大小上限。
IMAGE_REPLACEMENT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"})
MAX_IMAGE_REPLACEMENT_BYTES = 5 * 1024 * 1024
MAX_IMAGE_REPLACEMENT_PIXELS = 16_000_000
#: 仅允许常规栅格格式与模式；mode I/F 及 TIFF 可能触及 Pillow 整数数学路径或高内存占用。
ALLOWED_REPLACEMENT_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "GIF", "BMP", "WEBP"})
ALLOWED_REPLACEMENT_IMAGE_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA", "CMYK", "YCbCr"})


def validate_replacement_image(filename: str, data: bytes) -> dict[str, Any]:
    """校验人工上传的替换图片：扩展名/格式/模式/大小/像素数 + 真实格式可解码。"""

    suffix = Path(str(filename or "")).suffix.lower()
    if suffix not in IMAGE_REPLACEMENT_SUFFIXES:
        raise AnonymizationError(400, "替换图片仅支持 PNG/JPG/GIF/BMP/WEBP 格式")
    if not data:
        raise AnonymizationError(400, "替换图片不能为空")
    if len(data) > MAX_IMAGE_REPLACEMENT_BYTES:
        raise AnonymizationError(413, "替换图片不能超过 5MB")
    # 禁止可执行文件伪装图片
    head = data[:16]
    if head.startswith((b"MZ", b"\x7fELF", b"#!")) or b"<script" in data[:512].lower():
        raise AnonymizationError(400, "替换文件不是有效图片")
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - Pillow 是基础依赖
        raise AnonymizationError(500, "图片校验组件不可用") from None
    import io

    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception as exc:  # noqa: BLE001 - 解码失败拒绝
        raise AnonymizationError(400, "替换文件不是可正常解码的图片") from exc
    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "").upper()
            mode = image.mode or ""
            width, height = int(image.width or 0), int(image.height or 0)
    except Exception as exc:  # noqa: BLE001
        raise AnonymizationError(400, "替换文件不是可正常解码的图片") from exc
    if not fmt or width <= 0 or height <= 0:
        raise AnonymizationError(400, "替换文件不是可正常解码的图片")
    if fmt not in ALLOWED_REPLACEMENT_IMAGE_FORMATS:
        raise AnonymizationError(400, "替换图片实际格式不受支持，请使用 PNG/JPG/GIF/BMP/WEBP")
    if mode not in ALLOWED_REPLACEMENT_IMAGE_MODES:
        raise AnonymizationError(400, "不支持该图片模式，请转换为常规 RGB/RGBA/灰度图")
    if width * height > MAX_IMAGE_REPLACEMENT_PIXELS:
        raise AnonymizationError(413, "替换图片像素数超过上限")
    return {
        "format": fmt,
        "mode": mode,
        "width": width,
        "height": height,
        "size": len(data),
        "sha256": anonymize._sha256_bytes(data),
    }


def _image_media_map(path: str | Path) -> dict[str, dict[str, Any]]:
    """读取 DOCX 中的图片记录（part/media/sha256/rel_id/尺寸）。"""

    import zipfile

    records: dict[str, dict[str, Any]] = {}
    try:
        with zipfile.ZipFile(path, "r") as archive:
            for name in archive.namelist():
                if not name.startswith("word/media/"):
                    continue
                if Path(name).suffix.lower() not in anonymize._IMAGE_SUFFIXES:
                    continue
                try:
                    data = archive.read(name)
                except KeyError:
                    continue
                rel_id, rel_target = anonymize._image_rel_id(archive, name)
                width, height = anonymize._image_size(data)
                records[name] = {
                    "part": name,
                    "media": Path(name).name,
                    "sha256": anonymize._sha256_bytes(data),
                    "rel_id": rel_id,
                    "rel_target": rel_target,
                    "width": width,
                    "height": height,
                    "size": len(data),
                }
    except Exception:  # noqa: BLE001 - 损坏包交由扫描阶段报错
        return records
    return records


def run_scan(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    *,
    actor: str = "",
) -> AnonymizationJob:
    """执行一次扫描：解析 DOCX、登记发现、更新统计。"""

    terms = enterprise_custom_terms(db, project)
    job.custom_terms = [{"text": t.text, "action": t.action, "risk": t.risk, "placeholder": t.placeholder} for t in terms]
    job.status = "scanning"
    job.message = "正在扫描文档…"
    db.flush()
    media = _image_media_map(job.source_stored_path)
    try:
        scan = scan_docx(job.source_stored_path, custom_terms=terms, ocr=_ocr_runner())
    except Exception as exc:  # noqa: BLE001 - 扫描失败落 failed 状态
        job.status = "failed"
        job.message = "扫描失败：" + type(exc).__name__
        db.flush()
        raise AnonymizationError(500, "文档解析失败，请确认是有效的 DOCX 文件") from exc

    job.rules_version = RULES_VERSION
    # 重扫覆盖旧发现（同 job 复扫场景）：先清旧行再登记新行。
    db.query(AnonymizationFinding).filter(AnonymizationFinding.job_id == job.id).delete()
    snapshots: list[dict[str, Any]] = []
    for finding in scan.findings:
        if finding.image and finding.image.get("part") in media:
            info = media[finding.image.get("part") or ""]
            finding.image.update(
                {
                    "sha256": info.get("sha256") or finding.image.get("sha256") or "",
                    "rel_id": info.get("rel_id") or finding.image.get("rel_id") or "",
                    "rel_target": info.get("rel_target") or "",
                    "width": info.get("width") or finding.image.get("width") or 0,
                    "height": info.get("height") or finding.image.get("height") or 0,
                    "size": info.get("size") or finding.image.get("size") or 0,
                }
            )
        row = AnonymizationFinding(
            job_id=job.id,
            project_id=job.project_id,
            finding_id=finding.finding_id,
            category=finding.category,
            risk=finding.risk,
            action=finding.action,
            matched_text=finding.matched_text[:2000],
            placeholder=finding.placeholder[:120],
            location=finding.location[:255],
            occurrences=finding.occurrences,
            rule_label=finding.rule_label[:120],
            context=finding.context[:500],
            verdict="pending",
        )
        db.add(row)
        snapshots.append(finding.to_dict())
    # JSON 列必须整块重新赋值：原地 append 不会进入 change history。
    job.findings = snapshots
    counts = scan.counts()
    job.counts = counts
    job.unchecked = scan.unchecked
    job.status = "scanned"
    job.passed = False
    job.message = _scan_message(counts)
    job.report = anonymize_report.build_scan_report(
        scan,
        source_filename=job.source_filename or "",
        source_sha256=job.source_sha256 or "",
        ocr_enabled=_ocr_runner() is not None,
    )
    db.flush()
    return job


def _scan_message(counts: dict[str, Any]) -> str:
    high = int(counts.get("high_risk") or 0)
    total = int(counts.get("unique") or 0)
    unchecked = int(counts.get("unchecked") or 0)
    message = f"扫描完成：发现 {total} 类敏感信息（高风险 {high} 类）"
    if unchecked:
        message += f"；{unchecked} 张图片未检查（OCR 不可用）"
    review_pending = int(counts.get("images_review_pending") or 0)
    if review_pending:
        message += f"；{review_pending} 张图片待人工复核（OCR 未命中不等于图片安全）"
    return message


#: 占用项目的暗标流水线状态（applied/failed/cancelled 之前都占用）。
ACTIVE_STATUSES = ("queued", "scanning", "scanned", "confirming", "applying")


def active_job(db: Session, project_id: str) -> AnonymizationJob | None:
    """同项目进行中的任务（并发扫描拒绝依据）。"""

    return db.scalar(
        select(AnonymizationJob)
        .where(
            AnonymizationJob.project_id == project_id,
            # applied 之前的所有「未终态」状态都占用项目：同一项目同时只允许
            # 一条脱敏流水线，避免两个任务同时改同一份副本目录。
            AnonymizationJob.status.in_(list(ACTIVE_STATUSES)),
        )
        .order_by(AnonymizationJob.created_at.desc())
    )


def claim_scan_slot(db: Session, project_id: str) -> None:
    """原子占用项目暗标流水线槽位（并发扫描/apply 竞争的唯一入口）。

    SQLite 写事务串行、PostgreSQL 用事务级咨询锁（按 project_id 分键）覆盖
    「检查 active + 插入新行」，杜绝两个请求同时通过 active_job 检查。
    """

    from . import jobqueue

    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text

        key = int.from_bytes(
            hashlib.sha256(f"anonymize:{project_id}".encode()).digest()[:8], "big", signed=True
        )
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    _ = jobqueue
    running = active_job(db, project_id)
    if running is not None:
        raise AnonymizationError(
            409, f"已有脱敏任务在进行中（{running.id[:8]}），请先完成或等待其结束"
        )


def load_job(db: Session, project_id: str, job_id: str) -> AnonymizationJob:
    job = db.get(AnonymizationJob, job_id)
    if job is None or job.project_id != project_id:
        raise AnonymizationError(404, "脱敏任务不存在")
    return job


def confirm_findings(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    verdicts: list[dict[str, Any]],
    *,
    actor: str = "",
) -> AnonymizationJob:
    """人工确认：逐条或批量设置 verdict/action/note。

    高风险发现必须显式 ``verdict=confirmed``（可带 action）；``rejected`` 表示
    「误报，不改写」；``kept`` 表示「保留原文并要求人工后续处理」。
    """

    if job.status not in {"scanned", "confirming"}:
        raise AnonymizationError(409, "当前状态不允许确认，请先完成扫描")
    rows = {
        row.finding_id: row
        for row in db.scalars(
            select(AnonymizationFinding).where(AnonymizationFinding.job_id == job.id)
        )
    }
    changed = 0
    for item in verdicts:
        if not isinstance(item, dict):
            item = {
                "id": getattr(item, "id", ""),
                "verdict": getattr(item, "verdict", ""),
                "action": getattr(item, "action", None),
                "note": getattr(item, "note", ""),
            }
        finding_id = str(item.get("id") or item.get("finding_id") or "")
        row = rows.get(finding_id)
        if row is None:
            raise AnonymizationError(404, f"发现不存在：{finding_id}")
        verdict = str(item.get("verdict") or "").strip()
        if verdict not in {"pending", "confirmed", "rejected", "kept"}:
            raise AnonymizationError(400, "verdict 只能是 pending/confirmed/rejected/kept")
        action = str(item.get("action") or "").strip()
        if action and action not in {"replace", "delete", "keep_flag"}:
            raise AnonymizationError(400, "action 只能是 replace/delete/keep_flag")
        row.verdict = verdict
        if action:
            row.action = action
        if "note" in item:
            row.note = str(item.get("note") or "")[:500]
        if verdict == "confirmed":
            row.confirmed_by = actor or "system"
            row.confirmed_at = _utcnow()
        else:
            row.confirmed_by = None
            row.confirmed_at = None
        changed += 1
    # 同步 job.findings 快照（报告与前端读快照）
    pending = 0
    by_id: dict[str, dict[str, Any]] = {
        str(item.get("id")): item for item in (job.findings or []) if item.get("id")
    }
    for row in db.scalars(
        select(AnonymizationFinding).where(AnonymizationFinding.job_id == job.id)
    ):
        snapshot = by_id.get(row.finding_id)
        if snapshot is None:
            continue
        snapshot["verdict"] = row.verdict
        snapshot["action"] = row.action
        snapshot["note"] = row.note or ""
        snapshot["confirmed"] = row.verdict == "confirmed"
        if row.verdict == "pending":
            pending += 1
    # v0.35.3：JSON 列不会感知嵌套 dict 的原地修改，必须整体重新赋值，
    # 否则同一事务内后续 apply 读到的 job.findings 仍是旧 verdict（导致
    # confirmed 被当作 pending → passed=False）。
    job.findings = [dict(item) for item in (job.findings or [])]
    counts = dict(job.counts or {})
    counts["pending"] = pending
    counts["confirmed"] = sum(
        1 for item in (job.findings or []) if item.get("verdict") == "confirmed"
    )
    job.counts = counts
    job.status = "confirming" if job.status == "scanned" else job.status
    job.message = f"已确认 {changed} 条裁决" if changed else job.message
    db.flush()
    return job


def _mark_failed_in_new_txn(job_id: str, message: str) -> None:
    """在独立事务里把任务标记为 failed（调用方事务回滚也不影响这条状态）。"""

    from .db import session_scope as _session_scope

    try:
        with _session_scope() as db:
            failed = db.get(AnonymizationJob, job_id)
            if failed is not None and failed.status not in {"applied", "cancelled"}:
                failed.status = "failed"
                failed.message = message
                failed.passed = False
    except Exception:  # noqa: BLE001 - 状态落库失败不掩盖原始异常
        logger.warning("脱敏失败状态落库失败 job=%s", job_id, exc_info=True)


def _high_risk_unconfirmed(job: AnonymizationJob) -> list[dict[str, Any]]:
    return [
        item
        for item in (job.findings or [])
        if item.get("risk") == RISK_HIGH and item.get("verdict") != "confirmed"
    ]


def _job_images(job: AnonymizationJob) -> list[dict[str, Any]]:
    """从 job.findings / job.report 提取图片级处理记录（含人工替换信息）。"""

    records: dict[str, dict[str, Any]] = {}
    report_images = (job.report or {}).get("images") or []
    for item in report_images:
        if isinstance(item, dict) and item.get("part"):
            records[str(item["part"])] = dict(item)
    for item in job.findings or []:
        image = item.get("image") if isinstance(item, dict) else None
        if not isinstance(image, dict) or not image.get("part"):
            continue
        record = records.setdefault(str(image["part"]), dict(image))
        for key, value in image.items():
            record.setdefault(key, value)
        if image.get("review_status") and not record.get("review_status"):
            record["review_status"] = image["review_status"]
        record.setdefault("ocr_status", image.get("ocr_status") or "unchecked")
        record.setdefault("ocr_text", image.get("ocr_text") or "")
        record.setdefault("sha256", image.get("sha256") or "")
        if item.get("replacement_sha256"):
            record["replacement_sha256"] = item["replacement_sha256"]
            record["replaced_by"] = item.get("replaced_by") or ""
            record["replaced_at"] = item.get("replaced_at") or ""
            record["has_findings"] = True
        elif item.get("requires_image_replacement"):
            record["has_findings"] = True
            record.setdefault("pending_replace", True)
    # v0.35.3 RC2 合并验证：为每条图片记录补全 review_status（兼容历史数据）。
    for record in records.values():
        if record.get("review_status") not in anonymize.IMAGE_REVIEW_STATUSES:
            record["review_status"] = anonymize.image_review_status(record)
    return list(records.values())


def _replacement_bytes(job: AnonymizationJob) -> dict[str, tuple[bytes, str]]:
    """读取人工替换图片的字节（按 job 目录 saved 文件）；缺失则报错。"""

    result: dict[str, tuple[bytes, str]] = {}
    for record in _job_images(job):
        replacement = record.get("replacement_sha256")
        if not replacement:
            continue
        stored = record.get("replacement_stored_name") or ""
        if not stored:
            continue
        root = (settings.project_dir(job.project_id) / "anonymized" / job.id / "replacements").resolve()
        path = (root / Path(stored).name).resolve()
        if root not in path.parents or not path.is_file():
            raise AnonymizationError(409, "替换图片文件已丢失，请重新上传替换图片")
        data = path.read_bytes()
        if anonymize._sha256_bytes(data) != replacement:
            raise AnonymizationError(409, "替换图片内容与记录不一致，请重新上传")
        # v0.35.3 修复：只按 DOCX part 路径登记（如 word/media/image1.png）。
        # 若同时登记 media 短名（image1.png），_verify_image_relations 会把
        # media 名误判为缺失的 zip 成员 → apply 必然 500（图片替换闭环断裂）。
        part = str(record.get("part") or "")
        if not part and str(record.get("media") or ""):
            part = f"word/media/{record['media']}"
        if part:
            result[part] = (data, str(record.get("replaced_by") or "system"))
    return result


def replace_image(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    *,
    finding_id: str = "",
    part: str = "",
    filename: str,
    data: bytes,
    actor: str = "",
) -> AnonymizationJob:
    """人工上传替换图片（图片内文字/Logo 脱敏的唯一可靠路径）。

    校验通过后把替换图片保存到 job 目录并在 findings 快照中登记
    replacement_sha256 / replaced_by / replaced_at；原文件与 DOCX 本身不改，
    仅在 apply 时写入脱敏副本。
    """

    if job.status not in {"scanned", "confirming"}:
        raise AnonymizationError(409, "当前状态不允许替换图片，请先完成扫描")
    validated = validate_replacement_image(filename, data)
    snapshots = [dict(item) if isinstance(item, dict) else item for item in (job.findings or [])]
    target_index = -1
    for index, item in enumerate(snapshots):
        if not isinstance(item, dict):
            continue
        image = item.get("image") if isinstance(item.get("image"), dict) else {}
        if finding_id and str(item.get("id") or "") == finding_id:
            target_index = index
            break
        if part and (
            image.get("part") == part
            or image.get("media") == part
            or f"word/media/{image.get('media') or ''}" == part
        ):
            target_index = index
            break
    if target_index < 0:
        raise AnonymizationError(404, "图片发现不存在")
    item = snapshots[target_index]
    image = dict(item.get("image") or {})
    image_part = str(image.get("part") or part or "")
    if not image_part:
        raise AnonymizationError(400, "缺少图片部件信息")
    stored_name = f"{job.id[:8]}-{anonymize.assign_finding_id('replacement', image_part)}-{validated['sha256'][:12]}{Path(filename).suffix.lower()}"
    directory = settings.project_dir(job.project_id) / "anonymized" / job.id / "replacements"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / Path(stored_name).name
    tmp = directory / ("." + Path(stored_name).name + ".tmp")
    try:
        tmp.write_bytes(data)
        import os as _os

        _os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    replaced_at = _utcnow()
    actor_name = actor or "system"
    image.update(
        {
            "replacement_sha256": validated["sha256"],
            "replacement_format": validated["format"],
            "replacement_width": validated["width"],
            "replacement_height": validated["height"],
            "replacement_size": validated["size"],
            "replacement_filename": Path(str(filename or "image.png")).name,
            "replacement_stored_name": stored_name,
            "replaced_by": actor_name,
            "replaced_at": clock.iso_beijing(replaced_at),
            "review_status": anonymize.IMAGE_REVIEW_REPLACED,
        }
    )
    item["image"] = image
    item["requires_image_replacement"] = True
    item["replacement_sha256"] = validated["sha256"]
    item["replaced_by"] = actor_name
    item["replaced_at"] = clock.iso_beijing(replaced_at)
    item["replacement"] = {
        "filename": image["replacement_filename"],
        "format": validated["format"],
        "width": validated["width"],
        "height": validated["height"],
        "size": validated["size"],
        "sha256": validated["sha256"],
        "stored_name": stored_name,
        "replaced_by": actor_name,
        "replaced_at": clock.iso_beijing(replaced_at),
    }
    # 图片内全部文字发现的同一图片都要同步替换信息；按 image.part 匹配。
    for other in snapshots:
        if not isinstance(other, dict):
            continue
        other_image = other.get("image")
        if not isinstance(other_image, dict):
            continue
        if other_image.get("part") == image_part and other is not item:
            other_image = dict(other_image)
            other_image.update(
                {
                    "replacement_sha256": validated["sha256"],
                    "replacement_stored_name": stored_name,
                    "replaced_by": actor_name,
                    "replaced_at": clock.iso_beijing(replaced_at),
                    "review_status": anonymize.IMAGE_REVIEW_REPLACED,
                }
            )
            other["image"] = other_image
            other["replacement_sha256"] = validated["sha256"]
            other["replaced_by"] = actor_name
            other["replaced_at"] = clock.iso_beijing(replaced_at)
            other["replacement"] = item["replacement"]
    job.findings = snapshots
    # 同步 report.images 快照
    report = dict(job.report or {})
    images = [dict(row) for row in (report.get("images") or []) if isinstance(row, dict)]
    for row in images:
        if row.get("part") == image_part or row.get("media") == image.get("media"):
            row.update(
                {
                    "replacement_sha256": validated["sha256"],
                    "replacement_stored_name": stored_name,
                    "replaced_by": actor_name,
                    "replaced_at": clock.iso_beijing(replaced_at),
                    "has_findings": True,
                    "review_status": anonymize.IMAGE_REVIEW_REPLACED,
                }
            )
    report["images"] = images
    job.report = report
    counts = dict(job.counts or {})
    counts["images_replaced"] = sum(1 for row in images if row.get("replacement_sha256"))
    counts["images_pending_replace"] = sum(
        1
        for row in images
        if row.get("has_findings")
        and not row.get("replacement_sha256")
        and row.get("ocr_status") in {"ok", "text_found"}
    )
    counts["images_review_pending"] = anonymize.image_review_pending(images)
    job.counts = counts
    job.status = "confirming"
    job.message = f"已替换图片（{image.get('media') or image_part}）"
    db.flush()
    return job


def review_image(
    db: Session,
    job: AnonymizationJob,
    *,
    part: str = "",
    media: str = "",
    decision: str = "reviewed_clean",
    note: str = "",
    actor: str = "",
) -> AnonymizationJob:
    """人工复核图片（OCR 未命中也必须由人确认图片不含身份信息/Logo）。

    v0.35.3 RC2 合并验证（OCR-1）：OCR「已执行但无命中」不等于「图片安全」
    （真实环境 OCR 召回并非 100%）。未替换图片必须显式复核：
    ``reviewed_clean``（确认无身份信息）或 ``flagged``（发现身份信息 → 必须替换）。
    已替换图片（replacement_sha256 存在）自动为 replaced，无需复核。
    """

    if job.status not in {"scanned", "confirming"}:
        raise AnonymizationError(409, "当前状态不允许图片复核，请先完成扫描")
    decision_value = str(decision or "").strip()
    if decision_value not in {"reviewed_clean", "flagged"}:
        raise AnonymizationError(400, "decision 只能是 reviewed_clean/flagged")
    target_key = str(part or media or "").strip()
    if not target_key:
        raise AnonymizationError(400, "请提供图片 part 或 media")
    report = dict(job.report or {})
    images = [dict(row) for row in (report.get("images") or []) if isinstance(row, dict)]
    matched = False
    now = clock.iso_beijing(_utcnow())
    for row in images:
        row_part = str(row.get("part") or "")
        row_media = str(row.get("media") or "")
        if target_key not in {row_part, row_media, f"word/media/{row_media}"}:
            continue
        if row.get("replacement_sha256"):
            raise AnonymizationError(409, "该图片已人工替换，无需复核")
        if decision_value == "flagged":
            row["has_findings"] = True
            row["review_status"] = anonymize.IMAGE_REVIEW_OCR_DETECTED
        else:
            row["review_status"] = anonymize.IMAGE_REVIEW_REVIEWED_CLEAN
        row["review_note"] = str(note or "")[:500]
        row["reviewed_by"] = actor or "system"
        row["reviewed_at"] = now
        matched = True
    if not matched:
        raise AnonymizationError(404, "图片记录不存在")
    report["images"] = images
    job.report = report
    # 把复核状态同步到 job.findings 的 image 对象（若有）
    snapshots = [dict(item) if isinstance(item, dict) else item for item in (job.findings or [])]
    by_part = {str(row.get("part") or ""): row for row in images}
    for item in snapshots:
        if not isinstance(item, dict):
            continue
        image = item.get("image")
        if not isinstance(image, dict):
            continue
        fresh = by_part.get(str(image.get("part") or ""))
        if fresh is None:
            continue
        image = dict(image)
        image["review_status"] = fresh.get("review_status")
        image["review_note"] = fresh.get("review_note", "")
        image["reviewed_by"] = fresh.get("reviewed_by", "")
        image["reviewed_at"] = fresh.get("reviewed_at", "")
        item["image"] = image
    job.findings = snapshots
    counts = dict(job.counts or {})
    counts["images_review_pending"] = anonymize.image_review_pending(images)
    counts["images_review_required"] = anonymize.image_review_required(images)
    counts["images_reviewed_clean"] = sum(
        1 for row in images if anonymize.image_reviewed_clean(row)
    )
    counts["image_pending"] = sum(
        1 for row in images if anonymize.image_review_status(row) == anonymize.IMAGE_REVIEW_OCR_DETECTED
    )
    job.counts = counts
    job.status = "confirming"
    job.message = (
        f"已人工复核图片（{target_key}）："
        + ("确认无身份信息" if decision_value == "reviewed_clean" else "标记发现身份信息，需替换图片")
    )
    db.flush()
    return job


def _image_replacements_for_rescan(job: AnonymizationJob) -> dict[str, str]:
    """复扫时告知 scan：哪些图片已被人工替换（按 media 名与 part）。"""

    result: dict[str, str] = {}
    for record in _job_images(job):
        sha = record.get("replacement_sha256")
        if not sha:
            continue
        for key in (record.get("media"), record.get("part")):
            if key:
                result[str(key)] = str(sha)
    return result


def _restore_image_reviews(scan: Any, stored_images: dict[str, dict[str, Any]]) -> None:
    """重建扫描后回填人工图片复核结论（reviewed_clean / flagged）。

    * reviewed_clean：图片 OCR 无敏感命中时保留人工确认结论；
    * flagged：图片被人工标记含身份信息/Logo → 必须替换，补一条高风险
      holding finding（防止复核标记在 apply 重建时被 OCR 未命中覆盖）。
    """

    for image in scan.images:
        prior = stored_images.get(str(image.get("part") or ""))
        if not prior:
            continue
        if image.get("replacement_sha256"):
            continue
        status = str(prior.get("review_status") or "")
        if status not in {
            anonymize.IMAGE_REVIEW_REVIEWED_CLEAN,
            anonymize.IMAGE_REVIEW_OCR_DETECTED,
        }:
            continue
        image["review_note"] = prior.get("review_note", "")
        image["reviewed_by"] = prior.get("reviewed_by", "")
        image["reviewed_at"] = prior.get("reviewed_at", "")
        if image.get("has_findings"):
            image["review_status"] = anonymize.IMAGE_REVIEW_OCR_DETECTED
            continue
        if status == anonymize.IMAGE_REVIEW_REVIEWED_CLEAN:
            image["review_status"] = anonymize.IMAGE_REVIEW_REVIEWED_CLEAN
            continue
        image["has_findings"] = True
        image["review_status"] = anonymize.IMAGE_REVIEW_OCR_DETECTED
        if any(
            isinstance(f.image, dict) and f.image.get("part") == image.get("part")
            for f in scan.findings
        ):
            continue
        finding = anonymize.Finding(
            category="image_review",
            risk=RISK_HIGH,
            action=ACTION_KEEP_FLAG,
            suggested_action=ACTION_KEEP_FLAG,
            matched_text=str(image.get("media") or image.get("part") or "image"),
            placeholder="",
            location=f"image:{image.get('media') or image.get('part')}",
            finding_id=anonymize.assign_finding_id(
                "image_review", str(image.get("media") or image.get("part") or "")
            ),
            occurrences=1,
            rule_label="图片人工复核",
            context="人工复核标记：图片含身份信息/Logo，需替换图片",
            image=image,
            requires_image_replacement=True,
        )
        finding.verdict = "kept"
        scan.collector.findings[(finding.category, finding.matched_text)] = finding


def apply_sanitization(
    db: Session,
    job: AnonymizationJob,
    project: Project,
    *,
    actor: str = "",
) -> AnonymizationJob:
    """执行清洗：生成脱敏副本 + 复扫 + 格式校验 + 最终报告（原子）。"""

    if job.status not in {"scanned", "confirming"}:
        raise AnonymizationError(409, "当前状态不允许执行脱敏，请先完成扫描")
    # 原子抢占 apply 状态：并发两个 apply 只有一个能把 scanned/confirming 改成
    # applying（条件 UPDATE 行数=1），另一个得到 409，不会写同一份副本目录。
    claimed = db.execute(
        update(AnonymizationJob)
        .where(
            AnonymizationJob.id == job.id,
            AnonymizationJob.status.in_(["scanned", "confirming"]),
        )
        .values(status="applying")
    )
    if claimed.rowcount != 1:
        raise AnonymizationError(409, "脱敏任务正在执行或已完成，请勿重复提交")
    job.status = "applying"
    # 先把占位状态提交到数据库（短事务），这样成功/失败都能在独立事务落终态，
    # 且长耗时的 DOCX 清洗期间不持有项目写锁（SQLite 单写者）。
    db.commit()
    terms = normalize_custom_terms(job.custom_terms)
    ocr = _ocr_runner()
    replacements_for_rescan = _image_replacements_for_rescan(job)
    # 人工复核结论（reviewed_clean / flagged）：重建扫描时原样保留，
    # 否则 apply 时会丢失人工复核结论（复核通过仍卡 pending，flagged 漏检）。
    stored_images = {
        str(row.get("part") or ""): dict(row)
        for row in _job_images(job)
        if isinstance(row, dict)
    }
    # 重建 ScanResult：与扫描阶段使用同一 OCR 能力与规则，并带上人工替换标记。
    scan = scan_docx(
        job.source_stored_path,
        custom_terms=terms,
        ocr=ocr,
        image_replacements=replacements_for_rescan,
    )
    _restore_image_reviews(scan, stored_images)
    rows = {
        row.finding_id: row
        for row in db.scalars(
            select(AnonymizationFinding).where(AnonymizationFinding.job_id == job.id)
        )
    }
    stored_snapshot = {
        str(item.get("id") or ""): item
        for item in (job.findings or [])
        if isinstance(item, dict) and item.get("id")
    }
    finding_map: dict[tuple[str, str], Finding] = {
        (f.category, f.matched_text): f for f in scan.findings
    }
    for finding in finding_map.values():
        row = rows.get(finding.finding_id)
        snapshot = stored_snapshot.get(finding.finding_id) or {}
        verdict_source = snapshot
        if row is not None:
            # v0.35.3：DB 行是 verdict 的权威来源（同一 session 内 job.findings
            # JSON 快照可能是旧对象，不能被旧快照覆盖刚确认的裁决）。
            row_verdict = str(row.verdict or snapshot.get("verdict") or "pending")
            row_action = str(row.action or snapshot.get("action") or finding.action)
            verdict_source = {"verdict": row_verdict, "action": row_action}
        else:
            verdict_source = {"verdict": "pending", "action": finding.action}
        finding.verdict = str(verdict_source.get("verdict") or "pending")
        if finding.verdict == "confirmed" and verdict_source.get("action"):
            finding.action = str(verdict_source["action"])
        if finding.verdict in {"rejected", "kept"}:
            finding.action = ACTION_KEEP_FLAG
        # 人工图片替换信息：回填到重建的 Finding（复扫已跳过被替换图片，但
        # 原始 finding 仍需记录替换证据，保证报告/判定可追溯）。
        if snapshot.get("requires_image_replacement"):
            finding.requires_image_replacement = True
            if finding.image is None and isinstance(snapshot.get("image"), dict):
                finding.image = dict(snapshot["image"])
            replacement_sha = str(snapshot.get("replacement_sha256") or "")
            if replacement_sha and finding.image is not None:
                image_part = str(finding.image.get("part") or "")
                if image_part and (image_part in replacements_for_rescan or finding.image.get("media") in replacements_for_rescan):
                    finding.replacement_sha256 = replacement_sha
                    finding.replaced_by = str(snapshot.get("replaced_by") or "")
                    finding.replaced_at = str(snapshot.get("replaced_at") or "")
                    # 已在原始扫描中确认过的发现仍保留 verdict
                    finding.verdict = snapshot.get("verdict") or finding.verdict
                    finding.action = snapshot.get("action") or finding.action

    output_dir = settings.project_dir(job.project_id) / "anonymized" / job.id
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(job.source_filename or "document").stem or "document"
    output_path = output_dir / f"{stem}-脱敏.docx"
    try:
        replacement_payload = _replacement_bytes(job)
        sanitize_docx(
            job.source_stored_path,
            output_path,
            scan,
            custom_terms=terms,
            image_replacements=replacement_payload,
        )
    except AnonymizationError as exc:
        if (job.status or "") == "applying":
            # 回退到 confirming（状态已在独立事务提交，避免调用方回滚后卡在 applying）。
            from .db import session_scope as _session_scope

            try:
                with _session_scope() as restore_db:
                    row = restore_db.get(AnonymizationJob, job.id)
                    if row is not None and row.status == "applying":
                        row.status = "confirming"
                        row.message = str(exc)
            except Exception:  # noqa: BLE001 - 恢复失败不掩盖原始业务异常
                logger.warning("脱敏状态恢复失败 job=%s", job.id, exc_info=True)
        raise
    except Exception as exc:  # noqa: BLE001 - 失败不留半成品
        shutil.rmtree(output_dir, ignore_errors=True)
        # 失败状态用独立事务落库：调用方事务通常会被 HTTPException 回滚。
        _mark_failed_in_new_txn(job.id, "脱敏执行失败，原文件未受影响")
        raise AnonymizationError(500, "脱敏执行失败，原文件未受影响") from exc

    if not output_path.is_file():
        shutil.rmtree(output_dir, ignore_errors=True)
        _mark_failed_in_new_txn(job.id, "脱敏执行失败，原文件未受影响")
        raise AnonymizationError(500, "脱敏执行失败，原文件未受影响")
    # 成功：把 applying 提交落库，再在同一会话写终态（下面 db.flush 由调用方提交）；
    # 先提交一次确保调用方后续异常不会让状态停在 applying。
    job.status = "confirming"

    job.sanitized_stored_path = str(output_path)
    job.sanitized_filename = output_path.name
    job.sanitized_sha256 = sha256_file(output_path)
    job.applied_by = actor or "system"
    job.applied_at = _utcnow()

    # 复扫残留 + 复扫 unchecked + 格式校验（使用与扫描一致的 OCR 能力与替换标记）
    rescan = anonymize.rescan_docx(
        output_path,
        custom_terms=terms,
        ocr=ocr,
        image_replacements=replacements_for_rescan,
    )
    residual = [finding.to_dict() for finding in rescan.findings]
    rescan_unchecked = list(rescan.unchecked)
    rescan_images = rescan.images
    validation = validate_docx_package(output_path)
    job.residual = residual
    job.unchecked = rescan_unchecked or list(job.unchecked or [])
    job.validation = {
        "valid": bool(validation.get("valid")),
        "issues": validation.get("issues") or [],
        "images_checked": rescan.image_stats()["checked"],
        "images_unchecked": rescan.image_stats()["unchecked"],
        "replaced_images": len(replacements_for_rescan) // 2
        if replacements_for_rescan
        else 0,
    }

    findings_payload: list[dict[str, Any]] = []
    for finding in scan.findings:
        item = finding.to_dict()
        item["applied_action"] = (
            finding.effective_action() if finding.verdict == "confirmed" else ACTION_KEEP_FLAG
        )
        if finding.requires_image_replacement and finding.replacement_sha256:
            # 图片已被人工替换：该发现视为已处置（替换），而不是文本替换。
            item["applied_action"] = "replace"
            item["replaced_image"] = True
        findings_payload.append(item)
    # 人工复核 flagged 的图片（apply 重建时补出的 holding finding）落库留存：
    # 复核 API 只把标记写入 report.images，findings 行在此补齐（幂等）。
    existing_ids = {str(item.get("id") or "") for item in findings_payload}
    for finding in scan.findings:
        if finding.category != "image_review":
            continue
        item = finding.to_dict()
        item["applied_action"] = ACTION_KEEP_FLAG
        findings_payload.append(item)
        if str(item.get("id") or "") in existing_ids:
            continue
        if not any(
            str(row.finding_id) == str(item.get("id") or "")
            for row in rows.values()
        ):
            db.add(
                AnonymizationFinding(
                    job_id=job.id,
                    project_id=job.project_id,
                    finding_id=str(item.get("id") or ""),
                    category=str(item.get("category") or ""),
                    risk=str(item.get("risk") or ""),
                    action=str(item.get("action") or ""),
                    matched_text=str(item.get("matched_text") or ""),
                    placeholder=str(item.get("placeholder") or ""),
                    location=str(item.get("location") or ""),
                    occurrences=int(item.get("occurrences") or 1),
                    rule_label=str(item.get("rule_label") or item.get("category") or ""),
                    context=str(item.get("context") or item.get("note") or "")[:500],
                    verdict="kept",
                    note="人工复核标记需替换图片",
                )
            )
    job.findings = findings_payload

    images = _job_images(job)
    # 用复扫的图片检查状态刷新 images 记录
    if rescan_images:
        by_part = {str(row.get("part")): row for row in rescan_images}
        for row in images:
            fresh = by_part.get(str(row.get("part") or ""))
            if fresh is None:
                continue
            if row.get("replacement_sha256"):
                continue
            row["ocr_status"] = fresh.get("ocr_status") or row.get("ocr_status") or "unchecked"
            row["ocr_text"] = fresh.get("ocr_text") or row.get("ocr_text") or ""
            # v0.35.3 RC2 合并验证：复扫命中敏感信息必然待替换；人工复核结论保留，
            # 未复核的图片保持 pending_review（不得因 OCR 未命中而通过）。
            if fresh.get("has_findings"):
                row["has_findings"] = True
                row["review_status"] = anonymize.IMAGE_REVIEW_OCR_DETECTED
            elif not row.get("review_status"):
                row["review_status"] = fresh.get("review_status") or anonymize.IMAGE_REVIEW_PENDING
        # 复扫中新出现的图片（理论上不会出现）追加进去
        known = {str(row.get("part") or "") for row in images}
        for part, fresh in by_part.items():
            if part not in known:
                images.append(dict(fresh))

    image_stats = {
        "total": len(images),
        "checked": sum(
            1
            for row in images
            if row.get("ocr_status") not in {"unchecked", "failed", None, ""}
        ),
        "unchecked": sum(
            1
            for row in images
            if row.get("ocr_status") in {"unchecked", "failed", None, ""}
            and not row.get("replacement_sha256")
        ),
        "failed": sum(
            1
            for row in images
            if not row.get("replacement_sha256")
            and row.get("ocr_status") == "failed"
            and anonymize.image_review_status(row) != anonymize.IMAGE_REVIEW_OCR_DETECTED
        ),
        "replaced": sum(
            1
            for row in images
            if anonymize.image_review_status(row) == anonymize.IMAGE_REVIEW_REPLACED
        ),
        "pending_replace": sum(
            1
            for row in images
            if anonymize.image_review_status(row) == anonymize.IMAGE_REVIEW_OCR_DETECTED
        ),
        "review_pending": anonymize.image_review_pending(images),
        "review_required": anonymize.image_review_required(images),
        "reviewed_clean": sum(
            1
            for row in images
            if anonymize.image_review_status(row) == anonymize.IMAGE_REVIEW_REVIEWED_CLEAN
        ),
    }
    high_unconfirmed = len(
        [
            item
            for item in findings_payload
            if item.get("risk") == RISK_HIGH and item.get("applied_action") == ACTION_KEEP_FLAG
        ]
    )
    image_pending = len(
        [
            item
            for item in findings_payload
            if item.get("requires_image_replacement")
            and not item.get("replacement_sha256")
            and item.get("verdict") != "rejected"
        ]
    )
    counts = dict(job.counts or {})
    counts.update(
        {
            "found": sum(int(item.get("occurrences") or 1) for item in findings_payload),
            "unique": len(findings_payload),
            "residual": len(residual),
            "high_risk_unconfirmed": high_unconfirmed,
            "unchecked": image_stats["unchecked"],
            "images_total": image_stats["total"],
            "images_checked": image_stats["checked"],
            "images_unchecked": image_stats["unchecked"],
            "images_ocr_failed": image_stats["failed"],
            "images_replaced": image_stats["replaced"],
            "images_pending_replace": image_stats["pending_replace"],
            "image_pending": image_pending,
            "images_review_pending": image_stats["review_pending"],
            "images_review_required": image_stats["review_required"],
            "images_reviewed_clean": image_stats["reviewed_clean"],
        }
    )
    job.counts = counts
    passed = (
        bool(validation.get("valid"))
        and not residual
        and high_unconfirmed == 0
        and image_pending == 0
        and image_stats["unchecked"] == 0
        and image_stats["review_pending"] == 0
        and image_stats["review_required"] == 0
        and bool(job.sanitized_sha256)
    )
    job.passed = passed
    job.status = "applied"
    job.message = (
        "脱敏完成，已生成脱敏副本"
        if passed
        else "脱敏完成，但仍有未确认高风险/残留/未检查图片，不能视为通过"
    )
    report = anonymize_report.build_apply_report(
        job={
            "job_id": job.id,
            "project_id": job.project_id,
            "source_filename": job.source_filename,
            "source_sha256": job.source_sha256,
            "sanitized_filename": job.sanitized_filename,
            "applied_by": job.applied_by,
            "applied_at": clock.iso_beijing(job.applied_at) or "",
            "rules_version": job.rules_version or RULES_VERSION,
        },
        findings=findings_payload,
        residual=residual,
        validation=job.validation,
        sanitized_sha256=job.sanitized_sha256,
        rules_version=job.rules_version or RULES_VERSION,
        images=images,
        unchecked=job.unchecked or [],
    )
    job.report = report
    job.report_markdown = anonymize_report.render_markdown(report)
    db.flush()
    return job


def job_payload(job: AnonymizationJob, *, include_findings: bool = True) -> dict[str, Any]:
    """API 响应载荷：不泄漏服务器内部路径。"""

    payload: dict[str, Any] = {
        "id": job.id,
        "project_id": job.project_id,
        "source_kind": job.source_kind,
        "source_file_id": job.source_file_id or None,
        "source_filename": job.source_filename,
        "source_sha256": job.source_sha256,
        "source_size": job.source_size,
        "status": job.status,
        "message": job.message,
        "counts": job.counts or {},
        "unchecked": job.unchecked or [],
        "rules_version": job.rules_version,
        "sanitized_filename": job.sanitized_filename,
        "sanitized_sha256": job.sanitized_sha256,
        "residual": job.residual or [],
        "validation": job.validation or {},
        "passed": bool(job.passed),
        "created_by": job.created_by,
        "applied_by": job.applied_by,
        "applied_at": clock.iso_beijing(job.applied_at),
        "created_at": clock.iso_beijing(job.created_at),
        "updated_at": clock.iso_beijing(job.updated_at),
        "high_risk_unconfirmed": len(_high_risk_unconfirmed(job)),
    }
    payload["images"] = _job_images(job) if job.status != "queued" else []
    if include_findings:
        payload["findings"] = job.findings or []
    return payload


__all__ = [
    "ALLOWED_REPLACEMENT_IMAGE_FORMATS",
    "ALLOWED_REPLACEMENT_IMAGE_MODES",
    "ANONYMIZE_SUFFIXES",
    "IMAGE_REPLACEMENT_SUFFIXES",
    "MAX_IMAGE_REPLACEMENT_BYTES",
    "MAX_IMAGE_REPLACEMENT_PIXELS",
    "MAX_SOURCE_BYTES",
    "AnonymizationError",
    "active_job",
    "apply_sanitization",
    "confirm_findings",
    "enterprise_custom_terms",
    "job_payload",
    "load_job",
    "replace_image",
    "resolve_source",
    "review_image",
    "run_scan",
    "validate_replacement_image",
]
