"""Dynamic format catalog tests (only real qualities, real FFmpeg capabilities)."""
from __future__ import annotations

from dataclasses import replace

from mediabot.ffmpeg import FFmpegCapabilities, estimate_audio_bytes
from mediabot.formats import (
    build_audio_options,
    build_video_options,
    find_audio_target,
    find_video_target,
    get_audio_option,
)
from mediabot.models import MediaFormat, MediaInfo, MediaProbe

MB = 1024 * 1024


def _info(formats: list[MediaFormat]) -> MediaInfo:
    has_video = any(f.has_video for f in formats)
    has_audio = any(f.has_audio for f in formats)
    heights = tuple(sorted({f.height for f in formats if f.has_video and f.height}, reverse=True))
    return MediaInfo(
        url="https://example.com/v",
        extractor="Youtube",
        title="T",
        uploader="U",
        duration=60.0,
        is_live=False,
        formats=tuple(formats),
        heights=heights,
        best_height=heights[0] if heights else None,
        has_video=has_video,
        has_audio=has_audio,
    )


def _caps(encoders: set[str] | None = None, muxers: set[str] | None = None) -> FFmpegCapabilities:
    return FFmpegCapabilities(
        ffmpeg_path="ffmpeg",
        ffprobe_path="ffprobe",
        version="test",
        encoders=frozenset(encoders or {"libmp3lame", "aac", "libopus", "pcm_s16le", "flac", "libx264", "libvpx-vp9"}),
        muxers=frozenset(muxers or {"mp3", "ipod", "opus", "adts", "wav", "flac", "mp4", "matroska", "webm"}),
    )


def test_video_options_include_only_available_heights() -> None:
    formats = [
        MediaFormat("137", "mp4", height=1080, width=1920, vcodec="avc1", acodec="none", filesize=20 * MB),
        MediaFormat("22", "mp4", height=720, width=1280, vcodec="avc1", acodec="aac", filesize=10 * MB),
        MediaFormat("135", "mp4", height=480, width=854, vcodec="avc1", acodec="none", filesize=5 * MB),
        MediaFormat("18", "mp4", height=360, width=640, vcodec="avc1", acodec="aac", filesize=3 * MB),
        MediaFormat("140", "m4a", vcodec="none", acodec="mp4a", filesize=1 * MB),
    ]
    info = _info(formats)
    options = build_video_options(info, 50 * MB)
    assert [o.key for o in options] == ["best", "1080", "720", "480", "360"]
    assert options[0].format_selector == "bestvideo+bestaudio/best"
    assert options[0].height == 1080
    assert options[1].format_selector == "bestvideo[height=1080]+bestaudio/best[height=1080]"
    # Best = best video-only (20MB) + best audio (1MB)
    assert options[0].estimated_bytes == 21 * MB
    assert options[0].exceeds_limit is False


def test_video_options_do_not_invent_missing_qualities() -> None:
    formats = [
        MediaFormat("v", "mp4", height=240, width=320, vcodec="avc1", acodec="none", filesize=2 * MB),
        MediaFormat("v2", "mp4", height=144, width=256, vcodec="avc1", acodec="none", filesize=1 * MB),
        MediaFormat("a", "m4a", vcodec="none", acodec="mp4a", filesize=1 * MB),
    ]
    options = build_video_options(_info(formats), 50 * MB)
    assert [o.key for o in options] == ["best", "240", "144"]
    assert "720" not in [o.key for o in options]


def test_video_options_unknown_height_only_best() -> None:
    info = _info([MediaFormat("mp4", "mp4")])  # generic direct link, no metadata
    assert info.has_video and info.has_audio and info.heights == ()
    options = build_video_options(info, 50 * MB)
    assert len(options) == 1 and options[0].key == "best" and options[0].height is None


def test_video_options_exceeds_limit_flag() -> None:
    formats = [
        MediaFormat("v", "mp4", height=1080, vcodec="avc1", acodec="none", filesize=80 * MB),
        MediaFormat("a", "m4a", vcodec="none", acodec="mp4a", filesize=2 * MB),
    ]
    options = build_video_options(_info(formats), 50 * MB)
    best = options[0]
    assert best.estimated_bytes == 82 * MB
    assert best.exceeds_limit is True


def test_video_options_extra_heights_capped_at_six() -> None:
    heights = [2160, 1440, 1080, 720, 480, 360, 240, 144]
    formats = [
        MediaFormat(f"v{h}", "mp4", height=h, vcodec="avc1", acodec="none", filesize=1 * MB) for h in heights
    ]
    formats.append(MediaFormat("a", "m4a", vcodec="none", acodec="mp4a", filesize=1 * MB))
    options = build_video_options(_info(formats), 500 * MB)
    keys = [o.key for o in options]
    assert keys[0] == "best"
    assert len(keys) == 7  # best + 6 heights
    assert set(keys[1:]) == {"2160", "1440", "1080", "720", "480", "360"}


