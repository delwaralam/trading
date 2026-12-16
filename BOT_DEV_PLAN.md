# Trading bot: development plan (v2)

Companion to `BOT_PLAN.md` (summary) and `BOT_PLAN_DETAILED.md` (specification).
This version applies the chosen stack and adds the items v1 missed.

Not financial advice. No live trading until the stage gates in the detailed plan pass.

---

## 0. Chosen stack

| Layer | Choice | Why |
|---|---|---|
| Trading engine, skills, tests | Python 3.9+ (standard library first) | Existing 11 skills and 315 tests are Python; no rewrite |
| Data storage now | SQLite (one file in `bot/data/bot.db`) | Zero setup, transactional, enough for one user and one bot |
| Data storage later | MySQL, behind the same data layer | Switch only when you need multi-user access or a hosted database |
| Dashboard now | Existing plain HTML and JavaScript, served by `dashboard/server.py` | Already works; no framework needed for a read-only panel |
| Dashboard later (optional) | Next.js or Vue, reading the same API | Only if you want accounts, rich charts or history pages |
| Alerts | Telegram via `dashboard/notify.py` | Already built |
| Broker | Alpaca, paper first | Official SDKs exist; the adapter isolates the choice |

**Design rule:** all database access goes through `bot/store.py`. Nothing else
imports `sqlite3` or any SQL driver. That is what makes a later move to MySQL a
one-module change.

---

## 1. Ground rules

1. **Spec first.** If code and `BOT_PLAN_DETAILED.md` disagree, fix one of them in the same change.
2. **Small tasks.** One task, one pull request, reviewable in under an hour.
3. **Tests before wiring.** No module joins the runner until its tests pass.
4. **Paper only until Stage 3.** Live trading needs `mode: live` and `live_confirmed: true`, both set by hand.
5. **No secrets in the repo.** Keys come from environment variables. A pre-commit check blocks key-shaped strings.
6. **Reuse the skills.** Import their code. Copy only when an import is not clean, and say so in the pull request.
7. **Every order passes `risk.py`.** There is no code path that submits an order without a PASS.
8. **Record everything.** Every decision, order and fill is written to the database and the audit log.

---

## 2. Repository layout

```
Tradering_skill/
├── BOT_PLAN.md                    # summary plan
├── BOT_PLAN_DETAILED.md           # specification
├── BOT_DEV_PLAN.md                # this file
├── .gitignore
├── .pre-commit-config.yaml        # or a simple hook script; see T0
├── bot/
│   ├── __init__.py
│   ├── config.py                  # load and validate bot/config.json
│   ├── store.py                   # ONLY module that touches the database
│   ├── schema.sql                 # tables; versioned with migrations
│   ├── migrations/                # 001_init.sql, 002_..., applied in order
│   ├── data.py                    # 5-minute bars, freshness, source tag
│   ├── calendar.py                # NYSE hours, holidays, early closes
│   ├── strategy.py                # opening range, trigger, exit plan
│   ├── sizing.py                  # wraps trader-budget logic
│   ├── risk.py                    # the 11 checks, PASS or BLOCK
│   ├── broker.py                  # Alpaca adapter (paper and live)
│   ├── state.py                   # candidate states, daily counters, halts
│   ├── control.py                 # kill switch and Telegram commands
│   ├── reconcile.py               # match bot state with the broker
│   ├── runner.py                  # the daily timeline
│   ├── logs.py                    # JSON-line audit log
│   ├── backup.py                  # database backup and restore
│   └── cli.py                     # run, replay, status, flatten, check-config, backup
├── bot/tests/                     # unit, replay and integration tests
├── bot/fixtures/                  # recorded bars for known days
├── bot/config.example.json
├── bot/data/                      # runtime database (git-ignored)
├── bot/logs/                      # runtime logs (git-ignored)
├── bot/backups/                   # runtime backups (git-ignored)
└── dashboard/                     # existing; gains a Bot panel and history endpoints
```

**Dependencies:** standard library only. The one exception allowed, with a written reason in the
pull request, is a driver for MySQL when that move happens.

---

## 3. Database design

**Tables (version 1):**

| Table | Holds | Key fields |
|---|---|---|
| `schema_version` | applied migrations | version, applied_at |
| `sessions` | one row per trading day | day, mode, started_at, ended_at, status |
| `candidates` | one row per ticker per day | session_id, ticker, state, range_high, range_low, skip_reason |
| `signals` | each trigger | candidate_id, time, price, volume_ratio, result |
| `risk_checks` | each risk decision | signal_id, rule, result, reason, time |
| `orders` | each order submitted | id (broker), candidate_id, side, qty, limit, stop, target, status, submitted_at |
| `fills` | each fill | order_id, time, price, qty |
| `trades` | closed round trips | candidate_id, entry, exit, qty, pnl, r_multiple, exit_reason |
| `halts` | each halt, set or cleared | session_id, reason, set_at, cleared_at, cleared_by |
| `events` | the audit log, also written to JSONL | time, session_id, event, payload (JSON text, redacted) |
| `settings_history` | each config change | time, key, old_value, new_value, source |

