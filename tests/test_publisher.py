"""How Telegram._call classifies Telegram's answers, and what main.py does with an uncertain channel send.

Rule under test: only a clear refusal (HTTP 4xx, JSON, ok=false) proves nothing was sent, so only that is a definite
failure. Everything else that is not a clean success (no answer, a 5xx, a non-JSON body, an odd JSON shape) is
uncertain: never resent, never marked failed, and the admin is told the post may be in the channel.

Only `requests.post` (in autopost.publisher) and `time.sleep` are faked: the real Telegram client runs, so the flow
tests exercise the real classification end to end. No network is ever used.
"""
import json
import logging
import os
import tempfile
import traceback
import unittest
from datetime import datetime, timezone
from unittest import mock

import requests

import main
from autopost import ledger as L
from tests.eventenv import schedule_env
from autopost import publisher
from autopost.approval import Decision
from autopost.cheatsheet import CheatSheetDraft
from autopost.config import Config
from autopost.poll import PollDraft
from autopost.publisher import MAX_RATE_LIMIT_WAIT, PublishError, Telegram

TOKEN = "123456789:AAH-very-secret-bot-token_XYZ"
URL_WITH_TOKEN = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


def response(body, status=200):
    """A real requests.Response. `body` is JSON-encoded unless it is already bytes."""
    resp = requests.Response()
    resp.status_code = status
    resp._content = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    resp.encoding = "utf-8"
    resp.url = URL_WITH_TOKEN
    return resp


OK = response({"ok": True, "result": {"message_id": 77}})
HTML_502 = b"<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>"


def rate_limited(retry_after=..., status=429):
    body = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 5"}
    if retry_after is not ...:
        body["parameters"] = {"retry_after": retry_after}
    return response(body, status)


class ClientCase(unittest.TestCase):
    """Telegram("TOKEN").send_message with requests.post and time.sleep patched."""

    def setUp(self):
        self.post = mock.patch("autopost.publisher.requests.post").start()
        self.sleep = mock.patch("autopost.publisher.time.sleep").start()
        self.addCleanup(mock.patch.stopall)

    def answers(self, *outcomes):
        """Each POST returns the next outcome, or raises it when it is an exception."""
        self.post.side_effect = list(outcomes)

    def send(self):
        return Telegram(TOKEN).send_message("42", "hello")

    def failure(self) -> PublishError:
        with self.assertRaises(PublishError) as ctx:
            self.send()
        return ctx.exception

    def assert_token_free(self, exc: BaseException):
        text = " ".join([str(exc), repr(exc), repr(exc.args), "".join(traceback.format_exception(exc))])
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("AAH-very-secret", text)

    def assert_uncertain_once(self) -> PublishError:
        exc = self.failure()
        self.assertTrue(exc.uncertain, str(exc))
        self.assertEqual(self.post.call_count, 1, "an uncertain request must never be sent again automatically")
        self.sleep.assert_not_called()
        self.assert_token_free(exc)
        return exc


class SuccessTests(ClientCase):
    def test_ok_true_with_a_result_returns_the_message_id(self):
        self.answers(OK)
        self.assertEqual(self.send(), 77)
        self.assertEqual(self.post.call_count, 1)
        url = self.post.call_args.args[0]
        self.assertTrue(url.endswith("/sendMessage"))
        self.assertIsNotNone(self.post.call_args.kwargs.get("timeout"))

    def test_call_returns_the_raw_result(self):
        self.answers(response({"ok": True, "result": 1234}))
        self.assertEqual(Telegram(TOKEN).get_member_count("@chan"), 1234)

    def test_a_multipart_photo_upload_succeeds_the_same_way(self):
        self.answers(OK)
        self.assertEqual(Telegram(TOKEN).send_photo("42", b"png", "cap"), 77)


class DefiniteRefusalTests(ClientCase):
    def test_http_400_with_ok_false_is_a_definite_failure(self):
        self.answers(response({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}, 400))
        exc = self.failure()
        self.assertFalse(exc.uncertain)
        self.assertIn("sendMessage error 400", str(exc))
        self.assertIn("chat not found", str(exc))
        self.assertEqual(self.post.call_count, 1)
        self.sleep.assert_not_called()
        self.assert_token_free(exc)

    def test_every_4xx_with_ok_false_is_definite_and_sent_once(self):
        for status in (400, 401, 403, 404, 409, 413, 499):
            with self.subTest(status=status):
                self.post.reset_mock()
                self.answers(response({"ok": False, "error_code": status, "description": "nope"}, status))
                exc = self.failure()
                self.assertFalse(exc.uncertain)
                self.assertEqual(self.post.call_count, 1)
                self.assert_token_free(exc)

    def test_the_photo_upload_path_classifies_a_refusal_the_same_way(self):
        self.answers(response({"ok": False, "error_code": 400, "description": "Bad Request: wrong file"}, 400))
        with self.assertRaises(PublishError) as ctx:
            Telegram(TOKEN).send_photo("42", b"x", "cap")
        self.assertFalse(ctx.exception.uncertain)
        self.assertEqual(self.post.call_count, 1)


