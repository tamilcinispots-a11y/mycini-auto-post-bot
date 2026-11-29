
import os
import re
import json
import time
import logging
import threading
from html import escape

import requests
import telebot
from telebot import types
from flask import Flask, jsonify

# ==============================
# CONFIGURATION
# ==============================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("MyCiniAutoPostBot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

if not CHANNEL_ID:
    raise RuntimeError("CHANNEL_ID is missing")

if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is missing")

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


# ==============================
# DATA STORAGE
# ==============================

def load_data():
    global pending

    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        pending = data if isinstance(data, list) else []

    except (FileNotFoundError, json.JSONDecodeError):
        pending = []

    log.info("Loaded %s pending posts", len(pending))


def save_data():
    with LOCK:
        temp_file = DATA_FILE + ".tmp"

        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(
                pending,
                f,
                ensure_ascii=False,
                indent=2
            )

        os.replace(temp_file, DATA_FILE)


# ==============================
# ADMIN CHECK
# ==============================

def is_admin(message):
    return (
        message.from_user is not None
        and message.from_user.id == ADMIN_ID
    )


def is_admin_callback(call):
    return (
        call.from_user is not None
        and call.from_user.id == ADMIN_ID
    )


# ==============================
# MESSAGE PARSER
# ==============================

def parse_message(text):
    lines = [
        x.strip()
        for x in (text or "").splitlines()
        if x.strip()
    ]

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
            matches = re.findall(
                r"https?://[^\s<>]+",
                line
            )

            for url in matches:
                url = url.rstrip("),].")

                label = line.split(url)[0].strip(" -|")
                label = re.sub(r"^[#\s]+", "", label)

                links.append({
                    "label": label or f"LINK {len(links) + 1}",
                    "url": url
                })

    if not title:
        title = next(
            (
                x for x in lines
                if not re.search(r"https?://", x)
                and not x.startswith("#")
            ),
            "Untitled Post"
        )

    if not year:
        match = re.search(r"\b(?:19|20)\d{2}\b", title)

        if match:
            year = match.group(0)

    single_file = any(
        re.search(
            r"EP\s*\(\s*\d+\s*[-–]\s*\d+",
            line,
            re.I
        )
        for line in lines
    )

    return {
        "title": title,
        "year": year,
        "audio": audio,
        "quality": quality,
        "links": links,
        "raw": text or "",
        "poster": "",
        "kind": "Movies",
        "single_file": single_file,
        "created": int(time.time())
    }


# ==============================
# TMDB POSTER SEARCH
# ==============================

def tmdb_poster(title, year="", kind="Movies"):

    if not TMDB_API_KEY:
        return ""

    media = "tv" if kind == "Web Series" else "movie"

    params = {
        "api_key": TMDB_API_KEY,
        "query": title
    }

    if year:
        params[
            "first_air_date_year"
            if media == "tv"
            else "year"
        ] = year

    try:
        response = requests.get(
            f"https://api.themoviedb.org/3/search/{media}",
            params=params,
            timeout=15
        )

        response.raise_for_status()

        results = response.json().get("results", [])

        if not results:
            return ""

        poster_path = results[0].get("poster_path")

        if poster_path:
            return (
                "https://image.tmdb.org/t/p/w780"
                + poster_path
            )

        return ""

    except Exception:
        log.exception("TMDB poster search failed")
        return ""


# ==============================
# POST CAPTION
# ==============================

def post_caption(p):

    parts = [
        f"🎬 <b>Title :</b> {escape(p.get('title', ''))}"
    ]

    if p.get("year"):
        parts.append(
            f"📅 <b>Year :</b> {escape(p['year'])}"
        )

    if p.get("audio"):
        parts.append(
            f"🔊 <b>Audio :</b> {escape(p['audio'])}"
        )

    if p.get("quality"):
        parts.append(
            f"💿 <b>Quality :</b> {escape(p['quality'])}"
        )

    parts.append(
        f"🔥{escape(BRAND)}🔥"
    )

    if p.get("single_file"):
        parts.append("#SingleFile")

    parts.append("#FastDownload ⚡")

    return "\n".join(parts)


