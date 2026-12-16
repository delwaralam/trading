#!/usr/bin/env python3
"""Day Trader dashboard: a local web page over the trader-* skill tools.

Standard library only. Binds to 127.0.0.1 so only this computer can reach it.

It shows the files the skills write into trader/ and can run the read and
planning tools (scan, entry check, time machine, risk check, budget, news).
It deliberately has NO route that sends an order: orders stay with
trader-broker, behind your typed yes and Claude's own permission card.

Run:  python3 dashboard/server.py            (then open http://127.0.0.1:8765)
"""
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import base64
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402  (Telegram sender, same folder)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import web as bot_web  # noqa: E402  (read-only views of the trading bot database)
BOT_CONFIG = Path(os.environ.get("TRADER_BOT_CONFIG", Path(__file__).resolve().parents[1] / "bot" / "config.json"))
BOT_DB = Path(os.environ.get("TRADER_BOT_DB", Path(__file__).resolve().parents[1] / "bot" / "data" / "bot.db"))

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent                      # where trader/ lives
SKILLS = Path(os.environ.get("TRADER_SKILLS", Path.home() / ".claude" / "skills"))
PORT = int(os.environ.get("TRADER_PORT", "8765"))
TIMEOUT = 180                              # seconds per tool run

TICKER = re.compile(r"^[A-Z]{1,5}$")

# Files the dashboard shows, keyed by name -> path under trader/.
DATA_FILES = {
    "plan": "trader/plan.json",
    "entry": "trader/entry.json",
    "orders": "trader/orders.json",
    "watchlist": "trader/watchlist.json",
    "portfolio": "trader/portfolio.json",
    "prices": "trader/prices.json",
    "risk": "trader/state/risk.json",
    "broker": "trader/state/broker.json",
    "alerts": "trader/alerts.json",
    "timemachine": "trader/timemachine.json",
}


def script(skill, name):
    return str(SKILLS / skill / name)


def action_table(params):
    """Whitelisted tool runs. Each maps to a fixed argv; user input is only
    ever a validated ticker, never a shell string."""
    t = params.get("ticker", "")
    acts = {
        "scan_daily": ["python3", script("trader-scanner", "scan.py"), "daily"],
        "scan_orb": ["python3", script("trader-scanner", "scan.py"), "orb"],
        "news": ["python3", script("trader-news", "news.py"), "--json", "--no-sec"],
        "risk_check": ["python3", script("trader-risk", "check.py"), "--json"],
        "budget_size": ["python3", script("trader-budget", "size.py"), "--write"],
        "timemachine": ["python3", script("trader-timemachine", "timemachine.py"), "run", "--write"],
        "alerts_check": ["python3", script("trader-alerts", "alerts.py"), "check"],
        "alerts_quote": ["python3", script("trader-alerts", "alerts.py"), "quote"],
    }
    if TICKER.match(t.upper()):
        acts["entry_check"] = ["python3", script("trader-entry", "entry.py"),
                               "check", t.upper(), "--setup", "orb"]
    return acts


def run_action(name, params):
    if name == "entry_check" and not TICKER.match(str(params.get("ticker", "")).upper()):
        raise ValueError("ticker must be 1-5 letters")
    acts = action_table(params)
    if name not in acts:
        raise KeyError(name)
    argv = acts[name]
    proc = subprocess.run(argv, cwd=str(PROJECT), capture_output=True,
                          text=True, timeout=TIMEOUT)
    return {"ok": proc.returncode == 0, "code": proc.returncode,
            "stdout": proc.stdout[-20000:], "stderr": proc.stderr[-4000:]}


def read_json(rel):
    path = PROJECT / rel
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return {"_error": f"could not read {rel}: {e}"}


def state():
    out = {name: read_json(rel) for name, rel in DATA_FILES.items()}
    out["project"] = str(PROJECT)
    out["skills_found"] = sorted(p.name for p in SKILLS.glob("trader-*")) if SKILLS.exists() else []
    return out


SKILL_NAMES = [
    "trader-scanner", "trader-news", "trader-entry", "trader-exit",
    "trader-timemachine", "trader-risk", "trader-budget", "trader-broker",
    "trader-alerts", "trader-analyst", "trader-pelosi",
]
BRIEF_DIR = HERE / "briefings"
CLAUDE_MODEL = os.environ.get("TRADER_MODEL", "claude-sonnet-5-5")
DISCLAIMER = ("Educational only, not financial advice. Trading can lose money. "
              "No order is placed from this page.")


