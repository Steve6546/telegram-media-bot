"""Application wiring, startup/shutdown, polling and webhook modes."""
from __future__ import annotations

import asyncio
import logging
import os
import platform
import signal
import sys
import time
from typing import Any

import psutil

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError
from aiogram.filters import ExceptionTypeFilter
from aiogram.types import BotCommand, ErrorEvent
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

from .bot import handlers
from .bot.handlers import BotServices
from .bot.middleware import IncomingRateLimitMiddleware, UserRateLimiter
from .bot.sessions import SessionStore
from .bot.telegram_ops import DeliveryService, TelegramRateLimitMiddleware
from .cache import AsyncTTLLRUCache, SingleFlight
from .config import Settings
from .ffmpeg import FFmpegCapabilities, FFmpegService, detect_capabilities
from .i18n import SUPPORTED_LANGUAGES, t
from .logging_setup import setup_logging
from .process import run_streaming_process
from .security import UrlGuard
from .services import ConversionEngine, DownloadManager
from .storage import StorageManager
from .task_queue import TaskQueue
from .updater import YtDlpUpdater, js_runtime_available
from .ytdlp import YtDlpService

logger = logging.getLogger(__name__)

ALLOWED_UPDATES = ["message", "callback_query"]


def _ytdlp_version(settings: Settings | None = None) -> str | None:
    """Installed yt-dlp version from package metadata (no subprocess spawn).

    Only valid for the default ``python -m yt_dlp`` command; a custom
    ``YTDLP_BIN`` must be probed through its own CLI instead.
    """
    if settings is not None and settings.ytdlp_bin:
        return None
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("yt-dlp")
    except Exception:  # noqa: BLE001 - caller falls back to the CLI probe
        return None


