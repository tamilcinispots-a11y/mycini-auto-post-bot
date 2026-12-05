import os
import re
import json
import copy
import time
import html
import logging
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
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
# Daily release report destination: channel/group ID or admin chat ID.
DAILY_RELEASE_REPORT_CHAT_ID = os.getenv("DAILY_RELEASE_REPORT_CHAT_ID", "").strip() or str(ADMIN_ID)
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

HOW_TO_URL = os.getenv("HOW_TO_URL", "").strip()  # Optional legacy guide URL
HOW_TO_URLS = [
    "https://t.me/how_to_fast_download",
    "https://t.me/+G9AfOfU4B2AyMzk1",
    "https://t.me/how_to_get_filess",
]
GUIDE_URL_SET = set(HOW_TO_URLS)
WHATSAPP_URL = ""  # Extracted separately from each submitted post
TARGETS = list(dict.fromkeys(CHANNEL_IDS + ([CHANNEL_ID] if CHANNEL_ID else [])))
TARGET_NAME_CACHE = {}
STICKER_FILE_ID = ""
WAITING_STICKER_ADMINS = set()
BRAND = "@My_Cine_Spots_1"
IST = timezone(timedelta(hours=5, minutes=30))
FIXED_URLS = set()

# JSON fallback storage. Render Free filesystem is ephemeral across redeploys/replacements.
PENDING = {}
PUBLISHED = {}
USER_DRAFT = {}
USER_REGISTRY = {}
BLOCKED_USERS = set()
WAITING_RESTORE = set()
TMDB_CACHE = {}
IMAGE_CACHE = {}
PUBLISH_TASKS = set()  # One in-flight publish worker per pending post


def save_config():
    try:
        with open(CONFIG_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"targets": TARGETS, "sticker_file_id": STICKER_FILE_ID, "user_registry": USER_REGISTRY, "blocked_users": sorted(BLOCKED_USERS)}, f, ensure_ascii=False, indent=2)
        os.replace(CONFIG_FILE + ".tmp", CONFIG_FILE)
    except Exception:
        log.exception("Could not save bot config")


def load_config():
    global TARGETS, STICKER_FILE_ID, USER_REGISTRY, BLOCKED_USERS
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        TARGETS = list(dict.fromkeys((cfg.get("targets") or []) + TARGETS))
        STICKER_FILE_ID = cfg.get("sticker_file_id", "")
        USER_REGISTRY = cfg.get("user_registry", {}) if isinstance(cfg.get("user_registry", {}), dict) else {}
        BLOCKED_USERS = set(str(x) for x in cfg.get("blocked_users", []))
    except FileNotFoundError:
        pass
    except Exception:
        log.exception("Could not load bot config")


def is_admin_user(user):
    return bool(user and user.id == ADMIN_ID)


def save_pending():
    """Atomically persist bot state and keep one last-known-good local recovery copy."""
    tmp = DATA_FILE + ".tmp"
    try:
        # LOCK is an RLock, so callers already inside a publish/edit transaction are safe.
        with LOCK:
            snapshot = {
                "pending": copy.deepcopy(PENDING),
                "published": copy.deepcopy(PUBLISHED),
                "poster_cache": copy.deepcopy(POSTER_FILE_CACHE) if "POSTER_FILE_CACHE" in globals() else {},
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            # Preserve the previous valid database before replacing it.
            if os.path.exists(DATA_FILE):
                # Never overwrite a known-good .bak with a corrupt primary file.
                primary_is_valid = False
                try:
                    with open(DATA_FILE, "r", encoding="utf-8") as check:
                        old_data = json.load(check)
                    primary_is_valid = isinstance(old_data, dict)
                except Exception:
                    log.warning("Primary database is invalid; preserving existing recovery backup")
                if primary_is_valid:
                    backup_tmp = DATA_FILE + ".bak.tmp"
                    with open(DATA_FILE, "rb") as src, open(backup_tmp, "wb") as dst:
                        while True:
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                        dst.flush()
                        os.fsync(dst.fileno())
                    os.replace(backup_tmp, DATA_FILE + ".bak")
            os.replace(tmp, DATA_FILE)
    except Exception:
        log.exception("Could not save pending posts")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def load_pending():
    """Load current database, falling back to the last-known-good copy on corruption."""
    global PENDING, PUBLISHED
    errors = []
    for candidate in (DATA_FILE, DATA_FILE + ".bak"):
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("Database root must be a JSON object")
            if "pending" in data or "published" in data:
                pending = data.get("pending", {})
                published = data.get("published", {})
                if not isinstance(pending, dict) or not isinstance(published, dict):
                    raise ValueError("Pending / published records must be objects")
                PENDING, PUBLISHED = pending, published
                if "POSTER_FILE_CACHE" in globals() and isinstance(data.get("poster_cache"), dict):
                    POSTER_FILE_CACHE.update(data.get("poster_cache", {}))
            else:  # Backward compatibility with the earlier pending-only JSON format.
                PENDING, PUBLISHED = data, {}
            if candidate != DATA_FILE:
                log.error("Primary database was unreadable; recovered state from %s", candidate)
            return
        except FileNotFoundError:
            continue
        except Exception as exc:
            errors.append(f"{candidate}: {exc}")
            log.exception("Could not load database candidate %s", candidate)
    PENDING, PUBLISHED = {}, {}
    if errors:
        log.critical("No valid database copy could be loaded: %s", " | ".join(errors))


def esc(value):
    return html.escape(str(value or ""), quote=False)


def valid_http_url(url):
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def episode_number(label):
    """Return an episode number from common EP / S01E02 label formats."""
    value = str(label or "")
    for pattern in (r"\bEP(?:ISODE)?\s*\(?\s*(\d+)\b",
                    r"\bS\d{1,2}\s*E(\d{1,3})\b",
                    r"\bEP\s*(\d{1,3})\b"):
        match = re.search(pattern, value, re.I)
        if match:
            return int(match.group(1))
    return None


def quality_rank(item):
    label = str(item.get("label", "")).lower()
    match = re.search(r"(?<!\d)(2160p|1440p|1080p|720p|540p|480p|360p|4k)(?![a-z])", label)
    quality = match.group(1) if match else ""
    ranks = {"360p": 1, "480p": 2, "540p": 3, "720p": 4,
             "1080p": 5, "1440p": 6, "2160p": 7, "4k": 7}
    return ranks.get(quality, 99), quality


def select_latest_three_episodes(post):
    """For series posts, de-duplicate episode/quality pairs and retain the newest 3."""
    links = post.get("links", []) or []
    if post.get("kind") != "tv" and not any(episode_number(item.get("label")) is not None for item in links):
        return post
    if any(episode_number(item.get("label")) is not None for item in links):
        post["kind"] = "tv"
        post["single_file"] = True
    kept = []
    seen_urls = set()
    seen_episode_quality = set()

    for item in links:
        url = str(item.get("url", "")).strip()
        if not url or url in seen_urls:
            continue
        number = episode_number(item.get("label"))
        _, quality = quality_rank(item)
        if number is not None:
            pair = (number, quality)
            if pair in seen_episode_quality:
                continue
            seen_episode_quality.add(pair)
        seen_urls.add(url)
        kept.append((number, len(kept), item))

    episode_ids = sorted({number for number, _, _ in kept if number is not None})
    if len(episode_ids) > 3:
        keep_ids = set(episode_ids[-3:])
        kept = [row for row in kept if row[0] is None or row[0] in keep_ids]
        episode_ids = episode_ids[-3:]

    kept.sort(key=lambda row: (
        row[0] is None,
        row[0] if row[0] is not None else 10**9,
        quality_rank(row[2])[0],
        row[1]
    ))
    post["links"] = [item for _, _, item in kept]
    if episode_ids:
        post["latest_episode_numbers"] = episode_ids
    else:
        post.pop("latest_episode_numbers", None)
    return post


def clean_caption_value(value, field=""):
    value = str(value or "").strip()
    patterns = {
        "title": r"^(?:🎬\s*)?TITLE\s*:\s*",
        "year": r"^(?:📅\s*)?YEAR\s*:\s*",
        "audio": r"^(?:🔊\s*)?AUDIO\s*:\s*",
        "quality": r"^(?:💿\s*)?QUALITY\s*:\s*",
    }
    pattern = patterns.get(field)
    if pattern:
        while re.match(pattern, value, re.I):
            value = re.sub(pattern, "", value, count=1, flags=re.I).strip()
    return value


def fix_duplicate_caption(post):
    for key in ("title", "year", "audio", "quality"):
        post[key] = clean_caption_value(post.get(key, ""), key)
    custom = str(post.get("custom_caption", "") or "")
    custom = re.sub(r"(?i)(🎬\s*TITLE\s*:\s*){2,}", "🎬 TITLE : ", custom)
    post["custom_caption"] = custom.strip()
    return post

def parse_message(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    p = {
        "title": "", "year": "", "audio": "", "quality": "",
        "links": [], "how_to_url": "", "whatsapp_url": "", "kind": "movie", "single_file": False,
        "poster": "", "tmdb_id": None, "tmdb_title": "", "season": "", "episode": "",
        "file_size": "", "duration": "", "subtitles": "", "single_file": False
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
            p["title"] = clean_caption_value(line.split(":", 1)[-1].strip(), "title")
            continue
        if low.startswith(("📅 year", "year")):
            p["year"] = clean_caption_value(line.split(":", 1)[-1].strip(), "year")
            continue
        if low.startswith(("🔊 audio", "audio")):
            p["audio"] = clean_caption_value(line.split(":", 1)[-1].strip(), "audio")
            continue
        if low.startswith(("💿 quality", "quality")):
            p["quality"] = clean_caption_value(line.split(":", 1)[-1].strip(), "quality")
            continue

        if re.search(r"#webseries|#web_series|web\s*series|#tvseries", low):
            p["kind"] = "tv"
        if re.search(r"#single_file|#singlefile", low):
            p["single_file"] = True

        for raw in re.findall(r"https?://[^\s<>]+", line, flags=re.I):
            url = raw.rstrip("),].}>\"'")
            if not valid_http_url(url):
                continue
            # If one of the known guide URLs appears in this submitted post,
            # use ONLY that URL for the HOW TO DOWNLOAD button. Do not add it
            # to the movie/series download-link list.
            if url in GUIDE_URL_SET:
                if not p["how_to_url"]:
                    p["how_to_url"] = url
                continue
            # Links inside an explicitly marked guide section are guide metadata only.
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
    # Show only the guide URL actually supplied in this post. Never attach
    # all three defaults automatically, or turn them into extra download buttons.
    p["how_to_urls"] = [p["how_to_url"]] if valid_http_url(p.get("how_to_url", "")) else []
    p = select_latest_three_episodes(p)

    return p


def normalized_title(title):
    return re.sub(r"\W+", " ", clean_search_title(title)).strip().casefold()


def normalized_audio(audio):
    """Stable language identity: order/case differences do not create new posts."""
    value = unicodedata.normalize("NFKC", str(audio or "")).casefold()
    aliases = {
        "தமிழ்": "tamil", "tam": "tamil", "tamil": "tamil",
        "தெலுங்கு": "telugu", "tel": "telugu", "telugu": "telugu",
        "ஹிந்தி": "hindi", "hin": "hindi", "hindi": "hindi",
        "மலையாளம்": "malayalam", "mal": "malayalam", "malayalam": "malayalam",
        "கன்னடம்": "kannada", "kan": "kannada", "kannada": "kannada",
        "english": "english", "eng": "english",
    }
    parts = re.split(r"[,/|+&]+", value)
    languages = []
    for part in parts:
        token = re.sub(r"[^a-z0-9஀-௿]+", "", part).strip()
        if token:
            languages.append(aliases.get(token, token))
    return tuple(sorted(set(languages)))


def find_existing_post(post):
    """Match title + year + exact audio-language set, pending first."""
    title = normalized_title(post.get("title", ""))
    year = str(post.get("year", "")).strip()
    audio = normalized_audio(post.get("audio", ""))
    if not title:
        return None

    def matches(old_post):
        other = normalized_title(old_post.get("title", ""))
        other_year = str(old_post.get("year", "")).strip()
        other_audio = normalized_audio(old_post.get("audio", ""))
        # A post is the same release only when title, year and audio-language
        # identity all match. Missing years match only other missing years.
        return title == other and year == other_year and audio == other_audio

    for pid, record in PENDING.items():
        if matches(record):
            return "pending", pid
    for pid, record in PUBLISHED.items():
        if matches(record.get("post", {})):
            return "published", pid
    return None


def merge_download_links(existing_post, incoming_post):
    """Append only new URLs, then enforce the episode/quality de-duplication rules."""
    links = existing_post.setdefault("links", [])
    known_urls = {str(item.get("url", "")).strip() for item in links if item.get("url")}
    incoming_urls = []
    skipped = 0
    for item in incoming_post.get("links", []):
        url = str(item.get("url", "")).strip()
        if not url or url in known_urls:
            skipped += 1
            continue
        links.append({"label": str(item.get("label") or "Download")[:60], "url": url})
        known_urls.add(url)
        incoming_urls.append(url)

    if incoming_post.get("kind") == "tv":
        existing_post["kind"] = "tv"
        existing_post["single_file"] = True
    select_latest_three_episodes(existing_post)
    retained_urls = {str(item.get("url", "")).strip() for item in existing_post.get("links", [])}
    added = sum(1 for url in incoming_urls if url in retained_urls)
    skipped += len(incoming_urls) - added
    for key in ("how_to_url", "how_to_urls", "whatsapp_url"):
        if not existing_post.get(key) and incoming_post.get(key):
            existing_post[key] = incoming_post[key]
    return added, skipped


def duplicate_post_exists(post):
    # Compatibility helper retained for existing callers.
    return find_existing_post(post) is not None

def clean_search_title(title):
    title = re.sub(r"\s+S\d{1,2}\s*E\d{1,3}.*$", "", title, flags=re.I)
    title = re.sub(r"\s+Season\s+\d+.*$", "", title, flags=re.I)
    title = re.sub(r"\s+Episode\s+\d+.*$", "", title, flags=re.I)
    title = re.sub(r"\s+EP(?:ISODE)?\s*\(?\s*\d+.*$", "", title, flags=re.I)
    return title.strip()

def tmdb_search(query, kind, page=1):
    if not TMDB_API_KEY:
        log.info("TMDB API key is not configured; automatic poster lookup will use free image search")
        return [], 0
    media = "tv" if kind == "tv" else "movie"
    params = {"api_key": TMDB_API_KEY, "query": query, "page": page}
    try:
        response = requests.get(
            f"https://api.themoviedb.org/3/search/{media}",
            params=params, timeout=(5, 15), allow_redirects=True
        )
        response.raise_for_status()
        data = response.json()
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
    except Exception as exc:
        log.exception("TMDB search failed")
        if "notify_admin_error" in globals():
            notify_admin_error("Poster Search", exc, "TMDB")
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


def free_image_search(query, limit=8):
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
            if len(results) >= limit:
                break
        return results
    except Exception:
        log.exception("Free image search failed")
        return []


def detect_image_format(content):
    """Identify common image formats from their actual binary signatures."""
    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    return ""


def download_image_as_file_id(image_url, chat_id):
    """Safely download a real image, upload it to Telegram, and return its file_id."""
    if not valid_http_url(image_url):
        raise ValueError("Invalid image URL")

    max_bytes = 9 * 1024 * 1024
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; MyCiniSpotBot/1.0)",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    response = None
    try:
        response = requests.get(
            image_url,
            headers=headers,
            timeout=(5, 20),
            stream=True,
            allow_redirects=True,
        )
        response.raise_for_status()

        final_url = getattr(response, "url", "") or image_url
        if not valid_http_url(final_url):
            raise ValueError("Image redirect ended at an invalid URL")

        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    raise ValueError("Image exceeds the 9 MB download limit")
            except ValueError as exc:
                if "limit" in str(exc):
                    raise
                raise ValueError("Invalid image Content-Length header") from exc

        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("Image exceeds the 9 MB download limit")
            chunks.append(chunk)
        content = b"".join(chunks)
        if not content:
            raise ValueError("Downloaded image is empty")

        image_format = detect_image_format(content)
        if image_format not in ("jpeg", "png", "gif", "webp"):
            content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            raise ValueError(
                "Downloaded content is not a supported JPEG/PNG/GIF/WEBP image "
                f"(Content-Type: {content_type or 'unknown'})"
            )

        # Require a minimally complete file signature/container, not just a MIME label.
        if image_format == "jpeg" and (len(content) < 4 or not content.endswith(b"\xff\xd9")):
            raise ValueError("JPEG image is incomplete or corrupted")
        if image_format == "png" and (len(content) < 33 or b"IHDR" not in content[:32] or not content.endswith(b"IEND\xaeB`\x82")):
            raise ValueError("PNG image is incomplete or corrupted")
        if image_format == "gif" and len(content) < 14:
            raise ValueError("GIF image is incomplete or corrupted")
        if image_format == "webp" and len(content) < 16:
            raise ValueError("WEBP image is incomplete or corrupted")

        # Decode the image rather than trusting the file signature alone. Convert
        # GIF/WEBP/PNG to JPEG for reliable Telegram photo preview compatibility.
        try:
            from PIL import Image
            image = Image.open(BytesIO(content))
            image.verify()
            image = Image.open(BytesIO(content))
            image.seek(0)
            image.load()
            if image.width * image.height > 40_000_000:
                raise ValueError("Image dimensions exceed 40 megapixels")
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            photo_file = BytesIO()
            image.save(photo_file, format="JPEG", quality=92, optimize=True)
            photo_file.seek(0)
            photo_file.name = "movie_poster.jpg"
        except ImportError as exc:
            raise RuntimeError("Pillow is required for full image validation; install Pillow") from exc
        except Exception as exc:
            raise ValueError(f"Image decode/validation failed: {exc}") from exc
        if photo_file.getbuffer().nbytes > max_bytes:
            raise ValueError("Validated JPEG exceeds Telegram upload limit")
        photo = bot.send_photo(chat_id, photo_file, caption="✅ Poster image selected")
        if not getattr(photo, "photo", None):
            raise RuntimeError("Telegram accepted the upload but returned no photo sizes")
        file_id = photo.photo[-1].file_id
        if not file_id:
            raise RuntimeError("Telegram did not return a usable photo file_id")
        # The temporary upload exists only to obtain a reusable Telegram file_id.
        # Remove it from the admin chat so automatic poster lookup stays tidy.
        try:
            bot.delete_message(chat_id, photo.message_id)
        except Exception as cleanup_exc:
            log.info("Temporary poster upload cleanup skipped: %s", cleanup_exc)
        return file_id
    finally:
        if response is not None:
            response.close()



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
    except Exception as exc:
        log.exception("TMDB detail failed")
        if "notify_admin_error" in globals():
            notify_admin_error("TMDB API", exc, "TMDB detail")
        return {}


def auto_find_poster(post, chat_id):
    """Find a title/year-matched poster: TMDB first, then free image search."""
    if post.get("poster"):
        return True
    query = clean_search_title(post.get("title", "")).strip()
    if not query or query == "Untitled":
        log.warning("Poster not searched: movie/series title is empty")
        return False

    wanted_year = str(post.get("year", "")).strip()
    kind = post.get("kind", "movie")
    search_query = f"{query} {wanted_year}".strip() if wanted_year else query

    # TMDB is the preferred source when an API key is configured.
    if TMDB_API_KEY:
        try:
            results, _ = tmdb_search(search_query, kind, 1)
            title_key = normalized_title(query)
            exact_title = [item for item in results if normalized_title(item.get("title", "")) == title_key]
            # Avoid attaching a poster for a different film returned by a fuzzy search.
            candidates = exact_title
            if wanted_year:
                exact_year = [item for item in candidates if str(item.get("year", "")) == wanted_year]
                # Do not silently attach a poster for a different release year.
                candidates = exact_year
            for item in candidates:
                poster_url = item.get("poster", "")
                if not poster_url:
                    continue
                try:
                    post["poster"] = download_image_as_file_id(poster_url, chat_id)
                    post["poster_type"] = "telegram"
                except Exception:
                    log.exception("TMDB poster download/upload failed for %s (%s)", query, wanted_year or "year N/A")
                    continue
                post["tmdb_id"] = item.get("id")
                post["tmdb_title"] = item.get("title", "")
                if not post.get("year") and item.get("year"):
                    post["year"] = item["year"]
                log.info("TMDB poster uploaded successfully: %s (%s)", query, wanted_year or item.get("year", "year N/A"))
                return True
            log.warning("TMDB returned no exact poster match for %s (%s)", query, wanted_year or "year N/A")
        except Exception:
            log.exception("TMDB automatic poster lookup failed for %s", query)
    else:
        log.info("TMDB_API_KEY is missing; using free image search for %s", query)

    # Free image search fallback is also used when TMDB has no exact match or its image fails.
    try:
        suffix = " web series poster" if kind == "tv" else " movie poster"
        fallback_query = f"{query} {wanted_year}{suffix}".strip()
        image_results = free_image_search(fallback_query, 5)
        for item in image_results:
            try:
                post["poster"] = download_image_as_file_id(item["image"], chat_id)
                post["poster_type"] = "telegram"
                log.info("Free image-search poster uploaded: %s (%s)", query, wanted_year or "year N/A")
                return True
            except Exception:
                log.exception("Free image candidate upload failed; trying next candidate")
    except Exception:
        log.exception("Free automatic poster lookup failed for %s", query)

    log.warning("No poster found for %s (%s, %s)", query, wanted_year or "year N/A", kind)
    return False



def caption(p):
    """Build a safe, de-duplicated caption with optional admin customisation."""
    # Daily release reports are generated internally with escaped HTML fields.
    # Preserve their designed formatting when publishing as a normal pending post.
    report_html = str(p.get("report_html", "") or "").strip()
    if p.get("is_daily_release_report") and report_html:
        return report_html[:3900]
    custom = str(p.get("custom_caption", "") or "").strip()
    if custom:
        # Custom captions are plain text by default; escape HTML to avoid broken markup.
        return esc(custom)[:1024]

    lines = [f"🎬 <b>TITLE : {esc(clean_caption_value(p.get('title'), 'title'))}</b>"]
    fields = [
        ("year", "📅 <b>YEAR : {}</b>"),
        ("imdb_rating", "⭐ <b>IMDb : {}</b>"),
        ("audio", "🔊 <b>AUDIO : {}</b>"),
        ("quality", "💿 <b>QUALITY : {}</b>"),
        ("season", "📺 <b>SEASON : {}</b>"),
        ("episode", "🎞️ <b>EPISODE : {}</b>"),
        ("file_size", "📦 <b>SIZE : {}</b>"),
        ("duration", "⏱️ <b>DURATION : {}</b>"),
        ("subtitles", "💬 <b>SUBTITLE : {}</b>"),
    ]
    for key, template in fields:
        value = str(p.get(key, "") or "").strip()
        if value:
            lines.append(template.format(esc(value)))

    footer = p.get("footer_text")
    if footer is not None and not str(footer).strip():
        footer = None
    uploaded = p.get("uploaded_by") or BRAND
    hashtags = p.get("hashtags")
    default_footer = [
        "━━━━━━━━━━━━━━",
        f"ᴜᴩʟᴏᴀᴅᴇᴅ ʙʏ {esc(uploaded)}",
        "ᴅɪʀᴇᴄᴛ ғɪʟᴇs • ᴏɴʟɪɴᴇ • ꜰᴀsᴛ ᴅᴏᴡɴʟᴏᴀᴅ",
        "🏮 sʜᴀʀᴇ ᴡɪᴛʜ ғʀɪᴇɴᴅs...",
        "━━━━━━━━━━━━━━",
        "<b>#FastDownload ⚡</b>",
    ]
    if footer is None:
        lines.extend(default_footer)
    else:
        lines.extend(["━━━━━━━━━━━━━━", esc(footer)])
        if uploaded:
            lines.append("ᴜᴩʟᴏᴀᴅᴇᴅ ʙʏ " + esc(uploaded))
        if hashtags:
            lines.append(esc(hashtags))
    if hashtags and footer is None:
        lines.append(esc(hashtags))
    return "\n".join(lines)[:1024]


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
        if p.get("single_file") and "#single_file" not in label.lower():
            label = f"{label} [ #single_file ]"
        buttons.append(types.InlineKeyboardButton(label[:60], url=item["url"]))

    if is_series:
        # Web series: show each download button on its own row.
        for button in buttons:
            kb.row(button)
    else:
        # Movies: keep the existing two-buttons-per-row layout.
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i:i + 2])

    guide_urls = p.get("how_to_urls") or ([p.get("how_to_url")] if p.get("how_to_url") else [])
    for guide_url in guide_urls:
        if valid_http_url(guide_url):
            kb.row(types.InlineKeyboardButton("🎬 HOW TO DOWNLOAD 🎬", url=guide_url))
    if valid_http_url(p.get("whatsapp_url", "")):
        kb.row(types.InlineKeyboardButton("💗 WHATSAPP CHANNEL 💗", url=p["whatsapp_url"]))
    return kb






