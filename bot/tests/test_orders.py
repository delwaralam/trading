"""Tests for bot/orders.py (T13) and bot/reconcile.py (T14). Fake broker, in-memory store."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import orders, reconcile, risk, state as st, store as store_module  # noqa: E402
from bot.broker import BrokerError  # noqa: E402
from bot.strategy import Plan  # noqa: E402

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)        # 10:00 New York
DAY = "2026-12-16"
LIMITS = {"max_trades_per_day": 3, "max_consecutive_losses": 2, "max_daily_loss_usd": 150.0}
PLAN = Plan(symbol="TSLA", entry_c=36575, limit_c=36594, stop_c=35832, target_c=38804,
            risk_c=743, target_r=3.0, widened_stop=False,
            trigger_bar=NOW, flat_by=NOW)
PASS = risk.Verdict(True, "PASS")


class FakeBroker:
    def __init__(self, fail=False, status="new"):
        self.calls = []
        self.fail = fail
        self.status = status
        self.seen_status_at_submit = None
        self.store = None

    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        if self.store is not None:
            self.seen_status_at_submit = self.store.get_order(client_order_id)["status"]
        self.calls.append((client_order_id, symbol, qty, limit_c, stop_c, target_c))
        if self.fail:
            raise BrokerError("POST /v2/orders -> HTTP 422: insufficient buying power")
        return "broker-123"

    def order(self, broker_id):
        filled = 6 if self.status == "filled" else getattr(self, "partial", 0)
        return {"id": broker_id, "status": self.status, "filled_qty": filled,
                "filled_avg_c": 36580 if filled else None}


class Base(unittest.TestCase):
    def setUp(self):
        self.store = store_module.Store(":memory:")
        self.states = st.StateManager(self.store)
        self.sid = self.states.open_day(DAY, "paper", NOW)
        self.cid = self.states.add_candidate(self.sid, "TSLA")
        self.states.move(self.cid, st.ARMED, range_high=362.18, range_low=354.47)
        self.broker = FakeBroker()
        self.broker.store = self.store

    def tearDown(self):
        self.store.close()

    def submit(self, check=lambda: PASS, cid=None):
        return orders.submit_entry(self.store, self.states, self.broker, session_id=self.sid,
                                   candidate_id=cid or self.cid, ticker="TSLA", plan=PLAN,
                                   shares=6, check=check, limits=LIMITS, now=NOW)


class SubmitEntry(Base):
    def test_happy_path_sends_one_bracket_order(self):
        out = self.submit()
        self.assertEqual(out.status, "submitted")
        self.assertEqual(len(self.broker.calls), 1)
        cid, sym, qty, limit_c, stop_c, target_c = self.broker.calls[0]
        self.assertEqual((sym, qty, limit_c, stop_c, target_c), ("TSLA", 6, 36594, 35832, 38804))
        order = self.store.get_order(cid)
        self.assertEqual((order["status"], order["broker_id"]), ("SUBMITTED", "broker-123"))
        self.assertEqual(self.states.state_of(self.cid), st.SUBMITTED)

    def test_order_saved_as_sending_before_broker_call(self):
        self.submit()
        self.assertEqual(self.broker.seen_status_at_submit, "SENDING")

    def test_risk_block_never_calls_broker(self):
        out = self.submit(check=lambda: risk.Verdict(False, "reward:risk below 2.5", "reward_risk"))
        self.assertEqual(out.status, "blocked")
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(self.states.state_of(self.cid), st.BLOCKED)
        self.assertEqual(self.store.get_candidate(self.cid)["skip_reason"], "reward:risk below 2.5")

    def test_halted_session_refuses_without_moving_candidate(self):
        self.states.set_halt(self.sid, "daily loss limit reached", NOW, kind="auto")
        out = self.submit()
        self.assertEqual(out.status, "refused")
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(self.states.state_of(self.cid), st.ARMED)

    def test_second_entry_for_same_candidate_refused(self):
        self.submit()
        self.states.move(self.cid, st.OPEN_POSITION)
        self.states.move(self.cid, st.CLOSED)
        out = self.submit()
        self.assertEqual(out.status, "refused")
        self.assertEqual(len(self.broker.calls), 1)

    def test_broker_error_rejects_and_halts_entries(self):
        self.broker.fail = True
        out = self.submit()
        self.assertEqual(out.status, "rejected")
        self.assertIn("insufficient buying power", out.reason)
        self.assertEqual(self.states.state_of(self.cid), st.REJECTED)
        halts = self.store.open_halts(session_id=self.sid, kind="auto")
        self.assertEqual([h["reason"] for h in halts], [orders.REASON_BROKER])
        # a second candidate cannot enter while that halt is open
        other = self.states.add_candidate(self.sid, "AAPL")
        self.states.move(other, st.ARMED, range_high=10.0, range_low=9.0)
        self.assertEqual(self.submit(cid=other).status, "refused")

    def test_naive_time_refused(self):
        with self.assertRaises(ValueError):
            orders.submit_entry(self.store, self.states, self.broker, session_id=self.sid,
                                candidate_id=self.cid, ticker="TSLA", plan=PLAN, shares=6,
                                check=lambda: PASS, limits=LIMITS,
                                now=datetime(2026, 12, 16, 10, 0))


class RefreshOrder(Base):
    def setUp(self):
        super().setUp()
        self.submit()

    def test_filled_moves_candidate_to_open_position(self):
        self.broker.status = "filled"
        cid = orders.client_order_id(self.sid, self.cid)
        self.assertEqual(orders.refresh_order(self.store, self.states, self.broker, cid, NOW), "FILLED")
        self.assertEqual(self.states.state_of(self.cid), st.OPEN_POSITION)
        self.assertEqual(len(self.store.fills_for(cid)), 1)

    def test_canceled_expires_the_candidate(self):
        self.broker.status = "canceled"
        cid = orders.client_order_id(self.sid, self.cid)
        self.assertEqual(orders.refresh_order(self.store, self.states, self.broker, cid, NOW), "CANCELED")
        self.assertEqual(self.states.state_of(self.cid), st.EXPIRED)

    def test_filled_is_not_recorded_twice(self):
        self.broker.status = "filled"
        cid = orders.client_order_id(self.sid, self.cid)
        orders.refresh_order(self.store, self.states, self.broker, cid, NOW)
        orders.refresh_order(self.store, self.states, self.broker, cid, NOW)
        self.assertEqual(len(self.store.fills_for(cid)), 1)


class Reconcile(Base):
    def open_position(self, qty=6):
        cid = orders.client_order_id(self.sid, self.cid)
        self.submit()
        self.store.set_order_status(cid, "FILLED")
        self.store.add_fill(cid, NOW, 36580, qty)
        self.states.move(self.cid, st.OPEN_POSITION)

    def test_matching_positions_pass(self):
        self.open_position(6)
        rep = reconcile.reconcile(self.store, self.states, self.sid,
                                  [{"symbol": "TSLA", "qty": 6}], NOW)
        self.assertTrue(rep.ok)
        self.assertEqual(self.states.active_halts(self.sid), [])

    def test_quantity_mismatch_sets_manual_halt(self):
        self.open_position(6)
        rep = reconcile.reconcile(self.store, self.states, self.sid,
                                  [{"symbol": "TSLA", "qty": 4}], NOW)
        self.assertFalse(rep.ok)
        self.assertIn("TSLA", rep.mismatches[0])
        halts = self.store.open_halts(kind="manual")
        self.assertEqual(halts[0]["reason"], reconcile.REASON_RECON)

    def test_unexpected_broker_position_is_a_mismatch(self):
        rep = reconcile.reconcile(self.store, self.states, self.sid,
                                  [{"symbol": "NVDA", "qty": 2}], NOW)
        self.assertFalse(rep.ok)
        self.assertIn("NVDA", rep.mismatches[0])

    def test_order_left_sending_after_crash_is_a_mismatch(self):
        self.store.add_order("bot-x", self.cid, "buy", 1, 100, 90, 130, "SENDING", NOW)
        rep = reconcile.reconcile(self.store, self.states, self.sid, [], NOW)
        self.assertFalse(rep.ok)
        self.assertIn("SENDING", rep.mismatches[0])

    def test_manual_halt_is_not_cleared_by_a_new_day_or_a_clean_check(self):
        self.open_position(6)
        reconcile.reconcile(self.store, self.states, self.sid, [], NOW)
        rep = reconcile.reconcile(self.store, self.states, self.sid, [{"symbol": "TSLA", "qty": 6}], NOW)
        self.assertTrue(rep.ok)
        self.assertTrue(self.store.open_halts(kind="manual"),
                        "a clean check must not clear a manual halt")


if __name__ == "__main__":
    unittest.main()
