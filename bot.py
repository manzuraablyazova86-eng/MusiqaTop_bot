import asyncio
import hashlib
import html
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiohttp import web
from shazamio import Shazam
import yt_dlp

TOKEN = os.getenv("BOT_TOKEN")
YT_COOKIES = os.getenv("YT_COOKIES", "").strip()
YT_COOKIES_PATH = os.getenv("YT_COOKIES_PATH", "").strip()
URL_RE = re.compile(r"https?://\S+")

# Majburiy obuna kanallari (6032988044 avtomatik -1006032988044 ga o'tkaziladi)
REQUIRED_CHANNELS: list[str | int] = [
    "@neyrodunyo_news",
]

# Yopiq kanal bo'lsa, taklif havolasini shu yerga yozing:
CHANNEL_INVITE_LINKS: dict[int, str] = {
    -1006032988044: "https://t.me/neyrodunyo_news",
}

PAGE_SIZE = 10
MAX_FETCH = 12
MAX_FILE_BYTES = 49 * 1024 * 1024
MAX_MESSAGE_CHARS = 4000

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "cache_audio"
CACHE_DB = BASE_DIR / "cache_db.json"
CACHE_DIR.mkdir(exist_ok=True)

dp = Dispatcher()
shazam = Shazam()
CACHE_LOCK = asyncio.Lock()

SEARCH_RESULTS: dict[str, dict] = {}
FAILED_URL_CACHE: dict[str, float] = {}
FAILED_TTL_SEC = 900
BOT_USERNAME: str = ""


class UI:
    BRAND = "MusiqaTop"

    START_TEXT = (
        "🎶 MusiqaTop\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "- Havola, video, ovoz yoki audio yuboring"
    )

    SUB_PROMPT = (
        "🔒 <b>Kanalga a’zo bo‘ling</b>\n"
        "Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo‘ling, "
        "so‘ng <b>A’zolikni tekshirish</b> tugmasini bosing."
    )

    SUB_CONFIRMED = (
        "✅ <b>Obuna tasdiqlandi</b>\n"
        "Endi qo‘shiq nomi, havola, video yoki ovoz yuborishingiz mumkin."
    )

    SEARCH_HINT = "💡 Misol: <code>/search hamdam sobirov</code>"
    NO_RESULTS = "🔍 Hech qanday qo‘shiq topilmadi. Boshqa nom bilan urinib ko‘ring."

    SHAZAM_FAILED = (
        "🎧 Bu parchani taniy olmadim.\n"
        "Ajratilgan audioni yuboraman — nomini yozib qidiring."
    )

    SETTINGS_TEXT = (
        "⚙️ <b>Sozlamalar</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "• Audio sifati: <b>128 kbps MP3</b> (50 MB limit)\n"
        "• Keshlash: <b>Yoqilgan</b>\n"
        "• Majburiy obuna: <b>@neyrodunyo_news</b>"
    )

    @staticmethod
    def loading_folders(query: str) -> str:
        return f"🔎 <b>{html.escape(query)}</b> bo‘yicha jildlar tayyorlanmoqda..."

    @staticmethod
    def loading_media() -> str:
        return "⏳ Fayldan ovoz ajratilmoqda..."

    @staticmethod
    def loading_url() -> str:
        return "⏳ Havoladan ovoz ajratilmoqda..."

    @staticmethod
    def identifying() -> str:
        return "🎧 Musiqa aniqlanmoqda..."

    @staticmethod
    def downloading_mp3(title: str) -> str:
        return f"⬇️ <b>{html.escape(title)}</b>\n<i>MP3 tayyorlanmoqda...</i>"

    @staticmethod
    def too_large(size_mb: str, source_label: str) -> str:
        return (
            f"⚠️ <b>Limitdan oshdi</b> ({source_label}: <b>{size_mb}</b>)\n"
            "Telegram 50 MB limitidan katta va siqishdan keyin ham sig‘madi. "
            "Ro‘yxatdan boshqa variant tanlang."
        )

    @staticmethod
    def error(exc: Exception) -> str:
        return f"❌ <b>Xatolik:</b> <code>{html.escape(str(exc))}</code>"

    @staticmethod
    def audio_caption(title: str) -> str:
        safe_title = html.escape(title)
        if BOT_USERNAME:
            share_url = f"https://t.me/share/url?url=https://t.me/{BOT_USERNAME}"
            return (
                f"🎶 <b>{safe_title}</b>\n"
                f"@{BOT_USERNAME} orqali istagan musiqangizni tez va oson toping!\n"
                f'📤 <a href="{share_url}">Do‘stingizga ulashing</a>'
            )
        return f"🎶 <b>{safe_title}</b>"


