"""FFmpeg/FFprobe integration: capability detection, probing and conversion."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .errors import (
    ConfigurationError,
    ConversionError,
    ConversionTimeoutError,
    CorruptMediaError,
    JobCancelledError,
    NoAudioStreamError,
    NoVideoStreamError,
    UnsupportedFormatError,
)
from .models import AudioTarget, MediaProbe, ProgressUpdate, VideoTarget
from .process import CancellationToken, run_streaming_process

logger = logging.getLogger(__name__)

AUDIO_TARGETS: tuple[AudioTarget, ...] = (
    AudioTarget("mp3", "MP3", "mp3", "libmp3lame", "mp3", (128, 192, 320), False, "audio/mpeg"),
    AudioTarget("m4a", "M4A", "m4a", "aac", "ipod", (128, 192, 256, 320), False, "audio/mp4"),
    AudioTarget("opus", "OPUS", "opus", "libopus", "opus", (64, 96, 128, 160, 192), False, "audio/opus"),
    AudioTarget("aac", "AAC", "aac", "aac", "adts", (128, 192, 256), False, "audio/aac"),
    AudioTarget("wav", "WAV", "wav", "pcm_s16le", "wav", (), True, "audio/wav"),
    AudioTarget("flac", "FLAC", "flac", "flac", "flac", (), True, "audio/flac"),
)

VIDEO_TARGETS: tuple[VideoTarget, ...] = (
    VideoTarget("mp4", "MP4 (H.264/AAC)", "mp4", "libx264", "aac", "mp4", "video/mp4"),
    VideoTarget("mkv", "MKV (H.264/AAC)", "mkv", "libx264", "aac", "matroska", "video/x-matroska"),
    VideoTarget("webm", "WebM (VP9/Opus)", "webm", "libvpx-vp9", "libopus", "webm", "video/webm"),
)

ProgressCallback = Callable[[ProgressUpdate], Awaitable[None]]

# Native FFmpeg AAC encoder coder modes accepted by FFmpeg 8.x
# (``ffmpeg -h encoder=aac``): ``fast`` is ~2x faster than the default
# ``twoloop`` with the same requested bitrate and output size (measured 60s
# stereo music-like input: 2.32s vs 4.80s, both 194.2kbps).
AAC_CODERS: tuple[str, ...] = ("fast", "twoloop")
DEFAULT_AAC_CODER = "fast"


def normalize_aac_coder(value: str) -> str:
    """Validate/normalize an AAC coder mode (case-insensitive, stripped)."""
    normalized = value.strip().lower()
    if normalized not in AAC_CODERS:
        raise ValueError(
            f"invalid aac_coder {value!r}; expected one of: {', '.join(AAC_CODERS)}"
        )
    return normalized

# Source codec -> target keys where a stream copy (no re-encode) is valid.
_AUDIO_COPY_CODECS: dict[str, frozenset[str]] = {
    "mp3": frozenset({"mp3"}),
    "m4a": frozenset({"aac"}),
    "opus": frozenset({"opus"}),
    "aac": frozenset({"aac"}),
    "wav": frozenset({"pcm_s16le"}),
    "flac": frozenset({"flac"}),
}
# Container muxer used for audio stream copy: target key -> muxer name.
_AUDIO_COPY_MUXERS: dict[str, str] = {
    "mp3": "mp3",
    "m4a": "ipod",
    "opus": "opus",
    "aac": "adts",
    "wav": "wav",
    "flac": "flac",
}
# Container compatibility for stream copy: target key -> (video codecs, audio codecs).
_VIDEO_COPY_RULES: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "mp4": (
        frozenset({"h264", "hevc", "av1", "mpeg4"}),
        frozenset({"aac", "mp3"}),
    ),
    "mkv": (
        frozenset({"h264", "hevc", "vp9", "vp8", "av1", "mpeg4", "mpeg2video"}),
        frozenset({"aac", "opus", "vorbis", "mp3", "flac", "ac3", "eac3", "dts"}),
    ),
    "webm": (
        frozenset({"vp8", "vp9", "av1"}),
        frozenset({"opus", "vorbis"}),
    ),
}


def audio_stream_copy_ok(probe: MediaProbe, target: AudioTarget, bitrate_kbps: int | None) -> bool:
    """True when the audio stream can be copied without re-encoding.

    The copy is only chosen when the resulting file really matches what the
    user selected: the source codec must equal the target codec and the source
    bitrate must be within ~10% of the requested bitrate. If the user asks for
    a different bitrate (e.g. 192k from a 128k source, or 128k from a 320k
    source) we re-encode so the label "192kbps" is truthful. When the source
    bitrate is unknown we also re-encode instead of guessing.
    """
    if not probe.has_audio or not probe.audio_codec:
        return False
    if probe.audio_codec.lower() not in _AUDIO_COPY_CODECS.get(target.key, frozenset()):
        return False
    if target.lossless:
        return True
    if bitrate_kbps is None:
        return True
    if not probe.audio_bitrate:
        return False
    source_kbps = probe.audio_bitrate / 1000.0
    return abs(source_kbps - bitrate_kbps) <= max(8.0, bitrate_kbps * 0.10)


def video_stream_copy_plan(probe: MediaProbe, target: VideoTarget) -> tuple[bool, bool]:
    """Return (copy_video, copy_audio) for converting ``probe`` to ``target``."""
    rules = _VIDEO_COPY_RULES.get(target.key)
    if rules is None or not probe.has_video or not probe.video_codec:
        return False, False
    video_codecs, audio_codecs = rules
    copy_video = probe.video_codec.lower() in video_codecs
    copy_audio = bool(probe.has_audio and probe.audio_codec and probe.audio_codec.lower() in audio_codecs)
    return copy_video, copy_audio


@dataclass(frozen=True, slots=True)
class FFmpegCapabilities:
    ffmpeg_path: str
    ffprobe_path: str
    version: str
    encoders: frozenset[str]
    muxers: frozenset[str]

    def has_encoder(self, name: str) -> bool:
        return name in self.encoders

    def has_muxer(self, name: str) -> bool:
        return name in self.muxers

    def audio_targets(self) -> tuple[AudioTarget, ...]:
        return tuple(
            t
            for t in AUDIO_TARGETS
            if self.has_encoder(t.encoder) and self.has_muxer(t.muxer)
        )

    def video_targets(self) -> tuple[VideoTarget, ...]:
        return tuple(
            t
            for t in VIDEO_TARGETS
            if self.has_encoder(t.vcodec) and self.has_encoder(t.acodec) and self.has_muxer(t.muxer)
        )


def _parse_encoders(output: str) -> frozenset[str]:
    names: set[str] = set()
    for line in output.splitlines():
        match = re.match(r"^\s*([A-Z.]{6})\s+(\S+)", line)
        if match:
            names.add(match.group(2))
    return frozenset(names)


def _parse_muxers(output: str) -> frozenset[str]:
    names: set[str] = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] and set(parts[0]) <= {"E", "D"} and "E" in parts[0]:
            names.add(parts[1])
    return frozenset(names)


async def detect_capabilities(ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe") -> FFmpegCapabilities:
    """Inspect the real FFmpeg build instead of assuming codecs exist.

    All four probes (ffmpeg version/encoders/muxers and ffprobe version) are
    independent, so they run concurrently; validation still happens in a fixed
    order so error messages stay deterministic.
    """

    async def _ffmpeg_version() -> str:
        try:
            res = await run_streaming_process(
                [ffmpeg_bin, "-hide_banner", "-version"],
                stdout_mode="chunks",
                max_stdout_bytes=512 * 1024,
                timeout=10,
            )
        except FileNotFoundError as exc:
            raise ConfigurationError(f"FFmpeg executable not found: {ffmpeg_bin}") from exc
        if res.returncode != 0 or res.timed_out:
            raise ConfigurationError(f"FFmpeg failed to start: {ffmpeg_bin}")
        match = re.search(r"ffmpeg version (\S+)", res.stdout.decode("utf-8", "replace"))
        return match.group(1) if match else "unknown"

    async def _ffmpeg_listing(flag: str) -> str:
        try:
            res = await run_streaming_process(
                [ffmpeg_bin, "-hide_banner", flag],
                stdout_mode="chunks",
                max_stdout_bytes=2 * 1024 * 1024,
                timeout=15,
            )
        except FileNotFoundError as exc:
            raise ConfigurationError(f"FFmpeg executable not found: {ffmpeg_bin}") from exc
        if res.returncode != 0:
            raise ConfigurationError("could not query FFmpeg encoders/muxers")
        return res.stdout.decode("utf-8", "replace")

    async def _ffprobe_version() -> None:
        try:
            res = await run_streaming_process(
                [ffprobe_bin, "-hide_banner", "-version"],
                stdout_mode="chunks",
                max_stdout_bytes=256 * 1024,
                timeout=10,
            )
        except FileNotFoundError as exc:
            raise ConfigurationError(f"ffprobe executable not found: {ffprobe_bin}") from exc
        if res.returncode != 0 or res.timed_out:
            raise ConfigurationError(f"ffprobe failed to start: {ffprobe_bin}")

    tasks = (
        asyncio.create_task(_ffmpeg_version()),
        asyncio.create_task(_ffmpeg_listing("-encoders")),
        asyncio.create_task(_ffmpeg_listing("-muxers")),
        asyncio.create_task(_ffprobe_version()),
    )
    try:
        # Awaiting in order keeps error precedence identical to the old serial
        # implementation while every subprocess still starts in parallel.
        version = await tasks[0]
        enc_output = await tasks[1]
        mux_output = await tasks[2]
        await tasks[3]
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    return FFmpegCapabilities(
        ffmpeg_path=ffmpeg_bin,
        ffprobe_path=ffprobe_bin,
        version=version,
        encoders=_parse_encoders(enc_output),
        muxers=_parse_muxers(mux_output),
    )


def estimate_audio_bytes(probe: MediaProbe, target: AudioTarget, bitrate_kbps: int | None) -> int | None:
    """Rough output size estimate used to hide options that cannot fit the upload limit."""
    duration = probe.duration
    if not duration or duration <= 0:
        return None
    if not target.lossless:
        if not bitrate_kbps:
            return None
        return int(bitrate_kbps * 1000 / 8 * duration * 1.03)
    sample_rate = probe.sample_rate or 48000
    channels = probe.channels or 2
    pcm_bytes = int(sample_rate * channels * 2 * duration)
    if target.key == "wav":
        return pcm_bytes + 44
    if target.key == "flac":
        # FLAC compression ratio is content-dependent; 0.55 is a conservative hint.
        return int(pcm_bytes * 0.55)
    return None


def build_audio_args(
    ffmpeg_bin: str,
    input_path: Path,
    output_path: Path,
    target: AudioTarget,
    bitrate_kbps: int | None,
    *,
    threads: int = 0,
    copy_audio: bool = False,
    aac_coder: str = DEFAULT_AAC_CODER,
) -> list[str]:
    args = [
        ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-progress", "pipe:1", "-nostats", "-stats_period", "1",
        "-protocol_whitelist", "file", "-i", str(input_path),
        "-map_metadata", "-1", "-vn", "-sn", "-dn", "-map", "0:a:0",
    ]
    key = target.key
    if copy_audio:
        # Stream copy: no decode/encode, no bitrate change (instant, lossless).
        muxer = _AUDIO_COPY_MUXERS[key]
        args += ["-c:a", "copy"]
        if key == "m4a":
            args += ["-movflags", "+faststart"]
        args += ["-f", muxer, str(output_path)]
        return args
    if threads > 0:
        args += ["-threads", str(threads)]
    if key == "mp3":
        args += ["-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps or 192}k", "-id3v2_version", "3", "-f", "mp3"]
    elif key == "m4a":
        args += [
            "-c:a", "aac", "-b:a", f"{bitrate_kbps or 192}k",
            "-aac_coder", normalize_aac_coder(aac_coder),
            "-movflags", "+faststart", "-f", "ipod",
        ]
    elif key == "opus":
        args += ["-c:a", "libopus", "-b:a", f"{bitrate_kbps or 128}k", "-vbr", "on", "-application", "audio", "-f", "opus"]
    elif key == "aac":
        args += [
            "-c:a", "aac", "-b:a", f"{bitrate_kbps or 192}k",
            "-aac_coder", normalize_aac_coder(aac_coder),
            "-f", "adts",
        ]
    elif key == "wav":
        args += ["-c:a", "pcm_s16le", "-f", "wav"]
    elif key == "flac":
        args += ["-c:a", "flac", "-compression_level", "5", "-f", "flac"]
    else:  # pragma: no cover - guarded by capabilities
        raise UnsupportedFormatError(f"unknown audio target {key}")
    args.append(str(output_path))
    return args


def build_video_args(
    ffmpeg_bin: str,
    input_path: Path,
    output_path: Path,
    target: VideoTarget,
    *,
    threads: int = 0,
    copy_video: bool = False,
    copy_audio: bool = False,
    aac_coder: str = DEFAULT_AAC_CODER,
) -> list[str]:
    args = [
        ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-progress", "pipe:1", "-nostats", "-stats_period", "1",
        "-protocol_whitelist", "file", "-i", str(input_path),
        "-map_metadata", "-1", "-map", "0:V:0", "-map", "0:a:0?", "-sn", "-dn",
    ]
    if copy_video and copy_audio:
        # Nothing to re-encode: remux only (no filters, no quality loss).
        if target.key == "mp4":
            args += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4"]
        elif target.key == "mkv":
            args += ["-c", "copy", "-f", "matroska"]
        else:
            args += ["-c", "copy", "-f", "webm"]
        args.append(str(output_path))
        return args
    if threads > 0:
        args += ["-threads", str(threads)]
    scale = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    key = target.key
    video_codec_args: list[str]
    if copy_video:
        video_codec_args = ["-c:v", "copy"]
    elif key == "mp4":
        video_codec_args = [
            "-vf", scale, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        ]
    elif key == "mkv":
        video_codec_args = [
            "-vf", scale, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        ]
    elif key == "webm":
        video_codec_args = [
            "-vf", scale, "-c:v", "libvpx-vp9", "-deadline", "good", "-cpu-used", "4",
            "-row-mt", "1", "-b:v", "0", "-crf", "32", "-pix_fmt", "yuv420p",
        ]
    else:  # pragma: no cover - guarded by capabilities
        raise UnsupportedFormatError(f"unknown video target {key}")
    if copy_audio:
        audio_codec_args = ["-c:a", "copy"]
    elif key == "webm":
        audio_codec_args = ["-c:a", "libopus", "-b:a", "128k"]
    else:
        # mp4/mkv: the native AAC encoder honours the coder mode option.
        audio_codec_args = ["-c:a", "aac", "-b:a", "128k", "-aac_coder", normalize_aac_coder(aac_coder)]
    args += video_codec_args + audio_codec_args
    if key == "mp4":
        args += ["-movflags", "+faststart", "-max_muxing_queue_size", "1024", "-f", "mp4"]
    elif key == "mkv":
        args += ["-max_muxing_queue_size", "1024", "-f", "matroska"]
    else:
        args += ["-f", "webm"]
    args.append(str(output_path))
    return args


def _parse_ffmpeg_time_seconds(value: str) -> float | None:
    value = value.strip()
    if not value or value == "N/A":
        return None
    try:
        return float(value)
    except ValueError:
        pass
    match = re.match(r"^(\d+):(\d+):(\d+(?:\.\d+)?)$", value)
    if match:
        return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
    return None


class FFmpegService:
    def __init__(
        self,
        capabilities: FFmpegCapabilities,
        *,
        threads: int = 0,
        vp9_threads: int = 4,
        probe_timeout: int = 20,
        conversion_timeout: int = 1800,
        aac_coder: str = DEFAULT_AAC_CODER,
    ) -> None:
        self.capabilities = capabilities
        self.threads = threads
        self.vp9_threads = vp9_threads
        self.probe_timeout = probe_timeout
        self.conversion_timeout = conversion_timeout
        self.aac_coder = normalize_aac_coder(aac_coder)
        # Capabilities are immutable; compute supported targets once per service.
        self._audio_targets = capabilities.audio_targets()
        self._video_targets = capabilities.video_targets()

    def _video_threads(self, target: VideoTarget) -> int:
        if self.threads > 0:
            return self.threads
        if target.key == "webm" and self.vp9_threads > 0:
            # VP9 allocates per-thread frame buffers; capping threads cuts peak
            # RSS (~100MB measured) without slowing the encode on many-core hosts.
            return self.vp9_threads
        return 0

    async def probe(
        self,
        path: Path,
        *,
        timeout: float | None = None,
        token: CancellationToken | None = None,
        trace: object | None = None,
    ) -> MediaProbe:
        """Inspect a local file using ffprobe with only the ``file`` protocol allowed."""
        file_path = Path(path)
        try:
            if not file_path.is_file() or file_path.stat().st_size == 0:
                raise CorruptMediaError("file is missing or empty")
        except OSError as exc:
            raise CorruptMediaError(f"cannot stat file: {exc}") from exc

        result = await run_streaming_process(
            [
                self.capabilities.ffprobe_path, "-v", "error",
                "-protocol_whitelist", "file",
                "-print_format", "json", "-show_format", "-show_streams",
                "-i", str(file_path),
            ],
            stdout_mode="chunks",
            max_stdout_bytes=4 * 1024 * 1024,
            timeout=timeout or self.probe_timeout,
            token=token,
            trace=trace,
        )
        if token is not None and token.cancelled:
            raise JobCancelledError("probe cancelled")
        if result.timed_out:
            raise CorruptMediaError("ffprobe timed out while reading the file")
        if result.returncode != 0:
            tail = " ".join(result.stderr.strip().split())[:300]
            raise CorruptMediaError(f"ffprobe failed ({result.returncode}): {tail}")
        try:
            data = json.loads(result.stdout.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CorruptMediaError("ffprobe returned invalid JSON") from exc

        fmt = data.get("format") or {}
        streams = data.get("streams") or []
        video_streams = [
            s for s in streams
            if s.get("codec_type") == "video" and int((s.get("disposition") or {}).get("attached_pic") or 0) != 1
        ]
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        if not video_streams and not audio_streams:
            raise CorruptMediaError("no audio or video streams found")

        def _to_float(value: object) -> float | None:
            try:
                number = float(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None
            return number if number > 0 else None

        def _to_int(value: object) -> int | None:
            try:
                return int(float(value))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None

        duration = _to_float(fmt.get("duration"))
        if duration is None:
            for stream in [*video_streams, *audio_streams]:
                duration = _to_float(stream.get("duration"))
                if duration:
                    break
        video = video_streams[0] if video_streams else None
        audio = audio_streams[0] if audio_streams else None
        format_name = str(fmt.get("format_name") or "")
        return MediaProbe(
            path=str(file_path),
            size_bytes=file_path.stat().st_size,
            duration=duration,
            format_names=tuple(n for n in format_name.split(",") if n),
            has_video=bool(video_streams),
            has_audio=bool(audio_streams),
            width=_to_int(video.get("width")) if video else None,
            height=_to_int(video.get("height")) if video else None,
            video_codec=str(video.get("codec_name")) if video and video.get("codec_name") else None,
            audio_codec=str(audio.get("codec_name")) if audio and audio.get("codec_name") else None,
            audio_bitrate=_to_int(audio.get("bit_rate")) if audio else None,
            overall_bitrate=_to_int(fmt.get("bit_rate")),
            sample_rate=_to_int(audio.get("sample_rate")) if audio else None,
            channels=_to_int(audio.get("channels")) if audio else None,
            video_streams=len(video_streams),
            audio_streams=len(audio_streams),
        )

    async def convert(
        self,
        input_path: Path,
        output_path: Path,
        *,
        target: AudioTarget | VideoTarget,
        probe: MediaProbe,
        bitrate_kbps: int | None = None,
        token: CancellationToken | None = None,
        progress_cb: ProgressCallback | None = None,
        timeout: float | None = None,
        trace: object | None = None,
        aac_coder: str | None = None,
    ) -> Path:
        """Run FFmpeg conversion with progress reporting and cancellation support.

        ``aac_coder`` overrides the service-level AAC encoder mode for this call
        (None uses ``self.aac_coder``); it only affects AAC audio encoding.
        """
        coder = self.aac_coder if aac_coder is None else normalize_aac_coder(aac_coder)
        if isinstance(target, AudioTarget):
            if target not in self._audio_targets:
                raise UnsupportedFormatError(f"audio target {target.key} is not supported by this FFmpeg build")
            if not probe.has_audio:
                raise NoAudioStreamError("input has no audio stream")
            if not target.lossless and bitrate_kbps not in target.bitrates:
                raise UnsupportedFormatError(f"bitrate {bitrate_kbps} is not valid for {target.key}")
            copy_audio = audio_stream_copy_ok(probe, target, bitrate_kbps)
            cmd = build_audio_args(
                self.capabilities.ffmpeg_path, input_path, output_path, target, bitrate_kbps,
                threads=self.threads, copy_audio=copy_audio, aac_coder=coder,
            )
            label = f"{target.label}" + (f" {bitrate_kbps}kbps" if bitrate_kbps else "")
            logger.info(
                "audio conversion plan: target=%s copy=%s source_codec=%s source_bitrate=%s",
                target.key, copy_audio, probe.audio_codec, probe.audio_bitrate,
            )
        else:
            if target not in self._video_targets:
                raise UnsupportedFormatError(f"video target {target.key} is not supported by this FFmpeg build")
            if not probe.has_video:
                raise NoVideoStreamError("input has no video stream")
            copy_video, copy_audio = video_stream_copy_plan(probe, target)
            cmd = build_video_args(
                self.capabilities.ffmpeg_path, input_path, output_path, target,
                threads=self._video_threads(target), copy_video=copy_video, copy_audio=copy_audio,
                aac_coder=coder,
            )
            label = target.label
            logger.info(
                "video conversion plan: target=%s copy_video=%s copy_audio=%s vcodec=%s acodec=%s",
                target.key, copy_video, copy_audio, probe.video_codec, probe.audio_codec,
            )

        duration = probe.duration if probe.duration and probe.duration > 0 else None
        state: dict[str, float | None] = {"seconds": None, "speed": None}
        last_percent = -1.0

        async def _on_progress_line(line: str) -> None:
            nonlocal last_percent
            if "=" not in line:
                return
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if key == "out_time":
                seconds = _parse_ffmpeg_time_seconds(value)
                if seconds is not None:
                    state["seconds"] = seconds
            elif key == "speed":
                try:
                    state["speed"] = float(value.rstrip("x"))
                except ValueError:
                    pass
            elif key == "progress" and progress_cb is not None:
                seconds = state["seconds"]
                if value == "end":
                    percent = 100.0
                elif duration and seconds is not None:
                    percent = max(0.0, min(99.0, seconds / duration * 100.0))
                else:
                    percent = None
                if percent is None or abs(percent - last_percent) >= 0.5 or percent == 100.0:
                    last_percent = percent if percent is not None else -1.0
                    await progress_cb(
                        ProgressUpdate(
                            phase="converting",
                            percent=percent,
                            speed=state["speed"],
                            label=label,
                        )
                    )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = await run_streaming_process(
                cmd,
                token=token,
                stdout_handler=_on_progress_line,
                stdout_mode="lines",
                timeout=timeout or self.conversion_timeout,
                trace=trace,
            )
            if token is not None and token.cancelled:
                raise JobCancelledError("conversion cancelled")
            if result.timed_out:
                raise ConversionTimeoutError(f"conversion timed out after {timeout or self.conversion_timeout}s")
            if result.returncode != 0:
                tail = " ".join(result.stderr.strip().split())[:300]
                err = ConversionError(f"ffmpeg exited with {result.returncode}: {tail}")
                err.exit_code = result.returncode  # type: ignore[attr-defined]
                raise err
            if not output_path.is_file() or output_path.stat().st_size == 0:
                raise ConversionError("ffmpeg produced no output")
            return output_path
        except BaseException:
            # Never leave a partial output behind (the queue also removes the workdir).
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
