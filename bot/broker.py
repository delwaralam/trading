"""Alpaca broker adapter (T12). Standard library only.

Keys come from environment variables (ALPACA_KEY_ID, ALPACA_SECRET_KEY) and are
never written to a file, a log or an error message. The paper or live host follows
the config `mode`, and the adapter refuses a mismatch. The transport is injectable so
tests never reach the network.

Orders are only SENT by bot/orders.py, after bot/risk.py returns PASS. This module
does not check risk itself; it is the wire format only.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

PAPER_HOST = "https://paper-api.alpaca.markets"
LIVE_HOST = "https://api.alpaca.markets"
KEY_ENV = "ALPACA_KEY_ID"
SECRET_ENV = "ALPACA_SECRET_KEY"
TIMEOUT = 15


class BrokerError(Exception):
    pass


def _cents(dollars):
    return int(round(float(dollars) * 100))


def _dollars(cents):
    return f"{cents / 100:.2f}"


def default_transport(method, url, headers, body):
    """Real HTTP call. Returns (status, parsed_json_or_None)."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = {"message": "non-JSON error reply"}
        return e.code, payload
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise BrokerError(f"broker unreachable ({type(e).__name__})")


class AlpacaBroker:
    def __init__(self, mode, key_id, secret, transport=default_transport):
        if mode not in ("paper", "live"):
            raise BrokerError("mode must be paper or live")
        if not key_id or not secret:
            raise BrokerError("Alpaca keys are not set in the environment")
        self.mode = mode
        self.base = PAPER_HOST if mode == "paper" else LIVE_HOST
        self._headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret,
                         "Content-Type": "application/json", "Accept": "application/json"}
        self._transport = transport

    @classmethod
    def from_env(cls, mode, transport=default_transport):
        return cls(mode, os.environ.get(KEY_ENV, ""), os.environ.get(SECRET_ENV, ""), transport)

    def _call(self, method, path, body=None):
        status, payload = self._transport(method, self.base + path, self._headers, body)
        if status >= 400:
            msg = (payload or {}).get("message", "request failed") if isinstance(payload, dict) else "request failed"
            raise BrokerError(f"{method} {path} -> HTTP {status}: {msg}")
        return payload

    def account(self):
        a = self._call("GET", "/v2/account")
        return {
            "equity_c": _cents(a["equity"]),
            "cash_c": _cents(a["cash"]),
            "buying_power_c": _cents(a["buying_power"]),
            "trading_blocked": bool(a.get("trading_blocked")) or bool(a.get("account_blocked")),
        }

    def positions(self):
        out = []
        for p in self._call("GET", "/v2/positions") or []:
            out.append({
                "symbol": p["symbol"].upper(),
                "qty": int(float(p["qty"])),
                "avg_entry_c": _cents(p["avg_entry_price"]),
                "market_value_c": _cents(p["market_value"]),
            })
        return out

    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        """Buy limit with attached take-profit and stop-loss. Returns the broker order id."""
        if qty < 1:
            raise BrokerError("quantity must be at least 1")
        if not (stop_c < limit_c < target_c):
            raise BrokerError("bracket needs stop < limit < target")
        body = {
            "symbol": symbol.upper(),
            "qty": str(int(qty)),
            "side": "buy",
            "type": "limit",
            "limit_price": _dollars(limit_c),
            "time_in_force": "day",
            "order_class": "bracket",
            "client_order_id": client_order_id,
            "take_profit": {"limit_price": _dollars(target_c)},
            "stop_loss": {"stop_price": _dollars(stop_c)},
        }
        resp = self._call("POST", "/v2/orders", body)
        return str(resp["id"])

    def order(self, order_id):
        o = self._call("GET", f"/v2/orders/{order_id}")
        return {"id": str(o["id"]), "status": o["status"],
                "filled_qty": int(float(o.get("filled_qty") or 0)),
                "filled_avg_c": None if not o.get("filled_avg_price") else _cents(o["filled_avg_price"])}

    def order_legs(self, order_id):
        """The bracket's child legs (take-profit and stop-loss) with their fills.
        Returns [{"id", "type", "status", "filled_avg_c"}]. Shape per Alpaca's nested order view."""
        o = self._call("GET", f"/v2/orders/{order_id}?nested=true")
        legs = []
        for leg in o.get("legs") or []:
            legs.append({"id": str(leg["id"]), "type": leg.get("type", ""),
                         "status": leg.get("status", ""),
                         "filled_avg_c": None if not leg.get("filled_avg_price")
                         else _cents(leg["filled_avg_price"])})
        return legs

    def cancel(self, order_id):
        self._call("DELETE", f"/v2/orders/{order_id}")

    def close_position(self, symbol):
        self._call("DELETE", f"/v2/positions/{symbol.upper()}")
