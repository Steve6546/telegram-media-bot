# Architecture

One asyncio process: aiogram receives updates, a bounded `TaskQueue` runs jobs in worker
tasks, and every heavy operation is an isolated child process (yt-dlp, FFmpeg, ffprobe)
that can be cancelled by killing its whole process tree.

```text
Telegram ──► aiogram dispatcher ──► middleware (token-bucket rate limit)
                 │
                 ├─ handlers: commands, links, file uploads, inline buttons
                 │        └─ sessions (per-user menu state + language)
                 │
                 ├─ DownloadManager ──► analysis cache (TTL+LRU) + SingleFlight
                 │        │                    │
                 │        │                    ├─ direct.py  (media-file URLs, HTTP Range)
                 │        │                    └─ ytdlp.py   (yt-dlp subprocess + egress proxy)
                 │        │
                 │        └─ TaskQueue ──► workers (download → probe → convert → upload)
                 │                 │
                 │                 ├─ ffmpeg.py (capabilities, ffprobe, conversion plans)
                 │                 ├─ process.py (streaming subprocess, tree kill)
                 │                 └─ telemetry.py (per-job stages, bytes, RSS, CPU)
                 │
                 └─ ConversionEngine (uploaded files: probe → convert → send)
```

## Modules

| Module | Responsibility |
|---|---|
| `app.py` | Builds services, polling/webhook runners, graceful shutdown, `doctor`. |
| `config.py` | `Settings` (pydantic-settings), validation, `SecretStr` token, derived limits. |
| `bot/handlers.py` | Commands, URL messages, uploads, callback buttons; maps errors to localized replies. |
| `bot/telegram_ops.py` | Rate-limited Telegram calls (25 req/s global), retry with backoff, throttled progress edits, delivery with cancel support. |
| `bot/middleware.py` | Per-user token bucket for incoming updates (heavy vs interactive actions). |
| `bot/sessions.py` | Per-user menu state, chosen language, pending job references. |
| `services.py` | `DownloadManager` (analysis cache + SingleFlight + job orchestration) and `ConversionEngine`. |
| `ytdlp.py` | Analysis (`--dump-single-json`), download (`--newline --progress-template`), error classification, retries, info-JSON cache, per-site proxies. |
| `direct.py` | HEAD/Range probe + streamed HTTP download for direct media URLs with SSRF/DNS pinning; falls back to yt-dlp. |
| `egress.py` | Local HTTP/CONNECT proxy for yt-dlp: validates every destination (including redirects) and connects only to public IPs. |
| `ffmpeg.py` | Detects encoders/muxers, builds conversion plans, parses progress, runs ffprobe with `-protocol_whitelist file`. |
| `formats.py` | Turns real source formats into quality/audio options and yt-dlp selectors. |
| `task_queue.py` | Bounded queue, workers, per-user concurrency, dedupe, cancellation, failure telemetry. |
| `process.py` | Streaming subprocess runner with output limits, timeouts, and process-tree termination (`psutil`). |
| `storage.py` | Per-user (hashed) per-job temp folders, disk-space checks, stale cleanup. |
| `cache.py` | Async TTL+LRU cache, `InfoJsonCache` (bounded bytes), ref-counted `SingleFlight`. |
| `security.py` | URL validation (scheme, length, private/loopback/CGNAT/odd-IP forms, DNS resolution), safe filename/join. |
| `telemetry.py` | `JobTrace`: stage timings, queue wait, TTFB, bytes, speed, peak RSS, CPU, child count. |
| `i18n.py` | Arabic and English strings, error keys, formatters. |
| `updater.py` | Background yt-dlp auto-update from PyPI when the queue is idle. |
| `logging_setup.py` | Rotating logs + redaction filter for tokens and URLs. |

## Request flow (link → media)

