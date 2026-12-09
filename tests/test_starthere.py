import unittest
from unittest import mock

from autopost import starthere
from autopost.publisher import PublishError, Telegram
from autopost.validate import check_markup


class FakeTg:
    def __init__(self, pin_error=None):
        self.sent, self.pinned, self.pin_error = [], [], pin_error

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True):
        self.sent.append((chat_id, text, preview))
        return 100 + len(self.sent)

    def pin_message(self, chat_id, message_id):
        if self.pin_error:
            raise self.pin_error
        self.pinned.append((chat_id, message_id))


class TextTests(unittest.TestCase):
    def test_markup_is_valid_and_fits_a_message(self):
        text = starthere.build_text()
        self.assertEqual(check_markup(text), [])
        self.assertLess(len(text), 4096)

    def test_matches_the_real_schedule_and_accounts(self):
        text = starthere.build_text()
        self.assertIn("10:00 AM, 2:00 PM, 7:00 PM IST", text)
        self.assertIn("instagram.com/agenticai.genai", text)
        self.assertIn("instagram.com/other.handle", starthere.build_text("other.handle"))
        self.assertIn("Saturday", text)
        self.assertIn("Sunday", text)


class FlowTests(unittest.TestCase):
    def test_preview_goes_to_the_admin_only_with_the_exact_text(self):
        tg = FakeTg()
        starthere.preview(tg, "admin")
        self.assertEqual([c[0] for c in tg.sent], ["admin", "admin"])
        self.assertEqual(tg.sent[0][1:], (starthere.build_text(), False))
        self.assertIn("--start-here --publish", tg.sent[1][1])
        self.assertEqual(tg.pinned, [])

    def test_publish_posts_and_pins(self):
        tg = FakeTg()
        self.assertEqual(starthere.publish(tg, "@chan"), (101, True))
        self.assertEqual(tg.sent[0][0], "@chan")
        self.assertEqual(tg.pinned, [("@chan", 101)])

    def test_a_failed_pin_keeps_the_post(self):
        tg = FakeTg(pin_error=PublishError("not enough rights"))
        self.assertEqual(starthere.publish(tg, "@chan"), (101, False))


class TelegramCallTests(unittest.TestCase):
    def test_link_preview_can_be_turned_off(self):
        with mock.patch.object(Telegram, "_call", return_value={"message_id": 5}) as call:
            Telegram("t").send_message("1", "hi", preview=False)
            self.assertEqual(call.call_args.args[1]["link_preview_options"], {"is_disabled": True})
            Telegram("t").send_message("1", "hi")
            self.assertNotIn("link_preview_options", call.call_args.args[1])

    def test_pin_is_silent(self):
        with mock.patch.object(Telegram, "_call", return_value=True) as call:
            Telegram("t").pin_message("@c", 9)
            self.assertEqual(
                call.call_args.args, ("pinChatMessage", {"chat_id": "@c", "message_id": 9, "disable_notification": True})
            )


if __name__ == "__main__":
    unittest.main()
