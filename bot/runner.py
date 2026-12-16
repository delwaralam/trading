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

from bot import exits, orders, risk, screen, sizing, strategy
from bot import market_calendar as mc
from bot import state as st

BAR = timedelta(minutes=5)


def completed(chart, now):
    """A copy of the chart holding only bars that had closed by `now`."""
    bars = tuple(b for b in chart.bars if b.start + BAR <= now)
    return dataclasses.replace(chart, bars=bars)


def flat_time(cfg, day=None):
    """Flat-by time; on an early close it moves to 5 minutes before the close."""
    if day is not None:
        times = mc.day_times(day, cfg)
        if times:
            return times["flat_by"]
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

    def __init__(self, symbol, cfg, store, states, broker, sid, equity_c, cash_c, cid=None,
                 flags=None, quote_fn=None, approval=False):
        """flags: {"earnings_soon", "market_move_pct"} for strategy.evaluate (live only).
        quote_fn(symbol) -> {bid_c, ask_c}: the spread check runs only when it is given
        (replay has no quotes). approval: stage 1, each order waits for a person."""
        self.flags = flags if flags is not None else {}
        self.quote_fn = quote_fn
        self.approval = approval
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
        dec = strategy.evaluate(view, self.cfg, now, self.flags)
        cand = self.states.state_of(self.cid)

        # Plan section 5: no trade on a day the ticker was halted. A 5-minute slot with no
        # bar during market hours is the sign of a halt (or no trades at all).
        if self.cfg.get("skip_on_missing_bars", True) and cand in (st.WATCHING, st.ARMED):
            day = mc.to_ny(now).date()
            gaps = [g for g in getattr(chart, "missing", ()) or ()
                    if mc.to_ny(g).date() == day and g + BAR <= now]
            if gaps:
                why = (f"{len(gaps)} 5-minute bar(s) missing from "
                       f"{mc.to_ny(gaps[0]):%H:%M} (possible trading halt)")
                self.states.move(self.cid, st.SKIPPED if cand == st.WATCHING else st.EXPIRED,
                                 skip_reason=why)
                return self._finish(now, "RISK_CHECK", {"skipped": why})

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
            # The trigger must be the bar that just closed. An older trigger (the bot was
            # down, or data arrived late) is a missed trade, never a late entry.
            if dec.plan.trigger_bar + 2 * BAR < now:
                self.states.move(self.cid, st.EXPIRED, skip_reason="breakout missed: seen "
                                 f"{int((now - dec.plan.trigger_bar - BAR).total_seconds() // 60)} min late")
                return self._finish(now, "RISK_CHECK", {"expired": "breakout missed"})
            return self._trigger(now, view, dec.plan)
        return None

    def _trigger(self, now, view, plan):
        trigger = view.bars[-1] if view.bars else None
        self.store.add_event(self.sid, now, "SIGNAL", {"entry_c": plan.entry_c,
                                                       "stop_c": plan.stop_c,
                                                       "target_c": plan.target_c})
        # The signal row feeds the decision log and the slippage figures (plan section 14).
        vol_ratio = None
        if trigger is not None:
            first = [b for b in view.bars if mc.to_ny(b.start).date() == mc.to_ny(now).date()][:3]
            avg = sum(b.volume for b in first) / len(first) if first else 0
            vol_ratio = round(trigger.volume / avg, 2) if avg else None
        self.signal_id = self.store.add_signal(self.cid, now, plan.entry_c, vol_ratio, "TRIGGER")
        size = sizing.size_position(plan.entry_c, plan.stop_c, self.equity_c,
                                    self.available_cash_c(), self.cfg)
        if not size.ok:
            return self._block(now, "sizing", size.reason)

        if self.quote_fn is not None:
            try:
                quote = self.quote_fn(self.symbol)
            except Exception:                       # no quote: the spread cannot be checked
                quote = None
            ok, why, _pct = screen.spread(quote, self.cfg)
            if not ok:
                return self._block(now, "spread", why)

        data_age = (now - view.bars[-1].start - BAR).total_seconds() if view.bars else None

        def check():
            verdict = risk.check(self.risk_context(now, plan.entry_c, plan.stop_c, plan.target_c,
                                                   size.shares, size.loss_c, size.cost_c,
                                                   data_age), self.cfg)
            self._record(verdict, now)
            return verdict

        out = orders.submit_entry(self.store, self.states, self.broker, session_id=self.sid,
                                  candidate_id=self.cid, ticker=self.symbol, plan=plan,
                                  shares=size.shares, check=check, limits=self.limits, now=now,
                                  approval=self.approval)
        self.store.add_event(self.sid, now, "RISK_CHECK", {"outcome": out.status,
                                                           "reason": out.reason})
        self.done = True                       # one entry per candidate, whatever happened
        if out.status == "awaiting":
            self.client_id, self.plan, self.size = out.client_id, plan, size
            return {"event": "RISK_CHECK", "outcome": "awaiting", "client_id": out.client_id}
        if out.status != "submitted":
            return {"event": "RISK_CHECK", "outcome": out.status, "reason": out.reason}
        self.client_id, self.plan, self.size = out.client_id, plan, size
        self.store.add_event(self.sid, now, "SUBMIT", {"client_id": out.client_id})
        return {"event": "SUBMIT", "outcome": "submitted", "client_id": out.client_id,
                "broker_id": out.broker_id}

    def risk_context(self, t, entry_c, stop_c, target_c, qty, loss_c, cost_c, data_age,
                     exclude_own=False):
        """The facts risk.check reads, as they stand at time t. With exclude_own the
        candidate's own waiting order is left out of the trade count and open risk."""
        halts = self.states.active_halts(self.sid)
        own = self.store.get_order(orders.client_order_id(self.sid, self.cid)) if exclude_own else None
        own_risk = max(0, own["limit_cents"] - own["stop_cents"]) * own["qty"] if own else 0
        cash = self.available_cash_c(exclude_order=own["id"] if own else None)
        return {
            # any open halt blocks entries; manual ones are the kill switch
            "kill_switch": any(h["kind"] == "manual" for h in halts),
            "daily_halt": any(h["kind"] == "auto" for h in halts),
            "trades_today": self.states.trades_today(self.sid) - (1 if own else 0),
            "day_loss_c": self.states.realized_loss_cents(self.sid)
                          + self.states.open_risk_cents(self.sid) - own_risk,
            "trade_loss_c": loss_c,
            "ticker": self.symbol, "entry_c": entry_c, "stop_c": stop_c, "target_c": target_c,
            "qty": qty, "shares_cost_c": cost_c, "cash_c": cash, "equity_c": self.equity_c,
            "now": t, "market_open": mc.is_open(t), "data_age_seconds": data_age,
        }

    def available_cash_c(self, exclude_order=None):
        """Start-of-day cash minus what today's entries have used or reserved, so two
        positions open at once can never add up to more than the budget."""
        return self.cash_c - self.states.committed_cash_cents(self.sid, exclude_order=exclude_order)

    def approval_check(self, at):
        """Risk check for an approval, rebuilt from the saved order so it works after a
        restart too. Halts, limits, the entry window and market hours are judged at `at`.
        Data freshness was checked at the signal; the approval timeout bounds the delay."""
        o = self.store.get_order(orders.client_order_id(self.sid, self.cid))
        loss_per_share = (o["limit_cents"] - o["stop_cents"]) + int(round(
            o["limit_cents"] * self.cfg["max_slippage_pct"] / 100))
        ctx = self.risk_context(at, o["limit_cents"], o["stop_cents"], o["target_cents"], o["qty"],
                                loss_per_share * o["qty"], o["limit_cents"] * o["qty"], 0,
                                exclude_own=True)
        verdict = risk.check(ctx, self.cfg)
        self._record(verdict, at)
        return verdict

    def _record(self, verdict, t):
        """One risk_checks row per check run: PASS, or BLOCK with the rule that failed."""
        sig = getattr(self, "signal_id", None) or self.store.latest_signal_id(self.cid)
        if sig is not None:
            self.store.add_risk_check(sig, verdict.failed_check or "all_rules",
                                      "PASS" if verdict.passed else "BLOCK",
                                      None if verdict.passed else verdict.reason, t)

    def _block(self, now, rule, why):
        self.states.move(self.cid, st.SIGNAL)
        self.states.move(self.cid, st.RISK_CHECK)
        self.states.move(self.cid, st.BLOCKED, skip_reason=why)
        if getattr(self, "signal_id", None) is not None:
            self.store.add_risk_check(self.signal_id, rule, "BLOCK", why, now)
        return self._finish(now, "RISK_CHECK", {"blocked": why})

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
    flat = flat_time(cfg, day)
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
