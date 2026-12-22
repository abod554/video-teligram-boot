import os
import sys
import time
import asyncio
import logging
import shutil
import tempfile
import threading
import html
import subprocess
from collections import OrderedDict
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

from telegram import Update, InputMediaPhoto
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters, ContextTypes
)

import yt_dlp
import pyktok as pyk

# ============ CONFIG ============
TOKEN = os.environ.get("TOKEN", "").strip()
DOWNLOAD_DIR = "downloads"
MAX_FILE_SIZE_MB = 200
BROWSER_FOR_TIKTOK = "chrome"
MAX_CONCURRENT = 3
PROGRESS_INTERVAL = 2.0

# Deployment detection
PORT = int(os.environ.get("PORT", "10000"))
IS_PAAS = bool(os.environ.get("PORT"))

# Webhook URL detection (multiple sources)
WEBHOOK_URL = (
    os.environ.get("RENDER_EXTERNAL_URL")
    or os.environ.get("WEBHOOK_URL")
    or ""
).strip()

if not WEBHOOK_URL and os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
    WEBHOOK_URL = f"https://{os.environ['RENDER_EXTERNAL_HOSTNAME']}"

if not WEBHOOK_URL and os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
    WEBHOOK_URL = f"https://{os.environ['RAILWAY_PUBLIC_DOMAIN']}"

if WEBHOOK_URL and not WEBHOOK_URL.startswith("http"):
    WEBHOOK_URL = f"https://{WEBHOOK_URL}"

WEBHOOK_PATH = "webhook"

# Cold start detection
START_TIME = time.time()
COLD_START_THRESHOLD = int(os.environ.get("COLD_START_THRESHOLD", "60"))
COUNTDOWN_SECONDS = int(os.environ.get("COUNTDOWN_SECONDS", "15"))

# Dedup
processed_updates = OrderedDict()
MAX_TRACKED = 1000

# ============ LOGGING ============
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("video-bot")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
pyktok_lock = threading.Lock()

# ============ URL VALIDATION ============
SUPPORTED_DOMAINS = {
    "youtube.com", "youtu.be",
    "tiktok.com",
    "facebook.com", "fb.watch",
}


def is_supported_domain(domain):
    if not domain:
        return False
    d = domain.lower()
    return any(d == s or d.endswith("." + s) for s in SUPPORTED_DOMAINS)


def validate_url(url):
    try:
        p = urlparse(url)
        if p.scheme.lower() not in ("http", "https"):
            return False
        return is_supported_domain(p.hostname)
    except ValueError:
        return False


def get_platform(domain):
    d = (domain or "").lower()
    if d in ("youtube.com", "youtu.be") or d.endswith(".youtube.com") or d.endswith(".youtu.be"):
        return "youtube"
    if d == "tiktok.com" or d.endswith(".tiktok.com"):
        return "tiktok"
    if d in ("facebook.com", "fb.watch") or d.endswith(".facebook.com") or d.endswith(".fb.watch"):
        return "facebook"
    return None


def is_tiktok_photo(url):
    """يكتشف روابط منشورات الصور (/photo/) في تيك توك."""
    if "tiktok.com" not in url.lower():
        return False
    try:
        return "/photo/" in urlparse(url).path
    except Exception:
        return False


def normalize_tiktok_photo_to_video(url):
    """يحوّل /photo/ إلى /video/ كاحتياطي لـ yt-dlp."""
    try:
        parsed = urlparse(url)
        new_path = parsed.path.replace("/photo/", "/video/")
        return parsed._replace(path=new_path).geturl()
    except Exception:
        return url.replace("/photo/", "/video/")


# ============ HELPERS ============
def format_bytes(num):
    if not num or num <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


def format_eta(seconds):
    if not seconds or seconds <= 0:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def make_progress_bar(percent, width=16):
    filled = max(0, min(width, int(round(percent / 100 * width))))
    return "▰" * filled + "▱" * (width - filled)


def get_color(percent):
    if percent < 20: return "🔴"
    if percent < 40: return "🟠"
    if percent < 60: return "🟡"
    if percent < 80: return "🟢"
    return "🔵"


def speed_icon(speed):
    if not speed or speed <= 0: return ""
    mb = speed / (1024 * 1024)
    if mb >= 5: return "🚀"
    if mb >= 1: return "⚡"
    if mb >= 0.3: return "🏃"
    return "🐢"


