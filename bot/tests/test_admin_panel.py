"""Admin panel tests: live view, execution quality, decisions, gate, audit, broker view,
system info, and the dashboard emergency stop. No network: charts come from the fixture."""
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import config, control, data, market_calendar as mc  # noqa: E402
from bot import state as st, store as store_module, web  # noqa: E402
from bot.broker import BrokerError  # noqa: E402

CFG = config.load(ROOT / "bot" / "config.example.json")
FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
DAY = date(2026, 10, 19)


def ny(h, m, d=DAY):
    return mc.at_ny(d, time(h, m)).astimezone(timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"
        self.s = store_module.Store(self.db)
        self.m = st.StateManager(self.s)
        self.sid = self.m.open_day(DAY.isoformat(), "paper", ny(8, 30))

    def tearDown(self):
        self.s.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def position(self, ticker, entry, stop, target, qty, status="FILLED", signal=None, fill=None):
        cid = self.m.add_candidate(self.sid, ticker)
        self.m.move(cid, st.ARMED, range_high=entry / 100, range_low=stop / 100)
        g = self.s.add_signal(cid, ny(10, 35), signal or entry, 1.6, "TRIGGER")
        self.s.add_risk_check(g, "daily_loss", "PASS", None, ny(10, 35))
        for x in (st.SIGNAL, st.RISK_CHECK, st.SUBMITTED):
            self.m.move(cid, x)
        oid = f"o-{cid}"
        self.s.add_order(oid, cid, "buy", qty, entry, stop, target, status, ny(10, 35))
        if status == "FILLED":
            self.m.move(cid, st.OPEN_POSITION)
            self.s.add_fill(oid, ny(10, 35) + timedelta(seconds=40), fill or entry, qty)
        return cid


class LiveView(Base):
    def test_candles_range_and_open_pnl_from_the_recorded_day(self):
        self.position("TSLA", 36594, 35832, 38804, 6)
        chart = data.load_file(FIXTURE, "TSLA")
        items = web.live_view(self.db, CFG, ny(11, 0), {"TSLA": chart, "NVDA": "DataError: no data"})
        tsla = {i["symbol"]: i for i in items}["TSLA"]
        self.assertTrue(tsla["showing_today"])
        self.assertEqual(len(tsla["bars"]), 16)
        self.assertEqual(tsla["candidate"]["state"], "OPEN_POSITION")
        self.assertIsNotNone(tsla["range"])
        pos = tsla["position"]
        last = chart.bars[-1].close_c
        self.assertEqual(pos["unrealized"], round((last - 36594) * 6 / 100, 2))
        self.assertAlmostEqual(pos["r_now"], round((last - 36594) / (36594 - 35832), 2))
        self.assertEqual({i["symbol"]: i for i in items}["NVDA"]["error"], "DataError: no data")


class Execution(Base):
    def test_slippage_latency_and_fill_rate(self):
        self.position("TSLA", 10000, 9900, 10300, 10, signal=10000, fill=10005)   # +5 bps
        self.position("NVDA", 20000, 19800, 20600, 5, status="REJECTED")
        ex = web.execution_quality(self.db)
        self.assertEqual((ex["orders_sent"], ex["filled"], ex["rejected"]), (2, 1, 1))
        self.assertEqual(ex["fill_rate"], 0.5)
        self.assertEqual(ex["avg_slippage_bps"], 5.0)
        self.assertEqual(ex["median_signal_to_fill_s"], 40)


class Decisions(Base):
    def test_funnel_blocks_and_skip_reasons(self):
        self.position("TSLA", 10000, 9900, 10300, 10)
        cid = self.m.add_candidate(self.sid, "AAPL")
        self.m.move(cid, st.SKIPPED, skip_reason="range 3.40% wider than 3.0%")
        cid2 = self.m.add_candidate(self.sid, "AMD")
        self.m.move(cid2, st.ARMED, range_high=50.0, range_low=49.0)
        g = self.s.add_signal(cid2, ny(11, 0), 5010, 1.3, "TRIGGER")
        self.s.add_risk_check(g, "kill_switch", "PASS", None, ny(11, 0))
        self.s.add_risk_check(g, "trade_count", "BLOCK", "3 trades already", ny(11, 0))
        self.m.move(cid2, st.SIGNAL)
        self.m.move(cid2, st.RISK_CHECK)
        self.m.move(cid2, st.BLOCKED)
        d = web.decisions(self.db)
        steps = {f["step"]: f["n"] for f in d["funnel"]}
        self.assertEqual(steps["Watched"], 3)
        self.assertEqual(steps["Range valid (armed or later)"], 2)
        self.assertEqual(steps["Signal fired"], 2)
        self.assertEqual(steps["Passed risk, order sent"], 1)
        self.assertEqual(d["risk_blocks"], [{"rule": "trade_count", "n": 1}])
        self.assertEqual(d["skip_reasons"][0]["reason"], "range #% wider than #%")
        amd = [x for x in d["signals"] if x["ticker"] == "AMD"][0]
        self.assertEqual(amd["blocked_by"], "trade_count")


class Gate(Base):
    def test_gate_reports_progress_and_fails_with_few_trades(self):
        cid = self.position("TSLA", 10000, 9900, 10300, 10)
        self.s.add_trade(cid, 10000, 10300, 10, "target", ny(12, 0), r_multiple=3.0)
        g = web.stage_gate(self.db)
        self.assertFalse(g["passed"])
        self.assertEqual(g["checks"][0]["value"], 1)
        self.assertEqual(g["checks"][0]["progress"], 0.01)
        self.assertTrue(any("100" in f for f in g["failures"]))


class Audit(Base):
    def test_search_and_pages(self):
        for i in range(7):
            self.s.add_event(self.sid, ny(10, i), "SIGNAL", {"ticker": "TSLA", "i": i})
        self.s.add_event(self.sid, ny(11, 0), "KILL", {"action": "stop"})
        a = web.audit(self.db, None, page=1, per_page=5)
        self.assertEqual((a["total"], len(a["events"])), (8, 5))
        self.assertEqual(a["events"][0]["event"], "KILL")               # newest first
        self.assertEqual(len(web.audit(self.db, None, page=2, per_page=5)["events"]), 3)
        self.assertEqual(web.audit(self.db, "KILL")["total"], 1)


class Broker(Base):
    class Fake:
        def __init__(self, held, fail=False):
            self.held, self.fail = held, fail

        def account(self):
            if self.fail:
                raise BrokerError("broker returned 503")
            return {"equity_c": 500000, "cash_c": 400000, "buying_power_c": 800000, "trading_blocked": False}

        def positions(self):
            return [{"symbol": s, "qty": q, "avg_entry_c": 10000, "market_value_c": 10000 * q}
                    for s, q in self.held.items()]

    def test_no_keys_means_not_connected(self):
        self.assertFalse(web.broker_view(self.db, None, ny(11, 0))["connected"])

    def test_agreement_and_mismatch(self):
        self.position("TSLA", 10000, 9900, 10300, 10)
        ok = web.broker_view(self.db, self.Fake({"TSLA": 10}), ny(11, 0))
        self.assertEqual(ok["mismatches"], [])
        self.assertEqual(ok["account"]["cash"], 4000.0)
        bad = web.broker_view(self.db, self.Fake({"TSLA": 4, "AMD": 1}), ny(11, 0))
        self.assertEqual(len(bad["mismatches"]), 2)

    def test_broker_error_is_reported_not_raised(self):
        out = web.broker_view(self.db, self.Fake({}, fail=True), ny(11, 0))
        self.assertFalse(out["connected"])
        self.assertIn("503", out["message"])


class System(Base):
    def test_sysinfo_names_files_without_paths(self):
        info = web.sysinfo(self.db, ROOT / "bot" / "config.example.json", ny(9, 0), ny(10, 0))
        self.assertEqual(info["database_file"], "bot.db")
        self.assertEqual(info["dashboard_uptime_s"], 3600)
        self.assertEqual(info["schema_version"], 3)
        self.assertNotIn(str(self.tmp), str(info))


class EmergencyStop(Base):
    def test_stop_sets_one_manual_halt_and_start_clears_it(self):
        ok, msg = control.dashboard_stop(self.s, self.m, ny(11, 0))
        self.assertTrue(ok)
        self.assertTrue(any(h["reason"] == control.DASHBOARD_KILL_REASON
                            for h in self.m.active_halts(self.sid)))     # blocks every entry
        ok2, msg2 = control.dashboard_stop(self.s, self.m, ny(11, 1))
        self.assertIn("already", msg2)
        self.assertEqual(len(self.s.open_halts(kind="manual")), 1)
        ctl = control.Controller(self.s, self.m, None, "1", self.sid, CFG, lambda: ny(11, 5))
        reply = ctl.handle("/start", "1")
        self.assertIn("Kill switch OFF", reply)
        self.assertEqual(self.s.open_halts(kind="manual"), [])

    def test_start_does_not_clear_a_reconciliation_halt(self):
        from bot import reconcile
        self.m.set_halt(self.sid, reconcile.REASON_RECON, ny(11, 0), kind="manual")
        ctl = control.Controller(self.s, self.m, None, "1", self.sid, CFG, lambda: ny(11, 5))
        self.assertIn("not cleared", ctl.handle("/start", "1"))
        self.assertEqual(len(self.s.open_halts(kind="manual")), 1)

    def test_no_session_today_refuses(self):
        ok, msg = control.dashboard_stop(self.s, self.m, ny(11, 0, date(2026, 10, 20)))
        self.assertFalse(ok)
        self.assertIn("not opened", msg)


if __name__ == "__main__":
    unittest.main()
