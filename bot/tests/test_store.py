"""Tests for bot/store.py (T2). Offline, standard library only."""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import store  # noqa: E402

NY_OPEN = datetime(2026, 12, 16, 14, 30, tzinfo=timezone.utc)   # 09:30 New York (EST)


class Base(unittest.TestCase):
    def setUp(self):
        self.s = store.Store(":memory:")

    def tearDown(self):
        self.s.close()


class Migrations(unittest.TestCase):
    def test_empty_database_gets_all_migrations_and_tables(self):
        s = store.Store(":memory:")
        self.assertEqual(s.schema_version(), 3)
        names = {r["name"] for r in s.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("sessions", "candidates", "signals", "risk_checks", "orders",
                      "fills", "trades", "halts", "events", "settings_history",
                      "schema_version"):
            self.assertIn(table, names)
        s.close()

    def test_reapplying_is_a_no_op(self):
        s = store.Store(":memory:")
        s.migrate()
        s.migrate()
        rows = s.conn.execute("SELECT COUNT(*) AS n FROM schema_version").fetchone()
        self.assertEqual(rows["n"], 3)          # migrations 001, 002 and 003, each once
        s.close()

    def test_broken_migration_rolls_back_and_raises(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "001_ok.sql").write_text("CREATE TABLE a (id INTEGER PRIMARY KEY);")
            (tmp / "002_bad.sql").write_text(
                "CREATE TABLE b (id INTEGER PRIMARY KEY);\n"
                "CREATE TABLE b (id INTEGER PRIMARY KEY);")   # duplicate: fails
            db = tmp / "test.db"
            with self.assertRaises(sqlite3.OperationalError):
                store.Store(db, migrations_dir=tmp)
            conn = sqlite3.connect(db)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
            conn.close()
            self.assertIn("a", tables)        # 001 applied
            self.assertEqual(versions, [1])   # 002 recorded nothing
        finally:
            shutil.rmtree(tmp)

    def test_new_migration_is_applied_to_existing_database(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "001_a.sql").write_text("CREATE TABLE a (id INTEGER PRIMARY KEY);")
            db = tmp / "x.db"
            store.Store(db, migrations_dir=tmp).close()
            (tmp / "002_b.sql").write_text("CREATE TABLE b (id INTEGER PRIMARY KEY);")
            s = store.Store(db, migrations_dir=tmp)
            self.assertEqual(s.schema_version(), 2)
            s.close()
        finally:
            shutil.rmtree(tmp)

    def test_file_database_uses_wal(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            s = store.Store(tmp / "bot.db")
            mode = s.conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            s.close()
        finally:
            shutil.rmtree(tmp)


class Integrity(Base):
    def test_foreign_keys_are_enforced(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.add_candidate(session_id=999, ticker="TSLA")

    def test_one_session_per_day(self):
        self.s.start_session("2026-12-16", "paper", NY_OPEN)
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.start_session("2026-12-16", "paper", NY_OPEN)

    def test_one_candidate_per_ticker_per_session(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        self.s.add_candidate(sid, "TSLA")
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.add_candidate(sid, "tsla")        # stored upper-case, same key

    def test_session_mode_must_be_known(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.start_session("2026-12-16", "demo", NY_OPEN)

    def test_order_side_and_qty_checked(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        with self.assertRaises(ValueError):
            self.s.add_order("o1", cid, "short", 1, None, None, None, "NEW", NY_OPEN)
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.add_order("o2", cid, "buy", 0, None, None, None, "NEW", NY_OPEN)


class Money(Base):
    def test_float_prices_are_refused(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        with self.assertRaises(TypeError):
            self.s.add_signal(cid, NY_OPEN, 364.18, 1.5, "TRIGGERED")

    def test_bool_is_not_money(self):
        with self.assertRaises(TypeError):
            store.cents(True)

    def test_to_cents_rounds_to_the_cent(self):
        self.assertEqual(store.to_cents(364.18), 36418)
        self.assertEqual(store.to_cents(0.1 + 0.2), 30)
        self.assertEqual(store.to_cents("358.32"), 35832)

    def test_stored_money_is_integer_type(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        self.s.add_signal(cid, NY_OPEN, 36418, 1.5, "TRIGGERED")
        typ = self.s.conn.execute("SELECT typeof(price_cents) AS t FROM signals").fetchone()["t"]
        self.assertEqual(typ, "integer")

    def test_trade_pnl_computed_in_cents(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        self.s.add_trade(cid, entry_cents=36418, exit_cents=37004, qty=8,
                         exit_reason="target", closed_at=NY_OPEN, r_multiple=3.0)
        t = self.s.list_trades()[0]
        self.assertEqual(t["pnl_cents"], (37004 - 36418) * 8)   # 4688 cents = $46.88


class Times(Base):
    def test_naive_datetime_refused(self):
        with self.assertRaises(ValueError):
            store.utc_iso(datetime(2026, 12, 16, 9, 30))

    def test_stored_as_utc_text(self):
        ny = timezone(timedelta(hours=-5))
        text = store.utc_iso(datetime(2026, 12, 16, 9, 30, tzinfo=ny))
        self.assertEqual(text, "2026-12-16T14:30:00Z")


class RoundTrips(Base):
    def test_session_roundtrip(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        self.s.end_session(sid, "closed", NY_OPEN + timedelta(hours=6))
        row = self.s.get_session("2026-12-16")
        self.assertEqual(row["status"], "closed")
        self.assertEqual(row["ended_at"], "2026-12-16T20:30:00Z")

    def test_end_session_rejects_open_status(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        with self.assertRaises(ValueError):
            self.s.end_session(sid, "open", NY_OPEN)

    def test_candidate_state_and_range_roundtrip(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "tsla")
        self.s.set_candidate_state(cid, "ARMED", range_high_cents=36983,
                                   range_low_cents=36514)
        c = self.s.get_candidates(sid)[0]
        self.assertEqual((c["ticker"], c["state"]), ("TSLA", "ARMED"))
        self.assertEqual((c["range_high_cents"], c["range_low_cents"]), (36983, 36514))

    def test_partial_update_keeps_existing_values(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        self.s.set_candidate_state(cid, "ARMED", range_high_cents=36983, range_low_cents=36514)
        self.s.set_candidate_state(cid, "SKIPPED", skip_reason="range too wide")
        c = self.s.get_candidates(sid)[0]
        self.assertEqual(c["range_high_cents"], 36983)
        self.assertEqual(c["skip_reason"], "range too wide")

    def test_signal_and_risk_checks_roundtrip(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        sig = self.s.add_signal(cid, NY_OPEN, 36418, 1.5, "TRIGGERED")
        self.s.add_risk_check(sig, "max_loss", "PASS", "", NY_OPEN)
        self.s.add_risk_check(sig, "reward_risk", "BLOCK", "2.1R below 2.5R", NY_OPEN)
        checks = self.s.risk_checks_for(sig)
        self.assertEqual([c["result"] for c in checks], ["PASS", "BLOCK"])

    def test_risk_result_must_be_pass_or_block(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        sig = self.s.add_signal(cid, NY_OPEN, 36418, 1.5, "TRIGGERED")
        with self.assertRaises(ValueError):
            self.s.add_risk_check(sig, "x", "MAYBE", "", NY_OPEN)

    def test_order_and_fill_roundtrip(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        self.s.add_order("broker-123", cid, "buy", 8, 36418, 35832, 37004, "SUBMITTED", NY_OPEN)
        self.s.add_fill("broker-123", NY_OPEN, 36420, 8)
        self.s.set_order_status("broker-123", "FILLED")
        self.assertEqual(self.s.get_order("broker-123")["status"], "FILLED")
        self.assertEqual(self.s.fills_for("broker-123")[0]["price_cents"], 36420)

    def test_trades_filter_by_day(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        cid = self.s.add_candidate(sid, "TSLA")
        self.s.add_trade(cid, 36418, 37004, 8, "target", NY_OPEN)
        self.s.add_trade(cid, 36418, 35832, 8, "stop", NY_OPEN + timedelta(days=5))
        self.assertEqual(len(self.s.list_trades("2026-12-16", "2026-12-16")), 1)
        self.assertEqual(len(self.s.list_trades()), 2)

    def test_halts_set_clear_and_active(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        h = self.s.set_halt(sid, "two losses in a row", NY_OPEN)
        self.assertEqual(len(self.s.active_halts(sid)), 1)
        self.s.clear_halt(h, NY_OPEN + timedelta(hours=1), "telegram:owner")
        self.assertEqual(self.s.active_halts(sid), [])

    def test_halt_needs_a_named_clearer(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        h = self.s.set_halt(sid, "stale data", NY_OPEN)
        with self.assertRaises(ValueError):
            self.s.clear_halt(h, NY_OPEN, "")

    def test_events_roundtrip_with_json_payload(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        self.s.add_event(sid, NY_OPEN, "SIGNAL", {"ticker": "TSLA", "price_cents": 36418})
        self.s.add_event(sid, NY_OPEN, "HALT")
        events = self.s.list_events(limit=10, session_id=sid)
        self.assertEqual(events[0]["event"], "HALT")          # newest first
        self.assertIsNone(events[0]["payload"])
        self.assertIn('"ticker": "TSLA"', events[1]["payload"])

    def test_unknown_event_refused(self):
        sid = self.s.start_session("2026-12-16", "paper", NY_OPEN)
        with self.assertRaises(ValueError):
            self.s.add_event(sid, NY_OPEN, "BUY_NOW")

    def test_settings_history_roundtrip(self):
        self.s.add_setting_change(NY_OPEN, "max_loss_per_trade_usd", 50, 40, "cli")
        rows = self.s.list_setting_changes()
        self.assertEqual((rows[0]["key"], rows[0]["old_value"], rows[0]["new_value"]),
                         ("max_loss_per_trade_usd", "50", "40"))


if __name__ == "__main__":
    unittest.main()