def speed_quality(speed):
    if not speed or speed <= 0: return ""
    mb = speed / (1024 * 1024)
    if mb >= 5: return "فائقة"
    if mb >= 1: return "سريعة"
    if mb >= 0.3: return "متوسطة"
    return "بطيئة"


def build_download_text(platform, percent, downloaded, total, speed, eta):
    bar = make_progress_bar(percent)
    color = get_color(percent)
    if speed and speed > 0:
        speed_line = (
            f"⚡ السرعة: <b>{format_bytes(speed)}/s</b>  "
            f"{speed_icon(speed)} <i>({speed_quality(speed)})</i>"
        )
    else:
        speed_line = "⚡ السرعة: <code>—</code>"
    total_txt = format_bytes(total) if total and total > 0 else "—"
    return (
        f"<b>📥 جاري التحميل</b>\n"
        f"<code>{'━' * 20}</code>\n\n"
        f"🏷️ المنصة: <code>{platform}</code>\n"
        f"{color} <code>{bar}</code> <b>{percent:.1f}%</b>\n\n"
        f"{speed_line}\n"
        f"📦 الحجم: <b>{format_bytes(downloaded)}</b> / <code>{total_txt}</code>\n"
        f"⏳ المتبقي: <code>{format_eta(eta)}</code>"
    )


def is_duplicate_update(update_id):
    if update_id in processed_updates:
        return True
    processed_updates[update_id] = True
    if len(processed_updates) > MAX_TRACKED:
        processed_updates.popitem(last=False)
    return False


# ============ MEDIA PROCESSING ============
def strip_metadata(filepath):
    root, ext = os.path.splitext(filepath)
    out = f"{root}.clean{ext}"
    try:
        cmd = [
            "ffmpeg", "-y", "-i", filepath,
            "-map_metadata", "-1",
            "-map_chapters", "-1",
            "-c", "copy", out,
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)
        os.replace(out, filepath)
        return filepath
    except Exception as e:
        logger.warning(f"strip_metadata failed: {e}")
        if os.path.exists(out):
            try: os.remove(out)
            except: pass
        return filepath


# ============ DOWNLOADERS ============
def _base_ydl_opts(out_dir):
    return {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "windowsfilenames": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        },
    }


def _platform_format(platform):
    if platform == "youtube":
        return {
            "format": (
                "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
                "best[height<=1080][ext=mp4]/best[height<=1080]/best"
            ),
            "merge_output_format": "mp4",
        }
    return {"format": "best[ext=mp4]/best"}


def download_video_ytdlp(url, out_dir, platform, progress_hook=None):
    opts = _base_ydl_opts(out_dir)
    opts.update(_platform_format(platform))
    if progress_hook:
        opts["progress_hooks"] = [progress_hook]
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info)
        if not os.path.exists(path):
            base = os.path.splitext(path)[0]
            for ext in (".mp4", ".mkv", ".webm", ".mov"):
                if os.path.exists(base + ext):
                    path = base + ext
                    break
        return path


def _download_tiktok_pyktok(url, out_dir):
    with pyktok_lock:
        original = os.getcwd()
        os.chdir(out_dir)
        try:
            pyk.specify_browser(BROWSER_FOR_TIKTOK)
            pyk.save_tiktok(url, True, "metadata.csv")
        finally:
            os.chdir(original)
    videos = [
        f for f in Path(out_dir).iterdir()
        if f.is_file() and f.suffix.lower() in {".mp4", ".webm", ".mov", ".mkv"}
    ]
    if not videos:
        raise RuntimeError("pyktok produced no video file")
    return str(max(videos, key=lambda f: f.stat().st_mtime))


def download_with_fallback(url, out_dir, platform, progress_hook=None):
    try:
        return download_video_ytdlp(url, out_dir, platform, progress_hook)
    except Exception as e:
        if platform == "tiktok":
            logger.warning(f"yt-dlp failed for tiktok ({e}); trying pyktok")
            for f in Path(out_dir).glob("*.mp4"):
                try: f.unlink()
                except: pass
            return _download_tiktok_pyktok(url, out_dir)
        raise


