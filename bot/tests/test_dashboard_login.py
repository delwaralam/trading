"""Login and bot-panel tests for dashboard/server.py, against a real server on a free port.
No network beyond 127.0.0.1. The password is generated per run."""
import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[2]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LoginPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.password = secrets.token_urlsafe(16)
        cls.port = free_port()
        env = dict(os.environ, DASHBOARD_PASSWORD=cls.password, TRADER_PORT=str(cls.port),
                   TRADER_BOT_DB=str(cls.tmp / "none.db"),
                   TRADER_BOT_CONFIG=str(ROOT / "bot" / "config.example.json"),
                   TRADER_BOT_BACKUPS=str(cls.tmp / "backups"),
                   TRADER_BOT_STATE=str(cls.tmp / "state"), TRADER_BOT_HISTORY=str(cls.tmp / "history"))
        for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "TELEGRAM_BOT_TOKEN"):
            env.pop(k, None)
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "dashboard" / "server.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if cookie:
            headers["Cookie"] = cookie
        c.request(method, path, body=urlencode(body) if body is not None else None, headers=headers)
        r = c.getresponse()
        data = r.read().decode()
        out = (r.status, dict(r.getheaders()), data)
        c.close()
        return out

    def login(self):
        status, headers, _ = self.req("POST", "/login", {"password": self.password, "next": "bot"})
        self.assertEqual(status, 302)
        return headers["Set-Cookie"].split(";")[0]

    def test_pages_redirect_to_login_and_api_says_401(self):
        status, headers, _ = self.req("GET", "/bot")
        self.assertEqual((status, headers["Location"]), (302, "/login?next=bot"))
        status, _, body = self.req("GET", "/api/bot/overview")
        self.assertEqual(status, 401)
        self.assertNotIn("settings", body)

    def test_wrong_password_is_refused(self):
        status, headers, body = self.req("POST", "/login", {"password": "nope"})
        self.assertEqual(status, 200)
        self.assertIn("Wrong password", body)
        self.assertNotIn("Set-Cookie", headers)

    def test_login_gives_a_session_that_opens_the_panel(self):
        cookie = self.login()
        self.assertTrue(cookie.startswith("tb_session="))
        status, _, body = self.req("GET", "/api/bot/overview", cookie=cookie)
        self.assertEqual(status, 200)
        o = json.loads(body)
        for key in ("status", "history", "config", "health", "heartbeat", "backups"):
            self.assertIn(key, o)
        self.assertTrue(all(isinstance(v, bool) for v in o["config"]["keys_set"].values()))
        self.assertNotIn(self.password, body)

    def test_new_routes_need_login_and_work_after_it(self):
        for path in ("/api/bot/trade?id=1", "/api/bot/trades.csv"):
            self.assertEqual(self.req("GET", path)[0], 401)
        cookie = self.login()
        self.assertEqual(self.req("GET", "/api/bot/trade?id=x", cookie=cookie)[0], 400)
        self.assertEqual(self.req("GET", "/api/bot/trade?id=1", cookie=cookie)[0], 404)
        status, headers, body = self.req("GET", "/api/bot/trades.csv", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        o = json.loads(self.req("GET", "/api/bot/overview", cookie=cookie)[2])
        for key in ("clock", "risk", "analytics", "book", "trades", "sessions"):
            self.assertIn(key, o)

    def test_signals_and_ratios_are_read_only(self):
        cookie = self.login()
        s = json.loads(self.req("GET", "/api/bot/signals", cookie=cookie)[2])
        self.assertFalse(s["available"])                      # no journal in this test
        self.assertIn("python3 -m bot signals --loop", s["message"])
        status, _, body = self.req("GET", "/api/bot/ratios?win=30&rr=3&fee=0.25&slip=0.05&stop=2", cookie=cookie)
        self.assertEqual(status, 200)
        r = json.loads(body)
        self.assertAlmostEqual(r["breakeven_rr_after_costs"], 3.333, places=2)
        self.assertIsNone(r["target"]["risk_per_trade_usd"])
        daily = json.loads(self.req("GET", "/api/bot/ratios?win=42&rr=3.5&trades=0.048&days=365&stop=8", cookie=cookie)[2])
        self.assertEqual(daily["monte_carlo"]["trades"], 18)
        for ok in ("trades=10&days=250", "trades=3&days=1000", "trades=50&days=1000"):   # float run counts crashed
            self.assertEqual(self.req("GET", "/api/bot/ratios?" + ok, cookie=cookie)[0], 200, ok)
        for bad in ("win=0", "win=abc", "rr=100", "trades=500", "trades=0", "stop=0"):
            self.assertEqual(self.req("GET", "/api/bot/ratios?" + bad, cookie=cookie)[0], 400, bad)
        self.assertNotEqual(self.req("POST", "/api/bot/signals", {}, cookie=cookie)[0], 200)

    def test_admin_routes_need_login(self):
        for path in ("/api/bot/admin", "/api/bot/audit", "/api/bot/broker", "/api/bot/live",
                     "/api/bot/research", "/api/bot/events.csv", "/api/bot/signals", "/api/bot/ratios"):
            self.assertEqual(self.req("GET", path)[0], 401, path)
        self.assertEqual(self.req("POST", "/api/bot/stop", {"confirm": "STOP"})[0], 401)

    def test_admin_and_audit_after_login(self):
        cookie = self.login()
        o = json.loads(self.req("GET", "/api/bot/admin", cookie=cookie)[2])
        self.assertEqual(set(o), {"execution", "decisions", "gate", "strategy", "system"})
        self.assertIn("total", json.loads(self.req("GET", "/api/bot/audit?q=x&page=2", cookie=cookie)[2]))
        b = json.loads(self.req("GET", "/api/bot/broker", cookie=cookie)[2])
        self.assertFalse(b["connected"])            # keys removed from the test environment
        r = json.loads(self.req("GET", "/api/bot/research", cookie=cookie)[2])
        self.assertEqual((r["report"], r["drift"], r["history"]), (None, [], {}))

    def test_stop_needs_panel_header_and_typed_word(self):
        cookie = self.login()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        def post(headers, body):
            c.request("POST", "/api/bot/stop", body=json.dumps(body), headers=dict(headers, Cookie=cookie))
            r = c.getresponse(); r.read(); return r.status
        self.assertEqual(post({}, {"confirm": "STOP"}), 403)
        self.assertEqual(post({"X-Bot-Panel": "1"}, {"confirm": "stop"}), 400)
        self.assertEqual(post({"X-Bot-Panel": "1", "Origin": "https://evil.example"}, {"confirm": "STOP"}), 403)
        self.assertEqual(post({"X-Bot-Panel": "1"}, {"confirm": "STOP"}), 409)   # no database in this test
        c.close()

    def test_cookie_flags(self):
        _, headers, _ = self.req("POST", "/login", {"password": self.password})
        flags = headers["Set-Cookie"]
        self.assertIn("HttpOnly", flags)
        self.assertIn("SameSite=Strict", flags)

    def test_forged_or_tampered_session_is_refused(self):
        cookie = self.login()
        name, value = cookie.split("=", 1)
        expires, sig = value.split(".")
        forged = f"{name}={int(expires) + 999999}.{sig}"
        self.assertEqual(self.req("GET", "/api/bot/overview", cookie=forged)[0], 401)
        self.assertEqual(self.req("GET", "/api/bot/overview", cookie="tb_session=1.abc")[0], 401)

    def test_logout_clears_the_cookie(self):
        status, headers, _ = self.req("GET", "/logout")
        self.assertEqual(status, 302)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])

    def test_health_needs_no_login_and_shows_no_settings(self):
        status, _, body = self.req("GET", "/health")
        self.assertIn(status, (200, 503))
        self.assertEqual(set(json.loads(body)), {"ok", "problems"})

    def test_zz_too_many_failures_locks_login(self):     # zz: runs last, it locks the server
        for _ in range(5):
            self.req("POST", "/login", {"password": "bad"})
        _, headers, body = self.req("POST", "/login", {"password": self.password})
        self.assertIn("Too many attempts", body)
        self.assertNotIn("Set-Cookie", headers)


if __name__ == "__main__":
    unittest.main()
