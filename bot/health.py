"""Health check (T24): facts about the bot, for the server's monitor and for a person.

It reports; it never fixes. ok is False when something needs a human: the config is
invalid, the database is missing or fails its integrity check, the schema is behind,
or a manual halt is open. Reading the database uses Store.read_only.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from bot import config as config_module
from bot import market_calendar as mc
from bot import store as store_module

EXPECTED_SCHEMA = 3


def check(db_path, config_path, now):
    problems, facts = [], {}

    try:
        config_module.load(config_path)
        facts["config"] = "valid"
    except FileNotFoundError:
        facts["config"] = "missing"
        problems.append("config file is missing")
    except config_module.ConfigError as e:
        facts["config"] = "invalid"
        problems.append("config is invalid: run config-check")

    db = Path(db_path)
    if not db.exists():
        facts["database"] = "missing"
        problems.append("database file is missing")
    else:
        try:
            conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            conn.close()
        except sqlite3.Error:
            ok = False
        if not ok:
            facts["database"] = "failed integrity check"
            problems.append("database failed its integrity check: restore from backup")
        else:
            s = store_module.Store.read_only(db)
            try:
                version = s.schema_version()
                facts["schema_version"] = version
                if version < EXPECTED_SCHEMA:
                    problems.append(f"schema is version {version}; expected {EXPECTED_SCHEMA}")
                manual = s.open_halts(kind="manual")
                facts["manual_halts"] = [h["reason"] for h in manual]
                if manual:
                    problems.append("a manual halt is open: a person must clear it")
                today = mc.to_ny(now).date().isoformat()
                sess = s.get_session(today)
                facts["session_today"] = bool(sess)
                facts["market_open"] = mc.is_open(now)
            finally:
                s.close()
            facts["database"] = "ok"

    facts["now_new_york"] = mc.to_ny(now).strftime("%Y-%m-%d %H:%M %Z")
    return {"ok": not problems, "problems": problems, "facts": facts}
