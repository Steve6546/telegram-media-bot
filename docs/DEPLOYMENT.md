# Deployment

The bot is a single long-running process with outbound connections only. Long polling
(`BOT_MODE=polling`, the default) needs no domain, no open ports and no TLS certificate.
Pick the option that matches your host.

## Docker (any server)

```bash
cp .env.example .env     # set TELEGRAM_BOT_TOKEN
docker compose up -d --build
docker compose logs -f
```

The image is `python:3.13-slim` + FFmpeg, runs as a non-root user, and keeps `/app/data`
in a named volume. Restart policy is `unless-stopped`.

Without Compose:

```bash
docker build -t telegram-media-bot .
docker run -d --name mediabot --restart unless-stopped \
  --env-file .env -v mediabot-data:/app/data telegram-media-bot
```

## Linux VPS with systemd

```bash
sudo useradd -r -m mediabot
sudo mkdir -p /opt/mediabot && sudo chown mediabot:mediabot /opt/mediabot
# copy the project to /opt/mediabot
sudo -u mediabot python3 -m venv /opt/mediabot/.venv
sudo -u mediabot /opt/mediabot/.venv/bin/pip install -r /opt/mediabot/requirements.txt
```

`/etc/systemd/system/mediabot.service`:

```ini
[Unit]
Description=Telegram Media Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=mediabot
WorkingDirectory=/opt/mediabot
EnvironmentFile=/opt/mediabot/.env
ExecStart=/opt/mediabot/.venv/bin/python -m mediabot run
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=true
ReadWritePaths=/opt/mediabot/data

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now mediabot
journalctl -u mediabot -f
```

## Small servers and containers (512 MB RAM)

No prebuilt binary is shipped: build the optional Rust warden from its source with
`python scripts/build_warden.py`. `start.sh` then runs the bot under it (without it, it runs
Python directly): it watches the process-tree RSS, warns at the soft limit,
stops the tree gracefully at the hard limit instead of an OOM kill, and restarts with
backoff after a crash. Disable it with `MEDIABOT_WARDEN=0`; tune it with
`WARDEN_SOFT_MB` (default 360) and `WARDEN_HARD_MB` (default 450).

```bash
sh start.sh
```

Recommended `.env` for 512 MB / 50% CPU / 1 GB disk:

```env
MAX_CONCURRENT_JOBS=1
MAX_CONCURRENT_ANALYSES=1
FFMPEG_VP9_THREADS=2
MIN_AVAILABLE_MEMORY_MB=90
INFO_CACHE_ENTRIES=4
MIN_FREE_DISK_MB=96
```

`python -m mediabot doctor` prints host CPU/RAM and repeats this hint automatically when
the machine has less than 1.5 GB RAM and more than one worker.

## Windows

Run in a console, or keep it alive with Task Scheduler:

1. Create the task: *Create Task* → **Triggers**: *At log on* (or *At startup*).
2. **Actions**: *Start a program* →
   Program: `C:\path\to\project\.venv\Scripts\python.exe`,
   Arguments: `-m mediabot run`,
   Start in: `C:\path\to\project`.
3. **Settings**: enable *Restart the task if it fails*, disable *Stop the task if it runs longer than…*.
4. In *Windows Settings → System → Power*, set Screen and Sleep to **Never** on AC power
   so the host stays online. No BIOS changes are needed.

## Platform-as-a-service hosts

Any host that runs a long-lived process works with polling: Render, Railway, Fly.io, a
plain VM, or a container host.

- Build: `pip install -r requirements.txt`
- Start: `python main.py` (or `sh start.sh` on Linux images for the warden)
- Env: `TELEGRAM_BOT_TOKEN` plus any settings you need.

## Webhook mode (optional)

Use it only when the host cannot keep a process alive or when you want push delivery.
Requires a public HTTPS endpoint (Caddy/Nginx in front of the bot).

```env
BOT_MODE=webhook
TELEGRAM_WEBHOOK_URL=https://bot.example.com/telegram/webhook
TELEGRAM_WEBHOOK_SECRET=change-me-random-secret
TELEGRAM_WEBHOOK_HOST=0.0.0.0
TELEGRAM_WEBHOOK_PORT=8080
TELEGRAM_WEBHOOK_PATH=/telegram/webhook
```

On clean shutdown the bot deletes the webhook so Telegram stops retrying a dead endpoint.

## Larger files (self-hosted Bot API)

`api.telegram.org` limits downloads to 20 MB and uploads to 50 MB. To raise that, run
[telegram-bot-api](https://github.com/tdlib/telegram-bot-api) with `--local`:

```bash
telegram-bot-api --local --api-id=<API_ID> --api-hash=<API_HASH> --http-port=8081
```

```env
TELEGRAM_API_BASE_URL=http://127.0.0.1:8081
TELEGRAM_LOCAL_MODE=true
MAX_INPUT_FILE_MB=2000
MAX_OUTPUT_FILE_MB=2000
```

## Updating

- **yt-dlp** updates itself from PyPI while the queue is idle (`YTDLP_AUTO_UPDATE=true`,
  every 6 h, first check ~8 s after start).
- **The bot**: `git pull` and restart the process (or `docker compose up -d --build`).
  Restarting during an active job cancels it; temp files are cleaned on startup.
- Never run two instances with the same token — Telegram answers the second one with
  `Conflict: terminated by other getUpdates request`.
