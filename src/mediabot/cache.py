"""TTL + LRU cache, single-flight deduplication and bounded info-JSON cache."""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from cachetools import TTLCache

from .errors import JobCancelledError

T = TypeVar("T")


class AsyncTTLLRUCache:
    """Small synchronous wrapper around cachetools.TTLCache (event-loop safe).

    Used for URL analysis results. Entries expire after ``ttl`` seconds and the
    least-recently-used entry is evicted when ``maxsize`` is exceeded.
    """

    def __init__(self, maxsize: int, ttl: float, *, timer: Callable[[], float] | None = None) -> None:
        kwargs: dict[str, Any] = {"maxsize": maxsize, "ttl": ttl}
        if timer is not None:
            kwargs["timer"] = timer
        self._cache: TTLCache[str, Any] = TTLCache(**kwargs)
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        try:
            value = self._cache[key]
        except KeyError:
            self.misses += 1
            return None
        self.hits += 1
        return value

    def set(self, key: str, value: Any) -> None:
        self._cache[key] = value

    def clear(self) -> None:
        self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "size": len(self._cache),
            "maxsize": int(self._cache.maxsize),
        }


class InfoJsonCache:
    """Bounded, TTL-limited cache of raw yt-dlp info JSON documents.

    A YouTube info JSON is ~90-500 KB, so this cache is limited both by entry
    count and by total bytes to keep RAM usage predictable. It lets a download
    reuse the extraction result via ``--load-info-json`` instead of repeating
    the slow extractor round-trips.
    """

    def __init__(
        self,
        *,
        max_entries: int,
        max_total_bytes: int,
        max_item_bytes: int = 4 * 1024 * 1024,
        ttl: float = 600.0,
        timer: Callable[[], float] | None = None,
    ) -> None:
        self.max_entries = max(0, int(max_entries))
        self.max_total_bytes = max(0, int(max_total_bytes))
        self.max_item_bytes = max(1, int(max_item_bytes))
        self.ttl = float(ttl)
        self._timer = timer or time.monotonic
        self._items: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._total = 0
        self.hits = 0
        self.misses = 0

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, (expires, _data) in self._items.items() if expires <= now]
        for key in expired:
            _, data = self._items.pop(key)
            self._total -= len(data)

    def get(self, key: str) -> bytes | None:
        now = self._timer()
        entry = self._items.get(key)
        if entry is None:
            self.misses += 1
            return None
        expires, data = entry
        if expires <= now:
            self._items.pop(key, None)
            self._total -= len(data)
            self.misses += 1
            return None
        self._items.move_to_end(key)
        self.hits += 1
        return data

    def set(self, key: str, data: bytes) -> bool:
        if self.max_entries <= 0 or self.max_total_bytes <= 0:
            return False
        if not data or len(data) > self.max_item_bytes:
            return False
        now = self._timer()
        self._evict_expired(now)
        old = self._items.pop(key, None)
        if old is not None:
            self._total -= len(old[1])
        self._items[key] = (now + self.ttl, data)
        self._total += len(data)
        while self._items and (len(self._items) > self.max_entries or self._total > self.max_total_bytes):
            _, evicted = self._items.popitem(last=False)
            self._total -= len(evicted[1])
        return True

    def discard_if_current(self, key: str, data: bytes) -> None:
        """A delayed retry must not evict a newer extraction of the same URL."""
        entry = self._items.get(key)
        if entry is not None and entry[1] is data:
            del self._items[key]
            self._total -= len(data)

    def clear(self) -> None:
        self._items.clear()
        self._total = 0

    @property
    def total_bytes(self) -> int:
        return self._total

    @property
    def stats(self) -> dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "entries": len(self._items),
            "total_bytes": self._total,
        }


class _Flight:
    __slots__ = ("task", "waiters")

    def __init__(self, task: asyncio.Future[Any]) -> None:
        self.task = task
        self.waiters = 0


class SingleFlight:
    """Collapse concurrent identical async calls into one in-flight task.

    Waiters are reference-counted: cancelling one waiter does not disturb the
    others, and if the last waiter leaves (or its cancellation token fires)
    the shared task is cancelled so its subprocess does not keep running.
    """

    def __init__(self) -> None:
        self._inflight: dict[str, _Flight] = {}

    @property
    def inflight_count(self) -> int:
        return len(self._inflight)

    async def run(
        self,
        key: str,
        factory: Callable[[], Awaitable[T]],
        *,
        token: Any | None = None,
    ) -> T:
        flight = self._inflight.get(key)
        if flight is None or flight.task.done():
            flight = _Flight(asyncio.ensure_future(factory()))
            self._inflight[key] = flight

            def _cleanup(done: asyncio.Future[Any], k: str = key) -> None:
                current = self._inflight.get(k)
                if current is not None and current.task is done:
                    self._inflight.pop(k, None)
                if not done.cancelled():
                    # Mark any exception as retrieved even if every waiter left.
                    try:
                        done.exception()
                    except BaseException:  # pragma: no cover - defensive
                        pass

            flight.task.add_done_callback(_cleanup)

        flight.waiters += 1
        try:
            if token is None:
                # Shield so one cancelled waiter does not cancel the shared work.
                return await asyncio.shield(flight.task)
            if token.cancelled:
                raise JobCancelledError("operation cancelled")
            wait_task = asyncio.create_task(token.wait())
            try:
                done, _pending = await asyncio.wait(
                    {flight.task, wait_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if flight.task in done:
                    return flight.task.result()
                raise JobCancelledError("operation cancelled")
            finally:
                wait_task.cancel()
                try:
                    await wait_task
                except BaseException:
                    pass
        finally:
            flight.waiters -= 1
            if flight.waiters <= 0 and not flight.task.done():
                if self._inflight.get(key) is flight:
                    self._inflight.pop(key, None)
                flight.task.cancel()
                # The final waiter owns teardown too, including subprocess reaping.
                await asyncio.gather(flight.task, return_exceptions=True)
