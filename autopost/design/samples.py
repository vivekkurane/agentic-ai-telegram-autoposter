"""Sample content for the design engine's preview and tests: the cards stored in history.json plus a few made-up
cards that exercise shapes the history does not have yet (3- and 4-way comparisons, longest allowed text, minimum)."""
from __future__ import annotations

import json
import os

from .. import brand as B
from ..card import BODY_MAX, HEAD_MAX, SUBTITLE_MAX, TITLE_MAX, CardSpec, Point, card_from_dict
from ..pillars import PILLARS

HISTORY = os.path.join(B.ROOT, "history.json")


def label(pillar_key: str) -> str:
    pillar = PILLARS.get(pillar_key)
    return pillar.label if pillar and pillar.label else pillar_key


def history_cards(path: str = HISTORY) -> list[dict]:
    """[{card, pillar, tag, try_it}] for every history entry whose stored card is still valid."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    entries = data if isinstance(data, list) else data.get("posts", []) if isinstance(data, dict) else []
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        card = card_from_dict(entry.get("card"))
        if card is not None:
            pillar = entry.get("pillar", "repos")
            out.append({"card": card, "pillar": pillar, "tag": label(pillar), "try_it": entry.get("try_it", "") or ""})
    return out


def _fill(text: str, limit: int) -> str:
    """`text` repeated with spaces up to exactly `limit` characters, ending on a whole word."""
    words, out = text.split(), []
    i = 0
    while len(" ".join(out + [words[i % len(words)]])) <= limit:
        out.append(words[i % len(words)])
        i += 1
    return " ".join(out)


SYNTHETIC: list[dict] = [
    {   # three-way comparison
        "card": CardSpec(
            title="RAG vs fine-tuning vs long context",
            subtitle="Three ways to give a model your knowledge, and when each one wins",
            points=(Point("RAG", "Fresh facts at query time. Needs a good retriever and chunking.", "search"),
                    Point("Fine-tuning", "Teaches style and format. Facts go stale; retraining costs time.", "model_training"),
                    Point("Long context", "Paste it all in. Simple, but cost and latency grow with every token.", "description")),
            highlight=("RAG",)),
        "pillar": "research", "tag": label("research"), "try_it": "",
    },
    {   # four-way comparison
        "card": CardSpec(
            title="Agent memory compared: four kinds",
            subtitle="What each memory type stores and when to reach for it",
            points=(Point("Working", "The current context window: fast, small, gone after the run.", "memory"),
                    Point("Episodic", "Past runs and outcomes, searched when a similar task appears.", "schedule"),
                    Point("Semantic", "Facts and documents in a vector store or graph.", "storage"),
                    Point("Procedural", "Learned skills and tools the agent can call again.", "build")),
            highlight=("memory",)),
        "pillar": "workflows", "tag": label("workflows"), "try_it": "",
    },
    {   # every field at its maximum length
        "card": CardSpec(
            title=_fill("Longest possible title for a card that tests wrapping well", TITLE_MAX),
            subtitle=_fill("A subtitle that runs to the full allowed length so the layout has to wrap it", SUBTITLE_MAX),
            points=tuple(Point(_fill("Point head at maximum length here", HEAD_MAX),
                               _fill("Body text that keeps going to the maximum allowed length for one point body", BODY_MAX),
                               "bolt") for _ in range(5)),
            code=("x" * 56, "pip install some-package --upgrade --quiet --no-input", "run --flag"),
            flow=("Ingest stage", "Chunk and embed", "Retrieve top k", "Rerank results", "Generate answer")),
        "pillar": "roundup", "tag": label("roundup"),
        "try_it": _fill("Try this whole flow on your own documents and compare the answers with and without reranking", 150),
    },
    {   # minimum content
        "card": CardSpec(title="Tiny card", subtitle="", points=(Point("One", "First."), Point("Two", "Second."),
                                                                  Point("Three", "Third."))),
        "pillar": "interview", "tag": label("interview"), "try_it": "",
    },
]
