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
        self.assertFalse(notify_failure(FakeTelegram(fail=True), "42", "10:00 AM", "Pillar", "reason"))  # must not raise

    def test_it_reports_whether_the_alert_was_sent(self):
        self.assertTrue(notify_failure(FakeTelegram(), "42", "10:00 AM", "Pillar", "reason"))

    def test_credentials_are_blanked_before_the_reason_is_cut(self):  # M3
        tg = FakeTelegram()
        key = "plain-anthropic-key-" + "z" * 40
        token = "123456789:" + "A" * 35
        reason = "x" * (MAX_REASON_CHARS - 10) + key  # the cut falls inside the key
        notify_failure(tg, "42", "10:00 AM", "Pillar", f"url /bot{token}/getUpdates {reason}", secrets=[key, "42"])
        text = tg.sent[0][1]
        self.assertNotIn(token, text)
        self.assertNotIn("plain-anthropic", text)
        self.assertNotIn("A" * 20, text)

    def test_the_outcome_line_says_whether_anything_was_published(self):
        tg = FakeTelegram()
        notify_failure(tg, "42", "10:00 AM", "Pillar", "disk full", "The post WAS published; a later step failed.")
        self.assertIn("The post WAS published", tg.sent[0][1])
        self.assertNotIn("Nothing was published", tg.sent[0][1])


if __name__ == "__main__":
    unittest.main()