**Rules:**
- Times stored in UTC as ISO-8601 text. Displayed in New York time.
- Money stored as integer cents, never floats.
- Foreign keys enabled. Each table has an index on the columns the dashboard filters by.
- `events` payloads are redacted before writing. A test fails if a key-shaped string appears.
- Migrations are forward-only SQL files. Each has a test that applies it to an empty database.

**Retention:** events and signals kept 365 days; trades and orders kept indefinitely
(needed for taxes and review).

---

## 4. Task list

Each task: what to build, dependencies, the acceptance check. Done means the check passes and the tests are merged.

### Phase A: foundation (week 1)

**T0. Git repository, ignore rules, secret check**
- Build: `git init`; `.gitignore` for `bot/data/`, `bot/logs/`, `bot/backups/`, `trader/`,
  `dashboard/briefings/`, `__pycache__/`, `*.env`, `*.db`. A pre-commit hook that blocks
  key-shaped strings (Alpaca keys, Anthropic keys, Telegram tokens) and `.env` files.
- Depends on: nothing.
- Done when: `git status` shows no runtime files; the hook rejects a test file containing a fake key.

**T1. Config loader**
- Build: `bot/config.py` reads `bot/config.json`, validates types and ranges, refuses bad values.
  Covers all settings in the spec (sections 6, 7A). Includes `mode` (`paper` or `live`) and
  `live_confirmed` (default false). Refuses `mode: live` without `live_confirmed: true`.
- Depends on: T0.
- Tests: missing keys, wrong types, negative limits, `min_reward_risk` below 2.5, live without confirmation.
- Done when: all tests pass; `config.example.json` loads.

**T2. Database layer and migrations**
- Build: `bot/store.py` opens SQLite with foreign keys on, runs `bot/migrations/*.sql` in
  order, records `schema_version`. Exposes typed functions per table (no raw SQL outside this module).
- Depends on: T1.
- Tests: applying migrations to an empty database; re-running is a no-op; a broken migration
  rolls back; foreign keys enforced; money stored as integer cents.
- Done when: the schema in section 3 exists and every table has a round-trip test.

**T3. Audit log**
- Build: `bot/logs.py` writes each event to the `events` table and to `bot/logs/YYYY-MM-DD.jsonl`.
  Redacts key-shaped strings before either write.
- Depends on: T2.
- Tests: each event type writes; a key is redacted in both places; a new day starts a new file.
- Done when: a sample run produces matching rows and lines.

**T4. State and halts**
- Build: `bot/state.py` holds candidate states (spec section 4) and daily counters. Halts are
  rows in `halts`. Only a person clears a manual halt.
- Depends on: T2, T3.
- Tests: illegal transitions raise; one trade per candidate per day; counters reset at the new
  day; a manual halt survives a restart; a crash mid-transition leaves the database consistent.
- Done when: every transition in the spec's state diagram has a test.

### Phase B: market logic (week 2)

**T5. Market calendar**
- Build: `bot/calendar.py`: NYSE hours, holidays, early closes, daylight saving. Reuse
  `trader-alerts` calendar by import if clean; otherwise copy the list with a source note.
- Depends on: T1.
- Tests: weekends, every listed holiday, early closes, both daylight saving changes.
- Done when: matches the `trader-alerts` fixtures.

**T6. Market data**
- Build: `bot/data.py` fetches 5-minute bars (reusing `trader-entry` fetch code), checks
  freshness (last bar under 2 minutes old during market hours), records the source on each bar.
- Depends on: T5.
- Tests: fixture parsing; stale bars flagged; missing bars reported, never filled; source recorded.
- Done when: the Tesla fixture day loads fully.

**T7. Opening range and trigger**
- Build: `bot/strategy.py`: opening range from the first three bars, width filter (skip above
  3% or below 0.2%), trigger (close at least 0.1% above the high, volume at least 1.2× the
  average of the first three bars), one entry per candidate per day.
- Depends on: T6.
- Tests: each rule has a passing and a failing case, including the exact 1.2× and 0.1% edges.
- Done when: decisions match the expected list for the fixture days.