# ==============================
# DOWNLOAD BUTTONS
# ==============================

def download_keyboard(p):

    kb = types.InlineKeyboardMarkup(row_width=2)

    links = p.get("links", [])

    for i, item in enumerate(links):

        label = item.get("label") or f"LINK {i + 1}"
        label = re.sub(r"\s+", " ", label).strip()

        if len(label) > 30:
            label = label[:27] + "..."

        kb.add(
            types.InlineKeyboardButton(
                label,
                url=item["url"]
            )
        )

    kb.add(
        types.InlineKeyboardButton(
            "🎬 HOW TO DOWNLOAD",
            url=HOW_TO_URL
        )
    )

    kb.add(
        types.InlineKeyboardButton(
            "💗 MORE UPDATES JOIN 💗",
            url=WHATSAPP_URL
        )
    )

    return kb


# ==============================
# POST MANAGER
# ==============================

def manager_text(p, idx):

    return (
        "🎬 <b>MY CINI SPOT – POST MANAGER</b>\n\n"

        f"<b>{escape(p.get('title', 'Untitled'))}</b>\n"

        f"🔊 {escape(p.get('audio') or 'Audio not specified')}\n"

        f"💿 {escape(p.get('quality') or 'Quality not specified')}\n\n"

        f"📂 Pending: {len(pending)}\n"

        f"🗂️ Selected: {idx + 1}/{max(1, len(pending))}\n\n"

        "Preview / Edit / Approve செய்யவும்."
    )


def manager_keyboard():

    kb = types.InlineKeyboardMarkup(row_width=2)

    kb.row(
        types.InlineKeyboardButton(
            "🎬 Movies",
            callback_data="kind:Movies"
        ),
        types.InlineKeyboardButton(
            "📺 Web Series",
            callback_data="kind:Web Series"
        )
    )

    kb.row(
        types.InlineKeyboardButton(
            "⬅️ Previous",
            callback_data="prev"
        ),
        types.InlineKeyboardButton(
            "Next ➡️",
            callback_data="next"
        )
    )

    kb.add(
        types.InlineKeyboardButton(
            "👁️ Preview Post",
            callback_data="preview"
        )
    )

    kb.row(
        types.InlineKeyboardButton(
            "✏️ Edit Post",
            callback_data="edit"
        ),
        types.InlineKeyboardButton(
            "✅ Approve",
            callback_data="approve"
        )
    )

    kb.add(
        types.InlineKeyboardButton(
            "❌ Reject Post",
            callback_data="reject"
        )
    )

    kb.add(
        types.InlineKeyboardButton(
            "🔄 Refresh",
            callback_data="refresh"
        )
    )

    return kb


def send_manager(chat_id, message_id=None):

    global selected_index

    with LOCK:

        if not pending:

            text = (
                "🎬 <b>MY CINI SPOT – POST MANAGER</b>\n\n"
                "Pending Posts இல்லை."
            )

            if message_id:
                bot.edit_message_text(
                    text,
                    chat_id,
                    message_id,
                    reply_markup=None
                )
            else:
                bot.send_message(chat_id, text)

            return

        selected_index %= len(pending)

        p = pending[selected_index]

        text = manager_text(p, selected_index)
        markup = manager_keyboard()

    if message_id:

        bot.edit_message_text(
            text,
            chat_id,
            message_id,
            reply_markup=markup
        )

    else:

        bot.send_message(
            chat_id,
            text,
            reply_markup=markup
        )


# ==============================
# PREVIEW
# ==============================

def send_preview(chat_id, p):

    caption = post_caption(p)
    markup = download_keyboard(p)

    poster = p.get("poster")

    if poster:

        try:
            bot.send_photo(
                chat_id,
                poster,
                caption=caption,
                reply_markup=markup
            )
            return

        except Exception:
            log.exception("Poster preview failed")

    bot.send_message(
        chat_id,
        caption,
        reply_markup=markup
    )


