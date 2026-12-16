"""Opening-range breakout: the range, the trigger, and the exit plan (T7, T8).

All prices are integer cents. All decisions use bars that are complete at `now`.
Bar times are the bar's START, as Yahoo reports them: the "09:50" bar covers
09:50 to 09:55 New York time and is complete at 09:55.

Rules are in BOT_PLAN_DETAILED.md section 5. Thresholds come from the config.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from bot import market_calendar as mc

RANGE_BARS = 3                       # 09:30, 09:35, 09:40 bars make the 15-minute range
RANGE_END = time(9, 45)
FIRST_TRIGGER_BAR = time(9, 50)      # bar start times, New York
LAST_TRIGGER_BAR = time(15, 25)
BAR_MINUTES = 5
LIMIT_BUFFER_PCT = 0.05              # section 5: limit order 0.05% above the trigger


@dataclass(frozen=True)
class Range:
    high_c: int
    low_c: int
    width_pct: float
    avg_volume: float


@dataclass(frozen=True)
class Plan:
    symbol: str
    entry_c: int                     # the trigger bar's close
    limit_c: int                     # entry order limit, 0.05% above entry
    stop_c: int
    target_c: int
    risk_c: int                      # entry minus stop, per share
    target_r: float
    widened_stop: bool
    trigger_bar: datetime            # bar start, UTC
    flat_by: datetime                # New York time, same day, UTC-aware


@dataclass(frozen=True)
class Decision:
    status: str                      # "waiting", "skipped", "triggered", "expired"
    reason: str
    opening_range: Range | None = None
    plan: Plan | None = None
    details: dict = field(default_factory=dict)


def _ny(bar_start):
    return bar_start.astimezone(mc.NY)


def _complete(bar, now):
    return bar.start + timedelta(minutes=BAR_MINUTES) <= now


def opening_range(bars, day, cfg):
    """(Range, None) when the range is valid; (None, reason) when it must be skipped."""
    wanted = [time(9, 30), time(9, 35), time(9, 40)]
    today = [b for b in bars if _ny(b.start).date() == day]
    by_time = {_ny(b.start).time(): b for b in today}
    if any(t not in by_time for t in wanted):
        return None, "opening range incomplete: a 09:30 to 09:45 bar is missing"
    first = [by_time[t] for t in wanted]
    high = max(b.high_c for b in first)
    low = min(b.low_c for b in first)
    if low <= 0:
        return None, "opening range has a zero price"
    width = (high - low) / low * 100.0
    if width > cfg["max_range_pct"]:
        return None, f"range {width:.2f}% wider than {cfg['max_range_pct']}%"
    if width < cfg["min_range_pct"]:
        return None, f"range {width:.2f}% narrower than {cfg['min_range_pct']}%"
    avg = sum(b.volume for b in first) / RANGE_BARS
    return Range(high_c=high, low_c=low, width_pct=round(width, 4), avg_volume=avg), None


def _is_trigger(bar, rng, cfg):
    """Close at least trigger_buffer_pct above the range high, with enough volume."""
    buffer_milli = round(cfg["trigger_buffer_pct"] * 1000)     # 0.1% -> 100 thousandths
    close_ok = bar.close_c * 100000 >= rng.high_c * (100000 + buffer_milli)
    # volume >= min_volume_ratio * average of the range bars, kept in exact arithmetic
    volume_ok = bar.volume >= cfg["min_volume_ratio"] * rng.avg_volume
    return close_ok and bar.close_c > rng.high_c and volume_ok


def exit_plan(symbol, entry_c, range_low_c, range_high_c, cfg, trigger_bar, day):
    """Stop at the range midpoint (rounded down to the cent), target at target_r times the risk.
    A stop closer than min_stop_pct to entry is widened to min_stop_pct. The stop never sits above entry."""
    mid_c = (range_high_c + range_low_c) // 2          # floor: rounded down to the cent
    stop_c = mid_c
    widened = False
    min_gap_c = entry_c * cfg["min_stop_pct"] / 100.0
    if entry_c - stop_c < min_gap_c:
        stop_c = int(entry_c - (entry_c * cfg["min_stop_pct"]) // 100)   # widen, rounded down
        widened = True
    if stop_c >= entry_c:
        raise ValueError("stop must be below entry")
    risk_c = entry_c - stop_c
    target_c = entry_c + int(round(risk_c * cfg["target_r"]))
    limit_c = -((-entry_c * (100000 + int(LIMIT_BUFFER_PCT * 1000))) // 100000)   # ceil
    times = mc.day_times(day, cfg)                     # early closes move the flatten
    flat = datetime.combine(day, times["flat_by"] if times else time(15, 55), tzinfo=mc.NY)
    return Plan(symbol=symbol, entry_c=entry_c, limit_c=limit_c, stop_c=stop_c,
                target_c=target_c, risk_c=risk_c, target_r=cfg["target_r"],
                widened_stop=widened, trigger_bar=trigger_bar.start, flat_by=flat)


def evaluate(chart, cfg, now, flags=None):
    """The decision for one ticker at time `now`, from its bars so far.

    flags (optional): {"earnings_soon": bool, "market_move_pct": float or None}
    Skip rules from section 5 are applied here before any trigger."""
    flags = flags or {}
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = mc.to_ny(now)
    day = local.date()
    if not mc.trading_day(day)[0]:
        return Decision("skipped", "market closed today")
    if flags.get("earnings_soon"):
        return Decision("skipped", "earnings report today or tomorrow")
    move = flags.get("market_move_pct")
    if move is not None and abs(move) > cfg.get("max_market_move_pct", 2.0):
        return Decision("skipped", f"market moved {move:+.1f}% in the first 15 minutes")

    done = [b for b in chart.bars if _complete(b, now) and _ny(b.start).date() == day]
    rng, why = opening_range(done, day, cfg)
    if rng is None:
        if local.time() < RANGE_END:
            return Decision("waiting", "opening range still forming")
        return Decision("skipped", why)

    times = mc.day_times(day, cfg)
    last_bar = times["last_trigger_bar"] if times else LAST_TRIGGER_BAR
    after = [b for b in done if _ny(b.start).time() >= FIRST_TRIGGER_BAR]
    for b in after:
        bt = _ny(b.start).time()
        if bt > last_bar:
            break
        if _is_trigger(b, rng, cfg):
            plan = exit_plan(chart.symbol, b.close_c, rng.low_c, rng.high_c, cfg, b, day)
            return Decision("triggered", "breakout close above the range", rng, plan,
                            {"trigger_time": _ny(b.start).strftime("%H:%M")})

    until = times["entries_until"] if times else time(15, 30)
    if local.time() >= until:
        return Decision("expired", f"no breakout before {until.strftime('%H:%M')}", rng)
    return Decision("waiting", "no breakout close yet", rng)
