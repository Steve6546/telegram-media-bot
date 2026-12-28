"""Sprint 3 unit tests: direct-URL heuristics, telemetry metrics, honesty of labels."""
from __future__ import annotations

import asyncio
import socket

import pytest

from mediabot.direct import DirectDownloader, PublicOnlyResolver, looks_like_direct_url
from mediabot.ffmpeg import AudioTarget, MediaProbe, audio_stream_copy_ok
from mediabot.models import MediaFormat, MediaInfo
from mediabot.bot.presenters import media_info_text
from mediabot.telemetry import JobTrace
from mediabot.errors import BlockedUrlError

from tests.support import make_settings


# ---------------------------------------------------------------------------
# looks_like_direct_url
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/video.mp4", True),
        ("https://example.com/a/b/song.MP3?token=abc", True),
        ("https://example.com/clip.webm#t=1", True),
        ("https://example.com/stream.m3u8", False),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", False),
        ("https://soundcloud.com/artist/track", False),
        ("https://example.com/page.html", False),
        ("https://example.com/file", False),
        ("not a url", False),
    ],
)
def test_looks_like_direct_url(url: str, expected: bool) -> None:
    assert looks_like_direct_url(url) is expected


# ---------------------------------------------------------------------------
# extension / content-type helpers
# ---------------------------------------------------------------------------
def test_ext_for_content_type_and_fallbacks(tmp_path) -> None:
    d = DirectDownloader(make_settings(tmp_path))
    assert d._ext_for("video/mp4", "https://example.com/x") == ".mp4"
    assert d._ext_for("audio/mpeg", "https://example.com/x") == ".mp3"
    assert d._ext_for("audio/mp4", "https://example.com/x") == ".m4a"
    assert d._ext_for("video/webm", "https://example.com/x") == ".webm"
    # Unknown content-type: URL path decides.
    assert d._ext_for("application/octet-stream", "https://example.com/a/clip.mkv?x=1") == ".mkv"
    # Content-Disposition wins over URL path.
    assert (
        d._ext_for(
            "application/octet-stream",
            "https://example.com/download",
            'attachment; filename="My%20Song.mp3"',
        )
        == ".mp3"
    )
    # Nothing usable -> .bin
    assert d._ext_for("application/octet-stream", "https://example.com/download") == ".bin"


def test_is_media_response_rules(tmp_path) -> None:
    d = DirectDownloader(make_settings(tmp_path))
    assert d._is_media_response("video/mp4", "https://example.com/x") is True
    assert d._is_media_response("audio/ogg", "https://example.com/x") is True
    assert d._is_media_response("application/octet-stream", "https://example.com/x.mp4") is True
    assert d._is_media_response("application/octet-stream", "https://example.com/x") is False
    assert d._is_media_response("text/html", "https://example.com/x.mp4") is False
    assert d._is_media_response("", "https://example.com/x.mp4") is False


# ---------------------------------------------------------------------------
# DNS pinning resolver
# ---------------------------------------------------------------------------
async def test_public_resolver_rejects_private_hosts_and_non_public_answers(monkeypatch) -> None:
    resolver = PublicOnlyResolver()
    with pytest.raises(BlockedUrlError):
        await resolver.resolve("127.0.0.1", 80)
    with pytest.raises(BlockedUrlError):
        await resolver.resolve("localhost", 80)

    # Hostname validation passes but the DNS answer is private -> OSError.
    monkeypatch.setattr("mediabot.direct.validate_host", lambda host: host)

    async def fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 80))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(OSError, match="non-public"):
        await resolver.resolve("example.test", 80)


async def test_public_resolver_returns_numeric_pinned_answers(monkeypatch) -> None:
    monkeypatch.setattr("mediabot.direct.validate_host", lambda host: host)
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port or 80, 0, 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    answers = await PublicOnlyResolver().resolve("example.test", 443)
    assert [a["host"] for a in answers] == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    assert all(a["flags"] == socket.AI_NUMERICHOST for a in answers)
    assert all(a["hostname"] == "example.test" for a in answers)


