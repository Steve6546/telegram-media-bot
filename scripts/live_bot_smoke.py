"""Real-bot smoke test: start polling, let pending updates settle, stop gracefully.

This starts the actual bot process with the token from .env (never printed),
waits until pending Telegram updates have been handled and no job directory is
active, then sends a graceful shutdown signal and audits the logs for token
leaks. It is intentionally separate from pytest because it consumes real
pending updates for the bot account.

Usage:
    python scripts/live_bot_smoke.py
    python scripts/live_bot_smoke.py --max-seconds 120 --settle-seconds 10
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mediabot.config import Settings  # noqa: E402

TOKEN_SHAPE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _count_handled(text: str) -> int:
    return len(re.findall(r"Update id=\d+ is handled", text))


def _active_job_dirs(work_root: Path) -> int:
    users = work_root / "users"
    if not users.exists():
        return 0
    return sum(1 for p in users.glob("*/*") if p.is_dir())


def _redact(text: str, token: str) -> str:
    text = text.replace(token, "<REDACTED>")
    return TOKEN_SHAPE.sub("<REDACTED>", text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-seconds", type=float, default=90.0)
    parser.add_argument("--settle-seconds", type=float, default=12.0)
    parser.add_argument("--startup-timeout", type=float, default=40.0)
    args = parser.parse_args()

    settings = Settings()
    token = settings.token
    stamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = (settings.log_file or (settings.storage_dir / "logs" / "bot.log"))
    if not log_path.is_absolute():
        log_path = ROOT / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_path = log_path.parent / f"smoke_stdout_{stamp}.log"
    work_root = settings.work_root

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["LOG_FILE"] = str(log_path)
    popen_kwargs: dict = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    stdout_path.unlink(missing_ok=True)
    started_at = time.time()
    baseline = _count_handled(_read(stdout_path))
    with stdout_path.open("wb") as out_handle:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mediabot", "run"],
            cwd=str(ROOT),
            env=env,
            stdout=out_handle,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )

        # 1) Wait for startup.
        deadline = time.time() + args.startup_timeout
        started = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            if "bot started in long-polling mode" in _read(stdout_path):
                started = True
                break
            time.sleep(0.25)
        if not started:
            if proc.poll() is None:
                proc.terminate()
            print("FAILED: bot did not start polling in time")
            print(_redact(_read(stdout_path)[-1500:], token))
            return 1

        # 2) Let pending updates and their jobs settle.
        last_activity = time.time()
        last_count = baseline
        last_dirs = _active_job_dirs(work_root)
        stop_reason = "max-seconds"
        while time.time() - started_at < args.max_seconds:
            if proc.poll() is not None:
                stop_reason = "process-exited"
                break
            count = _count_handled(_read(stdout_path))
            dirs = _active_job_dirs(work_root)
            now = time.time()
            if count != last_count or dirs != last_dirs:
                last_count, last_dirs = count, dirs
                last_activity = now
            quiet_for = now - last_activity
            if dirs == 0 and quiet_for >= args.settle_seconds and (count > baseline or now - started_at >= args.settle_seconds):
                stop_reason = "settled"
                break
            time.sleep(0.25)

        handled = _count_handled(_read(stdout_path)) - baseline
        active_before_stop = _active_job_dirs(work_root)

        # 3) Graceful shutdown.
        exit_code: int | None = None
        graceful = False
        if proc.poll() is None:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGTERM)
            try:
                exit_code = proc.wait(timeout=25)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    exit_code = proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    exit_code = proc.wait(timeout=5)
        else:
            exit_code = proc.returncode

    # 4) Audit results.
    stdout_text = _read(stdout_path)
    file_log_text = _read(log_path)
    combined = stdout_text + "\n" + file_log_text
    recent = combined[-60000:]
    graceful = "shutdown complete; temporary files cleaned" in recent
    token_leaked = token in combined or token.split(":", 1)[1] in combined or bool(TOKEN_SHAPE.search(recent))
    url_leaked = bool(re.search(r"https?://(?!api\.telegram\.org)", recent))
    leftover_dirs = _active_job_dirs(work_root)
    auth_line = next((line for line in combined.splitlines() if "authenticated as @" in line), "")

    print("live bot smoke summary")
    print("  auth:", auth_line.split("| ")[-1] if auth_line else "unknown")
    print("  stop_reason:", stop_reason)
    print("  updates_handled:", handled)
    print("  active_job_dirs_before_stop:", active_before_stop)
    print("  graceful_shutdown:", graceful)
    print("  exit_code:", exit_code)
    print("  leftover_job_dirs:", leftover_dirs)
    print("  token_leaked_in_logs:", token_leaked)
    print("  user_url_in_logs:", url_leaked)
    print("  log_file:", log_path)
    print("  stdout_file:", stdout_path)
    ok = started and graceful and exit_code == 0 and leftover_dirs == 0 and not token_leaked and not url_leaked
    print("RESULT:", "OK" if ok else "PROBLEMS FOUND")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
