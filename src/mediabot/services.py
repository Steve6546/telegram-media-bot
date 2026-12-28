"""High-level media services: URL analysis, downloads and conversions."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .cache import AsyncTTLLRUCache, SingleFlight
from .config import Settings
from .direct import DirectDownloader, looks_like_direct_url
from .errors import (
    FileTooLargeError,
    JobCancelledError,
    MediaTooLongError,
    OutputTooLargeError,
    SourceTooLargeError,
)
from .ffmpeg import FFmpegService
from .formats import AudioOption, VideoOption, build_audio_options
from .models import AudioTarget, MediaInfo, MediaProbe, ProgressUpdate, VideoTarget
from .process import CancellationToken
from .security import UrlGuard
from .ytdlp import DownloadProgressCallback, YtDlpService

logger = logging.getLogger(__name__)


class DownloadManager:
    """Coordinates URL validation, cached analysis and yt-dlp downloads."""

    def __init__(
        self,
        settings: Settings,
        *,
        ytdlp: YtDlpService,
        url_guard: UrlGuard,
        cache: AsyncTTLLRUCache,
        singleflight: SingleFlight,
    ) -> None:
        self.settings = settings
        self.ytdlp = ytdlp
        self.url_guard = url_guard
        self.cache = cache
        self.singleflight = singleflight
        # Bounds concurrent yt-dlp analysis processes across all users. Only the
        # actual extraction takes a slot; single-flight waiters share its result.
        self._analysis_slots = asyncio.Semaphore(settings.max_concurrent_analyses)
        self.direct = DirectDownloader(settings) if settings.direct_download_enabled else None
        self.analyses = 0
        self.downloads = 0

    async def analyze_url(
        self, raw_url: str, *, token: CancellationToken | None = None, trace: object | None = None
    ) -> MediaInfo:
        """Validate (incl. DNS/SSRF check), then return cached analysis if present.

        ``token`` cancels this waiter immediately. The shared extraction is
        cancelled too when no other waiter remains (SingleFlight ref-counting),
        which kills the yt-dlp subprocess.
        """
        if token is not None:
            token.raise_if_cancelled()
        normalized = await self.url_guard.validate(raw_url)
        if token is not None:
            token.raise_if_cancelled()
        cached = self.cache.get(normalized)
        if cached is not None:
            return cached

        async def _extract() -> MediaInfo:
            started = time.perf_counter()
            if self.direct is not None and looks_like_direct_url(normalized):
                direct_info = await self.direct.analyze(normalized, guard=self.url_guard, trace=trace)
                if direct_info is not None:
                    self.analyses += 1
                    logger.info(
                        "analyzed media via Direct in %.2fs (size=%s type=%s)",
                        time.perf_counter() - started, direct_info.filesize, direct_info.content_type,
                    )
                    return direct_info
            async with self._analysis_slots:
                info = await self.ytdlp.analyze(normalized, trace=trace)
            self.analyses += 1
            # Do not log the URL: user links are private.
            logger.info(
                "analyzed media via %s in %.2fs (formats=%d heights=%s)",
                info.extractor, time.perf_counter() - started,
                len(info.formats), list(info.heights),
            )
            return info

        info = await self.singleflight.run("analyze:" + normalized, _extract, token=token)
        if info.duration and info.duration > self.settings.max_duration_seconds:
            raise MediaTooLongError(
                "media duration exceeds the configured limit",
                params={"limit_minutes": max(1, self.settings.max_duration_seconds // 60)},
            )
        self.cache.set(normalized, info)
        return info

    async def download_video(
        self,
        info: MediaInfo,
        option: VideoOption,
        workdir: Path,
        *,
        token: CancellationToken,
        progress_cb: DownloadProgressCallback,
        progress_label: str,
        trace: object | None = None,
    ) -> Path:
        if option.exceeds_limit:
            raise OutputTooLargeError(
                "estimated download size exceeds the upload limit",
                params={"limit_mb": self.settings.max_output_mb},
            )
        if info.direct and self.direct is not None:
            path = await self.direct.download(
                info.url,
                workdir,
                guard=self.url_guard,
                max_bytes=self.settings.max_output_bytes,
                token=token,
                progress_cb=progress_cb,
                progress_label=progress_label,
                trace=trace,
                filename_hint=info.source_ext,
            )
        else:
            path = await self.ytdlp.download(
                info.url,
                option.format_selector,
                workdir,
                token=token,
                progress_cb=progress_cb,
                progress_label=progress_label,
                audio_only=False,
                max_filesize=self.settings.max_output_bytes,
                trace=trace,
            )
        self._check_output_size(path)
        self.downloads += 1
        return path

    async def download_audio_source(
        self,
        info: MediaInfo,
        workdir: Path,
        *,
        token: CancellationToken,
        progress_cb: DownloadProgressCallback,
        progress_label: str,
        trace: object | None = None,
    ) -> Path:
        try:
            if info.direct and self.direct is not None:
                path = await self.direct.download(
                    info.url,
                    workdir,
                    guard=self.url_guard,
                    max_bytes=self.settings.max_source_bytes,
                    token=token,
                    progress_cb=progress_cb,
                    progress_label=progress_label,
                    trace=trace,
                    filename_hint=info.source_ext,
                )
            else:
                path = await self.ytdlp.download(
                    info.url,
                    "bestaudio/best",
                    workdir,
                    token=token,
                    progress_cb=progress_cb,
                    progress_label=progress_label,
                    audio_only=True,
                    # Audio sources are converted to a usually smaller output, so
                    # they get a bounded multiple of the upload limit instead of
                    # the video limit (but never an unbounded download).
                    max_filesize=self.settings.max_source_bytes,
                    trace=trace,
                )
        except FileTooLargeError as exc:
            raise SourceTooLargeError(
                exc.detail or "audio source exceeds the safe download limit",
                params={"limit_mb": self.settings.max_source_mb},
            ) from exc
        self.downloads += 1
        return path

    def _check_output_size(self, path: Path) -> None:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise OutputTooLargeError(f"cannot stat output: {exc}") from exc
        if size > self.settings.max_output_bytes:
            raise OutputTooLargeError(
                "downloaded file exceeds the Telegram upload limit",
                params={"limit_mb": self.settings.max_output_mb},
            )


class ConversionEngine:
    """Builds capability-aware conversion menus and runs FFmpeg conversions."""

    def __init__(self, settings: Settings, *, ffmpeg: FFmpegService) -> None:
        self.settings = settings
        self.ffmpeg = ffmpeg
        self.conversions = 0

    async def probe(
        self, path: Path, *, token: CancellationToken | None = None, trace: object | None = None
    ) -> MediaProbe:
        probe = await self.ffmpeg.probe(path, token=token, trace=trace)
        if probe.duration and probe.duration > self.settings.max_duration_seconds:
            raise MediaTooLongError(
                "media duration exceeds the configured limit",
                params={"limit_minutes": max(1, self.settings.max_duration_seconds // 60)},
            )
        return probe

    def audio_options(self, probe: MediaProbe) -> tuple[AudioOption, ...]:
        return build_audio_options(
            duration=probe.duration,
            capabilities=self.ffmpeg.capabilities,
            max_output_bytes=self.settings.max_output_bytes,
            sample_rate=probe.sample_rate,
            channels=probe.channels,
            has_audio=probe.has_audio,
        )

    def video_targets(self, probe: MediaProbe) -> tuple[VideoTarget, ...]:
        if not probe.has_video:
            return ()
        return self.ffmpeg.capabilities.video_targets()

    async def convert_audio(
        self,
        input_path: Path,
        workdir: Path,
        *,
        probe: MediaProbe,
        target: AudioTarget,
        bitrate_kbps: int | None,
        token: CancellationToken,
        progress_cb: DownloadProgressCallback,
        trace: object | None = None,
    ) -> Path:
        output = workdir / f"output_{target.key}.{target.ext}"
        path = await self.ffmpeg.convert(
            input_path,
            output,
            target=target,
            probe=probe,
            bitrate_kbps=bitrate_kbps,
            token=token,
            progress_cb=progress_cb,
            trace=trace,
        )
        self._check_output_size(path)
        if self.settings.audio_bitrate_verify and not target.lossless and bitrate_kbps:
            # Optional post-conversion check (off by default: costs 0.3-1.9s of
            # an extra ffprobe per audio job for a diagnostic log line only).
            try:
                out_probe = await self.ffmpeg.probe(path, token=token)
            except JobCancelledError:
                raise
            except Exception:
                out_probe = None
            if out_probe is not None and out_probe.audio_bitrate:
                actual_kbps = round(out_probe.audio_bitrate / 1000.0, 1)
                if trace is not None:
                    try:
                        trace.add("output_audio_bitrate_kbps", actual_kbps)
                    except Exception:
                        pass
                if abs(actual_kbps - bitrate_kbps) > max(12.0, bitrate_kbps * 0.20):
                    # Informational only: some encoders (e.g. AAC on a simple
                    # mono source) legitimately produce fewer bits than the
                    # nominal target. Logged without URLs or titles.
                    logger.info(
                        "audio output bitrate differs from request: requested=%skbps actual=%skbps target=%s",
                        bitrate_kbps, actual_kbps, target.key,
                    )
        self.conversions += 1
        return path

    async def convert_video(
        self,
        input_path: Path,
        workdir: Path,
        *,
        probe: MediaProbe,
        target: VideoTarget,
        token: CancellationToken,
        progress_cb: DownloadProgressCallback,
        trace: object | None = None,
    ) -> Path:
        output = workdir / f"output_{target.key}.{target.ext}"
        path = await self.ffmpeg.convert(
            input_path,
            output,
            target=target,
            probe=probe,
            token=token,
            progress_cb=progress_cb,
            trace=trace,
        )
        self._check_output_size(path)
        self.conversions += 1
        return path

    def _check_output_size(self, path: Path) -> None:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise OutputTooLargeError(f"cannot stat output: {exc}") from exc
        if size > self.settings.max_output_bytes:
            raise OutputTooLargeError(
                "converted file exceeds the Telegram upload limit",
                params={"limit_mb": self.settings.max_output_mb},
            )
