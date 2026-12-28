"""Bounded async task queue with lifecycle states, per-user limits and cancellation.

Lifecycle: CREATED -> QUEUED -> RUNNING -> (ANALYZING | DOWNLOADING |
PROCESSING | UPLOADING) -> COMPLETED, or CANCELLED / FAILED / EXPIRED.

Two kinds of jobs share the same registry and cancellation path:

* Worker jobs (``submit``) run downloads/conversions on the bounded worker pool.
* Inline jobs (``run_inline``) run lightweight long operations (URL analysis,
  receiving a Telegram upload) inside the caller's task. They are tracked and
  cancellable exactly like worker jobs, but do not occupy a worker slot.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .errors import (
    DuplicateJobError,
    JobCancelledError,
    QueueFullError,
    UserConcurrencyError,
    safe_detail,
)
from .process import CancellationToken
from .storage import StorageManager
from .telemetry import JobTrace, make_user_key

logger = logging.getLogger(__name__)

JobRunner = Callable[["Job", CancellationToken], Awaitable[None]]
ErrorCallback = Callable[["Job", BaseException], Awaitable[None]]
CancelCallback = Callable[["Job"], Awaitable[None]]


class JobState(str, Enum):
    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    ANALYZING = "analyzing"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    DONE = "completed"  # backwards-compatible alias
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


ACTIVE_STATES = frozenset(
    {
        JobState.CREATED,
        JobState.QUEUED,
        JobState.RUNNING,
        JobState.ANALYZING,
        JobState.DOWNLOADING,
        JobState.PROCESSING,
        JobState.UPLOADING,
    }
)
FINAL_STATES = frozenset(
    {JobState.COMPLETED, JobState.CANCELLED, JobState.FAILED, JobState.EXPIRED}
)


@dataclass(eq=False)
class Job:
    user_id: int
    chat_id: int
    kind: str
    dedupe_key: str
    runner: JobRunner
    on_error: ErrorCallback | None = None
    on_cancel: CancelCallback | None = None
    workdir: Path | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    state: JobState = JobState.CREATED
    token: CancellationToken = field(default_factory=CancellationToken)
    created_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    finished_at: float | None = None
    error: BaseException | None = None
    task: asyncio.Task[None] | None = None
    cancel_notified: bool = False
    inline: bool = False
    # Set by the runner right after Telegram confirms delivery. A cancel that
    # races with a confirmed delivery must not report a false "cancelled".
    delivered: bool = False
    trace: JobTrace | None = None
    # Monotonic time the triggering Telegram update was received (optional).
    received_at: float | None = None

    @property
    def is_active(self) -> bool:
        return self.state in ACTIVE_STATES

    def set_stage(self, state: JobState) -> None:
        """Move an active job to a finer-grained lifecycle stage."""
        if self.state in ACTIVE_STATES and self.state is not JobState.CANCELLED:
            self.state = state


class TaskQueue:
    """Fixed worker pool consuming a bounded FIFO queue.

    * ``max_queue_size`` provides backpressure (new jobs are rejected when full).
    * ``max_active_per_user`` prevents one user from monopolising the workers.
    * ``dedupe_key`` prevents the same user from queueing the same work twice.
    * Cancelling a job kills its subprocesses and removes its temp directory.
    * Workers pause before starting new jobs when available RAM is critically
      low (``min_available_memory_bytes`` / ``available_memory``).
    """

    def __init__(
        self,
        *,
        max_workers: int,
        max_queue_size: int,
        max_active_per_user: int,
        storage: StorageManager,
        available_memory: Callable[[], int] | None = None,
        min_available_memory_bytes: int = 0,
    ) -> None:
        self.max_workers = max_workers
        self.max_queue_size = max_queue_size
        self.max_active_per_user = max_active_per_user
        self.storage = storage
        self._available_memory = available_memory
        self.min_available_memory_bytes = max(0, int(min_available_memory_bytes))
        self._queue: asyncio.Queue[Job | None] = asyncio.Queue(maxsize=max_queue_size)
        self._workers: list[asyncio.Task[None]] = []
        self._active_by_user: dict[int, dict[str, Job]] = defaultdict(dict)
        self._active_by_dedupe: dict[str, Job] = {}
        self._active_by_id: dict[str, Job] = {}
        self._recent_by_user: dict[int, Job] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._started = False
        self._gate_warned = False
        self.stats: dict[str, int] = {
            "submitted": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "rejected_full": 0,
            "rejected_user_busy": 0,
            "rejected_duplicate": 0,
            "inline": 0,
            "inline_completed": 0,
            "inline_failed": 0,
            "inline_cancelled": 0,
            "resource_gated": 0,
        }

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stopping = False
        self._workers = [
            asyncio.create_task(self._worker_loop(), name=f"mediabot-worker-{i}")
            for i in range(self.max_workers)
        ]

    @property
    def active_count(self) -> int:
        return len(self._active_by_id)

    @property
    def queued_count(self) -> int:
        return self._queue.qsize()

    def active_for_user(self, user_id: int) -> list[Job]:
        return list(self._active_by_user.get(user_id, {}).values())

    def last_job_for_user(self, user_id: int) -> Job | None:
        """Most recently finished job for this user (bounded retention)."""
        return self._recent_by_user.get(user_id)

    def _trace_for(self, job: Job) -> JobTrace:
        if job.trace is None:
            job.trace = JobTrace(
                job_id=job.id,
                user_key=make_user_key(job.user_id, self.storage.salt),
                kind=job.kind,
            )
            if job.received_at is not None:
                job.trace.marks["received_at"] = job.received_at
        return job.trace

    def _remember_finished(self, job: Job) -> None:
        self._recent_by_user.pop(job.user_id, None)
        self._recent_by_user[job.user_id] = job
        if len(self._recent_by_user) > 500:
            oldest = next(iter(self._recent_by_user))
            self._recent_by_user.pop(oldest, None)

    def _release(self, job: Job) -> None:
        user_jobs = self._active_by_user.get(job.user_id)
        if user_jobs is not None:
            user_jobs.pop(job.id, None)
            if not user_jobs:
                self._active_by_user.pop(job.user_id, None)
        if self._active_by_dedupe.get(job.dedupe_key) is job:
            self._active_by_dedupe.pop(job.dedupe_key, None)
        self._active_by_id.pop(job.id, None)

    def _check_duplicate(self, job: Job) -> None:
        if job.dedupe_key in self._active_by_dedupe:
            self.stats["rejected_duplicate"] += 1
            raise DuplicateJobError("identical job is already active")

    def _register(self, job: Job) -> None:
        self._active_by_user[job.user_id][job.id] = job
        self._active_by_dedupe[job.dedupe_key] = job
        self._active_by_id[job.id] = job
        trace = self._trace_for(job)
        if job.state == JobState.QUEUED:
            trace.mark("queued_at")

    def submit(self, job: Job) -> Job:
        if self._stopping:
            raise QueueFullError("queue is shutting down")
        if len(self._active_by_user.get(job.user_id, {})) >= self.max_active_per_user:
            self.stats["rejected_user_busy"] += 1
            raise UserConcurrencyError("user already has an active job")
        self._check_duplicate(job)
        if self._queue.full():
            self.stats["rejected_full"] += 1
            raise QueueFullError("queue is full")

        job.state = JobState.QUEUED
        self._register(job)
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            self._release(job)
            self.stats["rejected_full"] += 1
            raise QueueFullError("queue is full") from None
        self.stats["submitted"] += 1
        return job

    async def run_inline(self, job: Job) -> None:
        """Run a tracked job inside the caller's task (no worker slot used).

        Raises only for registration errors (shutting down / duplicate); the
        runner's own errors and cancellation are handled and reported through
        ``on_error`` / ``on_cancel``.
        """
        if self._stopping:
            raise QueueFullError("queue is shutting down")
        self._check_duplicate(job)
        job.inline = True
        job.state = JobState.RUNNING
        self._register(job)
        self.stats["inline"] += 1
        job.task = asyncio.current_task()
        await self._execute(job)

    def _spawn_background(self, coro) -> None:
        """Schedule a callback task and keep a strong reference until it finishes."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _notify_cancel(self, job: Job) -> None:
        if job.cancel_notified:
            return
        job.cancel_notified = True
        if job.on_cancel is None:
            return
        try:
            await job.on_cancel(job)
        except Exception:
            logger.exception("cancel callback failed for job %s", job.id)

    async def _finalize_queued_cancel(self, job: Job) -> None:
        """Clean a cancelled-before-start job's directory, then notify the user."""
        if job.workdir is not None:
            try:
                await self.storage.cleanup_job(job.workdir)
            except Exception:
                logger.exception("cleanup failed for cancelled queued job %s", job.id)
        await self._notify_cancel(job)

    def cancel(self, user_id: int, job_id: str) -> bool:
        job = self._active_by_user.get(user_id, {}).get(job_id)
        if job is None:
            return False
        if job.state == JobState.QUEUED:
            job.state = JobState.CANCELLED
            job.token.cancel()
            job.finished_at = time.monotonic()
            self.stats["cancelled"] += 1
            self._remember_finished(job)
            self._release(job)
            self._spawn_background(self._finalize_queued_cancel(job))
            return True
        # Active job: cancel the token (kills yt-dlp/ffmpeg immediately). Worker
        # jobs also get their task cancelled; inline jobs finish cooperatively
        # when their subprocess dies so the caller's task is not disturbed.
        job.token.cancel()
        if not job.inline and job.task is not None and not job.task.done():
            job.task.cancel()
        return True

    def cancel_user_jobs(self, user_id: int) -> int:
        jobs = list(self._active_by_user.get(user_id, {}).values())
        cancelled = 0
        for job in jobs:
            if self.cancel(user_id, job.id):
                cancelled += 1
        return cancelled

    def cancel_inline_jobs(self, user_id: int, kind: str | None = None) -> int:
        """Cancel active inline jobs of a user (optionally filtered by kind)."""
        cancelled = 0
        for job in list(self._active_by_user.get(user_id, {}).values()):
            if not job.inline:
                continue
            if kind is not None and job.kind != kind:
                continue
            if self.cancel(user_id, job.id):
                cancelled += 1
        return cancelled

    async def _execute(self, job: Job) -> None:
        if job.state is not JobState.RUNNING:
            job.state = JobState.RUNNING
        job.started_at = time.monotonic()
        if job.trace is not None:
            job.trace.mark("worker_started_at")
        outcome = "completed"
        reason = "-"
        detail = ""
        try:
            await job.runner(job, job.token)
            if job.token.cancelled and not job.delivered:
                raise JobCancelledError("job cancelled")
            job.state = JobState.COMPLETED
            self.stats["inline_completed" if job.inline else "completed"] += 1
        except (asyncio.CancelledError, JobCancelledError):
            job.token.cancel()
            if job.delivered:
                # Cancel raced with a delivery Telegram already confirmed:
                # report the real outcome (completed), never a false cancel.
                job.state = JobState.COMPLETED
                self.stats["inline_completed" if job.inline else "completed"] += 1
                outcome = "completed"
            else:
                job.state = JobState.CANCELLED
                self.stats["inline_cancelled" if job.inline else "cancelled"] += 1
                outcome = "cancelled"
                await asyncio.shield(self._notify_cancel(job))
        except Exception as exc:  # noqa: BLE001 - all failures are reported to the user
            job.error = exc
            job.state = JobState.FAILED
            self.stats["inline_failed" if job.inline else "failed"] += 1
            outcome = "failed"
            reason_parts = [type(exc).__name__, getattr(exc, "user_key", None) or "generic"]
            http_status = getattr(exc, "http_status", None)
            if http_status:
                reason_parts.append(f"http_{http_status}")
            exit_code = getattr(exc, "exit_code", None)
            if exit_code is not None:
                reason_parts.append(f"exit_{exit_code}")
            reason = ":".join(reason_parts)
            # Sanitized one-line reason (URLs/tokens stripped) so failures like
            # transient platform blocks are diagnosable from the log.
            detail = safe_detail(getattr(exc, "detail", "") or str(exc))
            logger.warning(
                "job %s (%s) failed: %s (user_key=%s) detail=%s",
                job.id, job.kind, type(exc).__name__, getattr(exc, "user_key", "generic"),
                detail or "-",
            )
            if job.on_error is not None:
                try:
                    await job.on_error(job, exc)
                except Exception:
                    logger.exception("error callback failed for job %s", job.id)
        finally:
            job.finished_at = time.monotonic()
            if job.workdir is not None:
                cleanup_started = time.monotonic()
                try:
                    await asyncio.shield(self.storage.cleanup_job(job.workdir))
                except Exception:
                    logger.exception("cleanup failed for job %s", job.id)
                if job.trace is not None:
                    job.trace.add("cleanup_ms", (time.monotonic() - cleanup_started) * 1000.0)
            self._remember_finished(job)
            self._release(job)
            if job.trace is not None:
                try:
                    job.trace.log_summary(outcome=outcome, reason=reason, detail=detail)
                except Exception:  # pragma: no cover - telemetry must never break jobs
                    logger.debug("telemetry summary failed for job %s", job.id, exc_info=True)

    async def _wait_for_resources(self) -> None:
        """Pause new work when available RAM is below the configured floor."""
        if self.min_available_memory_bytes <= 0 or self._available_memory is None:
            return
        while not self._stopping:
            try:
                available = int(self._available_memory())
            except Exception:  # pragma: no cover - monitoring must never block work
                return
            if available >= self.min_available_memory_bytes:
                if self._gate_warned:
                    self._gate_warned = False
                    logger.info("resource gate released: available memory is back to normal")
                return
            self.stats["resource_gated"] += 1
            if not self._gate_warned:
                self._gate_warned = True
                logger.warning(
                    "resource gate: available memory %dMB < %dMB; delaying new jobs",
                    available // (1024 * 1024), self.min_available_memory_bytes // (1024 * 1024),
                )
            await asyncio.sleep(1.0)

    async def _worker_loop(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                if job is None:
                    return
                if job.state == JobState.CANCELLED or self._stopping:
                    if job.state != JobState.CANCELLED:
                        job.state = JobState.CANCELLED
                        job.token.cancel()
                        job.finished_at = time.monotonic()
                        self.stats["cancelled"] += 1
                        self._remember_finished(job)
                        self._release(job)
                        self._spawn_background(self._finalize_queued_cancel(job))
                    continue
                await self._wait_for_resources()
                if job.state == JobState.CANCELLED or self._stopping:
                    continue
                job.task = asyncio.create_task(self._execute(job), name=f"mediabot-job-{job.id}")
                try:
                    await job.task
                except asyncio.CancelledError:
                    if not job.task.done():
                        job.task.cancel()
                    raise
            finally:
                self._queue.task_done()

    async def stop(self, *, timeout: float = 10.0) -> None:
        """Cancel all work, clean temporary files and stop workers gracefully."""
        if not self._started:
            return
        self._stopping = True
        # Cancel running jobs and queued jobs that are still registered.
        for job in list(self._active_by_id.values()):
            if job.state in ACTIVE_STATES and job.state is not JobState.QUEUED:
                job.token.cancel()
                if not job.inline and job.task is not None and not job.task.done():
                    job.task.cancel()
            elif job.state == JobState.QUEUED:
                job.state = JobState.CANCELLED
                job.token.cancel()
                job.finished_at = time.monotonic()
                self.stats["cancelled"] += 1
                self._remember_finished(job)
                self._release(job)
                self._spawn_background(self._finalize_queued_cancel(job))

        # Drain anything left in the queue so sentinels can be enqueued.
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                if isinstance(item, Job) and item.state == JobState.QUEUED:
                    item.state = JobState.CANCELLED
                    item.token.cancel()
                    item.finished_at = time.monotonic()
                    self.stats["cancelled"] += 1
                    self._remember_finished(item)
                    self._release(item)
                    self._spawn_background(self._finalize_queued_cancel(item))
            finally:
                self._queue.task_done()

        for _ in self._workers:
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:  # pragma: no cover - queue was just drained
                pass
        if self._workers:
            done, pending = await asyncio.wait(self._workers, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        self._workers.clear()
        self._started = False