def create_bot(settings: Settings) -> Bot:
    api = PRODUCTION
    if settings.telegram_api_base_url:
        api = TelegramAPIServer.from_base(
            settings.telegram_api_base_url, is_local=settings.telegram_local_mode
        )
    session = AiohttpSession(api=api, timeout=60.0, limit=50)
    session.middleware.register(
        TelegramRateLimitMiddleware(
            rate_per_second=25.0, burst=25, per_chat_rate=1.5, per_chat_burst=4, max_retries=3
        )
    )
    return Bot(
        token=settings.token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


async def create_services(settings: Settings, bot: Bot, capabilities: FFmpegCapabilities) -> BotServices:
    storage = StorageManager(
        settings.work_root,
        salt=settings.storage_salt,
        min_free_bytes=settings.min_free_disk_bytes,
        stale_age_seconds=settings.stale_job_age_seconds,
    )
    queue = TaskQueue(
        max_workers=settings.max_concurrent_jobs,
        max_queue_size=settings.queue_max_size,
        max_active_per_user=settings.max_active_jobs_per_user,
        storage=storage,
        available_memory=lambda: psutil.virtual_memory().available,
        min_available_memory_bytes=settings.min_available_memory_bytes,
    )
    sessions = SessionStore(storage=storage, default_language=settings.bot_language)
    url_guard = UrlGuard(max_length=settings.max_url_length)
    cache = AsyncTTLLRUCache(
        maxsize=settings.analysis_cache_size, ttl=settings.analysis_cache_ttl_seconds
    )
    ytdlp = YtDlpService(settings)
    downloads = DownloadManager(
        settings, ytdlp=ytdlp, url_guard=url_guard, cache=cache, singleflight=SingleFlight()
    )
    ffmpeg = FFmpegService(
        capabilities,
        threads=settings.ffmpeg_threads,
        vp9_threads=settings.ffmpeg_vp9_threads,
        probe_timeout=settings.probe_timeout_seconds,
        conversion_timeout=settings.conversion_timeout_seconds,
        aac_coder=settings.ffmpeg_aac_coder,
    )
    conversions = ConversionEngine(settings, ffmpeg=ffmpeg)
    delivery = DeliveryService(bot, settings)
    # Navigation limiter (callbacks/plain messages): generous, never trips on
    # normal menu use. The action limiter (URL/upload) is checked in handlers.
    rate_limiter = UserRateLimiter(
        per_minute=settings.interactive_rate_limit_per_minute, burst=settings.interactive_rate_burst
    )
    action_limiter = UserRateLimiter(
        per_minute=settings.user_rate_limit_per_minute, burst=settings.user_rate_burst
    )
    return BotServices(
        settings=settings,
        bot=bot,
        queue=queue,
        storage=storage,
        sessions=sessions,
        downloads=downloads,
        conversions=conversions,
        delivery=delivery,
        ffmpeg=ffmpeg,
        rate_limiter=rate_limiter,
        action_limiter=action_limiter,
    )


async def _on_handler_error(event: ErrorEvent) -> bool:
    """Swallow expected Telegram rejections instead of logging a traceback.

    * ``TelegramForbiddenError``: the user blocked the bot (or never started
      it). This happens for stale pending updates; nothing to do.
    * ``TelegramBadRequest``: edits/answers that are no longer valid (message
      not modified, too old callback, message deleted) are harmless races.
    """
    exc = event.exception
    if isinstance(exc, TelegramForbiddenError):
        logger.info("update skipped: bot was blocked by the user or chat is inaccessible")
        return True
    if isinstance(exc, TelegramBadRequest):
        low = str(exc).lower()
        if any(
            k in low
            for k in (
                "message is not modified",
                "message to edit not found",
                "message can't be edited",
                "query is too old",
                "query id is invalid",
                "message_id_invalid",
            )
        ):
            logger.debug("telegram rejected an edit/answer: %s", low[:160])
            return True
        logger.warning("telegram rejected a request: %s", low[:200])
        # Unexpected Bad Requests (bad entities, chat not found, ...) are real
        # bugs: let aiogram log them with a traceback.
        return UNHANDLED
    return True


def build_dispatcher(services: BotServices) -> Dispatcher:
    dp = Dispatcher()
    if services.rate_limiter is None:
        raise ValueError("dispatcher requires an interactive rate limiter")
    middleware = IncomingRateLimitMiddleware(services.rate_limiter, services.sessions)
    dp.message.outer_middleware(middleware)
    dp.callback_query.outer_middleware(middleware)
    dp.include_router(handlers.create_router())
    dp.errors.register(
        _on_handler_error, ExceptionTypeFilter(TelegramForbiddenError, TelegramBadRequest)
    )
    dp["services"] = services
    services.update_id_getter = lambda: middleware.last_update_id
    return dp


async def _confirm_processed_updates(bot: Bot, services: BotServices) -> None:
    """Confirm the last handled update so Telegram stops redelivering it.

    Long polling only confirms an offset on the next getUpdates call. If the
    bot is stopped before that call happens, Telegram would replay the already
    handled updates on the next start (duplicate replies). One quick getUpdates
    with offset=last+1 confirms them without fetching new work.
    """
    getter = services.update_id_getter
    last_id = getter() if getter is not None else None
    if last_id is None:
        return
    try:
        await bot.get_updates(offset=last_id + 1, limit=1, timeout=0, allowed_updates=ALLOWED_UPDATES)
    except TelegramAPIError as exc:
        logger.debug("could not confirm processed updates: %s", type(exc).__name__)


async def _set_commands(bot: Bot, settings: Settings) -> None:
    keys = (
        ("start", "cmd_start"),
        ("help", "cmd_help"),
        ("cancel", "cmd_cancel"),
        ("status", "cmd_status"),
        ("language", "cmd_language"),
        ("privacy", "cmd_privacy"),
    )
    try:
        calls = []
        for lang in SUPPORTED_LANGUAGES:
            commands = [BotCommand(command=name, description=t(lang, key)) for name, key in keys]
            calls.append(bot.set_my_commands(commands, language_code=lang))
        default_lang = settings.bot_language
        calls.append(
            bot.set_my_commands(
                [BotCommand(command=name, description=t(default_lang, key)) for name, key in keys]
            )
        )
        # Independent calls: run them concurrently to save two round-trips at startup.
        results = await asyncio.gather(*calls, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                logger.warning("could not set bot commands: %s", type(result).__name__)
                break
    except TelegramAPIError as exc:
        logger.warning("could not set bot commands: %s", type(exc).__name__)


async def _maintenance_loop(services: BotServices, stop_event: asyncio.Event) -> None:
    interval = services.settings.cleanup_interval_seconds
    updater = YtDlpUpdater(
        services.settings,
        is_idle=lambda: services.queue.active_count == 0 and services.queue.queued_count == 0,
    )
    # First yt-dlp update check shortly after startup, then every configured interval.
    next_update_check = time.monotonic() + 8.0 if updater.enabled else float("inf")
    while not stop_event.is_set():
        wait_for: float = interval
        if updater.enabled:
            wait_for = min(wait_for, max(1.0, next_update_check - time.monotonic()))
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_for)
            break
        except TimeoutError:
            pass
        try:
            removed = await services.storage.cleanup_stale()
            expired = await services.sessions.prune_expired()
            if removed or expired:
                logger.info("maintenance: removed %d stale dirs, %d expired menus", removed, expired)
        except Exception:  # pragma: no cover - defensive background task
            logger.exception("maintenance iteration failed")
        if updater.enabled and time.monotonic() >= next_update_check:
            try:
                result = await updater.check_and_update()
            except Exception:  # pragma: no cover - updater must never kill maintenance
                logger.exception("yt-dlp auto-update iteration failed")
                result = "error"
            if result == "skipped_busy":
                next_update_check = time.monotonic() + 60.0
            else:
                next_update_check = time.monotonic() + updater.interval_seconds


async def _startup(services: BotServices) -> tuple[asyncio.Event, asyncio.Task[None]]:
    # No job survives a process restart, so any job directory that already
    # exists is a leftover from a crash or forced kill. Remove it immediately
    # instead of waiting for the stale-age janitor.
    removed = await services.storage.cleanup_stale(max_age_seconds=0)
    expired = await services.sessions.prune_expired()
    if removed or expired:
        logger.info("startup cleanup: removed %d leftover dirs, %d expired menus", removed, expired)
    services.queue.start()
    stop_event = asyncio.Event()
    maintenance = asyncio.create_task(_maintenance_loop(services, stop_event), name="mediabot-maintenance")
    await _set_commands(services.bot, services.settings)
    return stop_event, maintenance


async def _shutdown(services: BotServices, stop_event: asyncio.Event, maintenance: asyncio.Task[None]) -> None:
    stop_event.set()
    if not maintenance.done():
        maintenance.cancel()
    await asyncio.gather(maintenance, return_exceptions=True)
    await services.queue.stop()
    await services.downloads.ytdlp.close()
    await services.sessions.clear_all()
    # Queue stopped and pending menus cleaned: no active job should own a directory.
    await services.storage.cleanup_stale(max_age_seconds=0)
    logger.info("shutdown complete; temporary files cleaned")


async def _run_polling(services: BotServices, dp: Dispatcher) -> None:
    bot = services.bot
    stop_event, maintenance = await _startup(services)
    # Handle SIGINT/SIGTERM (and Ctrl+Break on Windows) ourselves so polling
    # shuts down gracefully on every supported OS, including Windows where
    # aiogram's loop.add_signal_handler path is unavailable.
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()
    restore_signals = _install_stop_handlers(loop, shutdown_event, include_break=True)

    async def _stop_on_signal() -> None:
        await shutdown_event.wait()
        logger.info("shutdown signal received; stopping polling")
        await dp.stop_polling()

    signal_task = asyncio.create_task(_stop_on_signal(), name="mediabot-stop-signal")
    try:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except TelegramAPIError as exc:
            logger.warning("delete_webhook before polling failed: %s", type(exc).__name__)
        logger.info("bot started in long-polling mode")
        await dp.start_polling(
            bot,
            allowed_updates=ALLOWED_UPDATES,
            polling_timeout=25,
            handle_signals=False,
            close_bot_session=False,
            tasks_concurrency_limit=128,
        )
    finally:
        restore_signals()
        if not signal_task.done():
            signal_task.cancel()
        await asyncio.gather(signal_task, return_exceptions=True)
        await _confirm_processed_updates(bot, services)
        await _shutdown(services, stop_event, maintenance)
        try:
            await bot.session.close()
        except Exception:  # pragma: no cover
            pass


def _install_stop_handlers(
    loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event, *, include_break: bool = False
) -> Any:
    """Translate SIGINT/SIGTERM (and optionally SIGBREAK) into a graceful shutdown.

    Returns a callable that restores the previous handlers.
    """
    installed: list[tuple[str, int, Any]] = []

    def _request_stop(*_args: Any) -> None:
        stop_event.set()

    signals: list[int] = [signal.SIGINT, signal.SIGTERM]
    if include_break and hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)

    for sig in signals:
        try:
            loop.add_signal_handler(sig, _request_stop)
            installed.append(("loop", sig, None))
            continue
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        try:
            previous = signal.getsignal(sig)
            signal.signal(sig, lambda signum, frame: loop.call_soon_threadsafe(_request_stop))
            installed.append(("signal", sig, previous))
        except (ValueError, OSError):
            continue

    def _restore() -> None:
        for kind, sig, previous in installed:
            try:
                if kind == "loop":
                    loop.remove_signal_handler(sig)
                else:
                    signal.signal(sig, previous)
            except (ValueError, OSError, RuntimeError):
                pass

    return _restore


