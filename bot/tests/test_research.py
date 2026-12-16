"""Tests for the second audit: budget cap and committed cash, candidate list and listed
check, halt (missing bars) skip, history download and cache, the portfolio backtest,
gate split, period stability, Monte Carlo, exit variants and the robustness grid.
Synthetic bars with known outcomes; no network."""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import (candidates, config, data, history, live, market_calendar as mc,  # noqa: E402
                 research, runner, state as st, store as store_module, strategy)
from bot.broker import BrokerError  # noqa: E402

BASE = config.load(ROOT / "bot" / "config.example.json")
AUTO = dict(BASE, approval_required=False, check_spread=False)
FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"


def trading_days(start, n):
    out, d = [], start
    while len(out) < n:
        if mc.trading_day(d)[0] and mc.day_times(d, BASE)["close"] == time(16, 0):
            out.append(d)
        d += timedelta(days=1)
    return out


def day_bars(day, win, base=5000, gap_at=None):
    """A full regular session for one synthetic day, as Alpaca bar dicts (dollars).
    Range 49.30-50.70, breakout close 50.80 on the 09:50 bar, then a run to the 3R target
    (win) or a drop through the midpoint stop (loss). Prices in cents offset by `base`."""
    def bar(h, m, o, hi, lo, c, v):
        t = mc.at_ny(day, time(h, m)).astimezone(timezone.utc)
        k = (base - 5000) / 100
        return {"t": t.isoformat().replace("+00:00", "Z"), "o": o + k, "h": hi + k, "l": lo + k,
                "c": c + k, "v": v, "n": 10, "vw": c + k}
    rows = [bar(9, 30, 50.0, 50.70, 49.80, 50.2, 100000),
            bar(9, 35, 50.2, 50.60, 49.30, 49.9, 100000),
            bar(9, 40, 49.9, 50.50, 49.60, 50.3, 100000),
            bar(9, 45, 50.3, 50.60, 50.10, 50.4, 80000),
            bar(9, 50, 50.4, 50.85, 50.30, 50.8, 200000)]
    t = mc.at_ny(day, time(9, 55))
    path = [51.4, 52.4, 53.5, 53.6] if win else [50.6, 50.2, 49.8, 49.7]
    price = 50.8
    while t.time() < time(16, 0):
        nxt = path.pop(0) if path else price
        hi, lo = max(price, nxt) + 0.05, min(price, nxt) - 0.05
        rows.append(bar(t.hour, t.minute, price, hi, lo, nxt, 90000))
        price = nxt
        t += timedelta(minutes=5)
    if gap_at:
        rows = [r for r in rows if not r["t"].startswith(
            mc.at_ny(day, gap_at).astimezone(timezone.utc).isoformat()[:16])]
    return rows


class FakeDataBroker:
    """bars() pages through synthetic history, 300 bars a page."""

    def __init__(self, by_symbol, refuse_sip=()):
        self.by_symbol = by_symbol
        self.refuse_sip = set(refuse_sip)
        self.calls = []

    def bars(self, symbol, start_iso, end_iso, page_token=None, feed="sip", timeframe="5Min"):
        self.calls.append((symbol, feed, page_token))
        if feed == "sip" and symbol in self.refuse_sip:
            raise BrokerError("GET bars -> HTTP 403: subscription does not permit querying recent SIP data")
        rows = [r for r in self.by_symbol.get(symbol, []) if start_iso <= r["t"] < end_iso]
        i = int(page_token or 0)
        page = rows[i:i + 300]
        nxt = str(i + 300) if i + 300 < len(rows) else None
        return {"bars": page, "symbol": symbol, "next_page_token": nxt}


def build_history(tmp, symbols_wins, days, refuse_sip=()):
    by_symbol = {}
    for sym, pattern in symbols_wins.items():
        rows = []
        for i, d in enumerate(days):
            rows += day_bars(d, pattern[i % len(pattern)])
        by_symbol[sym] = rows
    b = FakeDataBroker(by_symbol, refuse_sip)
    now = datetime(2027, 6, 1, 20, tzinfo=timezone.utc)
    summary = history.download(b, list(symbols_wins), days[0], days[-1], now, cache_dir=tmp)
    return b, summary


