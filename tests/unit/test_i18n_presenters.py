"""i18n completeness, presenters (HTML safety), and keyboard callback limits."""
from __future__ import annotations

import pytest

from mediabot.errors import (
    AnalysisTimeoutError, AuthRequiredError, BlockedUrlError, BotCheckError, ConfigurationError, ConversionError,
    ConversionTimeoutError, CorruptMediaError, DownloadError, DownloadTimeoutError, DuplicateJobError,
    FileReceiveError, FileTooLargeError, GeoBlockedError, InvalidInputError, InvalidUrlError, JobCancelledError,
    LiveStreamNotSupportedError, MediaBotError, MediaTooLongError, MediaUnavailableError,
    NoAudioStreamError, NoVideoStreamError, OutputTooLargeError, PlaylistNotSupportedError,
    ProviderBlockedError, QueueFullError, RateLimitedError, SourceTooLargeError, StorageError, TelegramDeliveryError,
    UnsupportedFormatError, UnsupportedPlatformError, UrlUnreachableError, UserConcurrencyError,
)
from mediabot.ffmpeg import AudioTarget, VideoTarget
from mediabot.formats import AudioOption, BitrateOption, VideoOption
from mediabot.i18n import (
    ERROR_KEYS,
    STRINGS,
    SUPPORTED_LANGUAGES,
    error_message,
    format_duration,
    format_size,
    format_speed,
    pick_language,
    progress_bar,
    t,
)
from mediabot.bot import keyboards as kb
from mediabot.bot.presenters import (
    build_caption,
    error_text,
    esc,
    extractor_display,
    media_info_text,
    progress_text,
    upload_info_text,
)
from mediabot.models import MediaFormat, MediaInfo, MediaProbe, ProgressUpdate

from tests.support import make_settings


def test_ar_and_en_have_identical_keys() -> None:
    ar, en = set(STRINGS["ar"]), set(STRINGS["en"])
    assert ar == en, f"missing in en: {ar - en}; missing in ar: {en - ar}"
    assert set(SUPPORTED_LANGUAGES) == {"ar", "en"}


def test_all_error_classes_have_translations() -> None:
    classes = [
        AnalysisTimeoutError, AuthRequiredError, BlockedUrlError, BotCheckError, ConfigurationError, ConversionError,
        ConversionTimeoutError, CorruptMediaError, DownloadError, DownloadTimeoutError, DuplicateJobError,
        FileReceiveError, FileTooLargeError, InvalidInputError, InvalidUrlError, JobCancelledError,
        GeoBlockedError,
        LiveStreamNotSupportedError, MediaBotError, MediaTooLongError, MediaUnavailableError,
        NoAudioStreamError, NoVideoStreamError, OutputTooLargeError, PlaylistNotSupportedError,
        ProviderBlockedError, QueueFullError, RateLimitedError, SourceTooLargeError, StorageError, TelegramDeliveryError,
        UnsupportedFormatError, UnsupportedPlatformError, UrlUnreachableError, UserConcurrencyError,
    ]
    keys = {cls.default_key for cls in classes} | ERROR_KEYS
    for key in keys:
        for lang in SUPPORTED_LANGUAGES:
            assert f"error_{key}" in STRINGS[lang], (lang, key)
            assert error_message(lang, key) != f"error_{key}"


def test_formatting_helpers() -> None:
    assert format_size(None) == "—"
    assert format_size(0) == "0 B"
    assert format_size(1024) == "1.0 KB"
    assert format_size(5 * 1024 * 1024) == "5.0 MB"
    assert format_duration(None) == "—"
    assert format_duration(0) == "00:00"
    assert format_duration(65) == "01:05"
    assert format_duration(3661) == "1:01:01"
    assert format_speed(None) == "—"
    assert format_speed(1024 * 1024) == "1.0 MB/s"
    assert progress_bar(50) == "█████░░░░░"
    assert progress_bar(None) == ""
    assert progress_bar(150) == "██████████"
    assert pick_language("EN") == "en"
    assert pick_language("fr", "ar") == "ar"
    assert t("en", "btn_cancel") == "❌ Cancel"
    assert t("unknown", "btn_cancel") == STRINGS["ar"]["btn_cancel"]
    assert t("ar", "missing_key_xyz") == "missing_key_xyz"


def _sample_info() -> MediaInfo:
    return MediaInfo(
        url="https://example.com/v",
        extractor="Youtube",
        title="<b>Nice & Video</b>",
        uploader="A <script> uploader",
        duration=125.0,
        is_live=False,
        formats=(MediaFormat("137", "mp4", height=1080, vcodec="avc1", acodec="none"),),
        heights=(1080,),
        best_height=1080,
        has_video=True,
        has_audio=True,
    )


def test_media_info_text_escapes_untrusted_metadata() -> None:
    text = media_info_text(_sample_info(), "ar")
    assert "&lt;b&gt;Nice &amp; Video&lt;/b&gt;" in text
    assert "<script>" not in text
    assert "A &lt;script&gt; uploader" in text
    assert "1080p" in text
    assert "02:05" in text
    assert extractor_display("Generic", "ar") == "رابط مباشر"
    assert extractor_display("Youtube", "en") == "Youtube"


