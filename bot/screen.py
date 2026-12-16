"""Plan section 5 universe and skip rules, as pure functions the live loop calls.

  universe     08:30: previous close >= min_price_usd and 20-session average volume
               >= min_avg_volume. Fails closed: no data means no trading that ticker today.
  earnings     08:30: a report today or on the next trading day skips the ticker.
               Dates come from config `earnings_dates`, which you keep current.
  market move  09:45: SPY's move over the first 15 minutes (09:30 open to the 09:40 bar's
               close). Beyond max_market_move_pct, no entries that day.
  spread       at the trigger: (ask - bid) / mid from the broker quote. Beyond max_spread_pct,
               or no quote, the trade is skipped.

The news-halt flag in the plan has no data source in this repo yet; it is reported as
"not checked" rather than silently assumed clear.
"""
from __future__ import annotations

from datetime import date, time, timedelta

from bot import market_calendar as mc


def universe(symbol, stats, cfg):
    """(ok, reason). stats: {prev_close_c, avg_volume} or None when unavailable."""
    if not cfg.get("check_universe", True):
        return True, "universe check off"
    if stats is None:
        return False, "no daily data to check price and volume"
    if stats["prev_close_c"] < round(cfg["min_price_usd"] * 100):
        return False, f"previous close ${stats['prev_close_c'] / 100:.2f} is below ${cfg['min_price_usd']:.2f}"
    if stats["avg_volume"] < cfg["min_avg_volume"]:
        return False, (f"average volume {stats['avg_volume']:,} is below "
                       f"{cfg['min_avg_volume']:,} a day")
    return True, f"price ${stats['prev_close_c'] / 100:.2f}, volume {stats['avg_volume']:,}/day"


def next_trading_day(day: date):
    d = day + timedelta(days=1)
    for _ in range(14):
        if mc.trading_day(d)[0]:
            return d
        d += timedelta(days=1)
    return d


def earnings(symbol, day: date, cfg):
    """(skip, reason, known). known is False when the config has no dates for the ticker."""
    if cfg.get("earnings_check", "config") == "off":
        return False, "earnings check off", True
    dates = (cfg.get("earnings_dates") or {}).get(symbol.upper())
    if not dates:
        return False, "no earnings date on file", False
    window = {day.isoformat(), next_trading_day(day).isoformat()}
    hit = sorted(window & set(dates))
    if hit:
        return True, f"earnings report on {hit[0]}", True
    upcoming = [d for d in dates if d >= day.isoformat()]
    return False, (f"next report {upcoming[0]}" if upcoming else "no upcoming report on file"), True


def market_move_pct(spy_chart, day: date):
    """SPY's percent move from the 09:30 open to the 09:40 bar's close, or None."""
    if spy_chart is None:
        return None
    by_time = {mc.to_ny(b.start).time(): b for b in spy_chart.bars if mc.to_ny(b.start).date() == day}
    first, third = by_time.get(time(9, 30)), by_time.get(time(9, 40))
    if not first or not third or first.open_c <= 0:
        return None
    return round((third.close_c - first.open_c) / first.open_c * 100, 2)


def spread(quote, cfg):
    """(ok, reason, pct). quote: {bid_c, ask_c} or None."""
    if not cfg.get("check_spread", True):
        return True, "spread check off", None
    if not quote or quote["bid_c"] <= 0 or quote["ask_c"] < quote["bid_c"]:
        return False, "no usable quote to check the spread", None
    mid = (quote["bid_c"] + quote["ask_c"]) / 2
    pct = round((quote["ask_c"] - quote["bid_c"]) / mid * 100, 3)
    if pct > cfg["max_spread_pct"]:
        return False, f"spread {pct}% is wider than {cfg['max_spread_pct']}%", pct
    return True, f"spread {pct}%", pct
