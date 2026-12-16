"""Research: a portfolio backtest and the tests that say how far to trust it.

Nothing here changes how the bot trades. It reads history, replays the same code the live
loop runs (bot/runner.py, risk, sizing, strategy), and writes a report.

1. Portfolio backtest. All of a day's tickers share one session, as they do live: the
   daily trade count, the loss limits, the consecutive-loss halt, open risk and cash are
   shared. Exits are applied in time order, so a loss at 11:00 can only affect decisions
   after 11:00 (no look-ahead). Universe and SPY rules from plan section 5 apply.
2. Gate (plan section 7A): 70/30 chronological split, validate.gate on both parts.
3. Period stability: the same rules, measured quarter by quarter. A strategy that only
   made money in one quarter is fragile, even if the total looks fine.
4. Monte Carlo: the trade results resampled 2,000 times (fixed seed, so it repeats).
   Gives the range of drawdowns and outcomes the same edge could have produced, and the
   chance of reaching the 10% stop-the-strategy drawdown.
5. Robustness grid: target, trigger buffer and volume ratio one step either side of the
   config. A good setting sits on a plateau where its neighbours also make money; a lone
   good cell is likely luck. The grid is for reading, never for picking new settings.
6. Exit variants the plan forbids without a separate test (section 7A): stop to
   breakeven after +1R, and half the position out at +1.5R. This is that test.
"""
from __future__ import annotations

import random
from datetime import time, timedelta, timezone

from bot import backtest, exits, runner, screen, validate
from bot import market_calendar as mc
from bot import state as st
from bot import store as store_module

BAR = timedelta(minutes=5)
VARIANTS = ("base", "breakeven_1r", "partial_1_5r")
GRID = {"target_r": (-0.5, 0, 0.5), "trigger_buffer_pct": (0.5, 1.0, 2.0),
        "min_volume_ratio": (-0.2, 0, 0.3)}


# ----- exits ------------------------------------------------------------------------------

def exit_legs(plan, bars, flat, qty, variant="base"):
    """Exit legs [(shares, price_c, reason, bar_start)] for one long position.
    Pessimistic like exits.simulate: when a bar touches the stop and a profit level, the
    stop is taken first, and a stop moved during a bar applies from the next bar."""
    if variant == "base":
        ex = exits.simulate(plan, bars, flat)
        return None if ex is None else [(qty, ex.price_c, ex.reason, ex.bar_start)]
    stop, left, legs = plan.stop_c, qty, []
    one_r = plan.entry_c + plan.risk_c
    half_at = plan.entry_c + int(round(plan.risk_c * 1.5))
    half = qty // 2 if variant == "partial_1_5r" and qty >= 2 else 0
    for b in bars:
        if mc.to_ny(b.start).time() >= flat:
            legs.append((left, b.close_c, "time", b.start))
            return legs
        if b.low_c <= stop:
            legs.append((left, stop, "breakeven" if stop >= plan.entry_c else "stop", b.start))
            return legs
        if half and b.high_c >= half_at:
            legs.append((half, half_at, "partial", b.start))
            left -= half
            half = 0
        if b.high_c >= plan.target_c:
            legs.append((left, plan.target_c, "target", b.start))
            return legs
        if variant == "breakeven_1r" and b.high_c >= one_r:
            stop = max(stop, plan.entry_c)
    if not bars:
        return None
    legs.append((left, bars[-1].close_c, "open", bars[-1].start))
    return legs


# ----- the portfolio day ------------------------------------------------------------------

