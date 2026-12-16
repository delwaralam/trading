"""Tests for bot/strategy.py (T7 opening range and trigger, T8 exit plan).
Uses the recorded TSLA day for 2026-10-19; expected values were checked by hand."""
import copy
import json
import sys
import unittest
from datetime import datetime, time, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import config, data, strategy  # noqa: E402
from bot import market_calendar as mc  # noqa: E402

FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
CFG = config.load(ROOT / "bot" / "config.example.json")
DAY = datetime(2026, 10, 19).date()


def ny(h, m):
    return mc.at_ny(DAY, time(h, m)).astimezone(timezone.utc)


def chart():
    return data.load_file(FIXTURE, "TSLA")


class OpeningRange(unittest.TestCase):
    def test_range_is_high_and_low_of_first_three_bars(self):
        ch = chart()
        bars = [b for b in ch.bars if mc.to_ny(b.start).time() < time(9, 45)]
        rng, why = strategy.opening_range(bars, DAY, CFG)
        self.assertIsNone(why)
        self.assertEqual(rng.high_c, 36218)     # 09:30 bar high 362.18
        self.assertEqual(rng.low_c, 35447)      # 09:30 bar low 354.47
        self.assertAlmostEqual(rng.width_pct, 2.1751, places=3)

    def test_missing_opening_bar_skips_the_day(self):
        ch = chart()
        bars = [b for b in ch.bars if mc.to_ny(b.start).time() != time(9, 35)]
        rng, why = strategy.opening_range(bars, DAY, CFG)
        self.assertIsNone(rng)
        self.assertIn("missing", why)

    def test_too_wide_range_is_skipped(self):
        cfg = dict(CFG, max_range_pct=1.0)
        rng, why = strategy.opening_range([b for b in chart().bars][:3], DAY, cfg)
        self.assertIsNone(rng)
        self.assertIn("wider", why)

    def test_too_narrow_range_is_skipped(self):
        cfg = dict(CFG, min_range_pct=5.0)
        rng, why = strategy.opening_range([b for b in chart().bars][:3], DAY, cfg)
        self.assertIsNone(rng)
        self.assertIn("narrower", why)


class Trigger(unittest.TestCase):
    def test_recorded_day_triggers_at_1030(self):
        d = strategy.evaluate(chart(), CFG, ny(10, 40))
        self.assertEqual(d.status, "triggered")
        self.assertEqual(d.details["trigger_time"], "10:30")

    def test_plan_values_match_hand_check(self):
        p = strategy.evaluate(chart(), CFG, ny(10, 40)).plan
        self.assertEqual(p.entry_c, 36575)      # 365.75
        self.assertEqual(p.stop_c, 35832)       # midpoint of 354.47 and 362.18 = 358.325, floored
        self.assertEqual(p.risk_c, 743)
        self.assertEqual(p.target_c, 38804)     # 3R above entry
        self.assertEqual(p.limit_c, 36594)      # 0.05% above entry, rounded up
        self.assertFalse(p.widened_stop)

    def test_no_trigger_before_the_trigger_bar_completes(self):
        # the 10:30 bar completes at 10:35; at 10:34 the decision must still be waiting
        d = strategy.evaluate(chart(), CFG, ny(10, 34))
        self.assertEqual(d.status, "waiting")

    # index 8 is the 10:10 bar (index 0 is 09:30, one bar every 5 minutes)
    def _with_bar_8(self, **changes):
        raw = json.loads(FIXTURE.read_text())
        q = raw["chart"]["result"][0]["indicators"]["quote"][0]
        for key, value in changes.items():
            q[key][8] = value
        return data.parse_chart(raw, "TSLA")

    def test_wick_above_range_is_not_a_trigger(self):
        # 10:10: high 365.00 is above the range high 362.18, close 361.00 is below it
        ch = self._with_bar_8(high=365.00, close=361.00, volume=5000000)   # raw JSON is dollars
        d = strategy.evaluate(ch, CFG, ny(10, 40))
        self.assertNotEqual(d.details.get("trigger_time"), "10:10")

    def test_breakout_with_low_volume_is_rejected(self):
        # 10:10 closes 364.18 (above the range high) but volume 1.0M is under 1.2x the 1.66M average
        ch = self._with_bar_8(volume=1000)
        d = strategy.evaluate(ch, CFG, ny(10, 40))
        self.assertNotEqual(d.details.get("trigger_time"), "10:10")

    def test_same_breakout_with_enough_volume_triggers(self):
        # positive control: the same 10:10 close with volume above 1.2x the average triggers there
        ch = self._with_bar_8(volume=2500000)
        d = strategy.evaluate(ch, CFG, ny(10, 40))
        self.assertEqual(d.details.get("trigger_time"), "10:10")

    def test_close_must_beat_buffer_not_just_the_high(self):
        # With a 0.1% buffer, a close just above the high (but within the buffer) is not enough.
        rng = strategy.Range(high_c=10000, low_c=9000, width_pct=11.1, avg_volume=100.0)
        bar = data.Bar(start=ny(10, 0), open_c=10000, high_c=10010, low_c=10000,
                       close_c=10005, volume=500, source="test")
        self.assertFalse(strategy._is_trigger(bar, rng, CFG))
        bar2 = data.Bar(start=ny(10, 0), open_c=10000, high_c=10020, low_c=10000,
                        close_c=10011, volume=500, source="test")
        self.assertTrue(strategy._is_trigger(bar2, rng, CFG))


