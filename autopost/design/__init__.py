"""The design engine (P1.3-1a): a DesignSpec says how a post should look, code lays it out and checks it.

The DesignSpec (spec.py) chooses an archetype, a variant, a palette and a few style options. It never contains the
post's words: every piece of text is a reference (text_ref) into the approved card. The engine (engine.py) measures
the text with the same font files resvg draws with, builds a Scene of positioned shapes (scene.py), checks it (qa.py),
writes plain SVG (svgout.py) and renders it with resvg (raster.py).

The pipeline reaches this package only through design_step.py, behind DESIGN_ENGINE (strictly off by default, and only in
a dry run; P1.3-1b-2a). The rule-based picker (fallback.py) chooses a spec without Claude. The Creative Director
(director.py, P1.3-1b-1) validates a structured design decision from an injected client and falls back to that picker;
anthropic_client.py is the Anthropic-backed client and budget.py its price list and spend limits (no live call has been made).
See `python -m autopost.design --preview` for the offline preview.
"""
