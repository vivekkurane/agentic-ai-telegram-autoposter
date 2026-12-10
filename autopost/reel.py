"""Make a voiced vertical reel (MP4) from a reel spec: voiceover, animated scenes, word-by-word captions.

Needs ffmpeg on the PATH. The spec comes from reelscript.py (or can be written by hand):
  {"handle", "title_lines", "intro", "items": [{"name", "owner", "description", "stars", "language", "license",
   "points", "command", "narration"}], "outro", "cta_title", "cta_sub"}
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

from . import reelrender as R
from .reelvoice import DEFAULT_RATE, DEFAULT_VOICE, Clip, Word, synthesize

log = logging.getLogger(__name__)

LEAD = 0.15  # silence before a scene's voice starts (kept short: dead air loses viewers)
TAIL = 0.25  # and after it


class ReelError(Exception):
    pass


def _item_min_seconds(item: dict) -> float:
    """Long enough for the card, number, points and typed command to finish animating."""
    beat_one = 2.2 if item.get("stars") is not None or item.get("takeaway") else 0.8
    return beat_one + 0.35 * len(item.get("points", [])) + (1.8 if item.get("command") else 0.8)


def plan(spec: dict, clips: list[Clip]) -> list[R.Scene]:
    """Lay the scenes out on a timeline from the voice clips (intro, one per item, outro)."""
    items = spec["items"]
    scenes: list[R.Scene] = []
    start = 0.0
    for index, clip in enumerate(clips):
        if index == 0:
            kind, data, minimum = "intro", {"title_lines": spec["title_lines"], "count": len(items), "sub": spec.get("sub", "")}, 2.0
        elif index <= len(items):
            kind, data, minimum = "item", items[index - 1], _item_min_seconds(items[index - 1])
        else:
            kind = "outro"
            data = {"cta_title": spec["cta_title"], "cta_sub": spec["cta_sub"], "handle": spec["handle"], "recap": [i["name"] for i in items]}
            minimum = 2.6
        duration = max(LEAD + clip.duration + TAIL, minimum)
        words = [Word(w.text, w.start + LEAD, w.end + LEAD) for w in clip.words]
        scenes.append(R.Scene(kind, start, duration, words, data, dark=(kind == "outro")))
        start += duration
    return scenes


def synthesize_all(spec: dict, voice: str, rate: str) -> list[Clip]:
    texts = [spec["intro"]] + [item["narration"] for item in spec["items"]] + [spec["outro"]]
    return [synthesize(text, voice, rate) for text in texts]


def _render(job: tuple[str, bool]) -> bytes:
    return R.render_frame(*job)


def build_reel(spec: dict, out_path: str, *, voice: str = DEFAULT_VOICE, rate: str = DEFAULT_RATE, clips: list[Clip] | None = None) -> dict:
    """Render the reel to `out_path`; returns {'seconds', 'frames'}. Raises ReelError on failure."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ReelError("ffmpeg is not installed")
    clips = clips or synthesize_all(spec, voice, rate)
    scenes = plan(spec, clips)
    labels = [item["name"] for item in spec["items"]]
    total = scenes[-1].start + scenes[-1].duration
    frames = int(total * R.FPS) + 1
    chunks = [R.caption_chunks(scene.words) for scene in scenes]

    with tempfile.TemporaryDirectory() as tmp:
        audio_inputs, delays = [], []
        for i, (clip, scene) in enumerate(zip(clips, scenes)):
            path = os.path.join(tmp, f"a{i}.mp3")
            with open(path, "wb") as handle:
                handle.write(clip.audio)
            audio_inputs += ["-i", path]
            delays.append(int(scene.start * 1000))
        graph = ";".join(f"[{i + 1}:a]adelay={d}|{d}[a{i}]" for i, d in enumerate(delays))
        mix = "".join(f"[a{i}]" for i in range(len(delays))) + f"amix=inputs={len(delays)}:normalize=0,apad[aout]"
        command = [
            ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{R.W}x{R.H}", "-r", str(R.FPS), "-i", "-",
            *audio_inputs, "-filter_complex", f"{graph};{mix}", "-map", "0:v", "-map", "[aout]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "21", "-preset", "veryfast", "-c:a", "aac", "-b:a", "160k",
            "-t", f"{total:.2f}", "-movflags", "+faststart", out_path,
        ]
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            def jobs():
                for frame in range(frames):
                    t = frame / R.FPS
                    index = max(i for i, s in enumerate(scenes) if s.start <= t)
                    scene = scenes[index]
                    item_index = index - 1 if scene.kind == "item" else None
                    yield R.frame_svg(scene, t - scene.start, labels, item_index, chunks[index]), scene.dark

            workers = max(1, min(os.cpu_count() or 1, 8))
            window = workers * 3  # frames rendered ahead of the encoder: keeps memory small
            with ProcessPoolExecutor(max_workers=workers) as pool:
                pending: deque = deque()
                for job in jobs():
                    pending.append(pool.submit(_render, job))
                    if len(pending) >= window:
                        proc.stdin.write(pending.popleft().result())
                while pending:
                    proc.stdin.write(pending.popleft().result())
            proc.stdin.close()
            error = proc.stderr.read().decode("utf-8", "replace")
            if proc.wait() != 0:
                raise ReelError(f"ffmpeg failed: {error[-300:]}")
        except BrokenPipeError:
            raise ReelError(f"ffmpeg stopped early: {proc.stderr.read().decode('utf-8', 'replace')[-300:]}")
        finally:
            if proc.poll() is None:
                proc.kill()
    return {"seconds": round(total, 1), "frames": frames}


def create(client, model: str, history: list[dict], handle: str, out_path: str, *, count: int = 3, voice: str = DEFAULT_VOICE, rate: str = DEFAULT_RATE) -> dict:
    """Write a script from the newest published posts and render it, with a cover image next to the video.

    Returns the spec plus 'seconds', 'path' and 'cover' (the PNG path, or '' if the cover could not be drawn).
    """
    from .reelscript import build_spec

    spec = build_spec(client, model, history, handle, count)
    info = build_reel(spec, out_path, voice=voice, rate=rate)
    return {**spec, **info, "path": out_path, "cover": save_cover(spec, out_path)}


def cover_path(video_path: str) -> str:
    return os.path.splitext(video_path)[0] + "-cover.png"


def save_cover(spec: dict, video_path: str) -> str:
    """Draw the cover next to the video. Best effort: a missing cover never costs the reel."""
    path = cover_path(video_path)
    try:
        with open(path, "wb") as handle:
            handle.write(R.cover_png(spec))
        return path
    except Exception as exc:
        log.warning("The reel cover could not be made (%s)", exc)
        return ""
