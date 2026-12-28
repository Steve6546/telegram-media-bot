"""Reliability tests: error classification, download retries, sanitized diagnostics, yt-dlp updater."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from mediabot.config import Settings
from mediabot.errors import (
    DownloadError,
    MediaUnavailableError,
    ProviderBlockedError,
    UnsupportedFormatError,
    safe_detail,
)
from mediabot.process import CancellationToken, ProcessResult
from mediabot.storage import StorageManager
from mediabot.task_queue import Job, JobState, TaskQueue
from mediabot.updater import YtDlpUpdater, is_newer, parse_version
from mediabot.ytdlp import YtDlpService

from tests.support import make_settings


# ---------------------------------------------------------------------------
# safe_detail
# ---------------------------------------------------------------------------
def test_safe_detail_strips_urls_tokens_and_secrets() -> None:
    raw = (
        "ERROR: unable to download video data: HTTP Error 403 https://rr1.googlevideo.com/videoplayback"
        "?expire=123&sig=abc token=123456789:ABCDEFGHIJKLMNOPQRSTUVWX\nsecond line"
    )
    detail = safe_detail(raw)
    assert "googlevideo" not in detail and "<url>" in detail
    assert "ABCDEFGHIJKLMNOPQRSTUVWX" not in detail
    assert "<token>" in detail or "<redacted>" in detail
    assert "\n" not in detail
    assert "HTTP Error 403" in detail
    assert len(safe_detail("x" * 1000)) == 300
    assert safe_detail("") == ""


# ---------------------------------------------------------------------------
# error classification
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("ERROR: unable to download video data: HTTP Error 403: Forbidden", ProviderBlockedError),
        ("ERROR: [youtube] abc: Sign in to confirm you're not a bot", ProviderBlockedError),
        ("ERROR: [youtube] abc: Too Many Requests", ProviderBlockedError),
        ("ERROR: [youtube] abc: Requested format is not available", UnsupportedFormatError),
        ("ERROR: [youtube] abc: This video is DRM protected", MediaUnavailableError),
        ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access", None),
        ("ERROR: [youtube] abc: This video is unavailable", MediaUnavailableError),
        ("ERROR: something totally unexpected", DownloadError),
    ],
)
def test_error_classification(stderr: str, expected) -> None:
    exc = YtDlpService._map_error(stderr)
    if expected is None:
        # "private video ... sign in" stays AuthRequired, not ProviderBlocked.
        assert not isinstance(exc, ProviderBlockedError)
        assert exc.user_key == "auth_required"
    else:
        assert isinstance(exc, expected), f"{stderr!r} -> {type(exc).__name__}"


def test_http_status_is_attached() -> None:
    exc = YtDlpService._map_error("ERROR: unable to download video data: HTTP Error 403: Forbidden")
    assert getattr(exc, "http_status", None) == 403
    assert exc.user_key == "provider_blocked"


# ---------------------------------------------------------------------------
# download retries
# ---------------------------------------------------------------------------
def _service(tmp_path: Path) -> YtDlpService:
    settings = make_settings(tmp_path, ytdlp_egress_guard=False, ytdlp_concurrent_fragments=1)
    return YtDlpService(settings)


async def _noop(_update) -> None:
    return None


async def test_download_falls_back_from_cached_info_and_succeeds(tmp_path, monkeypatch) -> None:
    svc = _service(tmp_path)
    workdir = tmp_path / "job"
    workdir.mkdir()
    calls: list[str] = []

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        uses_info = any("--load-info-json" in str(part) for part in cmd)
        calls.append("info" if uses_info else "fresh")
        if uses_info:
            return ProcessResult(returncode=1, stdout=b"", stderr="ERROR: HTTP Error 403: Forbidden"), {"final_file": None, "saw_size_skip": False}
        out = workdir / "media.mp4"
        out.write_bytes(b"video-bytes")
        return ProcessResult(returncode=0, stdout=b"", stderr=""), {"final_file": str(out), "saw_size_skip": False}

    monkeypatch.setattr(svc, "_run_download", fake_run)
    svc.info_cache.set("https://example.com/v", b'{"id":"v"}')
    svc.info_cache.set("https://example.com/other", b'{"id":"other"}')
    path = await svc.download(
        "https://example.com/v", "best", workdir, token=CancellationToken(), progress_cb=_noop
    )
    assert path.read_bytes() == b"video-bytes"
    assert calls == ["info", "fresh"]
    assert svc.info_cache.get("https://example.com/v") is None  # stale entry dropped
    assert svc.info_cache.get("https://example.com/other") == b'{"id":"other"}'
    assert svc.info_cache.total_bytes == len(b'{"id":"other"}')


async def test_download_retries_transient_fresh_failure_once_more(tmp_path, monkeypatch) -> None:
    svc = _service(tmp_path)
    workdir = tmp_path / "job"
    workdir.mkdir()
    attempts = {"n": 0}

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        attempts["n"] += 1
        if attempts["n"] < 2:
            return ProcessResult(
                returncode=1, stdout=b"", stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden"
            ), {"final_file": None, "saw_size_skip": False}
        out = workdir / "media.mp4"
        out.write_bytes(b"ok")
        return ProcessResult(returncode=0, stdout=b"", stderr=""), {"final_file": str(out), "saw_size_skip": False}

    monkeypatch.setattr(svc, "_run_download", fake_run)
    path = await svc.download("https://example.com/v", "best", workdir, token=CancellationToken(), progress_cb=_noop)
    assert path.read_bytes() == b"ok"
    assert attempts["n"] == 2


async def test_download_exhausted_retries_raises_provider_blocked(tmp_path, monkeypatch) -> None:
    svc = _service(tmp_path)
    workdir = tmp_path / "job"
    workdir.mkdir()
    attempts = {"n": 0}

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        attempts["n"] += 1
        return ProcessResult(
            returncode=1, stdout=b"", stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden"
        ), {"final_file": None, "saw_size_skip": False}

    monkeypatch.setattr(svc, "_run_download", fake_run)
    with pytest.raises(ProviderBlockedError):
        await svc.download("https://example.com/v", "best", workdir, token=CancellationToken(), progress_cb=_noop)
    assert attempts["n"] == 2  # fresh + one retry (no cached info JSON)


async def test_download_does_not_retry_non_transient_format_error(tmp_path, monkeypatch) -> None:
    svc = _service(tmp_path)
    workdir = tmp_path / "job"
    workdir.mkdir()
    attempts = {"n": 0}

    async def fake_run(cmd, *, token, progress_cb, progress_label, trace=None):
        attempts["n"] += 1
        return ProcessResult(
            returncode=1, stdout=b"", stderr="ERROR: Requested format is not available"
        ), {"final_file": None, "saw_size_skip": False}

    monkeypatch.setattr(svc, "_run_download", fake_run)
    with pytest.raises(UnsupportedFormatError):
        await svc.download("https://example.com/v", "best", workdir, token=CancellationToken(), progress_cb=_noop)
    assert attempts["n"] == 1


# ---------------------------------------------------------------------------
# failure diagnostics through TaskQueue
# ---------------------------------------------------------------------------
async def test_failed_job_logs_sanitized_detail_without_urls(tmp_path, caplog) -> None:
    storage = StorageManager(tmp_path / "work", salt="s", min_free_bytes=0)
    queue = TaskQueue(max_workers=1, max_queue_size=4, max_active_per_user=1, storage=storage)
    queue.start()
    try:
        async def runner(job: Job, token: CancellationToken) -> None:
            raise ProviderBlockedError(
                "ERROR: unable to download video data: HTTP Error 403 https://secret.example/x?sig=abc"
            )

        job = Job(user_id=1, chat_id=1, kind="download", dedupe_key="k1", runner=runner)
        with caplog.at_level(logging.WARNING, logger="mediabot.task_queue"):
            queue.submit(job)
            for _ in range(200):
                if job.state is JobState.FAILED:
                    break
                import asyncio

                await asyncio.sleep(0.02)
        assert job.state is JobState.FAILED
        messages = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "ProviderBlockedError" in messages and "provider_blocked" in messages
        assert "detail=ERROR: unable to download video data: HTTP Error 403 <url>" in messages
        assert "secret.example" not in messages
        metrics = job.trace.metrics(outcome="failed", reason="x", detail=safe_detail(job.error.detail)) if job.trace else {}
        assert "secret.example" not in str(metrics)
    finally:
        await queue.stop()


# ---------------------------------------------------------------------------
# yt-dlp updater
# ---------------------------------------------------------------------------
def test_version_parsing_and_comparison() -> None:
    assert parse_version("2026.12.12") == (2026, 12, 12)
    assert parse_version("2026.12.12.123456") == (2026, 12, 12, 123456)
    assert parse_version(None) == ()
    assert is_newer("2026.12.13", "2026.12.12") is True
    assert is_newer("2026.12.12", "2026.12.12") is False
    assert is_newer("2026.9.1", "2026.12.1") is False
    assert is_newer(None, "2026.12.12") is False


async def test_updater_skips_when_busy_and_updates_when_idle(tmp_path) -> None:
    settings = make_settings(tmp_path, ytdlp_auto_update=True, ytdlp_update_interval_hours=6)
    versions = {"current": "2026.01.01", "installed": []}
    idle = {"value": False}
    updater = YtDlpUpdater(settings, is_idle=lambda: idle["value"])

    async def read_current():
        return versions["current"]

    async def fetch_latest():
        return "2026.12.12"

    async def install(version: str):
        versions["installed"].append(version)
        versions["current"] = version
        return True

    updater.read_current_version = read_current  # type: ignore[method-assign]
    updater.fetch_latest_version = fetch_latest  # type: ignore[method-assign]
    updater.install_version = install  # type: ignore[method-assign]

    assert await updater.check_and_update() == "skipped_busy"
    assert versions["installed"] == []

    idle["value"] = True
    assert await updater.check_and_update() == "updated"
    assert versions["installed"] == ["2026.12.12"]
    assert updater.current_version == "2026.12.12"

    # Up to date now -> no further install.
    assert await updater.check_and_update() == "up_to_date"
    assert versions["installed"] == ["2026.12.12"]


async def test_updater_reports_update_failure_without_raising(tmp_path) -> None:
    settings = make_settings(tmp_path, ytdlp_auto_update=True)
    updater = YtDlpUpdater(settings)

    async def read_current():
        return "2026.01.01"

    async def fetch_latest():
        return "2026.12.12"

    async def install(version: str):
        return False

    updater.read_current_version = read_current  # type: ignore[method-assign]
    updater.fetch_latest_version = fetch_latest  # type: ignore[method-assign]
    updater.install_version = install  # type: ignore[method-assign]
    assert await updater.check_and_update() == "update_failed"


def test_updater_disabled_by_config(tmp_path) -> None:
    assert YtDlpUpdater(make_settings(tmp_path, ytdlp_auto_update=False)).enabled is False
    assert YtDlpUpdater(make_settings(tmp_path, ytdlp_update_interval_hours=0)).enabled is False
    assert YtDlpUpdater(make_settings(tmp_path, ytdlp_auto_update=True)).enabled is True


# ---------------------------------------------------------------------------
# config: operator extra args
# ---------------------------------------------------------------------------
def test_extra_ytdlp_args_are_split_and_passed(tmp_path) -> None:
    settings: Settings = make_settings(
        tmp_path, ytdlp_extra_args='--extractor-args "youtube:player_client=web,ios"'
    )
    assert settings.ytdlp_extra_arg_list == ["--extractor-args", "youtube:player_client=web,ios"]
    svc = YtDlpService(settings)
    args = svc._common_args()
    assert args[-2:] == ["--extractor-args", "youtube:player_client=web,ios"]
    assert make_settings(tmp_path, ytdlp_extra_args="  ").ytdlp_extra_arg_list == []


# ---------------------------------------------------------------------------
# analyze retry on transient platform block
# ---------------------------------------------------------------------------
async def test_analyze_retries_once_on_transient_block(tmp_path, monkeypatch) -> None:
    svc = _service(tmp_path)
    calls = {"n": 0}
    info_json = (
        b'{"extractor_key":"Youtube","title":"T","duration":5,"formats":'
        b'[{"format_id":"18","ext":"mp4","height":360,"vcodec":"avc1","acodec":"mp4a"}]}'
    )

    async def fake_run(cmd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return ProcessResult(
                returncode=1, stdout=b"", stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden"
            )
        return ProcessResult(returncode=0, stdout=info_json, stderr="")

    monkeypatch.setattr("mediabot.ytdlp.run_streaming_process", fake_run)
    info = await svc.analyze("https://www.youtube.com/watch?v=abc")
    assert calls["n"] == 2
    assert info.title == "T" and info.heights == (360,)


async def test_analyze_does_not_retry_definitive_unavailable(tmp_path, monkeypatch) -> None:
    svc = _service(tmp_path)
    calls = {"n": 0}

    async def fake_run(cmd, **kwargs):
        calls["n"] += 1
        return ProcessResult(returncode=1, stdout=b"", stderr="ERROR: [youtube] abc: This video is unavailable")

    monkeypatch.setattr("mediabot.ytdlp.run_streaming_process", fake_run)
    with pytest.raises(MediaUnavailableError):
        await svc.analyze("https://www.youtube.com/watch?v=abc")
    assert calls["n"] == 1