async def _run_webhook(services: BotServices, dp: Dispatcher) -> None:
    settings = services.settings
    bot = services.bot
    assert settings.telegram_webhook_url and settings.webhook_secret
    stop_event, maintenance = await _startup(services)
    shutdown_event = asyncio.Event()
    restore_signals = _install_stop_handlers(asyncio.get_running_loop(), shutdown_event)
    app = web.Application()
    request_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        handle_in_background=True,
        secret_token=settings.webhook_secret,
    )
    request_handler.register(app, path=settings.telegram_webhook_path)
    runner = web.AppRunner(app, access_log=None)
    try:
        await bot.set_webhook(
            url=settings.telegram_webhook_url,
            secret_token=settings.webhook_secret,
            allowed_updates=ALLOWED_UPDATES,
            drop_pending_updates=False,
            max_connections=40,
        )
        await runner.setup()
        site = web.TCPSite(runner, host=settings.telegram_webhook_host, port=settings.telegram_webhook_port)
        await site.start()
        logger.info(
            "bot started in webhook mode on %s:%s%s",
            settings.telegram_webhook_host, settings.telegram_webhook_port, settings.telegram_webhook_path,
        )
        await shutdown_event.wait()
    finally:
        restore_signals()
        try:
            await runner.cleanup()
        except Exception:  # pragma: no cover
            pass
        try:
            # Avoid leaving Telegram retrying a dead endpoint after a clean stop.
            await bot.delete_webhook(drop_pending_updates=False)
        except TelegramAPIError as exc:
            logger.warning("delete_webhook during shutdown failed: %s", type(exc).__name__)
        await _shutdown(services, stop_event, maintenance)
        try:
            await bot.session.close()
        except Exception:  # pragma: no cover
            pass


