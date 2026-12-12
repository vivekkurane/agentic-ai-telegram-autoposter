"""Drafting LEARN lessons and BUILD steps (DR-*), the lesson page (PG5 token, code label) and the caption link.

The model is faked; nothing is sent and no code is run.
"""
import copy
import json
import os
import unittest
from types import SimpleNamespace

from autopost import curriculum as C
from autopost import lessondraft as LD
from autopost import notes_page as NP
from autopost.drafter import DraftError
from autopost.lessons import LessonSources
from autopost.research import Source
from autopost.validate import CAPTION_MAX_CHARS, visible_length

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CUR = C.load(os.path.join(ROOT, "curriculum.json"))
DOC = "https://docs.anthropic.com/en/docs/intro"
DOC2 = "https://docs.anthropic.com/en/docs/build-with-claude/tool-use"
WORDS = " ".join(["Agents call tools in a loop and check each result before the next step."] * 8)  # 112 words


def material(*urls, reusable=None, content="Install with `pip install anthropic` then call the API."):
    urls = urls or (DOC, DOC2)
    return LessonSources([Source(f"Page {n}", u, content, "", 0.9, full=True) for n, u in enumerate(urls, 1)],
                         len(urls), reusable or {})


def page(code="client = Anthropic()\nprint(client)"):
    return {"sections": [
        {"heading": "The problem", "paragraphs": [WORDS], "bullets": []},
        {"heading": "How it works", "paragraphs": [WORDS], "bullets": ["First idea", "Second idea"]},
        {"heading": "Worked example", "paragraphs": [WORDS], "code": code},
        {"heading": "Common mistakes", "paragraphs": [WORDS], "bullets": ["Forgetting the loop"]},
        {"heading": "Exercise", "paragraphs": ["Run the loop once and read the tool result."]},
    ]}


CARD = {"title": "Tools in a loop", "subtitle": "How an agent acts", "highlight": ["loop"], "flow": [],
        "points": [{"head": "Plan", "body": "Pick the next step.", "icon": "bolt"},
                   {"head": "Act", "body": "Call one tool.", "icon": "bolt"},
                   {"head": "Check", "body": "Read the result.", "icon": "bolt"}],
        "code": ["client = Anthropic()"]}


def learn_reply(**changes):
    data = {"title": "A TITLE THE MODEL INVENTED", "series": "wrong", "part": 9,
            "bullets": ["What an agent loop is", "How tools are called", "When the loop stops"],
            "exercise": "Run one loop and see the tool result printed.", "sources": [DOC],
            "hashtags": ["#AgenticAI", "#GenAI"], "card": copy.deepcopy(CARD), "page": page()}
    data.update(changes)
    return data


def build_reply(**changes):
    data = {"so_far": "The agent answers one question.", "change": "It now saves notes.",
            "steps": ["Add a notes file", "Run `pip install anthropic`"], "expected": "A notes file appears.",
            "mistake": "Writing notes outside the project folder.", "sources": [DOC],
            "hashtags": ["#AgenticAI", "#GenAI"], "project_notes": ["notes.md holds the notes", "agent.py is the entry"],
            "card": copy.deepcopy(CARD), "page": page()}
    data.update(changes)
    return data


class FakeClient:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")


def draft(lesson_id, *replies, mat=None, seen=(), previous=None, project=()):
    client = FakeClient(*replies)
    result = LD.draft_lesson(client, model="m", handle="@AgenticAIGenAI", cur=CUR, lesson=CUR.lessons[lesson_id],
                             material=mat or material(), seen=set(seen), previous=previous, project_so_far=list(project))
    return client, result


