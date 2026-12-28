# بوت تنزيل وتحويل الوسائط عبر Telegram

[English](README.md) · **العربية**

[![CI](https://github.com/Steve6546/telegram-media-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/Steve6546/telegram-media-bot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

بوت Telegram عربي أولاً (مع دعم الإنجليزية) ينزّل الفيديو والصوت من كل المنصات التي يدعمها
**yt-dlp** ويحوّل الملفات عبر **FFmpeg** — بدون موقع ولا لوحة تحكم. يعمل على ويندوز ولينكس
وماك وعلى أي VPS أو حاوية.

## المزايا

- **واجهة Telegram كاملة** — أزرار للجودة والصيغة ومعدل البت، رسالة واحدة تُحدَّث بالتقدم، وإلغاء بأي وقت.
- **فيديو** — أفضل جودة + 1080p / 720p / 480p / 360p عند توفرها فعلاً في المصدر.
- **صوت** — MP3 / M4A / OPUS / AAC / WAV / FLAC مع اختيار معدل البت، وزر **الصوت الأصلي** بدون إعادة ترميز.
- **روابط مباشرة** — الروابط المنتهية بامتداد وسائط تُنزَّل عبر HTTP مباشرة بدون yt-dlp (وترجع لـ yt-dlp تلقائياً عند الحاجة).
- **تحويل ملفات** — استخراج الصوت، تحويل الصيغ الصوتية، وتحويل الفيديو إلى MP4/MKV/WebM.
- **سريع** — كاش تحليل + SingleFlight، إعادة استخدام info JSON، stream copy عند الإمكان، تنزيل fragments متوازي، وتحديث yt-dlp تلقائياً.
- **مناسب للسيرفرات الصغيرة** — طابور محدود، إلغاء حقيقي لشجرة العمليات، بوابة ذاكرة، وحارس Rust (حد ذاكرة + إعادة تشغيل عند الانهيار).
- **آمن افتراضياً** — حماية SSRF مع تثبيت DNS وبروكسي خروج محلي، مجلدات مؤقتة معزولة لكل مستخدم، وإخفاء التوكن من كل السجلات.

## المتطلبات

| المكوّن | النسخة | ملاحظات |
|---|---|---|
| Python | 3.11+ (مختبر على 3.13) | |
| FFmpeg + FFprobe | بناء كامل حديث | يتضمن `libmp3lame`, `aac`, `libopus`, `libx264`, `libvpx-vp9`, `flac` |
| yt-dlp | يُثبَّت مع المتطلبات | يتحدّث تلقائياً من PyPI أثناء الخمول |
| نظام التشغيل | Windows 10/11، Linux، macOS | Linux هو الأفضل للاستضافة |

## التشغيل السريع

### بخطوة وحدة (الأسهل)

ويندوز: دبل كلك على `run.bat`. لينكس/ماك: `sh run.sh`. أول مرة ينصّب كل شيء ويطلب التوكن،
وبعدها يشتغل البوت مباشرة كل مرة.

### Docker (أي سيرفر)

```bash
git clone https://github.com/Steve6546/telegram-media-bot.git
cd telegram-media-bot
cp .env.example .env        # ضع TELEGRAM_BOT_TOKEN من @BotFather
docker compose up -d --build
docker compose logs -f
```

### Linux / macOS

```bash
git clone https://github.com/Steve6546/telegram-media-bot.git
cd telegram-media-bot
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # ضع TELEGRAM_BOT_TOKEN
python -m mediabot doctor   # لازم يطبع RESULT: OK
python -m mediabot run
```

### Windows (PowerShell)

```powershell
git clone https://github.com/Steve6546/telegram-media-bot.git
cd telegram-media-bot
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # ضع TELEGRAM_BOT_TOKEN
.venv\Scripts\python.exe -m mediabot doctor
.venv\Scripts\python.exe -m mediabot run
```

بعدها افتح محادثة خاصة مع البوت وأرسل `/start`. الوضع الافتراضي **Long Polling** — لا يحتاج
نطاقاً ولا منافذ مفتوحة ولا شهادة HTTPS.

## أقل إعداد مطلوب

كل شيء في `.env` (لا ترفعه إلى Git أبداً). القيمة الإلزامية الوحيدة:

```env
TELEGRAM_BOT_TOKEN=123456789:your-token-from-BotFather
```

قيم مفيدة افتراضية: `BOT_LANGUAGE=ar`، `BOT_MODE=polling`، `LOG_FILE=data/logs/bot.log`.
المرجع الكامل: [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

## يعمل على أي شبكة

اختر الوصفة حسب مكان السيرفر واتصاله. لا شيء منها مطلوب على اتصال منزلي نظيف.

| الحالة | الإعداد |
|---|---|
| تيك توك: محجوب جغرافياً / status `10231` / IP blocked | `TIKTOK_PROXY=http://user:pass@host:port` |
| إنستغرام: حجب جغرافي أو طلب تسجيل دخول | `INSTAGRAM_PROXY=…` و/أو `YTDLP_COOKIES_FILE=/path/cookies.txt` |
| يوتيوب: «Sign in to confirm you're not a bot» (VPN أو IP مركز بيانات) | أطفئ الـ VPN، أو `YTDLP_COOKIES_FROM_BROWSER=firefox` (بروفايل مسجّل الدخول)، أو `YOUTUBE_PROXY=http://…` |
| تمرير كل ترافيك yt-dlp عبر بروكسي واحد | `YTDLP_PROXY=http://…` (يستبدل حارس الخروج المدمج) |
| شبكات فيها IPv6 غير مستقرة | `YTDLP_EXTRA_ARGS=--force-ipv4` |
| إنترنت بطيء أو متذبذب | `YTDLP_CONCURRENT_FRAGMENTS=2` |
| محتوى خاص/مقيّد بعمر لديك صلاحية الوصول إليه | `YTDLP_COOKIES_FILE=/path/cookies.txt` |

البروكسيات لكل منصة (`TIKTOK_PROXY`، `INSTAGRAM_PROXY`، `YOUTUBE_PROXY`) تُطبَّق على منصتها فقط،
وبقية الطلبات تبقى خلف حارس SSRF.

## ملفات الأداء حسب الجهاز

| الجهاز | الإعدادات |
|---|---|
| افتراضي (2+ نواة، 1GB+ رام) | الافتراضيات: `MAX_CONCURRENT_JOBS=2`، `MAX_CONCURRENT_ANALYSES=4`، `YTDLP_CONCURRENT_FRAGMENTS=8` |
| VPS صغير / حاوية 512MB | `MAX_CONCURRENT_JOBS=1`، `MAX_CONCURRENT_ANALYSES=1`، `FFMPEG_VP9_THREADS=2`، `MIN_AVAILABLE_MEMORY_MB=90`، `INFO_CACHE_ENTRIES=4`، `MIN_FREE_DISK_MB=96`؛ شغّله عبر `sh start.sh` ليعمل تحت الحارس (360/450MB) |
| اتصال سريع وجهاز قوي | `MAX_CONCURRENT_JOBS=4`، `YTDLP_CONCURRENT_FRAGMENTS=8` |

الذاكرة التقريبية لكل عامل نشط: ~34MB صوت، ~125MB MP4، ~247MB VP9/WebM.
`python -m mediabot doctor` يطبع المعالج والذاكرة وينبّه إذا كان الجهاز يحتاج ملف الأداء الصغير.

## أوامر البوت

| الأمر | الوظيفة |
|---|---|
| `/start` | رسالة الترحيب |
| `/help` | التعليمات والحدود الحالية |
| `/status` | حالة المهمة النشطة |
| `/cancel` | إلغاء المهمة الحالية وحذف الملفات المؤقتة |
| `/language` | تبديل العربية / English |
| `/privacy` | سياسة الخصوصية |

**تنزيل:** أرسل الرابط → اختر الجودة أو «صوت فقط» → اختر الصيغة ومعدل البت → يصل الملف وتُحذف الملفات المؤقتة.
**تحويل:** أرسل ملف فيديو/صوت (حتى 20MB سحابياً) → اختر العملية والصيغة.

## هيكل المشروع

```text
src/mediabot/   الحزمة الرئيسية (handlers، ytdlp، ffmpeg، task_queue، egress، security …)
main.py         نقطة دخول الحاويات
start.sh        نقطة دخول لينكس (تعمل تحت حارس Rust عند وجوده)
native/warden/  حارس العمليات بلغة Rust (std فقط، بدون crates)
scripts/        قياسات، اختبار دخان حي، بناء الحارس
tests/          اختبارات وحدة/تكامل (بدون إنترنت) + اختبارات حية
docs/           الإعدادات، النشر، حل المشاكل، البنية
```

## الاختبارات

```bash
pip install -r requirements-dev.txt
pytest                                        # اختبارات الوحدة والتكامل (بدون إنترنت)
pytest -m "live or telegram_live" -o addopts=""   # شبكة حقيقية / Telegram حقيقي (يستخدم .env)
python scripts/live_bot_smoke.py              # يشغّل البوت فعلياً، يوقفه نظيفاً، ويدقق السجلات
```

## التوثيق

- [مرجع الإعدادات](docs/CONFIGURATION.md) — كل متغيرات البيئة
- [النشر](docs/DEPLOYMENT.md) — Docker، systemd، ويندوز، استضافات PaaS، السيرفرات الصغيرة
- [حل المشاكل](docs/TROUBLESHOOTING.md) — الأخطاء وإصلاحات الشبكة والمناطق
- [البنية](docs/ARCHITECTURE.md) — الوحدات، مسار الطلب، طبقات الأمان
- [المساهمة](CONTRIBUTING.md) · [سياسة الأمان](SECURITY.md) · [سجل التغييرات](CHANGELOG.md)

## الأمان

لا ترفع `.env` أو التوكن أو الكوكيز إلى Git أبداً. البوت يخزّن التوكن كـ `SecretStr`، ويخفي أي
نص يشبه التوكن من السجلات والأخطاء، ولا يسجّل روابط المستخدمين. راجع [SECURITY.md](SECURITY.md).

## الترخيص

[MIT](LICENSE) — حر للاستخدام والتعديل وإعادة التوزيع.
