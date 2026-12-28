"""Sprint 2 unit tests: caches, limiter, copy plans, queue gate, cancel races."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from mediabot.bot.telegram_ops import (
    DeliveryService,
    TelegramRateLimitMiddleware,
    call_with_retry,
)
from mediabot.cache import InfoJsonCache, SingleFlight
from mediabot.config import Settings
from mediabot.errors import JobCancelledError
from mediabot.ffmpeg import (
    AUDIO_TARGETS,
    VIDEO_TARGETS,
    AudioTarget,
    FFmpegService,
    audio_stream_copy_ok,
    build_audio_args,
    build_video_args,
    normalize_aac_coder,
    video_stream_copy_plan,
)
from mediabot.models import MediaProbe, VideoTarget
from mediabot.process import CancellationToken
from mediabot.services import ConversionEngine
from mediabot.storage import StorageManager
from mediabot.task_queue import Job, JobState, TaskQueue
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------------------
# InfoJsonCache
# ---------------------------------------------------------------------------
def test_info_cache_ttl_lru_and_byte_budget() -> None:
    clock = FakeClock()
    cache = InfoJsonCache(max_entries=2, max_total_bytes=10, max_item_bytes=8, ttl=10, timer=clock)
    assert cache.set("a", b"1234") is True
    assert cache.set("b", b"12345") is True
    assert cache.get("a") == b"1234"  # a becomes most recently used
    assert cache.set("c", b"12345") is True  # evicts b (LRU)
    assert cache.get("b") is None
    assert cache.get("a") == b"1234" and cache.get("c") == b"12345"
    assert cache.total_bytes == 9
    # Oversized items are rejected without evicting anything.
    assert cache.set("huge", b"x" * 9) is False
    assert cache.get("a") == b"1234"
    clock.now += 11
    assert cache.get("a") is None
    assert cache.get("c") is None
    assert cache.stats["entries"] == 0


def test_info_cache_disabled_when_zero_entries() -> None:
    cache = InfoJsonCache(max_entries=0, max_total_bytes=1024)
    assert cache.set("a", b"1") is False
    assert cache.get("a") is None


# ---------------------------------------------------------------------------
# SingleFlight cancellation with tokens
# ---------------------------------------------------------------------------
async def test_singleflight_token_cancel_kills_shared_task_when_last_waiter() -> None:
    sf = SingleFlight()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def factory() -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "done"

    token = CancellationToken()
    task = asyncio.create_task(sf.run("k", factory, token=token))
    await started.wait()
    token.cancel()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    assert sf.inflight_count == 0


async def test_singleflight_one_cancelled_waiter_keeps_shared_task_for_others() -> None:
    sf = SingleFlight()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "done"

    t1_token = CancellationToken()
    t1 = asyncio.create_task(sf.run("k", factory, token=t1_token))
    await started.wait()
    t2 = asyncio.create_task(sf.run("k", factory, token=CancellationToken()))
    await asyncio.sleep(0.02)
    t1_token.cancel()
    with pytest.raises(JobCancelledError):
        await t1
    release.set()
    assert await asyncio.wait_for(t2, timeout=2) == "done"
    assert calls == 1


# ---------------------------------------------------------------------------
# Outgoing Telegram limiter
# ---------------------------------------------------------------------------
async def test_telegram_middleware_respects_retry_after() -> None:
    mw = TelegramRateLimitMiddleware(rate_per_second=1000, burst=10, per_chat_rate=1000, per_chat_burst=10, max_retries=2)
    method = SendMessage(chat_id=1, text="hi")
    calls = 0

    async def make_request(bot, m):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramRetryAfter(method=m, message="flood", retry_after=1)
        return "ok"

    t0 = time.monotonic()
    assert await mw(make_request, None, method) == "ok"  # type: ignore[arg-type]
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.9
    assert calls == 2
    assert mw.stats["retries_429"] == 1


async def test_telegram_middleware_shared_cooldown_paces_concurrent_requests() -> None:
    mw = TelegramRateLimitMiddleware(rate_per_second=1000, burst=10, per_chat_rate=1000, per_chat_burst=10, max_retries=1)
    first_429 = True

    async def make_request(bot, m):
        nonlocal first_429
        if first_429 and getattr(m, "chat_id", None) == 1:
            first_429 = False
            raise TelegramRetryAfter(method=m, message="flood", retry_after=1)
        return "ok"

    t0 = time.monotonic()
    results = await asyncio.gather(
        mw(make_request, None, SendMessage(chat_id=1, text="a")),  # type: ignore[arg-type]
        mw(make_request, None, SendMessage(chat_id=2, text="b")),  # type: ignore[arg-type]
    )
    assert results == ["ok", "ok"]
    # The second chat's request had to wait for the shared cooldown as well.
    assert time.monotonic() - t0 >= 0.9


async def test_telegram_middleware_paces_same_chat() -> None:
    mw = TelegramRateLimitMiddleware(rate_per_second=1000, burst=10, per_chat_rate=20, per_chat_burst=1, max_retries=0)
    method = SendMessage(chat_id=7, text="hi")

    async def make_request(bot, m):
        return "ok"

    t0 = time.monotonic()
    for _ in range(3):
        await mw(make_request, None, method)  # type: ignore[arg-type]
    elapsed = time.monotonic() - t0
    # 1 burst token + 2 more at 20/s => at least ~0.1s.
    assert elapsed >= 0.08
    assert mw.stats["chat_paced"] >= 2


async def test_call_with_retry_does_not_retry_429() -> None:
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1
        raise TelegramRetryAfter(method=SendMessage(chat_id=1, text="x"), message="flood", retry_after=0)

    with pytest.raises(TelegramRetryAfter):
        await call_with_retry(factory, attempts=3)
    assert calls == 1


# ---------------------------------------------------------------------------
# FFmpeg copy plans
# ---------------------------------------------------------------------------
def _probe(*, vcodec: str | None, acodec: str | None, has_video: bool = True, has_audio: bool = True, abr: int | None = None) -> MediaProbe:
    return MediaProbe(
        path="x", size_bytes=1, duration=10.0, format_names=("mp4",), has_video=has_video, has_audio=has_audio,
        video_codec=vcodec, audio_codec=acodec, audio_bitrate=abr,
    )


def test_audio_stream_copy_rules() -> None:
    mp3 = AudioTarget("mp3", "MP3", "mp3", "libmp3lame", "mp3", (128, 192, 320), False, "audio/mpeg")
    m4a = AudioTarget("m4a", "M4A", "m4a", "aac", "ipod", (128, 192, 256, 320), False, "audio/mp4")
    flac = AudioTarget("flac", "FLAC", "flac", "flac", "flac", (), True, "audio/flac")
    # Same codec AND bitrate within tolerance -> copy (label stays truthful).
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="mp3", abr=192_000), mp3, 192) is True
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="aac", abr=128_000), m4a, 128) is True
    # Requested bitrate differs from source -> re-encode to honour the label.
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="mp3", abr=128_000), mp3, 192) is False
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="mp3", abr=320_000), mp3, 128) is False
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="aac", abr=128_000), m4a, 192) is False
    # Unknown source bitrate -> re-encode rather than guessing.
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="mp3", abr=None), mp3, 192) is False
    # Different codec -> re-encode.
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="aac", abr=128_000), mp3, 192) is False
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec="flac"), flac, None) is True
    assert audio_stream_copy_ok(_probe(vcodec="h264", acodec=None, has_audio=False), flac, None) is False


def test_video_stream_copy_plan() -> None:
    mp4 = VideoTarget("mp4", "MP4", "mp4", "libx264", "aac", "mp4", "video/mp4")
    mkv = VideoTarget("mkv", "MKV", "mkv", "libx264", "aac", "matroska", "video/x-matroska")
    webm = VideoTarget("webm", "WebM", "webm", "libvpx-vp9", "libopus", "webm", "video/webm")
    assert video_stream_copy_plan(_probe(vcodec="h264", acodec="aac"), mp4) == (True, True)
    assert video_stream_copy_plan(_probe(vcodec="h264", acodec="opus"), mp4) == (True, False)
    assert video_stream_copy_plan(_probe(vcodec="vp9", acodec="opus"), webm) == (True, True)
    assert video_stream_copy_plan(_probe(vcodec="h264", acodec="aac"), webm) == (False, False)
    assert video_stream_copy_plan(_probe(vcodec="h264", acodec="opus"), mkv) == (True, True)
    assert video_stream_copy_plan(_probe(vcodec="h264", acodec=None, has_audio=False), mp4) == (True, False)


def test_build_args_for_stream_copy() -> None:
    mp4 = VideoTarget("mp4", "MP4", "mp4", "libx264", "aac", "mp4", "video/mp4")
    args = build_video_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), mp4, copy_video=True, copy_audio=True)
    assert "-c" in args and args[args.index("-c") + 1] == "copy"
    assert "-vf" not in args and "-c:v" not in args
    args = build_video_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), mp4, copy_video=True, copy_audio=False)
    assert args[args.index("-c:v") + 1] == "copy"
    assert "-vf" not in args and "-preset" not in args
    assert args[args.index("-c:a") + 1] == "aac"
    mp3 = AudioTarget("mp3", "MP3", "mp3", "libmp3lame", "mp3", (128, 192, 320), False, "audio/mpeg")
    a = build_audio_args("ffmpeg", Path("in.mp3"), Path("out.mp3"), mp3, 192, copy_audio=True)
    assert a[a.index("-c:a") + 1] == "copy" and "libmp3lame" not in a
    # AAC video encoding receives the coder option; stream copy and Opus do not.
    assert args[args.index("-aac_coder") + 1] == "fast"
    assert "-aac_coder" not in build_video_args(
        "ffmpeg", Path("in.mp4"), Path("out.mp4"), mp4, copy_video=True, copy_audio=True
    )
    webm = VideoTarget("webm", "WebM", "webm", "libvpx-vp9", "libopus", "webm", "video/webm")
    w = build_video_args("ffmpeg", Path("in.mp4"), Path("out.webm"), webm)
    assert "-aac_coder" not in w and w[w.index("-c:a") + 1] == "libopus"


def test_build_audio_args_aac_coder_policy() -> None:
    targets = {t.key: t for t in AUDIO_TARGETS}
    # Default: native AAC encoder uses the fast coder for m4a and raw aac.
    for key in ("m4a", "aac"):
        args = build_audio_args("ffmpeg", Path("in.opus"), Path(f"out.{key}"), targets[key], 192)
        assert args[args.index("-c:a") + 1] == "aac"
        assert args[args.index("-aac_coder") + 1] == "fast"
    # Custom values are honoured and normalized (case/whitespace).
    args = build_audio_args("ffmpeg", Path("in.opus"), Path("out.m4a"), targets["m4a"], 192, aac_coder="  Twoloop ")
    assert args[args.index("-aac_coder") + 1] == "twoloop"
    args = build_audio_args("ffmpeg", Path("in.opus"), Path("out.aac"), targets["aac"], 128, aac_coder="twoloop")
    assert args[args.index("-aac_coder") + 1] == "twoloop"
    # Non-AAC targets never receive the option, even when a value is supplied.
    for key in ("mp3", "opus", "wav", "flac"):
        args = build_audio_args("ffmpeg", Path("in.wav"), Path(f"out.{key}"), targets[key], 192, aac_coder="twoloop")
        assert "-aac_coder" not in args
    # Stream copy never re-encodes, so the option is absent.
    args = build_audio_args("ffmpeg", Path("in.m4a"), Path("out.m4a"), targets["m4a"], 192, copy_audio=True)
    assert "-aac_coder" not in args and args[args.index("-c:a") + 1] == "copy"
    # Invalid coder is rejected for AAC targets with a clear ValueError.
    with pytest.raises(ValueError, match="aac_coder"):
        build_audio_args("ffmpeg", Path("in.opus"), Path("out.m4a"), targets["m4a"], 192, aac_coder="bogus")
    with pytest.raises(ValueError, match="aac_coder"):
        normalize_aac_coder("")
    # ...but ignored/omitted for non-AAC targets (no AAC encoding happens).
    args = build_audio_args("ffmpeg", Path("in.wav"), Path("out.mp3"), targets["mp3"], 192, aac_coder="bogus")
    assert "-aac_coder" not in args


def test_build_video_args_aac_coder() -> None:
    targets = {t.key: t for t in VIDEO_TARGETS}
    for key in ("mp4", "mkv"):
        args = build_video_args(
            "ffmpeg", Path("in.mp4"), Path(f"out.{key}"), targets[key], copy_video=True, copy_audio=False
        )
        assert args[args.index("-c:a") + 1] == "aac"
        assert args[args.index("-aac_coder") + 1] == "fast"
    args = build_video_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), targets["mp4"], aac_coder="TWOLOOP")
    assert args[args.index("-aac_coder") + 1] == "twoloop"
    with pytest.raises(ValueError, match="aac_coder"):
        build_video_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), targets["mp4"], aac_coder="nope")
    # Stream-copied audio is not encoded, so the coder option is absent.
    args = build_video_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), targets["mp4"], copy_video=True, copy_audio=True)
    assert "-aac_coder" not in args


def test_ffmpeg_service_aac_coder_defaults_and_validation(caps) -> None:
    assert FFmpegService(caps).aac_coder == "fast"
    assert FFmpegService(caps, aac_coder=" TwoLoop ").aac_coder == "twoloop"
    with pytest.raises(ValueError, match="aac_coder"):
        FFmpegService(caps, aac_coder="invalid")


async def test_video_conversion_uses_stream_copy_for_compatible_mp4(tmp_path, caps, sample_video: Path) -> None:
    settings = make_settings(tmp_path)
    ffmpeg = FFmpegService(caps, threads=0, vp9_threads=4)
    engine = ConversionEngine(settings, ffmpeg=ffmpeg)
    probe = await engine.probe(sample_video)
    workdir = tmp_path / "copy_out"
    workdir.mkdir()
    token = CancellationToken()

    async def _noop(_u) -> None:
        return None

    target = next(t for t in caps.video_targets() if t.key == "mp4")
    t0 = time.perf_counter()
    out = await engine.convert_video(sample_video, workdir, probe=probe, target=target, token=token, progress_cb=_noop)
    elapsed = time.perf_counter() - t0
    assert out.is_file() and out.stat().st_size > 0
    # Copy keeps the exact stream sizes: container is nearly identical.
    assert abs(out.stat().st_size - sample_video.stat().st_size) < 4096
    assert elapsed < 2.0


# ---------------------------------------------------------------------------
# yt-dlp command building
# ---------------------------------------------------------------------------
def test_ytdlp_download_cmd_uses_cached_info_and_fragments(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    svc = YtDlpService(settings)
    cmd = svc._download_cmd(
        proxy_args=[], format_selector="best", workdir=tmp_path, audio_only=False,
        max_filesize=None, info_path=tmp_path / "info.json", url=None,
    )
    assert "--load-info-json" in cmd and str(tmp_path / "info.json") in cmd
    assert "-N" in cmd and cmd[cmd.index("-N") + 1] == str(settings.ytdlp_concurrent_fragments)
    assert "https://example.com/v" not in cmd and "--" not in cmd
    cmd2 = svc._download_cmd(
        proxy_args=[], format_selector="best", workdir=tmp_path, audio_only=False,
        max_filesize=None, info_path=None, url="https://example.com/v",
    )
    assert "--load-info-json" not in cmd2
    assert cmd2[-2:] == ["--", "https://example.com/v"]


# ---------------------------------------------------------------------------
# DeliveryService cancellation / race
# ---------------------------------------------------------------------------
class _StubBot:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.sent = 0

    async def send_document(self, **kwargs):
        self.sent += 1
        await asyncio.sleep(self.delay)
        return {"ok": True, "kwargs": kwargs}

    async def send_video(self, **kwargs):
        return await self.send_document(**kwargs)

    async def send_audio(self, **kwargs):
        return await self.send_document(**kwargs)


async def _deliver(tmp_path: Path, bot: _StubBot, token: CancellationToken):
    settings = make_settings(tmp_path)
    service = DeliveryService(bot, settings)  # type: ignore[arg-type]
    file = tmp_path / "a.wav"
    file.write_bytes(b"RIFF" + b"\x00" * 2048)
    return await service.send_media(
        chat_id=1, path=file, kind="audio", display_title="t", label="WAV", ext=".wav", lang="ar", token=token
    )


async def test_delivery_cancel_during_slow_upload_raises_cancelled(tmp_path: Path) -> None:
    bot = _StubBot(delay=10.0)
    token = CancellationToken()
    task = asyncio.create_task(_deliver(tmp_path, bot, token))
    await asyncio.sleep(0.05)
    token.cancel()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, timeout=6)


async def test_delivery_completing_during_cancel_grace_reports_success(tmp_path: Path) -> None:
    bot = _StubBot(delay=0.3)
    token = CancellationToken()
    task = asyncio.create_task(_deliver(tmp_path, bot, token))
    await asyncio.sleep(0.05)
    token.cancel()
    result = await asyncio.wait_for(task, timeout=4)
    assert result["ok"] is True
    assert bot.sent == 1


# ---------------------------------------------------------------------------
# TaskQueue: resource gate, stages, delivered race
# ---------------------------------------------------------------------------
async def test_task_queue_resource_gate_delays_jobs(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path / "work", salt="salt")
    available = [10]  # below the 100-byte floor
    queue = TaskQueue(
        max_workers=1, max_queue_size=5, max_active_per_user=2, storage=storage,
        available_memory=lambda: available[0], min_available_memory_bytes=100,
    )
    queue.start()
    done = asyncio.Event()

    async def runner(job: Job, token: CancellationToken) -> None:
        done.set()

    try:
        job = Job(user_id=1, chat_id=1, kind="convert", dedupe_key="g1", runner=runner)
        queue.submit(job)
        await asyncio.sleep(0.3)
        assert job.state is JobState.QUEUED
        assert queue.stats["resource_gated"] >= 1
        available[0] = 500
        await asyncio.wait_for(done.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert job.state is JobState.COMPLETED
    finally:
        await queue.stop()


async def test_task_queue_delivered_job_is_not_marked_cancelled(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path / "work", salt="salt")
    queue = TaskQueue(max_workers=1, max_queue_size=5, max_active_per_user=2, storage=storage)
    queue.start()
    delivered = asyncio.Event()
    cancelled_cb = []

    async def runner(job: Job, token: CancellationToken) -> None:
        job.delivered = True
        delivered.set()
        await asyncio.sleep(5)  # cancel arrives here, after delivery

    async def on_cancel(job: Job) -> None:
        cancelled_cb.append(job.id)

    try:
        job = Job(user_id=1, chat_id=1, kind="download", dedupe_key="d1", runner=runner, on_cancel=on_cancel)
        queue.submit(job)
        await asyncio.wait_for(delivered.wait(), timeout=5)
        assert queue.cancel(1, job.id) is True
        for _ in range(100):
            if job.finished_at is not None:
                break
            await asyncio.sleep(0.02)
        assert job.state is JobState.COMPLETED
        assert cancelled_cb == []
        assert queue.stats["completed"] == 1 and queue.stats["cancelled"] == 0
    finally:
        await queue.stop()


async def test_task_queue_inline_job_cancel_is_cooperative(tmp_path: Path) -> None:
    storage = StorageManager(tmp_path / "work", salt="salt")
    queue = TaskQueue(max_workers=1, max_queue_size=5, max_active_per_user=1, storage=storage)
    queue.start()
    started = asyncio.Event()

    async def runner(job: Job, token: CancellationToken) -> None:
        started.set()
        await token.wait()
        raise JobCancelledError("cancelled")

    try:
        job = Job(user_id=5, chat_id=5, kind="analyze", dedupe_key="a1", runner=runner)
        task = asyncio.create_task(queue.run_inline(job))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert job.inline and job.state is JobState.RUNNING
        assert queue.cancel_inline_jobs(5, kind="analyze") == 1
        await asyncio.wait_for(task, timeout=5)
        assert job.state is JobState.CANCELLED
        assert queue.stats["inline_cancelled"] == 1
        assert queue.last_job_for_user(5) is job
    finally:
        await queue.stop()