**T8. Exit plan**
- Build: stop at the range midpoint rounded down to the cent; target at 3R, never below 2.5R;
  minimum stop distance 0.2% (widen or skip); time stop at 15:55 ET. Reuse `trader-exit` logic where it matches.
- Depends on: T7.
- Tests: stop below entry, target above entry, widening rule, skip when too tight.
- Done when: the Tesla fixture plan matches `trader-exit` output.

### Phase C: risk and sizing (week 3)

**T9. Sizing**
- Build: `bot/sizing.py` wraps `trader-budget`: whole shares, max loss per trade, 0.1% slippage
  allowance, cash buffer, position cap. Zero shares is a refusal, never a round-up.
- Depends on: T1, T8.
- Tests: each limit binds in turn; slippage allowance applied; zero-share refusal.
- Done when: matches `trader-budget` on the reference plan.

**T10. Risk checks**
- Build: `bot/risk.py` runs the 11 checks in spec section 7, in order, stopping at the first
  failure. Each result is written to `risk_checks`. Reuse `trader-risk` rules where they match.
- Depends on: T4, T9.
- Tests: one failing input per rule; one all-pass case; evaluation order as written.
- Done when: every rule has its own failing test.

**T11. Halts and loss limits**
- Build: halts for two losses in a row, daily loss limit, stale data, broker error, kill switch.
- Depends on: T4, T10.
- Tests: each trigger; a halt survives restart; a new day clears daily counters but not a manual halt.
- Done when: the halt tests pass after a simulated restart.

### Phase D: broker (weeks 4 to 5)

**T12. Broker adapter, read-only**
- Build: `bot/broker.py` with `account()`, `clock()`, `positions()`, `orders()` against the
  paper base URL. Keys from environment variables only. Refuses to start if the base URL
  does not match the configured mode.
- Depends on: T1.
- Tests: mocked responses for each method; mismatched base URL refuses to start; keys never logged.
- Done when: read-only calls succeed on the paper account.

**T13. Broker adapter, orders**
- Build: `submit_bracket`, `cancel`, `close_position`. Retry only on network errors before a
  response. On an unclear result, query `orders()` before anything else. Every order and fill
  is written to `orders` and `fills`.
- Depends on: T12, T2.
- Tests: submit success, rejection, timeout then order found, timeout then not found, cancel
  during a partial fill.
- Done when: all cases pass on mocks, and one tiny paper order round-trips.

**T14. Reconciliation**
- Build: `bot/reconcile.py` compares the database with broker positions and orders at startup
  and every 5 minutes. A mismatch sets a halt and sends an alert. It never submits an order.
- Depends on: T4, T13.
- Tests: matching state; unknown position; order the bot thinks is open but the broker filled;
  restart mid-trade.
- Done when: every mismatch halts and alerts; none submit an order.

### Phase E: runner and control (weeks 6 to 7)

**T15. Runner**
- Build: `bot/runner.py` follows the timeline in spec section 3: 08:30 checks, 09:30 stream,
  09:45 range, entry window, 15:30 cutoff, 15:55 flatten, 16:05 report. Writes a `sessions` row each day.
- Depends on: T5 to T14.
- Tests: a full replay day against recorded bars and a fake broker produces the expected event
  sequence; holidays skip the day; the same input gives the same log every run.
- Done when: the replay matches its expected log.

**T16. Notifications**
- Build: signals, orders, fills, stops, blocks, halts and the daily report sent through
  `dashboard/notify.py`. A failed send is logged and never stops trading.
- Depends on: T3, T15.
- Tests: each message type formats; a failed send is logged, not raised.
- Done when: a replay day sends the expected messages to a test chat.

**T17. Telegram commands and kill switch**
- Build: `bot/control.py`: `/status`, `/stop`, `/start`, `/flatten`, `/today`, `/help`. Only the
  configured chat id is accepted. `/stop` takes effect within one minute in every state.
- Depends on: T4, T11, T16.
- Tests: unknown chat ids ignored; each command's effect; `/stop` in every state; `/start` does
  not clear a loss halt.
- Done when: the failure drills in spec section 12 pass.

**T18. CLI**
- Build: `bot/cli.py`: `run`, `replay <date>`, `status`, `flatten`, `check-config`, `backup`.
- Depends on: T15, T17, T19.
- Tests: exit codes and output on fixture data.
- Done when: `replay` on a fixture day reproduces its log.

**T19. Backup and restore**
- Build: `bot/backup.py` copies the SQLite database to `bot/backups/` daily using SQLite's
  online backup API, keeps 30 days, and can restore to a named file. A restore is tested
  against a copy, never the live database.
