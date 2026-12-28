"""Sprint 2 benchmark: stage-level latency, resources and behavior scenarios.

Works on both the pre-Sprint-2 code and the optimized code so results can be
compared before/after. Uses real FFmpeg/ffprobe/yt-dlp and real Telegram only
for the upload section (requires TELEGRAM_TEST_CHAT_ID in .env; skipped
otherwise).

Usage:
    python scripts/sprint2_benchmark.py --output docs/sprint2_before.json
    python scripts/sprint2_benchmark.py --output docs/sprint2_after.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from mediabot.bot.telegram_ops import DeliveryService  # noqa: E402
from mediabot.cache import AsyncTTLLRUCache, SingleFlight  # noqa: E402
from mediabot.config import Settings  # noqa: E402
from mediabot.ffmpeg import FFmpegService, detect_capabilities  # noqa: E402
from mediabot.formats import build_audio_options, build_video_options  # noqa: E402
from mediabot.models import ProgressUpdate  # noqa: E402
from mediabot.process import CancellationToken  # noqa: E402
from mediabot.security import UrlGuard  # noqa: E402
from mediabot.services import ConversionEngine, DownloadManager  # noqa: E402
from mediabot.storage import StorageManager  # noqa: E402
from mediabot.task_queue import Job, TaskQueue  # noqa: E402
from mediabot.ytdlp import YtDlpService  # noqa: E402

MB = 1024 * 1024
SAMPLE_MP4_URL = "https://download.samplelib.com/mp4/sample-5s.mp4"
YOUTUBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


class ChildrenMonitor:
    """Samples peak RSS and CPU of the current process plus all descendants."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.peak_rss = 0
        self.base_rss = 0

    def _sample(self) -> tuple[int, float]:
        proc = psutil.Process()
        rss = proc.memory_info().rss
        cpu = 0.0
        try:
            ct = proc.cpu_times()
            cpu = ct.user + ct.system
        except psutil.Error:
            pass
        for child in proc.children(recursive=True):
            try:
                rss += child.memory_info().rss
                ct = child.cpu_times()
                cpu += ct.user + ct.system
            except psutil.Error:
                continue
        return rss, cpu

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                rss, cpu = self._sample()
                self.peak_rss = max(self.peak_rss, rss)
                self.last_cpu = cpu
            except psutil.Error:
                pass
            time.sleep(0.05)

    def __enter__(self) -> "ChildrenMonitor":
        rss, cpu = self._sample()
        self.base_rss = rss
        self.peak_rss = rss
        self.start_cpu = cpu
        self.last_cpu = cpu
        self._t0 = time.perf_counter()
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self.wall = time.perf_counter() - self._t0

    @property
    def rss_delta_mb(self) -> float:
        return round((self.peak_rss - self.base_rss) / MB, 1)

    @property
    def cpu_s(self) -> float:
        return round(max(0.0, self.last_cpu - self.start_cpu), 2)


def _summary(values: list[float]) -> dict[str, Any]:
    vals = sorted(values)
    out: dict[str, Any] = {"n": len(vals), "median": round(statistics.median(vals), 3)}
    if len(vals) >= 3:
        idx = min(len(vals) - 1, int(round(0.95 * (len(vals) - 1))))
        out["p95"] = round(vals[idx], 3)
    out["min"] = round(vals[0], 3)
    out["max"] = round(vals[-1], 3)
    out["raw"] = [round(v, 3) for v in values]
    return out


def _make_settings(tmp: Path, **overrides: Any) -> Settings:
    params: dict[str, Any] = {
        "_env_file": None,
        "telegram_bot_token": "123456789:BENCH_TOKEN_abcdefghijklmnopqrstuvwxyz",
        "storage_dir": tmp / "data",
        "min_free_disk_mb": 16,
        "progress_update_interval_seconds": 0.5,
        "ytdlp_timeout_seconds": 60,
        "download_timeout_seconds": 120,
        "conversion_timeout_seconds": 180,
    }
    params.update(overrides)
    return Settings(**params)


def _fresh_download_manager(settings: Settings, tmp: Path) -> DownloadManager:
    ytdlp = YtDlpService(settings)
    return DownloadManager(
        settings,
        ytdlp=ytdlp,
        url_guard=UrlGuard(),
        cache=AsyncTTLLRUCache(maxsize=16, ttl=600),
        singleflight=SingleFlight(),
    )


