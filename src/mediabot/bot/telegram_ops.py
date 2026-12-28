"""Outgoing Telegram operations: rate limiting, retries, progress edits, delivery."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    RestartingTelegram,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods.base import Response, TelegramMethod, TelegramType
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from ..config import Settings
from ..errors import JobCancelledError, OutputTooLargeError, TelegramDeliveryError
from ..models import ProgressUpdate
from ..process import CancellationToken
from ..security import sanitize_filename
from .presenters import build_caption, progress_text

logger = logging.getLogger(__name__)

T = TypeVar("T")
_KEEP = object()  # sentinel: keep the reporter's default progress keyboard


class TelegramRateLimitMiddleware(BaseRequestMiddleware):
    """Outgoing limiter: global bucket + per-chat pacing + shared 429 cooldown.

    Telegram's documented guidance is ~30 messages/second globally and no more
    than ~1 message/second per chat. We pace both. When Telegram answers 429,
    ``retry_after`` is respected through a single shared cooldown so concurrent
    coroutines do not all retry at the same instant.
    """

    def __init__(
        self,
        *,
        rate_per_second: float = 25.0,
        burst: int = 25,
        per_chat_rate: float = 1.5,
        per_chat_burst: int = 4,
        max_retries: int = 3,
    ) -> None:
        self.rate = max(0.1, float(rate_per_second))
        self.capacity = max(1.0, float(burst))
        self.tokens = self.capacity
        self.updated_at = time.monotonic()
        self.chat_rate = max(0.05, float(per_chat_rate))
        self.chat_capacity = max(1.0, float(per_chat_burst))
        self._chat_buckets: dict[int, tuple[float, float]] = {}
        self._cooldown_until = 0.0
        self.max_retries = max_retries
        self._lock = asyncio.Lock()
        self.stats = {
            "requests": 0,
            "retries_429": 0,
            "retries_5xx": 0,
            "cooldown_waits": 0,
            "chat_paced": 0,
        }

    async def _acquire(self, chat_id: int | None) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                if now < self._cooldown_until:
                    self.stats["cooldown_waits"] += 1
                    wait_for = self._cooldown_until - now
                else:
                    elapsed = now - self.updated_at
                    self.updated_at = now
                    self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                    if self.tokens < 1.0:
                        wait_for = (1.0 - self.tokens) / self.rate
                    elif chat_id is not None:
                        chat_tokens, chat_last = self._chat_buckets.get(
                            chat_id, (self.chat_capacity, now)
                        )
                        chat_tokens = min(
                            self.chat_capacity,
                            chat_tokens + max(0.0, now - chat_last) * self.chat_rate,
                        )
                        if chat_tokens < 1.0:
                            self._chat_buckets[chat_id] = (chat_tokens, now)
                            self.stats["chat_paced"] += 1
                            wait_for = (1.0 - chat_tokens) / self.chat_rate
                        else:
                            self._chat_buckets[chat_id] = (chat_tokens - 1.0, now)
                            self.tokens -= 1.0
                            self.stats["requests"] += 1
                            self._prune_chats(now)
                            return
                    else:
                        self.tokens -= 1.0
                        self.stats["requests"] += 1
                        return
            # Small sleep keeps the loop responsive while waiting.
            await asyncio.sleep(min(max(wait_for, 0.005), 0.25))

    def _prune_chats(self, now: float) -> None:
        if len(self._chat_buckets) <= 5000:
            return
        cutoff = now - 120
        for key in [k for k, (_tok, ts) in self._chat_buckets.items() if ts < cutoff]:
            self._chat_buckets.pop(key, None)

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        # Per-chat pacing protects new messages (Telegram: ~1 msg/s per chat).
        # Edits, deletes and callback answers only use the global bucket.
        api_method = getattr(method, "__api_method__", "")
        chat_id = getattr(method, "chat_id", None)
        key = chat_id if isinstance(chat_id, int) and api_method.startswith("send") else None
        for attempt in range(self.max_retries + 1):
            await self._acquire(key)
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                retry_after = max(0.0, float(exc.retry_after or 0))
                # Shared cooldown: every request (including this retry) waits
                # until the window Telegram gave us has passed.
                async with self._lock:
                    self._cooldown_until = max(self._cooldown_until, time.monotonic() + retry_after)
                if attempt >= self.max_retries:
                    raise
                self.stats["retries_429"] += 1
                logger.warning(
                    "Telegram 429 on %s; respecting retry_after=%.1fs (attempt %d/%d)",
                    getattr(method, "__api_method__", "?"), retry_after, attempt + 1, self.max_retries,
                )
            except (TelegramServerError, RestartingTelegram):
                if attempt >= self.max_retries:
                    raise
                self.stats["retries_5xx"] += 1
                delay = min(8.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.2)
                logger.warning(
                    "Telegram 5xx on %s; retrying in %.1fs", getattr(method, "__api_method__", "?"), delay
                )
                await asyncio.sleep(delay)
        raise RuntimeError("unreachable")  # pragma: no cover


async def call_with_retry(
    factory: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay: float = 0.6,
    max_delay: float = 8.0,
) -> T:
    """Retry idempotent Telegram calls on transient network/server errors.

    HTTP 429 is handled once by ``TelegramRateLimitMiddleware`` (shared
    cooldown + retry_after); it is not retried again here to avoid nested,
    duplicated retry storms.
    """
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        try:
            return await factory()
        except (TelegramNetworkError, TelegramServerError, RestartingTelegram) as exc:
            last_exc = exc
            if attempt + 1 >= attempts:
                break
            await asyncio.sleep(min(max_delay, base_delay * (2 ** attempt)) + random.uniform(0, 0.2))
    assert last_exc is not None
    raise last_exc


async def edit_text_result(
    bot: Bot,
    *,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    timeout: int = 20,
) -> str:
    """Edit a status message and classify the outcome.

    Returns one of: ``ok``, ``not_modified``, ``not_editable``, ``forbidden``,
    ``error``. Never raises for Telegram failures.
    """
    try:
        await call_with_retry(
            lambda: bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                request_timeout=timeout,
            )
        )
        return "ok"
    except TelegramBadRequest as exc:
        low = str(exc).lower()
        if "message is not modified" in low:
            return "not_modified"
        if (
            "message to edit not found" in low
            or "message can't be edited" in low
            or "there is no text in the message to edit" in low
        ):
            return "not_editable"
        logger.debug("edit_message_text ignored (%s): %s", getattr(exc, "method", "?"), str(exc)[:120])
        return "error"
    except TelegramForbiddenError:
        logger.info("cannot edit status message: bot was blocked or chat not found")
        return "forbidden"
    except TelegramAPIError as exc:
        logger.warning("edit_message_text failed: %s: %s", type(exc).__name__, str(exc)[:150])
        return "error"


async def safe_edit_text(
    bot: Bot,
    *,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    timeout: int = 20,
) -> bool:
    """Edit a status message; never let Telegram edit failures crash a job."""
    result = await edit_text_result(
        bot, chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup, timeout=timeout
    )
    return result in {"ok", "not_modified"}


async def answer_callback(
    callback: CallbackQuery,
    *,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    if callback.bot is None:
        return
    try:
        await callback.bot.answer_callback_query(
            callback_query_id=callback.id, text=text, show_alert=show_alert, request_timeout=10
        )
    except TelegramBadRequest:
        pass
    except TelegramAPIError as exc:
        logger.debug("answer_callback_query failed: %s", type(exc).__name__)


class ProgressReporter:
    """Throttled in-place status message editor.

    Progress lines arrive many times per second from yt-dlp/FFmpeg, but Telegram
    is updated at most once per ``interval`` seconds and only when the phase or
    percentage changed meaningfully. Phase transitions force an edit.
    """

    def __init__(
        self,
        bot: Bot,
        *,
        chat_id: int,
        message_id: int,
        lang: str,
        interval: float = 3.0,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.lang = lang
        self.interval = max(0.5, interval)
        # Kept on every progress edit (e.g. the Cancel button) and removed by
        # finish()/error/cancel callbacks.
        self.reply_markup = reply_markup
        self._last_edit_at = 0.0
        self._last_percent: float | None = None
        self._last_phase: str | None = None
        self._last_text: str | None = None
        self._last_markup_key: str | None = None
        self._closed = False
        self._lock = asyncio.Lock()
        self.updates_received = 0
        self.edits_attempted = 0
        self.edits_succeeded = 0

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Stop accepting updates (e.g. after cancellation)."""
        self._closed = True

    @staticmethod
    def _markup_key(markup: InlineKeyboardMarkup | None) -> str | None:
        return None if markup is None else markup.model_dump_json()

    async def update(self, update: ProgressUpdate, *, force: bool = False) -> None:
        if self._closed:
            return
        self.updates_received += 1
        now = time.monotonic()
        phase_changed = update.phase != self._last_phase
        enough_time = (now - self._last_edit_at) >= self.interval
        percent_changed = (
            update.percent is None
            or self._last_percent is None
            or abs(update.percent - self._last_percent) >= 3.0
            or update.percent >= 100.0
        )
        if not force and not phase_changed and not (enough_time and percent_changed):
            return
        text = progress_text(update, self.lang)
        await self._edit(text)
        self._last_phase = update.phase
        self._last_percent = update.percent
        self._last_edit_at = now

    async def _edit(self, text: str, *, reply_markup: InlineKeyboardMarkup | None | object = _KEEP) -> None:
        markup = reply_markup if isinstance(reply_markup, InlineKeyboardMarkup) or reply_markup is None else self.reply_markup
        markup_key = self._markup_key(markup)
        async with self._lock:
            if text == self._last_text and markup_key == self._last_markup_key:
                return
            self.edits_attempted += 1
            ok = await safe_edit_text(
                self.bot, chat_id=self.chat_id, message_id=self.message_id, text=text, reply_markup=markup
            )
            if ok:
                self.edits_succeeded += 1
                self._last_text = text
                self._last_markup_key = markup_key
                self._last_edit_at = time.monotonic()

    async def show_text(self, text: str, *, reply_markup: InlineKeyboardMarkup | None | object = _KEEP) -> None:
        await self._edit(text, reply_markup=reply_markup)

    async def finish(self, text: str, *, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        self._closed = True
        await self._edit(text, reply_markup=reply_markup)


class DeliveryService:
    """Sends the final file using the most appropriate Telegram method."""

    VIDEO_EXTS = {".mp4", ".m4v", ".mov"}
    AUDIO_EXTS = {".mp3", ".m4a"}

    def __init__(self, bot: Bot, settings: Settings) -> None:
        self.bot = bot
        self.settings = settings

    def _upload_timeout(self, size_bytes: int) -> int:
        size_mb = max(1.0, size_bytes / (1024 * 1024))
        # ~8s per MB gives headroom for slow VPS uplinks (50 MB -> 460s).
        return int(max(180, min(3600, size_mb * 8 + 60)))

    async def send_media(
        self,
        *,
        chat_id: int,
        path: Path,
        kind: str,  # "video" | "audio" | "file"
        display_title: str,
        label: str,
        ext: str,
        lang: str,
        duration: float | None = None,
        width: int | None = None,
        height: int | None = None,
        performer: str | None = None,
        token: CancellationToken | None = None,
    ) -> Message:
        if token is not None and token.cancelled:
            raise JobCancelledError("upload cancelled before start")
        size = path.stat().st_size
        if size > self.settings.max_output_bytes:
            raise OutputTooLargeError(
                "output exceeds Telegram upload limit",
                params={"limit_mb": self.settings.max_output_mb},
            )
        ext = ext.lower() if ext.startswith(".") else "." + ext.lower()
        caption_kind = "video" if kind == "video" else ("audio" if kind == "audio" else "file")
        caption = build_caption(kind=caption_kind, title=display_title, label=label, lang=lang)
        safe_stem = sanitize_filename(display_title, fallback="media", max_length=80)
        if safe_stem.lower().endswith(ext):
            safe_stem = safe_stem[: -len(ext)] or "media"
        filename = f"{safe_stem}{ext}"
        input_file = FSInputFile(path, filename=filename, chunk_size=256 * 1024)
        timeout = self._upload_timeout(size)

        async def _do_send() -> Message:
            try:
                if kind == "video" and ext in self.VIDEO_EXTS:
                    return await self._send(
                        lambda: self.bot.send_video(
                            chat_id=chat_id,
                            video=input_file,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            duration=int(duration) if duration else None,
                            width=width,
                            height=height,
                            supports_streaming=True,
                            request_timeout=timeout,
                        )
                    )
                if kind == "audio" and ext in self.AUDIO_EXTS:
                    return await self._send(
                        lambda: self.bot.send_audio(
                            chat_id=chat_id,
                            audio=input_file,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            duration=int(duration) if duration else None,
                            performer=(performer or "")[:64] or None,
                            title=(display_title or "")[:64] or None,
                            request_timeout=timeout,
                        )
                    )
                return await self._send(
                    lambda: self.bot.send_document(
                        chat_id=chat_id,
                        document=input_file,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        request_timeout=timeout,
                    )
                )
            except TelegramEntityTooLarge as exc:
                raise OutputTooLargeError(
                    f"Telegram rejected upload as too large: {exc}",
                    params={"limit_mb": self.settings.max_output_mb},
                ) from exc
            except TelegramBadRequest as exc:
                low = str(exc).lower()
                if "too big" in low or "too large" in low or "file is too large" in low:
                    raise OutputTooLargeError(
                        f"Telegram rejected upload as too large: {exc}",
                        params={"limit_mb": self.settings.max_output_mb},
                    ) from exc
                raise TelegramDeliveryError(f"send failed: {exc}") from exc
            except TelegramForbiddenError as exc:
                raise TelegramDeliveryError("user blocked the bot or chat is unavailable") from exc
            except TelegramAPIError as exc:
                raise TelegramDeliveryError(f"send failed: {type(exc).__name__}") from exc

        if token is None:
            return await _do_send()

        send_task = asyncio.create_task(_do_send())
        cancel_task = asyncio.create_task(token.wait())
        try:
            done, _pending = await asyncio.wait(
                {send_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if send_task in done:
                return send_task.result()
            # Cancellation arrived while uploading. Give the in-flight upload a
            # short grace window: if Telegram actually accepted the file we must
            # report success instead of a false "cancelled".
            try:
                message = await asyncio.wait_for(asyncio.shield(send_task), timeout=3.0)
                return message
            except (TimeoutError, asyncio.TimeoutError):
                send_task.cancel()
                try:
                    await send_task
                except BaseException:
                    pass
                raise JobCancelledError("upload cancelled")
            except asyncio.CancelledError:
                send_task.cancel()
                raise
            except Exception:
                # The upload itself failed; surface its error rather than cancel.
                raise
        finally:
            cancel_task.cancel()
            try:
                await cancel_task
            except BaseException:
                pass

    async def _send(self, factory: Callable[[], Awaitable[Message]]) -> Message:
        return await call_with_retry(factory, attempts=2, base_delay=1.0, max_delay=4.0)
