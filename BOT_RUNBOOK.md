# Trading bot runbook

Read this before you run the bot. It covers what exists, how to use it, and what does not exist yet.

**The bot is paper-only by default.** `mode` must stay `paper` until the stage gates in
`BOT_PLAN_DETAILED.md` section 14 pass and you set `live_confirmed` by hand.

## 1. Status: what is built

| Area | Module | State |
|---|---|---|
| Config and validation | `bot/config.py` | Built, tested |
| Database and migrations | `bot/store.py`, `bot/migrations/` | Built, tested (schema version 3) |
| Audit log with redaction | `bot/logs.py` | Built, tested |
| Market calendar (NYSE, DST) | `bot/market_calendar.py` | Built, tested |
| Market data (5-minute bars) | `bot/data.py` | Built, tested on a recorded day |
| Opening range, trigger, exit plan | `bot/strategy.py` | Built, tested on a recorded day |
| Position sizing | `bot/sizing.py` | Built, tested |
| Pre-trade risk checks | `bot/risk.py` | Built, tested |
| Candidate states and halts | `bot/state.py` | Built, tested |
| Alpaca adapter | `bot/broker.py` | Built, tested with a fake transport only |
| Order flow | `bot/orders.py` | Built, tested with a fake broker |
| Reconciliation | `bot/reconcile.py` | Built, tested (function only, see gaps) |
| Exit simulation | `bot/exits.py` | Built, tested |
| Day replay | `bot/runner.py` | Built, tested on a recorded day |
| Telegram messages | `bot/notify.py` | Built, tested with a fake sender |
| Telegram commands | `bot/control.py` | Built, tested (handler only, see gaps) |
| Backup and restore | `bot/backup.py` | Built, tested |
| Health check | `bot/health.py` | Built, tested (command line only) |
| Backtest and gate | `bot/backtest.py`, `bot/validate.py` | Built, tested on synthetic data |
| Dashboard read-only views | `bot/web.py`, `dashboard/` | Built, tested; panel added |

**Test count:** 294 bot tests pass (`python3 -m unittest discover -s bot/tests`).

## 2. Gaps: what is NOT built yet

These are required by the spec and are not done. Do not treat the bot as live-ready.

1. **No live loop.** Nothing runs the day on its own clock: no 08:30 start, no 5-minute
   reconciliation timer, no 16:05 report. `runner.replay_day` replays a saved day only.
2. **No Telegram polling.** `control.Controller.handle()` works, but nothing receives
   messages from Telegram and passes them to it.
3. **Commissions are not modelled.** The backtest includes the slippage allowance only.
   The spec asks for commissions and 0.05% slippage per side.
4. **Only one recorded day exists** in `bot/fixtures/`. The spec needs at least 12 months.
   The validation gate therefore fails on trade count, and that is the correct result.
5. **No live market-data source is chosen.** Yahoo's chart feed is unofficial and can lag.
   The spec's open decision on paid data is still open.
6. **CLI gaps:** `run`, `status` and `flatten` are not written. `replay`, `health`,
   `backup`, `restore` and `config-check` exist.
7. **Backup schedule and pruning** (keep 30 days, run daily) are not set up.
8. **No HTTP `/health` endpoint and no missed-job Telegram alert** (T25).
9. **Server deployment** (T24) is not done. It needs a server and your decision on the provider.
10. **Failure drills on a server** (M7) are not run. The drills that exist are unit tests (section 5).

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
- During the day: `/status` in Telegram. Read the halts line before you do anything else.
- After 16:00 ET: `/today` in Telegram for the decision log, and the daily report.
- Each week: `python3 -m bot backup`, and check that `verify` passes on the newest backup.

## 5. Halts: what each one means and who clears it

| Halt | Kind | Set by | Cleared by |
|---|---|---|---|
| Kill switch (`/stop`) | manual | you, in Telegram | `/start` in Telegram |
| Reconciliation mismatch | manual | the bot, after a mismatch | a person, after checking the broker and the database. `/start` does NOT clear it |
| Two losses in a row | auto | the bot | cleared automatically at the next trading day |
| Daily loss limit | auto | the bot | cleared automatically at the next trading day |
| Broker error on an order | auto | the bot | cleared automatically at the next trading day |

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
- The dashboard cannot place orders or clear halts.
