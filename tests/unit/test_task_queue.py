"""TaskQueue tests: concurrency, backpressure, dedupe, cancellation and cleanup."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from mediabot.errors import ConversionError, DuplicateJobError, QueueFullError, UserConcurrencyError
from mediabot.process import CancellationToken, run_streaming_process
from mediabot.storage import StorageManager
from mediabot.task_queue import Job, JobState, TaskQueue

PY = sys.executable


def _queue(tmp_path: Path, **kwargs) -> tuple[TaskQueue, StorageManager]:
    storage = StorageManager(tmp_path / "work", salt="s", min_free_bytes=0)
    params = dict(max_workers=2, max_queue_size=5, max_active_per_user=1, storage=storage)
    params.update(kwargs)
    q = TaskQueue(**params)
    q.start()
    return q, storage


async def _wait_idle(queue: TaskQueue, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if queue.active_count == 0 and queue.queued_count == 0:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("queue did not become idle")


async def test_success_runner_cleans_workdir(tmp_path) -> None:
    q, storage = _queue(tmp_path)
    jobdir = await storage.prepare_job_dir(1, "aaaaaaaa")
    events: list[str] = []

    async def runner(job: Job, token: CancellationToken) -> None:
        (job.workdir / "out.bin").write_bytes(b"data")  # type: ignore[union-attr]
        events.append("ran")

    job = Job(user_id=1, chat_id=1, kind="convert", dedupe_key="k1", workdir=jobdir, runner=runner)
    q.submit(job)
    await _wait_idle(q)
    assert events == ["ran"]
    assert job.state is JobState.DONE
    assert not jobdir.exists()
    assert q.stats["submitted"] == 1 and q.stats["completed"] == 1
    assert job.started_at and job.finished_at and job.finished_at >= job.started_at
    await q.stop()


async def test_concurrency_limit_backpressure_and_queue_full(tmp_path) -> None:
    q, storage = _queue(tmp_path, max_workers=2, max_queue_size=2, max_active_per_user=1)
    active = 0
    peak = 0
    release = asyncio.Event()
    started = asyncio.Event()

    async def runner(job: Job, token: CancellationToken) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active >= 2:
            started.set()
        try:
            await release.wait()
        finally:
            active -= 1

    jobs = []
    for uid in range(1, 5):
        jd = await storage.prepare_job_dir(uid, f"{uid:08x}")
        job = Job(user_id=uid, chat_id=uid, kind="convert", dedupe_key=f"k{uid}", workdir=jd, runner=runner)
        q.submit(job)
        jobs.append(job)
        await asyncio.sleep(0.05)  # let workers pick up jobs 1 & 2; jobs 3 & 4 fill the queue

    assert q.active_count == 4
    assert q.queued_count == 2
    extra_dir = await storage.prepare_job_dir(5, "00000005")
    extra = Job(user_id=5, chat_id=5, kind="convert", dedupe_key="k5", workdir=extra_dir, runner=runner)
    with pytest.raises(QueueFullError):
        q.submit(extra)
    assert q.stats["rejected_full"] == 1
    await storage.cleanup_job(extra_dir)
    assert active == 2  # never more than max_workers running

    release.set()
    await _wait_idle(q, timeout=10)
    assert peak == 2
    assert all(j.state is JobState.DONE for j in jobs)
    assert q.stats["completed"] == 4
    assert await storage.active_job_dirs() == 0
    await q.stop()


async def test_per_user_limit_and_duplicate_dedupe(tmp_path) -> None:
    q, storage = _queue(tmp_path, max_workers=1, max_active_per_user=1)
    gate = asyncio.Event()

    async def runner(job: Job, token: CancellationToken) -> None:
        await gate.wait()

    d1 = await storage.prepare_job_dir(1, "11111111")
    job1 = Job(user_id=1, chat_id=1, kind="download", dedupe_key="same", workdir=d1, runner=runner)
    q.submit(job1)
    await asyncio.sleep(0.02)
    d2 = await storage.prepare_job_dir(1, "22222222")
    job2 = Job(user_id=1, chat_id=1, kind="download", dedupe_key="other", workdir=d2, runner=runner)
    with pytest.raises(UserConcurrencyError):
        q.submit(job2)
    assert q.stats["rejected_user_busy"] == 1
    await storage.cleanup_job(d2)
    gate.set()
    await _wait_idle(q)
    await q.stop()

    # Duplicate dedupe key for the same user with capacity for 2 active jobs.
    q2, storage2 = _queue(tmp_path / "second", max_workers=2, max_active_per_user=2)
    gate2 = asyncio.Event()

    async def runner2(job: Job, token: CancellationToken) -> None:
        await gate2.wait()

    da = await storage2.prepare_job_dir(1, "aaaaaaaa")
    db = await storage2.prepare_job_dir(1, "bbbbbbbb")
    ja = Job(user_id=1, chat_id=1, kind="download", dedupe_key="dup", workdir=da, runner=runner2)
    jb = Job(user_id=1, chat_id=1, kind="download", dedupe_key="dup", workdir=db, runner=runner2)
    q2.submit(ja)
    with pytest.raises(DuplicateJobError):
        q2.submit(jb)
    assert q2.stats["rejected_duplicate"] == 1
    await storage2.cleanup_job(db)
    gate2.set()
    await _wait_idle(q2)
    await q2.stop()


async def test_cancel_queued_job_notifies_and_cleans(tmp_path) -> None:
    q, storage = _queue(tmp_path, max_workers=1, max_queue_size=5, max_active_per_user=1)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def blocker(job: Job, token: CancellationToken) -> None:
        started.set()
        await gate.wait()

    ran_second = False

    async def second_runner(job: Job, token: CancellationToken) -> None:
        nonlocal ran_second
        ran_second = True

    cancelled: list[str] = []

    async def on_cancel(job: Job) -> None:
        cancelled.append(job.id)

    d1 = await storage.prepare_job_dir(1, "aaaaaaaa")
    j1 = Job(user_id=1, chat_id=1, kind="download", dedupe_key="1", workdir=d1, runner=blocker)
    q.submit(j1)
    await asyncio.wait_for(started.wait(), timeout=2)

    d2 = await storage.prepare_job_dir(2, "bbbbbbbb")
    j2 = Job(user_id=2, chat_id=2, kind="download", dedupe_key="2", workdir=d2, runner=second_runner, on_cancel=on_cancel)
    q.submit(j2)
    assert j2.state is JobState.QUEUED
    assert q.cancel(2, j2.id) is True
    assert q.cancel(2, j2.id) is False
    await asyncio.sleep(0.05)
    assert j2.state is JobState.CANCELLED
    assert cancelled == [j2.id]
    assert not d2.exists()
    gate.set()
    await _wait_idle(q)
    assert ran_second is False
    assert q.stats["cancelled"] == 1
    await q.stop()


async def test_cancel_running_job_kills_process_and_cleans(tmp_path) -> None:
    q, storage = _queue(tmp_path, max_workers=1)
    started = asyncio.Event()
    cancelled_cb: list[str] = []
    pid_file = tmp_path / "pid.txt"
    script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(p.pid))\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )

    async def runner(job: Job, token: CancellationToken) -> None:
        def on_line(line: str) -> None:
            if line == "ready":
                started.set()

        (job.workdir / "partial.tmp").write_bytes(b"partial")  # type: ignore[union-attr]
        await run_streaming_process([PY, "-c", script], token=token, stdout_handler=on_line, timeout=60)

    async def on_cancel(job: Job) -> None:
        cancelled_cb.append(job.id)

    d = await storage.prepare_job_dir(7, "cccccccc")
    job = Job(user_id=7, chat_id=7, kind="download", dedupe_key="x", workdir=d, runner=runner, on_cancel=on_cancel)
    q.submit(job)
    await asyncio.wait_for(started.wait(), timeout=10)
    await asyncio.sleep(0.1)
    child_pid = int(pid_file.read_text())
    t0 = time.perf_counter()
    assert q.cancel(7, job.id) is True
    await _wait_idle(q, timeout=10)
    assert time.perf_counter() - t0 < 8
    assert job.state is JobState.CANCELLED
    assert cancelled_cb == [job.id]
    assert not d.exists()
    import psutil

    try:
        proc = psutil.Process(child_pid)
        assert not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        pass
    await q.stop()


async def test_runner_error_calls_on_error_and_cleans(tmp_path) -> None:
    q, storage = _queue(tmp_path, max_workers=1)
    errors: list[BaseException] = []

    async def runner(job: Job, token: CancellationToken) -> None:
        (job.workdir / "partial").write_bytes(b"x")  # type: ignore[union-attr]
        raise ConversionError("bad input")

    async def on_error(job: Job, exc: BaseException) -> None:
        errors.append(exc)

    d = await storage.prepare_job_dir(9, "dddddddd")
    job = Job(user_id=9, chat_id=9, kind="convert", dedupe_key="e", workdir=d, runner=runner, on_error=on_error)
    q.submit(job)
    await _wait_idle(q)
    assert job.state is JobState.FAILED
    assert isinstance(job.error, ConversionError)
    assert len(errors) == 1
    assert not d.exists()
    assert q.stats["failed"] == 1
    await q.stop()


async def test_stop_cancels_running_and_queued_jobs_and_cleans(tmp_path) -> None:
    q, storage = _queue(tmp_path, max_workers=1, max_queue_size=5, max_active_per_user=1)
    started = asyncio.Event()

    async def runner(job: Job, token: CancellationToken) -> None:
        started.set()
        await asyncio.sleep(60)

    d1 = await storage.prepare_job_dir(1, "aaaaaaaa")
    d2 = await storage.prepare_job_dir(2, "bbbbbbbb")
    j1 = Job(user_id=1, chat_id=1, kind="download", dedupe_key="1", workdir=d1, runner=runner)
    j2 = Job(user_id=2, chat_id=2, kind="download", dedupe_key="2", workdir=d2, runner=runner)
    q.submit(j1)
    await asyncio.wait_for(started.wait(), timeout=5)
    q.submit(j2)
    t0 = time.perf_counter()
    await q.stop()
    assert time.perf_counter() - t0 < 8
    assert j1.state is JobState.CANCELLED
    assert j2.state is JobState.CANCELLED
    assert not d1.exists() and not d2.exists()
    assert q.active_count == 0 and q.queued_count == 0
