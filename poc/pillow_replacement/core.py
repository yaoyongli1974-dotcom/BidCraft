"""Pure-stdlib bounded image header parser for the Pillow-replacement POC.

Design constraints (mirrors production security gates):

* Never allocate memory proportional to decoded pixel count.
* Every read is bounded by the input length and explicit per-format caps.
* Integer math is guarded (no unbounded offsets/overflows); all offsets are
  converted through ``struct.unpack_from`` with prior bounds checks.
* ZIP/PNG chunk walking is capped by a maximum chunk count.
* Return an explicit ``Validation`` with a stable ``reason_code`` instead of
  raising leaked decoder exceptions.

Formats: PNG, JPEG, GIF, BMP, WEBP (the production whitelist).
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from enum import Enum

# Production limits mirrored exactly (do not relax):
MAX_BYTES = 5 * 1024 * 1024  # anonymization.py MAX_IMAGE_REPLACEMENT_BYTES
MAX_PIXELS = 16_000_000  # anonymization.py MAX_IMAGE_REPLACEMENT_PIXELS

MAX_PNG_CHUNKS = 4096
MAX_GIF_BLOCKS = 8192
MAX_JPEG_SEGMENTS = 4096
MAX_WEBP_CHUNKS = 1024

# Modes accepted by production ALLOWED_REPLACEMENT_IMAGE_MODES.
ALLOWED_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA", "CMYK", "YCbCr"})


class Format(str, Enum):
    PNG = "PNG"
    JPEG = "JPEG"
    GIF = "GIF"
    BMP = "BMP"
    WEBP = "WEBP"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ImageProbe:
    format: Format
    width: int = 0
    height: int = 0
    channels: int = 0
    bit_depth: int = 0
    mode: str = "UNKNOWN"
    has_alpha: bool | None = None
    frame_count: int | None = None
    orientation: int | None = None
    reason: str = ""

    @property
    def total_pixels(self) -> int:
        return self.width * self.height


@dataclass(frozen=True)
class Validation:
    accepted: bool
    reason_code: str
    format: Format = Format.UNKNOWN
    width: int = 0
    height: int = 0
    mode: str = "UNKNOWN"
    total_pixels: int = 0
    details: dict = field(default_factory=dict)


class ValidationError(ValueError):
    """Raised by helpers that need an exception; carries a stable code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------- signatures

_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_GIF87 = b"GIF87a"
_GIF89 = b"GIF89a"
_BMP = b"BM"
_RIFF = b"RIFF"
_WEBP = b"WEBP"
_ELF = b"\x7fELF"
_MZ = b"MZ"


def detect_format(data: bytes) -> Format:
    """Byte-signature first: extension/MIME never decide the format."""

    if not data or len(data) < 4:
        return Format.UNKNOWN
    if data.startswith(_PNG):
        return Format.PNG
    if data.startswith(_JPEG):
        return Format.JPEG
    if data.startswith((_GIF87, _GIF89)):
        return Format.GIF
    if data.startswith(_BMP):
        return Format.BMP
    if len(data) >= 12 and data[:4] == _RIFF and data[8:12] == _WEBP:
        return Format.WEBP
    return Format.UNKNOWN


def _reject_executable(data: bytes) -> bool:
    head = data[:16]
    if head.startswith((_MZ, _ELF, b"#!")):
        return True
    return b"<script" in data[:512].lower()


def _safe_mode(*, channels: int, has_alpha: bool, palette: bool, gray: bool, cmyk: bool) -> str:
    if cmyk:
        return "CMYK"
    if palette:
        return "P"
    if gray and has_alpha:
        return "LA"
    if gray:
        return "L"
    if has_alpha:
        return "RGBA"
    if channels == 1:
        return "L"
    return "RGB"


# ---------------------------------------------------------------------- PNG


