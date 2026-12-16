"""Crypto and gold signals, Stage B: see every signal, and keep score honestly.

Once an hour (3 minutes past) `python3 -m bot signals --loop`:
  1. fetches recent bars for each market from Yahoo: daily bars by default (the rule that
     held up out of sample, see CRYPTO_GOLD_PLAN.md), or hourly bars with "interval": "1h"
  2. walks the closed bars it has not seen yet, in time order, exactly like the backtest:
     an open signal is scored first (stop, target, channel or time exit), and a new signal
     is only taken when that market has nothing open
  3. records each new signal in the journal (bot/state/signals.json) and scores it bar by bar
     with trend.follow(): entry at the next bar's open, the same exits, costs in R
  4. sends a Telegram message for each new signal and each closed one
  5. once a day, re-runs the backtest (10 years daily, 2 years hourly), keeps its trades
     since the journal started, and checks every closed signal against them (drift check)

Signals only: nothing here talks to a broker. The first run starts from the latest bar (no
back-filling of old signals), so the journal is a true forward test. Educational only, not
financial advice.
"""
import contextlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from bot import trend
from bot.data import DataError

try:
    import fcntl
except ImportError:              # Windows: no lock, one process at a time is up to you
    fcntl = None

VERSION = 1
INTERVALS = ("1d", "1h")
LIVE_RANGE = {"1h": "60d", "1d": "2y"}         # enough bars to warm up a 200-bar average
BACKTEST_RANGE = dict(trend.RANGES)            # 730 days hourly, 10 years daily
BACKTEST_EVERY_S = 24 * 3600
LATE_AFTER_S = {"1h": 2 * 3600, "1d": 6 * 3600}   # found this long after the close = "late"
MAX_CATCH_UP_BARS = {"1h": 72, "1d": 10}       # after a long gap, look back at most this far
UNIT = {"1h": ("hourly", "h", "hour"), "1d": ("daily", "d", "day")}
SYMBOL = re.compile(r"^[A-Z0-9=.^-]{1,15}$")
NAMES = {"BTC-USD": "Bitcoin", "ETH-USD": "Ether", "SOL-USD": "Solana", "GC=F": "Gold futures",
         "MGC=F": "Micro gold futures", "GLD": "Gold ETF"}
GOLD_OZ_PER_MICRO = 10           # one micro gold futures contract (MGC) is 10 troy ounces
RULE_KEYS = ("lookback", "atr_n", "stop_atr", "target_r", "trend_ema", "max_hold", "exit_low", "allow_short")

DEFAULT_CONFIG = {"symbols": ["BTC-USD", "ETH-USD", "SOL-USD", "GC=F"], "interval": "1d",
                  **trend.PRESETS["daily"], "risk_usd": 100.0, "telegram": True, "fees": {}}
RANGES = {"lookback": (5, 200, int), "atr_n": (2, 100, int), "stop_atr": (0.5, 10.0, float),
          "target_r": (0.0, 20.0, float), "trend_ema": (2, 1000, int), "max_hold": (0, 1000, int),
          "exit_low": (0, 200, int), "risk_usd": (1.0, 1_000_000.0, float)}
# The gate to paper trading (CRYPTO_GOLD_PLAN.md section 7). Daily signals are rare (about 18
# a year on four markets), so their gate checks that the live process matches the backtest
# and that results sit inside the backtest's normal range, not 60 trades of fresh proof.
MAX_TREND_EMA = {"1h": 800, "1d": 400}       # must warm up inside LIVE_RANGE (gold: about 500 daily bars)
GATES = {"1h": {"closed": 60, "weeks": 8, "perf": "halves"},
         "1d": {"closed": 10, "weeks": 13, "perf": "normal_range"}}


class SignalsError(ValueError):
    pass


def load_config(path=None):
    """The signal settings: bot/signals.json if it exists, else the built-in defaults. The
    rule defaults follow the interval: the daily preset for "1d", the hourly one for "1h"."""
    raw = {}
    if path and Path(path).exists():
        try:
            raw = json.loads(Path(path).read_text())
        except ValueError as e:
            raise SignalsError(f"{path} is not valid JSON: {e}")
        if not isinstance(raw, dict):
            raise SignalsError(f"{path} must hold a JSON object")
        unknown = set(raw) - set(DEFAULT_CONFIG) - {"_comment"}
        if unknown:
            raise SignalsError(f"unknown setting(s) in {path}: {', '.join(sorted(unknown))}")
    interval = raw.get("interval", DEFAULT_CONFIG["interval"])
    preset = trend.PRESETS["hourly" if interval == "1h" else "daily"]
    cfg = {**DEFAULT_CONFIG, **preset, **{k: v for k, v in raw.items() if k != "_comment"}}
    return validate(cfg)