- Depends on: T2.
- Tests: backup file opens and matches row counts; old backups pruned; restore to a test path works.
- Done when: a backup and restore round-trip is verified.

### Phase F: validation (weeks 8 to 9)

**T20. Backtest harness**
- Build: runs the strategy over at least 12 months of recorded 5-minute bars, with commissions
  and 0.05% slippage per side. Writes results to `trades` in a separate backtest database, so
  live data is never mixed in.
- Depends on: T15.
- Tests: a small hand-calculated dataset gives the expected metrics.
- Done when: every metric in spec section 14 is reported for a test period.

**T21. Out-of-sample report**
- Build: freeze the rules, run on a holdout period, and write a report that checks each item
  of the validation gate (spec section 7A). Pass or fail per item, with numbers.
- Depends on: T20.
- Done when: the report is produced and reviewed.

### Phase G: dashboard and operations (weeks 10 to 12)

**T22. Dashboard Bot panel**
- Build: a read-only Bot panel in `dashboard/index.html` showing mode, kill switch, positions,
  trades today, risk used, halts and the last 20 events. `dashboard/server.py` reads from the
  database through `bot/store.py`. No order buttons.
- Depends on: T4, T3.
- Tests: endpoint returns state without keys; page renders with no bot data.
- Done when: the panel shows a replay day correctly.

**T23. History view**
- Build: a page listing trades by day, with filters for ticker, outcome and date range, plus
  totals for win rate, average R and expectancy. Read-only. Uses the same store functions.
- Depends on: T22.
- Tests: filters return the expected rows on fixture data; totals match the backtest harness on the same trades.
- Done when: history matches the trades table for a test period.

**T24. Server deployment**
- Build: service file, restart behaviour, log rotation, daily backup schedule, and the steps
  added to `dashboard/DEPLOY.md`. Includes making the skills folder available on the server
  (the skills live in `~/.claude/skills/` and must be copied there).
- Depends on: T18, T19, T22.
- Done when: the bot restarts cleanly after a reboot, reconciliation passes, and a backup runs.

**T25. Uptime and health checks**
- Build: a `/health` endpoint (no secrets) and a Telegram alert when the bot misses its 08:30
  or hourly update, or when the database cannot be written.
- Depends on: T16, T24.
- Tests: missed-job detection; alert sent once per incident.
- Done when: stopping the service triggers an alert within 15 minutes.

**T26. Runbook**
- Build: `BOT_RUNBOOK.md`: start, stop, restart, flatten by hand, restore a backup, rotate a key,
  check reconciliation, and what to do after each halt type.
- Depends on: T17, T19, T24.
- Done when: someone other than the author can follow it to restore from backup.

---

## 5. Missing items added in v2

These were not in v1 and are now tasks or rules:

- Database layer, schema, migrations, and the rule that only `store.py` touches SQL (T2, section 3).
- Backup and restore (T19), plus a restore test against a copy.
- Retention policy and integer-cent money storage (section 3).
- History view and read-only dashboard endpoints (T22, T23).
- Health checks and missed-job alerts (T25).
- Runbook for the person operating the bot (T26).
- Skills made available on the server (T24).
- Secret scanning before every commit (T0).
- Separate backtest database, so backtests never mix with live data (T20).
- Settings history: every config change is recorded with its source (section 3).

### Plan audit, December 2026 (code checked against BOT_PLAN_DETAILED.md)

Closed in code, each with tests in `bot/tests/test_plan_gaps.py`:

- Early closes: entry end, last trigger bar, flatten, report and backup move with a 13:00 close (`market_calendar.day_times`).
- A breakout found late (restart, late data) expires as "breakout missed" instead of entering on an old bar.
- Daily-loss check counts each open position's loss at its stop, not realized loss only (section 7 rule 4).
- Unfilled entries are cancelled after 2 minutes and at the end of the entry window; a partial fill becomes the position.
- An order whose send hit a network error is looked up by client id before it is called rejected; if the broker cannot be asked, it stays SENDING and reconciliation halts.
- Broker GETs retry with backoff; order POSTs never retry. Clock, open-orders and quote calls added.
- Reconcile at 08:30 as well as every 5 minutes; open bot orders unknown to the bot also halt.
- Stale data over 2 minutes blocks decisions and alerts; 10 minutes stale halts entries for the day.
- Stage-1 approval: /approve N and /reject N in Telegram, 2-minute timeout, risk check re-run at approval.
- Section 5 skip rules: price and volume floor (Yahoo daily bars), earnings dates (config), SPY first-15-minute move, spread at the trigger (Alpaca IEX quote).
- Daily report names the ticker and counts ERROR events; adds section 14 strategy warnings.
- Events go to daily JSONL files too, pruned after 90 days; events CSV export in the panel.
- Stage 1-4 progress and strategy health in the panel ("Stage & health" tab); pending approvals on the overview.

