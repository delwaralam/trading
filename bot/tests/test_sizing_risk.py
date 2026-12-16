"""Tests for bot/sizing.py (T9) and bot/risk.py (T10). Integer cents throughout."""
import copy
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import config, risk, sizing  # noqa: E402

CFG = config.load(ROOT / "bot" / "config.example.json")
# Example config: $5,000 equity, $50 loss per trade, 0.1% slippage allowance.
EQUITY_C = 500000
NOW = datetime(2026, 10, 19, 14, 40, tzinfo=timezone.utc)    # 10:40 New York


class Sizing(unittest.TestCase):
    def test_recorded_setup_sizes_to_six_shares(self):
        # entry 365.75, stop 358.32: risk 7.43, slippage 0.37 -> 7.80 per share; 5000 // 780 = 6
        s = sizing.size_position(36575, 35832, EQUITY_C, EQUITY_C, CFG)
        self.assertTrue(s.ok, s.reason)
        self.assertEqual(s.shares, 6)
        self.assertEqual(s.cost_c, 219450)
        self.assertEqual(s.slippage_c, 37)
        self.assertEqual(s.loss_c, 6 * 780)

    def test_loss_at_stop_never_exceeds_the_limit(self):
        s = sizing.size_position(36575, 35832, EQUITY_C, EQUITY_C, CFG)
        self.assertLessEqual(s.loss_c, 5000)

    def test_setup_that_fits_only_without_slippage_is_skipped(self):
        # risk 50.00 per share exactly fills the 50.00 limit; the slippage allowance pushes it over
        s = sizing.size_position(10000, 5000, EQUITY_C, EQUITY_C, CFG)
        self.assertFalse(s.ok)
        self.assertIn("slippage allowance", s.reason)

    def test_one_share_too_risky_is_skipped(self):
        s = sizing.size_position(20000, 10000, EQUITY_C, EQUITY_C, CFG)
        self.assertFalse(s.ok)
        self.assertIn("per-trade loss limit", s.reason)

    def test_order_above_max_order_usd_is_refused(self):
        cfg = dict(CFG, max_loss_per_trade_usd=500)            # 64 shares, about $23,000
        s = sizing.size_position(36575, 35832, EQUITY_C, EQUITY_C, cfg)
        self.assertFalse(s.ok)
        self.assertIn("maximum order", s.reason)

    def test_order_below_min_order_usd_is_refused(self):
        cfg = dict(CFG, min_order_usd=5000)                    # the 6-share order is about $2,194
        s = sizing.size_position(36575, 35832, EQUITY_C, EQUITY_C, cfg)
        self.assertFalse(s.ok)
        self.assertIn("minimum order", s.reason)

    def test_cash_buffer_respected(self):
        # only $2,500 cash: after the 10% buffer ($500) there is $2,000, less than $2,194.50
        s = sizing.size_position(36575, 35832, EQUITY_C, 250000, CFG)
        self.assertFalse(s.ok)
        self.assertIn("cash buffer", s.reason)

    def test_stop_at_or_above_entry_refused(self):
        s = sizing.size_position(10000, 10000, EQUITY_C, EQUITY_C, CFG)
        self.assertFalse(s.ok)


def good_ctx(**changes):
    ctx = {
        "kill_switch": False, "daily_halt": False, "trades_today": 0,
        "day_loss_c": 0, "trade_loss_c": 5000, "ticker": "TSLA",
        "entry_c": 36575, "stop_c": 35832, "target_c": 38804,
        "qty": 6, "shares_cost_c": 219450, "cash_c": EQUITY_C, "equity_c": EQUITY_C,
        "now": NOW, "market_open": True, "data_age_seconds": 30.0,
    }
    ctx.update(changes)
    return ctx


class RiskChecks(unittest.TestCase):
    def test_baseline_passes(self):
        v = risk.check(good_ctx(), CFG)
        self.assertTrue(v.passed, v.reason)

    def assertBlocks(self, ctx, check_name, cfg=CFG):
        v = risk.check(ctx, cfg)
        self.assertFalse(v.passed)
        self.assertEqual(v.failed_check, check_name, v.reason)

    def test_kill_switch(self):
        self.assertBlocks(good_ctx(kill_switch=True), "kill_switch")

    def test_daily_halt(self):
        self.assertBlocks(good_ctx(daily_halt=True), "daily_halt")

    def test_trade_count(self):
        self.assertBlocks(good_ctx(trades_today=3), "trade_count")

    def test_daily_loss_limit(self):
        # $101 already lost + $50 for this trade is over the $150 limit
        self.assertBlocks(good_ctx(day_loss_c=10100), "daily_loss")

    def test_daily_loss_exactly_at_limit_passes(self):
        # $100 lost + $50 = $150, exactly the limit: allowed (the spec says "<=")
        v = risk.check(good_ctx(day_loss_c=10000, trade_loss_c=5000), CFG)
        self.assertTrue(v.passed, v.reason)

    def test_stop_must_be_below_entry(self):
        self.assertBlocks(good_ctx(stop_c=None), "stop")
        self.assertBlocks(good_ctx(stop_c=36575), "stop")

    def test_reward_risk_below_minimum(self):
        # target 1R above entry: 1:1
        self.assertBlocks(good_ctx(target_c=36575 + 743), "reward_risk")

    def test_quantity_at_least_one(self):
        self.assertBlocks(good_ctx(qty=0), "quantity")

    def test_cash_buffer(self):
        self.assertBlocks(good_ctx(cash_c=230000), "cash_buffer")

    def test_entry_window_before(self):
        early = datetime(2026, 10, 19, 13, 40, tzinfo=timezone.utc)   # 09:40 New York
        self.assertBlocks(good_ctx(now=early), "entry_window")

    def test_entry_window_after(self):
        late = datetime(2026, 10, 19, 19, 35, tzinfo=timezone.utc)    # 15:35 New York
        self.assertBlocks(good_ctx(now=late), "entry_window")

    def test_market_closed(self):
        self.assertBlocks(good_ctx(market_open=False), "market")

    def test_stale_data(self):
        self.assertBlocks(good_ctx(data_age_seconds=121), "data_fresh")

    def test_missing_data_age_blocks(self):
        self.assertBlocks(good_ctx(data_age_seconds=None), "data_fresh")

    def test_blocked_ticker(self):
        cfg = dict(CFG, blocked=["tsla"])
        self.assertBlocks(good_ctx(), "blocked_ticker", cfg)

    def test_live_needs_manual_confirmation(self):
        cfg = dict(CFG, mode="live", live_confirmed=False)
        self.assertBlocks(good_ctx(), "live_confirmed", cfg)

    def test_live_with_confirmation_passes(self):
        cfg = dict(CFG, mode="live", live_confirmed=True)
        self.assertTrue(risk.check(good_ctx(), cfg).passed)

    def test_missing_fact_fails_closed(self):
        ctx = good_ctx()
        del ctx["data_age_seconds"]
        v = risk.check(ctx, CFG)
        self.assertFalse(v.passed)
        self.assertEqual(v.failed_check, "facts")

    def test_first_failure_wins(self):
        # kill switch and stale data both wrong: the kill switch is reported
        v = risk.check(good_ctx(kill_switch=True, data_age_seconds=999), CFG)
        self.assertEqual(v.failed_check, "kill_switch")


if __name__ == "__main__":
    unittest.main()
