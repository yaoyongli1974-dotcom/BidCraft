"""OCR comparison helpers for the POC.

Production OCR calls ``tesseract <image> stdout -l chi_sim+eng --dpi 300``
directly on the uploaded bytes (no preprocessing, no Pillow). These helpers
let the evaluation compare:

* ``ocr_direct``          — tesseract straight on the original file
                            (the *actual* production path),
* ``ocr_with_preprocess`` — grayscale + EXIF-rotation + upscale for low-res
                            inputs, implemented with **system ImageMagick**
                            (``convert``/``magick``) rather than Pillow, so we
                            can measure whether preprocessing is needed and
                            what it would cost.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

OCR_TIMEOUT_S = 120.0  # matches settings.ocr_timeout default
MAX_DIM = 4000


class OcrError(RuntimeError):
    pass


def _tesseract() -> str:
    found = shutil.which("tesseract")
    if not found:
        raise OcrError("tesseract_unavailable")
    return found


def _imagemagick() -> str | None:
    for name in ("magick", "convert"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _run(argv: list[str], timeout: float = OCR_TIMEOUT_S) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(argv, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OcrError("timeout") from exc
    except OSError as exc:
        raise OcrError("os_error") from exc


def _decode(raw: bytes) -> str:
    return (raw or b"").decode("utf-8", errors="replace").strip()


def ocr_direct(image_path: str | Path, *, languages: str = "chi_sim+eng", dpi: int = 300) -> str:
    """Production-equivalent OCR: tesseract reads the uploaded file directly."""

    tesseract = _tesseract()
    result = _run([tesseract, str(image_path), "stdout", "-l", languages, "--dpi", str(dpi)])
    if result.returncode != 0:
        raise OcrError("tesseract_failed")
    return _decode(result.stdout).replace("\x0c", "").strip()


def ocr_with_preprocess(
    image_path: str | Path,
    *,
    languages: str = "chi_sim+eng",
    dpi: int = 300,
    max_dim: int = MAX_DIM,
) -> str:
    """Grayscale + auto-orient + bounded upscale via ImageMagick, then OCR.

    Mirrors the classic Pillow preprocessing (``convert("L")`` +
    ``ImageOps.exif_transpose`` + ``thumbnail``) without Pillow. Returns ""
    on preprocessing failure like the production adapter would (fail-closed
    is handled by the caller recording ``unchecked``).
    """

    magick = _imagemagick()
    if magick is None:
        raise OcrError("imagemagick_unavailable")
    with tempfile.TemporaryDirectory(prefix="bidcraft-ocr-poc-") as tmp:
        out = Path(tmp) / "pre.png"
        # -auto-orient applies EXIF orientation; -colorspace Gray; resize
        # bounded by max_dim preserving aspect; strip metadata.
        argv = [
            magick,
            str(image_path),
            "-auto-orient",
            "-colorspace",
            "Gray",
            "-resize",
            f"{max_dim}x{max_dim}>",
            "-strip",
            "-define",
            "png:compression-level=3",
            str(out),
        ]
        proc = _run(argv, timeout=30.0)
        if proc.returncode != 0 or not out.is_file():
            raise OcrError("preprocess_failed")
        tesseract = _tesseract()
        result = _run([tesseract, str(out), "stdout", "-l", languages, "--dpi", str(dpi)])
        if result.returncode != 0:
            raise OcrError("tesseract_failed")
        return _decode(result.stdout).replace("\x0c", "").strip()


def cer(reference: str, hypothesis: str) -> float:
    """Levenshtein character error rate (0..1+)."""

    ref = [c for c in reference if not c.isspace()]
    hyp = [c for c in hypothesis if not c.isspace()]
    if not ref:
        return 0.0 if not hyp else 1.0
    return _levenshtein(ref, hyp) / len(ref)


def wer(reference: str, hypothesis: str) -> float:
    ref = reference.split()
    hyp = hypothesis.split()
    if not ref:
        return 0.0 if not hyp else 1.0
    return _levenshtein(ref, hyp) / len(ref)


def _levenshtein(a: list, b: list) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]
