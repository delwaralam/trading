"""The Tools page (dashboard/index.html): which command each button runs, the background
jobs that let a long scan finish, and the rules-file setup. Uses a temporary project and
fake skill scripts, so the real trader/ files and the network are never touched."""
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dashboard"))
import server  # noqa: E402

FAKE_TOOL = '''import json, sys, time
args = sys.argv[1:]
if args[:1] == ["slow"]:
    for i in range(3):
        sys.stderr.write("step %d of 3\\n" % (i + 1)); sys.stderr.flush(); time.sleep(0.2)
print("ran " + " ".join(args))
sys.exit(1 if "refuse" in args else 0)
'''


def make_skills(base):
    """Fake skill folders with the script names the server runs."""
    for skill, name in (("trader-scanner", "scan.py"), ("trader-news", "news.py"), ("trader-entry", "entry.py"),
                        ("trader-exit", "exit.py"), ("trader-timemachine", "timemachine.py"),
                        ("trader-budget", "size.py"), ("trader-risk", "check.py"), ("trader-alerts", "alerts.py")):
        (base / skill).mkdir(parents=True, exist_ok=True)
        (base / skill / name).write_text(FAKE_TOOL)
    (base / "trader-budget" / "config.example.json").write_text(json.dumps({"budget": 5000}))