def _probe_png(data: bytes) -> ImageProbe:
    if len(data) < 33:
        return ImageProbe(Format.PNG, reason="truncated")
    # First chunk must be IHDR (CRC is checked by zlib.crc32).
    length = struct.unpack_from(">I", data, 8)[0]
    kind = data[12:16]
    if kind != b"IHDR" or length != 13:
        return ImageProbe(Format.PNG, reason="bad_ihdr")
    width, height, bit_depth, color_type, _comp, _filt, _interlace = struct.unpack_from(
        ">IIBBBBB", data, 16
    )
    if width <= 0 or height <= 0:
        return ImageProbe(Format.PNG, reason="bad_dimensions")
    if width > MAX_PIXELS or height > MAX_PIXELS:
        return ImageProbe(Format.PNG, reason="dimensions_overflow")
    if bit_depth not in (1, 2, 4, 8, 16):
        return ImageProbe(Format.PNG, reason="bad_bit_depth")
    if color_type == 0:
        channels, has_alpha, palette, gray, cmyk = 1, False, False, True, False
    elif color_type == 2:
        channels, has_alpha, palette, gray, cmyk = 3, False, False, False, False
    elif color_type == 3:
        channels, has_alpha, palette, gray, cmyk = 1, False, True, False, False
    elif color_type == 4:
        channels, has_alpha, palette, gray, cmyk = 2, True, False, True, False
    elif color_type == 6:
        channels, has_alpha, palette, gray, cmyk = 4, True, False, False, False
    else:
        return ImageProbe(Format.PNG, reason="bad_color_type")
    mode = _safe_mode(channels=channels, has_alpha=has_alpha, palette=palette, gray=gray, cmyk=cmyk)
    # Walk chunks with a bounded count; verify IHDR/IEND presence.
    offset = 8
    chunks = 0
    seen_iend = False
    while offset + 12 <= len(data) and chunks < MAX_PNG_CHUNKS:
        clen = struct.unpack_from(">I", data, offset)[0]
        ctype = data[offset + 4 : offset + 8]
        if clen > len(data) or offset + 12 + clen > len(data):
            return ImageProbe(
                Format.PNG,
                width,
                height,
                channels,
                bit_depth,
                mode,
                has_alpha,
                1,
                reason="truncated_chunk",
            )
        body = data[offset + 8 : offset + 8 + clen]
        crc_expected = struct.unpack_from(">I", data, offset + 8 + clen)[0]
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != crc_expected:
            return ImageProbe(
                Format.PNG, width, height, channels, bit_depth, mode, has_alpha, 1, reason="bad_crc"
            )
        if ctype == b"IEND":
            seen_iend = True
            break
        offset += 12 + clen
        chunks += 1
    if not seen_iend:
        return ImageProbe(
            Format.PNG,
            width,
            height,
            channels,
            bit_depth,
            mode,
            has_alpha,
            1,
            reason="missing_iend",
        )
    return ImageProbe(
        Format.PNG,
        width,
        height,
        channels,
        bit_depth,
        mode,
        has_alpha=has_alpha,
        frame_count=1,
        orientation=None,
    )


# --------------------------------------------------------------------- JPEG

_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _probe_jpeg(data: bytes) -> ImageProbe:
    if len(data) < 4:
        return ImageProbe(Format.JPEG, reason="truncated")
    offset = 2
    segments = 0
    width = height = 0
    components = 0
    has_alpha = False
    orientation: int | None = None
    while offset + 4 <= len(data) and segments < MAX_JPEG_SEGMENTS:
        if data[offset] != 0xFF:
            return ImageProbe(Format.JPEG, width, height, reason="bad_segment")
        marker = data[offset + 1]
        if marker == 0xD8 or marker == 0xD9 or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            offset += 2
            continue
        seg_len = struct.unpack_from(">H", data, offset + 2)[0]
        if seg_len < 2 or offset + 2 + seg_len > len(data):
            return ImageProbe(Format.JPEG, width, height, reason="truncated_segment")
        payload = data[offset + 4 : offset + 2 + seg_len]
        if marker in _SOF_MARKERS and len(payload) >= 6:
            height = struct.unpack_from(">H", payload, 1)[0]
            width = struct.unpack_from(">H", payload, 3)[0]
            components = payload[5]
            if width <= 0 or height <= 0:
                return ImageProbe(Format.JPEG, reason="bad_dimensions")
            if width > MAX_PIXELS or height > MAX_PIXELS:
                return ImageProbe(Format.JPEG, reason="dimensions_overflow")
        elif marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            orientation = _jpeg_exif_orientation(payload[6:])
        elif marker == 0xDA:  # start of scan: header metadata complete
            break
        offset += 2 + seg_len
        segments += 1
    if width <= 0 or height <= 0:
        return ImageProbe(Format.JPEG, reason="no_sof")
    if components == 4:
        mode = "CMYK"
    elif components == 3:
        mode = "RGB"
    elif components == 1:
        mode = "L"
    else:
        mode = "UNKNOWN"
    return ImageProbe(
        Format.JPEG,
        width,
        height,
        components,
        8,
        mode,
        has_alpha=has_alpha,
        frame_count=1,
        orientation=orientation,
    )


