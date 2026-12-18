"""Output profiles: canvas size, safe margins, footer band and minimum text sizes for each place a design is shown."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    width: int
    height: int
    margin: int  # text and icons stay at least this far from every edge
    footer: int  # height of the footer band above the bottom margin
    min_text: int  # no text smaller than this (px)
    min_body: int  # body copy (point bodies, subtitles) no smaller than this
    min_code: int  # code lines (monospace, never wrapped) no smaller than this
    min_diagram: int  # labels inside diagrams (flow strip, flow loop) no smaller than this
    max_frames: int

    @property
    def safe(self) -> tuple[int, int, int, int]:
        """(left, top, right, bottom) of the area text and icons must stay inside."""
        return self.margin, self.margin, self.width - self.margin, self.height - self.margin

    @property
    def content_bottom(self) -> int:
        """Lowest y the post's content may reach; the footer lives below it."""
        return self.height - self.margin - self.footer


# The Telegram post card, the same size and margins as card.py's (4:5, as Telegram shows photos best).
TG_CARD = Profile("tg_card", 1080, 1350, margin=72, footer=96, min_text=20, min_body=26, min_code=22, min_diagram=24, max_frames=1)

PROFILES = {TG_CARD.name: TG_CARD}