async def bench_analyze_youtube(tmp: Path) -> dict[str, Any]:
    times: list[float] = []
    formats = 0
    heights: list[int] = []
    settings = _make_settings(tmp)
    for _ in range(3):
        dm = _fresh_download_manager(settings, tmp)
        t0 = time.perf_counter()
        info = await dm.analyze_url(YOUTUBE_URL)
        times.append(time.perf_counter() - t0)
        formats = len(info.formats)
        heights = list(info.heights)
        await dm.ytdlp.close()
    return {"seconds": _summary(times), "formats": formats, "heights": heights}


async def bench_quality_build(tmp: Path) -> dict[str, Any]:
    settings = _make_settings(tmp)
    dm = _fresh_download_manager(settings, tmp)
    info = await dm.analyze_url(YOUTUBE_URL)
    caps = await detect_capabilities()
    t0 = time.perf_counter()
    runs = 200
    for _ in range(runs):
        v = build_video_options(info, settings.max_output_bytes)
        a = build_audio_options(
            duration=info.duration, capabilities=caps, max_output_bytes=settings.max_output_bytes,
            has_audio=info.has_audio,
        )
    per_call_ms = (time.perf_counter() - t0) / runs * 1000
    await dm.ytdlp.close()
    return {"per_call_ms": round(per_call_ms, 3), "video_options": len(v), "audio_options": len(a)}


async def bench_download_youtube(tmp: Path) -> dict[str, Any]:
    settings = _make_settings(tmp)
    reps: list[dict[str, Any]] = []
    for i in range(2):
        workdir = tmp / f"yt_{i}"
        workdir.mkdir(parents=True, exist_ok=True)
        dm = _fresh_download_manager(settings, tmp)
        info = await dm.analyze_url(YOUTUBE_URL)
        options = build_video_options(info, settings.max_output_bytes)
        height = min(info.heights) if info.heights else None
        option = next((o for o in options if o.height == height), options[0])
        first: dict[str, float | None] = {"t": None}
        token = CancellationToken()

        async def on_progress(update: ProgressUpdate) -> None:
            if first["t"] is None and (update.downloaded_bytes or 0) > 0:
                first["t"] = time.perf_counter() - t0

        with ChildrenMonitor() as mon:
            t0 = time.perf_counter()
            path = await dm.download_video(
                info, option, workdir, token=token, progress_cb=on_progress, progress_label="bench"
            )
            total = time.perf_counter() - t0
        size = path.stat().st_size
        reps.append({
            "quality": option.key,
            "first_progress_s": round(first["t"], 2) if first["t"] else None,
            "total_s": round(total, 2),
            "bytes": size,
            "throughput_mbps": round(size / MB / max(total, 0.001), 2),
            "rss_delta_mb": mon.rss_delta_mb,
            "cpu_s": mon.cpu_s,
        })
        await dm.ytdlp.close()
    return {
        "reps": reps,
        "first_progress_s_median": round(statistics.median([r["first_progress_s"] or 0 for r in reps]), 2),
        "total_s_median": round(statistics.median([r["total_s"] for r in reps]), 2),
    }


async def bench_download_direct(tmp: Path) -> dict[str, Any]:
    settings = _make_settings(tmp)
    reps: list[dict[str, Any]] = []
    for i in range(3):
        workdir = tmp / f"direct_{i}"
        workdir.mkdir(parents=True, exist_ok=True)
        dm = _fresh_download_manager(settings, tmp)
        with ChildrenMonitor() as mon:
            t0 = time.perf_counter()
            info = await dm.analyze_url(SAMPLE_MP4_URL)
            t_an = time.perf_counter() - t0
            option = build_video_options(info, settings.max_output_bytes)[0]
            first: dict[str, float | None] = {"t": None}
            token = CancellationToken()

            async def on_progress(update: ProgressUpdate) -> None:
                if first["t"] is None and (update.downloaded_bytes or 0) > 0:
                    first["t"] = time.perf_counter() - t0

            path = await dm.download_video(
                info, option, workdir, token=token, progress_cb=on_progress, progress_label="bench"
            )
            total = time.perf_counter() - t0
        size = path.stat().st_size
        reps.append({
            "analyze_s": round(t_an, 2),
            "first_progress_s": round(first["t"], 2) if first["t"] else None,
            "total_s": round(total, 2),
            "bytes": size,
            "throughput_mbps": round(size / MB / max(total, 0.001), 2),
            "rss_delta_mb": mon.rss_delta_mb,
            "cpu_s": mon.cpu_s,
        })
        await dm.ytdlp.close()
    return {
        "reps": reps,
        "total_s_median": round(statistics.median([r["total_s"] for r in reps]), 2),
    }


