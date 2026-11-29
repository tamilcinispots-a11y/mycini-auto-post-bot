import os
import re
import json
import time
import logging
import threading
from html import escape
from urllib.parse import urlparse

import requests
import telebot
from telebot import types
from flask import Flask

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("MyCiniAutoPostBot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN:
    raise RuntimeError("Set BOT_TOKEN in Render Environment Variables")
if not CHANNEL_ID:
    raise RuntimeError("Set CHANNEL_ID in Render Environment Variables")
if not ADMIN_ID:
    raise RuntimeError("Set ADMIN_ID in Render Environment Variables")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)
DATA_FILE = "pending_posts.json"
LOCK = threading.RLock()
pending = []
selected_index = 0
user_states = {}

HOW_TO_URL = "https://t.me/how_to_fast_download"
WHATSAPP_URL = "https://whatsapp.com/channel/0029VbCN6zUFsn0b2goG6r2C"
BRAND = "@My_Cine_Spots_1"

def load_data():
    global pending
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            pending = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pending = []

def save_data():
    with LOCK:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(pending, f, ensure_ascii=False, indent=2)

def is_admin(message):
    return message.from_user and message.from_user.id == ADMIN_ID

def parse_message(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    title = ""
    year = ""
    audio = ""
    quality = ""
    links = []
    for line in lines:
        low = line.lower()
        if low.startswith(("🎬 title", "title")):
            title = line.split(":", 1)[-1].strip()
        elif low.startswith(("📅 year", "year")):
            year = line.split(":", 1)[-1].strip()
        elif low.startswith(("🔊 audio", "audio")):
            audio = line.split(":", 1)[-1].strip()
        elif low.startswith(("💿 quality", "quality")):
            quality = line.split(":", 1)[-1].strip()
        else:
            m = re.search(r"(https?://\S+)", line)
            if m:
                url = m.group(1).rstrip("),]")
                label = line[:m.start()].strip(" -|")
                label = re.sub(r"^[#\s]+", "", label)
                links.append({"label": label or f"LINK {len(links)+1}", "url": url})
    if not title:
        title = next((x for x in lines if not re.search(r"https?://", x) and not x.startswith("#")), "Untitled Post")
    if not year:
        y = re.search(r"\b(19|20)\d{2}\b", title)
        year = y.group(0) if y else ""
    single_file = any("EP(" in x.upper() and re.search(r"EP\(\s*\d+\s*[-–]\s*\d+", x, re.I) for x in lines)
    return {
        "title": title, "year": year, "audio": audio, "quality": quality,
        "links": links, "raw": text or "", "poster": "", "kind": "Movies",
        "single_file": single_file, "created": int(time.time())
    }

def tmdb_poster(title, year="", kind="Movies"):
    if not TMDB_API_KEY:
        return ""
    media = "tv" if kind == "Web Series" else "movie"
    params = {"api_key": TMDB_API_KEY, "query": title}
    if year:
        params["first_air_date_year" if media == "tv" else "year"] = year
    try:
        r = requests.get(f"https://api.themoviedb.org/3/search/{media}", params=params, timeout=12)
        r.raise_for_status()
        results = r.json().get("results", [])
        if not results:
            return ""
        path = results[0].get("poster_path")
        return f"https://image.tmdb.org/t/p/w780{path}" if path else ""
    except Exception:
        log.exception("TMDB search failed")
        return ""

def post_caption(p):
    parts = [f"🎬 <b>Title :</b> {escape(p.get('title',''))}"]
    if p.get("year"): parts.append(f"📅 <b>Year :</b> {escape(p['year'])}")
    if p.get("audio"): parts.append(f"🔊 <b>Audio :</b> {escape(p['audio'])}")
    if p.get("quality"): parts.append(f"💿 <b>Quality :</b> {escape(p['quality'])}")
    parts.append(f"🔥{escape(BRAND)}🔥")
    if p.get("single_file"): parts.append("#SingleFile")
    parts.append("#FastDownload ⚡")
    return "\n".join(parts)

def download_keyboard(p):
    kb = types.InlineKeyboardMarkup(row_width=3)
    links = p.get("links", [])
    for i, item in enumerate(links):
        label = item.get("label") or f"LINK {i+1}"
        label = re.sub(r"\s+", " ", label).strip()
        if len(label) > 30: label = label[:27] + "..."
        kb.add(types.InlineKeyboardButton(label, url=item["url"]))
    kb.add(types.InlineKeyboardButton("🎬 HOW TO DOWNLOAD", url=HOW_TO_URL))
    kb.add(types.InlineKeyboardButton("💗 MORE UPDATES JOIN 💗", url=WHATSAPP_URL))
    return kb

def manager_text(p, idx):
    return (
        "🎬 <b>MY CINI SPOT – POST MANAGER</b>\n\n"
        f"<b>{escape(p.get('title','Untitled'))}</b>\n"
        f"🔊 {escape(p.get('audio') or 'Audio not specified')} | "
        f"💿 {escape(p.get('quality') or 'Quality not specified')}\n\n"
        f"📂 Pending: {len(pending)}\n"
        f"🗂️ Selected: {idx+1}/{max(1,len(pending))}\n\n"
        "Button அழுத்தி Preview / Edit / Approve செய்யவும்."
    )

def manager_keyboard(idx):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("🎬 Movies", callback_data="kind:Movies"),
           types.InlineKeyboardButton("📺 Web Series", callback_data="kind:Web Series"))
    kb.row(types.InlineKeyboardButton("⬅️ Previous", callback_data="prev"),
           types.InlineKeyboardButton("Next ➡️", callback_data="next"))
    kb.add(types.InlineKeyboardButton("👁️ Preview Post", callback_data="preview"))
    kb.row(types.InlineKeyboardButton("✏️ Edit Post", callback_data="edit"),
           types.InlineKeyboardButton("✅ Approve", callback_data="approve"))
    kb.add(types.InlineKeyboardButton("❌ Reject Post", callback_data="reject"))
    kb.add(types.InlineKeyboardButton("🔄 Refresh", callback_data="refresh"))
    return kb