def _start_keyboard() -> InlineKeyboardMarkup | None:
    if not BOT_USERNAME:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Guruhga qo‘shish",
                    url=f"https://t.me/{BOT_USERNAME}?startgroup=true",
                )
            ]
        ]
    )


def _clean_text(text: str) -> str:
    return " ".join(text.split())


def _normalize_chat_id(ch: str | int) -> int | str:
    if isinstance(ch, int):
        return ch if ch < 0 else int(f"-100{ch}")
    s = ch.strip()
    if s.startswith("@") or s.startswith("https://t.me/"):
        return s
    if s.lstrip("-").isdigit():
        val = int(s)
        return val if val < 0 else int(f"-100{val}")
    return s


def _channel_url(channel: str | int) -> str:
    norm = _normalize_chat_id(channel)
    if isinstance(norm, int) and norm in CHANNEL_INVITE_LINKS:
        return CHANNEL_INVITE_LINKS[norm]
    if isinstance(norm, str):
        if norm.startswith("@"):
            return f"https://t.me/{norm[1:]}"
        if norm.startswith("https://t.me/"):
            return norm
    return "https://t.me/"


def _channel_label(channel: str | int, index: int) -> str:
    if isinstance(channel, str) and channel.strip().startswith("@"):
        return f"📢 {channel.strip()} ga a’zo bo‘lish"
    return f"📢 {index}-kanalga a’zo bo‘lish"


def _sub_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, ch in enumerate(REQUIRED_CHANNELS, start=1):
        rows.append(
            [InlineKeyboardButton(text=_channel_label(ch, i), url=_channel_url(ch))]
        )
    rows.append(
        [InlineKeyboardButton(text="✅ A’zolikni tekshirish", callback_data="check_sub")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _missing_channels(bot: Bot, user_id: int) -> list[str | int]:
    if not REQUIRED_CHANNELS:
        return []
    missing: list[str | int] = []
    for ch in REQUIRED_CHANNELS:
        chat_id = _normalize_chat_id(ch)
        try:
            member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            if member.status in ("left", "kicked"):
                missing.append(ch)
        except Exception:
            missing.append(ch)
    return missing


async def _ensure_subscribed_msg(message: Message) -> bool:
    if not message.from_user:
        return True
    missing = await _missing_channels(message.bot, message.from_user.id)
    if not missing:
        return True
    await message.answer(
        UI.SUB_PROMPT,
        parse_mode="HTML",
        reply_markup=_sub_keyboard(),
    )
    return False


async def _ensure_subscribed_cb(callback: CallbackQuery) -> bool:
    if not callback.from_user:
        return True
    missing = await _missing_channels(callback.bot, callback.from_user.id)
    if not missing:
        return True
    await callback.answer("Avval kanalga obuna bo‘ling!", show_alert=True)
    if callback.message:
        await callback.message.answer(
            UI.SUB_PROMPT,
            parse_mode="HTML",
            reply_markup=_sub_keyboard(),
        )
    return False


def _load_cache() -> dict:
    if not CACHE_DB.exists():
        return {}
    try:
        return json.loads(CACHE_DB.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(data: dict) -> None:
    CACHE_DB.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_key(text: str) -> str:
    return hashlib.sha256(text.strip().lower().encode("utf-8")).hexdigest()[:16]


def _fmt_duration(sec: int | float | None) -> str:
    if not sec:
        return ""
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


def _fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _prepare_cookiefile(out_dir: Path) -> Path | None:
    if YT_COOKIES:
        cookie_path = out_dir / "yt_cookies.txt"
        content = YT_COOKIES
        if not content.lstrip().startswith("# Netscape HTTP Cookie File"):
            content = "# Netscape HTTP Cookie File\n\n" + content
        cookie_path.write_text(content + "\n", encoding="utf-8")
        return cookie_path
    if YT_COOKIES_PATH:
        p = Path(YT_COOKIES_PATH)
        if p.exists():
            return p
    return None


def _search_youtube(query: str, limit: int = MAX_FETCH) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        cookie_path = _prepare_cookiefile(Path(tmp))
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
            "socket_timeout": 12,
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)

        entries = None
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
                entries = info.get("entries") if isinstance(info, dict) else None
        except Exception:
            entries = None

        if not entries:
            try:
                sc_opts = {
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "extract_flat": "in_playlist",
                    "skip_download": True,
                    "socket_timeout": 12,
                }
                with yt_dlp.YoutubeDL(sc_opts) as ydl:
                    info = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
                    entries = info.get("entries") if isinstance(info, dict) else None
            except Exception:
                entries = None

        if not entries:
            return []

    results: list[dict] = []
    for idx, item in enumerate(entries, start=1):
        if not item:
            continue
        url = item.get("webpage_url") or item.get("url")
        if url and not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={url}"
        if not url:
            continue
        results.append(
            {
                "index": idx,
                "title": item.get("title") or f"Variant {idx}",
                "url": url,
                "duration": _fmt_duration(item.get("duration")),
            }
        )
    return results


def _run_yt_dlp_mp3(source: str, out_dir: Path, cookie_path: Path | None) -> Path:
    out_tmpl = str(out_dir / "clip.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/bestvideo[ext=mp4]/best",
        "outtmpl": out_tmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 1,
        "fragment_retries": 1,
        "concurrent_fragment_downloads": 2,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }
        ],
    }
    if cookie_path and ("youtube.com" in source or "youtu.be" in source):
        ydl_opts["cookiefile"] = str(cookie_path)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(source, download=True)

    mp3_path = out_dir / "clip.mp3"
    if not mp3_path.exists():
        raise FileNotFoundError("Audio fayl ajratib bo‘lmadi.")
    return mp3_path


