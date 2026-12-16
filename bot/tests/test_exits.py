"""Tests for bot/exits.py (T8 follow-on): exit simulation with the pessimistic tie-break."""
import sys
import unittest
from datetime import datetime, time, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import data, exits  # noqa: E402
from bot.strategy import Plan  # noqa: E402

FLAT = time(15, 55)
T0 = datetime(2026, 10, 19, 14, 30, tzinfo=timezone.utc)       # 10:30 New York


def bar(minutes, low, high, close):
    return data.Bar(start=datetime.fromtimestamp(T0.timestamp() + minutes * 60, tz=timezone.utc),
                    open_c=close, high_c=high, low_c=low, close_c=close, volume=1, source="t")


PLAN = Plan(symbol="X", entry_c=10000, limit_c=10005, stop_c=9000, target_c=13000,
            risk_c=1000, target_r=3.0, widened_stop=False, trigger_bar=T0, flat_by=T0)


class Exits(unittest.TestCase):
    def test_target_hit(self):
        e = exits.simulate(PLAN, [bar(5, 9950, 10200, 10100), bar(10, 10100, 13050, 13000)], FLAT)
        self.assertEqual((e.reason, e.price_c), ("target", 13000))
        self.assertEqual(e.r_multiple, 3.0)

    def test_stop_hit(self):
        e = exits.simulate(PLAN, [bar(5, 8900, 10000, 9000)], FLAT)
        self.assertEqual((e.reason, e.price_c), ("stop", 9000))
        self.assertEqual(e.r_multiple, -1.0)

    def test_same_bar_touching_both_assumes_stop_first(self):
        e = exits.simulate(PLAN, [bar(5, 8900, 13100, 10000)], FLAT)
        self.assertEqual(e.reason, "stop")

    def test_time_exit_at_flat_by_uses_bar_close(self):
        flat_bar = data.Bar(start=datetime(2026, 10, 19, 19, 55, tzinfo=timezone.utc),
                            open_c=10100, high_c=10150, low_c=10050, close_c=10120,
                            volume=1, source="t")
        e = exits.simulate(PLAN, [flat_bar], FLAT)
        self.assertEqual((e.reason, e.price_c), ("time", 10120))

    def test_still_open_at_end_of_data(self):
        e = exits.simulate(PLAN, [bar(5, 9800, 10100, 10050)], FLAT)
        self.assertEqual((e.reason, e.price_c), ("open", 10050))

    def test_no_bars_means_no_exit(self):
        self.assertIsNone(exits.simulate(PLAN, [], FLAT))

    def test_stop_checked_before_target_on_later_bars(self):
        e = exits.simulate(PLAN, [bar(5, 9950, 10050, 10000), bar(10, 8900, 10000, 9000)], FLAT)
        self.assertEqual(e.reason, "stop")


if __name__ == "__main__":
    unittest.main()
