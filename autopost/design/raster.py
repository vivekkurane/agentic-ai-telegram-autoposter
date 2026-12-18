"""SVG -> PNG with resvg, using only the bundled fonts (system fonts are skipped, so output is the same everywhere)."""
from __future__ import annotations

import os

from .. import brand as B

FONT_PATHS = tuple(os.path.join(B.FONTS_DIR, B.FONT_FILES[role]) for role in ("sans_variable", "mono_variable", "icons"))


class RasterError(RuntimeError):
    """resvg failed or returned something that is not a PNG."""


def render(svg: str, width: int, height: int) -> bytes:
    try:
        import resvg_py
    except ImportError as exc:
        raise RasterError("resvg-py is not installed") from exc
    try:
        png = bytes(resvg_py.svg_to_bytes(svg_string=svg, font_files=list(FONT_PATHS), skip_system_fonts=True,
                                          width=width, height=height))
    except Exception as exc:  # resvg raises plain exceptions for bad SVG
        raise RasterError(f"resvg could not render the SVG ({exc})") from exc
    if not png.startswith(b"\x89PNG"):
        raise RasterError("resvg returned no image")
    return png