def download_tiktok_photos_gallerydl(url, out_dir):
    """تنزيل صور منشور تيك توك عبر gallery-dl."""
    clean_url = url.split("?")[0]
    cmd = [sys.executable, "-m", "gallery_dl", "-d", out_dir, clean_url]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"gallery-dl error: {result.stderr[:200]}")
    images = sorted(
        [str(p) for p in Path(out_dir).iterdir()
         if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
    )
    if not images:
        raise RuntimeError("gallery-dl produced no images")
    return images


def download_tiktok_photo(url, out_dir, progress_hook=None):
    """معالج منشور صور تيك توك: صور عبر gallery-dl، أو فيديو عبر /video/ rewrite."""
    # المحاولة 1: gallery-dl (الأفضل للصور)
    try:
        logger.info("TikTok photo: trying gallery-dl...")
        images = download_tiktok_photos_gallerydl(url, out_dir)
        logger.info(f"gallery-dl success: {len(images)} images")
        return images, "images"
    except Exception as e:
        logger.warning(f"gallery-dl failed: {e}")

    # المحاولة 2: yt-dlp مع تحويل /photo/ → /video/
    try:
        logger.info("TikTok photo: trying yt-dlp with /video/ rewrite...")
        video_url = normalize_tiktok_photo_to_video(url)
        for f in Path(out_dir).glob("*"):
            if f.is_file():
                try: f.unlink()
                except: pass
        path = download_video_ytdlp(video_url, out_dir, "tiktok", progress_hook)
        logger.info(f"yt-dlp /video/ rewrite success: {path}")
        return [path], "video"
    except Exception as e:
        logger.error(f"yt-dlp /video/ rewrite failed: {e}")

    raise RuntimeError("All TikTok photo methods failed")


# ============ PROGRESS HOOK ============
def make_progress_hook(bot, chat_id, message_id, loop, platform):
    last_update = [0.0]

    def hook(d):
        if d.get("status") != "downloading":
            return
        now = time.monotonic()
        if now - last_update[0] < PROGRESS_INTERVAL:
            return
        last_update[0] = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        downloaded = d.get("downloaded_bytes", 0)
        percent = (downloaded / total * 100) if total > 0 else 0
        text = build_download_text(
            platform, percent, downloaded, total,
            d.get("speed"), d.get("eta"),
        )

        async def _edit():
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id,
                    text=text, parse_mode="HTML",
                )
            except TelegramError:
                pass

        try:
            asyncio.run_coroutine_threadsafe(_edit(), loop)
        except Exception:
            pass

    return hook


# ============ HANDLERS ============
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>مرحبًا بك في بوت التحميل الاحترافي</b>\n"
        f"<code>{'━' * 24}</code>\n\n"
        "أرسل رابط فيديو من المنصات المدعومة وسأنزّله بأفضل جودة:\n\n"
        "🎬 <b>يوتيوب</b> — حتى 1080p\n"
        "📱 <b>تيك توك</b> — بدون علامة مائية (فيديو + صور)\n"
        "📘 <b>فيسبوك</b> — فيديوهات وريلز\n\n"
        f"⚠️ <b>ملاحظة:</b> الحد الأقصى لحجم الفيديو هو <b>{MAX_FILE_SIZE_MB}MB</b>."
    )
    await update.message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True)


async def show_cold_start_countdown(update, context):
    remaining = COUNTDOWN_SECONDS
    if remaining <= 0:
        return None
    status = await update.message.reply_text(
        f"😴 <b>البوت كان نائمًا</b>\n"
        f"<code>{'━' * 20}</code>\n\n"
        f"⏳ <b>جاري الاستيقاظ...</b>\n\n"
        f"⏱ <code>{remaining}</code> ثانية متبقية\n"
        f"<i>سيبدأ تنزيل الفيديو تلقائيًا بعد انتهاء العداد.</i>",
        parse_mode="HTML",
    )
    for i in range(remaining, 0, -1):
        await asyncio.sleep(1)
        if i > 1:
            try:
                await status.edit_text(
                    f"😴 <b>البوت كان نائمًا</b>\n"
                    f"<code>{'━' * 20}</code>\n\n"
                    f"⏳ <b>جاري الاستيقاظ...</b>\n\n"
                    f"⏱ <code>{i - 1}</code> ثانية متبقية\n"
                    f"<i>سيبدأ تنزيل الفيديو تلقائيًا بعد انتهاء العداد.</i>",
                    parse_mode="HTML",
                )
            except TelegramError:
                pass
    try:
        await status.edit_text(
            "✅ <b>البوت استيقظ!</b>\n"
            f"<code>{'━' * 20}</code>\n\n"
            "📥 <b>جاري معالجة الرابط...</b>",
            parse_mode="HTML",
        )
    except TelegramError:
        pass
    return status


