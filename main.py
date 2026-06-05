import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from yt_dlp import YoutubeDL

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

TOKEN            = os.getenv("BOT_TOKEN")
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "@dls26akks")
HEALTH_PORT      = int(os.getenv("PORT", 8000))
BOT_USERNAME: str = ""

BASE_DIR    = Path(__file__).parent
DL_DIR      = BASE_DIR / "downloads"
HIST_FILE   = BASE_DIR / "history.json"
FILEID_FILE = BASE_DIR / "fileid_cache.json"
DL_DIR.mkdir(exist_ok=True)

MAX_HISTORY      = 10
PAGE_SIZE        = 10
SEARCH_COUNT     = 20
SEARCH_CACHE_TTL = 600
PREFETCH_LIMIT   = 5
VIDEO_MAX_MB     = 48

URL_RE = re.compile(
    r"https?://"
    r"(?:www\.)?"
    r"(?:youtube\.com|youtu\.be|instagram\.com|tiktok\.com|t\.me|"
    r"facebook\.com|fb\.watch|twitter\.com|x\.com|vimeo\.com|"
    r"ok\.ru|vk\.com|dailymotion\.com|soundcloud\.com|"
    r"[a-z0-9\-]+\.[a-z]{2,})"
    r"[^\s]*",
    re.IGNORECASE
)

def load_json(path, default):
    try:
        if path.exists(): return json.loads(path.read_text())
    except: pass
    return default

def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))

search_cache   = {}
video_info     = {}
fileid_cache   = load_json(FILEID_FILE, {})
prefetch_tasks = {}
prefetch_ready = {}
link_info      = {}
_url_store     = {}

def load_history(): return load_json(HIST_FILE, {})

def add_history(user_id, title, vid):
    h = load_history(); uid = str(user_id)
    entries = [e for e in h.get(uid, []) if e.get("video_id") != vid]
    entries.insert(0, {"title": title, "video_id": vid, "ts": int(time.time())})
    h[uid] = entries[:MAX_HISTORY]; save_json(HIST_FILE, h)

async def check_sub(bot, user_id):
    try:
        m = await bot.get_chat_member(CHANNEL_USERNAME, user_id)
        return m.status not in ("left", "kicked", "banned")
    except: return True

def sub_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="📢 Obuna bo'lish", url=f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}")
    kb.button(text="✅ Tekshirish", callback_data="check_sub")
    kb.adjust(1); return kb.as_markup()

def _search_sync(query, count):
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
            "noplaylist": True, "socket_timeout": 10, "nocheckcertificate": True,
            "default_search": f"ytsearch{count}"}
    results = []
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
        for e in (info or {}).get("entries", []):
            if not e: continue
            vid = e.get("id", "")
            if len(vid) != 11: continue
            dur = int(e.get("duration") or 0)
            if dur > 600: continue
            results.append({"id": vid, "title": (e.get("title") or "Nomsiz")[:80], "duration": dur})
    return results

async def yt_search(query):
    now = time.time()
    cached = search_cache.get(query)
    if cached and now - cached["ts"] < SEARCH_CACHE_TTL: return cached["results"]
    loop = asyncio.get_event_loop()
    results = await loop.run_in_executor(None, _search_sync, query, SEARCH_COUNT)
    search_cache[query] = {"ts": now, "results": results}
    for r in results: video_info[r["id"]] = {"title": r["title"], "duration": r["duration"]}
    return results

_DL_AUDIO_OPTS = {
    "quiet": True, "no_warnings": True, "noplaylist": True,
    "socket_timeout": 20, "nocheckcertificate": True,
    "retries": 3, "fragment_retries": 3, "concurrent_fragment_downloads": 4,
    "format": "140/bestaudio[ext=m4a]/bestaudio",
}

def _dl_audio_sync(video_id):
    opts = {**_DL_AUDIO_OPTS, "outtmpl": str(DL_DIR / f"{video_id}.%(ext)s")}
    with YoutubeDL(opts) as ydl: ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    for ext in ("m4a", "webm", "opus", "mp3", "ogg"):
        p = DL_DIR / f"{video_id}.{ext}"
        if p.exists(): return p
    files = sorted(DL_DIR.glob(f"{video_id}.*"), key=lambda f: f.stat().st_mtime, reverse=True)
    if files: return files[0]
    raise FileNotFoundError(f"Fayl topilmadi: {video_id}")