def validate(cfg):
    if cfg.get("interval") not in INTERVALS:
        raise SignalsError(f"interval must be one of {', '.join(INTERVALS)}")
    syms = cfg.get("symbols")
    if not isinstance(syms, list) or not syms or len(syms) > 12:
        raise SignalsError("symbols must be a list of 1 to 12 Yahoo symbols")
    cfg["symbols"] = [str(s).strip().upper() for s in syms]
    for s in cfg["symbols"]:
        if not SYMBOL.match(s):
            raise SignalsError(f"bad symbol {s!r}")
    for k, (lo, hi, kind) in RANGES.items():
        v = cfg.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise SignalsError(f"{k} must be a number from {lo} to {hi}")
        if kind is int and int(v) != v:
            raise SignalsError(f"{k} must be a whole number")
        cfg[k] = kind(v)
    if 0 < cfg["target_r"] < 1:
        raise SignalsError("target_r must be 0 (no fixed target) or at least 1")
    if cfg["max_hold"] == 1:
        raise SignalsError("max_hold must be 0 (no time limit) or at least 2")
    if cfg["trend_ema"] > MAX_TREND_EMA[cfg["interval"]]:
        raise SignalsError(f"trend_ema must be at most {MAX_TREND_EMA[cfg['interval']]} on {cfg['interval']} bars: "
                           f"the job fetches {LIVE_RANGE[cfg['interval']]} of data")
    if not (cfg["target_r"] or cfg["exit_low"] or cfg["max_hold"]):
        raise SignalsError("set at least one exit besides the stop: target_r, exit_low or max_hold")
    for k in ("allow_short", "telegram"):
        if not isinstance(cfg.get(k), bool):
            raise SignalsError(f"{k} must be true or false")
    fees = cfg.get("fees") or {}
    if not isinstance(fees, dict):
        raise SignalsError("fees must map a symbol to [fee %, slippage %]")
    for s, pair in fees.items():
        if (not isinstance(pair, list) or len(pair) != 2
                or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= 5 for x in pair)):
            raise SignalsError(f"fees for {s} must be [fee %, slippage %], each 0 to 5")
    cfg["fees"] = {str(s).upper(): [float(x) for x in v] for s, v in fees.items()}
    return cfg


def rule_of(cfg):
    return {k: cfg[k] for k in RULE_KEYS}


def costs(cfg, symbol):
    pair = cfg["fees"].get(symbol)
    return tuple(pair) if pair else trend.costs_for(symbol)


# ----- the journal file --------------------------------------------------------------------

def empty_journal(interval="1d", now_t=None):
    return {"version": VERSION, "interval": interval, "started_t": now_t, "markets": {}, "signals": [],
            "last_run": None, "runs": 0}


def load_journal(path):
    p = Path(path)
    if not p.exists():
        return empty_journal()
    try:
        j = json.loads(p.read_text())
    except ValueError as e:
        raise SignalsError(f"{p} is damaged ({e}); move it away to start a new journal")
    if not isinstance(j, dict) or j.get("version") != VERSION:
        raise SignalsError(f"{p} has version {j.get('version') if isinstance(j, dict) else '?'}, expected {VERSION}")
    j.setdefault("interval", "1h")            # journals from before daily bars were hourly
    return j


