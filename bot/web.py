"""Read-only views of the bot database for the dashboard (T22 status, T23 history).

Nothing here writes, sends an order, or clears a halt. The database is opened with
Store.read_only, so a dashboard request cannot change it or run a migration.
Money is returned in cents plus a dollars value for display. Event payloads pass
through logs.redact, so no secret can reach the page.
"""
from __future__ import annotations

import json
from pathlib import Path

from bot import logs, market_calendar as mc
from bot import store as store_module


def _dollars(cents):
    return None if cents is None else round(cents / 100, 2)


def status(db_path):
    path = Path(db_path)
    if not path.exists():
        return {"available": False, "message": "The bot has not created its database yet."}
    s = store_module.Store.read_only(path)
    try:
        today = mc.to_ny(logs.now_utc()).date().isoformat()
        sess = s.get_session(today)
        if sess is None:
            return {"available": True, "day": today, "session": None,
                    "message": "No trading session for today yet."}
        sid = sess["id"]
        cands = [{"ticker": c["ticker"], "state": c["state"], "skip_reason": c["skip_reason"]}
                 for c in s.get_candidates(sid)]
        halts = [{"reason": h["reason"], "kind": h["kind"], "set_at": h["set_at"]}
                 for h in s.open_halts(session_id=sid, kind="auto")]
        halts += [{"reason": h["reason"], "kind": h["kind"], "set_at": h["set_at"]}
                  for h in s.open_halts(kind="manual")]
        events = [{"time_utc": e["time_utc"], "event": e["event"],
                   "payload": logs.redact_text(e["payload"] or "")}
                  for e in s.list_events(limit=20, session_id=sid)]
        return {"available": True, "day": today, "mode": sess["mode"],
                "session": {"id": sid, "status": sess["status"]},
                "candidates": cands, "halts": halts, "events": events}
    finally:
        s.close()


def history(db_path, limit=200):
    path = Path(db_path)
    if not path.exists():
        return {"available": False, "trades": []}
    s = store_module.Store.read_only(path)
    try:
        rows = s.list_trades()[-limit:]
        trades = [{"closed_at": r["closed_at"], "qty": r["qty"],
                   "entry": _dollars(r["entry_cents"]), "exit": _dollars(r["exit_cents"]),
                   "pnl": _dollars(r["pnl_cents"]), "r": r["r_multiple"],
                   "exit_reason": r["exit_reason"]} for r in rows]
        return {"available": True, "trades": list(reversed(trades))}
    finally:
        s.close()


def as_json(obj):
    return json.dumps(obj, default=str)
