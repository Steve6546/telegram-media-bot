"""Subprocess runner tests: streaming, bounded output, timeouts, real cancellation."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from mediabot.errors import JobCancelledError, ProcessOutputLimitError
from mediabot.process import CancellationToken, kill_process_tree, run_streaming_process

PY = sys.executable


def _alive(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def test_streaming_chunks_and_lines() -> None:
    res = await run_streaming_process(
        [PY, "-c", "print('hello'); print('world')"], stdout_mode="chunks", timeout=10
    )
    assert res.returncode == 0
    assert res.stdout.decode().splitlines() == ["hello", "world"]

    lines: list[str] = []

    async def handler(line: str) -> None:
        await asyncio.sleep(0)
        lines.append(line)

    res2 = await run_streaming_process(
        [PY, "-c", "print('سطر عربي'); print('line2')"],
        stdout_handler=handler,
        stdout_mode="lines",
        timeout=10,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert res2.returncode == 0
    assert lines == ["سطر عربي", "line2"]


async def test_stderr_is_bounded() -> None:
    res = await run_streaming_process(
        [PY, "-c", "import sys; sys.stderr.write('E' * 50000); sys.exit(3)"],
        stdout_mode="chunks",
        stderr_limit=1024,
        timeout=10,
    )
    assert res.returncode == 3
    assert len(res.stderr) <= 2048
    assert set(res.stderr) <= {"E"}


async def test_timeout_kills_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    # -S keeps interpreter startup fast and deterministic on cold Windows CI.
    script = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.perf_counter()
    res = await run_streaming_process([PY, "-S", "-c", script], stdout_mode="chunks", timeout=3.0)
    elapsed = time.perf_counter() - started
    assert res.timed_out is True
    assert elapsed < 8.0
    await asyncio.sleep(0.3)
    assert pid_file.exists(), "grandchild pid file was not written before the timeout"
    assert not _alive(int(pid_file.read_text()))


async def test_cancel_token_kills_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "child2.pid"
    script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(p.pid))\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    token = CancellationToken()
    ready = asyncio.Event()

    def on_line(line: str) -> None:
        if line == "ready":
            ready.set()

    task = asyncio.create_task(
        run_streaming_process([PY, "-c", script], token=token, stdout_handler=on_line, timeout=60)
    )
    await asyncio.wait_for(ready.wait(), timeout=10)
    started = time.perf_counter()
    token.cancel()
    with pytest.raises(JobCancelledError):
        await asyncio.wait_for(task, timeout=8)
    assert time.perf_counter() - started < 6
    await asyncio.sleep(0.3)
    assert not _alive(int(pid_file.read_text()))


async def test_task_cancel_kills_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "child3.pid"
    script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(p.pid))\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    ready = asyncio.Event()

    def on_line(line: str) -> None:
        if line == "ready":
            ready.set()

    task = asyncio.create_task(
        run_streaming_process([PY, "-c", script], stdout_handler=on_line, timeout=60)
    )
    await asyncio.wait_for(ready.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=8)
    await asyncio.sleep(0.3)
    assert not _alive(int(pid_file.read_text()))


async def test_stdout_limit_kills_process() -> None:
    started = time.perf_counter()
    with pytest.raises(ProcessOutputLimitError):
        await run_streaming_process(
            [PY, "-c", "import sys\nwhile True: sys.stdout.write('x' * 4096); sys.stdout.flush()"],
            stdout_mode="chunks",
            max_stdout_bytes=4096,
            timeout=20,
        )
    assert time.perf_counter() - started < 8


async def test_stdout_handler_exception_kills_process() -> None:
    async def bad_handler(line: str) -> None:
        raise RuntimeError("handler failed")

    with pytest.raises(RuntimeError, match="handler failed"):
        await run_streaming_process(
            [PY, "-c", "import time; print('x', flush=True); time.sleep(30)"],
            stdout_handler=bad_handler,
            stdout_mode="lines",
            timeout=20,
        )


async def test_pre_cancelled_token_never_starts_process() -> None:
    token = CancellationToken()
    token.cancel()
    with pytest.raises(JobCancelledError):
        await run_streaming_process([PY, "-c", "print('should not run')"], token=token, timeout=5)


async def test_nonexistent_binary_raises() -> None:
    with pytest.raises(FileNotFoundError):
        await run_streaming_process(["definitely-not-a-real-binary-xyz"], timeout=5)


def test_kill_process_tree_catches_grandchild_spawned_just_before_kill(tmp_path: Path) -> None:
    """A grandchild spawned right before the kill must die too (no orphan)."""
    for i in range(3):
        pid_file = tmp_path / f"grandchild_{i}.pid"
        script = (
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open(r'{pid_file}', 'w').write(str(p.pid))\n"
            "print('ready', flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen([PY, "-c", script], stdout=subprocess.PIPE, text=True)
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        grandchild = int(pid_file.read_text())
        kill_process_tree(proc.pid)
        # psutil may reap the child first, in which case Popen reports 0 on
        # POSIX; what matters is that the process is really gone.
        proc.wait(timeout=3)
        assert not _alive(proc.pid)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and _alive(grandchild):
            time.sleep(0.05)
        assert not _alive(grandchild), "grandchild survived kill_process_tree"
