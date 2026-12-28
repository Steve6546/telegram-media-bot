"""Build the Rust warden binary (Linux x86_64 static musl + optional native).

Usage:
    python scripts/build_warden.py            # build both, run cargo tests
    python scripts/build_warden.py --no-test  # skip cargo test
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "native" / "warden"
BIN = ROOT / "bin"
LINUX_TARGET = "x86_64-unknown-linux-musl"


def _sysroot() -> Path:
    out = subprocess.run(["rustc", "--print", "sysroot"], capture_output=True, text=True, check=True)
    return Path(out.stdout.strip())


def _find_rust_lld() -> Path | None:
    sysroot = _sysroot()
    for candidate in sysroot.rglob("rust-lld*"):
        if candidate.is_file() and candidate.suffix.lower() in {".exe", ""} and "lldb" not in candidate.name.lower():
            return candidate
    return None


def _run(cmd: list[str], env: dict[str, str] | None = None) -> None:
    print("+", " ".join(cmd))
    subprocess.run(cmd, cwd=CRATE, env=env, check=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-test", action="store_true")
    args = parser.parse_args()

    if shutil.which("cargo") is None:
        print("cargo not found on PATH", file=sys.stderr)
        return 2

    if not args.no_test:
        _run(["cargo", "test", "--release"])

    # Static Linux binary (deployed to the BotKeep container).
    env = dict(os.environ)
    lld = _find_rust_lld()
    if lld is not None:
        env["CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER"] = str(lld)
    _run(["cargo", "build", "--release", "--target", LINUX_TARGET], env=env)
    BIN.mkdir(parents=True, exist_ok=True)
    linux_src = CRATE / "target" / LINUX_TARGET / "release" / "mediabot-warden"
    linux_dst = BIN / "mediabot-warden-linux-x64"
    shutil.copy2(linux_src, linux_dst)
    print(f"built {linux_dst} ({linux_dst.stat().st_size} bytes)")

    # Native binary for local smoke tests on the build machine.
    _run(["cargo", "build", "--release"])
    native_src = CRATE / "target" / "release" / ("mediabot-warden.exe" if os.name == "nt" else "mediabot-warden")
    native_dst = BIN / ("mediabot-warden.exe" if os.name == "nt" else "mediabot-warden")
    shutil.copy2(native_src, native_dst)
    print(f"built {native_dst} ({native_dst.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
