"""Trend signals for markets that trade around the clock: crypto and gold.

The rule (one rule, few settings, tested before trusted):
  BUY     when a bar closes above the highest high of the previous `lookback` bars
          AND above its `trend_ema`-bar average (only trade with the bigger trend)
  STOP    `stop_atr` x ATR(`atr_n`) under the entry (wider when the market is wild)
  TARGET  `target_r` x the risk above the entry (0 = no fixed target)
  CHANNEL out at the next open after a close below the lowest low of the previous
          `exit_low` bars (0 = off): lets a trend run, cuts it when it turns
  TIME    out after `max_hold` bars (0 = no time limit)
  SELL (short) is the mirror image, only with allow_short (futures; spot crypto cannot short)

Two presets. "daily" is the default since the December 2026 research (CRYPTO_GOLD_PLAN.md):
on daily bars it made money after costs in every out-of-sample year from 2021 on, for
BTC, ETH, SOL and gold, and on nine markets never used to choose it. "hourly" is the first
rule; hourly crypto breakouts lost money after fees.

The order goes in at the NEXT bar's open (no look-ahead). If one bar touches both the stop
and the target, the stop is assumed first. A gap through the stop fills at the open.
Costs (fee + slippage, each side) come off every trade, in R.

Data: Yahoo chart API (hourly about 2 years, daily 10 years). Read-only; nothing here sends
an order. Educational only, not financial advice.
"""
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bot.data import USER_AGENT, YAHOO_HOSTS, DataError

NY = ZoneInfo("America/New_York")
DEFAULTS = {"lookback": 20, "atr_n": 14, "stop_atr": 2.0, "target_r": 3.0, "trend_ema": 200,
            "max_hold": 48, "exit_low": 0, "allow_short": False}
PRESETS = {"hourly": dict(DEFAULTS),
           "daily": {"lookback": 20, "atr_n": 14, "stop_atr": 2.0, "target_r": 5.0, "trend_ema": 200,
                     "max_hold": 0, "exit_low": 20, "allow_short": False}}
RANGES = {"1h": "730d", "1d": "10y"}      # the most history Yahoo gives as real bars
# fee %, slippage % per side. Crypto: Alpaca's first tier (25 bps taker) plus a little slip.
# Gold: micro gold futures (MGC), commission and a tick of slippage are a few hundredths of 1%.
COSTS = {"crypto": (0.25, 0.05), "gold": (0.01, 0.02)}
GOLD = {"GC=F", "MGC=F", "GLD", "IAU", "PAXG-USD", "XAUUSD=X"}
INTERVAL_SECONDS = {"1h": 3600, "4h": 14400, "1d": 86400, "30m": 1800, "15m": 900}


@dataclass(frozen=True)
class Bar:
    t: int          # bar start, Unix seconds UTC
    o: float
    h: float
    l: float        # noqa: E741
    c: float
    v: float


def market_of(symbol):
    return "gold" if symbol.upper() in GOLD else "crypto"


def costs_for(symbol):
    return COSTS[market_of(symbol)]


def bar_close_t(symbol, interval, t):
    """When the bar that starts at t has closed; always after t. Hourly: one hour later.
    Daily: crypto pairs (BTC-USD, BTC-EUR) and forex (=X) after a 24-hour day; futures (=F)
    at the first 17:00 New York after t (Yahoo's gold futures day runs 18:00 to 17:00, and a
    bar stamped in the evening session belongs to the next day); stocks and ETFs at the first
    16:00 New York after t. Other symbols with a dash count as 24-hour: a day late, never early."""
    if interval != "1d":
        return t + INTERVAL_SECONDS.get(interval, 3600)
    sym = symbol.upper()
    if sym.endswith("=F"):
        hour = 17
    elif "-" in sym or sym.endswith("=X"):
        return t + 86400
    else:
        hour = 16
    local = datetime.fromtimestamp(t, NY)
    day = local.date()
    close = datetime(day.year, day.month, day.day, hour, tzinfo=NY)
    if close.timestamp() <= t:
        day = day + timedelta(days=1)
        close = datetime(day.year, day.month, day.day, hour, tzinfo=NY)
    return int(close.timestamp())


# ----- data ------------------------------------------------------------------------------

