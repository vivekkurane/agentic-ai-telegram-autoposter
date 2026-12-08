import unittest

from autopost.alerts import MAX_REASON_CHARS, notify_failure
from autopost.publisher import PublishError


class FakeTelegram:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    def send_message(self, chat_id, text, reply_markup=None):
        if self.fail:
            raise PublishError("chat not found")
        self.sent.append((chat_id, text))
        return 1


class NotifyFailureTests(unittest.TestCase):
    def test_sends_slot_pillar_and_reason(self):
        tg = FakeTelegram()
        notify_failure(tg, "42", "7:00 PM", "Trending Open-Source AI Repos", "No unseen research results found.")
        chat_id, text = tg.sent[0]
        self.assertEqual(chat_id, "42")
        self.assertIn("7:00 PM", text)
        self.assertIn("Trending Open-Source AI Repos", text)
        self.assertIn("No unseen research results found.", text)

    def test_escapes_html_and_truncates_reason(self):
        tg = FakeTelegram()
        notify_failure(tg, "42", "10:00 AM", "Pillar", "<b>boom</b> & " + "x" * 1000)
        text = tg.sent[0][1]
        self.assertIn("&lt;b&gt;boom&lt;/b&gt; &amp;", text)
        self.assertNotIn("<b>boom", text)
        self.assertLess(len(text), 200 + MAX_REASON_CHARS * 2)

    def test_a_failing_alert_is_swallowed(self):
        notify_failure(FakeTelegram(fail=True), "42", "10:00 AM", "Pillar", "reason")  # must not raise


if __name__ == "__main__":
    unittest.main()