class UncertainTests(ClientCase):
    def test_a_non_json_body_is_uncertain(self):
        for status in (200, 400, 502):
            with self.subTest(status=status):
                self.post.reset_mock()
                self.answers(response(HTML_502, status))
                exc = self.assert_uncertain_once()
                self.assertIn("non-JSON", str(exc))
                self.assertIn(f"HTTP {status}", str(exc))

    def test_an_empty_or_cut_off_body_is_uncertain(self):
        for body in (b"", b'{"ok": true, "result": {"message_id": 7'):
            with self.subTest(body=body):
                self.post.reset_mock()
                self.answers(response(body, 200))
                self.assert_uncertain_once()

    def test_http_5xx_with_a_telegram_json_error_is_uncertain(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                self.post.reset_mock()
                self.answers(response({"ok": False, "error_code": status, "description": "Internal Server Error"}, status))
                exc = self.assert_uncertain_once()
                self.assertIn("may have been carried out", str(exc))

    def test_http_5xx_with_a_non_json_body_is_uncertain(self):
        self.answers(response(HTML_502, 502))
        self.assert_uncertain_once()

    def test_a_read_timeout_is_uncertain(self):
        self.answers(requests.ReadTimeout(f"HTTPSConnectionPool(host='api.telegram.org'): Read timed out. url={URL_WITH_TOKEN}"))
        exc = self.assert_uncertain_once()
        self.assertIn("ReadTimeout", str(exc))

    def test_a_connection_error_is_uncertain(self):
        self.answers(requests.ConnectionError(f"('Connection aborted.', ConnectionResetError(10054)) {URL_WITH_TOKEN}"))
        exc = self.assert_uncertain_once()
        self.assertIn("ConnectionError", str(exc))

    def test_other_transport_errors_are_uncertain(self):
        for error in (requests.exceptions.ChunkedEncodingError(URL_WITH_TOKEN), requests.exceptions.SSLError(URL_WITH_TOKEN),
                      requests.Timeout(URL_WITH_TOKEN), requests.RequestException(URL_WITH_TOKEN)):
            with self.subTest(error=type(error).__name__):
                self.post.reset_mock()
                self.answers(error)
                self.assert_uncertain_once()

    def test_the_transport_error_and_its_url_are_not_chained_into_the_traceback(self):
        self.answers(requests.ConnectionError(URL_WITH_TOKEN))
        exc = self.failure()
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)

    def test_the_photo_upload_path_is_uncertain_on_5xx_and_sent_once(self):
        self.answers(response(HTML_502, 502))
        with self.assertRaises(PublishError) as ctx:
            Telegram(TOKEN).send_photo("@chan", b"png", "cap")
        self.assertTrue(ctx.exception.uncertain)
        self.assertEqual(self.post.call_count, 1)


class UnclassifiableShapeTests(ClientCase):
    SHAPES = {
        "a JSON list": ([{"ok": True, "result": {"message_id": 1}}], 200),
        "JSON null": (None, 200),
        "a JSON string": ("ok", 200),
        "a JSON number": (1, 200),
        "an empty object": ({}, 200),
        "an empty object on 400": ({}, 400),
        "ok=true without a result": ({"ok": True}, 200),
        "ok=false on HTTP 200": ({"ok": False, "error_code": 400, "description": "Bad Request"}, 200),
        "ok=false on HTTP 302": ({"ok": False, "error_code": 400, "description": "x"}, 302),
        "ok=false on HTTP 500": ({"ok": False, "error_code": 400, "description": "x"}, 500),
        "ok as the string 'true'": ({"ok": "true", "result": {"message_id": 1}}, 200),
        "ok as the number 1": ({"ok": 1, "result": {"message_id": 1}}, 200),
        "ok as the string 'false' on 400": ({"ok": "false", "error_code": 400}, 400),
        "ok=null on 400": ({"ok": None, "error_code": 400}, 400),
        "no ok on 400": ({"error_code": 400, "description": "Bad Request"}, 400),
        "no ok on 429": ({"error_code": 429, "parameters": {"retry_after": 3}}, 429),
        "ok=false 429 body on HTTP 200": ({"ok": False, "error_code": 429, "parameters": {"retry_after": 3}}, 200),
    }

    def test_every_unclassifiable_reply_is_uncertain_and_sent_once(self):
        for name, (body, status) in self.SHAPES.items():
            with self.subTest(name):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.answers(response(body, status))
                self.assert_uncertain_once()

    def test_a_status_code_that_is_not_an_int_is_uncertain(self):
        resp = response({"ok": False, "error_code": 400, "description": "x"}, 400)
        resp.status_code = None
        self.answers(resp)
        self.assert_uncertain_once()

    def test_ok_true_with_a_result_on_http_5xx_is_returned_as_success(self):
        """Documents current behaviour (see the report): `ok: true` with a result wins over the HTTP status."""
        self.answers(response({"ok": True, "result": {"message_id": 5}}, 500))
        self.assertEqual(self.send(), 5)
        self.assertEqual(self.post.call_count, 1)

    BAD_RESULTS = ({}, None, True, [], {"message_id": "abc"}, {"message_id": None}, {"message_id": [1]}, "abc", 5,
                   [{"message_id": 1}], {"id": 5})

    def assert_bad_result_is_uncertain(self, call, result):
        self.post.reset_mock()
        self.answers(response({"ok": True, "result": result}, 200), OK, OK)
        with self.assertRaises(PublishError) as ctx:  # never KeyError / TypeError / ValueError / IndexError
            call(Telegram(TOKEN))
        exc = ctx.exception
        self.assertTrue(exc.uncertain, str(exc))
        self.assertIn("no message id", str(exc))
        self.assertEqual(self.post.call_count, 1, "an uncertain request must never be sent again automatically")
        self.sleep.assert_not_called()
        self.assert_token_free(exc)
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)
        return exc

    def test_ok_true_with_a_result_lacking_message_id_is_an_uncertain_publish_error(self):
        """ok=true but no usable message id: the message may exist, so the failure is uncertain (via _message_id)."""
        for result in self.BAD_RESULTS:
            with self.subTest(result=result):
                exc = self.assert_bad_result_is_uncertain(lambda tg: tg.send_message("42", "x"), result)
                self.assertIn("sendMessage", str(exc))

    def test_every_send_method_turns_a_bad_success_reply_into_an_uncertain_error(self):
        methods = {
            "sendMessage": lambda tg: tg.send_message("42", "x"),
            "sendPhoto": lambda tg: tg.send_photo("@chan", b"png", "cap"),
            "sendDocument": lambda tg: tg.send_document("42", b"d", "f.png"),
            "sendVideo": lambda tg: tg.send_video("42", b"mp4", "v.mp4", "cap"),
            "sendPoll": lambda tg: tg.send_poll("@chan", "Q?", ["a", "b"]),
        }
        for name, call in methods.items():
            for result in ({}, None, True, [], {"message_id": "abc"}):
                with self.subTest(method=name, result=result):
                    exc = self.assert_bad_result_is_uncertain(call, result)
                    self.assertIn(name, str(exc))

    def test_send_media_group_reads_the_first_message_and_a_bad_reply_is_uncertain(self):
        call = lambda tg: tg.send_media_group("@chan", [b"a", b"b"], "cap")  # noqa: E731
        self.answers(response({"ok": True, "result": [{"message_id": 41}, {"message_id": 42}]}))
        self.assertEqual(call(Telegram(TOKEN)), 41)
        for result in ([], None, {}, True, {"message_id": 41}, [{}], [None], [{"message_id": "abc"}], "abc"):
            with self.subTest(result=result):
                exc = self.assert_bad_result_is_uncertain(call, result)
                self.assertIn("sendMediaGroup", str(exc))

    def test_a_numeric_string_message_id_is_accepted(self):
        """Documents current behaviour: int() is applied, so "12" is message 12."""
        self.answers(response({"ok": True, "result": {"message_id": "12"}}))
        self.assertEqual(self.send(), 12)

    def test_an_infinite_message_id_is_an_uncertain_publish_error(self):
        """requests' JSON parser accepts `Infinity`; int(inf) raises OverflowError, which _message_id must also turn
        into an uncertain PublishError (it once escaped as OverflowError)."""
        self.answers(response(b'{"ok": true, "result": {"message_id": Infinity}}'))
        exc = self.failure()
        self.assertTrue(exc.uncertain)


