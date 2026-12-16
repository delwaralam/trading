"""Watchdog (T25): an alert when the bot stops, checked from outside the bot.

Run it on a timer (see BOT_DEPLOY.md). It reads the heartbeat file the live loop writes
every tick. During market hours, a heartbeat older than max_age_seconds, or a database
that fails its check, sends one Telegram alert per incident. It sends a recovery
message when the bot comes back. A process cannot alert about its own absence, which is
why this check runs separately.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from bot import market_calendar as mc

MAX_AGE = 300


def write_heartbeat(path, now):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"utc": now.isoformat()}))
    tmp.replace(p)


def read_heartbeat(path):
    try:
        return datetime.fromisoformat(json.loads(Path(path).read_text())["utc"])
    except (OSError, ValueError, KeyError):
        return None


def problems(heartbeat_path, now, health_problems=(), max_age=MAX_AGE):
    """List of incident texts for this moment. Empty when all is well or the market is shut."""
    if not mc.trading_day(mc.to_ny(now).date())[0] or not mc.is_open(now):
        return []
    out = []
    beat = read_heartbeat(heartbeat_path)
    if beat is None:
        out.append("no heartbeat file: the bot is not running")
    elif now - beat > timedelta(seconds=max_age):
        out.append(f"heartbeat is {int((now - beat).total_seconds() // 60)} minutes old: the bot has stopped")
    out += [p for p in health_problems if "database" in p]
    return out


def run_once(heartbeat_path, marker_path, now, health_problems, send):
    """Send one alert per incident and one recovery message. Returns the text sent, or None."""
    marker = Path(marker_path)
    current = problems(heartbeat_path, now, health_problems)
    if current:
        if marker.exists():
            return None                          # already alerted for this incident
        text = "ALERT: " + "; ".join(current)
        ok, _ = send(text)
        if ok:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(text)
        return text
    if marker.exists():
        marker.unlink()
        text = "Recovered: the bot is running again."
        send(text)
        return text
    return None
