"""Candidate states, daily counters and halts (T4).

Everything is read from the database each time, so there is no in-memory state to
lose in a crash or restart. Every state change runs inside one transaction: a
transition either happens completely or not at all.

Halts:
- auto halts (two losses in a row, daily loss limit) apply to one session. A new day clears them.
- manual halts (kill switch, `/stop`, a person's decision) survive across days until a person clears them.
"""
from bot import store as store_module

# Candidate states (BOT_PLAN_DETAILED.md section 4).
WATCHING, ARMED, SKIPPED = "WATCHING", "ARMED", "SKIPPED"
SIGNAL, RISK_CHECK, BLOCKED = "SIGNAL", "RISK_CHECK", "BLOCKED"
AWAIT_APPROVAL, SUBMITTED, REJECTED = "AWAIT_APPROVAL", "SUBMITTED", "REJECTED"
OPEN_POSITION, CLOSED, EXPIRED = "OPEN_POSITION", "CLOSED", "EXPIRED"

ALLOWED = {
    WATCHING: {ARMED, SKIPPED},
    ARMED: {SIGNAL, EXPIRED},
    SIGNAL: {RISK_CHECK},
    RISK_CHECK: {BLOCKED, AWAIT_APPROVAL, SUBMITTED},
    AWAIT_APPROVAL: {SUBMITTED, EXPIRED},
    SUBMITTED: {OPEN_POSITION, REJECTED, EXPIRED},
    OPEN_POSITION: {CLOSED},
    SKIPPED: set(),
    BLOCKED: set(),
    REJECTED: set(),
    CLOSED: set(),
    EXPIRED: set(),
}
STATES = set(ALLOWED)

# Names that can never clear a manual halt: only a person may.
SYSTEM_ACTORS = {"", "bot", "auto", "system", "runner", "scheduler"}

REASON_CONSECUTIVE = "consecutive losses reached the limit"
REASON_DAILY_LOSS = "daily loss limit reached"


class StateError(Exception):
    """An operation that the rules do not allow."""


def _cents(dollars):
    return store_module.to_cents(dollars)