def send_manager(chat_id, message_id=None):
    global selected_index
    with LOCK:
        if not pending:
            text = "🎬 <b>MY CINI SPOT – POST MANAGER</b>\n\nPending Posts இல்லை."
            if message_id:
                bot.edit_message_text(text, chat_id, message_id)
            else:
                bot.send_message(chat_id, text)
            return
        selected_index %= len(pending)
        p = pending[selected_index]
        text = manager_text(p, selected_index)
        markup = manager_keyboard(selected_index)
    if message_id:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
    else:
        bot.send_message(chat_id, text, reply_markup=markup)

def send_preview(chat_id, p):
    caption = post_caption(p)
    markup = download_keyboard(p)
    poster = p.get("poster")
    if poster:
        try:
            bot.send_photo(chat_id, poster, caption=caption, reply_markup=markup)
            return
        except Exception:
            log.exception("Poster preview failed; sending text preview")
    bot.send_message(chat_id, caption + "\n\n" + ("🔗 Download buttons கீழே இருக்கும்." if p.get("links") else "Download links இல்லை."), reply_markup=markup)

@bot.message_handler(commands=["start", "help"])
def start(message):
    if not is_admin(message):
        return
    bot.reply_to(message, "MyCini Auto Post Bot ready.\nGroup-ல் Movie / Web Series details அனுப்புங்கள்.\n/posts மூலம் Pending Posts Manager திறக்கலாம்.")

@bot.message_handler(commands=["posts"])
def posts(message):
    if not is_admin(message):
        return
    send_manager(message.chat.id)

@bot.message_handler(func=lambda m: bool(m.text) and not m.text.startswith("/") and m.chat.type in ("group", "supergroup") and not (m.from_user and m.from_user.id in user_states))
def receive_post(message):
    if not is_admin(message):
        return
    p = parse_message(message.text)
    p["source_chat"] = message.chat.id
    p["source_message"] = message.message_id
    p["poster"] = tmdb_poster(p["title"], p["year"], p["kind"])
    with LOCK:
        pending.append(p)
        save_data()
    bot.reply_to(message, f"✅ Post Pending-ல் சேர்க்கப்பட்டது: <b>{escape(p['title'])}</b>\n/posts மூலம் தேர்வு செய்யுங்கள்.")

