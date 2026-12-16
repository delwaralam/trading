"""Tests for bot/data.py (T6). Offline: uses the recorded TSLA fixture."""
import copy
import json
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import data  # noqa: E402

FIXTURE = ROOT / "bot" / "fixtures" / "TSLA-2026-10-19-5m.json"
RAW = json.loads(FIXTURE.read_text())
MONDAY_OPEN_UTC = datetime(2026, 10, 19, 13, 30, tzinfo=timezone.utc)   # 09:30 EDT


class Parsing(unittest.TestCase):
    def test_fixture_loads_all_bars(self):
        ch = data.parse_chart(RAW, "TSLA")
        self.assertEqual(ch.symbol, "TSLA")
        self.assertEqual(len(ch.bars), 16)
        self.assertEqual(ch.bars[0].start, MONDAY_OPEN_UTC)

    def test_prices_are_integer_cents(self):
        ch = data.parse_chart(RAW, "TSLA")
        b = ch.bars[0]
        for value in (b.open_c, b.high_c, b.low_c, b.close_c):
            self.assertIsInstance(value, int)
        self.assertEqual(b.open_c, 35748)          # 357.4849... rounds to 357.48
        self.assertEqual(b.close_c, 35918)         # 359.18 in the recorded chart

    def test_volume_is_integer(self):
        ch = data.parse_chart(RAW, "TSLA")
        self.assertEqual(ch.bars[0].volume, 3080684)
        self.assertIsInstance(ch.bars[0].volume, int)

    def test_every_bar_records_its_source(self):
        ch = data.parse_chart(RAW, "TSLA", source="yahoo")
        self.assertTrue(all(b.source == "yahoo" for b in ch.bars))
        self.assertEqual(ch.source, "yahoo")

    def test_text_input_accepted(self):
        ch = data.parse_chart(FIXTURE.read_text(), "TSLA")
        self.assertEqual(len(ch.bars), 16)

    def test_off_grid_tick_is_dropped_and_counted(self):
        ch = data.parse_chart(RAW, "TSLA")
        self.assertEqual(ch.off_grid, 1)
        self.assertTrue(all(b.start.minute % 5 == 0 for b in ch.bars))

    def test_no_gaps_in_the_fixture(self):
        self.assertEqual(data.parse_chart(RAW, "TSLA").missing, ())

    def test_previous_close_and_data_time(self):
        ch = data.parse_chart(RAW, "TSLA")
        self.assertEqual(ch.data_time, datetime.fromtimestamp(1792421385, tz=timezone.utc))
        self.assertEqual(ch.prev_close_c, 35472)  # previous close from the recorded meta: 354.72

    def test_wrong_symbol_refused(self):
        with self.assertRaises(data.DataError):
            data.parse_chart(RAW, "AAPL")

    def test_error_reply_refused(self):
        with self.assertRaises(data.DataError) as cm:
            data.parse_chart({"chart": {"result": None,
                                        "error": {"description": "No data found"}}}, "TSLA")
        self.assertIn("No data found", str(cm.exception))

    def test_not_json_refused(self):
        with self.assertRaises(data.DataError):
            data.parse_chart("<html>busy</html>", "TSLA")


class Gaps(unittest.TestCase):
    def test_missing_bar_is_reported_not_filled(self):
        raw = copy.deepcopy(RAW)
        ts = raw["chart"]["result"][0]["timestamp"]
        q = raw["chart"]["result"][0]["indicators"]["quote"][0]
        i = 5                                   # drop the 6th bar
        for arr in [ts] + [q[k] for k in ("open", "high", "low", "close", "volume")]:
            del arr[i]
        ch = data.parse_chart(raw, "TSLA")
        self.assertEqual(len(ch.bars), 15)
        self.assertEqual(len(ch.missing), 1)
        self.assertEqual(ch.missing[0], MONDAY_OPEN_UTC + timedelta(minutes=25))

    def test_null_close_is_dropped_and_reported(self):
        raw = copy.deepcopy(RAW)
        raw["chart"]["result"][0]["indicators"]["quote"][0]["close"][2] = None
        ch = data.parse_chart(raw, "TSLA")
        self.assertEqual(len(ch.bars), 15)
        self.assertIn(MONDAY_OPEN_UTC + timedelta(minutes=10), ch.missing)

    def test_gaps_outside_market_hours_are_not_reported(self):
        raw = copy.deepcopy(RAW)
        # Pretend the whole chart is at 8 a.m. New York: no market, no gaps to report.
        ts = raw["chart"]["result"][0]["timestamp"]
        q = raw["chart"]["result"][0]["indicators"]["quote"][0]
        for arr in [ts] + [q[k] for k in ("open", "high", "low", "close", "volume")]:
            del arr[5]
        raw["chart"]["result"][0]["timestamp"] = [t - 9 * 3600 for t in ts]
        ch = data.parse_chart(raw, "TSLA")
        self.assertEqual(ch.missing, ())


