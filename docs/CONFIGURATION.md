# Configuration reference

All settings are environment variables, loaded from `.env` (or the real environment, which
wins). Empty values are treated as unset. Copy [`.env.example`](../.env.example) to `.env`
and edit only what you need.

## Telegram

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — (required) | Bot token from @BotFather. Stored as `SecretStr`, never logged. |
| `BOT_LANGUAGE` | `ar` | Default UI language: `ar` or `en` (each user can switch with `/language`). |
| `BOT_MODE` | `polling` | `polling` (no domain/ports needed) or `webhook` (needs public HTTPS). |
| `TELEGRAM_WEBHOOK_URL` | — | Required when `BOT_MODE=webhook`. Must be `https://` unless local API mode. |
| `TELEGRAM_WEBHOOK_SECRET` | — | Required when `BOT_MODE=webhook`. `A-Z a-z 0-9 _ -`, max 256 chars. |
| `TELEGRAM_WEBHOOK_HOST` | `0.0.0.0` | Bind address for webhook mode. |
| `TELEGRAM_WEBHOOK_PORT` | `8080` | Bind port for webhook mode. |
| `TELEGRAM_WEBHOOK_PATH` | `/telegram/webhook` | URL path for webhook mode. |
| `TELEGRAM_API_BASE_URL` | empty | Self-hosted Bot API server, e.g. `http://127.0.0.1:8081`. |
| `TELEGRAM_LOCAL_MODE` | `false` | `true` only when that server runs with `--local` (raises limits to 2000 MB). |

## Limits

| Variable | Default | Description |
|---|---|---|
| `MAX_INPUT_FILE_MB` | 20 (cloud) / 2000 (local) | Max file the bot accepts from users. |
| `MAX_OUTPUT_FILE_MB` | 50 (cloud) / 2000 (local) | Max file the bot sends back. |
| `MAX_SOURCE_DOWNLOAD_MB` | `4 × MAX_OUTPUT_FILE_MB` (≤ 2000) | Safety cap for intermediate audio-only downloads before conversion. |
| `MAX_DURATION_SECONDS` | `3600` | Max media duration. |
| `MAX_URL_LENGTH` | `2048` | Max accepted URL length. |

## Concurrency and rate limits

| Variable | Default | Description |
|---|---|---|
| `MAX_CONCURRENT_JOBS` | `2` | Parallel download/convert workers (1–16). |
| `MAX_CONCURRENT_ANALYSES` | `4` | Parallel URL extractions, including direct HTTP probes. |
| `QUEUE_MAX_SIZE` | `50` | Capacity of the worker queue and, independently, tracked interactive jobs (analysis/uploads); rejects new work when either capacity is reached. |
| `MAX_ACTIVE_JOBS_PER_USER` | `1` | Concurrent jobs per user. |
| `USER_RATE_LIMIT_PER_MINUTE` / `USER_RATE_BURST` | `12` / `4` | Per-user limit for heavy actions (URL analysis, uploads). |
| `INTERACTIVE_RATE_LIMIT_PER_MINUTE` / `INTERACTIVE_RATE_BURST` | `240` / `40` | Per-user limit for navigation (buttons, plain messages); commands are exempt. |

## Storage and memory

| Variable | Default | Description |
|---|---|---|
| `STORAGE_DIR` | `data` | Temp job files (deleted after every job). |
| `STALE_JOB_AGE_SECONDS` | `7200` | Age after which leftover job folders are swept. |
| `CLEANUP_INTERVAL_SECONDS` | `600` | Periodic cleanup interval. |
| `MIN_FREE_DISK_MB` | `512` | Refuse new jobs below this free disk space. |
| `MIN_AVAILABLE_MEMORY_MB` | `150` | Workers pause when available RAM drops below this (`0` disables). |
| `ANALYSIS_CACHE_SIZE` / `ANALYSIS_CACHE_TTL_SECONDS` | `128` / `600` | URL analysis cache (LRU + TTL). |

## Media tools

