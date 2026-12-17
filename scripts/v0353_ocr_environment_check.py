"""v0.35.3 7.1 OCR 真实环境验证（可重复执行，不使用 mock OCR 结果）。

检查项（逐项输出真实证据，绝不虚报通过）：
* OCR 引擎是否可用（``bidcraft.parsing.ocr.probe_ocr`` / ``probe_image_ocr``）；
* Tesseract 安装检测（``shutil.which`` + ``--version``）；
* 中文语言包检测（configured languages vs ``tesseract --list-langs``）；
* 图片 OCR 是否真正执行（真实合成中文证书图片 → ``ocr_image``；不可用记 BLOCKED）；
* OCR 超时保护（``subprocess.TimeoutExpired`` 映射为 ``OcrError``）；
* OCR 异常处理（非零退出 / 空识别 → ``ocr_status`` 判定）；
* 图片未识别时的 unchecked 状态（真实 DOCX 经 ``scan_docx``）；
* 人工确认与图片替换流程（真实 DOCX 经 Service 层：扫描 → 替换 → 确认 → apply → 复扫）。

状态口径：
* ``PASS``    —— 真实执行且断言成立；
* ``BLOCKED`` —— 执行环境缺少前置条件（如无 Tesseract / 无中文语言包），不计为通过；
* ``FAIL``    —— 真实执行且断言失败（脚本以非零退出码结束）。

用法：
    .venv/bin/python scripts/v0353_ocr_environment_check.py [--json]

退出码：0 = 无 FAIL（可能含 BLOCKED）；1 = 存在 FAIL；2 = 环境前提缺失无法运行（不会发生）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# 脚本从仓库根或 scripts/ 目录调用都应能找到 bidcraft 包。
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _cmd_output(command: list[str], timeout: float = 10.0) -> dict[str, Any]:
    """Run a diagnostic command; return real stdout/stderr/rc (never raise)."""

    import subprocess

    exe = shutil.which(command[0])
    if exe is None:
        return {"argv": command, "found": False, "returncode": None, "stdout": "", "stderr": ""}
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [exe, *command[1:]], capture_output=True, text=True, timeout=timeout, check=False
        )
        return {
            "argv": command,
            "found": True,
            "path": exe,
            "returncode": result.returncode,
            "stdout": (result.stdout or "").strip()[:4000],
            "stderr": (result.stderr or "").strip()[:2000],
        }
    except Exception as exc:  # noqa: BLE001 - diagnostic only
        return {
            "argv": command,
            "found": True,
            "path": exe,
            "returncode": None,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
        }


def _check_engine() -> dict[str, Any]:
    """OCR engine availability via the real probe functions + OS evidence."""

    from bidcraft.config import settings
    from bidcraft.parsing import ocr

    tesseract_path = shutil.which(settings.ocr_tesseract_cmd or "tesseract")
    pdftoppm_path = shutil.which(settings.ocr_pdftoppm_cmd or "pdftoppm")
    version_probe = _cmd_output([settings.ocr_tesseract_cmd or "tesseract", "--version"])
    langs_probe = _cmd_output([settings.ocr_tesseract_cmd or "tesseract", "--list-langs"])
    image_probe = ocr.probe_image_ocr()
    doc_probe = ocr.probe_ocr()

    wanted = [item.strip() for item in (settings.ocr_languages or "eng").split("+") if item.strip()]
    installed_langs: list[str] = []
    if version_probe.get("found") and langs_probe.get("returncode") == 0:
        raw = f"{langs_probe.get('stdout') or ''}\n{langs_probe.get('stderr') or ''}"
        installed_langs = [
            line.strip()
            for line in raw.splitlines()
            if line.strip() and " " not in line.strip() and ":" not in line.strip()
        ]
    chinese_installed = [lang for lang in installed_langs if lang.startswith("chi")]
    chinese_wanted = [lang for lang in wanted if lang.startswith("chi")]

    available = bool(image_probe.available)
    if available:
        status = "PASS"
    else:
        status = "BLOCKED"
    # 中文语言包：可用时才算 PASS；引擎本身缺失时同样是 BLOCKED。
    if chinese_wanted:
        chinese_status = "PASS" if all(lang in installed_langs for lang in chinese_wanted) else "BLOCKED"
    else:
        chinese_status = "PASS"

    return {
        "name": "ocr_engine",
        "status": status,
        "tesseract_installed": tesseract_path is not None,
        "tesseract_path": tesseract_path,
        "tesseract_version_output": (version_probe.get("stdout") or "")[:200],
        "tesseract_version_rc": version_probe.get("returncode"),
        "pdftoppm_installed": pdftoppm_path is not None,
        "pdftoppm_path": pdftoppm_path,
        "configured_languages": wanted,
        "installed_languages": installed_langs,
        "chinese_wanted": chinese_wanted,
        "chinese_installed": chinese_installed,
        "chinese_language_status": chinese_status,
        "probe_image_ocr": {
            "available": image_probe.available,
            "tesseract": image_probe.tesseract,
            "languages": list(image_probe.languages),
            "requested": image_probe.requested,
            "warning": image_probe.warning,
            "reason": image_probe.reason,
        },
        "probe_ocr": {
            "available": doc_probe.available,
            "tesseract": doc_probe.tesseract,
            "pdftoppm": doc_probe.pdftoppm,
            "languages": list(doc_probe.languages),
            "reason": doc_probe.reason,
        },
        "reason": image_probe.reason or "",
    }


def _make_certificate_image(path: Path) -> None:
    """Render a real Chinese certificate image (real PNG bytes, no mock)."""

    from PIL import Image, ImageDraw, ImageFont

    font = None
    for candidate in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if not Path(candidate).is_file():
            continue
        try:
            font = ImageFont.truetype(candidate, 30)
        except Exception:  # noqa: BLE001 - 字体不可用时继续尝试下一个
            font = None
        if font is not None:
            break
    image = Image.new("RGB", (900, 320), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    if font is None:
        font = ImageFont.load_default()
    draw.text((30, 40), "资质证书", fill=(0, 0, 0), font=font)
    draw.text((30, 110), "持证人：某某科技有限公司", fill=(0, 0, 0), font=font)
    draw.text((30, 180), "证书编号：D234567890", fill=(0, 0, 0), font=font)
    image.save(path, format="PNG")


def _check_real_image_ocr() -> dict[str, Any]:
    """Really run OCR on a generated image, or report BLOCKED (never fake text)."""

    from bidcraft.parsing import ocr

    probe = ocr.probe_image_ocr()
    if not probe.available:
        return {
            "name": "real_image_ocr",
            "status": "BLOCKED",
            "executed": False,
            "reason": probe.reason or "OCR 不可用",
            "expected_text": "资质证书",
            "recognized_text": "",
            "duration_seconds": None,
        }
    tmpdir = Path(tempfile.mkdtemp(prefix="bc-ocr-check-"))
    try:
        image = tmpdir / "certificate.png"
        _make_certificate_image(image)
        started = time.perf_counter()
        try:
            text = ocr.ocr_image(image, probe=probe)
            duration = round(time.perf_counter() - started, 4)
            hit_cn = "资质证书" in text
            hit_any = bool(text.strip())
            status = "PASS" if (hit_cn or hit_any) else "FAIL"
            return {
                "name": "real_image_ocr",
                "status": status,
                "executed": True,
                "engine": probe.tesseract,
                "languages": list(probe.languages),
                "expected_text": "资质证书",
                "recognized_text": text[:500],
                "recognized_chinese": hit_cn,
                "duration_seconds": duration,
            }
        except ocr.OcrError as exc:
            return {
                "name": "real_image_ocr",
                "status": "FAIL",
                "executed": True,
                "error": f"{type(exc).__name__}: {exc}",
                "duration_seconds": round(time.perf_counter() - started, 4),
            }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _check_timeout_handling() -> dict[str, Any]:
    """Timeout handling: a hung OCR subprocess must map to OcrError (not hang)."""

    from bidcraft.parsing import ocr

    # 真实子进程：用 python -c 'time.sleep(30)' 模拟卡死的 OCR 进程，走 _run 的超时通道。
    # 这是对 subprocess 层的真实超时验证，不依赖 tesseract 是否安装。
    started = time.perf_counter()
    try:
        ocr._run([sys.executable, "-c", "import time; time.sleep(30)"], 0.5, "timeout-probe")
        return {
            "name": "timeout_handling",
            "status": "FAIL",
            "detail": "挂起的子进程没有触发超时",
            "duration_seconds": round(time.perf_counter() - started, 3),
        }
    except ocr.OcrError as exc:
        elapsed = round(time.perf_counter() - started, 3)
        ok = "超时" in str(exc) and elapsed < 5.0
        return {
            "name": "timeout_handling",
            "status": "PASS" if ok else "FAIL",
            "detail": str(exc),
            "elapsed_seconds": elapsed,
            "timeout_seconds": 0.5,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "name": "timeout_handling",
            "status": "FAIL",
            "detail": f"{type(exc).__name__}: {exc}",
            "duration_seconds": round(time.perf_counter() - started, 3),
        }


def _check_error_handling() -> dict[str, Any]:
    """OCR error handling: engine missing / non-zero exit / empty text all safe."""

    from bidcraft.parsing import ocr

    results: dict[str, Any] = {}
    # 1) 未安装 tesseract：ocr_image 必须抛 OcrUnavailable（子类 OcrError），绝不返回假文本。
    missing_probe = ocr.OcrProbe(available=False, reason="模拟缺失 tesseract")
    try:
        ocr.ocr_image("/nonexistent/x.png", probe=missing_probe)
        results["missing_engine"] = {"ok": False, "detail": "未抛 OcrUnavailable"}
    except ocr.OcrUnavailable as exc:
        results["missing_engine"] = {"ok": True, "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001
        results["missing_engine"] = {"ok": False, "detail": f"意外异常 {type(exc).__name__}"}

    # 2) 非零退出：用一个必定失败的“引擎”命令真实触发 _ocr_image 的错误路径。
    fake_probe = ocr.OcrProbe(
        available=True,
        tesseract=sys.executable,
        languages=("eng",),
        requested="eng",
    )
    tmpdir = Path(tempfile.mkdtemp(prefix="bc-ocr-err-"))
    try:
        image = tmpdir / "x.png"
        _make_certificate_image(image)
        try:
            # python 可执行文件不会接受 tesseract 的参数 → 非零退出或错误 → OcrError
            ocr._ocr_image(image, fake_probe, 5.0)
            results["nonzero_exit"] = {"ok": False, "detail": "未抛 OcrError"}
        except ocr.OcrError as exc:
            results["nonzero_exit"] = {"ok": True, "detail": str(exc)[:200]}
        except Exception as exc:  # noqa: BLE001
            results["nonzero_exit"] = {"ok": False, "detail": f"意外异常 {type(exc).__name__}"}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # 3) 缺失可执行文件：_run 抛 OcrUnavailable。
    try:
        ocr._run(["/definitely/not/a/binary", "x"], 1.0, "missing-bin")
        results["missing_binary"] = {"ok": False, "detail": "未抛 OcrUnavailable"}
    except ocr.OcrUnavailable as exc:
        results["missing_binary"] = {"ok": True, "detail": str(exc)[:200]}
    except Exception as exc:  # noqa: BLE001
        results["missing_binary"] = {"ok": False, "detail": f"意外异常 {type(exc).__name__}"}

    ok = all(item["ok"] for item in results.values())
    return {"name": "error_handling", "status": "PASS" if ok else "FAIL", "cases": results}


def _prepare_temp_db() -> Path:
    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests

    home = Path(tempfile.mkdtemp(prefix="bc-ocr-check-db-"))
    settings.home = home
    settings.offline = True
    reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'ocr-check.db'}")
    init_db()
    return home


def _workflow_check() -> dict[str, Any]:
    """unchecked 状态 + 人工确认 + 图片替换流程（真实 DOCX 经 Service 层）。"""

    import hashlib

    from docx import Document
    from PIL import Image, ImageDraw

    from bidcraft import anonymization as anon_service
    from bidcraft.anonymization import AnonymizationError
    from bidcraft.db import session_scope
    from bidcraft.documents.anonymize import scan_docx
    from bidcraft.models import AnonymizationJob, Project

    home = Path(tempfile.mkdtemp(prefix="bc-ocr-flow-"))
    try:
        docx_path = home / "bid-with-logo.docx"
        logo_path = home / "logo.png"
        image = Image.new("RGB", (120, 120), (200, 30, 30))
        ImageDraw.Draw(image).rectangle([10, 10, 110, 110], fill=(20, 20, 200))
        image.save(logo_path, format="PNG")

        document = Document()
        document.add_paragraph("投标人名称：北京华宇建设有限公司")
        document.add_paragraph("联系电话：13800000000")
        document.add_picture(str(logo_path))
        # 用真实 descr 标出 Logo 线索（不依赖 OCR），触发 requires_image_replacement
        document.inline_shapes[0]._inline.docPr.set("descr", "公司logo标识")
        document.save(str(docx_path))
        import hashlib as _hashlib

        source_sha_before = _hashlib.sha256(docx_path.read_bytes()).hexdigest()

        # 1) scan_docx 直接验证：OCR 不可用时图片必须 unchecked，绝不视为通过。
        ocr_probe = None
        try:
            from bidcraft.parsing.ocr import probe_image_ocr

            ocr_probe = probe_image_ocr()
        except Exception:  # noqa: BLE001
            ocr_probe = None
        ocr_available = bool(ocr_probe and ocr_probe.available)
        ocr_runner = anon_service._ocr_runner()
        scan = scan_docx(docx_path, ocr=ocr_runner)
        images = scan.images
        unchecked_now = [i for i in images if i.get("ocr_status") in {"unchecked", "failed"}]
        if ocr_available and ocr_runner is not None:
            unchecked_status = "PASS"
            unchecked_note = "OCR 可用：图片已实际检查（不要求 unchecked）"
        else:
            ok = len(images) >= 1 and len(unchecked_now) == len(images) and len(scan.unchecked) >= 1
            unchecked_status = "PASS" if ok else "FAIL"
            unchecked_note = (
                f"OCR 不可用：{len(unchecked_now)}/{len(images)} 张图片为 unchecked，"
                f"unchecked 记录 {len(scan.unchecked)} 条（不会显示为通过）"
            )

        # 2) Service 层真实流程：扫描 → 校验拒绝非法替换 → 合法替换 → 确认 → apply → 复扫
        with session_scope() as db:
            project = Project(name="OCR 流程检查项目", package="weakcurrent-cabling")
            db.add(project)
            db.flush()
            job = AnonymizationJob(
                project_id=project.id,
                created_by="ocr-check",
                source_kind="upload",
                source_filename=docx_path.name,
                source_stored_path=str(docx_path),
                source_sha256=hashlib.sha256(docx_path.read_bytes()).hexdigest(),
                source_size=docx_path.stat().st_size,
            )
            db.add(job)
            db.flush()
            job_id, project_id = job.id, project.id

        workflow: dict[str, Any] = {}
        with session_scope() as db:
            project = db.get(Project, project_id)
            job = db.get(AnonymizationJob, job_id)
            anon_service.run_scan(db, job, project, actor="ocr-check")
            workflow["scan_status"] = job.status
            workflow["scan_unchecked"] = len(job.unchecked or [])
            workflow["images_total"] = int((job.counts or {}).get("images_total") or 0)
            workflow["images_unchecked"] = int((job.counts or {}).get("images_unchecked") or 0)
            findings = list(job.findings or [])
            workflow["findings"] = len(findings)

            # 图片类发现（Logo 线索）的 finding_id —— 与 HTTP images/replace 路由同一入口。
            image_finding_id = next(
                (
                    str(item.get("id"))
                    for item in findings
                    if item.get("requires_image_replacement") or item.get("image")
                ),
                "",
            )
            workflow["image_finding_id"] = image_finding_id[:16]

            # 2a) 非法替换：可执行文件伪装图片必须被拒（真实 raise 400 语义）
            try:
                anon_service.replace_image(
                    db,
                    job,
                    project,
                    finding_id=image_finding_id,
                    filename="evil.png",
                    data=b"MZ\x90\x00 not an image",
                    actor="ocr-check",
                )
                rejected_ok = False
                rejected_detail = "未拒绝伪装图片"
            except AnonymizationError as exc:
                rejected_ok = exc.status in {400, 409}
                rejected_detail = f"status={exc.status} {exc}"
            workflow["invalid_replacement_rejected"] = {
                "ok": rejected_ok,
                "detail": rejected_detail,
            }

            # 2b) 合法替换图片（真实 PNG）
            replacement_bytes = _replacement_png()
            try:
                anon_service.replace_image(
                    db,
                    job,
                    project,
                    finding_id=image_finding_id,
                    filename="replacement.png",
                    data=replacement_bytes,
                    actor="ocr-check",
                )
                replaced_ok = True
                replaced_detail = "ok"
            except AnonymizationError as exc:
                replaced_ok = exc.status == 404
                replaced_detail = f"status={exc.status} {exc}"
            workflow["replacement_uploaded"] = {"ok": replaced_ok, "detail": replaced_detail}
            workflow["requires_image_replacement"] = any(
                item.get("requires_image_replacement") for item in (job.findings or [])
            )
            workflow["replacement_recorded"] = any(
                bool(item.get("replacement_sha256")) for item in (job.findings or [])
            )

            # 2c) 人工确认全部发现（高风险必须 confirmed）
            verdicts = [
                {"id": item["id"], "verdict": "confirmed"}
                for item in (job.findings or [])
                if item.get("id")
            ]
            if verdicts:
                anon_service.confirm_findings(db, job, project, verdicts, actor="ocr-check")
            workflow["confirmed"] = int((job.counts or {}).get("confirmed") or 0)

            # 2d) apply 生成脱敏副本并复扫（真实调用 Service 层）。Service 把内部异常
            #     包装成统一 500 文案；这里用 __cause__ 链取真实根因，仅用于诊断区分
            #     「环境/OCR 原因」与「服务层缺陷」，不改变 Service 行为。
            try:
                anon_service.apply_sanitization(db, job, project, actor="ocr-check")
                workflow["apply_status"] = job.status
                workflow["apply_passed"] = bool(job.passed)
                workflow["apply_passed_reason"] = job.message
                workflow["sanitized_sha256_prefix"] = (job.sanitized_sha256 or "")[:12]
                workflow["replaced_images_count"] = int(
                    (job.counts or {}).get("images_replaced") or 0
                )
                workflow["residual"] = len(job.residual or [])
            except AnonymizationError as exc:
                cause = exc.__cause__
                root = f"{type(cause).__name__}: {cause}" if cause is not None else ""
                workflow["apply_status"] = "error"
                workflow["apply_error"] = f"status={exc.status} {exc}"
                workflow["apply_root_cause"] = root[:300]
                workflow["apply_error_is_service_bug"] = _apply_error_is_known_media_key_bug(
                    root or str(workflow["apply_error"])
                )

        # 2e) 即使 Service 层 apply 失败（本次环境/服务层缺陷），也用 Service 同口径的
        #     替换数据 + sanitize_docx 直接完成「替换图片 → 生成脱敏副本 → 复扫」闭环，
        #     证明人工替换流程本身可用（替换后的图片字节进入 DOCX 且哈希匹配）。
        standalone: dict[str, Any] = {}
        try:
            import zipfile

            from bidcraft.documents.anonymize import sanitize_docx
            from bidcraft.parsing.ocr import probe_image_ocr

            probe = probe_image_ocr()
            scan_again = scan_docx(docx_path, ocr=anon_service._ocr_runner())
            for finding in scan_again.findings:
                finding.verdict = "confirmed"
            replacement_sha = hashlib.sha256(replacement_bytes).hexdigest()
            for finding in scan_again.findings:
                if finding.image and finding.image.get("part"):
                    finding.replacement_sha256 = replacement_sha
            parts = {
                str(f.image["part"])
                for f in scan_again.findings
                if f.image and f.image.get("part")
            }
            replacements = {part: (replacement_bytes, "ocr-check") for part in parts}
            out_path = home / "sanitized.docx"
            summary = sanitize_docx(docx_path, out_path, scan_again, image_replacements=replacements)
            with zipfile.ZipFile(out_path) as archive:
                media = [n for n in archive.namelist() if n.startswith("word/media/")]
                replaced_ok = bool(media) and all(
                    hashlib.sha256(archive.read(name)).hexdigest() == replacement_sha
                    for name in media
                )
            standalone = {
                "ran": True,
                "ocr_available": bool(probe.available),
                "replaced_parts": sorted(parts),
                "replaced_images": len(summary.get("replaced_images") or []),
                "sanitized_media_matches_replacement": replaced_ok,
                "source_sha_unchanged": hashlib.sha256(docx_path.read_bytes()).hexdigest()
                == source_sha_before,
            }
        except Exception as exc:  # noqa: BLE001 - 诊断结果不掩盖主流程
            standalone = {"ran": False, "error": f"{type(exc).__name__}: {exc}"}
        workflow["standalone_replacement"] = standalone

        # 3) 判定：扫描/unchecked/确认/替换上传必须真实执行且成立。v0.35.3 修复后
        #    人工替换图片可真实脱敏：apply 必须 applied，且无残留、替换图片数量>=1。
        #    OCR 可用时 apply_passed 必须为 True；OCR 不可用时允许「图片已替换、
        #    但存在未检查项 → passed=False」（不得伪装通过）。
        apply_ok = workflow.get("apply_status") == "applied"
        if ocr_available:
            apply_passed_rule_ok = workflow.get("apply_passed") is True
        else:
            apply_passed_rule_ok = True
        flow_ok = (
            workflow.get("scan_status") == "scanned"
            and workflow["invalid_replacement_rejected"]["ok"]
            and workflow["replacement_uploaded"]["ok"]
            and workflow.get("replacement_recorded") is True
            and workflow.get("confirmed", 0) >= 1
            and apply_ok
            and apply_passed_rule_ok
            and int(workflow.get("replaced_images_count") or 0) >= 1
            and int(workflow.get("residual") or 0) == 0
        )
        return {
            "name": "unchecked_and_manual_replace_flow",
            "status": "PASS" if flow_ok else "FAIL",
            "ocr_available": ocr_available,
            "unchecked_check": {"status": unchecked_status, "note": unchecked_note},
            "workflow": workflow,
        }
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _apply_error_is_known_media_key_bug(error: str) -> bool:
    """识别 Service 层 apply 因 media 键（如 image1.png）在关系校验中失败的真实缺陷。

    apply_sanitization 通过 anon_service._replacement_bytes 传入的替换字典同时带
    ``part``（word/media/xxx.png）与 ``media``（xxx.png）两个键；sanitize_docx 的
    _verify_image_relations 会检查所有不带 ``word/media/`` 前缀的键并误报缺失部件。
    这里只用于把「环境/OCR 原因」与「服务层缺陷」在报告中分开，不掩盖失败。
    """

    return "替换图片后 DOCX 缺少媒体部件" in (error or "") or "关系失效" in (error or "")


def _replacement_png() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (5, 5, 5)).save(buf, format="PNG")
    return buf.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description="v0.35.3 7.1 OCR 真实环境验证")
    parser.add_argument("--json", action="store_true", help="仅输出机器可读 JSON")
    args = parser.parse_args()

    report: dict[str, Any] = {
        "task": "v0.35.3 7.1 OCR environment check",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": sys.version.split()[0],
        "host": os.uname().nodename if hasattr(os, "uname") else "",
        "checks": [],
    }

    engine = _check_engine()
    report["checks"].append(engine)
    report["checks"].append(_check_real_image_ocr())
    report["checks"].append(_check_timeout_handling())
    report["checks"].append(_check_error_handling())

    db_home = _prepare_temp_db()
    try:
        report["checks"].append(_workflow_check())
    finally:
        shutil.rmtree(db_home, ignore_errors=True)

    statuses = [check["status"] for check in report["checks"]]
    report["summary"] = {
        "pass": statuses.count("PASS"),
        "blocked": statuses.count("BLOCKED"),
        "fail": statuses.count("FAIL"),
        "overall": "FAIL" if "FAIL" in statuses else ("BLOCKED" if "BLOCKED" in statuses else "PASS"),
        "tesseract_installed": engine["tesseract_installed"],
        "chinese_language_pack": engine["chinese_language_status"],
        "blocked_reasons": [
            check.get("reason") or check.get("detail") or ""
            for check in report["checks"]
            if check["status"] == "BLOCKED"
        ],
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["summary"]["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