async def send_photo_album(update, status, image_paths):
    """إرسال الصور كألبوم (10 صور كحد أقصى لكل ألبوم)."""
    total = len(image_paths)
    batch_size = 10

    await status.edit_text(
        f"<b>🖼️ جاري إرسال الصور...</b>\n"
        f"<code>{'━' * 20}</code>\n\n"
        f"📸 العدد: <b>{total}</b> صورة",
        parse_mode="HTML",
    )

    for batch_idx in range(0, total, batch_size):
        batch = image_paths[batch_idx:batch_idx + batch_size]

        if len(batch) == 1:
            with open(batch[0], "rb") as f:
                await update.message.reply_photo(
                    photo=f,
                    caption="✅ <b>جاهز</b>",
                    parse_mode="HTML",
                    read_timeout=300,
                )
        else:
            media = []
            opened = []
            for i, img_path in enumerate(batch):
                f = open(img_path, "rb")
                opened.append(f)
                caption = "✅ <b>جاهز</b>" if i == 0 else None
                media.append(InputMediaPhoto(media=f, caption=caption, parse_mode="HTML"))
            try:
                await update.message.reply_media_group(
                    media=media,
                    read_timeout=300,
                    write_timeout=300,
                )
            finally:
                for f in opened:
                    try: f.close()
                    except: pass