class StateManager:
    def __init__(self, store):
        self.store = store

    # ----- days and candidates ---------------------------------------------

    def open_day(self, day, mode, now):
        """Return the session id for a trading day, creating it if needed.
        Calling again on the same day (after a restart) returns the same session."""
        existing = self.store.get_session(day)
        if existing:
            return existing["id"]
        return self.store.start_session(day, mode, now)

    def add_candidate(self, session_id, ticker):
        """Add a ticker to today's candidates in WATCHING. Returns the existing id if present."""
        for c in self.store.get_candidates(session_id):
            if c["ticker"] == ticker.upper():
                return c["id"]
        return self.store.add_candidate(session_id, ticker)

    def state_of(self, candidate_id):
        c = self.store.get_candidate(candidate_id)
        if c is None:
            raise StateError(f"no candidate {candidate_id}")
        return c["state"]

    def move(self, candidate_id, to_state, range_high=None, range_low=None, skip_reason=None):
        """Change a candidate's state. Prices are dollars and are stored as cents.
        Raises StateError for any move the rules do not allow."""
        if to_state not in STATES:
            raise StateError(f"unknown state {to_state!r}")
        with self.store.transaction():
            current = self.state_of(candidate_id)
            if to_state not in ALLOWED[current]:
                raise StateError(f"cannot move from {current} to {to_state}")
            self.store.set_candidate_state(
                candidate_id, to_state,
                range_high_cents=None if range_high is None else _cents(range_high),
                range_low_cents=None if range_low is None else _cents(range_low),
                skip_reason=skip_reason)
        return to_state

    # ----- counters ---------------------------------------------------------

    def trades_today(self, session_id):
        """Candidates that reached an order today. Rejected and expired orders still count:
        the limit is on orders sent, which is the conservative reading."""
        return len({o["candidate_id"] for o in self.store.orders_for_session(session_id)})

    def closed_trades(self, session_id):
        return self.store.trades_for_session(session_id)

    def consecutive_losses(self, session_id):
        """Losses in a row at the end of the day's closed trades (cents of pnl < 0)."""
        count = 0
        for t in reversed(self.closed_trades(session_id)):
            if t["pnl_cents"] < 0:
                count += 1
            else:
                break
        return count

    def realized_loss_cents(self, session_id):
        """Total of today's losing closed trades, as a positive number of cents."""
        return -sum(t["pnl_cents"] for t in self.closed_trades(session_id)
                    if t["pnl_cents"] < 0)

    def open_risk_cents(self, session_id):
        """Loss today's open positions would take if every stop filled (positive cents).
        Plan section 7 rule 4 counts open loss; the stop is the worst planned case."""
        total = 0
        open_ids = {c["id"] for c in self.store.get_candidates(session_id)
                    if c["state"] in (OPEN_POSITION, SUBMITTED, AWAIT_APPROVAL)}
        for o in self.store.orders_for_session(session_id):
            if o["candidate_id"] in open_ids and o["side"] == "buy" and o["stop_cents"]:
                qty = sum(f["qty"] for f in self.store.fills_for(o["id"])) or o["qty"]
                total += max(0, (o["limit_cents"] or 0) - o["stop_cents"]) * qty
        return total

    def committed_cash_cents(self, session_id, exclude_order=None):
        """Cash today's entries have used or reserved (positive cents).

        Filled shares count at their fill price; a working, sending or waiting order counts
        at its limit. Cash from a sale is never counted back the same day: in a cash account
        it has not settled (T+1), and buying with it and selling the same day would be a
        good-faith violation. So the bot's buying power only goes down during a day."""
        total = 0
        for o in self.store.orders_for_session(session_id):
            if o["side"] != "buy" or o["id"] == exclude_order:
                continue
            fills = self.store.fills_for(o["id"])
            if fills:
                total += sum(f["price_cents"] * f["qty"] for f in fills)
            elif o["status"] in ("AWAITING_APPROVAL", "SENDING", "SUBMITTED"):
                total += (o["limit_cents"] or 0) * o["qty"]
        return total

    # ----- halts ------------------------------------------------------------

    def active_halts(self, session_id):
        """Halts that apply now: this session's automatic halts plus every open manual halt."""
        session = self.store.open_halts(session_id=session_id, kind="auto")
        manual = self.store.open_halts(kind="manual")
        return session + manual

    def set_halt(self, session_id, reason, now, kind="auto"):
        with self.store.transaction():
            return self.store.set_halt(session_id, reason, now, kind=kind)

    def clear_manual_halt(self, halt_id, now, by):
        """Only a person can clear a manual halt. System names are refused."""
        if (by or "").strip().lower() in SYSTEM_ACTORS:
            raise StateError("only a person can clear a manual halt")
        halt = self.store.get_halt(halt_id)
        if halt is None:
            raise StateError(f"no halt {halt_id}")
        if halt["kind"] != "manual":
            raise StateError("only manual halts are cleared by hand; automatic halts clear at the new day")
        with self.store.transaction():
            self.store.clear_halt(halt_id, now, by)

    def check_auto_halts(self, session_id, limits, now):
        """Set automatic halts when the day's losses reach a limit.
        `limits` uses config names: max_consecutive_losses, max_daily_loss_usd.
        Returns the reasons of any halts set now. Safe to call repeatedly."""
        new = []
        open_auto = {h["reason"] for h in self.store.open_halts(session_id=session_id, kind="auto")}
        with self.store.transaction():
            if self.consecutive_losses(session_id) >= limits["max_consecutive_losses"]:
                if REASON_CONSECUTIVE not in open_auto:
                    self.store.set_halt(session_id, REASON_CONSECUTIVE, now, kind="auto")
                    new.append(REASON_CONSECUTIVE)
            if self.realized_loss_cents(session_id) >= _cents(limits["max_daily_loss_usd"]):
                if REASON_DAILY_LOSS not in open_auto:
                    self.store.set_halt(session_id, REASON_DAILY_LOSS, now, kind="auto")
                    new.append(REASON_DAILY_LOSS)
        return new

    # ----- the gate for a new trade ----------------------------------------

    def can_enter(self, session_id, candidate_id, limits):
        """(allowed, reason). This is the state-level gate; risk.py adds the money checks."""
        halts = self.active_halts(session_id)
        if halts:
            return False, "halted: " + "; ".join(h["reason"] for h in halts)
        if any(o["candidate_id"] == candidate_id
               for o in self.store.orders_for_session(session_id)):
            return False, "this candidate already had its one trade today"
        state = self.state_of(candidate_id)
        if state != ARMED:
            return False, f"candidate is {state}, not ARMED"
        if self.trades_today(session_id) >= limits["max_trades_per_day"]:
            return False, "daily trade limit reached"
        return True, "ok"
