# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Reproducible local pipeline benchmarks, engineering audit and skills installation inventory.
- Lint/type checks and Rust tests in the Windows/Linux CI matrix for Python 3.11 and 3.13.
- `run.bat` / `run.sh` one-step launchers.
- `doctor` reports whether the JavaScript runtime for YouTube is available.

### Fixed

- Reject inconsistent HTTP resume ranges and clean partial downloads on cancellation.
- Bound interactive admission and direct probes; wait for inline cleanup during shutdown.
- Avoid starting resource sampler threads for queued jobs, and preserve newer info-cache entries
  when an older download retries.
- yt-dlp is installed with its `default` and `deno` extras (EJS challenge solver + JavaScript
  runtime), and the auto-updater keeps them in step. They were missing, which limits YouTube.
- Backslashes in storage path components are rejected on every OS, not only Windows.

### Changed

- URL extraction overlaps Telegram acknowledgement; slow progress edits run outside the HTTP read loop.
- `YTDLP_CONCURRENT_FRAGMENTS` defaults to 8; resource sampling runs every 0.5 s.
- The container runs with an init process so killed child processes are reaped.

### Removed

- Prebuilt warden binary (it could not be audited; build it from `native/warden`).
- `scripts/deploy_botkeep.py`, which sent the bot token to a third-party host.

## [1.0.0] — 2026-12-28

First public release.

### Added

- Telegram bot (aiogram 3, Arabic-first with English) with inline quality/format/bitrate
  selection, live progress in a single edited message, `/status`, `/cancel`, `/language`.
- Video download (best + real available heights), audio extraction (MP3, M4A, OPUS, AAC, WAV,
  FLAC), original-audio passthrough, and file conversion (audio extract/convert, video to
  MP4/MKV/WebM).
- Direct HTTP downloader for media-file URLs with SSRF/DNS pinning, automatic yt-dlp fallback.
- Bounded async job queue with workers, per-user limits, dedupe, real process-tree cancellation
  and forced temp cleanup.
- Security: SSRF validation, local egress proxy for yt-dlp, isolated per-user temp folders,
  token redaction in logs and errors.
- Network/region support: per-site proxies (`TIKTOK_PROXY`, `INSTAGRAM_PROXY`, `YOUTUBE_PROXY`),
  global `YTDLP_PROXY`, cookies file or browser profile (`YTDLP_COOKIES_FROM_BROWSER`),
  `YTDLP_EXTRA_ARGS`, dedicated `bot_check` error with actionable message.
- Performance: analysis cache + SingleFlight, cached info JSON reuse, stream copy when codecs
  allow, parallel fragments, yt-dlp auto-update from PyPI, structured per-job telemetry.
- Small-server support: RAM gate, 512 MB profile, zero-dependency Rust warden with crash
  restart (`start.sh`, prebuilt static Linux binary).
- Dockerfile, docker-compose, systemd unit, Windows Task Scheduler notes, webhook mode,
  local Bot API server support, CI workflow, offline unit/integration test suite, live tests.

[1.0.0]: https://github.com/Steve6546/telegram-media-bot/releases/tag/v1.0.0
