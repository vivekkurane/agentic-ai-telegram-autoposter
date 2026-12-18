from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from . import brand as B

log = logging.getLogger(__name__)

# Requirements allow claude-3-7-sonnet-latest or claude-sonnet-4-6. Override with ANTHROPIC_MODEL.
DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_HANDLE = B.TELEGRAM_HANDLE
DEFAULT_HISTORY_PATH = "history.json"
DEFAULT_APPROVAL_TIMEOUT_MIN = 60


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    anthropic_api_key: str
    tavily_api_keys: tuple[str, ...]  # primary first, optional backup second
    telegram_bot_token: str | None
    telegram_channel_id: str | None
    model: str
    channel_handle: str
    history_path: str
    require_approval: bool
    admin_chat_id: str | None
    approval_timeout_min: int


def _env(name: str) -> str:
    # Secrets pasted into GitHub often carry trailing whitespace/newlines.
    return os.getenv(name, "").strip()


def _flag(name: str, default: bool) -> bool:
    value = _env(name).lower()
    if not value:
        return default
    return value not in ("0", "false", "no", "off")


APPROVAL_IGNORED = "REQUIRE_APPROVAL=false is ignored: every post needs admin approval"


def approval_turned_off() -> bool:
    """True when REQUIRE_APPROVAL asks to skip approval. It is never honoured; only a warning is shown."""
    return not _flag("REQUIRE_APPROVAL", True)


def load_config(dry_run: bool) -> Config:
    # Approval is always required (P1.2 rev 2 §A): the variable can no longer turn it off.
    if approval_turned_off():
        log.warning(APPROVAL_IGNORED)

    required = ["ANTHROPIC_API_KEY", "TAVILY_API_KEY"]
    if not dry_run:
        required += ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID", "ADMIN_CHAT_ID"]
    missing = [name for name in required if not _env(name)]
    if missing:
        raise ConfigError("Missing required environment variables: " + ", ".join(missing))

    timeout_raw = _env("APPROVAL_TIMEOUT_MIN")
    try:
        timeout_min = int(timeout_raw) if timeout_raw else DEFAULT_APPROVAL_TIMEOUT_MIN
    except ValueError:
        raise ConfigError(f"APPROVAL_TIMEOUT_MIN must be a whole number of minutes, got {timeout_raw!r}") from None
    if timeout_min < 1:
        raise ConfigError("APPROVAL_TIMEOUT_MIN must be at least 1")

    channel_id = _env("TELEGRAM_CHANNEL_ID") or None
    # The footer needs a public @username even if the channel id is numeric.
    if channel_id and channel_id.startswith("@"):
        handle = channel_id
    else:
        handle = _env("CHANNEL_HANDLE") or DEFAULT_HANDLE

    return Config(
        anthropic_api_key=_env("ANTHROPIC_API_KEY"),
        # Optional backup key; skip it if it is blank or the same as the primary.
        tavily_api_keys=tuple(dict.fromkeys(k for k in (_env("TAVILY_API_KEY"), _env("TAVILY_API_KEY_2")) if k)),
        telegram_bot_token=_env("TELEGRAM_BOT_TOKEN") or None,
        telegram_channel_id=channel_id,
        model=_env("ANTHROPIC_MODEL") or DEFAULT_MODEL,
        channel_handle=handle,
        history_path=_env("HISTORY_PATH") or DEFAULT_HISTORY_PATH,
        require_approval=True,
        admin_chat_id=_env("ADMIN_CHAT_ID") or None,
        approval_timeout_min=timeout_min,
    )