def preview_keyboard(pid):
    # Load the pending post locally; avoid NameError when building preview buttons.
    p = PENDING.get(pid) or {}
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("✏️ Edit All", callback_data=f"features:{pid}"),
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
    poster_options = p.get("poster_options") or []
    if len(poster_options) > 1:
        kb.row(
            types.InlineKeyboardButton("⬅️ Previous Image", callback_data=f"posterprev:{pid}"),
            types.InlineKeyboardButton("Next Image ➡️", callback_data=f"posternext:{pid}")
        )
        kb.row(types.InlineKeyboardButton("✅ Select This Poster", callback_data=f"posterselect:{pid}"))
    kb.row(
        types.InlineKeyboardButton("🖼 Change Poster", callback_data=f"poster:{pid}"),
        types.InlineKeyboardButton("👁 Preview Again", callback_data=f"preview:{pid}")
    )
    kb.row(
        types.InlineKeyboardButton("⏰ Schedule Publish", callback_data=f"scheduleui:{pid}"),
        types.InlineKeyboardButton("❌ Reject Post", callback_data=f"reject:{pid}")
    )
    kb.add(types.InlineKeyboardButton("🚀 Publish Now", callback_data=f"approve:{pid}"))
    return kb


def _edit_ui(chat_id, message_id, text, reply_markup=None, has_photo=False):
    """Edit the correct Telegram field for the existing preview message type."""
    if has_photo:
        # pyTelegramBotAPI signature is edit_message_caption(caption, chat_id=..., message_id=...).
        return bot.edit_message_caption(
            caption=text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
    # Text-only messages must be edited through edit_message_text.
    return bot.edit_message_text(
        text=text,
        chat_id=chat_id,
        message_id=message_id,
        reply_markup=reply_markup,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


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
                _edit_ui(chat_id, int(message_id), text, keyboard, has_photo=bool(p.get("ui_has_photo")))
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
    kb.add(types.InlineKeyboardButton("🎨 Complete Caption & Extra Editor", callback_data=f"features:{pid}"))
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

def publish_to_channel(p, selected_targets=None):
    """Publish only to the destinations explicitly selected by the admin."""
    targets = list(dict.fromkeys(selected_targets or []))
    if not targets:
        raise RuntimeError("ஒரு Target Channel-ஐயாவது தேர்வு செய்யுங்கள்.")
    cap = caption(p)
    kb = download_keyboard(p)
    results = []
    for target in targets:
        if p.get("poster"):
            try:
                sent = telegram_api_retry(bot.send_photo, target, p["poster"], caption=cap, reply_markup=kb)
            except Exception:
                log.exception("Poster publish failed for %s; falling back to text", target)
                sent = telegram_api_retry(bot.send_message, target, cap, reply_markup=kb, disable_web_page_preview=True)
        else:
            sent = telegram_api_retry(bot.send_message, target, cap, reply_markup=kb, disable_web_page_preview=True)
        sticker_message_id = None
        if STICKER_FILE_ID:
            try:
                sticker_msg = telegram_api_retry(bot.send_sticker, target, STICKER_FILE_ID)
                sticker_message_id = sticker_msg.message_id
            except Exception:
                log.exception("Sticker send failed for %s", target)
        results.append({"chat_id": target, "message_id": sent.message_id,
                        "sticker_message_id": sticker_message_id})
    return results



EDIT_FIELDS = {
    "title": "🎬 Title", "year": "📅 Year", "audio": "🔊 Audio", "quality": "💿 Quality",
    "footer_text": "📝 Footer Text", "uploaded_by": "👤 Uploaded By", "hashtags": "#️⃣ Hashtags",
    "custom_caption": "🧾 Full Caption", "season": "📺 Season", "episode": "🎞️ Episode",
    "file_size": "📦 File Size", "duration": "⏱️ Duration", "subtitles": "💬 Subtitle Details",
}


def feature_keyboard(pid, target="pending"):
    kb = types.InlineKeyboardMarkup(row_width=2)
    for key, label in EDIT_FIELDS.items():
        kb.add(types.InlineKeyboardButton(label, callback_data=f"fedit:{target}:{pid}:{key}"))
    post = PENDING.get(pid, {}) if target == "pending" else PUBLISHED.get(pid, {}).get("post", {})
    single = bool(post.get("single_file"))
    kb.row(types.InlineKeyboardButton("✅ #Single_File ON" if single else "➕ #Single_File OFF", callback_data=f"ftoggle:{target}:{pid}:single_file"))
    kb.row(types.InlineKeyboardButton("🔃 Sort Quality", callback_data=f"faction:{target}:{pid}:sort"),
           types.InlineKeyboardButton("🧹 Remove Duplicates", callback_data=f"faction:{target}:{pid}:dedup"))
    kb.row(types.InlineKeyboardButton("♻️ Reset Default Caption", callback_data=f"faction:{target}:{pid}:resetcaption"),
           types.InlineKeyboardButton("🧽 Fix Duplicate Caption", callback_data=f"faction:{target}:{pid}:fixcaption"))
    kb.add(types.InlineKeyboardButton("🔗 Edit Links", callback_data=(f"links:{pid}" if target == "pending" else f"publinks:{pid}")))
    kb.add(types.InlineKeyboardButton("🔍 Check Dead Links", callback_data=f"deadcheck:{pid}"))
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=(f"preview:{pid}" if target == "pending" else f"pubopen:{pid}")))
    return kb


def normalize_links(post):
    seen = set(); kept = []
    for item in post.get("links", []) or []:
        url = str(item.get("url", "")).strip()
        if not url or url in seen or not valid_http_url(url):
            continue
        seen.add(url)
        kept.append(item)
    post["links"] = kept
    return post


def sort_post_qualities(post):
    normalize_links(post)
    post["links"].sort(key=lambda item: (episode_number(item.get("label")) or 0, quality_rank(item)[0]))
    return post


def published_edit_preview(chat_id, pid, working_post):
    rec = PUBLISHED.get(pid)
    if not rec:
        return
    rec["edit_draft"] = working_post
    save_pending()
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("✅ Confirm & Update", callback_data=f"pubeditconfirm:{pid}"),
           types.InlineKeyboardButton("❌ Discard", callback_data=f"pubeditdiscard:{pid}"))
    preview = "👁️ <b>UPDATED POST PREVIEW</b>\n\n" + caption(working_post)
    if working_post.get("poster"):
        try:
            bot.send_photo(chat_id, working_post["poster"], caption=preview, reply_markup=kb)
            return
        except Exception:
            log.exception("Could not render staged edit preview with poster")
    bot.send_message(chat_id, preview, reply_markup=kb, disable_web_page_preview=True)


def commit_published_edit(pid):
    rec = PUBLISHED.get(pid)
    if not rec or not rec.get("edit_draft"):
        raise ValueError("No staged edit found")
    old_post = copy.deepcopy(rec.get("post", {}))
    new_post = copy.deepcopy(rec["edit_draft"])
    rec["post"] = new_post
    try:
        updated = edit_published_message(pid)
    except Exception:
        rec["post"] = old_post
        save_pending()
        raise
    rec.pop("edit_draft", None)
    rec["updated_at"] = int(time.time())
    save_pending()
    return updated

def ist_now():
    return datetime.now(IST)