class RateLimitTests(ClientCase):
    def test_429_with_retry_after_waits_then_retries_once_and_succeeds(self):
        self.answers(rate_limited(5), OK)
        self.assertEqual(self.send(), 77)
        self.assertEqual(self.post.call_count, 2)
        self.sleep.assert_called_once_with(5)
        first, second = self.post.call_args_list
        self.assertEqual(first, second)  # the same request, sent again

    def test_the_wait_is_capped_at_sixty_seconds(self):
        self.answers(rate_limited(3600), OK)
        self.assertEqual(self.send(), 77)
        self.sleep.assert_called_once_with(MAX_RATE_LIMIT_WAIT)
        self.assertEqual(MAX_RATE_LIMIT_WAIT, 60)
        self.assertEqual(self.post.call_count, 2)

    def test_429_twice_is_a_definite_failure_after_exactly_two_posts(self):
        self.answers(rate_limited(5), rate_limited(5), OK)
        exc = self.failure()
        self.assertFalse(exc.uncertain)
        self.assertIn("error 429", str(exc))
        self.assertEqual(self.post.call_count, 2)
        self.sleep.assert_called_once_with(5)
        self.assert_token_free(exc)

    def test_429_without_a_usable_retry_after_fails_definitely_at_once(self):
        for retry_after in (..., None, 0, -3, "soon", "", [5], {"s": 5}, 0.5):
            with self.subTest(retry_after=retry_after):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.answers(rate_limited(retry_after), OK)
                exc = self.failure()
                self.assertFalse(exc.uncertain)
                self.assertEqual(self.post.call_count, 1)
                self.sleep.assert_not_called()

    def test_429_with_parameters_that_are_not_an_object_fails_definitely_at_once(self):
        for parameters in (None, 5, "retry_after=5", [5]):
            with self.subTest(parameters=parameters):
                self.post.reset_mock()
                self.answers(response({"ok": False, "error_code": 429, "parameters": parameters}, 429), OK)
                exc = self.failure()
                self.assertFalse(exc.uncertain)
                self.assertEqual(self.post.call_count, 1)
                self.sleep.assert_not_called()

    def test_retry_after_as_a_numeric_string_or_float_is_truncated_to_whole_seconds(self):
        """Documents current behaviour: int() is applied, so "7" waits 7 s and 2.9 waits 2 s."""
        for retry_after, expected in (("7", 7), (2.9, 2)):
            with self.subTest(retry_after=retry_after):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.answers(rate_limited(retry_after), OK)
                self.assertEqual(self.send(), 77)
                self.sleep.assert_called_once_with(expected)

    def test_a_429_followed_by_an_uncertain_answer_is_uncertain_and_not_sent_a_third_time(self):
        for second in (response(HTML_502, 502), requests.ReadTimeout(URL_WITH_TOKEN),
                       response({"ok": False, "error_code": 500, "description": "x"}, 500)):
            with self.subTest(second=type(second).__name__):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.answers(rate_limited(4), second, OK)
                exc = self.failure()
                self.assertTrue(exc.uncertain)
                self.assertEqual(self.post.call_count, 2)
                self.sleep.assert_called_once_with(4)
                self.assert_token_free(exc)

    def test_a_429_then_a_4xx_refusal_is_definite(self):
        self.answers(rate_limited(4), response({"ok": False, "error_code": 400, "description": "bad"}, 400))
        exc = self.failure()
        self.assertFalse(exc.uncertain)
        self.assertIn("error 400", str(exc))
        self.assertEqual(self.post.call_count, 2)

    def test_the_rate_limit_log_never_contains_the_token(self):
        self.answers(rate_limited(5), OK)
        with self.assertLogs("autopost.publisher", level="WARNING") as logs:
            self.send()
        self.assertIn("sleeping 5s", "\n".join(logs.output))
        self.assertNotIn(TOKEN, "\n".join(logs.output))


