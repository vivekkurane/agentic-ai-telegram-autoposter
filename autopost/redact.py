"""Blank credentials out of any text that leaves the run (Telegram alerts, log lines quoted in them).

Standard library only: the workflow's alert step imports this when installing the dependencies may have failed.
Two layers: the exact values of the secrets this run holds, then the shapes of known tokens and keys, so a value that
was cut, encoded or never passed in is still caught when it looks like a credential.
"""
from __future__ import annotations

import os
import re

# Environment variables whose values are credentials or private IDs. SECRET_* are passed to the alert step only so
# their values can be blanked.
SECRET_ENV_NAMES = (
    "TELEGRAM_BOT_TOKEN", "ADMIN_CHAT_ID", "TELEGRAM_CHANNEL_ID", "ANTHROPIC_API_KEY",
    "TAVILY_API_KEY", "TAVILY_API_KEY_2", "GITHUB_TOKEN",
)
MIN_SECRET_CHARS = 4  # shorter values would blank ordinary words and numbers

PATTERNS = (
    # Telegram bot token, also right after "/bot" in a request URL (no word boundary there, hence the digit look-behind).
    (re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}"), "[redacted bot token]"),
    (re.compile(r"(api\.telegram\.org/bot)[^/\s]+"), r"\1[redacted]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"), "[redacted key]"),
    (re.compile(r"\btvly-[A-Za-z0-9_-]{8,}"), "[redacted key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[redacted token]"),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password|authorization)(\s*[=:]\s*)(\S+)"), r"\1\2[redacted]"),
)


def secret_values(values) -> list[str]:
    """Clean list of exact values to blank, longest first (so a value containing another is blanked whole)."""
    cleaned = {str(v).strip() for v in values if v}
    return sorted((v for v in cleaned if len(v) >= MIN_SECRET_CHARS), key=len, reverse=True)


def env_secrets(env=None) -> list[str]:
    """The secret values present in an environment: the known names plus every SECRET_* variable."""
    env = os.environ if env is None else env
    names = list(SECRET_ENV_NAMES) + [name for name in env if name.startswith("SECRET_")]
    return secret_values(env.get(name, "") for name in names)


def redact(text: str, secrets=()) -> str:
    for value in secrets:
        text = text.replace(value, "[redacted]")
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return text
