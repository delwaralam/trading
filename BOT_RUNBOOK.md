# Trading bot runbook

Read this before you run the bot. It covers what exists, how to use it, and what does not exist yet.

**The bot is paper-only by default.** `mode` must stay `paper` until the stage gates in
`BOT_PLAN_DETAILED.md` section 14 pass and you set `live_confirmed` by hand.

## 1. Status: what is built

| Area | Module | State |
|---|---|---|
| Config and validation | `bot/config.py` | Built, tested |
| Database and migrations | `bot/store.py`, `bot/migrations/` | Built, tested (schema version 3) |
| Audit log with redaction | `bot/logs.py` | Built, tested. `bot run` writes every event to the database and to `bot/logs/YYYY-MM-DD.jsonl`; files older than 90 days are pruned at 16:10 |
| Market calendar (NYSE, DST) | `bot/market_calendar.py` | Built, tested |
| Market data (5-minute bars) | `bot/data.py` | Built, tested on a recorded day |
| Opening range, trigger, exit plan | `bot/strategy.py` | Built, tested on a recorded day |
| Position sizing | `bot/sizing.py` | Built, tested |
| Pre-trade risk checks | `bot/risk.py` | Built, tested |
| Candidate states and halts | `bot/state.py` | Built, tested |
| Alpaca adapter | `bot/broker.py` | Built, tested with a fake transport only. GETs retry on network errors; order POSTs never retry (lookup by client id instead); clock, open orders, IEX quote |
| Order flow | `bot/orders.py` | Built, tested with a fake broker |
| Reconciliation | `bot/reconcile.py`, `bot/live.py` | Built, tested: at 08:30 and every 5 minutes; also flags open bot orders at the broker that the bot does not track |
| Exit simulation | `bot/exits.py` | Built, tested |
| Day replay | `bot/runner.py` | Built, tested on a recorded day |
| Telegram messages | `bot/notify.py` | Built, tested with a fake sender |
| Live loop | `bot/live.py` | Built, tested with a fake clock and broker |
| Telegram polling | `bot/poll.py` | Built, tested with fake updates |
| Heartbeat watchdog | `bot/watch.py` | Built, tested |
| Server service files | `bot/deploy/`, `BOT_DEPLOY.md` | Written, not run on a server |
| Telegram commands | `bot/control.py` | Built, tested: /status /stop /start /flatten /today /pending /approve N /reject N /help |
| Backup and restore | `bot/backup.py` | Built, tested |
| Health check | `bot/health.py` | Built, tested; `/health` on the dashboard |
| Backtest and gate | `bot/backtest.py`, `bot/validate.py` | Built, tested on synthetic data |
| Skip rules (plan section 5) | `bot/screen.py` | Built, tested: price and volume floor, earnings dates, SPY first-15-minute move, spread at the trigger |
| Candidate list at 08:30 | `bot/candidates.py` | Built, tested: config watchlist, the trader-scanner daily scan, or both (`candidates_source`); listed common stock / ADR check from `trader/universe.txt` |
| Historical data | `bot/history.py` | Built, tested with a fake data API: Alpaca 5-minute bars (SIP, IEX fallback), cached in `bot/history/` |
| Research report | `bot/research.py` | Built, tested: portfolio backtest with shared limits, 70/30 gate, quarters, Monte Carlo, robustness grid, exit variants; Research tab in the panel |
| Live vs replay drift | `bot/drift.py` | Built, tested: after each close, today's bars replayed and compared with what live did; in the daily report and the panel |
| Strategy health and stages | `bot/monitor.py` | Built, tested: section 14 warnings in the daily report and the panel; stage 1-4 progress |
| Stage-1 order approval | `bot/live.py`, `bot/orders.py` | Built, tested: each passing signal waits for /approve in Telegram (2 minutes), the risk check runs again before sending |
| Dashboard admin panel | `bot/web.py`, `dashboard/bot.html` | Built, tested: login, live candles and open P&L, trades, analytics, decisions funnel, execution quality, broker reconciliation, validation gate, event log, system, emergency stop |

**Test count:** see the last test run (`python3 -m unittest discover -s bot/tests`).

## 2. Gaps: what is NOT done yet

