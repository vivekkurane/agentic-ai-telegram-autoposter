import json
import unittest
from types import SimpleNamespace
from unittest import mock

from autopost import reel, reelrender as R, reelscript as S
from autopost.reelvoice import Clip, Word, _with_punctuation

HISTORY = [
    {"date": "2026-12-08", "pillar": "research", "headline": "Old paper", "urls": [], "status": "published"},
    {"date": "2026-12-09", "pillar": "repos", "headline": "LLM Sandbox: Run AI Code Safely", "urls": ["https://github.com/vndee/llm-sandbox"],
     "status": "published", "notes": ["Isolated containers", "Works over MCP"], "try_it": "uvx llm-sandbox"},
    {"date": "2026-12-09", "pillar": "repos", "headline": "AgenticOS", "urls": ["https://github.com/vstorm-co/agenticos"],
     "status": "published", "notes": ["Shared chat and RAG"], "try_it": "Open the repo README, then add it as an MCP server."},
    {"date": "2026-12-09", "pillar": "workflows", "headline": "Evaluate agentic RAG", "urls": ["https://agnost.ai/blog/rag"],
     "status": "published", "notes": ["Retrieval, answers, agent steps"], "try_it": "Pull 20 questions"},
    {"date": "2026-12-09", "pillar": "repos", "headline": "Skipped", "urls": ["https://github.com/a/b"], "status": "skipped", "notes": ["x"]},
    {"date": "2026-12-09", "pillar": "studynotes", "headline": "Notes", "urls": ["https://github.com/c/d"], "status": "published", "notes": ["x"]},
]


def script(count=3, **override):
    data = {
        "title_lines": [f"{count} AI tools", "worth trying"],
        "intro": "Three tools every builder should try.",
        "items": [
            {"index": i, "name": f"Tool {i}", "description": f"Tool number {i} does something useful for you", "takeaway": "Remember this one idea", "points": ["Short point here"],
             "narration": "One. Tool. It does a useful thing for builders and it keeps your machine safe while you work today."}
            for i in range(1, count + 1)
        ],
        "outro": "Follow for a new AI tool or workflow every day.",
        "cta_title": "Follow for more", "cta_sub": "A new AI tool every day",
        "caption": "Three tools to try this week. Which one will you install first? #AI #LLM #OpenSource",
    }
    data.update(override)
    return data


def client(*replies):
    c = mock.Mock()
    c.messages.create.side_effect = [SimpleNamespace(content=[SimpleNamespace(type="text", text=r)]) for r in replies]
    return c


def gh(status=200, **fields):
    r = mock.Mock(status_code=status)
    r.json.return_value = {"name": "llm-sandbox", "owner": {"login": "vndee"}, "description": "Run code safely", "stargazers_count": 3240,
                           "language": "Python", "license": {"spdx_id": "MIT"}, **fields}
    return r