| Variable | Default | Description |
|---|---|---|
| `FFMPEG_BIN` / `FFPROBE_BIN` | `ffmpeg` / `ffprobe` | Binary names or absolute paths. |
| `YTDLP_BIN` | empty | Explicit yt-dlp binary; empty = `<python> -m yt_dlp`. |
| `YTDLP_TIMEOUT_SECONDS` | `45` | Analysis timeout. |
| `YTDLP_SOCKET_TIMEOUT_SECONDS` | `15` | Per-socket timeout passed to yt-dlp. |
| `YTDLP_MAX_RETRIES` | `3` | yt-dlp internal retries (`--retries`). |
| `YTDLP_CONCURRENT_FRAGMENTS` | `8` | Parallel DASH/HLS fragments (`yt-dlp -N`). Lower to `2` on weak links. |
| `INFO_CACHE_ENTRIES` / `INFO_CACHE_MAX_MB` | `8` / `16` | Cache of raw yt-dlp info JSON reused by `--load-info-json`. |
| `DIRECT_DOWNLOAD_ENABLED` | `true` | Stream direct media-file URLs over HTTP without yt-dlp. |
| `DIRECT_PROBE_TIMEOUT_SECONDS` / `DIRECT_MAX_REDIRECTS` | `10` / `5` | Direct-link probe timeout and redirect limit (each hop is SSRF-checked). |
| `DOWNLOAD_TIMEOUT_SECONDS` | `1800` | Max download time per job. |
| `CONVERSION_TIMEOUT_SECONDS` | `1800` | Max conversion time per job. |
| `PROBE_TIMEOUT_SECONDS` | `20` | ffprobe timeout. |
| `FFMPEG_THREADS` | `0` | `0` = FFmpeg auto. |
| `FFMPEG_VP9_THREADS` | `4` | Thread cap for VP9/WebM when `FFMPEG_THREADS=0`. |
| `FFMPEG_AAC_CODER` | `fast` | `fast` (~2× faster, same bitrate) or `twoloop`. |
| `AUDIO_BITRATE_VERIFY` | `false` | Extra ffprobe after audio conversion to log the real bitrate (adds 0.3–1.9 s per job). |

## Network, regions and authentication

| Variable | Default | Description |
|---|---|---|
| `YTDLP_EGRESS_GUARD` | `true` | Local filtering proxy that validates every yt-dlp request/CONNECT and connects only to public IPs. |
| `YTDLP_PROXY` | empty | Global proxy for all yt-dlp traffic. **Disables** the built-in egress guard (the proxy is trusted). |
| `TIKTOK_PROXY` | empty | Per-site proxy for TikTok/Douyin URLs (e.g. region block `10231`). |
| `INSTAGRAM_PROXY` | empty | Per-site proxy for Instagram URLs. |
| `YOUTUBE_PROXY` | empty | Per-site proxy for YouTube URLs (e.g. VPN/datacenter IPs that trigger bot checks). |
| `YTDLP_COOKIES_FILE` | empty | Netscape `cookies.txt` for content you are authorized to access. |
| `YTDLP_COOKIES_FROM_BROWSER` | empty | Read cookies from a local browser profile: `firefox`, `chrome`, `edge`, `brave`, `chromium`, optionally `firefox:default-release`. |
| `YTDLP_AUTO_UPDATE` | `true` | Update yt-dlp from PyPI in the background while the queue is idle. |
| `YTDLP_UPDATE_INTERVAL_HOURS` | `6` | Update check interval (`0` disables). |
| `YTDLP_UPDATE_TIMEOUT_SECONDS` | `180` | Install timeout for an update. |
| `YTDLP_EXTRA_ARGS` | empty | Extra yt-dlp arguments (shlex-split), e.g. `--force-ipv4` or `--extractor-args "youtube:player_client=web_safari,ios"`. |

Per-site proxies win over `YTDLP_PROXY` and over the egress guard for their own domains only.
`YTDLP_EXTRA_ARGS` is appended after the built-in arguments; later flags override earlier ones.

## UX and logging

| Variable | Default | Description |
|---|---|---|
| `PROGRESS_UPDATE_INTERVAL_SECONDS` | `3.0` | Minimum interval between progress message edits. |
| `LOG_LEVEL` | `INFO` | `CRITICAL` / `ERROR` / `WARNING` / `INFO` / `DEBUG`. |
| `LOG_FILE` | empty | Optional rotating log file (5 MB × 4) with secret redaction. |
| `TELEGRAM_TEST_CHAT_ID` | empty | Live tests only: a private chat that has started the bot. |

## Recipes

```env
# Iraq / MENA residential line, TikTok geo-blocked
TIKTOK_PROXY=http://user:pass@proxy-host:port

# Germany VPS with a system VPN for TikTok, YouTube needs a clean exit
YOUTUBE_PROXY=http://user:pass@proxy-host:port

# YouTube bot check on a VPN IP, without a proxy: use a logged-in Firefox profile
YTDLP_COOKIES_FROM_BROWSER=firefox

# Some ISPs have broken IPv6: force IPv4
YTDLP_EXTRA_ARGS=--force-ipv4

# 512 MB container
MAX_CONCURRENT_JOBS=1
MAX_CONCURRENT_ANALYSES=1
FFMPEG_VP9_THREADS=2
MIN_AVAILABLE_MEMORY_MB=90
INFO_CACHE_ENTRIES=4
MIN_FREE_DISK_MB=96
```