def save_journal(path, journal):
    """Write to a temporary file, then rename: a reader never sees half a file."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(journal, indent=1))
    os.replace(tmp, p)


@contextlib.contextmanager
def locked(path):
    """One signal run at a time (the hourly loop and a manual run could overlap)."""
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        if fcntl:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SignalsError("another signal run is in progress")
        yield


# ----- one market, one run -----------------------------------------------------------------

def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="minutes").replace("+00:00", "Z")


OPEN_ONLY = ("r_now", "last", "last_t", "channel", "exit_next_open")


def _apply(sig, res):
    """Copy a follow() result into the journal entry."""
    sig["status"] = res["status"]
    for k in ("entry_t", "entry", "stop", "target", "exit", "exit_t", "bars", "r_gross", "cost_r",
              "r_net", "reason") + OPEN_ONLY:
        if k in res:
            sig[k] = res[k]
    if res["status"] not in ("open", "pending", "missing", "invalid"):
        for k in OPEN_ONLY:
            sig.pop(k, None)


def _r4(x):
    return trend._rnd(x)


def _score(sig, bars, p, fee, slip):
    """Score a signal with the rule and the costs it was recorded with."""
    return trend.follow(bars, sig["signal_t"], sig["side"], sig["atr"], sig.get("rule", p),
                        sig.get("fee_pct", fee), sig.get("slip_pct", slip))


def _locate(sig, bars, symbol, iv):
    """Yahoo can re-stamp a daily bar (gold futures: 05:00 UTC one day, 14:30 UTC the next).
    The bar's close time does not change, so find the signal bar by that and keep scoring."""
    if any(b.t == sig["signal_t"] for b in bars):
        return
    for b in bars:
        if trend.bar_close_t(symbol, iv, b.t) == sig.get("signal_close_t"):
            sig.setdefault("restamped", []).append([sig["signal_t"], b.t])
            sig["signal_t"] = b.t
            return


def process(symbol, bars, journal, cfg, now_t):
    """Walk the closed bars this market has not seen. Returns (new signals, closed signals)."""
    p, iv = rule_of(cfg), cfg["interval"]
    fee, slip = costs(cfg, symbol)
    m = journal["markets"].setdefault(symbol, {"last_bar": None})
    if m["last_bar"] is not None and bars[-1].t < m["last_bar"]:
        # Yahoo sometimes answers with older data; walking it again would repeat signals
        m["warning"] = f"stale data: newest bar {_iso(bars[-1].t)} is older than the last seen {_iso(m['last_bar'])}"
        m["checked_t"] = now_t
        return [], []
    m["warning"] = None
    a, e = trend.atr(bars, p["atr_n"]), trend.ema([b.c for b in bars], p["trend_ema"])
    if e[-1] is None:
        raise SignalsError(f"only {len(bars)} bars: not enough for the {p['trend_ema']}-bar average")
    if m["last_bar"] is None:
        start = len(bars) - 1                                   # first run: no back-filling
    else:
        start = next((i for i, b in enumerate(bars) if b.t > m["last_bar"]), len(bars))
        start = max(start, len(bars) - MAX_CATCH_UP_BARS[iv])
    open_sig = next((s for s in journal["signals"] if s["symbol"] == symbol
                     and s["status"] in ("pending", "open")), None)
    if open_sig:
        _locate(open_sig, bars, symbol, iv)
    seen = {s["id"] for s in journal["signals"]}
    new, closed = [], []
    for i in range(start, len(bars)):
        closed_here = False
        if open_sig:
            res = _score(open_sig, bars[:i + 1], p, fee, slip)
            if res["status"] not in ("open", "pending", "missing", "invalid"):
                _apply(open_sig, res)
                open_sig["closed_found_t"] = now_t
                closed.append(open_sig)
                closed_here = res["exit_t"] == bars[i].t
                open_sig = None
        if open_sig is None and not closed_here:
            side = trend._signal(bars, i, p, a, e)
            if side and f"{symbol}-{bars[i].t}" not in seen:
                stop, target = trend._levels(side, bars[i].c, a[i], p)
                close_t = trend.bar_close_t(symbol, iv, bars[i].t)
                open_sig = {"id": f"{symbol}-{bars[i].t}", "symbol": symbol, "market": trend.market_of(symbol),
                            "interval": iv, "side": side, "signal_t": bars[i].t, "signal_close_t": close_t,
                            "found_t": now_t, "late": now_t - close_t > LATE_AFTER_S[iv],
                            "ref": bars[i].c, "atr": a[i], "plan_stop": _r4(stop),
                            "plan_target": _r4(target), "trend_ema": _r4(e[i]),
                            "fee_pct": fee, "slip_pct": slip, "rule": p, "status": "pending"}
                journal["signals"].append(open_sig)
                seen.add(open_sig["id"])
                new.append(open_sig)
    if open_sig:
        _apply(open_sig, _score(open_sig, bars, p, fee, slip))
    m["last_bar"] = max(bars[-1].t, m["last_bar"] or 0)
    m["latest"] = dict(trend.latest(bars, p, cfg["risk_usd"]), close_t=trend.bar_close_t(symbol, iv, bars[-1].t))
    m["error"] = None
    m["checked_t"] = now_t
    return new, closed


