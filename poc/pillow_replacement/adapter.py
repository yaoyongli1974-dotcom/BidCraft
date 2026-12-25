"""Adapter-layer skeleton for Stage 3 of the Pillow-replacement POC.

This is a **design artifact** (pure stdlib, not imported by production). It
fixes the contracts that a future Pillow/OpenCV adapter must implement and
shows a standard-library reference implementation backed by
``poc.pillow_replacement.core`` (header parser) and ``svg_raster``.

Design constraints implemented here:

* Business code depends on ``ImageProcessor`` (Protocol) only.
* All failures are mapped to a stable ``reason_code`` — never a native-library
  exception. No path, file content or library stderr text is carried.
* ``DecodedImage`` carries an immutable ``bytes`` pixel buffer in an explicit
  channel order (``rows x cols x 4`` RGBA, top-left origin, EXIF orientation
  *not* applied) — no implicit buffer sharing.
* Resource budgets (bytes, pixels, decode time) come from one frozen config.
* ``orientation`` / ``has_alpha`` / ``frame_count`` are ``None`` when the
  backend cannot determine them reliably — never guessed.

The reference implementation only *inspects* headers; ``decode()`` returns
``DecodeUnsupported`` because a Pillow-free full decoder is not part of this
POC scope (see 04_REPLACEMENT_POC_REPORT.md).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, runtime_checkable

from . import core


class ImageFormat(str, Enum):
    PNG = "PNG"
    JPEG = "JPEG"
    GIF = "GIF"
    BMP = "BMP"
    WEBP = "WEBP"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ResourceBudget:
    """Single source of truth for all image resource limits (mirrors prod)."""

    max_bytes: int = core.MAX_BYTES  # 5 MiB, == anonymization.py
    max_pixels: int = core.MAX_PIXELS  # 16_000_000
    max_decode_seconds: float = 5.0
    max_concurrent: int = 2


@dataclass(frozen=True)
class ImageMetadata:
    format: ImageFormat
    width: int = 0
    height: int = 0
    total_pixels: int = 0
    frame_count: int | None = None  # None = not reliably determined
    has_alpha: bool | None = None
    orientation: int | None = None  # EXIF Orientation 1..8, None = absent/unknown
    mode: str = "UNKNOWN"
    bit_depth: int = 0
    channels: int = 0


@dataclass(frozen=True)
class ImageValidationResult:
    accepted: bool
    reason_code: str
    format: ImageFormat = ImageFormat.UNKNOWN
    metadata: ImageMetadata | None = None


@dataclass(frozen=True)
class DecodedImage:
    """Immutable decoded raster.

    ``pixels`` is always ``bytes`` in ``channel_order`` order, ``width *
    height * len(channel_order)`` long, top-left origin, EXIF orientation NOT
    applied (callers apply ``metadata.orientation`` explicitly).
    """

    width: int
    height: int
    channel_order: str  # e.g. "RGBA" / "L" / "RGB"
    pixels: bytes
    metadata: ImageMetadata = field(default_factory=lambda: ImageMetadata(ImageFormat.UNKNOWN))

    @property
    def stride(self) -> int:
        return self.width * len(self.channel_order)


@dataclass(frozen=True)
class OCRImageOptions:
    max_long_edge: int = 4096
    grayscale: bool = True
    auto_orient: bool = True
    min_side: int = 0


@dataclass(frozen=True)
class OCRImage:
    """Bytes ready for tesseract (PNG or JPEG) + provenance for diffing."""

    data: bytes
    format: str  # "PNG" / "JPEG"
    width: int
    height: int
    color_mode: str  # "L" / "RGB" / "RGBA"
    orientation_applied: bool
    source_format: ImageFormat


class AdapterError(RuntimeError):
    """Stable adapter error; ``code`` is a fixed vocabulary, no internals."""

    CODES = frozenset(
        {
            "too_large",
            "too_many_pixels",
            "bad_dimensions",
            "unknown_format",
            "unsupported_format",
            "unsupported_mode",
            "bad_signature",
            "bad_crc",
            "truncated",
            "crc_error",
            "decode_failed",
            "decode_unsupported",
            "decode_timeout",
            "decode_memory",
            "invalid_argument",
            "io_error",
            "unsafe_input",
        }
    )

    def __init__(self, code: str):
        code = code if code in self.CODES else "decode_failed"
        super().__init__(code)
        self.code = code


@runtime_checkable
class ImageProcessor(Protocol):
    """Business-facing image contract (Pillow-independent)."""

    budget: ResourceBudget

    def identify_format(self, data: bytes) -> ImageFormat: ...

    def inspect(self, data: bytes) -> ImageMetadata: ...

    def validate(self, data: bytes) -> ImageValidationResult: ...

    def decode(self, data: bytes) -> DecodedImage: ...

    def normalize_for_ocr(self, image: DecodedImage, options: OCRImageOptions) -> OCRImage: ...


_REASON_MAP = {
    "ok": "ok",
    "too_large": "too_large",
    "too_many_pixels": "too_many_pixels",
    "dimensions_overflow": "too_many_pixels",
    "bad_dimensions": "bad_dimensions",
    "truncated": "truncated",
    "truncated_chunk": "truncated",
    "truncated_segment": "truncated",
    "truncated_ext": "truncated",
    "truncated_frame": "truncated",
    "truncated_lzw": "truncated",
    "bad_crc": "crc_error",
    "bad_ihdr": "bad_signature",
    "bad_segment": "bad_signature",
    "bad_block": "bad_signature",
    "bad_bit_depth": "bad_signature",
    "bad_color_type": "bad_signature",
    "bad_vp8_magic": "bad_signature",
    "unknown_chunk": "bad_signature",
    "no_sof": "decode_failed",
    "no_frame": "decode_failed",
    "missing_iend": "truncated",
    "unknown_format": "unknown_format",
    "not_image": "unknown_format",
    "not_bytes": "invalid_argument",
    "empty": "empty",
    "executable_disguise": "unsafe_input",
    "unsupported_mode": "unsupported_mode",
}


def _metadata(probe: core.ImageProbe) -> ImageMetadata:
    return ImageMetadata(
        format=ImageFormat(probe.format.value),
        width=probe.width,
        height=probe.height,
        total_pixels=probe.total_pixels,
        frame_count=probe.frame_count,
        has_alpha=probe.has_alpha,
        orientation=probe.orientation,
        mode=probe.mode,
        bit_depth=probe.bit_depth,
        channels=probe.channels,
    )


class StdlibHeaderImageProcessor:
    """Reference adapter: header-only validation via ``core`` (no Pillow).

    ``decode`` is intentionally not implemented — this proves the *validation*
    contract but not a full decoder. A production adapter would additionally
    need a bounded decoder (see Stage 2/4 reports).
    """

    def __init__(self, budget: ResourceBudget | None = None):
        self.budget = budget or ResourceBudget()

    def identify_format(self, data: bytes) -> ImageFormat:
        return ImageFormat(core.detect_format(data).value)

    def inspect(self, data: bytes) -> ImageMetadata:
        if not isinstance(data, (bytes, bytearray)):
            raise AdapterError("invalid_argument")
        if len(data) > self.budget.max_bytes:
            raise AdapterError("too_large")
        probe = core.parse_image(bytes(data))
        meta = _metadata(probe)
        if probe.reason:
            mapped = _REASON_MAP.get(probe.reason, "decode_failed")
            raise AdapterError(mapped)
        return meta

    def validate(self, data: bytes) -> ImageValidationResult:
        if not isinstance(data, (bytes, bytearray)):
            return ImageValidationResult(False, "invalid_argument")
        if len(data) > self.budget.max_bytes:
            return ImageValidationResult(False, "too_large")
        probe = core.parse_image(bytes(data))
        meta = _metadata(probe)
        if probe.format == core.Format.UNKNOWN:
            return ImageValidationResult(
                False, _REASON_MAP.get(probe.reason, "unknown_format"), ImageFormat.UNKNOWN, meta
            )
        if probe.reason:
            return ImageValidationResult(
                False, _REASON_MAP.get(probe.reason, "decode_failed"), meta.format, meta
            )
        if meta.mode not in core.ALLOWED_MODES:
            return ImageValidationResult(False, "unsupported_mode", meta.format, meta)
        if meta.total_pixels <= 0:
            return ImageValidationResult(False, "bad_dimensions", meta.format, meta)
        if meta.total_pixels > self.budget.max_pixels:
            return ImageValidationResult(False, "too_many_pixels", meta.format, meta)
        return ImageValidationResult(True, "ok", meta.format, meta)

    def decode(self, data: bytes) -> DecodedImage:  # pragma: no cover - POC scope
        result = self.validate(data)
        if not result.accepted:
            raise AdapterError(result.reason_code)
        raise AdapterError("decode_unsupported")

    def normalize_for_ocr(
        self, image: DecodedImage, options: OCRImageOptions
    ) -> OCRImage:  # pragma: no cover - POC scope
        raise AdapterError("decode_unsupported")
