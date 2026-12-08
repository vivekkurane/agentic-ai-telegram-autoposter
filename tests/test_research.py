import unittest
from unittest.mock import patch

from tavily.errors import BadRequestError, InvalidAPIKeyError, UsageLimitExceededError

from autopost.pillars import PILLARS
from autopost.research import KeyPool, gather_sources

RESULT = {
    "results": [
        {"title": f"t{i}", "url": f"https://example.com/{i}", "content": "c", "score": 0.5} for i in range(5)
    ]
}


class FakeClient:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def search(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return RESULT


class KeyPoolTests(unittest.TestCase):
    def test_fails_over_on_quota_and_stays_on_the_backup(self):
        first, second = FakeClient(UsageLimitExceededError("limit")), FakeClient()
        pool = KeyPool([first, second])
        self.assertEqual(pool.search(query="a"), RESULT)
        self.assertEqual(pool.search(query="b"), RESULT)
        self.assertEqual((first.calls, second.calls), (1, 2))  # the dead key is not retried

    def test_bad_request_does_not_trigger_failover(self):
        first, second = FakeClient(BadRequestError("bad")), FakeClient()
        with self.assertRaises(BadRequestError):
            KeyPool([first, second]).search(query="a")
        self.assertEqual(second.calls, 0)

    def test_raises_when_every_key_is_unusable(self):
        pool = KeyPool([FakeClient(InvalidAPIKeyError("no")), FakeClient(UsageLimitExceededError("limit"))])
        with self.assertRaises(UsageLimitExceededError):
            pool.search(query="a")

    def test_single_key_with_quota_error_raises(self):
        with self.assertRaises(UsageLimitExceededError):
            KeyPool([FakeClient(UsageLimitExceededError("limit"))]).search(query="a")


class GatherSourcesTests(unittest.TestCase):
    def run_gather(self, clients, keys):
        with patch("autopost.research.TavilyClient", side_effect=lambda api_key: clients[api_key]):
            return gather_sources(keys, PILLARS["repos"], set())

    def test_uses_backup_key_when_primary_is_out_of_credits(self):
        clients = {"primary": FakeClient(UsageLimitExceededError("limit")), "backup": FakeClient()}
        sources = self.run_gather(clients, ("primary", "backup"))
        self.assertGreaterEqual(len(sources), 3)
        self.assertEqual(clients["primary"].calls, 1)

    def test_raises_when_all_keys_fail(self):
        clients = {
            "primary": FakeClient(UsageLimitExceededError("limit")),
            "backup": FakeClient(InvalidAPIKeyError("no")),
        }
        with self.assertRaisesRegex(RuntimeError, "All Tavily searches failed"):
            self.run_gather(clients, ("primary", "backup"))


if __name__ == "__main__":
    unittest.main()
