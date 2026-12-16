"""Historical 5-minute bars for the backtest (plan section 7A: 12 months, 100+ trades).

Source: Alpaca's market data API, `GET /v2/stocks/{symbol}/bars` on data.alpaca.markets,
timeframe 5Min, split-adjusted. The free plan may read full-market SIP bars that are more
than 15 minutes old; if the account is refused SIP, the download falls back to the IEX
feed and records that. IEX is one exchange: its volumes are a fraction of the market's,
so the universe volume floor is not applied to IEX history (the report says so).
The volume ratio rule compares bars of the same feed, so it still works.

Cache: bot/history/<SYMBOL>/<YYYY-MM>.json, regular-session bars only. A month that has
fully ended is fetched once; the current month is fetched again on each download.
Keys come from the environment (ALPACA_KEY_ID, ALPACA_SECRET_KEY), never from files.
The free plan allows 200 data requests a minute; the downloader pauses between pages.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from bot import market_calendar as mc
from bot.broker import BrokerError
from bot.data import Bar, Chart

HERE = Path(__file__).resolve().parent
CACHE_DIR = HERE / "history"
PAUSE_S = 0.35                    # about 170 requests a minute, under the 200 limit
BAR = timedelta(minutes=5)


def _months(d_from: date, d_to: date):
    y, m = d_from.year, d_from.month
    while (y, m) <= (d_to.year, d_to.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def _month_bounds(y, m):
    start = date(y, m, 1)
    end = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    return start, end


def _session_bar(t_utc):
    """True for a bar that starts inside the regular session of its day."""
    s = mc.session(mc.to_ny(t_utc).date())
    return bool(s) and s[0] <= mc.to_ny(t_utc).time() < s[1]


def _parse_time(text):
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(timezone.utc)


def fetch_month(broker, symbol, y, m, now, feed="sip", sleep=None):
    """Every regular-session 5-minute bar of one month: (rows, feed_used).
    rows are [iso_time, o, h, l, c, v] with prices in dollars as Alpaca sends them."""
    start, end = _month_bounds(y, m)
    end_dt = min(datetime.combine(end, datetime.min.time(), tzinfo=timezone.utc),
                 now - timedelta(minutes=16))           # the free plan's 15-minute rule
    start_dt = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
    if end_dt <= start_dt:
        return [], feed
    rows, token = [], None
    while True:
        try:
            page = broker.bars(symbol, start_dt.isoformat().replace("+00:00", "Z"),
                               end_dt.isoformat().replace("+00:00", "Z"), page_token=token, feed=feed)
        except BrokerError as e:
            if feed == "sip" and ("HTTP 403" in str(e) or "subscription" in str(e).lower()):
                return fetch_month(broker, symbol, y, m, now, feed="iex", sleep=sleep)
            raise
        for b in page.get("bars") or []:
            t = _parse_time(b["t"])
            if _session_bar(t):
                rows.append([t.isoformat().replace("+00:00", "Z"), b["o"], b["h"], b["l"], b["c"],
                             int(b.get("v") or 0)])
        token = page.get("next_page_token")
        if sleep:
            sleep(PAUSE_S)
        if not token:
            break
    return rows, feed


def download(broker, symbols, d_from: date, d_to: date, now, cache_dir=CACHE_DIR, sleep=None,
             feed="sip", log=None):
    """Fill the cache for every symbol and month in the range. Returns a summary dict."""
    cache_dir = Path(cache_dir)
    summary = {"fetched": 0, "cached": 0, "bars": 0, "feeds": set()}
    this_month = (mc.to_ny(now).year, mc.to_ny(now).month)
    for sym in [s.upper() for s in symbols]:
        for y, m in _months(d_from, d_to):
            path = cache_dir / sym / f"{y:04d}-{m:02d}.json"
            if path.exists():
                doc = json.loads(path.read_text())
                if doc.get("complete"):
                    summary["cached"] += 1
                    summary["feeds"].add(doc.get("feed"))
                    continue
            rows, used = fetch_month(broker, sym, y, m, now, feed=feed, sleep=sleep)
            path.parent.mkdir(parents=True, exist_ok=True)
            doc = {"symbol": sym, "month": f"{y:04d}-{m:02d}", "feed": used, "adjustment": "split",
                   "fetched_at": now.isoformat(timespec="seconds"),
                   "complete": (y, m) < this_month, "bars": rows}
            path.write_text(json.dumps(doc))
            summary["fetched"] += 1
            summary["bars"] += len(rows)
            summary["feeds"].add(used)
            if log:
                log(f"{sym} {y:04d}-{m:02d}: {len(rows)} bars ({used})")
    summary["feeds"] = sorted(f for f in summary["feeds"] if f)
    return summary


def _cents(x):
    return int(round(float(x) * 100))


def load(symbols, d_from: date, d_to: date, cache_dir=CACHE_DIR):
    """Read the cache. Returns {"days": [(date, {symbol: Chart})], "stats": {...}, "feeds": [...]}.

    stats[(symbol, day)] = {prev_close_c, avg_volume}: the previous session's close and the
    average session volume of the 20 sessions before `day`, for the universe rule."""
    cache_dir = Path(cache_dir)
    per_sym, feeds = {}, set()
    first = date(d_from.year, d_from.month, 1) - timedelta(days=45)   # room for 20-day stats
    for sym in [s.upper() for s in symbols]:
        by_day = {}
        for y, m in _months(first, d_to):
            path = cache_dir / sym / f"{y:04d}-{m:02d}.json"
            if not path.exists():
                continue
            doc = json.loads(path.read_text())
            feeds.add(doc.get("feed"))
            for t, o, h, lo, c, v in doc["bars"]:
                start = _parse_time(t)
                by_day.setdefault(mc.to_ny(start).date(), []).append(
                    Bar(start=start, open_c=_cents(o), high_c=_cents(h), low_c=_cents(lo),
                        close_c=_cents(c), volume=int(v), source="alpaca"))
        per_sym[sym] = by_day

    days_out, stats = {}, {}
    for sym, by_day in per_sym.items():
        ordered = sorted(by_day)
        for i, d in enumerate(ordered):
            bars = tuple(sorted(by_day[d], key=lambda b: b.start))
            prev = by_day[ordered[i - 1]] if i else None
            hist = ordered[max(0, i - 20):i]
            stats[(sym, d)] = None if len(hist) < 5 else {
                "prev_close_c": sorted(prev, key=lambda b: b.start)[-1].close_c,
                "avg_volume": int(sum(sum(b.volume for b in by_day[h]) for h in hist) / len(hist))}
            if not (d_from <= d <= d_to):
                continue
            present = {b.start for b in bars}
            gaps, slot = [], bars[0].start
            while slot <= bars[-1].start:
                if slot not in present and mc.is_open(slot):
                    gaps.append(slot)
                slot += BAR
            chart = Chart(symbol=sym, bars=bars, missing=tuple(gaps),
                          prev_close_c=stats[(sym, d)]["prev_close_c"] if stats[(sym, d)] else None,
                          data_time=bars[-1].start + BAR, source="alpaca")
            days_out.setdefault(d, {})[sym] = chart
    return {"days": sorted(days_out.items()), "stats": stats,
            "feeds": sorted(f for f in feeds if f)}


def coverage(cache_dir=CACHE_DIR):
    """What the cache holds: {symbol: {months, first, last, feed}} for the panel."""
    cache_dir = Path(cache_dir)
    out = {}
    if not cache_dir.is_dir():
        return out
    for d in sorted(p for p in cache_dir.iterdir() if p.is_dir()):
        months = sorted(f.stem for f in d.glob("????-??.json"))
        if months:
            out[d.name] = {"months": len(months), "first": months[0], "last": months[-1]}
    return out
