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
from bot.broker import BrokerError, BrokerUnreachable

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
                 check, limits, now: datetime, approval=False) -> Outcome:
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
    if approval:
        # Stage 1 (plan section 4): the order waits for a person to approve it on Telegram.
        # It is saved with every price now, so an approval after a restart sends the same order.
        with store.transaction():
            store.add_order(cid, candidate_id, "buy", shares, plan.limit_c, plan.stop_c,
                            plan.target_c, AWAITING, now)
        states.move(candidate_id, st.AWAIT_APPROVAL)
        return Outcome("awaiting", "waiting for approval", cid)
    with store.transaction():
        store.add_order(cid, candidate_id, "buy", shares, plan.limit_c, plan.stop_c,
                        plan.target_c, "SENDING", now)
    states.move(candidate_id, st.SUBMITTED)
    return _send(store, states, broker, session_id, candidate_id, cid, ticker, now)


AWAITING = "AWAITING_APPROVAL"


def _send(store, states, broker, session_id, candidate_id, cid, ticker, now):
    """Send a saved order. A network error is unclear (the order may have reached the
    broker), so the broker is asked by client id before anything else is decided."""
    o = store.get_order(cid)
    try:
        bid = broker.submit_bracket(cid, ticker, o["qty"], o["limit_cents"], o["stop_cents"],
                                    o["target_cents"])
    except BrokerUnreachable as e:
        try:
            found = broker.order_by_client_id(cid)
        except BrokerError:
            found = None
            unknown = True
        else:
            unknown = False
        if found:
            with store.transaction():
                store.set_broker_id(cid, found["id"])
                store.set_order_status(cid, "SUBMITTED")
            return Outcome("submitted", "accepted by broker (confirmed after a network error)",
                           cid, found["id"])
        if unknown:
            # Cannot tell whether the order exists: leave it SENDING so reconciliation halts.
            states.set_halt(session_id, REASON_BROKER, now, kind="auto")
            return Outcome("unknown", f"{e}; order state unknown, left for reconciliation", cid)
        return _reject(store, states, session_id, candidate_id, cid, str(e), now)
    except BrokerError as e:
        return _reject(store, states, session_id, candidate_id, cid, str(e), now)
    with store.transaction():
        store.set_broker_id(cid, bid)
        store.set_order_status(cid, "SUBMITTED")
    return Outcome("submitted", "accepted by broker", cid, str(bid))


def _reject(store, states, session_id, candidate_id, cid, why, now):
    with store.transaction():
        store.set_order_status(cid, "REJECTED")
    states.move(candidate_id, st.REJECTED)
    states.set_halt(session_id, REASON_BROKER, now, kind="auto")
    return Outcome("rejected", why, cid)


def send_approved(store, states, broker, *, session_id, candidate_id, ticker, check, now):
    """A person approved a waiting order. The risk check runs again on fresh facts
    (halts, limits, time window) before anything is sent; a BLOCK expires the order."""
    cid = client_order_id(session_id, candidate_id)
    o = store.get_order(cid)
    if o is None or o["status"] != AWAITING or states.state_of(candidate_id) != st.AWAIT_APPROVAL:
        return Outcome("refused", "no order is waiting for approval for that candidate", cid)
    verdict = check()
    if not verdict.passed:
        expire_waiting(store, states, cid, "risk check failed at approval: " + verdict.reason)
        return Outcome("blocked", verdict.reason, cid)
    with store.transaction():
        store.set_order_status(cid, "SENDING")
        store.set_order_time(cid, now)          # the entry timeout counts from the send
    states.move(candidate_id, st.SUBMITTED)
    return _send(store, states, broker, session_id, candidate_id, cid, ticker, now)


def expire_waiting(store, states, client_id, reason):
    """Reject or time out a waiting order. Nothing was sent, so nothing is cancelled."""
    o = store.get_order(client_id)
    with store.transaction():
        store.set_order_status(client_id, "EXPIRED")
    states.move(o["candidate_id"], st.EXPIRED, skip_reason=reason)


def cancel_unfilled(store, states, broker, client_id, now, reason):
    """Cancel an entry that did not fill in time (plan section 5: two minutes). Any shares
    that filled before the cancel become the position. Returns the final status."""
    o = store.get_order(client_id)
    if o["status"] != "SUBMITTED" or not o["broker_id"]:
        return o["status"]
    try:
        broker.cancel(o["broker_id"])
    except BrokerError as e:
        if "HTTP 422" not in str(e):        # 422: already filled or closed; read it below
            raise
    final = refresh_order(store, states, broker, client_id, now, cancelled_reason=reason)
    return final


def refresh_order(store, states, broker, client_id, now: datetime, cancelled_reason=None):
    """Poll the broker for one order and move the candidate to match.
    A cancelled or expired order that partly filled becomes a position of the filled shares.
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
    if status in ("canceled", "expired") and info["filled_qty"] > 0 and order["status"] != "FILLED":
        with store.transaction():
            store.add_fill(client_id, now, info["filled_avg_c"], info["filled_qty"])
            store.set_order_status(client_id, "FILLED")
        states.move(cand, st.OPEN_POSITION)
        return "FILLED"
    if status in ("canceled", "expired", "rejected") and order["status"] not in ("FILLED", status.upper()):
        with store.transaction():
            store.set_order_status(client_id, status.upper())
        states.move(cand, st.REJECTED if status == "rejected" else st.EXPIRED,
                    **({"skip_reason": cancelled_reason} if cancelled_reason and status != "rejected" else {}))
        return status.upper()
    return order["status"]
