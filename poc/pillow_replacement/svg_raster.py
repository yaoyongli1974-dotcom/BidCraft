"""SVG-subset -> PNG rasteriser for the POC (no Pillow).

The production image only ships ``libreoffice-writer`` (the Writer component
has no PNG export filter, see Stage 4 report) and no Inkscape/ImageMagick.
The POC therefore tries, in order:

1. ``rsvg-convert`` (librsvg)                — smallest native surface, no JS
2. ``inkscape --export-type=png``            — desktop SVG renderer
3. ``magick`` / ``convert`` (ImageMagick)    — MSVG internal or librsvg delegate

Every backend runs as an argv list (no shell), with an isolated HOME/TMPDIR,
a hard timeout and an output size cap.  The SVG is expected to be already
sanitised by the production whitelist; script/event-handler strings are
rejected belt-and-braces before any external process sees the file.

This module is NOT imported by production code.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

MAX_PNG_BYTES = 16 * 1024 * 1024
TIMEOUT_S = 30.0
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class SvgRasterError(RuntimeError):
    """Stable error for the adapter; never leaks the tool's raw stderr."""


def available_backends() -> list[str]:
    found = []
    for name in ("rsvg-convert", "inkscape", "magick", "convert"):
        if shutil.which(name):
            found.append(name)
    return found


def _check_svg(svg: str) -> None:
    lowered = svg.lower()
    if "script" in lowered or "onload" in lowered or "javascript:" in lowered:
        raise SvgRasterError("unsafe_svg")
    if "href" in lowered and ("http://" in lowered or "https://" in lowered or "file:" in lowered):
        raise SvgRasterError("external_reference")


def _run(argv: list[str], env: dict[str, str], cwd: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            argv, capture_output=True, timeout=TIMEOUT_S, check=False, env=env, cwd=cwd
        )
    except subprocess.TimeoutExpired as exc:
        raise SvgRasterError("rasterizer_timeout") from exc
    except OSError as exc:
        raise SvgRasterError("rasterizer_os_error") from exc


def _read_out(path: Path) -> bytes:
    if not path.is_file():
        raise SvgRasterError("rasterizer_no_output")
    if path.stat().st_size > MAX_PNG_BYTES:
        raise SvgRasterError("rasterizer_too_large")
    data = path.read_bytes()
    if not data.startswith(PNG_SIGNATURE):
        raise SvgRasterError("rasterizer_bad_output")
    return data


def _raster_rsvg(src: Path, out: Path, env: dict[str, str], cwd: str) -> bytes:
    exe = shutil.which("rsvg-convert")
    if exe is None:
        raise SvgRasterError("backend_unavailable")
    proc = _run([exe, "--format=png", "--output", str(out), str(src)], env, cwd)
    if proc.returncode != 0:
        raise SvgRasterError("rasterizer_failed")
    return _read_out(out)


def _raster_inkscape(src: Path, out: Path, env: dict[str, str], cwd: str) -> bytes:
    exe = shutil.which("inkscape")
    if exe is None:
        raise SvgRasterError("backend_unavailable")
    proc = _run([exe, "--export-type=png", f"--export-filename={out}", str(src)], env, cwd)
    if proc.returncode != 0:
        raise SvgRasterError("rasterizer_failed")
    return _read_out(out)


def _raster_imagemagick(src: Path, out: Path, env: dict[str, str], cwd: str) -> bytes:
    exe = shutil.which("magick") or shutil.which("convert")
    if exe is None:
        raise SvgRasterError("backend_unavailable")
    argv = (
        [exe, f"svg:{src}", str(out)] if Path(exe).name == "magick" else [exe, str(src), str(out)]
    )
    proc = _run(argv, env, cwd)
    if proc.returncode != 0:
        raise SvgRasterError("rasterizer_failed")
    return _read_out(out)


_BACKENDS = (
    ("rsvg-convert", _raster_rsvg),
    ("inkscape", _raster_inkscape),
    ("imagemagick", _raster_imagemagick),
)


def rasterize_svg(svg: str, *, backend: str | None = None) -> bytes:
    """Rasterise a sanitised SVG string to PNG bytes using the first working backend.

    ``backend`` pins one backend for tests (``rsvg-convert`` | ``inkscape`` |
    ``imagemagick``); ``None`` auto-selects and records which one succeeded
    via :func:`last_backend`.
    """

    _check_svg(svg)
    if backend is not None:
        candidates = [item for item in _BACKENDS if item[0] == backend]
        if not candidates:
            raise SvgRasterError("unknown_backend")
    else:
        candidates = [
            item
            for item in _BACKENDS
            if shutil.which(item[0]) or (item[0] == "imagemagick" and shutil.which("convert"))
        ]
    if not candidates:
        raise SvgRasterError("rasterizer_unavailable")
    with tempfile.TemporaryDirectory(prefix="bidcraft-svg-poc-") as tmp:
        base = Path(tmp)
        src = base / "figure.svg"
        src.write_text(svg, encoding="utf-8")
        env = dict(os.environ)
        env["HOME"] = str(base)
        env["TMPDIR"] = str(base)
        last_error: SvgRasterError | None = None
        for name, func in candidates:
            out = base / f"figure-{name}.png"
            try:
                data = func(src, out, env, str(base))
            except SvgRasterError as exc:
                last_error = exc
                continue
            globals()["_LAST_BACKEND"] = name
            return data
        raise last_error or SvgRasterError("rasterizer_failed")


def last_backend() -> str | None:
    return globals().get("_LAST_BACKEND")
