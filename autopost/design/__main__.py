"""Offline preview of the design engine: renders sample cards and writes contact sheets. No network, no Claude.

    python -m autopost.design --preview [--out preview/p13-1a] [--light]

Writes into the given folder (default preview/p13-1a, which git ignores):
  feed_*.png       every stored history card + the synthetic samples, designed in order by the rule-based picker
                   (so the variety rules are visible), plus feed.png, a contact sheet of them all
  matrix_<id>.png  one contact sheet per palette: every archetype/variant that suits a sample card
  summary.json     what was chosen for each card, timings and any failures
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time

from .. import brand as B
from .engine import LayoutError, render
from .fallback import compatible, make_spec
from .palettes import DARK_IDS, PALETTE_IDS
from .samples import SYNTHETIC, history_cards
from .spec import Content, parse_spec
from .telegram import design_card

THUMB = (360, 450)


def _sheet(pngs: list[tuple[str, bytes]], path: str, cols: int = 4) -> None:
    from PIL import Image, ImageDraw

    if not pngs:
        return
    rows = (len(pngs) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * THUMB[0], rows * (THUMB[1] + 28)), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (caption, png) in enumerate(pngs):
        x, y = (i % cols) * THUMB[0], (i // cols) * (THUMB[1] + 28)
        sheet.paste(Image.open(io.BytesIO(png)).convert("RGB").resize(THUMB), (x, y))
        draw.text((x + 6, y + THUMB[1] + 6), caption[:52], fill="black")
    sheet.save(path)


def preview(out: str, allow_light: bool) -> dict:
    os.makedirs(out, exist_ok=True)
    samples = history_cards() + SYNTHETIC
    summary: dict = {"feed": [], "matrix": {}, "failures": []}
    feed, recent = [], []
    for i, s in enumerate(samples):
        started = time.perf_counter()
        png, note, meta = design_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=B.TELEGRAM_HANDLE,
                                      try_it=s["try_it"], recent=recent, allow_light=allow_light)
        ms = round((time.perf_counter() - started) * 1000)
        summary["feed"].append({"i": i, "title": s["card"].title, "ok": png is not None, "ms": ms, "note": note,
                                **{k: meta.get(k) for k in ("archetype", "variant", "palette", "background", "scale",
                                                            "dropped", "fell_back_from")}})
        if png is None:
            summary["failures"].append({"i": i, "title": s["card"].title, "note": note})
            continue
        recent.append(meta)
        with open(os.path.join(out, f"feed_{i:02d}.png"), "wb") as fh:
            fh.write(png)
        feed.append((f"{i:02d} {meta['archetype']}/{meta['variant']} {meta['palette']}", png))
    _sheet(feed, os.path.join(out, "feed.png"))

    # Matrix: for each palette, every compatible archetype/variant of a few representative samples.
    reps = [s for s in samples if s["card"].flow][:1] + [s for s in samples if s["card"].code][:1] + SYNTHETIC[:2]
    for pid in (PALETTE_IDS if allow_light else DARK_IDS):
        tiles = []
        for s in reps:
            content = Content.from_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=B.TELEGRAM_HANDLE,
                                        try_it=s["try_it"])
            for archetype, variant in compatible(content):
                spec = parse_spec(make_spec(archetype, variant, pid, content), content)
                try:
                    result = render(spec, content)
                except LayoutError as exc:
                    summary["failures"].append({"palette": pid, "archetype": archetype, "variant": variant,
                                                "title": content.title, "note": str(exc)})
                    continue
                tiles.append((f"{archetype}/{result.meta['variant']} s={result.meta['scale']}", result.png))
        _sheet(tiles, os.path.join(out, f"matrix_{pid}.png"))
        summary["matrix"][pid] = len(tiles)
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, ensure_ascii=False)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m autopost.design", description=__doc__.split("\n")[0])
    parser.add_argument("--preview", action="store_true", help="render the sample cards and contact sheets")
    parser.add_argument("--out", default=os.path.join(B.ROOT, "preview", "p13-1a"))
    parser.add_argument("--light", action="store_true", help="include the light palettes")
    args = parser.parse_args(argv)
    if not args.preview:
        parser.print_help()
        return 2
    summary = preview(args.out, args.light)
    ok = sum(1 for f in summary["feed"] if f["ok"])
    print(f"feed: {ok}/{len(summary['feed'])} designed; matrix tiles: {summary['matrix']}; "
          f"failures: {len(summary['failures'])}; written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