class EntryTests(unittest.TestCase):
    def test_newest_published_posts_with_facts_are_chosen(self):
        chosen = S.entries_from_history(HISTORY, 3)
        self.assertEqual([e["headline"] for e in chosen], ["AgenticOS", "LLM Sandbox: Run AI Code Safely", "Evaluate agentic RAG"])

    def test_tools_come_first_and_at_most_one_article_is_added(self):
        def post(name, pillar, url):
            return {"pillar": pillar, "headline": name, "urls": [url], "status": "published", "notes": ["n"]}

        history = [
            post("Tool A", "repos", "https://github.com/a/a"), post("Tool B", "repos", "https://github.com/b/b"),
            post("Article 1", "workflows", "https://x.com/1"), post("Article 2", "research", "https://x.com/2"),
        ]
        names = [e["headline"] for e in S.entries_from_history(history, 4)]
        self.assertEqual(names, ["Tool B", "Tool A", "Article 2"])  # newest tools first, then a single article
        tools_only = history[:2] + [post("Tool C", "repos", "https://github.com/c/c")]
        self.assertEqual(len(S.entries_from_history(tools_only + history[2:], 3)), 3)
        self.assertNotIn("Article 2", [e["headline"] for e in S.entries_from_history(tools_only + history[2:], 3)])

    def test_with_fewer_than_two_tools_articles_fill_the_reel(self):
        def post(name, pillar, url):
            return {"pillar": pillar, "headline": name, "urls": [url], "status": "published", "notes": ["n"]}

        history = [post("Article 1", "workflows", "https://x.com/1"), post("Article 2", "research", "https://x.com/2"), post("Tool", "repos", "https://github.com/a/a")]
        self.assertEqual(len(S.entries_from_history(history, 3)), 3)

    def test_study_notes_skipped_posts_and_posts_without_facts_are_left_out(self):
        headlines = [e["headline"] for e in S.entries_from_history(HISTORY, 10)]
        for left_out in ("Skipped", "Notes", "Old paper"):
            self.assertNotIn(left_out, headlines)

    def test_the_same_link_is_not_used_twice(self):
        doubled = HISTORY + [dict(HISTORY[1], headline="Again")]
        self.assertEqual(sum("llm-sandbox" in e["urls"][0] for e in S.entries_from_history(doubled, 10)), 1)


class RepoFactsTests(unittest.TestCase):
    def test_real_details_come_from_the_github_api(self):
        facts = S.fetch_repo_facts("https://github.com/vndee/llm-sandbox", mock.Mock(return_value=gh()))
        self.assertEqual((facts["owner"], facts["stars"], facts["language"], facts["license"]), ("vndee", 3240, "Python", "MIT"))

    def test_other_sites_errors_and_unknown_licences_give_safe_values(self):
        self.assertEqual(S.fetch_repo_facts("https://agnost.ai/blog", mock.Mock()), {})
        self.assertEqual(S.fetch_repo_facts("https://github.com/a/b", mock.Mock(return_value=gh(404))), {})
        import requests
        self.assertEqual(S.fetch_repo_facts("https://github.com/a/b", mock.Mock(side_effect=requests.ConnectionError())), {})
        self.assertEqual(S.fetch_repo_facts("https://github.com/a/b", mock.Mock(return_value=gh(license={"spdx_id": "NOASSERTION"})))["license"], "")


class CheckTests(unittest.TestCase):
    facts = "FACT 1: Sandbox runs code. Try it: uvx llm-sandbox"

    def test_a_good_script_passes(self):
        self.assertEqual(S.check(script(), 3, self.facts), [])

    def test_numbers_that_are_not_in_the_facts_are_rejected(self):
        bad = script(intro="These tools cut your costs by 73 percent.")
        self.assertTrue(any("73" in issue for issue in S.check(bad, 3, self.facts)))
        ok = script(intro="These tools ran 73 times in the facts.")
        self.assertEqual(S.check(ok, 3, self.facts + " 73"), [])

    def test_wrong_item_count_lengths_and_duplicates_are_reported(self):
        self.assertTrue(S.check(script(2), 3, self.facts))
        long = script()
        long["items"][0]["name"] = "x" * 40
        long["items"][1]["index"] = 1
        issues = " ".join(S.check(long, 3, self.facts))
        self.assertIn("name", issues)
        self.assertIn("exactly once", issues)

    def test_a_missing_or_numeric_takeaway_is_reported(self):
        missing = script()
        del missing["items"][0]["takeaway"]
        self.assertTrue(any("takeaway" in i for i in S.check(missing, 3, self.facts)))
        invented = script()
        invented["items"][0]["takeaway"] = "Saves 87 percent of time"
        self.assertTrue(any("87" in i for i in S.check(invented, 3, self.facts)))

    def test_the_title_must_fit(self):
        self.assertTrue(S.check(script(title_lines=["this title line is far too long"]), 3, self.facts))


