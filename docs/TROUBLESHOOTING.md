# Troubleshooting

Start with:

```bash
python -m mediabot doctor     # config, FFmpeg, yt-dlp, disk, host, Telegram getMe
tail -f data/logs/bot.log     # if LOG_FILE is set; tokens and URLs are redacted automatically
```

## Startup and configuration

| Symptom | Cause | Fix |
|---|---|---|
| `Configuration error: TELEGRAM_BOT_TOKEN has an invalid format` | Missing or malformed token in `.env` | Copy the full token from @BotFather; the error never prints the value. |
| `Telegram rejected TELEGRAM_BOT_TOKEN` | Token revoked or wrong | Create a new token with @BotFather. |
| `FFmpeg executable not found` | FFmpeg not on `PATH` | Install a full build, or set `FFMPEG_BIN` / `FFPROBE_BIN` to absolute paths. |
| Audio/video targets missing in `doctor` | FFmpeg build lacks encoders | Use a full build (gyan.dev on Windows, distro `ffmpeg` on Linux). |
| `Conflict: terminated by other getUpdates request` | Two instances with the same token | Stop the other copy. |
| `RESULT: PROBLEMS FOUND` | See the failing line above it | Fix that component; `doctor` exits non-zero. |

## Network, regions and platforms

| Symptom | Cause | Fix |
|---|---|---|
| YouTube: *“Sign in to confirm you're not a bot”* | YouTube requires a login from VPN / datacenter IPs. Every player client is refused at the IP level; PO tokens do not help. | Turn the VPN off, or set `YTDLP_COOKIES_FROM_BROWSER=firefox` (log in to YouTube in that Firefox profile once), or route YouTube through a clean exit with `YOUTUBE_PROXY=http://…`. |
| YouTube cookies from Chrome/Edge fail | The browser locks its cookie DB while running; modern Chrome/Edge cookies use app-bound encryption that yt-dlp cannot decrypt on Windows. | Use Firefox (`YTDLP_COOKIES_FROM_BROWSER=firefox`) or export a Netscape `cookies.txt` with a browser extension and set `YTDLP_COOKIES_FILE`. |
| TikTok: geo-blocked, `status code 10231`, `10204`, `cross_border_violation`, IP blocked | TikTok refuses the host's region/network. Retrying never helps. | `TIKTOK_PROXY=http://user:pass@host:port`. The watermark-free MP4 selector is already automatic. |
| Instagram: `login required` / rate limit | Instagram wants a session | `YTDLP_COOKIES_FILE` with an Instagram session; `INSTAGRAM_PROXY` if geo-blocked. |
| `HTTP Error 403` / `Forbidden` / *“unable to download video data”* | Platform temporarily refuses the request | The bot retries once automatically; if it persists, update yt-dlp or add cookies/proxy as above. |
| `This content is private or requires login` | Private, age-restricted or members-only media | `YTDLP_COOKIES_FILE` from an account allowed to view it. |
| *“This content is geo-blocked…”* (bot reply) | Region block detected (TikTok/Instagram) | Configure the matching per-site proxy. |
| *“The site suspects automated requests and requires sign-in…”* (bot reply) | `bot_check`: network-level login wall | Same fixes as the YouTube bot-check row. |
| Link fails on an ISP with broken IPv6 | yt-dlp prefers IPv6 | `YTDLP_EXTRA_ARGS=--force-ipv4`. |
| Downloads stall or time out on slow links | Too many parallel fragments | `YTDLP_CONCURRENT_FRAGMENTS=2` and optionally `YTDLP_SOCKET_TIMEOUT_SECONDS=25`. |
| `YTDLP_PROXY` set but guard behaviour is expected | Setting `YTDLP_PROXY` disables the built-in egress guard by design | Remove `YTDLP_PROXY` to restore the guard; use per-site proxies instead. |
| Bot still uses old yt-dlp after an update | yt-dlp runs as a subprocess per job, so a new version applies immediately | Check the `yt-dlp update check` log line; manual: `pip install -U yt-dlp`. |

## Jobs and files

| Symptom | Cause | Fix |
|---|---|---|
| File larger than 50 MB | Cloud Bot API upload limit | Use a self-hosted Bot API server with `--local` (`TELEGRAM_LOCAL_MODE=true`), see [DEPLOYMENT.md](DEPLOYMENT.md). |
| `insufficient free disk space` | Free disk below `MIN_FREE_DISK_MB` | Free space or lower the threshold. |
| Jobs pause / `low memory` in logs | Available RAM below `MIN_AVAILABLE_MEMORY_MB` | Normal protection on small hosts; use the 512 MB profile. |
| `Chat not found` / bot silent | Bot only works in private chats | Send `/start` in a private chat; group messages are ignored by design. |
| `Requested format is not available` | The chosen quality vanished at the source | Retry; the bot re-extracts fresh info automatically. |
| Live stream rejected | Live/upcoming streams are not supported | Send a recorded video link. |
| Playlist rejected | Only single videos are supported | Send one video link. |
| Temp files left after a crash | Startup cleanup removes stale folders | They are swept on next start or by the periodic cleaner. |

## Webhook mode

| Symptom | Cause | Fix |
|---|---|---|
| Webhook set but no updates | Telegram cannot reach the URL | Must be public HTTPS; check reverse proxy and `TELEGRAM_WEBHOOK_URL`. |
| 401/403 from your proxy | Secret mismatch | `TELEGRAM_WEBHOOK_SECRET` must match the `X-Telegram-Bot-Api-Secret-Token` header check. |
| Webhook returns after shutdown | Clean shutdown deletes it | Check logs for `deleteWebhook` errors; delete manually via Bot API if needed. |
