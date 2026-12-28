# Security policy

## Supported versions

| Version | Supported |
|---|---|
| 1.0.x | ✅ |

## Reporting a vulnerability

Please report security issues **privately** using
[GitHub Security Advisories](https://github.com/Steve6546/telegram-media-bot/security/advisories/new)
for this repository. Do not open a public issue for a vulnerability, and never include real
tokens, cookies or personal data in a report.

Useful details: affected version, reproduction steps, impact, and a suggested fix if you have one.

## Operator rules

- **Never commit `.env`** or any file containing `TELEGRAM_BOT_TOKEN`, cookies or API keys.
- If a token leaks, revoke it immediately with @BotFather and issue a new one.
- Restrict permissions on cookie files (`YTDLP_COOKIES_FILE`): `chmod 600`.
- Prefer `YTDLP_COOKIES_FROM_BROWSER` or a cookies file over pasting cookies into env vars.
- Do not expose the webhook endpoint without `TELEGRAM_WEBHOOK_SECRET` and HTTPS.

## What the bot already does

- Stores the token as `SecretStr`; validation errors never echo values.
- Redacts token-shaped text and URLs from logs, error details and telemetry.
- Never logs user URLs.
- SSRF protection: scheme/length validation, rejection of private, loopback, link-local,
  CGNAT and non-standard IP forms, DNS resolution checks, plus a local egress proxy that
  re-validates every yt-dlp request, redirect and CONNECT and pins public IPs.
- Per-user isolated temp folders derived from a hashed user ID; deletes are confined to the
  storage root; files are removed in `finally` and swept on startup.
- FFmpeg/ffprobe run with `-protocol_whitelist file` and metadata stripping (`-map_metadata -1`).
- Per-user token-bucket rate limits, bounded queue, job concurrency and duration/size limits.

## Known limits

- DRM and platform protections are not bypassed. Private content needs cookies you are
  authorised to use.
- The egress guard is disabled when `YTDLP_PROXY` is set: that proxy becomes trusted.
- Per-site proxies (`TIKTOK_PROXY`, `INSTAGRAM_PROXY`, `YOUTUBE_PROXY`) bypass the guard for
  their own domains by design.
- Telegram cloud Bot API limits downloads to 20 MB and uploads to 50 MB.
