"""Sprint 3 benchmark: stage-level latency, throughput, resources, concurrency.

Runs against both the baseline (Sprint 2 code) and the optimized code so the
two JSON files can be compared directly. All media processing is real
(yt-dlp, FFmpeg, FFprobe); the Telegram upload section uses the real bot token
and TELEGRAM_TEST_CHAT_ID from .env and deletes every message it sends.

Usage:
    python scripts/sprint3_benchmark.py --output docs/sprint3_baseline.json
    python scripts/sprint3_benchmark.py --output docs/sprint3_after.json
    python scripts/sprint3_benchmark.py --quick --skip-upload   # fast iteration
"""
from __future__ import annotations

import argparse
import asyncio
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from mediabot.bot.telegram_ops import DeliveryService  # noqa: E402
from mediabot.cache import AsyncTTLLRUCache, SingleFlight  # noqa: E402
from mediabot.config import Settings  # noqa: E402
from mediabot.errors import JobCancelledError  # noqa: E402
from mediabot.ffmpeg import FFmpegService, detect_capabilities  # noqa: E402
from mediabot.formats import build_audio_options, build_video_options  # noqa: E402
from mediabot.models import ProgressUpdate  # noqa: E402
from mediabot.process import CancellationToken, run_streaming_process  # noqa: E402
from mediabot.security import UrlGuard  # noqa: E402
from mediabot.services import ConversionEngine, DownloadManager  # noqa: E402
from mediabot.storage import StorageManager  # noqa: E402
from mediabot.task_queue import Job, TaskQueue  # noqa: E402
from mediabot.telemetry import JobTrace  # noqa: E402
from mediabot.ytdlp import YtDlpService  # noqa: E402

MB = 1024 * 1024
YOUTUBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
SAMPLE_MP4_URL = "https://download.samplelib.com/mp4/sample-5s.mp4"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _summary(values: list[float]) -> dict[str, Any]:
    vals = sorted(float(v) for v in values)
    if not vals:
        return {"n": 0}
    out: dict[str, Any] = {"n": len(vals), "median": round(statistics.median(vals), 3)}
    if len(vals) >= 3:
        k = 0.95 * (len(vals) - 1)
        f = int(k)
        c = min(f + 1, len(vals) - 1)
        out["p95"] = round(vals[f] + (vals[c] - vals[f]) * (k - f), 3)
    out["min"] = round(vals[0], 3)
    out["max"] = round(vals[-1], 3)
    out["mean"] = round(statistics.fmean(vals), 3)
    out["raw"] = [round(v, 3) for v in vals]
    return out


def _make_settings(tmp: Path, **overrides: Any) -> Settings:
    params: dict[str, Any] = {
        "_env_file": None,
        "telegram_bot_token": "123456789:BENCH_TOKEN_abcdefghijklmnopqrstuvwxyz",
        "storage_dir": tmp / "data",
        "min_free_disk_mb": 16,
        "progress_update_interval_seconds": 0.5,
        "ytdlp_timeout_seconds": 60,
        "download_timeout_seconds": 180,
        "conversion_timeout_seconds": 300,
    }
    params.update(overrides)
    return Settings(**params)


def _fresh_manager(settings: Settings) -> DownloadManager:
    return DownloadManager(
        settings,
        ytdlp=YtDlpService(settings),
        url_guard=UrlGuard(),
        cache=AsyncTTLLRUCache(maxsize=16, ttl=600),
        singleflight=SingleFlight(),
    )


async def _noop_progress(_update: ProgressUpdate) -> None:
    return None


def _run_ffmpeg(args: list[str], timeout: int = 180) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
        timeout=timeout,
        capture_output=True,
    )