class AlbumRateLimitTests(ClientCase):
    """sendMediaGroup is sent item by item inside Telegram, so a 429 can come after part of the album is out:
    it is uncertain at once (rate_limit_may_be_partial=True), never slept on and never retried."""

    def album(self):
        return Telegram(TOKEN).send_media_group("@chan", [b"png-1", b"png-2", b"png-3"], "cap")

    def assert_album_uncertain_once(self, *answers):
        self.post.reset_mock()
        self.sleep.reset_mock()
        self.answers(*answers, OK, OK)
        with self.assertNoLogs("autopost.publisher", level="WARNING"):  # no "Rate limited ... sleeping" either
            with self.assertRaises(PublishError) as ctx:
                self.album()
        exc = ctx.exception
        self.assertTrue(exc.uncertain, str(exc))
        self.assertEqual(self.post.call_count, 1, "an album must never be resent automatically")
        self.assertTrue(self.post.call_args.args[0].endswith("/sendMediaGroup"))
        self.sleep.assert_not_called()
        self.assert_token_free(exc)
        return exc

    def test_an_album_429_is_uncertain_at_once_with_any_retry_after(self):
        for retry_after in (5, 1, 3600, "7", 0, -1, "soon", None, ...):
            with self.subTest(retry_after=retry_after):
                exc = self.assert_album_uncertain_once(rate_limited(retry_after))
                self.assertIn("sendMediaGroup was rate limited (HTTP 429)", str(exc))
                self.assertIn("may already be in the chat", str(exc))

    def test_an_album_429_with_parameters_that_are_not_an_object_is_uncertain(self):
        for parameters in (None, 5, "retry_after=5", [5]):
            with self.subTest(parameters=parameters):
                self.assert_album_uncertain_once(
                    response({"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": parameters}, 429))

    def test_odd_album_429_shapes_are_uncertain_too(self):
        for body, status in (({"error_code": 429, "parameters": {"retry_after": 3}}, 429),  # no ok
                             ({"ok": False, "error_code": 429, "parameters": {"retry_after": 3}}, 200),  # 429 body on 200
                             (HTML_502, 429)):  # a non-JSON 429
            with self.subTest(status=status, body=body):
                self.assert_album_uncertain_once(response(body, status))

    def test_an_album_429_logs_nothing_with_the_token(self):
        self.answers(rate_limited(5))
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("autopost").debug("marker")  # assertLogs needs one record; the album must add none
            with self.assertRaises(PublishError):
                self.album()
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertFalse([line for line in logs.output if "Rate limited" in line])

    def test_a_plain_album_refusal_is_still_definite(self):
        """Records current behaviour: only a 429 is special for albums; any other 4xx ok=false stays definite."""
        for status, description in ((400, "Bad Request: wrong file identifier/HTTP URL specified"),
                                    (403, "Forbidden: bot is not a member of the channel chat"),
                                    (413, "Request Entity Too Large")):
            with self.subTest(status=status):
                self.post.reset_mock()
                self.answers(response({"ok": False, "error_code": status, "description": description}, status), OK)
                with self.assertRaises(PublishError) as ctx:
                    self.album()
                self.assertFalse(ctx.exception.uncertain)
                self.assertIn(f"sendMediaGroup error {status}", str(ctx.exception))
                self.assertEqual(self.post.call_count, 1)
                self.sleep.assert_not_called()
                self.assert_token_free(ctx.exception)

    def test_a_valid_album_reply_returns_the_first_message_id(self):
        self.answers(response({"ok": True, "result": [{"message_id": 41}, {"message_id": 42}, {"message_id": 43}]}))
        self.assertEqual(self.album(), 41)
        self.assertEqual(self.post.call_count, 1)


