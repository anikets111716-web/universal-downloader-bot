
import os
import re
import json
import uuid
import glob
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests
import yt_dlp
from flask import Flask, request, jsonify

app = Flask(__name__)

TOKEN = os.environ["BOT_TOKEN"]
SECRET = os.environ["WEBHOOK_SECRET"]
SETUP_KEY = os.environ["SETUP_KEY"]
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")

if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", SECRET):
    raise ValueError("Invalid WEBHOOK_SECRET")

API = f"https://api.telegram.org/bot{TOKEN}"

DOMAINS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "x.com",
    "twitter.com",
    "pinterest.com",
    "pin.it",
)

FORMATS = {}
LOCK = threading.Lock()
POOL = ThreadPoolExecutor(max_workers=2)


def allowed_url(url):
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()

        return (
            p.scheme == "https"
            and not p.username
            and not p.password
            and any(
                host == d or host.endswith("." + d)
                for d in DOMAINS
            )
        )
    except Exception:
        return False


def telegram(method, data=None, files=None, timeout=60):
    response = requests.post(
        f"{API}/{method}",
        data=data,
        files=files,
        timeout=timeout
    )
    response.raise_for_status()
    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))

    return result


def send(chat_id, message, keyboard=None):
    data = {
        "chat_id": chat_id,
        "text": message
    }

    if keyboard:
        data["reply_markup"] = json.dumps(keyboard)

    telegram("sendMessage", data)


def get_formats(url):
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)

    formats = {}

    for f in info.get("formats", []):
        height = f.get("height")
        if not height:
            continue

        if f.get("vcodec") == "none":
            continue

        formats[height] = True

    heights = sorted(formats.keys(), reverse=True)

    if not heights:
        heights = [0]

    return info.get("title", "Video"), heights


def inspect(chat_id, url):
    try:
        send(chat_id, "🔎 Checking available qualities...")

        title, heights = get_formats(url)

        key = uuid.uuid4().hex[:8]

        with LOCK:
            FORMATS[key] = {
                "chat": chat_id,
                "url": url
            }

        buttons = []

        for height in heights[:8]:
            label = "Best available" if height == 0 else f"{height}p"

            buttons.append([{
                "text": label,
                "callback_data": f"dl:{key}:{height}"
            }])

        send(
            chat_id,
            f"🎬 {title[:150]}\n\nSelect video quality:",
            {"inline_keyboard": buttons}
        )

    except Exception:
        send(
            chat_id,
            "❌ Could not read this video.\n"
            "The link may be private, unavailable or unsupported."
        )


def download(chat_id, url, height):
    try:
        send(chat_id, "⏳ Downloading your video...")

        with tempfile.TemporaryDirectory() as folder:

            if height:
                fmt = (
                    f"bestvideo[height<={height}]"
                    f"+bestaudio/best[height<={height}]"
                )
            else:
                fmt = "bestvideo+bestaudio/best"

            options = {
                "format": fmt,
                "outtmpl": folder + "/%(id)s.%(ext)s",
                "merge_output_format": "mp4",
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "retries": 2,
                "socket_timeout": 30,
            }

            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([url])

            files = [
                f for f in glob.glob(folder + "/*")
                if os.path.isfile(f)
                and not f.endswith((".part", ".ytdl"))
            ]

            if not files:
                send(chat_id, "❌ Download did not produce a video.")
                return

            path = max(files, key=os.path.getsize)

            size = os.path.getsize(path)

            # Telegram Bot API upload limit
            if size > 49 * 1024 * 1024:
                send(
                    chat_id,
                    "❌ This video is larger than the bot's upload limit."
                )
                return

            with open(path, "rb") as video:
                telegram(
                    "sendVideo",
                    data={"chat_id": chat_id},
                    files={
                        "video": (
                            os.path.basename(path),
                            video,
                            "video/mp4"
                        )
                    },
                    timeout=300
                )

    except Exception:
        send(
            chat_id,
            "❌ Download failed. Try another available quality."
        )


def process(update):
    message = update.get("message")

    if message and message.get("text"):
        chat_id = message["chat"]["id"]
        text = message["text"].strip()

        if text == "/start":
            send(
                chat_id,
                "👋 Welcome to Universal Downloader!\n\n"
                "Send a supported video URL to check its quality."
            )
            return

        if not allowed_url(text):
            send(chat_id, "❌ Please send a supported HTTPS video link.")
            return

        POOL.submit(inspect, chat_id, text)
        return

    callback = update.get("callback_query")

    if callback:
        telegram("answerCallbackQuery", {
            "callback_query_id": callback["id"]
        })

        parts = callback.get("data", "").split(":")

        if len(parts) != 3 or parts[0] != "dl":
            return

        key = parts[1]

        try:
            height = int(parts[2])
        except ValueError:
            return

        with LOCK:
            item = FORMATS.get(key)

        if not item:
            telegram("sendMessage", {
                "chat_id": callback["message"]["chat"]["id"],
                "text": "This selection has expired. Send the link again."
            })
            return

        chat_id = callback["message"]["chat"]["id"]

        if chat_id != item["chat"]:
            return

        POOL.submit(download, chat_id, item["url"], height)


@app.route("/", methods=["GET"])
def home():
    return "Universal Downloader is running", 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/setup", methods=["GET"])
def setup():
    global BASE_URL

    key = request.args.get("key", "")

    if not SETUP_KEY or key != SETUP_KEY:
        return "Unauthorized", 403

    if not BASE_URL:
        return "Render URL is missing", 500

    result = telegram("setWebhook", {
        "url": BASE_URL + "/telegram-webhook",
        "secret_token": SECRET,
        "allowed_updates": json.dumps([
            "message",
            "callback_query"
        ])
    })

    return jsonify(result)


@app.route("/telegram-webhook", methods=["POST"])
def webhook():
    if (
        request.headers.get(
            "X-Telegram-Bot-Api-Secret-Token"
        ) != SECRET
    ):
        return "Unauthorized", 403

    update = request.get_json(silent=True)

    if update:
        POOL.submit(process, update)

    return jsonify({"ok": True}), 200
