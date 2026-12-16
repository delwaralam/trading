"""Live loop: the bot's day on the real clock (closes the T15 gap).

Live.tick() is called about every 15 seconds. It does only what the current New York
time calls for, and each job runs once per day or per period (tracked in memory and
re-checked against the database after a restart):

  08:30        open the session, health check, "bot ready" message
  every 5 min  09:45 to 15:30: fetch each symbol and make one decision (runner.step)
  every tick   track fills (orders.refresh_order) and bracket exits (broker order legs)
  every 5 min  reconcile bot against broker positions (halts on mismatch)
  each hour    hourly update, 10:00 to 16:00
  15:55        cancel open stop/target legs and flatten every position
  16:05        daily report
  16:10        database backup, pruned to 30 days
  heartbeat    written every tick; bot/watch.py alerts Telegram if it stops (a process
               cannot report its own absence, so the check runs outside it)

The broker's bracket order handles the exit, so live never simulates a fill. Exits are
read from the bracket legs. Anything the bot cannot explain halts trading through
reconcile.py, and a person has to clear that halt.
"""
from __future__ import annotations

from datetime import time

from bot import backup, data, notify, orders, reconcile, runner as runner_mod
from bot import market_calendar as mc
from bot import state as st
from bot.broker import BrokerError

READY_AT = time(8, 30)
WINDOW = (time(9, 45), time(15, 30))
FLATTEN_AT = time(15, 55)
REPORT_AT = time(16, 5)
BACKUP_AT = time(16, 10)
OPEN_LEG_STATUSES = ("new", "held", "accepted", "pending_new", "partially_filled")