class CommandTests(unittest.TestCase):
    def test_only_real_one_line_commands_are_shown(self):
        self.assertEqual(S._command("uvx llm-sandbox"), "uvx llm-sandbox")
        self.assertEqual(S._command("`pip install tool`"), "pip install tool")
        for text in ("Open the repo README, then add it", "", "uvx a\nuvx b", "uv " + "x" * 80):
            self.assertIsNone(S._command(text), text)


class WriteSpecTests(unittest.TestCase):
    def gathered(self):
        entries = S.entries_from_history(HISTORY, 3)
        return S.gather(entries, mock.Mock(side_effect=lambda url, **kw: gh() if "llm-sandbox" in url else gh(404)))

    def test_the_spec_takes_names_and_numbers_from_github_not_from_the_model(self):
        data = script()
        data["items"][0]["name"] = "Made up name"
        spec = S.write_spec(client(json.dumps(data)), "m", self.gathered(), "@handle")
        items = {i["url"]: i for i in spec["items"]}
        sandbox = items["https://github.com/vndee/llm-sandbox"]
        self.assertEqual((sandbox["name"], sandbox["owner"], sandbox["stars"], sandbox["license"], sandbox["command"]), ("llm-sandbox", "vndee", 3240, "MIT", "uvx llm-sandbox"))
        article = items["https://agnost.ai/blog/rag"]
        self.assertEqual((article["owner"], article["label"], article["stars"], article["command"]), ("agnost.ai", "Article", None, None))
        self.assertTrue(spec["caption"].endswith("Follow @handle for a new AI tool or workflow every day."))

    def test_one_retry_lists_the_problems_and_a_fixed_reply_is_used(self):
        bad = script(intro="Save 99 percent of your time with these three tools today.")
        c = client(json.dumps(bad), json.dumps(script()))
        spec = S.write_spec(c, "m", self.gathered(), "@h")
        self.assertEqual(c.messages.create.call_count, 2)
        self.assertIn("99", c.messages.create.call_args.kwargs["messages"][-1]["content"])
        self.assertEqual(len(spec["items"]), 3)

    def test_two_bad_replies_raise(self):
        with self.assertRaises(ValueError):
            S.write_spec(client("not json", "{}"), "m", self.gathered(), "@h")

    def test_too_few_posts_raise(self):
        with self.assertRaises(ValueError):
            S.build_spec(client(), "m", HISTORY[:2], "@h")

    def test_the_prompt_carries_only_the_real_facts(self):
        c = client(json.dumps(script()))
        S.write_spec(c, "m", self.gathered(), "@h")
        prompt = c.messages.create.call_args.kwargs["messages"][0]["content"]
        for text in ("FACT 1:", "Isolated containers", "uvx llm-sandbox", "Repository description: Run code safely"):
            self.assertIn(text, prompt)
        self.assertNotIn("3240", prompt)  # star counts are drawn by code, never written by the model


class TimelineTests(unittest.TestCase):
    def spec(self):
        item = {"name": "a", "description": "d", "points": ["p"], "command": None, "narration": "n"}
        return {"title_lines": ["x"], "items": [dict(item), dict(item, command="uvx a")], "cta_title": "t", "cta_sub": "s", "handle": "@h"}

    def test_scenes_follow_each_other_without_gaps_and_words_are_delayed_by_the_lead(self):
        clips = [Clip(b"", [Word("hi", 0.0, 0.3)], 1.0) for _ in range(4)]
        scenes = reel.plan(self.spec(), clips)
        self.assertEqual([s.kind for s in scenes], ["intro", "item", "item", "outro"])
        for before, after in zip(scenes, scenes[1:]):
            self.assertAlmostEqual(before.start + before.duration, after.start)
        self.assertAlmostEqual(scenes[0].words[0].start, reel.LEAD)
        self.assertTrue(scenes[-1].dark)
        self.assertGreater(scenes[2].duration, scenes[1].duration)  # a typed command needs more time


