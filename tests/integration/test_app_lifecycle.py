"""Application lifecycle tests: crash leftovers, startup/shutdown cleanup."""
from __future__ import annotations

import asyncio

from mediabot.app import _startup, _shutdown

from tests.support import open_test_app


async def test_startup_removes_leftover_job_directories_immediately(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps) as app:
        # Simulate a job directory left behind by a killed process.
        leftover = await app.services.storage.prepare_job_dir(1001, "deadbeef")
        (leftover / "partial.mp4").write_bytes(b"x" * 1024)
        assert await app.services.storage.active_job_dirs() == 1

        stop_event, maintenance = await _startup(app.services)
        try:
            assert not leftover.exists()
            assert await app.services.storage.active_job_dirs() == 0
            assert await app.services.storage.total_size_bytes() == 0
            assert app.services.queue.stats["submitted"] == 0
        finally:
            await _shutdown(app.services, stop_event, maintenance)
        assert maintenance.done()