def parse_frontmatter(text):
    """Pull name, description and argument-hint from a SKILL.md header."""
    fm = {}
    if not text.startswith("---"):
        return fm
    head = text.split("---", 2)[1]
    key = None
    for line in head.splitlines():
        m = re.match(r"^([a-z-]+):\s*(.*)$", line)
        if m:
            key = m.group(1)
            value = m.group(2).strip()
            fm[key] = "" if value in (">", ">-", "|", "|-") else value
        elif key and line.startswith(" "):
            fm[key] = (fm[key] + " " + line.strip()).strip()
    return fm


def skill_guide():
    out = []
    for name in SKILL_NAMES:
        path = SKILLS / name / "SKILL.md"
        if not path.exists():
            out.append({"name": name, "missing": True})
            continue
        fm = parse_frontmatter(path.read_text(errors="replace"))
        desc = fm.get("description", "")
        out.append({
            "name": name,
            "title": desc.split(".")[0],          # e.g. "Chart Scanner"
            "description": desc,
            "command": "/" + name,
            "hint": fm.get("argument-hint", ""),
        })
    return out


def gather_for_briefing():
    """Collect the day's data from the skills' own files and tools."""
    watch = read_json("trader/watchlist.json")
    tickers = []
    if isinstance(watch, list):
        tickers = [w.get("symbol") or w.get("ticker") for w in watch if isinstance(w, dict)]
    elif isinstance(watch, dict):
        rows = watch.get("hits") or watch.get("watchlist") or []
        tickers = [w.get("symbol") or w.get("ticker") for w in rows if isinstance(w, dict)]
    tickers = [t for t in tickers if t and TICKER.match(str(t).upper())][:5]

    news = None
    if tickers:
        argv = ["python3", script("trader-news", "news.py"), "--json", "--no-sec",
                "--hours", "24", "--tickers", *[t.upper() for t in tickers]]
        try:
            p = subprocess.run(argv, cwd=str(PROJECT), capture_output=True,
                               text=True, timeout=120)
            news = p.stdout[-6000:] if p.stdout else p.stderr[-1000:]
        except subprocess.TimeoutExpired:
            news = "news check timed out"

    rules = read_json("trader/config.json")
    if not isinstance(rules, dict):
        example = SKILLS / "trader-budget" / "config.example.json"
        rules = json.loads(example.read_text()) if example.exists() else {}

    return {
        "date": str(datetime.date.today()),
        "scanner_watchlist": watch if watch is not None else "no scan yet",
        "news_for_top_tickers": news,
        "alerts": read_json("trader/alerts.json"),
        "plan": read_json("trader/plan.json"),
        "risk_state": read_json("trader/state/risk.json"),
        "rules": {k: rules.get(k) for k in (
            "budget", "max_loss_per_trade_usd", "max_daily_loss_usd", "max_trades_per_day",
            "min_reward_risk", "no_entries_before", "no_entries_after", "flat_by", "paper")},
    }


SYSTEM_PROMPT = """You explain a day-trading dashboard to a beginner who is learning.
Rules you must follow:
- Explain what each scan result means and why it was found. Do not tell the reader to buy, sell or short any stock.
- Use the trader's own rules (loss per trade, daily loss limit, max trades) and say whether the data respects them.
- Say plainly that a setup is a pattern, not a prediction, and that most day traders lose money.
- Keep it short: headings and bullet points, plain English, under 500 words.
Sections, in this order:
1. Market snapshot (what the scanner found, in plain words)
2. What the news says for the top tickers
3. Your rules today (limits and what to watch)
4. Skill of the day: pick one of the 11 skills and explain what it does and when to use it
5. Lesson of the day: one idea a new trader should understand
End with: "Educational only, not financial advice."
"""