Second audit (same month), closed with tests in `bot/tests/test_research.py`:

- Live sizing used the whole Alpaca account (paper: $100,000) instead of `budget`; now capped at the budget.
- Two positions at once were each sized against the full cash; cash used today is now committed and never reused the same day (no good-faith violations in a cash account).
- Positions closed by the 15:55 flatten were never recorded as trades; the closing order is now tracked (also after a restart) and the trade recorded as "flatten".
- The 08:30 pre-market scan from plan section 3 is wired in (`candidates_source`), with the listed common stock / ADR check and `max_candidates`.
- A missing 5-minute bar during the session (a likely trading halt) skips the ticker for the day.
- The market calendar covered only 2026-2027; 2024 and 2025 were added so 12-month backtests do not drop days.
- Alpaca historical bars downloader, portfolio backtest with shared limits and time-ordered exits, Monte Carlo, quarter stability, robustness grid, and the plan's separate test for breakeven and partial exits.
- Daily live-vs-replay drift check.

Still open: run the history download and research report on real data (needs your keys), a news-halt source, a dependable earnings calendar.

---

## 6. Milestones and gates

| Milestone | Tasks | Gate |
|---|---|---|
| M1 Foundation | T0 to T4 | Config, database, log and state tests pass |
| M2 Market logic | T5 to T8 | Strategy reproduces fixture decisions |
| M3 Risk | T9 to T11 | Every risk rule and halt has a failing test |
| M4 Broker | T12 to T14 | Tiny paper order round-trips; reconciliation halts on mismatch |
| M5 Runner and control | T15 to T19 | Replay day matches its log; kill switch works; backup restores |
| M6 Validation | T20 to T21 | Out-of-sample report checked against the gate |
| M7 Operations | T22 to T26 | Failure drills and restore pass on the server |

The stage gates in the detailed plan start after M7.

---

## 7. Testing approach

- **Unit tests:** `python3 -m unittest discover -s bot/tests -v`. Offline, no network.
- **Migration tests:** every migration applied to an empty database.
- **Replay tests:** recorded days drive the runner against a fake broker.
- **Paper integration:** run manually with tiny orders; never from the test suite.
- **Failure drills:** kill mid-trade, network loss during a stop, `/stop` in each state,
  restore from backup (spec section 12).
- **Regression rule:** every bug fix starts with a failing test that reproduces it.
- **Existing skill tests:** the 315 skill tests must still pass before merges that touch shared code.

---

## 8. Review and merge

- One branch and one pull request per task, named `T<number>-short-name`.
- Pull request template: task number, spec section, tests added, what is not covered.
- Review checklist:
  - Matches the spec, or the spec is updated in the same change.
  - Tests for each rule added.
  - No key in logs, database rows or messages.
  - No order path that bypasses `risk.py`.
  - No live path unless `live_confirmed` is set.
  - No SQL outside `bot/store.py`.
- Merge only with green tests.

---

## 9. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Wrong order placed | Every order passes `risk.py`; paper only until the gates pass; kill switch |
| Duplicate orders after a crash | Reconcile before any submission; query before retrying |
| Stale data trades on old prices | Freshness check blocks new entries |
| Database corruption or loss | Daily backup, tested restore, WAL mode |
| Spec and code drift | Spec updated in the same change; review checklist |
| Yahoo data limits or lags | Record the source; halt on stale data; consider a paid feed before live |
| Alpaca API changes | Adapter isolated in `bot/broker.py`; contract tests with mocks |
| Time zone or holiday errors | Times stored in UTC; calendar tests |
| Secret leaked to git | Pre-commit scan; `.gitignore`; key rotation in the runbook |
| Server unnoticed down | Health check and Telegram alert (T25) |
| Scope creep | New strategy or instrument needs a spec section first |

---

## 10. Open decisions

1. Git hosting: local only, or a private remote? A remote needs your account; I won't create one.
2. Python version on the server (3.9 minimum tested).
3. Paid market data feed before live trading, yes or no. **Decided (for now): Yahoo's free feed.** Caveat: Yahoo's 5-minute history is short (days, not 12 months), so the 12-month validation gate needs another source of historical 5-minute bars. That is still open.
4. Reviewer: you for every pull request, or automated tests plus your sign-off at each gate.
5. Server location and provider, once you choose one.

---

## 11. Next step

Start with T0 (git and secret scan), then T1 (config) and T2 (database). Everything else depends on these three.
