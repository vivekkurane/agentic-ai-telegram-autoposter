import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from autopost.config import ConfigError, load_config
from autopost.history import HISTORY_LIMIT, load_history, save_history, seen_urls
from autopost.pillars import IST, PILLARS, SLOT_SCHEDULE, pillar_for, slot_for
from autopost.urls import normalize_url
from autopost.validate import clean_post, count_words, ensure_footer, validate_post, visible_length

HANDLE = "@AgenticAIGenAI"
REPO_URL = "https://github.com/acme/agents"

GOOD_POST = f"""🚀 <b>Acme Agents: a tiny MCP server framework</b>

Acme lets you expose any Python function as an MCP tool in five lines.
It ships with typed schemas and streaming out of the box.

• Decorator-based tool registration with auto-generated JSON schemas
• Runs over stdio or HTTP with one flag: <code>acme serve --http</code>
• Ships with a test client for CI

🔗 <a href="{REPO_URL}">Check it out here</a>

📲 Forward to an AI builder | Join {HANDLE}"""

REPOS = PILLARS["repos"]
ROUNDUP = PILLARS["roundup"]


class PillarTests(unittest.TestCase):
    def test_weekday_mapping(self):
        # 2026-12-07 is a Monday.
        expected = ["repos", "workflows", "research", "repos", "workflows", "roundup", "cheatsheet"]
        for offset, key in enumerate(expected):
            dt = datetime(2026, 12, 7 + offset, 10, 0, tzinfo=IST)
            self.assertEqual(pillar_for(dt).key, key, f"offset {offset}")

    def test_uses_ist_not_utc(self):
        # 20:00 UTC on Sunday is already Monday 01:30 in IST.
        dt = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(pillar_for(dt).key, "repos")

    def test_evening_slot_schedule(self):
        expected = ["workflows", "interview", "studynotes", "interview", "studynotes", "interview", "poll"]
        for offset, key in enumerate(expected):
            dt = datetime(2026, 12, 7 + offset, 19, 0, tzinfo=IST)
            self.assertEqual(pillar_for(dt, "pm").key, key, f"offset {offset}")

    def test_midday_slot_schedule(self):
        expected = ["research", "research", "repos", "workflows", "research", "repos", "research"]
        for offset, key in enumerate(expected):
            dt = datetime(2026, 12, 7 + offset, 14, 0, tzinfo=IST)
            self.assertEqual(pillar_for(dt, "mid").key, key, f"offset {offset}")

    def test_three_slots_use_three_different_pillars_every_day(self):
        for weekday, pillars in SLOT_SCHEDULE.items():
            self.assertEqual(len(pillars), 3)
            self.assertEqual(len(set(pillars)), 3, f"weekday {weekday}")
            if weekday in (5, 6):  # the weekend recap is a morning post only
                self.assertEqual(pillars[0], "roundup" if weekday == 5 else "cheatsheet")

    def test_researched_pillars_run_four_or_five_times_a_week(self):
        counts: dict[str, int] = {}
        for pillars in SLOT_SCHEDULE.values():
            for key in pillars:
                counts[key] = counts.get(key, 0) + 1
        self.assertEqual({k: counts[k] for k in ("repos", "workflows", "research")}, {"repos": 4, "workflows": 4, "research": 5})

    def test_slot_from_ist_time_of_day(self):
        self.assertEqual(slot_for(datetime(2026, 12, 7, 10, 0, tzinfo=IST)), "am")
        self.assertEqual(slot_for(datetime(2026, 12, 7, 11, 59, tzinfo=IST)), "am")
        self.assertEqual(slot_for(datetime(2026, 12, 7, 12, 0, tzinfo=IST)), "mid")
        self.assertEqual(slot_for(datetime(2026, 12, 7, 16, 59, tzinfo=IST)), "mid")
        self.assertEqual(slot_for(datetime(2026, 12, 7, 17, 0, tzinfo=IST)), "pm")
        # The workflow crons: 04:30 UTC = 10:00 IST, 08:30 UTC = 14:00 IST, 13:30 UTC = 19:00 IST.
        self.assertEqual(slot_for(datetime(2026, 12, 7, 4, 30, tzinfo=timezone.utc)), "am")
        self.assertEqual(slot_for(datetime(2026, 12, 7, 8, 30, tzinfo=timezone.utc)), "mid")
        self.assertEqual(slot_for(datetime(2026, 12, 7, 13, 30, tzinfo=timezone.utc)), "pm")


