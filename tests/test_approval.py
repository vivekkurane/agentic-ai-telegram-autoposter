import unittest

from autopost.approval import Decision, review
from autopost.drafter import Draft
from autopost.publisher import PublishError

ADMIN = "42"
DRAFT1 = Draft("post one", "Headline One", ["https://example.com/1"])
DRAFT2 = Draft("post two", "Headline Two", ["https://example.com/2"])


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeTelegram:
    """Scripted taps: (action, sender_id, stale). A tap is built from the latest preview's nonce."""

    def __init__(self, clock, taps):
        self.clock = clock
        self.taps = list(taps)
        self.sent = []  # (text, reply_markup)
        self.cleared = []
        self.answers = []
        self.update_id = 0
        self.fail_next_poll = False

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((text, reply_markup))
        return len(self.sent)

    @property
    def previews(self):
        return [(t, m) for t, m in self.sent if m]

    def get_updates(self, offset, timeout=25):
        if self.fail_next_poll:
            self.fail_next_poll = False
            raise PublishError("boom")
        if not self.taps:
            self.clock.now += timeout
            return []
        action, sender, stale = self.taps.pop(0)
        nonce = "deadbeef" if stale else self.previews[-1][1]["inline_keyboard"][0][0]["callback_data"].split(":")[0]
        self.update_id += 1
        return [{
            "update_id": self.update_id,
            "callback_query": {"id": f"cb{self.update_id}", "from": {"id": sender}, "data": f"{nonce}:{action}"},
        }]

    def answer_callback_query(self, callback_id, text=""):
        self.answers.append(text)

    def clear_keyboard(self, chat_id, message_id):
        self.cleared.append(message_id)


def run_review(taps, regenerate=None, max_regens=3, timeout_s=3600):
    clock = FakeClock()
    tg = FakeTelegram(clock, taps)
    calls = []

    def default_regen(rejected):
        calls.append(list(rejected))
        return DRAFT2

    result = review(
        tg, ADMIN, DRAFT1, regenerate or default_regen,
        deadline=timeout_s, label="test", max_regens=max_regens, clock=clock, sleep=lambda s: None,
    )
    return tg, result, calls


class ReviewTests(unittest.TestCase):
    def test_approve(self):
        tg, (decision, draft), _ = run_review([("approve", 42, False)])
        self.assertEqual(decision, Decision.APPROVED)
        self.assertEqual(draft, DRAFT1)
        self.assertEqual(len(tg.previews), 1)
        self.assertEqual(len(tg.cleared), 1)

    def test_skip(self):
        _, (decision, draft), _ = run_review([("skip", 42, False)])
        self.assertEqual(decision, Decision.SKIPPED)
        self.assertEqual(draft, DRAFT1)

    def test_timeout_expires_and_clears_buttons(self):
        tg, (decision, _), _ = run_review([], timeout_s=100)
        self.assertEqual(decision, Decision.EXPIRED)
        self.assertEqual(len(tg.cleared), 1)
        self.assertTrue(any("No response" in t for t, _ in tg.sent))

    def test_regenerate_then_approve_returns_new_draft(self):
        tg, (decision, draft), calls = run_review([("regenerate", 42, False), ("approve", 42, False)])
        self.assertEqual(decision, Decision.APPROVED)
        self.assertEqual(draft, DRAFT2)
        self.assertEqual(calls, [[DRAFT1]])  # rejected draft is passed to the regenerator
        self.assertEqual([t for t, _ in tg.previews], ["post one", "post two"])
        self.assertEqual(len(tg.cleared), 2)

    def test_stale_nonce_is_ignored(self):
        tg, (decision, _), _ = run_review([("approve", 42, True), ("skip", 42, False)])
        self.assertEqual(decision, Decision.SKIPPED)
        self.assertIn("This draft has expired.", tg.answers)

    def test_non_admin_tap_is_ignored(self):
        tg, (decision, _), _ = run_review([("approve", 999, False), ("skip", 42, False)])
        self.assertEqual(decision, Decision.SKIPPED)
        self.assertIn("Not authorised.", tg.answers)

    def test_regenerate_button_removed_after_cap(self):
        tg, (decision, _), _ = run_review([("regenerate", 42, False), ("approve", 42, False)], max_regens=1)
        self.assertEqual(decision, Decision.APPROVED)
        first, second = (m["inline_keyboard"] for _, m in tg.previews)
        self.assertTrue(any("regenerate" in b["callback_data"] for row in first for b in row))
        self.assertFalse(any("regenerate" in b["callback_data"] for row in second for b in row))

    def test_failed_regeneration_reshows_previous_draft(self):
        def broken(rejected):
            raise RuntimeError("no fresh sources")

        tg, (decision, draft), _ = run_review([("regenerate", 42, False), ("approve", 42, False)], regenerate=broken)
        self.assertEqual(decision, Decision.APPROVED)
        self.assertEqual(draft, DRAFT1)
        self.assertEqual([t for t, _ in tg.previews], ["post one", "post one"])

    def test_poll_error_is_retried(self):
        clock = FakeClock()
        tg = FakeTelegram(clock, [("approve", 42, False)])
        tg.fail_next_poll = True
        decision, _ = review(tg, ADMIN, DRAFT1, lambda r: DRAFT2, deadline=3600, clock=clock, sleep=lambda s: None)
        self.assertEqual(decision, Decision.APPROVED)


if __name__ == "__main__":
    unittest.main()
