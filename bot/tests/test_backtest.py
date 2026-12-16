"""Tests for bot/backtest.py (T20) and bot/validate.py (T21)."""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import backtest, config, data, validate  # noqa: E402

CFG = config.load(ROOT / "bot" / "config.example.json")
FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
EQUITY_C = 500000


def t(r, pnl):
    return {"r": r, "pnl_c": pnl}


class Metrics(unittest.TestCase):
    def test_no_trades_gives_zeros_not_errors(self):
        m = backtest.metrics([], 0, EQUITY_C)
        self.assertEqual((m.trades, m.expectancy_c, m.max_drawdown_pct), (0, 0.0, 0.0))

    def test_win_rate_and_breakeven_from_trades(self):
        trades = [t(3.0, 2000), t(-1.0, -1000), t(-1.0, -1000), t(3.0, 2000)]
        m = backtest.metrics(trades, 4, EQUITY_C)
        self.assertEqual(m.win_rate, 0.5)
        self.assertEqual(m.breakeven_win_rate, 1.0)     # (1 - 0.5) / 0.5

    def test_breakeven_matches_spec_at_thirty_percent(self):
        trades = [t(3.0, 3000)] * 3 + [t(-1.0, -1000)] * 7
        m = backtest.metrics(trades, 10, EQUITY_C)
        self.assertAlmostEqual(m.breakeven_win_rate, 0.7 / 0.3, places=3)   # 2.33R
        self.assertAlmostEqual(m.avg_r, (3 * 3 - 7) / 10, places=4)           # +0.2R

    def test_drawdown_from_peak(self):
        trades = [t(1, 3000), t(-1, -4000), t(-1, -2000), t(1, 1000)]
        m = backtest.metrics(trades, 4, EQUITY_C)
        # peak 3000, trough -3000: 6000 below the peak on 500000 is 1.2%
        self.assertAlmostEqual(m.max_drawdown_pct, 1.2, places=2)

    def test_longest_losing_streak(self):
        trades = [t(-1, -1), t(-1, -1), t(1, 1), t(-1, -1), t(-1, -1), t(-1, -1)]
        self.assertEqual(backtest.metrics(trades, 6, EQUITY_C).longest_losing_streak, 3)

    def test_out_of_sample_split_is_chronological_and_disjoint(self):
        days = list(range(10))
        train, test = backtest.split_out_of_sample(days, 0.7)
        self.assertEqual(train, list(range(7)))
        self.assertEqual(test, [7, 8, 9])
        self.assertEqual(set(train) & set(test), set())


class Harness(unittest.TestCase):
    def test_recorded_day_runs_through_the_harness(self):
        chart = data.load_file(FIXTURE, "TSLA")
        trades, days = backtest.run_backtest([(date(2026, 10, 19), chart)], CFG)
        self.assertEqual(days, 1)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["day"], "2026-10-19")


class Gate(unittest.TestCase):
    def m(self, trades, expectancy_c, dd=2.0):
        return backtest.Metrics(trades=trades, wins=0, win_rate=0.3, avg_win_r=3, avg_loss_r=-1,
                                avg_r=0.2, expectancy_c=expectancy_c, total_pnl_c=0,
                                max_drawdown_pct=dd, longest_losing_streak=4,
                                breakeven_win_rate=2.33, days=10)

    def test_passes_when_every_check_holds(self):
        ok, fails = validate.gate(self.m(120, 500), self.m(40, 300))
        self.assertTrue(ok, fails)

    def test_too_few_trades_fails_with_the_count(self):
        ok, fails = validate.gate(self.m(1, 500), self.m(1, 500))
        self.assertFalse(ok)
        self.assertTrue(any("only 1 historical trades" in f for f in fails))

    def test_negative_expectancy_fails(self):
        ok, fails = validate.gate(self.m(120, -10), self.m(40, 300))
        self.assertFalse(ok)
        self.assertTrue(any("in-sample" in f for f in fails))

    def test_out_of_sample_must_run_and_hold(self):
        ok, fails = validate.gate(self.m(120, 500), self.m(0, 0))
        self.assertFalse(ok)
        self.assertTrue(any("did not run" in f for f in fails))
        ok2, fails2 = validate.gate(self.m(120, 500), self.m(40, -5))
        self.assertTrue(any("out of sample" in f for f in fails2))

    def test_drawdown_over_ten_percent_fails(self):
        ok, fails = validate.gate(self.m(120, 500, dd=12.5), self.m(40, 300))
        self.assertTrue(any("drawdown" in f for f in fails))

    def test_all_failures_are_listed_not_just_the_first(self):
        _, fails = validate.gate(self.m(1, -5, dd=20), self.m(0, 0))
        self.assertGreaterEqual(len(fails), 4)

    def test_report_states_costs_and_gate_result(self):
        text = validate.report(self.m(1, 500), self.m(0, 0), "slippage allowance only")
        self.assertIn("GATE: FAIL", text)
        self.assertIn("slippage allowance only", text)


if __name__ == "__main__":
    unittest.main()
