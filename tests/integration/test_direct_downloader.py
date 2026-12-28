"""Sprint 3 integration tests: direct HTTP downloader against a real local server.

The local server listens on 127.0.0.1; the SSRF guard helpers are patched in
``mediabot.direct`` only for these tests so the production DNS/IP policy stays
untouched (its rejection rules are covered in ``test_sprint3_units.py``).
"""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest
from aiohttp import web

import mediabot.direct as direct_mod
from mediabot.cache import AsyncTTLLRUCache, SingleFlight
from mediabot.direct import DirectDownloader, DirectInfo
from mediabot.errors import (
    BlockedUrlError,
    FileTooLargeError,
    JobCancelledError,
    MediaUnavailableError,
)
from mediabot.formats import build_video_options
from mediabot.models import MediaInfo, ProgressUpdate
from mediabot.process import CancellationToken
from mediabot.services import DownloadManager
from mediabot.telemetry import JobTrace

from tests.support import make_settings


class AllowAllGuard:
    async def validate(self, raw: str) -> str:
        return raw


class SelectiveGuard:
    """Allows the first URL and rejects any redirect target (simulates SSRF hop)."""

    def __init__(self, blocked_path: str) -> None:
        self.blocked_path = blocked_path
        self.seen: list[str] = []

    async def validate(self, raw: str) -> str:
        self.seen.append(raw)
        if self.blocked_path in raw:
            raise BlockedUrlError("redirect target blocked")
        return raw


