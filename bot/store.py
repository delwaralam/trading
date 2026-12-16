"""The only module that talks to the database (SQLite now, MySQL later).

Rules (BOT_DEV_PLAN.md section 3):
- Money is stored as integer cents. Prices passed in must already be ints.
- Times are stored as UTC ISO-8601 text. Naive datetimes are refused.
- Foreign keys are enforced on every connection.
- Migrations in bot/migrations/ are applied in order, each in its own transaction.
- Nothing outside this file runs SQL.
"""
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MIGRATIONS = HERE / "migrations"

EVENTS = {"SIGNAL", "RISK_CHECK", "SUBMIT", "FILL", "STOP_HIT", "TARGET_HIT",
          "FLATTEN", "HALT", "KILL", "RECONCILE", "ERROR"}
MIGRATION_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def utc_iso(dt):
    """Format an aware datetime as UTC ISO-8601 text. Refuses naive datetimes."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cents(value):
    """Require an integer number of cents. Floats are refused so money never drifts."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"money must be integer cents, got {value!r}")
    return value


def to_cents(dollars):
    """Convert a dollar amount to integer cents, rounded to the nearest cent."""
    return int(round(float(dollars) * 100))


class Store:
    def __init__(self, path=":memory:", migrations_dir=MIGRATIONS):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: we manage transactions ourselves.
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.migrate(migrations_dir)

    @classmethod
    def read_only(cls, path):
        """Open an existing database for reading only: no migrations, no WAL change, no writes."""
        obj = cls.__new__(cls)
        obj.path = str(path)
        obj.conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True,
                                   isolation_level=None)
        obj.conn.row_factory = sqlite3.Row
        obj.conn.execute("PRAGMA foreign_keys = ON")
        return obj

    def close(self):
        self.conn.close()

    def transaction(self):
        """Run several writes as one unit: all of them commit, or none do."""
        return _Transaction(self.conn)

    # ----- migrations -------------------------------------------------------

    def migrate(self, migrations_dir=MIGRATIONS):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            " version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        current = self.schema_version()
        files = []
        for f in Path(migrations_dir).iterdir():
            m = MIGRATION_RE.match(f.name)
            if m:
                files.append((int(m.group(1)), f))
        for version, f in sorted(files):
            if version <= current:
                continue
            self._apply(version, f.read_text())

    def _apply(self, version, sql):
        statements = [s.strip() for s in _strip_comments(sql).split(";") if s.strip()]
        self.conn.execute("BEGIN")
        try:
            for stmt in statements:
                self.conn.execute(stmt)
            self.conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                (version, utc_iso(datetime.now(timezone.utc))))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def schema_version(self):
        row = self.conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        return row["v"] or 0

    # ----- sessions ---------------------------------------------------------

    def start_session(self, day, mode, started_at):
        cur = self.conn.execute(
            "INSERT INTO sessions (day, mode, started_at, status) VALUES (?, ?, ?, 'open')",
            (day, mode, utc_iso(started_at)))
        return cur.lastrowid

    def end_session(self, session_id, status, ended_at):
        if status not in ("closed", "skipped"):
            raise ValueError("status must be closed or skipped")
        self.conn.execute("UPDATE sessions SET status = ?, ended_at = ? WHERE id = ?",
                          (status, utc_iso(ended_at), session_id))

    def get_session(self, day):
        return _one(self.conn.execute("SELECT * FROM sessions WHERE day = ?", (day,)))

    # ----- candidates -------------------------------------------------------

    def add_candidate(self, session_id, ticker, state="WATCHING"):
        cur = self.conn.execute(
            "INSERT INTO candidates (session_id, ticker, state) VALUES (?, ?, ?)",
            (session_id, ticker.upper(), state))
        return cur.lastrowid

    def set_candidate_state(self, candidate_id, state, range_high_cents=None,
                            range_low_cents=None, skip_reason=None):
        if range_high_cents is not None:
            cents(range_high_cents)
        if range_low_cents is not None:
            cents(range_low_cents)
        self.conn.execute(
            "UPDATE candidates SET state = ?,"
            " range_high_cents = COALESCE(?, range_high_cents),"
            " range_low_cents = COALESCE(?, range_low_cents),"
            " skip_reason = COALESCE(?, skip_reason) WHERE id = ?",
            (state, range_high_cents, range_low_cents, skip_reason, candidate_id))

    def get_candidates(self, session_id):
        return _all(self.conn.execute(
            "SELECT * FROM candidates WHERE session_id = ? ORDER BY ticker", (session_id,)))

    # ----- signals and risk checks -----------------------------------------

    def add_signal(self, candidate_id, time, price_cents, volume_ratio, result):
        cur = self.conn.execute(
            "INSERT INTO signals (candidate_id, time_utc, price_cents, volume_ratio, result)"
            " VALUES (?, ?, ?, ?, ?)",
            (candidate_id, utc_iso(time), cents(price_cents), volume_ratio, result))
        return cur.lastrowid

    def add_risk_check(self, signal_id, rule, result, reason, time):
        if result not in ("PASS", "BLOCK"):
            raise ValueError("result must be PASS or BLOCK")
        cur = self.conn.execute(
            "INSERT INTO risk_checks (signal_id, rule, result, reason, time_utc)"
            " VALUES (?, ?, ?, ?, ?)",
            (signal_id, rule, result, reason, utc_iso(time)))
        return cur.lastrowid

    def latest_signal_id(self, candidate_id):
        row = self.conn.execute("SELECT id FROM signals WHERE candidate_id = ? ORDER BY id DESC LIMIT 1",
                                (candidate_id,)).fetchone()
        return row[0] if row else None

    def risk_checks_for(self, signal_id):
        return _all(self.conn.execute(
            "SELECT * FROM risk_checks WHERE signal_id = ? ORDER BY id", (signal_id,)))

    # ----- orders and fills -------------------------------------------------

    def add_order(self, order_id, candidate_id, side, qty, limit_cents, stop_cents,
                  target_cents, status, submitted_at):
        if side not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        for value in (limit_cents, stop_cents, target_cents):
            if value is not None:
                cents(value)
        self.conn.execute(
            "INSERT INTO orders (id, candidate_id, side, qty, limit_cents, stop_cents,"
            " target_cents, status, submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(order_id), candidate_id, side, qty, limit_cents, stop_cents,
             target_cents, status, utc_iso(submitted_at)))

    def set_order_status(self, order_id, status):
        self.conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, str(order_id)))

    def set_order_time(self, order_id, when):
        """Restart an order's clock (an approved order is sent later than it was saved)."""
        self.conn.execute("UPDATE orders SET submitted_at = ? WHERE id = ?", (utc_iso(when), order_id))

    def set_broker_id(self, order_id, broker_id):
        self.conn.execute("UPDATE orders SET broker_id = ? WHERE id = ?", (str(broker_id), str(order_id)))

    def get_order(self, order_id):
        return _one(self.conn.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)))

    def add_fill(self, order_id, time, price_cents, qty):
        cur = self.conn.execute(
            "INSERT INTO fills (order_id, time_utc, price_cents, qty) VALUES (?, ?, ?, ?)",
            (str(order_id), utc_iso(time), cents(price_cents), qty))
        return cur.lastrowid

    def fills_for(self, order_id):
        return _all(self.conn.execute(
            "SELECT * FROM fills WHERE order_id = ? ORDER BY id", (str(order_id),)))

    # ----- trades -----------------------------------------------------------

    def add_trade(self, candidate_id, entry_cents, exit_cents, qty, exit_reason,
                  closed_at, r_multiple=None):
        cents(entry_cents)
        cents(exit_cents)
        pnl = (exit_cents - entry_cents) * qty
        cur = self.conn.execute(
            "INSERT INTO trades (candidate_id, entry_cents, exit_cents, qty, pnl_cents,"
            " r_multiple, exit_reason, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (candidate_id, entry_cents, exit_cents, qty, pnl, r_multiple, exit_reason,
             utc_iso(closed_at)))
        return cur.lastrowid

    def list_trades(self, day_from=None, day_to=None):
        """Closed trades, optionally between two dates (YYYY-MM-DD, inclusive, UTC dates)."""
        sql = "SELECT * FROM trades WHERE closed_at IS NOT NULL"
        args = []
        if day_from:
            sql += " AND closed_at >= ?"
            args.append(day_from + "T00:00:00Z")
        if day_to:
            sql += " AND closed_at <= ?"
            args.append(day_to + "T23:59:59Z")
        return _all(self.conn.execute(sql + " ORDER BY closed_at", args))

    # ----- halts ------------------------------------------------------------

    def set_halt(self, session_id, reason, set_at, kind="auto"):
        if kind not in ("auto", "manual"):
            raise ValueError("halt kind must be auto or manual")
        cur = self.conn.execute(
            "INSERT INTO halts (session_id, reason, set_at, kind) VALUES (?, ?, ?, ?)",
            (session_id, reason, utc_iso(set_at), kind))
        return cur.lastrowid

    def get_halt(self, halt_id):
        return _one(self.conn.execute("SELECT * FROM halts WHERE id = ?", (halt_id,)))

    def open_halts(self, session_id=None, kind=None):
        """Halts not yet cleared. Filter by session, by kind, or both."""
        sql = "SELECT * FROM halts WHERE cleared_at IS NULL"
        args = []
        if session_id is not None:
            sql += " AND session_id = ?"
            args.append(session_id)
        if kind is not None:
            sql += " AND kind = ?"
            args.append(kind)
        return _all(self.conn.execute(sql + " ORDER BY id", args))

    def get_candidate(self, candidate_id):
        return _one(self.conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)))

    def orders_for_session(self, session_id):
        return _all(self.conn.execute(
            "SELECT o.* FROM orders o JOIN candidates c ON o.candidate_id = c.id"
            " WHERE c.session_id = ? ORDER BY o.submitted_at, o.id", (session_id,)))

    # ----- read-only views for the dashboard ---------------------------------

    def trades_detailed(self):
        """Closed trades with ticker, session day and mode, oldest first."""
        return _all(self.conn.execute(
            "SELECT t.*, c.ticker, c.session_id, s.day, s.mode FROM trades t"
            " JOIN candidates c ON t.candidate_id = c.id"
            " JOIN sessions s ON c.session_id = s.id"
            " WHERE t.closed_at IS NOT NULL ORDER BY t.closed_at, t.id"))

    def list_sessions(self, limit=60):
        return _all(self.conn.execute(
            "SELECT * FROM sessions ORDER BY day DESC LIMIT ?", (limit,)))

    def open_orders(self):
        """Orders not in a final state, with their ticker and day."""
        return _all(self.conn.execute(
            "SELECT o.*, c.ticker, s.day FROM orders o"
            " JOIN candidates c ON o.candidate_id = c.id JOIN sessions s ON c.session_id = s.id"
            " WHERE o.status NOT IN ('FILLED', 'CANCELLED', 'CANCELED', 'REJECTED', 'EXPIRED', 'CLOSED')"
            " ORDER BY o.submitted_at"))

    def open_positions(self):
        """Candidates in OPEN_POSITION, with the filled entry order if there is one."""
        return _all(self.conn.execute(
            "SELECT c.id AS candidate_id, c.ticker, s.day, o.qty, o.limit_cents, o.stop_cents,"
            " o.target_cents, o.status AS order_status FROM candidates c"
            " JOIN sessions s ON c.session_id = s.id"
            " LEFT JOIN orders o ON o.candidate_id = c.id AND o.side = 'buy'"
            " WHERE c.state = 'OPEN_POSITION' ORDER BY s.day, c.id"))

    def candidate_story(self, candidate_id):
        """Everything recorded about one candidate: signals with their risk checks, orders
        with their fills, and the trade."""
        cand = self.get_candidate(candidate_id)
        if cand is None:
            return None
        signals = []
        for sig in _all(self.conn.execute(
                "SELECT * FROM signals WHERE candidate_id = ? ORDER BY time_utc, id", (candidate_id,))):
            sig["risk_checks"] = self.risk_checks_for(sig["id"])
            signals.append(sig)
        orders = []
        for o in _all(self.conn.execute(
                "SELECT * FROM orders WHERE candidate_id = ? ORDER BY submitted_at", (candidate_id,))):
            o["fills"] = self.fills_for(o["id"])
            orders.append(o)
        trades = _all(self.conn.execute(
            "SELECT * FROM trades WHERE candidate_id = ? ORDER BY id", (candidate_id,)))
        session = _one(self.conn.execute("SELECT * FROM sessions WHERE id = ?", (cand["session_id"],)))
        return {"candidate": cand, "session": session, "signals": signals, "orders": orders,
                "trades": trades}

    def signals_recent(self, limit=200):
        """Signals newest first, with ticker and day; risk checks are read separately."""
        return _all(self.conn.execute(
            "SELECT g.*, c.ticker, s.day, c.state FROM signals g"
            " JOIN candidates c ON g.candidate_id = c.id JOIN sessions s ON c.session_id = s.id"
            " ORDER BY g.time_utc DESC, g.id DESC LIMIT ?", (limit,)))

    def risk_block_counts(self):
        return _all(self.conn.execute(
            "SELECT rule, COUNT(*) AS n FROM risk_checks WHERE result = 'BLOCK'"
            " GROUP BY rule ORDER BY n DESC, rule"))

    def candidate_state_counts(self):
        return _all(self.conn.execute(
            "SELECT state, COUNT(*) AS n FROM candidates GROUP BY state ORDER BY n DESC"))

    def skip_reasons(self):
        return _all(self.conn.execute(
            "SELECT skip_reason FROM candidates WHERE skip_reason IS NOT NULL AND skip_reason != ''"))

    def order_status_counts(self):
        return _all(self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n DESC"))

    def executions(self, limit=200):
        """Buy orders with their ticker, day, the triggering signal and the fills."""
        rows = _all(self.conn.execute(
            "SELECT o.*, c.ticker, s.day,"
            " (SELECT g.price_cents FROM signals g WHERE g.candidate_id = o.candidate_id"
            "   ORDER BY g.time_utc DESC LIMIT 1) AS signal_cents,"
            " (SELECT g.time_utc FROM signals g WHERE g.candidate_id = o.candidate_id"
            "   ORDER BY g.time_utc DESC LIMIT 1) AS signal_time"
            " FROM orders o JOIN candidates c ON o.candidate_id = c.id"
            " JOIN sessions s ON c.session_id = s.id WHERE o.side = 'buy'"
            " ORDER BY o.submitted_at DESC LIMIT ?", (limit,)))
        for r in rows:
            r["fills"] = self.fills_for(r["id"])
        return rows

    def search_events(self, text=None, limit=100, offset=0):
        """Events across all days, newest first. `text` matches the event name or payload."""
        sql = "SELECT e.*, s.day FROM events e LEFT JOIN sessions s ON e.session_id = s.id"
        args = []
        if text:
            sql += " WHERE e.event LIKE ? OR e.payload LIKE ?"
            args += [f"%{text}%", f"%{text}%"]
        total = self.conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
        rows = _all(self.conn.execute(sql + " ORDER BY e.time_utc DESC, e.id DESC LIMIT ? OFFSET ?",
                                      args + [limit, offset]))
        return rows, total

    def halt_history(self, limit=50):
        return _all(self.conn.execute(
            "SELECT h.*, s.day FROM halts h JOIN sessions s ON h.session_id = s.id"
            " ORDER BY h.id DESC LIMIT ?", (limit,)))

    def trades_for_session(self, session_id):
        return _all(self.conn.execute(
            "SELECT t.* FROM trades t JOIN candidates c ON t.candidate_id = c.id"
            " WHERE c.session_id = ? ORDER BY t.closed_at, t.id", (session_id,)))

    def clear_halt(self, halt_id, cleared_at, cleared_by):
        if not cleared_by:
            raise ValueError("a halt must be cleared by a named person or chat")
        self.conn.execute(
            "UPDATE halts SET cleared_at = ?, cleared_by = ? WHERE id = ? AND cleared_at IS NULL",
            (utc_iso(cleared_at), cleared_by, halt_id))

    def active_halts(self, session_id):
        return _all(self.conn.execute(
            "SELECT * FROM halts WHERE session_id = ? AND cleared_at IS NULL ORDER BY id",
            (session_id,)))

    # ----- events -----------------------------------------------------------

    def add_event(self, session_id, time, event, payload=None):
        if event not in EVENTS:
            raise ValueError(f"unknown event {event!r}")
        text = None if payload is None else json.dumps(payload, sort_keys=True)
        cur = self.conn.execute(
            "INSERT INTO events (session_id, time_utc, event, payload) VALUES (?, ?, ?, ?)",
            (session_id, utc_iso(time), event, text))
        mirror = getattr(self, "mirror", None)
        if mirror is not None:                   # logs.FileMirror in `bot run`
            mirror(session_id, time, event, payload)
        return cur.lastrowid

    def list_events(self, limit=20, session_id=None):
        if session_id is None:
            rows = self.conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit))
        return _all(rows)

    # ----- settings history -------------------------------------------------

    def add_setting_change(self, time, key, old_value, new_value, source):
        cur = self.conn.execute(
            "INSERT INTO settings_history (time_utc, key, old_value, new_value, source)"
            " VALUES (?, ?, ?, ?, ?)",
            (utc_iso(time), key, None if old_value is None else str(old_value),
             None if new_value is None else str(new_value), source))
        return cur.lastrowid

    def list_setting_changes(self):
        return _all(self.conn.execute("SELECT * FROM settings_history ORDER BY id"))


class _Transaction:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False      # never swallow the error


def _one(cur):
    row = cur.fetchone()
    return dict(row) if row else None


def _all(cur):
    return [dict(r) for r in cur.fetchall()]


def _strip_comments(sql):
    return "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
