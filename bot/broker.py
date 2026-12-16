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
DATA_HOST = "https://data.alpaca.markets"           # market data (quotes); IEX feed on free plans
LIVE_HOST = "https://api.alpaca.markets"
KEY_ENV = "ALPACA_KEY_ID"
SECRET_ENV = "ALPACA_SECRET_KEY"
TIMEOUT = 15


class BrokerError(Exception):
    pass


class BrokerUnreachable(BrokerError):
    """The request may or may not have reached the broker (network error or timeout)."""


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
        raise BrokerUnreachable(f"broker unreachable ({type(e).__name__})")


class AlpacaBroker:
    def __init__(self, mode, key_id, secret, transport=default_transport, sleep=None):
        if mode not in ("paper", "live"):
            raise BrokerError("mode must be paper or live")
        if not key_id or not secret:
            raise BrokerError("Alpaca keys are not set in the environment")
        self.mode = mode
        self.base = PAPER_HOST if mode == "paper" else LIVE_HOST
        self._headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret,
                         "Content-Type": "application/json", "Accept": "application/json"}
        self._transport = transport
        import time as _time
        self._sleep = sleep or _time.sleep

    @classmethod
    def from_env(cls, mode, transport=default_transport):
        return cls(mode, os.environ.get(KEY_ENV, ""), os.environ.get(SECRET_ENV, ""), transport)

    def _call(self, method, path, body=None, host=None):
        """One request. GET and DELETE are retried up to 3 times on network errors, with
        backoff (1 s, 2 s). An order POST is never retried: after a network error the
        caller looks the order up by its client id instead (plan section 8)."""
        url = (host or self.base) + path
        tries = 3 if method in ("GET", "DELETE") else 1
        for attempt in range(tries):
            try:
                status, payload = self._transport(method, url, self._headers, body)
                break
            except BrokerUnreachable:
                if attempt == tries - 1:
                    raise
                self._sleep(2 ** attempt)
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
            "multiplier": int(float(a.get("multiplier") or 1)),   # 1 = cash, 2 or 4 = margin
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

    def order_by_client_id(self, client_order_id):
        """The order with this client id, or None if the broker has no such order."""
        try:
            o = self._call("GET", f"/v2/orders:by_client_order_id?client_order_id={client_order_id}")
        except BrokerUnreachable:
            raise
        except BrokerError as e:
            if "HTTP 404" in str(e):
                return None
            raise
        return {"id": str(o["id"]), "status": o["status"],
                "filled_qty": int(float(o.get("filled_qty") or 0)),
                "filled_avg_c": None if not o.get("filled_avg_price") else _cents(o["filled_avg_price"])}

    def open_orders(self):
        """Open orders (entries and bracket legs) as [{id, client_order_id, symbol, side, status}]."""
        out = []
        for o in self._call("GET", "/v2/orders?status=open&limit=500") or []:
            out.append({"id": str(o["id"]), "client_order_id": o.get("client_order_id") or "",
                        "symbol": str(o.get("symbol", "")).upper(), "side": o.get("side", ""),
                        "status": o.get("status", "")})
        return out

    def clock(self):
        """The broker's market clock: {is_open, next_open, next_close} (ISO strings)."""
        c = self._call("GET", "/v2/clock")
        return {"is_open": bool(c.get("is_open")), "next_open": c.get("next_open"),
                "next_close": c.get("next_close"), "timestamp": c.get("timestamp")}

    def latest_quote(self, symbol):
        """Best bid and ask in cents from the data API (IEX feed on free plans).
        IEX alone can show a wider spread than the whole market."""
        q = self._call("GET", f"/v2/stocks/{symbol.upper()}/quotes/latest?feed=iex", host=DATA_HOST)
        q = (q or {}).get("quote") or {}
        bid, ask = q.get("bp"), q.get("ap")
        if not bid or not ask:
            raise BrokerError(f"no quote for {symbol.upper()}")
        return {"bid_c": _cents(bid), "ask_c": _cents(ask), "time": q.get("t")}

    def bars(self, symbol, start_iso, end_iso, page_token=None, feed="sip", timeframe="5Min"):
        """One page of historical bars (split-adjusted) from the data API. Returns the raw
        payload: {"bars": [{t, o, h, l, c, v, ...}], "symbol", "next_page_token"}."""
        from urllib.parse import urlencode
        q = {"timeframe": timeframe, "start": start_iso, "end": end_iso, "limit": 10000,
             "adjustment": "split", "feed": feed, "sort": "asc"}
        if page_token:
            q["page_token"] = page_token
        return self._call("GET", f"/v2/stocks/{symbol.upper()}/bars?{urlencode(q)}",
                          host=DATA_HOST) or {}

    def cancel(self, order_id):
        self._call("DELETE", f"/v2/orders/{order_id}")

    def close_position(self, symbol):
        """Close a whole position at market. Returns the closing order's id (Alpaca replies
        with the order it created), or None if the reply has none."""
        o = self._call("DELETE", f"/v2/positions/{symbol.upper()}")
        return str(o["id"]) if isinstance(o, dict) and o.get("id") else None
