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
import hashlib
import hmac
import secrets
from http.cookies import SimpleCookie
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
PROJECT = Path(os.environ.get("TRADER_PROJECT", HERE.parent))   # where trader/ lives
SKILLS = Path(os.environ.get("TRADER_SKILLS", Path.home() / ".claude" / "skills"))
PORT = int(os.environ.get("TRADER_PORT", "8765"))
TIMEOUT = 180                              # seconds per tool run
LONG_TIMEOUT = 900                         # the two scans read thousands of charts
LONG_TOOLS = {"scan_daily", "scan_orb"}
NEWS_MAX = 10                              # news for more tickers than this takes minutes
PY = sys.executable or "python3"           # the same Python that runs this server

TICKER = re.compile(r"^[A-Z]{1,5}$")

# Files the dashboard shows, keyed by name -> path under trader/.
DATA_FILES = {
    "config": "trader/config.json",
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


TOOL_NAMES = ("scan_daily", "scan_orb", "news", "entry_check", "exit_plan", "timemachine",
              "budget_size", "risk_check", "alerts_from_plan", "alerts_check")
PRICE = re.compile(r"^\d{1,6}(\.\d{1,4})?$")
CLOCK = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _ticker(params, required):
    t = str(params.get("ticker") or "").strip().upper()
    if not t:
        if required:
            raise ValueError("Type a ticker of 1 to 5 letters first.")
        return None
    if not TICKER.match(t):
        raise ValueError("A ticker is 1 to 5 letters, like TSLA.")
    return t


def _plan_ahead(params):
    """Optional entry price and entry time for an exit plan made before the trigger.
    Returned as exit.py flags; the time is converted to the tools' '10:15 AM' form."""
    out = []
    price = str(params.get("entry") or "").strip().lstrip("$")
    clock = str(params.get("time") or "").strip()
    if price:
        if not PRICE.match(price) or not 0 < float(price) < 100000:
            raise ValueError("Entry price must be a number like 372.50.")
        out += ["--entry", price]
    if clock:
        m = CLOCK.match(clock)
        if not m:
            raise ValueError("Entry time must be HH:MM, New York time, like 10:15.")
        h, mi = int(m.group(1)), int(m.group(2))
        if not (9 * 60 + 30) < h * 60 + mi <= 16 * 60:
            raise ValueError("Entry time must be after 9:30 and by 16:00 New York time.")
        if not price:
            raise ValueError("Give the entry price with the entry time.")
        out += ["--time", "%d:%02d %s" % (h % 12 or 12, mi, "AM" if h < 12 else "PM")]
    return out


def news_tickers(params):
    """The tickers News checks: the one typed, or the plan's, your holdings and the top of
    the watchlist. news.py alone reads every watchlist hit (hundreds after a scan), which
    takes far longer than a page can wait."""
    typed = _ticker(params, required=False)
    if typed:
        return [typed]
    found = []
    plan = read_json("trader/plan.json")
    if isinstance(plan, dict):
        found.append(plan.get("symbol"))
    pf = read_json("trader/portfolio.json")
    if isinstance(pf, dict):
        found += [p.get("ticker") for p in pf.get("positions") or [] if isinstance(p, dict)]
    found += watchlist_symbols()
    out = []
    for t in found:
        t = str(t or "").upper()
        if TICKER.match(t) and t not in out:
            out.append(t)
    return out[:NEWS_MAX]


def watchlist_symbols():
    watch = read_json("trader/watchlist.json")
    if isinstance(watch, dict):
        rows = watch.get("hits") or watch.get("watchlist") or []
    else:
        rows = watch if isinstance(watch, list) else []
    return [str(w.get("symbol") or w.get("ticker") or "").upper() for w in rows if isinstance(w, dict)]


def tool_argv(name, params):
    """Whitelisted tool runs. Each maps to a fixed argv; user input is only ever a validated
    ticker, price or HH:MM time, never a shell string. Raises KeyError for an unknown tool and
    ValueError (with a message for the page) for bad input."""
    if name not in TOOL_NAMES:
        raise KeyError(name)
    if name == "scan_daily":
        return [PY, script("trader-scanner", "scan.py"), "daily"]
    if name == "scan_orb":
        return [PY, script("trader-scanner", "scan.py"), "orb"]
    if name == "news":
        tickers = news_tickers(params)
        if not tickers:
            raise ValueError("No tickers to check: type one, or run a scan first.")
        return [PY, script("trader-news", "news.py"), "--no-sec", "--tickers", *tickers]
    if name == "entry_check":
        return [PY, script("trader-entry", "entry.py"), "check", _ticker(params, required=True),
                "--setup", "orb", "--write"]
    if name == "exit_plan":
        entry = read_json("trader/entry.json")
        if not isinstance(entry, dict) or not entry.get("symbol"):
            raise ValueError("Run Check entry first: the exit plan is made from that check.")
        typed = _ticker(params, required=False)
        if typed and typed != str(entry["symbol"]).upper():
            raise ValueError("The last entry check is for %s, not %s. Run Check entry for %s first."
                             % (entry["symbol"], typed, typed))
        return [PY, script("trader-exit", "exit.py"), "plan", "--write", *_plan_ahead(params)]
    if name == "timemachine":
        return [PY, script("trader-timemachine", "timemachine.py"), "run", "--write"]
    if name == "budget_size":
        if not (PROJECT / "trader" / "config.json").exists():
            raise ValueError("No rules file yet (trader/config.json). Press Set up rules first.")
        return [PY, script("trader-budget", "size.py"), "--write"]
    if name == "risk_check":
        if not (PROJECT / "trader" / "config.json").exists():
            raise ValueError("No rules file yet (trader/config.json). Press Set up rules first.")
        return [PY, script("trader-risk", "check.py")]
    if name == "alerts_from_plan":
        return [PY, script("trader-alerts", "alerts.py"), "add", "--from-plan"]
    return [PY, script("trader-alerts", "alerts.py"), "check"]


def run_action(name, params):
    """Run one tool and wait (used by tests and scripts; the page uses start_job)."""
    argv = tool_argv(name, params)
    proc = subprocess.run(argv, cwd=str(PROJECT), capture_output=True, text=True,
                          timeout=LONG_TIMEOUT if name in LONG_TOOLS else TIMEOUT)
    return {"ok": proc.returncode == 0, "code": proc.returncode,
            "stdout": proc.stdout[-20000:], "stderr": proc.stderr[-4000:]}


# ---- Tool jobs: the page starts a run and polls it, so a long scan never hits a timeout ----
JOBS = {}
_JOBS_LOCK = threading.Lock()


def _job_view(job):
    end = job["finished"] or time.time()
    return {k: job[k] for k in ("id", "tool", "status", "code", "stdout", "stderr", "argv")} | {
        "seconds": round(end - job["started"], 1)}


def start_job(name, params, runner=None):
    """Start a tool in the background and return its job. A tool already running is not
    started twice (two scans would write the same file); its running job is returned."""
    argv = tool_argv(name, params)
    with _JOBS_LOCK:
        for job in JOBS.values():
            if job["tool"] == name and job["status"] == "running":
                return _job_view(job), False
        job = {"id": secrets.token_hex(6), "tool": name, "status": "running", "code": None,
               "stdout": "", "stderr": "", "argv": " ".join(Path(a).name if i < 2 else a
                                                            for i, a in enumerate(argv)),
               "started": time.time(), "finished": None}
        JOBS[job["id"]] = job
        for old in sorted(JOBS.values(), key=lambda j: j["started"])[:-30]:
            JOBS.pop(old["id"], None)                      # keep the last 30 runs
    timeout = LONG_TIMEOUT if name in LONG_TOOLS else TIMEOUT

    def work():
        try:
            if runner:
                code, out, err = runner(argv)
                job.update(stdout=(out or "")[-20000:], stderr=(err or "")[-4000:])
            else:
                code = _stream(argv, job, timeout)
            status = "done" if code == 0 else "failed"
        except subprocess.TimeoutExpired:
            code, status = None, "timeout"
            job["stderr"] = (job["stderr"] + f"\nStopped after {timeout} seconds.")[-4000:]
        except OSError as e:
            code, status = None, "failed"
            job["stderr"] = f"Could not start the tool: {e}"
        job.update(code=code, status=status, finished=time.time())

    threading.Thread(target=work, daemon=True).start()
    return _job_view(job), True


def _stream(argv, job, timeout):
    """Run a tool and copy its output into the job as it arrives, so the page can show a
    scan's progress lines while it runs. Kills the tool at the timeout."""
    proc = subprocess.Popen(argv, cwd=str(PROJECT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, bufsize=1)

    def pump(stream, key, keep):
        for line in stream:
            job[key] = (job[key] + line)[-keep:]

    pumps = [threading.Thread(target=pump, args=(proc.stdout, "stdout", 20000), daemon=True),
             threading.Thread(target=pump, args=(proc.stderr, "stderr", 4000), daemon=True)]
    for t in pumps:
        t.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    finally:
        for t in pumps:
            t.join(timeout=5)
        proc.stdout.close()
        proc.stderr.close()
    return proc.returncode


def job_status(job_id):
    with _JOBS_LOCK:
        job = JOBS.get(job_id)
        return _job_view(job) if job else None


def running_jobs():
    with _JOBS_LOCK:
        return [_job_view(j) for j in JOBS.values() if j["status"] == "running"]


def init_rules():
    """Create trader/config.json from the budget skill's example. Never overwrites."""
    dest = PROJECT / "trader" / "config.json"
    if dest.exists():
        return False, "trader/config.json already exists; edit it to change your rules."
    example = SKILLS / "trader-budget" / "config.example.json"
    if not example.exists():
        return False, "The trader-budget example is missing; reinstall the skill."
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(example.read_text())
    return True, ("Created trader/config.json from the example: budget $5,000, max loss $50 a trade, "
                  "$150 a day, paper on. Open the file to change them.")


def steps():
    """Where the planning chain stands, from the files the tools write."""
    entry, plan = read_json("trader/entry.json"), read_json("trader/plan.json")
    orders, risk = read_json("trader/orders.json"), read_json("trader/state/risk.json")
    alerts = read_json("trader/alerts.json")
    watch = read_json("trader/watchlist.json")
    d = lambda x: isinstance(x, dict)  # noqa: E731
    return [
        {"step": "Rules", "done": (PROJECT / "trader" / "config.json").exists(),
         "detail": "trader/config.json" if (PROJECT / "trader" / "config.json").exists()
         else "missing: Size trade and Risk check need it"},
        {"step": "Scan", "done": bool(watchlist_symbols()),
         "detail": (f"{len(watchlist_symbols())} hits, {watch.get('mode', '')} scan of {watch.get('as_of', '')}"
                    if d(watch) else "no scan yet")},
        {"step": "Entry", "done": d(entry) and entry.get("status") == "triggered",
         "detail": f"{entry.get('symbol')} {entry.get('status')} ({entry.get('date')})" if d(entry) else "no check yet"},
        {"step": "Exit plan", "done": d(plan),
         "detail": (f"{plan.get('symbol')} entry {plan.get('entry')}, stop {plan.get('stop')}, target {plan.get('target')}"
                    if d(plan) else "no plan yet")},
        {"step": "Size", "done": d(orders) and bool(orders.get("orders")),
         "detail": f"{len(orders.get('orders') or [])} proposed order(s)" if d(orders) else "no order yet"},
        {"step": "Risk", "done": d(risk) and risk.get("pass", 0) > 0 and not risk.get("block"),
         "detail": f"{risk.get('pass', 0)} pass, {risk.get('block', 0)} block" if d(risk) else "not checked"},
        {"step": "Alerts", "done": d(alerts) and bool(alerts.get("rules")),
         "detail": f"{len(alerts.get('rules') or [])} rule(s)" if d(alerts) else "no rules"},
    ]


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
    out["steps"] = steps()
    out["running"] = running_jobs()
    out["telegram"] = notify.configured()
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
        argv = [PY, script("trader-news", "news.py"), "--json", "--no-sec",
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
         "last_error": None, "attempt_day": None, "running": False, "last_hour": None,
         "telegram_error": None}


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
        scan = subprocess.run([PY, script("trader-scanner", "scan.py"), "daily"],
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
        p = run_quiet([PY, script("trader-alerts", "alerts.py"), "check"])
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
    SCHED["telegram_error"] = None if ok else msg     # not a briefing problem: shown apart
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


SESSION_COOKIE = "tb_session"
SESSION_SECONDS = 12 * 3600
SESSION_KEY = secrets.token_bytes(32)          # new on every start: sessions end on restart
_FAILURES = []                                  # timestamps of failed logins


def _sign(payload):
    return hmac.new(SESSION_KEY, payload.encode(), hashlib.sha256).hexdigest()


def _new_session():
    expires = str(int(time.time()) + SESSION_SECONDS)
    return f"{expires}.{_sign(expires)}"


def _valid_session(value):
    expires, _, sig = value.partition(".")
    if not expires.isdigit() or not hmac.compare_digest(sig, _sign(expires)):
        return False
    return int(expires) > time.time()


def _record_failure():
    now = time.time()
    _FAILURES[:] = [t for t in _FAILURES if now - t < 300] + [now]


def _too_many_failures():
    now = time.time()
    return len([t for t in _FAILURES if now - t < 300]) >= 5


def esc_html(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Log in - Day Trader</title>
<style>body{font:15px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;background:#f5f6f8;color:#1b1f24;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
form{background:#fff;padding:28px;border-radius:12px;border:1px solid #e3e6ea;width:300px}
h1{font-size:18px;margin:0 0 14px}input{width:100%;padding:10px;border:1px solid #cbd1d9;border-radius:8px;
font-size:15px;box-sizing:border-box}button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:8px;
background:#2563eb;color:#fff;font-size:15px;cursor:pointer}.msg{color:#b91c1c;font-size:13px;min-height:18px;margin-top:8px}
</style></head><body><form method="post" action="/login">
<h1>Day Trader dashboard</h1>
<input type="password" name="password" placeholder="Password" autofocus required autocomplete="current-password">
<input type="hidden" name="next" value="{{next}}">
<button type="submit">Log in</button>
<div class="msg">{{message}}</div></form></body></html>"""


INDEX = HERE / "index.html"
BOT_PAGE = HERE / "bot.html"
BOT_DIR = Path(os.environ.get("TRADER_BOT_BACKUPS", Path(__file__).resolve().parents[1] / "bot" / "backups"))
BOT_HEARTBEAT = Path(__file__).resolve().parents[1] / "bot" / "state" / "heartbeat.json"
BOT_STATE = Path(os.environ.get("TRADER_BOT_STATE", Path(__file__).resolve().parents[1] / "bot" / "state"))
BOT_HISTORY = Path(os.environ.get("TRADER_BOT_HISTORY", Path(__file__).resolve().parents[1] / "bot" / "history"))


STARTED_AT = datetime.datetime.now(datetime.timezone.utc)
_CACHE = {}
_CACHE_LOCK = threading.Lock()


def _cached(key, seconds, make):
    """Small time-based cache so page refreshes do not hammer Yahoo or the broker."""
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < seconds:
            return hit[1]
    value = make()
    with _CACHE_LOCK:
        _CACHE[key] = (now, value)
    return value


def _bot_cfg():
    try:
        from bot import config as bot_config
        return bot_config.load(BOT_CONFIG)
    except Exception:  # config problems are reported by the health check
        return {}


def bot_live():
    """Watchlist plus any open position: candles, range, levels, open P&L (Yahoo, 60 s cache)."""
    from bot import data as bot_data
    cfg = _bot_cfg()
    now = datetime.datetime.now(datetime.timezone.utc)
    symbols = list(cfg.get("watchlist") or [])
    for p in bot_web.positions_and_orders(BOT_DB).get("positions", []):
        if p["ticker"] not in symbols:
            symbols.append(p["ticker"])

    def fetch(sym):
        try:
            return bot_data.fetch_yahoo(sym, timeout=10)
        except Exception as e:  # DataError text names the symbol and host only
            return f"{type(e).__name__}: {e}"[:200]

    charts = {sym: _cached(("chart", sym), 60, lambda sym=sym: fetch(sym)) for sym in symbols[:12]}
    return {"now": now.isoformat(timespec="seconds"), "symbols": symbols,
            "items": bot_web.live_view(BOT_DB, cfg, now, charts)}


def bot_admin():
    cfg = _bot_cfg()
    now = datetime.datetime.now(datetime.timezone.utc)
    start_c = int(round(float(cfg.get("budget", 5000)) * 100))
    gate = bot_web.stage_gate(BOT_DB, start_c)
    return {"execution": bot_web.execution_quality(BOT_DB),
            "decisions": bot_web.decisions(BOT_DB),
            "gate": gate,
            "strategy": bot_web.strategy_view(BOT_DB, cfg, now, gate),
            "system": bot_web.sysinfo(BOT_DB, BOT_CONFIG, STARTED_AT, now)}


def bot_broker():
    cfg = _bot_cfg()
    now = datetime.datetime.now(datetime.timezone.utc)

    def make():
        from bot import broker as bot_broker_mod
        try:
            b = bot_broker_mod.AlpacaBroker.from_env(cfg.get("mode", "paper"))
        except Exception:
            b = None
        return bot_web.broker_view(BOT_DB, b, now)
    return _cached(("broker",), 30, make)


RATIO_INPUTS = {   # query name: (report argument, low, high, default)
    "win": ("win_rate", 1, 99, 30), "rr": ("rr", 0.5, 20, 3), "target": ("target_usd", 1, 1e6, 1000),
    "trades": ("trades_per_day", 0.01, 50, 3), "risk": ("risk_pct", 0.05, 20, 1), "fee": ("fee_pct", 0, 5, 0.25),
    "slip": ("slip_pct", 0, 5, 0.05), "stop": ("stop_pct", 0.05, 50, 2), "days": ("days", 1, 1000, 250)}


def ratios_from_query(q):
    """The ratio calculator for the panel: plain math, no account data. Inputs are checked
    against fixed ranges; the Monte Carlo is capped so a request stays fast."""
    from bot import ratios
    kw = {}
    for name, (arg, lo, hi, default) in RATIO_INPUTS.items():
        raw = (q.get(name) or [str(default)])[0]
        try:
            v = float(raw)
        except ValueError:
            raise ValueError(f"{name} must be a number")
        if not lo <= v <= hi:
            raise ValueError(f"{name} must be from {lo:g} to {hi:g}")
        kw[arg] = v
    kw["win_rate"] /= 100
    kw["days"] = int(kw["days"])
    n = max(1, int(round(kw["trades_per_day"] * kw["days"])))
    # at most about 2 million simulated trades a request (under a second); at least 20 runs
    return ratios.report(runs=max(20, min(1000, 2_000_000 // n)), **kw)


def bot_overview():
    """Everything the bot page shows, in one read-only response. Built from bot/web.py and
    bot/health.py; nothing here writes or sends an order."""
    from bot import health as bot_health
    now = datetime.datetime.now(datetime.timezone.utc)
    rep = bot_health.check(BOT_DB, BOT_CONFIG, now)
    try:
        from bot import config as bot_config
        cfg = bot_config.load(BOT_CONFIG)
    except Exception:  # config problems are reported by the health check
        cfg = {}
    start_c = int(round(float(cfg.get("budget", 5000)) * 100))
    return {
        "now": now.isoformat(timespec="seconds"),
        "clock": bot_web.market_clock(now),
        "risk": bot_web.risk_today(BOT_DB, cfg, now),
        "analytics": bot_web.analytics(BOT_DB, start_c),
        "book": bot_web.positions_and_orders(BOT_DB),
        "trades": bot_web.trades_table(BOT_DB),
        "sessions": bot_web.sessions_and_halts(BOT_DB),
        "status": bot_web.status(BOT_DB),
        "history": bot_web.history(BOT_DB, limit=500),
        "config": bot_web.config_view(BOT_CONFIG),
        "health": rep,
        "heartbeat": bot_web.heartbeat(BOT_HEARTBEAT, now),
        "backups": bot_web.backups(BOT_DIR),
    }


PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
HOST = os.environ.get("TRADER_HOST", "127.0.0.1")


class Handler(BaseHTTPRequestHandler):
    server_version = "TraderDashboard/1.0"

    def log_message(self, fmt, *args):      # quieter console
        sys.stderr.write("%s %s\n" % (self.command, self.path))

    def _session_ok(self):
        raw = self.headers.get("Cookie", "")
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return False
        morsel = jar.get(SESSION_COOKIE)
        return bool(morsel) and _valid_session(morsel.value)

    def _allowed(self):
        """Logged in if the browser holds a valid session cookie (from /login), or the request
        carries the password as HTTP Basic (for scripts). Open when DASHBOARD_PASSWORD is unset;
        main() then refuses public hosts."""
        if not PASSWORD:
            return True
        if self._session_ok():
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

    def _bot_stop(self):
        """Emergency stop: sets a manual halt (no new entries). Sends nothing to the broker.
        Needs the panel's header, a same-origin request, and the word STOP typed by a person."""
        if self.headers.get("X-Bot-Panel") != "1":
            return self._json(403, {"ok": False, "message": "Use the bot panel to send this."})
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host", ""):
            return self._json(403, {"ok": False, "message": "Cross-site request refused."})
        length = int(self.headers.get("Content-Length", "0") or 0)
        try:
            body = json.loads(self.rfile.read(min(length, 2048)) or b"{}")
        except ValueError:
            body = {}
        if body.get("confirm") != "STOP":
            return self._json(400, {"ok": False, "message": "Type STOP to confirm."})
        from bot import control as bot_control, state as bot_state, store as bot_store
        if not BOT_DB.exists():
            return self._json(409, {"ok": False, "message": "The bot has no database yet."})
        st = bot_store.Store(BOT_DB)
        try:
            ok, msg = bot_control.dashboard_stop(st, bot_state.StateManager(st),
                                                 datetime.datetime.now(datetime.timezone.utc))
        finally:
            st.close()
        if ok:
            try:
                notify.send("[BOT] " + msg)      # tell Telegram too, if it is set up
            except Exception:
                pass
        return self._json(200 if ok else 409, {"ok": ok, "message": msg})

    def _redirect(self, location, cookie=None):
        self.send_response(302)
        self.send_header("Location", location)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _login_page(self, message="", nxt=""):
        html = LOGIN_HTML.replace("{{message}}", esc_html(message)).replace("{{next}}", esc_html(nxt))
        self._send(200, html, "text/html; charset=utf-8")

    def _handle_login(self):
        """POST /login: check the password, rate-limit failures, set a signed session cookie."""
        if not PASSWORD:
            return self._redirect("/")
        if _too_many_failures():
            return self._login_page("Too many attempts. Wait a few minutes and try again.")
        length = int(self.headers.get("Content-Length", "0") or 0)
        form = parse_qs(self.rfile.read(min(length, 4096)).decode("utf-8", "replace"))
        given = (form.get("password") or [""])[0]
        if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
            _record_failure()
            return self._login_page("Wrong password.")
        cookie = f"{SESSION_COOKIE}={_new_session()}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_SECONDS}"
        self._redirect("/bot" if (form.get("next") or [""])[0] == "bot" else "/", cookie)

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
        if parsed.path == "/login":
            if not PASSWORD:
                return self._redirect("/")
            nxt = (parse_qs(parsed.query).get("next") or [""])[0]
            return self._login_page(nxt=nxt)
        if parsed.path == "/logout":
            return self._redirect("/login", f"{SESSION_COOKIE}=; Path=/; Max-Age=0")
        if not self._allowed():
            if parsed.path.startswith("/api/"):
                return self._json(401, {"error": "log in first", "login": "/login"})
            return self._redirect("/login?next=" + ("bot" if parsed.path.startswith("/bot") else ""))
        path = parsed.path
        if path in ("/", "/index.html"):
            return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        if path == "/bot":
            return self._send(200, BOT_PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/bot/overview":
            return self._json(200, bot_overview())
        if path == "/api/bot/trade":
            cid = (parse_qs(parsed.query).get("id") or [""])[0]
            if not cid.isdigit():
                return self._json(400, {"error": "id must be a number"})
            story = bot_web.trade_story(BOT_DB, cid)
            return self._json(200, story) if story else self._json(404, {"error": "not found"})
        if path == "/api/bot/live":
            return self._json(200, bot_live())
        if path == "/api/bot/research":
            return self._json(200, _cached(("research",), 30,
                                           lambda: bot_web.research_view(BOT_STATE, BOT_HISTORY)))
        if path == "/api/bot/signals":
            return self._json(200, _cached(("signals",), 15,
                                           lambda: bot_web.signals_view(BOT_STATE / "signals.json")))
        if path == "/api/bot/ratios":
            try:
                return self._json(200, ratios_from_query(parse_qs(parsed.query)))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        if path == "/api/bot/admin":
            return self._json(200, bot_admin())
        if path == "/api/bot/broker":
            return self._json(200, bot_broker())
        if path == "/api/bot/audit":
            q = parse_qs(parsed.query)
            page = (q.get("page") or ["1"])[0]
            return self._json(200, bot_web.audit(BOT_DB, (q.get("q") or [""])[0][:100],
                                                 int(page) if page.isdigit() else 1))
        if path in ("/api/bot/trades.csv", "/api/bot/events.csv"):
            if path.endswith("trades.csv"):
                body, name = bot_web.trades_csv(BOT_DB).encode(), "bot-trades.csv"
            else:
                q = parse_qs(parsed.query)
                day = lambda k: next((v for v in q.get(k, []) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)), None)  # noqa: E731
                body, name = bot_web.events_csv(BOT_DB, day("from"), day("to")).encode(), "bot-events.csv"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/state":
            return self._json(200, state())
        if path == "/api/skills":
            return self._json(200, skill_guide())
        if path == "/api/schedule":
            return self._json(200, SCHED | {"telegram": notify.configured()})
        if path == "/api/job":
            job = job_status((parse_qs(parsed.query).get("id") or [""])[0])
            return self._json(200, job) if job else self._json(404, {"error": "no such run"})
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
        if urlparse(self.path).path == "/login":
            return self._handle_login()
        if not self._allowed():
            if self.path.startswith("/api/"):
                return self._json(401, {"error": "log in first", "login": "/login"})
            return self._redirect("/login")
        path = urlparse(self.path).path
        if path == "/api/bot/stop":
            return self._bot_stop()
        if path == "/api/briefing":
            try:
                return self._json(200, make_briefing(force=True))
            except RuntimeError as e:
                return self._json(503, {"error": str(e)})
            except subprocess.TimeoutExpired:
                return self._json(504, {"error": "news check timed out"})
        if path == "/api/setup/rules":
            ok, msg = init_rules()
            return self._json(200 if ok else 409, {"ok": ok, "message": msg})
        m = re.fullmatch(r"/api/run/([a-z_]+)", path)
        if not m:
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            params = json.loads(self.rfile.read(min(length, 4096)) or b"{}")
        except ValueError:
            return self._json(400, {"error": "body must be JSON"})
        if not isinstance(params, dict):
            return self._json(400, {"error": "body must be a JSON object"})
        try:
            job, started = start_job(m.group(1), params)
        except KeyError:
            return self._json(404, {"error": "unknown tool"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        self._json(202 if started else 200, job | {"already_running": not started})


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
