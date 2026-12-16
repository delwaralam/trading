"""Tests for bot/state.py (T4). Offline, standard library only."""
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import state as st, store as store_module  # noqa: E402

NOW = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)      # 09:30 New York
LIMITS = {"max_trades_per_day": 3, "max_consecutive_losses": 2, "max_daily_loss_usd": 150.0}
DAY = "2026-12-16"


class Base(unittest.TestCase):
    def setUp(self):
        self.store = store_module.Store(":memory:")
        self.mgr = st.StateManager(self.store)
        self.sid = self.mgr.open_day(DAY, "paper", NOW)

    def tearDown(self):
        self.store.close()

    def armed(self, ticker="TSLA"):
        cid = self.mgr.add_candidate(self.sid, ticker)
        self.mgr.move(cid, st.ARMED, range_high=369.83, range_low=365.14)
        return cid

    def order(self, cid, order_id):
        self.store.add_order(order_id, cid, "buy", 8, 36983, 36514, 37400, "SUBMITTED", NOW)

    def loss(self, cid, pnl_dollars):
        entry = 36000
        exit_ = entry + int(round(pnl_dollars * 100)) // 8   # qty 8 keeps the arithmetic simple
        self.store.add_trade(cid, entry, exit_, 8, "stop" if pnl_dollars < 0 else "target", NOW)


class Transitions(Base):
    def test_full_winning_path(self):
        cid = self.mgr.add_candidate(self.sid, "TSLA")
        for to in (st.ARMED, st.SIGNAL, st.RISK_CHECK, st.SUBMITTED, st.OPEN_POSITION, st.CLOSED):
            self.mgr.move(cid, to)
        self.assertEqual(self.mgr.state_of(cid), st.CLOSED)

    def test_approval_path(self):
        cid = self.armed()
        for to in (st.SIGNAL, st.RISK_CHECK, st.AWAIT_APPROVAL, st.SUBMITTED):
            self.mgr.move(cid, to)
        self.assertEqual(self.mgr.state_of(cid), st.SUBMITTED)

    def test_skipped_from_watching(self):
        cid = self.mgr.add_candidate(self.sid, "XYZ")
        self.mgr.move(cid, st.SKIPPED, skip_reason="range wider than 3%")
        c = self.store.get_candidate(cid)
        self.assertEqual((c["state"], c["skip_reason"]), (st.SKIPPED, "range wider than 3%"))

    def test_skipping_ahead_is_refused(self):
        cid = self.mgr.add_candidate(self.sid, "TSLA")
        with self.assertRaises(st.StateError):
            self.mgr.move(cid, st.SUBMITTED)

    def test_going_backwards_is_refused(self):
        cid = self.armed()
        self.mgr.move(cid, st.SIGNAL)
        with self.assertRaises(st.StateError):
            self.mgr.move(cid, st.ARMED)

    def test_terminal_states_have_no_exit(self):
        for terminal in (st.SKIPPED, st.BLOCKED, st.REJECTED, st.CLOSED, st.EXPIRED):
            self.assertEqual(st.ALLOWED[terminal], set(), terminal)

    def test_every_state_is_defined(self):
        self.assertEqual(st.STATES, set(st.ALLOWED))
        for targets in st.ALLOWED.values():
            self.assertTrue(targets <= st.STATES)

    def test_unknown_state_refused(self):
        cid = self.mgr.add_candidate(self.sid, "TSLA")
        with self.assertRaises(st.StateError):
            self.mgr.move(cid, "PANIC")

    def test_range_stored_as_cents(self):
        cid = self.armed()
        c = self.store.get_candidate(cid)
        self.assertEqual((c["range_high_cents"], c["range_low_cents"]), (36983, 36514))
        self.assertIsInstance(c["range_high_cents"], int)

    def test_candidate_added_once_per_day(self):
        a = self.mgr.add_candidate(self.sid, "tsla")
        b = self.mgr.add_candidate(self.sid, "TSLA")
        self.assertEqual(a, b)


