"""Automatic yt-dlp updater.

Platforms (YouTube above all) change their internals frequently and yt-dlp
ships fixes every few weeks. The bot checks PyPI for the newest yt-dlp release
on a schedule and installs it in the background while no job is running. The
next yt-dlp subprocess picks up the new version automatically, so no restart
is required.

Design notes:
* The check is a single JSON GET to pypi.org (no GitHub rate limits, no token).
* Installation uses ``python -m pip install --upgrade yt-dlp==<version>`` with a
  hard timeout; failures are logged (sanitized) and never interrupt the bot.
* Only one update runs at a time and only while the task queue is idle.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
import sysconfig
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .config import Settings
from .errors import safe_detail
from .process import run_streaming_process

logger = logging.getLogger(__name__)

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"


def parse_version(value: str | None) -> tuple[int, ...]:
    """Parse a yt-dlp version like ``2026.12.12`` into comparable integers."""
    if not value:
        return ()
    parts: list[int] = []
    for piece in str(value).strip().split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def is_newer(candidate: str | None, current: str | None) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    if not a or not b:
        return False
    return a > b


def js_runtime_available() -> bool:
    """True when yt-dlp can find Deno (next to this Python, or on PATH)."""
    name = "deno.exe" if sys.platform == "win32" else "deno"
    return (Path(sysconfig.get_path("scripts")) / name).is_file() or shutil.which("deno") is not None


def _fetch_latest_sync(timeout: float) -> str | None:
    req = urllib.request.Request(
        PYPI_URL,
        headers={"Accept": "application/json", "User-Agent": "mediabot-updater/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    version = (data.get("info") or {}).get("version")
    return str(version) if version else None


class YtDlpUpdater:
    """Checks PyPI and upgrades yt-dlp in place when a newer release exists."""

    def __init__(self, settings: Settings, *, is_idle: Callable[[], bool] | None = None) -> None:
        self.settings = settings
        self._is_idle = is_idle or (lambda: True)
        self.interval_seconds = max(0, int(settings.ytdlp_update_interval_hours)) * 3600
        self.last_check_at: float | None = None
        self.last_result: str = "never"
        self.current_version: str | None = None
        self.latest_version: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.settings.ytdlp_auto_update) and self.interval_seconds > 0

    async def read_current_version(self) -> str | None:
        """Installed yt-dlp version from package metadata (no subprocess).

        A custom ``YTDLP_BIN`` is probed through its own CLI so the updater
        reports the version of the binary that actually runs.
        """
        if not self.settings.ytdlp_bin:
            try:
                from importlib.metadata import version as _dist_version

                return _dist_version("yt-dlp")
            except Exception:  # noqa: BLE001 - fall back to the CLI if metadata is missing
                pass
        try:
            res = await run_streaming_process(
                [*self.settings.ytdlp_command, "--version"], stdout_mode="chunks", timeout=20
            )
        except Exception:  # noqa: BLE001 - version probe must never raise
            return None
        if res.returncode != 0:
            return None
        text = res.stdout.decode("utf-8", "replace").strip()
        return text.splitlines()[0].strip() if text else None

    async def fetch_latest_version(self) -> str | None:
        try:
            return await asyncio.to_thread(_fetch_latest_sync, 10.0)
        except Exception as exc:  # noqa: BLE001 - offline is not an error
            logger.info("yt-dlp update check failed: %s", type(exc).__name__)
            return None

    async def install_version(self, version: str) -> bool:
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--disable-pip-version-check",
            "--no-input",
            "--quiet",
            # The extras keep the EJS solver in step: each yt-dlp release
            # requires one exact yt-dlp-ejs version.
            f"yt-dlp[default,deno]=={version}",
        ]
        try:
            res = await run_streaming_process(
                cmd,
                stdout_mode="chunks",
                max_stdout_bytes=512 * 1024,
                timeout=self.settings.ytdlp_update_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - update failure must not crash the bot
            logger.warning("yt-dlp update failed: %s", type(exc).__name__)
            return False
        if res.returncode != 0:
            logger.warning(
                "yt-dlp update failed: rc=%s %s", res.returncode, safe_detail(res.stderr) or "-"
            )
            return False
        return True

    async def check_and_update(self, *, force: bool = False) -> str:
        """Run one check/update cycle. Returns a short status string."""
        self.last_check_at = time.time()
        current = await self.read_current_version()
        self.current_version = current
        latest = await self.fetch_latest_version()
        self.latest_version = latest
        if not latest:
            self.last_result = "check_failed"
            return self.last_result
        if not current or not is_newer(latest, current):
            self.last_result = "up_to_date"
            logger.info("yt-dlp update check: current=%s latest=%s action=none", current, latest)
            return self.last_result
        if not force and not self._is_idle():
            self.last_result = "skipped_busy"
            logger.info(
                "yt-dlp update available (%s -> %s) but jobs are running; will retry", current, latest
            )
            return self.last_result
        logger.info("yt-dlp update started: %s -> %s", current, latest)
        if not await self.install_version(latest):
            self.last_result = "update_failed"
            return self.last_result
        new_version = await self.read_current_version()
        self.current_version = new_version
        if new_version and not is_newer(latest, new_version):
            self.last_result = "updated"
            logger.info("yt-dlp updated: %s -> %s", current, new_version)
        else:
            self.last_result = "update_unverified"
            logger.warning(
                "yt-dlp update finished but version is %s (expected %s)", new_version, latest
            )
        return self.last_result
