"""Load and validate bot/config.json. Standard library only.

Every setting is checked for type and range. All problems are reported together,
and the bot refuses to start if any are found. Unknown keys are errors, so a
misspelled setting cannot silently fall back to a default.
"""
import json
import re
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent / "config.json"
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# name -> (type, default, min, max); min/max None means no bound.
NUMBERS = {
    "budget": (float, 5000.0, 1.0, None),
    "cash_buffer_pct": (float, 10.0, 0.0, 90.0),
    "max_position_pct": (float, 75.0, 1.0, 100.0),
    "max_order_usd": (float, 4000.0, 1.0, None),
    "min_order_usd": (float, 5.0, 0.0, None),
    "max_loss_per_trade_usd": (float, 50.0, 0.01, None),
    "max_daily_loss_usd": (float, 150.0, 0.01, None),
    "max_trades_per_day": (int, 3, 1, 10),
    "max_orders_per_day": (int, 10, 1, 50),
    "max_consecutive_losses": (int, 2, 1, 10),
    "min_reward_risk": (float, 2.5, 2.5, 10.0),      # section 7A floor
    "target_r": (float, 3.0, 2.5, 10.0),
    "max_slippage_pct": (float, 0.1, 0.0, 1.0),
    "min_stop_pct": (float, 0.2, 0.01, 5.0),
    "min_range_pct": (float, 0.2, 0.01, 10.0),
    "max_range_pct": (float, 3.0, 0.1, 20.0),
    "trigger_buffer_pct": (float, 0.1, 0.0, 5.0),
    "min_volume_ratio": (float, 1.2, 0.0, 10.0),
    "slippage_per_side_pct": (float, 0.05, 0.0, 1.0),       # spec section 14: 0.05% each side
    "commission_per_share_usd": (float, 0.0, 0.0, 1.0),     # set to your broker's real rate
    # plan section 5 and 8: order handling
    "entry_timeout_s": (int, 120, 30, 900),         # cancel an unfilled entry after this
    "approval_timeout_s": (int, 120, 30, 900),      # stage 1: an unanswered approval expires
    # plan section 5: universe and skip rules
    "min_price_usd": (float, 5.0, 0.0, None),       # previous close at least this
    "min_avg_volume": (int, 1000000, 0, None),      # 20-session average daily volume
    "max_market_move_pct": (float, 2.0, 0.1, 20.0), # SPY move in the first 15 minutes
    "max_spread_pct": (float, 0.1, 0.0, 5.0),       # bid/ask spread at the trigger
    # plan section 14: stage and stop-the-strategy rules
    "stage": (int, 1, 1, 4),
    "strategy_max_drawdown_pct": (float, 10.0, 1.0, 50.0),
    "strategy_slippage_multiple": (float, 2.0, 1.0, 10.0),
    # plan section 3, 08:30: the candidate list
    "max_candidates": (int, 5, 1, 20),
}
TIMES = {
    "no_entries_before": "09:45",
    "no_entries_after": "15:30",
    "flat_by": "15:55",
}
BOOLS = {
    "require_stop": True,          # must stay true: every trade has a stop
    "allow_short": False,          # v1: long only
    "allow_margin": False,         # v1: cash account only
    "allow_options": False,        # v1: stocks only
    "live_confirmed": False,       # set by hand before any live trading
    "approval_required": True,     # stage 1: you approve each order on Telegram
    "check_universe": True,        # price and volume floor at 08:30
    "check_market_move": True,     # skip the day's entries if SPY moves too far early
    "check_spread": True,          # needs the broker quote; blocks when no quote is available
    "check_listed": True,          # ticker must be in trader/universe.txt (when the file exists)
    "skip_on_missing_bars": True,  # a missing 5-minute bar today may be a trading halt
}
STRINGS = {
    "mode": ("paper", ("paper", "live")),
    "broker": ("alpaca", ("alpaca",)),
    "earnings_check": ("config", ("config", "off")),   # dates come from earnings_dates
    "candidates_source": ("watchlist", ("watchlist", "scanner", "both")),
}
LISTS = {"blocked": [], "watchlist": [], "scanner_setups": []}
MUST_BE_FALSE = {"allow_short", "allow_margin", "allow_options"}
MUST_BE_TRUE = {"require_stop"}
KNOWN = set(NUMBERS) | set(TIMES) | set(BOOLS) | set(STRINGS) | set(LISTS) | {"earnings_dates"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ConfigError(ValueError):
    """Raised with every problem found, one per line."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("\n".join(self.problems))


def _to_minutes(hhmm):
    h, m = (int(x) for x in hhmm.split(":"))
    return h * 60 + m


def validate(raw):
    """Return a normalized config dict, or raise ConfigError listing every problem."""
    if not isinstance(raw, dict):
        raise ConfigError(["config must be a JSON object"])

    problems = []
    for key in raw:
        if key not in KNOWN and not key.startswith("_") and key != "sec_user_agent":
            problems.append(f"unknown setting '{key}' (check spelling)")

    out = {}

    for name, (kind, default, lo, hi) in NUMBERS.items():
        value = raw.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f"{name} must be a number")
            continue
        if kind is int and float(value) != int(value):
            problems.append(f"{name} must be a whole number")
            continue
        value = kind(value)
        if lo is not None and value < lo:
            problems.append(f"{name} must be at least {lo}")
        if hi is not None and value > hi:
            problems.append(f"{name} must be at most {hi}")
        out[name] = value

    for name, default in TIMES.items():
        value = raw.get(name, default)
        if not isinstance(value, str) or not TIME_RE.match(value):
            problems.append(f"{name} must be a time as HH:MM (New York time)")
            continue
        out[name] = value

    for name, default in BOOLS.items():
        value = raw.get(name, default)
        if not isinstance(value, bool):
            problems.append(f"{name} must be true or false")
            continue
        if name in MUST_BE_FALSE and value:
            problems.append(f"{name} must be false in this version of the bot")
        if name in MUST_BE_TRUE and not value:
            problems.append(f"{name} must be true: every trade needs a stop")
        out[name] = value

    for name, (default, allowed) in STRINGS.items():
        value = raw.get(name, default)
        if value not in allowed:
            problems.append(f"{name} must be one of: {', '.join(allowed)}")
            continue
        out[name] = value

    for name in ("blocked", "watchlist"):
        items = raw.get(name, [])
        if not isinstance(items, list) or not all(isinstance(s, str) for s in items):
            problems.append(f"{name} must be a list of ticker strings")
        else:
            out[name] = [s.upper() for s in items]
    setups = raw.get("scanner_setups", ["breakout_20d", "bull_flag"])
    known_setups = {"breakout_20d", "bull_flag", "reclaim_ma20", "oversold", "oversold_bounce"}
    if not isinstance(setups, list) or not all(s in known_setups for s in setups):
        problems.append("scanner_setups must list scanner setups: " + ", ".join(sorted(known_setups)))
    else:
        out["scanner_setups"] = list(setups)

    # earnings_dates: {"TSLA": ["2027-01-28"], ...}; the bot skips a ticker on the day of a
    # report and the trading day before it. You keep this list current from the companies'
    # investor-relations pages or your broker's calendar.
    dates = raw.get("earnings_dates", {})
    if not isinstance(dates, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and all(isinstance(d, str) and DATE_RE.match(d) for d in v)
            for k, v in dates.items()):
        problems.append('earnings_dates must look like {"TSLA": ["2027-01-28"]}')
    else:
        out["earnings_dates"] = {k.upper(): sorted(v) for k, v in dates.items()}

    # Cross-field rules, only when the individual values are valid.
    if not problems:
        if out["min_order_usd"] > out["max_order_usd"]:
            problems.append("min_order_usd cannot be above max_order_usd")
        if out["max_loss_per_trade_usd"] > out["max_daily_loss_usd"]:
            problems.append("max_loss_per_trade_usd cannot be above max_daily_loss_usd")
        if out["target_r"] < out["min_reward_risk"]:
            problems.append("target_r cannot be below min_reward_risk")
        if out["max_range_pct"] <= out["min_range_pct"]:
            problems.append("max_range_pct must be above min_range_pct")
        t1 = _to_minutes(out["no_entries_before"])
        t2 = _to_minutes(out["no_entries_after"])
        t3 = _to_minutes(out["flat_by"])
        if not (t1 < t2 < t3):
            problems.append("times must run in order: no_entries_before < no_entries_after < flat_by")
        if t3 >= _to_minutes("16:00"):
            problems.append("flat_by must be before the 16:00 close")

    if out.get("mode") == "live" and not out.get("live_confirmed"):
        problems.append("mode is live but live_confirmed is not true: set it by hand only "
                        "after the stage gates in BOT_PLAN_DETAILED.md have passed")

    if problems:
        raise ConfigError(problems)

    if "sec_user_agent" in raw:
        out["sec_user_agent"] = str(raw["sec_user_agent"])
    return out


def load(path=None):
    """Read and validate the config file. Raises FileNotFoundError or ConfigError."""
    p = Path(path) if path else DEFAULT_PATH
    try:
        raw = json.loads(p.read_text())
    except json.JSONDecodeError as e:
        raise ConfigError([f"{p.name} is not valid JSON: line {e.lineno}, {e.msg}"])
    return validate(raw)
