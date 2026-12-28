"""Telegram update handlers: commands, URL flow, upload flow, callbacks, job runners."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    LinkPreviewOptions,
    Message,
)

from ..config import Settings
from ..errors import (
    FileReceiveError,
    FileTooLargeError,
    JobCancelledError,
    MediaBotError,
    StorageError,
)
from ..ffmpeg import FFmpegService
from ..formats import (
    build_audio_options,
    build_video_options,
    find_audio_target,
    find_video_target,
    get_audio_option,
)
from ..i18n import (
    SUPPORTED_LANGUAGES,
    format_size,
    t,
)
from ..models import (
    AUDIO_EXTS,
    VIDEO_EXTS,
    AudioTarget,
    MediaInfo,
    ProgressUpdate,
    VideoTarget,
)
from ..process import CancellationToken
from ..services import ConversionEngine, DownloadManager
from ..storage import StorageManager
from ..task_queue import Job, JobState, TaskQueue
from . import keyboards as kb
from .middleware import UserRateLimiter
from .presenters import (
    error_text,
    esc,
    media_info_text,
    upload_info_text,
)
from .sessions import SessionStore, UploadMenuState, UrlMenuState
from .telegram_ops import (
    DeliveryService,
    ProgressReporter,
    answer_callback,
    edit_text_result,
    safe_edit_text,
)

logger = logging.getLogger(__name__)
router = Router(name="mediabot")

_ALLOWED_DOC_EXTS = {f".{e}" for e in VIDEO_EXTS | AUDIO_EXTS} | {
    ".mka", ".ogv", ".amr", ".aiff", ".aif", ".alac", ".m4b",
}
_MIME_EXT = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
    "video/x-msvideo": "avi",
    "video/mpeg": "mpg",
    "video/3gpp": "3gp",
}


@dataclass
class BotServices:
    settings: Settings
    bot: Bot
    queue: TaskQueue
    storage: StorageManager
    sessions: SessionStore
    downloads: DownloadManager
    conversions: ConversionEngine
    delivery: DeliveryService
    ffmpeg: FFmpegService
    # Navigation limiter (callbacks / plain messages); commands are exempt.
    rate_limiter: UserRateLimiter | None = None
    # Expensive-action limiter (URL analysis / file uploads).
    action_limiter: UserRateLimiter | None = None
    # Returns the highest Telegram update_id processed so far (for clean
    # polling shutdown: confirming it stops Telegram redelivering old updates).
    update_id_getter: Callable[[], int | None] | None = None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _lang(services: BotServices, user_id: int) -> str:
    return services.sessions.get_language(user_id)


def _trace_stage(job: Job, name: str):
    """Stage timer context manager (no-op for jobs created without a trace)."""
    if job.trace is None:
        return contextlib.nullcontext()
    return job.trace.stage(name)


def _action_limited(services: BotServices, user_id: int, lang: str) -> str | None:
    """Return a user-facing wait message when the action budget is exhausted."""
    limiter = services.action_limiter
    if limiter is None:
        return None
    allowed, retry_after = limiter.allow(user_id)
    if allowed:
        return None
    return t(lang, "error_rate_limited", seconds=retry_after)


_STATE_KEYS = {
    JobState.CREATED: "state_queued",
    JobState.QUEUED: "state_queued",
    JobState.RUNNING: "state_running",
    JobState.ANALYZING: "state_analyzing",
    JobState.DOWNLOADING: "state_downloading",
    JobState.PROCESSING: "state_processing",
    JobState.UPLOADING: "state_uploading",
}


async def _edit_or_resend(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup=None,
) -> int:
    result = await edit_text_result(
        bot, chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup
    )
    if result in {"ok", "not_modified"}:
        return message_id
    if result != "not_editable":
        # Transient failure (network / Telegram rate limit): keep the existing
        # message instead of sending a duplicate one.
        return message_id
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return sent.message_id
    except TelegramAPIError:
        return message_id


async def _callback_context(
    callback: CallbackQuery, services: BotServices
) -> tuple[Message, int, str, int] | None:
    user = callback.from_user
    lang = _lang(services, user.id)
    msg = callback.message
    if not isinstance(msg, Message):
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return None
    if msg.chat.type != "private":
        await answer_callback(callback, text=t(lang, "private_only"), show_alert=True)
        return None
    return msg, user.id, lang, msg.message_id


def _video_label(option, lang: str) -> str:
    if option.key == "best":
        base = t(lang, "label_best")
        return f"{base} ({option.height}p)" if option.height else base
    return f"{option.height}p"


def _audio_label(target: AudioTarget, bitrate_kbps: int | None) -> str:
    return f"{target.label} {bitrate_kbps}kbps" if bitrate_kbps else target.label


def _dedupe_hash(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


async def _create_job_workdir(services: BotServices, user_id: int) -> Path:
    try:
        await services.storage.ensure_free_space()
        return await services.storage.prepare_job_dir(user_id, uuid.uuid4().hex[:16])
    except MediaBotError:
        raise
    except OSError as exc:
        raise StorageError(f"could not create job directory: {exc}") from exc


def _on_cancel_callback(bot: Bot, chat_id: int, message_id: int, lang: str):
    async def _on_cancel(job: Job) -> None:
        await safe_edit_text(
            bot, chat_id=chat_id, message_id=message_id, text=t(lang, "status_cancelled")
        )

    return _on_cancel


def _on_error_callback(bot: Bot, chat_id: int, message_id: int, lang: str, settings: Settings):
    async def _on_error(job: Job, exc: BaseException) -> None:
        await safe_edit_text(
            bot, chat_id=chat_id, message_id=message_id, text=error_text(exc, lang, settings)
        )

    return _on_error


async def _launch_job(services: BotServices, job: Job, status_message_id: int, lang: str) -> bool:
    """Register the job first (so /cancel always finds it), then show queued state."""
    try:
        services.queue.submit(job)
    except MediaBotError as exc:
        if job.workdir is not None:
            await services.storage.cleanup_job(job.workdir)
        await safe_edit_text(
            services.bot,
            chat_id=job.chat_id,
            message_id=status_message_id,
            text=error_text(exc, lang, services.settings),
        )
        return False
    await safe_edit_text(
        services.bot,
        chat_id=job.chat_id,
        message_id=status_message_id,
        text=t(lang, "phase_queued"),
        reply_markup=kb.cancel_job_keyboard(job_id=job.id, lang=lang),
    )
    return True


# ---------------------------------------------------------------------------
# Job runners (executed by TaskQueue workers)
# ---------------------------------------------------------------------------
async def _run_analyze(
    job: Job,
    token: CancellationToken,
    *,
    url: str,
    message: Message,
    lang: str,
    services: BotServices,
) -> None:
    """URL analysis as a tracked, cancellable job (stage: ANALYZING)."""
    job.set_stage(JobState.ANALYZING)

    async def extract() -> MediaInfo:
        with _trace_stage(job, "analyze"):
            return await services.downloads.analyze_url(url, token=token, trace=job.trace)

    # Start both I/O operations now, but only publish results to the confirmed message.
    analysis = asyncio.create_task(extract())
    try:
        with _trace_stage(job, "ack"):
            status = await message.answer(t(lang, "url_analyzing"), parse_mode=ParseMode.HTML)
    except BaseException:
        analysis.cancel()
        await asyncio.gather(analysis, return_exceptions=True)
        raise
    status_message_id = status.message_id
    job.on_cancel = _on_cancel_callback(services.bot, job.chat_id, status_message_id, lang)
    job.on_error = _on_error_callback(services.bot, job.chat_id, status_message_id, lang, services.settings)
    info = await analysis
    token.raise_if_cancelled()
    video_options = build_video_options(info, services.settings.max_output_bytes)
    if not video_options and not info.has_audio:
        await safe_edit_text(
            services.bot, chat_id=job.chat_id, message_id=status_message_id,
            text=t(lang, "status_failed", message=esc(t(lang, "no_options"))),
        )
        return
    state = await services.sessions.add_url_menu(
        user_id=job.user_id, chat_id=job.chat_id, lang=lang, info=info
    )
    text = media_info_text(info, lang)
    markup = kb.url_options_keyboard(
        sid=state.sid, lang=lang, video_options=video_options, has_audio=info.has_audio
    )
    with _trace_stage(job, "menu"):
        await _edit_or_resend(services.bot, job.chat_id, status_message_id, text, markup)


async def _run_video_download(
    job: Job,
    token: CancellationToken,
    *,
    info: MediaInfo,
    option,
    lang: str,
    status_message_id: int,
    services: BotServices,
) -> None:
    reporter = ProgressReporter(
        services.bot,
        chat_id=job.chat_id,
        message_id=status_message_id,
        lang=lang,
        interval=services.settings.progress_update_interval_seconds,
        reply_markup=kb.cancel_job_keyboard(job_id=job.id, lang=lang),
    )
    label = _video_label(option, lang)

    async def on_progress(update: ProgressUpdate) -> None:
        if job.trace is not None and (update.downloaded_bytes or 0) > 0:
            job.trace.mark("first_byte_at")
        if update.label is None:
            update = replace(update, label=label)
        await reporter.update(update)

    assert job.workdir is not None
    job.set_stage(JobState.DOWNLOADING)
    with _trace_stage(job, "download"):
        path = await services.downloads.download_video(
            info, option, job.workdir, token=token, progress_cb=on_progress, progress_label=label,
            trace=job.trace,
        )
    if job.trace is not None:
        job.trace.add_bytes(path.stat().st_size)
    token.raise_if_cancelled()
    job.set_stage(JobState.PROCESSING)
    with _trace_stage(job, "probe"):
        probe = await services.conversions.probe(path, token=token, trace=job.trace)
    if job.trace is not None and probe.duration:
        job.trace.add("media_duration_s", probe.duration)
    ext = path.suffix.lower() or ".mp4"
    kind = "video" if probe.has_video else "audio"
    token.raise_if_cancelled()
    job.set_stage(JobState.UPLOADING)
    await reporter.update(ProgressUpdate(phase="uploading"), force=True)
    if job.trace is not None:
        job.trace.add("upload_bytes", path.stat().st_size)
    with _trace_stage(job, "upload"):
        await services.delivery.send_media(
            chat_id=job.chat_id,
            path=path,
            kind=kind,
            display_title=info.title,
            label=label,
            ext=ext,
            lang=lang,
            duration=probe.duration or info.duration,
            width=probe.width,
            height=probe.height,
            performer=info.uploader,
            token=token,
        )
    job.delivered = True
    await reporter.finish(t(lang, "status_done"))


async def _run_audio_download(
    job: Job,
    token: CancellationToken,
    *,
    info: MediaInfo,
    target: AudioTarget,
    bitrate_kbps: int | None,
    lang: str,
    status_message_id: int,
    services: BotServices,
) -> None:
    reporter = ProgressReporter(
        services.bot,
        chat_id=job.chat_id,
        message_id=status_message_id,
        lang=lang,
        interval=services.settings.progress_update_interval_seconds,
        reply_markup=kb.cancel_job_keyboard(job_id=job.id, lang=lang),
    )
    download_label = t(lang, "audio_only_label")

    async def on_download_progress(update: ProgressUpdate) -> None:
        if job.trace is not None and (update.downloaded_bytes or 0) > 0:
            job.trace.mark("first_byte_at")
        await reporter.update(replace(update, label=download_label))

    assert job.workdir is not None
    job.set_stage(JobState.DOWNLOADING)
    with _trace_stage(job, "download"):
        source = await services.downloads.download_audio_source(
            info, job.workdir, token=token, progress_cb=on_download_progress, progress_label=download_label,
            trace=job.trace,
        )
    if job.trace is not None:
        job.trace.add_bytes(source.stat().st_size)
    token.raise_if_cancelled()
    job.set_stage(JobState.PROCESSING)
    with _trace_stage(job, "probe"):
        probe = await services.conversions.probe(source, token=token, trace=job.trace)
    if job.trace is not None and probe.duration:
        job.trace.add("media_duration_s", probe.duration)
    label = _audio_label(target, bitrate_kbps)

    async def on_convert_progress(update: ProgressUpdate) -> None:
        await reporter.update(replace(update, label=label))

    with _trace_stage(job, "convert"):
        output = await services.conversions.convert_audio(
            source,
            job.workdir,
            probe=probe,
            target=target,
            bitrate_kbps=bitrate_kbps,
            token=token,
            progress_cb=on_convert_progress,
            trace=job.trace,
        )
    token.raise_if_cancelled()
    job.set_stage(JobState.UPLOADING)
    await reporter.update(ProgressUpdate(phase="uploading"), force=True)
    if job.trace is not None:
        job.trace.add("upload_bytes", output.stat().st_size)
    with _trace_stage(job, "upload"):
        await services.delivery.send_media(
            chat_id=job.chat_id,
            path=output,
            kind="audio",
            display_title=info.title,
            label=label,
            ext=target.ext,
            lang=lang,
            duration=probe.duration,
            performer=info.uploader,
            token=token,
        )
    job.delivered = True
    await reporter.finish(t(lang, "status_done"))


async def _run_original_audio(
    job: Job,
    token: CancellationToken,
    *,
    info: MediaInfo,
    lang: str,
    status_message_id: int,
    services: BotServices,
) -> None:
    """Send the source audio as-is (no FFmpeg conversion)."""
    reporter = ProgressReporter(
        services.bot,
        chat_id=job.chat_id,
        message_id=status_message_id,
        lang=lang,
        interval=services.settings.progress_update_interval_seconds,
        reply_markup=kb.cancel_job_keyboard(job_id=job.id, lang=lang),
    )
    download_label = t(lang, "audio_original_short")

    async def on_download_progress(update: ProgressUpdate) -> None:
        if job.trace is not None and (update.downloaded_bytes or 0) > 0:
            job.trace.mark("first_byte_at")
        await reporter.update(replace(update, label=download_label))

    assert job.workdir is not None
    job.set_stage(JobState.DOWNLOADING)
    with _trace_stage(job, "download"):
        source = await services.downloads.download_audio_source(
            info, job.workdir, token=token, progress_cb=on_download_progress,
            progress_label=download_label, trace=job.trace,
        )
    if job.trace is not None:
        job.trace.add_bytes(source.stat().st_size)
    token.raise_if_cancelled()
    job.set_stage(JobState.PROCESSING)
    with _trace_stage(job, "probe"):
        probe = await services.conversions.probe(source, token=token, trace=job.trace)
    if job.trace is not None and probe.duration:
        job.trace.add("media_duration_s", probe.duration)
    if not probe.has_audio:
        from ..errors import NoAudioStreamError

        raise NoAudioStreamError("source has no audio stream")
    ext = source.suffix.lower() or ".m4a"
    label = t(lang, "audio_original_label", ext=ext.lstrip(".").upper())
    token.raise_if_cancelled()
    job.set_stage(JobState.UPLOADING)
    await reporter.update(ProgressUpdate(phase="uploading"), force=True)
    if job.trace is not None:
        job.trace.add("upload_bytes", source.stat().st_size)
    with _trace_stage(job, "upload"):
        await services.delivery.send_media(
            chat_id=job.chat_id,
            path=source,
            kind="audio" if ext in {".mp3", ".m4a"} else "file",
            display_title=info.title,
            label=label,
            ext=ext,
            lang=lang,
            duration=probe.duration,
            performer=info.uploader,
            token=token,
        )
    job.delivered = True
    await reporter.finish(t(lang, "status_done"))


async def _run_upload_conversion(
    job: Job,
    token: CancellationToken,
    *,
    input_path: Path,
    probe,
    target: AudioTarget | VideoTarget,
    bitrate_kbps: int | None,
    title: str,
    lang: str,
    status_message_id: int,
    services: BotServices,
) -> None:
    reporter = ProgressReporter(
        services.bot,
        chat_id=job.chat_id,
        message_id=status_message_id,
        lang=lang,
        interval=services.settings.progress_update_interval_seconds,
        reply_markup=kb.cancel_job_keyboard(job_id=job.id, lang=lang),
    )
    label = _audio_label(target, bitrate_kbps) if isinstance(target, AudioTarget) else target.label

    async def on_progress(update: ProgressUpdate) -> None:
        await reporter.update(replace(update, label=label))

    assert job.workdir is not None
    if job.trace is not None and probe.duration:
        job.trace.add("media_duration_s", probe.duration)
    job.set_stage(JobState.PROCESSING)
    with _trace_stage(job, "convert"):
        if isinstance(target, AudioTarget):
            output = await services.conversions.convert_audio(
                input_path,
                job.workdir,
                probe=probe,
                target=target,
                bitrate_kbps=bitrate_kbps,
                token=token,
                progress_cb=on_progress,
                trace=job.trace,
            )
            kind = "audio"
        else:
            output = await services.conversions.convert_video(
                input_path,
                job.workdir,
                probe=probe,
                target=target,
                token=token,
                progress_cb=on_progress,
                trace=job.trace,
            )
            kind = "video"
    token.raise_if_cancelled()
    job.set_stage(JobState.UPLOADING)
    await reporter.update(ProgressUpdate(phase="uploading"), force=True)
    if job.trace is not None:
        job.trace.add("upload_bytes", output.stat().st_size)
    with _trace_stage(job, "upload"):
        await services.delivery.send_media(
            chat_id=job.chat_id,
            path=output,
            kind=kind,
            display_title=title,
            label=label,
            ext=target.ext,
            lang=lang,
            duration=probe.duration,
            width=probe.width,
            height=probe.height,
            token=token,
        )
    job.delivered = True
    await reporter.finish(t(lang, "status_done"))


async def _run_receive_upload(
    job: Job,
    token: CancellationToken,
    *,
    file_id: str,
    size_bytes: int,
    ext: str,
    display_name: str,
    title: str,
    lang: str,
    status_message_id: int,
    services: BotServices,
) -> None:
    """Receive a Telegram file + probe it as a tracked, cancellable job."""
    job.set_stage(JobState.PROCESSING)
    workdir: Path | None = None
    with _trace_stage(job, "receive"):
        await services.storage.ensure_free_space(size_bytes * 2 if size_bytes else 0)
        workdir = await services.storage.prepare_job_dir(job.user_id, uuid.uuid4().hex[:16])
        job.workdir = workdir
        input_path = workdir / f"input{ext}"
        await _download_telegram_file(services, file_id, input_path, size_bytes=size_bytes, token=token)
        actual_size = input_path.stat().st_size
        if actual_size <= 0:
            raise FileReceiveError("downloaded file is empty")
        if actual_size > services.settings.max_input_bytes:
            raise FileTooLargeError(
                "received file exceeds the configured input limit",
                params={"limit_mb": services.settings.max_input_mb},
            )
        if job.trace is not None:
            job.trace.add("download_bytes", actual_size)
        probe = await services.conversions.probe(input_path, token=token, trace=job.trace)
        if job.trace is not None and probe.duration:
            job.trace.add("media_duration_s", probe.duration)
    token.raise_if_cancelled()
    state = await services.sessions.add_upload_menu(
        user_id=job.user_id,
        chat_id=job.chat_id,
        lang=lang,
        workdir=workdir,
        input_path=input_path,
        probe=probe,
        display_name=display_name,
        title=title,
    )
    # The upload menu now owns the work directory; the job must not delete it.
    job.workdir = None
    text = upload_info_text(probe, display_name, lang)
    markup = kb.upload_main_keyboard(sid=state.sid, lang=lang, has_audio=probe.has_audio, has_video=probe.has_video)
    await _edit_or_resend(services.bot, job.chat_id, status_message_id, text, markup)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@router.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: Message, services: BotServices) -> None:
    if message.from_user is None:
        return
    if not services.sessions.should_handle_command(message.from_user.id, "start"):
        return  # duplicate tap on Start: one welcome message is enough
    lang = _lang(services, message.from_user.id)
    await message.answer(
        t(lang, "welcome_text"),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@router.message(Command("help"), F.chat.type == "private")
async def cmd_help(message: Message, services: BotServices) -> None:
    if message.from_user is None:
        return
    if not services.sessions.should_handle_command(message.from_user.id, "help"):
        return
    lang = _lang(services, message.from_user.id)
    s = services.settings
    await message.answer(
        t(
            lang,
            "help_text",
            input_mb=s.max_input_mb,
            output_mb=s.max_output_mb,
            max_minutes=max(1, s.max_duration_seconds // 60),
        ),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@router.message(Command("privacy"), F.chat.type == "private")
async def cmd_privacy(message: Message, services: BotServices) -> None:
    if message.from_user is None:
        return
    if not services.sessions.should_handle_command(message.from_user.id, "privacy"):
        return
    lang = _lang(services, message.from_user.id)
    await message.answer(
        t(lang, "privacy_text"),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@router.message(Command("language"), F.chat.type == "private")
async def cmd_language(message: Message, services: BotServices) -> None:
    if message.from_user is None:
        return
    if not services.sessions.should_handle_command(message.from_user.id, "language"):
        return
    lang = _lang(services, message.from_user.id)
    await message.answer(t(lang, "language_prompt"), reply_markup=kb.language_keyboard())


@router.message(Command("status"), F.chat.type == "private")
async def cmd_status(message: Message, services: BotServices) -> None:
    if message.from_user is None:
        return
    lang = _lang(services, message.from_user.id)
    jobs = services.queue.active_for_user(message.from_user.id)
    if not jobs:
        await message.answer(t(lang, "status_none"))
        return
    lines = []
    for job in jobs:
        kind_key = {
            "download": "job_kind_download",
            "convert": "job_kind_convert",
            "analyze": "job_kind_analyze",
            "receive": "job_kind_receive",
        }.get(job.kind, "job_kind_download")
        kind = t(lang, kind_key)
        state = t(lang, _STATE_KEYS.get(job.state, "state_running"))
        lines.append(t(lang, "status_active", kind=kind, state=state))
    await message.answer("\n".join(lines))


@router.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: Message, services: BotServices) -> None:
    if message.from_user is None:
        return
    user_id = message.from_user.id
    lang = _lang(services, user_id)
    cancelled_jobs = services.queue.cancel_user_jobs(user_id)
    cleared_menus = await services.sessions.clear_user(user_id)
    if cancelled_jobs or cleared_menus:
        await message.answer(t(lang, "cancelled_done"))
        return
    last = services.queue.last_job_for_user(user_id)
    if last is not None and last.finished_at is not None and (time.monotonic() - last.finished_at) < 120:
        if last.state is JobState.COMPLETED:
            await message.answer(t(lang, "cancelled_already_done"))
            return
        if last.state is JobState.FAILED:
            await message.answer(t(lang, "cancelled_already_failed"))
            return
    await message.answer(t(lang, "cancelled_none"))


# ---------------------------------------------------------------------------
# Non-private chats
# ---------------------------------------------------------------------------
@router.message(F.chat.type != "private")
async def non_private_message(message: Message, services: BotServices) -> None:
    lang = _lang(services, message.from_user.id) if message.from_user else services.settings.bot_language
    if message.chat.type == "private":  # pragma: no cover
        return
    try:
        await message.answer(t(lang, "private_only"))
    except TelegramAPIError:
        pass


# ---------------------------------------------------------------------------
# URL flow
# ---------------------------------------------------------------------------
@router.message(F.chat.type == "private", F.text)
async def handle_text(message: Message, services: BotServices) -> None:
    user = message.from_user
    if user is None:
        return
    lang = _lang(services, user.id)
    from ..security import extract_url_from_text

    url = extract_url_from_text(message.text or "")
    if not url:
        await message.answer(t(lang, "unsupported_message"))
        return
    limited = _action_limited(services, user.id, lang)
    if limited:
        await message.answer(limited)
        return
    received_at = time.monotonic()
    # Latest link wins: cancel a still-running analysis of an older link so its
    # late result cannot arrive after the newer menu (running downloads are
    # never touched here).
    services.queue.cancel_inline_jobs(user.id, kind="analyze")
    job = Job(
        user_id=user.id,
        chat_id=message.chat.id,
        kind="analyze",
        received_at=received_at,
        dedupe_key=f"an:{user.id}:{_dedupe_hash(url, message.message_id)}",
        runner=partial(
            _run_analyze,
            url=url,
            message=message,
            lang=lang,
            services=services,
        ),
    )
    try:
        await services.queue.run_inline(job)
    except MediaBotError as exc:
        await message.answer(error_text(exc, lang, services.settings))


async def _show_url_audio_menu(
    services: BotServices, msg: Message, state: UrlMenuState, message_id: int
) -> None:
    lang = state.lang
    options = build_audio_options(
        duration=state.info.duration,
        capabilities=services.ffmpeg.capabilities,
        max_output_bytes=services.settings.max_output_bytes,
        has_audio=state.info.has_audio,
    )
    if not options:
        await safe_edit_text(
            services.bot, chat_id=msg.chat.id, message_id=message_id,
            text=t(lang, "status_failed", message=esc(t(lang, "no_options"))),
        )
        return
    text = t(lang, "media_info_title", title=esc(state.info.title)) + "\n\n" + t(lang, "choose_audio_format")
    markup = kb.audio_formats_keyboard(
        sid=state.sid, lang=lang, options=options, callback_prefix="af", back_callback=f"ub:{state.sid}"
    )
    await _edit_or_resend(services.bot, msg.chat.id, message_id, text, markup)


@router.callback_query(F.data.startswith("ub:"))
async def cb_url_back(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    sid = (callback.data or "").split(":", 1)[1]
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UrlMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    video_options = build_video_options(state.info, services.settings.max_output_bytes)
    markup = kb.url_options_keyboard(
        sid=state.sid, lang=state.lang, video_options=video_options, has_audio=state.info.has_audio
    )
    await asyncio.gather(
        answer_callback(callback),
        _edit_or_resend(services.bot, msg.chat.id, message_id, media_info_text(state.info, state.lang), markup),
    )


@router.callback_query(F.data.startswith("ua:"))
async def cb_url_audio_menu(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    sid = (callback.data or "").split(":", 1)[1]
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UrlMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    await asyncio.gather(answer_callback(callback), _show_url_audio_menu(services, msg, state, message_id))


@router.callback_query(F.data.startswith("u:"))
async def cb_url_select(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    _, sid, key = parts
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UrlMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    if key == "audio":
        await asyncio.gather(answer_callback(callback), _show_url_audio_menu(services, msg, state, message_id))
        return
    if key == "orig":
        if not state.info.has_audio:
            await answer_callback(callback, text=t(lang, "no_options"), show_alert=True)
            return
        popped = await services.sessions.pop_menu(sid, user_id)
        if popped is None:
            await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
            return
        started = await _start_original_audio_job(services, state, msg, lang)
        await answer_callback(callback, text=t(lang, "callback_selected") if started else None)
        return
    options = build_video_options(state.info, services.settings.max_output_bytes)
    option = next((o for o in options if o.key == key), None)
    if option is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    if option.exceeds_limit:
        await answer_callback(
            callback,
            text=t(lang, "estimated_too_large_toast", limit_mb=services.settings.max_output_mb),
            show_alert=True,
        )
        return
    popped = await services.sessions.pop_menu(sid, user_id)
    if popped is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    started = await _start_video_download_job(services, state, option, msg, lang)
    await answer_callback(callback, text=t(lang, "callback_selected") if started else None)


async def _start_video_download_job(services: BotServices, state: UrlMenuState, option, msg: Message, lang: str) -> bool:
    try:
        workdir = await _create_job_workdir(services, state.user_id)
    except MediaBotError as exc:
        await safe_edit_text(
            services.bot, chat_id=msg.chat.id, message_id=msg.message_id,
            text=error_text(exc, lang, services.settings),
        )
        return False
    job = Job(
        user_id=state.user_id,
        chat_id=msg.chat.id,
        kind="download",
        dedupe_key=f"dl:{state.user_id}:{_dedupe_hash(state.info.url, option.format_selector)}",
        workdir=workdir,
        runner=partial(
            _run_video_download,
            info=state.info,
            option=option,
            lang=lang,
            status_message_id=msg.message_id,
            services=services,
        ),
    )
    job.on_cancel = _on_cancel_callback(services.bot, msg.chat.id, msg.message_id, lang)
    job.on_error = _on_error_callback(services.bot, msg.chat.id, msg.message_id, lang, services.settings)
    return await _launch_job(services, job, msg.message_id, lang)


@router.callback_query(F.data.startswith("af:"))
async def cb_url_audio_format(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    _, sid, fmt = parts
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UrlMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    options = build_audio_options(
        duration=state.info.duration,
        capabilities=services.ffmpeg.capabilities,
        max_output_bytes=services.settings.max_output_bytes,
        has_audio=state.info.has_audio,
    )
    target = find_audio_target(services.ffmpeg.capabilities, fmt)
    option = get_audio_option(options, fmt)
    if target is None or option is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    if target.lossless:
        popped = await services.sessions.pop_menu(sid, user_id)
        if popped is None:
            await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
            return
        started = await _start_audio_download_job(services, state, target, None, msg, lang)
        await answer_callback(callback, text=t(lang, "callback_selected") if started else None)
        return
    text = t(lang, "media_info_title", title=esc(state.info.title)) + "\n\n" + t(
        lang, "choose_audio_bitrate", format=target.label
    )
    markup = kb.audio_bitrate_keyboard(
        sid=sid, lang=lang, target=target, options=options, callback_prefix="ab", back_callback=f"ua:{sid}"
    )
    await asyncio.gather(
        answer_callback(callback),
        _edit_or_resend(services.bot, msg.chat.id, message_id, text, markup),
    )


@router.callback_query(F.data.startswith("ab:"))
async def cb_url_audio_bitrate(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, _message_id = ctx
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    _, sid, fmt, kbps_raw = parts
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UrlMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    options = build_audio_options(
        duration=state.info.duration,
        capabilities=services.ffmpeg.capabilities,
        max_output_bytes=services.settings.max_output_bytes,
        has_audio=state.info.has_audio,
    )
    target = find_audio_target(services.ffmpeg.capabilities, fmt)
    option = get_audio_option(options, fmt)
    try:
        kbps = int(kbps_raw)
    except ValueError:
        kbps = None
    bitrate = next((b for b in option.bitrates if b.bitrate_kbps == kbps and b.allowed), None) if option else None
    if target is None or bitrate is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    popped = await services.sessions.pop_menu(sid, user_id)
    if popped is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    started = await _start_audio_download_job(services, state, target, kbps, msg, lang)
    await answer_callback(callback, text=t(lang, "callback_selected") if started else None)


async def _start_audio_download_job(
    services: BotServices,
    state: UrlMenuState,
    target: AudioTarget,
    bitrate_kbps: int | None,
    msg: Message,
    lang: str,
) -> bool:
    try:
        workdir = await _create_job_workdir(services, state.user_id)
    except MediaBotError as exc:
        await safe_edit_text(
            services.bot, chat_id=msg.chat.id, message_id=msg.message_id,
            text=error_text(exc, lang, services.settings),
        )
        return False
    job = Job(
        user_id=state.user_id,
        chat_id=msg.chat.id,
        kind="download",
        dedupe_key=f"da:{state.user_id}:{_dedupe_hash(state.info.url, target.key, bitrate_kbps)}",
        workdir=workdir,
        runner=partial(
            _run_audio_download,
            info=state.info,
            target=target,
            bitrate_kbps=bitrate_kbps,
            lang=lang,
            status_message_id=msg.message_id,
            services=services,
        ),
    )
    job.on_cancel = _on_cancel_callback(services.bot, msg.chat.id, msg.message_id, lang)
    job.on_error = _on_error_callback(services.bot, msg.chat.id, msg.message_id, lang, services.settings)
    return await _launch_job(services, job, msg.message_id, lang)


async def _start_original_audio_job(services: BotServices, state: UrlMenuState, msg: Message, lang: str) -> bool:
    try:
        workdir = await _create_job_workdir(services, state.user_id)
    except MediaBotError as exc:
        await safe_edit_text(
            services.bot, chat_id=msg.chat.id, message_id=msg.message_id,
            text=error_text(exc, lang, services.settings),
        )
        return False
    job = Job(
        user_id=state.user_id,
        chat_id=msg.chat.id,
        kind="download",
        dedupe_key=f"ao:{state.user_id}:{_dedupe_hash(state.info.url)}",
        workdir=workdir,
        runner=partial(
            _run_original_audio,
            info=state.info,
            lang=lang,
            status_message_id=msg.message_id,
            services=services,
        ),
    )
    job.on_cancel = _on_cancel_callback(services.bot, msg.chat.id, msg.message_id, lang)
    job.on_error = _on_error_callback(services.bot, msg.chat.id, msg.message_id, lang, services.settings)
    return await _launch_job(services, job, msg.message_id, lang)


# ---------------------------------------------------------------------------
# Upload flow
# ---------------------------------------------------------------------------
def _ext_from_mime(mime: str | None) -> str:
    return _MIME_EXT.get((mime or "").lower().strip(), "")


def _document_is_media(document) -> bool:
    mime = (document.mime_type or "").lower().strip()
    name = document.file_name or ""
    ext = Path(name).suffix.lower() if name else ""
    if mime.startswith(("video/", "audio/")):
        return True
    return ext in _ALLOWED_DOC_EXTS


async def _download_telegram_file(
    services: BotServices,
    file_id: str,
    input_path: Path,
    *,
    size_bytes: int,
    token: CancellationToken | None = None,
) -> None:
    settings = services.settings
    try:
        file = await services.bot.get_file(file_id, request_timeout=30)
    except TelegramEntityTooLarge as exc:
        raise FileTooLargeError(
            "Telegram getFile rejected the file as too large", params={"limit_mb": settings.max_input_mb}
        ) from exc
    except TelegramBadRequest as exc:
        low = str(exc).lower()
        if "too big" in low or "too large" in low:
            raise FileTooLargeError(
                "Telegram getFile rejected the file as too large", params={"limit_mb": settings.max_input_mb}
            ) from exc
        raise FileReceiveError(f"getFile failed: {exc}") from exc
    except TelegramAPIError as exc:
        raise FileReceiveError(f"getFile failed: {type(exc).__name__}") from exc
    if not file.file_path:
        raise FileReceiveError("Telegram getFile returned no file path")
    size_mb = max(1.0, size_bytes / (1024 * 1024))
    timeout = int(max(180, min(3600, size_mb * 8 + 60)))
    if token is not None and token.cancelled:
        raise JobCancelledError("receive cancelled")
    # We already resolved file_path via getFile; download_file avoids a second getFile call.
    download_task = asyncio.create_task(
        services.bot.download_file(
            file.file_path, destination=input_path, timeout=timeout, chunk_size=256 * 1024
        )
    )
    try:
        if token is None:
            await download_task
        else:
            cancel_task = asyncio.create_task(token.wait())
            try:
                done, _pending = await asyncio.wait(
                    {download_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if download_task in done:
                    download_task.result()
                else:
                    download_task.cancel()
                    try:
                        await download_task
                    except BaseException:
                        pass
                    raise JobCancelledError("receive cancelled")
            finally:
                cancel_task.cancel()
                try:
                    await cancel_task
                except BaseException:
                    pass
    except TelegramAPIError as exc:
        raise FileReceiveError(f"download failed: {type(exc).__name__}") from exc
    except OSError as exc:
        raise FileReceiveError(f"could not write file: {exc}") from exc
    if not input_path.is_file():
        raise FileReceiveError("Telegram download produced no file")


@router.message(F.chat.type == "private", F.video | F.audio | F.document | F.animation)
async def handle_upload(message: Message, services: BotServices) -> None:
    user = message.from_user
    if user is None:
        return
    lang = _lang(services, user.id)
    s = services.settings
    media = message.video or message.audio or message.animation or message.document
    if media is None:  # pragma: no cover - guarded by filters
        return
    if message.document is not None and not _document_is_media(message.document):
        await message.answer(t(lang, "unsupported_file"))
        return

    file_size = int(getattr(media, "file_size", 0) or 0)
    if file_size > s.max_input_bytes:
        await message.answer(
            t(lang, "file_too_large", size=format_size(file_size), limit_mb=s.max_input_mb)
        )
        return

    raw_name = getattr(media, "file_name", None) or ""
    raw_ext = Path(raw_name).suffix.lstrip(".") if raw_name else ""
    if not raw_ext:
        raw_ext = _ext_from_mime(getattr(media, "mime_type", None))
    if not raw_ext:
        if message.video or message.animation:
            raw_ext = "mp4"
        elif message.audio:
            raw_ext = "mp3"
        else:
            raw_ext = "bin"
    from ..security import safe_extension, sanitize_filename

    ext = safe_extension(raw_ext, default=".bin")
    if raw_name:
        display_name = sanitize_filename(raw_name, fallback=f"media{ext}", max_length=120)
    else:
        kind_prefix = "video" if (message.video or message.animation) else ("audio" if message.audio else "file")
        display_name = f"{kind_prefix}_{message.message_id}{ext}"
    title = sanitize_filename(Path(display_name).stem, fallback="media", max_length=80)

    limited = _action_limited(services, user.id, lang)
    if limited:
        await message.answer(limited)
        return

    received_at = time.monotonic()
    status = await message.answer(t(lang, "file_receiving"), parse_mode=ParseMode.HTML)
    job = Job(
        user_id=user.id,
        chat_id=message.chat.id,
        kind="receive",
        received_at=received_at,
        dedupe_key=f"rc:{user.id}:{message.message_id}",
        runner=partial(
            _run_receive_upload,
            file_id=media.file_id,
            size_bytes=file_size,
            ext=ext,
            display_name=display_name,
            title=title,
            lang=lang,
            status_message_id=status.message_id,
            services=services,
        ),
    )
    job.on_cancel = _on_cancel_callback(services.bot, message.chat.id, status.message_id, lang)
    job.on_error = _on_error_callback(services.bot, message.chat.id, status.message_id, lang, s)
    try:
        await services.queue.run_inline(job)
    except MediaBotError as exc:
        await safe_edit_text(
            services.bot, chat_id=message.chat.id, message_id=status.message_id,
            text=error_text(exc, lang, s),
        )
    return


@router.callback_query(F.data.startswith("cm:"))
async def cb_upload_main(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    sid = (callback.data or "").split(":", 1)[1]
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UploadMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    markup = kb.upload_main_keyboard(
        sid=sid, lang=state.lang, has_audio=state.probe.has_audio, has_video=state.probe.has_video
    )
    await asyncio.gather(
        answer_callback(callback),
        _edit_or_resend(
            services.bot, msg.chat.id, message_id, upload_info_text(state.probe, state.display_name, state.lang), markup
        ),
    )


async def _show_upload_audio_menu(
    services: BotServices, msg: Message, state: UploadMenuState, message_id: int
) -> None:
    lang = state.lang
    options = services.conversions.audio_options(state.probe)
    if not options:
        await safe_edit_text(
            services.bot, chat_id=msg.chat.id, message_id=message_id,
            text=t(lang, "status_failed", message=esc(t(lang, "no_options"))),
        )
        return
    text = t(lang, "media_info_title", title=esc(state.display_name)) + "\n\n" + t(lang, "choose_audio_format")
    markup = kb.audio_formats_keyboard(
        sid=state.sid, lang=lang, options=options, callback_prefix="cf", back_callback=f"cm:{state.sid}"
    )
    await _edit_or_resend(services.bot, msg.chat.id, message_id, text, markup)


@router.callback_query(F.data.startswith("ca:"))
async def cb_upload_audio_menu(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    sid = (callback.data or "").split(":", 1)[1]
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UploadMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    await asyncio.gather(answer_callback(callback), _show_upload_audio_menu(services, msg, state, message_id))


@router.callback_query(F.data.startswith("cf:"))
async def cb_upload_audio_format(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    _, sid, fmt = parts
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UploadMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    options = services.conversions.audio_options(state.probe)
    target = find_audio_target(services.ffmpeg.capabilities, fmt)
    option = get_audio_option(options, fmt)
    if target is None or option is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    if target.lossless:
        popped = await services.sessions.pop_menu(sid, user_id)
        if popped is None:
            await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
            return
        started = await _start_upload_conversion_job(services, state, target, None, msg, lang)
        await answer_callback(callback, text=t(lang, "callback_selected") if started else None)
        return
    text = t(lang, "media_info_title", title=esc(state.display_name)) + "\n\n" + t(
        lang, "choose_audio_bitrate", format=target.label
    )
    markup = kb.audio_bitrate_keyboard(
        sid=sid, lang=lang, target=target, options=options, callback_prefix="cb", back_callback=f"ca:{sid}"
    )
    await asyncio.gather(
        answer_callback(callback),
        _edit_or_resend(services.bot, msg.chat.id, message_id, text, markup),
    )


@router.callback_query(F.data.startswith("cb:"))
async def cb_upload_audio_bitrate(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, _message_id = ctx
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    _, sid, fmt, kbps_raw = parts
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UploadMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    options = services.conversions.audio_options(state.probe)
    target = find_audio_target(services.ffmpeg.capabilities, fmt)
    option = get_audio_option(options, fmt)
    try:
        kbps = int(kbps_raw)
    except ValueError:
        kbps = None
    bitrate = next((b for b in option.bitrates if b.bitrate_kbps == kbps and b.allowed), None) if option else None
    if target is None or bitrate is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    popped = await services.sessions.pop_menu(sid, user_id)
    if popped is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    started = await _start_upload_conversion_job(services, state, target, kbps, msg, lang)
    await answer_callback(callback, text=t(lang, "callback_selected") if started else None)


@router.callback_query(F.data.startswith("cvv:"))
async def cb_upload_video_menu(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    sid = (callback.data or "").split(":", 1)[1]
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UploadMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    targets = services.conversions.video_targets(state.probe)
    if not targets:
        await answer_callback(callback, text=t(lang, "no_options"), show_alert=True)
        return
    text = t(lang, "media_info_title", title=esc(state.display_name)) + "\n\n" + t(lang, "choose_video_format")
    markup = kb.video_formats_keyboard(sid=sid, lang=lang, targets=targets)
    await asyncio.gather(
        answer_callback(callback),
        _edit_or_resend(services.bot, msg.chat.id, message_id, text, markup),
    )


@router.callback_query(F.data.startswith("vf:"))
async def cb_upload_video_format(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, _message_id = ctx
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    _, sid, fmt = parts
    state = await services.sessions.get_menu(sid, user_id)
    if not isinstance(state, UploadMenuState):
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = state.lang
    targets = services.conversions.video_targets(state.probe)
    target = find_video_target(services.ffmpeg.capabilities, fmt)
    if target is None or target not in targets:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    popped = await services.sessions.pop_menu(sid, user_id)
    if popped is None:
        await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)
        return
    started = await _start_upload_conversion_job(services, state, target, None, msg, lang)
    await answer_callback(callback, text=t(lang, "callback_selected") if started else None)


async def _start_upload_conversion_job(
    services: BotServices,
    state: UploadMenuState,
    target: AudioTarget | VideoTarget,
    bitrate_kbps: int | None,
    msg: Message,
    lang: str,
) -> bool:
    job = Job(
        user_id=state.user_id,
        chat_id=msg.chat.id,
        kind="convert",
        dedupe_key=f"cv:{state.user_id}:{state.sid}:{target.key}:{bitrate_kbps}",
        workdir=state.workdir,
        runner=partial(
            _run_upload_conversion,
            input_path=state.input_path,
            probe=state.probe,
            target=target,
            bitrate_kbps=bitrate_kbps,
            title=state.title,
            lang=lang,
            status_message_id=msg.message_id,
            services=services,
        ),
    )
    job.on_cancel = _on_cancel_callback(services.bot, msg.chat.id, msg.message_id, lang)
    job.on_error = _on_error_callback(services.bot, msg.chat.id, msg.message_id, lang, services.settings)
    return await _launch_job(services, job, msg.message_id, lang)


# ---------------------------------------------------------------------------
# Cancel / language / fallbacks
# ---------------------------------------------------------------------------
@router.callback_query(F.data.startswith("cx:"))
async def cb_cancel_menu(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    sid = (callback.data or "").split(":", 1)[1]
    state = await services.sessions.pop_menu(sid, user_id)
    if state is None:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    if isinstance(state, UploadMenuState):
        await services.storage.cleanup_job(state.workdir)
    lang = state.lang
    await answer_callback(callback, text=t(lang, "error_cancelled"))
    await safe_edit_text(
        services.bot, chat_id=msg.chat.id, message_id=message_id, text=t(lang, "status_cancelled")
    )


@router.callback_query(F.data.startswith("jc:"))
async def cb_cancel_job(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    _, user_id, lang, _ = ctx
    job_id = (callback.data or "").split(":", 1)[1]
    cancelled = services.queue.cancel(user_id, job_id)
    if cancelled:
        await answer_callback(callback, text=t(lang, "error_cancelled"))
        return
    last = services.queue.last_job_for_user(user_id)
    if (
        last is not None
        and last.id == job_id
        and last.finished_at is not None
        and (time.monotonic() - last.finished_at) < 120
        and last.state in {JobState.COMPLETED, JobState.FAILED}
    ):
        await answer_callback(callback, text=t(lang, "already_finished_toast"), show_alert=True)
        return
    await answer_callback(callback, text=t(lang, "status_none"), show_alert=True)


@router.callback_query(F.data.startswith("lg:"))
async def cb_language(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    msg, user_id, _, message_id = ctx
    choice = (callback.data or "").split(":", 1)[1]
    if choice not in SUPPORTED_LANGUAGES:
        await answer_callback(callback, text=t(_lang(services, user_id), "session_expired"), show_alert=True)
        return
    lang = services.sessions.set_language(user_id, choice)
    text = t(lang, "language_changed")
    await answer_callback(callback, text=text)
    await safe_edit_text(services.bot, chat_id=msg.chat.id, message_id=message_id, text=text)


@router.callback_query()
async def cb_fallback(callback: CallbackQuery, services: BotServices) -> None:
    ctx = await _callback_context(callback, services)
    if ctx is None:
        return
    _, _, lang, _ = ctx
    await answer_callback(callback, text=t(lang, "session_expired"), show_alert=True)


@router.message(F.chat.type == "private")
async def fallback_message(message: Message, services: BotServices) -> None:
    user = message.from_user
    if user is None:
        return
    lang = _lang(services, user.id)
    await message.answer(t(lang, "unsupported_message"))


def create_router() -> Router:
    """Return a fresh Router with all handlers registered.

    A module-level template router is used with decorators, then cloned so that
    multiple Dispatcher instances (tests, embedded use) never share router state.
    """
    from aiogram.dispatcher.event.handler import HandlerObject

    fresh = Router(name="mediabot")
    for observer_name in ("message", "callback_query"):
        source = getattr(router, observer_name)
        target = getattr(fresh, observer_name)
        for handler in source.handlers:
            target.handlers.append(
                HandlerObject(
                    callback=handler.callback,
                    filters=list(handler.filters),
                    flags=dict(handler.flags),
                )
            )
    return fresh
