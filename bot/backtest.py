"""Backtest harness (T20) and validation gate (T21).

run_backtest replays each day through bot/runner.py, with a fresh database per day,
so no day can see another day's state. Metrics are computed from the trades only.

Costs: the only cost modelled is the slippage allowance used for sizing. Fills are
at the limit price, which is the worse end of the buffer. Commissions and fees are NOT
modelled. The report states this, so a result cannot look more complete than it is.

The gate (BOT_PLAN_DETAILED.md section 7A) is checked by gate(). It returns every
failed check, not just the first, so the report shows the whole picture.
"""
from __future__ import annotations

from dataclasses import dataclass

from bot import runner, state as st, store as store_module

MIN_TRADES = 100
MAX_DRAWDOWN_PCT = 10.0


class _SimBroker:
    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        return f"sim-{client_order_id}"


@dataclass(frozen=True)
class Metrics:
    trades: int
    wins: int
    win_rate: float          # fraction 0..1
    avg_win_r: float
    avg_loss_r: float
    avg_r: float             # expectancy in R
    expectancy_c: float      # expectancy per trade, in cents
    total_pnl_c: int
    max_drawdown_pct: float  # of starting equity
    longest_losing_streak: int
    breakeven_win_rate: float
    days: int


def run_backtest(day_charts, cfg, equity_c=None):
    """day_charts: list of (date, Chart), in time order. Returns (trades, days_run)."""
    trades = []
    for day, chart in day_charts:
        s = store_module.Store(":memory:")
        try:
            out = runner.replay_day(chart, cfg, s, st.StateManager(s), _SimBroker(), day,
                                    equity_c=equity_c)
            for t in out["trades"]:
                trades.append(dict(t, day=day.isoformat()))
        finally:
            s.close()
    return trades, len(day_charts)


def metrics(trades, days, starting_equity_c):
    """Metrics from a list of trade dicts (keys: r, pnl_c). Empty lists give zeros, not errors."""
    n = len(trades)
    if n == 0:
        return Metrics(0, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0, 0.0, days)
    rs = [t["r"] for t in trades]
    wins = [t for t in trades if t["pnl_c"] > 0]
    losses = [t for t in trades if t["pnl_c"] <= 0]
    win_rate = len(wins) / n
    avg_win_r = sum(t["r"] for t in wins) / len(wins) if wins else 0.0
    avg_loss_r = sum(t["r"] for t in losses) / len(losses) if losses else 0.0
    total = sum(t["pnl_c"] for t in trades)
    peak = running = 0
    worst = 0
    for t in trades:
        running += t["pnl_c"]
        peak = max(peak, running)
        worst = max(worst, peak - running)
    dd = (worst / starting_equity_c * 100.0) if starting_equity_c else 0.0
    streak = best = 0
    for t in trades:
        streak = streak + 1 if t["pnl_c"] <= 0 else 0
        best = max(best, streak)
    be = (1 - win_rate) / win_rate if win_rate > 0 else float("inf")
    return Metrics(
        trades=n, wins=len(wins), win_rate=round(win_rate, 4),
        avg_win_r=round(avg_win_r, 4), avg_loss_r=round(avg_loss_r, 4),
        avg_r=round(sum(rs) / n, 4), expectancy_c=round(total / n, 2),
        total_pnl_c=total, max_drawdown_pct=round(dd, 2), longest_losing_streak=best,
        breakeven_win_rate=round(be, 4) if be != float("inf") else float("inf"),
        days=days)


def split_out_of_sample(day_charts, train_fraction=0.7):
    """Chronological split: the first part is for the record, the last part is untouched
    by any tuning. Rules are frozen before this split, so both parts use the same config."""
    cut = max(1, int(len(day_charts) * train_fraction))
    return day_charts[:cut], day_charts[cut:]
