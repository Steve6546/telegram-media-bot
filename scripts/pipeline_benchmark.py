"""Controlled aiogram menu latency and loopback HTTP transfer benchmark.

Run from the checkout with the dev environment. No token or public traffic.
"""
import argparse
import asyncio
import json
import platform
import sys
import tempfile
import threading
import time
from pathlib import Path
from statistics import median
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--source-root", type=Path, default=ROOT, help="Checkout whose source is measured")
parser.add_argument("--output", type=Path, help="Write machine-readable results")
args = parser.parse_args()
sys.path[:0] = [str(args.source_root.resolve() / "src"), str(ROOT)]

from mediabot.ffmpeg import detect_capabilities  # noqa: E402
from mediabot.process import CancellationToken  # noqa: E402
from mediabot.storage import StorageManager  # noqa: E402
from mediabot.task_queue import Job, TaskQueue  # noqa: E402
from mediabot.telemetry import JobTrace  # noqa: E402
from tests.integration.test_direct_downloader import (  # noqa: E402
    AllowAllGuard, DirectServer, _downloader, _noop,
)
from tests.integration.test_sprint3_regressions import _fake_info  # noqa: E402
from tests.support import feed_text, open_test_app  # noqa: E402


async def menus(root: Path) -> dict[str, float | list[float]]:
    durations = []
    async with open_test_app(root, await detect_capabilities()) as app:
        request = app.session.make_request

        async def transport(bot, method, timeout=None):
            if type(method).__name__ == "SendMessage":
                await asyncio.sleep(0.080)
            return await request(bot, method, timeout)

        async def extract(url, **kwargs):
            await asyncio.sleep(0.120)
            return _fake_info(url)

        with patch.object(app.session, "make_request", transport), patch.object(
            app.services.downloads, "analyze_url", extract
        ):
            for i in range(11):
                start = time.perf_counter()
                await feed_text(app, "https://example.com/video", user_id=1000 + i)
                durations.append((time.perf_counter() - start) * 1000)
                edits = app.session.methods("EditMessageText")
                assert len(edits) == i + 1 and edits[-1].reply_markup
    return {"median_ms": round(median(durations), 2), "samples_ms": durations,
            "simulated_ack_ms": 80, "simulated_extraction_ms": 120}


async def transfers(root: Path, concurrency: int, *, edit_ms: int = 0) -> dict[str, float | list[float]]:
    data = bytes(range(256)) * 65536
    server = DirectServer(data, b"")
    client = _downloader(root)
    elapsed, cpu, first = [], [], []

    async def edit(update) -> None:
        await asyncio.sleep(edit_ms / 1000)

    async def download(index: int) -> Path:
        trace = JobTrace(job_id=str(index), user_key="bench", kind="download", sample_resources=False)
        with trace.stage("download"):
            path = await client.download(
                server.base_url + "/video.mp4", root / str(index), guard=AllowAllGuard(),
                max_bytes=len(data), token=CancellationToken(), progress_cb=edit if edit_ms else _noop,
                trace=trace,
            )
        trace.close()
        first.append(trace.metrics(outcome="completed")["ttfb_ms"])
        return path

    await server.start()
    try:
        # Restrict the normalization override to the test fixture's exact URL.
        def local_only(url: str) -> str:
            if url != server.base_url + "/video.mp4":
                raise ValueError("unexpected benchmark URL")
            return url

        with patch("mediabot.direct.normalize_url", local_only):
            for _ in range(9):
                start, process = time.perf_counter(), time.process_time()
                paths = await asyncio.gather(*(download(i) for i in range(concurrency)))
                elapsed.append(time.perf_counter() - start)
                cpu.append(time.process_time() - process)
                assert all(path.read_bytes() == data for path in paths)
    finally:
        await server.stop()
    rate = concurrency * len(data) / median(elapsed) / 1e6
    return {"MB_s": round(rate, 2), "Mbps": round(rate * 8, 2),
            "ttfb_ms": median(first), "cpu_ms": round(median(cpu) * 1000, 2),
            "samples_seconds": elapsed, "payload_bytes_per_job": len(data)}


async def queued_resources(root: Path) -> dict[str, int]:
    storage = StorageManager(root / "queued", salt="benchmark", min_free_bytes=0)
    queue = TaskQueue(max_workers=1, max_queue_size=20, max_active_per_user=1, storage=storage)
    queue.start()
    before = threading.active_count()

    async def runner(job, token):
        raise AssertionError("queued benchmark jobs must not run")

    jobs = []
    try:
        for index in range(20):
            jobs.append(queue.submit(Job(index, index, "benchmark", str(index), runner)))
        added = threading.active_count() - before
    finally:
        await queue.stop()
        # Also release samplers in the original implementation after observing it.
        for job in jobs:
            if job.trace is not None:
                job.trace.close()
    return {"queued_jobs": 20, "added_sampler_threads": added}


async def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        results = {"python": sys.version, "platform": platform.platform(),
                   "logical_cpus": psutil.cpu_count(), "menu": await menus(root), "transfers": {}}
        for count in (1, 2, 4):
            results["transfers"][str(count)] = await transfers(root, count)
        results["one_with_80ms_edit"] = await transfers(root, 1, edit_ms=80)
        results["queue"] = await queued_resources(root)
        stats = psutil.Process().memory_info()
        results["process_peak_working_set_bytes"] = getattr(stats, "peak_wset", None)
        document = json.dumps(results, indent=2)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(document + "\n", encoding="utf-8")
        print(document)


if __name__ == "__main__":
    asyncio.run(main())