def post_schedule_keyboard(pid):
    rec = PUBLISHED.get(pid, {})
    now = ist_now()
    delete_at = rec.get("auto_delete_at")
    reminder_at = rec.get("repost_reminder_at")
    delete_status = (datetime.fromtimestamp(delete_at, IST).strftime("%d-%m %I:%M %p") if delete_at else "OFF")
    reminder_status = (datetime.fromtimestamp(reminder_at, IST).strftime("%d-%m %I:%M %p") if reminder_at else "OFF")
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("🗑 Delete: 6 Hours", callback_data=f"autodel:{pid}:6"),
           types.InlineKeyboardButton("🗑 Delete: 12 Hours", callback_data=f"autodel:{pid}:12"))
    kb.row(types.InlineKeyboardButton("🗑 Delete: 24 Hours", callback_data=f"autodel:{pid}:24"),
           types.InlineKeyboardButton("🗑 Delete: 48 Hours", callback_data=f"autodel:{pid}:48"))
    kb.add(types.InlineKeyboardButton("✏️ Custom Delete Hours", callback_data=f"autodelcustom:{pid}"))
    kb.row(types.InlineKeyboardButton("🔔 Repost Reminder ON" if reminder_at else "🔕 Repost Reminder OFF", callback_data=f"remindtoggle:{pid}"),
           types.InlineKeyboardButton("⏰ Set Reminder Time", callback_data=f"remindtime:{pid}"))
    kb.add(types.InlineKeyboardButton("❌ Turn Auto Delete OFF", callback_data=f"autodeloff:{pid}"))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Post", callback_data=f"pubopen:{pid}"))
    text = ("⏱ <b>POST AUTO DELETE & REMINDER</b>\n\n"
            f"🕒 Current India Time: <b>{now.strftime('%d-%m-%Y %I:%M:%S %p')}</b>\n"
            f"🗑 Auto Delete: <b>{delete_status}</b>\n"
            f"🔔 Repost Reminder: <b>{reminder_status}</b>\n\n"
            "🤖 Automatic Repost: <b>OFF</b> (Bot repost செய்யாது)\n"
            "📢 Reminder வந்தால் நீங்களே Repost செய்யலாம்.\n\n"
            "Delete நேரத்தைத் தேர்வு செய்யுங்கள் அல்லது Custom Hours அமைக்கவும்.")
    return text, kb


def delete_published_copies(pid):
    rec = PUBLISHED.get(pid)
    if not rec:
        return 0
    destinations = rec.get("messages") or [{"chat_id": rec.get("channel_id"), "message_id": rec.get("message_id")}]
    failures = []
    deleted = 0
    for dest in destinations:
        for key in ("message_id", "sticker_message_id"):
            mid = dest.get(key)
            if not mid:
                continue
            try:
                bot.delete_message(dest.get("chat_id"), int(mid))
                deleted += 1
            except Exception as exc:
                log.warning("Auto-delete failed for %s/%s: %s", pid, mid, exc)
                failures.append(str(exc))
    if failures:
        # Keep the message references and retry later; channel permissions may be fixed.
        rec["auto_delete_at"] = int(time.time()) + 300
        rec["auto_delete_last_error"] = failures[-1][:500]
        save_pending()
        return -1
    rec["auto_deleted"] = True
    rec["auto_deleted_at"] = int(time.time())
    rec["auto_delete_at"] = None
    rec["messages"] = []
    save_pending()
    return deleted


def schedule_worker():
    """Run due one-shot reminders and per-post auto-deletes; persisted timestamps survive restarts."""
    while True:
        try:
            now = int(time.time())
            # Scheduled pending posts: publish to their chosen targets at the requested IST time.
            for scheduled_pid, scheduled_post in list(PENDING.items()):
                if scheduled_pid in PUBLISH_TASKS:
                    continue
                due = scheduled_post.get("scheduled_at")
                retry_at = scheduled_post.get("scheduled_retry_at", due)
                if due and retry_at and int(retry_at) <= now:
                    targets = list(dict.fromkeys(scheduled_post.get("selected_targets") or TARGETS))
                    sent, failed = [], []
                    for target in targets:
                        if any(str(x.get("chat_id")) == str(target)
                               for x in PUBLISHED.get(scheduled_pid, {}).get("messages", [])):
                            continue
                        try:
                            sent.extend(publish_to_channel(scheduled_post, [target]))
                        except Exception as exc:
                            failed.append((target, str(exc)))
                            notify_admin_error("Scheduled Publish", exc, str(target))
                    if sent:
                        existing = PUBLISHED.get(scheduled_pid, {})
                        combined = list(existing.get("messages", [])) + sent
                        PUBLISHED[scheduled_pid] = {
                            "post": json.loads(json.dumps(scheduled_post)),
                            "channel_id": combined[0]["chat_id"],
                            "message_id": combined[0]["message_id"],
                            "messages": combined,
                            "target_channels": list(dict.fromkeys(
                                existing.get("target_channels", []) + [x["chat_id"] for x in sent])),
                            "published_at": existing.get("published_at", now),
                            "auto_delete_at": existing.get("auto_delete_at"),
                            "repost_reminder_at": existing.get("repost_reminder_at"),
                            "auto_deleted": False,
                            "repost_reminder_sent": False
                        }
                    completed_ids = {str(x.get("chat_id")) for x in PUBLISHED.get(scheduled_pid, {}).get("messages", [])}
                    remaining_targets = [x for x in targets if str(x) not in completed_ids]
                    if remaining_targets:
                        scheduled_post["selected_targets"] = remaining_targets
                        scheduled_post["scheduled_retry_at"] = now + 300
                        save_pending()
                        try:
                            bot.send_message(ADMIN_ID,
                                f"⚠️ <b>SCHEDULED POST PARTIAL</b>\n{esc(scheduled_post.get('title'))}\n"
                                f"Failed targets: {esc(', '.join(map(str, remaining_targets)))}\n5 நிமிடத்தில் retry செய்யப்படும்.")
                        except Exception:
                            log.exception("Scheduled partial-publish notification failed")
                    else:
                        PENDING.pop(scheduled_pid, None)
                        save_pending()
                        try:
                            bot.send_message(ADMIN_ID,
                                f"🟢 <b>SCHEDULED POST PUBLISHED</b>\n{esc(scheduled_post.get('title'))}\n"
                                f"Targets: {len(targets)}")
                        except Exception:
                            log.exception("Scheduled publish notification failed")
            for pid, rec in list(PUBLISHED.items()):
                delete_at = rec.get("auto_delete_at")
                if delete_at and int(delete_at) <= now and not rec.get("auto_deleted"):
                    title = rec.get("post", {}).get("title", "Post")
                    count = delete_published_copies(pid)
                    try:
                        if count < 0:
                            bot.send_message(ADMIN_ID, f"⚠️ <b>AUTO DELETE RETRY</b>\n🎬 {esc(title)}\nChannel-ல் Delete செய்ய முடியவில்லை. Admin permission சரிபார்க்கவும். 5 நிமிடத்தில் மீண்டும் முயற்சிக்கும்.")
                        else:
                            bot.send_message(ADMIN_ID, f"🗑 <b>POST AUTO DELETED</b>\n🎬 {esc(title)}\n✅ Delete process completed.\nDeleted messages: {count}")
                    except Exception:
                        log.exception("Could not notify admin about auto-delete")
                reminder_at = rec.get("repost_reminder_at")
                if reminder_at and int(reminder_at) <= now and not rec.get("repost_reminder_sent"):
                    title = rec.get("post", {}).get("title", "Post")
                    try:
                        bot.send_message(ADMIN_ID,
                            f"🔔 <b>REPOST REMINDER</b>\n🎬 {esc(title)}\n\n"
                            "📢 இந்த Post-ஐ மீண்டும் Repost செய்ய வேண்டிய நேரம்.\n"
                            "⚠️ Bot தானாக Repost செய்யாது; நீங்களே Repost செய்யுங்கள்.")
                        rec["repost_reminder_sent"] = True
                        save_pending()
                    except Exception:
                        log.exception("Could not send repost reminder")
        except Exception:
            log.exception("Post schedule worker error")
        time.sleep(20)


def published_keyboard(pid):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("✏️ Edit All", callback_data=f"pubfeatures:{pid}"),
           types.InlineKeyboardButton("🔗 Edit Links", callback_data=f"publinks:{pid}"))
    kb.row(types.InlineKeyboardButton("🖼 Change Poster", callback_data=f"pubposter:{pid}"),
           types.InlineKeyboardButton("🔄 Refresh Post", callback_data=f"pubrefresh:{pid}"))
    kb.row(types.InlineKeyboardButton("⏱ Auto Delete / Reminder", callback_data=f"postschedule:{pid}"))
    kb.row(types.InlineKeyboardButton("🎯 Change Targets", callback_data=f"pubtargets:{pid}"),
           types.InlineKeyboardButton("🗑 Delete Published", callback_data=f"pubdeleteask:{pid}"))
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
    """Refresh the original post in every destination; never send a replacement post."""
    record = PUBLISHED.get(pid)
    if not record:
        raise ValueError("Published record not found")
    post = record.get("post", {})
    cap = caption(post)
    markup = download_keyboard(post)
    poster = post.get("poster", "")
    destinations = record.get("messages") or [{
        "chat_id": record.get("channel_id", CHANNEL_ID),
        "message_id": record.get("message_id")
    }]
    errors = []
    updated = 0

    for destination in destinations:
        chat_id = destination.get("chat_id")
        message_id = destination.get("message_id")
        if not chat_id or not message_id:
            continue
        try:
            if poster:
                try:
                    media = types.InputMediaPhoto(media=poster, caption=cap, parse_mode="HTML")
                    bot.edit_message_media(media, chat_id, int(message_id), reply_markup=markup)
                    updated += 1
                    continue
                except Exception:
                    log.info("Media edit unavailable for %s/%s; trying caption/text", chat_id, message_id)
            try:
                bot.edit_message_caption(chat_id=chat_id, message_id=int(message_id),
                                         caption=cap, reply_markup=markup, parse_mode="HTML")
            except Exception:
                bot.edit_message_text(cap, chat_id=chat_id, message_id=int(message_id),
                                      reply_markup=markup, parse_mode="HTML",
                                      disable_web_page_preview=True)
            updated += 1
        except Exception as exc:
            errors.append(f"{chat_id}/{message_id}: {exc}")
            log.exception("Could not edit published post %s in %s", pid, chat_id)

    if updated == 0:
        raise RuntimeError("Published post could not be edited: " + "; ".join(errors))
    if errors:
        log.warning("Published post %s updated in %s destination(s); failures: %s", pid, updated, "; ".join(errors))
    return updated

def only_admin(call):
    return bool(call.from_user and call.from_user.id == ADMIN_ID)


