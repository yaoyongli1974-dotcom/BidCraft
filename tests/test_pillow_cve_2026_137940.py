"""Pillow CVE-2026-137940 可达性与临时缓解回归。

漏洞机制：Pillow <=13.0.0 的 ImageMath DIV_I/MOD_I 在 INT32_MIN / -1
时触发 SIGFPE；官方公告 GHSA-rr9w-vmjp-9cg9，上游修复提交
f1d7ae17507a9131ee5f7599dd045a6ef4d40e08 尚未进入正式发行版。

本测试区分：
1) 漏洞在独立子进程中可复现（不能在主 pytest 进程触发 SIGFPE）；
2) BidCraft 生产代码没有 ImageMath/除法取模调用链；
3) 真实图片替换入口拒绝 TIFF/mode I 与超大像素输入。
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


FORBIDDEN_ATTRS = frozenset({"ImageMath", "lambda_eval", "unsafe_eval", "eval", "DIV_I", "MOD_I"})


def _source_files() -> list[Path]:
    return sorted((REPO / "bidcraft").rglob("*.py"))


def test_no_imagemath_math_call_in_production_code():
    """漏洞原语不得出现在生产调用链中（静态 AST 级检查）。"""
    offenders: list[str] = []
    for path in _source_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "ImageMath" in alias.name:
                        offenders.append(
                            f"{path.relative_to(REPO)}:{node.lineno}:import {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.module and "ImageMath" in node.module:
                    offenders.append(f"{path.relative_to(REPO)}:{node.lineno}:from {node.module}")
                for alias in node.names:
                    if "ImageMath" in alias.name:
                        offenders.append(
                            f"{path.relative_to(REPO)}:{node.lineno}:import {alias.name}"
                        )
            elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
                # 只关注与 ImageMath 相关的属性；避免误报规则/模板中的普通 eval 命名。
                offenders.append(f"{path.relative_to(REPO)}:{node.lineno}:{node.attr}")
    assert not offenders, f"生产代码不应调用 ImageMath：{offenders}"


def test_vulnerability_reproduces_only_in_isolated_child_process():
    """证明当前 Pillow 13.0.0 仍受影响；子进程崩溃不传播到 pytest 主进程。

    注意：当 Pillow 升级到包含 f1d7ae1 的正式修复版后，应更新或移除本断言。
    """
    code = """
from PIL import Image, ImageMath
a = Image.new('I', (1, 1), -(2 ** 31))
b = Image.new('I', (1, 1), -1)
ImageMath.lambda_eval(lambda args: args['a'] % args['b'], a=a, b=b)
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0, "当前 Pillow 不应被假定已修复；CVE 子进程应失败"
    assert "Floating point exception" in proc.stderr or proc.returncode < 0


def _png_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image

    image = Image.new("RGB", (2, 2), "red")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image

    image = Image.new("RGB", (2, 2), "blue")
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def _mode_i_tiff_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image

    image = Image.new("I", (1, 1), -(2**31))
    buffer = BytesIO()
    image.save(buffer, format="TIFF")
    return buffer.getvalue()


def test_replacement_image_rejects_tiff_and_mode_i():
    """人工替换入口拒绝 TIFF/mode I；不依赖扩展名伪装。"""
    from bidcraft.anonymization import AnonymizationError, validate_replacement_image

    with pytest.raises(AnonymizationError):
        validate_replacement_image("logo.tiff", _mode_i_tiff_bytes())
    with pytest.raises(AnonymizationError):
        validate_replacement_image("logo.png", _mode_i_tiff_bytes())

    result = validate_replacement_image("logo.png", _png_bytes())
    assert result["format"] == "PNG"
    assert result["mode"] == "RGB"
    assert result["width"] > 0 and result["height"] > 0
    assert result["sha256"]


def test_replacement_image_rejects_unallowed_content_and_accepts_jpeg():
    """按真实解码格式做白名单校验，拒绝未允许内容（TIFF）与后缀伪装；合法 JPEG 正常通过。"""
    from bidcraft.anonymization import AnonymizationError, validate_replacement_image

    with pytest.raises(AnonymizationError):
        validate_replacement_image("logo.png", _mode_i_tiff_bytes())

    result = validate_replacement_image("logo.jpg", _jpeg_bytes())
    assert result["format"] == "JPEG"
    assert result["mode"] == "RGB"


def test_replacement_image_rejects_excessive_pixels(monkeypatch):
    """像素上限可配置并真实生效（拒绝 DoS 级输入）。"""
    from bidcraft import anonymization as service
    from bidcraft.anonymization import AnonymizationError

    monkeypatch.setattr(service, "MAX_IMAGE_REPLACEMENT_PIXELS", 1)
    with pytest.raises(AnonymizationError):
        service.validate_replacement_image("logo.png", _png_bytes())
