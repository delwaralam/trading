"""Exit simulation for replay and backtest (T8 follow-on). Integer cents.

Walk the bars after the entry. The first bar that touches the stop or the target
decides the exit. If one bar touches BOTH, the stop is assumed to fill first: the
pessimistic choice, since the bar does not say which came first. At the flat-by
time, the position closes at that bar's close.
"""
from __future__ import annotations

from dataclasses import dataclass

from bot import market_calendar as mc


@dataclass(frozen=True)
class Exit:
    price_c: int
    reason: str            # "stop", "target", "time", "open"
    bar_start: object      # UTC datetime of the bar where the exit happened
    r_multiple: float      # profit or loss in units of 1R


def simulate(plan, bars, flat_by_ny_time):
    """Exit for one long position. `bars` are the Bar objects AFTER the entry bar, in order.
    `flat_by_ny_time` is a datetime.time (New York)."""
    risk = plan.risk_c
    for b in bars:
        if mc.to_ny(b.start).time() >= flat_by_ny_time:
            return _at(plan, b.close_c, "time", b.start)
        if b.low_c <= plan.stop_c:
            return _at(plan, plan.stop_c, "stop", b.start)
        if b.high_c >= plan.target_c:
            return _at(plan, plan.target_c, "target", b.start)
    last = bars[-1] if bars else None
    if last is None:
        return None
    return _at(plan, last.close_c, "open", last.start)


def _at(plan, price_c, reason, when):
    r = (price_c - plan.entry_c) / plan.risk_c if plan.risk_c else 0.0
    return Exit(price_c=price_c, reason=reason, bar_start=when, r_multiple=round(r, 4))
