"""Egress guard proxy tests: SSRF blocking, CONNECT/HTTP forwarding, yt-dlp use."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from mediabot.egress import EgressGuardProxy
from mediabot.errors import BlockedUrlError, DownloadError, UrlUnreachableError
from mediabot.formats import build_video_options
from mediabot.process import CancellationToken
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings


async def _read_all(reader: asyncio.StreamReader, timeout: float = 10.0) -> bytes:
    chunks: list[bytes] = []

    async def _drain() -> None:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            chunks.append(chunk)

    await asyncio.wait_for(_drain(), timeout=timeout)
    return b"".join(chunks)


async def _proxy_request(port: int, payload: bytes, timeout: float = 10.0) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        return await _read_all(reader, timeout=timeout)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def test_proxy_blocks_private_literals_localhost_and_dns_rebinding(local_server) -> None:
    async def rebinding_resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    async with EgressGuardProxy(resolver=rebinding_resolver) as proxy:
        targets = [
            b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n",
            b"CONNECT localhost:443 HTTP/1.1\r\nHost: localhost:443\r\n\r\n",
            b"CONNECT 169.254.169.254:80 HTTP/1.1\r\nHost: 169.254.169.254:80\r\n\r\n",
            b"CONNECT [::1]:443 HTTP/1.1\r\nHost: [::1]:443\r\n\r\n",
            b"CONNECT rebind.example.com:443 HTTP/1.1\r\nHost: rebind.example.com:443\r\n\r\n",
            b"GET http://127.0.0.1/secret HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
            b"GET http://rebind.example.com/secret HTTP/1.1\r\nHost: rebind.example.com\r\n\r\n",
        ]
        for payload in targets:
            response = await _proxy_request(proxy.port, payload)
            assert response.startswith(b"HTTP/1.1 403"), (payload, response[:80])
        assert proxy.stats.blocked == len(targets)
        assert proxy.stats.accepted == 0
    assert local_server.requests == []


async def test_proxy_rejects_malformed_requests() -> None:
    async with EgressGuardProxy() as proxy:
        for payload in (
            b"GARBAGE\r\n\r\n",
            b"CONNECT no-port HTTP/1.1\r\nHost: x\r\n\r\n",
            b"CONNECT example.com:99999 HTTP/1.1\r\nHost: x\r\n\r\n",
            b"GET /relative HTTP/1.1\r\n\r\n",
        ):
            response = await _proxy_request(proxy.port, payload)
            assert response.startswith(b"HTTP/1.1 400"), (payload, response[:80])


async def test_proxy_tunnels_https_connect_and_forwards_plain_http(local_server, sample_video: Path) -> None:
    port = urlsplit(local_server.base_url).port
    assert port
    expected_size = sample_video.stat().st_size
    async with EgressGuardProxy(allow_private=True) as proxy:
        # 1) CONNECT tunnel, then a plain HTTP request inside it.
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        try:
            writer.write(
                f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode()
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            assert head.startswith(b"HTTP/1.1 200")
            writer.write(
                f"GET /file.mp4 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
            body = await _read_all(reader, timeout=10)
            assert body.startswith(b"HTTP/1.1 200")
            assert body.endswith(sample_video.read_bytes())
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

        # 2) Absolute-form HTTP proxy request (client asked for keep-alive; proxy forces close).
        response = await _proxy_request(
            proxy.port,
            f"GET http://127.0.0.1:{port}/file.mp4 HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\nProxy-Connection: keep-alive\r\n\r\n".encode(),
        )
        assert response.startswith(b"HTTP/1.1 200")
        header, _, body = response.partition(b"\r\n\r\n")
        assert b"connection: close" in header.lower()
        assert len(body) == expected_size
        assert proxy.stats.accepted == 2
        assert proxy.stats.failed == 0


async def test_ytdlp_downloads_through_guard_proxy(local_server, tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        ytdlp_egress_guard=True,
        download_timeout_seconds=30,
        ytdlp_timeout_seconds=30,
    )
    proxy = EgressGuardProxy(allow_private=True)
    service = YtDlpService(settings, egress_proxy=proxy)
    url = f"{local_server.base_url}/file.mp4"
    try:
        info = await service.analyze(url)
        assert info.has_video and info.has_audio
        workdir = tmp_path / "dl"
        workdir.mkdir()
        token = CancellationToken()

        async def cb(update) -> None:
            return None

        path = await service.download(
            url, "bestvideo+bestaudio/best", workdir, token=token, progress_cb=cb, progress_label="best"
        )
        assert path.exists() and path.stat().st_size == local_server.media_path.stat().st_size
        assert proxy.stats.accepted >= 2
        assert proxy.stats.blocked == 0
        assert proxy.stats.failed == 0
    finally:
        await service.close()
        assert not proxy.running


async def test_ytdlp_subprocess_env_removes_ambient_proxy_vars(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    service = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=True))
    env = service._subprocess_env()
    assert env is not None
    assert not any(k.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"} for k in env)
    args = await service._proxy_args()
    assert args[0] == "--proxy" and args[1].startswith("http://127.0.0.1:")
    assert service.egress_proxy is not None and service.egress_proxy.running
    await service.close()

    # No proxy policy active: inherit the environment unchanged.
    plain = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False))
    assert plain._subprocess_env() is None
    assert await plain._proxy_args() == []
    await plain.close()

    # An operator-managed proxy takes precedence over the built-in guard.
    external = YtDlpService(
        make_settings(tmp_path, ytdlp_egress_guard=True, ytdlp_proxy="socks5://127.0.0.1:1080")
    )
    assert await external._proxy_args() == ["--proxy", "socks5://127.0.0.1:1080"]
    assert external.egress_proxy is None
    await external.close()


async def test_ytdlp_guard_blocks_local_target_even_without_url_guard(local_server, tmp_path: Path) -> None:
    settings = make_settings(tmp_path, ytdlp_egress_guard=True, ytdlp_timeout_seconds=30)
    service = YtDlpService(settings)
    try:
        with pytest.raises((BlockedUrlError, DownloadError, UrlUnreachableError)):
            await service.analyze(f"{local_server.base_url}/file.mp4")
        assert service.egress_proxy is not None
        assert service.egress_proxy.stats.blocked >= 1
        assert service.egress_proxy.stats.accepted == 0
    finally:
        await service.close()
    assert local_server.requests == []


@pytest.mark.live
async def test_live_youtube_through_egress_guard(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        ytdlp_egress_guard=True,
        ytdlp_timeout_seconds=60,
        download_timeout_seconds=90,
    )
    service = YtDlpService(settings)
    try:
        info = await service.analyze("https://www.youtube.com/watch?v=jNQXAC9IVRw")
        assert info.extractor.lower() == "youtube"
        assert info.has_video and info.has_audio
        proxy = service.egress_proxy
        assert proxy is not None and proxy.stats.accepted > 0 and proxy.stats.blocked == 0
        option = build_video_options(info, settings.max_output_bytes)[0]
        workdir = tmp_path / "job"
        workdir.mkdir()
        token = CancellationToken()

        async def cb(update) -> None:
            return None

        path = await service.download(
            info.url, option.format_selector, workdir, token=token, progress_cb=cb,
            progress_label="best", max_filesize=settings.max_output_bytes,
        )
        assert path.exists() and path.stat().st_size > 100_000
        assert proxy.stats.failed == 0
    finally:
        await service.close()
