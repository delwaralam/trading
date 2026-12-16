"""bot/signals.py: the crypto and gold signal journal (Stage B). Synthetic bars, a fake
fetch and a fake Telegram sender; no network."""
import calendar
import dataclasses
import io
import json
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from bot import cli, signals, trend, web
from bot.data import DataError

H = 3600
P = {"lookback": 5, "atr_n": 3, "stop_atr": 2.0, "target_r": 3.0, "trend_ema": 5, "max_hold": 10}


def walk(n=300, seed=5, start=1_699_999_200):
    """A random walk with a small upward drift: plenty of breakouts and all three exits."""
    r, c, out = random.Random(seed), 100.0, []
    for i in range(n):
        o = c
        c = max(5.0, c * (1 + r.gauss(0.0015, 0.01)))
        hi = max(o, c) * (1 + abs(r.gauss(0, 0.004)))
        lo = min(o, c) * (1 - abs(r.gauss(0, 0.004)))
        out.append(trend.Bar(start + i * H, o, hi, lo, c, 100))
    return out


def config(**kw):
    return signals.validate({**signals.DEFAULT_CONFIG, **P, "interval": "1h", "exit_low": 0,
                             "symbols": ["BTC-USD"], "fees": {}, **kw})


def at_close(bars, k, late_s=0):
    """The clock a few minutes after bar k-1 has closed."""
    return bars[k - 1].t + H + 180 + late_s


class Follow(unittest.TestCase):
    def test_every_backtest_trade_is_scored_the_same_way(self):
        bars = walk()
        trades = trend.backtest(bars, P, 0.25, 0.05)
        a = trend.atr(bars, P["atr_n"])
        self.assertEqual({t["reason"] for t in trades}, {"target", "stop", "time"})
        for t in trades:
            i = next(j for j, b in enumerate(bars) if b.t == t["entry_t"]) - 1
            res = trend.follow(bars, bars[i].t, t["side"], a[i], P, 0.25, 0.05)
            self.assertEqual(res["status"], t["reason"])
            self.assertEqual({k: res[k] for k in t}, t)

    def test_pending_open_and_missing(self):
        bars = walk()
        a = trend.atr(bars, P["atr_n"])
        t = next(x for x in trend.backtest(bars, P) if x["bars"] >= 3)
        i = next(j for j, b in enumerate(bars) if b.t == t["entry_t"]) - 1
        self.assertEqual(trend.follow(bars[:i + 1], bars[i].t, "buy", a[i], P)["status"], "pending")
        live = trend.follow(bars[:i + 3], bars[i].t, "buy", a[i], P)
        self.assertEqual((live["status"], live["bars"]), ("open", 2))
        self.assertIn("r_now", live)
        self.assertEqual(trend.follow(bars, 123, "buy", a[i], P)["status"], "missing")