def parse_chart(text, symbol, interval="1h", now=None):
    """Yahoo chart JSON -> bars. Bars with a missing price are dropped, and so is a last bar
    that has not closed yet (it would change after the signal was taken)."""
    try:
        res = json.loads(text)["chart"]["result"][0]
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        cols = [q.get(k) or [] for k in ("open", "high", "low", "close")]
        vol = q.get("volume") or []
        if not isinstance(ts, list) or not all(isinstance(c, list) for c in cols) or not isinstance(vol, list):
            raise TypeError("chart arrays")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise DataError(f"{symbol}: Yahoo sent no chart data")
    num = (int, float)
    out = []
    for i, t in enumerate(ts):
        vals = [c[i] if i < len(c) else None for c in cols]
        # skip bars with a missing, non-numeric or non-positive price (Yahoo sends nulls)
        if not isinstance(t, num) or any(isinstance(v, bool) or not isinstance(v, num) or v <= 0 for v in vals):
            continue
        v = vol[i] if i < len(vol) and isinstance(vol[i], num) else 0
        out.append(Bar(int(t), *map(float, vals), float(v)))
    now = time.time() if now is None else now
    while out and bar_close_t(symbol, interval, out[-1].t) > now:
        out.pop()
    if not out:
        raise DataError(f"{symbol}: no complete bars")
    return out


def fetch(symbol, interval="1h", rng="730d", timeout=20, opener=urllib.request.urlopen, now=None):
    last = None
    for host in YAHOO_HOSTS:
        url = "https://%s/v8/finance/chart/%s?%s" % (host, urllib.parse.quote(symbol.upper()),
                                                     urllib.parse.urlencode({"range": rng, "interval": interval}))
        try:
            with opener(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout) as r:
                return parse_chart(r.read().decode("utf-8", "replace"), symbol, interval, now)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise DataError(f"{symbol}: Yahoo has no such ticker (HTTP 404)")
            last = f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as e:
            last = type(e).__name__
    raise DataError(f"{symbol}: could not fetch Yahoo data ({last})")


# ----- indicators ------------------------------------------------------------------------

def atr(bars, n):
    """Wilder's average true range; None until there are n bars."""
    out, prev = [None] * len(bars), None
    trs = []
    for i, b in enumerate(bars):
        tr = b.h - b.l if i == 0 else max(b.h - b.l, abs(b.h - bars[i - 1].c), abs(b.l - bars[i - 1].c))
        trs.append(tr)
        if i == n - 1:
            prev = sum(trs) / n
        elif i >= n:
            prev = (prev * (n - 1) + tr) / n
        out[i] = prev
    return out


def ema(values, n):
    out, k, prev = [None] * len(values), 2 / (n + 1), None
    for i, v in enumerate(values):
        if i == n - 1:
            prev = sum(values[:n]) / n
        elif i >= n:
            prev = v * k + prev * (1 - k)
        out[i] = prev
    return out


# ----- signals and the backtest ----------------------------------------------------------

def _signal(bars, i, p, a, e):
    """'buy', 'sell' or None for the bar that just closed at index i."""
    lb = p["lookback"]
    if i < lb or a[i] is None or e[i] is None or a[i] <= 0:
        return None
    window = bars[i - lb:i]
    b = bars[i]
    if b.c > max(x.h for x in window) and b.c > e[i]:
        return "buy"
    if p.get("allow_short") and b.c < min(x.l for x in window) and b.c < e[i]:
        return "sell"
    return None


def _levels(side, entry, atr_now, p):
    """(stop, target); target is None when the rule has no fixed target."""
    risk = p["stop_atr"] * atr_now
    tr = p.get("target_r") or 0
    if side == "buy":
        return entry - risk, (entry + tr * risk) if tr else None
    return entry + risk, (entry - tr * risk) if tr else None


def _open(side, entry, atr_now, p, i0):
    stop, target = _levels(side, entry, atr_now, p)
    return {"side": side, "i0": i0, "entry": entry, "stop": stop, "stop0": stop, "target": target}


def _exit(pos, b, i, p):
    """(price, reason) if bar b ends the position, else None. A channel exit decided at the
    last close goes out at this bar's open. Stop first when one bar touches both; a gap
    through the stop fills at the open; a gap past the target fills at the open."""
    buy = pos["side"] == "buy"
    if pos.get("exit_next"):
        return b.o, "channel"
    if (b.l <= pos["stop"]) if buy else (b.h >= pos["stop"]):
        return (min(pos["stop"], b.o) if buy else max(pos["stop"], b.o)), "stop"
    if pos["target"] is not None and ((b.h >= pos["target"]) if buy else (b.l <= pos["target"])):
        return (max(pos["target"], b.o) if buy else min(pos["target"], b.o)), "target"
    if p.get("max_hold") and i - pos["i0"] + 1 >= p["max_hold"]:
        return b.c, "time"
    return None


def channel_level(bars, i, side, n):
    """The level a close at bar i must cross for a channel exit: the lowest low (buy) or
    highest high (sell) of the n bars before bar i. None when off or not enough bars."""
    if not n or i < n:
        return None
    window = bars[i - n:i]
    return min(x.l for x in window) if side == "buy" else max(x.h for x in window)


