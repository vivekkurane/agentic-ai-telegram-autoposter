"""Voiceover for reels: free Microsoft neural voices through edge-tts, with the time of every spoken word.

The word times drive the on-screen captions, so the highlighted word always matches what is being said.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

DEFAULT_VOICE = "en-US-AvaMultilingualNeural"  # chosen by ear from samples; expressive, less robotic
DEFAULT_RATE = "+0%"  # natural speed: a sped-up voice sounds synthetic
RETRIES = 3


@dataclass(frozen=True)
class Word:
    text: str
    start: float  # seconds from the start of this clip
    end: float


@dataclass(frozen=True)
class Clip:
    audio: bytes  # mp3
    words: list[Word]
    duration: float  # seconds, from the last word


class VoiceError(Exception):
    pass


async def _stream(text: str, voice: str, rate: str):
    import edge_tts

    audio = bytearray()
    events = []
    communicate = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    async for event in communicate.stream():
        if event["type"] == "audio":
            audio += event["data"]
        elif event["type"] == "WordBoundary":
            events.append((event["text"], event["offset"] / 1e7, (event["offset"] + event["duration"]) / 1e7))
    return bytes(audio), events


def _with_punctuation(spoken: list[tuple[str, float, float]], text: str) -> list[Word]:
    """Words as spoken, shown with the punctuation of the script when the two line up word for word."""
    tokens = text.split()
    if len(tokens) == len(spoken):
        return [Word(token, start, end) for token, (_, start, end) in zip(tokens, spoken)]
    return [Word(word, start, end) for word, start, end in spoken]


def synthesize(text: str, voice: str = DEFAULT_VOICE, rate: str = DEFAULT_RATE) -> Clip:
    """Speak `text`. Retries a few times; raises VoiceError if the service stays unreachable."""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        raise VoiceError("nothing to say")
    last: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            audio, events = asyncio.run(_stream(text, voice, rate))
            if audio and events:
                words = _with_punctuation(events, text)
                return Clip(audio, words, words[-1].end)
            last = VoiceError("the voice service returned no audio")
        except Exception as exc:
            last = exc
        log.warning("Voiceover attempt %d failed (%s)", attempt, type(last).__name__)
    raise VoiceError(f"voiceover failed: {last}")
