"""Order flow for entries (T13).

The path for one trade is fixed:
  ARMED -> SIGNAL -> RISK_CHECK -> SUBMITTED   (only after the risk check passes)
The order row is saved as SENDING before the broker is called. If the process
dies in between, the row is still there, and reconcile.py halts on it at startup.
A broker error rejects the order and halts new entries until a person looks.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from bot import state as st
from bot.broker import BrokerError

REASON_BROKER = "broker error on an order"


@dataclass(frozen=True)
class Outcome:
    status: str          # refused, blocked, submitted, rejected
    reason: str
    client_id: str = ""
    broker_id: str = ""


def client_order_id(session_id, candidate_id):
    """One entry per candidate per day, so the id is unique for that candidate."""
    return f"bot-{session_id}-{candidate_id}"


def submit_entry(store, states, broker, *, session_id, candidate_id, ticker, plan, shares,
                 check, limits, now: datetime) -> Outcome:
    """Send one bracket entry for an ARMED candidate.

    `check` is a zero-argument callable that builds the risk context and returns
    a risk.Verdict. It is called only after the candidate reaches RISK_CHECK."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    allowed, why = states.can_enter(session_id, candidate_id, limits)
    if not allowed:
        return Outcome("refused", why)

    states.move(candidate_id, st.SIGNAL)
    states.move(candidate_id, st.RISK_CHECK)
    verdict = check()
    if not verdict.passed:
        states.move(candidate_id, st.BLOCKED, skip_reason=verdict.reason)
        return Outcome("blocked", verdict.reason)

    cid = client_order_id(session_id, candidate_id)
    with store.transaction():
        store.add_order(cid, candidate_id, "buy", shares, plan.limit_c, plan.stop_c,
                        plan.target_c, "SENDING", now)
    states.move(candidate_id, st.SUBMITTED)
    try:
        bid = broker.submit_bracket(cid, ticker, shares, plan.limit_c, plan.stop_c, plan.target_c)
    except BrokerError as e:
        with store.transaction():
            store.set_order_status(cid, "REJECTED")
        states.move(candidate_id, st.REJECTED)
        states.set_halt(session_id, REASON_BROKER, now, kind="auto")
        return Outcome("rejected", str(e), cid)

    with store.transaction():
        store.set_broker_id(cid, bid)
        store.set_order_status(cid, "SUBMITTED")
    return Outcome("submitted", "accepted by broker", cid, str(bid))


def refresh_order(store, states, broker, client_id, now: datetime):
    """Poll the broker for one order and move the candidate to match.
    Returns the new order status."""
    order = store.get_order(client_id)
    if order is None:
        raise KeyError(f"no order {client_id}")
    if not order["broker_id"]:
        return order["status"]
    info = broker.order(order["broker_id"])
    status = info["status"]
    cand = order["candidate_id"]
    if status == "filled" and order["status"] != "FILLED":
        with store.transaction():
            store.add_fill(client_id, now, info["filled_avg_c"], info["filled_qty"])
            store.set_order_status(client_id, "FILLED")
        states.move(cand, st.OPEN_POSITION)
        return "FILLED"
    if status in ("canceled", "expired", "rejected") and order["status"] not in ("FILLED", status.upper()):
        with store.transaction():
            store.set_order_status(client_id, status.upper())
        states.move(cand, st.REJECTED if status == "rejected" else st.EXPIRED)
        return status.upper()
    return order["status"]
