"""Day runner (T15): replays one trading day from saved bars through the same code as live.

For every 5-minute bar, the strategy sees ONLY bars that had completed by that time,
so the replay cannot use future prices. A trigger goes through sizing, the risk
check and the order flow, then the exit is simulated from the bars that follow.
Every decision is written to the events table, so the same day gives the same log.

Live trading uses the same functions with the real clock and the real broker.
Replay uses a fake fill at the limit price: the worse of the two reasonable fills.
"""
from __future__ import annotations

import dataclasses
from datetime import time, timedelta, timezone

from bot import exits, orders, risk, sizing, strategy
from bot import market_calendar as mc
from bot import state as st

BAR = timedelta(minutes=5)


def _completed(chart, now):
    """A copy of the chart holding only bars that had closed by `now`."""
    bars = tuple(b for b in chart.bars if b.start + BAR <= now)
    return dataclasses.replace(chart, bars=bars)


def _flat_time(cfg):
    h, m = (int(x) for x in str(cfg["flat_by"]).split(":"))
    return time(h, m)


def replay_day(chart, cfg, store, states, broker, day, equity_c=None, cash_c=None):
    """Run one day. Returns a summary dict. The store must be a fresh database for this day."""
    limits = {"max_trades_per_day": cfg["max_trades_per_day"],
              "max_consecutive_losses": cfg["max_consecutive_losses"],
              "max_daily_loss_usd": cfg["max_daily_loss_usd"]}
    if not mc.trading_day(day)[0]:
        return {"day": day.isoformat(), "trades": [], "events": [], "note": "market closed"}

    first = mc.at_ny(day, time(9, 30)).astimezone(timezone.utc)
    sid = states.open_day(day.isoformat(), cfg["mode"], first)
    cid = states.add_candidate(sid, chart.symbol)
    equity_c = int(round(cfg["budget"] * 100)) if equity_c is None else equity_c
    cash_c = equity_c if cash_c is None else cash_c
    flat = _flat_time(cfg)
    summary = {"day": day.isoformat(), "trades": [], "events": []}

    # Walk the session one completed bar at a time.
    last_close = mc.at_ny(day, flat).astimezone(timezone.utc)
    t = mc.at_ny(day, time(9, 45)).astimezone(timezone.utc)
    while t <= last_close:
        view = _completed(chart, t)
        dec = strategy.evaluate(view, cfg, t)
        cand = states.state_of(cid)

        if dec.opening_range is not None and cand == st.WATCHING:
            r = dec.opening_range
            states.move(cid, st.ARMED, range_high=r.high_c / 100, range_low=r.low_c / 100)
        if dec.status == "skipped" and cand in (st.WATCHING, st.ARMED):
            states.move(cid, st.SKIPPED if cand == st.WATCHING else st.EXPIRED,
                        skip_reason=dec.reason)
            _event(store, sid, t, "RISK_CHECK", {"skipped": dec.reason})
            break
        if dec.status == "expired" and states.state_of(cid) == st.ARMED:
            states.move(cid, st.EXPIRED, skip_reason=dec.reason)
            break
        if dec.status == "triggered" and states.state_of(cid) == st.ARMED:
            plan = dec.plan
            _event(store, sid, t, "SIGNAL", {"entry_c": plan.entry_c, "stop_c": plan.stop_c,
                                             "target_c": plan.target_c})
            size = sizing.size_position(plan.entry_c, plan.stop_c, equity_c, cash_c, cfg)
            if not size.ok:
                states.move(cid, st.SIGNAL)
                states.move(cid, st.RISK_CHECK)
                states.move(cid, st.BLOCKED, skip_reason=size.reason)
                _event(store, sid, t, "RISK_CHECK", {"blocked": size.reason})
                break

            def check(size=size, plan=plan):
                ctx = {
                    # any open halt blocks entries; manual ones are the kill switch
                    "kill_switch": any(h["kind"] == "manual" for h in states.active_halts(sid)),
                    "daily_halt": any(h["kind"] == "auto" for h in states.active_halts(sid)),
                    "trades_today": states.trades_today(sid),
                    "day_loss_c": states.realized_loss_cents(sid),
                    "trade_loss_c": size.loss_c,
                    "ticker": chart.symbol, "entry_c": plan.entry_c, "stop_c": plan.stop_c,
                    "target_c": plan.target_c, "qty": size.shares, "shares_cost_c": size.cost_c,
                    "cash_c": cash_c, "equity_c": equity_c, "now": t,
                    "market_open": mc.is_open(t),
                    "data_age_seconds": (t - view.bars[-1].start - BAR).total_seconds()
                                        if view.bars else None,
                }
                return risk.check(ctx, cfg)

            out = orders.submit_entry(store, states, broker, session_id=sid, candidate_id=cid,
                                      ticker=chart.symbol, plan=plan, shares=size.shares,
                                      check=check, limits=limits, now=t)
            _event(store, sid, t, "RISK_CHECK", {"outcome": out.status, "reason": out.reason})
            if out.status != "submitted":
                break
            _event(store, sid, t, "SUBMIT", {"client_id": out.client_id})
            trade = _fill_and_exit(store, states, sid, cid, chart, plan, size, out.client_id,
                                   t, flat, day)
            summary["trades"].append(trade)
            _event(store, sid, trade["closed_at"], trade["event"], {"exit_c": trade["exit_c"],
                                                                    "r": trade["r"]})
            states.check_auto_halts(sid, limits, trade["closed_at"])
            break
        t += BAR

    summary["events"] = [dict(e) for e in store.list_events(limit=500, session_id=sid)]
    summary["events"].reverse()
    return summary


def _fill_and_exit(store, states, sid, cid, chart, plan, size, client_id, t, flat, day):
    fill_time = t + BAR
    with store.transaction():
        store.add_fill(client_id, fill_time, plan.limit_c, size.shares)
        store.set_order_status(client_id, "FILLED")
    states.move(cid, st.OPEN_POSITION)
    after = [b for b in chart.bars if b.start >= t + BAR]
    ex = exits.simulate(plan, after, flat)
    if ex is None:
        ex = exits.Exit(price_c=plan.limit_c, reason="open", bar_start=fill_time, r_multiple=0.0)
    # R is measured from the actual fill, the same base as the P&L
    fill_risk = plan.limit_c - plan.stop_c
    r = round((ex.price_c - plan.limit_c) / fill_risk, 4) if fill_risk > 0 else 0.0
    ex = exits.Exit(price_c=ex.price_c, reason=ex.reason, bar_start=ex.bar_start, r_multiple=r)
    states.move(cid, st.CLOSED)
    store.add_trade(cid, plan.limit_c, ex.price_c, size.shares, ex.reason,
                    ex.bar_start + BAR, r_multiple=ex.r_multiple)
    event = {"stop": "STOP_HIT", "target": "TARGET_HIT"}.get(ex.reason, "FLATTEN")
    return {"reason": ex.reason, "entry_c": plan.limit_c, "exit_c": ex.price_c,
            "qty": size.shares, "r": ex.r_multiple, "event": event,
            "pnl_c": (ex.price_c - plan.limit_c) * size.shares,
            "closed_at": ex.bar_start + BAR}


def _event(store, sid, t, name, payload):
    store.add_event(sid, t, name, payload)

