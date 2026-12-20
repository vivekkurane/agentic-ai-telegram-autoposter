"""The blind A/B packet: neutral images, a score sheet and rater instructions, with the key kept apart.

Layout under the output folder:
  packet/T01_left.png, T01_right.png, ...   re-encoded from pixels only (no metadata), neutral names
  packet/score_sheet.csv                    topic, audience, objective (no visual direction, no system names)
  packet/RATER_INSTRUCTIONS.md              the rubric
  reveal/blind_key.json                     which side is which system: do not open before scoring

Which side holds which system is chosen by a seeded, balanced shuffle (half of the topics each way) recorded only in the
key. A system whose card did not render gets a plain placeholder image on its side, so the pair still looks like a pair.
`check_no_leak` verifies that nothing in the packet names a system.
"""
from __future__ import annotations

import io
import json
import os
import random
import re
from typing import Sequence

from PIL import Image, ImageDraw

from . import scoring
from .dataset import Topic
from .records import load
from .runner import ARM_DIRS

PACKET_DIR, REVEAL_DIR = "packet", "reveal"
KEY_FILE = "blind_key.json"
NEUTRAL_NAME = re.compile(r"^T\d{2}_(left|right)\.png$")
# Words that would reveal a system. (Plain "rules", "AI" and "agent" appear in topic titles, so they are not listed.)
LEAK_WORDS = ("baseline", "director", "deterministic", "rule-based", "simulated", "fallback", "arm a", "arm b",
              "system a", "system b", "creative director")


class PacketError(Exception):
    pass


def _neutral_png(data: bytes | None) -> bytes:
    """The pixels re-encoded as a plain RGB PNG with no text chunks, profile or other metadata; a placeholder if absent."""
    if data is None:
        img = Image.new("RGB", (1080, 1350), (24, 26, 32))
        ImageDraw.Draw(img).text((40, 40), "No card was drawn", fill=(200, 200, 205))
    else:
        img = Image.open(io.BytesIO(data)).convert("RGB")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def assignment(ids: Sequence[str], seed: int) -> dict:
    """{topic_id: {"left": "A"|"B", "right": other}}: half the topics each way, shuffled by the seed."""
    flags = [True] * (len(ids) // 2) + [False] * (len(ids) - len(ids) // 2)
    random.Random(seed).shuffle(flags)
    return {tid: ({"left": "A", "right": "B"} if f else {"left": "B", "right": "A"}) for tid, f in zip(ids, flags)}


def _arm_png(folder: str, arm: str, topic: Topic) -> bytes | None:
    path = os.path.join(folder, ARM_DIRS[arm], f"{topic.id}.png")
    if not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        return fh.read()


def instructions_text() -> str:
    lines = ["# Rater instructions", "",
             "For each topic you see two cards, left and right. You are not told how either was made. Score each card",
             "on every criterion from 1 to 5, then say which you prefer (left, right or tie).", "",
             "Scale: " + "; ".join(f"{k} = {v}" for k, v in scoring.ANCHORS.items()), ""]
    for key, label in scoring.CRITERIA:
        lines.append(f"- **{label}** (`{key}`): {scoring.QUESTIONS[key]}")
    lines += ["", "Rules:", "- Look at each card at phone size before scoring.",
              "- Score the card on its own, then compare; do not try to guess how the cards were made.",
              "- Write NA in the diagram columns only when a card has no flow or diagram.",
              "- Fill every other cell. Do not open the `reveal` folder until the sheet is complete.",
              "- Save the sheet as CSV, then run the analysis command with the sheet and the key.", ""]
    return "\n".join(lines)


def build_packet(folder: str, topics: Sequence[Topic], seed: int = 1) -> dict:
    """Write the packet and the key for every topic that has results for BOTH arms. Raises PacketError otherwise."""
    recs = load(folder)
    have = {r.topic_id for r in recs if r.arm == "A"} & {r.topic_id for r in recs if r.arm == "B"}
    chosen = [t for t in topics if t.id in have]
    if not chosen:
        raise PacketError("no topic has results for both arms yet")
    plan = assignment([t.id for t in chosen], seed)
    packet, reveal = os.path.join(folder, PACKET_DIR), os.path.join(folder, REVEAL_DIR)
    os.makedirs(packet, exist_ok=True)
    os.makedirs(reveal, exist_ok=True)
    for t in chosen:
        for side in scoring.SIDES:
            arm = plan[t.id][side]
            with open(os.path.join(packet, f"{t.id}_{side}.png"), "wb") as fh:
                fh.write(_neutral_png(_arm_png(folder, arm, t)))
    scoring.write_score_sheet(os.path.join(packet, "score_sheet.csv"), chosen)
    with open(os.path.join(packet, "RATER_INSTRUCTIONS.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(instructions_text())
    key = {"seed": seed, "assignment": plan,
           "arms": {"A": "rule-based deterministic engine", "B": "AI Creative Director (rule fallbacks included)"},
           "warning": "Do not open before the score sheet is complete."}
    with open(os.path.join(reveal, KEY_FILE), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(key, fh, indent=2, sort_keys=True)
        fh.write("\n")
    check_no_leak(packet)
    return {"topics": len(chosen), "packet": packet, "key": os.path.join(reveal, KEY_FILE)}


def check_no_leak(packet: str) -> None:
    """Raise PacketError if any packet file name, image metadata or text names a system."""
    for name in sorted(os.listdir(packet)):
        path = os.path.join(packet, name)
        if name.endswith(".png"):
            if not NEUTRAL_NAME.match(name):
                raise PacketError(f"non-neutral image name: {name}")
            with Image.open(path) as img:
                if img.info or img.mode != "RGB":
                    raise PacketError(f"image metadata present in {name}")
        elif name in ("score_sheet.csv", "RATER_INSTRUCTIONS.md"):
            with open(path, encoding="utf-8") as fh:
                text = fh.read().lower()
            hit = [w for w in LEAK_WORDS if w in text]
            if hit:
                raise PacketError(f"{name} contains {hit}")
        else:
            raise PacketError(f"unexpected file in the packet: {name}")