@bot.message_handler(commands=["addtarget"])
def add_target(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")

    # Accept multiple /addtarget commands or IDs in one message, one per line.
    raw = message.text or ""
    values = re.findall(r"-100\d+|@[A-Za-z0-9_]+", raw)
    # Also accept a single bare numeric chat ID after the command.
    if not values:
        tail = raw.partition(" ")[2].strip()
        if tail and re.fullmatch(r"-?\d+", tail):
            values = [tail]

    if not values:
        return bot.reply_to(
            message,
            "பயன்பாடு:\n/addtarget -1001234567890\n/addtarget -1002345678901\n/addtarget -1003456789012\n\nஒரே message-ல் பல ID-களை அனுப்பலாம்."
        )

    added, duplicates = [], []
    for value in values:
        value = value.strip()
        if value in TARGETS:
            duplicates.append(value)
            continue
        TARGETS.append(value)
        added.append(value)
        # Resolve and cache its display name for /targets and the publish picker.
        target_display_name(value)

    if added or duplicates:
        save_config()

    lines = ["✅ <b>Bulk Target Add Result</b>"]
    if added:
        lines.append(f"\n<b>Added: {len(added)}</b>")
        for value in added:
            lines.append(f"• {esc(target_display_name(value))} — <code>{esc(value)}</code>")
    if duplicates:
        lines.append(f"\n⏭ <b>Already Exists: {len(duplicates)}</b>")
        for value in duplicates:
            lines.append(f"• <code>{esc(value)}</code>")
    lines.append(f"\n📢 Total Targets: <b>{len(TARGETS)}</b>")
    lines.append("\nபெயர் கிடைக்கவில்லை என்றால் Bot-ஐ அந்த Channel-ல் Admin ஆக சேர்க்கவும்.")
    bot.reply_to(message, "\n".join(lines))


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
    target_rows = []
    for i, x in enumerate(TARGETS):
        d = check_target_diagnostic(x)
        target_rows.append(
            f"{i+1}. <b>{esc(d['name'] or 'பெயர் கிடைக்கவில்லை')}</b>\n"
            f"   <code>{esc(x)}</code> — {esc(d['error'] or 'OK')}"
        )
    lines = "\n".join(target_rows) or "இன்னும் Destination இல்லை."
    bot.reply_to(
        message,
        "📢 <b>Publish Destinations</b>\n" + lines +
        "\n\nBulk Add: ஒரே message-ல் பல /addtarget ID-களை அனுப்பலாம்.\n/removetarget -100xxxxxxxxxx"
    )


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


@bot.message_handler(commands=["id"])
def show_chat_id(message):
    """Show the current chat ID so admins can verify group/channel destinations."""
    chat = message.chat
    chat_title = getattr(chat, "title", None) or getattr(chat, "username", None) or "Private Chat"
    chat_type = getattr(chat, "type", "unknown")
    response = (
        "🆔 <b>Chat Information</b>\n\n"
        f"📌 Chat ID: <code>{chat.id}</code>\n"
        f"💬 Type: <code>{esc(chat_type)}</code>\n"
        f"🏷️ Name: {esc(chat_title)}"
    )
    if message.from_user:
        response += f"\n👤 Your User ID: <code>{message.from_user.id}</code>"
    bot.reply_to(message, response)


@bot.message_handler(commands=["start", "help"])
def start(message):
    if message.from_user:
        USER_REGISTRY[str(message.from_user.id)] = {"id": message.from_user.id, "username": message.from_user.username or "", "first_name": message.from_user.first_name or "", "last_seen": int(time.time())}
        save_config()
        if str(message.from_user.id) in BLOCKED_USERS:
            return bot.reply_to(message, "⛔ இந்த Bot-ஐ பயன்படுத்த உங்களுக்கு அனுமதி இல்லை.")
    bot.reply_to(
        message,
        "🎬 <b>My Cini Spot Preview Bot Ready!</b>\n\n"
        "Movie / Web Series details + Download links அனுப்புங்கள்.\n"
        "முதலில் Preview வரும். Edit செய்து சரிபார்த்த பிறகு Approve கொடுக்கலாம்.\n\n"
        "Admin: /today /posts /stats /targets /checktargets /status /pendingids /schedulepost /unschedule /addtarget /removetarget /panel /backup /restore /checklinks /users /blockuser /unblockuser"
    )


@bot.message_handler(commands=["stats"])
def stats(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    total_links = sum(len(x.get("links", [])) for x in PENDING.values()) + sum(len(x.get("post", {}).get("links", [])) for x in PUBLISHED.values())
    bot.reply_to(message,
        "📊 <b>My Cini Spot Bot Statistics</b>\n\n"
        f"📝 Pending Posts: <b>{len(PENDING)}</b>\n"
        f"📤 Published Posts: <b>{len(PUBLISHED)}</b>\n"
        f"📢 Configured Targets: <b>{len(TARGETS)}</b>\n"
        f"🔗 Stored Download Links: <b>{total_links}</b>")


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
        bot.reply_to(message, "↩️ Edit cancelled. பழைய Channel Post மாற்றப்படவில்லை.")
    else:
        bot.reply_to(message, "❎ Edit cancelled.")



def process_post_message(message, post_text, photo_file_id=""):
    if not message.from_user or message.from_user.is_bot:
        return
    try:
        uid = str(message.from_user.id)
        USER_REGISTRY[uid] = {"id": message.from_user.id, "username": message.from_user.username or "", "first_name": message.from_user.first_name or "", "last_seen": int(time.time())}
        if uid in BLOCKED_USERS:
            bot.reply_to(message, "⛔ இந்த Bot-ஐ பயன்படுத்த உங்களுக்கு அனுமதி இல்லை.")
            return
        # Handle manual poster upload requested from Change Poster.
        state = USER_DRAFT.get(str(message.chat.id))
        if state and state.get("waiting") and message.from_user.id == ADMIN_ID:
            pid = state.get("pid")
            action = state.get("action")
            if action == "manual_poster_search":
                if photo_file_id or not (post_text or "").strip():
                    bot.reply_to(message, "Movie title + year அனுப்புங்கள். /cancel - Cancel")
                    return
                search_term = (post_text or "").strip()
                results = free_image_search(search_term + " movie poster", 10)
                if not results:
                    bot.reply_to(message, "❌ Manual poster search-ல் படம் கிடைக்கவில்லை.")
                    return
                IMAGE_CACHE[pid] = results
                USER_DRAFT.pop(str(message.chat.id), None)
                kb = types.InlineKeyboardMarkup(row_width=1)
                for idx, item in enumerate(results):
                    kb.add(types.InlineKeyboardButton(
                        f"🖼 {idx+1}. {item.get('source','Image')}"[:60],
                        callback_data=f"imgchoose:{pid}:{idx}"
                    ))
                kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"poster:{pid}"))
                if pid in PENDING:
                    render_screen(message.chat.id, pid,
                                  f"🔍 <b>Manual Poster Search</b>\n{esc(search_term)}\nபடத்தை தேர்வு செய்யுங்கள்:",
                                  kb)
                else:
                    bot.send_message(message.chat.id, "Draft not found; மீண்டும் முயற்சிக்கவும்.")
                return

            if action == "manual_poster" and state.get("target") != "published":
                if not photo_file_id:
                    bot.reply_to(message, "🖼 ஒரு Photo அனுப்புங்கள். /cancel - Cancel")
                    return
                if pid in PENDING:
                    PENDING[pid]["poster"] = photo_file_id
                    PENDING[pid]["poster_type"] = "telegram"
                    PENDING[pid].pop("poster_options", None)
                    PENDING[pid].pop("poster_index", None)
                    save_pending()
                    USER_DRAFT.pop(str(message.chat.id), None)
                    send_preview(message.chat.id, pid)
                    return
                USER_DRAFT.pop(str(message.chat.id), None)
                bot.reply_to(message, "⚠️ இந்த Draft கிடைக்கவில்லை. /posts-ல் மீண்டும் தேர்வு செய்து Poster Upload செய்யுங்கள்.")
                return

            # Schedule a pending post from its inline preview (IST, YYYY-MM-DD HH:MM).
            if action == "schedule_time" and pid in PENDING and post_text:
                try:
                    local_dt = datetime.strptime(post_text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=IST)
                    if local_dt.timestamp() <= time.time():
                        raise ValueError("Future time required")
                    if not PENDING[pid].get("links"):
                        raise ValueError("At least one download link is required")
                    PENDING[pid]["scheduled_at"] = int(local_dt.timestamp())
                    PENDING[pid]["scheduled_retry_at"] = int(local_dt.timestamp())
                    PENDING[pid]["selected_targets"] = list(PENDING[pid].get("selected_targets") or TARGETS)
                    if not PENDING[pid]["selected_targets"]:
                        raise ValueError("Add target channels first with /addtarget")
                    save_pending()
                    USER_DRAFT.pop(str(message.chat.id), None)
                    bot.reply_to(message, f"⏰ <b>Scheduled successfully</b>\n🎬 {esc(PENDING[pid].get('title'))}\n📅 {local_dt.strftime('%d-%m-%Y %I:%M %p')} IST\n📢 Targets: {len(PENDING[pid]['selected_targets'])}")
                    send_preview(message.chat.id, pid)
                except Exception as exc:
                    bot.reply_to(message, "❌ Date/time சரிபார்க்கவும். Format: <code>2026-12-05 20:30</code> (IST).\n" + esc(exc))
                return

            # Per-post scheduling settings (custom delete hours / reminder clock time).
            if state.get("target") == "post_settings" and pid in PUBLISHED and post_text:
                value = post_text.strip()
                rec = PUBLISHED[pid]
                if action == "delete_hours":
                    try:
                        hours = float(value)
                        if not (0.1 <= hours <= 8760): raise ValueError()
                    except Exception:
                        bot.reply_to(message, "1 முதல் 8760 வரை மணி நேரம் அனுப்புங்கள். உதா: 36")
                        return
                    rec["auto_delete_at"] = int(time.time() + hours * 3600)
                    rec["auto_delete_hours"] = hours
                    rec["auto_deleted"] = False
                elif action == "reminder_time":
                    try:
                        parsed = datetime.strptime(value, "%H:%M").time()
                        now_dt = ist_now()
                        due = datetime.combine(now_dt.date(), parsed, tzinfo=IST)
                        if due <= now_dt: due += timedelta(days=1)
                    except Exception:
                        bot.reply_to(message, "24-hour format-ல் நேரம் அனுப்புங்கள். உதா: 23:00")
                        return
                    rec["repost_reminder_at"] = int(due.timestamp())
                    rec["repost_reminder_sent"] = False
                save_pending()
                USER_DRAFT.pop(str(message.chat.id), None)
                txt, kb = post_schedule_keyboard(pid)
                bot.send_message(message.chat.id, "✅ Setting சேமிக்கப்பட்டது.\n\n" + txt, reply_markup=kb)
                return

            # Published edits are staged; channel messages change only after Confirm.
            if state.get("target") == "published" and pid in PUBLISHED:
                working = copy.deepcopy(state.get("working_post") or PUBLISHED[pid].get("post", {}))
                if action == "manual_poster":
                    if not photo_file_id:
                        bot.reply_to(message, "🖼 ஒரு Photo அனுப்புங்கள். /cancel - Cancel")
                        return
                    working["poster"] = photo_file_id
                    working["poster_type"] = "telegram"
                elif post_text:
                    value = post_text.strip()
                    if action == "addlink":
                        parts = value.splitlines()
                        if len(parts) < 2 or not valid_http_url(parts[-1].strip()):
                            bot.reply_to(message, "Format:\nButton Name\nhttps://example.com/file")
                            return
                        working.setdefault("links", []).append({"label": parts[0].strip()[:60], "url": parts[-1].strip()})
                    elif action and action.startswith("editlink:"):
                        idx = int(action.split(":")[1]); parts = value.splitlines()
                        if idx >= len(working.get("links", [])) or len(parts) < 2 or not valid_http_url(parts[-1].strip()):
                            bot.reply_to(message, "Format:\nButton Name\nhttps://example.com/file")
                            return
                        working["links"][idx] = {"label": parts[0].strip()[:60], "url": parts[-1].strip()}
                    else:
                        working[action] = "" if value.lower() in ("-", "clear", "none") else value
                else:
                    return
                normalize_links(working)
                fix_duplicate_caption(working)
                USER_DRAFT.pop(str(message.chat.id), None)
                published_edit_preview(message.chat.id, pid, working)
                bot.reply_to(message, "👆 Preview பார்க்கவும். Confirm செய்த பிறகே Channel Post Update ஆகும்.")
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
                        PENDING[pid][action] = "" if value.lower() in ("-", "clear", "none") else value
                    fix_duplicate_caption(PENDING[pid])
                    save_pending()
                    USER_DRAFT.pop(str(message.chat.id), None)
                    send_preview(message.chat.id, pid)
                    return

        # New post may arrive as text-only or as a photo with caption.
        p = parse_message(post_text or "")
        try:
            attach_imdb_rating(p)
        except Exception:
            log.exception("IMDb rating lookup failed; continuing without rating")
        if photo_file_id:
            p["poster"] = photo_file_id
            p["poster_type"] = "telegram"

        existing = find_existing_post(p)
        if existing:
            target, existing_pid = existing
            with LOCK:
                if target == "pending":
                    existing_post = PENDING[existing_pid]
                    added, skipped = merge_download_links(existing_post, p)
                    if photo_file_id and not existing_post.get("poster"):
                        existing_post["poster"] = photo_file_id
                        existing_post["poster_type"] = "telegram"
                    if not existing_post.get("poster"):
                        try:
                            smart_auto_find_poster(existing_post, message.chat.id)
                        except Exception:
                            log.exception("Poster lookup failed while updating pending post; continuing without poster")
                    save_pending()
                    preview_chat = existing_post.get("ui_chat_id") or existing_post.get("submitted_chat") or message.chat.id
                    send_preview(preview_chat, existing_pid)
                    bot.reply_to(
                        message,
                        f"🔗 <b>Existing Pending Post updated</b>\n🎬 {esc(existing_post.get('title'))}\n"
                        f"✅ Links added: <b>{added}</b>\n⏭ Duplicates / filtered links skipped: <b>{skipped}</b>\n"
                        "புதிய Post உருவாக்கப்படவில்லை."
                    )
                    return

                record = PUBLISHED[existing_pid]
                existing_post = record.setdefault("post", {})
                added, skipped = merge_download_links(existing_post, p)
                if photo_file_id and not existing_post.get("poster"):
                    existing_post["poster"] = photo_file_id
                    existing_post["poster_type"] = "telegram"
                if not existing_post.get("poster"):
                    try:
                        smart_auto_find_poster(existing_post, message.chat.id)
                    except Exception:
                        log.exception("Poster lookup failed while updating published post; continuing without poster")
                save_pending()
                updated = edit_published_message(existing_pid)
                bot.reply_to(
                    message,
                    f"📤 <b>Existing Published Post updated</b>\n🎬 {esc(existing_post.get('title'))}\n"
                    f"✅ Links added: <b>{added}</b>\n⏭ Duplicates / filtered links skipped: <b>{skipped}</b>\n"
                    f"🔄 Updated destinations: <b>{updated}</b>\nபுதிய Post உருவாக்கப்படவில்லை."
                )
                return

        pid = str(int(time.time() * 1000))
        PENDING[pid] = p
        PENDING[pid]["submitted_by"] = message.from_user.id
        PENDING[pid]["submitted_chat"] = message.chat.id
        PENDING[pid]["created"] = int(time.time())
        save_pending()

        # Automatically attach a poster (TMDB first; free image search fallback).
        if not photo_file_id:
            try:
                if smart_auto_find_poster(PENDING[pid], message.chat.id):
                    try:
                        prepare_poster_carousel(PENDING[pid], message.chat.id)
                    except Exception:
                        log.exception("Poster carousel preparation failed; keeping selected poster")
                    save_pending()
            except Exception:
                # Poster search is optional; the draft must still be usable without one.
                log.exception("Automatic poster lookup failed; creating draft without a poster")

        send_preview(message.chat.id, pid)
        bot.reply_to(message, "👆 Preview வந்துவிட்டது. Poster இல்லையென்றாலும் பரவாயில்லை; Change Poster-ல் manual photo upload செய்யலாம்.")
    except Exception as exc:
        log.exception("Receiving post failed")
        notify_admin_error("Post Parsing / Processing", exc, "Incoming message")
        bot.reply_to(message, "❌ Post process செய்ய முடியவில்லை. Admin-க்கு error report அனுப்பப்பட்டுள்ளது.")


@bot.message_handler(content_types=["text"], func=lambda m: bool(m.text) and not m.text.startswith("/"))
def receive_post(message):
    process_post_message(message, message.text, "")


@bot.message_handler(content_types=["photo"])
def receive_photo_post(message):
    # If the admin is in manual-poster mode, treat this photo as the draft poster.
    # Otherwise accept a photo + caption as a normal post submission.
    photo_id = message.photo[-1].file_id if message.photo else ""
    process_post_message(message, message.caption or "", photo_id)


def _publish_selected_targets_task(pid, targets, admin_chat_id, ui_message_id):
    """Publish selected destinations in one background task and show one final result."""
    successes, failures = [], []
    try:
        with LOCK:
            post = PENDING.get(pid)
            if not post:
                return
            already_done = {str(x) for x in post.get("published_targets", [])}
        for target in targets:
            if str(target) in already_done:
                continue
            try:
                result = publish_to_channel(post, [target])
                if result:
                    successes.extend(result)
                    already_done.add(str(target))
                    with LOCK:
                        if pid in PENDING:
                            PENDING[pid]["published_targets"] = sorted(already_done)
                            save_pending()
            except Exception as exc:
                failures.append((target, str(exc)))
                log.exception("Publish failed for target %s", target)
                notify_admin_error("Publish", exc, str(target))
        with LOCK:
            current = PENDING.get(pid)
            if current is None:
                return
            if successes:
                existing = PUBLISHED.get(pid, {})
                all_messages = list(existing.get("messages", [])) + successes
                all_targets = list(dict.fromkeys(existing.get("target_channels", []) + [x["chat_id"] for x in successes]))
                PUBLISHED[pid] = {
                    "post": json.loads(json.dumps(current)),
                    "channel_id": all_messages[0]["chat_id"],
                    "message_id": all_messages[0]["message_id"],
                    "messages": all_messages,
                    "target_channels": all_targets,
                    "published_at": existing.get("published_at", int(time.time())),
                    "auto_delete_at": existing.get("auto_delete_at"),
                    "repost_reminder_at": existing.get("repost_reminder_at"),
                    "auto_deleted": False,
                    "repost_reminder_sent": existing.get("repost_reminder_sent", False)
                }
            remaining = [x for x in targets if str(x) not in already_done]
            if not remaining:
                PENDING.pop(pid, None)
            else:
                current["selected_targets"] = remaining
                current["scheduled_at"] = int(time.time()) + 300
                current["scheduled_retry_at"] = int(time.time()) + 300
            save_pending()
        report = [
            "📢 <b>PUBLISH RESULT</b>",
            f"🎬 {esc(post.get('title') or 'Post')}",
            f"✅ Successful: <b>{len(successes)}</b>",
            f"❌ Failed: <b>{len(failures)}</b>",
        ]
        for target, error in failures:
            report.append(f"\n🔴 {esc(target_display_name(target))} — <code>{esc(target)}</code>")
            report.append(f"<i>{esc(str(error)[:180])}</i>")
        if remaining:
            report.append("\n⏳ Failed channels 5 நிமிடங்களில் தானாக Retry செய்யப்படும்.")
            report.append("Channel permissions சரிபார்க்கவும்.")
            if PENDING.get(pid):
                render_screen(admin_chat_id, pid, "\n".join(report), target_selection_keyboard(pid, remaining))
        else:
            try:
                _edit_ui(admin_chat_id, ui_message_id, "\n".join(report), None,
                        has_photo=bool(post.get("ui_has_photo")))
            except Exception:
                try:
                    bot.send_message(admin_chat_id, "\n".join(report))
                except Exception:
                    log.exception("Could not deliver final publish result")
    except Exception:
        log.exception("Unified publish task crashed for %s", pid)
        notify_admin_error("Unified Publish Task", "Unexpected worker failure", pid)
        try:
            bot.send_message(admin_chat_id, "❌ Publish task-ல் பிழை. /status மூலம் சரிபார்க்கவும்.")
        except Exception:
            pass
    finally:
        PUBLISH_TASKS.discard(pid)


