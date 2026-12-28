"""One-step launcher: prepares everything on the first run, then starts the bot.

Windows: double-click run.bat.  Linux/macOS: sh run.sh
Uses only the standard library, because it runs before dependencies exist.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
ENV_FILE = ROOT / ".env"
WINDOWS = os.name == "nt"
PLACEHOLDER = "replace-with-your-bot-token"
TOKEN_RE = re.compile(r"\d+:[A-Za-z0-9_-]{20,}")
TOKEN_LINE_RE = re.compile(r"^TELEGRAM_BOT_TOKEN=.*$", re.MULTILINE)


def say(text: str) -> None:
    print(text, flush=True)


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if WINDOWS else "bin/python")


def venv_works() -> bool:
    """False when the venv is missing or its Python was removed/upgraded."""
    try:
        return subprocess.run([str(venv_python()), "-m", "pip", "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


def ensure_dependencies() -> None:
    """Create the venv and install packages; skipped when nothing changed."""
    requirements = ROOT / "requirements.txt"
    wanted = hashlib.sha256(requirements.read_bytes() + sys.version.encode()).hexdigest()
    stamp = VENV / ".requirements.sha256"
    if venv_python().is_file() and stamp.is_file() and stamp.read_text().strip() == wanted:
        return
    say("تجهيز المكتبات (أول مرة فقط، قد يأخذ دقائق)...")
    if not venv_works():
        venv.create(VENV, with_pip=True, clear=VENV.exists())
    subprocess.run(
        [str(venv_python()), "-m", "pip", "install", "--disable-pip-version-check",
         "--quiet", "--upgrade", "-r", str(requirements)],
        check=True,
    )
    stamp.write_text(wanted)


def ensure_ffmpeg() -> bool:
    if WINDOWS:
        # winget puts commands here, but an already open window has the old PATH.
        links = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links"
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(links)

    def found() -> bool:
        return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

    if found():
        return True
    if WINDOWS and shutil.which("winget"):
        say("تنصيب FFmpeg...")
        subprocess.run(
            ["winget", "install", "--id", "Gyan.FFmpeg", "-e",
             "--accept-source-agreements", "--accept-package-agreements"],
            check=False,
        )
        if found():
            return True
    say("FFmpeg غير موجود. نصّبه ثم شغّل الملف من جديد:")
    say("  Windows: winget install Gyan.FFmpeg")
    say("  Ubuntu/Debian: sudo apt install ffmpeg")
    say("  macOS: brew install ffmpeg")
    return False


def read_token(text: str) -> str | None:
    match = TOKEN_LINE_RE.search(text)
    if match is None:
        return None
    value = match.group(0).split("=", 1)[1].strip().strip("\"'")
    if PLACEHOLDER in value or not TOKEN_RE.fullmatch(value):
        return None
    return value


def ensure_token() -> bool:
    """Ask for the token once and keep it in .env (which Git ignores)."""
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        return True
    source = ENV_FILE if ENV_FILE.is_file() else ROOT / ".env.example"
    text = source.read_text(encoding="utf-8-sig")
    if read_token(text):
        return True
    say("الصق توكن البوت من @BotFather ثم اضغط Enter (يُحفظ في جهازك فقط):")
    for _ in range(3):
        try:
            token = input("> ").strip()
        except EOFError:
            break
        if TOKEN_RE.fullmatch(token):
            line = f"TELEGRAM_BOT_TOKEN={token}"
            if TOKEN_LINE_RE.search(text):
                text = TOKEN_LINE_RE.sub(line, text, count=1)
            else:
                text = f"{line}\n{text}"
            fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            return True
        say("التوكن غير صحيح، انسخه كاملاً من @BotFather وحاول مرة ثانية:")
    return False


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.version_info < (3, 11):
        say("يحتاج البوت Python 3.11 أو أحدث: https://www.python.org/downloads/")
        return 1
    os.chdir(ROOT)
    if not ensure_token() or not ensure_ffmpeg():
        return 1
    try:
        ensure_dependencies()
    except subprocess.CalledProcessError:
        say("فشل تنصيب المكتبات. تأكد من الإنترنت ثم شغّل الملف من جديد.")
        return 1
    say("تشغيل البوت... (للإيقاف: Ctrl+C)")
    env = {**os.environ, "PYTHONUTF8": "1"}
    process = subprocess.Popen([str(venv_python()), str(ROOT / "main.py")], env=env)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            # The bot received Ctrl+C too and is cleaning up; keep waiting.
            continue


if __name__ == "__main__":
    raise SystemExit(main())