async def _prefetch(video_id):
    if video_id in prefetch_ready or video_id in fileid_cache: return
    loop = asyncio.get_event_loop()
    try:
        path = await loop.run_in_executor(None, _dl_audio_sync, video_id)
        prefetch_ready[video_id] = path
    except Exception as e: logger.warning("Prefetch xato [%s]: %s", video_id, e)

def _link_info_sync(url):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 15, "nocheckcertificate": True}
    with YoutubeDL(opts) as ydl: info = ydl.extract_info(url, download=False) or {}
    return {"title": (info.get("title") or "Video")[:80], "duration": int(info.get("duration") or 0), "uploader": info.get("uploader") or ""}

def _dl_link_audio_sync(url, uid):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30,
            "nocheckcertificate": True, "retries": 3, "fragment_retries": 3,
            "concurrent_fragment_downloads": 4, "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": str(DL_DIR / f"{uid}.%(ext)s")}
    with YoutubeDL(opts) as ydl: ydl.download([url])
    for ext in ("m4a", "webm", "opus", "mp3", "ogg"):
        p = DL_DIR / f"{uid}.{ext}"
        if p.exists(): return p
    files = sorted(DL_DIR.glob(f"{uid}.*"), key=lambda f: f.stat().st_mtime, reverse=True)
    if files: return files[0]
    raise FileNotFoundError("Audio topilmadi")

def _dl_link_video_sync(url, uid):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 60,
            "nocheckcertificate": True, "retries": 3, "fragment_retries": 3,
            "concurrent_fragment_downloads": 4, "merge_output_format": "mp4",
            "format": f"bestvideo[ext=mp4][filesize<{VIDEO_MAX_MB}M]+bestaudio[ext=m4a]/best[ext=mp4][filesize<{VIDEO_MAX_MB}M]/best",
            "outtmpl": str(DL_DIR / f"{uid}_v.%(ext)s")}
    with YoutubeDL(opts) as ydl: ydl.download([url])
    for ext in ("mp4", "mkv", "webm"):
        p = DL_DIR / f"{uid}_v.{ext}"
        if p.exists():
            if p.stat().st_size / 1024 / 1024 > VIDEO_MAX_MB:
                p.unlink(missing_ok=True); raise ValueError(f"Video {VIDEO_MAX_MB}MB dan katta")
            return p
    raise FileNotFoundError("Video topilmadi")

async def send_yt_audio(bot, chat_id, video_id, title, duration, sms):
    async def upd(t):
        if sms:
            try: await sms.edit_text(t)
            except: pass
    if video_id in fileid_cache:
        try:
            await bot.send_audio(chat_id, fileid_cache[video_id], title=title, caption=f"🎵 {title}")
            return True
        except: fileid_cache.pop(video_id, None)
    if video_id not in prefetch_ready:
        task = prefetch_tasks.get(video_id)
        if not task or task.done():
            task = asyncio.create_task(_prefetch(video_id)); prefetch_tasks[video_id] = task
        dots = 0
        while not task.done():
            dots = dots % 3 + 1; await upd(f"⏳ Yuklanmoqda{'.' * dots}"); await asyncio.sleep(1.5)
    path = prefetch_ready.get(video_id)
    if not path or not path.exists(): return False
    await upd("📤 Yuborilmoqda...")
    try:
        sent = await bot.send_audio(chat_id, FSInputFile(str(path), filename=f"{title}.m4a"),
                                    title=title, duration=duration, caption=f"🎵 {title}")
        if sent.audio: fileid_cache[video_id] = sent.audio.file_id; save_json(FILEID_FILE, fileid_cache)
    except Exception as e: logger.error("Yuborish xato [%s]: %s", video_id, e); return False
    finally:
        try: path.unlink(missing_ok=True)
        except: pass
        prefetch_ready.pop(video_id, None); prefetch_tasks.pop(video_id, None)
    return True

def dur_str(sec): return f"{sec // 60}:{sec % 60:02d}" if sec else "?"

def results_text(results, page, query):
    start = page * PAGE_SIZE; end = min(start + PAGE_SIZE, len(results))
    lines = [f"🎵 <b>'{query}'</b> — {start+1}–{end} / {len(results)}:\n"]
    for i, r in enumerate(results[start:end], 1): lines.append(f"{i}. {r['title']} ({dur_str(r['duration'])})")
    return "\n".join(lines)