def _media_samples(tmp: Path) -> dict[str, Path]:
    tmp.mkdir(parents=True, exist_ok=True)
    paths = {
        "mp4_20s": tmp / "sample_20s.mp4",
        "mp3_20s": tmp / "sample_20s.mp3",
        "wav_180s": tmp / "sample_180s.wav",
        "webm_20s": tmp / "sample_20s_vp9.webm",
        "mp4_5mb": tmp / "sample_5mb.mp4",
    }
    if not paths["mp4_20s"].exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "20", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-shortest", str(paths["mp4_20s"]),
        ])
    if not paths["mp3_20s"].exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "20",
            "-c:a", "libmp3lame", "-b:a", "128k", str(paths["mp3_20s"]),
        ])
    if not paths["wav_180s"].exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100", "-ac", "2",
            "-t", "180", "-c:a", "pcm_s16le", str(paths["wav_180s"]),
        ])
    if not paths["webm_20s"].exists():
        _run_ffmpeg([
            "-i", str(paths["mp4_20s"]), "-c:v", "libvpx-vp9", "-deadline", "realtime",
            "-cpu-used", "8", "-row-mt", "1", "-b:v", "0", "-crf", "34", "-threads", "4",
            "-c:a", "libopus", "-b:a", "96k", str(paths["webm_20s"]),
        ])
    if not paths["mp4_5mb"].exists():
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "60", "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "600k",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-shortest", str(paths["mp4_5mb"]),
        ])
    return paths


async def _probe_bitrate(path: Path) -> dict[str, Any]:
    res = await run_streaming_process(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "-i", str(path)],
        stdout_mode="chunks", timeout=20,
    )
    try:
        data = json.loads(res.stdout)
    except Exception:
        return {}
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    return {
        "format_bit_rate": int(float(data.get("format", {}).get("bit_rate") or 0)),
        "audio_bit_rate": int(float(audio.get("bit_rate") or 0)),
        "audio_codec": audio.get("codec_name"),
        "duration": float(data.get("format", {}).get("duration") or 0),
        "size": path.stat().st_size,
    }


# ---------------------------------------------------------------------------
# 1. startup / process breakdown
# ---------------------------------------------------------------------------
async def bench_startup(tmp: Path, reps: int) -> dict[str, Any]:
    py = sys.executable
    cmds = {
        "python_noop": [py, "-c", "pass"],
        "python_import_ytdlp": [py, "-c", "import yt_dlp"],
        "ytdlp_version": [py, "-m", "yt_dlp", "--version"],
        "ffmpeg_version": ["ffmpeg", "-hide_banner", "-version"],
        "ffprobe_version": ["ffprobe", "-hide_banner", "-version"],
    }
    out: dict[str, Any] = {}
    for name, cmd in cmds.items():
        walls, spawns, firsts = [], [], []
        for _ in range(reps):
            t0 = time.monotonic()
            res = await run_streaming_process(cmd, stdout_mode="chunks", timeout=60)
            walls.append((time.monotonic() - t0) * 1000.0)
            spawns.append(res.spawn_ms)
            firsts.append(res.first_output_ms or 0.0)
        out[name] = {
            "wall_ms": _summary(walls),
            "spawn_ms": _summary(spawns),
            "first_output_ms": _summary(firsts),
        }
    return out


