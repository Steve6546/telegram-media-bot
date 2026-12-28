"""CLI and packaging tests (no network)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "mediabot", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env or {})},
    )


def test_version_flag() -> None:
    proc = _run(["--version"])
    assert proc.returncode == 0
    assert proc.stdout.strip().startswith("mediabot ")


def test_invalid_config_does_not_print_token(tmp_path: Path) -> None:
    fake_secret = "not-a-valid-token-SUPER_SECRET_9876543210"
    # Run from a temp cwd (no .env there) with only an invalid token in the environment.
    env = {k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"}
    env.update({"TELEGRAM_BOT_TOKEN": fake_secret, "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run(
        [sys.executable, "-m", "mediabot", "doctor"],
        cwd=str(tmp_path),  # no .env here
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert proc.returncode == 2
    output = proc.stdout + proc.stderr
    assert fake_secret not in output
    assert "SUPER_SECRET" not in output
    assert "telegram_bot_token" in output.lower()