class RenderTests(unittest.TestCase):
    item = {"name": "llm-sandbox", "owner": "vndee", "description": "Run code safely in containers.", "stars": 3240, "language": "Python",
            "license": "MIT", "points": ["One", "Two"], "command": "uvx llm-sandbox"}

    def test_every_scene_draws_at_any_time(self):
        words = [Word("One.", 0.4, 0.8), Word("Sandbox", 0.9, 1.4)]
        scenes = [
            R.Scene("intro", 0, 5, words, {"title_lines": ["3 tools", "to try"], "count": 3, "sub": ""}),
            R.Scene("item", 5, 8, words, self.item),
            R.Scene("outro", 13, 6, words, {"cta_title": "Follow", "cta_sub": "daily", "handle": "@h", "recap": ["a", "b"]}, dark=True),
        ]
        for scene in scenes:
            for t in (0.0, 0.5, 2.0, scene.duration - 0.1):
                svg = R.frame_svg(scene, t, ["a", "b", "c"], 0 if scene.kind == "item" else None, R.caption_chunks(words))
                self.assertTrue(svg.startswith("<svg") and svg.endswith("</svg>"))
        raw = R.render_frame(R.frame_svg(scenes[1], 3.0, ["a", "b", "c"], 0, []), False)
        self.assertEqual(len(raw), R.W * R.H * 3)

    def test_a_card_without_stars_or_command_still_draws(self):
        item = dict(self.item, stars=None, command=None, license="", language="")
        scene = R.Scene("item", 0, 6, [], item)
        self.assertIn("llm-sandbox", R.frame_svg(scene, 3.0, ["a"], 0, []))

    def test_the_takeaway_fills_the_space_when_there_are_no_stars(self):
        item = dict(self.item, stars=None, command=None, takeaway="Cap loops at 5 steps")
        scene = R.Scene("item", 0, 6, [], item)
        svg = R.frame_svg(scene, 1.2, ["a"], 0, [])
        self.assertIn("Cap loops", svg)  # big text wraps, so the phrase is spread over lines
        self.assertIn("THE TAKEAWAY", svg)
        with_stars = R.frame_svg(R.Scene("item", 0, 6, [], dict(self.item, takeaway="Cap loops at 5 steps")), 1.2, ["a"], 0, [])
        self.assertNotIn("THE TAKEAWAY", with_stars)
        long = dict(item, takeaway="word " * 12)
        self.assertIn("THE TAKEAWAY", R.frame_svg(R.Scene("item", 0, 6, [], long), 1.2, ["a"], 0, []))

    def test_captions_grey_out_words_not_yet_spoken(self):
        words = [Word("Run", 0.0, 0.2), Word("code", 0.3, 0.5), Word("safely.", 0.6, 1.0)]
        chunks = R.caption_chunks(words)
        self.assertEqual(len(chunks), 1)
        svg = R.caption(R.LIGHT, chunks, 0.35)
        self.assertEqual(svg.count(R.LIGHT["spoken"]), 2)
        self.assertEqual(svg.count(R.LIGHT["unspoken"]), 1)
        self.assertEqual(R.caption(R.LIGHT, chunks, -1.0), "")

    def test_long_text_wraps_and_is_cut_with_an_ellipsis(self):
        lines = R.wrap("word " * 80, 31, 700, max_lines=2)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith("…"))

    def test_script_punctuation_is_kept_when_the_words_line_up(self):
        spoken = [("One", 0.0, 0.2), ("Sandbox", 0.3, 0.6)]
        self.assertEqual([w.text for w in _with_punctuation(spoken, "One. Sandbox!")], ["One.", "Sandbox!"])
        self.assertEqual([w.text for w in _with_punctuation(spoken, "One Sandbox runs")], ["One", "Sandbox"])