# ---------------------------------------------------------------------------
# audio stream copy honesty
# ---------------------------------------------------------------------------
def _probe(acodec: str | None, abr: int | None) -> MediaProbe:
    return MediaProbe(
        path="x.mp4",
        size_bytes=1000,
        duration=10.0,
        format_names=("mp4",),
        has_video=True,
        has_audio=acodec is not None,
        audio_codec=acodec,
        audio_bitrate=abr,
    )


def test_stream_copy_only_when_codec_and_bitrate_match_label() -> None:
    mp3 = AudioTarget("mp3", "MP3", "mp3", "libmp3lame", "mp3", (128, 192, 320), False, "audio/mpeg")
    assert audio_stream_copy_ok(_probe("mp3", 192_000), mp3, 192) is True
    assert audio_stream_copy_ok(_probe("mp3", 128_000), mp3, 192) is False
    assert audio_stream_copy_ok(_probe("mp3", 320_000), mp3, 128) is False
    assert audio_stream_copy_ok(_probe("mp3", None), mp3, 192) is False
    assert audio_stream_copy_ok(_probe("mp3", 192_000), mp3, None) is True


# ---------------------------------------------------------------------------
# telemetry: stage/queue/throughput metrics
# ---------------------------------------------------------------------------
def test_analysis_trace_includes_slot_wait_and_time_to_menu() -> None:
    trace = JobTrace(job_id="a", user_key="u:test", kind="analyze", sample_resources=False)
    trace.mark("received_at", at=1.0)
    trace.mark("menu_completed_at", at=1.25)
    trace.add("analysis_wait_ms", 12.5)
    metrics = trace.metrics(outcome="completed")
    assert metrics["url_to_menu_ms"] == 250.0
    assert metrics["analysis_wait_ms"] == 12.5


async def test_job_trace_reports_stage_queue_and_throughput() -> None:
    trace = JobTrace(job_id="j1", user_key="u:test", kind="download", sample_resources=False)
    trace.marks["received_at"] = trace.started - 0.5
    trace.mark("queued_at")
    await asyncio.sleep(0.02)
    trace.mark("worker_started_at")
    with trace.stage("download"):
        trace.mark("first_byte_at")
        trace.add_bytes(1_000_000)
        await asyncio.sleep(0.05)
    trace.add("upload_bytes", 500_000)
    with trace.stage("upload"):
        await asyncio.sleep(0.02)
    trace.add("spawn_ms", 12.0)
    trace.add("spawn_count", 1)
    m = trace.metrics(outcome="completed")
    trace.close()

    assert m["outcome"] == "completed"
    assert m["queue_wait_ms"] is not None and m["queue_wait_ms"] >= 15.0
    assert m["download_bytes"] == 1_000_000
    assert m["download_ms"] >= 40.0
    assert m["download_mb_s"] > 0 and m["download_mbps"] > 0
    assert m["ttfb_ms"] is not None and m["ttfb_ms"] >= 0
    assert m["upload_bytes"] == 500_000
    assert m["upload_ms"] >= 15.0 and m["upload_mb_s"] > 0
    assert m["spawn_ms"] == 12.0 and m["spawn_count"] == 1
    assert set(m["stages"]) == {"download", "upload"}
    line = trace.summary_line(outcome="completed")
    assert "job_summary" in line and "queue_wait_ms=" in line and "ttfb_ms=" in line


# ---------------------------------------------------------------------------
# presenters: filesize line for direct media
# ---------------------------------------------------------------------------
def test_media_info_text_shows_filesize_when_known() -> None:
    info = MediaInfo(
        url="https://example.com/clip.mp4",
        extractor="Direct",
        title="clip",
        uploader=None,
        duration=None,
        is_live=False,
        formats=(MediaFormat(format_id="direct", ext="mp4", filesize=2 * 1024 * 1024),),
        heights=(),
        best_height=None,
        has_video=True,
        has_audio=True,
        direct=True,
        content_type="video/mp4",
        filesize=2 * 1024 * 1024,
        source_ext="mp4",
    )
    ar = media_info_text(info, "ar")
    en = media_info_text(info, "en")
    assert "2.0 MB" in ar and "الحجم" in ar
    assert "2.0 MB" in en and "Size" in en
