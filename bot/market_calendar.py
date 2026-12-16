"""NYSE calendar: trading days, regular hours, early closes, New York time (T5).

Source of the holiday and early-close data: the calendar in
~/.claude/skills/trader-alerts/alerts.py (NYSE_HOLIDAYS, NYSE_EARLY_CLOSE). It is
copied here, not imported, so the bot does not depend on where the skills are
installed. tests/test_market_calendar.py recomputes every holiday from the NYSE
rules and fails if the table is wrong or out of date.

Years not in COVERED_YEARS are refused: an unknown day is never treated as open.
Daylight saving time is handled by zoneinfo (America/New_York), not by hand.
"""
import datetime as dt
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
COVERED_YEARS = (2026, 2027)
OPEN = dt.time(9, 30)
CLOSE = dt.time(16, 0)
EARLY_CLOSE = dt.time(13, 0)

NYSE_HOLIDAYS = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King, Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth National Independence Day",
    "2026-07-03": "Independence Day (observed)",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving Day",
    "2026-12-25": "Christmas Day",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King, Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth National Independence Day (observed)",
    "2027-07-05": "Independence Day (observed)",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving Day",
    "2027-12-24": "Christmas Day (observed)",
}
NYSE_EARLY_CLOSE = {
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}


def to_ny(now_utc):
    """Convert an aware datetime to New York time. Naive datetimes are refused."""
    if now_utc.tzinfo is None:
        raise ValueError("time must be timezone-aware")
    return now_utc.astimezone(NY)


def at_ny(day, t):
    """A New York wall-clock time on a given date, as an aware datetime."""
    return dt.datetime.combine(day, t, tzinfo=NY)


def trading_day(day):
    """(is_trading_day, reason) for a date in New York."""
    if day.year not in COVERED_YEARS:
        return False, f"calendar does not cover {day.year}; update market_calendar.py"
    if day.weekday() >= 5:
        return False, "weekend"
    name = NYSE_HOLIDAYS.get(day.isoformat())
    if name:
        return False, "NYSE holiday: " + name
    return True, "trading day"


def session(day):
    """(open, close) New York times for a trading day, or None when the market is shut."""
    ok, _ = trading_day(day)
    if not ok:
        return None
    close = EARLY_CLOSE if day.isoformat() in NYSE_EARLY_CLOSE else CLOSE
    return OPEN, close


def is_open(now_utc):
    """True during regular hours: 09:30 inclusive, the close exclusive."""
    local = to_ny(now_utc)
    s = session(local.date())
    return bool(s) and s[0] <= local.time() < s[1]


def status(now_utc):
    """A plain-language summary for the dashboard and the hourly update."""
    local = to_ny(now_utc)
    day = local.date()
    ok, reason = trading_day(day)
    out = {
        "now_new_york": local.strftime("%Y-%m-%d %H:%M %Z"),
        "date": day.isoformat(),
        "weekday": local.strftime("%A"),
        "trading_day": ok,
        "reason": reason,
        "open": False,
        "early_close": NYSE_EARLY_CLOSE.get(day.isoformat()),
    }
    s = session(day)
    if s:
        out["opens"], out["closes"] = s[0].strftime("%H:%M"), s[1].strftime("%H:%M")
        if is_open(now_utc):
            out["open"], out["reason"] = True, "regular session"
        elif local.time() < s[0]:
            out["reason"] = "before the open"
        else:
            out["reason"] = "after the close"
    nxt = next_open(now_utc)
    out["next_open"] = nxt.strftime("%Y-%m-%d %H:%M %Z")
    return out


def next_open(now_utc):
    """The next regular open after now, as a New York datetime."""
    local = to_ny(now_utc)
    day = local.date()
    s = session(day)
    if s and local.time() < s[0]:
        return at_ny(day, s[0])
    day += dt.timedelta(days=1)
    for _ in range(14):                 # a long weekend plus a holiday is under 14 days
        s = session(day)
        if s:
            return at_ny(day, s[0])
        day += dt.timedelta(days=1)
    raise ValueError("no trading day found in the next two weeks; check COVERED_YEARS")
