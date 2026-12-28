"""Real FFmpeg/ffprobe integration tests (no network)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import psutil
import pytest

from mediabot.errors import (
    ConversionError,
    ConversionTimeoutError,
    CorruptMediaError,
    JobCancelledError,
    NoAudioStreamError,
    NoVideoStreamError,
    UnsupportedFormatError,
)
from mediabot.ffmpeg import AUDIO_TARGETS, FFmpegService, VIDEO_TARGETS, build_audio_args, build_video_args
from mediabot.models import ProgressUpdate
from mediabot.process import CancellationToken


@pytest.fixture
def service(caps) -> FFmpegService:
    return FFmpegService(caps, probe_timeout=15, conversion_timeout=90)


def _raw_probe(path: Path) -> dict:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-print_format", "json", "-show_format", "-show_streams", "-i", str(path)],
        capture_output=True, text=True, check=True, timeout=20,
    )
    return json.loads(res.stdout)


def test_capabilities_detect_real_build(caps) -> None:
    assert caps.version
    assert {"mp3", "m4a", "opus", "aac", "wav", "flac"} <= {t.key for t in caps.audio_targets()}
    assert {"mp4", "mkv", "webm"} <= {t.key for t in caps.video_targets()}
    assert caps.has_encoder("libx264") and caps.has_muxer("mp4")


async def test_probe_video_and_audio(service: FFmpegService, sample_video: Path, sample_audio: Path) -> None:
    pv = await service.probe(sample_video)
    assert pv.has_video and pv.has_audio
    assert 2.8 <= (pv.duration or 0) <= 3.2
    assert (pv.width, pv.height) == (320, 240)
    assert pv.video_codec == "h264" and pv.audio_codec == "aac"
    assert pv.sample_rate == 44100 and pv.channels and pv.channels >= 1
    assert pv.size_bytes == sample_video.stat().st_size

    pa = await service.probe(sample_audio)
    assert pa.has_audio and not pa.has_video
    assert pa.audio_codec == "mp3"
    assert 2.8 <= (pa.duration or 0) <= 3.2


async def test_probe_corrupt_and_empty_files(service: FFmpegService, corrupt_file: Path, tmp_path: Path) -> None:
    with pytest.raises(CorruptMediaError):
        await service.probe(corrupt_file)
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(CorruptMediaError):
        await service.probe(empty)
    with pytest.raises(CorruptMediaError):
        await service.probe(tmp_path / "missing.mp4")


async def test_probe_blocks_external_protocol_in_hls_playlist(
    service: FFmpegService, local_server, tmp_path: Path
) -> None:
    # A malicious uploaded playlist references an HTTP segment. ffprobe is run
    # with -protocol_whitelist file, so it must not fetch the remote segment.
    playlist = tmp_path / "evil.m3u8"
    playlist.write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.0,\n"
        f"{local_server.base_url}/segment.ts\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    with pytest.raises(CorruptMediaError):
        await service.probe(playlist)
    assert "/segment.ts" not in local_server.requests


@pytest.mark.parametrize("target", AUDIO_TARGETS, ids=lambda t: t.key)
async def test_convert_audio_all_targets(service: FFmpegService, sample_video: Path, target, tmp_path: Path) -> None:
    probe = await service.probe(sample_video)
    bitrate = target.bitrates[1] if target.bitrates else None
    output = tmp_path / f"out_{target.key}.{target.ext}"
    events: list[ProgressUpdate] = []

    async def cb(update: ProgressUpdate) -> None:
        events.append(update)

    result = await service.convert(sample_video, output, target=target, probe=probe, bitrate_kbps=bitrate, progress_cb=cb)
    assert result == output and output.stat().st_size > 0
    p = await service.probe(output)
    assert p.has_audio and not p.has_video
    expected_codec = {"mp3": "mp3", "m4a": "aac", "opus": "opus", "aac": "aac", "wav": "pcm_s16le", "flac": "flac"}[target.key]
    assert p.audio_codec == expected_codec
    assert 2.5 <= (p.duration or 0) <= 3.5
    assert events and all(e.phase == "converting" for e in events)
    assert events[-1].percent == 100.0
    # Metadata from the source is stripped; only container/encoder boilerplate may remain.
    raw = _raw_probe(output)
    tags = raw.get("format", {}).get("tags", {})
    assert set(k.lower() for k in tags) <= {"encoder", "major_brand", "minor_version", "compatible_brands"}


@pytest.mark.parametrize("target", VIDEO_TARGETS, ids=lambda t: t.key)
async def test_convert_video_all_targets(service: FFmpegService, sample_video: Path, target, tmp_path: Path) -> None:
    probe = await service.probe(sample_video)
    output = tmp_path / f"out_{target.key}.{target.ext}"
    await service.convert(sample_video, output, target=target, probe=probe)
    assert output.stat().st_size > 0
    p = await service.probe(output)
    assert p.has_video and p.has_audio
    expected_v = {"mp4": "h264", "mkv": "h264", "webm": "vp9"}[target.key]
    expected_a = {"mp4": "aac", "mkv": "aac", "webm": "opus"}[target.key]
    assert p.video_codec == expected_v and p.audio_codec == expected_a
    assert p.width == 320 and p.height == 240
    assert 2.5 <= (p.duration or 0) <= 3.5


async def test_convert_stream_errors(service: FFmpegService, sample_video: Path, sample_audio: Path, sample_video_no_audio: Path, tmp_path: Path) -> None:
    pv = await service.probe(sample_video)
    pa = await service.probe(sample_audio)
    pno = await service.probe(sample_video_no_audio)
    assert pno.has_video and not pno.has_audio
    mp3 = next(t for t in AUDIO_TARGETS if t.key == "mp3")
    mp4 = next(t for t in VIDEO_TARGETS if t.key == "mp4")
    with pytest.raises(NoVideoStreamError):
        await service.convert(sample_audio, tmp_path / "x.mp4", target=mp4, probe=pa)
    with pytest.raises(NoAudioStreamError):
        await service.convert(sample_video_no_audio, tmp_path / "x.mp3", target=mp3, probe=pno, bitrate_kbps=192)
    with pytest.raises(UnsupportedFormatError):
        await service.convert(sample_video, tmp_path / "x.mp3", target=mp3, probe=pv, bitrate_kbps=999)
    # Video without audio can still be converted to MP4 (optional audio map).
    out = await service.convert(sample_video_no_audio, tmp_path / "noaudio.mp4", target=mp4, probe=pno)
    assert out.exists()


async def test_conversion_timeout_kills_ffmpeg_and_removes_partial_output(
    service: FFmpegService, sample_long_video: Path, tmp_path: Path
) -> None:
    probe = await service.probe(sample_long_video)
    webm = next(t for t in VIDEO_TARGETS if t.key == "webm")
    output = tmp_path / "timeout.webm"
    t0 = time.perf_counter()
    with pytest.raises(ConversionTimeoutError):
        await service.convert(sample_long_video, output, target=webm, probe=probe, timeout=0.25)
    assert time.perf_counter() - t0 < 6
    assert not output.exists()


async def test_cancel_running_conversion_kills_process(
    service: FFmpegService, sample_long_video: Path, tmp_path: Path
) -> None:
    probe = await service.probe(sample_long_video)
    webm = next(t for t in VIDEO_TARGETS if t.key == "webm")
    output = tmp_path / "cancel.webm"
    token = CancellationToken()
    t0 = time.perf_counter()
    task = asyncio.create_task(
        service.convert(sample_long_video, output, target=webm, probe=probe, token=token, timeout=60)
    )
    await asyncio.sleep(0.35)
    token.cancel()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, timeout=8)
    assert time.perf_counter() - t0 < 8
    assert not output.exists()
    await asyncio.sleep(0.3)
    # No ffmpeg child of this test process may survive.
    me = psutil.Process()
    surviving = [c for c in me.children(recursive=True) if "ffmpeg" in c.name().lower()]
    assert surviving == []


def test_build_args_never_uses_shell_and_whitelists_input_protocol() -> None:
    mp3 = next(t for t in AUDIO_TARGETS if t.key == "mp3")
    mp4 = next(t for t in VIDEO_TARGETS if t.key == "mp4")
    a = build_audio_args("ffmpeg", Path("in.mp4"), Path("out.mp3"), mp3, 192)
    v = build_video_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), mp4)
    for args in (a, v):
        assert args[0] == "ffmpeg"
        assert "-protocol_whitelist" in args
        assert args[args.index("-protocol_whitelist") + 1] == "file"
        assert "-map_metadata" in args
        assert "-nostdin" in args
    assert "libmp3lame" in a and "192k" in a
    assert "libx264" in v and "aac" in v
