"""Logging setup with mandatory secret redaction.

The bot token must never reach a log sink, including URLs logged by HTTP
libraries, tracebacks, or accidental debug prints.
"""
from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

_TOKEN_RE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b")
_BOT_URL_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+", re.IGNORECASE)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(telegram_bot_token|bot_token|token|authorization)\s*[=:]\s*([^\s,;\"']+)"
)
# URLs are redacted from logs as well: user links are private.
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_REDACTED = "<REDACTED>"


class SecretRedactionFilter(logging.Filter):
    """Redact known secrets and Telegram-token-shaped strings from log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        # Longest first so partial overlaps cannot leave a suffix behind.
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    @staticmethod
    def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
        result = str(text)
        for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
            result = result.replace(secret, _REDACTED)
        result = _TOKEN_RE.sub(_REDACTED, result)
        result = _BOT_URL_RE.sub(f"bot{_REDACTED}", result)
        result = _URL_RE.sub("<URL>", result)
        result = _SECRET_ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}={_REDACTED}", result)
        return result

    def redact(self, text: str) -> str:
        return self.redact_text(text, self._secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive against bad log calls
            message = str(record.msg)
        cleaned = self.redact(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = None
        if record.exc_info:
            # Format the traceback once, redact it, and store it as plain text.
            formatter = logging.Formatter()
            exc_text = formatter.formatException(record.exc_info)
            record.exc_text = self.redact(exc_text)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self.redact(record.stack_info)
        return True


def setup_logging(
    *,
    level: str = "INFO",
    token: str | None = None,
    log_file: Path | None = None,
    stream: TextIO | None = None,
    replace_handlers: bool = True,
) -> SecretRedactionFilter:
    """Configure console/file logging. Safe to call more than once in tests."""
    redaction_filter = SecretRedactionFilter([token] if token else [])
    root = logging.getLogger()
    if replace_handlers:
        for handler in list(root.handlers):
            root.removeHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(stream or sys.stderr)
    console.setFormatter(formatter)
    console.addFilter(redaction_filter)
    root.addHandler(console)

    if log_file is not None:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redaction_filter)
        root.addHandler(file_handler)

    # Third-party loggers are noisy and may include request URLs.
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.client").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.INFO)
    logging.getLogger("yt_dlp").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    # Attach the filter to pre-existing handlers too (pytest/caplog, embedded use).
    for handler in root.handlers:
        if redaction_filter not in handler.filters:
            handler.addFilter(redaction_filter)
    return redaction_filter