class OtherMethodsKeepRateLimitRetryTests(ClientCase):
    """Every method except sendMediaGroup keeps the old 429 handling: one retry after retry_after (<= 60 s)."""

    METHODS = {
        "sendMessage": lambda tg: tg.send_message("@chan", "x"),
        "sendPhoto": lambda tg: tg.send_photo("@chan", b"png", "cap"),
        "sendDocument": lambda tg: tg.send_document("@chan", b"d", "f.png"),
        "sendVideo": lambda tg: tg.send_video("@chan", b"mp4", "v.mp4", "cap"),
        "sendPoll": lambda tg: tg.send_poll("@chan", "Q?", ["a", "b"]),
    }

    def run_method(self, call, *answers):
        self.post.reset_mock()
        self.sleep.reset_mock()
        self.answers(*answers)
        with self.assertLogs("autopost.publisher", level="WARNING"):
            return call(Telegram(TOKEN))

    def test_a_429_then_success_makes_two_posts_and_sleeps_once(self):
        for name, call in self.METHODS.items():
            for retry_after, wait in ((5, 5), (3600, MAX_RATE_LIMIT_WAIT)):
                with self.subTest(method=name, retry_after=retry_after):
                    self.assertEqual(self.run_method(call, rate_limited(retry_after), OK), 77)
                    self.assertEqual(self.post.call_count, 2)
                    self.sleep.assert_called_once_with(wait)
                    self.assertTrue(all(c.args[0].endswith("/" + name) for c in self.post.call_args_list))

    def test_a_429_twice_makes_two_posts_sleeps_once_then_fails_definitely(self):
        for name, call in self.METHODS.items():
            with self.subTest(method=name):
                with self.assertRaises(PublishError) as ctx:
                    self.run_method(call, rate_limited(5), rate_limited(5), OK)
                self.assertFalse(ctx.exception.uncertain)
                self.assertIn(f"{name} error 429", str(ctx.exception))
                self.assertEqual(self.post.call_count, 2)
                self.sleep.assert_called_once_with(5)
                self.assert_token_free(ctx.exception)

    def test_a_429_without_a_usable_retry_after_fails_definitely_at_once(self):
        for name, call in self.METHODS.items():
            for retry_after in (0, "soon", ...):
                with self.subTest(method=name, retry_after=retry_after):
                    self.post.reset_mock()
                    self.sleep.reset_mock()
                    self.answers(rate_limited(retry_after), OK)
                    with self.assertRaises(PublishError) as ctx:
                        call(Telegram(TOKEN))
                    self.assertFalse(ctx.exception.uncertain)
                    self.assertEqual(self.post.call_count, 1)
                    self.sleep.assert_not_called()


class AdminCallerTests(ClientCase):
    """Callers that catch only PublishError (alerts.notify_failure, main._tell_admin) now also catch a success reply
    that has no usable message id: nothing escapes, the admin note is simply logged as not sent."""

    BAD = ({}, None, True, [], {"message_id": "abc"})

    def config(self):
        return Config(
            anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token=TOKEN, telegram_channel_id="@chan",
            model="m", channel_handle="@chan", history_path="unused.json", require_approval=True, admin_chat_id="42",
            approval_timeout_min=60,
        )

    def test_notify_failure_swallows_a_success_reply_without_message_id(self):
        from autopost import alerts

        for result in self.BAD:
            with self.subTest(result=result):
                self.post.reset_mock()
                self.answers(response({"ok": True, "result": result}, 200), OK)
                with self.assertLogs("autopost.alerts", level="WARNING") as logs:
                    sent = alerts.notify_failure(Telegram(TOKEN), "42", "7:00 PM", "Poll", "boom", secrets=[TOKEN])
                self.assertFalse(sent)
                self.assertEqual(self.post.call_count, 1)
                self.assertIn("no message id", "\n".join(logs.output))
                self.assertNotIn(TOKEN, "\n".join(logs.output))

    def test_tell_admin_swallows_a_success_reply_without_message_id(self):
        for result in self.BAD:
            with self.subTest(result=result):
                self.post.reset_mock()
                self.answers(response({"ok": True, "result": result}, 200), OK)
                with self.assertLogs("autopost", level="WARNING") as logs:
                    self.assertIsNone(main._tell_admin(self.config(), "hello", silent=True))
                self.assertEqual(self.post.call_count, 1)
                self.assertIn("Could not send a note to the admin", "\n".join(logs.output))
                self.assertNotIn(TOKEN, "\n".join(logs.output))


class NoResendTests(ClientCase):
    """For every failure except a 429, requests.post is called exactly once."""

    FAILURES = [
        response({"ok": False, "error_code": 400, "description": "Bad Request"}, 400),
        response({"ok": False, "error_code": 403, "description": "Forbidden"}, 403),
        response(HTML_502, 502),
        response(HTML_502, 200),
        response({"ok": False, "error_code": 500, "description": "x"}, 500),
        response({"ok": True}, 200),
        response([1, 2], 200),
        response({"ok": False, "error_code": 400}, 200),
        response({"ok": True, "result": {}}, 200),
        response({"ok": True, "result": None}, 200),
        response({"ok": True, "result": {"message_id": "abc"}}, 200),
        requests.ReadTimeout(URL_WITH_TOKEN),
        requests.ConnectionError(URL_WITH_TOKEN),
    ]

    def test_no_failure_other_than_429_is_ever_retried(self):
        methods = [
            lambda tg: tg.send_message("42", "x"),
            lambda tg: tg.send_photo("42", b"png", "cap"),
            lambda tg: tg.send_poll("@chan", "Q?", ["a", "b"]),
            lambda tg: tg.send_media_group("@chan", [b"a", b"b"], "cap"),
            lambda tg: tg.send_document("42", b"d", "f.png"),
        ]
        for index, failure in enumerate(self.FAILURES):
            for number, call in enumerate(methods):
                with self.subTest(failure=index, method=number):
                    self.post.reset_mock()
                    self.answers(failure, OK, OK)
                    with self.assertRaises(PublishError) as ctx:
                        call(Telegram(TOKEN))
                    self.assertEqual(self.post.call_count, 1)
                    self.sleep.assert_not_called()
                    self.assert_token_free(ctx.exception)


# ---------------------------------------------------------------------------------------------------------------------
# Flow tests: the real main.run() with the real Telegram client; only requests.post, time.sleep and the AI/approval
# steps are faked. The poll pillar needs no research and no card.
# ---------------------------------------------------------------------------------------------------------------------

