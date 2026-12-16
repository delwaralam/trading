"""Telegram polling (closes the T17 gap): reads new messages and passes them to bot/control.py.

Only messages from the configured chat reach the controller; everything else is dropped
without a reply. Errors never include the token or the request URL.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from bot import notify

API = "https://api.telegram.org/bot{token}/getUpdates"
TIMEOUT = 10


def default_get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"telegram refused the poll (HTTP {e.code})")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        raise RuntimeError("telegram unreachable while polling")


class Poller:
    def __init__(self, token, controller, send, get=default_get):
        self.token = token
        self.controller = controller
        self.send = send              # send(text, token, chat_id) -> (ok, msg), see notify.send
        self.get = get
        self.offset = 0

    def poll(self, chat_id):
        """Handle every new message once. Returns the replies sent (for logs)."""
        if not self.token:
            return []
        url = API.format(token=self.token) + "?" + urllib.parse.urlencode(
            {"timeout": 0, "offset": self.offset})
        try:
            body = self.get(url)
        except RuntimeError as e:
            return [f"poll skipped: {e}"]
        replies = []
        for upd in (body or {}).get("result", []) or []:
            self.offset = max(self.offset, int(upd.get("update_id", 0)) + 1)
            msg = upd.get("message") or {}
            text = msg.get("text", "")
            sender = (msg.get("chat") or {}).get("id")
            reply = self.controller.handle(text, sender)
            if reply:
                ok, info = self.send(reply, self.token, chat_id)
                replies.append(reply if ok else f"[reply not sent: {info}]")
        return replies
