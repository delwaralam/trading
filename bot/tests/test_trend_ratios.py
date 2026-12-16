"""bot/ratios.py (the math of a 30%-win plan) and bot/trend.py (crypto and gold trend rule).
Synthetic bars only; no network."""
import io
import json
import unittest
from contextlib import redirect_stdout

from bot import ratios, trend
from bot.data import DataError

H = 3600


def bars_from(closes, spread=0.5, start=1_700_000_000, opens=None):
    out = []
    for i, c in enumerate(closes):
        o = opens[i] if opens else (closes[i - 1] if i else c)
        out.append(trend.Bar(start + i * H, o, max(o, c) + spread, min(o, c) - spread, c, 100))
    return out


P = {"lookback": 5, "atr_n": 3, "stop_atr": 2.0, "target_r": 3.0, "trend_ema": 5, "max_hold": 10}


class Ratios(unittest.TestCase):
    def test_break_even_and_expectancy(self):
        self.assertAlmostEqual(ratios.breakeven_rr(0.30), 7 / 3)
        self.assertAlmostEqual(ratios.expectancy(0.30, 3.0), 0.2)
        c = ratios.cost_r(0.25, 0.05, 2.0)                    # 0.6% round trip on a 2% stop
        self.assertAlmostEqual(c, 0.3)
        self.assertAlmostEqual(ratios.breakeven_rr(0.30, c), 1.0 / 0.3)
        self.assertAlmostEqual(ratios.expectancy(0.30, 3.0, c), -0.1)
        with self.assertRaises(ValueError):
            ratios.cost_r(0.1, 0.1, 0)

    def test_a_day_of_three_trades(self):
        days = ratios.day_outcomes(0.30, 3.0, 3)
        self.assertAlmostEqual(sum(p for _, p, _ in days), 1.0)
        self.assertAlmostEqual(days[0][1], 0.343)                # every trade stops out
        self.assertEqual([r for _, _, r in days], [-3, 1, 5, 9])
        rep = ratios.report(fee_pct=0, slip_pct=0, runs=50)
        self.assertEqual(rep["day"]["chance_losing_day"], 0.343)
        self.assertAlmostEqual(rep["day"]["average_r"], 0.6)

    def test_what_a_1000_dollar_day_needs(self):
        self.assertAlmostEqual(ratios.risk_for_target(1000, 3, 0.2), 1000 / 0.6)
        self.assertIsNone(ratios.risk_for_target(1000, 3, -0.1))  # a losing edge never pays
        self.assertAlmostEqual(ratios.capital_for_risk(1666.67, 1.0), 166667.0)
        rep = ratios.report(fee_pct=0, slip_pct=0, runs=50)
        self.assertEqual(rep["target"]["risk_per_trade_usd"], 1666.67)
        self.assertEqual(rep["target"]["worst_day_usd"], -5000.0)
        self.assertIsNone(ratios.report(runs=50)["target"]["risk_per_trade_usd"])  # crypto fees on a 2% stop

    def test_fewer_than_one_trade_a_day(self):
        rep = ratios.report(win_rate=0.42, rr=3.5, trades_per_day=0.048, days=365, stop_pct=8, runs=50)
        self.assertEqual(rep["monte_carlo"]["trades"], 18)
        self.assertEqual(len(rep["day"]["outcomes"]), 2)                       # one trade: a win or a loss
        self.assertAlmostEqual(rep["target"]["risk_per_trade_usd"], 1000 / (0.048 * rep["expectancy_r_after_costs"]), 0)
        self.assertIn("About one trade every 21 days", ratios.text(rep))

    def test_streaks_and_monte_carlo(self):
        self.assertEqual(ratios.likely_longest_streak(750, 0.7), 15)
        a = ratios.monte_carlo(0.3, 3.0, 0.0, 1.0, 300, runs=200, seed=3)
        self.assertEqual(a, ratios.monte_carlo(0.3, 3.0, 0.0, 1.0, 300, runs=200, seed=3))
        self.assertGreaterEqual(a["longest_losing_streak"]["p95"], a["longest_losing_streak"]["p50"])
        self.assertIn("Losing days: 34.3%", ratios.text(ratios.report(fee_pct=0, slip_pct=0, runs=50)))


class Indicators(unittest.TestCase):
    def test_atr_and_ema(self):
        b = bars_from([10, 10, 10, 10], spread=1, opens=[10, 10, 10, 10])
        self.assertEqual(trend.atr(b, 3)[:3], [None, None, 2.0])
        self.assertAlmostEqual(trend.atr(b, 3)[3], 2.0)
        self.assertEqual(trend.ema([1, 2, 3, 4], 2), [None, 1.5, 2.5, 3.5])


