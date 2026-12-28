"""HTML-safe message and caption rendering for Telegram."""
from __future__ import annotations

import html

from ..config import Settings
from ..errors import MediaBotError
from ..i18n import error_message, format_duration, format_size, format_speed, progress_bar, t
from ..models import MediaInfo, MediaProbe, ProgressUpdate

MAX_CAPTION = 1000


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def extractor_display(name: str, lang: str) -> str:
    if name.strip().lower() in {"generic", "direct"}:
        return t(lang, "source_generic")
    return esc(name)


def media_info_text(info: MediaInfo, lang: str) -> str:
    lines = [t(lang, "media_info_title", title=esc(info.title))]
    if info.uploader:
        lines.append(t(lang, "media_info_uploader", uploader=esc(info.uploader)))
    lines.append(t(lang, "media_info_source", extractor=extractor_display(info.extractor, lang)))
    if info.duration:
        lines.append(t(lang, "media_info_duration", duration=format_duration(info.duration)))
    if info.filesize:
        lines.append(t(lang, "media_info_filesize", size=format_size(info.filesize)))
    if info.has_video:
        quality = f"{info.best_height}p" if info.best_height else t(lang, "quality_unknown")
        lines.append(t(lang, "media_info_quality", quality=esc(quality)))
        if not info.has_audio:
            lines.append(t(lang, "media_info_no_audio"))
    else:
        lines.append(t(lang, "media_info_audio_only"))
    lines.append("")
    lines.append(t(lang, "choose_format"))
    return "\n".join(lines)


def upload_info_text(probe: MediaProbe, display_name: str, lang: str) -> str:
    lines = [t(lang, "file_info_title")]
    lines.append(t(lang, "file_name", name=esc(truncate(display_name, 120))))
    if probe.has_video and probe.has_audio:
        kind = t(lang, "file_kind_av")
    elif probe.has_video:
        kind = t(lang, "file_kind_video")
    else:
        kind = t(lang, "file_kind_audio")
    lines.append(t(lang, "file_type", kind=esc(kind)))
    lines.append(t(lang, "file_size", size=format_size(probe.size_bytes)))
    if probe.duration:
        lines.append(t(lang, "file_duration", duration=format_duration(probe.duration)))
    if probe.has_video and probe.width and probe.height:
        lines.append(t(lang, "file_dimensions", width=probe.width, height=probe.height))
    if probe.video_codec:
        lines.append(t(lang, "file_vcodec", codec=esc(probe.video_codec)))
    if probe.audio_codec:
        lines.append(t(lang, "file_acodec", codec=esc(probe.audio_codec)))
    lines.append("")
    lines.append(t(lang, "file_choose_action"))
    return "\n".join(lines)


def progress_text(update: ProgressUpdate, lang: str) -> str:
    phase = update.phase
    if phase == "downloading":
        label_part = t(lang, "phase_downloading_label", label=update.label) if update.label else ""
        lines = [t(lang, "phase_downloading", label_part=label_part)]
        if update.percent is not None:
            lines.append(t(lang, "progress_line", bar=progress_bar(update.percent), percent=f"{update.percent:.0f}"))
        if update.downloaded_bytes:
            if update.total_bytes:
                lines.append(
                    t(lang, "progress_bytes", done=format_size(update.downloaded_bytes), total=format_size(update.total_bytes))
                )
            else:
                lines.append(t(lang, "progress_bytes_only", done=format_size(update.downloaded_bytes)))
        if update.speed:
            lines.append(t(lang, "progress_speed", speed=format_speed(update.speed)))
        if update.eta is not None:
            lines.append(t(lang, "progress_eta", eta=format_duration(update.eta)))
        if len(lines) == 1:
            lines.append(t(lang, "progress_unknown"))
        return "\n".join(lines)
    if phase == "converting":
        lines = [t(lang, "phase_converting", label=esc(update.label or ""))]
        if update.percent is not None:
            lines.append(t(lang, "progress_line", bar=progress_bar(update.percent), percent=f"{update.percent:.0f}"))
        if update.speed:
            lines.append(t(lang, "progress_speed_x", speed=f"{update.speed:.2f}"))
        if len(lines) == 1:
            lines.append(t(lang, "progress_unknown"))
        return "\n".join(lines)
    if phase == "uploading":
        return t(lang, "phase_uploading")
    if phase == "queued":
        return t(lang, "phase_queued")
    if phase == "analyzing":
        return t(lang, "phase_analyzing")
    return t(lang, "progress_unknown")


def build_caption(*, kind: str, title: str, label: str, lang: str) -> str:
    key = {"video": "caption_video", "audio": "caption_audio"}.get(kind, "caption_file")
    safe_title = esc(truncate(title, 200))
    safe_label = esc(truncate(label, 120))
    caption = t(lang, key, title=safe_title, label=safe_label)
    if len(caption) > MAX_CAPTION:
        caption = truncate(caption, MAX_CAPTION)
    return caption


def error_text(exc: BaseException, lang: str, settings: Settings) -> str:
    if isinstance(exc, MediaBotError):
        params: dict[str, object] = {
            "limit_mb": settings.max_output_mb,
            "limit_minutes": max(1, settings.max_duration_seconds // 60),
        }
        params.update(exc.params)
        message = error_message(lang, exc.user_key, params)
    else:
        message = error_message(lang, "generic", {})
    return t(lang, "status_failed", message=esc(message))
