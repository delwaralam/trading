"""Tests for bot/health.py (T24): reports facts and problems, never changes anything."""
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import health, state as st, store as store_module  # noqa: E402

NOW = datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc)      # 11:00 New York, a trading day
CONFIG = ROOT / "bot" / "config.example.json"


class Health(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"
        s = store_module.Store(self.db)
        s.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_healthy_database_and_config(self):
        r = health.check(self.db, CONFIG, NOW)
        self.assertTrue(r["ok"], r["problems"])
        self.assertEqual(r["facts"]["schema_version"], 3)
        self.assertTrue(r["facts"]["market_open"])

    def test_missing_database_is_a_problem_and_not_created(self):
        missing = self.tmp / "none.db"
        r = health.check(missing, CONFIG, NOW)
        self.assertFalse(r["ok"])
        self.assertFalse(missing.exists())

    def test_missing_config_is_a_problem(self):
        r = health.check(self.db, self.tmp / "no-config.json", NOW)
        self.assertFalse(r["ok"])
        self.assertIn("config file is missing", r["problems"])

    def test_invalid_config_is_a_problem(self):
        bad = self.tmp / "bad.json"
        bad.write_text('{"mode": "live"}')
        r = health.check(self.db, bad, NOW)
        self.assertFalse(r["ok"])
        self.assertTrue(any("invalid" in p for p in r["problems"]))

    def test_open_manual_halt_needs_a_person(self):
        s = store_module.Store(self.db)
        sid = st.StateManager(s).open_day("2026-10-19", "paper", NOW)
        s.set_halt(sid, "reconciliation mismatch", NOW, kind="manual")
        s.close()
        r = health.check(self.db, CONFIG, NOW)
        self.assertFalse(r["ok"])
        self.assertIn("a person must clear it", r["problems"][0])

    def test_corrupt_database_reported_not_raised(self):
        bad = self.tmp / "corrupt.db"
        bad.write_bytes(b"this is not sqlite" * 100)
        r = health.check(bad, CONFIG, NOW)
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()