class Live:
    def __init__(self, cfg, store, states, broker, symbols, send, fetch, clock,
                 health_fn=None, backup_fn=None, heartbeat_fn=None):
        """send(text) delivers a message; fetch(symbol) returns a data.Chart;
        clock() returns an aware UTC datetime; health_fn() returns a list of problems;
        backup_fn(now) takes the daily backup and returns its path."""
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
        self.sids = {}              # day -> session id
        self.runners = {}           # day -> {symbol: DayRunner}
        self.equity = {}            # day -> (equity_c, cash_c)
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

    # ----- the tick -------------------------------------------------------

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

    def tick(self):
        """Run every job that is due now. Returns the messages it tried to send."""
        now = self.clock()
        ny = mc.to_ny(now)
        day, hm = ny.date(), ny.time()
        out = []
        self._heartbeat(now)
        if not mc.trading_day(day)[0]:
            return out

        self._job(("ready", day), lambda: self._open_day(now, day, out), out, "the 08:30 start")
        if day not in self.sids:
            return out
        if WINDOW[0] <= hm < WINDOW[1] and ny.minute % 5 == 0 and ny.second < 60:
            self._job(("bar", day, ny.hour, ny.minute), lambda: self._decide(now, day, out),
                      out, "the bar decision")
        self._job(("track", day, now.timestamp() // 15), lambda: self._track(now, day, out),
                  out, "order tracking")
        if time(9, 30) <= hm < time(16, 0) and ny.minute % 5 == 0 and ny.second < 60:
            self._job(("recon", day, ny.hour, ny.minute), lambda: self._reconcile(now, day, out),
                      out, "reconciliation")
        if ny.minute == 0 and time(10, 0) <= hm <= time(16, 0):
            self._job(("hourly", day, ny.hour), lambda: self._hourly(now, day, out),
                      out, "the hourly update")
        if hm >= FLATTEN_AT:
            self._job(("flatten", day), lambda: self._flatten(now, day, out), out, "the 15:55 flatten")
        if hm >= REPORT_AT:
            self._job(("report", day), lambda: self._report(now, day, out), out, "the daily report")
        if hm >= BACKUP_AT and self.backup_fn:
            self._job(("backup", day), lambda: self.backup_fn(now), out, "the backup")
        return out

    # ----- jobs -----------------------------------------------------------

    def _open_day(self, now, day, out):
        sid = self.states.open_day(day.isoformat(), self.cfg["mode"], now)
        self.sids[day] = sid
        problems = list(self.health_fn())
        try:
            acct = self.broker.account()
            self.equity[day] = (acct["equity_c"], acct["cash_c"])
            if acct["trading_blocked"]:
                problems.append("the broker reports trading blocked")
        except BrokerError as e:
            problems.append(f"broker unreachable: {e}")
        existing = {c["ticker"]: c["id"] for c in self.store.get_candidates(sid)}
        if day in self.equity and not problems:
            eq, cash = self.equity[day]
            self.runners[day] = {
                s: runner_mod.DayRunner(s, self.cfg, self.store, self.states, self.broker, sid,
                                        eq, cash, cid=existing.get(s))
                for s in self.symbols}
            head = "Bot ready"
        else:
            self.runners[day] = {}
            head = "NOT READY: no trading today"
        lines = [f"{head}, {day.isoformat()} New York.",
                 f"Mode: {self.cfg['mode']}. Symbols: {', '.join(self.symbols) or 'none'}."]
        lines += [f"Problem: {p}" for p in problems]
        self._say("\n".join(lines), out)

    def _decide(self, now, day, out):
        for sym, runner in self.runners.get(day, {}).items():
            if runner.done:
                continue
            try:
                chart = self.fetch(sym)
            except data.DataError as e:
                if self._once(("dataerr", day, sym, str(e))):
                    self._say(f"Data problem for {sym}: {e}. No decision made.", out)
                continue
            res = runner.step(now, chart)
            if not res:
                continue
            if res.get("event") == "SUBMIT":
                self._say(f"Order sent: {sym} {runner.size.shares} sh, limit "
                          f"${runner.plan.limit_c / 100:.2f}, stop ${runner.plan.stop_c / 100:.2f}, "
                          f"target ${runner.plan.target_c / 100:.2f}", out)
            elif res.get("outcome") in ("blocked", "rejected", "refused") or res.get("blocked"):
                reason = res.get("reason") or res.get("blocked") or "not allowed"
                self._say(f"BLOCKED {sym}: {reason}", out)
            elif res.get("skipped") or res.get("expired"):
                self._say(f"{sym} stood down: {res.get('skipped') or res.get('expired')}", out)

    def _track(self, now, day, out):
        """Fills and bracket exits for every candidate today, read from the database."""
        sid = self.sids[day]
        for c in self.store.get_candidates(sid):
            if c["state"] not in (st.SUBMITTED, st.OPEN_POSITION):
                continue
            ord_rows = [o for o in self.store.orders_for_session(sid)
                        if o["candidate_id"] == c["id"] and o["broker_id"]]
            if not ord_rows:
                continue
            order = ord_rows[-1]
            try:
                if c["state"] == st.SUBMITTED:
                    before = self.store.get_order(order["id"])["status"]
                    orders.refresh_order(self.store, self.states, self.broker, order["id"], now)
                    if self.store.get_order(order["id"])["status"] == "FILLED" and before != "FILLED":
                        fill = self.store.fills_for(order["id"])[0]
                        self._say(f"Filled {c['ticker']} {fill['qty']} sh at "
                                  f"${fill['price_cents'] / 100:.2f}", out)
                elif c["state"] == st.OPEN_POSITION:
                    self._check_exit(now, c, order, out)
            except BrokerError as e:
                self._say(f"Broker error on {c['ticker']}: {e}. Entries halted.", out)
                self.states.set_halt(sid, orders.REASON_BROKER, now, kind="auto")

    def _check_exit(self, now, cand, order, out):
        legs = self.broker.order_legs(order["broker_id"])
        filled = [lg for lg in legs if lg["status"] == "filled" and lg["filled_avg_c"]]
        if not filled:
            return
        leg = filled[0]
        reason = "target" if leg["type"] == "limit" else "stop"
        fill = self.store.fills_for(order["id"])[0]
        comm = runner_mod.commission_c(self.cfg)
        entry_net = fill["price_cents"] + comm
        exit_net = leg["filled_avg_c"] - comm
        stop = order["stop_cents"]
        risk = entry_net - stop
        r = round((exit_net - entry_net) / risk, 4) if risk > 0 else 0.0
        self.states.move(cand["id"], st.CLOSED)
        self.store.add_trade(cand["id"], entry_net, exit_net, fill["qty"], reason, now, r_multiple=r)
        event = "TARGET_HIT" if reason == "target" else "STOP_HIT"
        self.store.add_event(self.sids[mc.to_ny(now).date()], now, event,
                             {"exit_c": leg["filled_avg_c"], "r": r})
        self.states.check_auto_halts(self.sids[mc.to_ny(now).date()],
                                     runner_mod.limits_of(self.cfg), now)
        pnl = (exit_net - entry_net) * fill["qty"]
        self._say(f"{reason.upper()} {cand['ticker']}: out ${leg['filled_avg_c'] / 100:.2f}, "
                  f"P&L ${pnl / 100:,.2f}, {r}R", out)

    def _reconcile(self, now, day, out):
        sid = self.sids[day]
        try:
            positions = self.broker.positions()
        except BrokerError as e:
            self._say(f"Reconcile skipped: broker unreachable ({e}).", out)
            return
        rep = reconcile.reconcile(self.store, self.states, sid, positions, now)
        if not rep.ok:
            self._say("HALT: reconciliation mismatch. " + "; ".join(rep.mismatches)
                      + ". A person must check the broker and clear it.", out)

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

    def _flatten(self, now, day, out):
        sid = self.sids[day]
        done = []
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
                self.broker.close_position(c["ticker"])
                done.append(c["ticker"])
            except BrokerError as e:
                done.append(f"{c['ticker']} FAILED ({e})")
        self.store.add_event(sid, now, "FLATTEN", {"requested": done})
        self._say("15:55 flatten: " + (", ".join(done) if done else "no open positions"), out)

    def _report(self, now, day, out):
        sid = self.sids[day]
        trades = self.store.trades_for_session(sid)
        pnl = sum(t["pnl_cents"] for t in trades)
        blocks = sum(1 for e in self.store.list_events(limit=500, session_id=sid)
                     if e["event"] == "RISK_CHECK" and ("blocked" in (e["payload"] or "")
                                                        or "rejected" in (e["payload"] or "")))
        rows = [{"ticker": "trade", "qty": t["qty"], "reason": t["exit_reason"],
                 "pnl_c": t["pnl_cents"]} for t in trades]
        text = notify.daily_report(day.isoformat(), rows, pnl,
                                   self.states.realized_loss_cents(sid), blocks, 0)
        self._say(text, out)

    def _qty(self, sid, cid):
        return sum(int(o["qty"]) for o in self.store.orders_for_session(sid)
                   if o["candidate_id"] == cid and o["status"] == "FILLED")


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