These are the limits that remain. Read them before you rely on the bot.

1. **History is downloaded, not yet run on real data.** `python3 -m bot history` fetches
   12 months of 5-minute bars from Alpaca (free plan: full-market SIP bars older than 15
   minutes). It needs your Alpaca keys in the environment. Until you run it and then
   `python3 -m bot research`, the gate has only synthetic tests behind it.
2. **Data source: Yahoo, for now (decided).** The live loop uses Yahoo's unofficial 5-minute feed,
   which can lag. The bot treats late data as stale and blocks the entry, but Yahoo's
   reliability from a server has not been measured.
3. **Alpaca responses are not verified against the live API.** The adapter follows Alpaca's
   documented shapes (bracket legs, client order ids). The tests use a fake broker, so the
   first paper session is the real test. Watch the first day closely.
4. **Commission is 0 by default** (`commission_per_share_usd`). Set your broker's real rate
   before any backtest is read as a result.
5. **Restart behaviour:** a restart re-sends the "bot ready" message, and a job already done
   before the restart runs again that day (the in-memory job record is lost). Entries are not
   repeated, because candidates and orders are kept in the database.
6. **Server not set up.** `BOT_DEPLOY.md` has the steps, but they have not been run.
7. **Not tested against real Telegram.** The messages and commands are tested with fakes.
8. **Earnings dates are kept by hand.** `earnings_dates` in the config is the only source. No
   free, reliable earnings calendar was found that a script may call, so the bot does not
   guess. A ticker with no date on file is traded, and the 08:30 message says "no earnings
   date on file". Add each company's next report date from its investor-relations page.
9. **No news-halt check.** Plan section 5 skips a ticker with a news halt. There is no news
   source in the bot yet. Trading halts by the exchange still stop fills at the broker.
