"""Inline keyboard builders (callback_data kept short and owner-bound via sid)."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..formats import AudioOption, VideoOption
from ..i18n import format_size, t
from ..models import AudioTarget, VideoTarget

MAX_CALLBACK_BYTES = 64


def _rows_keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _size_suffix(estimated_bytes: int | None, lang: str) -> str:
    if estimated_bytes is None:
        return ""
    return t(lang, "btn_size_suffix", size=format_size(estimated_bytes))


def _back_cancel_rows(sid: str, back_callback: str, lang: str) -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton(text=t(lang, "btn_back"), callback_data=back_callback),
            InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data=f"cx:{sid}"),
        ]
    ]


def url_options_keyboard(
    *,
    sid: str,
    lang: str,
    video_options: tuple[VideoOption, ...],
    has_audio: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_audio:
        rows.append([InlineKeyboardButton(text=t(lang, "btn_original_audio"), callback_data=f"u:{sid}:orig")])
        rows.append([InlineKeyboardButton(text=t(lang, "btn_audio_only"), callback_data=f"u:{sid}:audio")])

    height_buttons: list[InlineKeyboardButton] = []
    for option in video_options:
        if option.key == "best":
            if option.height:
                label = t(lang, "btn_best", quality=f"{option.height}p")
            else:
                label = t(lang, "btn_best_plain")
            label += _size_suffix(option.estimated_bytes, lang)
            if option.exceeds_limit:
                label += t(lang, "btn_warning_suffix")
            rows.append([InlineKeyboardButton(text=label, callback_data=f"u:{sid}:best")])
        else:
            label = t(lang, "btn_quality", height=option.height or 0)
            label += _size_suffix(option.estimated_bytes, lang)
            if option.exceeds_limit:
                label += t(lang, "btn_warning_suffix")
            height_buttons.append(InlineKeyboardButton(text=label, callback_data=f"u:{sid}:{option.key}"))
            if len(height_buttons) == 2:
                rows.append(height_buttons)
                height_buttons = []
    if height_buttons:
        rows.append(height_buttons)

    rows.append([InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data=f"cx:{sid}")])
    return _rows_keyboard(rows)


def audio_formats_keyboard(
    *,
    sid: str,
    lang: str,
    options: tuple[AudioOption, ...],
    callback_prefix: str,  # "af" (URL audio) or "cf" (upload audio)
    back_callback: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for option in options:
        label = option.target.label
        if option.target.lossless:
            best = next((b for b in option.bitrates if b.allowed), None)
            if best and best.estimated_bytes:
                label = t(lang, "btn_lossless", label=label, size=_size_suffix(best.estimated_bytes, lang))
        row.append(InlineKeyboardButton(text=label, callback_data=f"{callback_prefix}:{sid}:{option.target.key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.extend(_back_cancel_rows(sid, back_callback, lang))
    return _rows_keyboard(rows)


def audio_bitrate_keyboard(
    *,
    sid: str,
    lang: str,
    target: AudioTarget,
    options: tuple[AudioOption, ...],
    callback_prefix: str,  # "ab" (URL audio) or "cb" (upload audio)
    back_callback: str,
) -> InlineKeyboardMarkup:
    option = next((o for o in options if o.target.key == target.key), None)
    rows: list[list[InlineKeyboardButton]] = []
    if option is not None:
        for bitrate in option.bitrates:
            if not bitrate.allowed:
                continue
            label = t(lang, "btn_bitrate", kbps=bitrate.bitrate_kbps or 0, size=_size_suffix(bitrate.estimated_bytes, lang))
            callback = f"{callback_prefix}:{sid}:{target.key}:{bitrate.bitrate_kbps}"
            rows.append([InlineKeyboardButton(text=label, callback_data=callback)])
    rows.extend(_back_cancel_rows(sid, back_callback, lang))
    return _rows_keyboard(rows)


def video_formats_keyboard(
    *,
    sid: str,
    lang: str,
    targets: tuple[VideoTarget, ...],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for target in targets:
        rows.append([InlineKeyboardButton(text=target.label, callback_data=f"vf:{sid}:{target.key}")])
    rows.extend(_back_cancel_rows(sid, f"cm:{sid}", lang))
    return _rows_keyboard(rows)


def upload_main_keyboard(
    *,
    sid: str,
    lang: str,
    has_audio: bool,
    has_video: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_audio:
        key = "btn_extract_audio" if has_video else "btn_convert_audio"
        rows.append([InlineKeyboardButton(text=t(lang, key), callback_data=f"ca:{sid}")])
    if has_video:
        rows.append([InlineKeyboardButton(text=t(lang, "btn_convert_video"), callback_data=f"cvv:{sid}")])
    rows.append([InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data=f"cx:{sid}")])
    return _rows_keyboard(rows)


def cancel_job_keyboard(*, job_id: str, lang: str) -> InlineKeyboardMarkup:
    return _rows_keyboard(
        [[InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data=f"jc:{job_id}")]]
    )


def language_keyboard() -> InlineKeyboardMarkup:
    return _rows_keyboard(
        [[
            InlineKeyboardButton(text="العربية", callback_data="lg:ar"),
            InlineKeyboardButton(text="English", callback_data="lg:en"),
        ]]
    )