def ist_utc(hour, minute):
    """A moment on Sunday 13 Dec 2026 (the poll slot), given in IST, as UTC."""
    total = hour * 60 + minute - 330
    return datetime(2026, 12, 13, total // 60, total % 60, tzinfo=timezone.utc)


NOW = ist_utc(19, 5)
BACKUP = ist_utc(19, 40)
LATER = ist_utc(21, 0)
SID = "2026-12-13-1900-IST"


class WireFlowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger_path = os.path.join(self.tmp.name, "ledger.json")
        self.marker = os.path.join(self.tmp.name, "marker")
        self.config = Config(
            anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token=TOKEN, telegram_channel_id="@chan", model="m",
            channel_handle="@chan", history_path=os.path.join(self.tmp.name, "history.json"), require_approval=True,
            admin_chat_id="42", approval_timeout_min=60,
        )
        self.draft = PollDraft("Which agent framework do you use?", ("LangGraph", "CrewAI", "AutoGen", "None yet"))
        self.channel_answers: list = []  # what each POST of sendPoll to the channel gets, in order
        self.posts: list[tuple[str, dict]] = []
        self.reviews = 0
        self.now = NOW
        self.logs: list[str] = []
        env = {
            "LEDGER_PATH": self.ledger_path, "SUBSCRIBERS_PATH": os.path.join(self.tmp.name, "subscribers.csv"),
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "555", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off",
            "FORCE_SLOT": "pm", "FORCE_PILLAR": "poll", "FORCE_EXTRA": "", "DRY_RUN": "", "AUTOPOST_ALERT_MARKER": self.marker,
        }
        case = self

        class FixedNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return case.now if tz is None else case.now.astimezone(tz)

        self.sleep = mock.MagicMock()
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(main.sys, "argv", ["main.py"]),
            mock.patch("dotenv.load_dotenv", lambda *a, **k: None),
            mock.patch.object(main, "load_config", lambda dry_run: self.config),
            mock.patch.object(main, "datetime", FixedNow),
            mock.patch("autopost.publisher.requests.post", self.fake_post),
            mock.patch("autopost.publisher.time.sleep", self.sleep),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "draft_poll", lambda *a, **kw: self.draft),
            mock.patch.object(main, "review", self.fake_review),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- fakes ---------------------------------------------------------------------------------------------------------
    def fake_post(self, url, json=None, data=None, files=None, timeout=None):
        self.assertTrue(url.startswith("https://api.telegram.org/bot"), url)
        method = url.rsplit("/", 1)[-1]
        payload = dict(json or data or {})
        self.posts.append((method, payload))
        if method == "getChatMemberCount":
            return response({"ok": True, "result": 68})
        if method == "sendMessage":
            return response({"ok": True, "result": {"message_id": 900 + len(self.posts)}})
        if method.startswith("send") and str(payload.get("chat_id")) == "@chan":  # any send to the channel
            outcome = self.channel_answers.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        raise AssertionError(f"unexpected Telegram call {method} {payload}")

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        self.reviews += 1
        return Decision.APPROVED, draft

    # -- helpers -------------------------------------------------------------------------------------------------------
    def run_main(self, at=None, trigger="schedule", force=False) -> int:
        self.now = at or self.now
        env = {"GITHUB_EVENT_NAME": trigger, "FORCE_EXTRA": "true" if force else ""}
        if trigger == "schedule":  # P1.2c: the payload of the cron that is on time at this moment
            env.update(schedule_env(self.tmp.name, self.now))
        with mock.patch.dict(os.environ, env), self.assertLogs(level="INFO") as logs, mock.patch("builtins.print"):
            code = main.run()
        self.logs += logs.output
        return code

    def channel_posts(self):
        return [p for m, p in self.posts if m.startswith("send") and str(p.get("chat_id")) == "@chan"]

    def channel_methods(self):
        return [m for m, p in self.posts if m.startswith("send") and str(p.get("chat_id")) == "@chan"]

    def admin_texts(self):
        return [p["text"] for m, p in self.posts if m == "sendMessage" and str(p.get("chat_id")) == "42"]

    def records(self):
        return L.load(self.ledger_path)

    def record(self):
        return L.find(self.records(), SID)

    def assert_token_never_written(self):
        for name in os.listdir(self.tmp.name):
            path = os.path.join(self.tmp.name, name)
            if os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    self.assertNotIn(TOKEN, fh.read(), name)
        for text in self.admin_texts() + self.logs:
            self.assertNotIn(TOKEN, text)


UNCERTAIN_OUTCOMES = {
    "HTTP 502 HTML page": lambda: response(HTML_502, 502),
    "HTTP 500 Telegram JSON": lambda: response({"ok": False, "error_code": 500, "description": "Internal"}, 500),
    "ReadTimeout": lambda: requests.ReadTimeout(f"Read timed out {URL_WITH_TOKEN}"),
    "ConnectionError": lambda: requests.ConnectionError(f"Connection reset {URL_WITH_TOKEN}"),
    "ok=false on HTTP 200": lambda: response({"ok": False, "error_code": 400, "description": "x"}, 200),
    "ok=true without result": lambda: response({"ok": True}, 200),
    "ok=true, result without message_id": lambda: response({"ok": True, "result": {}}, 200),
    "ok=true, null result": lambda: response({"ok": True, "result": None}, 200),
}


