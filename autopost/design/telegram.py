"""The Telegram adapter: an approved card in, a checked 1080x1350 PNG out (or None with a reason). Never raises.

Called only by design_step.DesignStep (P1.3-1b-2a), which main.py uses behind DESIGN_ENGINE (default off, dry runs only)
before the Claude SVG card; when it returns None the existing chain (SVG card -> Pillow card -> text-only) runs unchanged.
"""
from __future__ import annotations

import logging
from typing import Iterable

from ..card import CardSpec
from .engine import render_any
from .fallback import pick_spec
from .profiles import TG_CARD
from .spec import Content, SpecError, parse_spec

log = logging.getLogger(__name__)


def design_card(card: CardSpec, *, tag: str, pillar_key: str, handle: str, try_it: str = "",
                recent: Iterable[dict] = (), spec: dict | None = None,
                allow_light: bool = False) -> tuple[bytes | None, str, dict]:
    """(png, note, design_meta). `spec` is a DesignSpec dict (from the director); without one, or when it is
    rejected, the rule-based picker chooses. `recent` is earlier posts' design_meta, oldest first."""
    note = ""
    try:
        content = Content.from_card(card, tag=tag, pillar_key=pillar_key, handle=handle, try_it=try_it)
        design = None
        if spec is not None:
            try:
                design = parse_spec(spec, content)
            except SpecError as exc:
                note = f"design spec rejected ({exc.issues[0]}); used the rule-based design"
        if design is None:
            design = parse_spec(pick_spec(content, recent, allow_light=allow_light), content)
            director = "rules"
        else:
            director = "spec"
        result = render_any(design, content, TG_CARD)
        meta = dict(result.meta, director=director, qa_warnings=[str(w) for w in result.warnings])
        return result.png, note, meta
    except Exception as exc:  # the design engine must never stop a post
        log.warning("design engine failed: %s", exc)
        return None, f"design engine skipped ({type(exc).__name__}: {str(exc)[:160]})", {}
