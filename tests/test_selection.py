import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import requests

from autopost import drafter, selection
from autopost.pillars import PILLARS
from autopost.research import KeyPool, Source

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
PILLAR = PILLARS["repos"]
README = "# Tool\n\n" + "It does a useful thing with agents. " * 20 + "\n\n```\npip install tool\n```\n"


def sources(n=6):
    return [Source(f"Title {i}", f"https://github.com/acme/tool{i}", f"snippet {i}", "", 1.0 - i / 10) for i in range(1, n + 1)]


def client(reply):
    c = mock.Mock()
    if isinstance(reply, Exception):
        c.messages.create.side_effect = reply
    else:
        c.messages.create.return_value = SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)])
    return c


def http(status=200, text=README):
    r = mock.Mock()
    r.status_code, r.text = status, text
    return r


class ReadmeTests(unittest.TestCase):
    def test_github_repo_urls_are_recognised(self):
        self.assertEqual(selection._github_repo("https://github.com/acme/tool"), ("acme", "tool"))
        self.assertEqual(selection._github_repo("https://github.com/acme/tool/tree/main/docs"), ("acme", "tool"))
        self.assertEqual(selection._github_repo("https://github.com/acme/tool.git"), ("acme", "tool"))
        for url in ("https://example.com/acme/tool", "https://github.com/acme", "https://github.com/orgs/acme/people"):
            self.assertIsNone(selection._github_repo(url), url)

    def test_readme_noise_is_removed(self):
        raw = "<!-- hidden -->\n![badge](x.svg)\n[![ci](a)](b)\n<p align=\"center\">\n# Title\n\n\n\nBody text\n"
        self.assertEqual(selection._clean_readme(raw), "# Title\n\nBody text")

    def test_fetches_the_raw_readme_and_tries_other_names(self):
        get = mock.Mock(side_effect=[http(404, ""), http(200, README)])
        text = selection.fetch_readme("https://github.com/acme/tool", get)
        self.assertIn("pip install tool", text)
        self.assertIn("raw.githubusercontent.com/acme/tool/HEAD/README.md", get.call_args_list[0].args[0])
        self.assertEqual(get.call_count, 2)

    def test_network_trouble_or_other_sites_give_nothing(self):
        self.assertEqual(selection.fetch_readme("https://github.com/acme/tool", mock.Mock(side_effect=requests.ConnectionError())), "")
        self.assertEqual(selection.fetch_readme("https://arxiv.org/abs/1", mock.Mock()), "")

    def test_other_pages_are_read_through_tavily_extract(self):
        pool = mock.Mock()
        pool.extract.return_value = {"results": [{"url": "u", "raw_content": "Full article text.\n\n\n\nMore."}]}
        self.assertEqual(selection.fetch_text(pool, "https://arxiv.org/abs/1", mock.Mock()), "Full article text.\n\nMore.")
        pool.extract.side_effect = RuntimeError("quota")
        self.assertEqual(selection.fetch_text(pool, "https://arxiv.org/abs/1", mock.Mock()), "")
        self.assertEqual(selection.fetch_text(None, "https://arxiv.org/abs/1", mock.Mock()), "")


class RankTests(unittest.TestCase):
    def test_the_models_order_is_used_and_gaps_are_filled(self):
        self.assertEqual(selection.rank(client('{"order": [3, 1]}'), "m", PILLAR, sources(4)), [2, 0, 1, 3])

    def test_bad_numbers_and_duplicates_are_ignored(self):
        order = selection.rank(client('{"order": [9, 2, 2, "x", 0, 4]}'), "m", PILLAR, sources(4))
        self.assertEqual(order, [1, 3, 0, 2])

    def test_any_failure_keeps_the_search_order(self):
        for reply in (RuntimeError("boom"), "not json", '{"order": "nope"}'):
            self.assertEqual(selection.rank(client(reply), "m", PILLAR, sources(3)), [0, 1, 2], reply)

    def test_the_prompt_lists_every_candidate_with_its_pillar(self):
        c = client('{"order": [1]}')
        selection.rank(c, "m", PILLAR, sources(3))
        prompt = c.messages.create.call_args.kwargs["messages"][0]["content"]
        for text in ("[1] Title 1", "[3] Title 3", PILLAR.name):
            self.assertIn(text, prompt)