async def run_bot(settings: Settings | None = None) -> int:
    settings = settings or Settings()
    setup_logging(level=settings.log_level, token=settings.token, log_file=settings.log_file)
    logger.info(
        "starting Telegram media bot: mode=%s api=%s local=%s limits=%dMB in / %dMB out, workers=%d, queue=%d, cache=%dx%ds",
        settings.bot_mode,
        settings.telegram_api_base_url or "https://api.telegram.org",
        settings.telegram_local_mode,
        settings.max_input_mb,
        settings.max_output_mb,
        settings.max_concurrent_jobs,
        settings.queue_max_size,
        settings.analysis_cache_size,
        settings.analysis_cache_ttl_seconds,
    )
    try:
        capabilities = await detect_capabilities(settings.ffmpeg_bin, settings.ffprobe_bin)
    except Exception as exc:
        logger.error("FFmpeg check failed: %s", exc)
        return 1
    logger.info(
        "FFmpeg %s detected; audio targets=%s video targets=%s",
        capabilities.version,
        [t.key for t in capabilities.audio_targets()],
        [t.key for t in capabilities.video_targets()],
    )
    if not capabilities.audio_targets():
        logger.warning("no audio encoders detected; audio conversion options will be hidden")

    ytdlp_version = _ytdlp_version(settings)
    if ytdlp_version is None:
        try:
            yt_res = await run_streaming_process(
                [*settings.ytdlp_command, "--version"], stdout_mode="chunks", timeout=20
            )
            ytdlp_version = (
                yt_res.stdout.decode("utf-8", "replace").strip().splitlines()[0]
                if yt_res.returncode == 0 and yt_res.stdout
                else "ERROR"
            )
        except Exception as exc:  # noqa: BLE001 - version probe is informational only
            ytdlp_version = f"ERROR ({type(exc).__name__})"
    logger.info(
        "yt-dlp %s; auto-update=%s interval=%dh extra_args=%d",
        ytdlp_version,
        "on" if settings.ytdlp_auto_update else "off",
        settings.ytdlp_update_interval_hours,
        len(settings.ytdlp_extra_arg_list),
    )

    bot = create_bot(settings)
    try:
        me = await bot.me()
    except TelegramUnauthorizedError:
        logger.error("Telegram rejected TELEGRAM_BOT_TOKEN; check the token in .env")
        await bot.session.close()
        return 1
    except TelegramAPIError as exc:
        logger.error("could not connect to Telegram Bot API: %s", type(exc).__name__)
        await bot.session.close()
        return 1
    logger.info("authenticated as @%s (id=%s)", me.username, me.id)

    services = await create_services(settings, bot, capabilities)
    dp = build_dispatcher(services)
    try:
        if settings.bot_mode == "polling":
            await _run_polling(services, dp)
        else:
            await _run_webhook(services, dp)
    except asyncio.CancelledError:
        pass
    except KeyboardInterrupt:  # pragma: no cover - interactive Ctrl+C
        pass
    return 0


