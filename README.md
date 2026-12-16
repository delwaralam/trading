# Trading toolkit

**A safety-first day-trading toolkit you run yourself: a web dashboard, a paper-trading stock bot, and crypto and gold signals, in plain Python with zero dependencies.**

[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)](#3-install)
[![Tests: 489](https://img.shields.io/badge/tests-489%20passing-brightgreen)](#33-check-it-works)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Paper first](https://img.shields.io/badge/trading-paper%20first-orange)](#1-safety-rules)

> Educational only, not financial advice. Most day traders lose money. Paper trade first.

If this project is useful to you, **please give it a ⭐ star**. It helps other people find it.

---

## Why this exists

Most trading bots on GitHub are a strategy and a "buy" button. This one is built the other way
around: **the risk rules come first, and nothing can trade unless they say yes.**

- 🛡️ **Safety you can't switch off by accident.** Every order passes a risk check, a kill switch
  stops new trades, a human must approve each order in the first stage, and live trading stays
  locked until the paper results pass written gates.
- 📦 **Zero dependencies.** Python's standard library only. No `pip install`, nothing to break.
- 🧪 **Tested.** 489 automated tests, including failure drills (crash mid-order, broker rejects, position mismatch, stale data, corrupted backup).
- 📊 **Honest numbers.** Walk-forward tests, Monte Carlo, robustness grids and a drift check
  that compares live behaviour with the backtest, so you see the losing streaks too.
- 📱 **Telegram built in.** Alerts, a daily plan, and commands like `/status`, `/approve`, `/stop`.

## What's inside

| Part | What it does | Places orders? |
|---|---|---|
| **Dashboard and Tools page** (`dashboard/`) | Password-protected web page that runs 11 trading tools (scanner, news, entry, exit, sizing, risk, alerts, time machine), a daily plan, and Telegram updates | No |
| **Stock bot** (`bot/`) | Opening-range day-trading bot for US stocks on Alpaca: risk engine, halts, reconciliation, Telegram control, and a 12-tab admin panel | Paper only, until the stage gates pass and you switch live on by hand |
| **Crypto and gold signals** (`python3 -m bot signals`) | Daily breakout rule for Bitcoin, Ether, Solana and gold: Telegram alerts, forward-test journal, drift check | No, signals only |

## Screenshots

The admin panel, with sample trades from a demo database (not real results):

![Bot panel overview: P&L, limits, equity curve, open positions and orders waiting for approval](docs/images/bot-overview.png)

<table>
<tr>
<td width="50%"><b>Crypto & gold signals</b>: trend, breakout level, forward test against the backtest, and the gate to paper trading (real market data, 2021 to 2026 replay)<br><br><img src="docs/images/crypto-gold.png" alt="Crypto and gold tab"></td>
<td width="50%"><b>Analytics</b>: equity curve, drawdown and daily P&L (sample trades)<br><br><img src="docs/images/analytics.png" alt="Analytics tab"></td>
</tr>
<tr>
<td colspan="2"><b>Tools page</b>: plan a trade step by step with the 11 skill tools. Read-only for orders.<br><br><img src="docs/images/tools-page.png" alt="Tools page"></td>
</tr>
</table>

## Results at a glance

The crypto and gold daily rule, replayed day by day on real data from January 2021 to
December 2026, exactly as the live job would have run:

| Signals | Win rate | Average per trade | Total | Worst drawdown | Longest losing streak |
|---|---|---|---|---|---|
| 105 | 41.9% | +0.93R | +97.4R | 8.7R | 7 |

R = the amount risked on one trade. After fees and slippage. Most of the profit comes from a
few large winners, and there are months with no signal at all. Past results do not promise
future results. Full research, including what did **not** work (1-minute to 4-hour bars), is
in [CRYPTO_GOLD_PLAN.md](CRYPTO_GOLD_PLAN.md).

## Quick start

```bash
git clone https://github.com/delwaralam/trading.git
cd trading
python3 -m unittest discover -s bot/tests -p "test_*.py"   # 489 tests, no keys needed
python3 dashboard/server.py                                  # open http://127.0.0.1:8765
python3 -m bot signals                                       # one crypto and gold check
```

Full setup, including keys, Telegram and running on a server, is below.

---

## Contents

1. [Safety rules](#1-safety-rules)
2. [What you need](#2-what-you-need)
3. [Install](#3-install)
4. [Keys and settings](#4-keys-and-settings)
5. [Telegram setup](#5-telegram-setup)
6. [Run the dashboard](#6-run-the-dashboard)
7. [Crypto and gold signals](#7-crypto-and-gold-signals)
8. [Stock bot (paper)](#8-stock-bot-paper)
9. [Run it on a server](#9-run-it-on-a-server)
10. [Command list](#10-command-list)
11. [Project layout](#11-project-layout)
12. [Updating](#12-updating)
13. [Troubleshooting](#13-troubleshooting)
14. [More documents](#14-more-documents)
15. [Credits, contributing and license](#15-credits-contributing-and-license)

---

## 1. Safety rules

These hold everywhere in the code. Don't change them.

- **Keys live in environment variables only.** Never in a file in this repository, never in
  chat. `bot/config.json`, `.env` files, databases, logs and `bot/state/` are git-ignored, and
  a pre-commit check blocks secrets (step 3.4).
- **Paper first.** The stock bot starts in `"mode": "paper"`. Live trading needs the stage
  gates in `BOT_PLAN_DETAILED.md` section 14 to pass, and `live_confirmed` set by you, by hand.
- **Every order passes the risk check** in `bot/risk.py`. There is no path around it.
- **The dashboard cannot place, approve or cancel orders, or clear halts.** Its only control
  is the emergency stop, which halts new entries.
- **Only a person clears a manual halt.** Telegram `/start` clears only kill-switch halts.
- **The crypto and gold job sends signals, never orders.**

## 2. What you need

| Need | For | Cost |
|---|---|---|
| Python 3.9 or newer | everything | free |
| Git, and access to this private repository | install | free |
| The 11 `trader-*` skills (in `skills/`) | the Tools page, and Claude Code | free (see 3.5) |
| A Telegram bot and your chat ID | alerts and bot commands | free |
| An Alpaca paper account with API keys | the stock bot, the Execution tab | free |
| An Anthropic API key | the daily plan on the dashboard | pay per use |
| A small Linux server | running all day without your computer | about $5 to $10 a month |

You only need Python and Git to start. Everything else is added when you use that part.

## 3. Install

### 3.1 Python

```bash
python3 --version
```

It must say 3.9 or newer. On a Mac without Python, install Apple's command line tools:

```bash
xcode-select --install
```

On Ubuntu or Debian: `sudo apt install python3 git`.

### 3.2 Get the code

With the GitHub CLI:

```bash
gh repo clone delwaralam/trading
```

Or with Git:

```bash
git clone https://github.com/delwaralam/trading.git
```

Then go into the folder. Every command below runs from here:

```bash
cd trading
```

### 3.3 Check it works

```bash
python3 -m unittest discover -s bot/tests -p "test_*.py"
```

It should end with `OK` (489 tests, about 15 seconds). No network or keys needed.

### 3.4 Turn on the secret check (once per clone)

Git hooks are not copied by `git clone`. This one stops a commit that contains a key:

```bash
printf '#!/bin/sh\ncd "$(git rev-parse --show-toplevel)" && python3 scripts/check_secrets.py --staged\n' > .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
```

### 3.5 Install the skills (for the Tools page)

The Tools page runs the tools inside the 11 skills: `trader-alerts`, `trader-analyst`,
`trader-broker`, `trader-budget`, `trader-entry`, `trader-exit`, `trader-news`,
`trader-pelosi`, `trader-risk`, `trader-scanner`, `trader-timemachine`.

They are in the `skills/` folder of this repository. Copy them to where Claude Code and the
dashboard look for skills:

```bash
mkdir -p ~/.claude/skills && cp -R skills/trader-* ~/.claude/skills/
```

This also makes them available in Claude Code as `/trader-scanner`, `/trader-risk` and so on.
It replaces any older copies of these 11 folders, so copy back any changes you made there first.

To use them straight from this folder instead, without copying, set:

```bash
export TRADER_SKILLS="$PWD/skills"
```

The stock bot and the crypto and gold signals do not need the skills.

## 4. Keys and settings

Set these in your shell (for example in `~/.zshrc` on a Mac, then open a new terminal) or in
a server environment file. Set only the ones for the parts you use.

```bash
export TELEGRAM_BOT_TOKEN="your-bot-token"
export TELEGRAM_CHAT_ID="your-chat-id"
export ALPACA_KEY_ID="your-paper-key-id"
export ALPACA_SECRET_KEY="your-paper-secret"
export ANTHROPIC_API_KEY="your-anthropic-key"
export DASHBOARD_PASSWORD="a-long-password-you-choose"
```

| Variable | Used by | Needed? |
|---|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | alerts, bot commands, signal alerts | for Telegram |
| `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY` | stock bot, history download, Execution tab | for the stock bot |
| `ANTHROPIC_API_KEY` | the dashboard's daily plan | for the daily plan |
| `DASHBOARD_PASSWORD` | dashboard login | yes, on any server; without it the page is open to this computer only |
| `TRADER_PORT` | dashboard port | no, default `8765` |
| `TRADER_HOST` | dashboard address | no, default `127.0.0.1` (this computer only) |
| `TRADER_SKILLS` | where the skills are | no, default `~/.claude/skills` |
| `TRADER_PROJECT` | where the Tools page keeps `trader/` files | no, default this folder |
| `TRADER_BRIEF_TIME` | daily plan time, New York | no, default `08:30` |
| `TRADER_MODEL` | model for the daily plan | no, default `claude-sonnet-5-5` |
| `TRADER_BOT_CONFIG`, `TRADER_BOT_DB`, `TRADER_BOT_STATE`, `TRADER_BOT_HISTORY`, `TRADER_BOT_BACKUPS` | where the panel reads bot files | no, defaults inside `bot/` |

The dashboard refuses to start on a public address (`TRADER_HOST=0.0.0.0`) without
`DASHBOARD_PASSWORD`.

## 5. Telegram setup

1. In Telegram, message **@BotFather**, send `/newbot`, and follow the steps. Copy the token.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in your browser, with your token in
   place of `<TOKEN>`. The number under `"chat"` → `"id"` is your chat ID.
4. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (section 4), then restart whatever is
   running so it picks them up.

## 6. Run the dashboard

```bash
python3 dashboard/server.py
```

Open http://127.0.0.1:8765 and log in with your `DASHBOARD_PASSWORD`.

- **`/`, the Tools page:** runs the skill tools in trade order (find, plan, size and check,
  watch). The first time, press **Set up rules**. It copies the example rules to
  `trader/config.json`; edit that file for your budget and limits.
- **`/bot`, the admin panel:** 12 tabs. Overview, Live market, Trades, Analytics, Decisions,
  Execution and broker, Stage & health, Days and halts, Event log, Crypto & gold, Research,
  System. It reads only. The one button that changes anything is Emergency stop.
- **`/health`:** no login, returns `ok` or the problems. For uptime checks.

Stop it with `Ctrl+C`. Restarting logs everyone out.

## 7. Crypto and gold signals

The rule (daily bars): buy when a daily close is above the 20-day high and above the
200-day average. Stop at 2 × ATR(14). Target at 5R. Exit early after a daily close below
the 20-day low. Tested from 2016 to 2026 on BTC, ETH, SOL and gold futures; the
results and limits are in `CRYPTO_GOLD_PLAN.md`.

### 7.1 Settings (optional)

Without a settings file, the job uses the defaults below. To change the markets or your
risk per trade:

```bash
cp bot/signals.example.json bot/signals.json
```

Then edit `bot/signals.json`. Main fields: `symbols` (default `BTC-USD`, `ETH-USD`,
`SOL-USD`, `GC=F`) and `risk_usd`, the dollars you would risk per trade (default 100).
Alerts use it to size the position.

### 7.2 One check now

```bash
python3 -m bot signals
```

It prints one line per market and writes the journal to `bot/state/signals.json`. The first
run starts from today. Nothing is filled in from the past, so the journal is a true
forward test.

### 7.3 Keep it running (checks at 3 minutes past every hour)

On your computer, in the background:

```bash
mkdir -p bot/logs && (nohup python3 -u -m bot signals --loop >> bot/logs/signals.log 2>&1 & echo $! > bot/logs/signals.pid)
```

See what it is doing:

```bash
tail -20 bot/logs/signals.log
```

Stop it:

```bash
kill $(cat bot/logs/signals.pid)
```

It stops when the computer restarts; run the start command again after a restart. If the
computer sleeps, checks are late, and the journal marks signals found late. On a Linux
server, use the service file instead: `bot/deploy/trader-signals.service`.

### 7.4 Read the results

- **Telegram:** one message per new signal (entry, stop, target, size for your risk) and one
  when it closes.
- **The "Crypto & gold" tab** at `/bot`: each market's trend and breakout level, the open
  signal, the journal, the backtest, the drift check (journal against backtest) and the gate
  to paper trading.

Expect about 18 signals a year across the four markets, about 42% winners, with most of the
profit from a few big winners. There can be months with no signal at all.

### 7.5 Backtest and calculator

```bash
python3 -m bot trend
python3 -m bot ratios --win-rate 42 --rr 3.5 --trades-per-day 0.048 --days 365 --stop-pct 8
```

`trend` downloads 10 years of daily bars and backtests the rule (`--preset hourly` for the
older hourly rule). `ratios` shows what a win rate and reward-to-risk mean in money.

## 8. Stock bot (paper)

### 8.1 Config

```bash
cp bot/config.example.json bot/config.json
python3 -m bot config-check --path bot/config.json
```

Edit `bot/config.json` (it is git-ignored): budget, risk per trade, watchlist, limits.
Leave `"mode": "paper"`.

### 8.2 Try it with no keys

Replay a recorded day (Tesla, 19 October 2026) through the strategy and risk engine:

```bash
python3 -m bot replay bot/fixtures/TSLA-2026-10-19-5m.json TSLA 2026-10-19
```

### 8.3 Health and status

```bash
python3 -m bot health
python3 -m bot status
```

`health` exits 1 and lists the problems if anything is missing.

### 8.4 Research before paper trading (needs Alpaca keys)

```bash
python3 -m bot history  --config bot/config.json --from 2025-12-01
python3 -m bot research --config bot/config.json --from 2025-12-01 --grid
```

Read the Research tab at `/bot`. Trust the result only if the gate passes, most quarters
make money, and the robustness grid reads "plateau".

### 8.5 Run it (paper)

```bash
python3 -m bot run --config bot/config.json
```

It follows the New York market clock: "Bot ready" at 08:30, entries after the opening range,
everything closed before 16:00. In stage 1, every order waits for `/approve N` in Telegram.

Telegram commands: `/status`, `/today`, `/pending`, `/approve N`, `/reject N`, `/stop`,
`/start`, `/flatten`, `/help`.

Daily routine, halts, drills, backups and the emergency steps are in `BOT_RUNBOOK.md`.

## 9. Run it on a server

For running all day without your computer:

- **Stock bot and watchdog:** `BOT_DEPLOY.md` (systemd services in `bot/deploy/`).
- **Dashboard with HTTPS:** `dashboard/DEPLOY.md` (systemd and Caddy).
- **Crypto and gold signals:** `bot/deploy/trader-signals.service`, set up like the bot service.

Keep keys in a root-owned environment file (`chmod 640`), never in the project folder.

## 10. Command list

Every command is `python3 -m bot <command>`; add `--help` to see its options.

| Command | What it does |
|---|---|
| `config-check` | validate a config file |
| `health` | check database, config and halts; exit 1 on problems |
| `status` | today's bot status from the database |
| `replay` | replay one recorded day (no broker) |
| `run` | run the stock bot on the real clock (paper unless the config says live) |
| `watch` | check the bot's heartbeat from outside; alerts Telegram |
| `flatten` | close every open position at market (needs `--yes`) |
| `backup` / `restore` | back up the bot database / restore a verified backup |
| `history` | download 5-minute history from Alpaca |
| `research` | portfolio backtest and robustness report |
| `trend` | crypto and gold rule: backtest and what it says now |
| `signals` | crypto and gold signal job: journal and Telegram alerts (no orders) |
| `ratios` | win rate, reward-to-risk and costs: what a daily target really needs |

## 11. Project layout

```
bot/                 stock bot, signal job and the panel's data (python3 -m bot)
  config.example.json   stock bot settings template (copy to config.json)
  signals.example.json  crypto and gold settings template (copy to signals.json)
  deploy/               systemd service files for a Linux server
  fixtures/             a recorded day for replay and tests
  migrations/           database schema
  tests/                the test suite
dashboard/           web server, Tools page (index.html), admin panel (bot.html)
skills/              the 11 trader-* skills by Jake Schincariol, MIT (see 3.5)
scripts/             check_secrets.py (pre-commit secret check)
docs/images/          README screenshots
*.md                 plans, runbook and deployment guides
```

Created when you run things, and git-ignored: `bot/config.json`, `bot/state/`,
`bot/logs/`, `bot/data/`, `bot/backups/`, `trader/`, `*.db`. `bot/signals.json` is not
ignored because it holds no secrets.

## 12. Updating

```bash
git pull
python3 -m unittest discover -s bot/tests -p "test_*.py"
```

Then restart whatever is running: the dashboard, the bot, and the signal job (stop and
start it as in 7.3). If `skills/` changed, copy them again (3.5). Your settings, journal and database are not touched by `git pull`.

## 13. Troubleshooting

| You see | Do this |
|---|---|
| `Telegram is not set up` | set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, open a new terminal, restart the job |
| A market card shows **error** | that market's data failed this run; the others still ran. It clears at the next good run |
| **backtest_error** | only the 10-year download failed; alerts still work, yesterday's backtest is kept |
| **stale data** warning | Yahoo sent older bars; the run skipped that market so nothing is repeated |
| "recorded on 1h bars" | you changed `interval`; move `bot/state/signals.json` away and start a new journal |
| The Tools page says a skill is missing | copy the skills (3.5) or set `TRADER_SKILLS` |
| The dashboard won't start on `0.0.0.0` | set `DASHBOARD_PASSWORD` |
| Login locked | five wrong passwords lock it for 5 minutes |
| `health` exits 1 | read the listed problems; a halt needs a person to clear it |

## 14. More documents

| File | What it covers |
|---|---|
| `BOT_RUNBOOK.md` | what is built, known gaps, daily routine, halts, drills, backups, emergencies |
| `BOT_PLAN_DETAILED.md` | the stock bot's full design and the stage gates |
| `BOT_DEPLOY.md` | stock bot on a Linux server |
| `dashboard/DEPLOY.md` | dashboard on a server with HTTPS |
| `CRYPTO_GOLD_PLAN.md` | crypto and gold research, the numbers, the stages and your open decisions |
| `BOT_PLAN.md`, `BOT_DEV_PLAN.md` | earlier plan and build tasks |

## 15. Credits, contributing and license

**Credits.** The 11 skills in `skills/` are an unchanged copy of
[The Day Trader skill](https://github.com/Jakeschincariol/day-trader-skill) by
Jake Schincariol, used under the MIT License (notice in `skills/LICENSE`). The dashboard,
stock bot, signal job, research and tests are original to this project.

**Contributing.** Issues and pull requests are welcome. Before you open a pull request:

- run the full test suite and make sure it ends with `OK`;
- keep the safety rules in section 1 intact: no order path around `bot/risk.py`, nothing
  that lets the dashboard trade, paper by default;
- standard library only, no new dependencies;
- never commit keys, account numbers or personal data. The secret check (3.4) helps.

**Found a security problem?** Please open an issue without the details, or contact the
owner through GitHub, rather than posting a working exploit in public.

**License.** [MIT](LICENSE) © 2026 Delwar Alam.

---

Educational only, not financial advice. The author is not a licensed advisor. Past and
tested results do not promise future results. Use at your own risk.

If this saved you time, **a ⭐ star is the best thanks.**
