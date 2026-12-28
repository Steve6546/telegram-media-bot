"""Async subprocess runner with streaming output, timeouts and real cancellation."""
from __future__ import annotations

import asyncio
import inspect
import os
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import psutil

from .errors import JobCancelledError, ProcessOutputLimitError

StdoutHandler = Callable[[str], Awaitable[None] | None]


def _ppid_map() -> dict[int, int]:
    """Fast pid -> ppid snapshot (single OS query, not one call per process)."""
    if os.name == "nt":
        try:
            from psutil._pswindows import ppid_map  # type: ignore[attr-defined]

            return dict(ppid_map())
        except Exception:  # pragma: no cover - fall back to the public API
            pass
    elif os.name == "posix":
        mapping: dict[int, int] = {}
        try:
            entries = os.listdir("/proc")
        except OSError:
            entries = []
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/stat", "rb") as fh:
                    data = fh.read()
                tail = data[data.rfind(b")") + 2:].split()
                mapping[int(entry)] = int(tail[1])
            except (OSError, ValueError, IndexError):
                continue
        if mapping:
            return mapping
    try:
        return {p.pid: p.ppid() for p in psutil.process_iter(["pid"])}
    except psutil.Error:
        return {}


def kill_process_tree(pid: int, *, timeout: float = 3.0) -> None:
    """Terminate a process and all of its descendants, then force-kill survivors.

    Descendants are re-discovered from the full pid->ppid table on every pass,
    not just via a single ``Process.children()`` snapshot. A child can spawn a
    grandchild in the milliseconds between the snapshot and the kill (a Windows
    venv ``python.exe`` is a launcher stub that spawns the real interpreter, for
    example); if that late grandchild survives it keeps inherited pipe handles
    open and the parent's ``wait()`` never completes. On Windows the ppid of an
    orphan still points at its dead parent, so tracking every pid ever seen in
    the tree catches those late spawns too.
    """
    deadline = time.monotonic() + timeout
    tracked: set[int] = {pid}
    while True:
        ppids = _ppid_map()
        changed = True
        while changed:
            changed = False
            for child_pid, parent_pid in ppids.items():
                if parent_pid in tracked and child_pid not in tracked:
                    tracked.add(child_pid)
                    changed = True
        alive: list[psutil.Process] = []
        for candidate in tracked:
            try:
                proc = psutil.Process(candidate)
                if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                    alive.append(proc)
            except psutil.Error:
                continue
        if not alive:
            return
        # Children before the root so the root cannot keep spawning mid-kill.
        ordered = sorted(alive, key=lambda p: p.pid == pid)
        for proc in ordered:
            try:
                proc.terminate()
            except psutil.Error:
                pass
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            break
        _gone, still = psutil.wait_procs(ordered, timeout=min(0.3, remaining))
        for proc in still:
            try:
                proc.kill()
            except psutil.Error:
                pass
        if still:
            psutil.wait_procs(still, timeout=min(0.3, max(0.0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            break


class CancellationToken:
    """Cooperative cancellation flag that also kills registered child processes."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._processes: set[asyncio.subprocess.Process] = set()
        self._kill_tasks: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                return None
        return self._loop

    def register(self, proc: asyncio.subprocess.Process) -> None:
        self._get_loop()
        self._processes.add(proc)
        if self.cancelled:
            self._schedule_kill(proc)

    def unregister(self, proc: asyncio.subprocess.Process) -> None:
        self._processes.discard(proc)

    def _schedule_kill(self, proc: asyncio.subprocess.Process) -> None:
        loop = self._get_loop()
        if loop is None or loop.is_closed():
            return
        if proc.returncode is not None:
            return
        # Keep a strong reference: the event loop only holds weak task references.
        task = loop.create_task(_kill_async(proc))
        self._kill_tasks.add(task)
        task.add_done_callback(self._kill_tasks.discard)

    def cancel(self) -> None:
        if self.cancelled:
            return
        self._event.set()
        for proc in list(self._processes):
            self._schedule_kill(proc)

    async def wait(self) -> None:
        await self._event.wait()

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise JobCancelledError("operation cancelled")


async def _kill_async(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        await asyncio.to_thread(kill_process_tree, proc.pid)
    except Exception:  # pragma: no cover - best effort during cancellation
        pass


@dataclass(slots=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: str
    timed_out: bool = False
    spawn_ms: float = 0.0
    first_output_ms: float | None = None


async def run_streaming_process(
    cmd: list[str],
    *,
    token: CancellationToken | None = None,
    stdout_handler: StdoutHandler | None = None,
    stdout_mode: str = "lines",  # "lines" | "chunks"
    max_stdout_bytes: int = 16 * 1024 * 1024,
    stderr_limit: int = 8192,
    timeout: float | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    trace: Any | None = None,
) -> ProcessResult:
    """Run a child process without buffering its whole output in memory.

    * ``stdout_mode="lines"`` streams lines to ``stdout_handler`` (progress).
    * ``stdout_mode="chunks"`` collects stdout up to ``max_stdout_bytes`` (JSON).
    * ``stderr`` is kept only as a bounded tail for diagnostics.
    * Cancelling the awaiting task or the token kills the full process tree.
    * ``trace`` (optional ``JobTrace``) records spawn duration and time to the
      first output line/byte.
    """
    if token is not None and token.cancelled:
        raise JobCancelledError("operation cancelled before process start")

    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": cwd,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True

    spawn_started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    spawn_ms = (time.monotonic() - spawn_started) * 1000.0
    first_output: dict[str, float | None] = {"ms": None}
    if trace is not None:
        try:
            trace.add("spawn_ms", spawn_ms)
            trace.add("spawn_count", 1)
        except Exception:  # pragma: no cover - telemetry must never break work
            pass
    if token is not None:
        token.register(proc)

    stdout_buffer = bytearray()
    stderr_buffer = bytearray()

    def _note_first_output() -> None:
        if first_output["ms"] is None:
            first_output["ms"] = (time.monotonic() - spawn_started) * 1000.0

    async def _read_stdout_chunks() -> None:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            _note_first_output()
            stdout_buffer.extend(chunk)
            if len(stdout_buffer) > max_stdout_bytes:
                raise ProcessOutputLimitError("child process stdout exceeded the safety limit")

    async def _read_stdout_lines() -> None:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            _note_first_output()
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if stdout_handler is not None:
                result = stdout_handler(text)
                if inspect.isawaitable(result):
                    await result

    async def _read_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            stderr_buffer.extend(chunk)
            # Keep a bounded tail (2x limit before trimming to avoid per-chunk work).
            if len(stderr_buffer) > stderr_limit * 2:
                del stderr_buffer[:-stderr_limit]

    stdout_task = asyncio.create_task(
        _read_stdout_chunks() if stdout_mode == "chunks" else _read_stdout_lines()
    )
    stderr_task = asyncio.create_task(_read_stderr())
    wait_task = asyncio.create_task(proc.wait())

    timed_out = False
    handler_error: BaseException | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout if timeout else None

    async def _kill_and_reap() -> None:
        await _kill_async(proc)
        try:
            await asyncio.wait_for(asyncio.shield(wait_task), timeout=2.0)
        except TimeoutError:
            # On Windows, Process.wait() also waits for the stdout/stderr pipes
            # to close. If a stray descendant still holds an inherited pipe
            # handle, wait() would block forever even though the tree was
            # killed, so stop waiting instead of stalling the caller.
            if not wait_task.done():
                wait_task.cancel()
        except (asyncio.CancelledError, Exception):
            pass

    async def _stop_helpers() -> None:
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

    try:
        if token is not None and token.cancelled:
            await _kill_and_reap()
            raise JobCancelledError("operation cancelled")

        pending: set[asyncio.Task[Any]] = {wait_task, stdout_task}
        while pending:
            remaining = None if deadline is None else max(0.0, deadline - loop.time())
            if remaining is not None and remaining <= 0:
                timed_out = True
                break
            done, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                timed_out = True
                break
            if stdout_task in done:
                exc = stdout_task.exception() if not stdout_task.cancelled() else None
                if exc is not None:
                    handler_error = exc
                    break
                # stdout reached EOF before wait_task finished; keep waiting for exit.
                continue
            if wait_task in done:
                if not stdout_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(stdout_task), timeout=5)
                    except TimeoutError:
                        stdout_task.cancel()
                    except BaseException as exc:  # handler failure during drain
                        handler_error = exc
                break

        if timed_out or handler_error is not None:
            await _kill_and_reap()
        else:
            await wait_task
        await _stop_helpers()
        if handler_error is not None:
            raise handler_error
    except asyncio.CancelledError:
        await asyncio.shield(_kill_and_reap())
        await _stop_helpers()
        raise
    finally:
        if not wait_task.done():
            await _kill_and_reap()
        if token is not None:
            token.unregister(proc)

    if token is not None and token.cancelled:
        raise JobCancelledError("operation cancelled")

    return ProcessResult(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=bytes(stdout_buffer),
        stderr=bytes(stderr_buffer[-stderr_limit:]).decode("utf-8", errors="replace"),
        timed_out=timed_out,
        spawn_ms=spawn_ms,
        first_output_ms=first_output["ms"],
    )
