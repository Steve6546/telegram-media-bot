"""Deploy / inspect the bot on BotKeep through the Developer API.

The API key is read from the BOTKEEP_API_KEY environment variable and is never
written to disk or printed. The bot token is read from .env and sent only as a
secret environment value.

Examples:
    python scripts/deploy_botkeep.py --status
    python scripts/deploy_botkeep.py --deploy
    python scripts/deploy_botkeep.py --logs 80
    python scripts/deploy_botkeep.py --action restart
    python scripts/deploy_botkeep.py --cmd "which ffmpeg; python3 --version"
    python scripts/deploy_botkeep.py --files /
    python scripts/deploy_botkeep.py --check
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://api.botkeep.cloud/api/v1/developer"
WORKLOAD_NAME = "mediabot"

# Files/dirs shipped to the host (relative to the project root).
SHIP_FILES = [
    "main.py",
    "start.sh",
    "requirements.txt",
    "pyproject.toml",
    "README.md",
    ".env.example",
    "bin/mediabot-warden-linux-x64",
]
SHIP_DIRS = ["src"]

# Environment for the Free plan (512 MB RAM / 50% CPU / 1 GB disk).
HOST_ENV = {
    "BOT_LANGUAGE": "ar",
    "BOT_MODE": "polling",
    "MAX_CONCURRENT_JOBS": "1",
    "MAX_CONCURRENT_ANALYSES": "1",
    "QUEUE_MAX_SIZE": "20",
    "MAX_ACTIVE_JOBS_PER_USER": "1",
    "MIN_AVAILABLE_MEMORY_MB": "90",
    "MIN_FREE_DISK_MB": "96",
    "FFMPEG_VP9_THREADS": "2",
    "FFMPEG_THREADS": "0",
    "YTDLP_CONCURRENT_FRAGMENTS": "4",
    "INFO_CACHE_ENTRIES": "4",
    "INFO_CACHE_MAX_MB": "8",
    "ANALYSIS_CACHE_SIZE": "64",
    "PROGRESS_UPDATE_INTERVAL_SECONDS": "3.0",
    "DIRECT_DOWNLOAD_ENABLED": "true",
    "YTDLP_EGRESS_GUARD": "true",
    "STORAGE_DIR": "data",
    "LOG_LEVEL": "INFO",
    "LOG_FILE": "",
    "WARDEN_SOFT_MB": "360",
    "WARDEN_HARD_MB": "450",
}


def _key() -> str:
    key = os.environ.get("BOTKEEP_API_KEY", "").strip()
    if not key:
        raise SystemExit("BOTKEEP_API_KEY is not set")
    return key


def api_raw(
    method: str, path: str, body: Any | None = None, *, idem: bool = False, timeout: float = 60.0
) -> tuple[int, Any]:
    """One API call with automatic 429 handling (Retry-After, same idempotency key)."""
    url = BASE + path
    data = None
    headers = {"Authorization": f"Bearer {_key()}", "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    idem_key = uuid.uuid4().hex if idem else None
    if idem_key:
        headers["Idempotency-Key"] = idem_key
    for attempt in range(6):
        req = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt < 5:
                wait = 12.0
                try:
                    wait = float(exc.headers.get("Retry-After") or 12.0)
                except (TypeError, ValueError):
                    pass
                wait = max(2.0, min(wait, 65.0))
                print(f"  [429] {method} {path}: waiting {wait:.0f}s", file=sys.stderr, flush=True)
                time.sleep(wait)
                continue
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = {"detail": raw[:500]}
            return exc.code, parsed
    return 429, {"detail": "rate limited after retries"}


def api(method: str, path: str, body: Any | None = None, *, idem: bool = False, timeout: float = 60.0) -> Any:
    status, data = api_raw(method, path, body, idem=idem, timeout=timeout)
    if status >= 400:
        raise SystemExit(f"{method} {path} -> HTTP {status}: {json.dumps(data, ensure_ascii=False)[:800]}")
    return data


def find_workload() -> dict[str, Any] | None:
    data = api("GET", "/workloads?limit=100")
    items = data.get("data") if isinstance(data, dict) else data
    for item in items or []:
        if (item.get("name") or "").lower() == WORKLOAD_NAME:
            return item
    return None


def wait_operation(op: dict[str, Any] | None, timeout: float = 300.0) -> dict[str, Any]:
    if not op or not op.get("id"):
        return op or {}
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        state = api("GET", f"/operations/{op['id']}")
        last = state if isinstance(state, dict) else {"raw": state}
        status = str(last.get("status") or last.get("state") or "").lower()
        if status in {"completed", "succeeded", "success", "done", "failed", "error", "cancelled", "canceled", "rejected"}:
            return last
        time.sleep(3.0)
    return {"status": "timeout", "last": last, "operation": op}


def create_workload() -> tuple[int, Any]:
    body = {
        "name": WORKLOAD_NAME,
        "platform": "telegram",
        "runtime": "python",
        "runtimeVersion": "3.13",
        "sourceType": "blank",
        "startCommand": "sh start.sh",
        "resources": {"memoryLimitMb": 512, "cpuLimitPercent": 50, "storageLimitMb": 1024},
    }
    return api_raw("POST", "/workloads", body, idem=True)


def _shipped_paths() -> list[tuple[Path, str]]:
    out: list[tuple[Path, str]] = []
    for rel in SHIP_FILES:
        p = ROOT / rel
        if p.is_file():
            out.append((p, rel))
    for d in SHIP_DIRS:
        for p in sorted((ROOT / d).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            out.append((p, p.relative_to(ROOT).as_posix()))
    return out


def upload_files(wid: str, remote_root: str = "/") -> int:
    files = _shipped_paths()
    prefix = remote_root.rstrip("/")
    batch: list[dict[str, Any]] = []
    count = 0

    def flush() -> None:
        nonlocal batch
        if not batch:
            return
        api("POST", f"/workloads/{wid}/files/upload-batch", {"files": batch}, idem=True)
        batch = []

    for local, rel in files:
        raw = local.read_bytes()
        if len(raw) > 3_800_000:
            raise SystemExit(f"{rel} is too large for the upload API ({len(raw)} bytes)")
        batch.append({
            "path": f"{prefix}/{rel}",
            "data": base64.b64encode(raw).decode("ascii"),
            "overwrite": True,
        })
        count += 1
        if len(batch) == 4:
            flush()
    flush()
    return count


def bot_token() -> str:
    env_path = ROOT / ".env"
    if not env_path.exists():
        raise SystemExit(".env not found (needed for TELEGRAM_BOT_TOKEN)")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if value:
                return value
    raise SystemExit("TELEGRAM_BOT_TOKEN missing from .env")


def set_env(wid: str) -> None:
    entries = dict(HOST_ENV)
    entries["TELEGRAM_BOT_TOKEN"] = bot_token()

    # Preferred: one raw-environment write (single write unit, no key-by-key spam).
    status, env = api_raw("GET", f"/workloads/{wid}/environment")
    revision = None
    if status == 200 and isinstance(env, dict):
        revision = env.get("revision") or env.get("revisionId") or env.get("hash")
        if isinstance(revision, str) and len(revision) == 64:
            content = "".join(f"{k}={v}\n" for k, v in entries.items())
            put_status, put_data = api_raw(
                "PUT",
                f"/workloads/{wid}/environment/raw",
                {"content": content, "expectedRevision": revision, "newValuesSecret": True, "confirmRemovals": False},
                idem=True,
            )
            if put_status < 400:
                print("environment set (raw)")
                return
            print(f"raw environment failed ({put_status}: {json.dumps(put_data, ensure_ascii=False)[:200]}); falling back", file=sys.stderr)

    for key, value in entries.items():
        api(
            "PUT",
            f"/workloads/{wid}/environment",
            {"key": key, "value": value, "isSecret": key == "TELEGRAM_BOT_TOKEN"},
            idem=True,
        )
    print("environment set (per key)")


def action(wid: str, name: str, **extra: Any) -> Any:
    body = {"action": name, **extra}
    return api("POST", f"/workloads/{wid}/actions", body, idem=True)


def print_status(w: dict[str, Any]) -> None:
    print(json.dumps(w, ensure_ascii=False, indent=1)[:4000])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--deploy", action="store_true")
    parser.add_argument("--logs", type=int, default=0)
    parser.add_argument("--action", choices=["start", "stop", "restart", "kill", "redeploy", "retry"], default="")
    parser.add_argument("--remote-root", default="/")
    parser.add_argument("--cmd", default="", help="send a console command")
    parser.add_argument("--files", default="", help="list remote directory")
    parser.add_argument("--check", action="store_true", help="startup check")
    parser.add_argument("--env", action="store_true", help="show environment keys (values are not readable for secrets)")
    parser.add_argument("--packages", action="store_true", help="show package manifest state")
    args = parser.parse_args()

    w = find_workload()
    if args.deploy and w is None:
        print("creating workload ...")
        status, result = create_workload()
        print("create ->", status, json.dumps(result, ensure_ascii=False)[:1200])
        if status >= 400:
            return 4
        op = result.get("operation") if isinstance(result, dict) else None
        if op:
            print("operation:", json.dumps(wait_operation(op), ensure_ascii=False)[:1000])
        for _ in range(30):
            w = find_workload()
            if w:
                break
            time.sleep(2)
        if w is None:
            print("workload was not created", file=sys.stderr)
            return 3
    if w is None:
        print("no workload named mediabot", file=sys.stderr)
        return 3
    wid = w.get("id") or w.get("workloadId") or w.get("_id")
    print("workload id:", wid)
    if args.deploy:
        n = upload_files(str(wid), args.remote_root)
        print(f"uploaded {n} files")
        set_env(str(wid))
        print("start:", json.dumps(action(str(wid), "start"), ensure_ascii=False)[:1000])
    if args.action:
        print("action:", json.dumps(action(str(wid), args.action), ensure_ascii=False)[:1000])
    if args.logs:
        logs = api("GET", f"/workloads/{wid}/logs?lines={args.logs}")
        text = logs.get("logs") if isinstance(logs, dict) else logs
        print(text if isinstance(text, str) else json.dumps(logs, ensure_ascii=False, indent=1))
    if args.cmd:
        res = api("POST", f"/workloads/{wid}/console/command", {"command": args.cmd}, idem=True)
        print(json.dumps(res, ensure_ascii=False, indent=1)[:4000])
    if args.files:
        res = api("GET", f"/workloads/{wid}/files?directory={args.files}")
        print(json.dumps(res, ensure_ascii=False, indent=1)[:4000])
    if args.check:
        res = api("GET", f"/workloads/{wid}/startup-check")
        print(json.dumps(res, ensure_ascii=False, indent=1)[:4000])
    if args.env:
        res = api("GET", f"/workloads/{wid}/environment")
        print(json.dumps(res, ensure_ascii=False, indent=1)[:4000])
    if args.packages:
        res = api("GET", f"/workloads/{wid}/packages")
        print(json.dumps(res, ensure_ascii=False, indent=1)[:4000])
    if args.status or not (args.deploy or args.action or args.logs or args.cmd or args.files or args.check or args.env or args.packages):
        fresh = api("GET", f"/workloads/{wid}")
        print_status(fresh if isinstance(fresh, dict) else w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