10. **Spread check uses the IEX quote** (Alpaca's free feed). IEX alone can show a wider spread
   than the whole market, which can block a good trade. It never lets a wide spread through.
   Set `check_spread` to false if it blocks too often, and say so in your notes.
11. **Budget, not account size.** The bot sizes from `budget` even when the Alpaca account
   holds more (paper accounts start at $100,000). Cash used by a trade is not reused the
   same day, so a cash account never buys with unsettled money.
12. **The day-trading ($25,000 PDT) rule** was retired by FINRA, effective June 4, 2026, and
   Alpaca has removed its PDT checks, so the bot has no PDT guard. If your broker still
   applies it during their phase-in, three trades a day can hit it.

## 3. Setup (you do these steps)

1. Create the Alpaca paper account and API keys. Keep them out of files and chat.
2. Put the keys in your shell or a server environment file, never in the repository:
   `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
3. Copy the template: `cp bot/config.example.json bot/config.json`, then edit it.
   `bot/config.json` is git-ignored.
4. Check the config: `python3 -m bot config-check --path bot/config.json`.
5. Check the health: `python3 -m bot health`. The database is created on first run.

## 4. Daily routine (when the live loop exists)

- Before 09:30 ET: `python3 -m bot health` should exit 0. If it exits 1, read the problems first.
- 08:30 ET: read the "Bot ready" message: the stage, tickers skipped and why, and any early close.
- During the day: `/status` in Telegram. Read the halts line before you do anything else.
- Stage 1: each signal sends "APPROVE?" with the order. Reply `/approve N` or `/reject N`
  within 2 minutes. No reply means nothing is sent. `/pending` lists what is waiting.
- Early-close days (13:00): entries stop at 12:30 and positions are flattened at 12:55.
- After 16:00 ET: `/today` in Telegram for the decision log, and the daily report.
- Each week: `python3 -m bot backup`, and check that `verify` passes on the newest backup.

## 4b. Research: run before paper trading, and again each month

```
python3 -m bot history  --config bot/config.json --from 2025-12-01
python3 -m bot research --config bot/config.json --from 2025-12-01 --grid
```

Read the Research tab in the panel. Trust the result only if: the gate passes, most
quarters make money, the Monte Carlo chance of a 10% drawdown is low, and the robustness
grid reads "plateau". Never take new settings from the grid: that is fitting to the past.

Each evening the daily report has a DRIFT CHECK line. "Unexplained" rows mean live did
something the replay would not have: look at them before the next session.

## 4c. Crypto and gold signals (signals only, no orders)

```
python3 -m bot signals --loop          # checks at 3 minutes past each hour (daily bars by default)
python3 -m bot signals                 # one check now
python3 -m bot ratios --win-rate 42 --rr 3.5 --trades-per-day 0.048 --days 365 --stop-pct 8
python3 -m bot trend                   # daily rule, 10 years, BTC ETH SOL gold
python3 -m bot trend --preset hourly   # the first rule, 2 years of hourly bars
```

Changing "interval" in bot/signals.json needs a new journal: the job refuses to mix daily and
hourly signals in one file. Move bot/state/signals.json away first.

Settings: copy `bot/signals.example.json` to `bot/signals.json`. Results: the "Crypto & gold"
tab in the bot panel. Nothing here talks to a broker. The plan and the gate to paper trading
are in CRYPTO_GOLD_PLAN.md. If the tab says the job last ran more than 2 hours ago, start it
again; signals found late are marked "late" in the journal.

What the tab's market cards can show:
- **error**: that market's data could not be read this run (download failed or the data was
  broken). The other markets still ran. It clears by itself at the next good run.
- **backtest_error**: only the 10-year backtest download failed. Alerts and the journal
  still ran; yesterday's backtest is kept.
- **warning "stale data"**: Yahoo answered with bars older than ones already seen. The run
  skipped that market so no signal is repeated.
- **"not enough for the N-bar average"**: the trend average needs more history than Yahoo
  gave. Lower trend_ema (most 400 on daily bars, 800 on hourly).

Settings the job refuses: a target under 1R, a 1-bar time exit, and a rule with no exit but
the stop (set target_r, exit_low or max_hold).

## 5. Halts: what each one means and who clears it

| Halt | Kind | Set by | Cleared by |
|---|---|---|---|
| Kill switch (`/stop`) | manual | you, in Telegram | `/start` in Telegram |
| Reconciliation mismatch | manual | the bot, after a mismatch | a person, after checking the broker and the database. `/start` does NOT clear it |
| Two losses in a row | auto | the bot | cleared automatically at the next trading day |
| Daily loss limit | auto | the bot | cleared automatically at the next trading day |
| Broker error on an order | auto | the bot | cleared automatically at the next trading day |
| Market data stale for 10 minutes | auto | the bot | cleared automatically at the next trading day |

Manual halts survive restarts and new days. Automatic halts are per session.

## 6. Failure drills (run by the test suite)

These are the drills the plan asks for. Each one is a unit test:

| Drill | Test |
|---|---|
| Crash between saving an order and sending it | `test_orders` (order left SENDING blocks reconciliation) |
| Broker rejects an order | `test_orders` (rejects, halts entries) |
| Broker positions differ from the bot | `test_orders` (quantity and unknown symbol mismatch) |
| Market data stale | `test_sizing_risk` (data_fresh block) |
| Kill switch set while an entry waits | `test_orders` and `test_notify_control` |
| `/start` clears a daily-loss halt | refused by design: `test_notify_control` |
| Backup corrupted | `test_backup` (tampered backup refused) |
| Restore over a live database | `test_backup` (refused without `--force`) |
| Database read by the dashboard | `test_web` (read-only, cannot write) |

## 7. Backup and restore

```bash
python3 -m bot backup                       # writes bot/backups/bot-YYYYMMDD-HHMMSS.db
python3 -m bot restore bot/backups/<file>.db --db bot/data/bot.db --force
```

`restore` checks the SHA-256 sidecar and the database integrity before it touches anything.
Restoring replaces the live database, so stop the bot first.

## 8. Emergency: flatten by hand

Use Telegram `/flatten` (sends a market close for every open position), then `/stop`, and check
the broker's own app. Do not rely on the bot alone for a position you need closed now.

## 9. Rules that do not change

- Only a person clears a manual halt.
- Keys live only in environment variables. The bot never prints or logs them.
- Every order passes `risk.check` before it reaches the broker. There is no bypass.
- The dashboard cannot place orders or clear halts. Its one control is the emergency stop,
  which only adds a manual halt (no new entries). Telegram /start clears it; nothing else does.