def simulate_day(day, charts, cfg, equity_c, variant="base", stats=None, spy=None,
                 symbols=None):
    """One trading day across tickers. charts: {symbol: Chart}. Returns
    {"trades": [...], "skipped": {symbol: reason}, "market_move": pct or None}."""
    times = mc.day_times(day, cfg)
    if times is None:
        return {"trades": [], "skipped": {}, "market_move": None}
    s = store_module.Store(":memory:")
    try:
        states = st.StateManager(s)
        sid = states.open_day(day.isoformat(), cfg["mode"],
                              mc.at_ny(day, time(9, 30)).astimezone(timezone.utc))
        flags, skipped, runners = {}, {}, {}
        for sym in sorted(symbols or charts):
            if sym not in charts:
                continue
            if stats is not None and cfg.get("check_universe", True):
                ok, why = screen.universe(sym, stats.get((sym, day)), cfg)
                if not ok:
                    skipped[sym] = why
                    continue
            runners[sym] = runner.DayRunner(sym, cfg, s, states, backtest._SimBroker(), sid,
                                            equity_c, equity_c, flags=flags)
        move = None
        if cfg.get("check_market_move", True) and spy is not None:
            move = screen.market_move_pct(spy, day)
        flat = times["flat_by"]
        last = mc.at_ny(day, flat).astimezone(timezone.utc)
        t = mc.at_ny(day, times["entries_from"]).astimezone(timezone.utc)
        pending, trades = [], []
        limits = runner.limits_of(cfg)

        def settle(until):
            pending.sort(key=lambda p: p["closed_at"])
            while pending and pending[0]["closed_at"] <= until:
                p = pending.pop(0)
                states.move(p["cid"], st.CLOSED)
                s.add_trade(p["cid"], p["entry_c"], p["exit_c"], p["qty"], p["reason"],
                            p["closed_at"], r_multiple=p["r"])
                states.check_auto_halts(sid, limits, p["closed_at"])
                trades.append(dict({k: v for k, v in p.items() if k != "cid"},
                                   closed_at=p["closed_at"].isoformat()))

        first = True
        while t <= last:
            if first and move is not None and abs(move) > cfg["max_market_move_pct"]:
                flags["market_move_pct"] = move
            first = False
            settle(t)
            for sym, r in runners.items():
                if r.done:
                    continue
                res = r.step(t, charts[sym])
                if res and res.get("outcome") == "submitted":
                    p = _open(s, states, r, charts[sym], t, flat, cfg, variant)
                    if p:
                        pending.append(p)
            t += BAR
        settle(last + timedelta(days=1))
        for sym, r in runners.items():
            c = s.get_candidate(r.cid)
            if c and c["state"] in (st.SKIPPED, st.EXPIRED, st.BLOCKED) and c["skip_reason"]:
                skipped[sym] = c["skip_reason"]
        return {"trades": trades, "skipped": skipped, "market_move": move}
    finally:
        s.close()


def _open(store, states, r, chart, t, flat, cfg, variant):
    plan, size = r.plan, r.size
    slip_in = runner.slippage_c(plan.limit_c, cfg)
    comm = runner.commission_c(cfg)
    entry_net = plan.limit_c + slip_in + comm
    fill_time = t + BAR
    with store.transaction():
        store.add_fill(r.client_id, fill_time, plan.limit_c + slip_in, size.shares)
        store.set_order_status(r.client_id, "FILLED")
    states.move(r.cid, st.OPEN_POSITION)
    after = [b for b in chart.bars if b.start >= t + BAR]
    legs = exit_legs(plan, after, flat, size.shares, variant)
    if legs is None:
        legs = [(size.shares, plan.limit_c, "open", fill_time)]
    pnl, value = 0, 0
    for q, price, _reason, _when in legs:
        net = price - runner.slippage_c(price, cfg) - comm
        pnl += (net - entry_net) * q
        value += net * q
    exit_net = int(round(value / size.shares))
    risk_net = entry_net - plan.stop_c
    r_mult = round(pnl / (risk_net * size.shares), 4) if risk_net > 0 else 0.0
    reason = "+".join(dict.fromkeys(leg[2] for leg in legs))
    return {"cid": r.cid, "day": mc.to_ny(t).date().isoformat(), "ticker": r.symbol,
            "entry_time": fill_time.isoformat(), "entry_c": entry_net, "exit_c": exit_net,
            "qty": size.shares, "reason": reason, "r": r_mult,
            "pnl_c": (exit_net - entry_net) * size.shares,
            "closed_at": legs[-1][3] + BAR}


def run_portfolio(history, cfg, equity_c=None, variant="base", symbols=None):
    """history: the dict from bot.history.load. Returns {"trades", "days", "skips"}."""
    equity_c = int(round(cfg["budget"] * 100)) if equity_c is None else equity_c
    trades, skips, days = [], {}, 0
    for day, charts in history["days"]:
        if not mc.trading_day(day)[0]:
            continue
        stats = history["stats"] if _use_volume(history) else None
        # SPY is the market reference for the first-15-minute rule; it is traded only
        # when it is named in `symbols`.
        trade = list(symbols) if symbols else [s for s in charts if s != "SPY"]
        out = simulate_day(day, charts, cfg, equity_c, variant=variant, stats=stats,
                           spy=charts.get("SPY"), symbols=trade)
        days += 1
        trades += out["trades"]
        for why in out["skipped"].values():
            key = "".join("#" if ch.isdigit() else ch for ch in why)
            skips[key] = skips.get(key, 0) + 1
    return {"trades": trades, "days": days, "skips": skips}


def _use_volume(history):
    """IEX volumes are a slice of the market's: the 1M-share floor would reject nearly all."""
    return history.get("feeds") == ["sip"]


# ----- the tests on top of it ----------------------------------------------------------------

