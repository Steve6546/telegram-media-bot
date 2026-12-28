"""End-to-end handler flows: real media processing + simulated Telegram transport."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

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

SAMPLE_MP4_URL = "https://download.samplelib.com/mp4/sample-5s.mp4"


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


async def _wait_until(predicate, timeout: float = 45.0, interval: float = 0.05):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(interval)
    raise AssertionError("condition not met before timeout")


@pytest.mark.parametrize("command", ["start", "help", "privacy", "language", "status", "cancel"])
async def test_commands_without_a_sender_are_ignored(tmp_path, caps, command) -> None:
    from datetime import datetime, timezone
    from aiogram.types import Chat, Message
    from mediabot.bot import handlers

    async with open_test_app(tmp_path, caps) as app:
        message = Message(
            chat=Chat(id=10, type="private"), date=datetime.now(timezone.utc),
            message_id=13, text=f"/{command}",
        )
        await getattr(handlers, f"cmd_{command}")(message, app.services)
        assert not app.session.calls


async def test_commands_language_and_fallback(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_text(app, "/start")
        assert "أهلاً بك" in app.session.calls[-1].text

        await feed_text(app, "/help")
        help_text = app.session.calls[-1].text
        assert "20" in help_text and "50" in help_text and "60" in help_text

        await feed_text(app, "/privacy")
        assert "الخصوصية" in app.session.calls[-1].text

        await feed_text(app, "/language")
        markup = app.session.calls[-1].reply_markup
        assert [b.callback_data for row in markup.inline_keyboard for b in row] == ["lg:ar", "lg:en"]

        await feed_callback(app, "lg:en")
        assert app.services.sessions.get_language(1001) == "en"
        assert last_callback_answer(app).text == "Language changed to English."

        await feed_text(app, "/start")
        assert "Welcome" in app.session.calls[-1].text

        await feed_text(app, "hello there")
        assert "Send a video link" in app.session.calls[-1].text

        await feed_text(app, "/status")
        assert "No active job" in app.session.calls[-1].text

        await feed_text(app, "/cancel")
        assert "no active job" in app.session.calls[-1].text.lower()


async def test_group_chat_is_rejected(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_text(app, "/start", user_id=1001, chat_id=-100123, chat_type="group")
        assert "الخاصة فقط" in app.session.calls[-1].text


async def test_upload_video_to_mp3_full_flow(tmp_path, caps, sample_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="vid1", local_path=sample_video, file_name="clip.mp4", mime_type="video/mp4"
        )
        menu_text = last_edit_text(app) or ""
        assert "معلومات الملف" in menu_text and "clip.mp4" in menu_text and "فيديو + صوت" in menu_text
        assert len(app.session.methods("GetFile")) == 1  # exactly one getFile call
        assert await app.services.storage.active_job_dirs() == 1
        sid = _sid_from_last_menu(app)
        labels = [b.callback_data for b in _menu_buttons(app)]
        assert f"ca:{sid}" in labels and f"cvv:{sid}" in labels and f"cx:{sid}" in labels

        await feed_callback(app, f"ca:{sid}")
        assert "اختر صيغة الصوت" in (last_edit_text(app) or "")
        labels = [b.callback_data for b in _menu_buttons(app)]
        for fmt in ("mp3", "m4a", "opus", "aac", "wav", "flac"):
            assert f"cf:{sid}:{fmt}" in labels

        await feed_callback(app, f"cf:{sid}:mp3")
        assert "اختر معدل البت" in (last_edit_text(app) or "")
        labels = [b.callback_data for b in _menu_buttons(app)]
        assert f"cb:{sid}:mp3:128" in labels and f"cb:{sid}:mp3:192" in labels and f"cb:{sid}:mp3:320" in labels

        await feed_callback(app, f"cb:{sid}:mp3:192")
        await app.wait_for_user_idle(1001, timeout=45)

        assert app.services.queue.stats["completed"] == 1
        sends = app.session.methods("SendAudio")
        assert len(sends) == 1 and not app.session.methods("SendVideo")
        sent = sends[0]
        assert sent.audio.filename.endswith(".mp3")
        assert "clip" in sent.caption and "MP3 192kbps" in sent.caption
        assert sent.title and "clip" in sent.title
        edits = app.session.methods("EditMessageText")
        assert "تم إرسال الملف بنجاح" in edits[-1].text
        assert edits[-1].reply_markup is None
        # The Cancel button stays on every in-progress edit, then is removed on success.
        progress_edits = [e for e in edits if "جارٍ التحويل" in (e.text or "") or "جارٍ إرسال" in (e.text or "")]
        assert progress_edits, "expected throttled progress edits during conversion/upload"
        for edit in progress_edits:
            assert edit.reply_markup is not None
            callbacks = [b.callback_data for row in edit.reply_markup.inline_keyboard for b in row]
            assert any(c and c.startswith("jc:") for c in callbacks)
        assert await app.services.storage.active_job_dirs() == 0
        assert await app.services.storage.total_size_bytes() == 0
        # Throttled progress: a handful of edits, not one per FFmpeg tick.
        assert len(edits) <= 12

        # Old menu button no longer works after the job consumed it.
        await feed_callback(app, f"cf:{sid}:m4a")
        ans = last_callback_answer(app)
        assert ans.show_alert is True and "انتهت صلاحية" in ans.text


async def test_upload_audio_to_flac_lossless_flow(tmp_path, caps, sample_audio: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="audio", file_id="aud1", local_path=sample_audio, file_name="voice.mp3", mime_type="audio/mpeg"
        )
        assert "صوت" in (last_edit_text(app) or "")
        sid = _sid_from_last_menu(app)
        # Audio-only upload has no "convert video" button.
        callbacks = [b.callback_data for b in _menu_buttons(app)]
        assert f"ca:{sid}" in callbacks and not any(c.startswith("cvv:") for c in callbacks)

        await feed_callback(app, f"ca:{sid}")
        await feed_callback(app, f"cf:{sid}:flac")  # lossless -> starts immediately
        await app.wait_for_user_idle(1001, timeout=45)
        assert app.services.queue.stats["completed"] == 1
        sends = app.session.methods("SendDocument")
        assert len(sends) == 1 and not app.session.methods("SendAudio")
        assert sends[0].document.filename.endswith(".flac")
        assert "FLAC" in sends[0].caption
        assert await app.services.storage.active_job_dirs() == 0


async def test_upload_video_to_mp4_conversion_flow(tmp_path, caps, sample_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="vid2", local_path=sample_video, file_name="movie.mp4", mime_type="video/mp4"
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid}")
        assert "اختر صيغة الفيديو" in (last_edit_text(app) or "")
        labels = [b.callback_data for b in _menu_buttons(app)]
        assert {f"vf:{sid}:mp4", f"vf:{sid}:mkv", f"vf:{sid}:webm"} <= set(labels)
        await feed_callback(app, f"vf:{sid}:mp4")
        await app.wait_for_user_idle(1001, timeout=45)
        sends = app.session.methods("SendVideo")
        assert len(sends) == 1
        assert sends[0].video.filename.endswith(".mp4")
        assert "MP4 (H.264/AAC)" in sends[0].caption
        assert "تم إرسال الملف بنجاح" in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0


async def test_upload_corrupt_file_reports_error_and_cleans(tmp_path, caps, corrupt_file: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="document", file_id="bad1", local_path=corrupt_file, file_name="broken.mp4", mime_type="video/mp4"
        )
        text = last_edit_text(app) or ""
        assert "تعذر قراءة الملف" in text
        assert app.session.methods("EditMessageText")[-1].reply_markup is None
        assert not app.session.methods("SendVideo")
        assert await app.services.storage.active_job_dirs() == 0
        assert app.services.queue.stats["submitted"] == 0


async def test_non_media_document_rejected_before_download(tmp_path, caps) -> None:
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 not media")
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="document", file_id="pdf1", local_path=pdf, file_name="doc.pdf", mime_type="application/pdf"
        )
        assert "نوع الملف غير مدعوم" in app.session.calls[-1].text
        assert not app.session.methods("GetFile")
        assert await app.services.storage.active_job_dirs() == 0


async def test_declared_oversized_upload_rejected_before_download(tmp_path, caps, sample_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="big1", local_path=sample_video, file_name="huge.mp4",
            mime_type="video/mp4", file_size=21 * 1024 * 1024,
        )
        text = app.session.calls[-1].text
        assert "يتجاوز الحد الأقصى" in text and "20" in text
        assert not app.session.methods("GetFile")
        assert await app.services.storage.active_job_dirs() == 0


async def test_duration_limit_enforced_on_upload(tmp_path, caps, sample_video: Path) -> None:
    async with open_test_app(tmp_path, caps, max_duration_seconds=1) as app:
        await feed_upload(
            app, kind="video", file_id="long1", local_path=sample_video, file_name="three.mp4", mime_type="video/mp4"
        )
        assert "مدة المحتوى تتجاوز الحد المسموح" in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0


async def test_cancel_pending_menu_cleans_files(tmp_path, caps, sample_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="c1", local_path=sample_video, file_name="clip.mp4", mime_type="video/mp4"
        )
        sid = _sid_from_last_menu(app)
        assert await app.services.storage.active_job_dirs() == 1
        await feed_callback(app, f"cx:{sid}")
        assert "تم إلغاء العملية" in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0
        assert app.services.sessions.menu_count == 0
        await feed_callback(app, f"ca:{sid}")
        assert last_callback_answer(app).show_alert is True


async def test_menu_owner_group_and_expiry_protection(tmp_path, caps, sample_video: Path) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_upload(
            app, kind="video", file_id="o1", local_path=sample_video, file_name="clip.mp4", mime_type="video/mp4"
        )
        sid = _sid_from_last_menu(app)
        edits_before = len(app.session.methods("EditMessageText"))

        # Another user cannot use this menu.
        await feed_callback(app, f"ca:{sid}", user_id=2002)
        ans = last_callback_answer(app)
        assert ans.show_alert is True and "انتهت صلاحية" in ans.text
        assert len(app.session.methods("EditMessageText")) == edits_before  # no data leaked/edited
        assert app.services.sessions.menu_count == 1

        # Group-chat callbacks are rejected.
        await feed_callback(app, f"ca:{sid}", user_id=1001, chat_id=-100555, chat_type="group")
        ans = last_callback_answer(app)
        assert ans.show_alert is True and "الخاصة فقط" in ans.text
        assert app.services.sessions.menu_count == 1

        # Expired menus are cleaned up together with pending upload files.
        app.services.sessions._menus[sid].created_at -= 10**6
        await feed_callback(app, f"ca:{sid}", user_id=1001)
        assert last_callback_answer(app).show_alert is True
        assert app.services.sessions.menu_count == 0
        assert await app.services.storage.active_job_dirs() == 0


async def test_blocked_local_url_is_rejected_through_handler(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps) as app:
        await feed_text(app, "http://127.0.0.1:8080/secret")
        assert "يشير إلى عنوان شبكة" in (last_edit_text(app) or "")
        assert app.services.queue.stats["submitted"] == 0
        await feed_text(app, "http://169.254.169.254/latest/meta-data/")
        assert "يشير إلى عنوان شبكة" in (last_edit_text(app) or "")


async def test_cancel_running_conversion(tmp_path, caps, sample_long_video: Path) -> None:
    async with open_test_app(tmp_path, caps, conversion_timeout_seconds=120) as app:
        await feed_upload(
            app, kind="video", file_id="run1", local_path=sample_long_video, file_name="long.mp4",
            mime_type="video/mp4",
        )
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid}")
        await feed_callback(app, f"vf:{sid}:webm")

        def _running_job():
            jobs = app.services.queue.active_for_user(1001)
            return jobs[0] if jobs and jobs[0].state is JobState.PROCESSING else None

        job = await _wait_until(_running_job, timeout=10, interval=0.02)
        # While the conversion is running, the status message must still offer Cancel.
        running_edits = await _wait_until(
            lambda: [
                e for e in app.session.methods("EditMessageText")
                if "جارٍ التحويل" in (e.text or "") and e.reply_markup is not None
            ],
            timeout=10,
            interval=0.02,
        )
        running_callbacks = [
            b.callback_data for row in running_edits[-1].reply_markup.inline_keyboard for b in row
        ]
        assert f"jc:{job.id}" in running_callbacks
        t0 = time.perf_counter()
        await feed_callback(app, f"jc:{job.id}")
        await app.wait_for_user_idle(1001, timeout=15)
        assert time.perf_counter() - t0 < 12
        assert job.state is JobState.CANCELLED
        assert "تم إلغاء العملية" in (last_edit_text(app) or "")
        assert not app.session.methods("SendVideo")
        assert app.services.queue.stats["cancelled"] >= 1
        assert await app.services.storage.active_job_dirs() == 0
        # Pressing the old cancel button again reports that nothing is active.
        await feed_callback(app, f"jc:{job.id}")
        assert last_callback_answer(app).show_alert is True


async def test_large_upload_within_limit_converts_and_cleans(tmp_path, caps, large_wav: Path) -> None:
    size = large_wav.stat().st_size
    assert 9 * 1024 * 1024 < size < 20 * 1024 * 1024
    async with open_test_app(tmp_path, caps, max_input_file_mb=20, max_output_file_mb=50) as app:
        await feed_upload(
            app, kind="document", file_id="large1", local_path=large_wav, file_name="long_audio.wav",
            mime_type="audio/wav", file_size=size, duration=60,
        )
        menu_text = last_edit_text(app) or ""
        assert "معلومات الملف" in menu_text and "10.1 MB" in menu_text
        sid = _sid_from_last_menu(app)
        callbacks = [b.callback_data for b in _menu_buttons(app)]
        assert f"ca:{sid}" in callbacks and not any(c.startswith("cvv:") for c in callbacks)
        await feed_callback(app, f"ca:{sid}")
        await feed_callback(app, f"cf:{sid}:mp3")
        await feed_callback(app, f"cb:{sid}:mp3:128")
        await app.wait_for_user_idle(1001, timeout=60)
        assert app.services.queue.stats["completed"] == 1
        sends = app.session.methods("SendAudio")
        assert len(sends) == 1 and sends[0].audio.filename.endswith(".mp3")
        assert "MP3 128kbps" in (sends[0].caption or "")
        assert "تم إرسال الملف بنجاح" in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0
        assert await app.services.storage.total_size_bytes() == 0


async def test_two_users_convert_concurrently_in_isolated_directories(tmp_path, caps, sample_long_video: Path) -> None:
    async with open_test_app(tmp_path, caps, max_concurrent_jobs=2, max_active_jobs_per_user=1) as app:
        # User 1: video -> WebM.
        await feed_upload(
            app, kind="video", file_id="mu1", local_path=sample_long_video, file_name="one.mp4",
            mime_type="video/mp4", user_id=1001,
        )
        sid1 = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid1}", user_id=1001, chat_id=1001)
        await feed_callback(app, f"vf:{sid1}:webm", user_id=1001, chat_id=1001)

        # User 2: video -> WebM at the same time (separate user and chat).
        await feed_upload(
            app, kind="video", file_id="mu2", local_path=sample_long_video, file_name="two.mp4",
            mime_type="video/mp4", user_id=2002,
        )
        sid2 = _sid_from_last_menu(app)
        await feed_callback(app, f"cvv:{sid2}", user_id=2002, chat_id=2002)
        await feed_callback(app, f"vf:{sid2}:webm", user_id=2002, chat_id=2002)

        await _wait_until(lambda: app.services.queue.active_count == 2, timeout=15, interval=0.02)
        active_dirs = await app.services.storage.active_job_dirs()
        assert active_dirs == 2
        jobs = app.services.queue.active_for_user(1001) + app.services.queue.active_for_user(2002)
        assert len({job.workdir for job in jobs if job.workdir}) == 2
        # Per-user job isolation: each user's active job is owned by that user only.
        assert {job.user_id for job in jobs} == {1001, 2002}

        await app.wait_for_user_idle(1001, timeout=60)
        await app.wait_for_user_idle(2002, timeout=60)
        assert app.services.queue.stats["completed"] == 2
        assert app.services.queue.stats["failed"] == 0
        docs = app.session.methods("SendDocument")
        assert len(docs) == 2
        assert {d.chat_id for d in docs} == {1001, 2002}
        assert all(d.document.filename.endswith(".webm") for d in docs)
        assert await app.services.storage.active_job_dirs() == 0
        assert await app.services.storage.total_size_bytes() == 0


async def test_commands_are_not_rate_limited_and_navigation_is_generous(tmp_path, caps) -> None:
    async with open_test_app(
        tmp_path, caps, user_rate_burst=2, user_rate_limit_per_minute=60,
        interactive_rate_burst=4, interactive_rate_limit_per_minute=60,
    ) as app:
        # Commands never consume the navigation or action budget, even when
        # repeated far beyond the configured burst.
        for _ in range(10):
            await feed_text(app, "/start")
            await feed_text(app, "/language")
            await feed_text(app, "/help")
            await feed_text(app, "/status")
        sends = app.session.methods("SendMessage")
        assert not any("طلبات كثيرة" in (m.text or "") for m in sends)

        # Plain non-command text uses the navigation bucket; after the burst it
        # is limited with a clear warning (warned once per 5s).
        count_before = len(app.session.methods("SendMessage"))
        for _ in range(4):
            await feed_text(app, "hello")  # consumes the 4 burst tokens
        await feed_text(app, "hello")      # blocked -> one warning
        await feed_text(app, "hello")      # blocked again within 5s -> silent
        sends = app.session.methods("SendMessage")
        warnings = [m for m in sends[count_before:] if "طلبات كثيرة" in (m.text or "")]
        assert len(warnings) == 1


@pytest.mark.live
async def test_live_url_download_flow(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps, download_timeout_seconds=60) as app:
        await feed_text(app, SAMPLE_MP4_URL)
        await _wait_until(
            lambda: [
                e for e in app.session.methods("EditMessageText")
                if e.reply_markup is not None
                and any(b.callback_data and b.callback_data.startswith("u:") for row in e.reply_markup.inline_keyboard for b in row)
            ],
            timeout=50,
        )
        menu = app.session.methods("EditMessageText")[-1]
        assert "sample-5s" in menu.text
        callbacks = [b.callback_data for row in menu.reply_markup.inline_keyboard for b in row]
        best = next(c for c in callbacks if c.endswith(":best"))
        sid = best.split(":")[1]
        assert f"u:{sid}:audio" in callbacks
        await feed_callback(app, best)
        await app.wait_for_user_idle(1001, timeout=60)
        assert app.services.queue.stats["completed"] == 1
        sends = app.session.methods("SendVideo")
        assert len(sends) == 1
        assert sends[0].video.filename.endswith(".mp4")
        assert "sample-5s" in sends[0].caption
        assert "تم إرسال الملف بنجاح" in (last_edit_text(app) or "")
        assert await app.services.storage.active_job_dirs() == 0
        assert await app.services.storage.total_size_bytes() == 0