def _channel_exit(bars, i, pos, p):
    lvl = channel_level(bars, i, pos["side"], p.get("exit_low"))
    if lvl is None:
        return False
    return bars[i].c < lvl if pos["side"] == "buy" else bars[i].c > lvl


def _r(pos, price, side_cost):
    """(gross R, cost R) for leaving the position at `price`."""
    risk = abs(pos["entry"] - pos["stop0"])
    gross = ((price - pos["entry"]) if pos["side"] == "buy" else (pos["entry"] - price)) / risk
    return gross, (pos["entry"] + price) * side_cost / risk


def _rnd(x):
    """Prices to 8 significant digits: exact enough for BTC at 100,000 and for coins under
    a cent (rounding to 4 decimals turned those into 0)."""
    return None if x is None else float(f"{x:.8g}")


def _trade(pos, bars, i, price, reason, side_cost):
    gross, cost = _r(pos, price, side_cost)
    return {"side": pos["side"], "entry_t": bars[pos["i0"]].t, "exit_t": bars[i].t,
            "entry": _rnd(pos["entry"]), "stop": _rnd(pos["stop0"]),
            "target": _rnd(pos["target"]), "exit": _rnd(price), "reason": reason,
            "bars": i - pos["i0"] + 1, "r_gross": round(gross, 4), "cost_r": round(cost, 4),
            "r_net": round(gross - cost, 4)}


def backtest(bars, params=None, fee_pct=0.0, slip_pct=0.0):
    """Every trade the rule would have taken, one position at a time."""
    p = {**DEFAULTS, **(params or {})}
    a, e = atr(bars, p["atr_n"]), ema([b.c for b in bars], p["trend_ema"])
    side_cost = (fee_pct + slip_pct) / 100
    trades, pos = [], None
    for i, b in enumerate(bars):
        if pos:
            hit = _exit(pos, b, i, p)
            if hit:
                trades.append(_trade(pos, bars, i, hit[0], hit[1], side_cost))
                pos = None
                continue
            pos["exit_next"] = _channel_exit(bars, i, pos, p)
        if pos is None and i + 1 < len(bars):
            side = _signal(bars, i, p, a, e)
            if side:
                pos = _open(side, bars[i + 1].o, a[i], p, i + 1)
    return trades


def follow(bars, signal_t, side, atr_at_signal, params=None, fee_pct=0.0, slip_pct=0.0):
    """Score one recorded signal exactly as the backtest would: entry at the open of the bar
    after the signal bar, then the same exit rule. The ATR is the one saved when the signal
    fired, so the levels do not move when later data is fetched. Returns status "missing"
    (signal bar not in these bars), "pending" (no entry bar yet), "open" (with the result so
    far at the last close) or the closed trade with status = its exit reason."""
    p = {**DEFAULTS, **(params or {})}
    side_cost = (fee_pct + slip_pct) / 100
    if not atr_at_signal or atr_at_signal <= 0:
        return {"status": "invalid"}
    idx = next((i for i, b in enumerate(bars) if b.t == signal_t), None)
    if idx is None:
        return {"status": "missing"}
    if idx + 1 >= len(bars):
        return {"status": "pending"}
    pos = _open(side, bars[idx + 1].o, atr_at_signal, p, idx + 1)
    for i in range(idx + 1, len(bars)):
        hit = _exit(pos, bars[i], i, p)
        if hit:
            return {"status": hit[1], **_trade(pos, bars, i, hit[0], hit[1], side_cost)}
        pos["exit_next"] = _channel_exit(bars, i, pos, p)
    gross, cost = _r(pos, bars[-1].c, side_cost)
    return {"status": "open", "side": side, "entry_t": bars[idx + 1].t, "entry": _rnd(pos["entry"]),
            "stop": _rnd(pos["stop0"]), "target": _rnd(pos["target"]), "last": bars[-1].c,
            "last_t": bars[-1].t, "bars": len(bars) - idx - 1, "r_now": round(gross - cost, 4),
            "exit_next_open": bool(pos.get("exit_next")),
            "channel": _rnd(channel_level(bars, len(bars), side, p.get("exit_low")))}


