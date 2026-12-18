"""The design engine (P1.3-1a): a DesignSpec says how a post should look, code lays it out and checks it.

The DesignSpec (spec.py) chooses an archetype, a variant, a palette and a few style options. It never contains the
post's words: every piece of text is a reference (text_ref) into the approved card. The engine (engine.py) measures
the text with the same font files resvg draws with, builds a Scene of positioned shapes (scene.py), checks it (qa.py),
writes plain SVG (svgout.py) and renders it with resvg (raster.py).

Nothing in the pipeline uses this package yet: P1.3-1a is offline only (see `python -m autopost.design --preview`).
The rule-based picker (fallback.py) chooses a spec without Claude. The offline Creative Director (director.py,
P1.3-1b-1) validates a structured design decision from an injected client and falls back to that picker; wiring a real
client in behind a DESIGN_ENGINE flag that defaults to off is P1.3-1b-2.
"""
