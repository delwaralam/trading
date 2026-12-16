"""Day runner: one decision path for replay and live trading.

DayRunner.step(now, chart) makes one decision for one symbol at one time. It sees only
bars that had completed by `now`, so no future price can be used. Replay calls it for
every 5-minute bar of a saved day and simulates the exit. The live loop (bot/live.py)
calls it on the real clock, and the broker's bracket order handles the exit.

Every decision is written to the events table, so the same day gives the same log.
Costs come from the config: slippage_per_side_pct on each side, and
commission_per_share_usd on each side. They are folded into the trade's prices, so
P&L and R both include them.
"""
from __future__ import annotations

import dataclasses
from datetime import time, timedelta, timezone

from bot import exits, orders, risk, sizing, strategy
from bot import market_calendar as mc
from bot import state as st

BAR = timedelta(minutes=5)


def completed(chart, now):
    """A copy of the chart holding only bars that had closed by `now`."""
    bars = tuple(b for b in chart.bars if b.start + BAR <= now)
    return dataclasses.replace(chart, bars=bars)


def flat_time(cfg):
    h, m = (int(x) for x in str(cfg["flat_by"]).split(":"))
    return time(h, m)


def limits_of(cfg):
    return {"max_trades_per_day": cfg["max_trades_per_day"],
            "max_consecutive_losses": cfg["max_consecutive_losses"],
            "max_daily_loss_usd": cfg["max_daily_loss_usd"]}


def slippage_c(price_c, cfg):
    """Slippage on one side, in cents per share."""
    return int(round(price_c * cfg["slippage_per_side_pct"] / 100.0))


def commission_c(cfg):
    """Commission on one side, in cents per share."""
    return int(round(cfg["commission_per_share_usd"] * 100))


class DayRunner:
    """Decisions for one symbol on one day. Symbols share a session (sid)."""

    def __init__(self, symbol, cfg, store, states, broker, sid, equity_c, cash_c, cid=None):
        self.symbol = symbol.upper()
        self.cfg = cfg
        self.store = store
        self.states = states
        self.broker = broker
        self.sid = sid
        self.equity_c = equity_c
        self.cash_c = cash_c
        self.limits = limits_of(cfg)
        # After a restart the candidate already exists: reuse it, and never enter twice.
        self.cid = cid if cid is not None else states.add_candidate(sid, self.symbol)
        self.client_id = None
        self.plan = None
        self.size = None
        self.done = states.state_of(self.cid) not in (st.WATCHING, st.ARMED)

    def step(self, now, chart):
        """One decision at `now`. Returns a dict describing what happened, or None."""
        if self.done:
            return None
        view = completed(chart, now)
        dec = strategy.evaluate(view, self.cfg, now)
        cand = self.states.state_of(self.cid)

        if dec.opening_range is not None and cand == st.WATCHING:
            r = dec.opening_range
            self.states.move(self.cid, st.ARMED, range_high=r.high_c / 100, range_low=r.low_c / 100)
            cand = st.ARMED
        if dec.status == "skipped" and cand in (st.WATCHING, st.ARMED):
            self.states.move(self.cid, st.SKIPPED if cand == st.WATCHING else st.EXPIRED,
                             skip_reason=dec.reason)
            return self._finish(now, "RISK_CHECK", {"skipped": dec.reason})
        if dec.status == "expired" and cand == st.ARMED:
            self.states.move(self.cid, st.EXPIRED, skip_reason=dec.reason)
            return self._finish(now, "RISK_CHECK", {"expired": dec.reason})
        if dec.status == "triggered" and cand == st.ARMED:
            return self._trigger(now, view, dec.plan)
        return None

    def _trigger(self, now, view, plan):
        self.store.add_event(self.sid, now, "SIGNAL", {"entry_c": plan.entry_c,
                                                       "stop_c": plan.stop_c,
                                                       "target_c": plan.target_c})
        size = sizing.size_position(plan.entry_c, plan.stop_c, self.equity_c, self.cash_c, self.cfg)
        if not size.ok:
            self.states.move(self.cid, st.SIGNAL)
            self.states.move(self.cid, st.RISK_CHECK)
            self.states.move(self.cid, st.BLOCKED, skip_reason=size.reason)
            return self._finish(now, "RISK_CHECK", {"blocked": size.reason})

        def check():
            halts = self.states.active_halts(self.sid)
            ctx = {
                # any open halt blocks entries; manual ones are the kill switch
                "kill_switch": any(h["kind"] == "manual" for h in halts),
                "daily_halt": any(h["kind"] == "auto" for h in halts),
                "trades_today": self.states.trades_today(self.sid),
                "day_loss_c": self.states.realized_loss_cents(self.sid),
                "trade_loss_c": size.loss_c,
                "ticker": self.symbol, "entry_c": plan.entry_c, "stop_c": plan.stop_c,
                "target_c": plan.target_c, "qty": size.shares, "shares_cost_c": size.cost_c,
                "cash_c": self.cash_c, "equity_c": self.equity_c, "now": now,
                "market_open": mc.is_open(now),
                "data_age_seconds": (now - view.bars[-1].start - BAR).total_seconds()
                                    if view.bars else None,
            }
            return risk.check(ctx, self.cfg)

        out = orders.submit_entry(self.store, self.states, self.broker, session_id=self.sid,
                                  candidate_id=self.cid, ticker=self.symbol, plan=plan,
                                  shares=size.shares, check=check, limits=self.limits, now=now)
        self.store.add_event(self.sid, now, "RISK_CHECK", {"outcome": out.status,
                                                           "reason": out.reason})
        self.done = True                       # one entry per candidate, whatever happened
        if out.status != "submitted":
            return {"event": "RISK_CHECK", "outcome": out.status, "reason": out.reason}
        self.client_id, self.plan, self.size = out.client_id, plan, size
        self.store.add_event(self.sid, now, "SUBMIT", {"client_id": out.client_id})
        return {"event": "SUBMIT", "outcome": "submitted", "client_id": out.client_id,
                "broker_id": out.broker_id}

    def _finish(self, now, event, payload):
        self.store.add_event(self.sid, now, event, payload)
        self.done = True
        return {"event": event, "outcome": "ended", **payload}