class CrashSafety(Base):
    def test_failure_mid_transition_leaves_state_unchanged(self):
        cid = self.armed()
        real = self.store.set_candidate_state

        def write_then_crash(*args, **kwargs):
            real(*args, **kwargs)                 # the write happens...
            raise RuntimeError("power cut")       # ...then the process dies

        self.store.set_candidate_state = write_then_crash
        with self.assertRaises(RuntimeError):
            self.mgr.move(cid, st.SIGNAL)
        self.store.set_candidate_state = real
        self.assertEqual(self.mgr.state_of(cid), st.ARMED)

    def test_failed_transaction_does_not_leave_it_open(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                raise RuntimeError("boom")
        self.assertFalse(self.store.conn.in_transaction)
        # the connection still works
        self.assertIsNotNone(self.store.get_session(DAY))


class OneTradePerCandidate(Base):
    def test_candidate_with_an_order_cannot_enter_again(self):
        cid = self.armed()
        self.mgr.move(cid, st.SIGNAL)
        self.order(cid, "o1")
        self.mgr.move(cid, st.RISK_CHECK)
        self.mgr.move(cid, st.SUBMITTED)
        self.mgr.move(cid, st.EXPIRED)               # order cancelled unfilled
        ok, reason = self.mgr.can_enter(self.sid, cid, LIMITS)
        self.assertFalse(ok)
        self.assertIn("already", reason)

    def test_only_armed_candidates_can_enter(self):
        cid = self.mgr.add_candidate(self.sid, "TSLA")
        ok, reason = self.mgr.can_enter(self.sid, cid, LIMITS)
        self.assertFalse(ok)
        self.assertIn("WATCHING", reason)

    def test_daily_trade_limit(self):
        limits = dict(LIMITS, max_trades_per_day=1)
        first = self.armed("TSLA")
        second = self.armed("AAPL")
        self.order(first, "o1")
        ok, reason = self.mgr.can_enter(self.sid, second, limits)
        self.assertFalse(ok)
        self.assertIn("daily trade limit", reason)

    def test_rejected_orders_still_count_toward_the_limit(self):
        limits = dict(LIMITS, max_trades_per_day=1)
        first = self.armed("TSLA")
        self.order(first, "o1")
        self.store.set_order_status("o1", "REJECTED")
        self.assertEqual(self.mgr.trades_today(self.sid), 1)
        second = self.armed("AAPL")
        self.assertFalse(self.mgr.can_enter(self.sid, second, limits)[0])


class Counters(Base):
    def test_consecutive_losses_count_from_the_end(self):
        c1, c2, c3 = self.armed("A"), self.armed("B"), self.armed("C")
        self.loss(c1, -20)
        self.loss(c2, 30)
        self.loss(c3, -10)
        self.assertEqual(self.mgr.consecutive_losses(self.sid), 1)

    def test_realized_loss_sums_only_losing_trades(self):
        c1, c2 = self.armed("A"), self.armed("B")
        self.loss(c1, -40)
        self.loss(c2, 25)
        self.assertEqual(self.mgr.realized_loss_cents(self.sid), 4000)


class AutoHalts(Base):
    def test_two_losses_in_a_row_halt_the_day(self):
        c1, c2, c3 = self.armed("A"), self.armed("B"), self.armed("C")
        self.loss(c1, -20)
        self.assertEqual(self.mgr.check_auto_halts(self.sid, LIMITS, NOW), [])
        self.loss(c2, -20)
        new = self.mgr.check_auto_halts(self.sid, LIMITS, NOW)
        self.assertEqual(new, [st.REASON_CONSECUTIVE])
        ok, reason = self.mgr.can_enter(self.sid, c3, LIMITS)
        self.assertFalse(ok)
        self.assertIn("halted", reason)

    def test_a_win_between_losses_resets_the_streak(self):
        c1, c2, c3 = self.armed("A"), self.armed("B"), self.armed("C")
        self.loss(c1, -20)
        self.loss(c2, 60)
        self.loss(c3, -20)
        self.assertEqual(self.mgr.check_auto_halts(self.sid, LIMITS, NOW), [])

    def test_daily_loss_limit_halts(self):
        cs = [self.armed(t) for t in ("A", "B", "C")]
        self.loss(cs[0], -100)
        self.loss(cs[1], -50)          # total $150 reaches the $150 limit
        new = self.mgr.check_auto_halts(self.sid, LIMITS, NOW)
        self.assertIn(st.REASON_DAILY_LOSS, new)

    def test_halt_is_set_once(self):
        c1, c2 = self.armed("A"), self.armed("B")
        self.loss(c1, -20)
        self.loss(c2, -20)
        self.mgr.check_auto_halts(self.sid, LIMITS, NOW)
        self.assertEqual(self.mgr.check_auto_halts(self.sid, LIMITS, NOW), [])
        self.assertEqual(len(self.store.open_halts(session_id=self.sid, kind="auto")), 1)


class ManualHalts(Base):
    def test_manual_halt_blocks_entries(self):
        cid = self.armed()
        self.mgr.set_halt(self.sid, "kill switch: /stop", NOW, kind="manual")
        ok, reason = self.mgr.can_enter(self.sid, cid, LIMITS)
        self.assertFalse(ok)
        self.assertIn("kill switch", reason)

    def test_system_cannot_clear_a_manual_halt(self):
        h = self.mgr.set_halt(self.sid, "kill switch", NOW, kind="manual")
        for actor in ("bot", "system", "", "  Scheduler "):
            with self.assertRaises(st.StateError, msg=actor):
                self.mgr.clear_manual_halt(h, NOW, actor)
        self.assertEqual(len(self.mgr.active_halts(self.sid)), 1)

    def test_person_clears_a_manual_halt(self):
        h = self.mgr.set_halt(self.sid, "kill switch", NOW, kind="manual")
        self.mgr.clear_manual_halt(h, NOW + timedelta(minutes=5), "telegram:owner")
        self.assertEqual(self.mgr.active_halts(self.sid), [])

    def test_automatic_halt_is_not_cleared_by_hand(self):
        h = self.mgr.set_halt(self.sid, "two losses", NOW, kind="auto")
        with self.assertRaises(st.StateError):
            self.mgr.clear_manual_halt(h, NOW, "telegram:owner")


class RestartAndNewDay(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_state_survives_restart(self):
        s1 = store_module.Store(self.db)
        m1 = st.StateManager(s1)
        sid = m1.open_day(DAY, "paper", NOW)
        cid = m1.add_candidate(sid, "TSLA")
        m1.move(cid, st.ARMED, range_high=369.83, range_low=365.14)
        m1.set_halt(sid, "kill switch", NOW, kind="manual")
        s1.close()                                       # process stops

        s2 = store_module.Store(self.db)                 # process starts again
        m2 = st.StateManager(s2)
        self.assertEqual(m2.open_day(DAY, "paper", NOW), sid)     # same session, not a new one
        self.assertEqual(m2.state_of(cid), st.ARMED)
        self.assertEqual([h["reason"] for h in m2.active_halts(sid)], ["kill switch"])
        s2.close()

    def test_new_day_clears_auto_halts_but_not_manual(self):
        s = store_module.Store(":memory:")
        m = st.StateManager(s)
        day1 = m.open_day("2026-12-16", "paper", NOW)
        m.set_halt(day1, "two losses", NOW, kind="auto")
        m.set_halt(day1, "kill switch", NOW, kind="manual")

        day2 = m.open_day("2026-12-17", "paper", NOW + timedelta(days=1))
        self.assertNotEqual(day1, day2)
        reasons = [h["reason"] for h in m.active_halts(day2)]
        self.assertEqual(reasons, ["kill switch"])
        s.close()

    def test_new_day_resets_counters(self):
        s = store_module.Store(":memory:")
        m = st.StateManager(s)
        day1 = m.open_day("2026-12-16", "paper", NOW)
        cid = m.add_candidate(day1, "TSLA")
        s.add_trade(cid, 36000, 35000, 8, "stop", NOW)
        self.assertEqual(m.consecutive_losses(day1), 1)
        day2 = m.open_day("2026-12-17", "paper", NOW + timedelta(days=1))
        self.assertEqual(m.consecutive_losses(day2), 0)
        self.assertEqual(m.realized_loss_cents(day2), 0)
        self.assertEqual(m.trades_today(day2), 0)
        s.close()

    def test_migration_002_applied(self):
        s = store_module.Store(":memory:")
        self.assertEqual(s.schema_version(), 3)
        s.close()


if __name__ == "__main__":
    unittest.main()