class DirectServer:
    def __init__(self, video_bytes: bytes, audio_bytes: bytes) -> None:
        self.video_bytes = video_bytes
        self.audio_bytes = audio_bytes
        self.runner: web.AppRunner | None = None
        self.base_url = ""
        self.slow_delay = 0.05
        self.slow_chunks = 40
        self.slow_chunk_size = 32 * 1024

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/video.mp4", self._video)
        app.router.add_route("*", "/audio.mp3", self._audio)
        app.router.add_route("*", "/nohead.mp4", self._nohead)
        app.router.add_route("*", "/redirect.mp4", self._redirect)
        app.router.add_route("*", "/html.mp4", self._html)
        app.router.add_route("*", "/missing.mp4", self._missing)
        app.router.add_route("*", "/slow.mp4", self._slow)
        app.router.add_route("*", "/huge.mp4", self._huge)
        app.router.add_route("*", "/norange.mp4", self._norange)
        app.router.add_get("/wrong-range.mp4", self._wrong_range)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    @staticmethod
    def _range_response(request: web.Request, data: bytes, content_type: str) -> web.Response:
        size = len(data)
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes=") and rng.endswith("-") is False:
            spec = rng.split("=", 1)[1]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            body = data[start : end + 1]
            return web.Response(
                status=206,
                body=body,
                headers={
                    "Content-Type": content_type,
                    "Content-Range": f"bytes {start}-{end}/{size}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(len(body)),
                },
            )
        if rng and rng.startswith("bytes=") and rng.endswith("-"):
            start = int(rng.split("=", 1)[1].split("-", 1)[0])
            body = data[start:]
            return web.Response(
                status=206,
                body=body,
                headers={
                    "Content-Type": content_type,
                    "Content-Range": f"bytes {start}-{size - 1}/{size}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(len(body)),
                },
            )
        return web.Response(
            body=data,
            headers={"Content-Type": content_type, "Accept-Ranges": "bytes", "Content-Length": str(size)},
        )

    async def _video(self, request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            return web.Response(
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(len(self.video_bytes)),
                    "Accept-Ranges": "bytes",
                }
            )
        return self._range_response(request, self.video_bytes, "video/mp4")

    async def _audio(self, request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            return web.Response(
                headers={"Content-Type": "audio/mpeg", "Content-Length": str(len(self.audio_bytes))}
            )
        return self._range_response(request, self.audio_bytes, "audio/mpeg")

    async def _nohead(self, request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            return web.Response(status=405)
        return self._range_response(request, self.video_bytes, "video/mp4")

    async def _redirect(self, request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound("/video.mp4")

    async def _html(self, request: web.Request) -> web.StreamResponse:
        return web.Response(text="<html>not media</html>", content_type="text/html")

    async def _missing(self, request: web.Request) -> web.StreamResponse:
        return web.Response(status=404, text="gone")

    async def _huge(self, request: web.Request) -> web.StreamResponse:
        headers = {"Content-Type": "video/mp4", "Content-Length": str(10 * 1024 * 1024)}
        if request.method == "HEAD":
            return web.Response(headers=headers)
        return web.Response(body=b"\x00" * 1024, headers=headers)

    async def _norange(self, request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            return web.Response(
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(self.video_bytes))}
            )
        return web.Response(body=self.video_bytes, headers={"Content-Type": "video/mp4"})

    async def _wrong_range(self, request: web.Request) -> web.Response:
        if "Range" not in request.headers:
            return web.Response(body=self.video_bytes, content_type="video/mp4")
        size = len(self.video_bytes)
        return web.Response(
            status=206, body=self.video_bytes[:-100], content_type="video/mp4",
            headers={"Content-Range": f"bytes 0-{size - 101}/{size}"},
        )

    async def _slow(self, request: web.Request) -> web.StreamResponse:
        total = self.slow_chunks * self.slow_chunk_size
        if request.method == "HEAD":
            return web.Response(headers={"Content-Type": "video/mp4", "Content-Length": str(total)})
        resp = web.StreamResponse(
            headers={"Content-Type": "video/mp4", "Content-Length": str(total), "Accept-Ranges": "bytes"}
        )
        await resp.prepare(request)
        try:
            for _ in range(self.slow_chunks):
                await resp.write(b"\x01" * self.slow_chunk_size)
                await asyncio.sleep(self.slow_delay)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp


@pytest.fixture
async def direct_server(sample_video: Path, sample_audio: Path):
    server = DirectServer(sample_video.read_bytes(), sample_audio.read_bytes())
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def patch_direct_policy(monkeypatch):
    """Allow the localhost test server through the static/DNS checks only."""
    monkeypatch.setattr(direct_mod, "validate_host", lambda host: host)
    monkeypatch.setattr(direct_mod, "is_public_ip", lambda ip: True)

    def _normalize(raw: str, **kwargs) -> str:
        raw = raw.strip()
        if "://" not in raw:
            raw = "http://" + raw
        return raw

    monkeypatch.setattr(direct_mod, "normalize_url", _normalize)


def _downloader(tmp_path: Path, **overrides) -> DirectDownloader:
    settings = make_settings(tmp_path, direct_probe_timeout_seconds=2, **overrides)
    return DirectDownloader(settings)


async def _noop(_update: ProgressUpdate) -> None:
    return None


# ---------------------------------------------------------------------------
# probe / analyze
# ---------------------------------------------------------------------------
async def test_probe_head_returns_media_info(direct_server, patch_direct_policy, tmp_path) -> None:
    d = _downloader(tmp_path)
    info = await d.probe(f"{direct_server.base_url}/video.mp4", guard=AllowAllGuard())
    assert isinstance(info, DirectInfo)
    assert info.ext == ".mp4"
    assert info.filesize == len(direct_server.video_bytes)
    assert info.content_type == "video/mp4"
    assert info.accepts_ranges is True
    assert d.probe_count == 1


async def test_probe_falls_back_to_ranged_get_when_head_unsupported(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    d = _downloader(tmp_path)
    info = await d.probe(f"{direct_server.base_url}/nohead.mp4", guard=AllowAllGuard())
    assert info is not None
    assert info.ext == ".mp4"
    assert info.filesize == len(direct_server.video_bytes)


async def test_probe_returns_none_for_html_and_raises_for_404(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    d = _downloader(tmp_path)
    assert await d.probe(f"{direct_server.base_url}/html.mp4", guard=AllowAllGuard()) is None
    with pytest.raises(MediaUnavailableError):
        await d.probe(f"{direct_server.base_url}/missing.mp4", guard=AllowAllGuard())


async def test_analyze_returns_direct_media_info(direct_server, patch_direct_policy, tmp_path) -> None:
    d = _downloader(tmp_path)
    info = await d.analyze(f"{direct_server.base_url}/video.mp4", guard=AllowAllGuard())
    assert isinstance(info, MediaInfo)
    assert info.direct is True
    assert info.extractor == "Direct"
    assert info.title == "video"
    assert info.has_video is True and info.has_audio is True
    assert info.heights == ()
    assert info.filesize == len(direct_server.video_bytes)
    assert info.source_ext == "mp4"
    # A direct video still yields a single "best" download option.
    options = build_video_options(info, 50 * 1024 * 1024)
    assert [o.key for o in options] == ["best"]


async def test_analyze_audio_only_direct_url(direct_server, patch_direct_policy, tmp_path) -> None:
    d = _downloader(tmp_path)
    info = await d.analyze(f"{direct_server.base_url}/audio.mp3", guard=AllowAllGuard())
    assert info is not None
    assert info.has_video is False and info.has_audio is True
    assert info.source_ext == "mp3"
    assert build_video_options(info, 50 * 1024 * 1024) == ()


async def test_redirect_is_revalidated_per_hop(direct_server, patch_direct_policy, tmp_path) -> None:
    d = _downloader(tmp_path)
    guard = SelectiveGuard("/video.mp4")
    with pytest.raises(BlockedUrlError):
        await d.probe(f"{direct_server.base_url}/redirect.mp4", guard=guard)
    assert len(guard.seen) == 2


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------
async def test_download_streams_exact_bytes_with_progress_and_telemetry(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    d = _downloader(tmp_path)
    workdir = tmp_path / "job"
    token = CancellationToken()
    updates: list[ProgressUpdate] = []
    trace = JobTrace(job_id="dl1", user_key="u:t", kind="download", sample_resources=False)

    async def on_progress(update: ProgressUpdate) -> None:
        updates.append(update)
        if (update.downloaded_bytes or 0) > 0:
            trace.mark("first_byte_at")

    with trace.stage("download"):
        path = await d.download(
            f"{direct_server.base_url}/video.mp4",
            workdir,
            guard=AllowAllGuard(),
            max_bytes=50 * 1024 * 1024,
            token=token,
            progress_cb=on_progress,
            progress_label="Video",
            trace=trace,
            filename_hint="mp4",
        )
    trace.close()
    assert path.name == "direct.mp4"
    assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(direct_server.video_bytes).digest()
    assert d.download_count == 1
    assert updates and updates[-1].total_bytes == len(direct_server.video_bytes)
    assert updates[-1].percent == pytest.approx(100.0)
    assert not list(workdir.glob("*.part"))
    m = trace.metrics(outcome="completed")
    assert m["ttfb_ms"] is not None
    assert m["download_ms"] and m["download_ms"] > 0
    assert m["download_bytes"] == len(direct_server.video_bytes)
    assert m["download_mb_s"] > 0
    # The handler records the completed file size; it must not double-count
    # the downloader's transport-level byte counter.
    trace.add_bytes(path.stat().st_size)
    assert trace.metrics(outcome="completed")["download_bytes"] == len(direct_server.video_bytes)


async def test_download_follows_redirect_and_handles_no_range_server(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    d = _downloader(tmp_path)
    token = CancellationToken()
    p1 = await d.download(
        f"{direct_server.base_url}/redirect.mp4",
        tmp_path / "j1",
        guard=AllowAllGuard(),
        max_bytes=50 * 1024 * 1024,
        token=token,
        progress_cb=_noop,
    )
    assert p1.read_bytes() == direct_server.video_bytes

    # Server ignores Range: a leftover .part must be discarded, not appended twice.
    workdir = tmp_path / "j2"
    workdir.mkdir()
    (workdir / "direct.mp4.part").write_bytes(direct_server.video_bytes[:100])
    p2 = await d.download(
        f"{direct_server.base_url}/norange.mp4",
        workdir,
        guard=AllowAllGuard(),
        max_bytes=50 * 1024 * 1024,
        token=token,
        progress_cb=_noop,
    )
    assert p2.read_bytes() == direct_server.video_bytes


async def test_download_resumes_partial_file_with_range(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    d = _downloader(tmp_path)
    workdir = tmp_path / "job"
    workdir.mkdir()
    half = len(direct_server.video_bytes) // 2
    (workdir / "direct.mp4.part").write_bytes(direct_server.video_bytes[:half])
    path = await d.download(
        f"{direct_server.base_url}/video.mp4",
        workdir,
        guard=AllowAllGuard(),
        max_bytes=50 * 1024 * 1024,
        token=CancellationToken(),
        progress_cb=_noop,
        filename_hint="mp4",
    )
    assert path.read_bytes() == direct_server.video_bytes


async def test_download_rejects_declared_and_streamed_oversize_and_cleans_up(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    d = _downloader(tmp_path)
    workdir = tmp_path / "job"
    with pytest.raises(FileTooLargeError):
        await d.download(
            f"{direct_server.base_url}/huge.mp4",
            workdir,
            guard=AllowAllGuard(),
            max_bytes=1024,
            token=CancellationToken(),
            progress_cb=_noop,
        )
    assert not list(workdir.glob("direct*"))

    # Unknown length (slow endpoint has length, so use a limit below its size)
    workdir2 = tmp_path / "job2"
    with pytest.raises(FileTooLargeError):
        await d.download(
            f"{direct_server.base_url}/slow.mp4",
            workdir2,
            guard=AllowAllGuard(),
            max_bytes=64 * 1024,
            token=CancellationToken(),
            progress_cb=_noop,
        )
    assert not list(workdir2.glob("direct*"))


async def test_download_cancel_is_fast_and_removes_partial_file(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    direct_server.slow_delay = 0.08
    d = _downloader(tmp_path)
    workdir = tmp_path / "job"
    token = CancellationToken()
    started = asyncio.Event()

    async def on_progress(update: ProgressUpdate) -> None:
        if (update.downloaded_bytes or 0) > 0:
            started.set()

    task = asyncio.create_task(
        d.download(
            f"{direct_server.base_url}/slow.mp4",
            workdir,
            guard=AllowAllGuard(),
            max_bytes=50 * 1024 * 1024,
            token=token,
            progress_cb=on_progress,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    t0 = asyncio.get_running_loop().time()
    token.cancel()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, timeout=5)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 2.0
    assert not list(workdir.glob("direct*"))


async def test_inconsistent_range_restarts_instead_of_corrupting_file(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    (tmp_path / "direct.mp4.part").write_bytes(direct_server.video_bytes[:100])
    path = await _downloader(tmp_path).download(
        direct_server.base_url + "/wrong-range.mp4", tmp_path, guard=AllowAllGuard(),
        max_bytes=len(direct_server.video_bytes), token=CancellationToken(), progress_cb=_noop,
    )
    assert path.read_bytes() == direct_server.video_bytes


async def test_slow_progress_edit_does_not_block_stream(direct_server, patch_direct_policy, tmp_path) -> None:
    direct_server.slow_delay = 0.005
    edits = 0
    part = tmp_path / "direct.mp4.part"

    async def progress(update: ProgressUpdate) -> None:
        nonlocal edits
        edits += 1
        if edits > 1:
            return
        try:
            async with asyncio.timeout(1):
                while part.stat().st_size <= (update.downloaded_bytes or 0):
                    await asyncio.sleep(0.005)
        except TimeoutError:
            pytest.fail("no additional data written while a progress edit was pending")

    path = await _downloader(tmp_path).download(
        direct_server.base_url + "/slow.mp4", tmp_path, guard=AllowAllGuard(),
        max_bytes=5_000_000, token=CancellationToken(), progress_cb=progress,
    )
    assert edits >= 1
    assert path.stat().st_size == direct_server.slow_chunks * direct_server.slow_chunk_size


async def test_external_task_cancel_cleans_partial(direct_server, patch_direct_policy, tmp_path) -> None:
    started = asyncio.Event()

    async def progress(update: ProgressUpdate) -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(_downloader(tmp_path).download(
        direct_server.base_url + "/slow.mp4", tmp_path, guard=AllowAllGuard(),
        max_bytes=5_000_000, token=CancellationToken(), progress_cb=progress,
    ))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.glob("direct*"))


async def test_download_404_raises_unavailable(direct_server, patch_direct_policy, tmp_path) -> None:
    d = _downloader(tmp_path)
    with pytest.raises(MediaUnavailableError):
        await d.download(
            f"{direct_server.base_url}/missing.mp4",
            tmp_path / "job",
            guard=AllowAllGuard(),
            max_bytes=50 * 1024 * 1024,
            token=CancellationToken(),
            progress_cb=_noop,
        )


# ---------------------------------------------------------------------------
# DownloadManager routing
# ---------------------------------------------------------------------------
class _NoYtDlp:
    async def analyze(self, url, *, token=None, trace=None):
        raise AssertionError("yt-dlp must not be called for a direct media URL")

    async def close(self):
        return None


async def test_download_manager_routes_direct_urls_without_ytdlp(
    direct_server, patch_direct_policy, tmp_path
) -> None:
    settings = make_settings(tmp_path, direct_probe_timeout_seconds=2)
    dm = DownloadManager(
        settings,
        ytdlp=_NoYtDlp(),  # type: ignore[arg-type]
        url_guard=AllowAllGuard(),  # type: ignore[arg-type]
        cache=AsyncTTLLRUCache(8, 60),
        singleflight=SingleFlight(),
    )
    url = f"{direct_server.base_url}/video.mp4"
    info = await dm.analyze_url(url)
    assert info.direct is True and info.filesize == len(direct_server.video_bytes)
    option = build_video_options(info, settings.max_output_bytes)[0]
    workdir = tmp_path / "dl"
    path = await dm.download_video(
        info, option, workdir, token=CancellationToken(), progress_cb=_noop, progress_label="Video"
    )
    assert path.read_bytes() == direct_server.video_bytes
    assert dm.downloads == 1

    # Audio source path uses the same direct downloader.
    audio_info = await dm.analyze_url(f"{direct_server.base_url}/audio.mp3")
    src = await dm.download_audio_source(
        audio_info, tmp_path / "dl2", token=CancellationToken(), progress_cb=_noop, progress_label="Audio"
    )
    assert src.read_bytes() == direct_server.audio_bytes


class _StubYtDlp:
    def __init__(self) -> None:
        self.calls = 0

    async def analyze(self, url, *, token=None, trace=None):
        self.calls += 1
        from mediabot.models import MediaFormat

        return MediaInfo(
            url=url, extractor="Generic", title="t", uploader=None, duration=5.0, is_live=False,
            formats=(MediaFormat(format_id="18", ext="mp4", height=360, vcodec="avc1", acodec="aac"),),
            heights=(360,), best_height=360, has_video=True, has_audio=True,
        )


async def test_download_manager_non_media_urls_still_use_ytdlp(tmp_path) -> None:
    settings = make_settings(tmp_path)
    stub = _StubYtDlp()
    dm = DownloadManager(
        settings,
        ytdlp=stub,  # type: ignore[arg-type]
        url_guard=AllowAllGuard(),  # type: ignore[arg-type]
        cache=AsyncTTLLRUCache(8, 60),
        singleflight=SingleFlight(),
    )
    info = await dm.analyze_url("https://example.com/watch?v=abc")
    assert stub.calls == 1 and info.extractor == "Generic"


async def test_direct_downloader_disabled_by_setting(tmp_path) -> None:
    settings = make_settings(tmp_path, direct_download_enabled=False)
    dm = DownloadManager(
        settings,
        ytdlp=_StubYtDlp(),  # type: ignore[arg-type]
        url_guard=AllowAllGuard(),  # type: ignore[arg-type]
        cache=AsyncTTLLRUCache(8, 60),
        singleflight=SingleFlight(),
    )
    assert dm.direct is None
    info = await dm.analyze_url("https://example.com/clip.mp4")
    assert info.extractor == "Generic"