def _jpeg_exif_orientation(tiff: bytes) -> int | None:
    """Minimal, bounds-checked EXIF orientation read (no recursion)."""

    if len(tiff) < 8:
        return None
    byte_order = tiff[:2]
    if byte_order == b"MM":
        endian = ">"
    elif byte_order == b"II":
        endian = "<"
    else:
        return None
    ifd_offset = struct.unpack_from(endian + "I", tiff, 4)[0]
    if ifd_offset + 2 > len(tiff):
        return None
    count = struct.unpack_from(endian + "H", tiff, ifd_offset)[0]
    if count > 512:
        return None
    pos = ifd_offset + 2
    for _ in range(count):
        if pos + 12 > len(tiff):
            return None
        tag, typ, cnt = struct.unpack_from(endian + "HHI", tiff, pos)
        if tag == 0x0112 and typ == 3 and cnt >= 1:
            return int(struct.unpack_from(endian + "H", tiff, pos + 8)[0])
        pos += 12
    return None


# ---------------------------------------------------------------------- GIF


def _probe_gif(data: bytes) -> ImageProbe:
    if len(data) < 13:
        return ImageProbe(Format.GIF, reason="truncated")
    width, height = struct.unpack_from("<HH", data, 6)
    if width <= 0 or height <= 0:
        return ImageProbe(Format.GIF, reason="bad_dimensions")
    if width > MAX_PIXELS or height > MAX_PIXELS:
        return ImageProbe(Format.GIF, reason="dimensions_overflow")
    packed = data[10]
    gct_flag = bool(packed & 0x80)
    gct_size = 3 * (2 ** ((packed & 0x07) + 1)) if gct_flag else 0
    offset = 13 + gct_size
    frames = 0
    has_transparency = False
    blocks = 0
    while offset < len(data) and blocks < MAX_GIF_BLOCKS:
        blocks += 1
        intro = data[offset]
        if intro == 0x3B:  # trailer
            break
        if intro == 0x21:  # extension
            if offset + 2 > len(data):
                return ImageProbe(Format.GIF, width, height, reason="truncated_ext")
            label = data[offset + 1]
            offset += 2
            if label == 0xF9 and offset + 5 <= len(data) and (data[offset + 1] & 0x01):
                has_transparency = True
            # skip sub-blocks
            while offset < len(data) and data[offset] != 0:
                size = data[offset]
                offset += 1 + size
            offset += 1
            continue
        if intro == 0x2C:  # image descriptor
            if offset + 10 > len(data):
                return ImageProbe(Format.GIF, width, height, reason="truncated_frame")
            frames += 1
            local_packed = data[offset + 9]
            lct_size = 3 * (2 ** ((local_packed & 0x07) + 1)) if (local_packed & 0x80) else 0
            offset += 10 + lct_size
            if offset >= len(data):
                return ImageProbe(Format.GIF, width, height, reason="truncated_lzw")
            offset += 1  # LZW min code size
            while offset < len(data) and data[offset] != 0:
                size = data[offset]
                offset += 1 + size
            offset += 1
            continue
        return ImageProbe(Format.GIF, width, height, reason="bad_block")
    if frames == 0:
        return ImageProbe(Format.GIF, width, height, reason="no_frame")
    return ImageProbe(
        Format.GIF,
        width,
        height,
        1,
        8,
        "P",
        has_alpha=has_transparency,
        frame_count=frames,
        orientation=None,
    )


# ---------------------------------------------------------------------- BMP


def _probe_bmp(data: bytes) -> ImageProbe:
    if len(data) < 26:
        return ImageProbe(Format.BMP, reason="truncated")
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size == 12:
        width, height = struct.unpack_from("<HH", data, 18)
        bit_depth = struct.unpack_from("<H", data, 24)[0]
    else:
        if len(data) < 30:
            return ImageProbe(Format.BMP, reason="truncated")
        width, height = struct.unpack_from("<ii", data, 18)
        bit_depth = struct.unpack_from("<H", data, 28)[0]
    height = abs(height)
    if width <= 0 or height <= 0:
        return ImageProbe(Format.BMP, reason="bad_dimensions")
    if width > MAX_PIXELS or height > MAX_PIXELS:
        return ImageProbe(Format.BMP, reason="dimensions_overflow")
    if bit_depth not in (1, 4, 8, 16, 24, 32):
        return ImageProbe(Format.BMP, reason="bad_bit_depth")
    mode = "RGBA" if bit_depth == 32 else ("RGB" if bit_depth >= 16 else "P")
    return ImageProbe(
        Format.BMP,
        width,
        height,
        bit_depth // 8,
        bit_depth,
        mode,
        has_alpha=(bit_depth == 32),
        frame_count=1,
        orientation=None,
    )


