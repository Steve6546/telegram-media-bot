"""DownloadManager and ConversionEngine integration tests."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from mediabot.cache import AsyncTTLLRUCache, SingleFlight
from mediabot.errors import (
    BlockedUrlError,
    InvalidUrlError,
    MediaTooLongError,
    OutputTooLargeError,
    SourceTooLargeError,
)
from mediabot.ffmpeg import FFmpegService
from mediabot.formats import build_audio_options, build_video_options, find_audio_target
from mediabot.models import MediaFormat, MediaInfo, ProgressUpdate
from mediabot.process import CancellationToken
from mediabot.security import UrlGuard
from mediabot.services import ConversionEngine, DownloadManager
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings

SAMPLE_MP4 = "https://download.samplelib.com/mp4/sample-5s.mp4"
YOUTUBE_TEST_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def _manager(tmp_path: Path, **overrides) -> DownloadManager:
    settings = make_settings(tmp_path, **overrides)
    return DownloadManager(
        settings,
        ytdlp=YtDlpService(settings),
        url_guard=UrlGuard(max_length=settings.max_url_length),
        cache=AsyncTTLLRUCache(settings.analysis_cache_size, settings.analysis_cache_ttl_seconds),
        singleflight=SingleFlight(),
    )


async def test_ssrf_targets_blocked_before_any_network(tmp_path) -> None:
    dm = _manager(tmp_path)
    for bad in [
        "http://127.0.0.1/secret", "http://localhost/x", "http://[::1]/x",
        "http://169.254.169.254/latest/meta-data/", "http://192.168.1.1/", "http://10.0.0.1/",
        "http://service.internal/x", "http://example.com:8080/x",
    ]:
        t0 = time.perf_counter()
        with pytest.raises((BlockedUrlError, InvalidUrlError)):
            await dm.analyze_url(bad)
        assert time.perf_counter() - t0 < 1.0
    assert dm.analyses == 0 and dm.cache.stats["hits"] == 0


async def test_download_video_rejects_estimated_oversize_without_network(tmp_path) -> None:
    dm = _manager(tmp_path)
    formats = (
        MediaFormat("v", "mp4", height=1080, vcodec="avc1", acodec="none", filesize=80 * 1024 * 1024),
        MediaFormat("a", "m4a", vcodec="none", acodec="mp4a", filesize=2 * 1024 * 1024),
    )
    info = MediaInfo(
        url="https://example.com/v", extractor="X", title="T", uploader=None, duration=10.0, is_live=False,
        formats=formats, heights=(1080,), best_height=1080, has_video=True, has_audio=True,
    )
    option = build_video_options(info, dm.settings.max_output_bytes)[0]
    assert option.exceeds_limit is True
    workdir = tmp_path / "wd"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    with pytest.raises(OutputTooLargeError):
        await dm.download_video(info, option, workdir, token=token, progress_cb=cb, progress_label="best")


async def test_conversion_engine_limits_and_options(tmp_path, caps, sample_long_video: Path) -> None:
    ff = FFmpegService(caps, probe_timeout=15, conversion_timeout=60)
    engine_limit = ConversionEngine(make_settings(tmp_path / "a", max_duration_seconds=1), ffmpeg=ff)
    with pytest.raises(MediaTooLongError):
        await engine_limit.probe(sample_long_video)

    engine = ConversionEngine(make_settings(tmp_path / "b", max_output_file_mb=1), ffmpeg=ff)
    probe = await engine.probe(sample_long_video)
    assert probe.duration and probe.duration >= 24
    options = engine.audio_options(probe)
    keys = [o.target.key for o in options]
    # 25s mono 44.1kHz: WAV ~2.2MB and FLAC ~1.2MB exceed 1MB and must be hidden.
    assert "wav" not in keys and "flac" not in keys
    mp3 = next(o for o in options if o.target.key == "mp3")
    allowed = [b.bitrate_kbps for b in mp3.bitrates if b.allowed]
    assert 128 in allowed and 192 in allowed
    # 25s @ 320kbps is ~0.98 MiB, which still fits under 1 MiB.
    assert 320 in allowed

    workdir = tmp_path / "work"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    # Forcing WAV despite the limit is caught after conversion.
    wav = find_audio_target(caps, "wav")
    assert wav is not None
    with pytest.raises(OutputTooLargeError):
        await engine.convert_audio(
            sample_long_video, workdir, probe=probe, target=wav, bitrate_kbps=None, token=token, progress_cb=cb
        )
    mp3_target = find_audio_target(caps, "mp3")
    assert mp3_target is not None
    out = await engine.convert_audio(
        sample_long_video, workdir, probe=probe, target=mp3_target, bitrate_kbps=128, token=token, progress_cb=cb
    )
    assert out.exists() and out.stat().st_size <= 1024 * 1024
    assert {t.key for t in engine.video_targets(probe)} == {"mp4", "mkv", "webm"}
    assert len(options) >= 2


@pytest.mark.parametrize("direct", [False, True])
async def test_analysis_concurrency_is_bounded(tmp_path, direct, monkeypatch) -> None:
    settings = make_settings(tmp_path, max_concurrent_analyses=2)
    active = 0
    peak = 0

    class SlowYtDlp:
        async def analyze(self, url: str, *, token=None, trace=None, guard=None) -> MediaInfo:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.08)
                return MediaInfo(
                    url=url, extractor="X", title="T", uploader=None, duration=10.0, is_live=False,
                    formats=(MediaFormat("18", "mp4", height=360, vcodec="avc1", acodec="aac"),),
                    heights=(360,), best_height=360, has_video=True, has_audio=True,
                )
            finally:
                active -= 1

    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    dm = DownloadManager(
        settings,
        ytdlp=SlowYtDlp(),  # type: ignore[arg-type]
        url_guard=UrlGuard(resolver=resolver),
        cache=AsyncTTLLRUCache(16, 60),
        singleflight=SingleFlight(),
    )
    if direct:
        monkeypatch.setattr(dm.direct, "analyze", SlowYtDlp().analyze)
    suffix = ".mp4" if direct else ""
    results = await asyncio.gather(*(dm.analyze_url(f"https://example.com/v{i}{suffix}") for i in range(6)))
    assert len(results) == 6
    assert peak == 2
    assert dm.analyses == 6


async def test_download_audio_source_maps_source_limit(tmp_path, local_server, sample_video: Path) -> None:
    big = tmp_path / "two_megabytes.mp4"
    big.write_bytes(sample_video.read_bytes() + b"\x00" * (2 * 1024 * 1024))
    local_server.media_path = big
    dm = _manager(tmp_path, max_output_file_mb=1, max_source_download_mb=1, ytdlp_egress_guard=False)
    url = f"{local_server.base_url}/file.mp4"
    info = await dm.ytdlp.analyze(url)
    workdir = tmp_path / "job"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    with pytest.raises(SourceTooLargeError) as exc_info:
        await dm.download_audio_source(info, workdir, token=token, progress_cb=cb, progress_label="audio")
    assert exc_info.value.user_key == "source_too_large"
    assert exc_info.value.params["limit_mb"] == 1


@pytest.mark.live
async def test_live_analyze_cache_hit_and_video_download(tmp_path, caps) -> None:
    dm = _manager(tmp_path)
    t0 = time.perf_counter()
    info = await dm.analyze_url(SAMPLE_MP4)
    first_elapsed = time.perf_counter() - t0
    assert info.has_video and info.has_audio
    assert info.extractor.lower() == "generic"
    assert dm.analyses == 1

    t1 = time.perf_counter()
    cached = await dm.analyze_url(SAMPLE_MP4)
    cached_elapsed = time.perf_counter() - t1
    assert cached is info
    assert cached_elapsed < 0.5
    assert cached_elapsed < first_elapsed
    assert dm.cache.stats["hits"] == 1
    assert dm.analyses == 1  # no second extraction

    options = build_video_options(info, dm.settings.max_output_bytes)
    assert options and options[0].key == "best"
    workdir = tmp_path / "job"
    workdir.mkdir()
    token = CancellationToken()
    events: list[ProgressUpdate] = []

    async def cb(update: ProgressUpdate) -> None:
        events.append(update)

    path = await dm.download_video(
        info, options[0], workdir, token=token, progress_cb=cb, progress_label="best"
    )
    assert path.exists() and path.suffix == ".mp4"
    assert path.stat().st_size > 1_000_000
    assert events and events[0].phase == "downloading"
    probe = await FFmpegService(caps).probe(path)
    assert probe.has_video and probe.has_audio and probe.duration and probe.duration >= 5


@pytest.mark.live
async def test_live_singleflight_collapses_parallel_analysis(tmp_path) -> None:
    dm = _manager(tmp_path)
    a, b = await asyncio.gather(dm.analyze_url(SAMPLE_MP4), dm.analyze_url(SAMPLE_MP4))
    assert a is b
    assert dm.analyses == 1
    assert dm.singleflight.inflight_count == 0


SOUNDCLOUD_TEST_TRACK = "https://soundcloud.com/forss/flickermood"


@pytest.mark.live
async def test_live_soundcloud_audio_only_flow(tmp_path, caps) -> None:
    dm = _manager(tmp_path, download_timeout_seconds=120)
    info = await dm.analyze_url(SOUNDCLOUD_TEST_TRACK)
    assert info.extractor.lower() == "soundcloud"
    assert info.has_audio and not info.has_video
    assert info.duration and 180 <= info.duration <= 260
    assert build_video_options(info, dm.settings.max_output_bytes) == ()
    options = build_audio_options(
        duration=info.duration, capabilities=caps, max_output_bytes=dm.settings.max_output_bytes, has_audio=True
    )
    assert "mp3" in [o.target.key for o in options]

    workdir = tmp_path / "sc_job"
    workdir.mkdir()
    token = CancellationToken()
    events: list[ProgressUpdate] = []

    async def cb(update: ProgressUpdate) -> None:
        events.append(update)

    source = await dm.download_audio_source(info, workdir, token=token, progress_cb=cb, progress_label="audio")
    assert source.exists() and source.stat().st_size > 500_000
    proxy = dm.ytdlp.egress_proxy
    assert proxy is not None and proxy.stats.accepted > 0 and proxy.stats.blocked == 0
    engine = ConversionEngine(dm.settings, ffmpeg=FFmpegService(caps, conversion_timeout=120))
    probe = await engine.probe(source)
    assert probe.has_audio
    mp3 = find_audio_target(caps, "mp3")
    assert mp3 is not None
    out = await engine.convert_audio(
        source, workdir, probe=probe, target=mp3, bitrate_kbps=128, token=token, progress_cb=cb
    )
    assert out.exists() and out.stat().st_size > 100_000
    out_probe = await engine.probe(out)
    assert out_probe.audio_codec == "mp3" and not out_probe.has_video
    assert {e.phase for e in events} >= {"downloading", "converting"}
    await dm.ytdlp.close()


@pytest.mark.live
async def test_live_youtube_audio_extraction_flow(tmp_path, caps) -> None:
    dm = _manager(tmp_path)
    info = await dm.analyze_url(YOUTUBE_TEST_VIDEO)
    assert info.extractor.lower() == "youtube"
    assert info.has_audio and info.duration and info.duration >= 15
    options = build_audio_options(
        duration=info.duration, capabilities=caps, max_output_bytes=dm.settings.max_output_bytes, has_audio=info.has_audio
    )
    keys = [o.target.key for o in options]
    assert keys == ["mp3", "m4a", "opus", "aac", "wav", "flac"]

    workdir = tmp_path / "audio_job"
    workdir.mkdir()
    token = CancellationToken()
    events: list[ProgressUpdate] = []

    async def cb(update: ProgressUpdate) -> None:
        events.append(update)

    source = await dm.download_audio_source(
        info, workdir, token=token, progress_cb=cb, progress_label="audio"
    )
    assert source.exists() and source.stat().st_size > 10_000
    engine = ConversionEngine(dm.settings, ffmpeg=FFmpegService(caps))
    probe = await engine.probe(source)
    assert probe.has_audio
    mp3 = find_audio_target(caps, "mp3")
    assert mp3 is not None
    out = await engine.convert_audio(
        source, workdir, probe=probe, target=mp3, bitrate_kbps=192, token=token, progress_cb=cb
    )
    assert out.exists() and out.suffix == ".mp3" and out.stat().st_size > 50_000
    phases = {e.phase for e in events}
    assert "downloading" in phases and "converting" in phases
    out_probe = await engine.probe(out)
    assert out_probe.audio_codec == "mp3" and not out_probe.has_video
    assert out_probe.duration and 15 <= out_probe.duration <= 23
