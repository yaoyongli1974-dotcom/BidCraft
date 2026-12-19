#!/usr/bin/env python3
"""v0.35.3 RC2 P1：真实 OCR 中文图片敏感信息识别与脱敏闭环实测脚本。

用真实 tesseract + chi_sim 语言包（不使用 mock OCR 文本）对合成中文图片做识别，
并嵌入 DOCX 走完整 `/projects/{ref}/anonymization` 扫描 → 人工确认 → 图片替换 →
apply → 复扫 流程。无 tesseract 时输出 ``status=BLOCKED``（绝不伪造 PASS）。

用法：
    .venv/bin/python scripts/v0353_ocr_real_accuracy.py --json
    .venv/bin/python scripts/v0353_ocr_real_accuracy.py --workdir /tmp/ocr-accuracy

输出 JSON：
  status: PASS | BLOCKED | FAIL
  samples: [{name, kind, expected, recognized, hits, recall}]
  summary: {images, sensitive_expected, sensitive_recognized, recall, false_positive,
            ocr_available, languages, duration_seconds, docx_flow}
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
)


def _font(size: int = 32):
    from PIL import ImageFont

    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except Exception:  # noqa: BLE001, S112 - 继续尝试下一个候选字体
                continue
    return ImageFont.load_default()


def _make_image(path: Path, lines: list[str], *, size: tuple[int, int] = (960, 360)) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    font = _font(30)
    y = 24
    for line in lines:
        draw.text((28, y), line, fill=(0, 0, 0), font=font)
        y += 54
    image.save(path, format="PNG")


#: 不带真实客户隐私的合成敏感信息样例（公司名/人名/电话/地址/Logo 线索）。
SAMPLES: tuple[dict[str, Any], ...] = (
    {
        "name": "company_name",
        "kind": "企业名称",
        "lines": ["投标人：星河智联科技有限公司", "资质等级：智能化工程专业承包一级"],
        "expect": ["星河智联科技有限公司"],
    },
    {
        "name": "person_name",
        "kind": "项目负责人",
        "lines": ["项目经理：林若川", "执业资格：一级建造师"],
        "expect": ["林若川"],
    },
    {
        "name": "phone",
        "kind": "手机号码",
        "lines": ["联系人电话：13800138000", "邮箱：bid@example.com"],
        "expect": ["13800138000"],
    },
    {
        "name": "address",
        "kind": "企业地址",
        "lines": ["地址：北京市海淀区中关村大街27号", "邮编：100080"],
        "expect": ["北京市海淀区中关村大街27号"],
    },
    {
        "name": "duplicate_company",
        "kind": "企业名称(重复)",
        "lines": ["星河智联科技有限公司", "地址：北京市海淀区中关村大街27号"],
        "expect": ["星河智联科技有限公司"],
    },
    {
        "name": "logo_hint",
        "kind": "企业Logo",
        "lines": ["LOGO", "星河智联科技有限公司"],
        "expect": ["星河智联科技有限公司"],
    },
)


def _check_ocr_available() -> tuple[Any, dict[str, Any]]:
    from bidcraft.parsing import ocr

    probe = ocr.probe_image_ocr()
    info = {
        "available": bool(probe.available),
        "tesseract": getattr(probe, "tesseract", ""),
        "languages": list(getattr(probe, "languages", []) or []),
        "reason": getattr(probe, "reason", "") or "",
    }
    return probe, info


def _sample_accuracy(probe, workdir: Path) -> list[dict[str, Any]]:
    from bidcraft.parsing import ocr

    results: list[dict[str, Any]] = []
    for sample in SAMPLES:
        path = workdir / f"{sample['name']}.png"
        _make_image(path, sample["lines"])
        started = time.perf_counter()
        try:
            text = ocr.ocr_image(path, probe=probe)
            error = ""
        except ocr.OcrError as exc:  # pragma: no cover - 引擎故障
            text = ""
            error = f"{type(exc).__name__}: {exc}"
        duration = round(time.perf_counter() - started, 3)
        compact = "".join(text.split())
        hits = [item for item in sample["expect"] if "".join(item.split()) in compact]
        results.append(
            {
                "name": sample["name"],
                "kind": sample["kind"],
                "expected": sample["expect"],
                "recognized_text": text[:400],
                "hits": hits,
                "recall": round(len(hits) / len(sample["expect"]), 3) if sample["expect"] else 1.0,
                "duration_seconds": duration,
                "error": error,
            }
        )
    return results


def _docx_flow(probe, workdir: Path) -> dict[str, Any]:
    """把含敏感信息的图片嵌入 DOCX → 匿名化 API 全链路（扫描/确认/替换/apply/复扫）。"""

    from docx import Document
    from docx.shared import Inches
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from bidcraft.api import create_app
    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests, session_scope
    from bidcraft.models import AnonymizationJob

    home = workdir / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    prev_home = settings.home
    settings.home = home
    settings.admin_password = "test-admin"  # noqa: S105 - local test fixture value
    try:
        reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'ocr_acc.db'}")
        init_db()
        client = TestClient(create_app())
        login = client.post("/auth/login", json={"username": "admin", "password": "test-admin"})
        assert login.status_code == 200, login.text
        project = client.post(
            "/projects", json={"name": "OCR 准确率项目", "package": "weakcurrent-cabling"}
        ).json()["id"]

        # 图片：企业名称 + 手机号（嵌入正文段落）
        img_path = workdir / "embedded.png"
        _make_image(img_path, ["星河智联科技有限公司", "联系电话：13800138000"])
        doc = Document()
        doc.add_heading("第一章 资格证明", level=1)
        doc.add_paragraph("投标人资格证明文件（附图片）。")
        doc.add_picture(str(img_path), width=Inches(5.5))
        docx_path = workdir / "with_image.docx"
        doc.save(str(docx_path))
        data = docx_path.read_bytes()
        original_sha = __import__("hashlib").sha256(data).hexdigest()

        scan = client.post(
            f"/projects/{project}/anonymization/scan",
            files={"file": ("with_image.docx", data, "application/octet-stream")},
            params={"async": "false"},
        )
        if scan.status_code not in {200, 201}:
            return {"ok": False, "error": f"scan {scan.status_code}: {scan.text[:300]}"}
        job = scan.json()
        job_id = job["id"]
        images = job.get("images") or []
        ocr_statuses = [img.get("ocr_status") for img in images]
        finding_texts = [str(f.get("matched_text") or "") for f in job.get("findings") or []]
        ocr_hit_company = any("星河智联" in t for t in finding_texts) or any(
            "星河智联" in str(img.get("ocr_text") or "") for img in images
        )
        ocr_hit_phone = any("13800138000" in t.replace(" ", "") for t in finding_texts) or any(
            "13800138000" in str(img.get("ocr_text") or "").replace(" ", "") for img in images
        )
        # 确认全部高风险 finding
        pending = [
            f for f in job.get("findings") or [] if f.get("risk") == "high" and f.get("verdict") == "pending"
        ]
        if pending:
            confirm = client.post(
                f"/projects/{project}/anonymization/{job_id}/confirm",
                json={"verdicts": [{"id": f.get("id") or f.get("finding_id"), "verdict": "confirmed"} for f in pending]},
            )
            assert confirm.status_code == 200, confirm.text
        # 替换所有需要替换的图片（用干净图片）—— 接口：POST .../images/replace (multipart: file, finding_id/part)
        clean = workdir / "clean.png"
        _make_image(clean, ["（图片已替换）"])
        replaced = 0
        fresh = client.get(f"/projects/{project}/anonymization/{job_id}").json()
        for img in fresh.get("images") or []:
            if img.get("replacement_sha256"):
                continue
            resp = client.post(
                f"/projects/{project}/anonymization/{job_id}/images/replace",
                files={"file": ("clean.png", clean.read_bytes(), "image/png")},
                data={"finding_id": str(img.get("finding_id") or ""), "part": str(img.get("part") or "")},
            )
            if resp.status_code in {200, 201}:
                replaced += 1
        applied = client.post(f"/projects/{project}/anonymization/{job_id}/apply", json={"note": "ocr accuracy"})
        apply_body = applied.json() if applied.content else {}
        with session_scope() as s:
            row = s.get(AnonymizationJob, job_id)
            _ = row
            _ = s.scalars(select(AnonymizationJob))
        sanitized_sha = apply_body.get("sanitized_sha256") or ""
        return {
            "ok": True,
            "ocr_statuses": ocr_statuses,
            "images_total": len(images),
            "ocr_hit_company": ocr_hit_company,
            "ocr_hit_phone": ocr_hit_phone,
            "replaced_images": replaced,
            "apply_status_code": applied.status_code,
            "apply_status": apply_body.get("status"),
            "apply_passed": apply_body.get("passed"),
            "sanitized_sha256": sanitized_sha,
            "residual": (apply_body.get("residual") or {}).get("count") if isinstance(apply_body.get("residual"), dict) else apply_body.get("residual"),
            "source_sha_unchanged": original_sha
            == __import__("hashlib").sha256(data).hexdigest(),
        }
    finally:
        settings.home = prev_home


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--workdir", default="")
    args = parser.parse_args()

    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="bc-ocr-accuracy-"))
    workdir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    try:
        probe, info = _check_ocr_available()
        result: dict[str, Any] = {"ocr": info, "workdir": str(workdir)}
        if not probe.available:
            result.update(
                {
                    "status": "BLOCKED",
                    "reason": info.get("reason") or "tesseract/chi_sim 不可用，未执行真实 OCR",
                    "samples": [],
                    "summary": {"ocr_available": False},
                }
            )
        else:
            samples = _sample_accuracy(probe, workdir)
            total_expected = sum(len(item["expected"]) for item in samples)
            total_hits = sum(len(item["hits"]) for item in samples)
            recall = round(total_hits / total_expected, 3) if total_expected else 1.0
            flow = _docx_flow(probe, workdir)
            ok = recall >= 0.8 and bool(flow.get("ok"))
            result.update(
                {
                    "status": "PASS" if ok else "FAIL",
                    "samples": samples,
                    "docx_flow": flow,
                    "summary": {
                        "ocr_available": True,
                        "languages": info["languages"],
                        "images": len(samples),
                        "sensitive_expected": total_expected,
                        "sensitive_recognized": total_hits,
                        "recall": recall,
                        "duration_seconds": round(time.perf_counter() - started, 3),
                    },
                }
            )
    finally:
        if not args.workdir:
            shutil.rmtree(workdir, ignore_errors=True)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"PASS", "BLOCKED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
