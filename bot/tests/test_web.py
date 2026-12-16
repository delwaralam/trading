"""Tests for bot/web.py (T22 status, T23 history): read-only, redacted, no writes."""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import market_calendar as mc, state as st, store as store_module, web  # noqa: E402

TOKEN = "1234567890:" + "B" * 35            # fake, built at runtime
NOW = datetime.now(timezone.utc)
TODAY = mc.to_ny(NOW).date().isoformat()


class Views(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"
        s = store_module.Store(self.db)
        self.mgr = st.StateManager(s)
        self.sid = self.mgr.open_day(TODAY, "paper", NOW)
        cid = self.mgr.add_candidate(self.sid, "TSLA")
        self.mgr.move(cid, st.ARMED, range_high=362.18, range_low=354.47)
        self.mgr.move(cid, st.EXPIRED, skip_reason="no breakout before 15:30")
        s.add_event(self.sid, NOW, "SIGNAL", {"note": "key " + TOKEN})
        s.add_trade(cid, 36594, 36668, 6, "open", NOW, r_multiple=0.0971)
        s.set_halt(self.sid, "daily loss limit reached", NOW, kind="auto")
        s.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_database_is_reported_not_created(self):
        missing = self.tmp / "none.db"
        out = web.status(missing)
        self.assertFalse(out["available"])
        self.assertFalse(missing.exists())

    def test_status_shows_candidates_halts_and_events(self):
        out = web.status(self.db)
        self.assertEqual(out["day"], TODAY)
        self.assertEqual(out["candidates"][0]["state"], st.EXPIRED)
        self.assertEqual([h["reason"] for h in out["halts"]], ["daily loss limit reached"])
        self.assertEqual(out["events"][0]["event"], "SIGNAL")

    def test_secrets_in_events_are_redacted_for_the_page(self):
        text = web.as_json(web.status(self.db))
        self.assertNotIn(TOKEN, text)

    def test_history_returns_dollars_and_newest_first(self):
        out = web.history(self.db)
        self.assertEqual(out["trades"][0]["entry"], 365.94)
        self.assertEqual(out["trades"][0]["pnl"], 4.44)
        self.assertEqual(out["trades"][0]["r"], 0.0971)

    def test_read_only_connection_cannot_write(self):
        s = store_module.Store.read_only(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                s.conn.execute("INSERT INTO halts (session_id, reason, set_at, kind) "
                               "VALUES (1, 'x', '2026-01-01T00:00:00Z', 'auto')")
        finally:
            s.close()

    def test_read_only_views_do_not_change_the_database(self):
        def count():
            c = sqlite3.connect(self.db)
            try:
                return c.execute("SELECT COUNT(*) FROM events").fetchone()[0], \
                       c.execute("SELECT COUNT(*) FROM halts").fetchone()[0]
            finally:
                c.close()
        before = count()
        web.status(self.db)
        web.history(self.db)
        self.assertEqual(count(), before)

class HistoryFilters(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"
        s = store_module.Store(self.db)
        mgr = st.StateManager(s)
        sid = mgr.open_day("2026-10-19", "paper", datetime(2026, 10, 19, 14, 0, tzinfo=timezone.utc))
        sid2 = mgr.open_day("2026-10-20", "paper", datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc))
        rows = [(sid, datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc), 36612, 36650, 6, 0.0487),
                (sid, datetime(2026, 10, 19, 16, 0, tzinfo=timezone.utc), 36612, 35000, 6, -1.0),
                (sid2, datetime(2026, 10, 20, 15, 0, tzinfo=timezone.utc), 10000, 13000, 2, 3.0)]
        for i, (session, when, entry, ex, qty, r) in enumerate(rows):
            cid = mgr.add_candidate(session, f"T{i}")
            mgr.move(cid, st.ARMED, range_high=1.0, range_low=0.5)
            s.add_trade(cid, entry, ex, qty, "x", when, r_multiple=r)
        s.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_day_filter(self):
        out = web.history(self.db, day_from="2026-10-20", day_to="2026-10-20")
        self.assertEqual([t["day"] for t in out["trades"]], ["2026-10-20"])

    def test_outcome_filter(self):
        losses = web.history(self.db, outcome="loss")
        self.assertEqual(len(losses["trades"]), 1)
        self.assertEqual(losses["trades"][0]["pnl"], (35000 - 36612) * 6 / 100)   # -$96.72

    def test_totals_match_the_backtest_metrics_on_the_same_trades(self):
        from bot import backtest
        out = web.history(self.db)
        raw = [{"r": t["r"], "pnl_c": round(t["pnl"] * 100)} for t in out["trades"]]
        m = backtest.metrics(raw, 2, 500000)
        self.assertEqual(out["totals"]["trades"], m.trades)
        self.assertEqual(out["totals"]["win_rate"], m.win_rate)
        self.assertAlmostEqual(out["totals"]["avg_r"], m.avg_r, places=4)
        self.assertEqual(out["totals"]["longest_losing_streak"], m.longest_losing_streak)

    def test_totals_cover_all_matching_trades_not_only_the_page(self):
        out = web.history(self.db, limit=1)
        self.assertEqual(len(out["trades"]), 1)
        self.assertEqual(out["totals"]["trades"], 3)


if __name__ == "__main__":
    unittest.main()
