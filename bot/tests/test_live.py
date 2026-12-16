"""Tests for the live loop (bot/live.py), Telegram polling (bot/poll.py), the watchdog
(bot/watch.py) and backup pruning. Fake clock, fake broker, fake Telegram. No network."""
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import backup, config, control, data, live, market_calendar as mc  # noqa: E402
from bot import poll, state as st, store as store_module, watch  # noqa: E402
from bot.broker import BrokerError  # noqa: E402

FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
CFG = dict(config.load(ROOT / "bot" / "config.example.json"), approval_required=False)  # stage 2 path
DAY = date(2026, 10, 19)


def ny(h, m, s=0):
    return mc.at_ny(DAY, time(h, m, s)).astimezone(timezone.utc)


class Clock:
    def __init__(self):
        self.now = ny(8, 0)

    def __call__(self):
        return self.now


class FakeBroker:
    def __init__(self):
        self.status = "new"
        self.legs = []
        self.positions_list = []
        self.submitted = []
        self.closed = []
        self.cancelled = []
        self.fail_account = False

    def account(self):
        if self.fail_account:
            raise BrokerError("unreachable")
        return {"equity_c": 500000, "cash_c": 500000, "buying_power_c": 500000,
                "trading_blocked": False}

    def positions(self):
        return list(self.positions_list)

    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        self.submitted.append((symbol, qty, limit_c, stop_c, target_c))
        return "b-1"

    def order(self, broker_id):
        filled = self.status == "filled"
        return {"id": broker_id, "status": self.status, "filled_qty": 6 if filled else 0,
                "filled_avg_c": 36594 if filled else None}

    def order_legs(self, broker_id):
        return self.legs

    def cancel(self, broker_id):
        self.cancelled.append(broker_id)

    def close_position(self, symbol):
        self.closed.append(symbol)


class Sender:
    def __init__(self):
        self.texts = []

    def __call__(self, text):
        self.texts.append(text)
        return True, "sent"

    def has(self, fragment):
        return any(fragment in t for t in self.texts)


