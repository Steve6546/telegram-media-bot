# Telegram Media Downloader & Converter Bot

**English** · [العربية](README.ar.md)

[![CI](https://github.com/Steve6546/telegram-media-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/Steve6546/telegram-media-bot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)

An Arabic-first (with English) Telegram bot that downloads video and audio from every
platform supported by **yt-dlp** and converts files with **FFmpeg** — no website, no
dashboard. Runs on Windows, Linux, macOS, a VPS, or a container.

## Features

- **Telegram-native UI** — inline buttons for quality, format and bitrate; one message
  updated with live progress; cancel at any time.
- **Video** — best quality plus 1080p / 720p / 480p / 360p *only when the source really has them*.
- **Audio** — MP3, M4A, OPUS, AAC, WAV, FLAC with bitrate choice, plus **original audio**
  (sent as-is, no re-encode).
- **Direct links** — URLs ending in a media extension (`.mp4`, `.mp3`, …) are streamed
  over plain HTTP without spawning yt-dlp (falls back to yt-dlp when needed).
- **Convert files** — extract audio, convert audio formats, convert video to MP4/MKV/WebM.
- **Fast** — analysis cache + SingleFlight, cached yt-dlp info JSON reuse, stream-copy
  when codecs allow, parallel fragment downloads, auto-updating yt-dlp.
- **Built for small servers** — bounded async queue, real process-tree cancellation,
  RAM gate, and an optional Rust warden you build from source (memory guard + crash restart).
- **Secure by default** — SSRF guard with DNS pinning and a local egress proxy, isolated
  per-user temp folders, token redaction in every log line, no URL logging.

## Requirements

| Component | Version | Notes |
|---|---|---|
| Python | 3.11+ (tested 3.13) | |
| FFmpeg + FFprobe | recent full build | must include `libmp3lame`, `aac`, `libopus`, `libx264`, `libvpx-vp9`, `flac`; unavailable targets are hidden automatically |
| yt-dlp | installed with requirements | auto-updates from PyPI while idle |
| OS | Windows 10/11, Linux, macOS | Linux is recommended for hosting |

## Quick start

### One step (easiest)

Windows: double-click `run.bat`. Linux/macOS: `sh run.sh`. The first run installs everything
and asks for the bot token; later runs start the bot directly.

### Docker (any server)

```bash
git clone https://github.com/Steve6546/telegram-media-bot.git
cd telegram-media-bot
cp .env.example .env        # set TELEGRAM_BOT_TOKEN (from @BotFather)
docker compose up -d --build
docker compose logs -f
```

### Linux / macOS

```bash
git clone https://github.com/Steve6546/telegram-media-bot.git
cd telegram-media-bot
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # set TELEGRAM_BOT_TOKEN
python -m mediabot doctor   # must print RESULT: OK
python -m mediabot run
```

### Windows (PowerShell)

```powershell
git clone https://github.com/Steve6546/telegram-media-bot.git
cd telegram-media-bot
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # set TELEGRAM_BOT_TOKEN
.venv\Scripts\python.exe -m mediabot doctor
.venv\Scripts\python.exe -m mediabot run
```

Then open a private chat with your bot and send `/start`. Default mode is **long polling**
— no domain, no open ports, no HTTPS certificate needed.

## Minimal configuration

Everything lives in `.env` (never commit it). The only required value:

```env
TELEGRAM_BOT_TOKEN=123456789:your-token-from-BotFather
```

Useful defaults: `BOT_LANGUAGE=ar`, `BOT_MODE=polling`, `LOG_FILE=data/logs/bot.log`.
Full reference: [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

## Works on any network

Pick the recipe that matches the host's location and connection. Nothing here is required
on a clean residential connection.

| Situation | Setting |
|---|---|
| TikTok says geo-blocked / status `10231` / IP blocked | `TIKTOK_PROXY=http://user:pass@host:port` |
| Instagram geo-block or login wall | `INSTAGRAM_PROXY=…` and/or `YTDLP_COOKIES_FILE=/path/cookies.txt` |
| YouTube says *“Sign in to confirm you're not a bot”* (VPN or datacenter IP) | turn the VPN off, or `YTDLP_COOKIES_FROM_BROWSER=firefox` (logged-in profile), or `YOUTUBE_PROXY=http://…` |
| Route all yt-dlp traffic through one proxy | `YTDLP_PROXY=http://…` (replaces the built-in egress guard) |
| Unstable IPv6 on some ISPs | `YTDLP_EXTRA_ARGS=--force-ipv4` |
| Slow or flaky link | `YTDLP_CONCURRENT_FRAGMENTS=2` |
| Private / age-restricted content you can access | `YTDLP_COOKIES_FILE=/path/cookies.txt` |

Per-site proxies (`TIKTOK_PROXY`, `INSTAGRAM_PROXY`, `YOUTUBE_PROXY`) apply only to their
platform; every other request stays behind the SSRF egress guard.

## Performance profiles

| Host | Settings |
|---|---|
| Default (2+ vCPU, 1 GB+ RAM) | defaults: `MAX_CONCURRENT_JOBS=2`, `MAX_CONCURRENT_ANALYSES=4`, `YTDLP_CONCURRENT_FRAGMENTS=8` |
| Small VPS / 512 MB container | `MAX_CONCURRENT_JOBS=1`, `MAX_CONCURRENT_ANALYSES=1`, `FFMPEG_VP9_THREADS=2`, `MIN_AVAILABLE_MEMORY_MB=90`, `INFO_CACHE_ENTRIES=4`, `MIN_FREE_DISK_MB=96`; start with `sh start.sh` to run under the memory warden (360/450 MB) |
| Fast link, big machine | `MAX_CONCURRENT_JOBS=4`, `YTDLP_CONCURRENT_FRAGMENTS=8` |

Rough memory per active worker: ~34 MB audio, ~125 MB MP4, ~247 MB VP9/WebM.
`python -m mediabot doctor` prints host CPU/RAM and warns when a low-memory profile is recommended.

## Bot commands

| Command | Purpose |
|---|---|
| `/start` | Welcome message |
| `/help` | Instructions and current limits |
| `/status` | Active job status |
| `/cancel` | Cancel the current job and delete temp files |
| `/language` | Switch Arabic / English |
| `/privacy` | Privacy policy |

**Download:** send a link (plain or inside text) → pick quality or “audio only” → pick format
and bitrate → the file arrives and temp files are removed.
**Convert:** send a video/audio file (up to 20 MB on the cloud Bot API) → pick operation and format.

## Project layout

```text
src/mediabot/
  __main__.py   CLI: run | doctor
  app.py        wiring, polling/webhook, startup/shutdown
  config.py     settings (pydantic-settings, SecretStr)
  bot/          handlers, keyboards, presenters, sessions, middleware
  services.py   DownloadManager + ConversionEngine
  ytdlp.py      yt-dlp subprocess: analyze / download / retries
  direct.py     direct HTTP downloads (SSRF + DNS pinning)
  ffmpeg.py     capability detection, ffprobe, conversions
  formats.py    quality/format options from real source formats
  task_queue.py bounded queue, workers, cancel, dedupe
  process.py    streaming subprocess + process-tree kill
  egress.py     local filtering proxy for yt-dlp
  security.py   URL validation (SSRF), safe paths
  storage.py    isolated per-job temp folders + cleanup
  cache.py      TTL/LRU cache + SingleFlight
  telemetry.py  per-job structured metrics
  i18n.py       ar/en strings
  updater.py    yt-dlp auto-update from PyPI
main.py         container entry point
start.sh        Linux entry point (runs under the Rust warden when present)
native/warden/  Rust process warden (std only, no crates)
scripts/        benchmarks, live smoke test, warden build
run.bat, run.sh one-step launchers (launch.py)
tests/          unit + integration (offline) and live tests
docs/           configuration, deployment, troubleshooting, architecture
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest                                        # offline unit + integration suite
pytest -m "live or telegram_live" -o addopts=""   # real network / real Telegram (uses .env)
python scripts/live_bot_smoke.py              # starts the real bot, stops it cleanly, audits logs
```

## Documentation

- [Configuration reference](docs/CONFIGURATION.md) — every environment variable
- [Deployment](docs/DEPLOYMENT.md) — Docker, systemd, Windows, PaaS, small servers
- [Troubleshooting](docs/TROUBLESHOOTING.md) — errors and network/region fixes
- [Architecture](docs/ARCHITECTURE.md) — modules, request flow, security layers
- [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md) · [Changelog](CHANGELOG.md)

## Security

Never commit `.env`, tokens or cookies. The bot stores the token as `SecretStr`, redacts any
token-shaped text from logs and errors, and never logs user URLs. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) — free to use, modify and redistribute.
