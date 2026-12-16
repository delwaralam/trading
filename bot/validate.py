"""Validation gate (T21): the checks in BOT_PLAN_DETAILED.md section 7A, run on real results.

gate() returns (passed, failures). A failure lists every check that did not pass.
Nothing here tunes the strategy: it only judges results that were produced already.
"""
from __future__ import annotations

from bot.backtest import MAX_DRAWDOWN_PCT, MIN_TRADES


def gate(in_sample, out_of_sample):
    """in_sample and out_of_sample are backtest.Metrics. Returns (passed, [failure text])."""
    fails = []
    if in_sample.trades < MIN_TRADES:
        fails.append(f"only {in_sample.trades} historical trades; the gate needs {MIN_TRADES}")
    if in_sample.expectancy_c <= 0:
        fails.append("expectancy is not above zero after costs (in-sample)")
    if out_of_sample.trades == 0:
        fails.append("no out-of-sample trades: the out-of-sample test did not run")
    elif out_of_sample.expectancy_c <= 0:
        fails.append("expectancy is not above zero out of sample")
    if in_sample.max_drawdown_pct > MAX_DRAWDOWN_PCT:
        fails.append(f"max drawdown {in_sample.max_drawdown_pct}% is above {MAX_DRAWDOWN_PCT}%")
    return (not fails), fails


def report(in_sample, out_of_sample, costs_note):
    """Plain-text report: the numbers the gate reads, plus what was not modelled."""
    def block(name, m):
        be = "n/a" if m.breakeven_win_rate == float("inf") else f"{m.breakeven_win_rate:.1%}"
        return "\n".join([
            f"{name}: {m.days} day(s), {m.trades} trade(s), {m.wins} win(s)",
            f"  win rate {m.win_rate:.1%} (break-even {be}), avg win {m.avg_win_r}R, avg loss {m.avg_loss_r}R",
            f"  expectancy {m.avg_r}R per trade, ${m.expectancy_c / 100:,.2f} per trade",
            f"  total P&L ${m.total_pnl_c / 100:,.2f}, max drawdown {m.max_drawdown_pct}%",
            f"  longest losing streak {m.longest_losing_streak}",
        ])
    passed, fails = gate(in_sample, out_of_sample)
    lines = [block("In sample", in_sample), block("Out of sample", out_of_sample),
             f"Costs modelled: {costs_note}", ""]
    if passed:
        lines.append("GATE: PASS")
    else:
        lines.append("GATE: FAIL")
        lines += ["  - " + f for f in fails]
    return "\n".join(lines)
