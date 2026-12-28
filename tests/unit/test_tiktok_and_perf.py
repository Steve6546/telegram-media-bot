"""TikTok/Instagram support + latency optimizations (2026-12-20)."""
from __future__ import annotations

import importlib.metadata
from pathlib import Path

import pytest

from mediabot.app import _ytdlp_version
from mediabot.errors import GeoBlockedError
from mediabot.process import CancellationToken, ProcessResult
from mediabot.updater import YtDlpUpdater
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: [TikTok] 7698795128827284756: Video not available, status code 10231; please report this issue",
        "ERROR: [TikTok] 7206382937372134662: Your IP address is blocked from accessing this post",
        "ERROR: [TikTok] 123: cross_border_violation",
        "ERROR: [youtube] x: This video is not available in your country",
    ],
)
def test_geo_block_classification(stderr: str) -> None:
    exc = YtDlpService._map_error(stderr)
    assert isinstance(exc, GeoBlockedError)
    assert exc.user_key == "geo_blocked"


def test_tiktok_and_instagram_url_detection() -> None:
    assert YtDlpService._is_tiktok_url("https://www.tiktok.com/@user/video/123")
    assert YtDlpService._is_tiktok_url("https://vm.tiktok.com/ZMabc/")
    assert YtDlpService._is_tiktok_url("https://vt.tiktok.com/ZSabc/")
    assert YtDlpService._is_tiktok_url("https://m.tiktok.com/share/video/123")
    assert YtDlpService._is_tiktok_url("https://www.tiktokv.com/share/video/123")
    assert YtDlpService._is_tiktok_url("https://www.douyin.com/video/123")
    assert not YtDlpService._is_tiktok_url("https://www.youtube.com/watch?v=1")
    assert not YtDlpService._is_tiktok_url("https://not-tiktok.com/x")
    assert not YtDlpService._is_tiktok_url(None)
    assert YtDlpService._is_instagram_url("https://www.instagram.com/reel/abc/")
    assert YtDlpService._is_instagram_url("https://instagr.am/p/abc/")
    assert not YtDlpService._is_instagram_url("https://www.youtube.com/watch?v=1")


async def test_per_site_proxy_selection(tmp_path, monkeypatch) -> None:
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    settings = make_settings(
        tmp_path,
        ytdlp_egress_guard=False,
        tiktok_proxy="http://tk-proxy:8080",
        instagram_proxy="http://ig-proxy:8081",
    )
    svc = YtDlpService(settings)
    assert await svc._proxy_args("https://www.tiktok.com/@a/video/1") == ["--proxy", "http://tk-proxy:8080"]
    assert await svc._proxy_args("https://vm.tiktok.com/ZM1/") == ["--proxy", "http://tk-proxy:8080"]
    assert await svc._proxy_args("https://www.instagram.com/reel/abc/") == ["--proxy", "http://ig-proxy:8081"]
    assert await svc._proxy_args("https://www.youtube.com/watch?v=1") == []

    # Ambient proxy env is stripped when any site proxy policy exists.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    env = svc._subprocess_env()
    assert env is not None and "HTTP_PROXY" not in env and "http_proxy" not in env


async def test_geo_block_analyze_is_not_retried(tmp_path, monkeypatch) -> None:
    svc = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False))
    calls = {"n": 0}

    async def fake_run(cmd, **kwargs):
        calls["n"] += 1
        return ProcessResult(
            returncode=1,
            stdout=b"",
            stderr="ERROR: [TikTok] 7698795128827284756: Video not available, status code 10231",
        )

    monkeypatch.setattr("mediabot.ytdlp.run_streaming_process", fake_run)
    with pytest.raises(GeoBlockedError):
        await svc.analyze("https://www.tiktok.com/@a/video/7698795128827284756")
    assert calls["n"] == 1  # a region block is definitive: retrying cannot help


async def _noop(_update) -> None:
    return None


async def test_tiktok_download_prefers_watermark_free_selector(tmp_path, monkeypatch) -> None:
    svc = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False, ytdlp_concurrent_fragments=1))
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        captured["cmd"] = list(cmd)
        workdir = Path(cmd[cmd.index("-P") + 1])
        out = workdir / "media.mp4"
        out.write_bytes(b"tiktok-video")
        return ProcessResult(returncode=0, stdout=b"", stderr=""), {
            "final_file": str(out),
            "saw_size_skip": False,
        }

    monkeypatch.setattr(svc, "_run_download", fake_run)
    wd = tmp_path / "job"
    wd.mkdir()
    path = await svc.download(
        "https://www.tiktok.com/@u/video/123",
        "bestvideo+bestaudio/best",
        wd,
        token=CancellationToken(),
        progress_cb=_noop,
    )
    cmd = captured["cmd"]
    assert cmd[cmd.index("-f") + 1] == YtDlpService.TIKTOK_BEST_SELECTOR
    assert "format_id!^=download" in YtDlpService.TIKTOK_BEST_SELECTOR
    assert path.read_bytes() == b"tiktok-video"

    # Non-TikTok URLs keep the generic selector.
    wd2 = tmp_path / "job2"
    wd2.mkdir()
    await svc.download(
        "https://www.youtube.com/watch?v=x",
        "bestvideo+bestaudio/best",
        wd2,
        token=CancellationToken(),
        progress_cb=_noop,
    )
    assert captured["cmd"][captured["cmd"].index("-f") + 1] == "bestvideo+bestaudio/best"