class SafeAreaTests(unittest.TestCase):
    """Instagram covers the top, the bottom and the right edge of a reel with its own interface."""

    worst = {"name": "a-rather-long-repository", "owner": "some-organisation", "description": "word " * 30, "stars": 123456, "language": "TypeScript",
             "license": "Apache-2.0", "takeaway": "Cap loops at 5 steps", "points": ["point " * 12, "point " * 12], "command": "uv tool install " + "x" * 50}

    def boxes(self, svg):
        import re

        rects = re.findall(r'<rect x="([-\d.]+)" y="([-\d.]+)" width="([-\d.]+)" height="([-\d.]+)" rx="\d+" fill="(#[0-9a-f]+)"', svg)
        out = [(float(x), float(y), float(x) + float(w), float(y) + float(h)) for x, y, w, h, fill in rects if fill != "#10131f"]  # not the shadows
        texts = [(float(x), float(y)) for x, y in re.findall(r'<text x="([-\d.]+)" y="([-\d.]+)"', svg)]
        return out, texts

    def check(self, svg):
        rects, texts = self.boxes(svg)
        self.assertTrue(rects and texts)
        for left, top, right, bottom in rects:
            self.assertGreaterEqual(top, R.SAFE_TOP)
            self.assertLessEqual(bottom, R.SAFE_BOTTOM)
            self.assertGreaterEqual(left, R.MARGIN - 45)
            self.assertLessEqual(right, R.W - R.MARGIN + 45)
        for _, y in texts:
            self.assertGreater(y, R.SAFE_TOP)
            self.assertLess(y, R.SAFE_BOTTOM)

    def test_every_scene_stays_inside_the_safe_area(self):
        words = [Word("Evaluate", 0.2, 0.6), Word("retrieval-augmented", 0.7, 1.2), Word("generation.", 1.3, 1.9)]
        chunks = R.caption_chunks(words)
        labels = ["a", "b", "c", "d", "e"]
        scenes = [
            R.Scene("intro", 0, 3, words, {"title_lines": ["5 open-source AI tools", "worth installing now"], "count": 5, "sub": ""}),
            R.Scene("item", 3, 8, words, self.worst),
            R.Scene("item", 3, 8, words, dict(self.worst, stars=None, takeaway="word " * 8)),
            R.Scene("outro", 11, 4, words, {"cta_title": "Send this to a builder!!", "cta_sub": "Follow for a new AI tool every day", "handle": "@agenticai.genai", "recap": labels}, dark=True),
        ]
        for scene in scenes:
            for t in (1.9, scene.duration - 0.05):
                self.check(R.frame_svg(scene, t, labels, 1 if scene.kind == "item" else None, chunks))

    def test_points_never_run_into_the_captions(self):
        scene = R.Scene("item", 0, 8, [], self.worst)
        rects, _ = self.boxes(R.frame_svg(scene, 7.9, ["a"], 0, []))
        self.assertLessEqual(max(bottom for _, _, _, bottom in rects), R.CAPTION_Y - 84)

    def test_the_big_number_gives_way_to_the_points(self):
        item = dict(self.worst, points=["One", "Two"], command="uvx tool")
        scene = R.Scene("item", 0, 7, [], item)
        switch = R.item_switch(item, 7)
        self.assertTrue(1.8 <= switch <= 7 - 2.5)
        early = R.frame_svg(scene, switch - 0.5, ["a"], 0, [])
        late = R.frame_svg(scene, 6.9, ["a"], 0, [])
        self.assertIn("GitHub stars", early)
        self.assertNotIn(">One<", early)
        self.assertNotIn("GitHub stars", late)
        self.assertIn(">One<", late)
        self.assertIn("uvx tool", late)

    def test_the_title_is_readable_on_the_first_frame(self):
        scene = R.Scene("intro", 0, 3, [], {"title_lines": ["3 AI tools", "worth trying"], "count": 3, "sub": ""})
        svg = R.frame_svg(scene, 0.0, ["a", "b", "c"], None, [])
        import re

        opacity = re.search(r'opacity="([\d.]+)"><text[^>]*>3 AI tools', svg)
        self.assertGreater(float(opacity.group(1)), 0.9)