class ConfigTests(unittest.TestCase):
    KEYS = {"ANTHROPIC_API_KEY": "a", "TAVILY_API_KEY": "t", "TELEGRAM_BOT_TOKEN": "b", "TELEGRAM_CHANNEL_ID": "@c"}

    def load(self, extra=None, dry_run=False):
        with patch.dict(os.environ, {**self.KEYS, **(extra or {})}, clear=True):
            return load_config(dry_run)

    def test_approval_is_on_by_default_and_needs_admin_chat(self):
        with self.assertRaisesRegex(ConfigError, "ADMIN_CHAT_ID"):
            self.load()

    def test_approval_on_with_admin_chat(self):
        config = self.load({"ADMIN_CHAT_ID": " 42\n"})
        self.assertTrue(config.require_approval)
        self.assertEqual(config.admin_chat_id, "42")
        self.assertEqual(config.approval_timeout_min, 60)

    def test_backup_tavily_key_is_optional_and_deduplicated(self):
        base = {"ADMIN_CHAT_ID": "42"}
        self.assertEqual(self.load(base).tavily_api_keys, ("t",))
        self.assertEqual(self.load({**base, "TAVILY_API_KEY_2": " t2\n"}).tavily_api_keys, ("t", "t2"))
        self.assertEqual(self.load({**base, "TAVILY_API_KEY_2": "t"}).tavily_api_keys, ("t",))
        self.assertEqual(self.load({**base, "TAVILY_API_KEY_2": ""}).tavily_api_keys, ("t",))

    def test_approval_cannot_be_turned_off(self):  # AP1 (replaces test_approval_can_be_turned_off)
        for value in ("false", "0", "no", "off", " OFF\n"):
            with self.assertLogs("autopost.config", "WARNING") as logs:
                config = self.load({"REQUIRE_APPROVAL": value, "ADMIN_CHAT_ID": "42"})
            self.assertIs(config.require_approval, True)
            self.assertIn("REQUIRE_APPROVAL=false is ignored: every post needs admin approval", logs.output[0])

    def test_a_real_run_needs_the_admin_chat_even_with_approval_off(self):  # AP4
        with self.assertRaisesRegex(ConfigError, "ADMIN_CHAT_ID"):
            self.load({"REQUIRE_APPROVAL": "false"})

    def test_dry_run_needs_no_telegram_settings(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "a", "TAVILY_API_KEY": "t"}, clear=True):
            config = load_config(True)
        self.assertIsNone(config.telegram_bot_token)

    def test_bad_timeout_is_rejected(self):
        with self.assertRaisesRegex(ConfigError, "APPROVAL_TIMEOUT_MIN"):
            self.load({"ADMIN_CHAT_ID": "42", "APPROVAL_TIMEOUT_MIN": "soon"})