def _download_audio_from_url(url: str, out_dir: Path, fallback_query: str = "") -> Path:
    now = time.time()
    failed_at = FAILED_URL_CACHE.get(url)
    if failed_at and now - failed_at < FAILED_TTL_SEC:
        raise RuntimeError("Bu trek manbada himoyalangan, boshqa variantni tanlang.")

    cookie_path = _prepare_cookiefile(out_dir)
    try:
        try:
            return _run_yt_dlp_mp3(url, out_dir, cookie_path)
        except Exception:
            clean_q = re.sub(r"[\(\[].*?[\)\]]", " ", fallback_query)
            clean_q = re.sub(r"[^\w\s-]+", " ", clean_q)
            clean_q = _clean_text(clean_q)
            if not clean_q:
                FAILED_URL_CACHE[url] = now
                raise RuntimeError("Bu trek manbada himoyalangan, boshqa variantni tanlang.")

            queries = [clean_q]
            short_q = " ".join(clean_q.split()[:2])
            if short_q and short_q.lower() != clean_q.lower():
                queries.append(short_q)

            sc_opts = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "extract_flat": "in_playlist",
                "skip_download": True,
                "socket_timeout": 12,
            }

            for q in queries:
                entries: list[dict] = []
                try:
                    with yt_dlp.YoutubeDL(sc_opts) as ydl:
                        info = ydl.extract_info(f"scsearch2:{q}", download=False)
                        raw_entries = info.get("entries") if isinstance(info, dict) else None
                        if raw_entries:
                            entries = [
                                e
                                for e in raw_entries
                                if e and (e.get("webpage_url") or e.get("url"))
                            ]
                except Exception:
                    entries = []

                for item in entries:
                    sc_url = item.get("webpage_url") or item.get("url")
                    if not sc_url:
                        continue
                    try:
                        return _run_yt_dlp_mp3(sc_url, out_dir, None)
                    except Exception:
                        continue

            FAILED_URL_CACHE[url] = now
            raise RuntimeError("Bu trek manbada himoyalangan, boshqa variantni tanlang.")
    finally:
        if cookie_path and cookie_path.parent == out_dir and cookie_path.exists():
            try:
                cookie_path.unlink()
            except OSError:
                pass


