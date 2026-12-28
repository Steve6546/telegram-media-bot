"""Shared test helpers: settings factory, fake Telegram transport, test app."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods.base import TelegramMethod, TelegramType
from aiogram.types import (
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)

from mediabot.app import build_dispatcher, create_services
from mediabot.bot.handlers import BotServices
from mediabot.config import Settings
from mediabot.ffmpeg import FFmpegCapabilities

TEST_TOKEN = "123456789:TEST_TOKEN_abcdefghijklmnopqrstuvwxyz"
BOT_USER_ID = 999000111


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    params: dict[str, Any] = {
        "_env_file": None,
        "telegram_bot_token": TEST_TOKEN,
        "storage_dir": tmp_path / "data",
        "max_concurrent_jobs": 2,
        "queue_max_size": 10,
        "max_active_jobs_per_user": 1,
        "min_free_disk_mb": 16,
        "progress_update_interval_seconds": 0.5,
        "ytdlp_timeout_seconds": 45,
        "download_timeout_seconds": 60,
        "conversion_timeout_seconds": 120,
        "cleanup_interval_seconds": 10,
        # Keep the limiter out of the way for handler-flow tests; limiter behavior has its own tests.
        "user_rate_limit_per_minute": 600,
        "user_rate_burst": 100,
    }
    params.update(overrides)
    return Settings(**params)


class FakeTelegramSession(BaseSession):
    """In-memory Telegram transport used only for handler-flow tests.

    All media work (yt-dlp, ffprobe, FFmpeg) still runs for real; this class
    replaces only the network calls to api.telegram.org. Live Telegram calls are
    covered separately by tests marked ``telegram_live``.
    """

    def __init__(self) -> None:
        super().__init__(
            api=TelegramAPIServer.from_base("http://fake.telegram.local", is_local=True),
            timeout=5.0,
        )
        self.calls: list[Any] = []
        self.files: dict[str, Path] = {}
        self._next_id = 5000
        self._next_update = 1
        self._me = User(id=BOT_USER_ID, is_bot=True, first_name="MediaBot", username="mediabot_test_bot")

    def next_update_id(self) -> int:
        value = self._next_update
        self._next_update += 1
        return value

    def methods(self, name: str) -> list[Any]:
        return [call for call in self.calls if type(call).__name__ == name]

    async def make_request(
        self, bot: Bot, method: TelegramMethod[TelegramType], timeout: float | None = None
    ) -> Any:
        self.calls.append(method)
        name = type(method).__name__
        if name == "GetMe":
            return self._me
        if name == "SendMessage":
            self._next_id += 1
            return Message(
                message_id=self._next_id,
                date=datetime.now(timezone.utc),
                chat=Chat(id=method.chat_id, type="private"),
                from_user=self._me,
                text=method.text or "",
            )
        if name in {"SendVideo", "SendAudio", "SendDocument"}:
            self._next_id += 1
            return Message(
                message_id=self._next_id,
                date=datetime.now(timezone.utc),
                chat=Chat(id=method.chat_id, type="private"),
                from_user=self._me,
            )
        if name == "GetFile":
            path = self.files.get(method.file_id)
            if path is None:
                raise TelegramBadRequest(method=method, message="Bad Request: invalid file_id")
            return SimpleNamespace(
                file_id=method.file_id,
                file_unique_id=f"uniq_{method.file_id}",
                file_path=str(path),
                file_size=path.stat().st_size,
            )
        if name == "EditMessageText":
            return True
        if name == "AnswerCallbackQuery":
            return True
        if name == "SetMyCommands":
            return True
        if name == "DeleteWebhook":
            return True
        if name == "GetMyCommands":
            return []
        return True

    async def stream_content(self, url: str, **kwargs: Any):  # pragma: no cover - local mode used
        if False:
            yield b""

    async def close(self) -> None:
        return None


@dataclass
class TestApp:
    __test__ = False  # not a pytest test class

    session: FakeTelegramSession
    settings: Settings
    bot: Bot
    services: BotServices
    dp: Dispatcher

    async def close(self) -> None:
        await self.services.queue.stop()
        await self.services.downloads.ytdlp.close()
        await self.services.sessions.clear_all()
        await self.services.storage.cleanup_stale(max_age_seconds=0)
        await self.bot.session.close()

    async def wait_for_user_idle(self, user_id: int, timeout: float = 45.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        # Let the dispatcher finish scheduling the handler before checking the queue.
        await asyncio.sleep(0.15)
        idle_streak = 0
        while loop.time() < deadline:
            if not self.services.queue.active_for_user(user_id) and self.services.queue.queued_count == 0:
                idle_streak += 1
                if idle_streak >= 3:
                    return
            else:
                idle_streak = 0
            await asyncio.sleep(0.05)
        raise AssertionError(f"jobs for user {user_id} did not finish within {timeout}s")


@asynccontextmanager
async def open_test_app(
    tmp_path: Path, caps: FFmpegCapabilities, **overrides: Any
):
    session = FakeTelegramSession()
    settings = make_settings(tmp_path, **overrides)
    bot = Bot(
        token=settings.token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    services = await create_services(settings, bot, caps)
    dp = build_dispatcher(services)
    services.queue.start()
    app = TestApp(session=session, settings=settings, bot=bot, services=services, dp=dp)
    try:
        yield app
    finally:
        await app.close()


async def feed_text(
    app: TestApp,
    text: str,
    *,
    user_id: int = 1001,
    chat_id: int | None = None,
    chat_type: str = "private",
    first_name: str = "Tester",
) -> Message:
    message = Message(
        message_id=app.session.next_update_id() + 100,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id if chat_id is not None else user_id, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name=first_name),
        text=text,
    )
    await app.dp.feed_update(app.bot, Update(update_id=app.session.next_update_id(), message=message))
    return message


async def feed_upload(
    app: TestApp,
    *,
    kind: str,  # video | audio | document | animation
    file_id: str,
    local_path: Path,
    file_name: str | None = None,
    mime_type: str | None = None,
    file_size: int | None = None,
    duration: int = 3,
    user_id: int = 1001,
) -> Message:
    app.session.files[file_id] = local_path
    now = datetime.now(timezone.utc)
    kwargs: dict[str, Any] = {"file_id": file_id, "file_unique_id": f"uniq_{file_id}", "file_size": file_size or local_path.stat().st_size}
    if kind == "video":
        kwargs.update({"width": 320, "height": 240, "duration": duration, "file_name": file_name, "mime_type": mime_type})
        message = Message(
            message_id=app.session.next_update_id() + 200,
            date=now,
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Tester"),
            video=kwargs,  # type: ignore[arg-type]
        )
    elif kind == "audio":
        kwargs.update({"duration": duration, "file_name": file_name, "mime_type": mime_type, "title": "tone"})
        message = Message(
            message_id=app.session.next_update_id() + 200,
            date=now,
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Tester"),
            audio=kwargs,  # type: ignore[arg-type]
        )
    elif kind == "animation":
        kwargs.update({"width": 320, "height": 240, "duration": duration, "file_name": file_name, "mime_type": mime_type})
        message = Message(
            message_id=app.session.next_update_id() + 200,
            date=now,
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Tester"),
            animation=kwargs,  # type: ignore[arg-type]
        )
    else:
        kwargs.update({"file_name": file_name, "mime_type": mime_type})
        message = Message(
            message_id=app.session.next_update_id() + 200,
            date=now,
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Tester"),
            document=kwargs,  # type: ignore[arg-type]
        )
    await app.dp.feed_update(app.bot, Update(update_id=app.session.next_update_id(), message=message))
    return message


async def feed_callback(
    app: TestApp,
    data: str,
    *,
    user_id: int = 1001,
    chat_id: int | None = None,
    chat_type: str = "private",
    message_id: int = 5001,
) -> None:
    message = Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id if chat_id is not None else user_id, type=chat_type),
        from_user=User(id=BOT_USER_ID, is_bot=True, first_name="MediaBot"),
        text="menu",
    )
    callback = CallbackQuery(
        id=f"cb_{app.session.next_update_id()}",
        from_user=User(id=user_id, is_bot=False, first_name="Tester"),
        chat_instance="test-instance",
        message=message,
        data=data,
    )
    await app.dp.feed_update(app.bot, Update(update_id=app.session.next_update_id(), callback_query=callback))


def last_edit_text(app: TestApp) -> str | None:
    edits = app.session.methods("EditMessageText")
    return edits[-1].text if edits else None


def last_callback_answer(app: TestApp) -> Any:
    answers = app.session.methods("AnswerCallbackQuery")
    return answers[-1] if answers else None