class LiveDay(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = store_module.Store(self.tmp / "bot.db")
        self.states = st.StateManager(self.store)
        self.broker = FakeBroker()
        self.clock = Clock()
        self.sender = Sender()
        self.chart = data.load_file(FIXTURE, "TSLA")
        self.backups = []
        self.live = self.make_live()

    def make_live(self):
        return live.Live(CFG, self.store, self.states, self.broker, ["TSLA"],
                         send=self.sender, fetch=lambda sym: self.chart, clock=self.clock,
                         health_fn=lambda: [],
                         backup_fn=lambda now: self.backups.append(now))

    def at(self, t):
        self.clock.now = t
        return self.live.tick()

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_recorded_day_fill_target_flatten_report_backup(self):
        self.at(ny(8, 30, 5))
        self.assertTrue(self.sender.has("Bot ready"))
        self.at(ny(10, 35, 3))
        self.assertTrue(self.sender.has("Order sent: TSLA 6 sh"))
        self.assertEqual(self.broker.submitted[0][:2], ("TSLA", 6))
        self.broker.status = "filled"          # the broker fills the entry
        self.at(ny(10, 35, 20))
        self.assertTrue(self.sender.has("Filled TSLA 6 sh"))
        self.broker.legs = [{"id": "L1", "type": "limit", "status": "filled",
                             "filled_avg_c": 38804}]
        self.at(ny(10, 40, 5))
        self.assertTrue(self.sender.has("TARGET TSLA"))
        trades = self.store.list_trades()
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["exit_reason"], "target")
        self.assertGreater(trades[0]["pnl_cents"], 0)
        self.at(ny(11, 0, 5))
        self.assertTrue(self.sender.has("Hourly update, 11:00"))
        self.at(ny(15, 55, 5))
        self.assertTrue(self.sender.has("15:55 flatten: no open positions"))
        self.at(ny(16, 5, 5))
        self.assertTrue(self.sender.has("Daily report 2026-10-19"))
        self.at(ny(16, 10, 5))
        self.assertEqual(len(self.backups), 1)

    def test_one_entry_per_day_across_ticks(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.at(ny(10, 40, 3))
        self.at(ny(11, 0, 3))
        self.assertEqual(len(self.broker.submitted), 1)

    def test_restart_does_not_enter_twice(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        restarted = self.make_live()
        self.live = restarted
        self.sender.texts.clear()
        self.at(ny(10, 40, 3))
        self.assertEqual(len(self.broker.submitted), 1)
        self.assertFalse(self.sender.has("Order sent"))

    def test_reconcile_mismatch_halts_and_says_so(self):
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.at(ny(10, 35, 20))
        self.broker.status = "filled"
        self.at(ny(10, 40, 5))                 # filled, but the broker reports no position
        self.assertTrue(self.sender.has("HALT: reconciliation mismatch"))
        self.assertTrue(self.store.open_halts(kind="manual"))

    def test_broker_down_at_open_means_no_trading_that_day(self):
        self.broker.fail_account = True
        self.at(ny(8, 30, 5))
        self.assertTrue(self.sender.has("NOT READY"))
        self.at(ny(10, 35, 3))
        self.assertEqual(self.broker.submitted, [])

    def test_failed_job_alerts_once_and_is_not_marked_done(self):
        boom = {"n": 0}

        def bad_fetch(sym):
            boom["n"] += 1
            raise data.DataError("no data")

        self.live.fetch = bad_fetch
        self.at(ny(8, 30, 5))
        self.at(ny(10, 35, 3))
        self.at(ny(10, 40, 3))
        self.assertEqual(self.broker.submitted, [])
        self.assertTrue(self.sender.has("Data problem for TSLA"))

    def test_closed_day_does_nothing(self):
        christmas = mc.at_ny(date(2026, 12, 25), time(10, 0)).astimezone(timezone.utc)
        self.clock.now = christmas
        self.assertEqual(self.live.tick(), [])


class Polling(unittest.TestCase):
    def setUp(self):
        self.store = store_module.Store(":memory:")
        self.states = st.StateManager(self.store)
        self.sid = self.states.open_day("2026-10-19", "paper", ny(10, 0))
        self.ctl = control.Controller(self.store, self.states, FakeBroker(), "424242",
                                      self.sid, CFG, lambda: ny(10, 0))
        self.sent = []

    def tearDown(self):
        self.store.close()

    def send(self, text, token, chat_id):
        self.sent.append((text, chat_id))
        return True, "sent"

    def updates(self, *items):
        def get(url):
            return {"ok": True, "result": list(items)}
        return get

    def upd(self, uid, text, chat):
        return {"update_id": uid, "message": {"text": text, "chat": {"id": chat}}}

    def test_allowed_chat_gets_a_reply_and_offset_moves_on(self):
        p = poll.Poller("T", self.ctl, self.send, get=self.updates(self.upd(7, "/status", 424242)))
        replies = p.poll("424242")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Status", self.sent[0][0])
        self.assertEqual(p.offset, 8)
        self.assertTrue(replies)

    def test_other_chat_is_ignored_without_reply(self):
        p = poll.Poller("T", self.ctl, self.send, get=self.updates(self.upd(1, "/stop", 999)))
        p.poll("424242")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.states.active_halts(self.sid), [])

    def test_no_token_means_no_polling(self):
        p = poll.Poller("", self.ctl, self.send, get=self.updates())
        self.assertEqual(p.poll("424242"), [])

    def test_polling_failure_returns_without_token_in_text(self):
        def down(url):
            raise RuntimeError("telegram unreachable while polling")
        token = "1234567890:" + "C" * 35
        out = poll.Poller(token, self.ctl, self.send, get=down).poll("424242")
        self.assertTrue(out[0].startswith("poll skipped"))
        self.assertNotIn(token, out[0])


class Watchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.hb = self.tmp / "heartbeat.json"
        self.marker = self.tmp / "incident.txt"
        self.sent = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def send(self, text):
        self.sent.append(text)
        return True, "sent"

    def test_stale_heartbeat_alerts_once_then_recovers(self):
        watch.write_heartbeat(self.hb, ny(10, 0))
        stale_now = ny(10, 30)
        self.assertIsNotNone(watch.run_once(self.hb, self.marker, stale_now, [], self.send))
        self.assertIsNone(watch.run_once(self.hb, self.marker, stale_now + timedelta(minutes=5),
                                         [], self.send))
        watch.write_heartbeat(self.hb, stale_now + timedelta(minutes=5))
        recovered = watch.run_once(self.hb, self.marker, stale_now + timedelta(minutes=5), [],
                                   self.send)
        self.assertIn("Recovered", recovered)
        self.assertEqual(len(self.sent), 2)

    def test_no_alert_when_market_is_closed(self):
        watch.write_heartbeat(self.hb, ny(10, 0))
        closed = mc.at_ny(date(2026, 10, 19), time(20, 0)).astimezone(timezone.utc)
        self.assertEqual(watch.problems(self.hb, closed), [])

    def test_missing_heartbeat_alerts(self):
        self.assertTrue(watch.problems(self.hb, ny(10, 0)))

    def test_database_problem_is_passed_through(self):
        watch.write_heartbeat(self.hb, ny(10, 0))
        found = watch.problems(self.hb, ny(10, 1), ["database failed its integrity check"])
        self.assertTrue(any("database" in f for f in found))


class Backups(unittest.TestCase):
    def test_prune_removes_only_backups_older_than_thirty_days(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            old = tmp / "bot-20260801-090000.db"
            new = tmp / "bot-20261010-090000.db"
            other = tmp / "notes.txt"
            for f in (old, new, other):
                f.write_text("x")
            (tmp / (old.name + ".sha256")).write_text("h")
            removed = backup.prune(tmp, datetime(2026, 10, 19, tzinfo=timezone.utc))
            self.assertEqual(removed, [old.name])
            self.assertFalse(old.exists())
            self.assertFalse((tmp / (old.name + ".sha256")).exists())
            self.assertTrue(new.exists() and other.exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