async def send_video(update, status, filepath):
    """إرسال فيديو مع فحص الحجم وإزالة البيانات الوصفية."""
    if not filepath or not os.path.exists(filepath):
        await status.edit_text("❌ فشل تنزيل الفيديو.", parse_mode="HTML")
        return

    size_mb = os.path.getsize(filepath) / (1024 * 1024)

    if size_mb > MAX_FILE_SIZE_MB:
        await status.edit_text(
            f"⚠️ <b>حجم الفيديو كبير جدًا</b>\n"
            f"<code>{'━' * 20}</code>\n\n"
            f"📦 حجم الفيديو: <code>{size_mb:.1f}MB</code>\n"
            f"🚫 الحد الأقصى: <b>{MAX_FILE_SIZE_MB}MB</b>\n\n"
            f"هذا البوت لا يحمل أي ملف حجمه أكبر من <b>{MAX_FILE_SIZE_MB}MB</b>.",
            parse_mode="HTML",
        )
        return

    await status.edit_text(
        f"<b>🔄 جاري المعالجة...</b>\n"
        f"<code>{'━' * 20}</code>\n\n"
        f"📦 الحجم: <code>{size_mb:.1f}MB</code>\n"
        f"🧹 إزالة البيانات الوصفية...",
        parse_mode="HTML",
    )
    loop = asyncio.get_running_loop()
    filepath = await loop.run_in_executor(None, strip_metadata, filepath)

    await status.edit_text(
        f"<b>📤 جاري الرفع</b>\n"
        f"<code>{'━' * 20}</code>\n\n"
        f"📦 الحجم: <code>{size_mb:.1f}MB</code>",
        parse_mode="HTML",
    )
    with open(filepath, "rb") as f:
        await update.message.reply_video(
            video=f,
            caption="✅ <b>جاهز</b>",
            parse_mode="HTML",
            supports_streaming=True,
            read_timeout=600,
            write_timeout=600,
        )


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    if is_duplicate_update(update.update_id):
        logger.info(f"Duplicate update {update.update_id}, skipping")
        return

    url = update.message.text.strip()

    if not validate_url(url):
        await update.message.reply_text(
            "❌ <b>الرابط غير صالح أو غير مدعوم.</b>\n\n"
            "الروابط المدعومة:\n"
            "• youtube.com / youtu.be\n"
            "• tiktok.com\n"
            "• facebook.com / fb.watch",
            parse_mode="HTML",
        )
        return

    platform = get_platform(urlparse(url).hostname)
    if not platform:
        await update.message.reply_text("❌ المنصة غير مدعومة.", parse_mode="HTML")
        return

    if "semaphore" not in context.bot_data:
        context.bot_data["semaphore"] = asyncio.Semaphore(MAX_CONCURRENT)
    sem = context.bot_data["semaphore"]

    status = None
    if (
        WEBHOOK_URL
        and time.time() - START_TIME < COLD_START_THRESHOLD
        and not context.user_data.get("countdown_shown")
    ):
        context.user_data["countdown_shown"] = True
        status = await show_cold_start_countdown(update, context)

    if status is None:
        status = await update.message.reply_text(
            f"<b>⏳ جاري التحضير...</b>\n"
            f"<code>{'━' * 20}</code>\n\n"
            f"🏷️ المنصة: <code>{platform}</code>",
            parse_mode="HTML",
        )

    tmp_dir = tempfile.mkdtemp(dir=DOWNLOAD_DIR)
    media_type = "video"
    filepaths = []

    try:
        async with sem:
            loop = asyncio.get_running_loop()
            hook = make_progress_hook(
                context.bot, update.effective_chat.id,
                status.message_id, loop, platform,
            )

            if platform == "tiktok" and is_tiktok_photo(url):
                filepaths, media_type = await loop.run_in_executor(
                    None,
                    partial(download_tiktok_photo, url, tmp_dir, progress_hook=hook),
                )
            else:
                fp = await loop.run_in_executor(
                    None,
                    partial(download_with_fallback, url, tmp_dir, platform, progress_hook=hook),
                )
                filepaths = [fp]
                media_type = "video"

        if not filepaths:
            await status.edit_text("❌ فشل تنزيل المحتوى.", parse_mode="HTML")
            return

        if media_type == "images":
            await send_photo_album(update, status, filepaths)
        else:
            await send_video(update, status, filepaths[0])

        try:
            await status.delete()
        except Exception:
            pass

    except TelegramError as e:
        logger.error(f"Telegram error: {e}")
        try:
            await status.edit_text(
                f"❌ <b>خطأ في تيليغرام</b>\n<code>{html.escape(str(e)[:200])}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass
    except Exception as e:
        logger.exception("Error processing URL")
        try:
            await status.edit_text(
                f"❌ <b>حدث خطأ</b>\n<code>{html.escape(str(e)[:200])}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ============ HEALTH SERVER (for PaaS) ============
def start_health_server():
    """خادم HTTP بسيط لإرضاء فحص المنافذ على Render."""
    from http.server import HTTPServer, BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            pass

    try:
        server = HTTPServer(("0.0.0.0", PORT), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        logger.info(f"🏥 Health server started on 0.0.0.0:{PORT}")
    except Exception as e:
        logger.error(f"Failed to start health server: {e}")


# ============ MAIN ============
def main():
    if not TOKEN:
        logger.error("❌ TOKEN not set! Set it as environment variable.")
        sys.exit(1)

    logger.info("=" * 50)
    logger.info("🤖 Bot Configuration")
    logger.info("=" * 50)
    logger.info(f"PORT            = {PORT}")
    logger.info(f"IS_PAAS         = {IS_PAAS}")
    logger.info(f"WEBHOOK_URL     = {WEBHOOK_URL!r}")
    logger.info(f"RENDER_EXT_URL  = {os.environ.get('RENDER_EXTERNAL_URL')!r}")
    logger.info(f"RENDER_EXT_HOST = {os.environ.get('RENDER_EXTERNAL_HOSTNAME')!r}")
    logger.info("=" * 50)

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))

    if WEBHOOK_URL:
        logger.info(f"🚀 Starting WEBHOOK mode on port {PORT}")
        logger.info(f"   Full webhook URL: {WEBHOOK_URL}/{WEBHOOK_PATH}")
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=WEBHOOK_PATH,
            webhook_url=f"{WEBHOOK_URL}/{WEBHOOK_PATH}",
            drop_pending_updates=False,
        )
    elif IS_PAAS:
        logger.warning("⚠️ On PaaS but no WEBHOOK_URL - starting health server + polling")
        start_health_server()
        app.run_polling(allowed_updates=Update.ALL_TYPES)
    else:
        logger.info("🏠 Local mode: polling")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()