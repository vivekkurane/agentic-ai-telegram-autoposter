import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from autopost.affiliates import (
    Affiliate,
    affiliate_line,
    choose,
    insert_line,
    load_affiliates,
    matches,
    with_affiliate,
)
from autopost.drafter import Draft
from autopost.pillars import PILLARS

NOW = datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)  # 14:00 IST on 10 December
CADDY = Affiliate("Railway", "https://railway.app/?ref=abc&x=1", "Deploy your agent in minutes", ("deploy", "hosting"))
OTHER = Affiliate("Vercel", "https://vercel.com/?ref=z", "Host the demo UI", ("frontend", "deploy"), ("repos",))
CAPTION = (
    '🚀 <b>Deploy agents with one command</b>\n🧰 Open-source tool\n\nIt helps you deploy agents.\n\n'
    '• one\n• two\n• three\n\n🔗 <a href="https://github.com/a/b">Check it out here</a>\n\n#AI #Agents\n\n📲 Forward to an AI builder | Join @x'
)
DRAFT = Draft(CAPTION, "Deploy agents with one command", ["https://github.com/a/b"], notes=("Deploys in seconds",))
REPOS, ROUNDUP = PILLARS["repos"], PILLARS["roundup"]


def used(day, name, status="published"):
    return {"date": f"2026-12-{day:02d}", "headline": "x", "status": status, "affiliate": name}


class LoadTests(unittest.TestCase):
    def load(self, content):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "affiliates.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content if isinstance(content, str) else json.dumps(content))
            return load_affiliates(path)

    GOOD = {"name": "Railway", "url": "https://railway.app/?ref=abc", "blurb": "Deploy fast", "keywords": ["Deploy", " hosting "]}

    def test_good_entry(self):
        (a,) = self.load([self.GOOD | {"pillars": ["repos"]}])
        self.assertEqual((a.name, a.keywords, a.pillars), ("Railway", ("deploy", "hosting"), ("repos",)))

    def test_missing_or_empty_file_means_no_affiliates(self):
        self.assertEqual(load_affiliates("no/such/file.json"), [])
        self.assertEqual(self.load("[]"), [])

    def test_broken_file_is_not_fatal(self):
        self.assertEqual(self.load("{not json"), [])
        self.assertEqual(self.load('{"a": 1}'), [])

    def test_bad_entries_are_skipped_and_good_ones_kept(self):
        bad = [
            "text", {}, self.GOOD | {"url": "http://insecure.example"}, self.GOOD | {"url": "railway.app"},
            self.GOOD | {"blurb": "b" * 91}, self.GOOD | {"keywords": []}, self.GOOD | {"keywords": "deploy"},
            self.GOOD | {"name": " "}, self.GOOD | {"pillars": "repos"},
        ]
        self.assertEqual([a.name for a in self.load(bad + [self.GOOD])], ["Railway"])


class MatchTests(unittest.TestCase):
    def test_whole_words_only(self):
        self.assertTrue(matches(CADDY, "how to deploy it"))
        self.assertTrue(matches(CADDY, "cheap hosting."))
        self.assertFalse(matches(CADDY, "undeployed things, deployment tips"))
        self.assertTrue(matches(Affiliate("n", "https://x.y", "b", ("c++",)), "learn c++ today"))


class ChooseTests(unittest.TestCase):
    def test_a_matching_affiliate_is_chosen(self):
        self.assertEqual(choose([CADDY], DRAFT, REPOS, [], NOW), CADDY)

    def test_no_match_no_link(self):
        unrelated = Draft("text about databases", "Databases", [])
        self.assertIsNone(choose([CADDY], unrelated, REPOS, [], NOW))

    def test_pillar_filter(self):
        self.assertIsNone(choose([OTHER], DRAFT, PILLARS["workflows"], [], NOW))
        self.assertEqual(choose([OTHER], DRAFT, REPOS, [], NOW), OTHER)

    def test_one_link_a_day(self):
        self.assertIsNone(choose([CADDY], DRAFT, REPOS, [used(10, "Other thing")], NOW))

    def test_cooldown_for_the_same_link(self):
        self.assertIsNone(choose([CADDY], DRAFT, REPOS, [used(8, "Railway")], NOW))  # 2 days ago
        self.assertEqual(choose([CADDY], DRAFT, REPOS, [used(7, "Railway")], NOW), CADDY)  # 3 days ago

    def test_skipped_posts_do_not_count_as_used(self):
        self.assertEqual(choose([CADDY], DRAFT, REPOS, [used(10, "Railway", "skipped")], NOW), CADDY)

    def test_matching_links_take_turns(self):
        history = [used(1, "Railway"), used(2, "Vercel")]
        self.assertEqual(choose([CADDY, OTHER], DRAFT, REPOS, history, NOW), CADDY)
        history = [used(2, "Railway"), used(1, "Vercel")]
        self.assertEqual(choose([CADDY, OTHER], DRAFT, REPOS, history, NOW), OTHER)

    def test_regenerate_extras_without_a_status_are_harmless(self):
        extras = [{"headline": "rejected", "urls": [], "pillar": "repos"}]
        self.assertEqual(choose([CADDY], DRAFT, REPOS, extras, NOW), CADDY)


class CaptionTests(unittest.TestCase):
    def test_line_is_escaped_and_labelled(self):
        line = affiliate_line(CADDY)
        self.assertEqual(
            line,
            '🤝 Deploy your agent in minutes: <a href="https://railway.app/?ref=abc&amp;x=1">Railway</a> <i>(affiliate link)</i>',
        )

    def test_line_goes_under_the_source_link(self):
        result = insert_line(CAPTION, "LINE")
        self.assertIn("Check it out here</a>\nLINE\n\n#AI", result)
        self.assertEqual(insert_line("no links here", "LINE"), "no links here")

    def test_with_affiliate_adds_the_line_and_records_the_name(self):
        result = with_affiliate(DRAFT, [CADDY], REPOS, [], NOW)
        self.assertIn("(affiliate link)", result.text)
        self.assertEqual(result.affiliate, "Railway")
        self.assertEqual(result.urls, DRAFT.urls)  # the affiliate URL is not recorded as a source

    def test_roundups_and_empty_lists_are_left_alone(self):
        self.assertIs(with_affiliate(DRAFT, [CADDY], ROUNDUP, [], NOW), DRAFT)
        self.assertIs(with_affiliate(DRAFT, [], REPOS, [], NOW), DRAFT)

    def test_a_caption_with_no_room_is_left_alone(self):
        full = Draft(CAPTION.replace("• one", "• " + "x" * 900), DRAFT.headline, [], notes=DRAFT.notes)
        self.assertIs(with_affiliate(full, [CADDY], REPOS, [], NOW), full)


if __name__ == "__main__":
    unittest.main()