class Journal(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "signals.json"
        self.sent = []

    def run_at(self, cfg, bars, k, late_s=0, send=True):
        return signals.run_once(cfg, self.path, fetch=lambda sym, rng: bars[:k],
                                send=(lambda text: (self.sent.append(text), (True, "sent"))[1]) if send else None,
                                now=lambda: at_close(bars, k, late_s), log=lambda text: None)

    def test_hourly_replay_matches_the_backtest(self):
        bars, cfg = walk(), config()
        trades = trend.backtest(bars, P, 0.25, 0.05)
        busy = {j for t in trades for j in range(next(i for i, b in enumerate(bars) if b.t == t["entry_t"]) - 1,
                                                 next(i for i, b in enumerate(bars) if b.t == t["exit_t"]) + 1)}
        k0 = next(k for k in range(60, len(bars)) if k - 1 not in busy)   # start while the backtest is flat
        for k in range(k0, len(bars) + 1):
            self.run_at(cfg, bars, k)
        j = signals.load_journal(self.path)
        closed = [s for s in j["signals"] if s.get("r_net") is not None]
        expected = [t for t in trades if t["entry_t"] > bars[k0 - 1].t]
        self.assertGreater(len(expected), 5)
        self.assertEqual([(s["entry_t"], s["status"], s["exit"], s["r_net"]) for s in closed],
                         [(t["entry_t"], t["reason"], t["exit"], t["r_net"]) for t in expected])
        self.assertEqual(len([m for m in self.sent if m.startswith("SIGNAL CLOSED")]), len(closed))
        self.assertTrue(all(not s["late"] for s in j["signals"]))

    def test_first_run_does_not_back_fill(self):
        bars, cfg = walk(), config()
        self.run_at(cfg, bars, len(bars) - 1)
        j = signals.load_journal(self.path)
        self.assertLessEqual(len(j["signals"]), 1)           # only the latest bar can signal
        self.assertEqual(j["markets"]["BTC-USD"]["last_bar"], bars[-2].t)
        self.assertIn("backtest", j["markets"]["BTC-USD"])

    def test_catch_up_is_capped_and_late_signals_are_marked(self):
        bars, cfg = walk(), config()
        self.run_at(cfg, bars, 60)
        self.run_at(cfg, bars, 260, late_s=0)                # a 200-bar gap: look back 72 bars only
        j = signals.load_journal(self.path)
        first = min(s["signal_t"] for s in j["signals"])
        self.assertGreaterEqual(first, bars[260 - signals.MAX_CATCH_UP_BARS["1h"]].t)
        self.assertTrue(any(s["late"] for s in j["signals"]))
        late = next(m for m in self.sent if "h late" in m)
        self.assertIn("SIGNAL BUY BTC-USD", late)

    def test_one_open_signal_per_market(self):
        bars, cfg = walk(), config()
        for k in range(60, 200):
            self.run_at(cfg, bars, k)
        j = signals.load_journal(self.path)
        sig = sorted(j["signals"], key=lambda s: s["signal_t"])
        for a, b in zip(sig, sig[1:]):
            self.assertGreater(b["signal_t"], a["exit_t"] - 1)

    def test_messages_say_signal_only(self):
        bars, cfg = walk(), config()
        for k in range(60, 200):
            self.run_at(cfg, bars, k)
        new = [m for m in self.sent if m.startswith("SIGNAL BUY")]
        self.assertTrue(new)
        for m in new:
            self.assertIn("nothing was sent to a broker", m)
            self.assertIn("Not financial advice", m)
            self.assertIn("Size for $100 risk", m)
        self.assertTrue(all("no order" in m for m in self.sent if m.startswith("SIGNAL CLOSED")))

    def test_telegram_off_sends_nothing(self):
        bars, cfg = walk(), config(telegram=False)
        for k in range(60, 120):
            self.run_at(cfg, bars, k)
        self.assertEqual(self.sent, [])
        self.assertTrue(signals.load_journal(self.path)["signals"])

    def test_one_bad_market_does_not_stop_the_others(self):
        bars, cfg = walk(), config(symbols=["BTC-USD", "GC=F"])

        def fetch(sym, rng):
            if sym == "BTC-USD":
                raise DataError("Yahoo said no")
            return bars[:100]
        signals.run_once(cfg, self.path, fetch=fetch, now=lambda: at_close(bars, 100), log=lambda t: None)
        m = signals.load_journal(self.path)["markets"]
        self.assertEqual(m["BTC-USD"]["error"], "Yahoo said no")
        self.assertIsNone(m["GC=F"]["error"])
        self.assertEqual(m["GC=F"]["last_bar"], bars[99].t)

    def test_gold_size_line_counts_micro_contracts(self):
        self.assertIn("micro gold futures", signals.size_line("GC=F", 3700.0, 3660.0, 100))
        self.assertIn("less than one", signals.size_line("GC=F", 3700.0, 3660.0, 100))
        self.assertNotIn("gold", signals.size_line("BTC-USD", 50000.0, 49000.0, 100))

    def test_lock_refuses_a_second_run(self):
        bars, cfg = walk(), config()
        with signals.locked(self.path):
            with self.assertRaises(signals.SignalsError):
                self.run_at(cfg, bars, 100)

    def test_damaged_journal_is_refused_not_overwritten(self):
        self.path.write_text("{not json")
        with self.assertRaises(signals.SignalsError):
            signals.load_journal(self.path)
        self.assertEqual(self.path.read_text(), "{not json")
        self.path.write_text(json.dumps({"version": 99}))
        with self.assertRaises(signals.SignalsError):
            signals.load_journal(self.path)


class Settings(unittest.TestCase):
    def test_defaults_and_file(self):
        self.assertEqual(signals.load_config(None)["symbols"], ["BTC-USD", "ETH-USD", "SOL-USD", "GC=F"])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text(json.dumps({"_comment": "x", "symbols": ["gc=f"], "target_r": 4, "fees": {"gc=f": [0.01, 0.02]}}))
            cfg = signals.load_config(p)
            self.assertEqual((cfg["symbols"], cfg["target_r"]), (["GC=F"], 4.0))
            self.assertEqual(signals.costs(cfg, "GC=F"), (0.01, 0.02))
            self.assertEqual(signals.costs(cfg, "BTC-USD"), trend.COSTS["crypto"])
            p.write_text(json.dumps({"symbol": ["BTC-USD"]}))
            with self.assertRaisesRegex(signals.SignalsError, "unknown setting"):
                signals.load_config(p)

    def test_bad_values(self):
        for bad in ({"symbols": []}, {"symbols": ["BTC USD"]}, {"symbols": ["X"] * 13}, {"lookback": 2.5},
                    {"lookback": True}, {"target_r": 0.5}, {"max_hold": 1}, {"interval": "5m"},
                    {"risk_usd": "100"}, {"telegram": "yes"},
                    {"fees": {"BTC-USD": [0.25]}}, {"fees": {"BTC-USD": [9, 0]}}):
            with self.assertRaises(signals.SignalsError, msg=str(bad)):
                signals.validate({**signals.DEFAULT_CONFIG, **bad})


class Scoring(unittest.TestCase):
    def sig(self, t, r):
        return {"id": f"GC=F-{t}", "symbol": "GC=F", "signal_t": t, "entry_t": t + 3600, "r_net": r,
                "status": "target" if r > 0 else "stop"}

    def markets_for(self, sigs, bt_t=10 ** 9):
        """A backtest that took exactly the journal's trades."""
        return {"GC=F": {"backtest_t": bt_t, "backtest_trades": [[s["entry_t"], s["status"], s["r_net"]] for s in sigs],
                         "backtest_rs": [[s["entry_t"], s["r_net"]] for s in sigs] * 3}}

    def test_forward_stats(self):
        st = signals.forward_stats([self.sig(1, 3.0), self.sig(2, -1.0), self.sig(3, -1.0), self.sig(4, 2.0)])
        self.assertEqual((st["closed"], st["win_rate"], st["total_r"]), (4, 0.5, 3.0))
        self.assertEqual((st["max_drawdown_r"], st["longest_losing_streak"]), (2.0, 2))
        self.assertEqual((st["first_half_avg_r"], st["second_half_avg_r"]), (1.0, 0.5))
        self.assertEqual(signals.forward_stats([{"signal_t": 1, "status": "open"}]), {"closed": 0})

    def test_gate_needs_count_weeks_and_both_halves(self):
        week = 7 * 86400
        few = [self.sig(i * 3600, 1.0) for i in range(10)]
        g = signals.gate(few, 9 * week, "1h", markets=self.markets_for(few))
        self.assertFalse(g["passed"])
        self.assertEqual([c["ok"] for c in g["checks"]], [False, True, True, True])
        many = [self.sig(i * 3600, 1.0 if i % 3 == 0 else -0.4) for i in range(70)]
        self.assertTrue(signals.gate(many, 9 * week, "1h", markets=self.markets_for(many))["passed"])
        self.assertFalse(signals.gate(many, 7 * week, "1h", markets=self.markets_for(many))["passed"])  # under 8 weeks
        self.assertFalse(signals.gate(many, 9 * week, "1h", markets={})["passed"])      # no backtest to match
        bad_end = many[:35] + [self.sig(t["signal_t"], -1.0) for t in many[35:]]
        self.assertFalse(signals.gate(bad_end, 9 * week, "1h", markets=self.markets_for(bad_end))["passed"])

    def test_daily_gate_uses_the_backtest_range_and_drift(self):
        week = 7 * 86400
        sigs = [self.sig(i * 86400, 4.0 if i % 3 == 0 else -1.0) for i in range(12)]
        m = self.markets_for(sigs)
        g = signals.gate(sigs, 14 * week, "1d", started_t=0, markets=m)
        self.assertTrue(g["passed"], g)
        self.assertFalse(signals.gate(sigs, 12 * week, "1d", started_t=0, markets=m)["passed"])   # under 13 weeks
        worse = [dict(s, r_net=-1.0, status="stop") for s in sigs]                     # far below the range
        self.assertFalse(signals.gate(worse, 14 * week, "1d", started_t=0, markets=self.markets_for(worse) | {
            "GC=F": dict(self.markets_for(worse)["GC=F"], backtest_rs=m["GC=F"]["backtest_rs"])})["passed"])
        moved = [dict(s, r_net=s["r_net"] + 0.5) for s in sigs]                        # journal and backtest disagree
        rows, counts = signals.drift(moved, m)
        self.assertEqual(counts["differs"], 12)
        self.assertFalse(signals.gate(moved, 14 * week, "1d", started_t=0, markets=m)["passed"])
        late = [dict(s, closed_found_t=10 ** 10) for s in sigs]
        self.assertEqual(signals.drift(late, {"GC=F": {"backtest_t": 1, "backtest_trades": []}})[1]["waiting"], 12)

    def test_normal_range(self):
        m = {"A": {"backtest_rs": [[i, 1.0 if i % 2 else -1.0] for i in range(40)]}}
        nr = signals.normal_range(m, 2)
        self.assertEqual((nr["p5"], nr["p50"]), (0.0, 0.0))
        self.assertIsNone(signals.normal_range(m, 40))

    def test_next_run_is_three_past_the_hour(self):
        self.assertEqual(signals.seconds_to_next_run(36000), 180)
        self.assertEqual(signals.seconds_to_next_run(36000 + 180), 3600)
        self.assertEqual(signals.seconds_to_next_run(36000 + 600), 3600 - 420)


class PanelView(unittest.TestCase):
    def test_missing_damaged_and_good(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "signals.json"
            self.assertFalse(web.signals_view(p)["available"])
            p.write_text("{")
            self.assertIn("could not be read", web.signals_view(p)["message"])
            p.unlink()
            bars = walk()
            signals.run_once(config(), p, fetch=lambda s, r: bars[:150], now=lambda: at_close(bars, 150), log=lambda t: None)
            for k in range(151, 220):
                signals.run_once(config(), p, fetch=lambda s, r, k=k: bars[:k], now=lambda k=k: at_close(bars, k),
                                 log=lambda t: None)
            v = web.signals_view(p, now_t=at_close(bars, 219))
            self.assertTrue(v["available"])
            self.assertFalse(v["stale"])
            self.assertTrue(web.signals_view(p, now_t=at_close(bars, 219) + 3 * H)["stale"])
            m = v["markets"][0]
            self.assertEqual((m["symbol"], m["market"]), ("BTC-USD", "crypto"))
            self.assertIn("trades", m["backtest"])
            self.assertEqual(v["count"], len(v["signals"]))
            self.assertEqual(set(v["gate"]), {"passed", "checks", "note"})


D = 86400
DP = {"lookback": 5, "atr_n": 3, "stop_atr": 2.0, "target_r": 5.0, "trend_ema": 5, "max_hold": 0, "exit_low": 4}


class DailyRule(unittest.TestCase):
    def test_channel_exit_goes_out_at_the_next_open(self):
        closes = [100, 100, 100, 100, 100, 100, 104, 106, 107, 106, 105, 99, 98, 97]
        bars = [trend.Bar(1_700_000_000 + i * D, c - 0.5, c + 1, c - 1, c, 1) for i, c in enumerate(closes)]
        p = {"lookback": 5, "atr_n": 3, "stop_atr": 4.0, "target_r": 0, "trend_ema": 3, "max_hold": 0, "exit_low": 3}
        t = trend.backtest(bars, p)[0]
        self.assertEqual((t["reason"], t["target"]), ("channel", None))
        i = next(k for k, b in enumerate(bars) if b.t == t["exit_t"])
        self.assertLess(bars[i - 1].c, min(b.l for b in bars[i - 4:i - 1]))           # decided at that close
        self.assertEqual(t["exit"], round(bars[i].o, 4))                              # filled at the next open
        a = trend.atr(bars, 3)
        sig = next(k for k, b in enumerate(bars) if b.t == t["entry_t"]) - 1
        res = trend.follow(bars, bars[sig].t, "buy", a[sig], p)
        self.assertEqual({k: res[k] for k in t}, t)
        live = trend.follow(bars[:i], bars[sig].t, "buy", a[sig], p)                  # one bar earlier
        self.assertEqual((live["status"], live["exit_next_open"]), ("open", True))

    def test_daily_bars_close_at_the_right_hour(self):
        utc = lambda *a: calendar.timegm(a)  # noqa: E731
        self.assertEqual(trend.bar_close_t("BTC-USD", "1d", utc(2026, 12, 15, 0, 0, 0)), utc(2026, 12, 16, 0, 0, 0))
        self.assertEqual(trend.bar_close_t("GC=F", "1d", utc(2026, 12, 15, 5, 0, 0)), utc(2026, 12, 15, 22, 0, 0))
        self.assertEqual(trend.bar_close_t("GC=F", "1d", utc(2026, 7, 15, 4, 0, 0)), utc(2026, 7, 15, 21, 0, 0))
        self.assertEqual(trend.bar_close_t("GLD", "1d", utc(2026, 12, 15, 14, 30, 0)), utc(2026, 12, 15, 21, 0, 0))
        self.assertEqual(trend.bar_close_t("GC=F", "1h", 3600), 7200)
        chart = json.dumps({"chart": {"result": [{"timestamp": [utc(2026, 12, 14, 5, 0, 0), utc(2026, 12, 15, 5, 0, 0)],
                                                  "indicators": {"quote": [{"open": [1, 2], "high": [1, 2], "low": [1, 2],
                                                                            "close": [1, 2], "volume": [0, 0]}]}}]}})
        self.assertEqual(len(trend.parse_chart(chart, "GC=F", "1d", now=utc(2026, 12, 15, 21, 0, 0))), 1)
        self.assertEqual(len(trend.parse_chart(chart, "GC=F", "1d", now=utc(2026, 12, 15, 22, 0, 0))), 2)

    def test_presets_follow_the_interval(self):
        self.assertEqual(signals.load_config(None)["interval"], "1d")
        self.assertEqual(signals.rule_of(signals.load_config(None)), trend.PRESETS["daily"])
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.json"
            f.write_text(json.dumps({"interval": "1h"}))
            self.assertEqual(signals.rule_of(signals.load_config(f)), trend.PRESETS["hourly"])
            f.write_text(json.dumps({"interval": "1d", "target_r": 0}))
            self.assertEqual(signals.load_config(f)["target_r"], 0.0)
            f.write_text("[1, 2]")
            with self.assertRaises(signals.SignalsError):
                signals.load_config(f)

    def test_a_journal_keeps_its_interval(self):
        bars = walk(start=1_699_920_000)
        with tempfile.TemporaryDirectory() as d:
            j = Path(d) / "j.json"
            signals.run_once(config(), j, fetch=lambda s, r: bars[:100], now=lambda: at_close(bars, 100), log=lambda t: None)
            daily = config(interval="1d")
            with self.assertRaisesRegex(signals.SignalsError, "recorded on 1h bars"):
                signals.run_once(daily, j, fetch=lambda s, r: bars[:100], now=lambda: at_close(bars, 100), log=lambda t: None)

    def test_daily_replay_matches_the_backtest(self):
        bars = walk(n=500, start=1_699_920_000)                 # midnight UTC, one bar a day
        bars = [trend.Bar(b.t + (b.t - bars[0].t) * 23, b.o, b.h, b.l, b.c, b.v) for b in bars]
        cfg = signals.validate({**signals.DEFAULT_CONFIG, **DP, "symbols": ["BTC-USD"], "fees": {}})
        fee, slip = signals.costs(cfg, "BTC-USD")
        trades = trend.backtest(bars, DP, fee, slip)
        self.assertIn("channel", {t["reason"] for t in trades})
        busy = set()
        for t in trades:
            i0 = next(i for i, b in enumerate(bars) if b.t == t["entry_t"])
            i1 = next(i for i, b in enumerate(bars) if b.t == t["exit_t"])
            busy |= set(range(i0 - 1, i1 + 1))
        k0 = next(k for k in range(60, len(bars)) if k - 1 not in busy)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "j.json"
            for k in range(k0, len(bars) + 1):
                signals.run_once(cfg, path, fetch=lambda s, r, k=k: bars[:k],
                                 now=lambda k=k: bars[k - 1].t + D + 180, log=lambda t: None)
            j = signals.load_journal(path)
        closed = [s for s in j["signals"] if s.get("r_net") is not None]
        expected = [t for t in trades if t["entry_t"] > bars[k0 - 1].t]
        self.assertGreater(len(expected), 5)
        self.assertEqual([(s["entry_t"], s["status"], s["r_net"]) for s in closed],
                         [(t["entry_t"], t["reason"], t["r_net"]) for t in expected])
        self.assertEqual(j["interval"], "1d")
        rows, counts = signals.drift(closed, j["markets"])
        self.assertEqual(counts["differs"], 0)
        self.assertGreaterEqual(counts["matched"], len(closed) - 1)


class ReviewFixes(unittest.TestCase):
    """One test per finding of the December 2026 code review."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "j.json"

    def run_range(self, cfg, bars, ks, fetch=None, log=None):
        msgs = []
        for k in ks:
            _, m = signals.run_once(cfg, self.path, fetch=fetch or (lambda s, r, k=k: bars[:k]),
                                    now=lambda k=k: at_close(bars, k), log=log or (lambda t: None))
            msgs += m
        return msgs

    def test_coins_under_a_cent_do_not_crash_and_score_exactly(self):
        bars = [trend.Bar(b.t, b.o * 1e-7, b.h * 1e-7, b.l * 1e-7, b.c * 1e-7, b.v) for b in walk()]
        cfg = config()
        self.run_range(cfg, bars, range(60, 301))
        j = signals.load_journal(self.path)
        closed = [x for x in j["signals"] if x.get("r_net") is not None]
        self.assertTrue(closed)
        self.assertTrue(all(x["atr"] > 0 and x["plan_stop"] > 0 for x in j["signals"]))
        bt = {t["entry_t"]: t["r_net"] for t in trend.backtest(bars, signals.rule_of(cfg), 0.25, 0.05)}
        self.assertTrue(all(bt.get(x["entry_t"]) == x["r_net"] for x in closed if x["entry_t"] in bt))
        self.assertIn("units", signals.size_line("SHIB-USD", 0.00001234, 0.00001134, 100))

    def test_a_daily_bar_always_closes_after_it_starts(self):
        utc = lambda *a: calendar.timegm(a)  # noqa: E731
        stamps = [utc(2026, 12, 15, h, m, 0) for h, m in ((0, 0), (1, 0), (4, 0), (5, 0), (14, 30), (21, 30), (23, 0))]
        for sym in ("XAUUSD=X", "BTC-EUR", "ETH-USDT", "GC=F", "GLD", "SPY", "BTC-USD"):
            for t in stamps:
                c = trend.bar_close_t(sym, "1d", t)
                self.assertGreater(c, t, (sym, t))
                self.assertLessEqual(c - t, 86400 + 3600, (sym, t))
        self.assertEqual(trend.bar_close_t("GC=F", "1d", utc(2026, 12, 16, 1, 0, 0)), utc(2026, 12, 16, 22, 0, 0))

    def test_a_failed_backtest_download_keeps_the_alerts(self):
        bars, cfg = walk(), config()

        def fetch(sym, rng, k):
            if rng == signals.BACKTEST_RANGE["1h"]:
                raise DataError("HTTP 429")
            return bars[:k]
        msgs = []
        for k in range(60, 200):
            _, m = signals.run_once(cfg, self.path, fetch=lambda s, r, k=k: fetch(s, r, k),
                                    now=lambda k=k: at_close(bars, k), log=lambda t: None)
            msgs += m
        j = signals.load_journal(self.path)
        self.assertEqual(len([x for x in msgs if x.startswith("SIGNAL BUY")]), len(j["signals"]))
        self.assertEqual(len([x for x in msgs if x.startswith("SIGNAL CLOSED")]),
                         len([x for x in j["signals"] if x.get("r_net") is not None]))
        m = j["markets"]["BTC-USD"]
        self.assertIsNone(m["error"])
        self.assertEqual(m["backtest_error"], "HTTP 429")

    def test_bad_data_and_odd_errors_stop_one_market_only(self):
        for bad in ('{"chart": {"result": [null]}}',
                    '{"chart": {"result": [{"timestamp": [1, 2], "indicators": {"quote": [{"open": null}]}}]}}'):
            with self.assertRaises(DataError):
                trend.parse_chart(bad, "X", "1h", now=10 ** 10)
        uneven = json.dumps({"chart": {"result": [{"timestamp": [3600, 7200, 10800],
                                                   "indicators": {"quote": [{"open": [1, 2, 3], "high": [1, 2],
                                                                             "low": [1, 2, 3], "close": [1, None, 3]}]}}]}})
        self.assertEqual([b.t for b in trend.parse_chart(uneven, "X", "1h", now=10 ** 10)], [3600])
        bars, cfg = walk(), config(symbols=["BTC-USD", "GC=F"])

        def fetch(sym, rng):
            if sym == "BTC-USD":
                raise RuntimeError("something odd")
            return bars[:100]
        signals.run_once(cfg, self.path, fetch=fetch, now=lambda: at_close(bars, 100), log=lambda t: None)
        m = signals.load_journal(self.path)["markets"]
        self.assertEqual(m["BTC-USD"]["error"], "RuntimeError: something odd")
        self.assertEqual(m["GC=F"]["last_bar"], bars[99].t)

    def test_the_loop_survives_a_failed_run(self):
        with mock.patch.object(signals, "run_once", side_effect=RuntimeError("boom")), \
                mock.patch("time.sleep", side_effect=KeyboardInterrupt), \
                mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["signals", "--loop", "--config", str(self.tmp / "none.json"),
                               "--journal", str(self.path)])
        self.assertEqual(rc, 0)
        self.assertIn("signal run failed: RuntimeError: boom", out.getvalue())

    def test_stale_data_does_not_repeat_signals(self):
        bars, cfg = walk(), config()
        for k in range(60, 200):
            self.run_range(cfg, bars, [k])
            if k % 10 == 0:                                # Yahoo answers with data 5 bars old
                self.run_range(cfg, bars, [k], fetch=lambda s, r, k=k: bars[:k - 5])
                self.assertIn("stale data", signals.load_journal(self.path)["markets"]["BTC-USD"]["warning"])
        ids = [x["id"] for x in signals.load_journal(self.path)["signals"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_a_restamped_daily_bar_is_still_scored(self):
        base = calendar.timegm((2025, 1, 6, 5, 0, 0))            # 00:00 New York, winter
        raw = walk(n=400)
        bars = [trend.Bar(base + i * D, b.o, b.h, b.l, b.c, b.v) for i, b in enumerate(raw)]
        cfg = signals.validate({**signals.DEFAULT_CONFIG, **DP, "symbols": ["GC=F"], "fees": {}})
        now = lambda k: trend.bar_close_t("GC=F", "1d", bars[k - 1].t) + 180  # noqa: E731
        k = 60
        while True:
            signals.run_once(cfg, self.path, fetch=lambda s, r, k=k: bars[:k], now=lambda k=k: now(k), log=lambda t: None)
            j = signals.load_journal(self.path)
            if any(x["status"] in ("pending", "open") for x in j["signals"]):
                break
            k += 1
        sig = next(x for x in j["signals"] if x["status"] in ("pending", "open"))
        moved = [dataclasses.replace(b, t=b.t + int(9.5 * 3600)) if b.t == sig["signal_t"] else b for b in bars]
        signals.run_once(cfg, self.path, fetch=lambda s, r: moved[:k + 3], now=lambda: now(k + 3), log=lambda t: None)
        after = next(x for x in signals.load_journal(self.path)["signals"] if x["id"] == sig["id"])
        self.assertNotEqual(after["status"], "missing")
        self.assertEqual(after["restamped"], [[sig["signal_t"], sig["signal_t"] + int(9.5 * 3600)]])

    def test_settings_that_could_never_work_are_refused(self):
        for bad in ({"interval": "1d", "trend_ema": 500}, {"target_r": 0, "exit_low": 0, "max_hold": 0}):
            with self.assertRaises(signals.SignalsError, msg=str(bad)):
                signals.validate({**signals.DEFAULT_CONFIG, **bad})
        bars = walk()
        signals.run_once(config(trend_ema=300), self.path, fetch=lambda s, r: bars[:150],
                         now=lambda: at_close(bars, 150), log=lambda t: None)
        self.assertIn("not enough for the 300-bar average", signals.load_journal(self.path)["markets"]["BTC-USD"]["error"])

    def test_drift_counts_trades_the_journal_missed(self):
        sigs = [{"id": "GC=F-1", "symbol": "GC=F", "signal_t": 1, "entry_t": 3601, "r_net": 2.0, "status": "target"}]
        m = {"GC=F": {"backtest_t": 10 ** 9, "backtest_trades": [[3601, "target", 2.0], [90000, "stop", -1.0]],
                      "backtest_rs": [[i, 1.0] for i in range(30)]}}
        rows, counts = signals.drift(sigs, m, started_t=100)
        self.assertEqual((counts["matched"], counts["missed by journal"]), (1, 1))
        g = signals.gate(sigs, 10 ** 9, "1d", started_t=100, markets=m)
        self.assertFalse(g["checks"][-1]["ok"])                                       # 1 of 2 is under 90%
        same_run = [dict(sigs[0], entry_t=777, closed_found_t=10 ** 9)]
        self.assertEqual(signals.drift(same_run, m)[1]["waiting"], 1)

    def test_scoring_uses_the_costs_the_signal_was_recorded_with(self):
        bars, cfg = walk(), config()
        self.run_range(cfg, bars, range(60, 100))
        j = signals.load_journal(self.path)
        sig = next(x for x in j["signals"] if x.get("r_net") is not None)
        res = signals._score(dict(sig, fee_pct=0.0, slip_pct=0.0), bars, signals.rule_of(cfg), 0.25, 0.05)
        self.assertEqual(res["cost_r"], 0.0)

    def test_text_with_one_trade_and_the_panel_with_odd_files(self):
        one = trend.summary([{"r_net": 1.0, "r_gross": 1.1, "cost_r": 0.1, "reason": "target"}])
        self.assertIn("no trades", trend.text("X", dict(one, days=10, trades_per_day=0.1),
                                              {"bar_t": 0, "close": 1.0, "signal": None, "breakout_high": None,
                                               "trend_ema": None, "trend": None}, {}, 0, 0))
        for content in ("[1, 2]", json.dumps({"version": 1, "interval": "5m", "signals": []})):
            self.path.write_text(content)
            self.assertFalse(web.signals_view(self.path)["available"])


class Command(unittest.TestCase):
    def test_signals_once_without_telegram(self):
        bars = walk()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(signals, "yahoo", lambda sym, rng, interval: bars), \
                mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["signals", "--config", str(Path(d) / "none.json"),
                               "--journal", str(Path(d) / "j.json")])
            self.assertEqual(rc, 0)
            self.assertIn("Telegram is not set up", out.getvalue())
            self.assertIn("BTC-USD: 300 bars", out.getvalue())
            self.assertTrue((Path(d) / "j.json").exists())


if __name__ == "__main__":
    unittest.main()
