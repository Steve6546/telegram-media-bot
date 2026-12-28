"""Real yt-dlp integration tests: local HTTP server (deterministic) + live sites."""
from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import pytest

from mediabot.config import Settings
from mediabot.errors import (
    DownloadError,
    DownloadTimeoutError,
    FileTooLargeError,
    JobCancelledError,
    LiveStreamNotSupportedError,
    MediaUnavailableError,
    PlaylistNotSupportedError,
    UnsupportedFormatError,
    UnsupportedPlatformError,
)
from mediabot.ffmpeg import FFmpegService, detect_capabilities
from mediabot.process import CancellationToken
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings


@pytest.fixture
async def ytdlp(tmp_path) -> YtDlpService:
    # Local HTTP fixture runs on 127.0.0.1, which the production egress guard
    # intentionally blocks. The guard itself is tested in test_egress_guard.py.
    service = YtDlpService(
        make_settings(
            tmp_path,
            download_timeout_seconds=20,
            ytdlp_timeout_seconds=30,
            ytdlp_egress_guard=False,
        )
    )
    try:
        yield service
    finally:
        await service.close()


async def test_analyze_and_download_local_file(ytdlp: YtDlpService, local_server, tmp_path: Path, caps) -> None:
    url = f"{local_server.base_url}/file.mp4"
    info = await ytdlp.analyze(url)
    assert info.extractor.lower() == "generic"
    assert info.has_video and info.has_audio
    assert info.formats and info.formats[0].ext == "mp4"
    assert info.duration is None  # generic direct link does not expose duration

    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()
    events = []

    async def cb(update) -> None:
        events.append(update)

    path = await ytdlp.download(
        url, "bestvideo+bestaudio/best", workdir, token=token, progress_cb=cb, progress_label="best"
    )
    assert path.exists() and path.suffix == ".mp4"
    assert path.stat().st_size == local_server.media_path.stat().st_size
    assert events and events[-1].phase == "downloading"
    probe = await FFmpegService(caps).probe(path)
    assert probe.has_video and probe.has_audio and 2.8 <= (probe.duration or 0) <= 3.2


async def test_download_max_filesize_enforced(ytdlp: YtDlpService, local_server, tmp_path: Path) -> None:
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    with pytest.raises(FileTooLargeError):
        await ytdlp.download(
            f"{local_server.base_url}/file.mp4", "best", workdir, token=token, progress_cb=cb, max_filesize=1024
        )


async def test_download_unknown_selector_raises_unsupported(ytdlp: YtDlpService, local_server, tmp_path: Path) -> None:
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    with pytest.raises(UnsupportedFormatError):
        await ytdlp.download(
            f"{local_server.base_url}/file.mp4", "format-does-not-exist-xyz", workdir, token=token, progress_cb=cb
        )


async def test_download_404_raises_unavailable(ytdlp: YtDlpService, local_server, tmp_path: Path) -> None:
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    with pytest.raises((MediaUnavailableError, DownloadError)):
        await ytdlp.download(
            f"{local_server.base_url}/missing", "best", workdir, token=token, progress_cb=cb
        )


async def test_download_disconnect_raises_error_without_hanging(ytdlp: YtDlpService, local_server, tmp_path: Path) -> None:
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    t0 = time.perf_counter()
    with pytest.raises(DownloadError):
        await ytdlp.download(
            f"{local_server.base_url}/disconnect.mp4", "best", workdir, token=token, progress_cb=cb
        )
    assert time.perf_counter() - t0 < 15


async def test_download_timeout_kills_ytdlp(ytdlp: YtDlpService, local_server, tmp_path: Path) -> None:
    ytdlp.settings.download_timeout_seconds = 1  # type: ignore[assignment]
    local_server.slow_seconds = 6.0
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()

    async def cb(update) -> None:
        return None

    t0 = time.perf_counter()
    with pytest.raises(DownloadTimeoutError):
        await ytdlp.download(
            f"{local_server.base_url}/slow.mp4", "best", workdir, token=token, progress_cb=cb
        )
    assert time.perf_counter() - t0 < 8