class Backtest(unittest.TestCase):
    def test_breakout_enters_next_open_and_hits_the_target(self):
        closes = [100] * 8 + [103] + [104 + i for i in range(20)]
        b = bars_from(closes)
        t = trend.backtest(b, {**P, "max_hold": 30})[0]      # stop 99, target 115: 12 bars up
        self.assertEqual(t["entry_t"], b[9].t)                     # the bar after the signal
        self.assertEqual(t["entry"], b[9].o)
        self.assertEqual(t["reason"], "target")
        self.assertAlmostEqual(t["r_gross"], 3.0, places=6)
        self.assertEqual(t["cost_r"], 0)

    def test_stop_first_when_one_bar_touches_both(self):
        closes = [100] * 8 + [103, 103]
        b = bars_from(closes)
        trade = trend.backtest(b + [trend.Bar(b[-1].t + H, 103, 200, 50, 103, 1)], P)[0]
        self.assertEqual((trade["reason"], trade["r_gross"]), ("stop", -1.0))

    def test_gap_through_the_stop_fills_at_the_open(self):
        b = bars_from([100] * 8 + [103, 103])
        b.append(trend.Bar(b[-1].t + H, 80, 81, 79, 80, 1))
        t = trend.backtest(b, P)[0]
        self.assertEqual((t["reason"], t["exit"]), ("stop", 80))
        self.assertLess(t["r_gross"], -1)

    def test_costs_and_trend_filter(self):
        closes = [100] * 8 + [103] + [104 + i for i in range(20)]
        net = trend.backtest(bars_from(closes), {**P, "max_hold": 30}, fee_pct=0.25, slip_pct=0.05)[0]
        self.assertGreater(net["cost_r"], 0)
        self.assertAlmostEqual(net["r_net"], net["r_gross"] - net["cost_r"], places=3)
        falling = [120 - i for i in range(10)] + [111] + [112 + i for i in range(5)]
        self.assertEqual(trend.backtest(bars_from(falling), {**P, "trend_ema": 12}), [])  # under the average

    def test_shorts_only_when_allowed_and_time_exit(self):
        closes = [100] * 8 + [97] + [97] * 12
        self.assertEqual(trend.backtest(bars_from(closes, spread=0.2), P), [])
        t = trend.backtest(bars_from(closes, spread=0.2), {**P, "allow_short": True})[0]
        self.assertEqual((t["side"], t["reason"], t["bars"]), ("sell", "time", 10))

    def test_summary_numbers(self):
        trades = [{"r_net": r, "r_gross": r, "cost_r": 0, "reason": "stop" if r < 0 else "target"}
                  for r in (-1, -1, 3, -1, -1, -1, 3)]
        s = trend.summary(trades)
        self.assertEqual((s["trades"], s["win_rate"], s["longest_losing_streak"]), (7, 0.286, 3))
        self.assertEqual((s["max_drawdown_r"], s["total_r"]), (3.0, 1.0))
        self.assertEqual(trend.summary([]), {"trades": 0})


class Live(unittest.TestCase):
    def test_signal_now_with_size(self):
        b = bars_from([100] * 8 + [103])
        live = trend.latest(b, P, risk_usd=100)
        self.assertEqual(live["signal"], "buy")
        risk = live["entry_ref"] - live["stop"]
        self.assertAlmostEqual(live["target"], live["entry_ref"] + 3 * risk, places=3)
        self.assertAlmostEqual(live["units"] * risk, 100, places=2)
        quiet = trend.latest(bars_from([100] * 10), P)
        self.assertIsNone(quiet["signal"])
        self.assertIn("no signal", trend.text("BTC-USD", {"trades": 0}, quiet, P, 0.25, 0.05))

    def test_parse_drops_the_unfinished_bar_and_missing_prices(self):
        doc = {"chart": {"result": [{"timestamp": [0, H, 2 * H],
                                     "indicators": {"quote": [{"open": [1, None, 3], "high": [2, 2, 4],
                                                               "low": [0.5, 1, 2], "close": [1.5, 1, 3.5],
                                                               "volume": [10, 10, None]}]}}]}}
        b = trend.parse_chart(json.dumps(doc), "X", "1h", now=2 * H + 10)
        self.assertEqual([x.t for x in b], [0])
        with self.assertRaises(DataError):
            trend.parse_chart("{}", "X")

    def test_market_and_costs(self):
        self.assertEqual(trend.market_of("GC=F"), "gold")
        self.assertEqual(trend.costs_for("btc-usd"), (0.25, 0.05))

    def test_cli_ratios(self):
        from bot import cli
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["ratios", "--runs", "50", "--json"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["breakeven_rr"], 2.333)


if __name__ == "__main__":
    unittest.main()