def results_kb(results, page, query):
    start = page * PAGE_SIZE; slice_ = results[start:start + PAGE_SIZE]
    total_pages = (len(results) + PAGE_SIZE - 1) // PAGE_SIZE; q30 = query[:30]
    kb = InlineKeyboardBuilder()
    row1 = slice_[:5]; row2 = slice_[5:]
    for i, r in enumerate(row1, 1): kb.button(text=str(i), callback_data=f"dl:{r['id']}")
    for i, r in enumerate(row2, len(row1)+1): kb.button(text=str(i), callback_data=f"dl:{r['id']}")
    widths = [len(row1)];
    if row2: widths.append(len(row2))
    kb.adjust(*widths)
    nav = []
    if page > 0: nav.append(InlineKeyboardButton(text="◀️ Ortga", callback_data=f"pg:{page-1}:{q30}"))
    if page < total_pages - 1: nav.append(InlineKeyboardButton(text="Keyingi ▶️", callback_data=f"pg:{page+1}:{q30}"))
    if nav: kb.row(*nav)
    return kb.as_markup()

def link_kb(h):
    kb = InlineKeyboardBuilder()
    kb.button(text="🎵 Audio", callback_data=f"lnk_a:{h}")
    kb.button(text="🎬 Video", callback_data=f"lnk_v:{h}")
    kb.adjust(2); return kb.as_markup()

def _store_url(url):
    h = str(abs(hash(url)) % 10**9); _url_store[h] = url; return h

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp  = Dispatcher()

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        f"🎵 Salom, <b>{message.from_user.first_name or 'Do\'stim'}</b>!\n\n"
        "▪️ Qo'shiq nomini yozing\n▪️ Video link yuboring\n\n"
        "YouTube · Instagram · TikTok · Facebook · Twitter/X · VK · OK\n\n"
        "/history — oxirgi qo'shiqlar")

@dp.message(Command("history"))
async def cmd_history(message: types.Message):
    entries = load_history().get(str(message.from_user.id), [])
    if not entries: await message.answer("📭 Tarix bo'sh."); return
    kb = InlineKeyboardBuilder(); lines = ["🕓 <b>Oxirgi qo'shiqlar:</b>\n"]
    for i, e in enumerate(entries, 1):
        t = e["title"][:40]; lines.append(f"{i}. {t}")
        kb.button(text=str(i), callback_data=f"dl:{e['video_id']}")
        video_info.setdefault(e["video_id"], {"title": e["title"], "duration": 0})
    kb.adjust(5); await message.answer("\n".join(lines), reply_markup=kb.as_markup())

@dp.message(F.text)
async def handle_message(message: types.Message):
    text = message.text.strip()
    if not text or text.startswith("/"): return
    if not await check_sub(bot, message.from_user.id):
        await message.answer(f"📢 Kanalga obuna bo'ling: {CHANNEL_USERNAME}", reply_markup=sub_kb()); return
    url_m = URL_RE.search(text)
    if url_m:
        url = url_m.group(0); wait = await message.answer("⏳ Link tekshirilmoqda...")
        loop = asyncio.get_event_loop()
        try: info = await loop.run_in_executor(None, _link_info_sync, url)
        except Exception as e: await wait.edit_text("❌ Bu link qo'llab-quvvatlanmaydi."); return
        h = _store_url(url); link_info[h] = info
        caption = f"🔗 <b>{info['title']}</b>\n⏱ {dur_str(info['duration'])}" + (f"\n👤 {info['uploader']}" if info.get('uploader') else "") + "\n\nNimani yuklash kerak?"
        await wait.edit_text(caption, reply_markup=link_kb(h)); return
    lower = text.lower()
    q = text if any(w in lower for w in ("uzbek","o'zbek","o`zbek","узбек")) else f"{text} uzbek"
    wait = await message.answer("🔍 Qidirilmoqda...")
    try: results = await yt_search(q)
    except: await wait.edit_text("❌ Qidirishda xato."); return
    if not results: results = await yt_search(text)
    if not results: await wait.edit_text("😕 Natija topilmadi."); return
    await wait.edit_text(results_text(results, 0, text), reply_markup=results_kb(results, 0, text))
    for r in results[:PREFETCH_LIMIT]:
        vid = r["id"]
        if vid not in prefetch_ready and vid not in fileid_cache and vid not in prefetch_tasks:
            prefetch_tasks[vid] = asyncio.create_task(_prefetch(vid))

