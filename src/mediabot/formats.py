"""Dynamic format catalogs built from real source formats and FFmpeg capabilities."""
from __future__ import annotations

from dataclasses import dataclass

from .ffmpeg import FFmpegCapabilities, estimate_audio_bytes
from .models import AudioTarget, MediaFormat, MediaInfo, MediaProbe, VideoTarget

STANDARD_HEIGHTS = (1080, 720, 480, 360)


@dataclass(frozen=True, slots=True)
class VideoOption:
    key: str  # "best" or "<height>"
    height: int | None
    format_selector: str
    estimated_bytes: int | None
    exceeds_limit: bool


@dataclass(frozen=True, slots=True)
class BitrateOption:
    bitrate_kbps: int | None
    estimated_bytes: int | None
    allowed: bool


@dataclass(frozen=True, slots=True)
class AudioOption:
    target: AudioTarget
    bitrates: tuple[BitrateOption, ...]

    @property
    def has_allowed(self) -> bool:
        return any(b.allowed for b in self.bitrates)


def _best_format(formats: list[MediaFormat]) -> MediaFormat | None:
    if not formats:
        return None
    return max(
        formats,
        key=lambda f: (
            f.height or 0,
            f.fps or 0,
            f.tbr or 0,
            f.filesize or 0,
            f.width or 0,
        ),
    )


def _sum_known_sizes(formats: list[MediaFormat]) -> int | None:
    total = 0
    for fmt in formats:
        if not fmt.filesize or fmt.filesize <= 0:
            return None
        total += fmt.filesize
    return total


def _prefer_direct(formats: list[MediaFormat]) -> list[MediaFormat]:
    """Mirror yt-dlp's ``proto`` sort: use direct HTTPS formats when available."""
    direct = [f for f in formats if "m3u8" not in (f.protocol or "").lower()]
    return direct or formats


def _estimate_video_selection(formats: tuple[MediaFormat, ...], height: int | None) -> int | None:
    """Estimate bytes for the format selector we actually pass to yt-dlp."""
    videos = _prefer_direct([f for f in formats if f.has_video])
    audios = _prefer_direct([f for f in formats if f.has_audio and not f.has_video])
    if height is not None:
        videos = [f for f in videos if f.height == height]
    if not videos:
        return None
    video_only = [f for f in videos if not f.has_audio]
    if video_only and audios:
        best_video = _best_format(video_only)
        best_audio = _best_format(audios)
        if best_video and best_audio:
            return _sum_known_sizes([best_video, best_audio])
    # Fallback: a combined video+audio format (or a video-only stream without audio).
    combined = [f for f in videos if f.has_audio] or videos
    best = _best_format(combined)
    return _sum_known_sizes([best]) if best else None


def build_video_options(info: MediaInfo, max_output_bytes: int) -> tuple[VideoOption, ...]:
    """Offer only qualities that actually exist in the extracted source formats."""
    if not info.has_video:
        return ()
    options: list[VideoOption] = []
    best_est = _estimate_video_selection(info.formats, None)
    if info.has_audio:
        best_selector = "bestvideo+bestaudio/best"
    else:
        # Video-only sources have no audio stream to merge; yt-dlp's
        # "bestvideo+bestaudio" selector would otherwise fail.
        best_selector = "bestvideo/best"
    options.append(
        VideoOption(
            key="best",
            height=info.best_height,
            format_selector=best_selector,
            estimated_bytes=best_est,
            exceeds_limit=best_est is not None and best_est > max_output_bytes,
        )
    )
    chosen: list[int] = [h for h in STANDARD_HEIGHTS if h in info.heights]
    for h in sorted(info.heights, reverse=True):
        if h not in chosen and len(chosen) < 6:
            chosen.append(h)
    for height in sorted(set(chosen), reverse=True):
        est = _estimate_video_selection(info.formats, height)
        if info.has_audio:
            selector = f"bestvideo[height={height}]+bestaudio/best[height={height}]"
        else:
            selector = f"bestvideo[height={height}]/best[height={height}]"
        options.append(
            VideoOption(
                key=str(height),
                height=height,
                format_selector=selector,
                estimated_bytes=est,
                exceeds_limit=est is not None and est > max_output_bytes,
            )
        )
    return tuple(options)


def build_audio_options(
    *,
    duration: float | None,
    capabilities: FFmpegCapabilities,
    max_output_bytes: int,
    sample_rate: int | None = None,
    channels: int | None = None,
    has_audio: bool = True,
) -> tuple[AudioOption, ...]:
    """Audio targets + bitrates supported by FFmpeg and fitting the upload limit."""
    if not has_audio:
        return ()
    probe = MediaProbe(
        path="",
        size_bytes=0,
        duration=duration,
        format_names=(),
        has_video=False,
        has_audio=True,
        sample_rate=sample_rate,
        channels=channels,
    )
    result: list[AudioOption] = []
    for target in capabilities.audio_targets():
        if target.lossless:
            est = estimate_audio_bytes(probe, target, None)
            allowed = est is None or est <= max_output_bytes
            if allowed:
                result.append(
                    AudioOption(
                        target=target,
                        bitrates=(BitrateOption(None, est, True),),
                    )
                )
            continue
        bitrates: list[BitrateOption] = []
        for kbps in target.bitrates:
            est = estimate_audio_bytes(probe, target, kbps)
            allowed = est is None or est <= max_output_bytes
            bitrates.append(BitrateOption(kbps, est, allowed))
        if any(b.allowed for b in bitrates):
            result.append(AudioOption(target=target, bitrates=tuple(bitrates)))
    return tuple(result)


def find_audio_target(capabilities: FFmpegCapabilities, key: str) -> AudioTarget | None:
    for target in capabilities.audio_targets():
        if target.key == key:
            return target
    return None


def find_video_target(capabilities: FFmpegCapabilities, key: str) -> VideoTarget | None:
    for target in capabilities.video_targets():
        if target.key == key:
            return target
    return None


def get_audio_option(options: tuple[AudioOption, ...], key: str) -> AudioOption | None:
    for option in options:
        if option.target.key == key:
            return option
    return None
