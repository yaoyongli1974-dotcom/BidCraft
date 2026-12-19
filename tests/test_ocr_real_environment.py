"""v0.35.3 RC2 P1：真实 OCR 环境验证（需要本机 tesseract + chi_sim）。

* 有真实 OCR 引擎时：运行 ``scripts/v0353_ocr_real_accuracy.py`` 验证中文图片敏感
  信息识别、召回率与 DOCX 匿名化全链路（扫描→确认→替换图片→apply→复扫）；
* 没有 tesseract 时：skip 并写明 BLOCKED 原因（不是「通过」）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


def _ocr_probe():
    from bidcraft.parsing import ocr

    return ocr.probe_image_ocr()


def test_ocr_environment_check_script_returns_structured_summary():
    """环境检查脚本：有 tesseract → 5 PASS/0 BLOCKED；无 → 明确 BLOCKED。"""

    repo = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(repo / "scripts" / "v0353_ocr_environment_check.py"), "--json"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-500:]
    data = json.loads(proc.stdout)
    summary = data["summary"]
    assert summary["fail"] == 0
    probe = _ocr_probe()
    if probe.available:
        assert summary["overall"] == "PASS"
        assert summary["blocked"] == 0
        assert summary["tesseract_installed"] is True
        assert summary["chinese_language_pack"] == "PASS"
    else:  # pragma: no cover - 依赖本机是否安装 tesseract
        assert summary["overall"] == "BLOCKED"
        assert summary["blocked"] >= 1


def test_real_ocr_chinese_sensitive_recall_and_docx_flow():
    probe = _ocr_probe()
    if not probe.available:
        pytest.skip(f"OCR BLOCKED：{probe.reason or 'tesseract/chi_sim 不可用'}")
    repo = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(repo / "scripts" / "v0353_ocr_real_accuracy.py"), "--json"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-800:] + proc.stderr[-800:]
    data = json.loads(proc.stdout)
    assert data["status"] == "PASS", data
    summary = data["summary"]
    # 真实 tesseract chi_sim：合成图片敏感信息整体召回 ≥ 0.8（实测公司名/电话/地址/重复/Logo 5/6，
    # 生僻人名「林若川」被引擎误识为「林若咱」——真实 OCR 局限，如实记录）
    assert summary["ocr_available"] is True
    assert "chi_sim" in summary["languages"]
    assert summary["recall"] >= 0.8
    flow = data["docx_flow"]
    assert flow["ok"] is True
    assert flow["ocr_hit_company"] is True
    assert flow["ocr_hit_phone"] is True
    assert flow["replaced_images"] >= 1
    assert flow["apply_status"] == "applied"
    assert flow["apply_passed"] is True
    assert flow["sanitized_sha256"]
    assert flow["source_sha_unchanged"] is True, "原始文件 SHA256 不得变化"
