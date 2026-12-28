"""TTL/LRU cache and single-flight deduplication tests."""
from __future__ import annotations

import asyncio

import pytest

from mediabot.cache import AsyncTTLLRUCache, SingleFlight


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_cache_ttl_and_lru_eviction_and_stats() -> None:
    clock = FakeClock()
    cache = AsyncTTLLRUCache(maxsize=2, ttl=10, timer=clock)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1  # a becomes most recently used
    cache.set("c", 3)  # evicts b
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3
    assert cache.stats["hits"] == 3
    assert cache.stats["misses"] == 1
    assert cache.stats["size"] == 2
    clock.now += 11
    assert cache.get("a") is None
    assert len(cache) == 0


def test_cache_clear() -> None:
    cache = AsyncTTLLRUCache(maxsize=5, ttl=60)
    cache.set("x", object())
    assert cache.get("x") is not None
    cache.clear()
    assert cache.get("x") is None


async def test_singleflight_collapses_concurrent_calls() -> None:
    sf = SingleFlight()
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return "result"

    results = await asyncio.gather(*[sf.run("key", factory) for _ in range(8)])
    assert results == ["result"] * 8
    assert calls == 1
    assert sf.inflight_count == 0
    # Subsequent call runs again after completion.
    assert await sf.run("key", factory) == "result"
    assert calls == 2


async def test_singleflight_propagates_errors_and_cleans_up() -> None:
    sf = SingleFlight()
    calls = 0

    async def failing() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        raise ValueError("boom")

    results = await asyncio.gather(*[sf.run("k", failing) for _ in range(3)], return_exceptions=True)
    assert all(isinstance(r, ValueError) for r in results)
    assert calls == 1
    assert sf.inflight_count == 0


async def test_singleflight_waiter_cancel_does_not_cancel_shared_task() -> None:
    sf = SingleFlight()
    started = asyncio.Event()
    release = asyncio.Event()

    async def factory() -> str:
        started.set()
        await release.wait()
        return "done"

    t1 = asyncio.create_task(sf.run("k", factory))
    await started.wait()
    t2 = asyncio.create_task(sf.run("k", factory))
    await asyncio.sleep(0.01)
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    release.set()
    assert await t2 == "done"
    assert sf.inflight_count == 0


async def test_last_singleflight_waiter_waits_for_extraction_cleanup() -> None:
    flight = SingleFlight()
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def extract():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    waiter = asyncio.create_task(flight.run("cleanup", extract))
    await entered.wait()
    waiter.cancel()
    await cleaning.wait()
    try:
        await asyncio.wait({waiter}, timeout=0.1)
        assert not waiter.done()
    finally:
        release.set()
        await asyncio.gather(waiter, return_exceptions=True)
    assert flight.inflight_count == 0