# ----- budget and committed cash ------------------------------------------------------------

class Budget(unittest.TestCase):
    def test_paper_account_is_capped_at_the_budget(self):
        class BigBroker:
            def account(self):
                return {"equity_c": 10_000_000, "cash_c": 10_000_000, "buying_power_c": 20_000_000,
                        "trading_blocked": False, "multiplier": 2}

            def positions(self):
                return []

        s = store_module.Store(":memory:")
        sent = []
        lv = live.Live(AUTO, s, st.StateManager(s), BigBroker(), ["TSLA"],
                       send=lambda t: (sent.append(t), (True, "ok"))[1],
                       fetch=lambda sym: None,
                       clock=lambda: mc.at_ny(date(2026, 10, 19), time(8, 30, 5)).astimezone(timezone.utc))
        lv.tick()
        self.assertEqual(lv.equity[date(2026, 10, 19)], (500000, 500000))
        self.assertTrue(any("allows margin (2x)" in t for t in sent))
        s.close()

    def test_committed_cash_counts_fills_working_and_waiting_orders(self):
        s = store_module.Store(":memory:")
        states = st.StateManager(s)
        sid = states.open_day("2026-10-19", "paper", datetime(2026, 10, 19, 13, tzinfo=timezone.utc))
        now = datetime(2026, 10, 19, 15, tzinfo=timezone.utc)
        for i, status in enumerate(("FILLED", "SUBMITTED", "AWAITING_APPROVAL", "REJECTED")):
            cid = states.add_candidate(sid, f"T{i}")
            s.add_order(f"o{i}", cid, "buy", 10, 1000, 900, 1300, status, now)
        s.add_fill("o0", now, 1010, 10)
        self.assertEqual(states.committed_cash_cents(sid), 10100 + 10000 + 10000)
        self.assertEqual(states.committed_cash_cents(sid, exclude_order="o1"), 20100)
        s.close()


# ----- candidates and listed check ---------------------------------------------------------

