"""Incoming update middleware: dedupe, per-user navigation rate limiting.

Two independent buckets exist per user:

* ``interactive`` — navigation (callbacks, plain text). Generous limits so
  normal menu use never trips it; it only stops floods.
* ``actions`` — expensive operations (URL analysis, file uploads). Checked by
  the handlers right before doing the work, never on /start or /language.

Commands are exempt from both buckets: pressing /start or /language is normal
usage, not abuse. Duplicate Telegram deliveries (same ``update_id``) and rapid
double-taps on the same inline button are dropped before any handler runs.
"""
from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from ..i18n import t
from .sessions import SessionStore
from .telegram_ops import answer_callback


class UserRateLimiter:
    """In-memory token bucket per user (burst + refill per minute)."""

    def __init__(self, *, per_minute: int, burst: int) -> None:
        self.rate_per_second = per_minute / 60.0
        self.capacity = float(max(1, burst))
        self._buckets: dict[int, tuple[float, float]] = {}  # user -> (tokens, last_ts)
        self._last_warning: dict[int, float] = {}

    def allow(self, user_id: int, now: float | None = None) -> tuple[bool, int]:
        now = time.monotonic() if now is None else now
        tokens, last = self._buckets.get(user_id, (self.capacity, now))
        tokens = min(self.capacity, tokens + max(0.0, now - last) * self.rate_per_second)
        if tokens >= 1.0:
            self._buckets[user_id] = (tokens - 1.0, now)
            allowed, retry = True, 0
        else:
            self._buckets[user_id] = (tokens, now)
            allowed, retry = False, max(1, math.ceil((1.0 - tokens) / self.rate_per_second))
        if len(self._buckets) > 5000:
            cutoff = now - 3600
            for uid in [u for u, (_tok, ts) in self._buckets.items() if ts < cutoff]:
                self._buckets.pop(uid, None)
                self._last_warning.pop(uid, None)
        return allowed, retry

    def should_warn(self, user_id: int, now: float | None = None) -> bool:
        """Throttle rate-limit warnings to at most one per 5 seconds per user."""
        now = time.monotonic() if now is None else now
        last = self._last_warning.get(user_id, -1e9)
        if now - last < 5.0:
            return False
        self._last_warning[user_id] = now
        return True


class IncomingRateLimitMiddleware(BaseMiddleware):
    def __init__(
        self,
        limiter: UserRateLimiter,
        sessions: SessionStore,
        *,
        dedupe_size: int = 2048,
        callback_dedupe_seconds: float = 1.2,
    ) -> None:
        # ``limiter`` is the interactive (navigation) bucket.
        self.limiter = limiter
        self.sessions = sessions
        self.dedupe_size = dedupe_size
        self.callback_dedupe_seconds = callback_dedupe_seconds
        self._seen_updates: OrderedDict[int, float] = OrderedDict()
        self.last_update_id: int | None = None
        self._recent_callbacks: dict[tuple[int, int, str, int], float] = {}
        self.stats = {
            "duplicate_updates": 0,
            "duplicate_callbacks": 0,
            "interactive_blocked": 0,
            "commands_passed": 0,
        }

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None) or data.get("event_from_user")
        if user is None:
            return await handler(event, data)

        now = time.monotonic()

        # 1) Drop duplicate deliveries of the same Telegram update (polling
        #    reconnects / restarts may redeliver updates that were not confirmed).
        update = data.get("event_update")
        update_id = getattr(update, "update_id", None)
        if update_id is not None:
            if update_id in self._seen_updates:
                self.stats["duplicate_updates"] += 1
                return None
            self._seen_updates[update_id] = now
            if self.last_update_id is None or update_id > self.last_update_id:
                self.last_update_id = update_id
            if len(self._seen_updates) > self.dedupe_size:
                self._seen_updates.popitem(last=False)

        # 2) Drop rapid double-taps on the same inline button. Cancel buttons
        #    are exempt: pressing cancel twice must still answer informatively.
        if isinstance(event, CallbackQuery) and not (event.data or "").startswith(("jc:", "cx:")):
            message = event.message if isinstance(event.message, Message) else None
            chat = message.chat.id if message is not None else 0
            key = (user.id, chat, event.data or "", message.message_id if message else 0)
            last = self._recent_callbacks.get(key)
            if last is not None and now - last < self.callback_dedupe_seconds:
                self.stats["duplicate_callbacks"] += 1
                await answer_callback(event)  # acknowledge silently, do not re-run
                return None
            self._recent_callbacks[key] = now
            if len(self._recent_callbacks) > 2000:
                cutoff = now - self.callback_dedupe_seconds
                for k in [k for k, ts in self._recent_callbacks.items() if ts < cutoff]:
                    self._recent_callbacks.pop(k, None)

        # 3) Commands are never treated as abuse.
        if isinstance(event, Message) and (event.text or "").lstrip().startswith("/"):
            self.stats["commands_passed"] += 1
            return await handler(event, data)

        # 4) Generous navigation bucket for callbacks and plain messages.
        allowed, retry_after = self.limiter.allow(user.id)
        if allowed:
            return await handler(event, data)

        self.stats["interactive_blocked"] += 1
        lang = self.sessions.get_language(user.id)
        text = t(lang, "error_rate_limited", seconds=retry_after)
        if isinstance(event, CallbackQuery):
            await answer_callback(event, text=text, show_alert=True)
        elif isinstance(event, Message) and self.limiter.should_warn(user.id):
            try:
                await event.answer(text)
            except TelegramAPIError:
                pass
        return None
