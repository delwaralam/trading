"""Position sizing: fixed dollar risk per trade (T9). Integer cents throughout.

Rules (BOT_PLAN_DETAILED.md sections 6 and 7A):
- Loss per share = (entry - stop) + a slippage allowance (max_slippage_pct of entry).
- Shares = floor(max_loss_per_trade / loss per share). At least 1 share, or skip.
- A setup that fits only without the slippage allowance is skipped.
- The position may not exceed max_position_pct of equity, and must leave cash_buffer_pct in cash.
- Orders must sit between min_order_usd and max_order_usd.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Size:
    ok: bool
    reason: str
    shares: int = 0
    cost_c: int = 0              # shares x entry
    loss_c: int = 0              # estimated loss at the stop, with the slippage allowance
    slippage_c: int = 0          # per-share allowance used


def size_position(entry_c, stop_c, equity_c, cash_c, cfg):
    """How many whole shares to buy so the stop loss stays within max_loss_per_trade."""
    if entry_c <= 0:
        return Size(False, "entry price must be positive")
    if stop_c >= entry_c:
        return Size(False, "stop must be below entry")
    max_loss_c = int(round(cfg["max_loss_per_trade_usd"] * 100))
    slip_c = int(round(entry_c * cfg["max_slippage_pct"] / 100.0))
    per_share_c = (entry_c - stop_c) + slip_c

    shares = max_loss_c // per_share_c
    if shares < 1:
        without_slip = max_loss_c // (entry_c - stop_c)
        if without_slip >= 1:
            return Size(False, "fits only without the slippage allowance: skipped")
        return Size(False, "one share risks more than the per-trade loss limit")

    cost_c = shares * entry_c
    min_c = int(round(cfg["min_order_usd"] * 100))
    max_c = int(round(cfg["max_order_usd"] * 100))
    if cost_c < min_c:
        return Size(False, "order below the minimum order size")
    if cost_c > max_c:
        return Size(False, "order above the maximum order size")
    position_cap_c = equity_c * cfg["max_position_pct"] // 100
    if cost_c > position_cap_c:
        return Size(False, "position above max_position_pct of equity")
    buffer_c = equity_c * cfg["cash_buffer_pct"] // 100
    if cost_c > cash_c - buffer_c:
        return Size(False, "position does not leave the cash buffer")

    return Size(True, "sized", shares=shares, cost_c=cost_c,
                loss_c=shares * per_share_c, slippage_c=slip_c)
