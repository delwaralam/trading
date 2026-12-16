"""Tests for bot/market_calendar.py (T5). Offline, standard library only."""
import datetime as dt
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import market_calendar as mc  # noqa: E402


def nth_weekday(year, month, weekday, n):
    """n-th given weekday of a month (Monday = 0)."""
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def last_weekday(year, month, weekday):
    d = dt.date(year, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(year, 12, 31)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def easter(year):
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(year, month, day)


def observed(d):
    """NYSE rule for a fixed-date holiday: Saturday moves to Friday, Sunday to Monday."""
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def expected_holidays(year):
    """Every NYSE holiday for a year, computed from the rules (not from the table)."""
    out = {}
    jan1 = dt.date(year, 1, 1)
    if jan1.weekday() != 5:            # NYSE does not close on the Friday before a Saturday New Year
        out[observed(jan1).isoformat()] = "New Year"
    out[nth_weekday(year, 1, 0, 3).isoformat()] = "MLK"
    out[nth_weekday(year, 2, 0, 3).isoformat()] = "Presidents"
    out[(easter(year) - dt.timedelta(days=2)).isoformat()] = "Good Friday"
    out[last_weekday(year, 5, 0).isoformat()] = "Memorial"
    out[observed(dt.date(year, 6, 19)).isoformat()] = "Juneteenth"
    out[observed(dt.date(year, 7, 4)).isoformat()] = "Independence"
    out[nth_weekday(year, 9, 0, 1).isoformat()] = "Labor"
    out[nth_weekday(year, 11, 3, 4).isoformat()] = "Thanksgiving"
    out[observed(dt.date(year, 12, 25)).isoformat()] = "Christmas"
    return out


# Closures no rule produces, each checked by hand against NYSE's notice.
ONE_OFF_CLOSURES = {"2025-01-09"}   # national day of mourning for President Carter


class Holidays(unittest.TestCase):
    def test_table_matches_the_rules_for_every_covered_year(self):
        for year in mc.COVERED_YEARS:
            computed = set(expected_holidays(year)) | {d for d in ONE_OFF_CLOSURES if d.startswith(str(year))}
            table = {d for d in mc.NYSE_HOLIDAYS if d.startswith(str(year))}
            self.assertEqual(table, computed, f"holiday table wrong for {year}")

    def test_easter_dates(self):
        self.assertEqual(easter(2026), dt.date(2026, 4, 5))
        self.assertEqual(easter(2027), dt.date(2027, 3, 28))

    def test_juneteenth_2027_observed_friday(self):
        self.assertEqual(mc.trading_day(dt.date(2027, 6, 18))[0], False)
        self.assertTrue(mc.NYSE_HOLIDAYS["2027-06-18"].endswith("(observed)"))

    def test_christmas_2027_observed_friday(self):
        ok, reason = mc.trading_day(dt.date(2027, 12, 24))
        self.assertFalse(ok)
        self.assertIn("Christmas", reason)

    def test_early_closes_are_trading_days(self):
        for d in mc.NYSE_EARLY_CLOSE:
            self.assertTrue(mc.trading_day(dt.date.fromisoformat(d))[0], d)


class TradingDays(unittest.TestCase):
    def test_weekend(self):
        self.assertEqual(mc.trading_day(dt.date(2026, 12, 19)), (False, "weekend"))

    def test_ordinary_weekday(self):
        self.assertTrue(mc.trading_day(dt.date(2026, 12, 16))[0])

    def test_holiday_reason_names_the_holiday(self):
        ok, reason = mc.trading_day(dt.date(2026, 11, 26))
        self.assertFalse(ok)
        self.assertIn("Thanksgiving", reason)

    def test_uncovered_year_is_refused_not_open(self):
        ok, reason = mc.trading_day(dt.date(2028, 1, 3))
        self.assertFalse(ok)
        self.assertIn("does not cover 2028", reason)
        self.assertIsNone(mc.session(dt.date(2028, 1, 3)))


class Sessions(unittest.TestCase):
    def test_regular_session(self):
        self.assertEqual(mc.session(dt.date(2026, 12, 16)), (mc.OPEN, mc.CLOSE))

    def test_early_close_day(self):
        self.assertEqual(mc.session(dt.date(2026, 11, 27)), (mc.OPEN, mc.EARLY_CLOSE))
        self.assertEqual(mc.session(dt.date(2026, 12, 24)), (mc.OPEN, mc.EARLY_CLOSE))

    def test_closed_day_has_no_session(self):
        self.assertIsNone(mc.session(dt.date(2026, 12, 25)))


class OpenAndClose(unittest.TestCase):
    def ny(self, y, mo, d, h, mi):
        return mc.at_ny(dt.date(y, mo, d), dt.time(h, mi)).astimezone(dt.timezone.utc)

    def test_open_at_0930_inclusive(self):
        self.assertFalse(mc.is_open(self.ny(2026, 12, 16, 9, 29)))
        self.assertTrue(mc.is_open(self.ny(2026, 12, 16, 9, 30)))

    def test_closed_at_1600_exclusive(self):
        self.assertTrue(mc.is_open(self.ny(2026, 12, 16, 15, 59)))
        self.assertFalse(mc.is_open(self.ny(2026, 12, 16, 16, 0)))

    def test_early_close_at_1300(self):
        self.assertTrue(mc.is_open(self.ny(2026, 11, 27, 12, 59)))
        self.assertFalse(mc.is_open(self.ny(2026, 11, 27, 13, 0)))

    def test_closed_on_holiday_all_day(self):
        self.assertFalse(mc.is_open(self.ny(2026, 12, 25, 10, 0)))

    def test_naive_time_refused(self):
        with self.assertRaises(ValueError):
            mc.is_open(dt.datetime(2026, 12, 16, 10, 0))


class DaylightSaving(unittest.TestCase):
    def test_spring_forward_changes_the_utc_open(self):
        # 2026: clocks go forward on Sunday March 8. Monday March 9 opens at 13:30 UTC.
        monday = mc.at_ny(dt.date(2026, 3, 9), mc.OPEN)
        self.assertEqual(monday.astimezone(dt.timezone.utc).hour, 13)
        # Friday March 6, before the change, opens at 14:30 UTC.
        friday = mc.at_ny(dt.date(2026, 3, 6), mc.OPEN)
        self.assertEqual(friday.astimezone(dt.timezone.utc).hour, 14)

    def test_fall_back_changes_the_utc_open_back(self):
        # Clocks go back on Sunday November 1, 2026.
        before = mc.at_ny(dt.date(2026, 10, 30), mc.OPEN)
        after = mc.at_ny(dt.date(2026, 11, 2), mc.OPEN)
        self.assertEqual(before.astimezone(dt.timezone.utc).hour, 13)
        self.assertEqual(after.astimezone(dt.timezone.utc).hour, 14)

    def test_open_is_0930_new_york_on_both_sides(self):
        for d in (dt.date(2026, 3, 6), dt.date(2026, 3, 9)):
            local = mc.to_ny(mc.at_ny(d, mc.OPEN).astimezone(dt.timezone.utc))
            self.assertEqual(local.time(), mc.OPEN)


class NextOpenAndStatus(unittest.TestCase):
    def test_next_open_same_day_before_the_bell(self):
        now = mc.at_ny(dt.date(2026, 12, 16), dt.time(8, 0)).astimezone(dt.timezone.utc)
        nxt = mc.next_open(now)
        self.assertEqual((nxt.date(), nxt.time()), (dt.date(2026, 12, 16), mc.OPEN))

    def test_next_open_skips_weekend_and_holiday(self):
        # Friday December 24, 2027 is an observed holiday: next open is Monday December 27.
        now = mc.at_ny(dt.date(2027, 12, 23), dt.time(17, 0)).astimezone(dt.timezone.utc)
        nxt = mc.next_open(now)
        self.assertEqual(nxt.date(), dt.date(2027, 12, 27))

    def test_next_open_after_close_is_next_trading_day(self):
        now = mc.at_ny(dt.date(2026, 12, 16), dt.time(16, 30)).astimezone(dt.timezone.utc)
        self.assertEqual(mc.next_open(now).date(), dt.date(2026, 12, 17))

    def test_status_reports_open_and_closed(self):
        open_now = mc.at_ny(dt.date(2026, 12, 16), dt.time(10, 0)).astimezone(dt.timezone.utc)
        s = mc.status(open_now)
        self.assertTrue(s["open"])
        self.assertEqual(s["reason"], "regular session")
        shut = mc.at_ny(dt.date(2026, 12, 25), dt.time(10, 0)).astimezone(dt.timezone.utc)
        s = mc.status(shut)
        self.assertFalse(s["open"])
        self.assertIn("Christmas", s["reason"])


if __name__ == "__main__":
    unittest.main()
