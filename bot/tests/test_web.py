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

if __name__ == "__main__":
    unittest.main()
