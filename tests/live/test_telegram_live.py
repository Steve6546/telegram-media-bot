"""Live Telegram Bot API tests using the real token from the local .env.

The token is never printed or written to test output. Tests that send messages
require TELEGRAM_TEST_CHAT_ID (a chat that has started the bot) and clean up
after themselves. If the chat id is missing, sending tests are skipped clearly.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from mediabot.app import create_bot
from mediabot.bot.telegram_ops import DeliveryService
from mediabot.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _read_env_value(key: str) -> str | None:
    if os.environ.get(key):
        return os.environ[key]
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith(key + "="):
            value = line.split("=", 1)[1].strip()
            return value or None
    return None


def _live_settings() -> Settings:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        pytest.skip("no local .env with a real Telegram token")
    try:
        return Settings(_env_file=env_path)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"cannot load live settings: {type(exc).__name__}")


@pytest.fixture
def live_settings() -> Settings:
    return _live_settings()


@pytest.fixture
def test_chat_id() -> int:
    raw = _read_env_value("TELEGRAM_TEST_CHAT_ID")
    if not raw:
        pytest.skip("TELEGRAM_TEST_CHAT_ID is not configured; live send tests skipped")
    try:
        return int(raw)
    except ValueError:
        pytest.skip("TELEGRAM_TEST_CHAT_ID is not a numeric chat id")


@pytest.mark.telegram_live
async def test_live_get_me_and_webhook_info(live_settings: Settings) -> None:
    bot = create_bot(live_settings)
    try:
        me = await bot.get_me()
        assert me.is_bot and me.username and me.id > 0
        info = await bot.get_webhook_info()
        assert info is not None
    finally:
        await bot.session.close()


@pytest.mark.telegram_live
async def test_live_edit_message_removes_inline_keyboard(live_settings: Settings, test_chat_id: int) -> None:
    bot = create_bot(live_settings)
    sent = None
    try:
        sent = await bot.send_message(test_chat_id, "🧪 اختبار واجهة: تعديل الرسالة وإزالة الأزرار")
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="زر تجريبي", callback_data="noop:1")]])
        edited1 = await bot.edit_message_text(
            chat_id=test_chat_id, message_id=sent.message_id, text="🧪 اختبار واجهة: مع زر", reply_markup=markup
        )
        assert edited1.reply_markup is not None
        edited2 = await bot.edit_message_text(
            chat_id=test_chat_id, message_id=sent.message_id, text="🧪 اختبار واجهة: بدون زر", reply_markup=None
        )
        assert edited2.reply_markup is None
    finally:
        if sent is not None:
            try:
                await bot.delete_message(test_chat_id, sent.message_id)
            except TelegramAPIError:
                pass
        await bot.session.close()


@pytest.mark.telegram_live
async def test_live_delivery_service_sends_real_files(
    live_settings: Settings, test_chat_id: int, sample_video: Path, sample_audio: Path, sample_wav: Path
) -> None:
    bot = create_bot(live_settings)
    delivery = DeliveryService(bot, live_settings)
    sent_ids: list[int] = []
    try:
        msg_video = await delivery.send_media(
            chat_id=test_chat_id, path=sample_video, kind="video", display_title="اختبار حي",
            label="فيديو 320×240", ext=".mp4", lang="ar", duration=3, width=320, height=240,
        )
        sent_ids.append(msg_video.message_id)
        assert msg_video.video is not None

        msg_audio = await delivery.send_media(
            chat_id=test_chat_id, path=sample_audio, kind="audio", display_title="اختبار صوت",
            label="MP3", ext=".mp3", lang="ar", duration=3, performer="MediaBot",
        )
        sent_ids.append(msg_audio.message_id)
        assert msg_audio.audio is not None

        msg_doc = await delivery.send_media(
            chat_id=test_chat_id, path=sample_wav, kind="audio", display_title="اختبار WAV",
            label="WAV", ext=".wav", lang="ar", duration=2,
        )
        sent_ids.append(msg_doc.message_id)
        assert msg_doc.document is not None
    finally:
        for message_id in sent_ids:
            try:
                await bot.delete_message(test_chat_id, message_id)
            except TelegramAPIError:
                pass
        await bot.session.close()


@pytest.mark.telegram_live
async def test_live_receive_file_via_get_file_and_download(
    live_settings: Settings, test_chat_id: int, sample_audio: Path, tmp_path: Path
) -> None:
    """Real cloud Bot API round-trip: send a file, resolve getFile, download its bytes."""
    bot = create_bot(live_settings)
    sent = None
    try:
        sent = await bot.send_audio(
            test_chat_id,
            FSInputFile(sample_audio, filename="receive_probe.mp3"),
            caption="🧪 اختبار استلام ملف من Telegram",
        )
        assert sent.audio is not None
        file_info = await bot.get_file(sent.audio.file_id)
        assert file_info.file_path
        assert file_info.file_size == sample_audio.stat().st_size
        destination = tmp_path / "received.mp3"
        await bot.download_file(file_info.file_path, destination=destination)
        assert destination.stat().st_size == sample_audio.stat().st_size
        assert destination.read_bytes() == sample_audio.read_bytes()
    finally:
        if sent is not None:
            try:
                await bot.delete_message(test_chat_id, sent.message_id)
            except TelegramAPIError:
                pass
        await bot.session.close()


@pytest.mark.telegram_live
async def test_live_bot_info_via_get_chat(live_settings: Settings, test_chat_id: int) -> None:
    bot = create_bot(live_settings)
    try:
        chat = await bot.get_chat(test_chat_id)
        assert chat.id == test_chat_id
    finally:
        await bot.session.close()


@pytest.mark.telegram_live
def test_doctor_cli_does_not_leak_real_token() -> None:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        pytest.skip("no local .env with a real Telegram token")
    settings = _live_settings()
    token = settings.token
    proc = subprocess.run(
        [sys.executable, "-m", "mediabot", "doctor"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output
    assert token not in output
    assert settings.token.split(":", 1)[1] not in output
    assert "Telegram getMe: OK" in output
