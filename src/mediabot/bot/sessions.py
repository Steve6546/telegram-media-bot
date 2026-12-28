"""Per-user UI session state (menus) and language preferences.

Only menus that have not started a job live here. Starting a job transfers the
work directory to the task queue, which owns cleanup from then on.
"""
from __future__ import annotations

import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

from ..i18n import pick_language
from ..models import MediaInfo, MediaProbe
from ..storage import StorageManager


@dataclass(slots=True)
class UrlMenuState:
    sid: str
    user_id: int
    chat_id: int
    lang: str
    info: MediaInfo
    created_at: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class UploadMenuState:
    sid: str
    user_id: int
    chat_id: int
    lang: str
    workdir: Path
    input_path: Path
    probe: MediaProbe
    display_name: str
    title: str
    created_at: float = field(default_factory=time.monotonic)


MenuState = UrlMenuState | UploadMenuState


class SessionStore:
    def __init__(
        self,
        *,
        storage: StorageManager,
        default_language: str = "ar",
        max_menus_per_user: int = 3,
        menu_ttl_seconds: int = 1800,
    ) -> None:
        self.storage = storage
        self.default_language = default_language
        self.max_menus_per_user = max_menus_per_user
        self.menu_ttl_seconds = menu_ttl_seconds
        self._languages: dict[int, str] = {}
        self._menus: dict[str, MenuState] = {}
        self._user_menus: dict[int, deque[str]] = defaultdict(deque)
        # Last command per user: (command key, monotonic timestamp).
        self._last_command: dict[int, tuple[str, float]] = {}

    # --- language ---------------------------------------------------------
    def get_language(self, user_id: int) -> str:
        return self._languages.get(user_id, pick_language(self.default_language))

    def set_language(self, user_id: int, lang: str) -> str:
        chosen = pick_language(lang, self.default_language)
        self._languages[user_id] = chosen
        return chosen

    # --- commands ---------------------------------------------------------
    def should_handle_command(self, user_id: int, key: str, *, window: float = 2.0) -> bool:
        """Drop an immediate repeat of the *same* command (double-tapped /start).

        A different command in between (e.g. /start -> /language -> /start)
        resets the debounce so legitimate sequences are never swallowed.
        """
        now = time.monotonic()
        last = self._last_command.get(user_id)
        if last is not None and last[0] == key and now - last[1] < window:
            return False
        self._last_command[user_id] = (key, now)
        if len(self._last_command) > 5000:
            cutoff = now - max(window, 10.0)
            for stale in [k for k, (_key, ts) in self._last_command.items() if ts < cutoff]:
                self._last_command.pop(stale, None)
        return True

    # --- menus ------------------------------------------------------------
    def _new_sid(self) -> str:
        for _ in range(20):
            sid = secrets.token_hex(4)
            if sid not in self._menus:
                return sid
        return secrets.token_hex(8)  # pragma: no cover - astronomically unlikely

    def _remove(self, sid: str) -> MenuState | None:
        state = self._menus.pop(sid, None)
        if state is None:
            return None
        queue = self._user_menus.get(state.user_id)
        if queue is not None:
            try:
                queue.remove(sid)
            except ValueError:
                pass
            if not queue:
                self._user_menus.pop(state.user_id, None)
        return state

    async def _cleanup_workdir(self, state: MenuState) -> None:
        if isinstance(state, UploadMenuState):
            await self.storage.cleanup_job(state.workdir)

    def _is_expired(self, state: MenuState, now: float) -> bool:
        return (now - state.created_at) > self.menu_ttl_seconds

    async def add_url_menu(
        self, *, user_id: int, chat_id: int, lang: str, info: MediaInfo
    ) -> UrlMenuState:
        state = UrlMenuState(sid=self._new_sid(), user_id=user_id, chat_id=chat_id, lang=lang, info=info)
        await self._add(state)
        return state

    async def add_upload_menu(
        self,
        *,
        user_id: int,
        chat_id: int,
        lang: str,
        workdir: Path,
        input_path: Path,
        probe: MediaProbe,
        display_name: str,
        title: str,
    ) -> UploadMenuState:
        state = UploadMenuState(
            sid=self._new_sid(),
            user_id=user_id,
            chat_id=chat_id,
            lang=lang,
            workdir=workdir,
            input_path=input_path,
            probe=probe,
            display_name=display_name,
            title=title,
        )
        await self._add(state)
        return state

    async def _add(self, state: MenuState) -> None:
        self._menus[state.sid] = state
        queue = self._user_menus[state.user_id]
        queue.append(state.sid)
        # Evict oldest menus beyond the per-user cap (and clean pending uploads).
        while len(queue) > self.max_menus_per_user:
            old_sid = queue[0]
            old = self._remove(old_sid)
            if old is not None:
                await self._cleanup_workdir(old)

    async def get_menu(self, sid: str, user_id: int) -> MenuState | None:
        state = self._menus.get(sid)
        if state is None or state.user_id != user_id:
            return None
        if self._is_expired(state, time.monotonic()):
            self._remove(sid)
            await self._cleanup_workdir(state)
            return None
        return state

    async def pop_menu(self, sid: str, user_id: int) -> MenuState | None:
        state = self._menus.get(sid)
        if state is None or state.user_id != user_id:
            return None
        if self._is_expired(state, time.monotonic()):
            self._remove(sid)
            await self._cleanup_workdir(state)
            return None
        return self._remove(sid)

    async def clear_user(self, user_id: int) -> int:
        sids = list(self._user_menus.get(user_id, ()))
        count = 0
        for sid in sids:
            state = self._remove(sid)
            if state is not None:
                await self._cleanup_workdir(state)
                count += 1
        return count

    async def prune_expired(self) -> int:
        now = time.monotonic()
        expired = [state for state in self._menus.values() if self._is_expired(state, now)]
        for state in expired:
            removed = self._remove(state.sid)
            if removed is not None:
                await self._cleanup_workdir(removed)
        return len(expired)

    async def clear_all(self) -> int:
        count = 0
        for state in list(self._menus.values()):
            removed = self._remove(state.sid)
            if removed is not None:
                await self._cleanup_workdir(removed)
                count += 1
        return count

    @property
    def menu_count(self) -> int:
        return len(self._menus)
