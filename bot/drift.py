"""Live-versus-replay drift check, after the close.

The backtest is only worth something if live trading does what the backtest does. After
the close, today's bars are replayed through the same research engine and compared with
what the live bot did, ticker by ticker:

  - did both trade, or both stand aside?
  - entry fill against the replay's assumed fill (in basis points)
  - exit reason and R

A difference is "explained" when live had a reason the replay cannot see: a spread
check, your approval or rejection, stale data, a broker problem. Anything else is
"unexplained" and worth a look: it can mean a bug, or data that changed after the fact.
"""
from __future__ import annotations

from bot import research, runner


LIVE_ONLY = ("spread", "approval", "rejected by", "stale", "broker", "not filled", "entry window closed",
             "kill switch", "quote", "came too late")


def _live(store, sid, symbol_cids):
    trades = {t["candidate_id"]: t for t in store.trades_for_session(sid)}
    orders = {}
    for o in store.orders_for_session(sid):
        if o["side"] == "buy":
            orders[o["candidate_id"]] = o
    out = {}
    for sym, cid in symbol_cids.items():
        c = store.get_candidate(cid)
        o = orders.get(cid)
        fills = store.fills_for(o["id"]) if o else []
        qty = sum(f["qty"] for f in fills)
        out[sym] = {"state": c["state"], "reason": c["skip_reason"] or "",
                    "traded": qty > 0,
                    "fill_c": round(sum(f["price_cents"] * f["qty"] for f in fills) / qty) if qty else None,
                    "exit": trades[cid]["exit_reason"] if cid in trades else None,
                    "r": trades[cid]["r_multiple"] if cid in trades else None}
    return out


def check(store, sid, day, charts, cfg, equity_c, symbol_cids):
    """charts: {symbol: Chart} for today (SPY optional). symbol_cids: {symbol: candidate id}
    for the tickers the live bot was watching. Returns a JSON-ready dict."""
    syms = [s for s in symbol_cids if s in charts]
    rep = research.simulate_day(day, charts, cfg, equity_c, spy=charts.get("SPY"), symbols=syms)
    replay = {t["ticker"]: t for t in rep["trades"]}
    live = _live(store, sid, symbol_cids)
    comm = runner.commission_c(cfg)
    rows = []
    for sym in sorted(symbol_cids):
        lv = live[sym]
        if sym not in charts:
            rows.append({"ticker": sym, "status": "no data", "detail": "no bars to replay"})
            continue
        rp = replay.get(sym)
        row = {"ticker": sym, "live_traded": lv["traded"], "replay_traded": bool(rp),
               "live_exit": lv["exit"], "replay_exit": rp["reason"] if rp else None,
               "live_r": lv["r"], "replay_r": rp["r"] if rp else None}
        if lv["traded"] and rp:
            replay_fill = rp["entry_c"] - comm
            bps = round((lv["fill_c"] - replay_fill) / replay_fill * 10000, 1) if replay_fill else None
            row["entry_diff_bps"] = bps
            if lv["exit"] and lv["exit"] != rp["reason"] and lv["exit"] not in ("flatten", "time"):
                row.update(status="unexplained", detail=f"exit was {lv['exit']} live, {rp['reason']} in replay")
            else:
                row.update(status="match", detail=f"entry {bps:+} bps against the replay" if bps is not None else "both traded")
        elif not lv["traded"] and not rp:
            row.update(status="match", detail="both stood aside")
        elif rp and not lv["traded"]:
            why = lv["reason"] or lv["state"]
            known = any(k in why.lower() for k in LIVE_ONLY)
            row.update(status="explained" if known else "unexplained",
                       detail=f"replay traded, live did not: {why}")
        else:
            why = rep["skipped"].get(sym, "no trigger in the replay")
            row.update(status="unexplained", detail=f"live traded, replay did not: {why}")
        rows.append(row)
    bad = sum(1 for r in rows if r["status"] == "unexplained")
    return {"day": day.isoformat(), "rows": rows, "unexplained": bad,
            "explained": sum(1 for r in rows if r["status"] == "explained")}


def text(result):
    rows = result["rows"]
    head = (f"DRIFT CHECK (live vs replay): {len(rows)} ticker(s), "
            f"{result['unexplained']} unexplained, {result['explained']} explained")
    lines = [head]
    for r in rows:
        if r["status"] != "match":
            lines.append(f"- {r['ticker']}: {r['status']}: {r['detail']}")
    return "\n".join(lines)


def symbol_cids(store, sid, symbols):
    """{symbol: candidate id} for today's runners."""
    cands = {c["ticker"]: c["id"] for c in store.get_candidates(sid)}
    return {s: cands[s] for s in symbols if s in cands}