def summary(trades, bars=None):
    n = len(trades)
    if not n:
        return {"trades": 0}
    rs = [t["r_net"] for t in trades]
    cum = peak = dd = 0.0
    streak = longest = 0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        streak = streak + 1 if r < 0 else 0
        longest = max(longest, streak)
    span_days = ((bars[-1].t - bars[0].t) / 86400) if bars and len(bars) > 1 else None
    half = n // 2

    def part(ts):
        if not ts:
            return {"trades": 0}
        w = [t for t in ts if t["r_net"] > 0]
        return {"trades": len(ts), "win_rate": round(len(w) / len(ts), 3),
                "avg_r": round(sum(t["r_net"] for t in ts) / len(ts), 3)}

    wins = [r for r in rs if r > 0]
    return {"trades": n, "win_rate": round(len(wins) / n, 3),
            "avg_r_gross": round(sum(t["r_gross"] for t in trades) / n, 3),
            "avg_cost_r": round(sum(t["cost_r"] for t in trades) / n, 3),
            "avg_r": round(sum(rs) / n, 3), "total_r": round(sum(rs), 2),
            "avg_win_r": round(sum(wins) / len(wins), 2) if wins else None,
            "max_drawdown_r": round(dd, 2), "longest_losing_streak": longest,
            "trades_per_day": round(n / span_days, 2) if span_days else None,
            "days": round(span_days, 1) if span_days else None,
            "by_exit": {k: sum(t["reason"] == k for t in trades) for k in ("target", "stop", "channel", "time")},
            "first_half": part(trades[:half]), "second_half": part(trades[half:])}


def latest(bars, params=None, risk_usd=None):
    """What the rule says about the last closed bar: a fresh signal with entry, stop and
    target (and size for `risk_usd`), or the level it is waiting for."""
    p = {**DEFAULTS, **(params or {})}
    a, e = atr(bars, p["atr_n"]), ema([b.c for b in bars], p["trend_ema"])
    i = len(bars) - 1
    b = bars[i]
    side = _signal(bars, i, p, a, e)
    out = {"bar_t": b.t, "close": b.c, "atr": _rnd(a[i]), "trend_ema": _rnd(e[i]),
           "trend": None if e[i] is None else ("up" if b.c > e[i] else "down"),
           "breakout_high": _rnd(max(x.h for x in bars[i - p["lookback"]:i])) if i >= p["lookback"] else None,
           "breakout_low": _rnd(min(x.l for x in bars[i - p["lookback"]:i])) if i >= p["lookback"] else None,
           "signal": side}
    if side:
        stop, target = _levels(side, b.c, a[i], p)
        out.update(entry_ref=b.c, stop=_rnd(stop), target=_rnd(target))
        if risk_usd:
            out["units"] = round(risk_usd / abs(b.c - stop), 6)
            out["notional_usd"] = round(out["units"] * b.c, 2)
    return out


def _half(h):
    if not h.get("trades"):
        return "no trades"
    return f"{h['trades']} trades, win {h['win_rate'] * 100:.0f}%, {h['avg_r']:+.3f}R"


def _rate(per_day):
    if not per_day:
        return "-"
    return f"{per_day:g} a day" if per_day >= 0.5 else f"{per_day * 365:.1f} a year"


def text(symbol, s, live, p, fee_pct, slip_pct):
    lines = [f"{symbol} ({market_of(symbol)}): costs {fee_pct:g}% + {slip_pct:g}% slippage each side"]
    if not s.get("trades"):
        lines.append("  no trades in this data")
    else:
        lines += [
            f"  {s['trades']} trades over {s['days']:.0f} days ({_rate(s['trades_per_day'])}): win {s['win_rate'] * 100:.1f}%, "
            f"avg {s['avg_r']:+.3f}R after costs ({s['avg_r_gross']:+.3f}R before, costs {s['avg_cost_r']:.3f}R)",
            f"  total {s['total_r']:+.1f}R, worst drawdown {s['max_drawdown_r']:.1f}R, longest losing streak {s['longest_losing_streak']}; "
            f"exits: {s['by_exit']['target']} target, {s['by_exit']['stop']} stop, "
            f"{s['by_exit']['channel']} channel, {s['by_exit']['time']} time",
            f"  first half: {_half(s['first_half'])} | second half: {_half(s['second_half'])}"]
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(live["bar_t"]))
    if live["signal"]:
        tgt = f"target {live['target']:g}" if live.get("target") is not None else "no fixed target"
        line = (f"  NOW ({when}): {live['signal'].upper()} signal, ref {live['entry_ref']:g}, "
                f"stop {live['stop']:g}, {tgt}")
        if "units" in live:
            line += f", {live['units']:g} units (${live['notional_usd']:,.0f}) for the risk given"
        lines.append(line)
    elif live.get("breakout_high") is None or live.get("trend_ema") is None:
        lines.append(f"  NOW ({when}): no signal. Close {live['close']:g}; not enough bars yet for the "
                     f"breakout level and the trend average")
    else:
        lines.append(f"  NOW ({when}): no signal. Close {live['close']:g}, trend {live['trend']}, "
                     f"breakout above {live['breakout_high']:g} (needs trend up, above {live['trend_ema']:g})")
    return "\n".join(lines)