class Candidates(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def scan(self, as_of, hits):
        p = self.tmp / "watchlist.json"
        p.write_text(json.dumps({"created_by": "trader-scanner", "mode": "daily",
                                 "as_of": f"{as_of} close", "hits": hits}))
        return p

    def test_scan_must_be_from_the_previous_trading_day(self):
        hits = [{"symbol": "NVDA", "setups": ["breakout_20d"]}]
        p = self.scan("2026-10-16", hits)                       # Friday, for Monday 10-19
        got, note = candidates.load_scan(p, date(2026, 10, 19))
        self.assertEqual([h["symbol"] for h in got], ["NVDA"])
        got, note = candidates.load_scan(p, date(2026, 10, 20))
        self.assertIsNone(got)
        self.assertIn("ignored", note)
        self.assertIsNone(candidates.load_scan(self.tmp / "none.json", date(2026, 10, 19))[0])

    def test_pick_filters_setups_dedupes_and_caps(self):
        hits = [{"symbol": "NVDA", "setups": ["breakout_20d"]}, {"symbol": "AMD", "setups": ["oversold"]},
                {"symbol": "TSLA", "setups": ["bull_flag"]}, {"symbol": "META", "setups": ["bull_flag"]}]
        cfg = dict(BASE, candidates_source="both", watchlist=["TSLA"], max_candidates=3,
                   scanner_setups=["breakout_20d", "bull_flag"])
        syms, notes = candidates.pick(cfg, hits)
        self.assertEqual(syms, ["TSLA", "NVDA", "META"])
        cfg["max_candidates"] = 2
        syms, notes = candidates.pick(cfg, hits)
        self.assertEqual(syms, ["TSLA", "NVDA"])
        self.assertTrue(any("left out" in n for n in notes))
        self.assertEqual(candidates.pick(dict(BASE, watchlist=["TSLA"]), hits)[0], ["TSLA"])

    def test_listed_check(self):
        u = self.tmp / "universe.txt"
        u.write_text("A|Agilent Technologies, Inc. Common Stock\nTSLA|Tesla, Inc. Common Stock\n")
        uni = candidates.load_universe(u)
        self.assertTrue(candidates.listed("tsla", uni)[0])
        self.assertFalse(candidates.listed("SPYX", uni)[0])
        self.assertTrue(candidates.listed("ANY", None)[0])

    def test_config_checks_scanner_setups(self):
        raw = json.loads((ROOT / "bot" / "config.example.json").read_text())
        with self.assertRaises(config.ConfigError):
            config.validate(dict(raw, scanner_setups=["moonshot"]))
        with self.assertRaises(config.ConfigError):
            config.validate(dict(raw, candidates_source="everything"))


class LiveCandidates(unittest.TestCase):
    def test_scanner_list_and_unlisted_skip_at_0830(self):
        s = store_module.Store(":memory:")
        sent = []

        class B:
            def account(self):
                return {"equity_c": 500000, "cash_c": 500000, "buying_power_c": 500000,
                        "trading_blocked": False}

            def positions(self):
                return []

        cfg = dict(AUTO, candidates_source="both", scanner_setups=["breakout_20d"])
        lv = live.Live(cfg, s, st.StateManager(s), B(), ["TSLA"],
                       send=lambda t: (sent.append(t), (True, "ok"))[1], fetch=lambda sym: None,
                       clock=lambda: mc.at_ny(date(2026, 10, 19), time(8, 30, 5)).astimezone(timezone.utc),
                       scan_fn=lambda d: ([{"symbol": "NVDA", "setups": ["breakout_20d"]},
                                           {"symbol": "ZZZZ", "setups": ["breakout_20d"]}], "scan ok"),
                       universe={"TSLA", "NVDA"})
        lv.tick()
        self.assertEqual(sorted(lv.runners[date(2026, 10, 19)]), ["NVDA", "TSLA"])
        self.assertTrue(any("ZZZZ skipped today: not in the listed" in t for t in sent))
        s.close()


# ----- halt: missing bars ----------------------------------------------------------------------

class MissingBars(unittest.TestCase):
    def test_missing_bar_today_skips_the_candidate(self):
        import dataclasses
        chart = data.load_file(FIXTURE, "TSLA")
        gap = chart.bars[5].start
        gapped = dataclasses.replace(chart, bars=tuple(b for b in chart.bars if b.start != gap),
                                     missing=(gap,))
        s = store_module.Store(":memory:")
        states = st.StateManager(s)
        day = date(2026, 10, 19)
        sid = states.open_day(day.isoformat(), "paper", mc.at_ny(day, time(9, 30)).astimezone(timezone.utc))
        r = runner.DayRunner("TSLA", AUTO, s, states, None, sid, 500000, 500000)
        res = r.step(mc.at_ny(day, time(10, 35)).astimezone(timezone.utc), gapped)
        self.assertIn("possible trading halt", res["skipped"])
        self.assertEqual(states.state_of(r.cid), st.SKIPPED)      # not yet armed at its first look
        s.close()


# ----- history ---------------------------------------------------------------------------------

class History(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.days = trading_days(date(2026, 3, 2), 12)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_download_pages_caches_and_falls_back_to_iex(self):
        b, summary = build_history(self.tmp, {"AAA": [True], "BBB": [False]}, self.days, refuse_sip={"BBB"})
        self.assertGreater(summary["bars"], 12 * 78)
        self.assertEqual(summary["feeds"], ["iex", "sip"])
        self.assertTrue(any(c[2] for c in b.calls))                 # paged
        calls = len(b.calls)
        history.download(b, ["AAA"], self.days[0], self.days[-1],
                         datetime(2027, 6, 1, tzinfo=timezone.utc), cache_dir=self.tmp)
        self.assertEqual(len(b.calls), calls)                       # complete months are cached
        self.assertEqual(history.coverage(self.tmp)["AAA"]["months"], 1)

    def test_load_builds_session_charts_and_stats(self):
        build_history(self.tmp, {"AAA": [True]}, self.days)
        h = history.load(["AAA"], self.days[6], self.days[-1], cache_dir=self.tmp)
        self.assertEqual(len(h["days"]), 6)
        day, charts = h["days"][0]
        c = charts["AAA"]
        self.assertEqual(mc.to_ny(c.bars[0].start).time(), time(9, 30))
        self.assertEqual(len(c.bars), 78)
        self.assertEqual(c.missing, ())
        st_ = h["stats"][("AAA", day)]
        self.assertEqual(st_["avg_volume"], 100000 * 3 + 80000 + 200000 + 90000 * 73)


# ----- research ------------------------------------------------------------------------------------

class Research(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.days = trading_days(date(2026, 1, 5), 70)
        # AAA wins 2 of every 5 days; BBB the same days as AAA, a step later in the pattern
        build_history(cls.tmp, {"AAA": [True, False, True, False, False],
                                "BBB": [False, True, False, False, True]}, cls.days)
        cls.hist = history.load(["AAA", "BBB"], cls.days[8], cls.days[-1], cache_dir=cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_strategy_triggers_on_the_synthetic_day(self):
        day, charts = self.hist["days"][0]
        now = mc.at_ny(day, time(9, 55)).astimezone(timezone.utc)
        dec = strategy.evaluate(runner.completed(charts["AAA"], now), AUTO, now)
        self.assertEqual(dec.status, "triggered")

    def test_two_signals_one_bar_share_the_cash(self):
        day, charts = self.hist["days"][0]
        out = research.simulate_day(day, charts, AUTO, 500000)
        self.assertEqual(len(out["trades"]), 1)                    # the second does not fit the cash
        self.assertIn("cash buffer", out["skipped"]["BBB"])

    def test_loss_limit_is_shared_across_tickers(self):
        cfg = dict(AUTO, max_order_usd=2000.0, max_loss_per_trade_usd=30.0, max_daily_loss_usd=40.0)
        day = next(d for d, ch in self.hist["days"])
        out = research.simulate_day(day, self.hist["days"][0][1], cfg, 500000)
        self.assertEqual(len(out["trades"]), 1)                   # one $30 risk fits, two do not
        self.assertIn("daily loss", out["skipped"]["BBB"])         # open risk counts toward the limit

    def test_report_numbers(self):
        rep = research.report(self.hist, AUTO, symbols=["AAA", "BBB"], runs=300)
        sm = rep["summary"]
        self.assertGreater(sm["trades"], 40)
        self.assertGreater(sm["avg_r"], 0)
        self.assertIn(rep["gate"]["passed"], (True, False))
        self.assertTrue(any("historical trades" in f or "100" in f for f in rep["gate"]["failures"]))
        self.assertEqual(rep["periods"]["total"], len(rep["periods"]["rows"]))
        self.assertTrue(rep["monte_carlo"]["available"])
        self.assertLessEqual(rep["monte_carlo"]["max_drawdown_pct"]["p50"],
                             rep["monte_carlo"]["max_drawdown_pct"]["p95"])
        self.assertEqual(set(rep["variants"]), set(research.VARIANTS))
        self.assertFalse(rep["data"]["volume_floor_applied"] and rep["data"]["feeds"] != ["sip"])
        json.dumps(rep)                                            # the report is JSON-ready

    def test_monte_carlo_is_repeatable(self):
        trades = [{"pnl_c": p} for p in (1500, -500, -500, 1500, -500) * 4]
        a = research.monte_carlo(trades, 500000, runs=200, seed=3)
        b = research.monte_carlo(trades, 500000, runs=200, seed=3)
        self.assertEqual(a, b)
        self.assertFalse(research.monte_carlo(trades[:5], 500000)["available"])


class ExitVariants(unittest.TestCase):
    PLAN = strategy.Plan(symbol="X", entry_c=10000, limit_c=10005, stop_c=9900, target_c=10300,
                         risk_c=100, target_r=3.0, widened_stop=False,
                         trigger_bar=datetime(2026, 3, 2, 15, tzinfo=timezone.utc),
                         flat_by=datetime(2026, 3, 2, 20, 55, tzinfo=timezone.utc))

    def bars(self, path):
        t0 = mc.at_ny(date(2026, 3, 2), time(10, 0)).astimezone(timezone.utc)
        out, prev = [], 10000
        for i, (hi, lo, c) in enumerate(path):
            out.append(data.Bar(t0 + timedelta(minutes=5 * i), prev, hi, lo, c, 1000, "t"))
            prev = c
        return out

    def test_breakeven_turns_a_round_trip_into_a_scratch(self):
        bars = self.bars([(10120, 10010, 10100), (10100, 9890, 9900)])   # +1.2R then the stop
        base = research.exit_legs(self.PLAN, bars, time(15, 55), 10, "base")
        be = research.exit_legs(self.PLAN, bars, time(15, 55), 10, "breakeven_1r")
        self.assertEqual(base[0][2], "stop")
        self.assertEqual((be[0][1], be[0][2]), (10000, "breakeven"))

    def test_partial_takes_half_at_one_and_a_half_r(self):
        bars = self.bars([(10160, 10050, 10150), (10310, 10140, 10300)])
        legs = research.exit_legs(self.PLAN, bars, time(15, 55), 10, "partial_1_5r")
        self.assertEqual([(q, p, r) for q, p, r, _ in legs], [(5, 10150, "partial"), (5, 10300, "target")])

    def test_stop_wins_when_one_bar_touches_both(self):
        bars = self.bars([(10200, 9890, 9950)])
        legs = research.exit_legs(self.PLAN, bars, time(15, 55), 10, "partial_1_5r")
        self.assertEqual(legs[0][2], "stop")


class Grid(unittest.TestCase):
    def test_grid_stays_inside_the_allowed_range(self):
        v = research.grid_values(AUTO)
        self.assertEqual(v["target_r"], [2.5, 3.0, 3.5])
        self.assertIn(AUTO["trigger_buffer_pct"], v["trigger_buffer_pct"])
        self.assertTrue(all(x >= AUTO["min_reward_risk"] for x in v["target_r"]))


if __name__ == "__main__":
    unittest.main()


# ----- flatten records the trade; the report carries the drift check ------------------------

class FlattenAndDrift(unittest.TestCase):
    def setUp(self):
        from bot.tests.test_plan_gaps import FakeBroker, Sender
        self.tmp = Path(tempfile.mkdtemp())
        self.store = store_module.Store(self.tmp / "bot.db")
        self.states = st.StateManager(self.store)

        class B(FakeBroker):
            def close_position(self, symbol):
                self.closed.append(symbol)
                return "close-1"

            def order(self, broker_id):
                if broker_id == "close-1":
                    return {"id": "close-1", "status": "filled", "filled_qty": 6, "filled_avg_c": 37000}
                return super().order(broker_id)

        self.broker = B()
        self.sender = Sender()
        self.chart = data.load_file(FIXTURE, "TSLA")
        self.now = [None]
        self.live = live.Live(AUTO, self.store, self.states, self.broker, ["TSLA"], send=self.sender,
                              fetch=lambda sym: self.chart, clock=lambda: self.now[0],
                              state_dir=self.tmp / "state")

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def at(self, h, m, s=0):
        self.now[0] = mc.at_ny(date(2026, 10, 19), time(h, m, s)).astimezone(timezone.utc)
        self.live.tick()

    def test_flatten_close_is_recorded_and_reported(self):
        self.at(8, 30, 5)
        self.at(10, 35, 3)
        self.broker.status = "filled"
        self.broker.positions_list = [{"symbol": "TSLA", "qty": 6}]
        self.at(10, 35, 20)
        self.at(15, 55, 5)
        trades = self.store.list_trades()
        self.assertEqual(len(trades), 1)
        self.assertEqual((trades[0]["exit_reason"], trades[0]["qty"]), ("flatten", 6))
        self.assertTrue(self.sender.has("FLATTEN TSLA: out $370.00"))
        self.at(16, 5, 5)
        report = next(t for t in self.sender.texts if t.startswith("Daily report"))
        self.assertIn("- TSLA 6 sh, flatten", report)
        self.assertIn("DRIFT CHECK (live vs replay): 1 ticker(s), 0 unexplained", report)
        self.assertTrue((self.tmp / "state" / "drift" / "2026-10-19.json").exists())

    def test_restart_after_flatten_still_finds_the_close(self):
        self.at(8, 30, 5)
        self.at(10, 35, 3)
        self.broker.status = "filled"
        self.at(10, 35, 20)
        real = self.broker.order
        self.broker.order = lambda bid: ({"id": bid, "status": "new", "filled_qty": 0, "filled_avg_c": None}
                                         if bid == "close-1" else real(bid))
        self.at(15, 55, 5)
        self.assertEqual(self.store.list_trades(), [])             # the close has not filled yet
        self.broker.order = real
        self.live = live.Live(AUTO, self.store, self.states, self.broker, ["TSLA"], send=self.sender,
                              fetch=lambda sym: self.chart, clock=lambda: self.now[0])
        self.at(15, 57, 0)
        self.assertEqual(self.store.list_trades()[0]["exit_reason"], "flatten")


class DriftRows(unittest.TestCase):
    def test_explained_and_unexplained_differences(self):
        import dataclasses
        from bot import drift
        tmp = Path(tempfile.mkdtemp())
        try:
            days = trading_days(date(2026, 3, 2), 8)
            build_history(tmp, {"AAA": [True], "BBB": [True]}, days)
            h = history.load(["AAA", "BBB"], days[-1], days[-1], cache_dir=tmp)
            day, charts = h["days"][0]
            cut = mc.at_ny(day, time(9, 50)).astimezone(timezone.utc)
            charts["BBB"] = dataclasses.replace(charts["BBB"], bars=tuple(b for b in charts["BBB"].bars
                                                                         if b.start < cut))
            s = store_module.Store(":memory:")
            states = st.StateManager(s)
            sid = states.open_day(day.isoformat(), "paper", cut)
            a = states.add_candidate(sid, "AAA")
            for to in (st.ARMED, st.SIGNAL, st.RISK_CHECK):
                states.move(a, to)
            states.move(a, st.BLOCKED, skip_reason="spread 0.5% is wider than 0.1%")
            b = states.add_candidate(sid, "BBB")
            for to in (st.ARMED, st.SIGNAL, st.RISK_CHECK, st.SUBMITTED, st.OPEN_POSITION):
                states.move(b, to)
            s.add_order("o-b", b, "buy", 10, 5083, 5000, 5320, "FILLED", cut)
            s.add_fill("o-b", cut, 5083, 10)
            res = drift.check(s, sid, day, charts, AUTO, 500000, {"AAA": a, "BBB": b})
            by = {r["ticker"]: r for r in res["rows"]}
            self.assertEqual(by["AAA"]["status"], "explained")
            self.assertEqual(by["BBB"]["status"], "unexplained")
            self.assertIn("live traded, replay did not", by["BBB"]["detail"])
            self.assertIn("1 unexplained", drift.text(res))
            s.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ResearchView(unittest.TestCase):
    def test_reads_report_drift_and_cache(self):
        from bot import web
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "state" / "drift").mkdir(parents=True)
            (tmp / "state" / "research.json").write_text(json.dumps({"summary": {"trades": 3}, "trades": [1, 2]}))
            for d in ("2026-12-14", "2026-12-15"):
                (tmp / "state" / "drift" / f"{d}.json").write_text(json.dumps({"day": d, "rows": []}))
            (tmp / "hist" / "TSLA").mkdir(parents=True)
            (tmp / "hist" / "TSLA" / "2026-11.json").write_text("{}")
            v = web.research_view(tmp / "state", tmp / "hist")
            self.assertEqual(v["report"], {"summary": {"trades": 3}})        # trades left out
            self.assertEqual([d["day"] for d in v["drift"]], ["2026-12-15", "2026-12-14"])
            self.assertEqual(v["history"]["TSLA"]["months"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class CalendarHistory(unittest.TestCase):
    def test_2025_is_covered_for_backtests(self):
        self.assertTrue(mc.trading_day(date(2025, 12, 1))[0])
        self.assertFalse(mc.trading_day(date(2025, 1, 9))[0])               # NYSE closed (mourning)
        self.assertEqual(mc.day_times(date(2025, 11, 28), BASE)["flat_by"], time(12, 55))