# ==============================
# START COMMAND
# ==============================

@bot.message_handler(commands=["start", "help"])
def start(message):

    if not is_admin(message):
        bot.reply_to(
            message,
            "இந்த Bot-ன் Manager வசதி Admin-க்கு மட்டும்."
        )
        return

    bot.reply_to(
        message,
        "🎬 <b>MyCini Auto Post Bot Ready!</b>\n\n"
        "Group அல்லது Private Chat-ல் Movie Details அனுப்பலாம்.\n\n"
        "/posts - Post Manager திறக்க"
    )


# ==============================
# POSTS COMMAND
# ==============================

@bot.message_handler(commands=["posts"])
def posts(message):

    if not is_admin(message):
        bot.reply_to(
            message,
            "❌ Admin மட்டும் Post Manager பயன்படுத்தலாம்."
        )
        return

    send_manager(message.chat.id)


# ==============================
# RECEIVE POSTS
# GROUP + PRIVATE
# ANY USER
# ==============================

@bot.message_handler(
    func=lambda m: (
        m.from_user is not None
        and not m.from_user.is_bot
        and m.chat.type in (
            "private",
            "group",
            "supergroup"
        )
        and bool(m.text)
        and not m.text.startswith("/")
        and m.from_user.id not in user_states
    )
)
def receive_post(message):

    try:

        p = parse_message(message.text)

        if not p["links"]:

            bot.reply_to(
                message,
                "❌ Download Link கிடைக்கவில்லை.\n"
                "Movie Details மற்றும் Download Link சேர்த்து அனுப்புங்கள்."
            )

            return

        p["source_chat"] = message.chat.id
        p["source_message"] = message.message_id
        p["sender_id"] = message.from_user.id

        p["poster"] = tmdb_poster(
            p["title"],
            p["year"],
            p["kind"]
        )

        with LOCK:

            pending.append(p)
            save_data()

        bot.reply_to(
            message,
            "✅ <b>POST ADDED SUCCESSFULLY!</b>\n\n"
            f"🎬 Title: {escape(p['title'])}\n"
            "📂 Status: Pending Approval\n\n"
            "Admin /posts மூலம் Preview செய்யலாம்."
        )

        log.info(
            "New pending post: %s from user %s",
            p["title"],
            message.from_user.id
        )

    except Exception:

        log.exception("Receive post failed")

        bot.reply_to(
            message,
            "❌ Post சேர்க்கும்போது பிழை ஏற்பட்டது."
        )


# ==============================
# EDIT POST DETAILS
# ==============================

@bot.message_handler(
    func=lambda m: (
        m.from_user is not None
        and m.from_user.id == ADMIN_ID
        and m.from_user.id in user_states
    ),
    content_types=["text"]
)
def edit_details(message):

    state = user_states.pop(
        message.from_user.id,
        None
    )

    if not state or not pending:
        return

    _, idx = state

    p = parse_message(message.text)

    if not p["links"]:

        bot.reply_to(
            message,
            "❌ Download Link அவசியம். மீண்டும் அனுப்புங்கள்."
        )

        user_states[message.from_user.id] = state
        return

    with LOCK:

        if idx < len(pending):

            old = pending[idx]

            p["kind"] = old.get("kind", "Movies")

            p["poster"] = tmdb_poster(
                p["title"],
                p["year"],
                p["kind"]
            )

            pending[idx] = p

            save_data()

    bot.reply_to(
        message,
        "✅ Post Details Update செய்யப்பட்டது.\n"
        "/posts மூலம் Preview பார்க்கவும்."
    )


# ==============================
# CALLBACK BUTTONS
# ==============================

