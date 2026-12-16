"""Telegram commands (T17). Only the configured chat id may send them.

Other senders get no reply, so the bot does not reveal that it exists.
Commands: /status /stop /start /flatten /today /help. Anything else is refused.

/stop sets a manual kill switch and cancels open entry orders that have not filled.
/start clears only kill-switch halts. It never clears a daily-loss halt, a broker
halt or a reconciliation halt; those need a person to look at the cause.
"""
from __future__ import annotations

from bot import market_calendar as mc
from bot import state as st

COMMANDS = ("/status", "/stop", "/start", "/flatten", "/today", "/help")
KILL_REASON = "kill switch on (Telegram /stop)"


class Controller:
    def __init__(self, store, states, broker, chat_id, session_id, cfg, clock):
        """clock: zero-argument callable returning an aware UTC datetime."""
        self.store = store
        self.states = states
        self.broker = broker
        self.chat_id = str(chat_id or "")
        self._session = session_id          # an id, or a callable giving today's id
        self.cfg = cfg
        self.clock = clock

    @property
    def sid(self):
        return self._session() if callable(self._session) else self._session

    def handle(self, text, from_chat):
        """Reply text, or None when the sender is not allowed (no reply at all)."""
        if not self.chat_id or str(from_chat) != self.chat_id:
            return None
        word = (text or "").strip().split()
        if not word:
            return "Send /help for the list of commands."
        cmd = word[0].lower().split("@")[0]
        if cmd not in COMMANDS:
            return f"Unknown command. {self._help()}"
        return getattr(self, "_cmd_" + cmd[1:])()

    # ----- commands -------------------------------------------------------

    def _help(self):
        return "Commands: " + " ".join(COMMANDS)

    def _cmd_help(self):
        return self._help()

    def _cmd_status(self):
        now = self.clock()
        open_pos = self._open_positions()
        halts = [h["reason"] for h in self.states.active_halts(self.sid)]
        return "\n".join([
            f"Status {mc.to_ny(now).strftime('%Y-%m-%d %H:%M')} New York",
            f"Mode: {self.cfg['mode']}",
            f"Trades today: {self.states.trades_today(self.sid)}",
            f"Risk used: ${self.states.realized_loss_cents(self.sid) / 100:,.2f}",
            "Open: " + (", ".join(f"{s} {q} sh" for s, q in open_pos) or "none"),
            "Halts: " + ("; ".join(halts) or "none"),
        ])

    def _cmd_stop(self):
        now = self.clock()
        self.states.set_halt(self.sid, KILL_REASON, now, kind="manual")
        cancelled = []
        for o in self.store.orders_for_session(self.sid):
            if o["status"] == "SUBMITTED" and o["broker_id"]:
                try:
                    self.broker.cancel(o["broker_id"])
                    self.store.set_order_status(o["id"], "CANCELED")
                    self.states.move(o["candidate_id"], st.EXPIRED)
                    cancelled.append(o["id"])
                except Exception as e:  # report, never raise into the chat
                    cancelled.append(f"{o['id']} (cancel failed: {type(e).__name__})")
        self._event("KILL", {"action": "stop", "cancelled": cancelled}, now)
        return "Kill switch ON. No new entries. Cancelled: " + (", ".join(cancelled) or "none")

    def _cmd_start(self):
        now = self.clock()
        cleared = []
        for h in self.store.open_halts(session_id=self.sid, kind="manual"):
            if h["reason"] == KILL_REASON:
                self.states.clear_manual_halt(h["id"], now, by=f"telegram:{self.chat_id}")
                cleared.append(h["reason"])
        if not cleared:
            return "No kill switch was on. Other halts are not cleared by /start."
        remaining = [h["reason"] for h in self.states.active_halts(self.sid)]
        tail = ("Still halted: " + "; ".join(remaining)) if remaining else "No halts active."
        return "Kill switch OFF. " + tail

    def _cmd_flatten(self):
        now = self.clock()
        sent = []
        for sym, qty in self._open_positions():
            try:
                self.broker.close_position(sym)
                sent.append(f"{sym} {qty} sh")
            except Exception as e:
                sent.append(f"{sym} FAILED ({type(e).__name__})")
        self._event("FLATTEN", {"requested": sent}, now)
        return "Flatten requested at market: " + (", ".join(sent) or "no open positions")

    def _cmd_today(self):
        events = self.store.list_events(limit=20, session_id=self.sid)
        if not events:
            return "No decisions today yet."
        lines = []
        for e in reversed(events):
            t = mc.to_ny(_parse(e["time_utc"])).strftime("%H:%M")
            lines.append(f"{t} {e['event']} {e['payload'] or ''}".rstrip())
        return "\n".join(lines[-20:])

    # ----- helpers --------------------------------------------------------

    def _open_positions(self):
        out = []
        for c in self.store.get_candidates(self.sid):
            if c["state"] == st.OPEN_POSITION:
                qty = sum(int(o["qty"]) for o in self.store.orders_for_session(self.sid)
                          if o["candidate_id"] == c["id"] and o["status"] == "FILLED")
                out.append((c["ticker"], qty))
        return out

    def _event(self, name, payload, now):
        self.store.add_event(self.sid, now, name, payload)


def _parse(text):
    from datetime import datetime
    return datetime.fromisoformat(text.replace("Z", "+00:00"))
