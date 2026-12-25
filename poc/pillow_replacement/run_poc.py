"""POC test harness (standalone; uses Pillow ONLY to synthesise fixtures).

Run:  .venv/bin/python poc/pillow_replacement/run_poc.py [--out <dir>]

It generates a corpus covering the required inputs, then evaluates:
  * validation parity vs the production Pillow gate (``validate_replacement_image``)
  * header probe agreement (format/width/height/mode) vs Pillow
  * OCR direct vs OCR+preprocess on synthetic samples
  * SVG raster fallback via soffice
  * safety/resource-limit checks (timeout, oversized, non-image, path traversal)
and writes a machine-readable summary JSON for the reports.

This script is NOT imported by production code.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from poc.pillow_replacement import core, ocr_compare, svg_raster  # noqa: E402

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # noqa: BLE001 - synthesis tooling only
    Image = None  # type: ignore[assignment]

from bidcraft.anonymization import (  # noqa: E402
    MAX_IMAGE_REPLACEMENT_BYTES,
    MAX_IMAGE_REPLACEMENT_PIXELS,
    AnonymizationError,
    validate_replacement_image,
)

# ------------------------------------------------------------- fixtures ----


def _jpeg_with_exif(jpeg: bytes, orientation: int | None, *, corrupt: bool = False) -> bytes:
    """Insert an APP1 Exif segment with orientation tag (little-endian TIFF)."""

    import struct

    ifd_off = 8
    entries = b""
    count = 0
    if orientation is not None:
        # tag=0x0112, type=3 (SHORT), count=1, value=orientation
        entries = struct.pack("<HHII", 0x0112, 3, 1, orientation) + b"\x00\x00"
        count = 1
    if corrupt:
        tiff = b"II" + struct.pack("<HI", 42, 999_999)  # bogus IFD offset
    else:
        tiff = b"II" + struct.pack("<HIH", 42, ifd_off, count) + entries + struct.pack("<I", 0)
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg[:2] + app1 + jpeg[2:]


def _svg_png(payload: bytes) -> bytes:
    return payload


def make_fixtures(out_dir: Path) -> dict[str, Path]:
    """Generate valid + malformed inputs. Requires Pillow only for synthesis."""

    out_dir.mkdir(parents=True, exist_ok=True)
    fixtures: dict[str, Path] = {}

    def save(name: str, data: bytes) -> None:
        p = out_dir / name
        p.write_bytes(data)
        fixtures[name] = p

    if Image is not None:

        def enc(image, fmt, **kw) -> bytes:
            buf = io.BytesIO()
            image.save(buf, format=fmt, **kw)
            return buf.getvalue()

        rgb = Image.new("RGB", (64, 48), (255, 255, 255))
        draw = ImageDraw.Draw(rgb)
        for x in range(0, 64, 8):
            draw.line((x, 0, x, 48), fill=(0, 0, 0), width=2)
        save("ok.png", enc(rgb, "PNG"))
        save("truncated.png", enc(rgb, "PNG")[:-30])
        save("bad_header.png", b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x00" + b"BROKEN")
        save("bmp.bmp", enc(rgb, "BMP"))

        jpg = Image.new("RGB", (64, 48), (10, 120, 200))
        save("ok.jpg", enc(jpg, "JPEG"))

        cmyk = Image.new("CMYK", (32, 32), (0, 255, 255, 0))
        save("cmyk.jpg", enc(cmyk, "JPEG"))

        gif_frames = [
            Image.new("P", (32, 32), 0),
            Image.new("P", (32, 32), 1),
            Image.new("P", (32, 32), 2),
        ]
        # Distinct filled frames (Pillow deduplicates identical frames when
        # saving, collapsing n_frames to 1; draw a marker per frame).
        for idx, frame in enumerate(gif_frames):
            ImageDraw.Draw(frame).rectangle((idx * 8, 0, idx * 8 + 6, 30), fill=idx + 1)
        buf = io.BytesIO()
        gif_frames[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=gif_frames[1:],
            loop=0,
            duration=100,
            optimize=False,
        )
        save("multi.gif", buf.getvalue())

        rgba = Image.new("RGBA", (32, 32), (255, 0, 0, 0))
        save("transparent.png", enc(rgba, "PNG"))

        save("webp.webp", enc(Image.new("RGB", (48, 32), "green"), "WEBP"))

        # Orientation-tagged JPEG (raw APP1 Exif, so the tag is deterministic)
        save("rotated.jpg", _jpeg_with_exif(enc(Image.new("RGB", (40, 20), "blue"), "JPEG"), 6))
        # Malformed EXIF: orientation tag with out-of-range IFD offset
        save(
            "bad_exif.jpg",
            _jpeg_with_exif(enc(Image.new("RGB", (40, 20), "blue"), "JPEG"), None, corrupt=True),
        )
        # Appendix: small-font / dense-text PNG for OCR comparison (synthetic)
        for name, (w, h, font_size, lines) in {
            "ocr_zh.png": (
                900,
                320,
                28,
                ["投标文件编制系统", "项目名称：智慧园区建设项目", "投标人：示例科技有限公司"],
            ),
            "ocr_lowres.png": (260, 90, 12, ["投标文件编制系统", "报价表 总价 100 万元"]),
            "ocr_small.png": (
                800,
                240,
                14,
                ["第三章 评标办法", "1. 资格审查标准", "2. 技术评分明细表"],
            ),
        }.items():
            im = Image.new("RGB", (w, h), "white")
            d = ImageDraw.Draw(im)
            try:
                font = ImageFont.truetype(
                    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", font_size
                )
            except OSError:
                font = ImageFont.load_default()
            for i, line in enumerate(lines):
                d.text((12, 12 + i * (font_size + 10)), line, fill="black", font=font)
            save(name, enc(im, "PNG"))
        # Transparent PNG with dark text on transparent background (alpha case)
        timg = Image.new("RGBA", (500, 120), (0, 0, 0, 0))
        td = ImageDraw.Draw(timg)
        try:
            tfont = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 30)
        except OSError:
            tfont = ImageFont.load_default()
        td.text((10, 30), "透明背景 招标文件", fill=(0, 0, 0, 255), font=tfont)
        save("ocr_transparent.png", enc(timg, "PNG"))

        # Tilted scan (pure image transform; no color/resize change) for OCR
        tilt = Image.new("RGB", (700, 240), "white")
        tr = ImageDraw.Draw(tilt)
        try:
            tzfont = ImageFont.truetype(
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 26
            )
        except OSError:
            tzfont = ImageFont.load_default()
        tr.text((60, 90), "倾斜扫描件 资格预审", fill="black", font=tzfont)
        save("ocr_tilt.png", enc(tilt.rotate(8, expand=True, fillcolor="white"), "PNG"))
        # Table grid image
        table = Image.new("RGB", (700, 220), "white")
        tg = ImageDraw.Draw(table)
        for x in (20, 250, 470, 680):
            tg.line((x, 20, x, 200), fill="black", width=2)
        for y in (20, 65, 110, 155, 200):
            tg.line((20, y, 680, y), fill="black", width=2)
        cells = [
            ("序号", "项目", "金额"),
            ("1", "服务器", "120万"),
            ("2", "存储", "80万"),
            ("3", "交换机", "35万"),
        ]
        try:
            tb = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 22)
        except OSError:
            tb = ImageFont.load_default()
        for r_i, row in enumerate(cells):
            for c_i, val in enumerate(row):
                tg.text(
                    (30 + (c_i * 230 if c_i < 2 else 470), 30 + r_i * 45),
                    val,
                    fill="black",
                    font=tb,
                )
        save("ocr_table.png", enc(table, "PNG"))
        # Complex background (colored nodes + text)
        bg = Image.new("RGB", (700, 400), (235, 240, 250))
        bgd = ImageDraw.Draw(bg)
        bgd.ellipse((450, 200, 680, 380), fill=(200, 215, 240))
        bgd.rectangle((0, 330, 700, 400), fill=(225, 235, 250))
        bgd.text((30, 40), "准入条件", fill=(10, 30, 80), font=tfont)
        save("ocr_bg.png", enc(bg, "PNG"))
        # CMYK JPEG with text (OCR compatibility)
        cimg = Image.new("CMYK", (600, 150), (0, 0, 0, 0))
        cd = ImageDraw.Draw(cimg)
        try:
            cfont = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 30)
        except OSError:
            cfont = ImageFont.load_default()
        cd.text((10, 40), "中标候选人公示", fill=(0, 0, 0, 255), font=cfont)
        save("ocr_cmyk.jpg", enc(cimg, "JPEG", quality=95))
        # Rotated (EXIF orientation 6) sample: text saved 90° CCW + tag 6
        base_img = Image.new("RGB", (600, 160), "white")
        bd = ImageDraw.Draw(base_img)
        try:
            bfont = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 28)
        except OSError:
            bfont = ImageFont.load_default()
        bd.text((10, 50), "旋转校正 评标报告", fill="black", font=bfont)
        save("ocr_rotated.jpg", _jpeg_with_exif(enc(base_img, "JPEG"), 6))
        # Multi-frame GIF with text on first frame
        gf = Image.new("P", (500, 120), 255)
        try:
            gfont = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 28)
        except OSError:
            gfont = ImageFont.load_default()
        ImageDraw.Draw(gf).text((10, 40), "扫描件 第一页", fill=0, font=gfont)
        save("ocr_multi.gif", enc(gf, "GIF"))

        # Oversized declared pixel canvas (avoid decoding into memory)
        save("huge.png", enc(Image.new("RGB", (6000, 3000), "white"), "PNG"))

        # mode I TIFF (not in whitelist)
        save("mode_i.tif", enc(Image.new("I", (4, 4), -(2**31)), "TIFF"))

    # Malformed / non-image inputs (no Pillow needed)
    save("empty.bin", b"")
    save("text.txt", b"not an image at all, just plain text")
    save("exe.png", b"MZ\x90\x00\x03" + b"\x00" * 64)
    save("html.png", b"<html><script>alert(1)</script></html>")
    save("png_header_only.png", b"\x89PNG\r\n\x1a\n")
    # Fake dimensions PNG (declared 20000x20000)
    import struct
    import zlib

    def png_chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    ihdr_huge = struct.pack(">IIBBBBB", 20000, 20000, 8, 2, 0, 0, 0)
    save(
        "huge_header.png",
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr_huge)
        + png_chunk(b"IDAT", zlib.compress(b"\x00"))
        + png_chunk(b"IEND", b""),
    )
    # PNG with corrupted CRC
    good = fixtures.get("ok.png")
    if good is not None:
        raw = good.read_bytes()
        save("bad_crc.png", raw[:-1] + bytes([raw[-1] ^ 0xFF]))
    return fixtures


# ------------------------------------------------------------- evaluation ---


def production_accepts(data: bytes, filename: str) -> tuple[bool, str]:
    try:
        result = validate_replacement_image(filename, data)
        return True, f"ok:{result['format']}:{result['width']}x{result['height']}:{result['mode']}"
    except AnonymizationError as exc:
        return False, f"rejected:{exc.status}:{exc}"
    except Exception as exc:  # noqa: BLE001
        return False, f"error:{type(exc).__name__}"


def run(fixtures: dict[str, Path], out_dir: Path) -> dict:
    results = {"fixtures": {}, "limits": {}, "ocr": {}, "svg": {}}
    for name, path in fixtures.items():
        data = path.read_bytes()
        # Use realistic filename extension for gate; production uses client filename.
        if name.endswith(".png"):
            gate_name = "logo.png"
        elif name.endswith((".jpg", ".jpeg")):
            gate_name = "logo.jpg"
        elif name.endswith(".gif"):
            gate_name = "logo.gif"
        elif name.endswith(".bmp"):
            gate_name = "logo.bmp"
        elif name.endswith(".webp"):
            gate_name = "logo.webp"
        elif name.endswith(".tif"):
            gate_name = "logo.tif"
        else:
            gate_name = "logo.png"
        prod_ok, prod_detail = production_accepts(data, gate_name)
        probe = core.parse_image(data)
        poc_val = core.validate_image(data)
        results["fixtures"][name] = {
            "size": len(data),
            "production_accept": prod_ok,
            "production_detail": prod_detail,
            "poc_accept": poc_val.accepted,
            "poc_reason": poc_val.reason_code,
            "poc_format": poc_val.format.value,
            "poc_dims": [poc_val.width, poc_val.height],
            "poc_mode": poc_val.mode,
            "agreement": prod_ok == poc_val.accepted,
            "probe": {
                "frames": probe.frame_count,
                "alpha": probe.has_alpha,
                "orientation": probe.orientation,
            },
        }

    # Resource / safety limits
    results["limits"] = {
        "max_bytes": MAX_IMAGE_REPLACEMENT_BYTES,
        "max_pixels": MAX_IMAGE_REPLACEMENT_PIXELS,
        "poc_max_bytes": core.MAX_BYTES,
        "poc_max_pixels": core.MAX_PIXELS,
        "byte_cap_matches": core.MAX_BYTES == MAX_IMAGE_REPLACEMENT_BYTES,
        "pixel_cap_matches": core.MAX_PIXELS == MAX_IMAGE_REPLACEMENT_PIXELS,
    }

    # Timing: header parse latency
    timings = {}
    for name, path in fixtures.items():
        data = path.read_bytes()
        start = time.perf_counter()
        for _ in range(50):
            core.parse_image(data)
        timings[name] = round((time.perf_counter() - start) / 50 * 1000, 3)
    results["timings_ms"] = timings

    # OCR comparison: production path = tesseract direct on the original file;
    # candidate = ImageMagick preprocess (auto-orient + gray + bounded resize) + tesseract.
    corpus = {
        "ocr_zh.png": [
            "投标文件编制系统",
            "项目名称：智慧园区建设项目",
            "投标人：示例科技有限公司",
        ],
        "ocr_lowres.png": ["投标文件编制系统", "报价表 总价 100 万元"],
        "ocr_small.png": ["第三章 评标办法", "1. 资格审查标准", "2. 技术评分明细表"],
        "ocr_transparent.png": ["透明背景 招标文件"],
        "ocr_cmyk.jpg": ["中标候选人公示"],
        "ocr_rotated.jpg": ["旋转校正 评标报告"],
        "ocr_multi.gif": ["扫描件 第一页"],
        "ocr_tilt.png": ["倾斜扫描件 资格预审"],
        "ocr_table.png": [
            "序号",
            "项目",
            "金额",
            "服务器",
            "120万",
            "存储",
            "80万",
            "交换机",
            "35万",
        ],
        "ocr_bg.png": ["准入条件"],
    }
    ocr_rows = []
    for name, lines in corpus.items():
        if name not in fixtures:
            continue
        path = fixtures[name]
        reference = "\n".join(lines)
        row = {"sample": name, "reference": reference, "synthetic": True}
        for key, fn in (
            ("direct", ocr_compare.ocr_direct),
            ("preprocessed", ocr_compare.ocr_with_preprocess),
        ):
            start_t = time.perf_counter()
            try:
                text = fn(path)
                row[key] = {
                    "text": text,
                    "cer": round(ocr_compare.cer(reference, text), 4),
                    "wer": round(ocr_compare.wer(reference, text), 4),
                    "seconds": round(time.perf_counter() - start_t, 3),
                }
            except Exception as exc:  # noqa: BLE001
                row[key] = {
                    "error": f"{type(exc).__name__}:{exc}",
                    "seconds": round(time.perf_counter() - start_t, 3),
                }
        ocr_rows.append(row)
    results["ocr"]["samples"] = ocr_rows
    results["ocr"]["corpus_type"] = "SYNTHETIC_ONLY"

    # SVG raster fallback
    svg_sample = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 450" width="800" height="450">'
        '<rect x="0" y="0" width="800" height="450" fill="#f8fafc"/>'
        '<rect x="40" y="170" width="150" height="96" fill="#dbeafe" stroke="#1d4ed8" '
        'stroke-width="2"/><text x="115" y="224" text-anchor="middle" font-size="15" '
        'fill="#0f172a">感知层</text></svg>'
    )
    from bidcraft.images import local_schematic_svg, svg_to_png_bytes

    prod_svg = local_schematic_svg("系统拓扑图", "技术方案", "交换机 服务器 存储")
    svg_info: dict = {"available_backends": svg_raster.available_backends(), "backends": {}}
    try:
        start = time.perf_counter()
        prod_png = svg_to_png_bytes(prod_svg)
        svg_info["pillow_production"] = {
            "ok": prod_png.startswith(b"\x89PNG"),
            "bytes": len(prod_png),
            "seconds": round(time.perf_counter() - start, 3),
            "width": int.from_bytes(prod_png[16:20], "big"),
            "height": int.from_bytes(prod_png[20:24], "big"),
        }
    except Exception as exc:  # noqa: BLE001
        svg_info["pillow_production"] = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
    for backend in svg_raster.available_backends():
        key = "imagemagick" if backend in {"magick", "convert"} else backend
        if key in svg_info["backends"]:
            continue
        try:
            start = time.perf_counter()
            png = svg_raster.rasterize_svg(prod_svg, backend=key)
            svg_info["backends"][key] = {
                "ok": png.startswith(b"\x89PNG"),
                "bytes": len(png),
                "seconds": round(time.perf_counter() - start, 3),
                "width": int.from_bytes(png[16:20], "big"),
                "height": int.from_bytes(png[20:24], "big"),
            }
        except Exception as exc:  # noqa: BLE001
            svg_info["backends"][key] = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
    try:
        start = time.perf_counter()
        png = svg_raster.rasterize_svg(svg_sample)
        svg_info["auto"] = {
            "ok": png.startswith(b"\x89PNG"),
            "bytes": len(png),
            "seconds": round(time.perf_counter() - start, 3),
            "backend": svg_raster.last_backend(),
        }
    except Exception as exc:  # noqa: BLE001
        svg_info["auto"] = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}
    # Unsafe SVG must be rejected before any external process runs
    try:
        svg_raster.rasterize_svg("<svg><script>alert(1)</script></svg>")
        svg_info["unsafe_rejected"] = False
    except svg_raster.SvgRasterError as exc:
        svg_info["unsafe_rejected"] = str(exc) == "unsafe_svg"
    results["svg"] = svg_info

    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "docs/development/v0.35.5/pillow-replacement"))
    args = parser.parse_args()
    out_dir = Path(args.out)
    fixtures_dir = ROOT / "poc/pillow_replacement/fixtures"
    fixtures = make_fixtures(fixtures_dir)
    results = run(fixtures, out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "poc_results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