class CoverTests(unittest.TestCase):
    spec = {"handle": "@agenticai.genai", "title_lines": ["5 open-source AI tools", "worth installing now"],
            "items": [{"name": n} for n in ("llm-sandbox", "agenticos", "a-rather-long-repository-name-here", "LMLocal", "localharness")]}

    def test_the_cover_shows_the_title_the_items_and_the_handle(self):
        svg = R.cover_svg(self.spec)
        for text in ("5 open-source AI tools", "worth installing now", "llm-sandbox", "localharness", "@agenticai.genai"):
            self.assertIn(text, svg)

    def test_everything_stays_in_the_part_the_profile_grid_shows(self):
        import re

        for spec in (self.spec, dict(self.spec, title_lines=["3 AI tools"], items=self.spec["items"][:2])):
            svg = R.cover_svg(spec)
            rects = re.findall(r'<rect x="([-\d.]+)" y="([-\d.]+)" width="([-\d.]+)" height="([-\d.]+)" rx="\d+" fill="(#[0-9a-f]+)"', svg)
            boxes = [(float(x), float(y), float(x) + float(w), float(y) + float(h)) for x, y, w, h, fill in rects if fill != "#10131f"]
            self.assertTrue(boxes)
            for left, top, right, bottom in boxes:
                self.assertGreaterEqual(top, R.COVER_TOP)
                self.assertLessEqual(bottom, R.COVER_BOTTOM)
                self.assertGreaterEqual(left, R.MARGIN)
                self.assertLessEqual(right, R.W - R.MARGIN)
            tops = sorted(top for _, top, _, _ in boxes)
            self.assertEqual(len(tops), len(set(tops)))  # no two boxes start on the same line: rows do not collide

    def test_a_long_name_is_cut_to_fit_its_row(self):
        self.assertNotIn("a-rather-long-repository-name-here", R.cover_svg(self.spec))
        cut = R.fit("a-rather-long-repository-name-here", 36, 300, bold=True)
        self.assertTrue(cut.endswith("…"))
        self.assertLessEqual(R.text_width(cut, 36, bold=True), 300)
        self.assertEqual(R.fit("short", 36, 300), "short")

    def test_the_cover_is_a_full_size_png(self):
        import io

        from PIL import Image

        png = R.cover_png(dict(self.spec, items=self.spec["items"][:3]))
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(Image.open(io.BytesIO(png)).size, (R.W, R.H))

    def test_the_cover_is_saved_next_to_the_video_and_a_failure_does_not_cost_the_reel(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "2026-12-10-reel.mp4")
            path = reel.save_cover(dict(self.spec, items=self.spec["items"][:3]), video)
            self.assertEqual(os.path.basename(path), "2026-12-10-reel-cover.png")
            self.assertTrue(os.path.getsize(path) > 1000)
            with mock.patch.object(R, "cover_png", side_effect=RuntimeError("boom")):
                self.assertEqual(reel.save_cover(self.spec, video), "")


class SendVideoTests(unittest.TestCase):
    def test_uploads_an_mp4_as_a_streamable_9x16_video(self):
        from autopost.publisher import Telegram

        with mock.patch.object(Telegram, "_call", return_value={"message_id": 9}) as call:
            self.assertEqual(Telegram("token").send_video("42", b"mp4", "reel.mp4", "<b>hi</b>"), 9)
        method, payload = call.call_args.args[:2]
        self.assertEqual(method, "sendVideo")
        self.assertEqual((payload["width"], payload["height"], payload["caption"]), (1080, 1920, "<b>hi</b>"))
        self.assertEqual(call.call_args.kwargs["files"], {"video": ("reel.mp4", b"mp4", "video/mp4")})


if __name__ == "__main__":
    unittest.main()
