"""Read-only views of the bot database for the dashboard (T22 status, T23 history).

Nothing here writes, sends an order, or clears a halt. The database is opened with
Store.read_only, so a dashboard request cannot change it or run a migration.
Money is returned in cents plus a dollars value for display. Event payloads pass
through logs.redact, so no secret can reach the page.
"""
from __future__ import annotations

import json
from pathlib import Path

from bot import logs, market_calendar as mc
from bot import store as store_module


def _dollars(cents):
    return None if cents is None else round(cents / 100, 2)


def status(db_path):
    path = Path(db_path)
    if not path.exists():
        return {"available": False, "message": "The bot has not created its database yet."}
    s = store_module.Store.read_only(path)
    try:
        today = mc.to_ny(logs.now_utc()).date().isoformat()
        sess = s.get_session(today)
        if sess is None:
            return {"available": True, "day": today, "session": None,
                    "message": "No trading session for today yet."}
        sid = sess["id"]
        cands = [{"ticker": c["ticker"], "state": c["state"], "skip_reason": c["skip_reason"]}
                 for c in s.get_candidates(sid)]
        halts = [{"reason": h["reason"], "kind": h["kind"], "set_at": h["set_at"]}
                 for h in s.open_halts(session_id=sid, kind="auto")]
        halts += [{"reason": h["reason"], "kind": h["kind"], "set_at": h["set_at"]}
                  for h in s.open_halts(kind="manual")]
        events = [{"time_utc": e["time_utc"], "event": e["event"],
                   "payload": logs.redact_text(e["payload"] or "")}
                  for e in s.list_events(limit=20, session_id=sid)]
        return {"available": True, "day": today, "mode": sess["mode"],
                "session": {"id": sid, "status": sess["status"]},
                "candidates": cands, "halts": halts, "events": events}
    finally:
        s.close()


def history(db_path, day_from=None, day_to=None, outcome=None, limit=500,
            starting_equity_c=500000):
    """Closed trades, newest first, with filters and totals.

    day_from / day_to: New York dates (YYYY-MM-DD, inclusive). outcome: "win" or "loss".
    Totals come from backtest.metrics, the same function the backtest uses, so the
    history and the backtest cannot disagree on the same trades."""
    from bot import backtest  # local import: keeps the read path light
    path = Path(db_path)
    if not path.exists():
        return {"available": False, "trades": [], "totals": None}
    s = store_module.Store.read_only(path)
    try:
        rows = s.list_trades()
    finally:
        s.close()
    kept = []
    for r in rows:
        when = mc.to_ny(_utc(r["closed_at"])).date().isoformat()
        if day_from and when < day_from:
            continue
        if day_to and when > day_to:
            continue
        win = r["pnl_cents"] > 0
        if outcome == "win" and not win:
            continue
        if outcome == "loss" and win:
            continue
        kept.append((when, r))
    trades = [{"day": when, "closed_at": r["closed_at"], "qty": r["qty"],
               "entry": _dollars(r["entry_cents"]), "exit": _dollars(r["exit_cents"]),
               "pnl": _dollars(r["pnl_cents"]), "r": r["r_multiple"],
               "exit_reason": r["exit_reason"]} for when, r in kept]
    trades = list(reversed(trades))[:limit]
    days = len({when for when, _ in kept})
    m = backtest.metrics([{"r": r["r_multiple"] or 0.0, "pnl_c": r["pnl_cents"]}
                          for _, r in kept], days, starting_equity_c)
    totals = {"trades": m.trades, "win_rate": m.win_rate, "avg_r": m.avg_r,
              "expectancy_usd": round(m.expectancy_c / 100, 2),
              "total_pnl": round(m.total_pnl_c / 100, 2),
              "max_drawdown_pct": m.max_drawdown_pct,
              "longest_losing_streak": m.longest_losing_streak}
    return {"available": True, "trades": trades, "totals": totals}


def _utc(text):
    from datetime import datetime, timezone
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def as_json(obj):
    return json.dumps(obj, default=str)


CONFIG_FIELDS = (
    "mode", "live_confirmed", "budget", "cash_buffer_pct", "max_position_pct",
    "max_loss_per_trade_usd", "max_daily_loss_usd", "max_trades_per_day",
    "max_consecutive_losses", "min_reward_risk", "target_r", "max_slippage_pct",
    "min_stop_pct", "min_range_pct", "max_range_pct", "trigger_buffer_pct",
    "min_volume_ratio", "slippage_per_side_pct", "commission_per_share_usd",
    "no_entries_before", "no_entries_after", "flat_by", "watchlist", "blocked",
)


