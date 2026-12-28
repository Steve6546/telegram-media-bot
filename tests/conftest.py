"""Pytest fixtures: FFmpeg capabilities, generated real media, local HTTP server."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web

from mediabot.ffmpeg import FFmpegCapabilities, detect_capabilities

# Make the repository root importable for tests.support
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.support import make_settings  # noqa: E402,F401  (re-export for tests)


def _run_ffmpeg(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
        timeout=120,
    )


@pytest.fixture(scope="session")
def caps() -> FFmpegCapabilities:
    return asyncio.run(detect_capabilities())


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("mediabot_media")


@pytest.fixture(scope="session")
def sample_video(media_dir: Path) -> Path:
    path = media_dir / "sample_video.mp4"
    if not path.exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest", str(path),
        ])
    return path


@pytest.fixture(scope="session")
def sample_video_no_audio(media_dir: Path) -> Path:
    path = media_dir / "sample_video_no_audio.mp4"
    if not path.exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
            "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-an", str(path),
        ])
    return path


@pytest.fixture(scope="session")
def sample_audio(media_dir: Path) -> Path:
    path = media_dir / "sample_audio.mp3"
    if not path.exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100",
            "-t", "3", "-c:a", "libmp3lame", "-b:a", "128k", str(path),
        ])
    return path


@pytest.fixture(scope="session")
def sample_wav(media_dir: Path) -> Path:
    path = media_dir / "sample_audio.wav"
    if not path.exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100",
            "-t", "2", "-c:a", "pcm_s16le", str(path),
        ])
    return path


@pytest.fixture(scope="session")
def sample_long_video(media_dir: Path) -> Path:
    """A longer 640x360 clip used for cancellation and timeout tests."""
    path = media_dir / "sample_long.mp4"
    if not path.exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=44100",
            "-t", "25", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-shortest", str(path),
        ])
    return path


@pytest.fixture(scope="session")
def large_wav(media_dir: Path) -> Path:
    """A valid ~10.6 MB WAV (60s stereo 44.1 kHz) for near-limit upload tests."""
    path = media_dir / "large_60s.wav"
    if not path.exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-ac", "2", "-t", "60", "-c:a", "pcm_s16le", str(path),
        ])
    return path


@pytest.fixture(scope="session")
def corrupt_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("corrupt") / "broken.mp4"
    path.write_bytes(b"this is definitely not a valid media file\x00\x01\x02" * 100)
    return path


@pytest.fixture(scope="session")
def sample_video_bytes(sample_video: Path) -> bytes:
    return sample_video.read_bytes()


class LocalMediaServer:
    """Real aiohttp server on localhost for deterministic network failure tests."""

    def __init__(self) -> None:
        self.runner: web.AppRunner | None = None
        self.base_url = ""
        self.requests: list[str] = []
        self.media_path: Path | None = None
        self.slow_seconds = 3.0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/file.mp4", self._file)
        app.router.add_get("/slow.mp4", self._slow)
        app.router.add_get("/disconnect.mp4", self._disconnect)
        app.router.add_get("/missing", self._missing)
        app.router.add_get("/redirect-private", self._redirect_private)
        app.router.add_get("/hls.m3u8", self._hls)
        app.router.add_get("/segment.ts", self._segment)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    async def _file(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        assert self.media_path is not None
        return web.FileResponse(self.media_path)

    async def _slow(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        assert self.media_path is not None
        data = self.media_path.read_bytes()
        resp = web.StreamResponse(headers={"Content-Type": "video/mp4", "Content-Length": str(len(data))})
        await resp.prepare(request)
        chunks = max(1, len(data) // 20)
        try:
            for i in range(0, len(data), chunks):
                await resp.write(data[i:i + chunks])
                await asyncio.sleep(self.slow_seconds / 20)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    async def _disconnect(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        resp = web.StreamResponse(headers={"Content-Type": "video/mp4", "Content-Length": "99999999"})
        await resp.prepare(request)
        await resp.write(b"\x00" * 1024)
        # Abort the connection mid-body.
        if request.transport is not None:
            request.transport.close()
        return resp

    async def _missing(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        raise web.HTTPNotFound(text="not found")

    async def _redirect_private(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        raise web.HTTPFound("http://127.0.0.1:1/secret")

    async def _hls(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        text = (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.0,\n"
            f"{self.base_url}/segment.ts\n#EXT-X-ENDLIST\n"
        )
        return web.Response(text=text, content_type="application/vnd.apple.mpegurl")

    async def _segment(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        return web.Response(body=b"not-a-real-segment")


@pytest_asyncio.fixture
async def local_server(sample_video: Path):
    server = LocalMediaServer()
    server.media_path = sample_video
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"
