"""Tests for bot/logs.py (T3). Offline, standard library only.

Fake secrets are built at runtime from pieces, so no key-shaped literal appears in
this file and the pre-commit secret check stays clean.
"""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import logs, store as store_module  # noqa: E402

FAKE_ANTHROPIC = "sk-" + "ant-" + "x" * 30
FAKE_TELEGRAM = "123456789:" + "A" * 35
FAKE_ALPACA = "APCA-" + "API-" + "KEY-ID: " + "P" * 20
NY_DAY = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)   # 09:30 New York


class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = store_module.Store(":memory:")
        self.sid = self.store.start_session("2026-12-16", "paper", NY_DAY)
        self.log = logs.AuditLog(self.store, log_dir=self.tmp / "logs")

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp)

    def lines(self, name="2026-12-16.jsonl"):
        path = self.tmp / "logs" / name
        return [json.loads(x) for x in path.read_text().splitlines()]


class EveryEvent(Setup):
    def test_each_event_type_writes_row_and_line(self):
        for i, event in enumerate(sorted(store_module.EVENTS)):
            self.log.log(self.sid, NY_DAY + timedelta(minutes=i), event, {"n": i})
        rows = self.store.list_events(limit=100, session_id=self.sid)
        self.assertEqual({r["event"] for r in rows}, store_module.EVENTS)
        self.assertEqual({l["event"] for l in self.lines()}, store_module.EVENTS)

    def test_unknown_event_writes_nothing(self):
        with self.assertRaises(ValueError):
            self.log.log(self.sid, NY_DAY, "BUY_NOW")
        self.assertEqual(self.store.list_events(session_id=self.sid), [])
        self.assertFalse((self.tmp / "logs" / "2026-12-16.jsonl").exists())

    def test_naive_time_refused_and_nothing_written(self):
        with self.assertRaises(ValueError):
            self.log.log(self.sid, datetime(2026, 12, 16, 9, 30), "SIGNAL")
        self.assertEqual(self.store.list_events(session_id=self.sid), [])

    def test_event_without_payload(self):
        self.log.log(self.sid, NY_DAY, "HALT")
        line = self.lines()[0]
        self.assertEqual(line["event"], "HALT")
        self.assertIsNone(line["payload"])

    def test_line_has_utc_time_and_session(self):
        self.log.log(self.sid, NY_DAY, "SIGNAL", {"ticker": "TSLA"})
        line = self.lines()[0]
        self.assertEqual(line["time"], "2026-12-16T14:30:00Z")
        self.assertEqual(line["session_id"], self.sid)
        self.assertEqual(line["payload"], {"ticker": "TSLA"})

    def test_database_and_file_agree(self):
        self.log.log(self.sid, NY_DAY, "FILL", {"price_cents": 36420, "qty": 8})
        db_row = self.store.list_events(session_id=self.sid)[0]
        file_line = self.lines()[0]
        self.assertEqual(json.loads(db_row["payload"]), file_line["payload"])
        self.assertEqual(db_row["event"], file_line["event"])


class Redaction(Setup):
    def test_anthropic_key_in_text_is_removed_from_db_and_file(self):
        self.log.log(self.sid, NY_DAY, "ERROR",
                     {"message": f"call failed with key {FAKE_ANTHROPIC} in header"})
        db_payload = self.store.list_events(session_id=self.sid)[0]["payload"]
        file_text = (self.tmp / "logs" / "2026-12-16.jsonl").read_text()
        for where in (db_payload, file_text):
            self.assertNotIn(FAKE_ANTHROPIC, where)
            self.assertIn(logs.REDACTED, where)

    def test_telegram_token_is_removed(self):
        self.log.log(self.sid, NY_DAY, "ERROR", {"url": f"https://x/bot{FAKE_TELEGRAM}/send"})
        text = (self.tmp / "logs" / "2026-12-16.jsonl").read_text()
        self.assertNotIn(FAKE_TELEGRAM, text)

    def test_alpaca_key_header_is_removed(self):
        self.log.log(self.sid, NY_DAY, "ERROR", {"headers": FAKE_ALPACA})
        text = (self.tmp / "logs" / "2026-12-16.jsonl").read_text()
        self.assertNotIn("P" * 20, text)

    def test_values_under_secret_names_are_hidden_whatever_they_contain(self):
        self.log.log(self.sid, NY_DAY, "SUBMIT",
                     {"api_key": "plainvalue", "Password": 12345, "auth_token": "abc",
                      "symbol": "TSLA"})
        payload = self.lines()[0]["payload"]
        self.assertEqual(payload["api_key"], logs.REDACTED)
        self.assertEqual(payload["Password"], logs.REDACTED)
        self.assertEqual(payload["auth_token"], logs.REDACTED)
        self.assertEqual(payload["symbol"], "TSLA")

    def test_nested_secrets_are_removed(self):
        self.log.log(self.sid, NY_DAY, "ERROR",
                     {"outer": {"inner": [{"note": FAKE_ANTHROPIC}]}})
        text = (self.tmp / "logs" / "2026-12-16.jsonl").read_text()
        self.assertNotIn(FAKE_ANTHROPIC, text)

    def test_numbers_and_booleans_are_untouched(self):
        self.log.log(self.sid, NY_DAY, "RISK_CHECK",
                     {"price_cents": 36418, "ok": True, "ratio": 1.5, "none": None})
        payload = self.lines()[0]["payload"]
        self.assertEqual(payload, {"price_cents": 36418, "ok": True, "ratio": 1.5, "none": None})

    def test_redact_does_not_modify_the_original(self):
        original = {"api_key": "keep-me-in-memory"}
        logs.redact(original)
        self.assertEqual(original["api_key"], "keep-me-in-memory")

    def test_ordinary_text_is_not_touched(self):
        text = "TSLA entry 364.18 stop 358.32 target 370.04"
        self.assertEqual(logs.redact_text(text), text)


class DailyFiles(Setup):
    def test_one_file_per_new_york_day(self):
        before_midnight_ny = datetime(2026, 12, 17, 4, 59, tzinfo=timezone.utc)  # Dec 16 23:59 NY
        after_midnight_ny = datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc)    # Dec 17 00:00 NY
        self.log.log(self.sid, before_midnight_ny, "HALT")
        self.log.log(self.sid, after_midnight_ny, "HALT")
        self.assertTrue((self.tmp / "logs" / "2026-12-16.jsonl").exists())
        self.assertTrue((self.tmp / "logs" / "2026-12-17.jsonl").exists())

    def test_utc_date_is_not_used_for_the_file_name(self):
        evening_ny = datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc)   # Dec 16 21:00 NY
        self.log.log(self.sid, evening_ny, "HALT")
        self.assertTrue((self.tmp / "logs" / "2026-12-16.jsonl").exists())
        self.assertFalse((self.tmp / "logs" / "2026-12-17.jsonl").exists())

    def test_lines_append_not_overwrite(self):
        self.log.log(self.sid, NY_DAY, "SIGNAL")
        self.log.log(self.sid, NY_DAY + timedelta(minutes=1), "SUBMIT")
        self.assertEqual([l["event"] for l in self.lines()], ["SIGNAL", "SUBMIT"])

    def test_log_directory_is_created(self):
        self.assertFalse((self.tmp / "logs").exists())
        self.log.log(self.sid, NY_DAY, "SIGNAL")
        self.assertTrue((self.tmp / "logs").is_dir())


if __name__ == "__main__":
    unittest.main()