@bot.callback_query_handler(func=lambda c: True)
def callbacks(call):
    global selected_index
    if not call.from_user or call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "Admin மட்டும் பயன்படுத்தலாம்.")
        return
    data = call.data
    with LOCK:
        if data == "refresh":
            pass
        elif data == "prev" and pending:
            selected_index = (selected_index - 1) % len(pending)
        elif data == "next" and pending:
            selected_index = (selected_index + 1) % len(pending)
        elif data.startswith("kind:") and pending:
            pending[selected_index]["kind"] = data.split(":",1)[1]
            pending[selected_index]["poster"] = tmdb_poster(
                pending[selected_index]["title"], pending[selected_index].get("year",""),
                pending[selected_index]["kind"])
            save_data()
        elif data == "preview" and pending:
            p = dict(pending[selected_index])
            bot.answer_callback_query(call.id, "Preview அனுப்பப்படுகிறது")
            send_preview(call.message.chat.id, p)
            return
        elif data == "edit" and pending:
            user_states[call.from_user.id] = ("edit", selected_index)
            bot.answer_callback_query(call.id, "புதிய Title / Year / Audio / Quality / Link விவரங்களை ஒரே message-ஆக அனுப்புங்கள்.")
            bot.send_message(call.message.chat.id, "✏️ புதிய முழு Post details-ஐ ஒரே message-ஆக அனுப்புங்கள்.")
            return
        elif data == "approve" and pending:
            p = dict(pending[selected_index])
            try:
                caption = post_caption(p)
                markup = download_keyboard(p)
                if p.get("poster"):
                    bot.send_photo(CHANNEL_ID, p["poster"], caption=caption, reply_markup=markup)
                else:
                    bot.send_message(CHANNEL_ID, caption, reply_markup=markup)
                pending.pop(selected_index)
                if selected_index >= len(pending): selected_index = max(0, len(pending)-1)
                save_data()
                bot.answer_callback_query(call.id, "Channel-ல் Post செய்யப்பட்டது ✅")
            except Exception as e:
                log.exception("Publish failed")
                bot.answer_callback_query(call.id, "Post செய்ய முடியவில்லை. Bot-க்கு Channel Admin permission உள்ளதா பார்க்கவும்.", show_alert=True)
                return
        elif data == "reject" and pending:
            pending.pop(selected_index)
            if selected_index >= len(pending): selected_index = max(0, len(pending)-1)
            save_data()
            bot.answer_callback_query(call.id, "Post Reject செய்யப்பட்டது")
        else:
            bot.answer_callback_query(call.id, "Pending Post இல்லை.")
            return
    try:
        send_manager(call.message.chat.id, call.message.message_id)
    except Exception:
        send_manager(call.message.chat.id)
    bot.answer_callback_query(call.id)

@bot.message_handler(func=lambda m: m.from_user and m.from_user.id == ADMIN_ID and m.from_user.id in user_states, content_types=["text"])
def edit_details(message):
    state = user_states.pop(message.from_user.id, None)
    if not state or not pending:
        return
    _, idx = state
    p = parse_message(message.text)
    with LOCK:
        if idx < len(pending):
            p["kind"] = pending[idx].get("kind", "Movies")
            p["poster"] = tmdb_poster(p["title"], p["year"], p["kind"])
            pending[idx] = p
            save_data()
            bot.reply_to(message, "✅ Post details update செய்யப்பட்டது. /posts மூலம் Preview பார்க்கலாம்.")

@app.route("/")
def health():
    return "MyCini Auto Post Bot is running", 200

@app.route("/health")
def health_check():
    return {"status": "ok", "pending": len(pending)}, 200

def run_bot():
    while True:
        try:
            bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=True)
        except Exception:
            log.exception("Polling error")
            time.sleep(5)

if __name__ == "__main__":
    load_data()
    threading.Thread(target=run_bot, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT)
