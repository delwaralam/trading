"""Tests for bot/notify.py (T16) and bot/control.py (T17). Fake transports, in-memory store."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import control, notify, state as st, store as store_module  # noqa: E402

NOW = datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc)      # 11:00 New York
TOKEN = "1234567890:" + "A" * 35                               # fake, built at runtime
CHAT = "424242"
CFG = {"mode": "paper"}


class Sender:
    def __init__(self, status=200, fail=False):
        self.status = status
        self.fail = fail
        self.calls = []

    def __call__(self, url, body):
        self.calls.append((url, body))
        if self.fail:
            raise RuntimeError("telegram unreachable (URLError)")
        return self.status


class Notify(unittest.TestCase):
    def test_unconfigured_sends_nothing(self):
        s = Sender()
        ok, msg = notify.send("hi", "", "", transport=s)
        self.assertFalse(ok)
        self.assertIn("not configured", msg)
        self.assertEqual(s.calls, [])

    def test_success_posts_once_with_chat_id(self):
        s = Sender(200)
        ok, _ = notify.send("hello", TOKEN, CHAT, transport=s)
        self.assertTrue(ok)
        self.assertEqual(len(s.calls), 1)
        self.assertEqual(s.calls[0][1], {"chat_id": CHAT, "text": "hello"})

    def test_secret_in_text_is_redacted_before_sending(self):
        s = Sender(200)
        notify.send("leak " + TOKEN, TOKEN, CHAT, transport=s)
        self.assertNotIn(TOKEN, s.calls[0][1]["text"])

    def test_refused_reply_never_echoes_token(self):
        ok, msg = notify.send("x", TOKEN, CHAT, transport=Sender(401))
        self.assertFalse(ok)
        self.assertIn("HTTP 401", msg)
        self.assertNotIn(TOKEN, msg)

    def test_network_failure_never_echoes_token(self):
        ok, msg = notify.send("x", TOKEN, CHAT, transport=Sender(fail=True))
        self.assertFalse(ok)
        self.assertNotIn(TOKEN, msg)

    def test_long_text_is_cut_to_limit(self):
        s = Sender(200)
        notify.send("a" * 9000, TOKEN, CHAT, transport=s)
        self.assertLessEqual(len(s.calls[0][1]["text"]), notify.MAX_CHARS)

    def test_message_builders(self):
        text = notify.hourly_update("11:00", 500000, [("TSLA", 6)], 1, 0, 15000, [])
        self.assertIn("Open: TSLA 6 sh", text)
        self.assertIn("Halts: none", text)
        self.assertIn("BLOCKED TSLA", notify.block_message("TSLA", "reward_risk", "below 2.5"))


class Base(unittest.TestCase):
    def setUp(self):
        self.store = store_module.Store(":memory:")
        self.states = st.StateManager(self.store)
        self.sid = self.states.open_day("2026-10-19", "paper", NOW)
        self.broker = FakeBroker()
        self.ctl = control.Controller(self.store, self.states, self.broker, CHAT, self.sid,
                                      CFG, clock=lambda: NOW)

    def tearDown(self):
        self.store.close()

    def open_position(self, ticker="TSLA", qty=6):
        cid = self.states.add_candidate(self.sid, ticker)
        self.states.move(cid, st.ARMED, range_high=362.18, range_low=354.47)
        self.store.add_order(f"bot-{cid}", cid, "buy", qty, 36594, 35832, 38804, "SUBMITTED", NOW)
        self.store.set_broker_id(f"bot-{cid}", f"b-{cid}")
        self.store.set_order_status(f"bot-{cid}", "FILLED")
        self.store.add_fill(f"bot-{cid}", NOW, 36580, qty)
        self.states.move(cid, st.SIGNAL)
        self.states.move(cid, st.RISK_CHECK)
        self.states.move(cid, st.SUBMITTED)
        self.states.move(cid, st.OPEN_POSITION)
        return cid


class FakeBroker:
    def __init__(self, fail_cancel=False):
        self.cancelled = []
        self.closed = []
        self.fail_cancel = fail_cancel

    def cancel(self, broker_id):
        if self.fail_cancel:
            raise RuntimeError("boom")
        self.cancelled.append(broker_id)

    def close_position(self, symbol):
        self.closed.append(symbol)


class Auth(Base):
    def test_other_chat_gets_no_reply(self):
        self.assertIsNone(self.ctl.handle("/status", "999"))
        self.assertIsNone(self.ctl.handle("/stop", "999"))
        self.assertEqual(self.states.active_halts(self.sid), [])

    def test_unconfigured_chat_id_gets_no_reply(self):
        c = control.Controller(self.store, self.states, self.broker, "", self.sid, CFG, lambda: NOW)
        self.assertIsNone(c.handle("/status", ""))

    def test_unknown_command_refused(self):
        self.assertIn("Unknown command", self.ctl.handle("/buy TSLA", CHAT))

    def test_commands_are_case_insensitive_and_accept_bot_suffix(self):
        self.assertIn("Commands:", self.ctl.handle("/HELP@my_bot", CHAT))


class Commands(Base):
    def test_status_lists_open_positions_and_halts(self):
        self.open_position("TSLA", 6)
        text = self.ctl.handle("/status", CHAT)
        self.assertIn("Open: TSLA 6 sh", text)
        self.assertIn("Halts: none", text)

    def test_stop_sets_kill_switch_and_cancels_unfilled_entries(self):
        cid = self.states.add_candidate(self.sid, "AAPL")
        self.states.move(cid, st.ARMED, range_high=10.0, range_low=9.0)
        self.states.move(cid, st.SIGNAL)
        self.states.move(cid, st.RISK_CHECK)
        self.states.move(cid, st.SUBMITTED)
        self.store.add_order("bot-aapl", cid, "buy", 1, 1000, 900, 1300, "SUBMITTED", NOW)
        self.store.set_broker_id("bot-aapl", "b-aapl")
        reply = self.ctl.handle("/stop", CHAT)
        self.assertIn("Kill switch ON", reply)
        self.assertEqual(self.broker.cancelled, ["b-aapl"])
        self.assertEqual(self.states.state_of(cid), st.EXPIRED)
        self.assertTrue(any(h["kind"] == "manual" for h in self.states.active_halts(self.sid)))

    def test_stop_reports_cancel_failure_without_raising(self):
        self.broker.fail_cancel = True
        cid = self.states.add_candidate(self.sid, "AAPL")
        self.states.move(cid, st.ARMED, range_high=10.0, range_low=9.0)
        self.states.move(cid, st.SIGNAL)
        self.states.move(cid, st.RISK_CHECK)
        self.states.move(cid, st.SUBMITTED)
        self.store.add_order("bot-aapl", cid, "buy", 1, 1000, 900, 1300, "SUBMITTED", NOW)
        self.store.set_broker_id("bot-aapl", "b-aapl")
        reply = self.ctl.handle("/stop", CHAT)
        self.assertIn("cancel failed", reply)

    def test_start_clears_only_the_kill_switch(self):
        self.ctl.handle("/stop", CHAT)
        self.states.set_halt(self.sid, "daily loss limit reached", NOW, kind="auto")
        reply = self.ctl.handle("/start", CHAT)
        self.assertIn("Kill switch OFF", reply)
        remaining = [h["reason"] for h in self.states.active_halts(self.sid)]
        self.assertEqual(remaining, ["daily loss limit reached"])

    def test_start_does_not_clear_a_reconciliation_halt(self):
        self.states.set_halt(self.sid, "reconciliation mismatch: bot and broker disagree", NOW,
                             kind="manual")
        reply = self.ctl.handle("/start", CHAT)
        self.assertIn("not cleared", reply)
        self.assertEqual(len(self.states.active_halts(self.sid)), 1)

    def test_flatten_closes_each_open_position(self):
        self.open_position("TSLA", 6)
        self.open_position("NVDA", 2)
        reply = self.ctl.handle("/flatten", CHAT)
        self.assertEqual(sorted(self.broker.closed), ["NVDA", "TSLA"])
        self.assertIn("TSLA 6 sh", reply)

    def test_flatten_with_nothing_open(self):
        self.assertIn("no open positions", self.ctl.handle("/flatten", CHAT))
        self.assertEqual(self.broker.closed, [])

    def test_today_lists_events(self):
        self.store.add_event(self.sid, NOW, "SIGNAL", {"entry_c": 36575})
        reply = self.ctl.handle("/today", CHAT)
        self.assertIn("SIGNAL", reply)
        self.assertIn("entry_c", reply)


if __name__ == "__main__":
    unittest.main()
