"""Application configuration loaded from environment / .env.

Secrets are stored as ``SecretStr`` and never included in repr/log output.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CLOUD_MAX_INPUT_MB = 20
CLOUD_MAX_OUTPUT_MB = 50
LOCAL_MAX_INPUT_MB = 2000
LOCAL_MAX_OUTPUT_MB = 2000

_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_WEBHOOK_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


class Settings(BaseSettings):
    """Runtime settings. All fields can be set with upper-case env variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    # --- Telegram ---------------------------------------------------------
    telegram_bot_token: SecretStr
    bot_language: Literal["ar", "en"] = "ar"
    bot_mode: Literal["polling", "webhook"] = "polling"

    telegram_api_base_url: str | None = None
    telegram_local_mode: bool = False

    telegram_webhook_url: str | None = None
    telegram_webhook_secret: SecretStr | None = None
    telegram_webhook_host: str = "0.0.0.0"
    telegram_webhook_port: int = Field(default=8080, ge=1, le=65535)
    telegram_webhook_path: str = "/telegram/webhook"

    # --- Limits -----------------------------------------------------------
    max_input_file_mb: int | None = Field(default=None, ge=1)
    max_output_file_mb: int | None = Field(default=None, ge=1)
    # Safety cap for intermediate audio-only downloads (before conversion).
    # Defaults to 4x the output limit, capped at 2000 MB.
    max_source_download_mb: int | None = Field(default=None, ge=1, le=LOCAL_MAX_INPUT_MB)
    max_duration_seconds: int = Field(default=3600, ge=1, le=86400)
    max_url_length: int = Field(default=2048, ge=32, le=8192)

    # --- Concurrency / backpressure --------------------------------------
    max_concurrent_jobs: int = Field(default=2, ge=1, le=16)
    max_concurrent_analyses: int = Field(default=4, ge=1, le=64)
    queue_max_size: int = Field(default=50, ge=1, le=1000)
    max_active_jobs_per_user: int = Field(default=1, ge=1, le=8)
    # "Action" limiter: only expensive actions (URL analysis, file uploads).
    user_rate_limit_per_minute: int = Field(default=12, ge=1, le=600)
    user_rate_burst: int = Field(default=4, ge=1, le=100)
    # "Interactive" limiter: navigation (callbacks / plain messages). Generous
    # enough that normal menu use never triggers it; commands are exempt.
    interactive_rate_limit_per_minute: int = Field(default=240, ge=10, le=6000)
    interactive_rate_burst: int = Field(default=40, ge=4, le=500)

    # --- Storage / cache --------------------------------------------------
    storage_dir: Path = Path("data")
    stale_job_age_seconds: int = Field(default=7200, ge=60)
    cleanup_interval_seconds: int = Field(default=600, ge=10)
    min_free_disk_mb: int = Field(default=512, ge=16)
    # Workers pause before starting a new job when available RAM drops below this
    # value (0 disables the gate). Prevents OOM on small VPS under load.
    min_available_memory_mb: int = Field(default=150, ge=0, le=65536)
    analysis_cache_size: int = Field(default=128, ge=1, le=10000)
    analysis_cache_ttl_seconds: int = Field(default=600, ge=1, le=86400)

    # --- Media tools ------------------------------------------------------
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    ytdlp_bin: str | None = None
    ytdlp_timeout_seconds: int = Field(default=45, ge=3, le=300)
    ytdlp_socket_timeout_seconds: int = Field(default=15, ge=3, le=120)
    ytdlp_max_retries: int = Field(default=3, ge=0, le=20)
    # Concurrent DASH/HLS fragment downloads (yt-dlp -N).
    ytdlp_concurrent_fragments: int = Field(default=8, ge=1, le=16)
    # Bounded cache of raw yt-dlp info JSON reused by --load-info-json so a
    # download does not repeat the (slow) extraction.
    info_cache_entries: int = Field(default=8, ge=0, le=64)
    info_cache_max_mb: int = Field(default=16, ge=1, le=128)
    # Direct HTTP downloader for URLs whose path names a media file. Probes
    # with HEAD (fallback: 1-byte Range GET); falls back to yt-dlp if the URL
    # is not a plain media file. Same SSRF/DNS-pinning policy as the yt-dlp path.
    direct_download_enabled: bool = True
    direct_probe_timeout_seconds: int = Field(default=10, ge=2, le=60)
    direct_max_redirects: int = Field(default=5, ge=0, le=10)
    download_timeout_seconds: int = Field(default=1800, ge=10, le=14400)
    conversion_timeout_seconds: int = Field(default=1800, ge=10, le=14400)
    probe_timeout_seconds: int = Field(default=20, ge=2, le=300)
    ffmpeg_threads: int = Field(default=0, ge=0, le=128)
    # Thread cap for VP9/WebM encoding when FFMPEG_THREADS=0 (auto). Measured:
    # 4 threads cuts peak RSS ~100MB with no wall-time penalty.
    ffmpeg_vp9_threads: int = Field(default=4, ge=0, le=64)
    # Optional post-conversion ffprobe to log the real audio bitrate. Off by
    # default: it adds 0.3-1.9s to every audio conversion for a log line only.
    audio_bitrate_verify: bool = False
    # Native FFmpeg AAC encoder coder mode: fast (default, ~2x faster, same
    # bitrate/size) or twoloop (the old FFmpeg default).
    ffmpeg_aac_coder: str = "fast"
    ytdlp_proxy: str | None = None
    # Optional per-site proxies for regions where a platform geo-blocks the
    # operator's network (e.g. TikTok returns 10231 cross_border_violation).
    # When set for a matching URL, yt-dlp uses that proxy instead of the guard.
    tiktok_proxy: str | None = None
    instagram_proxy: str | None = None
    # YouTube demands a sign-in from VPN/datacenter IPs ("Sign in to confirm
    # you're not a bot"). A per-site proxy routes YouTube through a clean exit
    # while the rest of the traffic (e.g. TikTok via a system VPN) keeps its path.
    youtube_proxy: str | None = None
    ytdlp_cookies_file: Path | None = None
    # Read cookies straight from a local browser profile instead of exporting
    # a Netscape cookies.txt: "firefox", "chrome", "edge", "brave", "chromium",
    # optionally with a profile ("firefox:default-release").
    ytdlp_cookies_from_browser: str | None = None
    # Localhost filtering proxy that blocks private/loopback targets for every
    # yt-dlp HTTP request (including redirects and DNS rebinding).
    # Ignored when YTDLP_PROXY is set, because that proxy is operator-managed.
    ytdlp_egress_guard: bool = True
    # Self-updating yt-dlp: platforms change constantly, so the bot checks PyPI
    # for a newer yt-dlp and installs it in the background while idle.
    ytdlp_auto_update: bool = True
    ytdlp_update_interval_hours: int = Field(default=6, ge=0, le=168)  # 0 disables
    ytdlp_update_timeout_seconds: int = Field(default=180, ge=30, le=900)
    # Optional extra yt-dlp arguments for operator workarounds (shlex-split).
    ytdlp_extra_args: str = ""

    # --- UX / logging -----------------------------------------------------
    progress_update_interval_seconds: float = Field(default=3.0, ge=0.5, le=60)
    log_level: str = "INFO"
    log_file: Path | None = None

    # ------------------------------------------------------------------
    # Validators
    # ------------------------------------------------------------------
    @field_validator("telegram_bot_token")
    @classmethod
    def _validate_token(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if not _TOKEN_RE.fullmatch(raw):
            # Never include the value in the error message.
            raise ValueError("TELEGRAM_BOT_TOKEN has an invalid format")
        return value

    @field_validator("telegram_api_base_url")
    @classmethod
    def _validate_api_base(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+", value):
            raise ValueError("TELEGRAM_API_BASE_URL must start with http:// or https://")
        return value

    @field_validator("youtube_proxy", "ytdlp_cookies_from_browser", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("ytdlp_cookies_from_browser")
    @classmethod
    def _validate_cookies_from_browser(cls, value: str | None) -> str | None:
        if value is None:
            return None
        spec = value.strip()
        if not spec or spec.startswith("-"):
            raise ValueError(
                "YTDLP_COOKIES_FROM_BROWSER must name a browser (e.g. firefox, chrome, edge)"
            )
        return spec

    @field_validator("ffmpeg_aac_coder")
    @classmethod
    def _validate_aac_coder(cls, value: str) -> str:
        from .ffmpeg import normalize_aac_coder

        return normalize_aac_coder(value or "")

    @field_validator("telegram_webhook_path")
    @classmethod
    def _validate_webhook_path(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("/") or any(ch.isspace() for ch in value):
            raise ValueError("TELEGRAM_WEBHOOK_PATH must start with '/' and contain no spaces")
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        value = value.upper()
        if value not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
            raise ValueError("LOG_LEVEL must be one of CRITICAL/ERROR/WARNING/INFO/DEBUG")
        return value

    @model_validator(mode="after")
    def _validate_mode_and_limits(self) -> "Settings":
        if self.bot_mode == "webhook":
            if not self.telegram_webhook_url:
                raise ValueError("TELEGRAM_WEBHOOK_URL is required when BOT_MODE=webhook")
            allowed_scheme = ("http://", "https://") if self.telegram_local_mode else ("https://",)
            if not self.telegram_webhook_url.startswith(allowed_scheme):
                raise ValueError(
                    "TELEGRAM_WEBHOOK_URL must use HTTPS (HTTP is only allowed in local Bot API mode)"
                )
            if self.telegram_webhook_secret is None:
                raise ValueError("TELEGRAM_WEBHOOK_SECRET is required when BOT_MODE=webhook")
            if not _WEBHOOK_SECRET_RE.fullmatch(self.telegram_webhook_secret.get_secret_value()):
                raise ValueError(
                    "TELEGRAM_WEBHOOK_SECRET may only contain A-Z, a-z, 0-9, '_' and '-' (max 256 chars)"
                )

        if self.telegram_local_mode and not self.telegram_api_base_url:
            raise ValueError("TELEGRAM_API_BASE_URL is required when TELEGRAM_LOCAL_MODE=true")
        max_in = LOCAL_MAX_INPUT_MB if self.telegram_local_mode else CLOUD_MAX_INPUT_MB
        max_out = LOCAL_MAX_OUTPUT_MB if self.telegram_local_mode else CLOUD_MAX_OUTPUT_MB
        if self.max_input_file_mb is not None and self.max_input_file_mb > max_in:
            raise ValueError(
                f"MAX_INPUT_FILE_MB cannot exceed {max_in} MB in the selected Telegram API mode"
            )
        if self.max_output_file_mb is not None and self.max_output_file_mb > max_out:
            raise ValueError(
                f"MAX_OUTPUT_FILE_MB cannot exceed {max_out} MB in the selected Telegram API mode"
            )
        return self

    # ------------------------------------------------------------------
    # Safe derived properties
    # ------------------------------------------------------------------
    @property
    def token(self) -> str:
        return self.telegram_bot_token.get_secret_value()

    @property
    def webhook_secret(self) -> str | None:
        return self.telegram_webhook_secret.get_secret_value() if self.telegram_webhook_secret else None

    @property
    def is_local_api(self) -> bool:
        return self.telegram_local_mode

    @property
    def max_input_mb(self) -> int:
        if self.max_input_file_mb is not None:
            return self.max_input_file_mb
        return LOCAL_MAX_INPUT_MB if self.telegram_local_mode else CLOUD_MAX_INPUT_MB

    @property
    def max_output_mb(self) -> int:
        if self.max_output_file_mb is not None:
            return self.max_output_file_mb
        return LOCAL_MAX_OUTPUT_MB if self.telegram_local_mode else CLOUD_MAX_OUTPUT_MB

    @property
    def max_input_bytes(self) -> int:
        return self.max_input_mb * 1024 * 1024

    @property
    def max_output_bytes(self) -> int:
        return self.max_output_mb * 1024 * 1024

    @property
    def max_source_mb(self) -> int:
        if self.max_source_download_mb is not None:
            return self.max_source_download_mb
        return min(LOCAL_MAX_INPUT_MB, self.max_output_mb * 4)

    @property
    def max_source_bytes(self) -> int:
        return self.max_source_mb * 1024 * 1024

    @property
    def min_free_disk_bytes(self) -> int:
        return self.min_free_disk_mb * 1024 * 1024

    @property
    def min_available_memory_bytes(self) -> int:
        return self.min_available_memory_mb * 1024 * 1024

    @property
    def info_cache_max_bytes(self) -> int:
        return self.info_cache_max_mb * 1024 * 1024

    @property
    def ytdlp_command(self) -> list[str]:
        if self.ytdlp_bin:
            return [self.ytdlp_bin]
        return [sys.executable, "-m", "yt_dlp"]

    @property
    def ytdlp_extra_arg_list(self) -> list[str]:
        import shlex

        raw = (self.ytdlp_extra_args or "").strip()
        if not raw:
            return []
        return [part for part in shlex.split(raw) if part]

    @property
    def work_root(self) -> Path:
        return (self.storage_dir / "work").resolve()

    @property
    def storage_salt(self) -> str:
        """Non-reversible salt derived from the token, used to hash user IDs in paths."""
        import hashlib

        return hashlib.sha256(("mediabot-path:" + self.token).encode("utf-8")).hexdigest()
