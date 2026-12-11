from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class Search:
    query: str
    domains: tuple[str, ...] = ()
    topic: str | None = None  # overrides the pillar's Tavily topic for this search


@dataclass(frozen=True)
class Pillar:
    key: str
    name: str
    angle: str
    searches: tuple[Search, ...]
    # Tavily topic: "news" supports a `days` filter, "general" supports `time_range`.
    topic: str
    # Recency windows (days) tried in order until enough fresh results are found.
    windows_days: tuple[int, ...]
    is_roundup: bool = False
    # A poll needs no web research: it is written from the week's published posts.
    is_poll: bool = False
    # Category line shown under the headline of every post of this pillar.
    label: str = ""
    # Cheat sheet, interview prep, study notes: swipeable albums of cards built from the channel's own lessons, no research.
    is_album: bool = False
    # Posts of this pillar also get a long-form notes page (a Telegraph article) linked from the caption.
    has_notes: bool = False
    # Curriculum posts (P1.2): the track ("learn" or "build") whose next lesson this pillar teaches.
    track: str = ""
    # The pillar that runs instead when the track has no eligible lesson.
    fallback: str = ""


PILLARS: dict[str, Pillar] = {
    "repos": Pillar(
        key="repos",
        name="Trending Open-Source AI Repos",
        label="🧰 Open-source tool",
        angle=(
            "Spotlight ONE trending open-source AI repository: an agent framework, MCP server, "
            "local-LLM tool, or developer utility. Explain the problem it solves, its key technical "
            "features, and how to get started. Give an install/usage command as the try_it ONLY if it "
            "appears verbatim in the research material. The link must be the repository's GitHub URL."
        ),
        searches=(
            Search("trending open-source AI agent framework MCP server GitHub repository", ("github.com",)),
            Search("new open-source local LLM tool or MCP server released on GitHub"),
        ),
        topic="general",
        windows_days=(3, 7, 14),
    ),
    "workflows": Pillar(
        key="workflows",
        name="Agentic Workflows & System Prompts",
        label="⚙️ Agent workflow",
        angle=(
            "Share ONE practical agentic-workflow insight: a multi-agent architecture (LangGraph, "
            "CrewAI, AutoGen, Claude tool-use), a copy-pasteable system prompt (put its key lines in the "
            "card's code block), or a concrete RAG / evaluation tip. The card points should read as steps "
            "a developer can follow. It must be specific enough to apply today."
        ),
        searches=(
            Search("multi-agent architecture LangGraph CrewAI AutoGen Claude tool use tutorial"),
            Search("agent system prompt best practices RAG evaluation tips for production"),
        ),
        topic="general",
        windows_days=(3, 7, 14),
    ),
    "research": Pillar(
        key="research",
        name="Deep-Dive Research & Model Breakdown",
        label="🔬 Research & models",
        has_notes=True,
        angle=(
            "Break down ONE new generative-AI model release, benchmark result, or notable ArXiv paper. "
            "The three bullets must be three practical takeaways for builders (what changed, how it "
            "compares, what to do with it). The card points explain the idea step by step in plain language."
        ),
        searches=(
            Search("new large language model release benchmarks"),
            Search("notable arXiv paper LLM agents reasoning", ("arxiv.org",), topic="general"),
        ),
        topic="news",
        windows_days=(3, 7, 14),
    ),
    "roundup": Pillar(
        key="roundup",
        name="Weekly Top 5 AI Breakthroughs",
        label="📅 Weekly roundup",
        angle=(
            "Write a scannable weekend digest of the TOP 5 Agentic / Gen AI drops of the past week, "
            "designed to be forwarded. Pick five distinct items (models, tools, repos, papers)."
        ),
        searches=(
            Search("top agentic AI and generative AI announcements this week"),
            Search("new LLM model release this week"),
            Search("open-source AI agent framework release this week"),
        ),
        topic="news",
        windows_days=(7, 14),
        is_roundup=True,
    ),
    "cheatsheet": Pillar(
        key="cheatsheet",
        name="Weekly Cheat Sheet",
        label="📚 Weekly cheat sheet",
        angle="A swipeable set of study cards that recaps what the week's posts taught.",
        searches=(),
        topic="general",
        windows_days=(),
        is_album=True,
    ),
    "interview": Pillar(
        key="interview",
        name="Interview Prep",
        label="🎯 Interview prep",
        angle="A swipeable set of interview questions with model answers, built from what the channel taught.",
        searches=(),
        topic="general",
        windows_days=(),
        is_album=True,
    ),
    "studynotes": Pillar(
        key="studynotes",
        name="Study Notes",
        label="📖 Study notes",
        angle="A swipeable set of study notes that goes deep on one theme from what the channel taught.",
        searches=(),
        topic="general",
        windows_days=(),
        is_album=True,
    ),
    "lesson": Pillar(
        key="lesson",
        name="LEARN lesson",
        label="📘 LEARN",
        angle="The next lesson of the LEARN track, from curriculum.json (selected by autopost/lessons.py).",
        searches=(),
        topic="general",
        windows_days=(),
        track="learn",
        fallback="workflows",
    ),
    "build": Pillar(
        key="build",
        name="BUILD step",
        label="🛠️ BUILD",
        angle="The next step of the BUILD track, from curriculum.json (selected by autopost/lessons.py).",
        searches=(),
        topic="general",
        windows_days=(),
        track="build",
        fallback="repos",
    ),
    "poll": Pillar(
        key="poll",
        name="Weekly Builder Poll",
        angle="A one-tap builder survey tied to the week's topics.",
        searches=(),
        topic="general",
        windows_days=(),
        is_poll=True,
    ),
}

SLOTS = ("am", "mid", "pm")
SLOT_LABEL = {"am": "10:00 AM", "mid": "2:00 PM", "pm": "7:00 PM"}  # IST, matches the workflow crons
SLOT_TIME = {"am": (10, 0), "mid": (14, 0), "pm": (19, 0)}  # IST (hour, minute) each slot is meant to post at
# Scheduled runs only post inside these hours (IST): a cron that GitHub starts in the night posts nothing.
POSTING_START = (9, 30)
POSTING_END = (23, 30)
# A run belongs to the slot whose window its IST hour falls in, so a late cron still lands in its own slot:
# before 12:00 = morning, 12:00-16:59 = midday, 17:00 onwards = evening.
MID_START_HOUR_IST = 12
PM_START_HOUR_IST = 17

# Monday=0 ... Sunday=6 -> (morning pillar, midday pillar, evening pillar); all different within a day.
SLOT_SCHEDULE = {
    0: ("repos", "research", "workflows"),
    1: ("workflows", "research", "interview"),
    2: ("research", "repos", "studynotes"),
    3: ("repos", "workflows", "interview"),
    4: ("workflows", "research", "studynotes"),
    5: ("roundup", "repos", "interview"),
    6: ("cheatsheet", "research", "poll"),
}


def to_ist(dt: datetime) -> datetime:
    return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)


def slot_for(dt: datetime) -> str:
    """Which daily slot a run belongs to, from IST time of day (robust to delayed crons)."""
    hour = to_ist(dt).hour
    if hour < MID_START_HOUR_IST:
        return "am"
    return "mid" if hour < PM_START_HOUR_IST else "pm"


def pillar_for(dt: datetime, slot: str = "am") -> Pillar:
    return PILLARS[SLOT_SCHEDULE[to_ist(dt).weekday()][SLOTS.index(slot)]]