class DraftingDR(unittest.TestCase):
    def test_prompt_holds_the_blueprint_and_the_material(self):
        client, _ = draft("zero-02", learn_reply())
        prompt = client.calls[0]["messages"][0]["content"]
        self.assertIn(C.blueprint(CUR, "zero-02").prompt_block(), prompt)
        self.assertIn(DOC, prompt)
        self.assertIn("Write a LEARN lesson.", prompt)
        self.assertEqual(len(client.calls), 1)  # a clean reply needs no second attempt

    def test_title_series_part_and_level_come_from_code(self):
        _, d = draft("zero-02", learn_reply())
        lesson = CUR.lessons["zero-02"]
        series = CUR.get_series("zero")
        self.assertIn(f"<b>{lesson.title}</b>", d.text)
        self.assertIn(f"📘 LEARN · {series.title} · Part 2/{series.parts} · {CUR.levels[lesson.level].name}", d.text)
        self.assertNotIn("A TITLE THE MODEL INVENTED", d.text)
        self.assertEqual((d.lesson_id, d.series, d.part, d.track, d.headline), ("zero-02", "zero", 2, "learn", lesson.title))
        self.assertEqual(d.page.title, lesson.title)
        self.assertEqual(d.page.sources, (DOC,))

    def test_off_domain_link_is_hard(self):
        bad = learn_reply(sources=["https://example.com/post"])
        with self.assertRaises(DraftError) as ctx:
            draft("zero-02", bad, mat=material(DOC, "https://example.com/post"))
        self.assertIn("not on this lesson's official domains", str(ctx.exception))

    def test_link_not_in_the_material_is_hard(self):
        with self.assertRaises(DraftError) as ctx:
            draft("zero-02", learn_reply(sources=["https://docs.anthropic.com/not-given"]))
        self.assertIn("Link not found in the material", str(ctx.exception))

    def test_a_link_on_the_page_is_checked_too(self):
        p = page()
        p["sections"][0]["paragraphs"] = [WORDS + " See https://example.com/x for more."]
        with self.assertRaises(DraftError) as ctx:
            draft("zero-02", learn_reply(page=p))
        self.assertIn("Link not allowed", str(ctx.exception))

    def test_already_published_is_hard_unless_the_narrow_reuse_allows_it(self):
        with self.assertRaises(DraftError) as ctx:
            draft("zero-02", learn_reply(), seen={"docs.anthropic.com/en/docs/intro"})
        self.assertIn("Already published", str(ctx.exception))
        key = "docs.anthropic.com/en/docs/intro"
        mat = LessonSources(material(DOC).sources, 0, {key: "zero-01"})
        _, d = draft("zero-02", learn_reply(), mat=mat, seen={key})
        self.assertEqual((d.reused_urls, d.reused_from), ((DOC,), "zero-01"))

    def test_a_reuse_must_come_with_the_unseen_page_when_one_was_found(self):
        key = "docs.anthropic.com/en/docs/intro"
        mat = LessonSources(material(DOC, DOC2).sources, 1, {key: "zero-01"})
        with self.assertRaises(DraftError) as ctx:
            draft("zero-02", learn_reply(), mat=mat, seen={key})
        self.assertIn("Also cite the new official page", str(ctx.exception))
        _, d = draft("zero-02", learn_reply(sources=[DOC2, DOC]), mat=mat, seen={key})
        self.assertEqual(d.urls, [DOC2, DOC])

    def test_a_command_not_in_the_material_is_soft(self):
        reply = learn_reply(bullets=["Run `pip install not-a-real-package`", "b", "c"])
        client, d = draft("zero-02", reply)
        self.assertEqual(len(client.calls), 3)  # retried, then published with the style issue (soft)
        self.assertIn("is not in the material", client.calls[1]["messages"][-1]["content"])
        self.assertIn("not-a-real-package", d.text)

    def test_caption_fits_1024_with_the_page_line_reserved(self):
        _, d = draft("zero-02", learn_reply())
        self.assertIn(LD.PAGE_LINE, d.text)
        self.assertLessEqual(visible_length(d.text), CAPTION_MAX_CHARS)
        linked = LD.add_page_link(d.text, "https://telegra.ph/x-01-01")
        self.assertEqual(visible_length(linked), visible_length(d.text))  # same visible text before and after
        long = learn_reply(bullets=["word " * 120] * 3)
        with self.assertRaises(DraftError) as ctx:
            draft("zero-02", long)
        self.assertIn("characters with the lesson-page line", str(ctx.exception))

    def test_build_has_the_illustrative_line_and_passes_project_notes_on(self):
        client, d = draft("p-research-02", build_reply(), project=["Step 1: agent.py answers one question"])
        prompt = client.calls[0]["messages"][0]["content"]
        self.assertIn("PROJECT SO FAR", prompt)
        self.assertIn("- Step 1: agent.py answers one question", prompt)
        self.assertIn(LD.CODE_LINE, d.text)
        self.assertIn("🛠️ BUILD", d.text)
        self.assertEqual(d.project_notes, ("notes.md holds the notes", "agent.py is the entry"))
        self.assertEqual(d.track, "build")
        first = LD.build_user_prompt(CUR, CUR.lessons["p-research-01"], material(), [])
        self.assertIn("- (this is the first step)", first)

    def test_a_missing_build_field_is_hard(self):
        with self.assertRaises(DraftError) as ctx:
            draft("p-research-02", build_reply(expected=""))
        self.assertIn("'expected' is missing", str(ctx.exception))

    def test_the_card_never_carries_code_and_the_page_labels_it(self):
        _, d = draft("zero-02", learn_reply())
        self.assertIsNotNone(d.card)
        self.assertEqual(d.card.code, ())
        html = NP.lesson_html(d.page, "@AgenticAIGenAI").decode("utf-8")
        self.assertIn(f"<em>{NP.CODE_LABEL}</em>", html)
        self.assertLess(html.index(NP.CODE_LABEL), html.index("<pre>"))
        self.assertIn(DOC, html)

    def test_the_previous_lesson_link(self):
        _, d = draft("zero-02", learn_reply(), previous=("Part 1: Intro", 41))
        self.assertIn('<a href="https://t.me/AgenticAIGenAI/41">Part 1: Intro</a>', d.text)

    def test_unusable_replies_fail_after_three_attempts(self):
        client = FakeClient("not json")
        with self.assertRaises(DraftError):
            LD.draft_lesson(client, model="m", handle="@AgenticAIGenAI", cur=CUR, lesson=CUR.lessons["zero-02"],
                            material=material(), seen=set(), previous=None, project_so_far=[])
        self.assertEqual(len(client.calls), 3)


