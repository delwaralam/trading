"""Tests for bot/config.py (T1). Offline, standard library only."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bot import config  # noqa: E402

EXAMPLE = ROOT / "bot" / "config.example.json"


def base():
    return json.loads(EXAMPLE.read_text())


class Example(unittest.TestCase):
    def test_example_loads(self):
        out = config.validate(base())
        self.assertEqual(out["mode"], "paper")
        self.assertFalse(out["live_confirmed"])
        self.assertEqual(out["min_reward_risk"], 2.5)
        self.assertEqual(out["max_consecutive_losses"], 2)

    def test_example_file_loads_through_load(self):
        out = config.load(EXAMPLE)
        self.assertEqual(out["flat_by"], "15:55")


class Types(unittest.TestCase):
    def assertProblem(self, raw, fragment):
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(raw)
        self.assertIn(fragment, str(cm.exception))

    def test_number_must_be_number(self):
        c = base()
        c["budget"] = "5000"
        self.assertProblem(c, "budget must be a number")

    def test_bool_is_not_a_number(self):
        c = base()
        c["max_trades_per_day"] = True
        self.assertProblem(c, "max_trades_per_day must be a number")

    def test_int_setting_rejects_fraction(self):
        c = base()
        c["max_trades_per_day"] = 2.5
        self.assertProblem(c, "must be a whole number")

    def test_bool_setting_rejects_string(self):
        c = base()
        c["require_stop"] = "yes"
        self.assertProblem(c, "require_stop must be true or false")

    def test_time_format(self):
        c = base()
        c["flat_by"] = "3:55 PM"
        self.assertProblem(c, "flat_by must be a time as HH:MM")

    def test_mode_must_be_known(self):
        c = base()
        c["mode"] = "demo"
        self.assertProblem(c, "mode must be one of: paper, live")

    def test_blocked_must_be_list_of_strings(self):
        c = base()
        c["blocked"] = "TSLA"
        self.assertProblem(c, "blocked must be a list")

    def test_blocked_tickers_upper_cased(self):
        c = base()
        c["blocked"] = ["tsla", "Aapl"]
        self.assertEqual(config.validate(c)["blocked"], ["TSLA", "AAPL"])


class Ranges(unittest.TestCase):
    def assertProblem(self, raw, fragment):
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(raw)
        self.assertIn(fragment, str(cm.exception))

    def test_negative_loss_limit(self):
        c = base()
        c["max_loss_per_trade_usd"] = -5
        self.assertProblem(c, "max_loss_per_trade_usd must be at least")

    def test_reward_risk_floor_is_2_5(self):
        c = base()
        c["min_reward_risk"] = 2.0
        self.assertProblem(c, "min_reward_risk must be at least 2.5")

    def test_target_below_floor_refused(self):
        c = base()
        c["target_r"] = 2.0
        self.assertProblem(c, "target_r must be at least 2.5")

    def test_target_cannot_be_below_min_reward_risk(self):
        c = base()
        c["min_reward_risk"] = 3.5
        c["target_r"] = 3.0
        self.assertProblem(c, "target_r cannot be below min_reward_risk")

    def test_trades_per_day_capped(self):
        c = base()
        c["max_trades_per_day"] = 50
        self.assertProblem(c, "max_trades_per_day must be at most 10")

    def test_cash_buffer_cannot_be_100(self):
        c = base()
        c["cash_buffer_pct"] = 100
        self.assertProblem(c, "cash_buffer_pct must be at most 90")


class Safety(unittest.TestCase):
    def assertProblem(self, raw, fragment):
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(raw)
        self.assertIn(fragment, str(cm.exception))

    def test_live_requires_confirmation(self):
        c = base()
        c["mode"] = "live"
        self.assertProblem(c, "live_confirmed is not true")

    def test_live_with_confirmation_passes(self):
        c = base()
        c["mode"] = "live"
        c["live_confirmed"] = True
        self.assertEqual(config.validate(c)["mode"], "live")

    def test_paper_needs_no_confirmation(self):
        c = base()
        c["mode"] = "paper"
        c["live_confirmed"] = False
        config.validate(c)

    def test_stop_cannot_be_turned_off(self):
        c = base()
        c["require_stop"] = False
        self.assertProblem(c, "require_stop must be true")

    def test_no_shorts_margin_or_options(self):
        for key in ("allow_short", "allow_margin", "allow_options"):
            c = base()
            c[key] = True
            self.assertProblem(c, f"{key} must be false")

    def test_flat_by_must_be_before_close(self):
        c = base()
        c["flat_by"] = "16:05"
        c["no_entries_after"] = "15:59"
        self.assertProblem(c, "flat_by must be before the 16:00 close")

    def test_times_must_be_in_order(self):
        c = base()
        c["no_entries_before"] = "15:45"
        self.assertProblem(c, "times must run in order")

    def test_unknown_key_is_an_error(self):
        c = base()
        c["max_loss_per_trad_usd"] = 20      # misspelled on purpose
        self.assertProblem(c, "unknown setting 'max_loss_per_trad_usd'")

    def test_underscore_keys_are_comments(self):
        c = base()
        c["_note"] = "for me"
        config.validate(c)


class CrossFields(unittest.TestCase):
    def assertProblem(self, raw, fragment):
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(raw)
        self.assertIn(fragment, str(cm.exception))

    def test_loss_per_trade_cannot_exceed_daily_limit(self):
        c = base()
        c["max_loss_per_trade_usd"] = 200
        c["max_daily_loss_usd"] = 150
        self.assertProblem(c, "max_loss_per_trade_usd cannot be above max_daily_loss_usd")

    def test_min_order_cannot_exceed_max_order(self):
        c = base()
        c["min_order_usd"] = 5000
        c["max_order_usd"] = 4000
        self.assertProblem(c, "min_order_usd cannot be above max_order_usd")

    def test_range_bounds_ordered(self):
        c = base()
        c["max_range_pct"] = 0.1
        c["min_range_pct"] = 0.2
        self.assertProblem(c, "max_range_pct must be above min_range_pct")


class Reporting(unittest.TestCase):
    def test_all_problems_reported_together(self):
        c = base()
        c["budget"] = "x"
        c["mode"] = "demo"
        c["allow_short"] = True
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(c)
        self.assertEqual(len(cm.exception.problems), 3)

    def test_bad_json_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text("{ not json")
            with self.assertRaises(config.ConfigError) as cm:
                config.load(p)
            self.assertIn("not valid JSON", str(cm.exception))

    def test_missing_file_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            config.load(Path("/nonexistent/config.json"))

    def test_defaults_fill_missing_optional_settings(self):
        c = {"mode": "paper"}
        out = config.validate(c)
        self.assertEqual(out["max_trades_per_day"], 3)
        self.assertEqual(out["flat_by"], "15:55")


if __name__ == "__main__":
    unittest.main()