@bot.callback_query_handler(func=lambda c: True)
def callbacks(call):

    global selected_index

    if not is_admin_callback(call):

        bot.answer_callback_query(
            call.id,
            "Admin மட்டும் பயன்படுத்தலாம்."
        )

        return

    data = call.data

    try:

        with LOCK:

            if data == "refresh":
                pass

            elif data == "prev" and pending:

                selected_index = (
                    selected_index - 1
                ) % len(pending)

            elif data == "next" and pending:

                selected_index = (
                    selected_index + 1
                ) % len(pending)

            elif data.startswith("kind:") and pending:

                pending[selected_index]["kind"] = (
                    data.split(":", 1)[1]
                )

                p = pending[selected_index]

                p["poster"] = tmdb_poster(
                    p["title"],
                    p.get("year", ""),
                    p["kind"]
                )

                save_data()

            elif data == "preview" and pending:

                p = dict(pending[selected_index])

                bot.answer_callback_query(
                    call.id,
                    "Preview அனுப்பப்படுகிறது"
                )

                send_preview(
                    call.message.chat.id,
                    p
                )

                return

            elif data == "edit" and pending:

                user_states[call.from_user.id] = (
                    "edit",
                    selected_index
                )

                bot.answer_callback_query(
                    call.id,
                    "Edit Details அனுப்புங்கள்"
                )

                bot.send_message(
                    call.message.chat.id,
                    "✏️ புதிய முழு Post Details-ஐ ஒரே Message-ஆக அனுப்புங்கள்.\n\n"
                    "Title, Year, Audio, Quality, Download Link"
                )

                return

            elif data == "approve" and pending:

                p = dict(pending[selected_index])

                caption = post_caption(p)
                markup = download_keyboard(p)

                if p.get("poster"):

                    bot.send_photo(
                        CHANNEL_ID,
                        p["poster"],
                        caption=caption,
                        reply_markup=markup
                    )

                else:

                    bot.send_message(
                        CHANNEL_ID,
                        caption,
                        reply_markup=markup
                    )

                pending.pop(selected_index)

                if selected_index >= len(pending):
                    selected_index = max(
                        0,
                        len(pending) - 1
                    )

                save_data()

                bot.answer_callback_query(
                    call.id,
                    "Channel-ல் Post செய்யப்பட்டது ✅"
                )

            elif data == "reject" and pending:

                pending.pop(selected_index)

                if selected_index >= len(pending):
                    selected_index = max(
                        0,
                        len(pending) - 1
                    )

                save_data()

                bot.answer_callback_query(
                    call.id,
                    "Post Reject செய்யப்பட்டது"
                )

            else:

                bot.answer_callback_query(
                    call.id,
                    "Pending Post இல்லை."
                )

                return

        send_manager(
            call.message.chat.id,
            call.message.message_id
        )

        bot.answer_callback_query(call.id)

    except Exception:

        log.exception("Callback error")

        try:
            bot.answer_callback_query(
                call.id,
                "Error ஏற்பட்டது. மீண்டும் முயற்சி செய்யுங்கள்.",
                show_alert=True
            )
        except Exception:
            pass


# ==============================
# FLASK HEALTH CHECK
# ==============================

@app.route("/")
def health():

    return "MyCini Auto Post Bot is running", 200


@app.route("/health")
def health_check():

    return jsonify({
        "status": "ok",
        "pending": len(pending)
    }), 200


# ==============================
# TELEGRAM POLLING
# ==============================

def run_bot():

    while True:

        try:

            log.info("Starting Telegram polling...")

            bot.infinity_polling(
                timeout=30,
                long_polling_timeout=30,
                skip_pending=True
            )

        except Exception:

            log.exception("Telegram polling error")

            time.sleep(5)


# ==============================
# MAIN
# ==============================

if __name__ == "__main__":

    load_data()

    threading.Thread(
        target=run_bot,
        daemon=True
    ).start()

    log.info("MyCini Auto Post Bot starting...")

    app.run(
        host="0.0.0.0",
        port=PORT
    )
    