def call_claude(user_text):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set. Set it in your environment, "
                           "then restart the dashboard server.")
    body = json.dumps({
        "model": CLAUDE_MODEL,
        "max_tokens": 1500,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_text}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Claude API returned HTTP {e.code}. Check the key and model.")
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    if not text:
        raise RuntimeError("Claude returned no text.")
    return text


def briefing_path(day):
    return BRIEF_DIR / f"{day}.md"


def make_briefing(force=False):
    day = str(datetime.date.today())
    path = briefing_path(day)
    if path.exists() and not force:
        return {"date": day, "text": path.read_text(), "cached": True, "disclaimer": DISCLAIMER}
    data = gather_for_briefing()
    prompt = ("Today's dashboard data as JSON. Write today's briefing.\n\n"
              + json.dumps(data, default=str)[:60000])
    text = call_claude(prompt)
    BRIEF_DIR.mkdir(exist_ok=True)
    path.write_text(text)
    return {"date": day, "text": text, "cached": False, "disclaimer": DISCLAIMER}


# ---- Daily schedule: pre-market scan, then the briefing, once a day ----
SCHEDULE_TIME = os.environ.get("TRADER_BRIEF_TIME", "08:30")   # local time, HH:MM
SCAN_TIMEOUT = 900                                             # seconds
SCHED = {"time": SCHEDULE_TIME, "last_run": None, "last_result": None,
         "last_error": None, "attempt_day": None, "running": False, "last_hour": None}


def is_due(now, hhmm, day, attempt_day, briefing_exists):
    """True when the daily run should start: the time has passed today,
    it has not already run or been tried today, and there is no briefing yet."""
    hh, mm = (int(x) for x in hhmm.split(":"))
    if briefing_exists or attempt_day == day:
        return False
    return now.time() >= datetime.time(hh, mm)


def run_daily_pipeline():
    SCHED["running"] = True
    try:
        scan = subprocess.run(["python3", script("trader-scanner", "scan.py"), "daily"],
                              cwd=str(PROJECT), capture_output=True, text=True,
                              timeout=SCAN_TIMEOUT)
        SCHED["last_result"] = "scan " + ("ok" if scan.returncode == 0 else "failed")
        result = make_briefing(force=False)
        SCHED["last_result"] += "; briefing " + ("cached" if result["cached"] else "written")
        SCHED["last_error"] = None
    except subprocess.TimeoutExpired:
        SCHED["last_error"] = f"scan timed out after {SCAN_TIMEOUT}s"
    except RuntimeError as e:
        SCHED["last_error"] = str(e)
    except Exception as e:                      # keep the scheduler alive
        SCHED["last_error"] = f"unexpected: {e}"
    finally:
        SCHED["last_run"] = datetime.datetime.now().isoformat(timespec="minutes")
        SCHED["running"] = False


def ny_now():
    """Current time in New York, where the US market runs."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return datetime.datetime.now()     # fallback: machine time


def market_open(ny):
    """Regular US stock hours, Monday to Friday, 9:30 to 16:00 New York time.
    Holidays are not checked here; trader-alerts has the full calendar."""
    if ny.weekday() >= 5:
        return False
    t = ny.time()
    return datetime.time(9, 30) <= t < datetime.time(16, 0)


def hourly_update_text(ny):
    lines = [f"Hourly update · {ny.strftime('%a %H:%M')} ET",
             f"Market: {'open' if market_open(ny) else 'closed'}"]
    rules = read_json("trader/alerts.json")
    if rules:
        p = run_quiet(["python3", script("trader-alerts", "alerts.py"), "check"])
        lines.append("Alerts: " + (p.strip()[:800] or "nothing rang"))
    else:
        lines.append("Alerts: none set")
    plan = read_json("trader/plan.json")
    if isinstance(plan, dict) and plan.get("ticker"):
        lines.append(f"Open plan: {plan.get('ticker')} entry {plan.get('entry')}, "
                     f"stop {plan.get('stop')}, target {plan.get('target')}")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def run_quiet(argv):
    """Run a skill tool and return its stdout, or a short error. Never raises."""
    try:
        p = subprocess.run(argv, cwd=str(PROJECT), capture_output=True,
                           text=True, timeout=120)
        return p.stdout if p.returncode == 0 else f"error: {p.stderr[-300:]}"
    except subprocess.TimeoutExpired:
        return "timed out"


def send_to_phone(text):
    ok, msg = notify.send(text)
    if not ok:
        SCHED["last_error"] = "telegram: " + msg
    return ok


def scheduler_loop():
    while True:
        try:
            ny = ny_now()
            day = str(ny.date())
            # Daily scan + plan at the set time (New York).
            if is_due(ny, SCHEDULE_TIME, day, SCHED["attempt_day"],
                      briefing_path(day).exists()):
                SCHED["attempt_day"] = day
                run_daily_pipeline()
                if SCHED["last_error"] is None and briefing_path(day).exists():
                    send_to_phone("Daily plan\n\n" + briefing_path(day).read_text())
                elif SCHED["last_error"]:
                    send_to_phone(f"Daily plan failed: {SCHED['last_error']}")
            # Hourly update, only during market hours, once per hour.
            key = ny.strftime("%Y-%m-%d %H")
            if market_open(ny) and ny.minute < 5 and SCHED["last_hour"] != key:
                SCHED["last_hour"] = key
                send_to_phone(hourly_update_text(ny))
        except Exception as e:
            SCHED["last_error"] = f"scheduler: {e}"
        time.sleep(60)


INDEX = HERE / "index.html"


PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
HOST = os.environ.get("TRADER_HOST", "127.0.0.1")


class Handler(BaseHTTPRequestHandler):
    server_version = "TraderDashboard/1.0"

    def log_message(self, fmt, *args):      # quieter console
        sys.stderr.write("%s %s\n" % (self.command, self.path))

    def _allowed(self):
        """Password check (HTTP Basic: any username, the password you set).
        Off when DASHBOARD_PASSWORD is not set; main() then refuses public hosts."""
        if not PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode()
        except (ValueError, UnicodeDecodeError):
            return False
        _, _, given = decoded.partition(":")
        return hmac.compare_digest(given.encode(), PASSWORD.encode())

    def _deny(self):
        data = b"Login required"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Day Trader"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, default=str), "application/json")

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":                 # monitors call this; no secrets, no facts
            from bot import health as bot_health
            rep = bot_health.check(BOT_DB, BOT_CONFIG, datetime.datetime.now(datetime.timezone.utc))
            return self._json(200 if rep["ok"] else 503, {"ok": rep["ok"], "problems": rep["problems"]})
        if not self._allowed():
            return self._deny()
        path = parsed.path
        if path in ("/", "/index.html"):
            return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self._json(200, state())
        if path == "/api/skills":
            return self._json(200, skill_guide())
        if path == "/api/schedule":
            return self._json(200, SCHED)
        if path == "/api/bot":                       # read-only: the bot never trusts the page
            return self._json(200, bot_web.status(BOT_DB))
        if path == "/api/bot/history":
            q = parse_qs(parsed.query)
            pick = lambda k: (q.get(k) or [None])[0]  # noqa: E731
            return self._json(200, bot_web.history(BOT_DB, day_from=pick("from"), day_to=pick("to"),
                                                   outcome=pick("outcome")))
        if path == "/api/briefing":
            day = str(datetime.date.today())
            p = briefing_path(day)
            return self._json(200, {"date": day, "text": p.read_text() if p.exists() else None,
                                    "disclaimer": DISCLAIMER})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._allowed():
            return self._deny()
        path = urlparse(self.path).path
        if path == "/api/briefing":
            try:
                return self._json(200, make_briefing(force=True))
            except RuntimeError as e:
                return self._json(503, {"error": str(e)})
            except subprocess.TimeoutExpired:
                return self._json(504, {"error": "news check timed out"})
        m = re.fullmatch(r"/api/run/([a-z_]+)", path)
        if not m:
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            params = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "body must be JSON"})
        try:
            result = run_action(m.group(1), params)
        except KeyError:
            return self._json(404, {"error": "unknown action"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": f"timed out after {TIMEOUT}s"})
        self._json(200, result)


def main():
    if HOST not in ("127.0.0.1", "localhost") and not PASSWORD:
        sys.exit("Refusing to listen on a public address without DASHBOARD_PASSWORD set.")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    print(f"Day Trader dashboard: http://{HOST}:{PORT}  (project: {PROJECT})")
    print("Login: " + ("password required" if PASSWORD else "off (this computer only)"))
    print("Telegram: " + ("configured" if notify.configured() else "not configured"))
    print(f"Daily scan + briefing at {SCHEDULE_TIME} local time, once a day (server must be running).")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