def test_video_estimate_prefers_direct_https_over_hls() -> None:
    # HLS variants have unknown size and high tbr; yt-dlp's proto sort picks direct HTTPS.
    formats = [
        MediaFormat("hls", "mp4", height=1080, vcodec="vp09", acodec="none", tbr=9000, protocol="m3u8_native"),
        MediaFormat("direct", "mp4", height=1080, vcodec="avc1", acodec="none", filesize=80 * MB, protocol="https"),
        MediaFormat("a_hls", "mp4", vcodec="none", acodec="mp4a", protocol="m3u8_native"),
        MediaFormat("a", "m4a", vcodec="none", acodec="mp4a", filesize=2 * MB, protocol="https"),
    ]
    options = build_video_options(_info(formats), 50 * MB)
    assert options[0].estimated_bytes == 82 * MB
    assert options[0].exceeds_limit is True


def test_no_video_means_no_video_options() -> None:
    info = _info([MediaFormat("a", "mp3", vcodec="none", acodec="mp3")])
    assert build_video_options(info, 50 * MB) == ()


def test_video_only_source_selectors_do_not_require_audio() -> None:
    formats = [
        MediaFormat("v1080", "mp4", height=1080, width=1920, vcodec="avc1", acodec="none", filesize=20 * MB),
        MediaFormat("v720", "mp4", height=720, width=1280, vcodec="avc1", acodec="none", filesize=10 * MB),
    ]
    info = _info(formats)
    assert info.has_video and not info.has_audio
    options = build_video_options(info, 50 * MB)
    assert [o.key for o in options] == ["best", "1080", "720"]
    assert options[0].format_selector == "bestvideo/best"
    assert options[1].format_selector == "bestvideo[height=1080]/best[height=1080]"
    assert options[0].estimated_bytes == 20 * MB


def test_audio_options_all_capabilities() -> None:
    options = build_audio_options(duration=60.0, capabilities=_caps(), max_output_bytes=50 * MB)
    assert [o.target.key for o in options] == ["mp3", "m4a", "opus", "aac", "wav", "flac"]
    mp3 = get_audio_option(options, "mp3")
    assert mp3 is not None
    assert [b.bitrate_kbps for b in mp3.bitrates] == [128, 192, 320]
    assert all(b.allowed for b in mp3.bitrates)
    wav = get_audio_option(options, "wav")
    assert wav is not None and wav.bitrates[0].bitrate_kbps is None
    # 60s stereo 48kHz 16-bit = ~11.5 MB
    assert wav.bitrates[0].estimated_bytes == 48000 * 2 * 2 * 60 + 44


def test_audio_options_respect_ffmpeg_encoder_availability() -> None:
    caps = _caps(encoders={"libmp3lame", "aac", "pcm_s16le"}, muxers={"mp3", "ipod", "wav"})
    options = build_audio_options(duration=30.0, capabilities=caps, max_output_bytes=50 * MB)
    assert [o.target.key for o in options] == ["mp3", "m4a", "wav"]
    assert find_audio_target(caps, "flac") is None
    assert find_video_target(caps, "mp4") is None
    assert caps.audio_targets() and len(caps.audio_targets()) == 3


def test_audio_options_filter_by_size_limit() -> None:
    # 60 minutes: 128kbps mp3 ~ 56 MB > 50 MB limit -> all mp3 bitrates disallowed -> target hidden
    options = build_audio_options(duration=3600.0, capabilities=_caps(), max_output_bytes=50 * MB)
    assert get_audio_option(options, "mp3") is None
    assert get_audio_option(options, "wav") is None
    # Opus 64 kbps ~ 28 MB fits, so opus remains with only low bitrates allowed.
    opus = get_audio_option(options, "opus")
    assert opus is not None
    # 128 kbps for 60 min is ~59 MB > 50 MB, so only 64 and 96 kbps fit.
    allowed = [b.bitrate_kbps for b in opus.bitrates if b.allowed]
    assert allowed == [64, 96]
    assert any(not b.allowed for b in opus.bitrates)


def test_audio_options_unknown_duration_keeps_all() -> None:
    options = build_audio_options(duration=None, capabilities=_caps(), max_output_bytes=50 * MB)
    assert get_audio_option(options, "mp3") is not None
    assert get_audio_option(options, "wav") is not None
    assert all(b.estimated_bytes is None for b in get_audio_option(options, "mp3").bitrates)


def test_audio_options_no_audio_stream() -> None:
    assert build_audio_options(duration=10.0, capabilities=_caps(), max_output_bytes=50 * MB, has_audio=False) == ()


def test_estimate_audio_bytes_edges() -> None:
    probe = MediaProbe(path="", size_bytes=0, duration=None, format_names=(), has_video=False, has_audio=True)
    target = find_audio_target(_caps(), "mp3")
    assert target is not None
    assert estimate_audio_bytes(probe, target, 192) is None
    probe2 = replace(probe, duration=10.0)
    assert estimate_audio_bytes(probe2, target, 192) == int(192 * 1000 / 8 * 10 * 1.03)
    flac = find_audio_target(_caps(), "flac")
    assert flac is not None
    assert estimate_audio_bytes(probe2, flac, None) == int(48000 * 2 * 2 * 10 * 0.55)