def config_view(config_path):
    """The settings that matter, read-only. Never includes keys or tokens: they are not in
    the config file, and the telegram/alpaca entries show only whether they are set."""
    import os
    from bot import config as config_module
    try:
        cfg = config_module.load(config_path)
        settings = {k: cfg[k] for k in CONFIG_FIELDS if k in cfg}
        problems = []
    except FileNotFoundError:
        settings, problems = {}, ["config file is missing"]
    except config_module.ConfigError as e:
        settings, problems = {}, ["config is invalid"]
    env = {name: bool(os.environ.get(name)) for name in
           ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
    return {"settings": settings, "problems": problems, "keys_set": env}


def backups(backup_dir, limit=30):
    from pathlib import Path as _P
    d = _P(backup_dir)
    if not d.exists():
        return []
    out = []
    for f in sorted(d.glob("bot-*.db"), reverse=True)[:limit]:
        side = f.parent / (f.name + ".sha256")
        out.append({"name": f.name, "bytes": f.stat().st_size, "has_checksum": side.exists()})
    return out


def heartbeat(path, now):
    from bot import watch
    beat = watch.read_heartbeat(path)
    if beat is None:
        return {"seen": False, "minutes_old": None}
    return {"seen": True, "minutes_old": round((now - beat).total_seconds() / 60, 1)}


# ----- advanced dashboard views (read-only) ------------------------------------------

def _open(db_path):
    path = Path(db_path)
    return store_module.Store.read_only(path) if path.exists() else None


def market_clock(now):
    """Market state now and seconds to the next open or close, for the countdown."""
    local = mc.to_ny(now)
    out = dict(mc.status(now))
    sess = mc.session(local.date())
    if sess and mc.is_open(now):
        close = mc.at_ny(local.date(), sess[1])
        out.update(phase="open", next_label="closes", seconds=int((close - now).total_seconds()))
    times = mc.day_times(local.date(), {})
    if times:
        out["bot_times"] = {k: times[k].strftime("%H:%M") for k in
                            ("entries_from", "entries_until", "flat_by", "close")}
        out["early_close_day"] = times["early_close"]
    if not (sess and mc.is_open(now)):
        nxt = mc.next_open(now)
        out.update(phase="closed", next_label="opens",
                   seconds=int((nxt - now).total_seconds()) if nxt else None,
                   next_open_new_york=nxt.strftime("%a %Y-%m-%d %H:%M") if nxt else None)
    return out


def risk_today(db_path, cfg, now):
    """Today's use of each daily limit, counted by the same StateManager code the bot uses."""
    from bot import state as st
    limits = {
        "trades": {"used": 0, "limit": cfg.get("max_trades_per_day")},
        "daily_loss_usd": {"used": 0.0, "limit": cfg.get("max_daily_loss_usd")},
        "consecutive_losses": {"used": 0, "limit": cfg.get("max_consecutive_losses")},
    }
    s = _open(db_path)
    if s is None:
        return {"available": False, "limits": limits, "pnl_today": 0.0, "can_enter": None}
    try:
        today = mc.to_ny(now).date().isoformat()
        sess = s.get_session(today)
        if sess is None:
            return {"available": True, "session": False, "limits": limits, "pnl_today": 0.0,
                    "can_enter": None}
        mgr = st.StateManager(s)
        sid = sess["id"]
        limits["trades"]["used"] = mgr.trades_today(sid)
        limits["daily_loss_usd"]["used"] = round(mgr.realized_loss_cents(sid) / 100, 2)
        limits["consecutive_losses"]["used"] = mgr.consecutive_losses(sid)
        pnl = sum(t["pnl_cents"] or 0 for t in s.trades_for_session(sid))
        halts = mgr.active_halts(sid)
        return {"available": True, "session": True, "limits": limits,
                "pnl_today": round(pnl / 100, 2), "halts": len(halts),
                "can_enter": not halts and all(
                    v["limit"] is None or v["used"] < v["limit"] for v in limits.values())}
    finally:
        s.close()


def analytics(db_path, starting_equity_c=500000):
    """Equity curve, daily P&L, R distribution and breakdowns, from closed trades."""
    from collections import OrderedDict, defaultdict
    from bot import backtest
    s = _open(db_path)
    if s is None:
        return {"available": False}
    try:
        rows = s.trades_detailed()
    finally:
        s.close()
    equity, running, peak = [], starting_equity_c, starting_equity_c
    daily = OrderedDict()
    for r in rows:
        running += r["pnl_cents"] or 0
        peak = max(peak, running)
        equity.append({"t": r["closed_at"], "equity": round(running / 100, 2),
                       # same definition as backtest.metrics: drop from peak, as % of starting equity
                       "drawdown_pct": round((peak - running) / starting_equity_c * 100, 2)
                       if starting_equity_c else 0})
        daily[r["day"]] = daily.get(r["day"], 0) + (r["pnl_cents"] or 0)
    bins = [(-99, -1.5), (-1.5, -0.5), (-0.5, 0.5), (0.5, 1.5), (1.5, 2.5), (2.5, 99)]
    labels = ["< -1.5R", "-1.5 to -0.5R", "-0.5 to 0.5R", "0.5 to 1.5R", "1.5 to 2.5R", "> 2.5R"]
    hist = [0] * len(bins)
    for r in rows:
        x = r["r_multiple"] or 0.0
        for i, (lo, hi) in enumerate(bins):
            if lo <= x < hi:
                hist[i] += 1
                break

    def group(key_fn):
        g = defaultdict(list)
        for r in rows:
            g[key_fn(r)].append(r)
        out = []
        for k, items in sorted(g.items()):
            wins = sum(1 for i in items if (i["pnl_cents"] or 0) > 0)
            out.append({"key": k, "trades": len(items), "win_rate": round(wins / len(items), 4),
                        "pnl": round(sum(i["pnl_cents"] or 0 for i in items) / 100, 2),
                        "avg_r": round(sum(i["r_multiple"] or 0 for i in items) / len(items), 4)})
        return out

    weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    m = backtest.metrics([{"r": r["r_multiple"] or 0.0, "pnl_c": r["pnl_cents"] or 0} for r in rows],
                         len(daily), starting_equity_c)
    best = max(daily.values()) if daily else 0
    worst = min(daily.values()) if daily else 0
    return {
        "available": True,
        "summary": {"trades": m.trades, "wins": m.wins, "win_rate": m.win_rate,
                    "avg_win_r": m.avg_win_r, "avg_loss_r": m.avg_loss_r, "avg_r": m.avg_r,
                    "expectancy_usd": round(m.expectancy_c / 100, 2),
                    "total_pnl": round(m.total_pnl_c / 100, 2),
                    "max_drawdown_pct": m.max_drawdown_pct,
                    "longest_losing_streak": m.longest_losing_streak,
                    "breakeven_win_rate": None if m.breakeven_win_rate == float("inf") else m.breakeven_win_rate,
                    "days_traded": len(daily), "best_day": round(best / 100, 2),
                    "worst_day": round(worst / 100, 2),
                    "starting_equity": round(starting_equity_c / 100, 2),
                    "equity_now": round(running / 100, 2)},
        "equity": equity,
        "daily": [{"day": d, "pnl": round(c / 100, 2)} for d, c in daily.items()],
        "r_hist": [{"label": l, "count": c} for l, c in zip(labels, hist)],
        "by_exit": group(lambda r: r["exit_reason"] or "unknown"),
        "by_ticker": group(lambda r: r["ticker"]),
        "by_weekday": [dict(g, key=weekdays[int(g["key"])]) for g in
                       group(lambda r: str(mc.to_ny(_utc(r["closed_at"])).weekday()))],
        "by_hour": group(lambda r: mc.to_ny(_utc(r["closed_at"])).strftime("%H:00")),
    }


def positions_and_orders(db_path):
    s = _open(db_path)
    if s is None:
        return {"available": False, "positions": [], "orders": []}
    try:
        pos = [{"candidate_id": p["candidate_id"], "ticker": p["ticker"], "day": p["day"],
                "qty": p["qty"], "entry": _dollars(p["limit_cents"]), "stop": _dollars(p["stop_cents"]),
                "target": _dollars(p["target_cents"]), "order_status": p["order_status"]}
               for p in s.open_positions()]
        orders = [{"id": o["id"], "ticker": o["ticker"], "day": o["day"], "side": o["side"],
                   "qty": o["qty"], "limit": _dollars(o["limit_cents"]), "status": o["status"],
                   "submitted_at": o["submitted_at"]} for o in s.open_orders()]
        return {"available": True, "positions": pos, "orders": orders}
    finally:
        s.close()


def trades_table(db_path):
    """Closed trades with ticker and candidate id, newest first (for the trades tab)."""
    s = _open(db_path)
    if s is None:
        return []
    try:
        rows = s.trades_detailed()
    finally:
        s.close()
    return [{"candidate_id": r["candidate_id"], "ticker": r["ticker"], "day": r["day"],
             "mode": r["mode"], "closed_at": r["closed_at"], "qty": r["qty"],
             "entry": _dollars(r["entry_cents"]), "exit": _dollars(r["exit_cents"]),
             "pnl": _dollars(r["pnl_cents"]), "r": r["r_multiple"], "exit_reason": r["exit_reason"]}
            for r in reversed(rows)]


def trade_story(db_path, candidate_id):
    """Everything about one candidate, money in dollars. None when it does not exist."""
    s = _open(db_path)
    if s is None:
        return None
    try:
        story = s.candidate_story(int(candidate_id))
    finally:
        s.close()
    if story is None:
        return None
    c = story["candidate"]
    return {
        "ticker": c["ticker"], "state": c["state"], "skip_reason": c["skip_reason"],
        "day": story["session"]["day"], "mode": story["session"]["mode"],
        "range_high": _dollars(c["range_high_cents"]), "range_low": _dollars(c["range_low_cents"]),
        "signals": [{"time_utc": g["time_utc"], "price": _dollars(g["price_cents"]),
                     "volume_ratio": g["volume_ratio"], "result": g["result"],
                     "risk_checks": [{"rule": k["rule"], "result": k["result"], "reason": k["reason"]}
                                     for k in g["risk_checks"]]} for g in story["signals"]],
        "orders": [{"id": o["id"], "side": o["side"], "qty": o["qty"], "status": o["status"],
                    "limit": _dollars(o["limit_cents"]), "stop": _dollars(o["stop_cents"]),
                    "target": _dollars(o["target_cents"]), "submitted_at": o["submitted_at"],
                    "fills": [{"time_utc": f["time_utc"], "price": _dollars(f["price_cents"]),
                               "qty": f["qty"]} for f in o["fills"]]} for o in story["orders"]],
        "trades": [{"entry": _dollars(t["entry_cents"]), "exit": _dollars(t["exit_cents"]),
                    "qty": t["qty"], "pnl": _dollars(t["pnl_cents"]), "r": t["r_multiple"],
                    "exit_reason": t["exit_reason"], "closed_at": t["closed_at"]}
                   for t in story["trades"]],
    }


def sessions_and_halts(db_path):
    s = _open(db_path)
    if s is None:
        return {"available": False, "sessions": [], "halts": []}
    try:
        sessions = []
        for x in s.list_sessions():
            trades = s.trades_for_session(x["id"])
            sessions.append({"day": x["day"], "mode": x["mode"], "status": x["status"],
                             "candidates": len(s.get_candidates(x["id"])),
                             "trades": len(trades),
                             "pnl": round(sum(t["pnl_cents"] or 0 for t in trades) / 100, 2)})
        halts = [{"day": h["day"], "kind": h["kind"], "reason": h["reason"], "set_at": h["set_at"],
                  "cleared_at": h["cleared_at"], "cleared_by": h["cleared_by"]}
                 for h in s.halt_history()]
        return {"available": True, "sessions": sessions, "halts": halts}
    finally:
        s.close()


def trades_csv(db_path):
    import csv
    import io
    buf = io.StringIO()
    cols = ["day", "ticker", "mode", "closed_at", "qty", "entry", "exit", "pnl", "r", "exit_reason"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for row in trades_table(db_path):
        w.writerow(row)
    return buf.getvalue()


def events_csv(db_path, day_from=None, day_to=None):
    """Every event (optionally between two days) as CSV: the weekly export of plan section 15."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["day", "time_utc", "event", "payload"])
    s = _open(db_path)
    if s is None:
        return buf.getvalue()
    try:
        rows, _ = s.search_events(limit=1000000)
    finally:
        s.close()
    for e in reversed(rows):
        if day_from and (e["day"] or "") < day_from:
            continue
        if day_to and (e["day"] or "") > day_to:
            continue
        w.writerow([e["day"], e["time_utc"], e["event"], e["payload"] or ""])
    return buf.getvalue()


def strategy_view(db_path, cfg, now, gate=None):
    """Section 14 health checks, section 4 stage progress, today's screens and any order
    waiting for approval. Read-only."""
    from bot import monitor, screen
    from bot import state as st
    s = _open(db_path)
    day = mc.to_ny(now).date()
    earnings = []
    for sym in cfg.get("watchlist") or []:
        skip, why, known = screen.earnings(sym, day, cfg) if cfg else (False, "", False)
        earnings.append({"ticker": sym, "skip": skip, "note": why, "known": known})
    settings = {k: cfg.get(k) for k in ("stage", "approval_required", "approval_timeout_s",
                                        "entry_timeout_s", "check_universe", "min_price_usd",
                                        "min_avg_volume", "check_market_move", "max_market_move_pct",
                                        "check_spread", "max_spread_pct", "earnings_check")}
    if s is None or not cfg:
        return {"available": False, "earnings": earnings, "settings": settings}
    try:
        health = monitor.health(s, cfg)
        stage = monitor.stage_progress(s, cfg, gate)
        sess = s.get_session(day.isoformat())
        screens, pending = [], []
        if sess:
            orders_by_c = {o["candidate_id"]: o for o in s.orders_for_session(sess["id"])}
            for c in s.get_candidates(sess["id"]):
                if c["state"] in (st.SKIPPED, st.EXPIRED, st.BLOCKED):
                    screens.append({"ticker": c["ticker"], "state": c["state"],
                                    "reason": c["skip_reason"] or ""})
                if c["state"] == st.AWAIT_APPROVAL and c["id"] in orders_by_c:
                    o = orders_by_c[c["id"]]
                    age = (now - _utc(o["submitted_at"])).total_seconds()
                    pending.append({"candidate_id": c["id"], "ticker": c["ticker"], "qty": o["qty"],
                                    "limit": _dollars(o["limit_cents"]), "stop": _dollars(o["stop_cents"]),
                                    "target": _dollars(o["target_cents"]),
                                    "risk": _dollars((o["limit_cents"] - o["stop_cents"]) * o["qty"]),
                                    "seconds_left": max(0, int(cfg.get("approval_timeout_s", 120) - age))})
    finally:
        s.close()
    return {"available": True, "health": health, "stage": stage, "screens": screens,
            "pending": pending, "earnings": earnings, "settings": settings}


def signals_view(journal_path, now_t=None, limit=200):
    """The crypto and gold signal journal (bot/signals.py) with forward results next to the
    backtest, and the gate to paper trading. Read-only."""
    import json
    import time
    from bot import signals as sig
    now_t = int(time.time()) if now_t is None else now_t
    p = Path(journal_path)
    if not p.exists():
        return {"available": False, "message": "No signal journal yet. Start the signal job: python3 -m bot signals --loop"}
    try:
        j = json.loads(p.read_text())
    except (OSError, ValueError):
        return {"available": False, "message": f"{p.name} could not be read"}
    if not isinstance(j, dict) or not isinstance(j.get("signals", []), list):
        return {"available": False, "message": f"{p.name} is not a signal journal"}
    interval = j.get("interval", "1h")
    if interval not in sig.GATES:
        return {"available": False, "message": f"{p.name} has an unknown interval {interval!r}"}
    allsig = [s for s in j.get("signals") or [] if isinstance(s, dict) and "symbol" in s and "signal_t" in s]
    raw_markets = j.get("markets") or {}
    markets = []
    for sym, m in raw_markets.items():
        mine = [s for s in allsig if s["symbol"] == sym]
        markets.append({"symbol": sym, "name": sig.NAMES.get(sym, sym), "market": sig.trend.market_of(sym),
                        "latest": m.get("latest"), "error": m.get("error"), "checked_t": m.get("checked_t"),
                        "backtest": m.get("backtest"), "backtest_t": m.get("backtest_t"),
                        "forward": sig.forward_stats(mine),
                        "open": next((s for s in mine if s["status"] in ("pending", "open")), None)})
    last = j.get("last_run")
    fwd = sig.forward_stats(allsig)
    rows, counts = sig.drift(allsig, raw_markets, j.get("started_t"))
    return {"available": True, "now_t": now_t, "last_run": last, "runs": j.get("runs", 0),
            "stale": last is None or now_t - last > 2 * 3600, "rule": j.get("rule"), "interval": interval,
            "started_t": j.get("started_t"), "markets": markets, "forward": fwd,
            "normal_range": sig.normal_range(raw_markets, fwd["closed"]) if fwd["closed"] else None,
            "drift": {"counts": counts, "rows": rows[-50:]},
            "gate": sig.gate(allsig, now_t, interval, j.get("started_t"), raw_markets),
            "signals": sorted(allsig, key=lambda s: s["signal_t"], reverse=True)[:limit],
            "count": len(allsig)}


def research_view(state_dir, history_dir, drift_days=10):
    """The last saved research report (python3 -m bot research), the recent daily drift
    checks, and what the history cache holds. Read-only files; nothing is computed here."""
    import json
    from bot import history
    state_dir = Path(state_dir)
    out = {"report": None, "drift": [], "history": history.coverage(history_dir)}
    p = state_dir / "research.json"
    if p.exists():
        try:
            rep = json.loads(p.read_text())
            rep.pop("trades", None)                 # the panel does not need every trade
            out["report"] = rep
        except (OSError, ValueError):
            out["report_error"] = "research.json could not be read"
    d = state_dir / "drift"
    if d.is_dir():
        for f in sorted(d.glob("????-??-??.json"), reverse=True)[:drift_days]:
            try:
                out["drift"].append(json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
    return out


# ----- admin views: live market, execution, decisions, gate, audit, broker, system ------

def live_view(db_path, cfg, now, charts):
    """Today's picture per ticker: 5-minute candles, the opening range, the bot's levels and,
    for an open position, unrealized P&L. `charts` maps symbol -> data.Chart or an error text.
    Prices come from the same feed the bot uses; nothing here is sent anywhere."""
    from bot import strategy
    day = mc.to_ny(now).date()
    cands, positions = {}, {}
    s = _open(db_path)
    if s is not None:
        try:
            sess = s.get_session(day.isoformat())
            if sess:
                for c in s.get_candidates(sess["id"]):
                    cands[c["ticker"]] = c
            for p in s.open_positions():
                positions[p["ticker"]] = p
        finally:
            s.close()
    out = []
    for sym, chart in charts.items():
        item = {"symbol": sym, "error": None, "bars": [], "range": None, "candidate": None,
                "position": None}
        c = cands.get(sym)
        if c:
            item["candidate"] = {"state": c["state"], "skip_reason": c["skip_reason"]}
        if isinstance(chart, str):
            item["error"] = chart
            out.append(item)
            continue
        today = [b for b in chart.bars if mc.to_ny(b.start).date() == day]
        bars = today or list(chart.bars[-78:])
        item["bars"] = [{"t": b.start.isoformat(), "o": b.open_c / 100, "h": b.high_c / 100,
                         "l": b.low_c / 100, "c": b.close_c / 100, "v": b.volume} for b in bars]
        item["showing_today"] = bool(today)
        last = bars[-1].close_c if bars else None
        item["last"] = _dollars(last)
        item["prev_close"] = _dollars(chart.prev_close_c)
        item["change_pct"] = (round((last - chart.prev_close_c) / chart.prev_close_c * 100, 2)
                              if last and chart.prev_close_c else None)
        item["data_age_s"] = (int((now - chart.data_time).total_seconds())
                              if chart.data_time else None)
        item["missing_bars"] = len(chart.missing)
        rng, why = strategy.opening_range(list(chart.bars), day, cfg) if cfg else (None, "no config")
        if rng:
            vol_ratio = (bars[-1].volume / rng.avg_volume) if bars and rng.avg_volume else None
            where = ("above" if last and last > rng.high_c else
                     "below" if last and last < rng.low_c else "inside")
            item["range"] = {"high": rng.high_c / 100, "low": rng.low_c / 100,
                             "width_pct": rng.width_pct, "last_vs_range": where,
                             "volume_ratio": round(vol_ratio, 2) if vol_ratio else None}
        else:
            item["range_note"] = why
        p = positions.get(sym)
        if p and p["qty"] and p["limit_cents"]:
            entry, stop, target, qty = p["limit_cents"], p["stop_cents"], p["target_cents"], p["qty"]
            risk = entry - stop if stop else None
            item["position"] = {
                "qty": qty, "entry": entry / 100, "stop": _dollars(stop), "target": _dollars(target),
                "unrealized": _dollars((last - entry) * qty) if last else None,
                "r_now": round((last - entry) / risk, 2) if last and risk else None,
                "to_stop_pct": round((last - stop) / last * 100, 2) if last and stop else None,
                "to_target_pct": round((target - last) / last * 100, 2) if last and target else None,
            }
        out.append(item)
    return out


def execution_quality(db_path):
    """How orders were filled: slippage against the signal price, signal-to-fill time,
    and how many orders filled, were rejected or are still working."""
    s = _open(db_path)
    if s is None:
        return {"available": False}
    try:
        rows = s.executions()
        statuses = {r["status"]: r["n"] for r in s.order_status_counts()}
    finally:
        s.close()
    items, slips, waits = [], [], []
    for r in rows:
        fills = r["fills"]
        qty = sum(f["qty"] for f in fills)
        avg = round(sum(f["price_cents"] * f["qty"] for f in fills) / qty) if qty else None
        slip_bps = (round((avg - r["signal_cents"]) / r["signal_cents"] * 10000, 1)
                    if avg and r["signal_cents"] else None)
        wait = None
        if fills and r["signal_time"]:
            wait = int((_utc(fills[0]["time_utc"]) - _utc(r["signal_time"])).total_seconds())
        if slip_bps is not None:
            slips.append(slip_bps)
        if wait is not None:
            waits.append(wait)
        items.append({"day": r["day"], "ticker": r["ticker"], "status": r["status"], "qty": r["qty"],
                      "filled_qty": qty, "signal": _dollars(r["signal_cents"]),
                      "limit": _dollars(r["limit_cents"]), "fill": _dollars(avg),
                      "slippage_bps": slip_bps, "signal_to_fill_s": wait})
    sent = sum(n for k, n in statuses.items() if k not in ("AWAITING_APPROVAL",))
    if "EXPIRED" in statuses:              # approvals that expired were never sent
        sent -= sum(1 for r in rows if r["status"] == "EXPIRED" and not r["broker_id"])
    filled = sum(n for k, n in statuses.items() if k in ("FILLED", "CLOSED"))
    rejected = statuses.get("REJECTED", 0)

    def med(xs):
        xs = sorted(xs)
        return None if not xs else (xs[len(xs) // 2] if len(xs) % 2 else (xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2)

    return {"available": True, "orders_sent": sent, "filled": filled, "rejected": rejected,
            "fill_rate": round(filled / sent, 4) if sent else None,
            "avg_slippage_bps": round(sum(slips) / len(slips), 1) if slips else None,
            "median_signal_to_fill_s": med(waits), "worst_slippage_bps": max(slips) if slips else None,
            "by_status": statuses, "orders": items}


def decisions(db_path):
    """Why the bot did or did not trade: the candidate funnel, skip reasons, risk blocks and
    the latest signals with their first blocking rule."""
    import re
    from collections import Counter
    s = _open(db_path)
    if s is None:
        return {"available": False}
    try:
        states = {r["state"]: r["n"] for r in s.candidate_state_counts()}
        reasons = Counter(re.sub(r"\d+(\.\d+)?", "#", r["skip_reason"]) for r in s.skip_reasons())
        blocks = s.risk_block_counts()
        sigs = []
        for g in s.signals_recent(150):
            checks = s.risk_checks_for(g["id"])
            block = next((k for k in checks if k["result"] == "BLOCK"), None)
            sigs.append({"day": g["day"], "time_utc": g["time_utc"], "ticker": g["ticker"],
                         "price": _dollars(g["price_cents"]), "volume_ratio": g["volume_ratio"],
                         "result": g["result"], "checks": len(checks),
                         "blocked_by": block["rule"] if block else None,
                         "block_reason": block["reason"] if block else None,
                         "final_state": g["state"]})
    finally:
        s.close()
    total = sum(states.values())
    reached = lambda names: sum(states.get(n, 0) for n in names)  # noqa: E731
    funnel = [
        {"step": "Watched", "n": total},
        {"step": "Range valid (armed or later)", "n": total - reached(["WATCHING", "SKIPPED"])},
        {"step": "Signal fired", "n": reached(["SIGNAL", "RISK_CHECK", "SUBMITTED", "OPEN_POSITION", "CLOSED", "BLOCKED", "REJECTED"])},
        {"step": "Passed risk, order sent", "n": reached(["SUBMITTED", "OPEN_POSITION", "CLOSED", "REJECTED"])},
        {"step": "Filled", "n": reached(["OPEN_POSITION", "CLOSED"])},
        {"step": "Closed", "n": reached(["CLOSED"])},
    ]
    return {"available": True, "states": states, "funnel": funnel,
            "skip_reasons": [{"reason": k, "n": n} for k, n in reasons.most_common(15)],
            "risk_blocks": blocks, "signals": sigs}


def stage_gate(db_path, starting_equity_c=500000):
    """Progress toward the validation gate, from trades the bot has recorded (paper or live).
    This is not the historical backtest: that needs 12 months of bars the repo does not have."""
    from bot import backtest, validate
    s = _open(db_path)
    if s is None:
        return {"available": False}
    try:
        rows = s.trades_detailed()
    finally:
        s.close()
    days = sorted({r["day"] for r in rows})
    cut = max(1, int(len(days) * 0.7)) if days else 0
    ins = [r for r in rows if r["day"] in set(days[:cut])]
    oos = [r for r in rows if r["day"] in set(days[cut:])]
    conv = lambda xs: [{"r": x["r_multiple"] or 0.0, "pnl_c": x["pnl_cents"] or 0} for x in xs]  # noqa: E731
    m_in = backtest.metrics(conv(ins), len(days[:cut]), starting_equity_c)
    m_out = backtest.metrics(conv(oos), len(days[cut:]), starting_equity_c)
    passed, fails = validate.gate(m_in, m_out)
    span_days = 0
    if days:
        from datetime import date
        span_days = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days + 1
    return {"available": True, "passed": passed, "failures": fails,
            "checks": [
                {"name": "Trades recorded", "value": len(rows), "target": backtest.MIN_TRADES,
                 "progress": min(1.0, len(rows) / backtest.MIN_TRADES)},
                {"name": "Calendar span (days)", "value": span_days, "target": 365,
                 "progress": min(1.0, span_days / 365)},
                {"name": "In-sample expectancy ($/trade)", "value": round(m_in.expectancy_c / 100, 2),
                 "target": "> 0", "progress": 1.0 if m_in.expectancy_c > 0 else 0.0},
                {"name": "Out-of-sample expectancy ($/trade)", "value": round(m_out.expectancy_c / 100, 2),
                 "target": "> 0", "progress": 1.0 if m_out.trades and m_out.expectancy_c > 0 else 0.0},
                {"name": "Max drawdown (%)", "value": m_in.max_drawdown_pct,
                 "target": f"<= {backtest.MAX_DRAWDOWN_PCT}",
                 "progress": 1.0 if m_in.max_drawdown_pct <= backtest.MAX_DRAWDOWN_PCT else 0.0},
            ],
            "split": {"in_sample_days": len(days[:cut]), "out_of_sample_days": len(days[cut:]),
                      "in_sample_trades": m_in.trades, "out_of_sample_trades": m_out.trades}}


def audit(db_path, text=None, page=1, per_page=50):
    s = _open(db_path)
    if s is None:
        return {"available": False, "events": [], "total": 0, "settings": []}
    try:
        page = max(1, int(page))
        rows, total = s.search_events(text or None, per_page, (page - 1) * per_page)
        settings = s.list_setting_changes()
    finally:
        s.close()
    return {"available": True, "total": total, "page": page, "per_page": per_page,
            "events": [{"day": r["day"], "time_utc": r["time_utc"], "event": r["event"],
                        "payload": logs.redact_text(r["payload"] or "")} for r in rows],
            "settings": [{"time_utc": x["time_utc"], "key": x["key"], "old": x["old_value"],
                          "new": x["new_value"], "source": x["source"]} for x in settings[-50:]][::-1]}


def broker_view(db_path, broker, now):
    """The broker's account and positions next to what the bot expects (read-only GETs).
    `broker` is None when keys are not set."""
    from bot import reconcile
    if broker is None:
        return {"connected": False, "message": "Alpaca keys are not set, so the broker cannot be read."}
    try:
        acct = broker.account()
        pos = broker.positions()
    except Exception as e:  # BrokerError texts carry no keys; keep only the type for others
        msg = str(e) if type(e).__name__ == "BrokerError" else type(e).__name__
        return {"connected": False, "message": "Broker not reachable: " + logs.redact_text(msg)}
    expected = {}
    s = _open(db_path)
    if s is not None:
        try:
            sess = s.get_session(mc.to_ny(now).date().isoformat())
            if sess:
                expected = reconcile.expected_positions(s, sess["id"])
        finally:
            s.close()
    actual = {p["symbol"]: p["qty"] for p in pos}
    return {"connected": True,
            "account": {"equity": _dollars(acct["equity_c"]), "cash": _dollars(acct["cash_c"]),
                        "buying_power": _dollars(acct["buying_power_c"]),
                        "trading_blocked": acct["trading_blocked"]},
            "positions": [{"symbol": p["symbol"], "qty": p["qty"], "avg_entry": _dollars(p["avg_entry_c"]),
                           "market_value": _dollars(p["market_value_c"]),
                           "bot_expects": expected.get(p["symbol"], 0)} for p in pos],
            "mismatches": reconcile.compare(expected, actual)}


def sysinfo(db_path, config_path, started_at, now):
    import platform
    import sys as _sys
    p = Path(db_path)
    wal = Path(str(p) + "-wal")
    info = {"python": platform.python_version(), "platform": platform.platform(terse=True),
            "dashboard_uptime_s": int((now - started_at).total_seconds()),
            "database_file": p.name, "database_bytes": p.stat().st_size if p.exists() else None,
            "wal_bytes": wal.stat().st_size if wal.exists() else 0,
            "config_file": Path(config_path).name, "config_present": Path(config_path).exists(),
            "schema_version": None}
    s = _open(db_path)
    if s is not None:
        try:
            info["schema_version"] = s.schema_version()
        finally:
            s.close()
    del _sys
    return info
