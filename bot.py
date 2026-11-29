import os
import re
import time
import logging
import threading
from html import escape
from urllib.parse import urlparse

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

LOCK = threading.RLock()

HOW_TO_URL = "https://t.me/how_to_fast_download"
WHATSAPP_URL = "https://whatsapp.com/channel/0029VbCN6zUFsn0b2goG6r2C"
BRAND = "@My_Cine_Spots_1"

FIXED_URLS = {
    HOW_TO_URL.rstrip("/").lower(),
    WHATSAPP_URL.rstrip("/").lower()
}


# ==============================
# MESSAGE PARSER
# ==============================

def parse_message(text):

    lines = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip()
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
            continue

        if low.startswith(("📅 year", "year")):
            year = line.split(":", 1)[-1].strip()
            continue

        if low.startswith(("🔊 audio", "audio")):
            audio = line.split(":", 1)[-1].strip()
            continue

        if low.startswith(("💿 quality", "quality")):
            quality = line.split(":", 1)[-1].strip()
            continue

        matches = re.findall(
            r"https?://[^\s<>]+",
            line,
            flags=re.I
        )

        for raw_url in matches:

            url = raw_url.rstrip("),].}>\"'")

            if not url:
                continue

            normalized = url.rstrip("/").lower()

            # Fixed footer links are NOT download links
            if normalized in FIXED_URLS:
                continue

            # Validate URL
            try:
                parsed = urlparse(url)

                if parsed.scheme not in ("http", "https"):
                    continue

                if not parsed.netloc:
                    continue

            except Exception:
                continue

            if any(item["url"] == url for item in links):
                continue

            label = line.split(raw_url, 1)[0].strip()
            label = label.strip(" -|🔗👇🏽👇🏻")

            if not label:
                label = f"Download {len(links) + 1}"

            label = re.sub(r"\s+", " ", label).strip()

            links.append({
                "label": label,
                "url": url
            })

    if not title:

        title = next(
            (
                line for line in lines
                if not re.search(r"https?://", line, re.I)
                and not line.startswith("#")
                and not line.startswith("━━━━━━━━")
                and not line.startswith("🔗")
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
        "single_file": single_file
    }


# ==============================
# TMDB POSTER SEARCH
# ==============================

def tmdb_poster(title, year=""):

    if not TMDB_API_KEY:
        return ""

    params = {
        "api_key": TMDB_API_KEY,
        "query": title
    }

    if year:
        params["year"] = year

    try:

        response = requests.get(
            "https://api.themoviedb.org/3/search/movie",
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

    except Exception:
        log.exception("TMDB poster search failed")

    return ""


# ==============================
# POST CAPTION
# ==============================

def post_caption(p):

    parts = [
        f"🎬 <b>Title :</b> {escape(p['title'])}"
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

    parts.append(f"🔥{escape(BRAND)}🔥")

    if p.get("single_file"):
        parts.append("#SingleFile")

    parts.append("#FastDownload ⚡")

    return "\n".join(parts)


# ==============================
# DOWNLOAD BUTTONS
# ==============================

def download_keyboard(p):

    kb = types.InlineKeyboardMarkup(row_width=1)

    # Only genuine download URLs are added here
    for item in p.get("links", []):

        url = item.get("url", "").strip()
        label = item.get("label", "").strip()

        if not url:
            continue

        if url.rstrip("/").lower() in FIXED_URLS:
            continue

        if not label:
            label = "Download"

        if len(label) > 60:
            label = label[:57] + "..."

        kb.add(
            types.InlineKeyboardButton(
                text=label,
                url=url
            )
        )

    # Permanent buttons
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
# PUBLISH TO CHANNEL
# ==============================

def publish_post(p):

    caption = post_caption(p)
    keyboard = download_keyboard(p)

    poster = tmdb_poster(
        p["title"],
        p.get("year", "")
    )

    # Send poster with caption and buttons
    if poster:

        try:

            bot.send_photo(
                CHANNEL_ID,
                poster,
                caption=caption,
                reply_markup=keyboard
            )

            return True

        except Exception:
            log.exception(
                "Poster sending failed; trying text post"
            )

    # If poster is unavailable, send text post
    bot.send_message(
        CHANNEL_ID,
        caption,
        reply_markup=keyboard,
        disable_web_page_preview=True
    )

    return True


# ==============================
# START COMMAND
# ==============================

@bot.message_handler(commands=["start", "help"])
def start(message):

    if message.from_user and message.from_user.id == ADMIN_ID:

        bot.reply_to(
            message,
            "🎬 <b>My Cini Spot Auto Post Bot Ready!</b>\n\n"
            "Group அல்லது Private Chat-ல் Movie Details + Download Links அனுப்புங்கள்.\n\n"
            "Post தானாகவே Channel-ல் Publish ஆகும்."
        )

    else:

        bot.reply_to(
            message,
            "🎬 My Cini Spot Auto Post Bot Ready!"
        )


# ==============================
# POSTS COMMAND
# ==============================

@bot.message_handler(commands=["posts"])
def posts(message):

    if not message.from_user:
        return

    if message.from_user.id != ADMIN_ID:
        bot.reply_to(
            message,
            "❌ Admin மட்டும்."
        )
        return

    bot.reply_to(
        message,
        "✅ Auto Post Mode ON.\n"
        "Pending Approval தேவையில்லை.\n"
        "Post அனுப்பினால் நேரடியாக Channel-ல் Publish ஆகும்."
    )


# ==============================
# AUTO RECEIVE + PUBLISH
# GROUP AND PRIVATE
# ==============================

@bot.message_handler(
    content_types=["text"],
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
    )
)
def receive_post(message):

    try:

        p = parse_message(message.text)

        if not p["links"]:

            bot.reply_to(
                message,
                "❌ உண்மையான Download Link கிடைக்கவில்லை.\n"
                "Movie Details + Download Link அனுப்புங்கள்."
            )

            return

        log.info(
            "Auto post received: %s | User: %s | Chat: %s",
            p["title"],
            message.from_user.id,
            message.chat.id
        )

        with LOCK:
            publish_post(p)

        bot.reply_to(
            message,
            "✅ <b>POST PUBLISHED SUCCESSFULLY!</b>\n\n"
            f"🎬 Title: {escape(p['title'])}\n"
            "📢 உங்கள் Channel-ல் Post செய்யப்பட்டது."
        )

        log.info(
            "Published successfully: %s",
            p["title"]
        )

    except Exception:

        log.exception("Auto publishing failed")

        try:

            bot.reply_to(
                message,
                "❌ Channel-ல் Post செய்ய முடியவில்லை.\n"
                "Bot Channel Admin ஆக உள்ளதா, Post Messages permission உள்ளதா என சரிபார்க்கவும்."
            )

        except Exception:
            log.exception("Could not send error reply")


# ==============================
# FLASK HEALTH CHECK
# ==============================

@app.route("/")
def health():

    return "My Cini Spot Auto Post Bot is running", 200


@app.route("/health")
def health_check():

    return jsonify({
        "status": "ok",
        "mode": "automatic",
        "channel": CHANNEL_ID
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

    threading.Thread(
        target=run_bot,
        daemon=True
    ).start()

    log.info("My Cini Spot Auto Post Bot starting...")

    app.run(
        host="0.0.0.0",
        port=PORT
    )
    
