"""Live loop: the bot's day on the real clock.

Live.tick() is called about every 15 seconds. It does only what the current New York
time calls for. Every time below moves with an early close (market_calendar.day_times):

  08:30          open the session, health check, broker clock check, reconcile, screens
                 (universe, earnings), "bot ready" message
  09:45          SPY first-15-minute move check (plan section 5 skip rule)
  every 5 min    09:45 to 15:30: one decision per symbol (runner.step)
  every tick     fills, entry timeouts (2 min), approval timeouts, bracket exits
  every 5 min    reconcile bot against broker positions and open orders (halts on mismatch)
  each hour      hourly update
  15:30          stop entries: cancel unfilled entries, expire waiting approvals
  15:55          cancel open stop/target legs and flatten every position
  16:05          daily report (with strategy-health warnings)
  16:10          database backup and log pruning
  heartbeat      written every tick; bot/watch.py alerts Telegram if it stops

Stage 1 (config approval_required): a passing signal waits for /approve on Telegram.
The broker's bracket order handles the exit, so live never simulates a fill.
"""
from __future__ import annotations

from datetime import datetime, time

import json
from pathlib import Path

from bot import candidates, data, drift, monitor, notify, orders, reconcile, runner as runner_mod, screen
from bot import market_calendar as mc
from bot import state as st
from bot.broker import BrokerError

READY_AT = time(8, 30)
OPEN_LEG_STATUSES = ("new", "held", "accepted", "pending_new", "partially_filled")
STALE_SECONDS = 120              # plan section 9
STALE_HALT_AFTER = 600           # stale this long during market hours: halt for the day
REASON_STALE = "market data stale for more than 10 minutes"


def _utc(text):
    dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return dt