# --------------------------------------------------------------------- WEBP


def _probe_webp(data: bytes) -> ImageProbe:
    if len(data) < 30:
        return ImageProbe(Format.WEBP, reason="truncated")
    chunk = data[12:16]
    if chunk == b"VP8X":
        # flags at 20, canvas size (24-bit LE) at 24 / 27
        flags = data[20]
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        has_alpha = bool(flags & 0x10)
        frames = 1
    elif chunk == b"VP8L":
        if len(data) < 25:
            return ImageProbe(Format.WEBP, reason="truncated")
        bits = struct.unpack_from("<I", data, 21)[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        has_alpha = bool((bits >> 28) & 1)
        frames = 1
    elif chunk == b"VP8 ":
        if len(data) < 30:
            return ImageProbe(Format.WEBP, reason="truncated")
        if data[23:26] != b"\x9d\x01\x2a":
            return ImageProbe(Format.WEBP, reason="bad_vp8_magic")
        width = struct.unpack_from("<H", data, 26)[0] & 0x3FFF
        height = struct.unpack_from("<H", data, 28)[0] & 0x3FFF
        has_alpha = False
        frames = 1
    else:
        return ImageProbe(Format.WEBP, reason="unknown_chunk")
    if width <= 0 or height <= 0:
        return ImageProbe(Format.WEBP, reason="bad_dimensions")
    if width > MAX_PIXELS or height > MAX_PIXELS:
        return ImageProbe(Format.WEBP, reason="dimensions_overflow")
    mode = "RGBA" if has_alpha else "RGB"
    return ImageProbe(
        Format.WEBP,
        width,
        height,
        4 if has_alpha else 3,
        8,
        mode,
        has_alpha=has_alpha,
        frame_count=frames,
        orientation=None,
    )


# ------------------------------------------------------------------- public


def parse_image(data: bytes) -> ImageProbe:
    """Parse bounded metadata. Never allocations proportional to pixel count."""

    if not isinstance(data, (bytes, bytearray)):
        return ImageProbe(Format.UNKNOWN, reason="not_bytes")
    data = bytes(data)
    if not data:
        return ImageProbe(Format.UNKNOWN, reason="empty")
    if len(data) > MAX_BYTES:
        return ImageProbe(Format.UNKNOWN, reason="too_large")
    if _reject_executable(data):
        return ImageProbe(Format.UNKNOWN, reason="executable_disguise")
    fmt = detect_format(data)
    if fmt == Format.PNG:
        return _probe_png(data)
    if fmt == Format.JPEG:
        return _probe_jpeg(data)
    if fmt == Format.GIF:
        return _probe_gif(data)
    if fmt == Format.BMP:
        return _probe_bmp(data)
    if fmt == Format.WEBP:
        return _probe_webp(data)
    return ImageProbe(Format.UNKNOWN, reason="unknown_format")


def validate_image(data: bytes) -> Validation:
    """Full validation gate: the same decision points as production."""

    probe = parse_image(data)
    if probe.format == Format.UNKNOWN:
        return Validation(False, probe.reason or "not_image", Format.UNKNOWN)
    if probe.reason:
        return Validation(
            False,
            probe.reason,
            probe.format,
            probe.width,
            probe.height,
            probe.mode,
            probe.total_pixels,
        )
    if probe.mode not in ALLOWED_MODES:
        return Validation(
            False,
            "unsupported_mode",
            probe.format,
            probe.width,
            probe.height,
            probe.mode,
            probe.total_pixels,
        )
    if probe.total_pixels <= 0:
        return Validation(
            False, "bad_dimensions", probe.format, probe.width, probe.height, probe.mode, 0
        )
    if probe.total_pixels > MAX_PIXELS:
        return Validation(
            False,
            "too_many_pixels",
            probe.format,
            probe.width,
            probe.height,
            probe.mode,
            probe.total_pixels,
        )
    return Validation(
        True,
        "ok",
        probe.format,
        probe.width,
        probe.height,
        probe.mode,
        probe.total_pixels,
        details={
            "frames": probe.frame_count,
            "alpha": probe.has_alpha,
            "orientation": probe.orientation,
        },
    )