# ----- messages ----------------------------------------------------------------------------

def _px(x):
    if x is None:
        return "-"
    return f"{x:,.2f}" if x >= 100 else (f"{x:,.4f}" if x >= 0.01 else f"{x:.6g}")


def size_line(symbol, ref, stop, risk_usd):
    if not ref or ref == stop:
        return "Size: not available (the stop is at the price)"
    units = risk_usd / abs(ref - stop)
    line = f"Size for ${risk_usd:,.0f} risk: {units:,.4g} units (${units * ref:,.0f})"
    if trend.market_of(symbol) == "gold":
        line += f"; micro gold futures are {GOLD_OZ_PER_MICRO} oz a contract = {units / GOLD_OZ_PER_MICRO:.2f} contracts"
        if units < GOLD_OZ_PER_MICRO:
            line += " (less than one: one contract would risk more than this)"
    return line


def exits_text(cfg, side="buy"):
    """The exits of the rule in words."""
    word, _, unit = UNIT[cfg["interval"]]
    parts = [f"stop {cfg['stop_atr']:g} x ATR"]
    if cfg["target_r"]:
        parts.append(f"target {cfg['target_r']:g}R")
    if cfg["exit_low"]:
        edge = "low" if side == "buy" else "high"
        parts.append(f"out after a {word} close beyond the {cfg['exit_low']}-{unit} {edge}")
    if cfg["max_hold"]:
        parts.append(f"out after {cfg['max_hold']} {unit}s")
    return ", ".join(parts)


def new_message(sig, journal, cfg, backtest=None):
    name = NAMES.get(sig["symbol"], sig["symbol"])
    word, short, _ = UNIT[cfg["interval"]]
    when = datetime.fromtimestamp(sig["signal_close_t"], timezone.utc).strftime("%H:%M UTC %a %d %b")
    lines = [f"SIGNAL {sig['side'].upper()} {sig['symbol']} ({name}), {word} close {when}"]
    if sig["late"]:
        lines.append(f"Found {(sig['found_t'] - sig['signal_close_t']) / 3600:.0f} h late (the signal job was not running).")
    tgt = f"target {_px(sig['plan_target'])}" if sig.get("plan_target") is not None else "no fixed target"
    lines += [f"Ref price {_px(sig['ref'])}. Planned stop {_px(sig['plan_stop'])}, {tgt}.",
              f"Exits: {exits_text(cfg, sig['side'])}.",
              "The journal enters at the next bar's open and keeps score from there.",
              size_line(sig["symbol"], sig["ref"], sig["plan_stop"], cfg["risk_usd"])]
    if sig["market"] == "crypto":
        others = [s["symbol"] for s in journal["signals"] if s is not sig and s["market"] == "crypto"
                  and s["status"] in ("pending", "open")]
        if others:
            lines.append(f"Crypto moves together: {', '.join(others)} already open. Keep total crypto risk "
                         f"inside your limit (one bucket).")
    if backtest and backtest.get("trades"):
        lines.append(f"Backtest: {backtest['trades']} trades, {backtest['win_rate'] * 100:.0f}% wins, "
                     f"{backtest['avg_r']:+.2f}R a trade after costs.")
        if backtest["avg_r"] <= 0:
            lines.append("Warning: this rule LOST money on this market after costs in the backtest.")
    lines.append("Signal only: nothing was sent to a broker. Not financial advice.")
    return "\n".join(lines)


def closed_message(sig):
    n, unit = sig.get("bars"), UNIT[sig.get("interval", "1h")][2]
    return (f"SIGNAL CLOSED {sig['symbol']} {sig['side']}: {sig['status']}, {sig['r_net']:+.2f}R after costs "
            f"({sig['r_gross']:+.2f}R before). In {_px(sig['entry'])}, out {_px(sig['exit'])}"
            + (f", {n} {unit}{'s' if n != 1 else ''}." if n else ".") + " Journal only, no order.")


# ----- forward results ---------------------------------------------------------------------

