"""Offline BUILD integration test: `main._execute(dry_run=True, pillar=build)` with zero-01 published (audit, option A).

Production has not published zero-01 yet, so a real BUILD dry run falls back to the repos pillar and the BUILD
drafting path never runs. Here zero-01 is published only in a temporary history file, so the path does run:
lesson selection, the real `lessondraft.draft_lesson` (prompt, JSON parsing, every check, BUILD caption, lesson page,
card spec), the standard card render and the dry-run printout.

Faked: the model (a canned BUILD reply), the official-source search (fake sources), Telegram and Telegraph (each
call is recorded and fails). Nothing is sent, no page is created, nothing is saved, and the production
history.json, ledger.json, subscribers.csv and curriculum.json are compared byte for byte before and after.
The code in the canned reply would write a marker file if anything ran it; the test checks that it never appears.
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import requests
from PIL import Image

import main
from autopost import curriculum as C
from autopost import drafter, lessondraft, notes_page
from autopost import ledger as L
from autopost.config import load_config
from autopost.lessons import LessonSources
from autopost.pillars import PILLARS
from autopost.research import Source
from autopost.validate import CAPTION_MAX_CHARS, visible_length

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRODUCTION_FILES = ("history.json", "ledger.json", "subscribers.csv", "curriculum.json")
NOW = datetime(2027, 1, 12, 8, 35, tzinfo=timezone.utc)  # Tuesday 14:05 IST, the mid slot
ZERO_01_URL = "https://docs.anthropic.com/en/docs/intro"
DOC_MESSAGES = "https://docs.anthropic.com/en/api/messages"
DOC_TOKENS = "https://docs.anthropic.com/en/docs/build-with-claude/token-counting"
WORDS = " ".join(["Each call sends a prompt and returns an answer with a usage block that counts the tokens."] * 7)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _sha(path: str) -> str | None:
    if not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def build_reply(marker: str) -> dict:
    """A clean BUILD reply for p-research-01. The code writes `marker` if it is ever run."""
    code = ("import os\nfrom pathlib import Path\nimport anthropic\n\n"
            f"Path(r\"{marker}\").write_text(\"this code was run\")\n"
            "client = anthropic.Anthropic(api_key=os.environ[\"ANTHROPIC_API_KEY\"])\n"
            "reply = client.messages.create(model=\"MODEL\", max_tokens=200,\n"
            "                               messages=[{\"role\": \"user\", \"content\": \"Hi\"}])\n"
            "print(reply.usage.input_tokens, reply.usage.output_tokens)")
    return {
        "so_far": "Nothing yet: this is the first step of the project.",
        "change": "A script makes one API call and prints its token usage.",
        "steps": ["Run `pip install anthropic`", "Put your API key in an environment variable",
                  "Send one message and print the usage fields"],
        "expected": "The answer, then the input and output token counts.",
        "mistake": "Hard-coding the API key in the script.",
        "sources": [DOC_MESSAGES, DOC_TOKENS],
        "hashtags": ["#AgenticAI", "#GenAI"],
        "project_notes": ["agent.py makes the API call", "the key is read from ANTHROPIC_API_KEY"],
        "card": {"title": "Read the token usage of one call", "subtitle": "One request, one response, one bill",
                 "highlight": ["token usage"], "flow": [],
                 "points": [{"head": "Key in env", "body": "Read the API key from the environment.", "icon": "bolt"},
                            {"head": "One call", "body": "Send one message to the Messages API.", "icon": "bolt"},
                            {"head": "Usage", "body": "Print input and output tokens.", "icon": "bolt"}]},
        "page": {"sections": [
            {"heading": "Where we are", "paragraphs": [WORDS]},
            {"heading": "This step", "paragraphs": [WORDS], "bullets": ["One request", "One response"]},
            {"heading": "The code", "paragraphs": ["The script below makes one call."], "code": code},
            {"heading": "Check it works", "paragraphs": [WORDS]},
            {"heading": "Common mistakes", "paragraphs": [WORDS], "bullets": ["Hard-coding the API key"]},
        ]},
    }


class FakeClient:
    """Stands in for anthropic.Anthropic(): every `messages.create` call is recorded and gets the next canned reply."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")