class Post:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, data=None, timeout=None, **kwargs):
        self.calls.append((url, dict(data or {})))
        answer = self.answers.pop(0)
        return SimpleNamespace(status_code=200, json=lambda: answer, raise_for_status=lambda: None)


class TelegraphPage(unittest.TestCase):
    def setUp(self):
        _, d = draft("zero-02", learn_reply())
        self.page = d.page

    def test_create_then_stub_and_the_token_is_never_shown(self):
        post = Post({"ok": True, "result": {"access_token": "SECRET-TOKEN"}},
                    {"ok": True, "result": {"url": "https://telegra.ph/L-01", "path": "L-01"}},
                    {"ok": True, "result": {"path": "L-01"}})
        created = NP.create_lesson_page(self.page, handle="@AgenticAIGenAI", post=post)
        self.assertEqual((created.url, created.path), ("https://telegra.ph/L-01", "L-01"))
        self.assertNotIn("SECRET-TOKEN", repr(created))  # PG5
        NP.stub_lesson_page(created, "Title", post=post)
        method, data = post.calls[-1]
        self.assertTrue(method.endswith("/editPage"))
        self.assertEqual(json.loads(data["content"]), [{"tag": "p", "children": [NP.STUB_TEXT]}])
        self.assertEqual(NP.STUB_TEXT, "This lesson was not published.")


if __name__ == "__main__":
    unittest.main()