def summary(trades, days, equity_c):
    m = backtest.metrics(trades, days, equity_c)
    return {"trades": m.trades, "win_rate": m.win_rate, "avg_r": m.avg_r,
            "expectancy_usd": round(m.expectancy_c / 100, 2), "total_pnl_usd": round(m.total_pnl_c / 100, 2),
            "max_drawdown_pct": m.max_drawdown_pct, "longest_losing_streak": m.longest_losing_streak,
            "avg_win_r": m.avg_win_r, "avg_loss_r": m.avg_loss_r, "days": days,
            "breakeven_rr": None if m.breakeven_win_rate == float("inf") else m.breakeven_win_rate}


def gate(trades, day_list, equity_c, train_fraction=0.7):
    """Chronological split by day; returns the gate verdict and both halves."""
    cut = max(1, int(len(day_list) * train_fraction)) if day_list else 0
    first = {d.isoformat() for d in day_list[:cut]}
    ins = [t for t in trades if t["day"] in first]
    oos = [t for t in trades if t["day"] not in first]
    m_in = backtest.metrics(ins, cut, equity_c)
    m_out = backtest.metrics(oos, len(day_list) - cut, equity_c)
    passed, fails = validate.gate(m_in, m_out)
    return {"passed": passed, "failures": fails,
            "in_sample": summary(ins, cut, equity_c),
            "out_of_sample": summary(oos, len(day_list) - cut, equity_c),
            "split_day": day_list[cut].isoformat() if 0 < cut < len(day_list) else None}


def periods(trades):
    """By calendar quarter: trades, win rate, average R, P&L."""
    out = {}
    for t in trades:
        y, m = int(t["day"][:4]), int(t["day"][5:7])
        key = f"{y} Q{(m - 1) // 3 + 1}"
        p = out.setdefault(key, {"period": key, "trades": 0, "wins": 0, "r": 0.0, "pnl_c": 0})
        p["trades"] += 1
        p["wins"] += 1 if t["pnl_c"] > 0 else 0
        p["r"] += t["r"]
        p["pnl_c"] += t["pnl_c"]
    rows = []
    for key in sorted(out):
        p = out[key]
        rows.append({"period": key, "trades": p["trades"],
                     "win_rate": round(p["wins"] / p["trades"], 4),
                     "avg_r": round(p["r"] / p["trades"], 4),
                     "pnl_usd": round(p["pnl_c"] / 100, 2)})
    positive = sum(1 for r in rows if r["pnl_usd"] > 0)
    return {"rows": rows, "positive": positive, "total": len(rows)}


def _pct(sorted_vals, q):
    if not sorted_vals:
        return None
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def monte_carlo(trades, equity_c, runs=2000, seed=7, stop_dd_pct=10.0):
    """Resample the trade P&Ls with replacement. Same trade count each run."""
    pnls = [t["pnl_c"] for t in trades]
    n = len(pnls)
    if n < 10:
        return {"available": False, "reason": f"{n} trades; at least 10 are needed"}
    rng = random.Random(seed)
    finals, dds, streaks = [], [], []
    hit = negative = 0
    for _ in range(runs):
        run = peak = worst = streak = best = 0
        for _i in range(n):
            p = pnls[rng.randrange(n)]
            run += p
            peak = max(peak, run)
            worst = max(worst, peak - run)
            streak = streak + 1 if p <= 0 else 0
            best = max(best, streak)
        dd = worst / equity_c * 100
        finals.append(run)
        dds.append(dd)
        streaks.append(best)
        hit += dd > stop_dd_pct
        negative += run < 0
    finals.sort()
    dds.sort()
    streaks.sort()
    return {"available": True, "runs": runs, "trades_per_run": n, "seed": seed,
            "final_pnl_usd": {q: round(_pct(finals, v) / 100, 2) for q, v in
                              (("p5", 0.05), ("p50", 0.5), ("p95", 0.95))},
            "max_drawdown_pct": {q: round(_pct(dds, v), 2) for q, v in
                                 (("p50", 0.5), ("p95", 0.95), ("worst", 1.0))},
            "losing_streak": {"p50": _pct(streaks, 0.5), "p95": _pct(streaks, 0.95)},
            "chance_drawdown_over_stop": round(hit / runs, 4),
            "chance_losing_overall": round(negative / runs, 4), "stop_dd_pct": stop_dd_pct}


def grid_values(cfg):
    """The config value and one step either side, kept inside the config's allowed range."""
    out = {}
    tr = cfg["target_r"]
    out["target_r"] = sorted({max(cfg["min_reward_risk"], round(tr + d, 2)) for d in GRID["target_r"]})
    tb = cfg["trigger_buffer_pct"]
    out["trigger_buffer_pct"] = sorted({round(tb * f, 3) for f in GRID["trigger_buffer_pct"]})
    vr = cfg["min_volume_ratio"]
    out["min_volume_ratio"] = sorted({max(0.0, round(vr + d, 2)) for d in GRID["min_volume_ratio"]})
    return out