@dp.callback_query(F.data.startswith("pg:"))
async def cb_page(call: types.CallbackQuery):
    _, page_str, *q_parts = call.data.split(":"); query = ":".join(q_parts); page = int(page_str)
    results = await yt_search(query)
    if not results: await call.answer("Natija topilmadi", show_alert=True); return
    try: await call.message.edit_text(results_text(results, page, query), reply_markup=results_kb(results, page, query))
    except: pass
    await call.answer()

@dp.callback_query(F.data.startswith("dl:"))
async def cb_download(call: types.CallbackQuery):
    video_id = call.data.split(":")[1]
    if not await check_sub(bot, call.from_user.id): await call.answer("Avval kanalga obuna bo'ling!", show_alert=True); return
    await call.answer("⬇️")
    info = video_info.get(video_id, {}); title = info.get("title","Qo'shiq"); duration = info.get("duration",0)
    sms = None if (video_id in fileid_cache or video_id in prefetch_ready) else await call.message.answer("⏳ Yuklanmoqda...")
    ok = await send_yt_audio(bot, call.message.chat.id, video_id, title, duration, sms)
    if sms:
        try: await sms.delete()
        except: pass
    if not ok: await call.message.answer("❌ Yuklab bo'lmadi."); return
    add_history(call.from_user.id, title, video_id)

@dp.callback_query(F.data.startswith("lnk_a:"))
async def cb_link_audio(call: types.CallbackQuery):
    h = call.data.split(":")[1]; url = _url_store.get(h)
    if not url: await call.answer("Link topilmadi", show_alert=True); return
    info = link_info.get(h, {}); await call.answer("🎵 Yuklanmoqda...")
    sms = await call.message.answer("⏳ Audio yuklanmoqda...")
    loop = asyncio.get_event_loop()
    try: path = await loop.run_in_executor(None, _dl_link_audio_sync, url, f"lnk_{h}")
    except Exception as e: await sms.edit_text("❌ Audio yuklab bo'lmadi."); return
    await sms.edit_text("📤 Yuborilmoqda...")
    try:
        await bot.send_audio(call.message.chat.id, FSInputFile(str(path), filename=f"{info.get('title','Audio')}.m4a"),
                             title=info.get('title','Audio'), duration=info.get('duration',0), caption=f"🎵 {info.get('title','Audio')}")
    except: await sms.edit_text("❌ Yuborishda xato."); return
    finally:
        try: path.unlink(missing_ok=True)
        except: pass
    await sms.delete()

@dp.callback_query(F.data.startswith("lnk_v:"))
async def cb_link_video(call: types.CallbackQuery):
    h = call.data.split(":")[1]; url = _url_store.get(h)
    if not url: await call.answer("Link topilmadi", show_alert=True); return
    info = link_info.get(h, {}); await call.answer("🎬 Yuklanmoqda...")
    sms = await call.message.answer(f"⏳ Video yuklanmoqda... (max {VIDEO_MAX_MB}MB)")
    loop = asyncio.get_event_loop()
    try: path = await loop.run_in_executor(None, _dl_link_video_sync, url, f"lnk_{h}")
    except ValueError as e: await sms.edit_text(f"❌ {e}"); return
    except: await sms.edit_text("❌ Video yuklab bo'lmadi."); return
    await sms.edit_text("📤 Yuborilmoqda...")
    try:
        await bot.send_video(call.message.chat.id, FSInputFile(str(path), filename=f"{info.get('title','Video')}.mp4"),
                             duration=info.get('duration',0), caption=f"🎬 {info.get('title','Video')}", supports_streaming=True)
    except: await sms.edit_text("❌ Yuborishda xato.")
    finally:
        try: path.unlink(missing_ok=True)
        except: pass
    await sms.delete()

@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(call: types.CallbackQuery):
    if await check_sub(bot, call.from_user.id): await call.message.edit_text("✅ Obuna tasdiqlandi! 🎵")
    else: await call.answer("❌ Hali obuna emassiz!", show_alert=True)

async def _health(request): return web.Response(text="ok")

async def start_health_server():
    app = web.Application()
    app.router.add_get("/", _health); app.router.add_get("/health", _health)
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", HEALTH_PORT).start()
    logger.info("Health server: port %d", HEALTH_PORT)

async def main():
    global BOT_USERNAME
    me = await bot.get_me(); BOT_USERNAME = f"@{me.username}"
    logger.info("Bot ishga tushdi: %s", BOT_USERNAME)
    await asyncio.gather(start_health_server(),
                         dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types()))

if __name__ == "__main__":
    asyncio.run(main())
