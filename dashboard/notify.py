"""Send messages to your Telegram chat. Standard library only.

Setup (once):
  1. In Telegram, message @BotFather, send /newbot, and copy the token it gives you.
  2. Send any message to your new bot, then open
       https://api.telegram.org/bot<TOKEN>/getUpdates
     and copy the "id" under "chat" -> that is your chat id.
  3. Set both as environment variables on the machine that runs the dashboard:
       TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID

This module only sends text. It never places orders.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

MAX_CHARS = 4000          # Telegram's limit is 4096 per message


def configured():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                and os.environ.get("TELEGRAM_CHAT_ID", "").strip())


def _chunks(text):
    while text:
        yield text[:MAX_CHARS]
        text = text[MAX_CHARS:]


def send(text):
    """Send text to your chat. Returns (ok, message) and never raises."""
    if not configured():
        return False, "Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)"
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat = os.environ["TELEGRAM_CHAT_ID"].strip()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        for part in _chunks(text):
            body = urllib.parse.urlencode({"chat_id": chat, "text": part,
                                           "disable_web_page_preview": "true"}).encode()
            req = urllib.request.Request(url, data=body, method="POST")
            with urllib.request.urlopen(req, timeout=20) as r:
                if not json.loads(r.read()).get("ok"):
                    return False, "Telegram refused the message"
        return True, "sent"
    except urllib.error.HTTPError as e:
        # Never echo the URL: it contains the bot token.
        return False, f"Telegram returned HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError):
        return False, "could not reach Telegram"
