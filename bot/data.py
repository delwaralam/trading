"""Market data: 5-minute bars, freshness, gaps and source (T6).

Bars carry prices in integer cents, so the strategy never compares floats.
Missing bars are reported, never filled in. Every bar records where it came from.

Sources:
- "yahoo": Yahoo's free chart JSON (unofficial, can lag, bars not single trades).
- "file":  a saved chart JSON, used for replays and tests.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot import market_calendar as mc

INTERVAL_SECONDS = 300
FRESH_SECONDS = 120            # last trade must be newer than this, in market hours
USER_AGENT = "Mozilla/5.0 (day-trader-bot; personal use)"
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")


class DataError(Exception):
    pass


@dataclass(frozen=True)
class Bar:
    start: datetime          # UTC, aware; the bar covers [start, start + 5 min)
    open_c: int              # cents
    high_c: int
    low_c: int
    close_c: int
    volume: int
    source: str


@dataclass(frozen=True)
class Chart:
    symbol: str
    bars: tuple              # Bar objects, sorted by start, without nulls
    missing: tuple           # UTC starts of expected bars that were absent
    prev_close_c: int | None
    data_time: datetime | None   # time of the last trade Yahoo reports
    source: str
    off_grid: int = 0            # live ticks dropped because they are not 5-minute bars


def _cents(x):
    return int(round(float(x) * 100))


def parse_chart(data, symbol, source="file"):
    """Yahoo chart JSON (a dict or text) -> Chart. Bars with a null close are dropped
    and their slots are reported as missing."""
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data)
        except ValueError:
            raise DataError(f"{symbol}: chart data is not JSON")
    try:
        result = data["chart"]["result"]
    except (KeyError, TypeError):
        err = ((data or {}).get("chart") or {}).get("error") or {}
        raise DataError(f"{symbol}: no chart ({err.get('description', 'unexpected reply')})")
    if not result:
        err = (data.get("chart") or {}).get("error") or {}
        reason = err.get("description") or "no bars returned"
        raise DataError(f"{symbol}: Yahoo returned no data ({reason})")

    r = result[0] or {}
    meta = r.get("meta") or {}
    sym = str(meta.get("symbol") or symbol).upper()
    if sym != symbol.upper():
        raise DataError(f"the chart holds {sym}, not {symbol.upper()}")

    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}

    def at(key, i):
        arr = q.get(key) or []
        return arr[i] if i < len(arr) else None

    bars, present = [], set()
    off_grid = 0
    for i, t in enumerate(r.get("timestamp") or []):
        if t is None:
            continue
        close = at("close", i)
        if close is None:
            continue
        start = datetime.fromtimestamp(int(t), tz=timezone.utc)
        if start.minute % 5 or start.second:
            off_grid += 1                  # a live tick, not a completed 5-minute bar
            continue
        o, h, lo = at("open", i), at("high", i), at("low", i)
        bars.append(Bar(
            start=start,
            open_c=_cents(close if o is None else o),
            high_c=_cents(close if h is None else h),
            low_c=_cents(close if lo is None else lo),
            close_c=_cents(close),
            volume=int(at("volume", i) or 0),
            source=source))
        present.add(start)
    bars.sort(key=lambda b: b.start)

    missing = ()
    if bars:
        gaps = []
        slot = bars[0].start
        while slot <= bars[-1].start:
            if slot not in present and mc.is_open(slot):
                gaps.append(slot)
            slot += timedelta(seconds=INTERVAL_SECONDS)
        missing = tuple(gaps)

    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    dt_raw = meta.get("regularMarketTime")
    return Chart(
        symbol=sym,
        bars=tuple(bars),
        missing=missing,
        prev_close_c=None if prev is None else _cents(prev),
        data_time=None if dt_raw is None else datetime.fromtimestamp(int(dt_raw), tz=timezone.utc),
        source=source,
        off_grid=off_grid)


def is_fresh(chart, now_utc):
    """True when the last trade is recent enough to trade on.
    Outside market hours this check is not applied (returns True)."""
    if not mc.is_open(now_utc):
        return True
    if chart.data_time is None:
        return False
    age = (now_utc - chart.data_time).total_seconds()
    return 0 <= age <= FRESH_SECONDS


def load_file(path, symbol):
    p = Path(path)
    if not p.exists():
        raise DataError(f"no saved chart at {p}")
    return parse_chart(p.read_text(), symbol, source="file")


def yahoo_url(symbol, host=YAHOO_HOSTS[0], rng="1d", interval="5m"):
    return "https://%s/v8/finance/chart/%s?%s" % (
        host, urllib.parse.quote(symbol.upper()),
        urllib.parse.urlencode({"range": rng, "interval": interval}))


def fetch_yahoo(symbol, timeout=20, opener=urllib.request.urlopen):
    """Fetch today's 5-minute bars. Tries the second Yahoo host when the first fails.
    `opener` exists so tests can run without the network."""
    last = None
    for host in YAHOO_HOSTS:
        req = urllib.request.Request(yahoo_url(symbol, host), headers={"User-Agent": USER_AGENT})
        try:
            with opener(req, timeout=timeout) as r:
                return parse_chart(r.read().decode("utf-8", "replace"), symbol, source="yahoo")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise DataError(f"{symbol}: Yahoo has no such ticker (HTTP 404)")
            last = f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            last = str(type(e).__name__)
    raise DataError(f"{symbol}: could not fetch Yahoo data ({last})")


def daily_stats(symbol, timeout=20, opener=urllib.request.urlopen):
    """Previous close and 20-session average daily volume from Yahoo daily bars
    (plan section 5 universe check). Raises DataError when they cannot be read."""
    last = None
    for host in YAHOO_HOSTS:
        req = urllib.request.Request(yahoo_url(symbol, host, rng="2mo", interval="1d"),
                                     headers={"User-Agent": USER_AGENT})
        try:
            with opener(req, timeout=timeout) as r:
                return parse_daily(r.read().decode("utf-8", "replace"), symbol)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise DataError(f"{symbol}: Yahoo has no such ticker (HTTP 404)")
            last = f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            last = str(type(e).__name__)
    raise DataError(f"{symbol}: could not fetch daily data ({last})")


def parse_daily(text, symbol, today=None):
    """{prev_close_c, avg_volume, sessions} from a Yahoo 1d chart. Today's partial session,
    if present, is left out: the rule is about completed sessions."""
    try:
        res = json.loads(text)["chart"]["result"][0]
        stamps = res["timestamp"]
        q = res["indicators"]["quote"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        raise DataError(f"{symbol}: daily data is not in the expected shape")
    rows = []
    for t, c, v in zip(stamps, q.get("close") or [], q.get("volume") or []):
        if c is None or v is None:
            continue
        rows.append((mc.to_ny(datetime.fromtimestamp(t, timezone.utc)).date(), c, v))
    today = today or mc.to_ny(datetime.now(timezone.utc)).date()
    rows = [r for r in rows if r[0] < today]
    if len(rows) < 5:
        raise DataError(f"{symbol}: too few daily bars ({len(rows)})")
    last20 = rows[-20:]
    return {"prev_close_c": _cents(rows[-1][1]),
            "avg_volume": int(sum(r[2] for r in last20) / len(last20)),
            "sessions": len(last20)}