1. **Receive** — handler extracts the URL, validates it (`security.py`), rate-limits the user.
2. **Analyze** — cache hit returns instantly; concurrent requests for the same URL share one
   extraction via `SingleFlight`. Otherwise `ytdlp.py` runs `--dump-single-json --skip-download`
   with `--load-info-json` reuse prepared for the later download.
   Analysis overlaps the initial Telegram acknowledgement, and the menu waits for its confirmed
   message ID. Direct probes and yt-dlp extractions share `MAX_CONCURRENT_ANALYSES` slots,
   independently of download workers. Interactive admission is bounded by `QUEUE_MAX_SIZE`.
3. **Choose** — `formats.py` builds inline buttons only for qualities that exist in the source.
4. **Queue** — the job enters `TaskQueue`; per-user limits and queue capacity provide backpressure.
5. **Download** — cached info JSON first, then fresh extraction; transient failures retry once.
   Direct media URLs skip yt-dlp entirely.
6. **Convert** — `ffmpeg.py` picks stream copy when codecs already match (e.g. M4A→M4A, MP3→MP3
   within ±10% of requested bitrate), otherwise a validated encoder plan.
7. **Deliver** — throttled progress edits during download, one upload at the end, then temp
   files are removed in `finally`.

## Cancellation and shutdown

- `CancellationToken` is an `asyncio.Event` plus registered child processes; `cancel()` kills
  the whole tree (descendants re-discovered through a single `ppid` snapshot) and bounds the
  wait so inherited pipes cannot hang shutdown.
- `/cancel` cancels the user's job, deletes its folder, and stops in-flight uploads.
- `SIGINT`/`SIGTERM` cancel active jobs, stop workers, delete temp folders, close sessions and
  delete the webhook (webhook mode).
- Queue shutdown waits for tracked inline jobs and cancellation callbacks before closing shared
  resources. Queued jobs allocate their resource sampler only when execution starts.
- The last SingleFlight waiter cancels and awaits shared extraction cleanup. A cancelled
  waiter with other consumers never interrupts their extraction.

## Security layers

- **SSRF**: URL checks reject private/loopback/link-local/CGNAT targets, odd IP literals and
  internal hostnames; DNS is resolved and every address must be public. yt-dlp then runs
  through the local egress proxy (`egress.py`), which re-validates each request, redirect and
  CONNECT and pins the resolved public IP for the connection.
- **Isolation**: each user gets a folder derived from `sha256(salt + user_id)`; each job gets
  its own folder; deletes are confined to the storage root.
- **Files**: size/MIME checks, `-protocol_whitelist file` for ffprobe/FFmpeg, metadata
  stripped (`-map_metadata -1`), forced cleanup.
- **Secrets**: token stored as `SecretStr`, never printed (pydantic hides inputs), redacted
  from every log line and error detail; user URLs are never logged.
- **Abuse**: per-user token buckets, queue and concurrency limits, duration/size caps, dedupe.

## Performance choices

- Analysis cache (TTL + LRU) and SingleFlight collapse repeated link submissions.
- Direct transfers reuse their HTTP session across bounded retries, use one cancellation race
  for the whole transfer, and retain at most one in-flight progress edit. Slow Telegram edits
  therefore do not stop socket reads. Range responses are checked before appending to a partial file.
- Raw info JSON is cached and reused with `--load-info-json`, skipping a second extraction
  before download; stale entries are dropped automatically on failure.
- Stream copy for audio when possible; AAC `-aac_coder fast`; `AUDIO_BITRATE_VERIFY=false`.
- yt-dlp downloads fragments in parallel (`-N`), prefers H.264/AAC MP4 for Telegram playback
  and direct HTTPS over HLS.
- VP9/WebM encoding is capped to 4 threads by default to cut peak RSS without slowing the encode.
- Version lookups use package metadata (`importlib.metadata`) instead of spawning a process.
- On Linux containers, the Rust warden (`native/warden`, std only) watches tree RSS from
  `/proc` and restarts after crashes.

## Observability

Each job emits `job_stage` lines (analyze, download, probe, convert, upload) and one
`job_summary` with durations, queue wait, bytes, speed, peak RSS, CPU, child count and
cleanup time. `job_id` ties them together; user identifiers are hashed.