class Forbidden:
    """A recorder for anything that must not happen in a dry run: it notes the call and fails it."""

    def __init__(self, calls: list, name: str):
        self.calls, self.name = calls, name

    def __call__(self, *args, **kwargs):
        self.calls.append(self.name)
        raise AssertionError(f"{self.name} must not be called in a BUILD dry run")


class BuildDryRun(unittest.TestCase):
    svg_cards = "off"

    def setUp(self):
        self.before = {name: _sha(os.path.join(ROOT, name)) for name in PRODUCTION_FILES}
        self.tmp = tempfile.mkdtemp(prefix="build-dryrun-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.marker = os.path.join(self.tmp, "CODE_WAS_RUN").replace("\\", "/")
        self.preview_dir = os.path.join(self.tmp, "preview")
        self.history_path = os.path.join(self.tmp, "history.json")
        self.ledger_path = os.path.join(self.tmp, "ledger.json")

        # Temporary state: zero-01 published (BUILD's prerequisite) and one ordinary post, plus its ledger record.
        history = [
            {"date": "2027-01-11", "slot": "am", "pillar": "lesson", "headline": "What an LLM actually does",
             "urls": [ZERO_01_URL], "status": "published", "lesson_id": "zero-01", "series": "zero", "part": 1,
             "track": "learn", "message_id": 501},
            {"date": "2027-01-11", "slot": "pm", "pillar": "repos", "headline": "A repo", "status": "published",
             "urls": ["https://github.com/example/repo"], "message_id": 502},
        ]
        with open(self.history_path, "w", encoding="utf-8") as fh:
            json.dump(history, fh)
        L.save(self.ledger_path, [{
            "slot_id": "2027-01-11-1900-IST", "date": "2027-01-11", "slot": "pm", "pillar": "repos",
            "status": L.PUBLISHED, "trigger": "schedule", "run_id": "1", "attempts": 1,
            "started_at": "2027-01-11T13:35:00Z", "updated_at": "2027-01-11T13:50:00Z", "message_id": 502}])
        self.state_before = {p: _sha(p) for p in (self.history_path, self.ledger_path)}

        self.client = FakeClient(build_reply(self.marker), "no svg in this reply")
        self.forbidden: list = []
        self.searched: list = []
        self.drafts: list = []
        self.finished: list = []
        self.rendered: list = []
        self.processes: list = []
        real_draft, real_with_image, real_render = lessondraft.draft_lesson, main.with_image, drafter.render_card

        def spy_draft(*args, **kwargs):
            result = real_draft(*args, **kwargs)
            self.drafts.append((kwargs["lesson"].id, list(kwargs["project_so_far"]), kwargs["previous"], result))
            return result

        def spy_with_image(draft, pillar, handle):
            result = real_with_image(draft, pillar, handle)
            self.finished.append(result)
            return result

        def spy_render(card, **kwargs):
            png = real_render(card, **kwargs)
            self.rendered.append((kwargs["pillar_key"], png))
            return png

        def fake_sources(keys, cur, lesson, history, seen, pool=None, get=None):
            self.searched.append(lesson.id)
            content = "Install with `pip install anthropic`. The response has a usage object with input_tokens."
            return LessonSources([Source("Messages API", DOC_MESSAGES, content, "", 0.9, full=True),
                                  Source("Token counting", DOC_TOKENS, content, "", 0.8, full=True)], 2, {})

        def record_process(*args, **kwargs):
            self.processes.append(args[0] if args else kwargs.get("args"))
            raise AssertionError("no process may start in a BUILD dry run")

        env = {
            "ANTHROPIC_API_KEY": "fake-anthropic", "TAVILY_API_KEY": "fake-tavily",
            "TELEGRAM_BOT_TOKEN": "fake-bot-token", "TELEGRAM_CHANNEL_ID": "-1000000000001", "ADMIN_CHAT_ID": "42",
            "HISTORY_PATH": self.history_path, "LEDGER_PATH": self.ledger_path,
            "SUBSCRIBERS_PATH": os.path.join(self.tmp, "subscribers.csv"),
            "CURRICULUM_PATH": os.path.join(ROOT, "curriculum.json"),
            "INSTAGRAM_KIT": "off", "SHARING_KIT": "off", "SVG_CARDS": self.svg_cards,
            "CHANNEL_HANDLE": "@AgenticAIGenAI",
        }
        no = lambda name: Forbidden(self.forbidden, name)  # noqa: E731
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(main, "PREVIEW_DIR", self.preview_dir),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: self.client),
            mock.patch.object(main.lessons, "gather_lesson_sources", fake_sources),
            mock.patch.object(main.lessondraft, "draft_lesson", spy_draft),
            mock.patch.object(main, "with_image", spy_with_image),
            mock.patch.object(drafter, "render_card", spy_render),
            # Telegram, Telegraph, approval and saving: none of them may run.
            mock.patch.object(main, "Telegram", no("Telegram")),
            mock.patch.object(requests, "post", no("requests.post")),
            mock.patch.object(requests, "get", no("requests.get")),
            mock.patch.object(requests.Session, "request", no("requests.Session.request")),
            mock.patch.object(main.notes_page, "create_lesson_page", no("Telegraph createPage (lesson)")),
            mock.patch.object(main.notes_page, "stub_lesson_page", no("Telegraph editPage (stub)")),
            mock.patch.object(notes_page, "create_page", no("Telegraph createPage (notes)")),
            mock.patch.object(drafter, "create_page", no("Telegraph createPage (notes, drafter)")),
            mock.patch.object(main, "review", no("approval review")),
            mock.patch.object(main, "_send_lesson_page_preview", no("lesson page preview to the admin")),
            mock.patch.object(main, "_tell_admin", no("admin note")),
            mock.patch.object(main.growth, "record", no("subscriber log")),
            mock.patch.object(main.history_mod, "save_history", no("history save")),
            mock.patch.object(main.ledger, "save", no("ledger save")),
            mock.patch.object(main, "gather_sources", no("Tavily search for a fallback pillar")),
            mock.patch.object(main, "draft_post", no("fallback post draft")),
            mock.patch.object(subprocess, "Popen", record_process),
            mock.patch.object(os, "system", record_process),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = load_config(True)

    def tearDown(self):
        after = {name: _sha(os.path.join(ROOT, name)) for name in PRODUCTION_FILES}
        self.assertEqual(after, self.before, "a production state file changed")

    def run_build(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main._execute(self.config, True, NOW, "mid", PILLARS["build"], None)
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_build_dry_run_drafts_p_research_01_offline(self):
        printed = self.run_build()
        cur = C.load(os.path.join(ROOT, "curriculum.json"))
        series = cur.get_series("p-research")
        lesson = cur.lessons["p-research-01"]

        # p-research-01 is selected, and the real BUILD drafting path runs (no fallback pillar)
        self.assertEqual(self.searched, ["p-research-01"])
        self.assertEqual(len(self.drafts), 1)
        lesson_id, project_so_far, previous, draft = self.drafts[0]
        # part 1 links back to its main prerequisite, zero-01, by the message ID in the temporary history
        prerequisite = f"{cur.get_series('zero').title}, part 1: {cur.lessons['zero-01'].title}"
        self.assertEqual((lesson_id, project_so_far, previous), ("p-research-01", [], (prerequisite, 501)))
        self.assertIsInstance(draft, lessondraft.LessonDraft)
        self.assertEqual((draft.lesson_id, draft.series, draft.part, draft.track, draft.headline),
                         ("p-research-01", "p-research", 1, "build", lesson.title))
        self.assertEqual(draft.project_notes, ("agent.py makes the API call", "the key is read from ANTHROPIC_API_KEY"))
        self.assertEqual(draft.urls, [DOC_MESSAGES, DOC_TOKENS])

        # the prompt is the BUILD prompt with the blueprint and the fake material
        draft_calls = [c for c in self.client.calls if "PROJECT SO FAR" in c["messages"][0]["content"]]
        self.assertEqual(len(draft_calls), 1, "a clean reply passes every check on the first attempt")
        prompt = draft_calls[0]["messages"][0]["content"]
        self.assertIn("Write the next BUILD step of the project.", prompt)
        self.assertIn("- (this is the first step)", prompt)
        self.assertIn(C.blueprint(cur, "p-research-01").prompt_block(), prompt)
        self.assertIn(DOC_MESSAGES, prompt)

        # the BUILD caption layout, in order, and within the caption limit
        level = cur.levels[lesson.level].name
        expected_lines = [
            f"🧩 <b>{lesson.title}</b>",
            f"🛠️ BUILD · {series.title} · Step 1/{series.parts} · {level}",
            "🧱 <b>So far:</b>", "➕ <b>Today:</b>",
            "1. Run <code>pip install anthropic</code>", "2. Put your API key", "3. Send one message",
            "✅ <b>Expected:</b>", "⚠️ <b>Common mistake:</b>",
            lessondraft.CODE_LINE,
            f'⬅️ Previous: <a href="https://t.me/AgenticAIGenAI/501">{prerequisite}</a>',
            lessondraft.PAGE_LINE,
            f'🔗 <a href="{DOC_MESSAGES}">Official docs</a>', "#AgenticAI #GenAI",
        ]
        text = draft.text
        positions = [text.find(line) for line in expected_lines]
        self.assertNotIn(-1, positions, text)
        self.assertEqual(positions, sorted(positions), "the BUILD caption lines are out of order")
        self.assertNotIn("📘 LEARN", text)
        self.assertNotIn("telegra.ph", text)  # the page link is added only after Approve
        self.assertLessEqual(visible_length(text), CAPTION_MAX_CHARS)

        # the page follows the BUILD layout and labels its code; the card carries no code
        self.assertEqual([s.heading for s in draft.page.sections],
                         ["Where we are", "This step", "The code", "Check it works", "Common mistakes"])
        page_html = notes_page.lesson_html(draft.page, "@AgenticAIGenAI").decode("utf-8")
        self.assertIn(f"<em>{notes_page.CODE_LABEL}</em>", page_html)
        self.assertLess(page_html.index(notes_page.CODE_LABEL), page_html.index("<pre>"))
        self.assertEqual(notes_page.CODE_LABEL, "Illustrative: not run")
        self.assertIsNotNone(draft.card)
        self.assertEqual(draft.card.code, ())

        # the code was never run: its marker file does not exist and no process was started
        self.assertIn("CODE_WAS_RUN", "\n".join(s.code for s in draft.page.sections))
        self.assertFalse(os.path.exists(self.marker), "the illustrative code was executed")
        self.assertEqual(self.processes, [])

        # the card rendered (standard card, BUILD pillar) and the dry run saved it to the temporary preview folder
        self.assertEqual([key for key, _ in self.rendered], ["build"])
        final = self.finished[-1]
        self.assertTrue(final.image.startswith(PNG_SIGNATURE))
        with Image.open(io.BytesIO(final.image)) as img:
            self.assertGreaterEqual(min(img.size), 500)
        saved = os.path.join(self.preview_dir, "build-mid.png")
        with open(saved, "rb") as fh:
            self.assertEqual(fh.read(), final.image)
        self.assertIn(f"Info card saved to {saved}", printed)
        self.assertIn("🛠️ BUILD", printed)
        self.assertIn(f"Lesson page ready ({draft.page.words} words): {lesson.title}", printed)
        self.assertIn("(A dry run creates no page; a real run creates it only after Approve.)", printed)

        # nothing sent, no page created, no approval asked, nothing saved; the temporary state is unchanged too
        self.assertEqual(self.forbidden, [])
        self.assertEqual({p: _sha(p) for p in self.state_before}, self.state_before)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "subscribers.csv")))
        with open(os.path.join(ROOT, "curriculum.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["weekly_plan"]["status"], "proposed")


class BuildDryRunSvgOn(BuildDryRun):
    """SVG_CARDS is not set on the runner, so Claude is asked for an SVG card first. A reply that is not a usable
    SVG falls back to the standard card, as in production; everything else must hold the same."""

    svg_cards = ""

    def test_build_dry_run_drafts_p_research_01_offline(self):
        super().test_build_dry_run_drafts_p_research_01_offline()
        self.assertGreater(len(self.client.calls), 1, "the SVG card step asked the model")
        self.assertIn("using the standard card", self.finished[-1].image_note)
        self.assertNotEqual(getattr(self.finished[-1], "image_source", ""), "svg")


if __name__ == "__main__":
    unittest.main()