async def run_doctor(settings: Settings) -> int:
    """Non-destructive environment check that never prints secrets."""
    ok = True
    print("Telegram Media Bot — environment check")
    print(f"mode: {settings.bot_mode}; local_api={settings.telegram_local_mode}; api={settings.telegram_api_base_url or 'https://api.telegram.org'}")
    print(f"limits: input={settings.max_input_mb} MB, output={settings.max_output_mb} MB, duration={settings.max_duration_seconds}s")
    print(f"workers={settings.max_concurrent_jobs}, queue={settings.queue_max_size}, per_user={settings.max_active_jobs_per_user}")
    try:
        total_mb = psutil.virtual_memory().total // (1024 * 1024)
        cpus = os.cpu_count() or 1
        print(f"host: {cpus} CPU(s), {total_mb} MB RAM, {platform.system()} {platform.release()}")
        if total_mb < 1536 and settings.max_concurrent_jobs > 1:
            print(
                "hint: low-memory host — set MAX_CONCURRENT_JOBS=1, MAX_CONCURRENT_ANALYSES=1, "
                "FFMPEG_VP9_THREADS=2, MIN_AVAILABLE_MEMORY_MB=90, INFO_CACHE_ENTRIES=4 "
                "(small-server profile in docs/DEPLOYMENT.md)"
            )
    except Exception:  # pragma: no cover - host info is informational only
        pass
    try:
        caps = await detect_capabilities(settings.ffmpeg_bin, settings.ffprobe_bin)
        print(f"FFmpeg: {caps.version}; audio targets: {[t.key for t in caps.audio_targets()]}; video targets: {[t.key for t in caps.video_targets()]}")
        if not caps.audio_targets():
            ok = False
            print("WARNING: no supported audio encoders found in FFmpeg build")
    except Exception as exc:
        ok = False
        print(f"FFmpeg: ERROR ({exc})")
    try:
        # doctor always executes the configured yt-dlp command (also validates YTDLP_BIN).
        res = await run_streaming_process(
            [*settings.ytdlp_command, "--version"], stdout_mode="chunks", timeout=20
        )
        version_lines = res.stdout.decode("utf-8", "replace").strip().splitlines()
        version_text = version_lines[0] if version_lines and res.returncode == 0 else "ERROR"
        print(f"yt-dlp: {version_text}")
        if version_text == "ERROR":
            ok = False
        if js_runtime_available():
            print("JavaScript runtime (YouTube): deno")
        else:
            print("WARNING: deno not found; YouTube may be slow or miss formats (pip install -r requirements.txt)")
        latest = await YtDlpUpdater(settings).fetch_latest_version()
        print(
            f"yt-dlp auto-update: {'on' if settings.ytdlp_auto_update else 'off'} "
            f"(every {settings.ytdlp_update_interval_hours}h); latest on PyPI: {latest or 'unavailable'}"
        )
        print(
            "network: per-site proxies "
            f"tiktok={'on' if settings.tiktok_proxy else 'off'} "
            f"instagram={'on' if settings.instagram_proxy else 'off'} "
            f"youtube={'on' if settings.youtube_proxy else 'off'}; "
            f"cookies: file={'yes' if settings.ytdlp_cookies_file else 'no'} "
            f"browser={settings.ytdlp_cookies_from_browser or 'off'}"
        )
    except Exception as exc:
        ok = False
        print(f"yt-dlp: ERROR ({exc})")
    try:
        import shutil

        storage = StorageManager(
            settings.work_root,
            salt=settings.storage_salt,
            min_free_bytes=settings.min_free_disk_bytes,
            stale_age_seconds=settings.stale_job_age_seconds,
        )
        usage = shutil.disk_usage(storage.root)
        print(f"storage: {storage.root} (free {usage.free / (1024 ** 3):.1f} GB, min required {settings.min_free_disk_mb} MB)")
    except Exception as exc:
        ok = False
        print(f"storage: ERROR ({exc})")
    bot = create_bot(settings)
    try:
        me = await bot.get_me()
        print(f"Telegram getMe: OK (@{me.username}, id={me.id})")
    except TelegramUnauthorizedError:
        ok = False
        print("Telegram getMe: FAILED (token rejected)")
    except TelegramAPIError as exc:
        ok = False
        print(f"Telegram getMe: FAILED ({type(exc).__name__})")
    finally:
        await bot.session.close()
    print("RESULT:", "OK" if ok else "PROBLEMS FOUND")
    return 0 if ok else 1


def configure_stdio() -> None:
    """Make stdout/stderr UTF-8 friendly on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
