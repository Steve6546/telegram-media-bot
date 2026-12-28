"""Reproducible benchmark for Telegram Media Downloader & Converter Bot.

Usage:
    python scripts/benchmark.py                 # local deterministic measurements
    python scripts/benchmark.py --live          # + real yt-dlp network measurements
    python scripts/benchmark.py --live --output docs/benchmark_results.json

All media processing is real (FFmpeg, ffprobe, yt-dlp). The progress-throttle
measurement uses a minimal counting bot object because no Telegram network is
involved in that specific micro-benchmark.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mediabot.cache import AsyncTTLLRUCache, SingleFlight  # noqa: E402
from mediabot.config import Settings  # noqa: E402
from mediabot.errors import JobCancelledError  # noqa: E402
from mediabot.ffmpeg import FFmpegService, detect_capabilities  # noqa: E402
from mediabot.formats import (  # noqa: E402
    build_audio_options,
    build_video_options,
    find_audio_target,
    find_video_target,
)
from mediabot.models import ProgressUpdate  # noqa: E402
from mediabot.process import CancellationToken  # noqa: E402
from mediabot.security import UrlGuard  # noqa: E402
from mediabot.services import ConversionEngine, DownloadManager  # noqa: E402
from mediabot.storage import StorageManager  # noqa: E402
from mediabot.task_queue import Job, TaskQueue  # noqa: E402
from mediabot.ytdlp import YtDlpService  # noqa: E402

MB = 1024 * 1024
SAMPLE_MP4_URL = "https://download.samplelib.com/mp4/sample-5s.mp4"
YOUTUBE_TEST_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


class ResourceMonitor:
    """Samples RSS and CPU time of the current process + all descendants."""

    def __init__(self, interval: float = 0.03) -> None:
        self.interval = interval
        self.baseline_rss = 0
        self.peak_rss = 0
        self._cpu_seconds = 0.0
        self._cpu_by_pid: dict[int, float] = {}
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def _sample(self) -> None:
        current = psutil.Process()
        procs = [current]
        try:
            procs += current.children(recursive=True)
        except psutil.Error:
            pass
        rss = 0
        seen: set[int] = set()
        for proc in procs:
            try:
                pid = proc.pid
                seen.add(pid)
                rss += proc.memory_info().rss
                times = proc.cpu_times()
                total = times.user + times.system
                previous = self._cpu_by_pid.get(pid)
                if previous is not None and total >= previous:
                    self._cpu_seconds += total - previous
                self._cpu_by_pid[pid] = total
            except psutil.Error:
                continue
        for pid in list(self._cpu_by_pid):
            if pid not in seen:
                self._cpu_by_pid.pop(pid, None)
        self.peak_rss = max(self.peak_rss, rss)

    async def _run(self) -> None:
        while not self._stop.is_set():
            self._sample()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except TimeoutError:
                pass

    async def __aenter__(self) -> "ResourceMonitor":
        self._sample()
        self.baseline_rss = self.peak_rss
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task
        self._sample()

    @property
    def rss_delta_mb(self) -> float:
        return round(max(0, self.peak_rss - self.baseline_rss) / MB, 2)

    @property
    def peak_rss_mb(self) -> float:
        return round(self.peak_rss / MB, 2)

    @property
    def cpu_seconds(self) -> float:
        return round(self._cpu_seconds, 3)


def _generate_fixtures(workdir: Path) -> dict[str, Path]:
    long_video = workdir / "sample_long.mp4"
    if not long_video.exists():
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100",
                "-t", "20", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k", "-shortest", str(long_video),
            ],
            check=True,
            timeout=120,
        )
    return {"long_video": long_video}


class ThrottledServer:
    """Local HTTP server streaming a file at a controlled rate for download metrics."""

    def __init__(self, path: Path, rate_mbps: float = 2.0) -> None:
        self.path = path
        self.rate_mbps = rate_mbps
        self.runner: web.AppRunner | None = None
        self.base_url = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/video.mp4", self._handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        # Stream from disk in 64 KiB chunks: the test server must not hold the
        # whole file in memory or it would distort the RSS measurement.
        size = self.path.stat().st_size
        resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)})
        await resp.prepare(request)
        chunk_size = 65536
        delay = chunk_size / (self.rate_mbps * MB)
        try:
            with self.path.open("rb") as handle:
                while True:
                    chunk = handle.read(chunk_size)
                    if not chunk:
                        break
                    await resp.write(chunk)
                    if delay > 0:
                        await asyncio.sleep(delay)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            # yt-dlp may probe with a short range request and close early.
            pass
        return resp


def _settings(workdir: Path, **overrides: Any) -> Settings:
    params: dict[str, Any] = {
        "_env_file": None,
        "telegram_bot_token": "123456789:BENCHMARK_TOKEN_abcdefghijklmnopqrstuvwxyz",
        "storage_dir": workdir / "storage",
        "min_free_disk_mb": 16,
        "progress_update_interval_seconds": 3.0,
        "conversion_timeout_seconds": 300,
        "download_timeout_seconds": 180,
        "ytdlp_timeout_seconds": 60,
        # Local benchmark servers bind 127.0.0.1, which the production egress
        # guard blocks by design. Live benchmarks explicitly enable it.
        "ytdlp_egress_guard": False,
    }
    params.update(overrides)
    return Settings(**params)


def _manager(settings: Settings) -> DownloadManager:
    return DownloadManager(
        settings,
        ytdlp=YtDlpService(settings),
        url_guard=UrlGuard(max_length=settings.max_url_length),
        cache=AsyncTTLLRUCache(settings.analysis_cache_size, settings.analysis_cache_ttl_seconds),
        singleflight=SingleFlight(),
    )


async def bench_probe(ff: FFmpegService, video: Path) -> dict[str, Any]:
    samples = []
    for _ in range(8):
        t0 = time.perf_counter()
        await ff.probe(video)
        samples.append((time.perf_counter() - t0) * 1000)
    return {
        "runs": len(samples),
        "avg_ms": round(statistics.mean(samples), 2),
        "median_ms": round(statistics.median(samples), 2),
        "min_ms": round(min(samples), 2),
        "max_ms": round(max(samples), 2),
    }


def _median(values: list[float]) -> float:
    return round(statistics.median(values), 3) if values else 0.0


async def bench_audio_conversions(engine: ConversionEngine, caps, video: Path, outdir: Path) -> dict[str, Any]:
    probe = await engine.probe(video)
    results: dict[str, Any] = {}
    token = CancellationToken()
    reps = 2

    async def noop(update: ProgressUpdate) -> None:
        return None

    for key in ("mp3", "m4a", "opus", "aac", "wav", "flac"):
        target = find_audio_target(caps, key)
        if target is None:
            continue
        bitrate = target.bitrates[1] if target.bitrates else None
        walls: list[float] = []
        cpus: list[float] = []
        rss: list[float] = []
        size = 0
        for rep in range(reps):
            job_dir = outdir / f"audio_{key}_{rep}"
            job_dir.mkdir(parents=True, exist_ok=True)
            async with ResourceMonitor() as mon:
                t0 = time.perf_counter()
                out = await engine.convert_audio(
                    video, job_dir, probe=probe, target=target, bitrate_kbps=bitrate, token=token, progress_cb=noop
                )
                walls.append(time.perf_counter() - t0)
            cpus.append(mon.cpu_seconds)
            rss.append(mon.rss_delta_mb)
            size = out.stat().st_size
        wall = _median(walls)
        results[key] = {
            "reps": reps,
            "bitrate_kbps": bitrate,
            "wall_s_median": wall,
            "wall_s_runs": [round(w, 3) for w in walls],
            "cpu_s_median": _median(cpus),
            "rss_delta_mb_median": _median(rss),
            "output_bytes": size,
            "output_mb": round(size / MB, 2),
            "speed_x_realtime": round((probe.duration or 1) / max(wall, 1e-6), 1),
        }
    return results


async def bench_video_conversions(engine: ConversionEngine, caps, video: Path, outdir: Path) -> dict[str, Any]:
    probe = await engine.probe(video)
    results: dict[str, Any] = {}
    token = CancellationToken()
    reps = 2

    async def noop(update: ProgressUpdate) -> None:
        return None

    for key in ("mp4", "mkv", "webm"):
        target = find_video_target(caps, key)
        if target is None:
            continue
        walls: list[float] = []
        cpus: list[float] = []
        rss: list[float] = []
        size = 0
        for rep in range(reps):
            job_dir = outdir / f"video_{key}_{rep}"
            job_dir.mkdir(parents=True, exist_ok=True)
            async with ResourceMonitor() as mon:
                t0 = time.perf_counter()
                out = await engine.convert_video(
                    video, job_dir, probe=probe, target=target, token=token, progress_cb=noop
                )
                walls.append(time.perf_counter() - t0)
            cpus.append(mon.cpu_seconds)
            rss.append(mon.rss_delta_mb)
            size = out.stat().st_size
        wall = _median(walls)
        results[key] = {
            "reps": reps,
            "wall_s_median": wall,
            "wall_s_runs": [round(w, 3) for w in walls],
            "cpu_s_median": _median(cpus),
            "rss_delta_mb_median": _median(rss),
            "output_bytes": size,
            "output_mb": round(size / MB, 2),
            "speed_x_realtime": round((probe.duration or 1) / max(wall, 1e-6), 1),
        }
    return results


async def bench_x264_presets(video: Path, outdir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    reps = 3
    for preset in ("ultrafast", "veryfast", "medium"):
        walls: list[float] = []
        cpus: list[float] = []
        rss: list[float] = []
        size = 0
        for rep in range(reps):
            out = outdir / f"preset_{preset}_{rep}.mp4"
            cmd = [
                "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                "-i", str(video), "-map_metadata", "-1", "-map", "0:V:0", "-map", "0:a:0?",
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "-max_muxing_queue_size", "1024",
                "-f", "mp4", str(out),
            ]
            async with ResourceMonitor() as mon:
                t0 = time.perf_counter()
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                )
                _out, err = await proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError(f"ffmpeg preset {preset} failed: {err[:200]!r}")
                walls.append(time.perf_counter() - t0)
            cpus.append(mon.cpu_seconds)
            rss.append(mon.rss_delta_mb)
            size = out.stat().st_size
        results[preset] = {
            "reps": reps,
            "wall_s_median": _median(walls),
            "wall_s_runs": [round(w, 3) for w in walls],
            "cpu_s_median": _median(cpus),
            "cpu_s_runs": cpus,
            "rss_delta_mb_median": _median(rss),
            "output_mb": round(size / MB, 2),
            "output_bytes": size,
        }
    return results


async def bench_concurrency(settings: Settings, caps, engine: ConversionEngine, video: Path, workdir: Path) -> dict[str, Any]:
    target = find_audio_target(caps, "mp3")
    assert target is not None
    jobs_count = 4
    results: dict[str, Any] = {}
    for workers in (1, 2, 4):
        storage = StorageManager(workdir / f"conc_{workers}", salt="bench", min_free_bytes=0)
        queue = TaskQueue(max_workers=workers, max_queue_size=16, max_active_per_user=1, storage=storage)
        queue.start()

        async def noop(update: ProgressUpdate) -> None:
            return None

        async def runner(job: Job, token: CancellationToken) -> None:
            assert job.workdir is not None
            probe = await engine.probe(video)
            await engine.convert_audio(
                video, job.workdir, probe=probe, target=target, bitrate_kbps=192, token=token, progress_cb=noop
            )

        async with ResourceMonitor() as mon:
            t0 = time.perf_counter()
            for index in range(jobs_count):
                uid = 1000 + index
                job_dir = await storage.prepare_job_dir(uid, f"{index:08x}")
                queue.submit(
                    Job(
                        user_id=uid, chat_id=uid, kind="convert",
                        dedupe_key=f"bench-{workers}-{index}", workdir=job_dir, runner=runner,
                    )
                )
            deadline = asyncio.get_running_loop().time() + 120
            while queue.active_count or queue.queued_count:
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError("concurrency benchmark timed out")
                await asyncio.sleep(0.02)
            wall = time.perf_counter() - t0
        await queue.stop()
        results[str(workers)] = {
            "jobs": jobs_count,
            "wall_s": round(wall, 3),
            "jobs_per_s": round(jobs_count / wall, 2),
            "peak_cpu_s": mon.cpu_seconds,
            "rss_delta_mb": mon.rss_delta_mb,
            "peak_rss_mb": mon.peak_rss_mb,
            "leftover_dirs": await storage.active_job_dirs(),
        }
    return results


async def bench_cancel(engine: ConversionEngine, caps, video: Path, outdir: Path) -> dict[str, Any]:
    target = find_video_target(caps, "webm")
    assert target is not None
    probe = await engine.probe(video)
    samples: list[float] = []

    async def noop(update: ProgressUpdate) -> None:
        return None

    for index in range(3):
        token = CancellationToken()
        job_dir = outdir / f"cancel_{index}"
        job_dir.mkdir(parents=True, exist_ok=True)
        expected_output = job_dir / "output_webm.webm"
        task = asyncio.create_task(
            engine.convert_video(video, job_dir, probe=probe, target=target, token=token, progress_cb=noop)
        )
        # Wait until FFmpeg has started writing, then cancel.
        deadline = asyncio.get_running_loop().time() + 5
        while not expected_output.exists() and not task.done():
            if asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0.005)
        t0 = time.perf_counter()
        token.cancel()
        try:
            await task
        except JobCancelledError:
            pass
        samples.append((time.perf_counter() - t0) * 1000)
        assert not expected_output.exists()
    me = psutil.Process()
    survivors = [c for c in me.children(recursive=True) if "ffmpeg" in c.name().lower()]
    return {
        "runs": len(samples),
        "median_ms": round(statistics.median(samples), 1),
        "max_ms": round(max(samples), 1),
        "ffmpeg_survivors": len(survivors),
    }


async def bench_local_download(workdir: Path, video: Path) -> dict[str, Any]:
    server = ThrottledServer(video, rate_mbps=2.0)
    await server.start()
    try:
        settings = _settings(workdir, download_timeout_seconds=120)
        ytdlp = YtDlpService(settings)
        url = f"{server.base_url}/video.mp4"
        t0 = time.perf_counter()
        info = await ytdlp.analyze(url)
        analyze_s = time.perf_counter() - t0
        job_dir = workdir / "local_dl"
        job_dir.mkdir(parents=True, exist_ok=True)
        token = CancellationToken()
        events: list[tuple[float, ProgressUpdate]] = []
        t_start = time.perf_counter()

        async def cb(update: ProgressUpdate) -> None:
            events.append((time.perf_counter() - t_start, update))

        async with ResourceMonitor() as mon:
            path = await ytdlp.download(
                url, "bestvideo+bestaudio/best", job_dir, token=token, progress_cb=cb, progress_label="best"
            )
            total = time.perf_counter() - t_start
        first_progress = events[0][0] if events else None
        size = path.stat().st_size
        post_start = max(total - first_progress, 1e-6) if first_progress is not None else total
        return {
            "analyze_s": round(analyze_s, 3),
            "first_progress_s": round(first_progress, 3) if first_progress is not None else None,
            "total_s": round(total, 3),
            "file_mb": round(size / MB, 2),
            "speed_mbps_total": round(size / total / MB, 2),
            "speed_mbps_after_first_progress": round(size / post_start / MB, 2),
            "progress_events": len(events),
            "rss_delta_mb": mon.rss_delta_mb,
            "peak_rss_mb": mon.peak_rss_mb,
            "cpu_s": mon.cpu_seconds,
        }
    finally:
        await server.stop()


async def bench_large_download(workdir: Path) -> dict[str, Any]:
    """25 MB local download: verifies streaming memory stays bounded."""
    large = workdir / "large_25mb.bin"
    if not large.exists():
        with large.open("wb") as handle:
            block = b"\x5a" * (1024 * 1024)
            for _ in range(25):
                handle.write(block)
    server = ThrottledServer(large, rate_mbps=40.0)
    await server.start()
    try:
        settings = _settings(workdir, download_timeout_seconds=120)
        ytdlp = YtDlpService(settings)
        url = f"{server.base_url}/video.mp4"
        t0 = time.perf_counter()
        info = await ytdlp.analyze(url)
        analyze_s = time.perf_counter() - t0
        job_dir = workdir / "large_dl"
        job_dir.mkdir(parents=True, exist_ok=True)
        token = CancellationToken()

        async def cb(update: ProgressUpdate) -> None:
            return None

        t1 = time.perf_counter()
        async with ResourceMonitor() as mon:
            path = await ytdlp.download(
                url, "bestvideo+bestaudio/best", job_dir, token=token, progress_cb=cb, progress_label="best"
            )
            total = time.perf_counter() - t1
        size = path.stat().st_size
        return {
            "analyze_s": round(analyze_s, 3),
            "download_s": round(total, 3),
            "file_mb": round(size / MB, 2),
            "size_matches": size == large.stat().st_size,
            "speed_mbps_after_start": round(size / total / MB, 2),
            "rss_delta_mb": mon.rss_delta_mb,
            "peak_rss_mb": mon.peak_rss_mb,
            "cpu_s": mon.cpu_seconds,
        }
    finally:
        await server.stop()


async def bench_live(workdir: Path, caps) -> dict[str, Any]:
    settings = _settings(workdir, ytdlp_egress_guard=True)
    results: dict[str, Any] = {}

    # --- URL analysis: cold, cache hit, single-flight ---------------------
    dm = _manager(settings)
    t0 = time.perf_counter()
    info = await dm.analyze_url(SAMPLE_MP4_URL)
    cold_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    await dm.analyze_url(SAMPLE_MP4_URL)
    cache_hit_s = time.perf_counter() - t0

    dm_sf = _manager(settings)
    t0 = time.perf_counter()
    a, b = await asyncio.gather(dm_sf.analyze_url(SAMPLE_MP4_URL), dm_sf.analyze_url(SAMPLE_MP4_URL))
    sf_elapsed = time.perf_counter() - t0
    results["analysis"] = {
        "direct_mp4_cold_s": round(cold_s, 3),
        "direct_mp4_cache_hit_ms": round(cache_hit_s * 1000, 2),
        "cache_speedup_x": round(cold_s / max(cache_hit_s, 1e-6), 1),
        "singleflight_two_concurrent_s": round(sf_elapsed, 3),
        "singleflight_extractions": dm_sf.analyses,
        "singleflight_cache_hits": dm_sf.cache.stats["hits"],
        "singleflight_results_identical": a is b,
    }

    # --- YouTube analysis -------------------------------------------------
    dm_yt = _manager(settings)
    t0 = time.perf_counter()
    yt_info = await dm_yt.analyze_url(YOUTUBE_TEST_VIDEO)
    yt_elapsed = time.perf_counter() - t0
    results["analysis"]["youtube_cold_s"] = round(yt_elapsed, 3)
    results["analysis"]["youtube_title"] = yt_info.title
    results["analysis"]["youtube_heights"] = list(yt_info.heights)

    # --- Video download (direct MP4) --------------------------------------
    options = build_video_options(info, settings.max_output_bytes)
    job_dir = workdir / "live_dl"
    job_dir.mkdir(parents=True, exist_ok=True)
    token = CancellationToken()
    events: list[tuple[float, ProgressUpdate]] = []
    t_start = time.perf_counter()

    async def cb(update: ProgressUpdate) -> None:
        events.append((time.perf_counter() - t_start, update))

    async with ResourceMonitor() as mon:
        path = await dm.download_video(
            info, options[0], job_dir, token=token, progress_cb=cb, progress_label="best"
        )
        total = time.perf_counter() - t_start
    probe = await FFmpegService(caps).probe(path)
    size = path.stat().st_size
    first_progress = events[0][0] if events else None
    post_start = max(total - first_progress, 1e-6) if first_progress is not None else total
    results["download_direct_mp4"] = {
        "first_progress_s": round(first_progress, 3) if first_progress is not None else None,
        "total_s": round(total, 3),
        "file_mb": round(size / MB, 2),
        "speed_mbps_total": round(size / total / MB, 2),
        "speed_mbps_after_first_progress": round(size / post_start / MB, 2),
        "progress_events": len(events),
        "rss_delta_mb": mon.rss_delta_mb,
        "duration_s": round(probe.duration or 0, 2),
        "resolution": f"{probe.width}x{probe.height}",
        "egress_guard_accepted": dm.ytdlp.egress_proxy.stats.accepted if dm.ytdlp.egress_proxy else 0,
        "egress_guard_blocked": dm.ytdlp.egress_proxy.stats.blocked if dm.ytdlp.egress_proxy else 0,
    }
    for manager in (dm, dm_sf, dm_yt):
        await manager.ytdlp.close()
    return results


class _CountingBot:
    """Minimal stand-in used only to measure ProgressReporter throttling."""

    def __init__(self) -> None:
        self.edits = 0

    async def edit_message_text(self, **kwargs: Any) -> Any:
        self.edits += 1
        return True


async def bench_progress_throttle() -> dict[str, Any]:
    from mediabot.bot.telegram_ops import ProgressReporter

    bot = _CountingBot()
    reporter = ProgressReporter(bot, chat_id=1, message_id=1, lang="ar", interval=3.0)  # type: ignore[arg-type]
    updates = 200
    for i in range(updates):
        await reporter.update(ProgressUpdate(phase="downloading", percent=min(99.0, i * 0.5), downloaded_bytes=i * 1000))
    await reporter.finish("done")
    return {
        "updates_fed": updates,
        "telegram_edits_with_throttle": bot.edits,
        "edits_without_throttle": updates + 1,
        "reduction_x": round((updates + 1) / max(1, bot.edits), 1),
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark the media bot components")
    parser.add_argument("--live", action="store_true", help="include real network (yt-dlp) measurements")
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "benchmark_results.json")
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="mediabot_bench_"))
    started = time.perf_counter()
    original_priority: int | None = None
    try:
        if os.name == "nt":
            # Reduce scheduling noise from unrelated background processes.
            try:
                original_priority = psutil.Process().nice()
                psutil.Process().nice(psutil.HIGH_PRIORITY_CLASS)
            except (psutil.Error, OSError, AttributeError):
                original_priority = None
        caps = await detect_capabilities()
        ff = FFmpegService(caps, probe_timeout=20, conversion_timeout=300)
        settings = _settings(workdir)
        engine = ConversionEngine(settings, ffmpeg=ff)
        fixtures = _generate_fixtures(workdir)
        video = fixtures["long_video"]
        outdir = workdir / "out"
        outdir.mkdir()

        results: dict[str, Any] = {
            "environment": {
                "platform": platform.platform(),
                "python": sys.version.split()[0],
                "cpu_logical": os.cpu_count(),
                "ffmpeg": caps.version,
                "yt_dlp": importlib.metadata.version("yt-dlp"),
                "sample_video": "20s 640x360 H.264 + AAC (generated with FFmpeg)",
            },
            "probe": await bench_probe(ff, video),
            "audio_conversions": await bench_audio_conversions(engine, caps, video, outdir),
            "video_conversions": await bench_video_conversions(engine, caps, video, outdir),
            "x264_preset_comparison": await bench_x264_presets(video, outdir),
            "concurrency_4x_mp3_192": await bench_concurrency(settings, caps, engine, video, workdir),
            "cancel_latency": await bench_cancel(engine, caps, video, outdir),
            "local_download_2mbps": await bench_local_download(workdir, video),
            "large_download_25mb": await bench_large_download(workdir),
            "progress_throttle": await bench_progress_throttle(),
        }
        if args.live:
            results["live_network"] = await bench_live(workdir, caps)
        results["total_benchmark_s"] = round(time.perf_counter() - started, 2)
        results["temp_workdir_mb_before_cleanup"] = round(
            sum(p.stat().st_size for p in workdir.rglob("*") if p.is_file()) / MB, 2
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        print(f"\nSaved: {args.output}")
        return 0
    finally:
        if original_priority is not None:
            try:
                psutil.Process().nice(original_priority)
            except (psutil.Error, OSError):
                pass
        if not args.keep_temp:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