class UncertainChannelSendFlowTests(WireFlowCase):
    def test_an_uncertain_send_leaves_the_slot_publishing_and_warns_the_admin(self):
        for name, outcome in UNCERTAIN_OUTCOMES.items():
            with self.subTest(name):
                self.ledger_path = os.path.join(self.tmp.name, f"ledger-{len(self.posts)}.json")
                os.environ["LEDGER_PATH"] = self.ledger_path
                before_channel, before_admin = len(self.channel_posts()), len(self.admin_texts())
                self.channel_answers = [outcome(), response({"ok": True, "result": {"message_id": 31}})]

                self.assertEqual(self.run_main(NOW), 1)

                self.assertEqual(len(self.channel_posts()) - before_channel, 1, "sent once, never resent")
                self.sleep.assert_not_called()
                rec = self.record()
                self.assertEqual(rec["status"], L.PUBLISHING)  # never failed
                self.assertEqual(rec["attempts"], 1)
                self.assertNotIn("reason", rec)
                self.assertTrue(rec.get("send_started"))
                alerts = self.admin_texts()[before_admin:]
                self.assertEqual(len(alerts), 1, alerts)
                self.assertIn("failed", alerts[0])
                self.assertIn("may or may not be in the channel", alerts[0])
                self.assertNotIn("Nothing was published", alerts[0])
                verdict = L.decide(self.records(), SID, trigger=L.SCHEDULE, now=BACKUP)
                self.assertEqual((verdict.run, verdict.uncertain), (False, True))
        self.assert_token_never_written()

    def test_after_an_uncertain_send_backup_scheduled_and_manual_runs_never_post(self):
        self.channel_answers = [response(HTML_502, 502)]
        self.assertEqual(self.run_main(NOW), 1)
        self.assertEqual(len(self.channel_posts()), 1)
        self.assertEqual(self.reviews, 1)
        admin_after_first = len(self.admin_texts())
        # If anything below did send to the channel, it would get a clean success: the test would see a 2nd POST.
        self.channel_answers = [response({"ok": True, "result": {"message_id": 31}}) for _ in range(5)]

        self.assertEqual(self.run_main(BACKUP), 0)  # the backup cron, inside posting hours
        self.assertEqual(self.run_main(LATER), 0)  # any later scheduled run
        self.assertEqual(self.run_main(LATER, trigger="workflow_dispatch"), 0)  # a manual run without extra_post

        self.assertEqual(len(self.channel_posts()), 1, "nothing more was sent to the channel")
        self.assertEqual(self.reviews, 1, "no new draft was offered for approval")
        notes = self.admin_texts()[admin_after_first:]
        warnings = [n for n in notes if "stopped while publishing" in n]
        self.assertEqual(len(warnings), 1, notes)  # the backup run alerts once, later runs stay quiet
        self.assertIn("It was not posted again. Check the channel.", warnings[0])
        self.assertIn("extra_post", warnings[0])
        rec = self.record()
        self.assertEqual((rec["status"], rec["attempts"], rec.get("alerted")), (L.PUBLISHING, 1, True))
        self.assertEqual(len(L.slot_records(self.records())), 1)
        self.assert_token_never_written()

        # Only a deliberate extra post (extra_post ticked) can post in that slot again, as its own record.
        self.assertEqual(self.run_main(LATER, trigger="workflow_dispatch", force=True), 0)
        self.assertEqual(len(self.channel_posts()), 2)
        self.assertEqual(self.reviews, 2)
        self.assertEqual([(r["slot_id"], r["status"]) for r in L.slot_records(self.records())],
                         [(SID, L.PUBLISHING), (SID + "+2", L.PUBLISHED)])

    def test_a_success_reply_without_message_id_still_leaves_the_slot_publishing(self):
        """ok=true with no usable message id is now an uncertain PublishError (not a KeyError through main.run's
        generic handler): _execute's own `except PublishError` keeps the slot publishing and never marks it failed."""
        self.channel_answers = [response({"ok": True, "result": {}}, 200)]
        self.assertEqual(self.run_main(NOW), 1)
        self.assertEqual(self.record()["status"], L.PUBLISHING)
        self.assertNotIn("reason", self.record())
        alert = self.admin_texts()[-1]
        self.assertIn("may or may not be in the channel", alert)
        self.assertIn("sendPoll accepted the request but its reply had no message id", alert)
        self.assertFalse([line for line in self.logs if "Unexpected failure" in line], "must not take the generic path")
        self.assertEqual(self.run_main(BACKUP), 0)
        self.assertEqual(len(self.channel_posts()), 1)


def tiny_png(colour):
    import io
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), colour).save(buffer, "PNG")
    return buffer.getvalue()


ALBUM_NOW = ist_utc(10, 5)  # Sunday 13 Dec 2026, 10:05 IST: the morning slot is the cheat sheet album
ALBUM_BACKUP = ist_utc(10, 40)
ALBUM_LATER = ist_utc(11, 30)
ALBUM_SID = "2026-12-13-1000-IST"