def forward_stats(signals):
    done = [s for s in sorted(signals, key=lambda s: s["signal_t"]) if s.get("r_net") is not None]
    if not done:
        return {"closed": 0}
    rs = [s["r_net"] for s in done]
    cum = peak = dd = 0.0
    streak = longest = 0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        streak = streak + 1 if r < 0 else 0
        longest = max(longest, streak)
    half = len(rs) // 2
    avg = lambda xs: round(sum(xs) / len(xs), 3) if xs else None  # noqa: E731
    return {"closed": len(rs), "win_rate": round(sum(r > 0 for r in rs) / len(rs), 3), "avg_r": avg(rs),
            "total_r": round(sum(rs), 2), "max_drawdown_r": round(dd, 2), "longest_losing_streak": longest,
            "first_half_avg_r": avg(rs[:half]), "second_half_avg_r": avg(rs[half:]),
            "first_t": done[0]["signal_t"], "last_t": done[-1]["signal_t"]}


def normal_range(markets, n):
    """5th and 50th percentile of the total R of n trades in a row, from the backtest trades
    of every market in time order: what n trades of this rule usually add up to."""
    seq = sorted((t for m in (markets or {}).values() for t in (m.get("backtest_rs") or [])), key=lambda t: t[0])
    rs = [t[1] for t in seq]
    if n < 1 or len(rs) < n + 5:
        return None
    sums, run = [], sum(rs[:n])
    sums.append(run)
    for i in range(n, len(rs)):
        run += rs[i] - rs[i - n]
        sums.append(run)
    sums.sort()
    return {"n": n, "p5": round(sums[int(0.05 * (len(sums) - 1))], 2), "p50": round(sums[len(sums) // 2], 2),
            "windows": len(sums)}


def drift(signals, markets, started_t=None):
    """Each closed signal next to the backtest trade with the same entry bar. "matched": same
    exit and R (within 0.05R); "differs": the backtest scored it another way; "waiting": it
    closed after the last backtest run; "not in backtest": the backtest was in another trade
    then (it can happen in the first weeks of a journal). The other way round, "missed by
    journal": a backtest trade entered after the journal started that the journal does not
    have (the job was off too long, or the journal was in another trade). Returns (rows, counts)."""
    rows, counts = [], {"matched": 0, "differs": 0, "waiting": 0, "not in backtest": 0, "missed by journal": 0}
    for s in signals:
        if s.get("r_net") is None:
            continue
        m = (markets or {}).get(s["symbol"]) or {}
        bt = {t[0]: t for t in (m.get("backtest_trades") or [])}
        t = bt.get(s.get("entry_t"))
        if t is not None:
            ok = t[1] == s["status"] and abs(t[2] - s["r_net"]) <= 0.05
            state = "matched" if ok else "differs"
        elif (m.get("backtest_t") or 0) <= (s.get("closed_found_t") or 0):
            state = "waiting"
        else:
            state = "not in backtest"
        counts[state] += 1
        rows.append({"id": s.get("id"), "state": state, "journal": [s["status"], s["r_net"]],
                     "backtest": None if t is None else [t[1], t[2]]})
    if started_t:
        have = {(s["symbol"], s.get("entry_t")) for s in signals}
        for sym, m in (markets or {}).items():
            for t in m.get("backtest_trades") or []:
                if t[0] >= started_t and (sym, t[0]) not in have:
                    counts["missed by journal"] += 1
                    rows.append({"id": f"{sym}-entry-{t[0]}", "state": "missed by journal", "journal": None,
                                 "backtest": [t[1], t[2]]})
    return rows, counts


def gate(signals, now_t, interval="1h", started_t=None, markets=None):
    """The gate to paper trading. All checks must pass; one is left for a person."""
    g = GATES[interval]
    st = forward_stats(signals)
    first = started_t or min((s["signal_t"] for s in signals), default=None)
    weeks = 0.0 if first is None else (now_t - first) / (7 * 86400)
    checks = [
        {"check": f"at least {g['closed']} closed signals", "ok": st["closed"] >= g["closed"], "value": st["closed"]},
        {"check": f"at least {g['weeks']} weeks of running", "ok": weeks >= g["weeks"], "value": round(weeks, 1)},
    ]
    if g["perf"] == "halves":
        checks.append({"check": "positive after costs in both halves",
                       "value": [st.get("first_half_avg_r"), st.get("second_half_avg_r")],
                       "ok": bool(st["closed"] >= 2 and st["first_half_avg_r"] > 0 and st["second_half_avg_r"] > 0)})
    else:
        nr = normal_range(markets, st["closed"]) if st["closed"] else None
        ok = bool(nr and st["total_r"] >= nr["p5"])
        checks.append({"check": "forward total inside the backtest's normal range (above its worst 5%)",
                       "value": [st.get("total_r"), nr and nr["p5"]], "ok": ok})
    _, counts = drift(signals, markets, started_t)
    both = st["closed"] + counts["missed by journal"]
    checks.append({"check": "journal and backtest agree (none differ, at least 90% of trades in both)",
                   "value": counts, "ok": bool(st["closed"] and counts["differs"] == 0 and counts["waiting"] == 0
                                               and counts["matched"] >= 0.9 * both)})
    return {"passed": all(c["ok"] for c in checks), "checks": checks,
            "note": "Also needed by hand: each 'not in backtest' row explained, and your own test fills "
                    "close to the journal's prices."}


# ----- a full run --------------------------------------------------------------------------

def _err(e):
    text = str(e) if isinstance(e, (DataError, SignalsError)) else f"{type(e).__name__}: {e}"
    return text[:200]


def yahoo(symbol, rng, interval):
    return trend.fetch(symbol, interval=interval, rng=rng)


def run_once(cfg, journal_path, fetch=None, send=None, now=time.time, log=print):
    """One pass over every market. `fetch(symbol, rng)` and `send(text)` are injectable."""
    iv = cfg["interval"]
    fetch = fetch or (lambda sym, rng: yahoo(sym, rng, iv))
    with locked(journal_path):
        now_t = int(now())
        j = load_journal(journal_path) if Path(journal_path).exists() else empty_journal(iv, now_t)
        if j["interval"] != iv:
            raise SignalsError(f"{journal_path} was recorded on {j['interval']} bars and the settings say {iv}. "
                               f"Move the journal away to start a new one, or set \"interval\": \"{j['interval']}\".")
        j["started_t"] = j.get("started_t") or now_t
        if j.get("rule") and j["rule"] != rule_of(cfg):
            log("note: the rule settings changed since the journal started; new signals use the new rule")
        j["rule"] = rule_of(cfg)
        messages = []
        for sym in cfg["symbols"]:
            m = j["markets"].setdefault(sym, {"last_bar": None})
            try:
                bars = fetch(sym, LIVE_RANGE[iv])
                new, closed = process(sym, bars, j, cfg, now_t)
            except Exception as e:                 # one bad market must not stop the others
                m["error"] = _err(e)
                m["checked_t"] = now_t
                log(f"{sym}: {m['error']}")
                continue
            for s in new:                          # alerts first: a later failure cannot drop them
                messages.append(new_message(s, j, cfg, m.get("backtest")))
            messages += [closed_message(s) for s in closed]
            log(f"{sym}: {len(bars)} bars to {_iso(bars[-1].t)}, {len(new)} new, {len(closed)} closed"
                + (f" ({m['warning']})" if m.get("warning") else ""))
            if now_t - (m.get("backtest_t") or 0) > BACKTEST_EVERY_S or m.get("backtest_rule") != rule_of(cfg):
                try:
                    hist = fetch(sym, BACKTEST_RANGE[iv])
                    fee, slip = costs(cfg, sym)
                    trades = trend.backtest(hist, rule_of(cfg), fee, slip)
                    m["backtest"] = trend.summary(trades, hist)
                    m["backtest_rs"] = [[t["entry_t"], t["r_net"]] for t in trades]
                    m["backtest_trades"] = [[t["entry_t"], t["reason"], t["r_net"]] for t in trades
                                            if t["entry_t"] >= j["started_t"] - 7 * 86400]
                    m["backtest_t"], m["backtest_rule"], m["backtest_error"] = now_t, rule_of(cfg), None
                except Exception as e:             # keep yesterday's backtest; try again next run
                    m["backtest_error"] = _err(e)
                    log(f"{sym}: backtest not refreshed: {m['backtest_error']}")
        j["last_run"] = now_t
        j["runs"] = j.get("runs", 0) + 1
        save_journal(journal_path, j)
    if send and cfg["telegram"]:
        for text in messages:
            ok, why = send(text)
            if not ok:
                log(f"telegram: {why}")
    return j, messages


def seconds_to_next_run(now_t, minute=3):
    """Run at HH:03, after the hourly bar has closed and Yahoo has caught up. Daily bars are
    checked every hour too: each market's day closes at a different hour."""
    nxt = (now_t // 3600) * 3600 + minute * 60
    if nxt <= now_t:
        nxt += 3600
    return nxt - now_t