async def test_tiktok_audio_only_keeps_audio_selector(tmp_path, monkeypatch) -> None:
    svc = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False, ytdlp_concurrent_fragments=1))
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        captured["cmd"] = list(cmd)
        workdir = Path(cmd[cmd.index("-P") + 1])
        out = workdir / "media.m4a"
        out.write_bytes(b"audio")
        return ProcessResult(returncode=0, stdout=b"", stderr=""), {
            "final_file": str(out),
            "saw_size_skip": False,
        }

    monkeypatch.setattr(svc, "_run_download", fake_run)
    wd = tmp_path / "job"
    wd.mkdir()
    await svc.download(
        "https://www.tiktok.com/@u/video/123",
        "bestaudio/best",
        wd,
        token=CancellationToken(),
        progress_cb=_noop,
        audio_only=True,
    )
    assert captured["cmd"][captured["cmd"].index("-f") + 1] == "bestaudio/best"


async def test_updater_reads_version_from_metadata_without_subprocess(tmp_path, monkeypatch) -> None:
    updater = YtDlpUpdater(make_settings(tmp_path))

    async def boom(*args, **kwargs):
        raise AssertionError("version probe must not spawn yt-dlp")

    monkeypatch.setattr("mediabot.updater.run_streaming_process", boom)
    assert await updater.read_current_version() == importlib.metadata.version("yt-dlp")
    assert _ytdlp_version() == importlib.metadata.version("yt-dlp")


def test_new_latency_settings_defaults(tmp_path) -> None:
    settings = make_settings(tmp_path)
    assert settings.audio_bitrate_verify is False
    assert settings.ffmpeg_aac_coder == "fast"
    assert settings.tiktok_proxy is None and settings.instagram_proxy is None
    assert make_settings(tmp_path, ffmpeg_aac_coder=" TwoLoop ").ffmpeg_aac_coder == "twoloop"
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        make_settings(tmp_path, ffmpeg_aac_coder="anmr")


async def test_expected_telegram_errors_are_handled_without_traceback() -> None:
    from datetime import datetime, timezone

    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
    from aiogram.methods import SendMessage
    from aiogram.types import Chat, ErrorEvent, Message, Update

    from mediabot.app import _on_handler_error

    msg = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"), text="x")
    blocked = ErrorEvent(
        update=Update(update_id=1, message=msg),
        exception=TelegramForbiddenError(
            method=SendMessage(chat_id=1, text="x"), message="Forbidden: bot was blocked by the user"
        ),
    )
    assert await _on_handler_error(blocked) is True
    not_modified = ErrorEvent(
        update=Update(update_id=2, message=msg),
        exception=TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"), message="Bad Request: message is not modified"
        ),
    )
    assert await _on_handler_error(not_modified) is True
    # Unexpected Bad Requests (real bugs like bad entities) must propagate.
    from aiogram.dispatcher.event.bases import UNHANDLED

    unexpected = ErrorEvent(
        update=Update(update_id=3, message=msg),
        exception=TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"), message="Bad Request: can't parse entities"
        ),
    )
    assert await _on_handler_error(unexpected) is UNHANDLED


def test_http_status_ignores_five_digit_platform_codes() -> None:
    assert YtDlpService._http_status("Video not available, status code 10231") is None
    assert YtDlpService._http_status("status code 10204") is None
    assert YtDlpService._http_status("unable to download video data: HTTP Error 403: Forbidden") == 403


async def test_custom_ytdlp_bin_disables_metadata_version(tmp_path) -> None:
    settings = make_settings(tmp_path, ytdlp_bin="yt-dlp-custom")
    assert _ytdlp_version(settings) is None
    updater = YtDlpUpdater(settings)
    calls = {"n": 0}

    async def fake_run(cmd, **kwargs):
        calls["n"] += 1
        return ProcessResult(returncode=0, stdout=b"2026.12.12\n", stderr="")

    import mediabot.updater as updater_mod

    original = updater_mod.run_streaming_process
    updater_mod.run_streaming_process = fake_run
    try:
        assert await updater.read_current_version() == "2026.12.12"
    finally:
        updater_mod.run_streaming_process = original
    assert calls["n"] == 1


async def test_geo_blocked_download_is_not_retried(tmp_path, monkeypatch) -> None:
    from mediabot.errors import GeoBlockedError

    svc = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False, ytdlp_concurrent_fragments=1))
    calls = {"n": 0}

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        calls["n"] += 1
        return ProcessResult(
            returncode=1, stdout=b"", stderr="ERROR: [TikTok] 123: Video not available, status code 10231"
        ), {"final_file": None, "saw_size_skip": False}

    monkeypatch.setattr(svc, "_run_download", fake_run)
    wd = tmp_path / "job"
    wd.mkdir()
    with pytest.raises(GeoBlockedError):
        await svc.download(
            "https://www.tiktok.com/@u/video/123",
            "bestvideo+bestaudio/best",
            wd,
            token=CancellationToken(),
            progress_cb=_noop,
        )
    assert calls["n"] == 1
