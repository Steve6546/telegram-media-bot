"""CLI entry point: ``python -m mediabot [run|doctor]``."""
from __future__ import annotations

import argparse
import asyncio
import sys

from pydantic import ValidationError

from . import __version__
from .app import configure_stdio, run_bot, run_doctor
from .config import Settings


def _load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        print("Configuration error:", file=sys.stderr)
        for error in exc.errors():
            loc = ".".join(str(part) for part in error.get("loc", ()))
            msg = error.get("msg", "invalid value")
            # Never print error["input"]: it may contain the token.
            print(f"  - {loc}: {msg}", file=sys.stderr)
        raise SystemExit(2) from None


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(
        prog="mediabot",
        description="Telegram Media Downloader & Converter Bot (yt-dlp + FFmpeg + aiogram).",
    )
    parser.add_argument("command", nargs="?", choices=["run", "doctor"], default="run")
    parser.add_argument("--version", action="store_true", help="print version and exit")
    args = parser.parse_args(argv)
    if args.version:
        print(f"mediabot {__version__}")
        return 0
    settings = _load_settings()
    if args.command == "doctor":
        return asyncio.run(run_doctor(settings))
    try:
        return asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