class Flags(unittest.TestCase):
    def test_earnings_skip(self):
        d = strategy.evaluate(chart(), CFG, ny(10, 40), {"earnings_soon": True})
        self.assertEqual(d.status, "skipped")

    def test_large_market_move_skip(self):
        d = strategy.evaluate(chart(), CFG, ny(10, 40), {"market_move_pct": -2.5})
        self.assertEqual(d.status, "skipped")
        self.assertIn("market moved", d.reason)

    def test_closed_day_skip(self):
        christmas = mc.at_ny(datetime(2026, 12, 25).date(), time(10, 0)).astimezone(timezone.utc)
        d = strategy.evaluate(chart(), CFG, christmas)
        self.assertEqual(d.status, "skipped")

    def test_naive_time_refused(self):
        with self.assertRaises(ValueError):
            strategy.evaluate(chart(), CFG, datetime(2026, 10, 19, 10, 40))


class ExitPlan(unittest.TestCase):
    def test_target_is_target_r_times_risk(self):
        p = strategy.exit_plan("X", 10000, 9000, 10200, CFG, _bar(), DAY)
        self.assertEqual(p.risk_c, p.entry_c - p.stop_c)
        self.assertEqual(p.target_c - p.entry_c, round(p.risk_c * CFG["target_r"]))

    def test_stop_widened_when_too_close(self):
        # range midpoint 10001 is only 0.01% below entry 10002: widen to 0.2%
        p = strategy.exit_plan("X", 10002, 10000, 10002, CFG, _bar(), DAY)
        self.assertTrue(p.widened_stop)
        self.assertLessEqual(p.entry_c - p.stop_c, p.entry_c * 0.25 / 100 + 1)
        self.assertLess(p.stop_c, p.entry_c)

    def test_stop_never_above_entry(self):
        p = strategy.exit_plan("X", 10000, 9000, 9500, CFG, _bar(), DAY)
        self.assertLess(p.stop_c, p.entry_c)

    def test_flat_by_comes_from_config(self):
        p = strategy.exit_plan("X", 10000, 9000, 10200, CFG, _bar(), DAY)
        self.assertEqual(p.flat_by.strftime("%H:%M"), CFG["flat_by"])

    def test_limit_is_above_entry(self):
        p = strategy.exit_plan("X", 10000, 9000, 10200, CFG, _bar(), DAY)
        self.assertGreater(p.limit_c, p.entry_c)


def _bar():
    return data.Bar(start=ny(10, 0), open_c=10000, high_c=10000, low_c=10000,
                    close_c=10000, volume=1, source="test")


if __name__ == "__main__":
    unittest.main()
