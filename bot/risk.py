"""Pre-trade risk checks (T10). Every order passes through `check()`.

Checks run in the order of BOT_PLAN_DETAILED.md section 7 and stop at the first BLOCK.
The result is PASS or BLOCK with a reason. The order module refuses to send anything
that is not a PASS, so this is the only gate between a signal and the broker.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time

from bot import market_calendar as mc


@dataclass(frozen=True)
class Verdict:
    passed: bool
    reason: str
    failed_check: str = ""


def _hm(text):
    h, m = (int(x) for x in str(text).split(":"))
    return time(h, m)


def check(ctx, cfg):
    """ctx: a dict with the facts at decision time. Missing facts BLOCK (fail closed).

    Required keys:
      kill_switch (bool), daily_halt (bool), trades_today (int),
      day_loss_c (int, realized loss so far today plus the loss every open position
                  would take at its stop, >= 0),
      ticker (str), entry_c, stop_c, target_c, qty (int), shares_cost_c (int),
      cash_c (int), equity_c (int), now (aware datetime, UTC),
      market_open (bool), data_age_seconds (float or None), trade_loss_c (int)
    """
    def block(name, why):
        return Verdict(False, why, name)

    try:
        f = _facts(ctx)
    except KeyError as e:
        return block("facts", f"missing fact: {e.args[0]}")

    if f["kill_switch"]:
        return block("kill_switch", "kill switch is on")
    if f["daily_halt"]:
        return block("daily_halt", "daily halt is active")
    if f["trades_today"] >= cfg["max_trades_per_day"]:
        return block("trade_count", f"already {f['trades_today']} trades today (max {cfg['max_trades_per_day']})")
    if f["day_loss_c"] + f["trade_loss_c"] > round(cfg["max_daily_loss_usd"] * 100):
        return block("daily_loss", "this trade's max loss would exceed the daily loss limit")
    if f["stop_c"] is None or f["stop_c"] >= f["entry_c"] or f["stop_c"] <= 0:
        return block("stop", "stop is missing or not below entry")
    risk = f["entry_c"] - f["stop_c"]
    reward = f["target_c"] - f["entry_c"]
    if reward <= 0 or reward < risk * cfg["min_reward_risk"]:
        return block("reward_risk", f"reward:risk below {cfg['min_reward_risk']}")
    if f["qty"] < 1:
        return block("quantity", "quantity must be at least 1 whole share")
    if f["shares_cost_c"] > f["cash_c"] - f["equity_c"] * cfg["cash_buffer_pct"] // 100:
        return block("cash_buffer", "position does not fit the cash buffer")

    local = mc.to_ny(f["now"])
    times = mc.day_times(local.date(), cfg)            # early closes end the window sooner
    until = times["entries_until"] if times else _hm(cfg["no_entries_after"])
    if not (_hm(cfg["no_entries_before"]) <= local.time() < until):
        return block("entry_window", f"outside the entry window {cfg['no_entries_before']} to {until.strftime('%H:%M')}")
    if not f["market_open"]:
        return block("market", "market is closed")
    age = f["data_age_seconds"]
    if age is None or age > 120:
        return block("data_fresh", "market data is stale or missing")
    if f["ticker"] in {t.upper() for t in cfg.get("blocked", [])}:
        return block("blocked_ticker", f"{f['ticker']} is on the blocked list")
    if cfg["mode"] not in ("paper", "live"):
        return block("mode", "mode must be paper or live")
    if cfg["mode"] == "live" and not cfg.get("live_confirmed"):
        return block("live_confirmed", "live trading needs live_confirmed set by hand")

    return Verdict(True, "PASS")


def _facts(ctx):
    return {
        "kill_switch": bool(ctx["kill_switch"]),
        "daily_halt": bool(ctx["daily_halt"]),
        "trades_today": int(ctx["trades_today"]),
        "day_loss_c": int(ctx["day_loss_c"]),
        "trade_loss_c": int(ctx["trade_loss_c"]),
        "ticker": str(ctx["ticker"]).upper(),
        "entry_c": int(ctx["entry_c"]),
        "stop_c": ctx["stop_c"],
        "target_c": int(ctx["target_c"]),
        "qty": int(ctx["qty"]),
        "shares_cost_c": int(ctx["shares_cost_c"]),
        "cash_c": int(ctx["cash_c"]),
        "equity_c": int(ctx["equity_c"]),
        "now": ctx["now"],
        "market_open": bool(ctx["market_open"]),
        "data_age_seconds": ctx["data_age_seconds"],
    }
