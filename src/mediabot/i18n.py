"""Arabic-first UI strings with a complete English translation.

Adding another language means adding one dictionary and a flag; handlers only
call ``t(lang, key, **kwargs)``.
"""
from __future__ import annotations

SUPPORTED_LANGUAGES = ("ar", "en")
DEFAULT_LANGUAGE = "ar"

STRINGS: dict[str, dict[str, str]] = {
    "ar": {
        # Commands / general
        "cmd_start": "ابدأ استخدام البوت",
        "cmd_help": "المساعدة والحدود",
        "cmd_cancel": "إلغاء العملية الحالية",
        "cmd_language": "تغيير اللغة",
        "cmd_privacy": "سياسة الخصوصية",
        "cmd_status": "حالة العملية الحالية",
        "welcome_text": (
            "👋 <b>أهلاً بك في بوت تنزيل وتحويل الوسائط</b>\n\n"
            "أرسل <b>رابط فيديو</b> من منصة مدعومة لتنزيله بالجودة التي تريد، أو أرسل <b>ملف فيديو/صوت</b> لتحويله إلى صيغة أخرى.\n\n"
            "• 🎬 فيديو: أفضل جودة، 1080p، 720p، 480p، 360p حسب المتاح فعلاً في المصدر.\n"
            "• 🎵 صوت: MP3، M4A، OPUS، AAC، WAV، FLAC.\n"
            "• ✂️ استخراج الصوت من الفيديو وتحويل الفيديو بين الصيغ المتاحة.\n\n"
            "الأوامر: /help للمساعدة • /cancel لإلغاء العملية • /language لتغيير اللغة"
        ),
        "help_text": (
            "📖 <b>طريقة الاستخدام</b>\n\n"
            "1) أرسل رابط فيديو (مثل YouTube أو رابط وسائط مباشر).\n"
            "2) اختر الجودة أو «صوت فقط» من الأزرار.\n"
            "3) انتظر انتهاء التنزيل؛ يُرسل الملف تلقائياً.\n\n"
            "لتحويل ملف: أرسل الملف مباشرة (فيديو أو صوت) ثم اختر العملية والصيغة.\n\n"
            "⚙️ <b>الحدود الحالية</b>\n"
            "• أقصى حجم للملف الوارد: {input_mb} ميجابايت\n"
            "• أقصى حجم للملف الصادر: {output_mb} ميجابايت\n"
            "• أقصى مدة: {max_minutes} دقيقة\n"
            "• التنزيل من المنصات المدعومة في yt-dlp فقط، دون تجاوز المحتوى الخاص أو المحمي.\n\n"
            "🔒 تُحذف الملفات المؤقتة تلقائياً بعد كل عملية. /privacy للتفاصيل."
        ),
        "privacy_text": (
            "🔒 <b>الخصوصية والأمان</b>\n"
            "• لا يُحفظ أي ملف بعد إرساله؛ تُحذف مجلدات العمل المؤقتة فوراً حتى عند الخطأ أو الإلغاء.\n"
            "• لا تُسجَّل الروابط أو أسماء الملفات أو التوكن في السجلات.\n"
            "• تُستخدم روابطك فقط لاستخراج الوسائط عبر yt-dlp، ولا تُرسل إلى خدمات خارجية أخرى.\n"
            "• البوت للمحادثات الخاصة فقط، وكل مستخدم معزول في مجلد مؤقت خاص به.\n"
            "• تُرفض الروابط التي تشير إلى عناوين الشبكات الداخلية."
        ),
        "language_prompt": "اختر لغة الواجهة:",
        "language_changed": "تم تغيير اللغة إلى العربية.",
        "btn_lang_ar": "العربية",
        "btn_lang_en": "English",
        "private_only": "يعمل هذا البوت في المحادثات الخاصة فقط. أرسل لي رسالة خاصة.",
        "unsupported_message": "أرسل رابط فيديو، أو ملف فيديو/صوت، أو استخدم /help لعرض التعليمات.",
        "unsupported_file": "نوع الملف غير مدعوم. أرسل ملف فيديو أو ملف صوت.",
        "cancelled_none": "لا توجد عملية نشطة لإلغائها.",
        "cancelled_done": "🚫 تم إلغاء العملية وحذف الملفات المؤقتة.",
        "status_none": "لا توجد عملية نشطة حالياً.",
        "status_active": "⏳ العملية الحالية: {kind} — الحالة: {state}",
        "state_queued": "في قائمة الانتظار",
        "state_running": "قيد التنفيذ",
        "state_analyzing": "جارٍ تحليل الرابط",
        "state_downloading": "جارٍ التنزيل",
        "state_processing": "جارٍ المعالجة",
        "state_uploading": "جارٍ الإرسال إلى Telegram",
        "cancelled_already_done": "العملية انتهت بالفعل وتم إرسال الملف.",
        "cancelled_already_failed": "العملية انتهت بالفعل دون إكمال.",
        "already_finished_toast": "العملية انتهت بالفعل.",
        "receiving_superseded": "تم استبدال الملف بملف أحدث.",
        "session_expired": "انتهت صلاحية هذه القائمة. أعد إرسال الرابط أو الملف.",
        "not_owner": "هذه القائمة تخص مستخدماً آخر.",
        "callback_processing": "جارٍ المعالجة...",
        "callback_selected": "تم الاختيار",
        # URL analysis
        "url_analyzing": "🔎 جارٍ تحليل الرابط واستخراج الخيارات المتاحة...",
        "media_info_title": "🎬 <b>{title}</b>",
        "media_info_uploader": "👤 {uploader}",
        "media_info_source": "🌐 المصدر: {extractor}",
        "media_info_duration": "⏱️ المدة: {duration}",
        "media_info_quality": "📺 أقصى جودة متاحة: {quality}",
        "media_info_audio_only": "🎵 المحتوى صوتي فقط",
        "media_info_no_video": "🎵 لا يحتوي المصدر على فيديو",
        "media_info_no_audio": "🔇 لا يحتوي المصدر على مسار صوتي",
        "quality_unknown": "أفضل جودة متاحة",
        "source_generic": "رابط مباشر",
        "audio_only_label": "الصوت",
        "audio_original_short": "الصوت الأصلي",
        "audio_original_label": "الصوت الأصلي ({ext})",
        "btn_original_audio": "🎵 الصوت الأصلي (بدون تحويل)",
        "media_info_filesize": "📦 الحجم: {size}",
        "estimated_too_large_toast": "الحجم المتوقع يتجاوز حد الإرسال ({limit_mb} ميجابايت).",
        "label_best": "أفضل جودة",
        "job_kind_download": "تنزيل",
        "job_kind_convert": "تحويل",
        "job_kind_analyze": "تحليل رابط",
        "job_kind_receive": "استلام ملف",
        "choose_format": "اختر الجودة أو الصيغة التي تريد تنزيلها:",
        "choose_audio_format": "اختر صيغة الصوت:",
        "choose_audio_bitrate": "اختر معدل البت لصيغة {format}:",
        "choose_video_format": "اختر صيغة الفيديو:",
        "size_filtered_note": "ℹ️ أُخفيت الخيارات التي يتجاوز حجمها المتوقع حد الإرسال ({limit_mb} ميجابايت).",
        "no_options": "لا توجد خيارات متاحة ضمن حدود Telegram الحالية.",
        "btn_best": "⭐ أفضل جودة ({quality})",
        "btn_best_plain": "⭐ أفضل جودة",
        "btn_quality": "{height}p",
        "btn_audio_only": "🎵 صوت فقط",
        "btn_cancel": "❌ إلغاء",
        "btn_back": "🔙 رجوع",
        "btn_extract_audio": "🎵 استخراج الصوت",
        "btn_convert_audio": "🎵 تحويل الصوت",
        "btn_convert_video": "🎬 تحويل الفيديو",
        "btn_size_suffix": " • ~{size}",
        "btn_warning_suffix": " ⚠️",
        "btn_bitrate": "{kbps} kbps{size}",
        "btn_lossless": "{label}{size}",
        # Files
        "file_receiving": "📥 جارٍ استلام الملف من Telegram...",
        "file_info_title": "📄 <b>معلومات الملف</b>",
        "file_name": "الاسم: {name}",
        "file_type": "النوع: {kind}",
        "file_kind_av": "فيديو + صوت",
        "file_kind_video": "فيديو فقط",
        "file_kind_audio": "صوت",
        "file_size": "الحجم: {size}",
        "file_duration": "المدة: {duration}",
        "file_dimensions": "الأبعاد: {width}×{height}",
        "file_vcodec": "ترميز الفيديو: {codec}",
        "file_acodec": "ترميز الصوت: {codec}",
        "file_choose_action": "اختر العملية المطلوبة:",
        "file_download_failed": "تعذر استلام الملف من Telegram. حاول مرة أخرى.",
        "file_too_large": "حجم الملف ({size}) يتجاوز الحد الأقصى ({limit_mb} ميجابايت).",
        "file_empty": "الملف فارغ.",
        # Progress / status
        "phase_analyzing": "🔎 جارٍ تحليل الرابط...",
        "phase_queued": "⏳ العملية في قائمة الانتظار...",
        "phase_downloading": "⬇️ جارٍ التنزيل{label_part}...",
        "phase_downloading_label": " ({label})",
        "phase_converting": "🔄 جارٍ التحويل إلى {label}...",
        "phase_uploading": "📤 جارٍ إرسال الملف إلى Telegram...",
        "progress_line": "{bar} {percent}%",
        "progress_bytes": "الحجم: {done} / {total}",
        "progress_bytes_only": "الحجم: {done}",
        "progress_speed": "السرعة: {speed}",
        "progress_speed_x": "السرعة: {speed}x",
        "progress_eta": "الوقت المتبقي: {eta}",
        "progress_unknown": "جارٍ العمل...",
        "status_done": "✅ تم إرسال الملف بنجاح.",
        "status_cancelled": "🚫 تم إلغاء العملية وحذف الملفات المؤقتة.",
        "status_failed": "❌ {message}",
        # Captions
        "caption_video": "🎬 {title}\n📦 {label}",
        "caption_audio": "🎵 {title}\n🎧 {label}",
        "caption_file": "📄 {title}\n📦 {label}",
        "title_downloaded": "وسائط من {extractor}",
        "title_uploaded": "ملف محوّل",
        # Errors
        "error_generic": "حدث خطأ غير متوقع. حاول مرة أخرى.",
        "error_configuration": "إعداد الخدمة غير مكتمل. راجع إعدادات المشغّل.",
        "error_invalid_input": "المدخل غير صالح.",
        "error_invalid_url": "الرابط غير صالح. أرسل رابطاً يبدأ بـ http أو https.",
        "error_url_blocked": "هذا الرابط يشير إلى عنوان شبكة محلي أو خاص ولا يُسمح بالوصول إليه.",
        "error_url_unreachable": "تعذر الوصول إلى الرابط. تحقق من الاتصال أو جرّب لاحقاً.",
        "error_unsupported_url": "هذا الرابط أو الموقع غير مدعوم حالياً.",
        "error_playlist_not_supported": "قوائم التشغيل غير مدعومة. أرسل رابط فيديو واحداً.",
        "error_live_not_supported": "البث المباشر غير مدعوم. أرسل رابط فيديو مسجّل.",
        "error_auth_required": "المحتوى خاص أو يتطلب تسجيل دخول، ولا يمكن الوصول إليه.",
        "error_provider_blocked": "الموقع رفض الطلب مؤقتاً (حماية من الروبوتات أو 403). أعد المحاولة بعد قليل.",
        "error_bot_check": "الموقع يشتبه أن الطلبات آلية ويطلب تسجيل دخول، وهذا يحدث غالباً مع VPN أو شبكة مركز بيانات. أعد المحاولة بعد إيقاف الـ VPN، أو اضبط كوكيز المتصفح (YTDLP_COOKIES_FROM_BROWSER) أو بروكسي ليوتيوب (YOUTUBE_PROXY).",
        "error_geo_blocked": "هذا المحتوى محجوب جغرافياً عن شبكة المشغّل الحالية (الموقع يرفض عنوان الشبكة). يحتاج المشغّل إلى بروكسي/VPN عبر YTDLP_PROXY أو TIKTOK_PROXY أو INSTAGRAM_PROXY.",
        "error_media_unavailable": "المحتوى غير متاح أو تم حذفه.",
        "error_analysis_timeout": "استغرق تحليل الرابط وقتاً طويلاً. حاول مرة أخرى.",
        "error_media_too_long": "مدة المحتوى تتجاوز الحد المسموح ({limit_minutes} دقيقة).",
        "error_file_too_large": "حجم الملف يتجاوز الحد الأقصى ({limit_mb} ميجابايت).",
        "error_source_too_large": "حجم الملف الأصلي يتجاوز حد التنزيل الآمن ({limit_mb} ميجابايت).",
        "error_corrupt_media": "تعذر قراءة الملف؛ قد يكون تالفاً أو غير مدعوم.",
        "error_no_audio": "لا يحتوي هذا الملف على مسار صوتي.",
        "error_no_video": "لا يحتوي هذا الملف على مسار فيديو.",
        "error_unsupported_format": "الصيغة المطلوبة غير متاحة في هذا الإعداد.",
        "error_download_failed": "فشل التنزيل. حاول مرة أخرى أو جرّب جودة أخرى.",
        "error_download_timeout": "انتهت مهلة التنزيل. حاول مرة أخرى.",
        "error_conversion_failed": "فشل التحويل. تأكد من أن الملف سليم وجرّب صيغة أخرى.",
        "error_conversion_timeout": "انتهت مهلة التحويل. جرّب ملفاً أقصر أو جودة أقل.",
        "error_output_too_large": "حجم الملف الناتج يتجاوز الحد الأقصى للإرسال عبر Telegram ({limit_mb} ميجابايت). جرّب جودة أقل.",
        "error_queue_full": "الخدمة مزدحمة حالياً. حاول بعد قليل.",
        "error_user_busy": "لديك عملية قيد التنفيذ بالفعل. انتظر اكتمالها أو ألغها بـ /cancel.",
        "error_duplicate_job": "هذه العملية قيد التنفيذ بالفعل.",
        "error_cancelled": "تم إلغاء العملية.",
        "error_rate_limited": "أرسلت طلبات كثيرة بسرعة. انتظر {seconds} ثانية ثم حاول مجدداً.",
        "error_storage": "لا توجد مساحة مؤقتة كافية لمعالجة الملف حالياً.",
        "error_delivery_failed": "تم إنشاء الملف لكن تعذر إرساله عبر Telegram.",
        "error_file_download_failed": "تعذر استلام الملف من Telegram. حاول مرة أخرى.",
        "error_storage_full": "المساحة التخزينية المؤقتة غير كافية حالياً.",
        "error_generic_short": "حدث خطأ.",
    },
    "en": {
        "cmd_start": "Start the bot",
        "cmd_help": "Help and limits",
        "cmd_cancel": "Cancel the current job",
        "cmd_language": "Change language",
        "cmd_privacy": "Privacy policy",
        "cmd_status": "Current job status",
        "welcome_text": (
            "👋 <b>Welcome to the Media Downloader & Converter Bot</b>\n\n"
            "Send a <b>video link</b> from a supported platform to download it in the quality you choose, "
            "or send a <b>video/audio file</b> to convert it.\n\n"
            "• 🎬 Video: best quality, 1080p, 720p, 480p, 360p — only when actually present in the source.\n"
            "• 🎵 Audio: MP3, M4A, OPUS, AAC, WAV, FLAC.\n"
            "• ✂️ Extract audio from video and convert video between available formats.\n\n"
            "Commands: /help • /cancel to cancel a job • /language to switch language"
        ),
        "help_text": (
            "📖 <b>How to use</b>\n\n"
            "1) Send a video link (e.g. YouTube or a direct media URL).\n"
            "2) Pick a quality or “audio only” from the buttons.\n"
            "3) Wait for the download to finish; the file is sent automatically.\n\n"
            "To convert a file: send the video/audio file directly, then choose an operation and format.\n\n"
            "⚙️ <b>Current limits</b>\n"
            "• Max input file: {input_mb} MB\n"
            "• Max output file: {output_mb} MB\n"
            "• Max duration: {max_minutes} minutes\n"
            "• Downloads use yt-dlp supported extractors only; private/protected content is not bypassed.\n\n"
            "🔒 Temporary files are deleted after every job. See /privacy."
        ),
        "privacy_text": (
            "🔒 <b>Privacy & security</b>\n"
            "• Files are never kept after delivery; job directories are removed immediately, even on errors or cancellation.\n"
            "• URLs, file names and the bot token are never written to logs.\n"
            "• Your links are only used by yt-dlp to fetch media; no other third-party services receive them.\n"
            "• The bot works in private chats only and isolates every user in a separate temp directory.\n"
            "• URLs pointing to private/internal network addresses are rejected."
        ),
        "language_prompt": "Choose the interface language:",
        "language_changed": "Language changed to English.",
        "btn_lang_ar": "العربية",
        "btn_lang_en": "English",
        "private_only": "This bot works in private chats only. Send me a direct message.",
        "unsupported_message": "Send a video link or a video/audio file, or use /help for instructions.",
        "unsupported_file": "Unsupported file type. Send a video or audio file.",
        "cancelled_none": "There is no active job to cancel.",
        "cancelled_done": "🚫 Job cancelled and temporary files deleted.",
        "status_none": "No active job right now.",
        "status_active": "⏳ Current job: {kind} — state: {state}",
        "state_queued": "queued",
        "state_running": "running",
        "state_analyzing": "analyzing the link",
        "state_downloading": "downloading",
        "state_processing": "processing",
        "state_uploading": "uploading to Telegram",
        "cancelled_already_done": "The job already finished and the file was sent.",
        "cancelled_already_failed": "The job already finished without completing.",
        "already_finished_toast": "The job already finished.",
        "receiving_superseded": "Replaced by a newer file.",
        "session_expired": "This menu has expired. Send the link or file again.",
        "not_owner": "This menu belongs to another user.",
        "callback_processing": "Processing...",
        "callback_selected": "Selected",
        "url_analyzing": "🔎 Analyzing the link and extracting available options...",
        "media_info_title": "🎬 <b>{title}</b>",
        "media_info_uploader": "👤 {uploader}",
        "media_info_source": "🌐 Source: {extractor}",
        "media_info_duration": "⏱️ Duration: {duration}",
        "media_info_quality": "📺 Best available quality: {quality}",
        "media_info_audio_only": "🎵 Audio-only content",
        "media_info_no_video": "🎵 Source has no video",
        "media_info_no_audio": "🔇 Source has no audio stream",
        "quality_unknown": "best available quality",
        "source_generic": "Direct link",
        "audio_only_label": "Audio",
        "audio_original_short": "Original audio",
        "audio_original_label": "Original audio ({ext})",
        "btn_original_audio": "🎵 Original audio (no conversion)",
        "media_info_filesize": "📦 Size: {size}",
        "estimated_too_large_toast": "Estimated size exceeds the upload limit ({limit_mb} MB).",
        "label_best": "Best quality",
        "job_kind_download": "Download",
        "job_kind_convert": "Convert",
        "job_kind_analyze": "Link analysis",
        "job_kind_receive": "File upload",
        "choose_format": "Choose the quality or format to download:",
        "choose_audio_format": "Choose the audio format:",
        "choose_audio_bitrate": "Choose the bitrate for {format}:",
        "choose_video_format": "Choose the video format:",
        "size_filtered_note": "ℹ️ Options whose estimated size exceeds the upload limit ({limit_mb} MB) were hidden.",
        "no_options": "No options fit the current Telegram limits.",
        "btn_best": "⭐ Best quality ({quality})",
        "btn_best_plain": "⭐ Best quality",
        "btn_quality": "{height}p",
        "btn_audio_only": "🎵 Audio only",
        "btn_cancel": "❌ Cancel",
        "btn_back": "🔙 Back",
        "btn_extract_audio": "🎵 Extract audio",
        "btn_convert_audio": "🎵 Convert audio",
        "btn_convert_video": "🎬 Convert video",
        "btn_size_suffix": " • ~{size}",
        "btn_warning_suffix": " ⚠️",
        "btn_bitrate": "{kbps} kbps{size}",
        "btn_lossless": "{label}{size}",
        "file_receiving": "📥 Receiving the file from Telegram...",
        "file_info_title": "📄 <b>File information</b>",
        "file_name": "Name: {name}",
        "file_type": "Type: {kind}",
        "file_kind_av": "Video + audio",
        "file_kind_video": "Video only",
        "file_kind_audio": "Audio",
        "file_size": "Size: {size}",
        "file_duration": "Duration: {duration}",
        "file_dimensions": "Dimensions: {width}×{height}",
        "file_vcodec": "Video codec: {codec}",
        "file_acodec": "Audio codec: {codec}",
        "file_choose_action": "Choose an operation:",
        "file_download_failed": "Could not receive the file from Telegram. Please try again.",
        "file_too_large": "File size ({size}) exceeds the limit ({limit_mb} MB).",
        "file_empty": "The file is empty.",
        "phase_analyzing": "🔎 Analyzing link...",
        "phase_queued": "⏳ Job queued...",
        "phase_downloading": "⬇️ Downloading{label_part}...",
        "phase_downloading_label": " ({label})",
        "phase_converting": "🔄 Converting to {label}...",
        "phase_uploading": "📤 Sending the file to Telegram...",
        "progress_line": "{bar} {percent}%",
        "progress_bytes": "Size: {done} / {total}",
        "progress_bytes_only": "Size: {done}",
        "progress_speed": "Speed: {speed}",
        "progress_speed_x": "Speed: {speed}x",
        "progress_eta": "ETA: {eta}",
        "progress_unknown": "Working...",
        "status_done": "✅ File sent successfully.",
        "status_cancelled": "🚫 Job cancelled and temporary files deleted.",
        "status_failed": "❌ {message}",
        "caption_video": "🎬 {title}\n📦 {label}",
        "caption_audio": "🎵 {title}\n🎧 {label}",
        "caption_file": "📄 {title}\n📦 {label}",
        "title_downloaded": "Media from {extractor}",
        "title_uploaded": "Converted file",
        "error_generic": "An unexpected error occurred. Please try again.",
        "error_configuration": "The service configuration is incomplete. Check the operator settings.",
        "error_invalid_input": "Invalid input.",
        "error_invalid_url": "Invalid link. Send an http/https URL.",
        "error_url_blocked": "This link points to a local or private network address and is not allowed.",
        "error_url_unreachable": "Could not reach the link. Check your connection or try later.",
        "error_unsupported_url": "This link or website is not supported.",
        "error_playlist_not_supported": "Playlists are not supported. Send a single video link.",
        "error_live_not_supported": "Live streams are not supported. Send a recorded video link.",
        "error_auth_required": "This content is private or requires login and cannot be accessed.",
        "error_provider_blocked": "The site temporarily rejected the request (bot protection or 403). Please try again shortly.",
        "error_bot_check": "The site suspects automated requests and requires sign-in, which usually happens on VPN or datacenter networks. Retry with the VPN off, or configure browser cookies (YTDLP_COOKIES_FROM_BROWSER) or a YouTube proxy (YOUTUBE_PROXY).",
        "error_geo_blocked": "This content is geo-blocked for the operator's current network (the site rejects this IP address). The operator needs a proxy/VPN via YTDLP_PROXY, TIKTOK_PROXY or INSTAGRAM_PROXY.",
        "error_media_unavailable": "The content is unavailable or was removed.",
        "error_analysis_timeout": "Link analysis took too long. Please try again.",
        "error_media_too_long": "The media is longer than the allowed limit ({limit_minutes} minutes).",
        "error_file_too_large": "The file exceeds the maximum size ({limit_mb} MB).",
        "error_source_too_large": "The source file exceeds the safe download limit ({limit_mb} MB).",
        "error_corrupt_media": "Could not read the file; it may be corrupt or unsupported.",
        "error_no_audio": "This file has no audio stream.",
        "error_no_video": "This file has no video stream.",
        "error_unsupported_format": "The requested format is not available in this setup.",
        "error_download_failed": "Download failed. Please try again or choose another quality.",
        "error_download_timeout": "The download timed out. Please try again.",
        "error_conversion_failed": "Conversion failed. Make sure the file is valid and try another format.",
        "error_conversion_timeout": "The conversion timed out. Try a shorter file or lower quality.",
        "error_output_too_large": "The output file exceeds the Telegram upload limit ({limit_mb} MB). Try a lower quality.",
        "error_queue_full": "The service is busy right now. Please try again shortly.",
        "error_user_busy": "You already have an active job. Wait for it or cancel it with /cancel.",
        "error_duplicate_job": "This operation is already in progress.",
        "error_cancelled": "The operation was cancelled.",
        "error_rate_limited": "Too many requests too fast. Wait {seconds} seconds and try again.",
        "error_storage": "Not enough temporary disk space to process the file right now.",
        "error_delivery_failed": "The file was created but could not be sent via Telegram.",
        "error_file_download_failed": "Could not receive the file from Telegram. Please try again.",
        "error_storage_full": "Temporary storage space is insufficient right now.",
        "error_generic_short": "An error occurred.",
    },
}

