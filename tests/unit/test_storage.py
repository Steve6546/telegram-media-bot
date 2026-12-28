"""StorageManager tests: isolation, cleanup, stale janitor and disk checks."""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from mediabot.errors import StorageError
from mediabot.security import hash_user_id
from mediabot.storage import StorageManager


def _manager(tmp_path, **kwargs) -> StorageManager:
    params = dict(salt="test-salt", min_free_bytes=0, stale_age_seconds=100)
    params.update(kwargs)
    return StorageManager(tmp_path / "work", **params)


async def test_job_dirs_are_per_user_and_opaque(tmp_path) -> None:
    sm = _manager(tmp_path)
    d1 = await sm.prepare_job_dir(1001, "aaaaaaaa")
    d2 = await sm.prepare_job_dir(2002, "bbbbbbbb")
    assert d1.is_dir() and d2.is_dir()
    assert d1.parent.name == hash_user_id(1001, "test-salt")
    assert "1001" not in str(d1)
    assert d1.parent != d2.parent
    assert d1.is_relative_to(sm.root) and d2.is_relative_to(sm.root)
    with pytest.raises(ValueError):
        await sm.prepare_job_dir(1001, "../escape")
    with pytest.raises(ValueError):
        await sm.prepare_job_dir(1001, "short")
    with pytest.raises(FileExistsError):
        await sm.prepare_job_dir(1001, "aaaaaaaa")


async def test_cleanup_job_removes_files_and_empty_parent(tmp_path) -> None:
    sm = _manager(tmp_path)
    job = await sm.prepare_job_dir(1, "abcd1234")
    (job / "file.bin").write_bytes(b"x" * 100)
    assert await sm.total_size_bytes() == 100
    assert await sm.active_job_dirs() == 1
    assert await sm.cleanup_job(job) is True
    assert not job.exists()
    assert not job.parent.exists()
    # Cleaning again is harmless; None is accepted.
    assert await sm.cleanup_job(job) is True
    assert await sm.cleanup_job(None) is True


async def test_cleanup_refuses_paths_outside_storage(tmp_path) -> None:
    sm = _manager(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("keep")
    assert await sm.cleanup_job(outside) is False
    assert victim.exists()
    assert await sm.cleanup_job(sm.root) is False
    assert await sm.cleanup_job(sm.root / "users") is False


async def test_cleanup_stale_only_removes_old_directories(tmp_path) -> None:
    sm = _manager(tmp_path, stale_age_seconds=100)
    old = await sm.prepare_job_dir(1, "01d00001")
    (old / "f").write_bytes(b"old")
    fresh = await sm.prepare_job_dir(2, "0e000002")
    (fresh / "f").write_bytes(b"new")
    past = time.time() - 500
    os.utime(old, (past, past))
    os.utime(old / "f", (past, past))
    removed = await sm.cleanup_stale()
    assert removed == 1
    assert not old.exists()
    assert fresh.exists()
    # max_age_seconds=0 removes everything (used on shutdown).
    removed2 = await sm.cleanup_stale(max_age_seconds=0)
    assert removed2 == 1
    assert not fresh.exists()
    assert await sm.active_job_dirs() == 0


async def test_free_space_checks(tmp_path) -> None:
    sm = _manager(tmp_path, min_free_bytes=0)
    await sm.ensure_free_space(0)
    sm_tight = _manager(tmp_path / "tight", min_free_bytes=10**18)
    with pytest.raises(StorageError):
        await sm_tight.ensure_free_space(0)
    sm_normal = _manager(tmp_path / "normal", min_free_bytes=0)
    with pytest.raises(StorageError):
        await sm_normal.ensure_free_space(10**18)


async def test_janitor_removes_stale_dirs_until_stopped(tmp_path) -> None:
    sm = _manager(tmp_path, stale_age_seconds=1)
    job = await sm.prepare_job_dir(5, "deadbeef")
    (job / "x").write_bytes(b"x")
    past = time.time() - 10
    os.utime(job, (past, past))
    os.utime(job / "x", (past, past))
    stop = asyncio.Event()
    task = asyncio.create_task(sm.janitor(stop, 0.05))
    await asyncio.sleep(0.25)
    assert not job.exists()
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert task.done()