def _shrink_mp3_if_needed(mp3_path: Path, max_bytes: int = MAX_FILE_BYTES) -> Path:
    if not mp3_path.exists() or mp3_path.stat().st_size <= max_bytes:
        return mp3_path
    for bitrate in ("96k", "64k", "48k"):
        out_path = mp3_path.with_name(f"shrunk_{bitrate}.mp3")
        cmd = [
            "ffmpeg",
            "-y",
            "-threads",
            "0",
            "-i",
            str(mp3_path),
            "-vn",
            "-acodec",
            "libmp3lame",
            "-ab",
            bitrate,
            str(out_path),
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode == 0 and out_path.exists() and out_path.stat().st_size <= max_bytes:
            return out_path
    return mp3_path


def _convert_to_mp3(src_path: Path, out_dir: Path) -> Path:
    dst_path = out_dir / "converted.mp3"
    cmd = [
        "ffmpeg",
        "-y",
        "-threads",
        "0",
        "-i",
        str(src_path),
        "-vn",
        "-acodec",
        "libmp3lame",
        "-ab",
        "128k",
        str(dst_path),
    ]
    proc = os.spawnlp(os.P_WAIT, "ffmpeg", *cmd)
    if proc != 0 or not dst_path.exists():
        raise RuntimeError("Fayldan MP3 ajratishda xatolik.")
    return dst_path


async def _identify_song(audio_path: Path) -> tuple[str | None, str | None]:
    result = await shazam.recognize(str(audio_path))
    track = result.get("track")
    if not track:
        return None, None
    return track.get("title"), track.get("subtitle")


def _folder_keyboard(search_id: str, page: int, total_pages: int, chunk: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for item in chunk:
        idx = item["index"]
        row.append(
            InlineKeyboardButton(
                text=f"{idx}",
                callback_data=f"pick:{search_id}:{idx}",
            )
        )
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if total_pages > 1:
        prev_page = (page - 1) % total_pages
        next_page = (page + 1) % total_pages
        rows.append(
            [
                InlineKeyboardButton(text="⬅️", callback_data=f"folder:{search_id}:{prev_page}"),
                InlineKeyboardButton(text=f"{page + 1} / {total_pages}", callback_data="noop"),
                InlineKeyboardButton(text="➡️", callback_data=f"folder:{search_id}:{next_page}"),
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_folder_text(query: str, page: int, total_pages: int, total_count: int, chunk: list[dict]) -> str:
    safe_query = html.escape(_clean_text(query))
    header = [
        f"🎧 <b>{safe_query}</b>",
        f"<i>Sahifa {page + 1}/{total_pages} • {total_count} ta natija</i>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    footer = "\n💡 Raqamni tanlang — MP3 darhol yuboriladi."

    item_lines: list[str] = []
    for item in chunk:
        dur = f" • <code>{item['duration']}</code>" if item["duration"] else ""
        title = html.escape(_clean_text(item["title"]))
        item_lines.append(f"<b>{item['index']}.</b> {title}{dur}")

    base_len = len("\n".join(header)) + len(footer)
    selected: list[str] = []
    current_len = base_len
    for line in item_lines:
        add_len = len(line) + 1
        if current_len + add_len > MAX_MESSAGE_CHARS and selected:
            selected.append("<i>… Telegram xabar limiti sabab qolgan nomlar qisqartirildi.</i>")
            break
        selected.append(line)
        current_len += add_len

    return "\n".join(header + selected) + footer


async def _send_folders(message: Message, query: str) -> None:
    status = await message.answer(UI.loading_folders(query), parse_mode="HTML")
    try:
        results = await asyncio.to_thread(_search_youtube, query, MAX_FETCH)
        if not results:
            await status.edit_text(UI.NO_RESULTS)
            return

        search_id = _make_key(f"{message.chat.id}:{query}")
        SEARCH_RESULTS[search_id] = {"query": query, "results": results}

        total_pages = (len(results) + PAGE_SIZE - 1) // PAGE_SIZE
        chunk = results[0:PAGE_SIZE]

        await status.edit_text(
            _render_folder_text(query, 0, total_pages, len(results), chunk),
            parse_mode="HTML",
            reply_markup=_folder_keyboard(search_id, 0, total_pages, chunk),
        )
    except Exception as exc:
        await status.edit_text(UI.error(exc), parse_mode="HTML")


async def _process_audio_file(message: Message, clip_mp3: Path, status: Message) -> None:
    await status.edit_text(UI.identifying())
    title, artist = await _identify_song(clip_mp3)

    if not title:
        await status.edit_text(UI.SHAZAM_FAILED)
        await message.answer_audio(FSInputFile(clip_mp3), performer=UI.BRAND)
        return

    query = f"{artist or ''} {title}".strip()
    await status.delete()
    await _send_folders(message, query=query)


async def _send_chart_list(message: Message, heading: str, sort_by: str) -> None:
    async with CACHE_LOCK:
        cache = _load_cache()

    items = [
        (key, val)
        for key, val in cache.items()
        if isinstance(val, dict) and val.get("title") and Path(val.get("path", "")).exists()
    ]
    if not items:
        await message.answer("📭 Hali keshda qo‘shiqlar yo‘q. Avval birorta trek yuklab oling.")
        return

    if sort_by == "hits":
        items.sort(key=lambda x: int(x[1].get("hits", 0)), reverse=True)
    else:
        items.sort(key=lambda x: float(x[1].get("created_at", 0)), reverse=True)

    top_items = items[:10]
    results = [
        {
            "index": i,
            "title": val["title"],
            "url": val.get("url") or "",
            "cache_key": key,
            "duration": "",
        }
        for i, (key, val) in enumerate(top_items, start=1)
    ]

    chart_id = _make_key(f"{message.chat.id}:{sort_by}")
    SEARCH_RESULTS[chart_id] = {"query": heading, "results": results}

    await message.answer(
        _render_folder_text(heading, 0, 1, len(results), results),
        parse_mode="HTML",
        reply_markup=_folder_keyboard(chart_id, 0, 1, results),
    )


@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery) -> None:
    if not callback.from_user:
        return
    missing = await _missing_channels(callback.bot, callback.from_user.id)
    if missing:
        await callback.answer("Hali obuna bo‘lmadingiz!", show_alert=True)
        return
    await callback.answer("Obuna tasdiqlandi!", show_alert=True)
    if callback.message:
        await callback.message.edit_text(UI.SUB_CONFIRMED, parse_mode="HTML")


@dp.message(CommandStart())
async def start_handler(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    await message.answer(UI.START_TEXT, reply_markup=_start_keyboard())


@dp.message(Command("top"))
async def top_handler(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    await _send_chart_list(message, "🔥 TOP Popular Songs", "hits")


@dp.message(Command("new"))
async def new_handler(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    await _send_chart_list(message, "✨ NEW Popular Songs", "new")


@dp.message(Command("settings"))
async def settings_handler(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    await message.answer(UI.SETTINGS_TEXT, parse_mode="HTML", reply_markup=_start_keyboard())


@dp.message(Command("search"))
async def search_handler(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer(UI.SEARCH_HINT, parse_mode="HTML")
        return
    await _send_folders(message, query=parts[1].strip())


@dp.message(F.video | F.voice | F.audio)
async def handle_media(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    media = message.video or message.voice or message.audio
    if not media:
        return

    status = await message.answer(UI.loading_media())
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        raw_path = tmp_dir / "input_media"
        try:
            await message.bot.download(media, destination=raw_path)
            clip_mp3 = await asyncio.to_thread(_convert_to_mp3, raw_path, tmp_dir)
            await _process_audio_file(message, clip_mp3, status)
        except Exception as exc:
            await status.edit_text(UI.error(exc), parse_mode="HTML")


@dp.message(F.text)
async def handle_text(message: Message) -> None:
    if not await _ensure_subscribed_msg(message):
        return
    text = (message.text or "").strip()
    match = URL_RE.search(text)

    if not match:
        await _send_folders(message, query=text)
        return

    url = match.group(0)
    status = await message.answer(UI.loading_url())
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        try:
            clip_mp3 = await asyncio.to_thread(_download_audio_from_url, url, tmp_dir, text)
            await _process_audio_file(message, clip_mp3, status)
        except Exception as exc:
            await status.edit_text(UI.error(exc), parse_mode="HTML")


@dp.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@dp.callback_query(F.data.startswith("folder:"))
async def cb_switch_folder(callback: CallbackQuery) -> None:
    if not await _ensure_subscribed_cb(callback):
        return
    _, search_id, page_str = callback.data.split(":", 2)
    entry = SEARCH_RESULTS.get(search_id)
    if not entry:
        await callback.answer("Ro‘yxat eskirgan, qaytadan qidiring.", show_alert=True)
        return

    results = entry["results"]
    total_pages = (len(results) + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(int(page_str), total_pages - 1))

    start = page * PAGE_SIZE
    chunk = results[start : start + PAGE_SIZE]

    await callback.answer(f"{page + 1}-sahifa")
    if callback.message:
        await callback.message.edit_text(
            _render_folder_text(entry["query"], page, total_pages, len(results), chunk),
            parse_mode="HTML",
            reply_markup=_folder_keyboard(search_id, page, total_pages, chunk),
        )


@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick_variant(callback: CallbackQuery) -> None:
    if not await _ensure_subscribed_cb(callback):
        return
    _, search_id, idx_str = callback.data.split(":", 2)
    entry = SEARCH_RESULTS.get(search_id)
    if not entry:
        await callback.answer("Ro‘yxat eskirgan, qaytadan qidiring.", show_alert=True)
        return

    idx = int(idx_str)
    chosen = next((r for r in entry["results"] if r["index"] == idx), None)
    if not chosen:
        await callback.answer("Qo‘shiq topilmadi.", show_alert=True)
        return
    if not callback.message:
        return

    await callback.answer("MP3 tayyorlanmoqda...")
    status = await callback.message.answer(UI.downloading_mp3(chosen["title"]), parse_mode="HTML")

    cache_key = chosen.get("cache_key") or _make_key(chosen["url"])
    async with CACHE_LOCK:
        cache = _load_cache()
        cached = cache.get(cache_key)

    try:
        if cached and Path(cached.get("path", "")).exists():
            cached_path = Path(cached["path"])
            size = cached_path.stat().st_size
            if size > MAX_FILE_BYTES:
                cached_path = await asyncio.to_thread(_shrink_mp3_if_needed, cached_path)
                size = cached_path.stat().st_size
            if size > MAX_FILE_BYTES:
                await status.edit_text(UI.too_large(_fmt_mb(size), "kesh"), parse_mode="HTML")
                return
            async with CACHE_LOCK:
                cache = _load_cache()
                entry_data = cache.get(cache_key, cached)
                entry_data["hits"] = int(entry_data.get("hits", 0)) + 1
                entry_data.setdefault("url", chosen["url"])
                entry_data.setdefault("created_at", time.time())
                cache[cache_key] = entry_data
                _save_cache(cache)

            await status.delete()
            await callback.message.answer_audio(
                FSInputFile(cached_path),
                title=chosen["title"],
                performer=UI.BRAND,
                caption=UI.audio_caption(chosen["title"]),
                parse_mode="HTML",
                request_timeout=180,
            )
            return

        with tempfile.TemporaryDirectory() as tmp:
            mp3_path = await asyncio.to_thread(
                _download_audio_from_url,
                chosen["url"],
                Path(tmp),
                chosen["title"],
            )
            if mp3_path.stat().st_size > MAX_FILE_BYTES:
                mp3_path = await asyncio.to_thread(_shrink_mp3_if_needed, mp3_path)
            saved_path = CACHE_DIR / f"{cache_key}.mp3"
            saved_path.write_bytes(mp3_path.read_bytes())

        async with CACHE_LOCK:
            cache = _load_cache()
            cache[cache_key] = {
                "path": str(saved_path),
                "title": chosen["title"],
                "url": chosen["url"],
                "hits": 1,
                "created_at": time.time(),
            }
            _save_cache(cache)

        size = saved_path.stat().st_size
        if size > MAX_FILE_BYTES:
            await status.edit_text(UI.too_large(_fmt_mb(size), "fayl"), parse_mode="HTML")
            return

        await status.delete()
        await callback.message.answer_audio(
            FSInputFile(saved_path),
            title=chosen["title"],
            performer=UI.BRAND,
            caption=UI.audio_caption(chosen["title"]),
            parse_mode="HTML",
            request_timeout=180,
        )
    except Exception as exc:
        await status.edit_text(UI.error(exc), parse_mode="HTML")


async def start_health_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="OK"))
    app.router.add_get("/health", lambda request: web.Response(text="OK"))
    port = int(os.getenv("PORT", "10000"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner


async def main() -> None:
    global BOT_USERNAME
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN muhit o‘zgaruvchisi topilmadi.")
    runner = await start_health_server()
    bot = Bot(token=TOKEN)
    try:
        me = await bot.get_me()
        BOT_USERNAME = (me.username or "").strip()
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Botni boshlash"),
                BotCommand(command="top", description="TOP Popular Songs"),
                BotCommand(command="new", description="NEW Popular Songs"),
                BotCommand(command="search", description="Qo‘shiq qidirish"),
                BotCommand(command="settings", description="Sozlamalar"),
            ]
        )
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
