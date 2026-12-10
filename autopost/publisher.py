from __future__ import annotations

import json
import logging
import time

import requests

log = logging.getLogger(__name__)

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_RATE_LIMIT_WAIT = 60


class PublishError(RuntimeError):
    # True when the request got no answer (timeout, dropped connection): Telegram may or may not have acted on it.
    uncertain = False


class Telegram:
    """Minimal Telegram Bot API client. The token never appears in errors or logs."""

    def __init__(self, token: str):
        self._token = token

    def _call(self, method: str, payload: dict, http_timeout: float = 30, files: dict | None = None) -> object:
        url = API_URL.format(token=self._token, method=method)
        for attempt in (1, 2):
            try:
                if files:
                    # Uploads are multipart forms, so structured values (keyboards) travel as JSON strings.
                    form = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in payload.items()}
                    resp = requests.post(url, data=form, files=files, timeout=max(http_timeout, 60))
                else:
                    resp = requests.post(url, json=payload, timeout=http_timeout)
            except requests.RequestException as exc:
                # Never include the URL: it contains the bot token.
                error = PublishError(f"Telegram {method} request failed: {type(exc).__name__}")
                error.uncertain = True
                raise error from None
            try:
                data = resp.json()
            except ValueError:
                raise PublishError(f"Telegram {method} returned non-JSON (HTTP {resp.status_code})") from None

            if data.get("ok"):
                return data["result"]

            retry_after = (data.get("parameters") or {}).get("retry_after")
            if resp.status_code == 429 and retry_after and attempt == 1:
                wait = min(int(retry_after), MAX_RATE_LIMIT_WAIT)
                log.warning("Rate limited by Telegram; sleeping %ds", wait)
                time.sleep(wait)
                continue
            raise PublishError(f"Telegram {method} error {data.get('error_code')}: {data.get('description')}")
        raise PublishError(f"Telegram {method} failed")

    def send_message(
        self, chat_id: str, text: str, reply_markup: dict | None = None, *, preview: bool = True, silent: bool = False
    ) -> int:
        """Send an HTML message (preview=False hides the link preview card; silent=True makes no sound). Returns the new message id."""
        payload: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if silent:
            payload["disable_notification"] = True
        if not preview:
            payload["link_preview_options"] = {"is_disabled": True}
        result = self._call("sendMessage", payload)
        return int(result["message_id"])  # type: ignore[index]

    def pin_message(self, chat_id: str, message_id: int) -> None:
        """Pin a message without notifying anyone. The bot needs the 'Pin messages' admin right."""
        self._call("pinChatMessage", {"chat_id": chat_id, "message_id": message_id, "disable_notification": True})

    def get_member_count(self, chat_id: str) -> int:
        """Number of subscribers of a channel."""
        return int(self._call("getChatMemberCount", {"chat_id": chat_id}))  # type: ignore[arg-type]

    def send_photo(self, chat_id: str, image: bytes, caption: str, reply_markup: dict | None = None) -> int:
        """Send a PNG with an HTML caption (Telegram allows 1024 characters). Returns the message id."""
        payload: dict = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        result = self._call("sendPhoto", payload, files={"photo": ("card.png", image, "image/png")})
        return int(result["message_id"])  # type: ignore[index]

    def send_document(self, chat_id: str, data: bytes, filename: str, caption: str = "") -> int:
        """Send a file as-is (an image sent this way is not recompressed). Returns the message id."""
        payload: dict = {"chat_id": chat_id}
        if caption:
            payload["caption"] = caption
        result = self._call("sendDocument", payload, files={"document": (filename, data, "image/png")})
        return int(result["message_id"])  # type: ignore[index]

    def send_video(self, chat_id: str, data: bytes, filename: str, caption: str = "", *, width: int = 1080, height: int = 1920) -> int:
        """Send an MP4 as a video (streamable, 9:16). Telegram allows 50 MB from bots. Returns the message id."""
        payload: dict = {"chat_id": chat_id, "supports_streaming": "true", "width": width, "height": height}
        if caption:
            payload.update({"caption": caption, "parse_mode": "HTML"})
        result = self._call("sendVideo", payload, files={"video": (filename, data, "video/mp4")}, http_timeout=120)
        return int(result["message_id"])  # type: ignore[index]

    def send_media_group(self, chat_id: str, images: list[bytes], caption: str) -> int:
        """Send 2-10 PNGs as one swipeable album; the caption goes on the first. Returns the first message id."""
        media = [{"type": "photo", "media": f"attach://card{i}"} for i in range(len(images))]
        media[0].update({"caption": caption, "parse_mode": "HTML"})
        files = {f"card{i}": (f"card{i}.png", image, "image/png") for i, image in enumerate(images)}
        result = self._call("sendMediaGroup", {"chat_id": chat_id, "media": media}, files=files)
        return int(result[0]["message_id"])  # type: ignore[index]

    def send_poll(
        self,
        chat_id: str,
        question: str,
        options: list[str],
        reply_markup: dict | None = None,
        *,
        correct_option_id: int | None = None,
        explanation: str = "",
    ) -> int:
        """Send a single-answer poll (anonymous, as channels require), or a quiz when correct_option_id is given.

        A quiz shows the explanation after someone votes. Returns the message id.
        """
        payload: dict = {
            "chat_id": chat_id,
            "question": question,
            "options": [{"text": option} for option in options],
            "is_anonymous": True,
        }
        if correct_option_id is not None:
            payload.update({"type": "quiz", "correct_option_id": correct_option_id, "explanation": explanation})
        if reply_markup:
            payload["reply_markup"] = reply_markup
        result = self._call("sendPoll", payload)
        return int(result["message_id"])  # type: ignore[index]

    def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        """Long-poll for button taps."""
        payload: dict = {"timeout": timeout, "allowed_updates": ["callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload, http_timeout=timeout + 15)  # type: ignore[return-value]

    def answer_callback_query(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def clear_keyboard(self, chat_id: str, message_id: int) -> None:
        self._call(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
        )
