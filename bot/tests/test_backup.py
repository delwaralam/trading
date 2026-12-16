"""Tests for bot/backup.py (T19): backup, verify, restore."""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import backup, store as store_module  # noqa: E402

STAMP = datetime(2026, 10, 19, 15, 30, 5, tzinfo=timezone.utc)


class Backups(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "bot.db"
        s = store_module.Store(self.db)
        s.start_session("2026-10-19", "paper", STAMP)
        s.add_event(1, STAMP, "SIGNAL", {"entry_c": 36575})
        s.conn.commit()
        s.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_backup_is_named_by_time_and_verifies(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        self.assertEqual(out.name, "bot-20261019-153005.db")
        self.assertTrue(backup.verify(out))

    def test_backup_contains_the_data(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        conn = sqlite3.connect(out)
        try:
            n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1)

    def test_tampered_backup_fails_verification(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        with open(out, "ab") as f:
            f.write(b"x")
        self.assertFalse(backup.verify(out))

    def test_missing_sidecar_fails_verification(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        (out.parent / (out.name + ".sha256")).unlink()
        self.assertFalse(backup.verify(out))

    def test_restore_brings_back_the_data(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        self.db.unlink()
        backup.restore(out, self.db)
        s = store_module.Store(self.db)
        try:
            self.assertEqual(len(s.list_events(limit=10)), 1)
        finally:
            s.close()

    def test_restore_refuses_to_overwrite_without_force(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        with self.assertRaises(backup.BackupError):
            backup.restore(out, self.db)

    def test_restore_refuses_a_corrupt_backup(self):
        out = backup.backup(self.db, self.tmp / "backups", STAMP)
        out.write_bytes(b"not a database")
        (out.parent / (out.name + ".sha256")).write_text(
            "0" * 64 + "  " + out.name + "\n")
        with self.assertRaises(backup.BackupError):
            backup.restore(out, self.tmp / "other.db")

    def test_same_second_backup_refused_not_overwritten(self):
        backup.backup(self.db, self.tmp / "backups", STAMP)
        with self.assertRaises(backup.BackupError):
            backup.backup(self.db, self.tmp / "backups", STAMP)

    def test_missing_source_refused(self):
        with self.assertRaises(backup.BackupError):
            backup.backup(self.tmp / "nope.db", self.tmp / "backups", STAMP)


if __name__ == "__main__":
    unittest.main()
