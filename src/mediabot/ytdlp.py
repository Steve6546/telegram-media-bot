"""yt-dlp integration: URL analysis and streaming downloads as child processes.

Running yt-dlp as a subprocess (rather than in-process) isolates crashes and
allows the bot to terminate the entire process tree immediately on cancel or
timeout, while progress is consumed line-by-line with bounded memory.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit

from .cache import InfoJsonCache
from .config import Settings
from .egress import EgressGuardProxy
from .errors import (
    AnalysisTimeoutError,
    AuthRequiredError,
    BlockedUrlError,
    BotCheckError,
    DownloadError,
    DownloadTimeoutError,
    FileTooLargeError,
    InvalidUrlError,
    JobCancelledError,
    LiveStreamNotSupportedError,
    MediaUnavailableError,
    PlaylistNotSupportedError,
    ProcessOutputLimitError,
    ProviderBlockedError,
    GeoBlockedError,
    UnsupportedFormatError,
    UnsupportedPlatformError,
    UrlUnreachableError,
    safe_detail,
)
from .models import MediaFormat, MediaInfo, ProgressUpdate
from .process import CancellationToken, run_streaming_process
from .security import strip_control_chars

logger = logging.getLogger(__name__)

DownloadProgressCallback = Callable[[ProgressUpdate], Awaitable[None]]

_PROGRESS_PREFIX = "MEDIABOT_PROGRESS "
_FILE_PREFIX = "MEDIABOT_FILE "


def _clean_text(value: object, *, limit: int, fallback: str) -> str:
    raw = str(value or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = " ".join(strip_control_chars(raw).split())
    if not text:
        return fallback
    return text[:limit]


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        number = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def _format_from_raw(raw: dict) -> MediaFormat | None:
    ext = str(raw.get("ext") or "").strip().lower()
    protocol = str(raw.get("protocol") or "").strip().lower()
    if not ext or ext == "mhtml" or protocol == "mhtml":
        return None
    format_id = str(raw.get("format_id") or "").strip()[:80]
    if not format_id:
        return None
    vcodec = raw.get("vcodec")
    acodec = raw.get("acodec")
    vcodec = str(vcodec).strip()[:60] if vcodec is not None else None
    acodec = str(acodec).strip()[:60] if acodec is not None else None
    filesize = _optional_int(raw.get("filesize")) or _optional_int(raw.get("filesize_approx"))
    fmt = MediaFormat(
        format_id=format_id,
        ext=ext[:12],
        width=_optional_int(raw.get("width")),
        height=_optional_int(raw.get("height")),
        vcodec=vcodec,
        acodec=acodec,
        fps=_optional_float(raw.get("fps")),
        filesize=filesize,
        tbr=_optional_float(raw.get("tbr")),
        abr=_optional_float(raw.get("abr")),
        protocol=protocol[:30] or None,
        note=_clean_text(raw.get("format_note"), limit=40, fallback="") or None,
    )
    if not (fmt.has_video or fmt.has_audio):
        return None
    return fmt


class YtDlpService:
    # Site-specific format selection. TikTok offers watermark-free combined
    # mp4 formats (play / bitrateInfo) plus a watermarked "download" variant
    # and separate audio-only formats; the generic bestvideo+bestaudio
    # selector can pick a watermarked or video-only stream. Prefer the
    # no-watermark combined mp4 with audio.
    TIKTOK_BEST_SELECTOR = (
        "best[ext=mp4][vcodec!=none][acodec!=none][format_id!^=download]"
        "/best[ext=mp4][vcodec!=none][acodec!=none]"
        "/best[ext=mp4]/best"
    )
    _TIKTOK_HOSTS = ("tiktok.com", "tiktokv.com", "douyin.com")
    _INSTAGRAM_HOSTS = ("instagram.com", "instagr.am", "cdninstagram.com")
    _YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")

    def __init__(self, settings: Settings, *, egress_proxy: EgressGuardProxy | None = None) -> None:
        self.settings = settings
        self._base_cmd = settings.ytdlp_command
        self._egress_proxy = egress_proxy
        # Raw info JSON from the last analysis, reused by --load-info-json so a
        # download does not repeat the extractor round-trips (8-11s on YouTube).
        self._info_cache = InfoJsonCache(
            max_entries=settings.info_cache_entries,
            max_total_bytes=settings.info_cache_max_bytes,
            ttl=settings.analysis_cache_ttl_seconds,
        )
        if settings.ytdlp_proxy and settings.ytdlp_egress_guard:
            logger.warning(
                "YTDLP_PROXY is set: the built-in egress guard is disabled; "
                "the configured proxy is trusted for private-network filtering"
            )
        if settings.tiktok_proxy or settings.instagram_proxy or settings.youtube_proxy:
            logger.info(
                "per-site proxy configured (tiktok=%s, instagram=%s, youtube=%s): those domains bypass the egress guard",
                "on" if settings.tiktok_proxy else "off",
                "on" if settings.instagram_proxy else "off",
                "on" if settings.youtube_proxy else "off",
            )

    @staticmethod
    def _host_matches(url: str | None, suffixes: tuple[str, ...]) -> bool:
        if not url:
            return False
        try:
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        return any(host == s or host.endswith("." + s) for s in suffixes)

    @classmethod
    def _is_tiktok_url(cls, url: str | None) -> bool:
        return cls._host_matches(url, cls._TIKTOK_HOSTS)

    @classmethod
    def _is_instagram_url(cls, url: str | None) -> bool:
        return cls._host_matches(url, cls._INSTAGRAM_HOSTS)

    @classmethod
    def _is_youtube_url(cls, url: str | None) -> bool:
        return cls._host_matches(url, cls._YOUTUBE_HOSTS)

    async def _proxy_args(self, url: str | None = None) -> list[str]:
        """Return yt-dlp proxy arguments, starting the local egress guard if needed.

        Per-site proxies (TIKTOK_PROXY / INSTAGRAM_PROXY) win for matching URLs
        so an operator can route a geo-blocked platform through a proxy while
        everything else keeps the built-in egress guard.
        """
        s = self.settings
        if s.tiktok_proxy and self._is_tiktok_url(url):
            return ["--proxy", s.tiktok_proxy]
        if s.instagram_proxy and self._is_instagram_url(url):
            return ["--proxy", s.instagram_proxy]
        if s.youtube_proxy and self._is_youtube_url(url):
            return ["--proxy", s.youtube_proxy]
        if s.ytdlp_proxy:
            return ["--proxy", s.ytdlp_proxy]
        if not s.ytdlp_egress_guard:
            return []
        if self._egress_proxy is None:
            self._egress_proxy = EgressGuardProxy()
        if not self._egress_proxy.running:
            await self._egress_proxy.start()
        return ["--proxy", self._egress_proxy.url]

    @property
    def egress_proxy(self) -> EgressGuardProxy | None:
        return self._egress_proxy

    def _egress_blocked_count(self) -> int:
        """Number of requests the local egress guard has refused so far."""
        proxy = self._egress_proxy
        return proxy.stats.blocked if proxy is not None else 0

    def _subprocess_env(self) -> dict[str, str] | None:
        """Environment for yt-dlp with ambient proxy variables removed.

        urllib/urllib3 honour NO_PROXY even when --proxy is passed explicitly.
        If the machine has NO_PROXY=127.0.0.1 (common in CI/containers), that
        would silently bypass the proxy policy. When any proxy policy is active
        (built-in guard, global proxy or a per-site proxy), the only proxy
        yt-dlp sees is the one passed on the command line.
        """
        s = self.settings
        if not (s.ytdlp_egress_guard or s.ytdlp_proxy or s.tiktok_proxy or s.instagram_proxy or s.youtube_proxy):
            return None
        env = dict(os.environ)
        for key in list(env):
            if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
                env.pop(key, None)
        return env

    async def close(self) -> None:
        self._info_cache.clear()
        if self._egress_proxy is not None:
            await self._egress_proxy.close()
            self._egress_proxy = None

    @property
    def info_cache(self) -> InfoJsonCache:
        return self._info_cache

    def _common_args(self) -> list[str]:
        s = self.settings
        args = [
            "--ignore-config",
            "--no-plugin-dirs",
            "--no-playlist",
            "--no-warnings",
            "--no-color",
            "--no-exec",
            "--socket-timeout", str(s.ytdlp_socket_timeout_seconds),
            "--retries", str(s.ytdlp_max_retries),
            "--extractor-retries", "1",
        ]
        if s.ytdlp_cookies_file is not None:
            args += ["--cookies", str(s.ytdlp_cookies_file)]
        if s.ytdlp_cookies_from_browser:
            args += ["--cookies-from-browser", s.ytdlp_cookies_from_browser]
        if s.ytdlp_extra_arg_list:
            args += s.ytdlp_extra_arg_list
        return args

    @staticmethod
    def _http_status(stderr: str) -> int | None:
        # Word boundary + range check so 5-digit platform codes like
        # "status code 10231" are not misread as HTTP 102.
        match = re.search(r"(?:HTTP Error|status code|HTTP status)\D{0,4}(\d{3})\b", stderr, re.IGNORECASE)
        if not match:
            return None
        code = int(match.group(1))
        return code if 100 <= code <= 599 else None

    @classmethod
    def _map_error(cls, stderr: str) -> Exception:
        exc = cls._classify_error(stderr)
        status = cls._http_status(stderr)
        if status is not None:
            try:
                exc.http_status = status  # type: ignore[attr-defined]
            except Exception:
                pass
        return exc

    @staticmethod
    def _classify_error(stderr: str) -> Exception:
        text = " ".join(stderr.strip().split())
        low = text.lower()
        if "unsupported url" in low:
            return UnsupportedPlatformError(text[:400])
        if "is not a valid url" in low:
            return InvalidUrlError(text[:400])
        # Region blocks (TikTok status 10231 cross_border_violation / 10204 IP
        # blocked, "not available in your country") are operator-side network
        # issues: retrying never helps, a proxy is required.
        if any(k in low for k in ("cross_border_violation", "status code 10231", "status code 10204",
                                  "ip address is blocked", "blocked from accessing this post",
                                  "not available in your country", "not available in your region",
                                  "geo-restricted", "geo restricted", "blocked in your country")):
            return GeoBlockedError(text[:400])
        # A "confirm you're not a bot" demand is a network-level login
        # requirement: YouTube flags VPN/datacenter IPs this way. Retrying
        # rarely helps; the user needs the VPN off, cookies or a proxy.
        if any(k in low for k in ("confirm you're not a bot", "confirm you\u2019re not a bot", "not a bot")):
            return BotCheckError(text[:400])
        # Other bot checks and 403/forbidden responses are transient platform
        # blocks, not login-only content: tell the user to retry instead of
        # "private".
        if any(k in low for k in ("http error 403", "403: forbidden", "forbidden",
                                  "unable to download video data", "access denied",
                                  "rate limit", "too many requests")):
            return ProviderBlockedError(text[:400])
        if any(k in low for k in ("private video", "login required", "sign in", "cookies", "age-restricted",
                                  "members-only", "authentication", "requires authentication", "account credentials")):
            return AuthRequiredError(text[:400])
        if "requested format is not available" in low:
            return UnsupportedFormatError(text[:400])
        if "drm" in low:
            return MediaUnavailableError(text[:400])
        if any(k in low for k in ("live event", "is live", "premieres in", "upcoming live")):
            return LiveStreamNotSupportedError(text[:400])
        if any(k in low for k in ("video unavailable", "not found", "404", "has been removed", "unavailable",
                                  "does not exist", "no video formats found")):
            return MediaUnavailableError(text[:400])
        if any(k in low for k in ("timed out", "timeout")):
            return UrlUnreachableError(text[:400])
        if any(k in low for k in ("unable to download webpage", "failed to resolve", "name or service not known",
                                  "getaddrinfo", "connection refused", "connection reset", "network is unreachable",
                                  "temporary failure", "unable to connect", "proxy")):
            return UrlUnreachableError(text[:400])
        return DownloadError(text[:400] or "yt-dlp failed")

    async def analyze(
        self,
        url: str,
        *,
        token: CancellationToken | None = None,
        trace: object | None = None,
    ) -> MediaInfo:
        proxy_args = await self._proxy_args(url)
        cmd = [
            *self._base_cmd,
            *proxy_args,
            *self._common_args(),
            "--dump-single-json",
            "--skip-download",
            "--no-progress",
            "--playlist-items", "1",
            "--", url,
        ]
        blocked_before = self._egress_blocked_count()
        try:
            result = await run_streaming_process(
                cmd,
                token=token,
                stdout_mode="chunks",
                max_stdout_bytes=16 * 1024 * 1024,
                timeout=self.settings.ytdlp_timeout_seconds,
                env=self._subprocess_env(),
                trace=trace,
            )
        except ProcessOutputLimitError as limit_error:
            raise DownloadError("analysis output exceeded the safety limit") from limit_error
        if token is not None and token.cancelled:
            raise JobCancelledError("analysis cancelled")
        if result.timed_out:
            raise AnalysisTimeoutError("yt-dlp analysis timed out")
        if result.returncode != 0:
            # The guard answers blocked targets with HTTP 403; that is our own
            # SSRF policy refusing a private address, not the platform blocking
            # us, so it must not be reported as a retryable provider block.
            if self._egress_blocked_count() > blocked_before:
                raise BlockedUrlError("target blocked by the egress guard")
            exc = self._map_error(result.stderr)
            detail = safe_detail(result.stderr)
            logger.warning("yt-dlp analysis failed (attempt 1/2): %s", detail or "-")
            retryable = isinstance(exc, (ProviderBlockedError, DownloadError, UrlUnreachableError))
            if not retryable:
                raise exc
            # Platform bot checks / 403s are often momentary: one fresh retry.
            await asyncio.sleep(1.0)
            if token is not None and token.cancelled:
                raise JobCancelledError("analysis cancelled")
            try:
                result = await run_streaming_process(
                    cmd,
                    token=token,
                    stdout_mode="chunks",
                    max_stdout_bytes=16 * 1024 * 1024,
                    timeout=self.settings.ytdlp_timeout_seconds,
                    env=self._subprocess_env(),
                    trace=trace,
                )
            except ProcessOutputLimitError as exc2:
                raise DownloadError("analysis output exceeded the safety limit") from exc2
            if token is not None and token.cancelled:
                raise JobCancelledError("analysis cancelled")
            if result.timed_out:
                raise AnalysisTimeoutError("yt-dlp analysis timed out")
            if result.returncode != 0:
                logger.warning("yt-dlp analysis failed (attempt 2/2): %s", safe_detail(result.stderr) or "-")
                if self._egress_blocked_count() > blocked_before:
                    raise BlockedUrlError("target blocked by the egress guard")
                raise self._map_error(result.stderr)
        try:
            raw = await asyncio.to_thread(json.loads, result.stdout.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise DownloadError("yt-dlp returned invalid JSON") from exc
        if not isinstance(raw, dict):
            raise DownloadError("unexpected yt-dlp response")
        info = self._parse_info(raw, url)
        # Cache the raw document for download reuse (bounded by size/count/TTL).
        try:
            self._info_cache.set(url, bytes(result.stdout))
        except Exception:  # pragma: no cover - caching must never fail analysis
            logger.debug("info JSON cache store failed")
        return info

    def _parse_info(self, raw: dict, url: str) -> MediaInfo:
        info_type = raw.get("_type")
        if info_type in {"playlist", "multi_video"} or (raw.get("entries") and not raw.get("formats")):
            raise PlaylistNotSupportedError("playlists are not supported")
        live_status = str(raw.get("live_status") or "").lower()
        if raw.get("is_live") or live_status in {"is_live", "is_upcoming", "post_live"}:
            raise LiveStreamNotSupportedError("live or upcoming streams are not supported")

        raw_formats = raw.get("formats")
        candidates: list[dict] = []
        if isinstance(raw_formats, list):
            candidates = [f for f in raw_formats if isinstance(f, dict)]
        elif info_type == "video":
            candidates = [raw]

        formats: list[MediaFormat] = []
        seen: set[str] = set()
        for item in candidates:
            fmt = _format_from_raw(item)
            if fmt is not None and fmt.format_id not in seen:
                seen.add(fmt.format_id)
                formats.append(fmt)
        if not formats:
            raise MediaUnavailableError("no downloadable audio/video formats found")

        has_video = any(f.has_video for f in formats)
        has_audio = any(f.has_audio for f in formats)
        heights = tuple(
            sorted({f.height for f in formats if f.has_video and f.height and f.height > 0}, reverse=True)
        )
        extractor = _clean_text(raw.get("extractor_key") or raw.get("extractor") or "generic", limit=40, fallback="generic")
        title = _clean_text(raw.get("title") or raw.get("id"), limit=200, fallback="media")
        uploader = _clean_text(raw.get("uploader") or raw.get("channel") or raw.get("creator"), limit=80, fallback="")
        duration = _optional_float(raw.get("duration"))
        return MediaInfo(
            url=url,
            extractor=extractor,
            title=title,
            uploader=uploader or None,
            duration=duration,
            is_live=False,
            formats=tuple(formats),
            heights=heights,
            best_height=heights[0] if heights else None,
            has_video=has_video,
            has_audio=has_audio,
        )

    def _download_cmd(
        self,
        *,
        proxy_args: list[str],
        format_selector: str,
        workdir: Path,
        audio_only: bool,
        max_filesize: int | None,
        info_path: Path | None,
        url: str | None,
    ) -> list[str]:
        cmd = [
            *self._base_cmd,
            *proxy_args,
            *self._common_args(),
            "--newline",
            "--progress",
            "--progress-delta", "0.5",
            "--progress-template",
            "download:MEDIABOT_PROGRESS %(progress.downloaded_bytes)s %(progress.total_bytes)s "
            "%(progress.total_bytes_estimate)s %(progress.speed)s %(progress.eta)s",
            "--print", "after_move:MEDIABOT_FILE %(filepath)s",
            # Concurrent DASH/HLS fragments (yt-dlp -N); measured faster on
            # fragmented sources and harmless for direct HTTP downloads.
            "-N", str(self.settings.ytdlp_concurrent_fragments),
            "-f", format_selector,
        ]
        if not audio_only:
            # Prefer H.264/AAC MP4 for Telegram playback compatibility, and prefer
            # direct HTTPS formats over HLS (YouTube HLS variants often return 403).
            cmd += ["-S", "res,proto,vcodec:h264,ext:mp4:m4a", "--merge-output-format", "mp4/mkv"]
        if max_filesize is not None and max_filesize > 0:
            cmd += ["--max-filesize", str(max_filesize)]
        if info_path is not None:
            # Reuse the cached extraction result instead of re-running the
            # extractor (the dominant startup latency on YouTube).
            cmd += ["--load-info-json", str(info_path)]
        cmd += ["-P", str(workdir), "-o", "media.%(ext)s"]
        if url is not None:
            cmd += ["--", url]
        return cmd

    async def _run_download(
        self,
        cmd: list[str],
        *,
        token: CancellationToken,
        progress_cb: DownloadProgressCallback,
        progress_label: str | None,
        trace: object | None = None,
    ):
        state: dict[str, object] = {"final_file": None, "saw_size_skip": False}

        async def _on_line(line: str) -> None:
            low = line.lower()
            if "max-filesize" in low or "larger than" in low and "size" in low:
                state["saw_size_skip"] = True
            if line.startswith(_FILE_PREFIX):
                state["final_file"] = line[len(_FILE_PREFIX):].strip()
                return
            if not line.startswith(_PROGRESS_PREFIX):
                return
            parts = line[len(_PROGRESS_PREFIX):].split()
            if len(parts) < 5:
                return
            downloaded = _optional_int(parts[0]) or 0
            total = _optional_int(parts[1]) or _optional_int(parts[2])
            speed = _optional_float(parts[3])
            eta = _optional_int(parts[4])
            percent = None
            if total and total > 0:
                percent = max(0.0, min(100.0, downloaded / total * 100.0))
            await progress_cb(
                ProgressUpdate(
                    phase="downloading",
                    percent=percent,
                    downloaded_bytes=downloaded,
                    total_bytes=total,
                    speed=speed,
                    eta=eta,
                    label=progress_label,
                )
            )

        result = await run_streaming_process(
            cmd,
            token=token,
            stdout_handler=_on_line,
            stdout_mode="lines",
            timeout=self.settings.download_timeout_seconds,
            env=self._subprocess_env(),
            trace=trace,
        )
        return result, state

    @staticmethod
    def _is_retryable_download_error(exc: Exception) -> bool:
        """Transient platform/network failures are worth one more fresh attempt."""
        return not isinstance(
            exc,
            (
                FileTooLargeError,
                UnsupportedFormatError,
                UnsupportedPlatformError,
                MediaUnavailableError,
                GeoBlockedError,
                LiveStreamNotSupportedError,
                PlaylistNotSupportedError,
                AuthRequiredError,
                InvalidUrlError,
                JobCancelledError,
                DownloadTimeoutError,
            ),
        )

    async def download(
        self,
        url: str,
        format_selector: str,
        workdir: Path,
        *,
        token: CancellationToken,
        progress_cb: DownloadProgressCallback,
        progress_label: str | None = None,
        audio_only: bool = False,
        max_filesize: int | None = None,
        trace: object | None = None,
    ) -> Path:
        proxy_args = await self._proxy_args(url)
        info_bytes = self._info_cache.get(url)
        info_path: Path | None = None
        if info_bytes:
            info_path = workdir / "source.info.json"
            try:
                await asyncio.to_thread(info_path.write_bytes, info_bytes)
            except OSError:
                info_path = None

        # TikTok: prefer the watermark-free combined mp4 (see TIKTOK_BEST_SELECTOR).
        selector = format_selector
        if (
            not audio_only
            and self._is_tiktok_url(url)
            and format_selector in {"bestvideo+bestaudio/best", "bestvideo/best"}
        ):
            selector = self.TIKTOK_BEST_SELECTOR

        async def _attempt(use_info: bool):
            cmd = self._download_cmd(
                proxy_args=proxy_args,
                format_selector=selector,
                workdir=workdir,
                audio_only=audio_only,
                max_filesize=max_filesize,
                info_path=info_path if use_info else None,
                url=None if use_info else url,
            )
            return await self._run_download(
                cmd, token=token, progress_cb=progress_cb, progress_label=progress_label, trace=trace
            )

        def _cleanup_media() -> None:
            for leftover in workdir.glob("media.*"):
                try:
                    if leftover.is_file():
                        leftover.unlink()
                except OSError:
                    pass

        # Attempt plan: (use cached info JSON, delay before attempt).
        # * cached JSON first (fast) -> on any failure drop it and go fresh;
        # * fresh extraction -> on a transient platform/network error retry once
        #   more after a short pause (YouTube bot checks and 403s are often
        #   momentary, and a manual retry used to be required).
        plan: list[tuple[bool, float]] = []
        if info_path is not None:
            plan.append((True, 0.0))
        plan.append((False, 0.0))
        plan.append((False, 1.5))

        result = None
        state: dict[str, object] = {}
        last_exc: Exception | None = None
        total = len(plan)
        for attempt_no, (use_info, delay) in enumerate(plan, start=1):
            if delay > 0 and not token.cancelled:
                await asyncio.sleep(delay)
            if token.cancelled:
                raise JobCancelledError("download cancelled")
            if attempt_no > 1:
                _cleanup_media()
            blocked_before = self._egress_blocked_count()
            result, state = await _attempt(use_info)
            if token.cancelled:
                raise JobCancelledError("download cancelled")
            if result.timed_out:
                raise DownloadTimeoutError("download timed out")
            if result.returncode == 0:
                last_exc = None
                break
            if self._egress_blocked_count() > blocked_before:
                # Refused by our own SSRF guard (it answers with 403): retrying
                # or re-extracting cannot help.
                raise BlockedUrlError("target blocked by the egress guard")

            low = result.stderr.lower()
            if "larger than max-filesize" in low or ("max-filesize" in low and "larger" in low):
                raise FileTooLargeError(result.stderr[:300])
            if "no space left" in low:
                raise DownloadError("no space left on device")
            exc = self._map_error(result.stderr)
            last_exc = exc
            detail = safe_detail(result.stderr)

            if use_info and info_bytes is not None:
                # The cached URLs may have expired (or the format list changed).
                # Drop the stale entry so later downloads re-extract fresh.
                self._info_cache.discard_if_current(url, info_bytes)
                logger.info(
                    "cached info JSON download failed (attempt %d/%d): %s", attempt_no, total, detail
                )
                continue

            logger.warning("yt-dlp download failed (attempt %d/%d): %s", attempt_no, total, detail)
            if not self._is_retryable_download_error(exc) or attempt_no >= total:
                raise exc

        if last_exc is not None and (result is None or result.returncode != 0):
            raise last_exc
        if result is None:
            raise DownloadError("no download attempts completed")
        if state["saw_size_skip"]:
            raise FileTooLargeError(result.stderr[:300] or "file exceeds the configured max-filesize")

        workdir_resolved = workdir.resolve()
        candidates: list[Path] = []
        final_file = state["final_file"]
        if final_file:
            path = Path(str(final_file))
            if not path.is_absolute():
                path = workdir / path
            try:
                resolved = path.resolve()
                if workdir_resolved in resolved.parents and resolved.is_file():
                    candidates.append(resolved)
            except OSError:
                pass
        if not candidates:
            for p in sorted(workdir.glob("media.*")):
                if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".temp", ".json"}:
                    candidates.append(p.resolve())
        if not candidates:
            if max_filesize is not None and max_filesize > 0:
                # yt-dlp skips oversized files with exit code 0 when --max-filesize triggers.
                raise FileTooLargeError(result.stderr[:300] or "file exceeds the configured max-filesize")
            raise DownloadError("yt-dlp finished without producing a media file")
        output = max(candidates, key=lambda p: p.stat().st_size)
        if output.stat().st_size <= 0:
            raise DownloadError("downloaded file is empty")
        return output