class AlbumRateLimitFlowTests(WireFlowCase):
    """A cheat-sheet album whose channel send gets a 429, through the real main.run(); slot and pillar are chosen
    by the clock (no FORCE_SLOT / FORCE_PILLAR), as for a real scheduled run."""

    def setUp(self):
        super().setUp()
        self.album = CheatSheetDraft(
            text="📚 This week's cheat sheet", headline="Agentic AI cheat sheet, week 50", cards=(),
            images=(tiny_png("red"), tiny_png("blue"), tiny_png("green")),
        )
        for patcher in (
            mock.patch.dict(os.environ, {"FORCE_SLOT": "", "FORCE_PILLAR": ""}),
            mock.patch.object(main, "week_lessons", lambda history, now, days=7: [{"lesson": n} for n in range(10)]),
            mock.patch.object(main, "draft_cheatsheet", self.fake_cheatsheet),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_cheatsheet(self, client, *, model, handle, pillar, history, now, practice_ctx=None):
        self.assertEqual(pillar.key, "cheatsheet")
        return self.album

    def album_record(self):
        return L.find(self.records(), ALBUM_SID)

    def test_an_album_429_leaves_the_slot_publishing_and_warns_the_admin(self):
        for retry_after in (5, 0, "soon"):
            with self.subTest(retry_after=retry_after):
                self.ledger_path = os.path.join(self.tmp.name, f"album-ledger-{len(self.posts)}.json")
                os.environ["LEDGER_PATH"] = self.ledger_path
                before, before_admin = len(self.channel_posts()), len(self.admin_texts())
                self.channel_answers = [rate_limited(retry_after),
                                        response({"ok": True, "result": [{"message_id": 51}, {"message_id": 52}]})]

                self.assertEqual(self.run_main(ALBUM_NOW), 1)

                self.assertEqual(self.channel_methods()[before:], ["sendMediaGroup"], "one album POST, never resent")
                self.sleep.assert_not_called()
                rec = self.album_record()
                self.assertEqual((rec["status"], rec["pillar"], rec["attempts"]), (L.PUBLISHING, "cheatsheet", 1))
                self.assertNotIn("reason", rec)  # never marked failed
                self.assertTrue(rec.get("send_started"))
                alerts = self.admin_texts()[before_admin:]
                self.assertEqual(len(alerts), 1, alerts)
                self.assertIn("may or may not be in the channel", alerts[0])
                self.assertIn("rate limited", alerts[0])
                self.assertNotIn("Nothing was published", alerts[0])
        self.assertEqual(self.reviews, 3)
        self.assert_token_never_written()

    def test_after_an_album_429_no_later_run_sends_and_only_extra_post_makes_a_new_record(self):
        self.channel_answers = [rate_limited(5)]
        self.assertEqual(self.run_main(ALBUM_NOW), 1)
        self.assertEqual(self.channel_methods(), ["sendMediaGroup"])
        admin_after_first = len(self.admin_texts())
        # Anything that did reach the channel now would succeed, so a stray send would show up as another POST.
        self.channel_answers = [response({"ok": True, "result": [{"message_id": 61}, {"message_id": 62}]})
                                for _ in range(5)]

        self.assertEqual(self.run_main(ALBUM_BACKUP), 0)  # the backup cron
        self.assertEqual(self.run_main(ALBUM_LATER), 0)  # a later scheduled run, still in the morning window
        self.assertEqual(self.run_main(ALBUM_LATER, trigger="workflow_dispatch"), 0)  # manual, no extra_post

        self.assertEqual(self.channel_methods(), ["sendMediaGroup"], "nothing more went to the channel")
        self.assertEqual(self.reviews, 1, "no new draft was offered for approval")
        self.sleep.assert_not_called()
        notes = self.admin_texts()[admin_after_first:]
        warnings = [n for n in notes if "stopped while publishing" in n]
        self.assertEqual(len(warnings), 1, notes)
        self.assertIn(ALBUM_SID, warnings[0])
        rec = self.album_record()
        self.assertEqual((rec["status"], rec["attempts"], rec.get("alerted")), (L.PUBLISHING, 1, True))
        self.assertEqual([r["slot_id"] for r in L.slot_records(self.records())], [ALBUM_SID])
        self.assert_token_never_written()

        # Only the forced extra post sends again, through approval, as its own record; the first stays publishing.
        self.assertEqual(self.run_main(ALBUM_LATER, trigger="workflow_dispatch", force=True), 0)
        self.assertEqual(self.channel_methods(), ["sendMediaGroup", "sendMediaGroup"])
        self.assertEqual(self.reviews, 2)
        self.assertEqual([(r["slot_id"], r["status"], r.get("message_id")) for r in L.slot_records(self.records())],
                         [(ALBUM_SID, L.PUBLISHING, None), (ALBUM_SID + "+2", L.PUBLISHED, 61)])


class DefiniteRefusalFlowTests(WireFlowCase):
    def test_a_4xx_refusal_marks_the_slot_failed_and_the_backup_run_retries_it(self):
        self.channel_answers = [response({"ok": False, "error_code": 400, "description": "Bad Request: poll invalid"}, 400)]
        self.assertEqual(self.run_main(NOW), 1)
        self.assertEqual(len(self.channel_posts()), 1)
        rec = self.record()
        self.assertEqual((rec["status"], rec["attempts"]), (L.FAILED, 1))
        self.assertIn("sendPoll error 400", rec["reason"])
        alert = self.admin_texts()[-1]
        self.assertIn("Nothing was published.", alert)
        self.assertNotIn("may or may not", alert)
        self.assert_token_never_written()

        # A refusal proves nothing was posted, so the backup cron's one automatic retry is safe.
        self.channel_answers = [response({"ok": True, "result": {"message_id": 31}})]
        self.assertEqual(self.run_main(BACKUP), 0)
        rec = self.record()
        self.assertEqual((rec["status"], rec["attempts"], rec["message_id"]), (L.PUBLISHED, 2, 31))
        self.assertEqual(len(self.channel_posts()), 2)

    def test_429_twice_on_the_channel_send_is_a_definite_failure(self):
        self.channel_answers = [rate_limited(5), rate_limited(5)]
        self.assertEqual(self.run_main(NOW), 1)
        self.assertEqual(len(self.channel_posts()), 2)
        self.sleep.assert_called_once_with(5)
        self.assertEqual(self.record()["status"], L.FAILED)
        self.assertIn("Nothing was published.", self.admin_texts()[-1])


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main()
