"""Sprint 3 handler-flow regressions: original audio option and direct media menu."""
from __future__ import annotations

import asyncio
from pathlib import Path

from mediabot.models import MediaFormat, MediaInfo

from tests.support import (
    TestApp,
    feed_callback,
    feed_text,
    last_callback_answer,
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


async def test_analysis_overlaps_ack_but_menu_waits_for_ack(tmp_path, caps, monkeypatch) -> None:
    async with open_test_app(tmp_path, caps) as app:
        request = app.session.make_request
        analyzing = asyncio.Event()
        release = asyncio.Event()

        async def delayed_ack(bot, method, timeout=None):
            if type(method).__name__ == "SendMessage":
                await release.wait()
            return await request(bot, method, timeout)

        async def analyze(url, **kwargs):
            analyzing.set()
            return _fake_info(url)

        monkeypatch.setattr(app.session, "make_request", delayed_ack)
        monkeypatch.setattr(app.services.downloads, "analyze_url", analyze)
        pending = asyncio.create_task(feed_text(app, "https://example.com/video"))
        try:
            await asyncio.wait_for(analyzing.wait(), timeout=1)
            assert not app.session.methods("EditMessageText")
            assert app.services.queue.active_count == 1
        finally:
            release.set()
            await pending
        assert _menu_buttons(app)
        assert app.services.queue.active_count == 0


async def test_original_audio_button_sends_source_without_conversion(
    tmp_path, caps, monkeypatch, sample_audio: Path
) -> None:
    async with open_test_app(tmp_path, caps) as app:
        async def fast_analyze(url, *, token=None, trace=None):
            return _fake_info(url)

        calls: list[dict] = []

        async def fake_audio_source(info, workdir, *, token, progress_cb, progress_label, trace=None):
            calls.append({"url": info.url, "label": progress_label})
            return sample_audio

        monkeypatch.setattr(app.services.downloads, "analyze_url", fast_analyze)
        monkeypatch.setattr(app.services.downloads, "download_audio_source", fake_audio_source)

        await feed_text(app, "https://example.com/clip")
        await app.wait_for_user_idle(1001, timeout=20)
        buttons = _menu_buttons(app)
        orig = [b for b in buttons if b.callback_data and b.callback_data.endswith(":orig")]
        assert len(orig) == 1
        sid = _sid_from_last_menu(app)

        await feed_callback(app, f"u:{sid}:orig")
        await app.wait_for_user_idle(1001, timeout=20)

        assert calls == [{"url": "https://example.com/clip", "label": "الصوت الأصلي"}]
        audio_msgs = app.session.methods("SendAudio")
        assert len(audio_msgs) == 1
        assert "الصوت الأصلي" in (audio_msgs[0].caption or "")
        assert app.services.queue.stats["inline_completed"] == 1
        assert app.services.conversions.conversions == 0  # no FFmpeg conversion
        assert await app.services.storage.active_job_dirs() == 0


async def test_original_audio_button_rejected_when_source_has_no_audio(
    tmp_path, caps, monkeypatch
) -> None:
    async with open_test_app(tmp_path, caps) as app:
        async def fast_analyze(url, *, token=None, trace=None):
            info = _fake_info(url)
            return MediaInfo(
                url=info.url, extractor=info.extractor, title=info.title, uploader=None,
                duration=info.duration, is_live=False, formats=info.formats, heights=info.heights,
                best_height=info.best_height, has_video=True, has_audio=False,
            )

        monkeypatch.setattr(app.services.downloads, "analyze_url", fast_analyze)
        await feed_text(app, "https://example.com/silent")
        await app.wait_for_user_idle(1001, timeout=20)
        buttons = _menu_buttons(app)
        assert not [b for b in buttons if b.callback_data and b.callback_data.endswith(":orig")]
        sid = _sid_from_last_menu(app)
        await feed_callback(app, f"u:{sid}:orig")
        answer = last_callback_answer(app)
        assert answer is not None and answer.show_alert is True


async def test_direct_media_menu_shows_filesize_and_original_audio(
    tmp_path, caps, monkeypatch
) -> None:
    async with open_test_app(tmp_path, caps) as app:
        async def fast_analyze(url, *, token=None, trace=None):
            return MediaInfo(
                url=url,
                extractor="Direct",
                title="clip",
                uploader=None,
                duration=None,
                is_live=False,
                formats=(MediaFormat(format_id="direct", ext="mp4", filesize=2 * 1024 * 1024),),
                heights=(),
                best_height=None,
                has_video=True,
                has_audio=True,
                direct=True,
                content_type="video/mp4",
                filesize=2 * 1024 * 1024,
                source_ext="mp4",
            )

        monkeypatch.setattr(app.services.downloads, "analyze_url", fast_analyze)
        await feed_text(app, "https://example.com/clip.mp4")
        await app.wait_for_user_idle(1001, timeout=20)
        edits = app.session.methods("EditMessageText")
        assert edits
        assert "2.0 MB" in (edits[-1].text or "")
        callbacks = [b.callback_data for b in _menu_buttons(app)]
        assert any(c and c.endswith(":orig") for c in callbacks)
        assert any(c and c.endswith(":best") for c in callbacks)
        assert any(c and c.endswith(":audio") for c in callbacks)
        # No invented quality heights for a direct file.
        assert not any(c and c.rsplit(":", 1)[-1].isdigit() for c in callbacks)
