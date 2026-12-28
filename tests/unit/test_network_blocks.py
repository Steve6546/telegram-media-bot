"""Network-level bot checks (YouTube "Sign in to confirm you're not a bot").

Covers the operator-side fixes for flagged networks (VPN / datacenter IPs):
per-site YOUTUBE_PROXY, browser cookie extraction and the dedicated bot_check
error with an actionable localized message.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from mediabot.errors import BotCheckError, ProviderBlockedError
from mediabot.i18n import STRINGS, error_message
from mediabot.process import ProcessResult
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings


def test_youtube_url_detection() -> None:
    assert YtDlpService._is_youtube_url("https://www.youtube.com/watch?v=1")
    assert YtDlpService._is_youtube_url("https://youtu.be/tO70lrrgCNs")
    assert YtDlpService._is_youtube_url("https://music.youtube.com/watch?v=1")
    assert YtDlpService._is_youtube_url("https://www.youtube-nocookie.com/embed/1")
    assert not YtDlpService._is_youtube_url("https://www.tiktok.com/@a/video/1")
    assert not YtDlpService._is_youtube_url("https://not-youtube.com/x")
    assert not YtDlpService._is_youtube_url(None)


async def test_youtube_proxy_selection_and_env_stripping(tmp_path, monkeypatch) -> None:
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    settings = make_settings(
        tmp_path,
        ytdlp_egress_guard=False,
        tiktok_proxy="http://tk-proxy:8080",
        youtube_proxy="http://yt-proxy:8082",
    )
    svc = YtDlpService(settings)
    assert await svc._proxy_args("https://youtu.be/abc") == ["--proxy", "http://yt-proxy:8082"]
    assert await svc._proxy_args("https://www.youtube.com/watch?v=1") == ["--proxy", "http://yt-proxy:8082"]
    assert await svc._proxy_args("https://www.tiktok.com/@a/video/1") == ["--proxy", "http://tk-proxy:8080"]
    assert await svc._proxy_args("https://example.com/v.mp4") == []

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    env = svc._subprocess_env()
    assert env is not None and "HTTPS_PROXY" not in env


def test_cookies_from_browser_args(tmp_path) -> None:
    svc = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False, ytdlp_cookies_from_browser="firefox"))
    args = svc._common_args()
    assert args[args.index("--cookies-from-browser") + 1] == "firefox"

    plain = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False))
    assert "--cookies-from-browser" not in plain._common_args()


def test_cookies_from_browser_and_youtube_proxy_validation(tmp_path) -> None:
    settings = make_settings(tmp_path, ytdlp_cookies_from_browser="  firefox:default-release ")
    assert settings.ytdlp_cookies_from_browser == "firefox:default-release"
    assert make_settings(tmp_path, ytdlp_cookies_from_browser="   ").ytdlp_cookies_from_browser is None
    assert make_settings(tmp_path, youtube_proxy="").youtube_proxy is None
    with pytest.raises(ValidationError):
        make_settings(tmp_path, ytdlp_cookies_from_browser="--exec")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: [youtube] tO70lrrgCNs: Sign in to confirm you're not a bot. This helps protect our community.",
        "ERROR: [youtube] tO70lrrgCNs: Sign in to confirm you\u2019re not a bot.",
    ],
)
def test_bot_check_classification_is_specific(stderr: str) -> None:
    exc = YtDlpService._map_error(stderr)
    assert isinstance(exc, BotCheckError)
    assert isinstance(exc, ProviderBlockedError)
    assert exc.user_key == "bot_check"
    for lang in ("ar", "en"):
        message = error_message(lang, exc.user_key)
        assert "bot_check" not in message and message.strip()
        assert "VPN" in message and "YTDLP_COOKIES_FROM_BROWSER" in message and "YOUTUBE_PROXY" in message


def test_plain_403_is_not_bot_check() -> None:
    exc = YtDlpService._map_error("ERROR: unable to download video data: HTTP Error 403: Forbidden")
    assert isinstance(exc, ProviderBlockedError) and not isinstance(exc, BotCheckError)
    assert exc.user_key == "provider_blocked"


def test_bot_check_messages_localized_in_both_languages() -> None:
    assert set(STRINGS["ar"]) == set(STRINGS["en"])
    assert "error_bot_check" in STRINGS["ar"] and "error_bot_check" in STRINGS["en"]


async def test_bot_check_analyze_retries_once_then_raises(tmp_path, monkeypatch) -> None:
    svc = YtDlpService(make_settings(tmp_path, ytdlp_egress_guard=False))
    calls = {"n": 0}

    async def fake_run(cmd, **kwargs):
        calls["n"] += 1
        return ProcessResult(
            returncode=1,
            stdout=b"",
            stderr="ERROR: [youtube] tO70lrrgCNs: Sign in to confirm you\u2019re not a bot.",
        )

    monkeypatch.setattr("mediabot.ytdlp.run_streaming_process", fake_run)
    with pytest.raises(BotCheckError):
        await svc.analyze("https://youtu.be/tO70lrrgCNs")
    assert calls["n"] == 2  # one fresh retry, then a specific actionable error