async def test_cancel_download_stops_ytdlp(ytdlp: YtDlpService, local_server, tmp_path: Path) -> None:
    local_server.slow_seconds = 8.0
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()
    started = asyncio.Event()

    async def cb(update) -> None:
        started.set()

    task = asyncio.create_task(
        ytdlp.download(f"{local_server.base_url}/slow.mp4", "best", workdir, token=token, progress_cb=cb)
    )
    await asyncio.wait_for(started.wait(), timeout=10)
    t0 = time.perf_counter()
    token.cancel()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, timeout=8)
    assert time.perf_counter() - t0 < 6
    assert not (workdir / "media.mp4").exists()  # no completed output; queue removes partials in production


def test_parse_info_rejects_playlists_live_and_empty(tmp_path) -> None:
    svc = YtDlpService(make_settings(tmp_path))
    with pytest.raises(PlaylistNotSupportedError):
        svc._parse_info({"_type": "playlist", "entries": [{"id": "1"}]}, "https://example.com/list")
    with pytest.raises(LiveStreamNotSupportedError):
        svc._parse_info({"_type": "video", "is_live": True, "formats": [{"format_id": "1", "ext": "mp4"}]}, "https://example.com/live")
    with pytest.raises(LiveStreamNotSupportedError):
        svc._parse_info({"_type": "video", "live_status": "is_upcoming", "formats": [{"format_id": "1", "ext": "mp4"}]}, "https://example.com/live")
    with pytest.raises(MediaUnavailableError):
        svc._parse_info({"_type": "video", "formats": []}, "https://example.com/empty")
    info = svc._parse_info(
        {
            "_type": "video", "title": "Test\nTitle", "extractor_key": "Generic", "duration": 12.5,
            "formats": [
                {"format_id": "18", "ext": "mp4", "height": 360, "vcodec": "avc1", "acodec": "mp4a", "filesize_approx": 1000},
                {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none"},
                {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a", "filesize": 500},
            ],
        },
        "https://example.com/v",
    )
    assert info.title == "Test Title"
    assert info.heights == (360,)
    assert len(info.formats) == 2
    assert info.formats[0].filesize == 1000  # filesize_approx normalized


# --------------------------- live network tests ---------------------------
@pytest.mark.live
async def test_live_youtube_extraction(ytdlp: YtDlpService) -> None:
    info = await ytdlp.analyze("https://www.youtube.com/watch?v=jNQXAC9IVRw")
    assert info.extractor.lower() == "youtube"
    assert info.has_video and info.has_audio
    assert 240 in info.heights
    assert info.duration and 15 <= info.duration <= 25
    assert info.title


@pytest.mark.live
async def test_live_direct_mp4_analyze_and_download(ytdlp: YtDlpService, tmp_path: Path, caps) -> None:
    url = "https://download.samplelib.com/mp4/sample-5s.mp4"
    info = await ytdlp.analyze(url)
    assert info.extractor.lower() == "generic"
    assert info.has_video and info.has_audio
    workdir = tmp_path / "dl"
    workdir.mkdir()
    token = CancellationToken()
    events = []

    async def cb(update) -> None:
        events.append(update)

    path = await ytdlp.download(
        url, "bestvideo+bestaudio/best", workdir, token=token, progress_cb=cb, progress_label="best"
    )
    assert path.exists() and path.stat().st_size > 100_000
    assert events
    probe = await FFmpegService(caps).probe(path)
    assert probe.has_video and probe.has_audio and probe.duration and 5.0 <= probe.duration <= 6.5


@pytest.mark.live
async def test_live_unsupported_url_raises(ytdlp: YtDlpService) -> None:
    with pytest.raises((UnsupportedPlatformError, MediaUnavailableError, DownloadError)):
        await ytdlp.analyze("https://example.com/")
