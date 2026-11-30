import os
import re
import json
import time
import html
import logging
import threading
import unicodedata
from io import BytesIO
from urllib.parse import urlparse, quote, unquote

import requests
from bs4 import BeautifulSoup
import telebot
from telebot import types
from flask import Flask, jsonify

# =========================================================
# My Cini Spot - Preview / Edit / Approve Auto Post Bot
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("MyCiniSpot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
CHANNEL_IDS = [x.strip() for x in os.getenv("CHANNEL_IDS", "").split(",") if x.strip()]
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
PORT = int(os.getenv("PORT", "10000"))
DATA_FILE = "pending_posts.json"
CONFIG_FILE = "bot_config.json"
POSTER_DIR = "posters"
os.makedirs(POSTER_DIR, exist_ok=True)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is missing")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)
LOCK = threading.RLock()

HOW_TO_URL = os.getenv("HOW_TO_URL", "").strip()  # Render Environment Variable
WHATSAPP_URL = ""  # Extracted separately from each submitted post
TARGETS = list(dict.fromkeys(CHANNEL_IDS + ([CHANNEL_ID] if CHANNEL_ID else [])))
STICKER_FILE_ID = ""
WAITING_STICKER_ADMINS = set()
BRAND = "@My_Cine_Spots_1"
FIXED_URLS = set()

# JSON fallback storage. Render Free filesystem is ephemeral across redeploys/replacements.
PENDING = {}
PUBLISHED = {}
USER_DRAFT = {}
TMDB_CACHE = {}
IMAGE_CACHE = {}


def save_config():
    try:
        with open(CONFIG_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"targets": TARGETS, "sticker_file_id": STICKER_FILE_ID}, f, ensure_ascii=False, indent=2)
        os.replace(CONFIG_FILE + ".tmp", CONFIG_FILE)
    except Exception:
        log.exception("Could not save bot config")


def load_config():
    global TARGETS, STICKER_FILE_ID
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        TARGETS = list(dict.fromkeys((cfg.get("targets") or []) + TARGETS))
        STICKER_FILE_ID = cfg.get("sticker_file_id", "")
    except FileNotFoundError:
        pass
    except Exception:
        log.exception("Could not load bot config")


def is_admin_user(user):
    return bool(user and user.id == ADMIN_ID)


def save_pending():
    try:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pending": PENDING, "published": PUBLISHED}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_FILE)
    except Exception:
        log.exception("Could not save pending posts")


def load_pending():
    global PENDING, PUBLISHED
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and ("pending" in data or "published" in data):
            PENDING = data.get("pending", {}) if isinstance(data.get("pending", {}), dict) else {}
            PUBLISHED = data.get("published", {}) if isinstance(data.get("published", {}), dict) else {}
        elif isinstance(data, dict):  # Backward compatibility with older bot.json format
            PENDING = data
            PUBLISHED = {}
    except FileNotFoundError:
        PENDING, PUBLISHED = {}, {}
    except Exception:
        log.exception("Could not load post database")
        PENDING, PUBLISHED = {}, {}


def esc(value):
    return html.escape(str(value or ""), quote=False)