class PrepareTests(unittest.TestCase):
    def run_prepare(self, reply='{"order": [5, 2]}', get=None, pillar=PILLAR, srcs=None, pool=None):
        return selection.prepare(client(reply), "m", pillar, srcs or sources(6), ["key"], pool=pool or mock.Mock(), get=get or mock.Mock(return_value=http()))

    def test_the_best_candidates_come_first_and_are_read_in_full(self):
        out = self.run_prepare()
        self.assertEqual(len(out), 6)
        self.assertEqual([s.title for s in out[:4]], ["Title 5", "Title 2", "Title 1", "Title 3"])
        self.assertTrue(all(s.full for s in out[:4]))
        self.assertFalse(any(s.full for s in out[4:]))
        self.assertIn("pip install tool", out[0].content)
        self.assertEqual(out[4].content, "snippet 4")  # candidates beyond the top few stay as snippets

    def test_pages_that_cannot_be_read_stay_as_snippets_and_go_after_the_full_ones(self):
        calls = {"n": 0}

        def get(url, timeout):
            calls["n"] += 1
            return http(200, README) if "tool5" in url else http(404, "")

        pool = mock.Mock()
        pool.extract.return_value = {"results": []}
        out = self.run_prepare(get=get, pool=pool)
        self.assertEqual(out[0].title, "Title 5")
        self.assertTrue(out[0].full)
        self.assertFalse(any(s.full for s in out[1:]))
        self.assertEqual(len(out), 6)

    def test_text_is_capped(self):
        out = self.run_prepare(get=mock.Mock(return_value=http(200, "word " * 5000)))
        self.assertEqual(len(out[0].content), drafter.FULL_TEXT_CHARS)

    def test_roundups_and_single_sources_are_left_alone(self):
        original = sources(6)
        self.assertIs(self.run_prepare(pillar=PILLARS["roundup"], srcs=original), original)
        single = sources(1)
        self.assertIs(self.run_prepare(srcs=single), single)

    def test_everything_failing_returns_the_sources_unchanged(self):
        original = sources(5)
        with mock.patch.object(selection, "rank", side_effect=RuntimeError("boom")):
            self.assertIs(self.run_prepare(srcs=original), original)

    def test_a_keypool_is_built_from_the_keys_when_none_is_given(self):
        with mock.patch.object(selection.KeyPool, "from_keys", return_value=mock.Mock(extract=mock.Mock(return_value={"results": []}))) as built:
            selection.prepare(client('{"order": [1]}'), "m", PILLAR, sources(2), ["k1", "k2"], get=mock.Mock(return_value=http(404, "")))
        built.assert_called_once_with(["k1", "k2"])


class DraftingTests(unittest.TestCase):
    def full_sources(self):
        return [Source("A", "https://github.com/a/a", "x" * 5000 + " SECRETCMD", "", 1.0, full=True), Source("B", "https://b.example", "short", "", 0.5)]

    def test_full_sources_are_labelled_and_shown_at_length(self):
        text = drafter._format_sources(self.full_sources())
        self.assertIn("[1] A | FULL TEXT", text)
        self.assertIn("SECRETCMD", text)
        self.assertNotIn("[2] B | FULL TEXT", text)

    def test_snippet_sources_are_still_cut_short(self):
        long = Source("C", "https://c.example", "y" * 5000 + " HIDDEN", "", 1.0)
        self.assertNotIn("HIDDEN", drafter._format_sources([long]))

    def test_the_prompt_tells_the_model_to_prefer_full_text_only_when_there_is_some(self):
        with_full = drafter.build_user_prompt(PILLAR, self.full_sources(), [], NOW)
        self.assertIn("FULL TEXT are the whole page", with_full)
        without = drafter.build_user_prompt(PILLAR, [Source("B", "https://b.example", "short", "", 0.5)], [], NOW)
        self.assertNotIn("FULL TEXT", without)

    def test_a_command_from_the_full_text_counts_as_present_in_the_sources(self):
        self.assertIn("secretcmd", drafter._source_text(self.full_sources()))


class KeyPoolTests(unittest.TestCase):
    def test_extract_moves_to_the_next_key_like_search(self):
        from tavily.errors import UsageLimitExceededError

        first, second = mock.Mock(), mock.Mock()
        first.extract.side_effect = UsageLimitExceededError("out of credits")
        second.extract.return_value = {"results": [1]}
        self.assertEqual(KeyPool([first, second]).extract(urls=["u"]), {"results": [1]})

    def test_extract_raises_when_every_key_is_unusable(self):
        from tavily.errors import UsageLimitExceededError

        only = mock.Mock()
        only.extract.side_effect = UsageLimitExceededError("out")
        with self.assertRaises(UsageLimitExceededError):
            KeyPool([only]).extract(urls=["u"])


if __name__ == "__main__":
    unittest.main()