# Map every error key to its localized string key.
ERROR_KEYS = {
    "configuration", "invalid_input", "invalid_url", "url_blocked", "url_unreachable",
    "unsupported_url", "playlist_not_supported", "live_not_supported", "auth_required",
    "provider_blocked", "bot_check", "geo_blocked",
    "media_unavailable", "analysis_timeout", "media_too_long", "file_too_large",
    "source_too_large", "corrupt_media", "no_audio", "no_video", "unsupported_format", "download_failed",
    "download_timeout", "conversion_failed", "conversion_timeout", "output_too_large",
    "queue_full", "user_busy", "duplicate_job", "cancelled", "rate_limited", "storage",
    "delivery_failed", "generic",
}


def t(lang: str, key: str, **kwargs: object) -> str:
    """Translate a key, falling back to Arabic then to the key itself."""
    table = STRINGS.get(lang) or STRINGS[DEFAULT_LANGUAGE]
    template = table.get(key)
    if template is None:
        template = STRINGS[DEFAULT_LANGUAGE].get(key, key)
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError, IndexError):
        return template


def error_message(lang: str, user_key: str, params: dict[str, object] | None = None) -> str:
    key = f"error_{user_key}"
    if key not in STRINGS[DEFAULT_LANGUAGE]:
        key = "error_generic"
    return t(lang, key, **(params or {}))


def format_size(num_bytes: int | float | None) -> str:
    if num_bytes is None:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "—"
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_speed(bytes_per_second: float | None) -> str:
    if not bytes_per_second or bytes_per_second <= 0:
        return "—"
    return f"{format_size(bytes_per_second)}/s"


def progress_bar(percent: float | None, width: int = 10) -> str:
    if percent is None:
        return ""
    clamped = max(0.0, min(100.0, percent))
    filled = int(round(clamped / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


def pick_language(requested: str | None, default: str = DEFAULT_LANGUAGE) -> str:
    if requested and requested.lower() in SUPPORTED_LANGUAGES:
        return requested.lower()
    return default if default in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE
