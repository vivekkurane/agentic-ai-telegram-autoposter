"""Per-topic evaluation records (one line of results.jsonl per topic and arm). No prompt, no reply, no secret.

A record holds what happened and what the card looks like in metadata (archetype, variant, palette, ...), plus, for the
Director arm, the call's own figures (outcome, stop_reason, tokens, cost, latency, request id). Every string passes
through `clean` before it is stored: control characters are removed, the length is capped and anything that looks like
a credential is blanked with the project's own redaction patterns.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from ... import redact

RESULTS_FILE = "results.jsonl"
MAX_TEXT = 240
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SECRET_LIKE = re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}|\b[A-Za-z0-9_\-]{40,}\b")  # key-shaped runs the project patterns miss


_VERBATIM = ("png_sha256", "request_id")


def clean(value: object, limit: int = MAX_TEXT) -> str:
    """One safe, short line of text for a record."""
    text = _CONTROL.sub(" ", str(value))
    text = redact.redact(text)  # project patterns only: no environment value is read
    text = _SECRET_LIKE.sub("[redacted]", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


@dataclass
class EvalRecord:
    topic_id: str
    arm: str  # "A" rule-based, "B" Director
    order: int  # position of the topic in the dataset (1-based)
    source: str = ""  # "rules" | "director"
    # the design that was drawn
    archetype: str = ""
    variant: str = ""
    palette: str = ""
    rendered: bool = False
    qa_warnings: int = 0
    rule_violations: list = field(default_factory=list)  # variety rules the final design breaks (empty = compliant)
    png_sha256: str = ""
    meta: dict = field(default_factory=dict)  # sanitised design_meta (also the next topic's "recent" history)
    # the Director's call (arm B only)
    run_id: int = 0
    call_made: bool = False
    outcome: str = ""  # "ok" or the error code; "not_sent" when nothing was sent
    stop_reason: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: str = "0"  # what was charged for the call
    reservation_usd: str = "0"
    latency_ms: int | None = None
    request_id: str = ""
    error_category: str = ""
    fallback_reason: str = ""
    cumulative_spend_usd: str = "0"

    def to_json(self) -> str:
        data = asdict(self)
        for key, value in data.items():
            if isinstance(value, str) and key not in _VERBATIM:
                data[key] = clean(value)
        for key in _VERBATIM:  # a hash, and a request id the client already checked (letters, digits, _ and -, 64 max)
            if not re.fullmatch(r"[A-Za-z0-9_\-]{0,64}", data[key] or ""):
                data[key] = ""
        data["rule_violations"] = [clean(v) for v in self.rule_violations]
        data["meta"] = {str(k)[:40]: ([clean(x) for x in v] if isinstance(v, list) else clean(v) if isinstance(v, str) else v)
                        for k, v in self.meta.items()}
        return json.dumps(data, sort_keys=True, ensure_ascii=True)

    @property
    def cost(self) -> Decimal:
        return Decimal(self.cost_usd)


def append(folder: str, record: EvalRecord) -> None:
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, RESULTS_FILE), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(record.to_json() + "\n")


def load(folder: str) -> list[EvalRecord]:
    """Every record in results.jsonl, in file order. An unreadable line is an error (never skipped silently)."""
    path = os.path.join(folder, RESULTS_FILE)
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                out.append(EvalRecord(**json.loads(line)))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{RESULTS_FILE} line {n} is not a valid record ({type(exc).__name__})") from None
    return out