def robustness(history, cfg, equity_c, symbols=None, progress=None):
    vals = grid_values(cfg)
    cells = []
    combos = [(a, b, c) for a in vals["target_r"] for b in vals["trigger_buffer_pct"]
              for c in vals["min_volume_ratio"]]
    for i, (a, b, c) in enumerate(combos):
        test = dict(cfg, target_r=a, trigger_buffer_pct=b, min_volume_ratio=c)
        out = run_portfolio(history, test, equity_c, symbols=symbols)
        m = summary(out["trades"], out["days"], equity_c)
        cells.append({"target_r": a, "trigger_buffer_pct": b, "min_volume_ratio": c,
                      "trades": m["trades"], "expectancy_usd": m["expectancy_usd"],
                      "win_rate": m["win_rate"], "max_drawdown_pct": m["max_drawdown_pct"],
                      "is_config": (a, b, c) == (cfg["target_r"], cfg["trigger_buffer_pct"],
                                                 cfg["min_volume_ratio"])})
        if progress:
            progress(i + 1, len(combos))
    positive = sum(1 for c in cells if c["trades"] and c["expectancy_usd"] > 0)
    return {"values": vals, "cells": cells, "positive": positive, "total": len(cells),
            "verdict": ("plateau: most nearby settings also make money" if positive >= 0.7 * len(cells)
                        else "fragile: the result depends on the exact settings" if positive < 0.4 * len(cells)
                        else "mixed: some nearby settings lose money")}


def report(history, cfg, symbols=None, equity_c=None, runs=2000, seed=7, with_grid=False,
           progress=None, now=None):
    """The full research report as a JSON-ready dict."""
    equity_c = int(round(cfg["budget"] * 100)) if equity_c is None else equity_c
    day_list = [d for d, _ in history["days"] if mc.trading_day(d)[0]]
    base = run_portfolio(history, cfg, equity_c, symbols=symbols)
    trades = base["trades"]
    by_ticker, by_exit = {}, {}
    for t in trades:
        for key, bucket in ((t["ticker"], by_ticker), (t["reason"], by_exit)):
            b = bucket.setdefault(key, {"key": key, "trades": 0, "wins": 0, "pnl_c": 0, "r": 0.0})
            b["trades"] += 1
            b["wins"] += t["pnl_c"] > 0
            b["pnl_c"] += t["pnl_c"]
            b["r"] += t["r"]

    def rows(bucket):
        return [{"key": b["key"], "trades": b["trades"], "win_rate": round(b["wins"] / b["trades"], 4),
                 "avg_r": round(b["r"] / b["trades"], 4), "pnl_usd": round(b["pnl_c"] / 100, 2)}
                for b in sorted(bucket.values(), key=lambda x: -x["pnl_c"])]

    variants = {"base": summary(trades, base["days"], equity_c)}
    for v in VARIANTS[1:]:
        out = run_portfolio(history, cfg, equity_c, variant=v, symbols=symbols)
        variants[v] = summary(out["trades"], out["days"], equity_c)
    syms = sorted({s for _, ch in history["days"] for s in ch})
    out = {
        "generated_at": (now.isoformat(timespec="seconds") if now else None),
        "data": {"symbols": syms, "first_day": day_list[0].isoformat() if day_list else None,
                 "last_day": day_list[-1].isoformat() if day_list else None, "days": len(day_list),
                 "feeds": history.get("feeds", []),
                 "volume_floor_applied": _use_volume(history),
                 "costs": {"slippage_per_side_pct": cfg["slippage_per_side_pct"],
                           "commission_per_share_usd": cfg["commission_per_share_usd"]}},
        "settings": {k: cfg[k] for k in ("budget", "target_r", "trigger_buffer_pct", "min_volume_ratio",
                                         "max_trades_per_day", "max_daily_loss_usd",
                                         "max_loss_per_trade_usd", "min_range_pct", "max_range_pct")},
        "summary": variants["base"],
        "gate": gate(trades, day_list, equity_c),
        "periods": periods(trades),
        "monte_carlo": monte_carlo(trades, equity_c, runs=runs, seed=seed,
                                   stop_dd_pct=cfg.get("strategy_max_drawdown_pct", 10.0)),
        "variants": variants,
        "by_ticker": rows(by_ticker),
        "by_exit": rows(by_exit),
        "skips": dict(sorted(base["skips"].items(), key=lambda kv: -kv[1])[:15]),
        "equity_curve": _curve(trades),
        "trades": trades[-500:],
    }
    if with_grid:
        out["robustness"] = robustness(history, cfg, equity_c, symbols=symbols, progress=progress)
    return out


def _curve(trades):
    run, pts = 0, []
    for t in trades:
        run += t["pnl_c"]
        pts.append({"day": t["day"], "equity_usd": round(run / 100, 2)})
    return pts
