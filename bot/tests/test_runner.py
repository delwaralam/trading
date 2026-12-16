"""Tests for bot/runner.py (T15): replay one recorded day through the live code path."""
import copy
import json
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import config, data, runner, state as st, store as store_module  # noqa: E402

FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
CFG = config.load(ROOT / "bot" / "config.example.json")
DAY = date(2026, 10, 19)


class FakeBroker:
    def __init__(self):
        self.calls = []

    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        self.calls.append((symbol, qty, limit_c, stop_c, target_c))
        return "broker-1"


def run(chart, cfg=CFG):
    s = store_module.Store(":memory:")
    states = st.StateManager(s)
    broker = FakeBroker()
    try:
        summary = runner.replay_day(chart, cfg, s, states, broker, DAY)
        return summary, broker, s, states
    except Exception:
        s.close()
        raise


def recorded():
    return data.load_file(FIXTURE, "TSLA")


class RecordedDay(unittest.TestCase):
    def setUp(self):
        self.summary, self.broker, self.store, self.states = run(recorded())

    def tearDown(self):
        self.store.close()

    def test_one_trade_at_the_1030_breakout(self):
        self.assertEqual(len(self.summary["trades"]), 1)
        self.assertEqual(self.broker.calls[0][:5], ("TSLA", 6, 36594, 35832, 38804))

    def test_entry_is_limit_plus_slippage(self):
        # limit 365.94 + 0.05% (18 cents) = 366.12 paid per share
        trade = self.summary["trades"][0]
        self.assertEqual(trade["entry_c"], 36594 + 18)

    def test_r_multiple_is_measured_from_the_fill(self):
        # costed entry 366.12, stop 358.32: risk 7.80. Costed exit 366.50: gain 0.38, so R = 0.0487
        trade = self.summary["trades"][0]
        self.assertAlmostEqual(trade["r"], round(38 / 780, 4))
        # P&L on the same costed prices: 0.38 x 6 shares
        self.assertEqual(trade["pnl_c"], 38 * 6)

    def test_commission_reduces_pnl_on_both_sides(self):
        cfg = dict(CFG, commission_per_share_usd=0.01)     # 1 cent per share each side
        summary, _, s, _ = run(recorded(), cfg)
        s.close()
        self.assertEqual(summary["trades"][0]["pnl_c"], (38 - 2) * 6)

    def test_fixture_ends_before_close_so_position_is_open_at_last_bar(self):
        trade = self.summary["trades"][0]
        self.assertEqual(trade["reason"], "open")
        self.assertEqual(trade["exit_c"], 36668 - 18)   # 10:45 bar close 366.68, less 0.05% slippage

    def test_candidate_closed_and_one_trade_recorded(self):
        c = self.store.get_candidates(1)
        self.assertEqual(c[0]["state"], st.CLOSED)
        self.assertEqual(len(self.store.list_trades()), 1)

    def test_events_are_in_order(self):
        names = [e["event"] for e in self.summary["events"]]
        self.assertEqual(names[:3], ["SIGNAL", "RISK_CHECK", "SUBMIT"])
        self.assertEqual(names[-1], "FLATTEN")

    def test_replay_is_deterministic(self):
        again, _, s2, _ = run(recorded())
        s2.close()
        strip = lambda evs: [(e["event"], json.loads(e["payload"]) if e["payload"] else None)
                             for e in evs]
        self.assertEqual(strip(self.summary["events"]), strip(again["events"]))

    def test_no_future_bars_used(self):
        # The 10:30 bar completes at 10:35 New York (14:35 UTC). The signal is decided at that
        # moment, from that bar's close (365.75), never from a later bar.
        signal = self.summary["events"][0]
        self.assertEqual(signal["time_utc"][11:16], "14:35")
        self.assertEqual(json.loads(signal["payload"])["entry_c"], 36575)


class OtherDays(unittest.TestCase):
    def test_wide_opening_range_skips_the_day_without_a_trade(self):
        raw = json.loads(FIXTURE.read_text())
        q = raw["chart"]["result"][0]["indicators"]["quote"][0]
        q["high"][0] = 400.00        # 09:30 high: range far wider than 3%
        summary, broker, s, states = run(data.parse_chart(raw, "TSLA"))
        try:
            self.assertEqual(broker.calls, [])
            self.assertEqual(summary["trades"], [])
            self.assertEqual(s.get_candidates(1)[0]["state"], st.SKIPPED)
            self.assertIn("wider", s.get_candidates(1)[0]["skip_reason"])
        finally:
            s.close()

    def test_closed_market_day_is_a_note_not_a_trade(self):
        s = store_module.Store(":memory:")
        try:
            summary = runner.replay_day(recorded(), CFG, s, st.StateManager(s), FakeBroker(),
                                        date(2026, 12, 25))
            self.assertEqual(summary["trades"], [])
            self.assertEqual(summary["note"], "market closed")
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
