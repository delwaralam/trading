"""The day's candidate list (plan section 3, 08:30: "run the pre-market scan, save the
candidate list") and the listed-stock part of the universe rule (plan section 5).

Sources, set by config `candidates_source`:
  watchlist  only the tickers in config `watchlist` (the default; nothing changes)
  scanner    the trader-scanner daily scan (trader/watchlist.json), filtered to the
             setups in `scanner_setups`, most dollars traded first
  both       the watchlist first, then scanner hits

The list is capped at `max_candidates`. A scan file is used only if it was made from the
previous trading day's closes; an older file is ignored and the ready message says so.

Listed check: `trader/universe.txt` (made by `scan.py universe`) holds the US-listed common
stocks, ordinary shares and ADRs from Nasdaq Trader's directories. With `check_listed` on,
a ticker missing from it is skipped. With no universe file the check is skipped, and the
ready message says so rather than passing it silently.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from bot import market_calendar as mc


def previous_trading_day(day: date):
    d = day - timedelta(days=1)
    for _ in range(14):
        if mc.trading_day(d)[0]:
            return d
        d -= timedelta(days=1)
    return d


def load_scan(path, today: date):
    """(hits, note). hits is a list of {symbol, setups, price, volume}, or None when the
    file is missing, not a daily scan, or not from the previous trading day's closes."""
    p = Path(path)
    if not p.exists():
        return None, f"no scan file at {p.name}; run the scanner's daily scan before 08:30"
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError):
        return None, "the scan file could not be read"
    if doc.get("created_by") != "trader-scanner" or doc.get("mode") != "daily":
        return None, "the scan file is not a trader-scanner daily scan"
    want = previous_trading_day(today).isoformat()
    as_of = str(doc.get("as_of", ""))[:10]
    if as_of != want:
        return None, f"the scan is from the {as_of or 'unknown'} close, not {want}; ignored"
    hits = [h for h in doc.get("hits") or [] if isinstance(h, dict) and h.get("symbol")]
    return hits, f"scan from the {as_of} close: {len(hits)} hits"


def load_universe(path):
    """Set of listed tickers from a `SYMBOL|Name` file, or None when there is no file."""
    p = Path(path)
    if not p.exists():
        return None
    out = set()
    for line in p.read_text().splitlines():
        sym = line.split("|", 1)[0].strip().upper()
        if sym:
            out.add(sym)
    return out or None


def pick(cfg, hits):
    """(symbols, notes). Watchlist and scanner hits per `candidates_source`, capped."""
    source = cfg.get("candidates_source", "watchlist")
    cap = int(cfg.get("max_candidates", 5))
    blocked = {s.upper() for s in cfg.get("blocked", [])}
    out, notes = [], []
    if source in ("watchlist", "both"):
        out += [s.upper() for s in cfg.get("watchlist", [])]
    if source in ("scanner", "both"):
        if hits is None:
            notes.append("scanner list unavailable today")
        else:
            wanted = set(cfg.get("scanner_setups") or [])
            for h in hits:                       # the scanner sorts by dollars traded
                if wanted and not wanted & set(h.get("setups") or []):
                    continue
                out.append(str(h["symbol"]).upper())
    seen, final = set(), []
    for s in out:
        if s in seen or s in blocked:
            continue
        seen.add(s)
        final.append(s)
    if len(final) > cap:
        notes.append(f"{len(final) - cap} more candidates left out (max_candidates {cap})")
    return final[:cap], notes


def listed(symbol, universe):
    """(ok, reason). universe None means no file: the check cannot run."""
    if universe is None:
        return True, "listed check skipped: no universe file"
    if symbol.upper() in universe:
        return True, "listed common stock or ADR"
    return False, "not in the listed common stock / ADR universe"
