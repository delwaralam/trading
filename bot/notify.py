"""Telegram messages (T16). Standard library only.

Messages are plain text. Every message passes through logs.redact_text, and errors never
include the bot token or the request URL. The transport is injectable for tests.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from bot import logs

API = "https://api.telegram.org/bot{token}/sendMessage"
MAX_CHARS = 4000
TIMEOUT = 15


def _dollars(c):
    return f"${c / 100:,.2f}"


def default_transport(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise RuntimeError(f"telegram unreachable ({type(e).__name__})")


def send(text, token, chat_id, transport=default_transport):
    """(ok, message). Never raises, never echoes the token."""
    if not token or not chat_id:
        return False, "Telegram is not configured: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are not set"
    body_text = logs.redact_text(text)[:MAX_CHARS]
    try:
        status = transport(API.format(token=token), {"chat_id": str(chat_id), "text": body_text})
    except RuntimeError as e:
        return False, str(e)
    if status == 200:
        return True, "sent"
    return False, f"Telegram refused the message (HTTP {status})"


def hourly_update(now_text, equity_c, open_positions, trades_today, risk_used_c, max_daily_loss_c,
                  halts):
    lines = [f"Hourly update, {now_text} New York",
             f"Equity: {_dollars(equity_c)}",
             f"Trades today: {trades_today}",
             f"Risk used today: {_dollars(risk_used_c)} of {_dollars(max_daily_loss_c)}"]
    if open_positions:
        lines.append("Open: " + ", ".join(f"{s} {q} sh" for s, q in open_positions))
    else:
        lines.append("Open: none")
    lines.append("Halts: " + ("; ".join(halts) if halts else "none"))
    return "\n".join(lines)


def block_message(ticker, rule, reason):
    return f"BLOCKED {ticker}: rule '{rule}' failed. {reason}"


def halt_message(reason, by):
    return f"HALT set: {reason} (by {by})"


def daily_report(day, trades, pnl_c, risk_used_c, blocks, errors):
    lines = [f"Daily report {day}",
             f"Trades: {len(trades)}",
             f"P&L: {_dollars(pnl_c)}",
             f"Risk used: {_dollars(risk_used_c)}",
             f"Blocks: {blocks}",
             f"Errors: {errors}"]
    for t in trades:
        lines.append(f"- {t['ticker']} {t['qty']} sh, {t['reason']}, {_dollars(t['pnl_c'])}")
    return "\n".join(lines)