# ---------------------------------------------------------------------------
# 2/3. analysis
# ---------------------------------------------------------------------------
async def bench_analysis_youtube_cold(tmp: Path, reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    rows: list[dict[str, Any]] = []
    for i in range(reps):
        dm = _fresh_manager(settings)
        trace = JobTrace(job_id=f"an-cold-{i}", user_key="u:bench", kind="analyze")
        try:
            with trace.stage("analyze"):
                info = await dm.analyze_url(YOUTUBE_URL, trace=trace)
            m = trace.metrics(outcome="completed")
            rows.append({
                "rep": i,
                "total_ms": m["total_ms"],
                "spawn_ms": m["spawn_ms"],
                "formats": len(info.formats),
                "heights": list(info.heights),
                "peak_rss_mb": m["peak_rss_mb"],
                "tree_cpu_ms": m["tree_cpu_ms"],
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"rep": i, "error": f"{type(exc).__name__}:{getattr(exc, 'user_key', '')}"})
        finally:
            trace.close()
            await dm.ytdlp.close()
    ok = [r for r in rows if "error" not in r]
    return {
        "reps": rows,
        "total_ms": _summary([r["total_ms"] for r in ok]),
        "spawn_ms": _summary([r["spawn_ms"] for r in ok if r["spawn_ms"] is not None]),
        "formats": sorted({r["formats"] for r in ok}),
        "heights_seen": sorted({tuple(r["heights"]) for r in ok}),
        "errors": len(rows) - len(ok),
    }


async def bench_analysis_youtube_warm(tmp: Path, reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    dm = _fresh_manager(settings)
    try:
        info = await dm.analyze_url(YOUTUBE_URL)
        walls: list[float] = []
        for _ in range(reps):
            t0 = time.perf_counter()
            cached = await dm.analyze_url(YOUTUBE_URL)
            walls.append((time.perf_counter() - t0) * 1000.0)
            assert cached is info
        return {"cache_hit_ms": _summary(walls), "reps": reps}
    finally:
        await dm.ytdlp.close()


async def bench_analysis_direct(tmp: Path, reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    rows: list[dict[str, Any]] = []
    for i in range(reps):
        dm = _fresh_manager(settings)
        trace = JobTrace(job_id=f"an-direct-{i}", user_key="u:bench", kind="analyze")
        try:
            with trace.stage("analyze"):
                info = await dm.analyze_url(SAMPLE_MP4_URL, trace=trace)
            m = trace.metrics(outcome="completed")
            rows.append({
                "rep": i, "total_ms": m["total_ms"], "spawn_ms": m["spawn_ms"],
                "formats": len(info.formats), "peak_rss_mb": m["peak_rss_mb"],
                "tree_cpu_ms": m["tree_cpu_ms"],
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"rep": i, "error": f"{type(exc).__name__}:{getattr(exc, 'user_key', '')}"})
        finally:
            trace.close()
            await dm.ytdlp.close()
    ok = [r for r in rows if "error" not in r]
    return {
        "reps": rows,
        "total_ms": _summary([r["total_ms"] for r in ok]),
        "spawn_ms": _summary([r["spawn_ms"] for r in ok if r["spawn_ms"] is not None]),
        "errors": len(rows) - len(ok),
    }


# ---------------------------------------------------------------------------
# 4/5. downloads
# ---------------------------------------------------------------------------
async def bench_download_direct_url(tmp: Path, reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    rows: list[dict[str, Any]] = []
    for i in range(reps):
        workdir = tmp / f"dl_direct_{i}"
        workdir.mkdir(parents=True, exist_ok=True)
        dm = _fresh_manager(settings)
        trace = JobTrace(job_id=f"dl-direct-{i}", user_key="u:bench", kind="download")
        try:
            with trace.stage("analyze"):
                info = await dm.analyze_url(SAMPLE_MP4_URL, trace=trace)
            option = build_video_options(info, settings.max_output_bytes)[0]
            token = CancellationToken()

            async def on_progress(update: ProgressUpdate) -> None:
                if (update.downloaded_bytes or 0) > 0:
                    trace.mark("first_byte_at")

            with trace.stage("download"):
                path = await dm.download_video(
                    info, option, workdir, token=token, progress_cb=on_progress,
                    progress_label="bench", trace=trace,
                )
            trace.add_bytes(path.stat().st_size)
            m = trace.metrics(outcome="completed")
            rows.append({
                "rep": i,
                "analyze_ms": m["stages"].get("analyze"),
                "download_ms": m["download_ms"],
                "ttfb_ms": m["ttfb_ms"],
                "total_ms": m["total_ms"],
                "bytes": m["download_bytes"],
                "mb_s": m["download_mb_s"],
                "mbps": m["download_mbps"],
                "peak_rss_mb": m["peak_rss_mb"],
                "tree_cpu_ms": m["tree_cpu_ms"],
                "spawn_ms": m["spawn_ms"],
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"rep": i, "error": f"{type(exc).__name__}:{getattr(exc, 'user_key', '')}"})
        finally:
            trace.close()
            await dm.ytdlp.close()
            shutil.rmtree(workdir, ignore_errors=True)
    ok = [r for r in rows if "error" not in r]
    return {
        "reps": rows,
        "total_ms": _summary([r["total_ms"] for r in ok]),
        "analyze_ms": _summary([r["analyze_ms"] for r in ok if r["analyze_ms"] is not None]),
        "download_ms": _summary([r["download_ms"] for r in ok if r["download_ms"] is not None]),
        "ttfb_ms": _summary([r["ttfb_ms"] for r in ok if r["ttfb_ms"] is not None]),
        "mb_s": _summary([r["mb_s"] for r in ok if r["mb_s"] is not None]),
        "mbps": _summary([r["mbps"] for r in ok if r["mbps"] is not None]),
        "errors": len(rows) - len(ok),
    }


async def bench_download_youtube(tmp: Path, reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    dm = _fresh_manager(settings)
    rows: list[dict[str, Any]] = []
    try:
        trace0 = JobTrace(job_id="yt-an", user_key="u:bench", kind="analyze")
        with trace0.stage("analyze"):
            info = await dm.analyze_url(YOUTUBE_URL, trace=trace0)
        trace0.close()
        options = build_video_options(info, settings.max_output_bytes)
        height = min(info.heights) if info.heights else None
        option = next((o for o in options if o.height == height), options[0])
        for i in range(reps):
            workdir = tmp / f"dl_yt_{i}"
            workdir.mkdir(parents=True, exist_ok=True)
            trace = JobTrace(job_id=f"dl-yt-{i}", user_key="u:bench", kind="download")
            token = CancellationToken()

            async def on_progress(update: ProgressUpdate) -> None:
                if (update.downloaded_bytes or 0) > 0:
                    trace.mark("first_byte_at")

            try:
                with trace.stage("download"):
                    path = await dm.download_video(
                        info, option, workdir, token=token, progress_cb=on_progress,
                        progress_label="bench", trace=trace,
                    )
                trace.add_bytes(path.stat().st_size)
                m = trace.metrics(outcome="completed")
                rows.append({
                    "rep": i, "quality": option.key,
                    "download_ms": m["download_ms"], "ttfb_ms": m["ttfb_ms"],
                    "total_ms": m["total_ms"], "bytes": m["download_bytes"],
                    "mb_s": m["download_mb_s"], "mbps": m["download_mbps"],
                    "peak_rss_mb": m["peak_rss_mb"], "tree_cpu_ms": m["tree_cpu_ms"],
                    "spawn_ms": m["spawn_ms"],
                })
            except Exception as exc:  # noqa: BLE001
                rows.append({"rep": i, "error": f"{type(exc).__name__}:{getattr(exc, 'user_key', '')}"})
            finally:
                trace.close()
                shutil.rmtree(workdir, ignore_errors=True)
    finally:
        await dm.ytdlp.close()
    ok = [r for r in rows if "error" not in r]
    return {
        "reps": rows,
        "download_ms": _summary([r["download_ms"] for r in ok if r["download_ms"] is not None]),
        "ttfb_ms": _summary([r["ttfb_ms"] for r in ok if r["ttfb_ms"] is not None]),
        "total_ms": _summary([r["total_ms"] for r in ok]),
        "errors": len(rows) - len(ok),
    }


# ---------------------------------------------------------------------------
# 6. conversions
# ---------------------------------------------------------------------------
async def _convert_once(
    engine: ConversionEngine, src: Path, workdir: Path, kind: str, key: str, bitrate: int | None,
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    trace = JobTrace(job_id=f"conv-{key}", user_key="u:bench", kind="convert")
    probe = await engine.probe(src, trace=trace)
    if probe.duration:
        trace.add("media_duration_s", probe.duration)
    token = CancellationToken()
    try:
        with trace.stage("convert"):
            if kind == "audio":
                target = next(t for t in engine.ffmpeg.capabilities.audio_targets() if t.key == key)
                out = await engine.convert_audio(
                    src, workdir, probe=probe, target=target, bitrate_kbps=bitrate,
                    token=token, progress_cb=_noop_progress, trace=trace,
                )
            else:
                target = next(t for t in engine.ffmpeg.capabilities.video_targets() if t.key == key)
                out = await engine.convert_video(
                    src, workdir, probe=probe, target=target, token=token,
                    progress_cb=_noop_progress, trace=trace,
                )
        m = trace.metrics(outcome="completed")
        bitrate_info = await _probe_bitrate(out)
        return {
            "wall_ms": m["conversion_ms"], "total_ms": m["total_ms"],
            "cpu_ms": m["tree_cpu_ms"], "peak_rss_mb": m["peak_rss_mb"],
            "media_s": m["media_duration_s"], "speed_ratio": m["conversion_speed_ratio"],
            "output_bytes": out.stat().st_size, "output": bitrate_info,
            "spawn_ms": m["spawn_ms"],
        }
    finally:
        trace.close()


async def bench_conversions(tmp: Path, samples: dict[str, Path], reps: int, long_reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    caps = await detect_capabilities()
    engine = ConversionEngine(settings, ffmpeg=FFmpegService(caps, threads=settings.ffmpeg_threads, vp9_threads=settings.ffmpeg_vp9_threads))
    out: dict[str, Any] = {}
    plan = [
        ("mp3_192_small", "mp4_20s", "audio", "mp3", 192, reps),
        ("m4a_192_small", "mp4_20s", "audio", "m4a", 192, reps),
        ("mp3_192_long180s", "wav_180s", "audio", "mp3", 192, long_reps),
        ("mp4_copy_small", "mp4_20s", "video", "mp4", None, reps),
        ("mp4_h264_reencode", "webm_20s", "video", "mp4", None, max(1, long_reps)),
        ("webm_vp9_small", "mp4_20s", "video", "webm", None, max(1, long_reps)),
    ]
    for label, src_key, kind, key, bitrate, count in plan:
        rows = []
        for i in range(count):
            try:
                row = await _convert_once(engine, samples[src_key], tmp / f"conv_{label}_{i}", kind, key, bitrate)
                row["rep"] = i
                rows.append(row)
            except Exception as exc:  # noqa: BLE001
                rows.append({"rep": i, "error": f"{type(exc).__name__}:{getattr(exc, 'user_key', '')}"})
        ok = [r for r in rows if "error" not in r]
        out[label] = {
            "reps": rows,
            "wall_ms": _summary([r["wall_ms"] for r in ok]),
            "cpu_ms": _summary([r["cpu_ms"] for r in ok]),
            "peak_rss_mb": _summary([r["peak_rss_mb"] for r in ok]),
            "speed_ratio": _summary([r["speed_ratio"] for r in ok if r["speed_ratio"] is not None]),
            "output_bytes": [r["output_bytes"] for r in ok],
            "output_bitrate_kbps": [round(r["output"].get("audio_bit_rate", 0) / 1000) for r in ok if r["output"]],
            "errors": len(rows) - len(ok),
        }
    return out


# ---------------------------------------------------------------------------
# 7. Telegram upload
# ---------------------------------------------------------------------------
async def bench_upload(tmp: Path, samples: dict[str, Path], reps_small: int, reps_large: int) -> dict[str, Any]:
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

    bot = create_bot(settings)
    delivery = DeliveryService(bot, settings)
    out: dict[str, Any] = {}
    try:
        for label, key, reps, kind, ext in [
            ("small_0_76mb", "mp4_20s", reps_small, "video", ".mp4"),
            ("large_5mb", "mp4_5mb", reps_large, "video", ".mp4"),
        ]:
            src = samples[key]
            size = src.stat().st_size
            rows = []
            for i in range(reps):
                trace = JobTrace(job_id=f"up-{label}-{i}", user_key="u:bench", kind="upload")
                try:
                    trace.add("upload_bytes", size)
                    with trace.stage("upload"):
                        msg = await delivery.send_media(
                            chat_id=chat_id_int, path=src, kind=kind, display_title="sprint3 bench",
                            label="MP4", ext=ext, lang="en", duration=20, width=640, height=360,
                        )
                    m = trace.metrics(outcome="completed")
                    rows.append({
                        "rep": i, "upload_ms": m["upload_ms"], "bytes": size,
                        "mb_s": m["upload_mb_s"], "mbps": m["upload_mbps"],
                    })
                    try:
                        await bot.delete_message(chat_id_int, msg.message_id)
                    except Exception:
                        pass
                except Exception as exc:  # noqa: BLE001
                    rows.append({"rep": i, "error": type(exc).__name__})
                finally:
                    trace.close()
            ok = [r for r in rows if "error" not in r]
            out[label] = {
                "bytes": size,
                "reps": rows,
                "upload_ms": _summary([r["upload_ms"] for r in ok]),
                "mb_s": _summary([r["mb_s"] for r in ok if r["mb_s"] is not None]),
                "errors": len(rows) - len(ok),
            }
    finally:
        await bot.session.close()
    return out


# ---------------------------------------------------------------------------
# 8/9/10/11. queue, cancel, concurrency
# ---------------------------------------------------------------------------
async def bench_queue_wait(tmp: Path, reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    storage = StorageManager(settings.work_root, salt=settings.storage_salt)
    queue = TaskQueue(max_workers=1, max_queue_size=20, max_active_per_user=20, storage=storage)
    queue.start()
    rows: list[dict[str, Any]] = []

    async def runner(job: Job, token: CancellationToken) -> None:
        await asyncio.sleep(0.25)

    try:
        jobs = []
        t0 = time.perf_counter()
        for i in range(reps):
            job = Job(user_id=5000 + i, chat_id=5000 + i, kind="convert", dedupe_key=f"q{i}", runner=runner)
            queue.submit(job)
            jobs.append(job)
        while any(j.finished_at is None for j in jobs):
            await asyncio.sleep(0.02)
        wall = (time.perf_counter() - t0) * 1000.0
        for j in jobs:
            m = j.trace.metrics(outcome="completed") if j.trace else {}
            rows.append({"job": j.id[:6], "queue_wait_ms": m.get("queue_wait_ms"), "total_ms": m.get("total_ms")})
    finally:
        await queue.stop()
    waits = [r["queue_wait_ms"] for r in rows if r["queue_wait_ms"] is not None]
    return {"reps": rows, "queue_wait_ms": _summary(waits), "batch_wall_ms": round(wall, 1)}


async def bench_cancel_ffmpeg(tmp: Path, samples: dict[str, Path], reps: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    caps = await detect_capabilities()
    engine = ConversionEngine(settings, ffmpeg=FFmpegService(caps, threads=settings.ffmpeg_threads, vp9_threads=settings.ffmpeg_vp9_threads))
    storage = StorageManager(settings.work_root, salt=settings.storage_salt)
    queue = TaskQueue(max_workers=1, max_queue_size=5, max_active_per_user=2, storage=storage)
    queue.start()
    latencies: list[float] = []
    try:
        src = samples["mp4_20s"]
        target = next(t for t in caps.video_targets() if t.key == "webm")
        for i in range(reps):
            workdir = await storage.prepare_job_dir(9001, f"{0xca000000 + i:08x}")
            probe = await engine.probe(src)
            started = asyncio.Event()

            async def runner(job: Job, token: CancellationToken, workdir=workdir, probe=probe) -> None:
                started.set()
                await engine.convert_video(src, workdir, probe=probe, target=target, token=token, progress_cb=_noop_progress)

            job = Job(user_id=9001, chat_id=9001, kind="convert", dedupe_key=f"c{i}", runner=runner, workdir=workdir)
            queue.submit(job)
            await started.wait()
            await asyncio.sleep(0.4)
            t0 = time.perf_counter()
            queue.cancel(9001, job.id)
            while job.finished_at is None:
                await asyncio.sleep(0.005)
            latencies.append((time.perf_counter() - t0) * 1000.0)
            await asyncio.sleep(0.2)
    finally:
        await queue.stop()
    survivors = 0
    for proc in __import__("psutil").process_iter(["name", "cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "ffmpeg" in (proc.info.get("name") or "").lower() and str(tmp) in cmd:
                survivors += 1
        except Exception:
            continue
    return {"cancel_ms": _summary(latencies), "ffmpeg_survivors": survivors, "leftover_dirs": await storage.active_job_dirs()}


async def bench_cancel_ytdlp(tmp: Path, reps_analysis: int, reps_download: int) -> dict[str, Any]:
    settings = _make_settings(tmp)
    analysis_ms: list[float] = []
    download_ms: list[float] = []
    for i in range(reps_analysis):
        dm = _fresh_manager(settings)
        token = CancellationToken()
        task = asyncio.create_task(dm.analyze_url(YOUTUBE_URL, token=token))
        await asyncio.sleep(1.2)
        t0 = time.perf_counter()
        token.cancel()
        try:
            await asyncio.wait_for(task, timeout=10)
        except JobCancelledError:
            analysis_ms.append((time.perf_counter() - t0) * 1000.0)
        except Exception:
            pass
        await asyncio.sleep(0.3)
        await dm.ytdlp.close()
    for i in range(reps_download):
        dm = _fresh_manager(settings)
        try:
            info = await dm.analyze_url(SAMPLE_MP4_URL)
            option = build_video_options(info, settings.max_output_bytes)[0]
            workdir = tmp / f"cancel_dl_{i}"
            workdir.mkdir(parents=True, exist_ok=True)
            token = CancellationToken()
            started = asyncio.Event()

            async def on_progress(update: ProgressUpdate) -> None:
                if (update.downloaded_bytes or 0) > 0:
                    started.set()

            task = asyncio.create_task(dm.download_video(
                info, option, workdir, token=token, progress_cb=on_progress, progress_label="bench",
            ))
            try:
                await asyncio.wait_for(started.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.1)
            t0 = time.perf_counter()
            token.cancel()
            try:
                await asyncio.wait_for(task, timeout=10)
            except JobCancelledError:
                download_ms.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                pass
            shutil.rmtree(workdir, ignore_errors=True)
        finally:
            await dm.ytdlp.close()
    survivors = 0
    for proc in __import__("psutil").process_iter(["name", "cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "yt_dlp" in cmd or "yt-dlp" in cmd:
                survivors += 1
        except Exception:
            continue
    return {
        "analysis_cancel_ms": _summary(analysis_ms),
        "download_cancel_ms": _summary(download_ms),
        "ytdlp_survivors": survivors,
    }


async def bench_concurrency(tmp: Path, samples: dict[str, Path], workers_list: list[int]) -> dict[str, Any]:
    settings = _make_settings(tmp)
    caps = await detect_capabilities()
    engine = ConversionEngine(settings, ffmpeg=FFmpegService(caps, threads=settings.ffmpeg_threads, vp9_threads=settings.ffmpeg_vp9_threads))
    src = samples["mp4_20s"]
    target = next(t for t in caps.audio_targets() if t.key == "mp3")
    out: dict[str, Any] = {}
    for workers in workers_list:
        storage = StorageManager((tmp / f"conc_{workers}") / "work", salt=settings.storage_salt)
        queue = TaskQueue(max_workers=workers, max_queue_size=10, max_active_per_user=4, storage=storage)
        queue.start()
        failures: list[str] = []
        done = asyncio.Event()
        remaining = [4]
        t0 = time.perf_counter()
        for i in range(4):
            workdir = await storage.prepare_job_dir(7000 + i, f"{0x70000000 + i:08x}")
            probe = await engine.probe(src)

            async def runner(job: Job, token: CancellationToken, workdir=workdir, probe=probe) -> None:
                try:
                    await engine.convert_audio(src, workdir, probe=probe, target=target, bitrate_kbps=192, token=token, progress_cb=_noop_progress)
                except Exception as exc:  # noqa: BLE001
                    failures.append(type(exc).__name__)
                    raise
                finally:
                    remaining[0] -= 1
                    if remaining[0] == 0:
                        done.set()

            queue.submit(Job(user_id=7000 + i, chat_id=7000 + i, kind="convert", dedupe_key=f"j{i}", runner=runner, workdir=workdir))
        await asyncio.wait_for(done.wait(), timeout=180)
        wall = time.perf_counter() - t0
        await queue.stop()
        out[str(workers)] = {
            "wall_s": round(wall, 2), "jobs_per_s": round(4 / wall, 2),
            "completed": queue.stats["completed"], "failed": queue.stats["failed"],
            "failures": failures, "leftover_dirs": await storage.active_job_dirs(),
        }
    return out


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "sprint3_results.json")
    parser.add_argument("--quick", action="store_true", help="fewer reps for fast iteration")
    parser.add_argument("--skip-network", action="store_true")
    parser.add_argument("--skip-upload", action="store_true")
    parser.add_argument("--sections", type=str, default="", help="comma-separated subset of sections to run")
    args = parser.parse_args()

    quick = args.quick
    reps_net = 3 if quick else 10
    reps_yt_dl = 2 if quick else 5
    reps_conv = 2 if quick else 5
    reps_long = 1 if quick else 3
    reps_upload = 2 if quick else 5
    reps_upload_big = 1 if quick else 3
    reps_startup = 3 if quick else 5
    reps_cancel = 3 if quick else 5
    reps_cancel_an = 2 if quick else 3
    reps_cancel_dl = 1 if quick else 2

    tmp = Path(tempfile.mkdtemp(prefix="mediabot_sprint3_"))
    sections_filter = {s.strip() for s in args.sections.split(",") if s.strip()}
    results: dict[str, Any] = {}
    started = time.perf_counter()

    def want(name: str) -> bool:
        return not sections_filter or name in sections_filter

    try:
        results["environment"] = {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_logical": os.cpu_count(),
            "ffmpeg": (await detect_capabilities()).version,
            "yt_dlp": subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--version"], capture_output=True, text=True, timeout=60
            ).stdout.strip(),
        }
        samples = _media_samples(tmp / "samples")

        if want("startup"):
            results["startup"] = await bench_startup(tmp, reps_startup)
        if want("queue_wait"):
            results["queue_wait"] = await bench_queue_wait(tmp / "q", 6 if not quick else 4)
        if want("conversions"):
            results["conversions"] = await bench_conversions(tmp / "conv", samples, reps_conv, reps_long)
        if want("cancel_ffmpeg"):
            results["cancel_ffmpeg"] = await bench_cancel_ffmpeg(tmp / "cancel_ff", samples, reps_cancel)
        if want("concurrency"):
            results["concurrency"] = await bench_concurrency(tmp / "conc", samples, [1, 2, 3, 4] if not quick else [1, 2])
        if want("upload") and not args.skip_upload:
            results["upload_telegram"] = await bench_upload(tmp / "up", samples, reps_upload, reps_upload_big)
        if not args.skip_network:
            if want("analysis_youtube_cold"):
                results["analysis_youtube_cold"] = await bench_analysis_youtube_cold(tmp / "an_cold", reps_net)
            if want("analysis_youtube_warm"):
                results["analysis_youtube_warm"] = await bench_analysis_youtube_warm(tmp / "an_warm", reps_net)
            if want("analysis_direct"):
                results["analysis_direct"] = await bench_analysis_direct(tmp / "an_direct", reps_net)
            if want("download_youtube"):
                results["download_youtube"] = await bench_download_youtube(tmp / "dl_yt", reps_yt_dl)
            if want("download_direct"):
                results["download_direct_url"] = await bench_download_direct_url(tmp / "dl_direct", reps_net)
            if want("cancel_ytdlp"):
                results["cancel_ytdlp"] = await bench_cancel_ytdlp(tmp / "cancel_yt", reps_cancel_an, reps_cancel_dl)
        results["total_benchmark_s"] = round(time.perf_counter() - started, 1)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        print(f"\nSaved: {args.output}")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
