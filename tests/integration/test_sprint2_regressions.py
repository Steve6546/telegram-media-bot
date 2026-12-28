"""Sprint 2 regression tests: rate limiting, lifecycle, cancellation, ordering."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path

from aiogram.types import Chat, Message, Update, User

from mediabot.errors import JobCancelledError
from mediabot.models import MediaFormat, MediaInfo
from mediabot.task_queue import JobState

from tests.support import (
    TestApp,
    feed_callback,
    feed_text,
    feed_upload,
    last_callback_answer,
    last_edit_text,
    open_test_app,
)


def _menu_buttons(app: TestApp):
    edits = app.session.methods("EditMessageText")
    assert edits, "expected an edited menu message"
    markup = edits[-1].reply_markup
    assert markup is not None, "expected an inline keyboard"
    return [b for row in markup.inline_keyboard for b in row]


def _sid_from_last_menu(app: TestApp) -> str:
    for button in _menu_buttons(app):
        if button.callback_data and ":" in button.callback_data:
            parts = button.callback_data.split(":")
            if len(parts) >= 2:
                return parts[1]
    raise AssertionError("no sid found in menu keyboard")


def _fake_info(url: str = "https://example.com/video") -> MediaInfo:
    fmt = MediaFormat(format_id="18", ext="mp4", width=1280, height=720, vcodec="avc1", acodec="mp4a")
    return MediaInfo(
        url=url, extractor="Generic", title="clip", uploader=None, duration=5.0, is_live=False,
        formats=(fmt,), heights=(720,), best_height=720, has_video=True, has_audio=True,
    )


async def _wait_until(predicate, timeout: float = 20.0, interval: float = 0.02):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(interval)
    raise AssertionError("condition not met before timeout")


def _texts(app: TestApp) -> list[str]:
    return [m.text or "" for m in app.session.methods("SendMessage")]


async def test_duplicate_update_id_is_processed_once(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps) as app:
        message = Message(
            message_id=9001,
            date=datetime.now(timezone.utc),
            chat=Chat(id=1001, type="private"),
            from_user=User(id=1001, is_bot=False, first_name="Tester"),
            text="/help",
        )
        update = Update(update_id=777001, message=message)
        await app.dp.feed_update(app.bot, update)
        await app.dp.feed_update(app.bot, update)  # Telegram redelivery after reconnect
        assert len(app.session.methods("SendMessage")) == 1


async def test_repeated_start_and_language_never_rate_limited(tmp_path, caps) -> None:
    async with open_test_app(
        tmp_path, caps,
        user_rate_burst=1, user_rate_limit_per_minute=1,
        interactive_rate_burst=4, interactive_rate_limit_per_minute=10,
    ) as app:
        for _ in range(5):
            await feed_text(app, "/start")
        await feed_text(app, "/language")
        await feed_text(app, "/help")
        await feed_text(app, "/status")
        # Double-tapped /start produces one welcome, not five.
        welcomes = [t for t in _texts(app) if "أهلاً بك" in t or "Welcome" in t]
        assert len(welcomes) == 1
        # Each /language prompt is a new message in real Telegram, so use
        # distinct message ids here (the same button on the same message is a
        # double-tap and is intentionally deduplicated).
        await feed_callback(app, "lg:en", message_id=5001)
        await feed_callback(app, "lg:ar", message_id=5002)
        await feed_callback(app, "lg:en", message_id=5003)
        await feed_text(app, "/language")
        await feed_text(app, "/start")

        assert not any("طلبات كثيرة" in t for t in _texts(app))
        assert not any(
            a.text and "طلبات كثيرة" in a.text for a in app.session.methods("AnswerCallbackQuery")
        )
        welcomes = [t for t in _texts(app) if "أهلاً بك" in t or "Welcome" in t]
        assert len(welcomes) == 2  # the later explicit /start answers in English
        assert app.services.sessions.get_language(1001) == "en"


async def test_fast_language_switch_does_not_affect_running_job(tmp_path, caps, sample_long_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="lang1", local_path=sample_long_video, file_name="clip.mp4",
            mime_type="video/mp4",
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid}")
        await feed_callback(app, f"vf:{sid}:webm")
        await _wait_until(lambda: app.services.queue.active_for_user(1001), timeout=10)
        # Switch language twice while the conversion is running.
        await feed_callback(app, "lg:en")
        await feed_callback(app, "lg:ar")
        await feed_callback(app, "lg:en")
        await app.wait_for_user_idle(1001, timeout=60)
        assert app.services.queue.stats["completed"] == 1
        assert "File sent successfully" in (last_edit_text(app) or "") or "تم إرسال الملف بنجاح" in (last_edit_text(app) or "")
        assert len(app.session.methods("SendDocument")) == 1


async def test_cancel_during_analysis(tmp_path, caps, monkeypatch) -> None:
    async with open_test_app(tmp_path, caps) as app:
        started = asyncio.Event()

        async def slow_analyze(url, *, token=None, trace=None):
            started.set()
            assert token is not None
            await token.wait()
            raise JobCancelledError("analysis cancelled")

        monkeypatch.setattr(app.services.downloads, "analyze_url", slow_analyze)
        task = asyncio.create_task(feed_text(app, "https://example.com/some-video"))
        await asyncio.wait_for(started.wait(), timeout=5)
        job = app.services.queue.active_for_user(1001)[0]
        assert job.kind == "analyze" and job.state is JobState.ANALYZING
        await feed_text(app, "/cancel")
        await asyncio.wait_for(task, timeout=5)
        await app.wait_for_user_idle(1001, timeout=5)
        assert job.state is JobState.CANCELLED
        assert "تم إلغاء العملية" in _texts(app)[-1]
        assert "تم إلغاء العملية" in (last_edit_text(app) or "")
        # No quality menu was produced after the cancel.
        assert not any(
            b.callback_data and b.callback_data.startswith("u:")
            for e in app.session.methods("EditMessageText")
            if e.reply_markup is not None
            for row in e.reply_markup.inline_keyboard
            for b in row
        )


async def test_second_link_supersedes_running_analysis(tmp_path, caps, monkeypatch) -> None:
    async with open_test_app(tmp_path, caps) as app:
        first_started = asyncio.Event()
        calls: list[str] = []

        async def analyze(url, *, token=None, trace=None):
            calls.append(url)
            if len(calls) == 1:
                first_started.set()
                await token.wait()
                raise JobCancelledError("superseded")
            return _fake_info(url)

        monkeypatch.setattr(app.services.downloads, "analyze_url", analyze)
        first = asyncio.create_task(feed_text(app, "https://example.com/first"))
        await asyncio.wait_for(first_started.wait(), timeout=5)
        await feed_text(app, "https://example.com/second")
        await asyncio.wait_for(first, timeout=5)
        await app.wait_for_user_idle(1001, timeout=5)
        assert calls == ["https://example.com/first", "https://example.com/second"]
        # The older analysis status was replaced by a cancellation notice, while
        # the newer link produced its own quality menu.
        edits = app.session.methods("EditMessageText")
        assert any("تم إلغاء العملية" in (e.text or "") for e in edits)
        menus = [
            e for e in edits
            if e.reply_markup is not None and "clip" in (e.text or "")
        ]
        assert len(menus) == 1
        assert app.services.queue.stats["inline_cancelled"] == 1
        assert app.services.queue.stats["inline_completed"] == 1


async def test_cancel_during_upload_marks_cancelled_without_false_success(
    tmp_path, caps, sample_long_video: Path, monkeypatch
) -> None:
    async with open_test_app(tmp_path, caps) as app:
        upload_started = asyncio.Event()

        async def slow_send_media(*, token=None, **kwargs):
            upload_started.set()
            await token.wait()
            raise JobCancelledError("upload cancelled")

        monkeypatch.setattr(app.services.delivery, "send_media", slow_send_media)
        await feed_upload(
            app, kind="video", file_id="up1", local_path=sample_long_video, file_name="clip.mp4",
            mime_type="video/mp4",
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"ca:{sid}")
        await feed_callback(app, f"cf:{sid}:mp3")
        await feed_callback(app, f"cb:{sid}:mp3:128")
        await asyncio.wait_for(upload_started.wait(), timeout=30)
        job = app.services.queue.active_for_user(1001)[0]
        assert job.state is JobState.UPLOADING
        await feed_callback(app, f"jc:{job.id}")
        await app.wait_for_user_idle(1001, timeout=15)
        assert job.state is JobState.CANCELLED
        assert "تم إلغاء العملية" in (last_edit_text(app) or "")
        assert "تم إرسال الملف بنجاح" not in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0


async def test_cancel_during_receive_upload(tmp_path, caps, sample_audio: Path, monkeypatch) -> None:
    async with open_test_app(tmp_path, caps) as app:
        started = asyncio.Event()

        async def slow_download_file(*args, **kwargs):
            started.set()
            await asyncio.sleep(30)

        monkeypatch.setattr(app.bot, "download_file", slow_download_file)
        task = asyncio.create_task(
            feed_upload(app, kind="audio", file_id="rc1", local_path=sample_audio, file_name="v.mp3", mime_type="audio/mpeg")
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        job = app.services.queue.active_for_user(1001)[0]
        assert job.kind == "receive"
        await feed_text(app, "/cancel")
        await asyncio.wait_for(task, timeout=5)
        await app.wait_for_user_idle(1001, timeout=5)
        assert job.state is JobState.CANCELLED
        assert "تم إلغاء العملية" in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0


async def test_cannot_cancel_another_users_job(tmp_path, caps, sample_long_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="own1", local_path=sample_long_video, file_name="clip.mp4",
            mime_type="video/mp4", user_id=1001,
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid}", user_id=1001, chat_id=1001)
        await feed_callback(app, f"vf:{sid}:webm", user_id=1001, chat_id=1001)
        await _wait_until(lambda: app.services.queue.active_for_user(1001), timeout=10)
        job = app.services.queue.active_for_user(1001)[0]
        # Another user cannot cancel it via /cancel or via the job button.
        await feed_text(app, "/cancel", user_id=2002, chat_id=2002)
        assert "لا توجد عملية نشطة" in _texts(app)[-1]
        await feed_callback(app, f"jc:{job.id}", user_id=2002, chat_id=2002)
        assert last_callback_answer(app).show_alert is True
        assert job.state is not JobState.CANCELLED
        await feed_text(app, "/cancel", user_id=1001, chat_id=1001)
        await app.wait_for_user_idle(1001, timeout=15)
        assert job.state is JobState.CANCELLED


async def test_cancel_after_completion_reports_finished(tmp_path, caps, sample_audio: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="audio", file_id="done1", local_path=sample_audio, file_name="tone.mp3", mime_type="audio/mpeg"
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"cf:{sid}:flac")
        await app.wait_for_user_idle(1001, timeout=30)
        assert app.services.queue.stats["completed"] == 1
        await feed_text(app, "/cancel")
        assert "انتهت بالفعل" in _texts(app)[-1]


async def test_action_limiter_blocks_url_flood_but_not_commands(tmp_path, caps, monkeypatch) -> None:
    async with open_test_app(
        tmp_path, caps, user_rate_burst=1, user_rate_limit_per_minute=1,
        interactive_rate_burst=20, interactive_rate_limit_per_minute=120,
    ) as app:
        async def fast_analyze(url, *, token=None, trace=None):
            return _fake_info(url)

        monkeypatch.setattr(app.services.downloads, "analyze_url", fast_analyze)
        await feed_text(app, "https://example.com/one")
        await feed_text(app, "https://example.com/two")  # action budget exhausted
        assert "طلبات كثيرة" in _texts(app)[-1]
        assert app.services.queue.stats["inline_completed"] == 1
        await feed_text(app, "/start")  # commands still work
        assert "أهلاً بك" in _texts(app)[-1]


async def test_callback_double_tap_runs_once(tmp_path, caps, sample_audio: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="audio", file_id="dt1", local_path=sample_audio, file_name="tone.mp3", mime_type="audio/mpeg"
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"ca:{sid}")
        await feed_callback(app, f"ca:{sid}")  # double tap within the dedupe window
        audio_menus = [e for e in app.session.methods("EditMessageText") if "اختر صيغة الصوت" in (e.text or "")]
        assert len(audio_menus) == 1
        answers = app.session.methods("AnswerCallbackQuery")
        assert answers[-1].text is None  # silently acknowledged duplicate


async def test_status_shows_lifecycle_stage(tmp_path, caps, sample_long_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="st1", local_path=sample_long_video, file_name="clip.mp4",
            mime_type="video/mp4",
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid}")
        await feed_callback(app, f"vf:{sid}:webm")
        await _wait_until(lambda: app.services.queue.active_for_user(1001), timeout=10)
        await feed_text(app, "/status")
        status = _texts(app)[-1]
        assert "جارٍ التحويل" in status or "جارٍ" in status
        await feed_text(app, "/cancel")
        await app.wait_for_user_idle(1001, timeout=15)