def test_media_info_text_variants() -> None:
    audio_only = MediaInfo(
        url="u", extractor="Generic", title="Song", uploader=None, duration=None, is_live=False,
        formats=(), heights=(), best_height=None, has_video=False, has_audio=True,
    )
    text = media_info_text(audio_only, "en")
    assert "Audio-only content" in text and "Direct link" in text
    video_no_audio = MediaInfo(
        url="u", extractor="X", title="Clip", uploader=None, duration=None, is_live=False,
        formats=(), heights=(), best_height=None, has_video=True, has_audio=False,
    )
    text2 = media_info_text(video_no_audio, "ar")
    assert "لا يحتوي المصدر على مسار صوتي" in text2


def test_upload_info_text_and_progress_text() -> None:
    probe = MediaProbe(
        path="x", size_bytes=2048, duration=65.0, format_names=("mp4",), has_video=True, has_audio=True,
        width=1280, height=720, video_codec="h264", audio_codec="aac",
    )
    text = upload_info_text(probe, "<clip>.mp4", "ar")
    assert "&lt;clip&gt;.mp4" in text
    assert "1280×720" in text
    assert "h264" in text and "aac" in text
    assert "02:04" in text or "01:05" in text

    dl = progress_text(
        ProgressUpdate(phase="downloading", percent=42.0, downloaded_bytes=1024 * 1024, total_bytes=2 * 1024 * 1024, speed=512 * 1024, eta=5, label="720p"),
        "ar",
    )
    assert "720p" in dl and "42%" in dl and "1.0 MB / 2.0 MB" in dl and "512.0 KB/s" in dl
    conv = progress_text(ProgressUpdate(phase="converting", percent=10.0, speed=1.5, label="MP3 192kbps"), "en")
    assert "MP3 192kbps" in conv and "1.50x" in conv
    assert "Sending" in progress_text(ProgressUpdate(phase="uploading"), "en")
    assert "queued" in progress_text(ProgressUpdate(phase="queued"), "en").lower()


def test_captions_are_escaped_and_bounded() -> None:
    cap = build_caption(kind="video", title="<i>Title</i>", label="1080p", lang="ar")
    assert "&lt;i&gt;Title&lt;/i&gt;" in cap and "1080p" in cap
    long_cap = build_caption(kind="audio", title="x" * 2000, label="MP3", lang="en")
    assert len(long_cap) <= 1000
    assert build_caption(kind="file", title="T", label="WAV", lang="en").startswith("📄")


def test_error_text_uses_defaults_and_escapes(tmp_path) -> None:
    settings = make_settings(tmp_path)
    text = error_text(OutputTooLargeError("x"), "ar", settings)
    assert "50" in text and "❌" in text
    text2 = error_text(MediaTooLongError("x"), "en", settings)
    assert "60 minutes" in text2
    text3 = error_text(FileTooLargeError("x"), "en", settings)
    assert "50 MB" in text3
    text4 = error_text(RuntimeError("secret details"), "ar", settings)
    assert "secret details" not in text4
    assert "غير متوقع" in text4


def _button_callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_all_keyboards_fit_callback_data_limit() -> None:
    sid = "abcdef01"
    video_opts = (
        VideoOption("best", 1080, "bestvideo+bestaudio/best", 20 * 1024 * 1024, False),
        VideoOption("1080", 1080, "x", 20 * 1024 * 1024, False),
        VideoOption("720", 720, "y", 10 * 1024 * 1024, True),
    )
    mp3 = AudioTarget("mp3", "MP3", "mp3", "libmp3lame", "mp3", (128, 192, 320), False, "audio/mpeg")
    wav = AudioTarget("wav", "WAV", "wav", "pcm_s16le", "wav", (), True, "audio/wav")
    audio_opts = (
        AudioOption(mp3, (BitrateOption(128, 1000, True), BitrateOption(192, 2000, True), BitrateOption(320, 3000, False))),
        AudioOption(wav, (BitrateOption(None, 5000, True),)),
    )
    video_targets = (VideoTarget("mp4", "MP4", "mp4", "libx264", "aac", "mp4", "video/mp4"),)
    markups = [
        kb.url_options_keyboard(sid=sid, lang="ar", video_options=video_opts, has_audio=True),
        kb.audio_formats_keyboard(sid=sid, lang="ar", options=audio_opts, callback_prefix="af", back_callback=f"ub:{sid}"),
        kb.audio_formats_keyboard(sid=sid, lang="en", options=audio_opts, callback_prefix="cf", back_callback=f"cm:{sid}"),
        kb.audio_bitrate_keyboard(sid=sid, lang="ar", target=mp3, options=audio_opts, callback_prefix="ab", back_callback=f"ua:{sid}"),
        kb.audio_bitrate_keyboard(sid=sid, lang="en", target=mp3, options=audio_opts, callback_prefix="cb", back_callback=f"ca:{sid}"),
        kb.video_formats_keyboard(sid=sid, lang="ar", targets=video_targets),
        kb.upload_main_keyboard(sid=sid, lang="ar", has_audio=True, has_video=True),
        kb.cancel_job_keyboard(job_id="0123456789abcdef", lang="en"),
        kb.language_keyboard(),
    ]
    for markup in markups:
        callbacks = _button_callbacks(markup)
        assert callbacks
        for data in callbacks:
            assert len(data.encode("utf-8")) <= 64, data
    url_kb = markups[0]
    flat = [b for row in url_kb.inline_keyboard for b in row]
    assert any("⚠️" in b.text for b in flat)  # exceeds_limit marker
    assert any("صوت فقط" in b.text for b in flat)
    bitrate_kb = markups[3]
    assert all("320" not in b.text for row in bitrate_kb.inline_keyboard for b in row)
