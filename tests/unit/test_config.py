"""Configuration validation and secret-handling tests."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from mediabot.config import Settings

from tests.support import TEST_TOKEN, make_settings


def test_token_is_secret_in_repr_and_str(tmp_path) -> None:
    settings = make_settings(tmp_path)
    assert settings.token == TEST_TOKEN
    assert TEST_TOKEN not in repr(settings)
    assert TEST_TOKEN not in str(settings)
    assert "**********" in repr(settings)


def test_invalid_token_error_does_not_echo_secret() -> None:
    bad = "not-a-token-SUPER_SECRET_VALUE_1234567890"
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, telegram_bot_token=bad)
    text = str(exc_info.value)
    assert bad not in text
    assert "invalid format" in text.lower()


def test_cloud_limits_defaults_and_overrides(tmp_path) -> None:
    s = make_settings(tmp_path)
    assert (s.max_input_mb, s.max_output_mb) == (20, 50)
    assert s.max_input_bytes == 20 * 1024 * 1024
    assert s.max_output_bytes == 50 * 1024 * 1024
    s2 = make_settings(tmp_path, max_input_file_mb=10, max_output_file_mb=25)
    assert (s2.max_input_mb, s2.max_output_mb) == (10, 25)
    assert (s.max_source_mb, s2.max_source_mb) == (200, 100)  # 4x output, capped at 2000
    s3 = make_settings(tmp_path, max_source_download_mb=150)
    assert (s3.max_source_mb, s3.max_source_bytes) == (150, 150 * 1024 * 1024)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, max_source_download_mb=2001)
    assert s.max_concurrent_analyses == 4
    assert s.ytdlp_egress_guard is True
    with pytest.raises(ValidationError):
        make_settings(tmp_path, max_input_file_mb=21)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, max_output_file_mb=51)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, max_concurrent_analyses=0)


def test_local_mode_requires_base_url_and_allows_2000mb(tmp_path) -> None:
    with pytest.raises(ValidationError):
        make_settings(tmp_path, telegram_local_mode=True)
    s = make_settings(
        tmp_path,
        telegram_local_mode=True,
        telegram_api_base_url="http://127.0.0.1:8081/",
        max_input_file_mb=1500,
        max_output_file_mb=2000,
    )
    assert s.telegram_api_base_url == "http://127.0.0.1:8081"
    assert s.is_local_api is True
    assert s.max_output_mb == 2000
    with pytest.raises(ValidationError):
        make_settings(
            tmp_path,
            telegram_local_mode=True,
            telegram_api_base_url="http://127.0.0.1:8081",
            max_output_file_mb=2001,
        )


def test_webhook_validation(tmp_path) -> None:
    with pytest.raises(ValidationError):
        make_settings(tmp_path, bot_mode="webhook")
    with pytest.raises(ValidationError):
        make_settings(
            tmp_path, bot_mode="webhook", telegram_webhook_url="http://example.com/hook",
            telegram_webhook_secret="secret_1",
        )
    with pytest.raises(ValidationError):
        make_settings(
            tmp_path, bot_mode="webhook", telegram_webhook_url="https://example.com/hook",
        )
    with pytest.raises(ValidationError):
        make_settings(
            tmp_path, bot_mode="webhook", telegram_webhook_url="https://example.com/hook",
            telegram_webhook_secret="bad secret!",
        )
    s = make_settings(
        tmp_path, bot_mode="webhook", telegram_webhook_url="https://example.com/hook",
        telegram_webhook_secret="good_secret-1",
    )
    assert s.webhook_secret == "good_secret-1"
    assert "good_secret-1" not in repr(s)
    local = make_settings(
        tmp_path, bot_mode="webhook", telegram_local_mode=True,
        telegram_api_base_url="http://127.0.0.1:8081",
        telegram_webhook_url="http://127.0.0.1:9000/hook", telegram_webhook_secret="s",
    )
    assert local.webhook_secret == "s"


def test_env_file_loading_and_empty_values(tmp_path) -> None:
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=987654321:ENV_FILE_TOKEN_abcdefghijklmnopqrstuvwxyz\n"
        "BOT_LANGUAGE=en\nMAX_CONCURRENT_JOBS=3\nMAX_INPUT_FILE_MB=\nLOG_LEVEL=debug\n",
        encoding="utf-8",
    )
    s = Settings(_env_file=env_file, storage_dir=tmp_path / "data")
    assert s.token.startswith("987654321:")
    assert s.bot_language == "en"
    assert s.max_concurrent_jobs == 3
    assert s.max_input_mb == 20  # empty env value ignored -> default
    assert s.log_level == "DEBUG"
    assert s.work_root == (tmp_path / "data" / "work").resolve()


def test_ytdlp_command_and_validation(tmp_path) -> None:
    s = make_settings(tmp_path)
    assert s.ytdlp_command[1:] == ["-m", "yt_dlp"]
    s2 = make_settings(tmp_path, ytdlp_bin="/usr/local/bin/yt-dlp")
    assert s2.ytdlp_command == ["/usr/local/bin/yt-dlp"]
    with pytest.raises(ValidationError):
        make_settings(tmp_path, log_level="LOUD")
    with pytest.raises(ValidationError):
        make_settings(tmp_path, max_concurrent_jobs=0)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, telegram_api_base_url="ftp://example.com")
