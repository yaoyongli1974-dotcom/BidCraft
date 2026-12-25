"""POC tests for the Pillow-replacement header validator/adapter (EVALUATION ONLY).

Run standalone:  .venv/bin/python -m pytest -q tests/test_pillow_replacement_poc.py

These tests exercise the isolated ``poc.pillow_replacement`` package and MUST
pass both with and without Pillow installed. Fixtures that require a valid
image are generated with pure stdlib (minimal PNG/BMP/GIF/JPEG/WebP headers);
no production module is modified or imported for writing.
"""

from __future__ import annotations

import struct
import zlib

import pytest

from poc.pillow_replacement import adapter, core
from poc.pillow_replacement.adapter import (
    AdapterError,
    ImageFormat,
    OCRImageOptions,
    ResourceBudget,
    StdlibHeaderImageProcessor,
)


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def _png(width: int = 4, height: int = 4, color_type: int = 2, bit_depth: int = 8) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00" * (width * 4) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def _gif_frames(n: int = 2) -> bytes:
    header = b"GIF89a" + struct.pack("<HH", 2, 2) + bytes((0x80, 0, 0))
    gct = bytes(6)
    frames = b""
    for _ in range(n):
        frames += b"\x2c" + struct.pack("<HHHH", 0, 0, 2, 2) + bytes((0,)) + b"\x02\x02\x4c\x01\x00"
    return header + gct + frames + b"\x3b"


def _jpeg(width: int = 16, height: int = 8, components: int = 3) -> bytes:
    body = struct.pack(">BHHB", 8, height, width, components) + bytes((1, 0x11, 0)) * components
    sof = b"\xff\xc0" + struct.pack(">H", len(body) + 2) + body
    return b"\xff\xd8" + sof + b"\xff\xd9"


def _bmp(width: int = 4, height: int = 4, bit_depth: int = 24) -> bytes:
    dib = struct.pack("<IiiHH", 40, width, height, 1, bit_depth) + bytes(24)
    return b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, 54) + dib


