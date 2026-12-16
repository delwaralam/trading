"""Tests for the gaps closed against BOT_PLAN_DETAILED.md: early closes, a missed breakout,
open risk in the daily-loss check, entry timeouts and partial fills, unclear submits,
broker retries, stage-1 approvals, the section 5 skip rules, stale data, daily log files,
the daily report, and the section 14 strategy checks. No network."""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import (broker as broker_mod, config, control, data, live, logs,  # noqa: E402
                 market_calendar as mc, monitor, orders, risk, runner, screen,
                 state as st, store as store_module, strategy, web)
from bot.broker import BrokerError, BrokerUnreachable  # noqa: E402

FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
BASE = config.load(ROOT / "bot" / "config.example.json")
AUTO = dict(BASE, approval_required=False)
DAY = date(2026, 10, 19)


def ny(h, m, s=0, day=DAY):
    return mc.at_ny(day, time(h, m, s)).astimezone(timezone.utc)


class Clock:
    def __init__(self):
        self.now = ny(8, 0)

    def __call__(self):
        return self.now


class FakeBroker:
    def __init__(self):
        self.status = "new"
        self.partial = 0
        self.legs = []
        self.positions_list = []
        self.submitted = []
        self.closed = []
        self.cancelled = []
        self.open = []

    def account(self):
        return {"equity_c": 500000, "cash_c": 500000, "buying_power_c": 500000,
                "trading_blocked": False}

    def positions(self):
        return list(self.positions_list)

    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        self.submitted.append((client_order_id, symbol, qty))
        return "b-1"

    def order(self, broker_id):
        if self.status == "filled":
            return {"id": broker_id, "status": "filled", "filled_qty": 6, "filled_avg_c": 36594}
        return {"id": broker_id, "status": self.status, "filled_qty": self.partial,
                "filled_avg_c": 36590 if self.partial else None}

    def order_legs(self, broker_id):
        return self.legs

    def cancel(self, broker_id):
        self.cancelled.append(broker_id)
        self.status = "canceled"

    def close_position(self, symbol):
        self.closed.append(symbol)

    def open_orders(self):
        return list(self.open)


class Sender:
    def __init__(self):
        self.texts = []

    def __call__(self, text):
        self.texts.append(text)
        return True, "sent"

    def has(self, fragment):
        return any(fragment in t for t in self.texts)


class LiveBase(unittest.TestCase):
    cfg = AUTO

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = store_module.Store(self.tmp / "bot.db")
        self.states = st.StateManager(self.store)
        self.broker = FakeBroker()
        self.clock = Clock()
        self.sender = Sender()
        self.chart = data.load_file(FIXTURE, "TSLA")
        self.live = self.make_live()

    def make_live(self, **kw):
        return live.Live(self.cfg, self.store, self.states, self.broker, ["TSLA"],
                         send=self.sender, fetch=lambda sym: self.chart, clock=self.clock, **kw)

    def at(self, t):
        self.clock.now = t
        return self.live.tick()

    def cand(self):
        sid = self.store.get_session(DAY.isoformat())["id"]
        return self.store.get_candidates(sid)[0]

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


# ----- B1: early closes ------------------------------------------------------------------

