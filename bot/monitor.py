"""Strategy health and stage progress (plan sections 4 and 14).

Section 14 says to stop the strategy, and look at it, when any of these happen:
  - drawdown from starting equity beyond strategy_max_drawdown_pct (10%)
  - expectancy below zero over the last 50 trades
  - average entry slippage beyond strategy_slippage_multiple (2x) the assumed slippage

These are warnings for a person. The bot does not change its own rules.

Section 4 stages, with the conditions to leave each one:
  1 supervised paper  60+ trades, expectancy > 0, zero rule breaches -> stage 2
  2 automatic paper   the full validation gate (validate.gate) passes -> stage 3
  3 small live        20+ live trades, live expectancy > 0, slippage within 2x -> stage 4
  4 normal live       ongoing; the section 14 warnings still apply
"""
from __future__ import annotations

from bot import backtest

RECENT = 50


def _trades(store, mode=None):
    rows = store.trades_detailed()
    if mode:
        rows = [t for t in rows if t["mode"] == mode]
    return [{"r": t["r_multiple"] or 0.0, "pnl_c": t["pnl_cents"]} for t in rows]


def slippage_bps(store):
    """Average entry slippage against the signal price, in basis points, or None."""
    slips = []
    for r in store.executions(limit=500):
        fills = r["fills"]
        qty = sum(f["qty"] for f in fills)
        if not qty or not r["signal_cents"]:
            continue
        avg = sum(f["price_cents"] * f["qty"] for f in fills) / qty
        slips.append((avg - r["signal_cents"]) / r["signal_cents"] * 10000)
    return round(sum(slips) / len(slips), 1) if slips else None


def rule_breaches(store):
    """Events that mean a rule was broken rather than enforced: an order outside the
    rules is impossible by design, so this counts the failures the plan names as
    breaches: reconciliation mismatches and errors."""
    n = 0
    for e in store.search_events(limit=100000)[0]:
        if e["event"] == "ERROR":
            n += 1
        elif e["event"] == "HALT" and "reconciliation" in (e["payload"] or ""):
            n += 1
    return n


def health(store, cfg):
    """{checks: [...], warnings: [...]} for the panel and the daily report."""
    start_c = int(round(cfg["budget"] * 100))
    trades = _trades(store)
    m = backtest.metrics(trades, 0, start_c)
    recent = trades[-RECENT:]
    recent_exp = round(sum(t["pnl_c"] for t in recent) / len(recent), 2) if recent else None
    slip = slippage_bps(store)
    assumed_bps = cfg["slippage_per_side_pct"] * 100
    slip_limit = assumed_bps * cfg["strategy_slippage_multiple"]
    checks = [
        {"name": "Drawdown from start", "value": m.max_drawdown_pct, "unit": "%",
         "limit": cfg["strategy_max_drawdown_pct"],
         "ok": m.max_drawdown_pct <= cfg["strategy_max_drawdown_pct"]},
        {"name": f"Expectancy, last {min(RECENT, len(recent))} trades", "value": recent_exp, "unit": "c",
         "limit": 0, "ok": None if not recent else (recent_exp >= 0 or len(recent) < RECENT)},
        {"name": "Average entry slippage", "value": slip, "unit": "bps", "limit": round(slip_limit, 1),
         "ok": None if slip is None else slip <= slip_limit},
    ]
    warnings = []
    if checks[0]["ok"] is False:
        warnings.append(f"drawdown {m.max_drawdown_pct}% is beyond {cfg['strategy_max_drawdown_pct']}%")
    if recent and len(recent) >= RECENT and recent_exp < 0:
        warnings.append(f"expectancy over the last {RECENT} trades is negative "
                        f"(${recent_exp / 100:,.2f} a trade)")
    if checks[2]["ok"] is False:
        warnings.append(f"entry slippage averages {slip} bps, more than "
                        f"{cfg['strategy_slippage_multiple']}x the {assumed_bps:.0f} bps assumed")
    return {"checks": checks, "warnings": warnings, "trades": len(trades)}


def strategy_warnings(store, cfg):
    return health(store, cfg)["warnings"]


def stage_progress(store, cfg, gate=None):
    """Where the bot stands against the leave-conditions of its configured stage."""
    stage = cfg.get("stage", 1)
    paper = _trades(store, "paper")
    live = _trades(store, "live")
    breaches = rule_breaches(store)
    slip = slippage_bps(store)
    slip_limit = cfg["slippage_per_side_pct"] * 100 * cfg["strategy_slippage_multiple"]

    def exp(ts):
        """Average P&L per trade in dollars."""
        return round(sum(t["pnl_c"] for t in ts) / len(ts) / 100, 2) if ts else None

    names = {1: "Supervised paper", 2: "Automatic paper", 3: "Small live", 4: "Normal live"}
    if stage == 1:
        e = exp(paper)
        items = [
            {"name": "Paper trades", "have": len(paper), "need": 60, "ok": len(paper) >= 60},
            {"name": "Expectancy above $0 ($/trade)", "have": e, "need": 0, "ok": e is not None and e > 0},
            {"name": "Rule breaches", "have": breaches, "need": 0, "ok": breaches == 0},
        ]
        nxt = "Move to stage 2: set approval_required to false and stage to 2."
    elif stage == 2:
        ok = bool(gate and gate.get("passed"))
        items = [{"name": "Validation gate", "have": "passed" if ok else "not yet", "need": "passed", "ok": ok}]
        nxt = "Move to stage 3: switch to a live account with the small budget, set live_confirmed by hand."
    elif stage == 3:
        e = exp(live)
        items = [
            {"name": "Live trades", "have": len(live), "need": 20, "ok": len(live) >= 20},
            {"name": "Live expectancy above $0 ($/trade)", "have": e, "need": 0, "ok": e is not None and e > 0},
            {"name": "Slippage within limit (bps)", "have": slip, "need": round(slip_limit, 1),
             "ok": slip is not None and slip <= slip_limit},
        ]
        nxt = "Move to stage 4: raise the budget in small steps."
    else:
        items, nxt = [], "Keep watching the strategy checks."
    return {"stage": stage, "name": names.get(stage, "?"), "items": items,
            "ready": bool(items) and all(i["ok"] for i in items), "next": nxt}