def _webp(width: int = 8, height: int = 6) -> bytes:
    body = (
        b"VP8X"
        + struct.pack("<I", 10)
        + bytes((0, 0, 0, 0))
        + ((width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little"))
    )
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


# --------------------------------------------------------------- format -----


@pytest.mark.parametrize(
    ("data", "fmt", "w", "h"),
    [
        (_png(), ImageFormat.PNG, 4, 4),
        (_jpeg(), ImageFormat.JPEG, 16, 8),
        (_gif_frames(2), ImageFormat.GIF, 2, 2),
        (_bmp(), ImageFormat.BMP, 4, 4),
        (_webp(), ImageFormat.WEBP, 8, 6),
    ],
)
def test_parse_all_whitelisted_formats(data, fmt, w, h):
    probe = core.parse_image(data)
    assert probe.format == fmt
    assert (probe.width, probe.height) == (w, h)
    assert probe.reason == ""


def test_gif_frame_count_and_png_mode():
    assert core.parse_image(_gif_frames(3)).frame_count == 3
    rgba = core.parse_image(_png(color_type=6))
    assert rgba.mode == "RGBA" and rgba.has_alpha is True
    palette = core.parse_image(_png(color_type=3))
    assert palette.mode == "P"


def test_jpeg_cmyk_mode_and_orientation():
    assert core.parse_image(_jpeg(components=4)).mode == "CMYK"
    # orientation tag inside APP1 Exif, little-endian TIFF
    tiff = (
        b"II"
        + struct.pack("<HIH", 42, 8, 1)
        + struct.pack("<HHII", 0x0112, 3, 1, 6)
        + (b"\x00\x00" + struct.pack("<I", 0))
    )
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    jpeg = b"\xff\xd8" + app1 + _jpeg()[2:]
    assert core.parse_image(jpeg).orientation == 6


def test_truncated_and_corrupt_inputs_rejected():
    good = _png()
    assert core.parse_image(good[:20]).reason == "truncated"
    assert core.parse_image(good[:-1] + bytes((good[-1] ^ 0xFF,))).reason == "bad_crc"
    assert core.parse_image(good[:-15]).reason == "truncated_chunk"
    assert core.parse_image(b"").reason == "empty"
    assert core.parse_image(b"plain text").format == core.Format.UNKNOWN
    assert core.parse_image(b"MZ\x90\x00" + b"\x00" * 32).reason == "executable_disguise"
    assert core.parse_image(b"<html><script>x</script>").reason == "executable_disguise"


def test_pixel_cap_and_limits_mirror_production():
    huge = _png(width=6000, height=3000)
    result = core.validate_image(huge)
    assert not result.accepted and result.reason_code == "too_many_pixels"
    assert core.MAX_BYTES == 5 * 1024 * 1024
    assert core.MAX_PIXELS == 16_000_000


def test_parser_is_linear_and_bounded_on_garbage():
    import time

    blob = b"\x89PNG\r\n\x1a\n" + b"A" * 100_000
    start = time.perf_counter()
    probe = core.parse_image(blob)
    assert probe.reason
    assert time.perf_counter() - start < 1.0


# -------------------------------------------------------------- adapter -----


def test_adapter_validate_matches_core():
    proc = StdlibHeaderImageProcessor()
    ok = proc.validate(_png())
    assert ok.accepted and ok.reason_code == "ok"
    assert ok.format == ImageFormat.PNG and ok.metadata.width == 4

    bad = proc.validate(b"not an image")
    assert not bad.accepted and bad.reason_code == "unknown_format"

    oversized = proc.validate(_png(width=5000, height=5000))
    assert not oversized.accepted and oversized.reason_code == "too_many_pixels"


def test_adapter_budget_and_error_vocabulary():
    proc = StdlibHeaderImageProcessor(ResourceBudget(max_bytes=10, max_pixels=100))
    assert proc.validate(_png()).reason_code == "too_large"
    with pytest.raises(AdapterError) as exc:
        proc.inspect(_png())
    assert exc.value.code == "too_large"

    strict = StdlibHeaderImageProcessor(ResourceBudget(max_bytes=10_000, max_pixels=1))
    assert strict.validate(_png()).reason_code == "too_many_pixels"


def test_adapter_decode_unsupported_is_explicit():
    proc = StdlibHeaderImageProcessor()
    with pytest.raises(AdapterError) as exc:
        proc.decode(_png())
    assert exc.value.code == "decode_unsupported"
    assert exc.value.code in AdapterError.CODES


def test_adapter_decoded_image_contract():
    meta = adapter.StdlibHeaderImageProcessor().inspect(_png())
    img = adapter.DecodedImage(
        width=2, height=2, channel_order="RGBA", pixels=b"\x00" * 16, metadata=meta
    )
    assert img.stride == 8
    with pytest.raises(Exception):  # noqa: B017 - frozen dataclass raises FrozenInstanceError
        img.pixels = b""  # frozen dataclass -> immutable


def test_adapter_ocr_options_defaults():
    opts = OCRImageOptions()
    assert opts.max_long_edge == 4096 and opts.grayscale and opts.auto_orient


# --------------------------------------------------------------- isolation --


def test_poc_package_not_imported_by_production():
    """Production modules must never import the POC package (AST check).

    AST-based instead of importing production modules: in a Pillow-free venv
    `bidcraft.images` cannot even import (Pillow is a hard production dep in
    v0.35.5), which is exactly the state the replacement would have to change.
    """

    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    offenders = []
    for path in (root / "bidcraft").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(a.name == "poc" or a.name.startswith("poc.") for a in node.names):
                    offenders.append(str(path))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "poc" or mod.startswith("poc."):
                    offenders.append(str(path))
    assert offenders == []
    assert not (root / "bidcraft" / "poc").exists()


def test_svg_raster_rejects_unsafe_without_subprocess():
    from poc.pillow_replacement import svg_raster

    with pytest.raises(svg_raster.SvgRasterError) as exc:
        svg_raster.rasterize_svg('<svg xmlns="http://www.w3.org/2000/svg"><script>x</script></svg>')
    assert str(exc.value) == "unsafe_svg"


@pytest.mark.skipif(
    not any(
        svg_ok
        for svg_ok in (
            __import__("shutil").which("rsvg-convert"),
            __import__("shutil").which("inkscape"),
            __import__("shutil").which("magick"),
            __import__("shutil").which("convert"),
        )
    ),
    reason="no SVG raster backend installed",
)
def test_svg_raster_produces_png_without_pillow():
    from poc.pillow_replacement import svg_raster

    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 120" width="300" height="120">'
        '<rect x="0" y="0" width="300" height="120" fill="#ffffff"/>'
        '<text x="20" y="60" font-size="24" fill="#000000">测试</text></svg>'
    )
    png = svg_raster.rasterize_svg(svg)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert int.from_bytes(png[16:20], "big") == 300