class EarlyClose(unittest.TestCase):
    def test_times_move_with_a_1pm_close(self):
        t = mc.day_times(date(2026, 12, 24), BASE)
        self.assertTrue(t["early_close"])
        self.assertEqual((t["entries_until"], t["flat_by"], t["last_trigger_bar"]),
                         (time(12, 30), time(12, 55), time(12, 25)))
        self.assertEqual(t["report_at"], time(13, 5))

    def test_normal_day_keeps_config_times(self):
        t = mc.day_times(date(2026, 12, 23), BASE)
        self.assertFalse(t["early_close"])
        self.assertEqual((t["entries_until"], t["flat_by"]), (time(15, 30), time(15, 55)))

    def test_closed_day_has_no_times(self):
        self.assertIsNone(mc.day_times(date(2026, 12, 25), BASE))

    def test_risk_blocks_entries_after_1230_on_an_early_close(self):
        eve = date(2026, 12, 24)
        ctx = {"kill_switch": False, "daily_halt": False, "trades_today": 0, "day_loss_c": 0,
               "trade_loss_c": 4000, "ticker": "TSLA", "entry_c": 10000, "stop_c": 9900,
               "target_c": 10300, "qty": 10, "shares_cost_c": 100000, "cash_c": 500000,
               "equity_c": 500000, "now": ny(12, 45, day=eve), "market_open": True,
               "data_age_seconds": 10}
        v = risk.check(ctx, AUTO)
        self.assertFalse(v.passed)
        self.assertEqual(v.failed_check, "entry_window")
        self.assertIn("12:30", v.reason)
        ctx["now"] = ny(11, 0, day=eve)
        self.assertTrue(risk.check(ctx, AUTO).passed)

    def test_flat_time_on_an_early_close(self):
        self.assertEqual(runner.flat_time(AUTO, date(2026, 12, 24)), time(12, 55))
        self.assertEqual(runner.flat_time(AUTO), time(15, 55))

    def test_live_flattens_at_1255_on_an_early_close(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            s = store_module.Store(tmp / "b.db")
            states = st.StateManager(s)
            clock, sender = Clock(), Sender()
            lv = live.Live(AUTO, s, states, FakeBroker(), ["TSLA"], send=sender,
                           fetch=lambda sym: (_ for _ in ()).throw(data.DataError("none")), clock=clock)
            eve = date(2026, 12, 24)
            for t in (ny(8, 30, 5, eve), ny(12, 55, 5, eve), ny(13, 5, 5, eve)):
                clock.now = t
                lv.tick()
            self.assertTrue(sender.has("Early close at 13:00"))
            self.assertTrue(sender.has("12:55 flatten"))
            self.assertTrue(sender.has("Daily report 2026-12-24"))
            s.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ----- stale trigger ------------------------------------------------------------------------

class MissedBreakout(LiveBase):
    def test_breakout_seen_an_hour_late_is_not_traded(self):
        import dataclasses
        self.live.fetch = lambda sym: dataclasses.replace(self.chart, data_time=self.clock.now)
        self.at(ny(8, 30, 5))
        self.at(ny(11, 30, 3))                       # first decision long after the 10:30 trigger
        self.assertEqual(self.broker.submitted, [])
        c = self.cand()
        self.assertEqual(c["state"], st.EXPIRED)
        self.assertIn("breakout missed", c["skip_reason"])

    def test_breakout_on_the_bar_that_just_closed_is_traded(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.assertEqual(len(self.broker.submitted), 1)


# ----- B2: open risk in the daily-loss check ----------------------------------------------

class OpenRisk(unittest.TestCase):
    def test_open_position_counts_its_loss_at_the_stop(self):
        s = store_module.Store(":memory:")
        states = st.StateManager(s)
        sid = states.open_day("2026-10-19", "paper", ny(9, 0))
        cid = states.add_candidate(sid, "TSLA")
        for to in (st.ARMED, st.SIGNAL, st.RISK_CHECK, st.SUBMITTED, st.OPEN_POSITION):
            states.move(cid, to)
        s.add_order("bot-x", cid, "buy", 10, 10000, 9900, 10300, "FILLED", ny(10, 0))
        s.add_fill("bot-x", ny(10, 0), 10000, 6)             # partial: 6 of 10 shares
        self.assertEqual(states.open_risk_cents(sid), 100 * 6)
        s.close()


# ----- B3: entry timeout, partial fills ----------------------------------------------------

class EntryTimeout(LiveBase):
    def test_unfilled_entry_is_cancelled_after_two_minutes(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.at(ny(10, 36, 0))
        self.assertEqual(self.broker.cancelled, [])
        self.at(ny(10, 37, 10))
        self.assertEqual(self.broker.cancelled, ["b-1"])
        self.assertEqual(self.cand()["state"], st.EXPIRED)
        self.assertTrue(self.sender.has("entry not filled in time"))

    def test_partial_fill_then_cancel_keeps_the_filled_shares(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.broker.partial = 2
        self.at(ny(10, 37, 10))
        self.assertEqual(self.cand()["state"], st.OPEN_POSITION)
        self.assertTrue(self.sender.has("partial: 2 of 6"))
        sid = self.store.get_session(DAY.isoformat())["id"]
        from bot import reconcile
        self.assertEqual(reconcile.expected_positions(self.store, sid), {"TSLA": 2})


# ----- B11: broker retries, client-id lookup, unclear submit --------------------------------

class Transport:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class BrokerCalls(unittest.TestCase):
    def make(self, script):
        t = Transport(script)
        return broker_mod.AlpacaBroker("paper", "k", "s", transport=t, sleep=lambda s: None), t

    def test_get_is_retried_after_a_network_error(self):
        b, t = self.make([BrokerUnreachable("x"), (200, {"equity": "1", "cash": "1",
                                                          "buying_power": "1"})])
        self.assertEqual(b.account()["equity_c"], 100)
        self.assertEqual(len(t.calls), 2)

    def test_order_post_is_never_retried(self):
        b, t = self.make([BrokerUnreachable("x"), (200, {"id": "z"})])
        with self.assertRaises(BrokerUnreachable):
            b.submit_bracket("bot-1-1", "TSLA", 1, 10000, 9900, 10300)
        self.assertEqual(len(t.calls), 1)

    def test_lookup_by_client_id(self):
        b, t = self.make([(200, {"id": "abc", "status": "new", "filled_qty": "0"})])
        self.assertEqual(b.order_by_client_id("bot-1-1")["id"], "abc")
        self.assertIn("/v2/orders:by_client_order_id?client_order_id=bot-1-1", t.calls[0][1])
        b, _ = self.make([(404, {"message": "order not found"})])
        self.assertIsNone(b.order_by_client_id("bot-1-1"))

    def test_clock_and_quote(self):
        b, t = self.make([(200, {"is_open": True, "next_open": "a", "next_close": "b", "timestamp": "c"}),
                          (200, {"symbol": "TSLA", "quote": {"bp": 365.1, "ap": 365.3, "t": "x"}})])
        self.assertTrue(b.clock()["is_open"])
        q = b.latest_quote("tsla")
        self.assertEqual((q["bid_c"], q["ask_c"]), (36510, 36530))
        self.assertTrue(t.calls[1][1].startswith(broker_mod.DATA_HOST + "/v2/stocks/TSLA/quotes/latest"))


class UnclearSubmit(unittest.TestCase):
    PLAN = strategy.Plan(symbol="TSLA", entry_c=36575, limit_c=36594, stop_c=35832, target_c=38804,
                         risk_c=743, target_r=3.0, widened_stop=False,
                         trigger_bar=ny(10, 30), flat_by=ny(15, 55))
    LIMITS = {"max_trades_per_day": 3, "max_consecutive_losses": 2, "max_daily_loss_usd": 150.0}

    def setUp(self):
        self.s = store_module.Store(":memory:")
        self.states = st.StateManager(self.s)
        self.sid = self.states.open_day("2026-10-19", "paper", ny(9, 0))
        self.cid = self.states.add_candidate(self.sid, "TSLA")
        self.states.move(self.cid, st.ARMED, range_high=362.18, range_low=354.47)

    def tearDown(self):
        self.s.close()

    def submit(self, b, approval=False):
        return orders.submit_entry(self.s, self.states, b, session_id=self.sid, candidate_id=self.cid,
                                   ticker="TSLA", plan=self.PLAN, shares=6,
                                   check=lambda: risk.Verdict(True, "PASS"), limits=self.LIMITS,
                                   now=ny(10, 35), approval=approval)

    def test_network_error_but_order_exists_is_submitted(self):
        class B(FakeBroker):
            def submit_bracket(self, *a):
                raise BrokerUnreachable("timeout")

            def order_by_client_id(self, cid):
                return {"id": "found-1", "status": "new", "filled_qty": 0, "filled_avg_c": None}
        out = self.submit(B())
        self.assertEqual((out.status, out.broker_id), ("submitted", "found-1"))
        self.assertEqual(self.states.state_of(self.cid), st.SUBMITTED)

    def test_network_error_and_no_such_order_is_rejected(self):
        class B(FakeBroker):
            def submit_bracket(self, *a):
                raise BrokerUnreachable("timeout")

            def order_by_client_id(self, cid):
                return None
        self.assertEqual(self.submit(B()).status, "rejected")
        self.assertEqual(self.states.state_of(self.cid), st.REJECTED)

    def test_network_error_and_lookup_fails_leaves_it_for_reconciliation(self):
        class B(FakeBroker):
            def submit_bracket(self, *a):
                raise BrokerUnreachable("timeout")

            def order_by_client_id(self, cid):
                raise BrokerUnreachable("still down")
        out = self.submit(B())
        self.assertEqual(out.status, "unknown")
        self.assertEqual(self.s.get_order(out.client_id)["status"], "SENDING")
        self.assertTrue(self.states.active_halts(self.sid))

    def test_approval_mode_sends_nothing_until_approved(self):
        b = FakeBroker()
        out = self.submit(b, approval=True)
        self.assertEqual(out.status, "awaiting")
        self.assertEqual(b.submitted, [])
        self.assertEqual(self.s.get_order(out.client_id)["status"], orders.AWAITING)


# ----- B14: stage-1 approvals through the live loop and Telegram --------------------------

class Approvals(LiveBase):
    cfg = BASE                                    # approval_required true, the stage-1 default

    def setUp(self):
        super().setUp()
        self.ctl = control.Controller(self.store, self.states, self.broker, "42",
                                      lambda: self.store.get_session(DAY.isoformat())["id"],
                                      self.cfg, self.clock)
        self.ctl.approver = self.live

    def signal(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        return self.cand()

    def test_signal_waits_and_asks(self):
        c = self.signal()
        self.assertEqual(c["state"], st.AWAIT_APPROVAL)
        self.assertEqual(self.broker.submitted, [])
        self.assertTrue(self.sender.has(f"/approve {c['id']}"))
        self.assertIn("TSLA", self.ctl.handle("/pending", "42"))

    def test_approve_sends_the_saved_order(self):
        c = self.signal()
        self.clock.now = ny(10, 35, 40)
        reply = self.ctl.handle(f"/approve {c['id']}", "42")
        self.assertIn("Order sent", reply)
        self.assertEqual(len(self.broker.submitted), 1)
        self.assertEqual(self.cand()["state"], st.SUBMITTED)

    def test_reject_sends_nothing(self):
        c = self.signal()
        self.assertIn("Rejected", self.ctl.handle(f"/reject {c['id']}", "42"))
        self.assertEqual(self.broker.submitted, [])
        self.assertEqual(self.cand()["state"], st.EXPIRED)

    def test_no_answer_expires(self):
        self.signal()
        self.at(ny(10, 37, 30))
        self.assertEqual(self.cand()["state"], st.EXPIRED)
        self.assertTrue(self.sender.has("Approval for TSLA expired"))
        self.assertEqual(self.broker.submitted, [])

    def test_approval_after_a_stop_is_blocked(self):
        c = self.signal()
        self.ctl.handle("/stop", "42")
        reply = self.ctl.handle(f"/approve {c['id']}", "42")
        self.assertIn("Not sent", reply)
        self.assertEqual(self.broker.submitted, [])

    def test_bad_approve_text_and_strangers(self):
        self.signal()
        self.assertIn("Use /approve N", self.ctl.handle("/approve x", "42"))
        self.assertIsNone(self.ctl.handle("/approve 1", "999"))


# ----- B12/B13: universe, earnings, market move, spread -------------------------------------

class Screens(unittest.TestCase):
    def test_universe(self):
        self.assertTrue(screen.universe("A", {"prev_close_c": 1000, "avg_volume": 2_000_000}, BASE)[0])
        self.assertFalse(screen.universe("A", {"prev_close_c": 400, "avg_volume": 2_000_000}, BASE)[0])
        self.assertFalse(screen.universe("A", {"prev_close_c": 1000, "avg_volume": 10}, BASE)[0])
        self.assertFalse(screen.universe("A", None, BASE)[0])

    def test_earnings_today_or_next_trading_day(self):
        cfg = dict(BASE, earnings_dates={"TSLA": ["2026-10-20"]})
        self.assertTrue(screen.earnings("TSLA", date(2026, 10, 19), cfg)[0])     # tomorrow
        self.assertTrue(screen.earnings("TSLA", date(2026, 10, 20), cfg)[0])     # today
        self.assertFalse(screen.earnings("TSLA", date(2026, 10, 15), cfg)[0])
        cfg = dict(BASE, earnings_dates={"TSLA": ["2026-10-19"]})
        self.assertTrue(screen.earnings("TSLA", date(2026, 10, 16), cfg)[0])     # Friday before Monday
        self.assertFalse(screen.earnings("NFLX", date(2026, 10, 19), cfg)[2])    # no date on file

    def test_spread(self):
        self.assertTrue(screen.spread({"bid_c": 10000, "ask_c": 10005}, BASE)[0])
        self.assertFalse(screen.spread({"bid_c": 10000, "ask_c": 10050}, BASE)[0])
        self.assertFalse(screen.spread(None, BASE)[0])

    def test_market_move_from_spy_bars(self):
        chart = data.load_file(FIXTURE, "TSLA")
        move = screen.market_move_pct(chart, DAY)
        self.assertIsInstance(move, float)
        self.assertIsNone(screen.market_move_pct(None, DAY))

    def test_config_rejects_bad_earnings_dates(self):
        with self.assertRaises(config.ConfigError):
            config.validate(dict(json.loads((ROOT / "bot" / "config.example.json").read_text()),
                                 earnings_dates={"TSLA": ["Jan 5"]}))

    def test_parse_daily_leaves_out_today(self):
        base = int(datetime(2026, 9, 1, 20, tzinfo=timezone.utc).timestamp())
        stamps = [base + i * 86400 for i in range(25)]
        text = json.dumps({"chart": {"result": [{"timestamp": stamps, "indicators": {"quote": [
            {"close": [10.0 + i for i in range(25)], "volume": [1000 * (i + 1) for i in range(25)]}]}}]}})
        today = mc.to_ny(datetime.fromtimestamp(stamps[-1], timezone.utc)).date()
        out = data.parse_daily(text, "X", today=today)
        self.assertEqual(out["prev_close_c"], 3300)
        self.assertEqual(out["sessions"], 20)


class LiveScreens(LiveBase):
    def test_universe_failure_skips_the_ticker_at_0830(self):
        self.live = self.make_live(stats_fn=lambda s: {"prev_close_c": 300, "avg_volume": 5_000_000})
        self.at(ny(8, 30, 5))
        self.assertTrue(self.sender.has("TSLA skipped today"))
        self.at(ny(10, 35, 3))
        self.assertEqual(self.broker.submitted, [])
        self.assertEqual(self.cand()["state"], st.SKIPPED)

    def test_earnings_tomorrow_skips(self):
        self.live.cfg = dict(AUTO, earnings_dates={"TSLA": ["2026-10-20"]})
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.assertEqual(self.broker.submitted, [])
        self.assertIn("earnings", self.cand()["skip_reason"])

    def test_wide_spread_blocks_at_the_trigger(self):
        self.live = self.make_live(quote_fn=lambda s: {"bid_c": 36000, "ask_c": 36600})
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.assertEqual(self.broker.submitted, [])
        self.assertEqual(self.cand()["state"], st.BLOCKED)
        self.assertTrue(self.sender.has("BLOCKED TSLA: spread"))

    def test_tight_spread_trades(self):
        self.live = self.make_live(quote_fn=lambda s: {"bid_c": 36570, "ask_c": 36580})
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.assertEqual(len(self.broker.submitted), 1)

    def test_big_spy_move_stops_entries(self):
        self.live.cfg = dict(AUTO, max_market_move_pct=0.1)
        self.at(ny(8, 30, 5))
        self.assertEqual(screen.market_move_pct(self.chart, DAY), 0.81)   # fixture, used as SPY
        self.at(ny(9, 45, 3))
        self.at(ny(10, 35, 3))
        self.assertTrue(self.sender.has("+0.81% in the first 15 minutes"))
        self.assertEqual(self.broker.submitted, [])
        self.assertIn("market moved", self.cand()["skip_reason"])

    def test_normal_spy_move_lets_trading_go_on(self):
        self.at(ny(8, 30, 5))
        self.at(ny(9, 45, 3))
        self.at(ny(10, 35, 3))
        self.assertEqual(len(self.broker.submitted), 1)


# ----- B5: stale data -------------------------------------------------------------------------

class StaleData(LiveBase):
    def test_stale_data_alerts_then_halts_after_ten_minutes(self):
        import dataclasses
        old = dataclasses.replace(self.chart, data_time=ny(10, 0))
        self.live.fetch = lambda sym: old
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.assertTrue(self.sender.has("No decision on stale data"))
        self.at(ny(10, 45, 3))
        self.assertTrue(self.sender.has("HALT: market data stale"))
        self.assertEqual(self.broker.submitted, [])


# ----- B10, B6/B7, B15, B16, B17 ----------------------------------------------------------------

class StartupAndReport(LiveBase):
    def test_startup_reconcile_finds_a_stray_bot_order(self):
        self.broker.open = [{"id": "z", "client_order_id": "bot-9-9", "symbol": "TSLA",
                             "side": "buy", "status": "new"}]
        self.at(ny(8, 30, 5))
        self.assertTrue(self.sender.has("startup reconciliation found a mismatch"))
        self.assertTrue(self.store.open_halts(kind="manual"))

    def test_report_names_the_ticker_and_counts_errors(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.broker.status = "filled"
        self.broker.positions_list = [{"symbol": "TSLA", "qty": 6}]
        self.at(ny(10, 35, 20))
        self.broker.legs = [{"id": "L1", "type": "limit", "status": "filled", "filled_avg_c": 38804}]
        self.at(ny(10, 40, 5))
        sid = self.store.get_session(DAY.isoformat())["id"]
        self.store.add_event(sid, ny(11, 0), "ERROR", {"what": "test"})
        self.at(ny(16, 5, 5))
        report = next(t for t in self.sender.texts if t.startswith("Daily report"))
        self.assertIn("- TSLA 6 sh, target", report)
        self.assertIn("Errors: 1", report)


class DailyLogs(unittest.TestCase):
    def test_events_are_mirrored_to_the_day_file_and_redacted(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            s = store_module.Store(":memory:")
            s.mirror = logs.FileMirror(tmp)
            sid = st.StateManager(s).open_day("2026-10-19", "paper", ny(9, 0))
            s.add_event(sid, ny(10, 0), "SIGNAL", {"entry_c": 1, "api_key": "abc"})
            line = json.loads((tmp / "2026-10-19.jsonl").read_text().splitlines()[0])
            self.assertEqual(line["event"], "SIGNAL")
            self.assertEqual(line["payload"]["api_key"], logs.REDACTED)
            s.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_prune_keeps_90_days(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            for name in ("2026-01-01", "2026-10-01", "2026-12-01"):
                (tmp / f"{name}.jsonl").write_text("{}\n")
            gone = logs.prune(tmp, datetime(2026, 12, 17, 17, tzinfo=timezone.utc))
            self.assertEqual(gone, ["2026-01-01.jsonl"])
            self.assertTrue((tmp / "2026-10-01.jsonl").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class StrategyHealth(unittest.TestCase):
    def setUp(self):
        self.s = store_module.Store(":memory:")
        self.states = st.StateManager(self.s)

    def tearDown(self):
        self.s.close()

    def add_trades(self, n, pnl_c, mode="paper"):
        for i in range(n):
            d = (date(2026, 1, 1) + timedelta(days=i)).isoformat()
            sid = self.states.open_day(d, mode, ny(9, 0))
            cid = self.states.add_candidate(sid, "TSLA")
            self.s.add_trade(cid, 10000, 10000 + pnl_c // 10, 10, "stop", ny(15, 0),
                             r_multiple=pnl_c / 1000)

    def test_drawdown_and_negative_expectancy_warn(self):
        self.add_trades(55, -1000)                       # -$10 each, -$550 = 11% of $5,000
        w = monitor.strategy_warnings(self.s, BASE)
        self.assertTrue(any("drawdown" in x for x in w))
        self.assertTrue(any("expectancy" in x for x in w))

    def test_healthy_record_has_no_warnings(self):
        self.add_trades(10, 1000)
        self.assertEqual(monitor.strategy_warnings(self.s, BASE), [])

    def test_stage_one_progress(self):
        self.add_trades(61, 1000)
        p = monitor.stage_progress(self.s, BASE)
        self.assertEqual(p["stage"], 1)
        self.assertTrue(p["ready"])
        self.add_trades(1, 0)
        sid = self.s.list_sessions(1)[0]["id"]
        self.s.add_event(sid, ny(10, 0), "ERROR", {"x": 1})
        self.assertFalse(monitor.stage_progress(self.s, BASE)["ready"])


class PanelViews(unittest.TestCase):
    def test_strategy_view_and_events_csv(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            db = tmp / "bot.db"
            s = store_module.Store(db)
            states = st.StateManager(s)
            sid = states.open_day("2026-10-19", "paper", ny(8, 30))
            cid = states.add_candidate(sid, "TSLA")
            for to in (st.ARMED, st.SIGNAL, st.RISK_CHECK, st.AWAIT_APPROVAL):
                states.move(cid, to)
            s.add_order("bot-1-1", cid, "buy", 6, 36594, 35832, 38804, orders.AWAITING, ny(10, 35))
            s.add_event(sid, ny(10, 35), "SIGNAL", {"entry_c": 36575})
            s.close()
            v = web.strategy_view(db, BASE, ny(10, 35, 30))
            self.assertTrue(v["available"])
            self.assertEqual(v["pending"][0]["ticker"], "TSLA")
            self.assertEqual(v["pending"][0]["seconds_left"], 90)
            self.assertEqual(v["stage"]["stage"], 1)
            text = web.events_csv(db, "2026-10-19", "2026-10-19")
            self.assertIn("SIGNAL", text)
            self.assertNotIn("SIGNAL", web.events_csv(db, "2026-10-20"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