class ToolCommands(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "proj" / "trader").mkdir(parents=True)
        make_skills(self.tmp / "skills")
        self.saved = (server.PROJECT, server.SKILLS)
        server.PROJECT, server.SKILLS = self.tmp / "proj", self.tmp / "skills"

    def tearDown(self):
        server.PROJECT, server.SKILLS = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, obj):
        p = server.PROJECT / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj))

    def args(self, name, **params):
        return server.tool_argv(name, params)[2:]

    def test_entry_check_saves_its_result(self):
        self.assertEqual(self.args("entry_check", ticker="tsla"), ["check", "TSLA", "--setup", "orb", "--write"])
        for bad in ("", "TOOLONG", "TS1A"):
            with self.assertRaises(ValueError):
                server.tool_argv("entry_check", {"ticker": bad})

    def test_news_checks_a_few_tickers_not_the_whole_scan(self):
        with self.assertRaises(ValueError):                 # nothing typed, nothing on file
            server.tool_argv("news", {})
        self.assertEqual(self.args("news", ticker="nvda"), ["--no-sec", "--tickers", "NVDA"])
        self.write("trader/watchlist.json", {"hits": [{"symbol": "Z" + chr(65 + i // 26 % 26) + chr(65 + i % 26)} for i in range(300)]
                                             + [{"symbol": "TSLA"}]})
        self.write("trader/plan.json", {"symbol": "TSLA"})
        self.write("trader/portfolio.json", {"cash": 1, "positions": [{"ticker": "KO", "shares": 1}]})
        got = self.args("news")
        self.assertEqual(got[:5], ["--no-sec", "--tickers", "TSLA", "KO", "ZAA"])
        self.assertEqual(len(got) - 2, server.NEWS_MAX)

    def test_exit_plan_needs_an_entry_check_for_the_same_ticker(self):
        with self.assertRaisesRegex(ValueError, "Check entry first"):
            server.tool_argv("exit_plan", {})
        self.write("trader/entry.json", {"symbol": "TSLA", "status": "expired"})
        self.assertEqual(self.args("exit_plan"), ["plan", "--write"])
        with self.assertRaisesRegex(ValueError, "for TSLA, not NVDA"):
            server.tool_argv("exit_plan", {"ticker": "NVDA"})
        self.assertEqual(self.args("exit_plan", ticker="TSLA", entry="$372.5", time="10:15"),
                         ["plan", "--write", "--entry", "372.5", "--time", "10:15 AM"])
        self.assertEqual(self.args("exit_plan", entry="372", time="13:05")[-1], "1:05 PM")
        for bad in ({"entry": "abc"}, {"entry": "0"}, {"entry": "372", "time": "9:15"},
                    {"entry": "372", "time": "16:30"}, {"time": "10:15"}, {"entry": "1;rm"}):
            with self.assertRaises(ValueError, msg=bad):
                server.tool_argv("exit_plan", bad)

    def test_size_and_risk_need_the_rules_file(self):
        for name in ("budget_size", "risk_check"):
            with self.assertRaisesRegex(ValueError, "Set up rules"):
                server.tool_argv(name, {})
        ok, msg = server.init_rules()
        self.assertTrue(ok, msg)
        self.assertEqual(json.loads((server.PROJECT / "trader" / "config.json").read_text()), {"budget": 5000})
        self.assertEqual(self.args("budget_size"), ["--write"])
        self.assertEqual(self.args("risk_check"), [])
        ok, msg = server.init_rules()                       # never overwrites your rules
        self.assertFalse(ok)
        self.assertIn("already exists", msg)

    def test_every_tool_runs_the_servers_python_and_unknown_names_are_refused(self):
        self.write("trader/entry.json", {"symbol": "TSLA"})
        server.init_rules()
        for name in server.TOOL_NAMES:
            argv = server.tool_argv(name, {"ticker": "TSLA"})
            self.assertEqual(argv[0], server.PY)
            self.assertTrue(Path(argv[1]).is_file(), argv)
        with self.assertRaises(KeyError):
            server.tool_argv("place_order", {})

    def test_steps_follow_the_files(self):
        done = {s["step"]: s["done"] for s in server.steps()}
        self.assertFalse(any(done.values()))
        server.init_rules()
        self.write("trader/watchlist.json", {"mode": "daily", "as_of": "x", "hits": [{"symbol": "TSLA"}]})
        self.write("trader/entry.json", {"symbol": "TSLA", "status": "triggered", "date": "d"})
        self.write("trader/plan.json", {"symbol": "TSLA", "entry": 1, "stop": 0.9, "target": 1.2})
        self.write("trader/orders.json", {"orders": [{"symbol": "TSLA"}]})
        self.write("trader/state/risk.json", {"pass": 1, "block": 0})
        self.write("trader/alerts.json", {"rules": [{"id": "x"}]})
        self.assertTrue(all(s["done"] for s in server.steps()))
        self.write("trader/state/risk.json", {"pass": 0, "block": 1})
        self.assertFalse({s["step"]: s["done"] for s in server.steps()}["Risk"])


class Jobs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "proj" / "trader").mkdir(parents=True)
        make_skills(self.tmp / "skills")
        self.saved = (server.PROJECT, server.SKILLS)
        server.PROJECT, server.SKILLS = self.tmp / "proj", self.tmp / "skills"
        server.JOBS.clear()

    def tearDown(self):
        server.PROJECT, server.SKILLS = self.saved
        server.JOBS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def wait(self, job_id):
        for _ in range(100):
            j = server.job_status(job_id)
            if j["status"] != "running":
                return j
            time.sleep(0.05)
        self.fail("job did not finish")

    def test_a_job_runs_in_the_background_and_reports_its_output(self):
        def scan(argv):
            time.sleep(0.2)
            return 0, "12 hits", ""
        job, started = server.start_job("scan_daily", {}, runner=scan)
        self.assertTrue(started)
        self.assertEqual(job["status"], "running")
        again, started2 = server.start_job("scan_daily", {})          # not started twice
        self.assertFalse(started2)
        self.assertEqual(again["id"], job["id"])
        done = self.wait(job["id"])
        self.assertEqual((done["status"], done["code"], done["stdout"]), ("done", 0, "12 hits"))
        self.assertEqual(server.running_jobs(), [])

    def test_refusal_and_timeout_are_reported(self):
        server.init_rules()
        job, _ = server.start_job("risk_check", {}, runner=lambda argv: (1, "", "BLOCK: window"))
        self.assertEqual(self.wait(job["id"])["status"], "failed")

        def slow(argv):
            raise subprocess.TimeoutExpired(argv, 900)
        job, _ = server.start_job("scan_orb", {}, runner=slow)
        j = self.wait(job["id"])
        self.assertEqual(j["status"], "timeout")
        self.assertIn("Stopped after 900 seconds", j["stderr"])
        self.assertIsNone(server.job_status("nope"))

    def test_streaming_shows_progress_while_running(self):
        job = {"stdout": "", "stderr": ""}
        code = server._stream([sys.executable, str(server.SKILLS / "trader-scanner" / "scan.py"), "slow"], job, 10)
        self.assertEqual(code, 0)
        self.assertEqual(job["stderr"].splitlines(), ["step 1 of 3", "step 2 of 3", "step 3 of 3"])
        self.assertEqual(job["stdout"].strip(), "ran slow")
        with self.assertRaises(subprocess.TimeoutExpired):
            server._stream([sys.executable, "-c", "import time; time.sleep(5)"], {"stdout": "", "stderr": ""}, 0.3)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class OverHttp(unittest.TestCase):
    """The real server, with a temporary project and the fake skills."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        (cls.tmp / "proj" / "trader").mkdir(parents=True)
        make_skills(cls.tmp / "skills")
        cls.password = secrets.token_urlsafe(16)
        cls.port = free_port()
        env = dict(os.environ, DASHBOARD_PASSWORD=cls.password, TRADER_PORT=str(cls.port),
                   TRADER_PROJECT=str(cls.tmp / "proj"), TRADER_SKILLS=str(cls.tmp / "skills"),
                   TRADER_BOT_DB=str(cls.tmp / "none.db"), TRADER_BOT_CONFIG=str(ROOT / "bot" / "config.example.json"),
                   TRADER_BOT_BACKUPS=str(cls.tmp / "b"), TRADER_BOT_STATE=str(cls.tmp / "s"))
        for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY"):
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

    def req(self, method, path, body=None, auth=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if auth:
            import base64
            headers["Authorization"] = "Basic " + base64.b64encode(b"x:" + self.password.encode()).decode()
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = c.getresponse()
        data = json.loads(r.read() or b"null")
        c.close()
        return r.status, data

    def test_run_needs_login(self):
        self.assertEqual(self.req("POST", "/api/run/news", {"ticker": "TSLA"}, auth=False)[0], 401)
        self.assertEqual(self.req("GET", "/api/job?id=x", auth=False)[0], 401)
        self.assertEqual(self.req("POST", "/api/setup/rules", {}, auth=False)[0], 401)

    def test_check_entry_runs_and_is_followed_to_the_end(self):
        status, job = self.req("POST", "/api/run/entry_check", {"ticker": "tsla"})
        self.assertEqual(status, 202)
        for _ in range(100):
            status, job = self.req("GET", "/api/job?id=" + job["id"])
            if job["status"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual((job["status"], job["stdout"].strip()), ("done", "ran check TSLA --setup orb --write"))
        self.assertTrue(job["argv"].endswith(" entry.py check TSLA --setup orb --write"), job["argv"])

    def test_bad_input_gets_a_message_not_a_run(self):
        status, body = self.req("POST", "/api/run/news", {})
        self.assertEqual((status, body["error"]), (400, "No tickers to check: type one, or run a scan first."))
        self.assertEqual(self.req("POST", "/api/run/place_order", {})[0], 404)
        self.assertEqual(self.req("POST", "/api/run/news", ["TSLA"])[0], 400)
        self.assertEqual(self.req("GET", "/api/job?id=nope")[0], 404)

    def test_state_lists_steps_and_rules_setup_works_once(self):
        status, st = self.req("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIsNone(st["config"])
        self.assertEqual([s["step"] for s in st["steps"]][:2], ["Rules", "Scan"])
        self.assertEqual(self.req("POST", "/api/setup/rules", {})[0], 200)
        self.assertEqual(self.req("POST", "/api/setup/rules", {})[0], 409)
        self.assertEqual(self.req("GET", "/api/state")[1]["config"], {"budget": 5000})


if __name__ == "__main__":
    unittest.main()
