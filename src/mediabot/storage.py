"""Temporary storage with per-user isolation, disk checks and automatic cleanup."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from pathlib import Path

from .errors import StorageError
from .security import hash_user_id, safe_join

logger = logging.getLogger(__name__)

_JOB_ID_RE = re.compile(r"^[a-f0-9]{8,32}$")


class StorageManager:
    """Owns ``<storage_dir>/work/users/<user-hash>/<job-id>/`` directories.

    Every job gets a fresh directory and the whole directory is removed in a
    ``finally`` block by the task queue, even after errors or cancellation.
    A periodic janitor removes leftovers from crashes.
    """

    def __init__(
        self,
        root: Path,
        *,
        salt: str,
        min_free_bytes: int = 0,
        stale_age_seconds: int = 7200,
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.salt = salt
        self.min_free_bytes = min_free_bytes
        self.stale_age_seconds = stale_age_seconds

    def user_root(self, user_id: int) -> Path:
        return safe_join(self.root, "users", hash_user_id(user_id, self.salt))

    def create_job_dir(self, user_id: int, job_id: str) -> Path:
        if not _JOB_ID_RE.fullmatch(job_id):
            raise ValueError("invalid job id")
        user_dir = self.user_root(user_id)
        job_dir = safe_join(user_dir, job_id)
        job_dir.mkdir(parents=True, exist_ok=False)
        return job_dir

    async def prepare_job_dir(self, user_id: int, job_id: str) -> Path:
        return await asyncio.to_thread(self.create_job_dir, user_id, job_id)

    def _is_managed_path(self, path: Path) -> bool:
        resolved = Path(path).resolve()
        users_root = (self.root / "users").resolve()
        return resolved != users_root and users_root in resolved.parents

    async def cleanup_job(self, path: Path | None) -> bool:
        """Delete a job directory. Returns True if it no longer exists."""
        if path is None:
            return True
        if not self._is_managed_path(Path(path)):
            logger.error("refusing to clean a path outside the managed storage root")
            return False

        def _remove() -> bool:
            target = Path(path)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            # Remove empty per-user directory, ignore failures.
            try:
                target.parent.rmdir()
            except OSError:
                pass
            return not target.exists()

        return await asyncio.to_thread(_remove)

    async def ensure_free_space(self, required_bytes: int = 0) -> None:
        usage = await asyncio.to_thread(shutil.disk_usage, self.root)
        if usage.free - max(0, required_bytes) < self.min_free_bytes:
            raise StorageError("insufficient free disk space")

    async def cleanup_stale(self, max_age_seconds: int | None = None) -> int:
        """Remove job directories older than the configured age (crash leftovers)."""
        age = self.stale_age_seconds if max_age_seconds is None else max_age_seconds
        cutoff = time.time() - age

        def _scan_and_remove() -> int:
            removed = 0
            users_root = self.root / "users"
            if not users_root.exists():
                return 0
            for user_dir in list(users_root.iterdir()):
                if not user_dir.is_dir():
                    continue
                try:
                    entries = list(user_dir.iterdir())
                except OSError:
                    continue
                for entry in entries:
                    try:
                        if not entry.is_dir():
                            continue
                        if entry.stat().st_mtime < cutoff:
                            shutil.rmtree(entry, ignore_errors=True)
                            if not entry.exists():
                                removed += 1
                    except OSError:
                        logger.warning("could not inspect or remove stale job directory")
                try:
                    user_dir.rmdir()
                except OSError:
                    pass
            return removed

        removed = await asyncio.to_thread(_scan_and_remove)
        if removed:
            logger.info("stale storage cleanup removed %d job directories", removed)
        return removed

    async def janitor(self, stop_event: asyncio.Event, interval_seconds: int) -> None:
        """Background task: periodic stale-directory cleanup until stopped."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
            except TimeoutError:
                try:
                    await self.cleanup_stale()
                except Exception:  # pragma: no cover - defensive background task
                    logger.exception("storage janitor iteration failed")

    async def total_size_bytes(self) -> int:
        def _measure() -> int:
            total = 0
            if not self.root.exists():
                return 0
            for item in self.root.rglob("*"):
                try:
                    if item.is_file():
                        total += item.stat().st_size
                except OSError:
                    continue
            return total

        return await asyncio.to_thread(_measure)

    async def active_job_dirs(self) -> int:
        def _count() -> int:
            users_root = self.root / "users"
            if not users_root.exists():
                return 0
            return sum(1 for p in users_root.glob("*/*") if p.is_dir())

        return await asyncio.to_thread(_count)
