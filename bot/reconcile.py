"""Reconciliation (T14): the bot's view must match the broker's, or trading halts.

Run at startup and every 5 minutes. A mismatch sets a MANUAL halt, so a person
must look and clear it. Restarts do not clear it. Mismatches include:
- a symbol the bot expects that the broker does not hold, or the reverse
- a different quantity for the same symbol
- an order still SENDING from before a crash (its outcome is unknown)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from bot import state as st

REASON_RECON = "reconciliation mismatch: bot and broker disagree"


@dataclass(frozen=True)
class Report:
    ok: bool
    mismatches: tuple = field(default_factory=tuple)


def expected_positions(store, session_id):
    """{symbol: shares} for candidates the bot holds: filled entries on OPEN_POSITION candidates."""
    open_cands = {c["id"]: c["ticker"] for c in store.get_candidates(session_id)
                  if c["state"] == st.OPEN_POSITION}
    out = {}
    for o in store.orders_for_session(session_id):
        if o["candidate_id"] in open_cands and o["status"] == "FILLED":
            sym = open_cands[o["candidate_id"]]
            filled = sum(int(f["qty"]) for f in store.fills_for(o["id"])) or int(o["qty"])
            out[sym] = out.get(sym, 0) + filled          # a partial fill holds fewer shares
    return out


def compare(expected, actual):
    """Pure comparison. `actual` is {symbol: shares} from the broker."""
    problems = []
    for sym in sorted(set(expected) | set(actual)):
        e, a = expected.get(sym, 0), actual.get(sym, 0)
        if e != a:
            problems.append(f"{sym}: bot expects {e} share(s), broker holds {a}")
    return problems


def reconcile(store, states, session_id, broker_positions, now: datetime) -> Report:
    """Compare and, on any mismatch, set a manual halt. Returns the report."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    actual = {p["symbol"]: int(p["qty"]) for p in broker_positions}
    problems = compare(expected_positions(store, session_id), actual)

    for o in store.orders_for_session(session_id):
        if o["status"] == "SENDING":
            problems.append(f"order {o['id']} was left SENDING: its outcome is unknown")

    if problems:
        already = any(h["reason"] == REASON_RECON
                      for h in store.open_halts(session_id=session_id, kind="manual"))
        if not already:                      # one halt per open mismatch, not one per check
            states.set_halt(session_id, REASON_RECON, now, kind="manual")
        return Report(False, tuple(problems))
    return Report(True)
