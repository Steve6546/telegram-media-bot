# Contributing

Thanks for helping. This project favours small, focused changes with tests.

## Ground rules

- **Never commit secrets**: no `.env`, tokens, cookies, chat IDs or personal paths. `.env` is
  git-ignored; keep it that way.
- **Keep the offline suite green**: `pytest` must pass without internet or a Telegram token.
- **One change per pull request**, with a short description of the why.
- **Both languages stay in sync**: every user-facing string lives in `src/mediabot/i18n.py`
  under `ar` and `en`; a test enforces identical keys.
- **Public settings are a contract**: do not rename existing environment variables or error keys.

## Development setup

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:     .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

Optional live tests (real network and real Telegram, skipped otherwise):

```bash
pytest -m "live or telegram_live" -o addopts=""
python scripts/live_bot_smoke.py
```

Live tests read `TELEGRAM_BOT_TOKEN` and `TELEGRAM_TEST_CHAT_ID` from `.env` or the environment.

## Where things go

| Change | Files |
|---|---|
| New setting | `config.py` → `.env.example` → `docs/CONFIGURATION.md` → test in `tests/unit/test_config.py` |
| New user-facing error | `errors.py` (`default_key`) → `i18n.py` (`ar` + `en`) → `ytdlp.py`/`ffmpeg.py` mapping → test |
| New yt-dlp workaround | prefer existing settings (`YTDLP_EXTRA_ARGS`, per-site proxies) before adding code |
| Download/convert logic | `ytdlp.py`, `direct.py`, `ffmpeg.py`, `formats.py` with unit tests |
| Security-sensitive code | `security.py`, `egress.py`, `storage.py` — add tests for the rejection path |

## Style

- Python 3.11+ with `from __future__ import annotations`, type hints on public functions.
- Async first; blocking work goes through `asyncio.to_thread` or a subprocess.
- Errors derive from `MediaBotError` with a `default_key` that exists in `i18n.py`.
- Never log tokens or user URLs; use `safe_detail()` for third-party error text.
- Comments explain *why*, not *what*.

## Rust warden

`native/warden` uses only `std` (no crates). Rebuild after changes:

```bash
python scripts/build_warden.py
```

## Commits and pull requests

- Imperative summary line, e.g. `Add per-site YouTube proxy`.
- PR template: what changed, how it was tested, which settings/docs were updated.
- CI runs the offline suite on Ubuntu and Windows with Python 3.13.

By contributing you agree that your changes are released under the [MIT License](LICENSE).