def valid_http_url(url):
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def parse_message(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    p = {
        "title": "", "year": "", "audio": "", "quality": "",
        "links": [], "how_to_url": "", "whatsapp_url": "", "kind": "movie", "single_file": False,
        "poster": "", "tmdb_id": None, "tmdb_title": ""
    }

    section = "download"
    for line in lines:
        low = line.lower()
        # Normalize decorative Unicode bold/italic alphabets so headings such as
        # 𝐇𝐎𝐖 𝐓𝐎 𝐃𝐎𝐖𝐍𝐋𝐎𝐀𝐃 are recognized as ordinary text.
        normalized = unicodedata.normalize("NFKD", line).encode("ascii", "ignore").decode("ascii").lower()
        if re.search(r"HOW\s*TO\s*DOWNLOAD|DOWNLOAD\s*GUIDE", normalized):
            section = "guide"
        if "#fastdownload" in normalized:
            section = "download"
        if low.startswith(("🎬 title", "title")):
            p["title"] = line.split(":", 1)[-1].strip()
            continue
        if low.startswith(("📅 year", "year")):
            p["year"] = line.split(":", 1)[-1].strip()
            continue
        if low.startswith(("🔊 audio", "audio")):
            p["audio"] = line.split(":", 1)[-1].strip()
            continue
        if low.startswith(("💿 quality", "quality")):
            p["quality"] = line.split(":", 1)[-1].strip()
            continue

        if re.search(r"#webseries|#web_series|web\s*series|#tvseries", low):
            p["kind"] = "tv"
        if re.search(r"#single_file|#singlefile", low):
            p["single_file"] = True

        for raw in re.findall(r"https?://[^\s<>]+", line, flags=re.I):
            url = raw.rstrip("),].}>\"'")
            if not valid_http_url(url):
                continue
            # These links are separate post metadata, never download buttons.
            if section == "guide" or re.search(r"HOW\s*TO\s*DOWNLOAD|DOWNLOAD\s*GUIDE", normalized):
                p["how_to_url"] = url
                continue
            if "whatsapp.com/" in url.lower() or "chat.whatsapp.com/" in url.lower():
                p["whatsapp_url"] = url
                continue
            if any(x["url"] == url for x in p["links"]):
                continue
            label = line.split(raw, 1)[0].strip()
            label = label.strip(" -|🔗👇🏽👇🏻")
            label = re.sub(r"\s+", " ", label).strip()
            if not label:
                # Infer a useful label from the URL/path when the source has no name.
                path_name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
                quality_match = re.search(r"(?i)(2160p|1080p|720p|480p|4k)", path_name)
                label = quality_match.group(1).upper() if quality_match else f"Download {len(p['links']) + 1}"
            p["links"].append({"label": label[:60], "url": url})

    if not p["title"]:
        for line in lines:
            if (not re.search(r"https?://", line, re.I)
                and not line.startswith("#")
                and not line.startswith("━━━━━━━━")
                and not line.startswith("🔗")
                and not line.startswith(("📅", "🔊", "💿"))):
                p["title"] = line
                break
    if not p["title"]:
        p["title"] = "Untitled"

    if not p["year"]:
        m = re.search(r"\b(?:19|20)\d{2}\b", p["title"])
        if m:
            p["year"] = m.group(0)

    # Episode/season notation is a useful TV-series hint.
    if re.search(r"\bS\d{1,2}(?:\s*E\d{1,3})?\b|\bSeason\s+\d+\b|\bEpisode\s+\d+\b", p["title"], re.I):
        p["kind"] = "tv"

    # Episode range / single-file marker. Season/episode titles are series posts too.
    if re.search(r"EP\s*\(\s*\d+\s*[-–]\s*\d+", text or "", re.I):
        p["single_file"] = True
    if p["kind"] == "tv":
        p["single_file"] = True
    if not p["how_to_url"] and valid_http_url(HOW_TO_URL):
        p["how_to_url"] = HOW_TO_URL

    return p


def duplicate_post_exists(post):
    title = re.sub(r"\W+", " ", clean_search_title(post.get("title", ""))).strip().casefold()
    year = str(post.get("year", "")).strip()
    if not title:
        return False
    for record in list(PENDING.values()) + [x.get("post", {}) for x in PUBLISHED.values()]:
        other = re.sub(r"\W+", " ", clean_search_title(record.get("title", ""))).strip().casefold()
        if title == other and (not year or not record.get("year") or year == str(record.get("year"))):
            return True
    return False


def clean_search_title(title):
    # TMDB search uses only the title text before the first opening parenthesis.
    # Example: "Mission Impossible III (2006) Tamil 1080p" -> "Mission Impossible III".
    title = str(title or "").split("(", 1)[0].strip()
    title = re.sub(r"\s+S\d{1,2}\s*E\d{1,3}.*$", "", title, flags=re.I)
    title = re.sub(r"\s+Season\s+\d+.*$", "", title, flags=re.I)
    title = re.sub(r"\s+Episode\s+\d+.*$", "", title, flags=re.I)
    return title.strip()


def tmdb_search(query, kind, page=1):
    if not TMDB_API_KEY:
        return [], 0
    media = "tv" if kind == "tv" else "movie"
    params = {"api_key": TMDB_API_KEY, "query": query, "page": page}
    try:
        r = requests.get(
            f"https://api.themoviedb.org/3/search/{media}",
            params=params, timeout=15
        )
        r.raise_for_status()
        data = r.json()
        results = []
        for item in data.get("results", []):
            name = item.get("name") if media == "tv" else item.get("title")
            date = item.get("first_air_date") if media == "tv" else item.get("release_date")
            results.append({
                "id": item.get("id"),
                "title": name or query,
                "year": (date or "")[:4],
                "poster": ("https://image.tmdb.org/t/p/w780" + item["poster_path"])
                          if item.get("poster_path") else "",
                "overview": item.get("overview", "")
            })
        return results, int(data.get("total_pages", 0))
    except Exception:
        log.exception("TMDB search failed")
        return [], 0


# Legal OTT metadata sources only. These pages provide release/platform information,
# not movie files or download mirrors.
OTT_SOURCES = [
    ("Cinebuds", "https://cinebuds.com/tamil-movies-digital-release-dates/"),
    ("TamilURL", "https://tamilurl.com/tamil-ott-releases/"),
    ("Tamil OTT Guide", "https://tamil.jagccontent.com/ott"),
    ("SearchOTT", "https://searchott.com/ott-releases-this-week/tamil"),
]


def ott_search(title):
    """Find matching Tamil OTT metadata in public release-list pages.

    This is best-effort on-demand scraping: sites may change markup or block
    automated requests. Results always link back to the source page.
    """
    query = re.sub(r"\s+", " ", clean_search_title(title)).strip().casefold()
    if not query:
        return []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MyCiniSpotBot/1.0; +https://t.me/My_Cine_Spots_1)"}
    found = []
    for source, url in OTT_SOURCES:
        try:
            response = requests.get(url, headers=headers, timeout=12)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            matches = []
            # Prefer a table row/list item/article so platform/date context stays attached.
            for node in soup.find_all(["tr", "li", "article"]):
                text = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
                if query in text.casefold() and len(text) <= 900:
                    if text not in matches:
                        matches.append(text)
            # Fallback for pages whose rows are rendered as divs.
            if not matches:
                for node in soup.find_all(["div", "p"]):
                    text = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
                    if query in text.casefold() and 15 <= len(text) <= 500:
                        if text not in matches:
                            matches.append(text)
                        if len(matches) >= 3:
                            break
            for item in matches[:3]:
                found.append({"source": source, "text": item[:700], "url": url})
        except Exception as exc:
            log.warning("OTT source %s unavailable: %s", source, exc)
    return found


def free_image_search(query, limit=None):
    """Search images without a paid API key (DuckDuckGo Images endpoint)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": "https://duckduckgo.com/"
    }
    try:
        home = requests.get(
            "https://duckduckgo.com/",
            params={"q": query, "iax": "images", "ia": "images"},
            headers=headers, timeout=15
        )
        home.raise_for_status()
        # DuckDuckGo exposes vqd in quoted or unquoted form.
        # The previous regex had an over-escaped backreference and could miss valid tokens.
        match = re.search(r"""vqd\s*=\s*[\"']([^\"']+)[\"']""", home.text)
        if not match:
            match = re.search(r"""vqd\s*=\s*([0-9A-Za-z-]+)""", home.text)
        if not match:
            match = re.search(r"""[\"']vqd[\"']\s*:\s*[\"']([^\"']+)[\"']""", home.text)
        if not match:
            log.warning("Free image search: DDG token not found; response may be rate-limited or changed")
            return []
        vqd = match.group(1)
        response = requests.get(
            "https://duckduckgo.com/i.js",
            params={"l": "us-en", "o": "json", "q": query, "vqd": vqd, "f": ",,,", "p": "1"},
            headers=headers, timeout=20
        )
        response.raise_for_status()
        data = response.json()
        results, seen = [], set()
        for item in data.get("results", []):
            image_url = item.get("image") or item.get("thumbnail")
            if not image_url or not valid_http_url(image_url) or image_url in seen:
                continue
            seen.add(image_url)
            results.append({
                "image": image_url,
                "title": (item.get("title") or item.get("source") or "Poster")[:70],
                "source": (item.get("source") or "Image search")[:50]
            })
            if limit is not None and len(results) >= limit:
                break
        return results
    except Exception:
        log.exception("Free image search failed")
        return []


def download_image_as_file_id(image_url, chat_id):
    """Download chosen image and upload to Telegram; return durable Telegram file_id."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MyCiniSpotBot/1.0)"}
    r = requests.get(image_url, headers=headers, timeout=20, stream=True)
    r.raise_for_status()
    content_type = (r.headers.get("Content-Type") or "").lower()
    if not content_type.startswith("image/"):
        raise ValueError("Search result is not an image")
    content = r.content
    if not content or len(content) > 9 * 1024 * 1024:
        raise ValueError("Image is empty or too large")
    photo = bot.send_photo(chat_id, BytesIO(content), caption="✅ Poster image selected")
    return photo.photo[-1].file_id


def tmdb_poster_options(tmdb_id, kind, limit=None):
    """Return every poster image URL returned by TMDB for this title."""
    if not TMDB_API_KEY or not tmdb_id:
        return []
    media = "tv" if kind == "tv" else "movie"
    try:
        r = requests.get(
            f"https://api.themoviedb.org/3/{media}/{tmdb_id}/images",
            params={"api_key": TMDB_API_KEY, "include_image_language": "en,null"},
            timeout=20
        )
        r.raise_for_status()
        data = r.json()
        paths = [x.get("file_path") for x in data.get("posters", []) if x.get("file_path")]
        seen, urls = set(), []
        for path in paths:
            if path in seen:
                continue
            seen.add(path)
            urls.append("https://image.tmdb.org/t/p/w780" + path)
            if limit is not None and len(urls) >= limit:
                break
        return urls
    except Exception:
        log.exception("TMDB poster images failed")
        return []


def collect_poster_selector_options(post):
    """Combine all TMDB posters and all image-search results into one selector."""
    title = clean_search_title(post.get("title", ""))
    query = (title + " movie poster").strip()
    combined, seen = [], set()

    tmdb_id = post.get("tmdb_id")
    if tmdb_id:
        for url in tmdb_poster_options(tmdb_id, post.get("kind", "movie")):
            if valid_http_url(url) and url not in seen:
                seen.add(url)
                combined.append({"image": url, "source": "TMDB", "title": "TMDB Poster"})

    # free_image_search returns every result supplied by its image-search provider.
    for item in free_image_search(query, None):
        url = item.get("image", "")
        if valid_http_url(url) and url not in seen:
            seen.add(url)
            combined.append({
                "image": url,
                "source": item.get("source") or "Web Image Search",
                "title": item.get("title") or "Web Poster"
            })

    return combined


def poster_selector_keyboard(pid, index, total):
    kb = types.InlineKeyboardMarkup(row_width=2)
    nav = []
    if total > 1:
        nav.append(types.InlineKeyboardButton("⬅️ Previous", callback_data=f"posternav:{pid}:prev"))
        nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"posternav:{pid}:next"))
    if nav:
        kb.row(*nav)
    kb.row(types.InlineKeyboardButton("✅ Confirm Poster", callback_data=f"posterconfirm:{pid}"))
    kb.row(types.InlineKeyboardButton("✖️ Cancel", callback_data=f"postercancel:{pid}"))
    return kb


def tmdb_detail(tmdb_id, kind):
    if not TMDB_API_KEY or not tmdb_id:
        return {}
    media = "tv" if kind == "tv" else "movie"
    try:
        r = requests.get(
            f"https://api.themoviedb.org/3/{media}/{tmdb_id}",
            params={"api_key": TMDB_API_KEY}, timeout=15
        )
        r.raise_for_status()
        d = r.json()
        poster = d.get("poster_path")
        date = d.get("first_air_date") if media == "tv" else d.get("release_date")
        return {
            "poster": "https://image.tmdb.org/t/p/w780" + poster if poster else "",
            "backdrop": ("https://image.tmdb.org/t/p/w1280" + d["backdrop_path"])
                         if d.get("backdrop_path") else "",
            "title": d.get("name") if media == "tv" else d.get("title"),
            "year": (date or "")[:4]
        }
    except Exception:
        log.exception("TMDB detail failed")
        return {}


def caption(p):
    """Premium caption: footer sits directly below Quality, never at the bottom."""
    title = esc(p.get("title"))
    year = esc(p.get("year"))
    audio = esc(p.get("audio"))
    quality = esc(p.get("quality"))

    lines = [f"🎬 <b>TITLE : {title}</b>"]
    if year:
        lines.append(f"📅 <b>YEAR : {year}</b>")
    if audio:
        lines.append(f"🔊 <b>AUDIO : {audio}</b>")
    if quality:
        lines.append(f"💿 <b>QUALITY : {quality}</b>")

    lines.extend([
        "━━━━━━━━━━━━━━",
        "ᴜᴩʟᴏᴀᴅᴇᴅ ʙʏ @My_Cine_Spots_1",
        "ᴅɪʀᴇᴄᴛ ғɪʟᴇs • ᴏɴʟɪɴᴇ • ꜰᴀsᴛ ᴅᴏᴡɴʟᴏᴀᴅ",
        "🏮 sʜᴀʀᴇ ᴡɪᴛʜ ғʀɪᴇɴᴅs...",
        "━━━━━━━━━━━━━━",
        "<b>#FastDownload ⚡</b>"
    ])
    return "\n".join(lines)


def download_keyboard(p):
    # Telegram supports two buttons per row; custom button background colors
    # are not supported by the Bot API.
    kb = types.InlineKeyboardMarkup(row_width=2)
    buttons = []
    is_series = p.get("kind") == "tv"

    for i, item in enumerate(p.get("links", [])):
        label = (item.get("label") or f"Download {i+1}").strip()
        if not label.startswith(("📥", "⬇️", "🎬")):
            label = f"📥 {label}"
        if is_series and "#single_file" not in label.lower():
            label = f"{label} [ #single_file ]"
        buttons.append(types.InlineKeyboardButton(label[:60], url=item["url"]))

    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i:i + 2])

    if valid_http_url(p.get("how_to_url", "")):
        kb.row(types.InlineKeyboardButton("🎬 HOW TO DOWNLOAD 🎬", url=p["how_to_url"]))
    if valid_http_url(p.get("whatsapp_url", "")):
        kb.row(types.InlineKeyboardButton("💗 WHATSAPP CHANNEL 💗", url=p["whatsapp_url"]))
    return kb


def preview_keyboard(pid):
    kb = types.InlineKeyboardMarkup(row_width=2)
    # Poster Selector is intentionally placed at the top of the preview controls.
    kb.row(types.InlineKeyboardButton("🖼️ Poster Selector", callback_data=f"posterselect:{pid}"))
    kb.row(
        types.InlineKeyboardButton("✏️ Edit Details", callback_data=f"edit:{pid}:menu"),
        types.InlineKeyboardButton("🔗 Edit Buttons", callback_data=f"links:{pid}")
    )
    kb.row(
        types.InlineKeyboardButton("🔎 Search Movie", callback_data=f"search:{pid}:movie:1"),
        types.InlineKeyboardButton("📺 Search Series", callback_data=f"search:{pid}:tv:1")
    )
    kb.row(types.InlineKeyboardButton("📡 Tamil OTT Update Search", callback_data=f"ott:{pid}"))
    kb.row(
        types.InlineKeyboardButton("⬅️ Previous Post", callback_data=f"nav:{pid}:prev"),
        types.InlineKeyboardButton("⏭ Next Post", callback_data=f"nav:{pid}:next")
    )
    kb.row(
        types.InlineKeyboardButton("🖼 Change Poster", callback_data=f"poster:{pid}"),
        types.InlineKeyboardButton("👁 Preview Again", callback_data=f"preview:{pid}")
    )
    kb.row(
        types.InlineKeyboardButton("✅ Approve & Publish", callback_data=f"approve:{pid}"),
        types.InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{pid}")
    )
    return kb


def _edit_ui(chat_id, message_id, text, reply_markup=None):
    """Update the existing admin preview message instead of sending a new menu message."""
    try:
        msg = bot.edit_message_caption(
            chat_id, message_id, caption=text, reply_markup=reply_markup,
            parse_mode="HTML"
        )
        return msg
    except Exception as caption_error:
        # Text-only preview messages do not have captions.
        try:
            return bot.edit_message_text(
                text, chat_id, message_id, reply_markup=reply_markup,
                parse_mode="HTML", disable_web_page_preview=True
            )
        except Exception:
            log.debug("Could not edit preview message as caption/text: %s", caption_error)
            raise


def render_screen(chat_id, pid, text, keyboard):
    p = PENDING.get(pid)
    if not p:
        return
    message_id = p.get("ui_message_id")
    if message_id:
        try:
            poster = p.get("poster", "")
            poster_changed = bool(poster and poster != p.get("ui_poster", ""))
            if poster and (not p.get("ui_has_photo") or poster_changed):
                media = types.InputMediaPhoto(media=poster, caption=text, parse_mode="HTML")
                bot.edit_message_media(media, chat_id, int(message_id), reply_markup=keyboard)
                p["ui_has_photo"] = True
                p["ui_poster"] = poster
            else:
                _edit_ui(chat_id, int(message_id), text, keyboard)
            return
        except Exception:
            log.exception("Inline screen edit failed; sending replacement screen")
    # First screen, or Telegram no longer allows editing the previous message.
    poster = p.get("poster", "")
    try:
        if poster:
            msg = bot.send_photo(chat_id, poster, caption=text, reply_markup=keyboard)
            p["ui_has_photo"] = True
            p["ui_poster"] = poster
        else:
            msg = bot.send_message(chat_id, text, reply_markup=keyboard, disable_web_page_preview=True)
            p["ui_has_photo"] = False
    except Exception:
        log.exception("Preview media send failed")
        msg = bot.send_message(chat_id, text, reply_markup=keyboard, disable_web_page_preview=True)
    p["ui_message_id"] = msg.message_id
    p["ui_chat_id"] = chat_id
    save_pending()


def send_preview(chat_id, pid, reply_to=None):
    p = PENDING.get(pid)
    if not p:
        bot.send_message(chat_id, "Draft கிடைக்கவில்லை. மீண்டும் Post அனுப்பவும்.")
        return
    render_screen(chat_id, pid, caption(p), preview_keyboard(pid))


def ask_text(chat_id, prompt):
    msg = bot.send_message(chat_id, prompt + "\n\n/cancel - Cancel edit")
    USER_DRAFT[str(chat_id)] = {"waiting": True, "prompt_message": msg.message_id}


def edit_menu(pid, chat_id):
    p = PENDING.get(pid)
    if not p:
        return
    kb = types.InlineKeyboardMarkup(row_width=2)
    for key, label in [
        ("title", "🎬 Title"), ("year", "📅 Year"),
        ("audio", "🔊 Audio"), ("quality", "💿 Quality")
    ]:
        kb.add(types.InlineKeyboardButton(label, callback_data=f"set:{pid}:{key}"))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"preview:{pid}"))
    render_screen(chat_id, pid, "✏️ <b>Edit Post Details</b>\nஎதை மாற்ற வேண்டும்?", kb)


def links_menu(pid, chat_id):
    p = PENDING.get(pid)
    if not p:
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    for i, item in enumerate(p.get("links", [])):
        label = (item.get("label") or "Download")[:35]
        kb.add(types.InlineKeyboardButton(f"✏️ {i+1}. {label}", callback_data=f"linkedit:{pid}:{i}"))
        kb.add(types.InlineKeyboardButton(f"🗑 Delete {i+1}", callback_data=f"linkdel:{pid}:{i}"))
    kb.add(types.InlineKeyboardButton("➕ Add Download Button", callback_data=f"linkadd:{pid}"))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"preview:{pid}"))
    render_screen(chat_id, pid, "🔗 <b>Download Buttons Edit</b>\nButton-ஐ தேர்வு செய்யுங்கள்:", kb)


def prompt_in_screen(call, pid, prompt, action):
    USER_DRAFT[str(call.message.chat.id)] = {
        "waiting": True, "pid": pid, "action": action,
        "ui_message_id": call.message.message_id
    }
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"preview:{pid}"))
    _edit_ui(call.message.chat.id, call.message.message_id,
             "✏️ <b>தகவலை அனுப்புங்கள்</b>\n" + esc(prompt) + "\n\n/cancel - Cancel", kb)

def publish_to_channel(p):
    """Publish to every configured destination; sticker follows each successful post."""
    if not TARGETS:
        raise RuntimeError("No destination configured. Use /addtarget first.")
    cap = caption(p)
    kb = download_keyboard(p)
    results = []
    for target in list(TARGETS):
        if p.get("poster"):
            try:
                sent = bot.send_photo(target, p["poster"], caption=cap, reply_markup=kb)
            except Exception:
                log.exception("Poster publish failed for %s; falling back to text", target)
                sent = bot.send_message(target, cap, reply_markup=kb, disable_web_page_preview=True)
        else:
            sent = bot.send_message(target, cap, reply_markup=kb, disable_web_page_preview=True)
        sticker_message_id = None
        if STICKER_FILE_ID:
            try:
                sticker_msg = bot.send_sticker(target, STICKER_FILE_ID, reply_to_message_id=sent.message_id)
                sticker_message_id = sticker_msg.message_id
            except Exception:
                log.exception("Sticker send failed for %s", target)
        results.append({"chat_id": target, "message_id": sent.message_id,
                        "sticker_message_id": sticker_message_id})
    return results


def published_keyboard(pid):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("✏️ Edit Details", callback_data=f"pubedit:{pid}"),
           types.InlineKeyboardButton("🔗 Edit Links", callback_data=f"publinks:{pid}"))
    kb.row(types.InlineKeyboardButton("🖼 Change Poster", callback_data=f"pubposter:{pid}"),
           types.InlineKeyboardButton("🔄 Refresh Post", callback_data=f"pubrefresh:{pid}"))
    kb.add(types.InlineKeyboardButton("⬅️ Published List", callback_data="publist"))
    return kb


def render_published_list(chat_id, page=0):
    items = sorted(PUBLISHED.items(), key=lambda x: x[1].get("published_at", 0), reverse=True)
    kb = types.InlineKeyboardMarkup(row_width=1)
    if not items:
        kb.add(types.InlineKeyboardButton("⬅️ Main Menu", callback_data="mainmenu"))
        bot.send_message(chat_id, "📤 <b>Published Posts</b>\nஇன்னும் Published Post இல்லை.", reply_markup=kb)
        return
    start = page * 10
    for pid, record in items[start:start + 10]:
        title = record.get("post", {}).get("title", "Untitled")
        kb.add(types.InlineKeyboardButton("📤 " + str(title)[:55], callback_data=f"pubopen:{pid}"))
    nav = []
    if page > 0:
        nav.append(types.InlineKeyboardButton("⬅️ Previous", callback_data=f"pubpage:{page-1}"))
    if start + 10 < len(items):
        nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"pubpage:{page+1}"))
    if nav:
        kb.row(*nav)
    kb.add(types.InlineKeyboardButton("⬅️ Main Menu", callback_data="mainmenu"))
    bot.send_message(chat_id, f"📤 <b>Published Posts</b>\nTotal: {len(items)} | Page {page+1}", reply_markup=kb)


def edit_published_message(pid):
    record = PUBLISHED.get(pid)
    if not record:
        raise ValueError("Published record not found")
    post = record.get("post", {})
    chat_id = record.get("channel_id", CHANNEL_ID)
    message_id = int(record["message_id"])
    cap = caption(post)
    markup = download_keyboard(post)
    poster = post.get("poster", "")
    if poster:
        try:
            media = types.InputMediaPhoto(media=poster, caption=cap, parse_mode="HTML")
            bot.edit_message_media(media, chat_id, message_id, reply_markup=markup)
            return
        except Exception:
            log.exception("Published media edit failed; trying caption edit")
    try:
        bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=cap,
                                 reply_markup=markup, parse_mode="HTML")
    except Exception:
        bot.edit_message_text(cap, chat_id=chat_id, message_id=message_id,
                              reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)


def only_admin(call):
    return bool(call.from_user and call.from_user.id == ADMIN_ID)


@bot.message_handler(commands=["addtarget"])
def add_target(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    value = (message.text or "").partition(" ")[2].strip()
    if not value:
        return bot.reply_to(message, "பயன்பாடு: /addtarget @channel அல்லது -100xxxxxxxxxx")
    if value not in TARGETS:
        TARGETS.append(value)
        save_config()
    bot.reply_to(message, "✅ Destination சேர்க்கப்பட்டது: " + esc(value))


@bot.message_handler(commands=["removetarget"])
def remove_target(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    value = (message.text or "").partition(" ")[2].strip()
    if not value:
        return bot.reply_to(message, "பயன்பாடு: /removetarget @channel")
    if value in TARGETS:
        TARGETS.remove(value)
        save_config()
        return bot.reply_to(message, "✅ Destination நீக்கப்பட்டது: " + esc(value))
    bot.reply_to(message, "இந்த Destination பட்டியலில் இல்லை.")


@bot.message_handler(commands=["targets"])
def list_targets(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    lines = "\n".join(f"{i+1}. {esc(x)}" for i, x in enumerate(TARGETS)) or "இன்னும் Destination இல்லை."
    bot.reply_to(message, "📢 <b>Publish Destinations</b>\n" + lines + "\n\n/addtarget @channel\n/removetarget @channel")


@bot.message_handler(commands=["setsticker"])
def set_sticker_prompt(message):
    global WAITING_STICKER_ADMINS
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    WAITING_STICKER_ADMINS.add(message.from_user.id)
    bot.reply_to(message, "🎟️ இப்போது ஒரு Sticker அனுப்புங்கள். அது அடுத்த Publish-களில் Post-க்கு உடனே வரும்.")


@bot.message_handler(commands=["delsticker"])
def delete_sticker(message):
    global STICKER_FILE_ID
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    STICKER_FILE_ID = ""
    save_config()
    bot.reply_to(message, "✅ Auto Sticker நீக்கப்பட்டது.")


@bot.message_handler(content_types=["sticker"])
def receive_sticker(message):
    global STICKER_FILE_ID
    if not is_admin_user(message.from_user) or message.from_user.id not in WAITING_STICKER_ADMINS:
        return
    STICKER_FILE_ID = message.sticker.file_id
    WAITING_STICKER_ADMINS.discard(message.from_user.id)
    save_config()
    bot.reply_to(message, "✅ Sticker சேமிக்கப்பட்டது! இனி ஒவ்வொரு successful publish-க்கும் அடுத்ததாக வரும்.\nமாற்ற /setsticker | நீக்க /delsticker")


@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "🎬 <b>My Cini Spot Preview Bot Ready!</b>\n\n"
        "Movie / Web Series details + Download links அனுப்புங்கள்.\n"
        "முதலில் Preview வரும். Edit செய்து சரிபார்த்த பிறகு Approve கொடுக்கலாம்."
    )


@bot.message_handler(commands=["posts"])
def posts(message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        bot.reply_to(message, "❌ Admin மட்டும்.")
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(f"📝 Pending Posts ({len(PENDING)})", callback_data="pendinglist"))
    kb.add(types.InlineKeyboardButton(f"📤 Published Posts ({len(PUBLISHED)})", callback_data="publist"))
    bot.reply_to(message, "🎬 <b>My Cini Spot – Post Manager</b>\nஎந்த பட்டியலை திறக்க வேண்டும்?", reply_markup=kb)


@bot.message_handler(commands=["cancel"])
def cancel_edit(message):
    state = USER_DRAFT.pop(str(message.chat.id), None)
    if state and state.get("pid") in PENDING:
        send_preview(message.chat.id, state["pid"])
    elif state and state.get("target") == "published" and state.get("pid") in PUBLISHED:
        edit_published_message(state["pid"])
        bot.reply_to(message, "↩️ Edit cancelled. பழைய Post மாற்றப்படவில்லை.")
    else:
        bot.reply_to(message, "❎ Edit cancelled.")



def process_post_message(message, post_text, photo_file_id=""):
    if not message.from_user or message.from_user.is_bot:
        return
    try:
        # Handle manual poster upload requested from Change Poster.
        state = USER_DRAFT.get(str(message.chat.id))
        if state and state.get("waiting") and message.from_user.id == ADMIN_ID:
            pid = state.get("pid")
            action = state.get("action")
            if action == "manual_poster" and state.get("target") != "published":
                if not photo_file_id:
                    bot.reply_to(message, "🖼 ஒரு Photo அனுப்புங்கள். /cancel - Cancel")
                    return
                if pid in PENDING:
                    PENDING[pid]["poster"] = photo_file_id
                    PENDING[pid]["poster_type"] = "telegram"
                    save_pending()
                    USER_DRAFT.pop(str(message.chat.id), None)
                    send_preview(message.chat.id, pid)
                    return
                USER_DRAFT.pop(str(message.chat.id), None)
                bot.reply_to(message, "⚠️ இந்த Draft கிடைக்கவில்லை. /posts-ல் மீண்டும் தேர்வு செய்து Poster Upload செய்யுங்கள்.")
                return

            # Published-post edits are applied to the stored channel message.
            if state.get("target") == "published" and pid in PUBLISHED:
                record = PUBLISHED[pid]
                post = record.setdefault("post", {})
                if action == "manual_poster":
                    if not photo_file_id:
                        bot.reply_to(message, "🖼 ஒரு Photo அனுப்புங்கள். /cancel - Cancel")
                        return
                    post["poster"] = photo_file_id
                    post["poster_type"] = "telegram"
                elif post_text:
                    value = post_text.strip()
                    if action == "addlink":
                        parts = value.splitlines()
                        if len(parts) < 2 or not valid_http_url(parts[-1].strip()):
                            bot.reply_to(message, "Format:\nButton Name\nhttps://example.com/file")
                            return
                        post.setdefault("links", []).append({"label": parts[0].strip()[:60], "url": parts[-1].strip()})
                    elif action and action.startswith("editlink:"):
                        idx = int(action.split(":")[1]); parts = value.splitlines()
                        if idx >= len(post.get("links", [])) or len(parts) < 2 or not valid_http_url(parts[-1].strip()):
                            bot.reply_to(message, "Format:\nButton Name\nhttps://example.com/file")
                            return
                        post["links"][idx] = {"label": parts[0].strip()[:60], "url": parts[-1].strip()}
                    else:
                        post[action] = value
                else:
                    return
                save_pending()
                USER_DRAFT.pop(str(message.chat.id), None)
                try:
                    edit_published_message(pid)
                    bot.reply_to(message, "✅ Channel-ல் உள்ள பழைய Post update செய்யப்பட்டது.")
                except Exception as exc:
                    log.exception("Published post update failed")
                    bot.reply_to(message, "❌ Channel Post update ஆகவில்லை. Bot-க்கு channel edit permission உள்ளதா பார்க்கவும்.")
                return

            # Handle normal text edits before treating the message as a new post.
            if post_text and action != "manual_poster":
                if pid in PENDING:
                    value = post_text.strip()
                    if action == "addlink":
                        parts = value.splitlines()
                        if len(parts) >= 2 and valid_http_url(parts[-1].strip()):
                            PENDING[pid]["links"].append({"label": parts[0].strip()[:60], "url": parts[-1].strip()})
                        else:
                            bot.reply_to(message, "Format:\nButton Name\nhttps://download-link")
                            return
                    elif action and action.startswith("editlink:"):
                        idx = int(action.split(":")[1])
                        parts = value.splitlines()
                        if idx < len(PENDING[pid]["links"]):
                            if len(parts) >= 2 and valid_http_url(parts[-1].strip()):
                                PENDING[pid]["links"][idx] = {"label": parts[0].strip()[:60], "url": parts[-1].strip()}
                            else:
                                bot.reply_to(message, "Format:\nButton Name\nhttps://download-link")
                                return
                    else:
                        PENDING[pid][action] = value
                    save_pending()
                    USER_DRAFT.pop(str(message.chat.id), None)
                    send_preview(message.chat.id, pid)
                    return

        # New post may arrive as text-only or as a photo with caption.
        p = parse_message(post_text or "")
        if duplicate_post_exists(p):
            bot.reply_to(message, "⚠️ இந்த Movie / Series ஏற்கனவே Pending அல்லது Published பட்டியலில் உள்ளது. Duplicate Post உருவாக்கப்படவில்லை.")
            return
        if not p["links"]:
            bot.reply_to(message, "❌ Download link கிடைக்கவில்லை. Details + download links அனுப்புங்கள்.")
            return

        pid = str(int(time.time() * 1000))
        PENDING[pid] = p
        if photo_file_id:
            PENDING[pid]["poster"] = photo_file_id
            PENDING[pid]["poster_type"] = "telegram"
        PENDING[pid]["submitted_by"] = message.from_user.id
        PENDING[pid]["submitted_chat"] = message.chat.id
        PENDING[pid]["created"] = int(time.time())
        save_pending()

        # TMDB poster lookup is only a fallback when no manual image was attached.
        if not photo_file_id:
            query = clean_search_title(p["title"])
            results, _ = tmdb_search(query, p["kind"], 1)
            if results:
                PENDING[pid]["poster"] = results[0].get("poster", "")
                PENDING[pid]["poster_type"] = "url"
                PENDING[pid]["tmdb_id"] = results[0]["id"]
                PENDING[pid]["tmdb_title"] = results[0]["title"]
                if not PENDING[pid].get("year"):
                    PENDING[pid]["year"] = results[0]["year"]
                save_pending()

        send_preview(message.chat.id, pid)
        bot.reply_to(message, "👆 Preview வந்துவிட்டது. Poster இல்லையென்றாலும் பரவாயில்லை; Change Poster-ல் manual photo upload செய்யலாம்.")
    except Exception:
        log.exception("Receiving post failed")
        bot.reply_to(message, "❌ Post process செய்ய முடியவில்லை. Log-ஐ சரிபார்க்கவும்.")


@bot.message_handler(content_types=["text"], func=lambda m: bool(m.text) and not m.text.startswith("/"))
def receive_post(message):
    process_post_message(message, message.text, "")


@bot.message_handler(content_types=["photo"])
def receive_photo_post(message):
    # If the admin is in manual-poster mode, treat this photo as the draft poster.
    # Otherwise accept a photo + caption as a normal post submission.
    photo_id = message.photo[-1].file_id if message.photo else ""
    process_post_message(message, message.caption or "", photo_id)


@bot.callback_query_handler(func=lambda c: True)
def callbacks(call):
    if not only_admin(call):
        bot.answer_callback_query(call.id, "Admin மட்டும் இந்த செயலைச் செய்யலாம்.", show_alert=True)
        return

    data = call.data or ""
    try:
        # Keep the currently displayed inline message as the draft's UI anchor.
        parts = data.split(":")
        if len(parts) > 1 and parts[1] in PENDING:
            PENDING[parts[1]]["ui_message_id"] = call.message.message_id
            PENDING[parts[1]]["ui_chat_id"] = call.message.chat.id

        if data.startswith("preview:"):
            pid = data.split(":")[1]
            bot.answer_callback_query(call.id)
            send_preview(call.message.chat.id, pid)
            return

        if data.startswith("nav:"):
            _, current_pid, direction = data.split(":")
            ordered = sorted(PENDING.items(), key=lambda item: item[1].get("created", 0))
            ids = [item[0] for item in ordered]
            if current_pid not in ids or len(ids) < 2:
                bot.answer_callback_query(call.id, "வேறு Pending Post இல்லை.")
                return
            index = ids.index(current_pid)
            next_index = (index - 1) % len(ids) if direction == "prev" else (index + 1) % len(ids)
            next_pid = ids[next_index]
            # Carry the same Telegram message UI to the selected draft.
            PENDING[next_pid]["ui_message_id"] = call.message.message_id
            PENDING[next_pid]["ui_chat_id"] = call.message.chat.id
            bot.answer_callback_query(call.id)
            send_preview(call.message.chat.id, next_pid)
            return

        if data.startswith("edit:"):
            _, pid, _ = data.split(":")
            bot.answer_callback_query(call.id)
            edit_menu(pid, call.message.chat.id)
            return

        if data.startswith("set:"):
            _, pid, field = data.split(":")
            prompts = {
                "title": "புதிய Movie / Series Title அனுப்புங்கள்:",
                "year": "புதிய Year அனுப்புங்கள்:",
                "audio": "புதிய Audio விவரம் அனுப்புங்கள்:",
                "quality": "புதிய Quality விவரம் அனுப்புங்கள்:"
            }
            bot.answer_callback_query(call.id)
            prompt_in_screen(call, pid, prompts[field], field)
            return

        if data.startswith("links:"):
            pid = data.split(":")[1]
            bot.answer_callback_query(call.id)
            links_menu(pid, call.message.chat.id)
            return

        if data.startswith("linkadd:"):
            pid = data.split(":")[1]
            bot.answer_callback_query(call.id)
            prompt_in_screen(call, pid, "Button பெயர் + அடுத்த வரியில் URL அனுப்புங்கள்:\n445MB\nhttps://example.com/file", "addlink")
            return

        if data.startswith("linkedit:"):
            _, pid, idx = data.split(":")
            bot.answer_callback_query(call.id)
            prompt_in_screen(call, pid, "புதிய Button பெயர் + அடுத்த வரியில் URL அனுப்புங்கள்:\n720p\nhttps://example.com/file", f"editlink:{idx}")
            return

        if data.startswith("linkdel:"):
            _, pid, idx = data.split(":")
            idx = int(idx)
            if pid in PENDING and idx < len(PENDING[pid]["links"]):
                PENDING[pid]["links"].pop(idx)
                save_pending()
            bot.answer_callback_query(call.id, "Download button deleted")
            links_menu(pid, call.message.chat.id)
            return

        if data.startswith("ott:"):
            pid = data.split(":", 1)[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            bot.answer_callback_query(call.id, "Tamil OTT updates தேடுகிறது...")
            results = ott_search(p.get("title", ""))
            kb = types.InlineKeyboardMarkup(row_width=1)
            seen_urls = set()
            for item in results:
                if item["url"] not in seen_urls:
                    seen_urls.add(item["url"])
                    kb.add(types.InlineKeyboardButton("🌐 Open " + item["source"], url=item["url"]))
            kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"preview:{pid}"))
            if results:
                lines = ["📡 <b>Tamil OTT Update Search</b>", f"🎬 <b>{esc(p.get('title'))}</b>", ""]
                for item in results[:3]:
                    lines.append(f"<b>{esc(item['source'])}</b>\n{esc(item['text'][:220])}\n")
                lines.append("<i>இவை OTT release தகவல்கள் மட்டுமே; official platform-ல் இறுதி விவரத்தை சரிபார்க்கவும்.</i>")
            else:
                lines = ["📡 <b>Tamil OTT Update Search</b>", f"🎬 <b>{esc(p.get('title'))}</b>", "", "இந்த title-க்கு தற்போது source-களில் match கிடைக்கவில்லை. Site layout / access மாறியிருக்கலாம்."]
                for source, url in OTT_SOURCES:
                    kb.add(types.InlineKeyboardButton("🌐 " + source, url=url))
            render_screen(call.message.chat.id, pid, "\n".join(lines), kb)
            return

        if data.startswith("search:"):
            _, pid, kind, page = data.split(":")
            page = int(page)
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            query = clean_search_title(p["title"])
            results, total = tmdb_search(query, kind, page)
            if not results:
                bot.answer_callback_query(call.id, "TMDB results கிடைக்கவில்லை. API key சரிபார்க்கவும்.", show_alert=True)
                return
            kb = types.InlineKeyboardMarkup(row_width=1)
            for item in results[:10]:
                label = f"{item['title']} ({item['year'] or 'Year N/A'})"
                kb.add(types.InlineKeyboardButton(label[:60], callback_data=f"choose:{pid}:{kind}:{item['id']}"))
            nav = []
            if page > 1:
                nav.append(types.InlineKeyboardButton("⬅️ Previous", callback_data=f"search:{pid}:{kind}:{page-1}"))
            if page < total:
                nav.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"search:{pid}:{kind}:{page+1}"))
            if nav:
                kb.row(*nav)
            kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"preview:{pid}"))
            bot.answer_callback_query(call.id)
            render_screen(call.message.chat.id, pid, f"🔎 <b>{'Movie' if kind == 'movie' else 'Web Series'} Search</b>\nQuery: <b>{esc(query)}</b>\nPage {page}/{max(total,1)}", kb)
            return

        if data.startswith("choose:"):
            _, pid, kind, tmdb_id = data.split(":")
            detail = tmdb_detail(tmdb_id, kind)
            if pid not in PENDING:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            if detail:
                PENDING[pid]["kind"] = kind
                PENDING[pid]["tmdb_id"] = int(tmdb_id)
                PENDING[pid]["poster"] = detail.get("backdrop") or detail.get("poster", "")
                PENDING[pid]["poster_type"] = "url"
                PENDING[pid]["tmdb_title"] = detail.get("title", "")
                # Keep user's original title if already supplied; use TMDB year only if blank.
                if not PENDING[pid].get("year"):
                    PENDING[pid]["year"] = detail.get("year", "")
                if kind == "tv":
                    PENDING[pid]["single_file"] = True
                save_pending()
            bot.answer_callback_query(call.id, "Poster selected")
            send_preview(call.message.chat.id, pid)
            return

        if data.startswith("pubposter:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id, "Published record not found", show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)] = {"waiting": True, "pid": pid, "action": "manual_poster", "target": "published"}
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"pubopen:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id,
                     "📤 <b>Old Post Poster Upload</b>\nஇப்போது புதிய Poster Photo அனுப்புங்கள்.\n/cancel - Cancel", kb)
            return

        if data.startswith("pubrefresh:"):
            pid = data.split(":", 1)[1]
            try:
                edit_published_message(pid)
                bot.answer_callback_query(call.id, "Channel Post refreshed")
            except Exception:
                log.exception("Published refresh failed")
                bot.answer_callback_query(call.id, "Update failed. Bot channel permission check செய்யவும்.", show_alert=True)
            return

        if data.startswith("pubedit:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id, "Published record not found", show_alert=True); return
            kb = types.InlineKeyboardMarkup(row_width=2)
            for key, label in [("title","🎬 Title"),("year","📅 Year"),("audio","🔊 Audio"),("quality","💿 Quality")]:
                kb.add(types.InlineKeyboardButton(label, callback_data=f"pubset:{pid}:{key}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"pubopen:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "✏️ <b>Published Post Edit</b>\nமாற்ற வேண்டிய விவரத்தை தேர்வு செய்யுங்கள்.", kb)
            return

        if data.startswith("pubset:"):
            _, pid, field = data.split(":")
            prompts = {"title":"புதிய Title அனுப்புங்கள்:","year":"புதிய Year அனுப்புங்கள்:","audio":"புதிய Audio அனுப்புங்கள்:","quality":"புதிய Quality அனுப்புங்கள்:"}
            if pid not in PUBLISHED or field not in prompts:
                bot.answer_callback_query(call.id, "Published record not found", show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)] = {"waiting":True,"pid":pid,"action":field,"target":"published"}
            kb=types.InlineKeyboardMarkup(); kb.add(types.InlineKeyboardButton("⬅️ Back",callback_data=f"pubopen:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"✏️ <b>புதிய தகவலை அனுப்புங்கள்</b>\n"+esc(prompts[field])+"\n/cancel - Cancel",kb)
            return

        if data.startswith("publinks:"):
            pid=data.split(":",1)[1]
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id,"Published record not found",show_alert=True); return
            kb=types.InlineKeyboardMarkup(row_width=1)
            for i,item in enumerate(PUBLISHED[pid].get("post",{}).get("links",[])):
                kb.add(types.InlineKeyboardButton(f"✏️ {i+1}. {(item.get('label') or 'Download')[:30]}",callback_data=f"publinkedit:{pid}:{i}"))
                kb.add(types.InlineKeyboardButton(f"🗑 Delete {i+1}",callback_data=f"publinkdel:{pid}:{i}"))
            kb.add(types.InlineKeyboardButton("➕ Add Download Button",callback_data=f"publinkadd:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back",callback_data=f"pubopen:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"🔗 <b>Published Post Links</b>",kb)
            return

        if data.startswith("publinkadd:"):
            pid=data.split(":",1)[1]
            if pid not in PUBLISHED: bot.answer_callback_query(call.id,"Not found",show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)]={"waiting":True,"pid":pid,"action":"addlink","target":"published"}
            kb=types.InlineKeyboardMarkup(); kb.add(types.InlineKeyboardButton("⬅️ Back",callback_data=f"publinks:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"Button Name\nhttps://example.com/file\n\n/cancel - Cancel",kb); return

        if data.startswith("publinkedit:"):
            _,pid,idx=data.split(":")
            if pid not in PUBLISHED: bot.answer_callback_query(call.id,"Not found",show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)]={"waiting":True,"pid":pid,"action":f"editlink:{idx}","target":"published"}
            kb=types.InlineKeyboardMarkup(); kb.add(types.InlineKeyboardButton("⬅️ Back",callback_data=f"publinks:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"புதிய Button Name\nhttps://example.com/file\n\n/cancel - Cancel",kb); return

        if data.startswith("publinkdel:"):
            _,pid,idx=data.split(":"); idx=int(idx)
            if pid in PUBLISHED:
                links=PUBLISHED[pid].get("post",{}).get("links",[])
                if 0 <= idx < len(links): links.pop(idx); save_pending(); edit_published_message(pid)
            bot.answer_callback_query(call.id,"Link deleted")
            return

        if data == "mainmenu":
            kb=types.InlineKeyboardMarkup(row_width=1)
            kb.add(types.InlineKeyboardButton(f"📝 Pending Posts ({len(PENDING)})",callback_data="pendinglist"))
            kb.add(types.InlineKeyboardButton(f"📤 Published Posts ({len(PUBLISHED)})",callback_data="publist"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"🎬 <b>My Cini Spot Post Manager</b>",kb); return

        if data == "publist" or data.startswith("pubpage:"):
            page=int(data.split(":")[1]) if ":" in data else 0
            bot.answer_callback_query(call.id)
            render_published_list(call.message.chat.id,page); return

        if data.startswith("pubopen:"):
            pid=data.split(":",1)[1]; rec=PUBLISHED.get(pid)
            if not rec:
                bot.answer_callback_query(call.id,"Published record not found",show_alert=True); return
            post=rec.get("post",{})
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,
                     "📤 <b>Published Post</b>\n🎬 "+esc(post.get("title"))+"\n📅 "+esc(post.get("year"))+"\n\nChannel Message ID: "+esc(rec.get("message_id")),published_keyboard(pid)); return

        if data == "pendinglist":
            kb=types.InlineKeyboardMarkup(row_width=1)
            for pid,post in sorted(PENDING.items(),key=lambda x:x[1].get("created",0),reverse=True)[:20]:
                kb.add(types.InlineKeyboardButton("📝 "+str(post.get("title","Untitled"))[:55],callback_data=f"preview:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Main Menu",callback_data="mainmenu"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"📝 <b>Pending Posts</b>\nதேர்வு செய்யுங்கள்:",kb); return

        if data.startswith("posterselect:"):
            pid = data.split(":", 1)[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            bot.answer_callback_query(call.id, "TMDB + Web posters தேடுகிறது...")
            options = collect_poster_selector_options(p)
            if not options:
                bot.send_message(
                    call.message.chat.id,
                    "❌ TMDB / Web Image Search-ல் poster கிடைக்கவில்லை. Manual Upload பயன்படுத்தலாம்."
                )
                return
            p["poster_options"] = options
            p["poster_index"] = 0
            p["poster_original"] = p.get("poster", "")
            p["poster"] = options[0]["image"]
            p["poster_type"] = "url"
            save_pending()
            first = options[0]
            render_screen(
                call.message.chat.id, pid,
                f"🖼️ <b>Poster Selector</b>\\n{esc(p.get('title'))}\\n"
                f"Poster 1/{len(options)} · Source: {esc(first.get('source', 'Poster'))}\\n"
                f"Found from TMDB + Web Image Search. Use Previous / Next, then Confirm.",
                poster_selector_keyboard(pid, 0, len(options))
            )
            return

        if data.startswith("posternav:"):
            _, pid, direction = data.split(":")
            p = PENDING.get(pid)
            options = (p or {}).get("poster_options", [])
            if not options:
                bot.answer_callback_query(call.id, "Poster list இல்லை. மீண்டும் திறக்கவும்.", show_alert=True)
                return
            index = int(p.get("poster_index", 0))
            index = (index - 1) % len(options) if direction == "prev" else (index + 1) % len(options)
            p["poster_index"] = index
            selected = options[index]
            p["poster"] = selected["image"]
            p["poster_type"] = "url"
            save_pending()
            bot.answer_callback_query(call.id)
            render_screen(
                call.message.chat.id, pid,
                f"🖼️ <b>Poster Selector</b>\\n{esc(p.get('title'))}\\n"
                f"Poster {index+1}/{len(options)} · Source: {esc(selected.get('source', 'Poster'))}\\n"
                f"Use Previous / Next, then Confirm Poster.",
                poster_selector_keyboard(pid, index, len(options))
            )
            return

        if data.startswith("posterconfirm:"):
            pid = data.split(":", 1)[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            p.pop("poster_options", None)
            p.pop("poster_index", None)
            p.pop("poster_original", None)
            save_pending()
            bot.answer_callback_query(call.id, "Poster confirmed ✅")
            send_preview(call.message.chat.id, pid)
            return

        if data.startswith("postercancel:"):
            pid = data.split(":", 1)[1]
            p = PENDING.get(pid)
            if p:
                original = p.pop("poster_original", "")
                p["poster"] = original
                p.pop("poster_options", None)
                p.pop("poster_index", None)
                save_pending()
            bot.answer_callback_query(call.id, "Poster selection cancelled")
            send_preview(call.message.chat.id, pid)
            return

        if data.startswith("poster:"):
            pid = data.split(":")[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            kb = types.InlineKeyboardMarkup(row_width=1)
            kb.add(types.InlineKeyboardButton("📤 Upload My Own Poster", callback_data=f"manualposter:{pid}"))
            kb.add(types.InlineKeyboardButton("🔎 Search TMDB Poster", callback_data=f"tmdbposter:{pid}"))
            kb.add(types.InlineKeyboardButton("🌐 Free Image Search", callback_data=f"freeimage:{pid}"))
            kb.add(types.InlineKeyboardButton("🗑 Remove Poster", callback_data=f"removeposter:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"preview:{pid}"))
            bot.answer_callback_query(call.id)
            render_screen(call.message.chat.id, pid, "🖼 <b>Poster Options</b>\nPoster எப்படி சேர்க்க வேண்டும்?", kb)
            return

        if data.startswith("manualposter:"):
            pid = data.split(":")[1]
            if pid not in PENDING:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            USER_DRAFT[str(call.message.chat.id)] = {
                "waiting": True, "pid": pid, "action": "manual_poster"
            }
            bot.answer_callback_query(call.id)
            USER_DRAFT[str(call.message.chat.id)]["ui_message_id"] = call.message.message_id
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"preview:{pid}"))
            _edit_ui(call.message.chat.id, call.message.message_id, "📤 <b>Poster Upload</b>\nஇப்போது Poster image-ஐ Photo-வாக அனுப்புங்கள்.\n/cancel - Cancel", kb)
            return

        if data.startswith("removeposter:"):
            pid = data.split(":")[1]
            if pid in PENDING:
                PENDING[pid]["poster"] = ""
                PENDING[pid]["poster_type"] = ""
                save_pending()
            bot.answer_callback_query(call.id, "Poster removed")
            send_preview(call.message.chat.id, pid)
            return

        if data.startswith("tmdbposter:"):
            pid = data.split(":")[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            query = clean_search_title(p["title"])
            results, total = tmdb_search(query, p["kind"], 1)
            if not results:
                bot.answer_callback_query(call.id, "TMDB results கிடைக்கவில்லை. Manual upload பயன்படுத்தலாம்.", show_alert=True)
                return
            kb = types.InlineKeyboardMarkup(row_width=1)
            for item in results[:10]:
                kb.add(types.InlineKeyboardButton(
                    f"{item['title']} ({item['year'] or 'Year N/A'})"[:60],
                    callback_data=f"choose:{pid}:{p['kind']}:{item['id']}"
                ))
            if total > 1:
                kb.add(types.InlineKeyboardButton("Next ➡️", callback_data=f"search:{pid}:{p['kind']}:2"))
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"poster:{pid}"))
            bot.answer_callback_query(call.id)
            render_screen(call.message.chat.id, pid, "🖼 <b>TMDB Poster தேர்வு செய்யுங்கள்:</b>", kb)
            return

        if data.startswith("freeimage:"):
            pid = data.split(":", 1)[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            query = clean_search_title(p.get("title", "")) + " movie poster"
            bot.answer_callback_query(call.id, "Poster தேடுகிறது...")
            results = free_image_search(query, None)
            if not results:
                bot.send_message(
                    call.message.chat.id,
                    "❌ இலவச Image Search-ல் இப்போது படங்கள் கிடைக்கவில்லை. சிறிது நேரம் கழித்து முயற்சி செய்யுங்கள் அல்லது Manual Upload பயன்படுத்துங்கள்."
                )
                return
            IMAGE_CACHE[pid] = results
            kb = types.InlineKeyboardMarkup(row_width=1)
            for i, item in enumerate(results):
                label = f"🖼 Poster {i+1} - {item['source']}"
                kb.add(types.InlineKeyboardButton(label[:60], callback_data=f"imgchoose:{pid}:{i}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back to Poster Menu", callback_data=f"poster:{pid}"))
            render_screen(
                call.message.chat.id, pid,
                f"🌐 <b>Free Image Search</b>\nSearch: <b>{esc(query)}</b>\nகீழே உள்ள படங்களில் ஒன்றைத் தேர்வு செய்யுங்கள்:",
                kb
            )
            return

        if data.startswith("imgchoose:"):
            _, pid, index = data.split(":")
            index = int(index)
            if pid not in PENDING or pid not in IMAGE_CACHE or index >= len(IMAGE_CACHE[pid]):
                bot.answer_callback_query(call.id, "Search result காலாவதியானது. மீண்டும் தேடுங்கள்.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "Poster download செய்கிறது...")
            try:
                file_id = download_image_as_file_id(IMAGE_CACHE[pid][index]["image"], call.message.chat.id)
                PENDING[pid]["poster"] = file_id
                PENDING[pid]["poster_type"] = "telegram"
                save_pending()
                IMAGE_CACHE.pop(pid, None)
                bot.send_message(call.message.chat.id, "✅ Free Image Search poster சேர்க்கப்பட்டது.")
                send_preview(call.message.chat.id, pid)
            except Exception:
                log.exception("Could not use selected free image")
                bot.send_message(call.message.chat.id, "❌ இந்தப் படம் download செய்ய முடியவில்லை. வேறு Poster தேர்வு செய்யுங்கள் அல்லது Manual Upload செய்யுங்கள்.")
            return

        if data.startswith("approve:"):
            pid = data.split(":")[1]
            p = PENDING.get(pid)
            if not p:
                msg = "இந்த Post ஏற்கனவே Publish செய்யப்பட்டுள்ளது." if pid in PUBLISHED else "Draft not found"
                bot.answer_callback_query(call.id, msg, show_alert=True)
                return
            if not p.get("links"):
                bot.answer_callback_query(call.id, "குறைந்தது ஒரு Download Link தேவை.", show_alert=True)
                return
            with LOCK:
                sent_messages = publish_to_channel(p)
                PUBLISHED[pid] = {
                    "post": json.loads(json.dumps(p)),
                    "channel_id": sent_messages[0]["chat_id"],
                    "message_id": sent_messages[0]["message_id"],
                    "messages": sent_messages,
                    "published_at": int(time.time())
                }
                PENDING.pop(pid, None)
                save_pending()
            try:
                bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
            except Exception:
                pass
            bot.answer_callback_query(call.id, "Published successfully!")
            bot.send_message(call.message.chat.id, f"✅ <b>Published!</b>\n🎬 {esc(p['title'])}\n📢 Destinations: {len(sent_messages)}")
            return

        if data.startswith("cancel:"):
            pid = data.split(":")[1]
            PENDING.pop(pid, None)
            save_pending()
            USER_DRAFT.pop(str(call.message.chat.id), None)
            try:
                bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
            except Exception:
                pass
            bot.answer_callback_query(call.id, "Draft cancelled")
            bot.send_message(call.message.chat.id, "❌ Draft cancelled. Channel-ல் publish செய்யப்படவில்லை.")
            return

        bot.answer_callback_query(call.id)
    except Exception:
        log.exception("Callback failed: %s", data)
        try:
            bot.answer_callback_query(call.id, "Error. மீண்டும் முயற்சிக்கவும்.", show_alert=True)
        except Exception:
            pass


@app.route("/")
def health():
    return "My Cini Spot Preview Bot is running", 200


@app.route("/health")
def health_check():
    return jsonify({
        "status": "ok",
        "mode": "preview_approval",
        "pending": len(PENDING),
        "published": len(PUBLISHED)
    }), 200


def run_bot():
    while True:
        try:
            log.info("Starting Telegram polling...")
            bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=True)
        except Exception:
            log.exception("Telegram polling error")
            time.sleep(5)


if __name__ == "__main__":
    load_config()
    load_pending()
    threading.Thread(target=run_bot, daemon=True).start()
    log.info("My Cini Spot Preview Bot starting...")
    app.run(host="0.0.0.0", port=PORT)