@bot.callback_query_handler(func=lambda c: True)
def callbacks(call):
    if not only_admin(call):
        bot.answer_callback_query(call.id, "Admin மட்டும் இந்த செயலைச் செய்யலாம்.", show_alert=True)
        return

    data = call.data or ""
    try:
        if data == "makebackup":
            bot.answer_callback_query(call.id, "Backup creating")
            send_backup(call.message.chat.id)
            return
        if data == "targetlist":
            bot.answer_callback_query(call.id)
            rows = ["📺 <b>CHANNEL / GROUP MANAGER</b>"]
            for target in TARGETS:
                rows.append(f"\n• {esc(target_display_name(target))} — <code>{esc(target)}</code>")
            rows.append("\n/addtarget ID | /removetarget ID | /targets")
            bot.send_message(call.message.chat.id, "\n".join(rows)[:4000])
            return
        if data == "schedulelist":
            bot.answer_callback_query(call.id)
            rows = ["⏰ <b>SCHEDULED POSTS</b>"]
            for pid, post in PENDING.items():
                if post.get("scheduled_at"):
                    when = datetime.fromtimestamp(int(post["scheduled_at"]), IST).strftime("%d-%m-%Y %I:%M %p")
                    rows.append(f"\n🎬 {esc(post.get('title'))} | {esc(when)} | ID <code>{esc(pid)}</code>")
            bot.send_message(call.message.chat.id, "\n".join(rows)[:4000])
            return
        if data == "healthpanel":
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, dashboard_text() + "\n\nUse /status for API health details.")
            return

        if data.startswith("scheduleui:"):
            pid = data.split(":", 1)[1]
            if pid not in PENDING:
                bot.answer_callback_query(call.id, "Pending post not found", show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)] = {"waiting": True, "pid": pid, "action": "schedule_time"}
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "⏰ <b>Schedule Publish</b>\nதேதி + நேரத்தை அனுப்புங்கள் (India time, 24-hour format).\nஉதா: <code>2026-12-05 20:30</code>\n/cancel - Cancel")
            return

        if data == "adminpanel":
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, dashboard_text(), reply_markup=admin_panel_keyboard())
            return

        if data.startswith("deadcheck:"):
            pid = data.split(":", 1)[1]
            post = PENDING.get(pid) or PUBLISHED.get(pid, {}).get("post")
            if not post:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            bot.answer_callback_query(call.id, "Link check started")
            threading.Thread(target=check_post_links, args=(call.message.chat.id, pid, copy.deepcopy(post)), daemon=True).start()
            return

        # Keep the currently displayed inline message as the draft's UI anchor.
        parts = data.split(":")
        if len(parts) > 1 and parts[1] in PENDING:
            PENDING[parts[1]]["ui_message_id"] = call.message.message_id
            PENDING[parts[1]]["ui_chat_id"] = call.message.chat.id

        if data.startswith("features:") or data.startswith("pubfeatures:"):
            is_pub = data.startswith("pubfeatures:")
            pid = data.split(":", 1)[1]
            exists = pid in PUBLISHED if is_pub else pid in PENDING
            if not exists:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id,
                     "🎨 <b>Complete Post Editor</b>\nCaption, metadata, links, quality and extra options:",
                     feature_keyboard(pid, "published" if is_pub else "pending"))
            return

        if data.startswith("fedit:"):
            _, target, pid, field = data.split(":", 3)
            if field not in EDIT_FIELDS or (pid not in PUBLISHED if target == "published" else pid not in PENDING):
                bot.answer_callback_query(call.id, "Post / field not found", show_alert=True); return
            prompts = {
                "footer_text":"புதிய Footer Text அனுப்புங்கள்:", "uploaded_by":"Uploaded By text / username அனுப்புங்கள்:",
                "hashtags":"Hashtags அனுப்புங்கள் (உதா: #Tamil #Movie):", "custom_caption":"முழு Caption-ஐ plain text ஆக அனுப்புங்கள்:",
                "season":"Season விவரம் அனுப்புங்கள்:", "episode":"Episode விவரம் அனுப்புங்கள்:",
                "file_size":"File Size அனுப்புங்கள் (உதா: 1.2GB):", "duration":"Duration அனுப்புங்கள் (உதா: 45 min):",
                "subtitles":"Subtitle விவரம் அனுப்புங்கள்:", "title":"புதிய Title அனுப்புங்கள்:", "year":"புதிய Year அனுப்புங்கள்:",
                "audio":"Audio விவரம் அனுப்புங்கள்:", "quality":"Quality விவரம் அனுப்புங்கள்:",
            }
            state = {"waiting": True, "pid": pid, "action": field, "target": target}
            if target == "published": state["working_post"] = copy.deepcopy(PUBLISHED[pid].get("post", {}))
            USER_DRAFT[str(call.message.chat.id)] = state
            kb = types.InlineKeyboardMarkup(); kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=(f"pubfeatures:{pid}" if target == "published" else f"features:{pid}")))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "✏️ <b>புதிய தகவலை அனுப்புங்கள்</b>\n" + esc(prompts[field]) + "\n\n/cancel - Cancel", kb)
            return

        if data.startswith("ftoggle:"):
            _, target, pid, field = data.split(":", 3)
            post = PENDING.get(pid) if target == "pending" else PUBLISHED.get(pid, {}).get("post")
            if post is None:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            working = copy.deepcopy(post); working[field] = not bool(working.get(field, False))
            if target == "pending":
                PENDING[pid] = working; save_pending()
                bot.answer_callback_query(call.id, "Updated")
                send_preview(call.message.chat.id, pid)
            else:
                published_edit_preview(call.message.chat.id, pid, working)
                bot.answer_callback_query(call.id, "Preview ready")
            return

        if data.startswith("faction:"):
            _, target, pid, action = data.split(":", 3)
            post = PENDING.get(pid) if target == "pending" else PUBLISHED.get(pid, {}).get("post")
            if post is None:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            working = copy.deepcopy(post)
            if action == "sort": sort_post_qualities(working)
            elif action == "dedup": normalize_links(working)
            elif action == "fixcaption":
                fix_duplicate_caption(working)
                normalize_links(working)
            elif action == "resetcaption":
                for key in ("footer_text", "uploaded_by", "hashtags", "custom_caption"):
                    working.pop(key, None)
            if target == "pending":
                PENDING[pid] = working; save_pending()
                bot.answer_callback_query(call.id, "Updated")
                send_preview(call.message.chat.id, pid)
            else:
                published_edit_preview(call.message.chat.id, pid, working)
                bot.answer_callback_query(call.id, "Preview ready")
            return

        if data.startswith("postschedule:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            txt, kb = post_schedule_keyboard(pid)
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, txt, kb)
            return

        if data.startswith("autodel:"):
            _, pid, hours = data.split(":", 2)
            if pid not in PUBLISHED: bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            hours = float(hours)
            rec = PUBLISHED[pid]
            rec["auto_delete_hours"] = hours
            rec["auto_delete_at"] = int(time.time() + hours * 3600)
            rec["auto_deleted"] = False
            save_pending()
            txt, kb = post_schedule_keyboard(pid)
            bot.answer_callback_query(call.id, f"{hours:g} மணி நேரத்தில் Delete")
            _edit_ui(call.message.chat.id, call.message.message_id, txt, kb)
            return

        if data.startswith("autodelcustom:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED: bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)] = {"waiting": True, "pid": pid, "action": "delete_hours", "target": "post_settings"}
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "✏️ எத்தனை மணி நேரம் கழித்து Delete செய்ய வேண்டும்?\nஉதா: <b>36</b>\n/cancel - Cancel")
            return

        if data.startswith("autodeloff:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED: bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            PUBLISHED[pid]["auto_delete_at"] = None
            PUBLISHED[pid].pop("auto_delete_hours", None)
            save_pending()
            txt, kb = post_schedule_keyboard(pid)
            bot.answer_callback_query(call.id, "Auto Delete OFF")
            _edit_ui(call.message.chat.id, call.message.message_id, txt, kb)
            return

        if data.startswith("remindtoggle:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED: bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            rec = PUBLISHED[pid]
            if rec.get("repost_reminder_at"):
                rec["repost_reminder_at"] = None
                rec["repost_reminder_sent"] = False
                msg = "Reminder OFF"
            else:
                due = ist_now() + timedelta(hours=1)
                rec["repost_reminder_at"] = int(due.timestamp())
                rec["repost_reminder_sent"] = False
                msg = "1 மணி நேரத்தில் Reminder"
            save_pending()
            txt, kb = post_schedule_keyboard(pid)
            bot.answer_callback_query(call.id, msg)
            _edit_ui(call.message.chat.id, call.message.message_id, txt, kb)
            return

        if data.startswith("remindtime:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED: bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)] = {"waiting": True, "pid": pid, "action": "reminder_time", "target": "post_settings"}
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "⏰ Repost Reminder நேரத்தை அனுப்புங்கள் (24-hour format).\nஉதா: <b>23:00</b> (11 PM)\nநேரம் கடந்திருந்தால் நாளைக்கு அமைக்கப்படும்.\n/cancel - Cancel")
            return

        if data.startswith("pubeditconfirm:"):
            pid = data.split(":", 1)[1]
            try:
                updated = commit_published_edit(pid)
                bot.answer_callback_query(call.id, "Channel updated")
                bot.send_message(call.message.chat.id, f"✅ <b>Published Post Updated</b>\nUpdated messages: {updated}")
            except Exception:
                log.exception("Confirmed published edit failed")
                bot.answer_callback_query(call.id, "Update failed. Old post kept where possible; check channel edit permission.", show_alert=True)
            return

        if data.startswith("pubeditdiscard:"):
            pid = data.split(":", 1)[1]
            if pid in PUBLISHED:
                PUBLISHED[pid].pop("edit_draft", None); save_pending()
            bot.answer_callback_query(call.id, "Edit discarded")
            bot.send_message(call.message.chat.id, "↩️ மாற்றங்கள் நிராகரிக்கப்பட்டன. பழைய Channel Post மாறவில்லை.")
            return

        if data.startswith("pubdeleteask:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.row(types.InlineKeyboardButton("🗑 Yes, Delete", callback_data=f"pubdelete:{pid}"), types.InlineKeyboardButton("Cancel", callback_data=f"pubopen:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "⚠️ <b>இந்த Post-ஐ எல்லா tracked target channels-லிருந்தும் Delete செய்யவா?</b>", kb)
            return

        if data.startswith("pubdelete:"):
            pid = data.split(":", 1)[1]; rec = PUBLISHED.get(pid)
            if not rec:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            destinations = rec.get("messages") or [{"chat_id": rec.get("channel_id"), "message_id": rec.get("message_id")}]
            failures = []
            for dest in destinations:
                try:
                    if dest.get("message_id"): bot.delete_message(dest.get("chat_id"), int(dest["message_id"]))
                    if dest.get("sticker_message_id"): bot.delete_message(dest.get("chat_id"), int(dest["sticker_message_id"]))
                except Exception as exc: failures.append(str(exc))
            if failures:
                bot.answer_callback_query(call.id, "சில Channel-களில் delete ஆகவில்லை; permissions பார்க்கவும்.", show_alert=True)
                return
            PUBLISHED.pop(pid, None); save_pending()
            bot.answer_callback_query(call.id, "Deleted")
            bot.send_message(call.message.chat.id, "🗑 Published Post deleted from tracked channels.")
            return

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
                PENDING[pid].pop("poster_options", None)
                PENDING[pid].pop("poster_index", None)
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

        if data.startswith("pubtargets:"):
            pid = data.split(":", 1)[1]; rec = PUBLISHED.get(pid)
            if not rec:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            existing = [str(x.get("chat_id")) for x in (rec.get("messages") or [])]
            if not existing and rec.get("channel_id"):
                existing = [str(rec.get("channel_id"))]
            kb = types.InlineKeyboardMarkup(row_width=1)
            for i, target in enumerate(TARGETS):
                mark = "☑️" if target in existing else "⬜"
                kb.add(types.InlineKeyboardButton(f"{mark} {target_display_name(target)}", callback_data=f"pubtargettoggle:{pid}:{i}"))
            kb.add(types.InlineKeyboardButton("💾 Save Target List", callback_data=f"pubtargetssave:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"pubopen:{pid}"))
            rec["target_selection_draft"] = existing
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id, call.message.message_id, "🎯 <b>Published Post Targets</b>\nExisting posts can be edited in-place. New targets receive a new copy only after you confirm separately.", kb)
            return

        if data.startswith("pubtargettoggle:"):
            _, pid, idx = data.split(":"); idx = int(idx); rec = PUBLISHED.get(pid)
            if not rec or idx < 0 or idx >= len(TARGETS):
                bot.answer_callback_query(call.id, "Target not found", show_alert=True); return
            selected = rec.setdefault("target_selection_draft", [])
            target = TARGETS[idx]
            if target in selected: selected.remove(target)
            else: selected.append(target)
            save_pending(); bot.answer_callback_query(call.id, "Selection changed")
            # Rebuild same menu
            kb = types.InlineKeyboardMarkup(row_width=1)
            for j, item in enumerate(TARGETS):
                mark = "☑️" if item in selected else "⬜"
                kb.add(types.InlineKeyboardButton(f"{mark} {target_display_name(item)}", callback_data=f"pubtargettoggle:{pid}:{j}"))
            kb.add(types.InlineKeyboardButton("💾 Save Target List", callback_data=f"pubtargetssave:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"pubopen:{pid}"))
            _edit_ui(call.message.chat.id, call.message.message_id, "🎯 <b>Published Post Targets</b>", kb)
            return

        if data.startswith("pubtargetssave:"):
            pid = data.split(":", 1)[1]; rec = PUBLISHED.get(pid)
            if not rec:
                bot.answer_callback_query(call.id, "Post not found", show_alert=True); return
            selected = [x for x in TARGETS if x in set(rec.get("target_selection_draft", []))]
            rec["target_selection_pending"] = selected
            save_pending()
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.row(types.InlineKeyboardButton("✅ Confirm Targets", callback_data=f"pubtargetsconfirm:{pid}"),
                   types.InlineKeyboardButton("❌ Discard", callback_data=f"pubtargetsdiscard:{pid}"))
            old_messages_for_preview = list(rec.get("messages", []))
            if not old_messages_for_preview and rec.get("channel_id"):
                old_messages_for_preview = [{"chat_id": rec.get("channel_id"), "message_id": rec.get("message_id")}]
            old = {str(m.get("chat_id")) for m in old_messages_for_preview}
            added = [x for x in selected if str(x) not in old]
            removed = [x for x in old if x not in set(selected)]
            summary = ("👁️ <b>TARGET CHANGE PREVIEW</b>\n\n"
                       f"Selected: <b>{len(selected)}</b>\n"
                       f"New channel copies to publish: <b>{len(added)}</b>\n"
                       f"Removed from future refresh: <b>{len(removed)}</b>\n\n"
                       "Removed channels-ல் உள்ள பழைய message தானாக Delete ஆகாது.")
            bot.answer_callback_query(call.id, "Preview ready")
            bot.send_message(call.message.chat.id, summary, reply_markup=kb)
            return

        if data.startswith("pubtargetsconfirm:"):
            pid = data.split(":", 1)[1]; rec = PUBLISHED.get(pid)
            if not rec or "target_selection_pending" not in rec:
                bot.answer_callback_query(call.id, "No target preview found", show_alert=True); return
            selected = rec.pop("target_selection_pending")
            old_messages = list(rec.get("messages", []))
            if not old_messages and rec.get("channel_id") and rec.get("message_id"):
                old_messages = [{"chat_id": rec["channel_id"], "message_id": rec["message_id"]}]
            old_ids = {str(m.get("chat_id")) for m in old_messages}
            new_messages = []
            failed_targets = []
            for target in selected:
                if str(target) in old_ids:
                    continue
                try:
                    new_messages.extend(publish_to_channel(rec.get("post", {}), [target]))
                except Exception as exc:
                    failed_targets.append(f"{target}: {exc}")
                    log.exception("Adding published target %s failed", target)
            successful_new_ids = {str(m.get("chat_id")) for m in new_messages}
            successful_targets = [x for x in selected if str(x) in old_ids or str(x) in successful_new_ids]
            rec["messages"] = [m for m in old_messages if str(m.get("chat_id")) in successful_targets] + new_messages
            rec["target_channels"] = successful_targets
            rec.pop("target_selection_draft", None)
            if rec["messages"]:
                rec["channel_id"] = rec["messages"][0]["chat_id"]
                rec["message_id"] = rec["messages"][0]["message_id"]
            else:
                rec["channel_id"] = None
                rec["message_id"] = None
            save_pending(); bot.answer_callback_query(call.id, "Targets updated")
            note = "✅ Target list updated. Newly selected channels received a new copy; removed targets are no longer refreshed (their old messages are not deleted)."
            if failed_targets:
                note += "\n\n⚠️ Some targets could not be added; they were not saved: " + esc("; ".join(failed_targets)[:700])
            bot.send_message(call.message.chat.id, note)
            return

        if data.startswith("pubtargetsdiscard:"):
            pid = data.split(":", 1)[1]
            if pid in PUBLISHED:
                PUBLISHED[pid].pop("target_selection_pending", None)
                PUBLISHED[pid].pop("target_selection_draft", None)
                save_pending()
            bot.answer_callback_query(call.id, "Target changes discarded")
            return

        if data.startswith("pubrefresh:"):
            pid = data.split(":", 1)[1]
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id, "Published record not found", show_alert=True); return
            published_edit_preview(call.message.chat.id, pid, copy.deepcopy(PUBLISHED[pid].get("post", {})))
            bot.answer_callback_query(call.id, "Preview ready; confirm to refresh")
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
            USER_DRAFT[str(call.message.chat.id)] = {"waiting":True,"pid":pid,"action":field,"target":"published","working_post":copy.deepcopy(PUBLISHED[pid].get("post", {}))}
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
            USER_DRAFT[str(call.message.chat.id)]={"waiting":True,"pid":pid,"action":"addlink","target":"published","working_post":copy.deepcopy(PUBLISHED[pid].get("post", {}))}
            kb=types.InlineKeyboardMarkup(); kb.add(types.InlineKeyboardButton("⬅️ Back",callback_data=f"publinks:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"Button Name\nhttps://example.com/file\n\n/cancel - Cancel",kb); return

        if data.startswith("publinkedit:"):
            _,pid,idx=data.split(":")
            if pid not in PUBLISHED: bot.answer_callback_query(call.id,"Not found",show_alert=True); return
            USER_DRAFT[str(call.message.chat.id)]={"waiting":True,"pid":pid,"action":f"editlink:{idx}","target":"published","working_post":copy.deepcopy(PUBLISHED[pid].get("post", {}))}
            kb=types.InlineKeyboardMarkup(); kb.add(types.InlineKeyboardButton("⬅️ Back",callback_data=f"publinks:{pid}"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"புதிய Button Name\nhttps://example.com/file\n\n/cancel - Cancel",kb); return

        if data.startswith("publinkdel:"):
            _, pid, idx = data.split(":"); idx = int(idx)
            if pid not in PUBLISHED:
                bot.answer_callback_query(call.id, "Not found", show_alert=True); return
            working = copy.deepcopy(PUBLISHED[pid].get("post", {}))
            links = working.get("links", [])
            if 0 <= idx < len(links):
                links.pop(idx)
                published_edit_preview(call.message.chat.id, pid, working)
                bot.answer_callback_query(call.id, "Preview ready; confirm to update")
            else:
                bot.answer_callback_query(call.id, "Link not found", show_alert=True)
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
                     "📤 <b>Published Post</b>\n🎬 "+esc(post.get("title"))+"\n📅 "+esc(post.get("year"))+"\n🔗 Links: "+str(len(post.get("links", [])))+"\n📢 Targets: "+str(len(rec.get("messages", [])))+"\n\nChannel Message ID: "+esc(rec.get("message_id")),published_keyboard(pid)); return

        if data == "pendinglist":
            kb=types.InlineKeyboardMarkup(row_width=1)
            for pid,post in sorted(PENDING.items(),key=lambda x:x[1].get("created",0),reverse=True)[:20]:
                kb.add(types.InlineKeyboardButton("📝 "+str(post.get("title","Untitled"))[:55],callback_data=f"preview:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Main Menu",callback_data="mainmenu"))
            bot.answer_callback_query(call.id)
            _edit_ui(call.message.chat.id,call.message.message_id,"📝 <b>Pending Posts</b>\nதேர்வு செய்யுங்கள்:",kb); return

        if data.startswith(("posterprev:", "posternext:", "posterselect:")):
            action, pid = data.split(":", 1)
            post = PENDING.get(pid)
            if not post:
                bot.answer_callback_query(call.id, "Draft கிடைக்கவில்லை.", show_alert=True)
                return
            options = post.get("poster_options") or []
            if not options:
                bot.answer_callback_query(call.id, "வேறு Poster images கிடைக்கவில்லை.", show_alert=True)
                return
            index = int(post.get("poster_index", 0)) % len(options)
            if action == "posterprev":
                index = (index - 1) % len(options)
            elif action == "posternext":
                index = (index + 1) % len(options)
            selected = options[index]
            if isinstance(selected, str):
                selected = {"media": selected, "source": "Poster search"}
            if action == "posterselect":
                post["poster_selected"] = True
                save_pending()
                bot.answer_callback_query(call.id, f"Poster {index + 1}/{len(options)} தேர்வு செய்யப்பட்டது ✅")
                send_preview(call.message.chat.id, pid)
                return
            media = str(selected.get("media") or "").strip()
            if not media:
                bot.answer_callback_query(call.id, "இந்த Poster கிடைக்கவில்லை. வேறு படத்தை முயற்சிக்கவும்.", show_alert=True)
                return
            post["poster_index"] = index
            post["poster"] = media
            post["poster_type"] = "telegram" if not media.startswith(("http://", "https://")) else "url"
            post["poster_source"] = selected.get("source", "Poster search")
            post["poster_selected"] = False
            save_pending()
            bot.answer_callback_query(call.id, f"Poster {index + 1}/{len(options)}")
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
            kb.add(types.InlineKeyboardButton("🔍 Manual Poster Search", callback_data=f"manualpostersearch:{pid}"))
            kb.add(types.InlineKeyboardButton("🗑 Remove Poster", callback_data=f"removeposter:{pid}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"preview:{pid}"))
            bot.answer_callback_query(call.id)
            render_screen(call.message.chat.id, pid, "🖼 <b>Poster Options</b>\nPoster எப்படி சேர்க்க வேண்டும்?", kb)
            return

        if data.startswith("manualpostersearch:"):
            pid = data.split(":", 1)[1]
            if pid not in PENDING:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            USER_DRAFT[str(call.message.chat.id)] = {
                "waiting": True, "pid": pid, "action": "manual_poster_search"
            }
            bot.answer_callback_query(call.id)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"poster:{pid}"))
            _edit_ui(call.message.chat.id, call.message.message_id,
                     "🔍 <b>Manual Poster Search</b>\nMovie / Series Title + Year அனுப்புங்கள்.\nஉதா: Movie Name 2026\n/cancel - Cancel", kb)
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
                PENDING[pid].pop("poster_options", None)
                PENDING[pid].pop("poster_index", None)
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
            results = free_image_search(query, 8)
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
                PENDING[pid].pop("poster_options", None)
                PENDING[pid].pop("poster_index", None)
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
            if not p.get("links") and not p.get("is_daily_release_report"):
                bot.answer_callback_query(call.id, "குறைந்தது ஒரு Download Link தேவை.", show_alert=True)
                return
            if not TARGETS:
                bot.answer_callback_query(call.id, "முதலில் /addtarget மூலம் Channel சேர்க்கவும்.", show_alert=True)
                return
            p["selected_targets"] = []
            save_pending()
            bot.answer_callback_query(call.id)
            render_screen(
                call.message.chat.id, pid,
                "📢 <b>Publish Target தேர்வு</b>\nஇந்த Post செல்ல வேண்டிய Channel-களை தேர்வு செய்யுங்கள்.\nஒரு Channel அல்லது பல Channel-களை தேர்வு செய்யலாம்.",
                target_selection_keyboard(pid, p["selected_targets"])
            )
            return

        if data.startswith("targetall:") or data.startswith("targetclear:"):
            pid = data.split(":", 1)[1]
            if pid not in PENDING:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            PENDING[pid]["selected_targets"] = list(TARGETS) if data.startswith("targetall:") else []
            _target_selection_refresh(call, pid)
            return

        if data.startswith("targettoggle:"):
            _, pid, index = data.split(":")
            p = PENDING.get(pid)
            index = int(index)
            if not p or index < 0 or index >= len(TARGETS):
                bot.answer_callback_query(call.id, "Draft / Target கிடைக்கவில்லை.", show_alert=True)
                return
            selected = p.setdefault("selected_targets", [])
            target = TARGETS[index]
            if target in selected:
                selected.remove(target)
            else:
                selected.append(target)
            save_pending()
            bot.answer_callback_query(call.id, "Selection updated")
            render_screen(
                call.message.chat.id, pid,
                "📢 <b>Publish Target தேர்வு</b>\nஇந்த Post செல்ல வேண்டிய Channel-களை தேர்வு செய்யுங்கள்.\nஒரு Channel அல்லது பல Channel-களை தேர்வு செய்யலாம்.",
                target_selection_keyboard(pid, selected)
            )
            return

        if data.startswith("targetback:"):
            pid = data.split(":", 1)[1]
            if pid not in PENDING:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            PENDING[pid].pop("selected_targets", None)
            save_pending()
            bot.answer_callback_query(call.id)
            send_preview(call.message.chat.id, pid)
            return

        if data.startswith("targetpublish:"):
            pid = data.split(":", 1)[1]
            p = PENDING.get(pid)
            if not p:
                bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
                return
            selected = [x for x in p.get("selected_targets", []) if x in TARGETS]
            if not selected:
                bot.answer_callback_query(call.id, "குறைந்தது ஒரு Target Channel தேர்வு செய்யுங்கள்.", show_alert=True)
                return
            if pid in PUBLISH_TASKS:
                bot.answer_callback_query(call.id, "இந்த Post ஏற்கனவே publish ஆகிக்கொண்டிருக்கிறது.", show_alert=True)
                return
            already_done = {str(x) for x in p.get("published_targets", [])}
            todo = [x for x in selected if str(x) not in already_done]
            if not todo:
                bot.answer_callback_query(call.id, "Selected channels already published")
                return
            PUBLISH_TASKS.add(pid)
            p["publish_started_at"] = int(time.time())
            save_pending()
            bot.answer_callback_query(call.id, "ஒரே publish task தொடங்குகிறது...")
            try:
                _edit_ui(
                    call.message.chat.id, call.message.message_id,
                    "⏳ <b>PUBLISHING...</b>\n\n"
                    f"Selected Channels: <b>{len(todo)}</b>\n"
                    "ஒரே task-ல் அனைத்து தேர்ந்தெடுத்த Channel-களுக்கும் அனுப்பப்படுகிறது.\n"
                    "தயவுசெய்து மீண்டும் click செய்ய வேண்டாம்.",
                    None, has_photo=bool(p.get("ui_has_photo"))
                )
            except Exception:
                log.exception("Could not show publish progress screen")
            threading.Thread(
                target=_publish_selected_targets_task,
                args=(pid, list(todo), call.message.chat.id, call.message.message_id),
                daemon=True, name=f"publish-{pid}"
            ).start()
            return

        if data.startswith(("cancel:", "reject:")):
            pid = data.split(":", 1)[1]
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
    except Exception as exc:
        log.exception("Callback failed: %s", data)
        notify_admin_error("Telegram Callback", exc, data.split(":", 1)[0] if data else "Callback")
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



# =========================================================
# COMPLETE AUTO-POST GENERATOR EXTENSIONS (backward compatible)
# =========================================================
import hashlib
import socket
from email.utils import parsedate_to_datetime

OMDB_API_KEY = os.getenv("OMDB_API_KEY", "").strip()
CINEMETA_BASE = os.getenv("CINEMETA_BASE", "https://v3-cinemeta.strem.io").rstrip("/")
API_TIMEOUT = (5, 15)
MAX_POSTER_BYTES = 9 * 1024 * 1024
ERROR_STATE = {}
SERVICE_STATE = {
    "telegram": {"status": "checking", "detail": "Not checked"},
    "tmdb": {"status": "checking", "detail": "Not checked"},
    "omdb": {"status": "checking", "detail": "Not checked"},
    "cinemeta": {"status": "checking", "detail": "Not checked"},
    "tvmaze": {"status": "checking", "detail": "Not checked"},
    "poster": {"status": "checking", "detail": "Not checked"},
    "database": {"status": "checking", "detail": "Not checked"},
    "scheduler": {"status": "checking", "detail": "Not checked"},
    "auto_posting": {"status": "checking", "detail": "Not checked"},
    "flask": {"status": "online", "detail": "HTTP server started by main"},
}
POSTER_FILE_CACHE = {}
MONITOR_LOCK = threading.Lock()
MONITOR_STARTED = False


def notify_admin_error(feature, detail, source=""):
    """Deduplicate identical ongoing failures; notify once, then notify recovery."""
    key = f"{feature}:{source}:{hashlib.sha256(str(detail).encode('utf-8')).hexdigest()[:16]}"
    now = int(time.time())
    old = ERROR_STATE.get(key)
    if old and old.get("active"):
        old["last_seen"] = now
        old["count"] = old.get("count", 1) + 1
        return
    ERROR_STATE[key] = {"active": True, "first_seen": now, "last_seen": now, "count": 1}
    try:
        bot.send_message(
            ADMIN_ID,
            "🚨 <b>MY CINI SPOT – BOT ERROR</b>\n\n"
            f"Feature: <b>{esc(feature)}</b>\n"
            f"Source: <b>{esc(source or 'N/A')}</b>\n"
            f"Error: <code>{esc(str(detail)[:900])}</code>\n"
            f"Time: <b>{datetime.now(IST).strftime('%d-%m-%Y %I:%M:%S %p')}</b>\n"
            "Status: <b>Failed</b>"
        )
    except Exception:
        log.exception("Admin error notification failed")


def clear_admin_error(feature, source=""):
    prefix = f"{feature}:{source}:"
    for key, record in list(ERROR_STATE.items()):
        if key.startswith(prefix) and record.get("active"):
            record["active"] = False
            try:
                bot.send_message(
                    ADMIN_ID,
                    "🟢 <b>MY CINI SPOT – SERVICE RECOVERED</b>\n\n"
                    f"Feature: <b>{esc(feature)}</b>\nSource: <b>{esc(source or 'N/A')}</b>\n"
                    f"Time: <b>{datetime.now(IST).strftime('%d-%m-%Y %I:%M:%S %p')}</b>"
                )
            except Exception:
                log.exception("Recovery notification failed")


def set_service(name, status, detail=""):
    SERVICE_STATE[name] = {"status": status, "detail": str(detail)[:350], "checked_at": int(time.time())}


def request_json(url, params=None, headers=None, timeout=API_TIMEOUT):
    last_exc = None
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, headers=headers, timeout=timeout)
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                try:
                    delay = min(8, max(1, int(retry)))
                except Exception:
                    delay = 2 ** attempt
                time.sleep(delay)
                response.raise_for_status()
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.7 * (2 ** attempt))
    raise last_exc


def _poster_record(title, year, poster, source, extra=None):
    rec = {"title": str(title or "").strip(), "year": str(year or "").strip(),
           "poster": str(poster or "").strip(), "source": source}
    if extra:
        rec.update(extra)
    return rec


def _exact_match(record, wanted_title, wanted_year):
    if normalized_title(record.get("title", "")) != normalized_title(wanted_title):
        return False
    if wanted_year and str(record.get("year", "")) != str(wanted_year):
        return False
    return bool(record.get("poster"))


def _search_cinemeta(title, year, kind):
    media = "series" if kind == "tv" else "movie"
    url = f"{CINEMETA_BASE}/catalog/{media}/top/search={quote(title)}.json"
    data = request_json(url, headers={"User-Agent": "MyCiniSpot/2.0"})
    found = []
    for item in (data.get("metas") or [])[:30]:
        release = str(item.get("releaseInfo") or "")
        m = re.search(r"(?:19|20)\d{2}", release)
        item_year = m.group(0) if m else ""
        poster = item.get("poster") or ""
        rec = _poster_record(item.get("name"), item_year, poster, "Cinemeta",
                             {"imdb_id": item.get("imdb_id") or item.get("id")})
        if _exact_match(rec, title, year):
            found.append(rec)
    return found


def _search_omdb(title, year):
    if not OMDB_API_KEY:
        return []
    params = {"apikey": OMDB_API_KEY, "t": title, "type": "movie"}
    if year:
        params["y"] = year
    data = request_json("https://www.omdbapi.com/", params=params)
    if data.get("Response") != "True":
        return []
    rec = _poster_record(data.get("Title"), data.get("Year", "")[:4], data.get("Poster"),
                         "OMDb", {"imdb_id": data.get("imdbID")})
    return [rec] if _exact_match(rec, title, year) and rec["poster"] != "N/A" else []


def _search_tvmaze(title, year):
    data = request_json("https://api.tvmaze.com/search/shows",
                        params={"q": title}, headers={"User-Agent": "MyCiniSpot/2.0"})
    found = []
    for row in (data or [])[:30]:
        show = row.get("show") or {}
        premiered = str(show.get("premiered") or "")[:4]
        image = show.get("image") or {}
        poster = image.get("original") or image.get("medium") or ""
        rec = _poster_record(show.get("name"), premiered, poster, "TVmaze",
                             {"tvmaze_id": show.get("id")})
        if _exact_match(rec, title, year):
            found.append(rec)
    return found


def _search_ddg_strict(title, year, kind):
    suffix = "web series poster" if kind == "tv" else "movie poster"
    results = free_image_search(f'"{title}" {year} {suffix}'.strip(), 12)
    found = []
    title_key = normalized_title(title)
    for item in results:
        candidate_text = normalized_title(item.get("title", ""))
        # DDG has no dependable structured release-year metadata. Require the exact
        # title and year in its result text; otherwise never auto-attach it.
        year_ok = not year or re.search(rf"(?<!\d){re.escape(year)}(?!\d)", item.get("title", ""))
        title_ok = title_key and (title_key in candidate_text or candidate_text in title_key)
        if title_ok and year_ok:
            found.append(_poster_record(title, year, item.get("image"), "DuckDuckGo"))
    return found


def attach_imdb_rating(post):
    """Fetch the IMDb rating from OMDb when its API key is configured."""
    if not OMDB_API_KEY or post.get("imdb_rating"):
        return
    title = clean_search_title(post.get("title", "")).strip()
    if not title or title == "Untitled":
        return
    params = {"apikey": OMDB_API_KEY, "t": title, "type": "series" if post.get("kind") == "tv" else "movie"}
    year = str(post.get("year", "")).strip()
    if year: params["y"] = year
    try:
        data = request_json("https://www.omdbapi.com/", params=params)
        if data.get("Response") == "True" and data.get("imdbRating") not in (None, "N/A", ""):
            post["imdb_rating"] = str(data["imdbRating"])
            post["imdb_id"] = str(data.get("imdbID") or "")
    except Exception as exc:
        log.warning("IMDb rating lookup failed for %s: %s", title, exc)


def smart_auto_find_poster(post, chat_id):
    """Strict source order: TMDB -> Cinemeta -> OMDb -> TVmaze (TV only) -> DDG."""
    attach_imdb_rating(post)
    if post.get("poster"):
        return True
    title = clean_search_title(post.get("title", "")).strip()
    year = str(post.get("year", "")).strip()
    kind = post.get("kind", "movie")
    if not title or title == "Untitled":
        post["poster_error"] = "Movie / Series title is empty"
        notify_admin_error("Poster Search", post["poster_error"], "Input")
        return False
    cache_key = f"{normalized_title(title)}:{year}:{kind}"
    cached_file_id = POSTER_FILE_CACHE.get(cache_key)
    if cached_file_id:
        post["poster"] = cached_file_id
        post["poster_type"] = "telegram"
        post["poster_source"] = "Cached Telegram file_id"
        return True

    sources = [("TMDB", lambda: [
        _poster_record(x.get("title"), x.get("year"), x.get("poster"), "TMDB", {"id": x.get("id")})
        for x in tmdb_search(f"{title} {year}".strip(), kind, 1)[0]
        if _exact_match(x, title, year)
    ])]
    sources.append(("Cinemeta", lambda: _search_cinemeta(title, year, kind)))
    sources.append(("OMDb", lambda: _search_omdb(title, year)))
    if kind == "tv":
        sources.append(("TVmaze", lambda: _search_tvmaze(title, year)))
    sources.append(("DuckDuckGo", lambda: _search_ddg_strict(title, year, kind)))

    failures = []
    for source, search_fn in sources:
        try:
            records = search_fn()
            for record in records:
                if not record.get("poster") or record.get("poster") == "N/A":
                    continue
                try:
                    file_id = download_image_as_file_id(record["poster"], chat_id)
                    post["poster"] = file_id
                    post["poster_type"] = "telegram"
                    post["poster_source"] = source
                    post["poster_title"] = record.get("title", "")
                    post["poster_year"] = record.get("year", "")
                    if source == "TMDB":
                        post["tmdb_id"] = record.get("id")
                        post["tmdb_title"] = record.get("title", "")
                    post.pop("poster_error", None)
                    POSTER_FILE_CACHE[f"{normalized_title(title)}:{year}:{kind}"] = file_id
                    clear_admin_error("Poster Search", source)
                    set_service("poster", "online", f"Last successful poster source: {source}")
                    return True
                except Exception as exc:
                    failures.append(f"{source} image: {exc}")
                    notify_admin_error("Poster Download", exc, source)
        except Exception as exc:
            failures.append(f"{source}: {exc}")
            notify_admin_error("Poster Search", exc, source)
        else:
            clear_admin_error("Poster Search", source)

    reason = "; ".join(failures[-5:]) or "No exact title/year poster match found in configured sources"
    post["poster_error"] = reason[:1200]
    set_service("poster", "offline", reason[:300])
    notify_admin_error("Poster Search", reason, "All sources exhausted")
    return False


def prepare_poster_carousel(post, chat_id):
    """Prepare a small set of title/year-aware poster choices for preview navigation."""
    title = clean_search_title(post.get("title", "")).strip()
    year = str(post.get("year", "")).strip()
    kind = post.get("kind", "movie")
    if not title:
        return
    options = []
    current = str(post.get("poster", "") or "").strip()
    if current:
        options.append({"media": current, "source": post.get("poster_source", "Auto poster")})

    def add_option(media, source):
        media = str(media or "").strip()
        if not media:
            return
        if not media.startswith(("http://", "https://")) and not re.fullmatch(r"[A-Za-z0-9_-]{20,}", media):
            return
        if any(x.get("media") == media for x in options):
            return
        options.append({"media": media, "source": source})

    # TMDB alternatives first. Keep strict title/year matching to avoid unrelated posters.
    try:
        tmdb_items, _ = tmdb_search(f"{title} {year}".strip(), kind, 1)
        for item in tmdb_items:
            if _exact_match(item, title, year):
                add_option(item.get("poster"), "TMDB")
            if len(options) >= 6:
                break
    except Exception:
        log.exception("TMDB poster carousel search failed")

    # Free image results provide alternatives when TMDB has few/no matches.
    if len(options) < 6:
        try:
            suffix = "web series poster" if kind == "tv" else "movie poster"
            for item in free_image_search(f'"{title}" {year} {suffix}'.strip(), 8):
                add_option(item.get("image"), item.get("source", "Free image search"))
                if len(options) >= 6:
                    break
        except Exception:
            log.exception("Free poster carousel search failed")

    if options:
        post["poster_options"] = options
        post["poster_index"] = 0
        post["poster_selected"] = True


def check_target_diagnostic(target):
    result = {"target": str(target), "name": "", "chat_ok": False, "bot_admin": False,
              "can_post": False, "error": ""}
    try:
        chat = bot.get_chat(int(target) if str(target).lstrip("-").isdigit() else target)
        result["chat_ok"] = True
        result["name"] = getattr(chat, "title", None) or getattr(chat, "username", None) or ""
        me = bot.get_me()
        member = bot.get_chat_member(chat.id, me.id)
        status = getattr(member, "status", "")
        result["bot_admin"] = status in ("administrator", "creator")
        can_post = getattr(member, "can_post_messages", None)
        result["can_post"] = bool(result["bot_admin"] and (can_post is None or can_post))
        if not result["name"]:
            result["error"] = "Telegram returned Chat but no title/username"
        elif not result["bot_admin"]:
            result["error"] = f"Bot membership status: {status}"
        elif not result["can_post"]:
            result["error"] = "Bot has no Post Messages permission"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def target_display_name(target):
    """Resolve name; never persist failed lookups so later calls retry."""
    key = str(target)
    if key in TARGET_NAME_CACHE and TARGET_NAME_CACHE[key] != "பெயர் கிடைக்கவில்லை":
        return TARGET_NAME_CACHE[key]
    diagnostic = check_target_diagnostic(key)
    if diagnostic["name"]:
        TARGET_NAME_CACHE[key] = diagnostic["name"]
        return diagnostic["name"]
    TARGET_NAME_CACHE.pop(key, None)
    return "பெயர் கிடைக்கவில்லை"


def _tmdb_health_check():
    if not TMDB_API_KEY:
        set_service("tmdb", "offline", "TMDB_API_KEY is missing")
        notify_admin_error("TMDB API", "TMDB_API_KEY is missing", "TMDB")
        return
    try:
        data = request_json("https://api.themoviedb.org/3/configuration",
                            params={"api_key": TMDB_API_KEY})
        if not isinstance(data, dict) or not data:
            raise RuntimeError("Empty or invalid TMDB response")
        set_service("tmdb", "online", "API key accepted; configuration response received")
        clear_admin_error("TMDB API", "TMDB")
    except requests.HTTPError as exc:
        code = getattr(exc.response, "status_code", None)
        set_service("tmdb", "offline", f"HTTP {code}: {exc}")
        notify_admin_error("TMDB API", f"HTTP {code}: {exc}", "TMDB")
    except Exception as exc:
        set_service("tmdb", "offline", exc)
        notify_admin_error("TMDB API", exc, "TMDB")


def _monitor_optional_api(name, url, params=None):
    try:
        request_json(url, params=params)
        set_service(name, "online", "API responded successfully")
        clear_admin_error(f"{name.upper()} API", name.upper())
    except Exception as exc:
        set_service(name, "offline", exc)
        notify_admin_error(f"{name.upper()} API", exc, name.upper())


def health_monitor_worker():
    while True:
        try:
            set_service("tmdb", "checking", "Hourly check running")
            _tmdb_health_check()
            if OMDB_API_KEY:
                _monitor_optional_api("omdb", "https://www.omdbapi.com/",
                                      {"apikey": OMDB_API_KEY, "t": "Inception"})
            else:
                set_service("omdb", "offline", "OMDB_API_KEY not configured")
            _monitor_optional_api("cinemeta", f"{CINEMETA_BASE}/catalog/movie/top.json")
            _monitor_optional_api("tvmaze", "https://api.tvmaze.com/shows/1")
            try:
                bot.get_me()
                set_service("telegram", "online", "Bot API getMe successful")
                clear_admin_error("Telegram API", "Telegram")
            except Exception as exc:
                set_service("telegram", "offline", exc)
                notify_admin_error("Telegram API", exc, "Telegram")
            try:
                with open(DATA_FILE, "a", encoding="utf-8"):
                    pass
                set_service("database", "online", "JSON storage is writable")
            except Exception as exc:
                set_service("database", "offline", exc)
                notify_admin_error("Database", exc, "JSON")
            set_service("scheduler", "online", "Scheduler worker configured")
            set_service("auto_posting", "online", "Approval-based publishing and scheduled publishing worker loaded")
            set_service("flask", "online", "Flask health server configured")
        except Exception:
            log.exception("Health monitor loop failed")
        time.sleep(3600)


def start_health_monitor():
    global MONITOR_STARTED
    with MONITOR_LOCK:
        if MONITOR_STARTED:
            return
        MONITOR_STARTED = True
    threading.Thread(target=health_monitor_worker, daemon=True, name="health-monitor").start()


SCHEDULER_STARTED = False
SCHEDULER_START_LOCK = threading.Lock()


def start_schedule_worker():
    global SCHEDULER_STARTED
    with SCHEDULER_START_LOCK:
        if SCHEDULER_STARTED:
            return
        SCHEDULER_STARTED = True
    threading.Thread(target=schedule_worker, daemon=True, name="post-scheduler").start()


def telegram_api_retry(method, *args, **kwargs):
    """Retry Telegram flood-control responses using retry_after, with bounded backoff."""
    for attempt in range(3):
        try:
            return method(*args, **kwargs)
        except Exception as exc:
            text_error = str(exc).lower()
            retry_after = None
            result_json = getattr(exc, "result_json", None)
            if isinstance(result_json, dict):
                retry_after = (result_json.get("parameters") or {}).get("retry_after")
            error_code = getattr(exc, "error_code", None)
            if attempt >= 2 or not (error_code == 429 or "too many requests" in text_error or "retry after" in text_error):
                raise
            try:
                delay = min(30, max(1, int(retry_after or (2 ** attempt))))
            except Exception:
                delay = 2 ** attempt
            time.sleep(delay)


@bot.message_handler(commands=["pendingids"])
def pending_ids_command(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    if not PENDING:
        return bot.reply_to(message, "Pending posts இல்லை.")
    rows = ["📝 <b>PENDING POST IDS</b>"]
    for pid, post in sorted(PENDING.items(), key=lambda x: x[1].get("created", 0), reverse=True)[:40]:
        scheduled = post.get("scheduled_at")
        when = datetime.fromtimestamp(int(scheduled), IST).strftime("%d-%m-%Y %H:%M") if scheduled else "Not scheduled"
        rows.append(f"\n🎬 {esc(post.get('title','Untitled'))}\nID: <code>{esc(pid)}</code>\nSchedule: {esc(when)}")
    bot.reply_to(message, "\n".join(rows)[:4000])


@bot.message_handler(commands=["schedulepost"])
def schedule_post_command(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    args = (message.text or "").split(maxsplit=2)
    if len(args) != 3:
        return bot.reply_to(message,
            "பயன்பாடு:\n<code>/schedulepost POST_ID YYYY-MM-DD HH:MM</code>\n"
            "உதா: <code>/schedulepost 123456789 2026-12-05 20:30</code>\n"
            "/pendingids மூலம் Post ID பார்க்கலாம்.")
    pid = args[1]
    if pid not in PENDING:
        return bot.reply_to(message, "இந்த Pending Post ID கிடைக்கவில்லை.")
    try:
        local_dt = datetime.strptime(args[2], "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        if local_dt.timestamp() <= time.time():
            raise ValueError("Time must be in the future")
        if not PENDING[pid].get("links"):
            raise ValueError("Post-ல் குறைந்தது ஒரு download link தேவை")
        if not PENDING[pid].get("selected_targets") and not TARGETS:
            raise ValueError("முதலில் /addtarget மூலம் குறைந்தது ஒரு Channel சேர்க்கவும்")
        PENDING[pid]["scheduled_at"] = int(local_dt.timestamp())
        PENDING[pid]["scheduled_retry_at"] = int(local_dt.timestamp())
        if not PENDING[pid].get("selected_targets"):
            PENDING[pid]["selected_targets"] = list(TARGETS)
        save_pending()
        bot.reply_to(message,
            f"⏰ <b>Post Scheduled</b>\n🎬 {esc(PENDING[pid].get('title'))}\n"
            f"Time: <b>{local_dt.strftime('%d-%m-%Y %I:%M %p')} IST</b>\n"
            f"Targets: {len(PENDING[pid]['selected_targets'])}")
    except Exception as exc:
        bot.reply_to(message, f"❌ Schedule செய்ய முடியவில்லை: <code>{esc(exc)}</code>")


@bot.message_handler(commands=["unschedule"])
def unschedule_post_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    args = (message.text or "").split()
    if len(args) != 2: return bot.reply_to(message, "பயன்பாடு: /unschedule POST_ID")
    pid = args[1]
    post = PENDING.get(pid)
    if not post or not post.get("scheduled_at"): return bot.reply_to(message, "Scheduled Post கிடைக்கவில்லை.")
    post.pop("scheduled_at", None); post.pop("scheduled_retry_at", None)
    save_pending(); bot.reply_to(message, f"✅ Schedule Cancelled. Draft Pending-ல் பாதுகாப்பாக உள்ளது.\n🎬 {esc(post.get('title'))}")


@bot.message_handler(commands=["checktargets"])
def check_targets_command(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    if not TARGETS:
        return bot.reply_to(message, "Target channels எதுவும் configure செய்யப்படவில்லை.")
    bot.reply_to(message, "🔎 Channel diagnostic தொடங்குகிறது...")
    lines = ["🧪 <b>CHANNEL ADMIN DIAGNOSTIC</b>"]
    for target in TARGETS:
        d = check_target_diagnostic(target)
        lines.append(
            f"\n<b>{esc(d['name'] or 'பெயர் கிடைக்கவில்லை')}</b>\n"
            f"ID: <code>{esc(target)}</code>\n"
            f"Chat ID: {'🟢 OK' if d['chat_ok'] else '🔴 Failed'}\n"
            f"Bot Admin: {'🟢 Yes' if d['bot_admin'] else '🔴 No'}\n"
            f"Post Permission: {'🟢 Yes' if d['can_post'] else '🔴 No'}\n"
            f"API Error: <code>{esc(d['error'] or 'None')}</code>"
        )
    bot.send_message(message.chat.id, "\n".join(lines)[:4000])


@bot.message_handler(commands=["status"])
def status_command(message):
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")
    names = [("telegram", "Telegram Bot"), ("tmdb", "TMDB"), ("omdb", "OMDb"),
             ("cinemeta", "Cinemeta"), ("tvmaze", "TVmaze"), ("poster", "Poster Search"),
             ("database", "Database"), ("scheduler", "Scheduler"),
             ("auto_posting", "Auto Posting"), ("flask", "Flask Keep-Alive")]
    icons = {"online": "🟢", "offline": "🔴", "checking": "🟡"}
    lines = ["🩺 <b>MY CINI SPOT – BOT HEALTH</b>"]
    for key, label in names:
        state = SERVICE_STATE.get(key, {"status": "checking", "detail": "Not checked"})
        lines.append(f"{icons.get(state['status'], '🟡')} <b>{label}</b> — {state['status'].upper()}\n   <i>{esc(state.get('detail', ''))}</i>")
    lines.append(f"\n📝 Pending: {len(PENDING)} | 📤 Published: {len(PUBLISHED)} | 📢 Targets: {len(TARGETS)}")
    lines.append("\nTMDB monitor: hourly. First health check runs at startup.")
    bot.reply_to(message, "\n".join(lines))


# Multi-channel selector: one inline message is edited on every click.
def target_selection_keyboard(pid, selected):
    kb = types.InlineKeyboardMarkup(row_width=2)
    selected_set = set(str(x) for x in selected)
    for i, target in enumerate(TARGETS):
        mark = "☑️" if str(target) in selected_set else "⬜"
        name = target_display_name(target)
        label = f"{mark} {name} | {str(target)[-10:]}"
        kb.add(types.InlineKeyboardButton(label[:60], callback_data=f"targettoggle:{pid}:{i}"))
    kb.row(
        types.InlineKeyboardButton("☑️ Select All", callback_data=f"targetall:{pid}"),
        types.InlineKeyboardButton("🧹 Clear All", callback_data=f"targetclear:{pid}")
    )
    kb.row(types.InlineKeyboardButton(
        f"🚀 Confirm & Publish ({len(selected_set)}/{len(TARGETS)})",
        callback_data=f"targetpublish:{pid}"
    ))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Preview", callback_data=f"targetback:{pid}"))
    return kb


def _target_selection_refresh(call, pid):
    post = PENDING.get(pid)
    if not post:
        bot.answer_callback_query(call.id, "Draft not found", show_alert=True)
        return
    selected = post.setdefault("selected_targets", [])
    save_pending()
    bot.answer_callback_query(call.id, "Selection updated")
    render_screen(call.message.chat.id, pid,
                  f"📢 <b>Publish Targets</b>\nSelected: <b>{len(selected)}/{len(TARGETS)}</b>",
                  target_selection_keyboard(pid, selected))


# callback extension dispatches before the legacy handler's branches by wrapping
# the callback body at source-build time below.

# =========================================================
# ADDITIVE ADMIN / MAINTENANCE FEATURES
# =========================================================
import io
import zipfile

DAILY_REPORT_STATE_FILE = "daily_report_state.json"
DAILY_REPORT_STARTED = False
DAILY_REPORT_LOCK = threading.Lock()

def dashboard_text():
    now = ist_now()
    scheduled = sum(1 for x in PENDING.values() if x.get("scheduled_at"))
    failed = sum(1 for x in PENDING.values() if x.get("scheduled_retry_at"))
    return ("🔥 <b>MYCINISPOT ADMIN DASHBOARD</b>\n\n"
            f"🟢 Bot: Online\n🕒 India Time: {now.strftime('%d-%m-%Y %I:%M:%S %p')}\n\n"
            f"📝 Pending Posts: <b>{len(PENDING)}</b>\n📤 Published Posts: <b>{len(PUBLISHED)}</b>\n"
            f"⏰ Scheduled Posts: <b>{scheduled}</b>\n📢 Targets: <b>{len(TARGETS)}</b>\n"
            f"👥 Registered Bot Users: <b>{len(USER_REGISTRY)}</b>\n🚫 Blocked Users: <b>{len(BLOCKED_USERS)}</b>\n"
            f"🖼 Poster Cache: <b>{len(POSTER_FILE_CACHE)}</b>\n⚠️ Pending Retry Jobs: <b>{failed}</b>\n\n"
            "Download Count: <b>Disabled</b>")

def admin_panel_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("📝 Posts", callback_data="pendinglist"), types.InlineKeyboardButton("📺 Channels / Groups", callback_data="targetlist"))
    kb.row(types.InlineKeyboardButton("⏰ Schedules", callback_data="schedulelist"), types.InlineKeyboardButton("🩺 Health", callback_data="healthpanel"))
    kb.row(types.InlineKeyboardButton("💾 Backup", callback_data="makebackup"), types.InlineKeyboardButton("📊 Refresh", callback_data="adminpanel"))
    return kb

def create_backup_bytes():
    payload = {"format": "mycinispot-backup-v1", "created_at": int(time.time()), "targets": TARGETS,
               "sticker_file_id": STICKER_FILE_ID, "pending": PENDING, "published": PUBLISHED,
               "poster_cache": POSTER_FILE_CACHE, "user_registry": USER_REGISTRY, "blocked_users": sorted(BLOCKED_USERS)}
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

def send_backup(chat_id):
    data = create_backup_bytes()
    f = io.BytesIO(data); f.name = f"mycinispot_backup_{ist_now().strftime('%Y%m%d_%H%M')}.json"
    bot.send_document(chat_id, f, caption="💾 <b>MyCineSpot Database Backup</b>\nஇந்த JSON file-ஐ பாதுகாப்பாக வைத்துக்கொள்ளுங்கள். Restore செய்ய /restore அனுப்பி இந்த file-ஐ upload செய்யுங்கள்.")

def _daily_report_text():
    today = ist_now().strftime("%d-%m-%Y")
    movie_count = sum(1 for x in PUBLISHED.values() if x.get("post", {}).get("kind") != "tv")
    series_count = len(PUBLISHED) - movie_count
    scheduled = sum(1 for x in PENDING.values() if x.get("scheduled_at"))
    failed = sum(1 for x in PENDING.values() if x.get("scheduled_retry_at"))
    return ("📊 <b>MYCINISPOT DAILY REPORT</b>\n\n"
            f"📅 Date: {today}\n📤 Published Posts: <b>{len(PUBLISHED)}</b>\n"
            f"🎬 Movies: {movie_count}\n📺 Web Series: {series_count}\n"
            f"📝 Pending: {len(PENDING)}\n⏰ Scheduled: {scheduled}\n"
            f"⚠️ Retry / Failed Pending: {failed}\n📢 Target Channels / Groups: {len(TARGETS)}\n"
            f"👥 Registered Users: {len(USER_REGISTRY)}\n🖼 Poster Cache: {len(POSTER_FILE_CACHE)}\n\n"
            "🔗 Download Count: Not collected\n🤖 Bot Status: Online")

def _daily_release_report_text(day_start=None, day_end=None):
    """Build the premium 9 PM list from posts first published today (IST)."""
    now = ist_now()
    start = day_start if day_start is not None else int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    end = day_end if day_end is not None else int(now.replace(hour=23, minute=59, second=59, microsecond=999999).timestamp())
    movies, series = [], []
    for pid, record in list(PUBLISHED.items()):
        try:
            published_at = int(record.get("published_at") or 0)
        except (TypeError, ValueError):
            continue
        if not (start <= published_at <= end):
            continue
        post = record.get("post") or {}
        if post.get("is_daily_release_report"):
            continue
        title = str(post.get("title") or "Untitled").strip()
        year = str(post.get("year") or "").strip()
        if not year:
            match = re.search(r"\b(?:19|20)\d{2}\b", title)
            year = match.group(0) if match else ""
        kind = str(post.get("kind") or "movie").lower()
        if kind in ("tv", "series", "webseries", "web_series"):
            season = str(post.get("season") or "").strip()
            episode = str(post.get("episode") or "").strip()
            # Fallback to S01 / EP notation in the title when fields are absent.
            if not season:
                m = re.search(r"\bS\d{1,2}\b", title, re.I)
                season = m.group(0).upper() if m else ""
            if not episode:
                m = re.search(r"\bEP\s*\(?\s*\d+(?:\s*[-–]\s*\d+)?\s*\)?", title, re.I)
                episode = re.sub(r"\s+", " ", m.group(0)).upper() if m else ""
            language = str(post.get("audio") or "").strip()
            values = [x for x in (year, season, episode, language) if x]
            series.append((title, values, str(pid)))
        else:
            quality = str(post.get("quality") or "").strip()
            language = str(post.get("audio") or "").strip()
            values = [x for x in (year, quality, language) if x]
            movies.append((title, values, str(pid)))

    if not movies and not series:
        return ""

    date_label = now.strftime("%d %B %Y").upper()
    lines = [
        "<b>✦ DAILY RELEASES ✦</b>",
        f"<b>{esc(date_label)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if movies:
        lines.append(f"<b>🎬 TODAY'S MOVIES ({len(movies):02d})</b>")
        for index, (title, values, _pid) in enumerate(movies, 1):
            lines.append(f"<b>{index:02d}. 🎬 {esc(title)}</b>")
            if values:
                lines.append("<i>" + " • ".join(esc(v) for v in values) + "</i>")
            lines.append("")
    if series:
        if movies:
            lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append(f"<b>📺 TODAY'S WEB SERIES ({len(series):02d})</b>")
        for index, (title, values, _pid) in enumerate(series, 1):
            lines.append(f"<b>{index:02d}. 📺 {esc(title)}</b>")
            if values:
                lines.append("<i>" + " • ".join(esc(v) for v in values) + "</i>")
            lines.append("")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        "<b>✦ RELEASED ✅ ✦</b>",
        f"<b>🔥 {esc(BRAND)} 🔥</b>",
        "<b>😎 CHECK ABOVE 😎</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ])
    return "\n".join(lines).strip()[:3900]


@bot.message_handler(commands=["today"])
def today_release_command(message):
    """Create today's release list as a normal pending post for admin target selection."""
    if not is_admin_user(message.from_user):
        return bot.reply_to(message, "❌ Admin மட்டும்.")

    report_text = _daily_release_report_text()
    if not report_text:
        return bot.reply_to(message, "ℹ️ இன்று இதுவரை எந்த Movie / Web Series-மும் Publish ஆகவில்லை.")

    pid = "today_" + str(int(time.time() * 1000))
    report_post = {
        "title": "Daily Release Report",
        "kind": "report",
        "links": [],
        "poster": "",
        "poster_type": "",
        "report_html": report_text,
        "is_daily_release_report": True,
        "created": int(time.time()),
        "submitted_by": message.from_user.id,
        "submitted_chat": message.chat.id,
        "selected_targets": [],
    }
    PENDING[pid] = report_post
    save_pending()
    bot.send_message(message.chat.id, "✅ <b>Today's Release Report உருவாக்கப்பட்டது.</b>\nChannel தேர்வு செய்து Publish செய்யுங்கள்.")
    send_preview(message.chat.id, pid)


def daily_report_worker():
    while True:
        try:
            now = ist_now()
            if now.hour == 21 and now.minute >= 0:
                day = now.strftime("%Y-%m-%d")
                try:
                    with open(DAILY_REPORT_STATE_FILE, "r", encoding="utf-8") as f: last = json.load(f).get("last_sent")
                except Exception: last = None
                if last != day:
                    # Keep the existing private admin summary and backup delivery.
                    bot.send_message(ADMIN_ID, _daily_report_text())
                    try:
                        send_backup(ADMIN_ID)
                    except Exception:
                        log.exception("Daily backup delivery failed")
                    # New premium release list: configurable channel/group, defaults to admin chat.
                    try:
                        release_text = _daily_release_report_text()
                        if release_text:
                            bot.send_message(DAILY_RELEASE_REPORT_CHAT_ID, release_text, disable_web_page_preview=True)
                        else:
                            log.info("Daily release report skipped: no posts published today")
                    except Exception:
                        log.exception("Daily release report delivery failed")
                        raise
                    with open(DAILY_REPORT_STATE_FILE + ".tmp", "w", encoding="utf-8") as f: json.dump({"last_sent": day}, f)
                    os.replace(DAILY_REPORT_STATE_FILE + ".tmp", DAILY_REPORT_STATE_FILE)
            time.sleep(25)
        except Exception as exc:
            log.exception("Daily report worker failed")
            notify_admin_error("Daily Report", exc, "9 PM Report")
            time.sleep(60)

def start_daily_report_worker():
    global DAILY_REPORT_STARTED
    with DAILY_REPORT_LOCK:
        if DAILY_REPORT_STARTED: return
        DAILY_REPORT_STARTED = True
    threading.Thread(target=daily_report_worker, daemon=True, name="daily-report").start()

def check_post_links(chat_id, pid, post):
    rows = ["🔍 <b>DOWNLOAD LINK HEALTH CHECK</b>", f"🎬 {esc(post.get('title', 'Post'))}"]
    for item in post.get("links", []):
        url = str(item.get("url", ""))
        label = esc(item.get("label", "Download"))
        try:
            r = requests.head(url, allow_redirects=True, timeout=(5, 12), headers={"User-Agent":"Mozilla/5.0"})
            if r.status_code in (405, 403, 501):
                r.close(); r = requests.get(url, allow_redirects=True, timeout=(5, 12), headers={"User-Agent":"Mozilla/5.0", "Range":"bytes=0-0"}, stream=True)
            code = r.status_code; r.close()
            if 200 <= code < 400 or code in (401, 403, 405, 429):
                state = "🟢 Reachable" if code < 400 else "🟡 Host restricted / cannot confirm"
            elif code == 404 or code == 410:
                state = "🔴 Dead (HTTP %s)" % code
            else:
                state = "🟡 Unknown (HTTP %s)" % code
        except requests.RequestException as exc:
            state = "🟡 Unknown (network / host restriction)"
            log.info("Link check inconclusive for %s: %s", url, exc)
        rows.append(f"\n{label}: {state}")
    bot.send_message(chat_id, "\n".join(rows)[:4000], disable_web_page_preview=True)

@bot.message_handler(commands=["panel"])
def panel_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    bot.reply_to(message, dashboard_text(), reply_markup=admin_panel_keyboard())

@bot.message_handler(commands=["backup"])
def backup_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    send_backup(message.chat.id)

@bot.message_handler(commands=["restore"])
def restore_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    WAITING_RESTORE.add(message.from_user.id)
    bot.reply_to(message, "♻️ Restore செய்ய MyCineSpot backup JSON file-ஐ இப்போது upload செய்யுங்கள்.\n/cancel - Cancel")

@bot.message_handler(content_types=["document"])
def restore_document(message):
    if not message.from_user or message.from_user.id != ADMIN_ID or message.from_user.id not in WAITING_RESTORE: return
    try:
        doc = message.document
        if not (doc.file_name or "").lower().endswith(".json") or doc.file_size > 20 * 1024 * 1024:
            raise ValueError("20 MB-க்கு குறைவான JSON backup file மட்டும்.")
        info = bot.get_file(doc.file_id); raw = bot.download_file(info.file_path)
        data = json.loads(raw.decode("utf-8"))
        if data.get("format") != "mycinispot-backup-v1": raise ValueError("Backup format பொருந்தவில்லை.")
        if not isinstance(data.get("pending"), dict) or not isinstance(data.get("published"), dict): raise ValueError("Backup data invalid.")
        # Create a safety copy of current data before replacing it.
        send_backup(message.chat.id)
        global PENDING, PUBLISHED, TARGETS, STICKER_FILE_ID, USER_REGISTRY, BLOCKED_USERS
        PENDING = data["pending"]; PUBLISHED = data["published"]
        TARGETS = list(dict.fromkeys(str(x) for x in data.get("targets", [])))
        STICKER_FILE_ID = data.get("sticker_file_id", "")
        USER_REGISTRY = data.get("user_registry", {}) if isinstance(data.get("user_registry", {}), dict) else {}
        BLOCKED_USERS = set(str(x) for x in data.get("blocked_users", []))
        if isinstance(data.get("poster_cache"), dict): POSTER_FILE_CACHE.update(data["poster_cache"])
        save_config(); save_pending(); WAITING_RESTORE.discard(message.from_user.id)
        bot.reply_to(message, f"✅ Backup restored.\nPending: {len(PENDING)} | Published: {len(PUBLISHED)} | Targets: {len(TARGETS)}")
    except Exception as exc:
        bot.reply_to(message, "❌ Restore failed: " + esc(exc))

@bot.message_handler(commands=["checklinks"])
def checklinks_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    args = (message.text or "").split()
    if len(args) < 2: return bot.reply_to(message, "பயன்பாடு: /checklinks POST_ID ( /pendingids மூலம் ID பார்க்கலாம் )")
    pid = args[1]; post = PENDING.get(pid) or PUBLISHED.get(pid, {}).get("post")
    if not post: return bot.reply_to(message, "Post ID கிடைக்கவில்லை.")
    bot.reply_to(message, "🔍 Link check தொடங்குகிறது...")
    threading.Thread(target=check_post_links, args=(message.chat.id, pid, copy.deepcopy(post)), daemon=True).start()

@bot.message_handler(commands=["users"])
def users_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    rows = ["👥 <b>REGISTERED BOT USERS</b>"]
    for uid, u in list(USER_REGISTRY.items())[-50:]:
        rows.append(f"\n{esc(u.get('first_name') or 'User')} (@{esc(u.get('username') or '-')})\nID: <code>{esc(uid)}</code> {'🚫 BLOCKED' if uid in BLOCKED_USERS else '🟢 Active'}")
    bot.reply_to(message, "\n".join(rows)[:4000] or "Users இல்லை.")

@bot.message_handler(commands=["blockuser", "unblockuser"])
def user_block_command(message):
    if not is_admin_user(message.from_user): return bot.reply_to(message, "❌ Admin மட்டும்.")
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].lstrip("-").isdigit(): return bot.reply_to(message, "பயன்பாடு: /blockuser USER_ID அல்லது /unblockuser USER_ID")
    uid = str(args[1])
    if message.text.startswith("/blockuser"):
        BLOCKED_USERS.add(uid); result = "🚫 User blocked."
    else:
        BLOCKED_USERS.discard(uid); result = "🟢 User unblocked."
    save_config(); bot.reply_to(message, result)

if __name__ == "__main__":
    load_config()
    load_pending()
    threading.Thread(target=run_bot, daemon=True).start()
    start_schedule_worker()
    start_health_monitor()
    # Daily release report is manual: admin sends /today to create a pending draft.
    log.info("My Cini Spot Preview Bot starting...")
    app.run(host="0.0.0.0", port=PORT)