class Freshness(unittest.TestCase):
    def setUp(self):
        self.chart = data.parse_chart(RAW, "TSLA")

    def test_fresh_within_two_minutes_in_market_hours(self):
        now = self.chart.data_time + timedelta(seconds=60)
        self.assertTrue(data.is_fresh(self.chart, now))

    def test_stale_after_two_minutes_in_market_hours(self):
        now = self.chart.data_time + timedelta(seconds=121)
        self.assertFalse(data.is_fresh(self.chart, now))

    def test_future_data_time_is_not_fresh(self):
        now = self.chart.data_time - timedelta(seconds=30)
        self.assertFalse(data.is_fresh(self.chart, now))

    def test_freshness_not_applied_when_market_closed(self):
        saturday = datetime(2026, 10, 24, 15, 0, tzinfo=timezone.utc)
        self.assertTrue(data.is_fresh(self.chart, saturday))

    def test_no_data_time_is_not_fresh_in_market_hours(self):
        raw = copy.deepcopy(RAW)
        del raw["chart"]["result"][0]["meta"]["regularMarketTime"]
        ch = data.parse_chart(raw, "TSLA")
        self.assertFalse(data.is_fresh(ch, MONDAY_OPEN_UTC + timedelta(minutes=30)))


class Fetching(unittest.TestCase):
    class FakeResponse:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def test_url_has_range_interval_and_symbol(self):
        url = data.yahoo_url("tsla")
        self.assertIn("/v8/finance/chart/TSLA", url)
        self.assertIn("interval=5m", url)
        self.assertIn("range=1d", url)

    def test_first_host_used_when_it_works(self):
        seen = []

        def opener(req, timeout):
            seen.append(req.full_url)
            return self.FakeResponse(json.dumps(RAW).encode())

        ch = data.fetch_yahoo("TSLA", opener=opener)
        self.assertEqual(len(seen), 1)
        self.assertEqual(ch.source, "yahoo")
        self.assertEqual(len(ch.bars), 16)

    def test_second_host_tried_after_a_server_error(self):
        calls = []

        def opener(req, timeout):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 500, "busy", {}, None)
            return self.FakeResponse(json.dumps(RAW).encode())

        ch = data.fetch_yahoo("TSLA", opener=opener)
        self.assertEqual(len(calls), 2)
        self.assertIn("query1", calls[1])
        self.assertEqual(len(ch.bars), 16)

    def test_404_is_final_not_retried(self):
        calls = []

        def opener(req, timeout):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, None)

        with self.assertRaises(data.DataError) as cm:
            data.fetch_yahoo("ZZZZ", opener=opener)
        self.assertEqual(len(calls), 1)
        self.assertIn("no such ticker", str(cm.exception))

    def test_network_failure_reported_plainly(self):
        def opener(req, timeout):
            raise urllib.error.URLError("no route")

        with self.assertRaises(data.DataError) as cm:
            data.fetch_yahoo("TSLA", opener=opener)
        self.assertIn("could not fetch", str(cm.exception))

    def test_load_file_missing(self):
        with self.assertRaises(data.DataError):
            data.load_file("/nonexistent/chart.json", "TSLA")

    def test_load_file_tags_source_file(self):
        ch = data.load_file(FIXTURE, "TSLA")
        self.assertEqual(ch.source, "file")
        self.assertTrue(all(b.source == "file" for b in ch.bars))


if __name__ == "__main__":
    unittest.main()
