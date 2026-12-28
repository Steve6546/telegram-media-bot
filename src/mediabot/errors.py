"""Domain exceptions with stable user-facing message keys.

Internal details are kept in ``detail`` for logs only; handlers show localized
messages derived from ``user_key`` and ``params``.
"""
from __future__ import annotations

import re
from typing import Any

_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_TOKEN_RE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b")
_QUERYISH_RE = re.compile(r"(?i)\b(?:token|sig|signature|key|expire|ip|sparams|authorization)\s*[=:]\s*\S+")


def safe_detail(text: object, *, limit: int = 300) -> str:
    """Return a log-safe one-line summary of an internal error message.

    URLs, token shapes and query-like secrets are removed before truncation so
    the operator can diagnose failures without leaking user links or secrets.
    """
    raw = str(text or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    raw = _URL_RE.sub("<url>", raw)
    raw = _TOKEN_RE.sub("<token>", raw)
    raw = _QUERYISH_RE.sub(lambda m: m.group(0).split("=", 1)[0].split(":", 1)[0] + "=<redacted>", raw)
    cleaned = " ".join(raw.split())
    return cleaned[:limit]


class MediaBotError(Exception):
    """Base class for expected, user-presentable errors."""

    default_key = "generic"
    default_params: dict[str, Any] = {}

    def __init__(
        self,
        detail: str = "",
        *,
        user_key: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.detail = detail
        self.user_key = user_key or self.default_key
        self.params: dict[str, Any] = {**self.default_params, **(params or {})}
        super().__init__(detail or self.user_key)


class ConfigurationError(MediaBotError):
    default_key = "configuration"


class InvalidInputError(MediaBotError):
    default_key = "invalid_input"


class InvalidUrlError(InvalidInputError):
    default_key = "invalid_url"


class BlockedUrlError(InvalidUrlError):
    """The URL points to a private/loopback/local network address (SSRF guard)."""

    default_key = "url_blocked"


class UrlUnreachableError(MediaBotError):
    default_key = "url_unreachable"


class UnsupportedPlatformError(MediaBotError):
    default_key = "unsupported_url"


class PlaylistNotSupportedError(MediaBotError):
    default_key = "playlist_not_supported"


class LiveStreamNotSupportedError(MediaBotError):
    default_key = "live_not_supported"


class AuthRequiredError(MediaBotError):
    default_key = "auth_required"


class ProviderBlockedError(MediaBotError):
    """The source site refused the request (bot check, 403, rate limit)."""

    default_key = "provider_blocked"


class BotCheckError(ProviderBlockedError):
    """The site demands a login because it flags the operator's network (VPN/datacenter IP)."""

    default_key = "bot_check"


class GeoBlockedError(MediaBotError):
    """The source site blocks the operator's network region (e.g. TikTok 10231/10204)."""

    default_key = "geo_blocked"


class MediaUnavailableError(MediaBotError):
    default_key = "media_unavailable"


class AnalysisTimeoutError(MediaBotError):
    default_key = "analysis_timeout"


class MediaTooLongError(MediaBotError):
    default_key = "media_too_long"


class FileTooLargeError(MediaBotError):
    default_key = "file_too_large"


class SourceTooLargeError(MediaBotError):
    """An intermediate source download exceeded the safety cap."""

    default_key = "source_too_large"


class CorruptMediaError(MediaBotError):
    default_key = "corrupt_media"


class NoAudioStreamError(MediaBotError):
    default_key = "no_audio"


class NoVideoStreamError(MediaBotError):
    default_key = "no_video"


class UnsupportedFormatError(MediaBotError):
    default_key = "unsupported_format"


class ProcessOutputLimitError(MediaBotError):
    """A child process produced more stdout than the configured safety limit."""

    default_key = "download_failed"


class FileReceiveError(MediaBotError):
    """Receiving an uploaded file from Telegram failed."""

    default_key = "file_download_failed"


class DownloadError(MediaBotError):
    default_key = "download_failed"


class DownloadTimeoutError(DownloadError):
    default_key = "download_timeout"


class ConversionError(MediaBotError):
    default_key = "conversion_failed"


class ConversionTimeoutError(ConversionError):
    default_key = "conversion_timeout"


class OutputTooLargeError(MediaBotError):
    default_key = "output_too_large"


class QueueFullError(MediaBotError):
    default_key = "queue_full"


class UserConcurrencyError(MediaBotError):
    default_key = "user_busy"


class DuplicateJobError(MediaBotError):
    default_key = "duplicate_job"


class JobCancelledError(MediaBotError):
    default_key = "cancelled"


class RateLimitedError(MediaBotError):
    default_key = "rate_limited"


class StorageError(MediaBotError):
    default_key = "storage"


class TelegramDeliveryError(MediaBotError):
    default_key = "delivery_failed"
