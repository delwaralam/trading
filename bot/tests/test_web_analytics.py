"""Tests for the advanced dashboard views in bot/web.py and the read methods in bot/store.py."""
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import backtest, market_calendar as mc, state as st, store as store_module, web  # noqa: E402

CFG = {"max_trades_per_day": 3, "max_daily_loss_usd": 150, "max_consecutive_losses": 2}


def utc(day, h, m):
    return mc.at_ny(day, time(h, m)).astimezone(timezone.utc)


class Views(unittest.TestCase):
    """Three trades over two days: +$60 (TSLA target), -$30 (NVDA stop) on day 1; +$12 on day 2."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"
        s = store_module.Store(self.db)
        m = st.StateManager(s)
        self.d1, self.d2 = date(2026, 12, 14), date(2026, 12, 15)
        s1 = m.open_day(self.d1.isoformat(), "paper", utc(self.d1, 8, 30))
        s2 = m.open_day(self.d2.isoformat(), "paper", utc(self.d2, 8, 30))
        self.cids = []
        for sid, day, tk, entry, ex, why, r, h in [
                (s1, self.d1, "TSLA", 10000, 10300, "target", 3.0, 10),
                (s1, self.d1, "NVDA", 20000, 19850, "stop", -1.0, 11),
                (s2, self.d2, "TSLA", 10000, 10060, "flat_by", 0.6, 15)]:
            cid = m.add_candidate(sid, tk)
            m.move(cid, st.ARMED, range_high=entry / 100, range_low=(entry - 200) / 100)
            sig = s.add_signal(cid, utc(day, 9, 50), entry, 1.5, "TRIGGER")
            s.add_risk_check(sig, "daily_loss", "PASS", None, utc(day, 9, 50))
            for x in (st.SIGNAL, st.RISK_CHECK, st.SUBMITTED, st.OPEN_POSITION):
                m.move(cid, x)
            oid = f"o-{cid}"
            s.add_order(oid, cid, "buy", 20, entry, entry - 100, entry + 300, "FILLED", utc(day, 9, 50))
            s.add_fill(oid, utc(day, 9, 51), entry, 20)
            s.add_trade(cid, entry, ex, 20, why, utc(day, h, 0), r_multiple=r)
            m.move(cid, st.CLOSED)
            self.cids.append(cid)
        # an open position and a working order on day 2
        cid = m.add_candidate(s2, "AMD")
        m.move(cid, st.ARMED, range_high=50.0, range_low=49.0)
        for x in (st.SIGNAL, st.RISK_CHECK, st.SUBMITTED, st.OPEN_POSITION):
            m.move(cid, x)
        s.add_order(f"o-{cid}", cid, "buy", 10, 5000, 4950, 5150, "FILLED", utc(self.d2, 10, 0))
        cid2 = m.add_candidate(s2, "META")
        m.move(cid2, st.ARMED, range_high=50.0, range_low=49.0)
        for x in (st.SIGNAL, st.RISK_CHECK, st.SUBMITTED):
            m.move(cid2, x)
        s.add_order(f"o-{cid2}", cid2, "buy", 5, 5000, 4950, 5150, "SUBMITTED", utc(self.d2, 10, 5))
        m.set_halt(s1, "2 losses in a row", utc(self.d1, 12, 0), kind="auto")
        s.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_database_is_not_an_error(self):
        nowhere = self.tmp / "none.db"
        self.assertFalse(web.analytics(nowhere)["available"])
        self.assertFalse(web.positions_and_orders(nowhere)["available"])
        self.assertEqual(web.trades_table(nowhere), [])
        self.assertIsNone(web.trade_story(nowhere, 1))
        self.assertFalse(web.risk_today(nowhere, CFG, utc(self.d2, 12, 0))["available"])
        self.assertFalse(nowhere.exists())

    def test_summary_matches_backtest_metrics(self):
        a = web.analytics(self.db, 500000)
        m = backtest.metrics([{"r": 3.0, "pnl_c": 6000}, {"r": -1.0, "pnl_c": -3000},
                              {"r": 0.6, "pnl_c": 1200}], 2, 500000)
        self.assertEqual(a["summary"]["trades"], 3)
        self.assertEqual(a["summary"]["total_pnl"], 42.0)
        self.assertEqual(a["summary"]["win_rate"], m.win_rate)
        self.assertEqual(a["summary"]["max_drawdown_pct"], m.max_drawdown_pct)
        self.assertEqual(max(e["drawdown_pct"] for e in a["equity"]), m.max_drawdown_pct)
        self.assertEqual(a["summary"]["equity_now"], 5042.0)

    def test_daily_pnl_and_breakdowns(self):
        a = web.analytics(self.db, 500000)
        self.assertEqual(a["daily"], [{"day": "2026-12-14", "pnl": 30.0}, {"day": "2026-12-15", "pnl": 12.0}])
        by_ticker = {g["key"]: g for g in a["by_ticker"]}
        self.assertEqual(by_ticker["TSLA"]["trades"], 2)
        self.assertEqual(by_ticker["NVDA"]["pnl"], -30.0)
        self.assertEqual({g["key"] for g in a["by_exit"]}, {"target", "stop", "flat_by"})
        self.assertEqual(sum(b["count"] for b in a["r_hist"]), 3)
        self.assertEqual({g["key"] for g in a["by_weekday"]}, {"Mon", "Tue"})

    def test_risk_today_uses_the_bot_counting(self):
        r = web.risk_today(self.db, CFG, utc(self.d1, 13, 0))
        self.assertEqual(r["limits"]["trades"]["used"], 2)
        self.assertEqual(r["limits"]["daily_loss_usd"]["used"], 30.0)
        self.assertEqual(r["limits"]["consecutive_losses"]["used"], 1)
        self.assertEqual(r["pnl_today"], 30.0)
        self.assertFalse(r["can_enter"])            # the auto halt is open

    def test_positions_and_working_orders(self):
        b = web.positions_and_orders(self.db)
        self.assertEqual([p["ticker"] for p in b["positions"]], ["AMD"])
        self.assertEqual(b["positions"][0]["stop"], 49.5)
        self.assertEqual([o["ticker"] for o in b["orders"]], ["META"])

    def test_trade_story_has_every_step(self):
        story = web.trade_story(self.db, self.cids[1])
        self.assertEqual(story["ticker"], "NVDA")
        self.assertEqual(story["signals"][0]["risk_checks"][0]["result"], "PASS")
        self.assertEqual(story["orders"][0]["fills"][0]["qty"], 20)
        self.assertEqual(story["trades"][0]["pnl"], -30.0)
        self.assertIsNone(web.trade_story(self.db, 99999))

    def test_trades_table_newest_first_and_csv(self):
        rows = web.trades_table(self.db)
        self.assertEqual([r["day"] for r in rows], ["2026-12-15", "2026-12-14", "2026-12-14"])
        csv_text = web.trades_csv(self.db)
        self.assertTrue(csv_text.startswith("day,ticker,mode,closed_at"))
        self.assertEqual(len(csv_text.strip().splitlines()), 4)

    def test_sessions_and_halt_history(self):
        x = web.sessions_and_halts(self.db)
        self.assertEqual([s["day"] for s in x["sessions"]], ["2026-12-15", "2026-12-14"])
        self.assertEqual(x["sessions"][1]["pnl"], 30.0)
        self.assertEqual(x["halts"][0]["reason"], "2 losses in a row")

    def test_views_do_not_change_the_database(self):
        before = self.db.read_bytes()
        web.analytics(self.db); web.trades_table(self.db); web.trade_story(self.db, self.cids[0])
        web.positions_and_orders(self.db); web.sessions_and_halts(self.db)
        web.risk_today(self.db, CFG, utc(self.d2, 12, 0))
        self.assertEqual(before, self.db.read_bytes())


class Clock(unittest.TestCase):
    def test_open_counts_to_close(self):
        c = web.market_clock(utc(date(2026, 12, 15), 15, 0))
        self.assertEqual((c["phase"], c["next_label"], c["seconds"]), ("open", "closes", 3600))

    def test_weekend_counts_to_monday_open(self):
        c = web.market_clock(utc(date(2026, 12, 19), 12, 0))   # Saturday
        self.assertEqual(c["phase"], "closed")
        self.assertTrue(c["next_open_new_york"].startswith("Mon 2026-12-21 09:30"))
        self.assertEqual(c["seconds"], int(timedelta(days=1, hours=21, minutes=30).total_seconds()))


if __name__ == "__main__":
    unittest.main()
