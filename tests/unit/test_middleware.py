"""Rate limiting middleware tests."""
from __future__ import annotations

import asyncio

from aiogram.methods import SendMessage
from aiogram.exceptions import TelegramRetryAfter

from mediabot.bot.middleware import UserRateLimiter
from mediabot.bot.telegram_ops import TelegramRateLimitMiddleware


def test_user_rate_limiter_burst_block_and_refill() -> None:
    limiter = UserRateLimiter(per_minute=60, burst=2)
    assert limiter.allow(1, now=100.0) == (True, 0)
    assert limiter.allow(1, now=100.0) == (True, 0)
    allowed, retry = limiter.allow(1, now=100.0)
    assert allowed is False and retry >= 1
    # Another user is unaffected.
    assert limiter.allow(2, now=100.0) == (True, 0)
    # After 1 second at 1 token/sec the bucket refills.
    assert limiter.allow(1, now=101.1) == (True, 0)


def test_warning_throttle() -> None:
    limiter = UserRateLimiter(per_minute=60, burst=1)
    assert limiter.should_warn(1, now=10.0) is True
    assert limiter.should_warn(1, now=11.0) is False
    assert limiter.should_warn(1, now=16.0) is True


async def test_telegram_request_middleware_retries_429() -> None:
    mw = TelegramRateLimitMiddleware(rate_per_second=1000, burst=10, max_retries=2)
    method = SendMessage(chat_id=1, text="hi")
    calls = 0

    async def make_request(bot, m):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramRetryAfter(method=m, message="flood", retry_after=0)
        return "ok"

    result = await mw(make_request, None, method)  # type: ignore[arg-type]
    assert result == "ok"
    assert calls == 2
    assert mw.stats["retries_429"] == 1
    assert mw.stats["requests"] == 2


async def test_telegram_request_middleware_token_bucket() -> None:
    mw = TelegramRateLimitMiddleware(rate_per_second=50, burst=2, max_retries=0)
    method = SendMessage(chat_id=1, text="hi")

    async def make_request(bot, m):
        return "ok"

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    for _ in range(4):
        assert await mw(make_request, None, method) == "ok"  # type: ignore[arg-type]
    elapsed = loop.time() - t0
    # 2 burst tokens + 2 more at 50/s => at least ~0.03s.
    assert elapsed >= 0.02
    assert mw.stats["requests"] == 4
