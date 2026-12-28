"""Immutable domain models shared across services."""
from __future__ import annotations

from dataclasses import dataclass

VIDEO_EXTS = frozenset({"mp4", "webm", "mkv", "mov", "m4v", "avi", "flv", "3gp", "ts", "mpg", "mpeg"})
AUDIO_EXTS = frozenset({"mp3", "m4a", "aac", "opus", "ogg", "oga", "wav", "flac", "wma", "weba", "mka"})


@dataclass(frozen=True, slots=True)
class MediaFormat:
    """One yt-dlp format, normalized to the fields the bot actually needs."""

    format_id: str
    ext: str
    width: int | None = None
    height: int | None = None
    vcodec: str | None = None
    acodec: str | None = None
    fps: float | None = None
    filesize: int | None = None
    tbr: float | None = None
    abr: float | None = None
    protocol: str | None = None
    note: str | None = None

    @property
    def has_video(self) -> bool:
        if self.vcodec is not None:
            return self.vcodec.strip().lower() not in {"", "none"}
        return self.ext.lower() in VIDEO_EXTS

    @property
    def has_audio(self) -> bool:
        if self.acodec is not None:
            return self.acodec.strip().lower() not in {"", "none"}
        if self.ext.lower() in AUDIO_EXTS:
            return True
        # Generic direct links often omit codec metadata; a video container
        # without codec info is assumed to carry both streams.
        return self.vcodec is None and self.ext.lower() in VIDEO_EXTS

    @property
    def size_hint(self) -> int | None:
        return self.filesize


@dataclass(frozen=True, slots=True)
class MediaInfo:
    """Result of analyzing a URL with yt-dlp."""

    url: str
    extractor: str
    title: str
    uploader: str | None
    duration: float | None
    is_live: bool
    formats: tuple[MediaFormat, ...]
    heights: tuple[int, ...]
    best_height: int | None
    has_video: bool
    has_audio: bool
    # Direct HTTP media URL (probed and served without the yt-dlp extractor).
    direct: bool = False
    content_type: str | None = None
    filesize: int | None = None
    source_ext: str | None = None

    @property
    def best_height_label(self) -> str:
        return f"{self.best_height}p" if self.best_height else ""


@dataclass(frozen=True, slots=True)
class MediaProbe:
    """Technical metadata of a local media file, obtained via ffprobe."""

    path: str
    size_bytes: int
    duration: float | None
    format_names: tuple[str, ...]
    has_video: bool
    has_audio: bool
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    audio_bitrate: int | None = None
    overall_bitrate: int | None = None
    sample_rate: int | None = None
    channels: int | None = None
    video_streams: int = 0
    audio_streams: int = 0

    @property
    def container(self) -> str:
        return self.format_names[0] if self.format_names else "unknown"


@dataclass(frozen=True, slots=True)
class ProgressUpdate:
    """Progress snapshot passed from workers to the Telegram progress reporter."""

    phase: str  # downloading | converting | uploading | analyzing
    percent: float | None = None
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed: float | None = None  # bytes/second
    eta: int | None = None  # seconds
    label: str | None = None  # target format/quality label
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class AudioTarget:
    key: str
    label: str
    ext: str
    encoder: str
    muxer: str
    bitrates: tuple[int, ...]
    lossless: bool
    mime: str


@dataclass(frozen=True, slots=True)
class VideoTarget:
    key: str
    label: str
    ext: str
    vcodec: str
    acodec: str
    muxer: str
    mime: str
