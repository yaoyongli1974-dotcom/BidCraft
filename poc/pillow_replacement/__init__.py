"""Isolated Pillow-replacement POC (BIDCRAFT-V0.35.5-PILLOW-REPLACEMENT-POC-01).

NOT wired into production. No production module imports this package.
It only uses the Python standard library + external system tools already
present in the runtime image (tesseract, pdftoppm, soffice) so that it can
be exercised in an environment where Pillow is not installed.

Public surface:
    parse_image(data: bytes) -> ImageProbe      # pure-stdlib bounded header parser
    validate_image(data: bytes) -> Validation   # same rules as production replacement gate
    rasterize_svg(svg: str) -> bytes            # SVG subset -> PNG via soffice
    ocr_plain(image_path) -> str                # tesseract direct input
"""

from .core import (
    Format,
    ImageProbe,
    Validation,
    ValidationError,
    detect_format,
    parse_image,
    validate_image,
)
from .ocr_compare import ocr_direct, ocr_with_preprocess
from .svg_raster import rasterize_svg

__all__ = [
    "Format",
    "ImageProbe",
    "Validation",
    "ValidationError",
    "detect_format",
    "ocr_direct",
    "ocr_with_preprocess",
    "parse_image",
    "rasterize_svg",
    "validate_image",
]