def _make_sample(tmp: Path) -> Path:
    import subprocess

    src = tmp / "sample_20s.mp4"
    tmp.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "20", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-shortest", str(src),
            ],
            check=True,
            timeout=120,
        )
    return src


async def _convert_once(
    settings: Settings, engine: ConversionEngine, src: Path, workdir: Path, kind: str, key: str, bitrate: int | None
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    probe = await engine.probe(src)
    token = CancellationToken()
    with ChildrenMonitor() as mon:
        t0 = time.perf_counter()
        if kind == "audio":
            target = next(t for t in engine.ffmpeg.capabilities.audio_targets() if t.key == key)
            out = await engine.convert_audio(src, workdir, probe=probe, target=target, bitrate_kbps=bitrate, token=token, progress_cb=_noop)
        else:
            target = next(t for t in engine.ffmpeg.capabilities.video_targets() if t.key == key)
            out = await engine.convert_video(src, workdir, probe=probe, target=target, token=token, progress_cb=_noop)
        wall = time.perf_counter() - t0
    return {
        "wall_s": round(wall, 2),
        "cpu_s": mon.cpu_s,
        "rss_delta_mb": mon.rss_delta_mb,
        "output_bytes": out.stat().st_size,
    }


async def _noop(update: ProgressUpdate) -> None:
    return None


async def bench_conversions(tmp: Path) -> dict[str, Any]:
    settings = _make_settings(tmp)
    caps = await detect_capabilities()
    ffmpeg = FFmpegService(caps, threads=settings.ffmpeg_threads)
    engine = ConversionEngine(settings, ffmpeg=ffmpeg)
    src = _make_sample(tmp)
    out: dict[str, Any] = {}
    for label, kind, key, bitrate, reps in [
        ("mp3_192", "audio", "mp3", 192, 2),
        ("m4a_192", "audio", "m4a", 192, 2),
        ("mp4_video", "video", "mp4", None, 2),
        ("mkv_video", "video", "mkv", None, 1),
        ("webm_video", "video", "webm", None, 1),
    ]:
        runs = []
        for i in range(reps):
            runs.append(await _convert_once(settings, engine, src, tmp / f"conv_{label}_{i}", kind, key, bitrate))
        out[label] = {
            "reps": runs,
            "wall_s_median": round(statistics.median([r["wall_s"] for r in runs]), 2),
            "cpu_s_median": round(statistics.median([r["cpu_s"] for r in runs]), 2),
            "rss_delta_mb_median": round(statistics.median([r["rss_delta_mb"] for r in runs]), 1),
        }
    return out


async def bench_cancel_latency(tmp: Path) -> dict[str, Any]:
    settings = _make_settings(tmp)
    caps = await detect_capabilities()
    ffmpeg = FFmpegService(caps, threads=settings.ffmpeg_threads)
    engine = ConversionEngine(settings, ffmpeg=ffmpeg)
    src = _make_sample(tmp)
    storage = StorageManager(settings.work_root, salt=settings.storage_salt)
    queue = TaskQueue(max_workers=1, max_queue_size=5, max_active_per_user=2, storage=storage)
    queue.start()
    latencies: list[float] = []
    try:
        for i in range(3):
            workdir = await storage.prepare_job_dir(9001, f"{0xca000000 + i:08x}")
            probe = await engine.probe(src)
            target = next(t for t in caps.video_targets() if t.key == "webm")
            started = asyncio.Event()

            async def runner(job: Job, token: CancellationToken, workdir=workdir, probe=probe, target=target) -> None:
                started.set()
                await engine.convert_video(src, workdir, probe=probe, target=target, token=token, progress_cb=_noop)

            job = Job(user_id=9001, chat_id=9001, kind="convert", dedupe_key=f"c{i}", runner=runner, workdir=workdir)
            queue.submit(job)
            await started.wait()
            await asyncio.sleep(0.4)
            t0 = time.perf_counter()
            queue.cancel(9001, job.id)
            while job.finished_at is None:
                await asyncio.sleep(0.005)
            latencies.append((time.perf_counter() - t0) * 1000)
            await asyncio.sleep(0.2)
    finally:
        await queue.stop()
    leftover = await storage.active_job_dirs()
    survivors = 0
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "ffmpeg" in (proc.info.get("name") or "").lower() and str(tmp) in cmd:
                survivors += 1
        except psutil.Error:
            continue
    return {
        "cancel_ms": _summary(latencies),
        "ffmpeg_survivors": survivors,
        "leftover_dirs": leftover,
    }


async def bench_concurrency(tmp: Path) -> dict[str, Any]:
    settings = _make_settings(tmp)
    caps = await detect_capabilities()
    ffmpeg = FFmpegService(caps, threads=settings.ffmpeg_threads)
    engine = ConversionEngine(settings, ffmpeg=ffmpeg)
    src = _make_sample(tmp)
    target = next(t for t in caps.audio_targets() if t.key == "mp3")
    out: dict[str, Any] = {}
    for workers in (1, 2, 4):
        storage = StorageManager((tmp / f"conc_{workers}") / "work", salt=settings.storage_salt)
        queue = TaskQueue(max_workers=workers, max_queue_size=10, max_active_per_user=4, storage=storage)
        queue.start()
        peak = [0]
        stop = [False]

        def mon() -> None:
            while not stop[0]:
                try:
                    proc = psutil.Process()
                    total = proc.memory_info().rss
                    for c in proc.children(recursive=True):
                        try:
                            total += c.memory_info().rss
                        except psutil.Error:
                            pass
                    peak[0] = max(peak[0], total)
                except psutil.Error:
                    pass
                time.sleep(0.05)

        thread = threading.Thread(target=mon, daemon=True)
        thread.start()
        failures: list[str] = []
        t0 = time.perf_counter()
        done = asyncio.Event()
        remaining = [4]

        async def make_runner(workdir: Path, probe: Any):
            async def runner(job: Job, token: CancellationToken) -> None:
                await engine.convert_audio(src, workdir, probe=probe, target=target, bitrate_kbps=192, token=token, progress_cb=_noop)
            return runner

        for i in range(4):
            workdir = await storage.prepare_job_dir(7000 + i, f"{0x70000000 + i:08x}")
            probe = await engine.probe(src)
            runner = await make_runner(workdir, probe)

            async def wrapped(job: Job, token: CancellationToken, runner=runner) -> None:
                try:
                    await runner(job, token)
                except Exception as exc:  # noqa: BLE001
                    failures.append(type(exc).__name__)
                    raise
                finally:
                    remaining[0] -= 1
                    if remaining[0] == 0:
                        done.set()

            queue.submit(Job(user_id=7000 + i, chat_id=7000 + i, kind="convert", dedupe_key=f"j{i}", runner=wrapped, workdir=workdir))
        await asyncio.wait_for(done.wait(), timeout=120)
        wall = time.perf_counter() - t0
        stop[0] = True
        thread.join(timeout=1)
        await queue.stop()
        out[str(workers)] = {
            "wall_s": round(wall, 2),
            "jobs_per_s": round(4 / wall, 2),
            "peak_rss_mb": round(peak[0] / MB, 1),
            "leftover_dirs": await storage.active_job_dirs(),
            "completed": queue.stats["completed"],
            "failed": queue.stats["failed"],
            "failures": failures,
        }
    return out


async def bench_rate_limit_scenario(tmp: Path) -> dict[str, Any]:
    """Normal navigation burst (commands + callbacks) with production-like limits."""
    from tests.support import feed_callback, feed_text, open_test_app

    caps = await detect_capabilities()
    async with open_test_app(
        tmp, caps,
        user_rate_limit_per_minute=12, user_rate_burst=4,
    ) as app:
        await feed_text(app, "/start")
        await feed_text(app, "/language")
        await feed_callback(app, "lg:en")
        await feed_callback(app, "lg:ar")
        await feed_text(app, "/help")
        await feed_text(app, "/status")
        await feed_text(app, "/start")
        await feed_text(app, "/language")
        await feed_callback(app, "lg:en")
        sends = app.session.methods("SendMessage")
        blocked_msgs = [m for m in sends if "طلبات كثيرة" in (m.text or "") or "too many" in (m.text or "").lower()]
        answers = app.session.methods("AnswerCallbackQuery")
        blocked_cb = [a for a in answers if a.text and ("طلبات كثيرة" in a.text or "too many" in a.text.lower())]
        return {
            "sequence_len": 10,
            "blocked_messages": len(blocked_msgs),
            "blocked_callbacks": len(blocked_cb),
            "welcome_messages": len([m for m in sends if "أهلاً بك" in (m.text or "")]),
        }


async def bench_cancel_during_analysis(tmp: Path) -> dict[str, Any]:
    from tests.support import feed_text, last_edit_text, open_test_app

    caps = await detect_capabilities()
    async with open_test_app(tmp, caps) as app:
        task = asyncio.create_task(feed_text(app, SAMPLE_MP4_URL))
        await asyncio.sleep(0.5)
        t0 = time.perf_counter()
        await feed_text(app, "/cancel")
        cancel_reply = [m.text for m in app.session.methods("SendMessage")][-1]
        await task
        await asyncio.sleep(1.0)
        elapsed = time.perf_counter() - t0
        replies = [m.text for m in app.session.methods("SendMessage")]
        menu_shown = any(
            e.reply_markup is not None
            and any(b.callback_data and b.callback_data.startswith("u:") for row in e.reply_markup.inline_keyboard for b in row)
            for e in app.session.methods("EditMessageText")
        )
        cancelled_reported = any("تم إلغاء العملية" in (r or "") for r in replies)
        no_active_reported = any("لا توجد عملية نشطة" in (r or "") for r in replies)
        await app.wait_for_user_idle(1001, timeout=20)
        return {
            "cancel_reply": cancel_reply,
            "cancelled_reported": cancelled_reported,
            "no_active_reported": no_active_reported,
            "menu_shown_after_cancel": menu_shown,
            "last_edit": last_edit_text(app),
            "seconds": round(elapsed, 2),
        }


async def bench_upload_telegram(tmp: Path) -> dict[str, Any]:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return {"skipped": "no .env"}
    try:
        settings = Settings(_env_file=env_path)
    except Exception as exc:  # pragma: no cover
        return {"skipped": f"settings error: {type(exc).__name__}"}
    chat_id = os.environ.get("TELEGRAM_TEST_CHAT_ID")
    if not chat_id:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("TELEGRAM_TEST_CHAT_ID="):
                chat_id = line.split("=", 1)[1].strip()
    if not chat_id:
        return {"skipped": "TELEGRAM_TEST_CHAT_ID not configured"}
    chat_id_int = int(chat_id)

    from mediabot.app import create_bot

    src = _make_sample(tmp)
    bot = create_bot(settings)
    delivery = DeliveryService(bot, settings)
    times: list[float] = []
    size = src.stat().st_size
    try:
        for _ in range(3):
            t0 = time.perf_counter()
            msg = await delivery.send_media(
                chat_id=chat_id_int, path=src, kind="video", display_title="sprint2 bench",
                label="MP4", ext=".mp4", lang="en", duration=20, width=640, height=360,
            )
            times.append(time.perf_counter() - t0)
            try:
                await bot.delete_message(chat_id_int, msg.message_id)
            except Exception:
                pass
    finally:
        await bot.session.close()
    return {
        "file_bytes": size,
        "upload_s": _summary(times),
        "throughput_mbps_median": round(size / MB / statistics.median(times), 2),
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "sprint2_results.json")
    parser.add_argument("--skip-live", action="store_true")
    args = parser.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="mediabot_sprint2_"))
    results: dict[str, Any] = {
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_logical": os.cpu_count(),
            "ffmpeg": (await detect_capabilities()).version,
        }
    }
    started = time.perf_counter()
    try:
        results["rate_limit_scenario"] = await bench_rate_limit_scenario(tmp / "rl")
        results["cancel_during_analysis"] = await bench_cancel_during_analysis(tmp / "cda")
        results["quality_build"] = await bench_quality_build(tmp / "qb")
        results["conversions"] = await bench_conversions(tmp / "conv")
        results["cancel_latency"] = await bench_cancel_latency(tmp / "cancel")
        results["concurrency"] = await bench_concurrency(tmp / "conc")
        results["upload_telegram"] = await bench_upload_telegram(tmp / "upload")
        if not args.skip_live:
            results["analyze_youtube"] = await bench_analyze_youtube(tmp / "an")
            results["download_youtube"] = await bench_download_youtube(tmp / "yt")
            results["download_direct_mp4"] = await bench_download_direct(tmp / "direct")
        results["total_benchmark_s"] = round(time.perf_counter() - started, 1)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        print(f"\nSaved: {args.output}")
        return 0
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