class UrlAndHistoryTests(unittest.TestCase):
    def test_normalize_url(self):
        a = normalize_url("https://www.GitHub.com/Acme/Agents/?utm_source=x#readme")
        b = normalize_url("http://github.com/acme/agents")
        self.assertEqual(a, b)

    def test_history_trims_to_limit_and_roundtrips(self):
        entries = [{"headline": f"h{i}", "urls": [f"https://example.com/{i}"]} for i in range(HISTORY_LIMIT + 10)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.json")
            save_history(path, entries)
            loaded = load_history(path)
        self.assertEqual(len(loaded), HISTORY_LIMIT)
        self.assertEqual(loaded[-1]["headline"], f"h{HISTORY_LIMIT + 9}")
        self.assertIn("example.com/59", seen_urls(loaded))

    def test_missing_history_is_empty(self):
        self.assertEqual(load_history(os.path.join(tempfile.gettempdir(), "no-such-history-file.json")), [])


class CleanPostTests(unittest.TestCase):
    def test_strips_fences_and_escapes_ampersand(self):
        raw = "```html\n🚀 <b>A &amp; B</b> R&D\n```"
        out = clean_post(raw, HANDLE)
        self.assertNotIn("```", out)
        self.assertIn("R&amp;D", out)
        self.assertIn("A &amp; B", out)  # existing entity untouched
        self.assertTrue(out.endswith(f"Join {HANDLE}"))

    def test_footer_is_idempotent(self):
        once = ensure_footer(GOOD_POST, HANDLE)
        self.assertEqual(ensure_footer(once, HANDLE), once)
        self.assertEqual(once.count("Forward to an AI builder"), 1)


class ValidateTests(unittest.TestCase):
    allowed = {normalize_url(REPO_URL)}

    def check(self, post, seen=None, pillar=REPOS):
        return validate_post(post, pillar, seen or set(), self.allowed)

    def test_good_post_has_no_hard_issues(self):
        result = self.check(GOOD_POST)
        self.assertEqual(result.hard, [])
        self.assertEqual(result.headline, "Acme Agents: a tiny MCP server framework")
        self.assertEqual(result.urls, [REPO_URL])

    def test_markdown_is_rejected(self):
        post = GOOD_POST.replace("<b>Acme Agents: a tiny MCP server framework</b>", "**Acme Agents**")
        self.assertTrue(any("Markdown" in i for i in self.check(post).hard))

    def test_unclosed_tag_is_rejected(self):
        post = GOOD_POST.replace("</code>", "")
        self.assertTrue(any("Unclosed" in i or "Unbalanced" in i for i in self.check(post).hard))

    def test_disallowed_tag_is_rejected(self):
        post = GOOD_POST.replace("<code>", "<span>").replace("</code>", "</span>")
        self.assertTrue(any("Disallowed" in i for i in self.check(post).hard))

    def test_raw_angle_bracket_is_rejected(self):
        post = GOOD_POST.replace("five lines", "five lines (< 10 chars)")
        self.assertTrue(any("raw '<'" in i for i in self.check(post).hard))

    def test_duplicate_url_is_rejected(self):
        result = self.check(GOOD_POST, seen={normalize_url(REPO_URL)})
        self.assertTrue(any("Already published" in i for i in result.hard))

    def test_unknown_url_is_rejected(self):
        post = GOOD_POST.replace(REPO_URL, "https://github.com/made/up")
        self.assertTrue(any("research material" in i for i in self.check(post).hard))

    def test_long_headline_is_a_soft_issue(self):
        long = "one two three four five six seven eight nine ten eleven twelve thirteen"
        post = GOOD_POST.replace("Acme Agents: a tiny MCP server framework", long)
        result = self.check(post)
        self.assertEqual(result.hard, [])
        self.assertTrue(any("Headline is 13 words" in i for i in result.soft))

    def test_channel_link_is_not_a_source_link(self):
        post = GOOD_POST.replace(f"Join {HANDLE}", 'Join <a href="https://t.me/AgenticAIGenAI">us</a>')
        self.assertEqual(self.check(post).urls, [REPO_URL])

    def test_wrong_length_is_a_soft_issue_only(self):
        short = f'🚀 <b>Tiny</b>\n\n• a\n• b\n• c\n\n🔗 <a href="{REPO_URL}">Check it out here</a>'
        long = GOOD_POST.replace("• Ships with a test client for CI", "• " + "a " * 125)  # many words, still under 1024 chars
        for post in (short, long):
            result = self.check(post)
            self.assertEqual(result.hard, [])
            self.assertTrue(any("words" in i for i in result.soft), post[:20])

    def test_caption_over_the_photo_limit_is_a_hard_issue(self):
        post = GOOD_POST.replace("• Ships with a test client for CI", "• " + "x" * 1000)
        self.assertTrue(any("1024" in i for i in self.check(post).hard))
        self.assertEqual(visible_length('<b>ab</b> <a href="https://x.y/long/url">cd</a> &amp;'), 7)

    def test_own_notes_page_link_is_not_a_source_link(self):
        post = GOOD_POST.replace("📲", '📖 <a href="https://telegra.ph/Notes-12-09">Read the full notes</a>\n\n📲')
        self.assertEqual(self.check(post).urls, [REPO_URL])
        self.assertEqual(self.check(post).hard, [])

    def test_roundup_needs_five_links(self):
        self.assertTrue(any("five items" in i for i in self.check(GOOD_POST, pillar=ROUNDUP).soft))

    def test_count_words_ignores_tags_and_symbols(self):
        self.assertEqual(count_words('• <b>Hello</b> <a href="https://x.y">world</a> 🔗'), 2)


if __name__ == "__main__":
    unittest.main()