def replay_day(chart, cfg, store, states, broker, day, equity_c=None, cash_c=None):
    """Replay one saved day. Returns a summary dict. Use a fresh database for each day."""
    if not mc.trading_day(day)[0]:
        return {"day": day.isoformat(), "trades": [], "events": [], "note": "market closed"}
    equity_c = int(round(cfg["budget"] * 100)) if equity_c is None else equity_c
    cash_c = equity_c if cash_c is None else cash_c
    sid = states.open_day(day.isoformat(), cfg["mode"],
                          mc.at_ny(day, time(9, 30)).astimezone(timezone.utc))
    runner = DayRunner(chart.symbol, cfg, store, states, broker, sid, equity_c, cash_c)
    flat = flat_time(cfg)
    last = mc.at_ny(day, flat).astimezone(timezone.utc)
    trades = []
    t = mc.at_ny(day, time(9, 45)).astimezone(timezone.utc)
    while t <= last and not runner.done:
        result = runner.step(t, chart)
        if result and result.get("outcome") == "submitted":
            trade = _simulate_exit(store, states, runner, chart, t, flat, cfg)
            trades.append(trade)
            store.add_event(sid, trade["closed_at"], trade["event"],
                            {"exit_c": trade["exit_c"], "r": trade["r"]})
            states.check_auto_halts(sid, limits_of(cfg), trade["closed_at"])
        t += BAR
    events = [dict(e) for e in store.list_events(limit=500, session_id=sid)]
    events.reverse()
    return {"day": day.isoformat(), "trades": trades, "events": events}


def _simulate_exit(store, states, runner, chart, t, flat, cfg):
    """Replay only: fill at limit plus slippage, exit by the bars that follow, costs applied."""
    plan, size, cid = runner.plan, runner.size, runner.cid
    entry_net_c = plan.limit_c + slippage_c(plan.limit_c, cfg) + commission_c(cfg)
    fill_time = t + BAR
    with store.transaction():
        store.add_fill(runner.client_id, fill_time, plan.limit_c + slippage_c(plan.limit_c, cfg),
                       size.shares)
        store.set_order_status(runner.client_id, "FILLED")
    states.move(cid, st.OPEN_POSITION)
    after = [b for b in chart.bars if b.start >= t + BAR]
    ex = exits.simulate(plan, after, flat)
    if ex is None:
        ex = exits.Exit(price_c=plan.limit_c, reason="open", bar_start=fill_time, r_multiple=0.0)
    exit_net_c = ex.price_c - slippage_c(ex.price_c, cfg) - commission_c(cfg)
    risk_net_c = entry_net_c - plan.stop_c
    r = round((exit_net_c - entry_net_c) / risk_net_c, 4) if risk_net_c > 0 else 0.0
    closed_at = ex.bar_start + BAR
    states.move(cid, st.CLOSED)
    store.add_trade(cid, entry_net_c, exit_net_c, size.shares, ex.reason, closed_at, r_multiple=r)
    event = {"stop": "STOP_HIT", "target": "TARGET_HIT"}.get(ex.reason, "FLATTEN")
    return {"reason": ex.reason, "entry_c": entry_net_c, "exit_c": exit_net_c,
            "qty": size.shares, "r": r, "event": event,
            "pnl_c": (exit_net_c - entry_net_c) * size.shares, "closed_at": closed_at}
