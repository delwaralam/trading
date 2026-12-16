"""Audit log: every decision is written to the database and to a daily JSON-lines file.

- Database: the `events` table (via bot/store.py).
- File: bot/logs/YYYY-MM-DD.jsonl, where the date is the New York trading day.

Before anything is written, secrets are redacted: key-shaped strings are replaced,
and values stored under secret-looking names (api_key, token, password...) are
replaced whatever they contain. Redaction runs on both writes, so the database and
the file never hold a key.

If either write fails, the error is raised. A gap in the audit trail is serious,
so it must not be hidden.
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from bot import store as store_module

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"
REDACTED = "[REDACTED]"

# Same secret formats as scripts/check_secrets.py (kept in step by hand).
SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),                 # Anthropic
    re.compile(r"(?<!\d)\d{8,12}:[A-Za-z0-9_\-]{30,}"),          # Telegram bot token (also in /bot<token>/ URLs)
    re.compile(r"(?i)apca-api-(key-id|secret-key)\s*[:=]\s*\S+"),   # Alpaca headers
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
# Keys whose values are always hidden, whatever they contain.
SECRET_KEY_NAMES = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|passwd|authorization|credential)")


def redact_text(text):
    for rx in SECRET_PATTERNS:
        text = rx.sub(REDACTED, text)
    return text


def redact(value):
    """Return a copy of value with secrets removed. Numbers and booleans are untouched."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if SECRET_KEY_NAMES.search(str(k)):
                out[k] = REDACTED
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def trading_day(time):
    """The New York calendar date for a UTC-aware time: the file a row belongs to."""
    try:
        from zoneinfo import ZoneInfo
        ny = time.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        ny = time.astimezone()          # fallback: machine time
    return ny.strftime("%Y-%m-%d")


class AuditLog:
    def __init__(self, store, log_dir=LOG_DIR):
        self.store = store
        self.log_dir = Path(log_dir)

    def log(self, session_id, time, event, payload=None):
        """Write one event to the database and to the day's file. Returns the event id."""
        if event not in store_module.EVENTS:
            raise ValueError(f"unknown event {event!r}")
        if time.tzinfo is None:
            raise ValueError("time must be timezone-aware")
        clean = None if payload is None else redact(payload)

        event_id = self.store.add_event(session_id, time, event, clean)

        self.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.log_dir / f"{trading_day(time)}.jsonl"
        line = {
            "time": store_module.utc_iso(time),
            "session_id": session_id,
            "event": event,
            "payload": clean,
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, sort_keys=True, default=str) + "\n")
            f.flush()
        return event_id


def write_line(log_dir, session_id, time, event, payload):
    """Append one redacted event to the day's JSON-lines file."""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    line = {"time": store_module.utc_iso(time), "session_id": session_id, "event": event,
            "payload": None if payload is None else redact(payload)}
    with open(log_dir / f"{trading_day(time)}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(line, sort_keys=True, default=str) + "\n")
        f.flush()


class FileMirror:
    """Store.mirror hook: after each database event, the same event goes to the day's file.
    Used by `bot run`, so every event the live loop writes is in both places."""

    def __init__(self, log_dir=LOG_DIR):
        self.log_dir = Path(log_dir)

    def __call__(self, session_id, time, event, payload):
        write_line(self.log_dir, session_id, time, event, payload)


KEEP_DAYS = 90           # plan section 15: keep 90 days of logs


def prune(log_dir, now, keep_days=KEEP_DAYS):
    """Delete daily log files older than keep_days. Returns the names removed."""
    log_dir = Path(log_dir)
    if not log_dir.is_dir():
        return []
    cutoff = trading_day(now - __import__("datetime").timedelta(days=keep_days))
    gone = []
    for f in sorted(log_dir.glob("????-??-??.jsonl")):
        if f.stem < cutoff:
            f.unlink()
            gone.append(f.name)
    return gone


def now_utc():
    return datetime.now(timezone.utc)