class Live:
    def __init__(self, cfg, store, states, broker, symbols, send, fetch, clock,
                 health_fn=None, backup_fn=None, heartbeat_fn=None, stats_fn=None,
                 quote_fn=None, prune_fn=None, scan_fn=None, universe=None, state_dir=None):
        """send(text) delivers a message; fetch(symbol) returns a data.Chart;
        clock() returns an aware UTC datetime; health_fn() returns a list of problems;
        backup_fn(now) takes the daily backup; stats_fn(symbol) returns the daily price and
        volume for the universe check; quote_fn(symbol) returns {bid_c, ask_c} for the
        spread check; prune_fn(now) prunes old log files; scan_fn(day) returns
        (scanner hits or None, note) for the 08:30 candidate list; universe is the set of
        listed tickers for the listed check (None: no file)."""
        self.cfg = cfg
        self.store = store
        self.states = states
        self.broker = broker
        self.symbols = [s.upper() for s in symbols]
        self.send = send
        self.fetch = fetch
        self.clock = clock
        self.health_fn = health_fn or (lambda: [])
        self.backup_fn = backup_fn
        self.heartbeat_fn = heartbeat_fn
        self.stats_fn = stats_fn
        self.quote_fn = quote_fn
        self.prune_fn = prune_fn
        self.scan_fn = scan_fn
        self.universe = universe
        self.state_dir = Path(state_dir) if state_dir else None   # drift reports go here
        self.sids = {}              # day -> session id
        self.runners = {}           # day -> {symbol: DayRunner}
        self.equity = {}            # day -> (equity_c, cash_c)
        self.flags = {}             # day -> shared strategy flags (market move)
        self.stale_since = {}       # day -> first time data was seen stale
        self._done = set()

    # ----- helpers --------------------------------------------------------

    def _once(self, key):
        if key in self._done:
            return False
        self._done.add(key)
        return True

    def _heartbeat(self, now):
        if self.heartbeat_fn:
            try:
                self.heartbeat_fn(now)
            except OSError:
                pass                      # a heartbeat write failure must not stop trading

    def _say(self, text, out):
        ok, msg = self.send(text)
        out.append(text if ok else f"[not sent: {msg}] {text}")

    def _job(self, key, fn, out, fail_text):
        """Run a job once. It counts as done only if it succeeds. On failure, alert once
        and stop retrying that job for the day, so a broken job cannot spam the chat."""
        if key in self._done:
            return
        try:
            fn()
        except Exception as e:
            self._done.add(key)
            alert = (fail_text, str(key[1]))           # at most one alert per job per day
            if alert not in self._done:
                self._done.add(alert)
                self._say(f"ALERT: {fail_text} failed ({type(e).__name__}).", out)
            return
        self._done.add(key)

    # ----- the tick -------------------------------------------------------

    def tick(self):
        """Run every job that is due now. Returns the messages it tried to send."""
        now = self.clock()
        ny = mc.to_ny(now)
        day, hm = ny.date(), ny.time()
        out = []
        self._heartbeat(now)
        times = mc.day_times(day, self.cfg)
        if times is None:
            return out
        if hm < READY_AT:
            return out

        self._job(("ready", day), lambda: self._open_day(now, day, out), out, "the 08:30 start")
        if day not in self.sids:
            return out
        boundary = ny.minute % 5 == 0 and ny.second < 60
        if hm >= times["entries_from"]:
            self._job(("spy", day), lambda: self._market_move(now, day, out), out,
                      "the market-move check")
        if times["entries_from"] <= hm < times["entries_until"] and boundary:
            self._job(("bar", day, ny.hour, ny.minute), lambda: self._decide(now, day, out),
                      out, "the bar decision")
        self._job(("track", day, now.timestamp() // 15), lambda: self._track(now, day, out),
                  out, "order tracking")
        if times["open"] <= hm < times["close"] and boundary:
            self._job(("recon", day, ny.hour, ny.minute), lambda: self._reconcile(now, day, out),
                      out, "reconciliation")
        if ny.minute == 0 and time(10, 0) <= hm <= times["close"]:
            self._job(("hourly", day, ny.hour), lambda: self._hourly(now, day, out),
                      out, "the hourly update")
        if hm >= times["entries_until"]:
            self._job(("window_end", day), lambda: self._window_end(now, day, out), out,
                      "the end of the entry window")
        if hm >= times["flat_by"]:
            self._job(("flatten", day), lambda: self._flatten(now, day, out), out, "the flatten")
        if hm >= times["report_at"]:
            self._job(("report", day), lambda: self._report(now, day, out), out, "the daily report")
        if hm >= times["backup_at"]:
            if self.backup_fn:
                self._job(("backup", day), lambda: self.backup_fn(now), out, "the backup")
            if self.prune_fn:
                self._job(("prune", day), lambda: self.prune_fn(now), out, "log pruning")
        return out

    # ----- 08:30 ------------------------------------------------------------

    def _open_day(self, now, day, out):
        sid = self.states.open_day(day.isoformat(), self.cfg["mode"], now)
        self.sids[day] = sid
        times = mc.day_times(day, self.cfg)
        problems = list(self.health_fn())
        notes = []
        try:
            acct = self.broker.account()
            # The bot trades the budget, not the whole account: a paper account starts at
            # $100,000, and sizing from that would ignore the budget you set.
            budget_c = int(round(self.cfg["budget"] * 100))
            self.equity[day] = (min(acct["equity_c"], budget_c), min(acct["cash_c"], budget_c))
            if acct["trading_blocked"]:
                problems.append("the broker reports trading blocked")
            if acct["cash_c"] < budget_c:
                notes.append(f"Account cash ${acct['cash_c'] / 100:,.2f} is below the budget "
                             f"${budget_c / 100:,.2f}; the bot uses the cash.")
            if acct.get("multiplier", 1) > 1 and not self.cfg.get("allow_margin"):
                notes.append(f"The Alpaca account allows margin ({acct['multiplier']}x). The bot "
                             "uses cash only and never reuses same-day sale proceeds.")
        except BrokerError as e:
            problems.append(f"broker unreachable: {e}")
        # Plan section 9: the broker's clock decides whether the market opens today.
        if hasattr(self.broker, "clock") and not problems:
            try:
                c = self.broker.clock()
                nc = _utc(c["next_close"]) if c.get("next_close") else None
                if nc is not None and mc.to_ny(nc).date() == day and mc.to_ny(nc).time() != times["close"]:
                    problems.append(f"broker says the market closes at {mc.to_ny(nc):%H:%M}, the "
                                    f"bot's calendar says {times['close']:%H:%M}; check before trading")
            except BrokerError as e:
                notes.append(f"broker clock not read ({e}); using the bot's calendar")
        if times["early_close"]:
            notes.append(f"Early close at {times['close']:%H:%M}: entries until "
                         f"{times['entries_until']:%H:%M}, flat by {times['flat_by']:%H:%M}.")
        if not problems:
            rep = self._reconcile(now, day, out, quiet=True)      # plan section 8: at startup
            if rep is not None and not rep.ok:
                problems.append("startup reconciliation found a mismatch (manual halt set)")

        hits, scan_note = (None, None)
        if self.cfg.get("candidates_source", "watchlist") != "watchlist":
            hits, scan_note = self.scan_fn(day) if self.scan_fn else (None, "no scanner configured")
        picked, pick_notes = candidates.pick(dict(self.cfg, watchlist=self.symbols), hits)
        notes += [n for n in [scan_note] + pick_notes if n]
        if self.cfg.get("check_listed", True) and self.universe is None:
            notes.append("Listed-stock check skipped: no trader/universe.txt (run the scanner's universe step).")
        existing = {c["ticker"]: c for c in self.store.get_candidates(sid)}
        for c in existing:                  # after a restart, keep today's candidates
            if c not in picked:
                picked.append(c)
        trade_syms = []
        for sym in picked:
            c = existing.get(sym)
            if c is not None and c["state"] != st.WATCHING:
                trade_syms.append(sym)            # already screened or traded: runner decides
                continue
            skip, why, known = screen.earnings(sym, day, self.cfg)
            if not skip and self.cfg.get("check_listed", True):
                ok_l, why_l = candidates.listed(sym, self.universe)
                skip, why = (not ok_l), (why if ok_l else why_l)
            if not known:
                notes.append(f"{sym}: no earnings date on file; add it to earnings_dates")
            if not skip and self.stats_fn is not None and self.cfg.get("check_universe", True):
                try:
                    stats = self.stats_fn(sym)
                except data.DataError:
                    stats = None
                ok, why_u = screen.universe(sym, stats, self.cfg)
                skip, why = (not ok), (why if ok else why_u)
            if skip:
                cid = self.states.add_candidate(sid, sym)
                self.states.move(cid, st.SKIPPED, skip_reason=why)
                notes.append(f"{sym} skipped today: {why}")
            else:
                trade_syms.append(sym)

        if day in self.equity and not problems:
            eq, cash = self.equity[day]
            self.flags[day] = {}
            quote = self.quote_fn if self.cfg.get("check_spread", True) else None
            existing = {c["ticker"]: c["id"] for c in self.store.get_candidates(sid)}
            self.runners[day] = {
                s: runner_mod.DayRunner(s, self.cfg, self.store, self.states, self.broker, sid,
                                        eq, cash, cid=existing.get(s), flags=self.flags[day],
                                        quote_fn=quote,
                                        approval=self.cfg.get("approval_required", True))
                for s in trade_syms}
            head = "Bot ready"
        else:
            self.runners[day] = {}
            head = "NOT READY: no trading today"
        stage = self.cfg.get("stage", 1)
        lines = [f"{head}, {day.isoformat()} New York. Stage {stage}"
                 + (" (you approve each order)." if self.cfg.get("approval_required", True) else "."),
                 f"Mode: {self.cfg['mode']}. Trading: {', '.join(trade_syms) or 'none'}."]
        lines += [f"Problem: {p}" for p in problems] + notes
        self._say("\n".join(lines), out)

    # ----- 09:45 ------------------------------------------------------------

    def _market_move(self, now, day, out):
        if not self.cfg.get("check_market_move", True) or day not in self.flags:
            return
        try:
            spy = self.fetch("SPY")
        except data.DataError:
            spy = None
        move = screen.market_move_pct(spy, day)
        if move is None:
            self._say("Market-move check: SPY data unavailable; not checked today.", out)
            return
        if abs(move) > self.cfg["max_market_move_pct"]:
            self.flags[day]["market_move_pct"] = move     # strategy skips every candidate
            self._say(f"SPY moved {move:+.2f}% in the first 15 minutes (limit "
                      f"{self.cfg['max_market_move_pct']}%). No entries today.", out)

    # ----- decisions ----------------------------------------------------------

    def _decide(self, now, day, out):
        sid = self.sids[day]
        for sym, runner in self.runners.get(day, {}).items():
            if runner.done:
                continue
            try:
                chart = self.fetch(sym)
            except data.DataError as e:
                if self._once(("dataerr", day, sym, str(e))):
                    self._say(f"Data problem for {sym}: {e}. No decision made.", out)
                continue
            if self._stale(now, day, sid, sym, chart, out):
                continue
            res = runner.step(now, chart)
            if not res:
                continue
            if res.get("event") == "SUBMIT":
                self._say(f"Order sent: {sym} {runner.size.shares} sh, limit "
                          f"${runner.plan.limit_c / 100:.2f}, stop ${runner.plan.stop_c / 100:.2f}, "
                          f"target ${runner.plan.target_c / 100:.2f}. Risk check PASS.", out)
            elif res.get("outcome") == "awaiting":
                self._ask_approval(runner, out)
            elif res.get("outcome") in ("blocked", "rejected", "refused", "unknown") or res.get("blocked"):
                reason = res.get("reason") or res.get("blocked") or "not allowed"
                self._say(f"BLOCKED {sym}: {reason}", out)
            elif res.get("skipped") or res.get("expired"):
                self._say(f"{sym} stood down: {res.get('skipped') or res.get('expired')}", out)

    def _stale(self, now, day, sid, sym, chart, out):
        """Plan section 9: data older than 2 minutes in market hours blocks decisions and
        alerts; staleness that lasts 10 minutes halts entries for the day."""
        if not mc.is_open(now) or chart.data_time is None:
            return False
        age = (now - chart.data_time).total_seconds()
        if age <= STALE_SECONDS:
            self.stale_since.pop(day, None)
            return False
        first = self.stale_since.setdefault(day, now)
        if self._once(("stale", day, sym, now.hour)):
            self._say(f"Data for {sym} is {int(age // 60)} min old. No decision on stale data.", out)
        if (now - first).total_seconds() >= STALE_HALT_AFTER and self._once(("stalehalt", day)):
            self.states.set_halt(sid, REASON_STALE, now, kind="auto")
            self.store.add_event(sid, now, "HALT", {"reason": REASON_STALE})
            self._say(f"HALT: {REASON_STALE}. No new entries today.", out)
        return True

    def _ask_approval(self, runner, out):
        o = self.store.get_order(runner.client_id)
        risk_usd = (o["limit_cents"] - o["stop_cents"]) * o["qty"] / 100
        mins = max(1, self.cfg.get("approval_timeout_s", 120) // 60)
        self._say(f"APPROVE? {runner.symbol} buy {o['qty']} sh, limit ${o['limit_cents'] / 100:.2f}, "
                  f"stop ${o['stop_cents'] / 100:.2f}, target ${o['target_cents'] / 100:.2f}, "
                  f"risk ${risk_usd:,.2f}. Risk check PASS.\n"
                  f"Reply /approve {runner.cid} or /reject {runner.cid} within {mins} min. "
                  f"No reply: nothing is sent.", out)

    # ----- approvals (called from Telegram) ------------------------------------

    def _runner_for(self, cid):
        for day, rs in self.runners.items():
            for r in rs.values():
                if r.cid == cid:
                    return day, r
        return None, None

    def approve(self, cid, who):
        """A person approved candidate `cid`. Re-checks risk, then sends the order."""
        now = self.clock()
        day, runner = self._runner_for(cid)
        if runner is None:
            return f"No waiting order {cid} today."
        o = self.store.get_order(orders.client_order_id(runner.sid, cid))
        if o is None or o["status"] != orders.AWAITING:
            return f"Order {cid} is not waiting for approval."
        if (now - _utc(o["submitted_at"])).total_seconds() > self.cfg.get("approval_timeout_s", 120):
            orders.expire_waiting(self.store, self.states, o["id"], "approval came too late")
            return f"Approval for {runner.symbol} came too late. Nothing was sent."
        res = orders.send_approved(self.store, self.states, self.broker, session_id=runner.sid,
                                   candidate_id=cid, ticker=runner.symbol,
                                   check=lambda: runner.approval_check(now), now=now)
        self.store.add_event(runner.sid, now, "RISK_CHECK", {"approval": who, "outcome": res.status,
                                                             "reason": res.reason})
        if res.status == "submitted":
            self.store.add_event(runner.sid, now, "SUBMIT", {"client_id": res.client_id, "approved_by": who})
            return (f"Approved. Order sent: {runner.symbol} {o['qty']} sh, limit "
                    f"${o['limit_cents'] / 100:.2f}, stop ${o['stop_cents'] / 100:.2f}, "
                    f"target ${o['target_cents'] / 100:.2f}.")
        return f"Not sent: {res.reason}"

    def reject(self, cid, who):
        now = self.clock()
        day, runner = self._runner_for(cid)
        if runner is None:
            return f"No waiting order {cid} today."
        o = self.store.get_order(orders.client_order_id(runner.sid, cid))
        if o is None or o["status"] != orders.AWAITING:
            return f"Order {cid} is not waiting for approval."
        orders.expire_waiting(self.store, self.states, o["id"], f"rejected by {who}")
        self.store.add_event(runner.sid, now, "RISK_CHECK", {"approval": who, "outcome": "rejected"})
        return f"Rejected. {runner.symbol}: nothing was sent."

    # ----- tracking -----------------------------------------------------------

    def _track(self, now, day, out):
        """Fills, entry and approval timeouts, and bracket exits for today's candidates."""
        sid = self.sids[day]
        times = mc.day_times(day, self.cfg)
        past_window = mc.to_ny(now).time() >= times["entries_until"]
        for c in self.store.get_candidates(sid):
            if c["state"] not in (st.SUBMITTED, st.OPEN_POSITION, st.AWAIT_APPROVAL):
                continue
            ord_rows = [o for o in self.store.orders_for_session(sid) if o["candidate_id"] == c["id"]]
            if not ord_rows:
                continue
            order = ord_rows[-1]
            age = (now - _utc(order["submitted_at"])).total_seconds()
            try:
                if c["state"] == st.AWAIT_APPROVAL:
                    if age > self.cfg.get("approval_timeout_s", 120) or past_window:
                        orders.expire_waiting(self.store, self.states, order["id"],
                                              "no approval in time")
                        self._say(f"Approval for {c['ticker']} expired. Nothing was sent.", out)
                    continue
                if not order["broker_id"]:
                    continue
                if c["state"] == st.SUBMITTED:
                    before = self.store.get_order(order["id"])["status"]
                    status = orders.refresh_order(self.store, self.states, self.broker, order["id"], now)
                    if status == "SUBMITTED" and (age >= self.cfg.get("entry_timeout_s", 120) or past_window):
                        why = "entry not filled in time" if not past_window else "entry window closed"
                        status = orders.cancel_unfilled(self.store, self.states, self.broker,
                                                        order["id"], now, why)
                        if status != "FILLED":
                            self._say(f"{c['ticker']}: {why}; entry cancelled.", out)
                    if status == "FILLED" and before != "FILLED":
                        fill = self.store.fills_for(order["id"])[0]
                        part = "" if fill["qty"] == order["qty"] else f" (partial: {fill['qty']} of {order['qty']})"
                        self.store.add_event(sid, now, "FILL", {"qty": fill["qty"], "price_c": fill["price_cents"]})
                        self._say(f"Filled {c['ticker']} {fill['qty']} sh at "
                                  f"${fill['price_cents'] / 100:.2f}{part}", out)
                elif c["state"] == st.OPEN_POSITION:
                    self._check_exit(now, c, order, out)
            except BrokerError as e:
                self._say(f"Broker error on {c['ticker']}: {e}. Entries halted.", out)
                self.states.set_halt(sid, orders.REASON_BROKER, now, kind="auto")

    def _check_exit(self, now, cand, order, out):
        legs = self.broker.order_legs(order["broker_id"])
        filled = [lg for lg in legs if lg["status"] == "filled" and lg["filled_avg_c"]]
        if filled:
            leg = filled[0]
            return self._record_exit(now, cand, order, leg["filled_avg_c"],
                                     "target" if leg["type"] == "limit" else "stop", out)
        close_id = self._closing_ids(self.sids[mc.to_ny(now).date()]).get(cand["id"])
        if close_id:
            o = self.broker.order(close_id)
            if o["status"] == "filled" and o["filled_avg_c"]:
                self._record_exit(now, cand, order, o["filled_avg_c"], "flatten", out)

    def _closing_ids(self, sid):
        """{candidate id: closing order id} from today's FLATTEN events, so a restart after
        15:55 still finds the closing orders."""
        out = {}
        for e in self.store.list_events(limit=1000, session_id=sid):
            if e["event"] == "FLATTEN" and e["payload"]:
                for cid, oid in (json.loads(e["payload"]).get("closes") or {}).items():
                    if oid:
                        out[int(cid)] = oid
        return out

    def _record_exit(self, now, cand, order, exit_c, reason, out):
        fills = self.store.fills_for(order["id"])
        qty = sum(f["qty"] for f in fills)
        avg_in = round(sum(f["price_cents"] * f["qty"] for f in fills) / qty)
        comm = runner_mod.commission_c(self.cfg)
        entry_net = avg_in + comm
        exit_net = exit_c - comm
        risk_c = entry_net - order["stop_cents"]
        r = round((exit_net - entry_net) / risk_c, 4) if risk_c > 0 else 0.0
        sid = self.sids[mc.to_ny(now).date()]
        self.states.move(cand["id"], st.CLOSED)
        self.store.add_trade(cand["id"], entry_net, exit_net, qty, reason, now, r_multiple=r)
        event = {"target": "TARGET_HIT", "stop": "STOP_HIT"}.get(reason, "FLATTEN")
        self.store.add_event(sid, now, event, {"ticker": cand["ticker"], "exit_c": exit_c, "r": r,
                                               "reason": reason})
        before = {h["reason"] for h in self.states.active_halts(sid)}
        self.states.check_auto_halts(sid, runner_mod.limits_of(self.cfg), now)
        pnl = (exit_net - entry_net) * qty
        self._say(f"{reason.upper()} {cand['ticker']}: out ${exit_c / 100:.2f}, "
                  f"P&L ${pnl / 100:,.2f}, {r}R", out)
        for h in self.states.active_halts(sid):
            if h["reason"] not in before:
                self.store.add_event(sid, now, "HALT", {"reason": h["reason"]})
                self._say(f"HALT: {h['reason']}. No new entries today.", out)

    # ----- reconcile, hourly, end of day ----------------------------------------

    def _reconcile(self, now, day, out, quiet=False):
        sid = self.sids[day]
        try:
            positions = self.broker.positions()
        except BrokerError as e:
            if not quiet:
                self._say(f"Reconcile skipped: broker unreachable ({e}).", out)
            return None
        rep = reconcile.reconcile(self.store, self.states, sid, positions, now)
        extra = self._unknown_orders(sid)
        if extra:
            if not any(h["reason"] == reconcile.REASON_RECON
                       for h in self.store.open_halts(session_id=sid, kind="manual")):
                self.states.set_halt(sid, reconcile.REASON_RECON, now, kind="manual")
            rep = reconcile.Report(False, tuple(rep.mismatches) + tuple(extra))
        if not rep.ok:
            self._say("HALT: reconciliation mismatch. " + "; ".join(rep.mismatches)
                      + ". A person must check the broker and clear it.", out)
        return rep

    def _unknown_orders(self, sid):
        """Open bot entry orders at the broker that the bot does not know as working."""
        if not hasattr(self.broker, "open_orders"):
            return []
        try:
            broker_orders = self.broker.open_orders()
        except BrokerError:
            return []
        out = []
        for o in broker_orders:
            cid = o["client_order_id"]
            if o["side"] != "buy" or not cid.startswith("bot-"):
                continue
            mine = self.store.get_order(cid)
            if mine is None or mine["status"] not in ("SUBMITTED", "SENDING"):
                out.append(f"broker has an open bot order {cid} ({o['symbol']}) the bot does not track")
        return out

    def _hourly(self, now, day, out):
        sid = self.sids[day]
        opens = [(c["ticker"], self._qty(sid, c["id"])) for c in self.store.get_candidates(sid)
                 if c["state"] == st.OPEN_POSITION]
        try:
            equity = self.broker.account()["equity_c"]
        except BrokerError:
            equity = self.equity.get(day, (0, 0))[0]
        halts = [h["reason"] for h in self.states.active_halts(sid)]
        text = notify.hourly_update(mc.to_ny(now).strftime("%H:%M"), equity, opens,
                                    self.states.trades_today(sid),
                                    self.states.realized_loss_cents(sid),
                                    int(round(self.cfg["max_daily_loss_usd"] * 100)), halts)
        self._say(text, out)

    def _window_end(self, now, day, out):
        """Plan section 3, 15:30: stop new entries; unfilled entries and waiting approvals end.
        (The tracker does the cancelling on this and every later tick.)"""
        self._track(now, day, out)

    def _flatten(self, now, day, out):
        sid = self.sids[day]
        times = mc.day_times(day, self.cfg)
        done, closes = [], {}
        for c in self.store.get_candidates(sid):
            if c["state"] != st.OPEN_POSITION:
                continue
            order = next((o for o in self.store.orders_for_session(sid)
                          if o["candidate_id"] == c["id"] and o["broker_id"]), None)
            try:
                if order is not None:
                    for lg in self.broker.order_legs(order["broker_id"]):
                        if lg["status"] in OPEN_LEG_STATUSES:
                            self.broker.cancel(lg["id"])
                closes[str(c["id"])] = self.broker.close_position(c["ticker"])
                done.append(c["ticker"])
            except BrokerError as e:
                done.append(f"{c['ticker']} FAILED ({e})")
        self.store.add_event(sid, now, "FLATTEN", {"requested": done, "closes": closes})
        self._track(now, day, out)              # a close that filled at once is recorded now
        self._say(f"{times['flat_by']:%H:%M} flatten: " + (", ".join(done) if done else "no open positions"), out)

    def _report(self, now, day, out):
        sid = self.sids[day]
        tickers = {c["id"]: c["ticker"] for c in self.store.get_candidates(sid)}
        trades = self.store.trades_for_session(sid)
        pnl = sum(t["pnl_cents"] for t in trades)
        blocks = sum(1 for c in self.store.get_candidates(sid) if c["state"] == st.BLOCKED)
        errors = sum(1 for e in self.store.list_events(limit=1000, session_id=sid)
                     if e["event"] == "ERROR")
        rows = [{"ticker": tickers.get(t["candidate_id"], "?"), "qty": t["qty"],
                 "reason": t["exit_reason"], "pnl_c": t["pnl_cents"]} for t in trades]
        text = notify.daily_report(day.isoformat(), rows, pnl,
                                   self.states.realized_loss_cents(sid), blocks, errors)
        warnings = monitor.strategy_warnings(self.store, self.cfg)
        if warnings:
            text += "\n\nSTRATEGY CHECK (plan section 14: consider stopping):\n" + "\n".join(
                "- " + w for w in warnings)
        still_open = [c["ticker"] for c in self.store.get_candidates(sid) if c["state"] == st.OPEN_POSITION]
        if still_open:
            text += "\n\nSTILL OPEN after the flatten (check the broker): " + ", ".join(still_open)
        text += "\n\n" + self._drift(now, day, sid)
        self._say(text, out)

    def _drift(self, now, day, sid):
        """Replay today's bars and compare with what live did (bot/drift.py)."""
        syms = list(self.runners.get(day, {}))
        if not syms:
            return "DRIFT CHECK: no tickers traded today."
        charts, missing = {}, []
        for sym in syms + (["SPY"] if self.cfg.get("check_market_move", True) else []):
            try:
                charts[sym] = self.fetch(sym)
            except data.DataError:
                missing.append(sym)
        try:
            eq = self.equity.get(day, (int(round(self.cfg["budget"] * 100)), 0))[0]
            result = drift.check(self.store, sid, day, charts, self.cfg, eq,
                                 drift.symbol_cids(self.store, sid, syms))
        except Exception as e:                      # the report must still go out
            return f"DRIFT CHECK not run ({type(e).__name__})."
        if self.state_dir is not None:
            try:
                d = self.state_dir / "drift"
                d.mkdir(parents=True, exist_ok=True)
                (d / f"{day.isoformat()}.json").write_text(json.dumps(result, default=str))
            except OSError:
                pass
        return drift.text(result) + (f"\n(no data for {', '.join(missing)})" if missing else "")

    def _qty(self, sid, cid):
        return sum(int(f["qty"]) for o in self.store.orders_for_session(sid)
                   if o["candidate_id"] == cid and o["status"] == "FILLED"
                   for f in self.store.fills_for(o["id"]))


def run_forever(live, poll_once, sleep, interval=15, log=print):
    """The process loop: tick, then poll Telegram. A failure is logged and the loop goes on."""
    while True:
        for name, fn in (("tick", live.tick), ("poll", poll_once)):
            try:
                for text in (fn() or []):
                    log(text)
            except Exception as e:           # never let one job stop the day
                log(f"{name} error: {type(e).__name__}")
        sleep(interval)

