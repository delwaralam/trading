# Trading bot: detailed plan

Companion to `BOT_PLAN.md`. This file holds the specifics: architecture, states,
rules, tests, and the checklists to pass before each stage.

Not financial advice. Read section 13 before any real money is involved.

---

## 1. Scope

**In scope (v1):**
- US stocks, long only, cash account, no margin.
- One strategy: opening-range breakout (ORB) on liquid common stocks.
- Paper trading on Alpaca first; live later, with a small account.
- Telegram for alerts, approvals and kill switch. Dashboard for status.

**Out of scope (v1):**
- Options, futures, crypto, shorting, leverage.
- Multiple strategies at once.
- Machine-learning signals.
- Anything that holds positions overnight.

---

## 2. Architecture

```
                   ┌───────────────────────────────┐
Telegram  <────────┤ notifier (dashboard/notify.py) │
                   └──────────────▲────────────────┘
                                  │ events
┌─────────┐  bars  ┌──────────┐  signal  ┌──────────┐  order  ┌──────────┐
│ market  ├───────►│ strategy ├─────────►│ risk     ├────────►│ broker   ├──► Alpaca
│ data    │        │ (ORB)    │          │ (checks) │         │ adapter  │    (paper/live)
└─────────┘        └──────────┘          └──────────┘         └────┬─────┘
                                                                   │ fills
                                   ┌──────────────┐               │
                                   │ state store  │◄──────────────┘
                                   │ (JSON + log) │
                                   └──────────────┘
                   ┌──────────────┐
  control ────────►│ kill switch  │  blocks new orders; cancels open ones
                   └──────────────┘
```

**Components and where they live:**

| Component | Location | Reuses |
|---|---|---|
| Market data | `bot/data.py` | `trader-entry/entry.py` bar fetch, `trader-scanner/scan.py` |
| Strategy | `bot/strategy.py` | `trader-entry` ORB logic |
| Exit plan | `bot/strategy.py` | `trader-exit/exit.py` |
| Position sizing | `bot/sizing.py` | `trader-budget/size.py` |
| Risk checks | `bot/risk.py` | `trader-risk/check.py` (must return PASS) |
| Broker adapter | `bot/broker.py` | Alpaca REST (paper and live base URLs) |
| State | `bot/state.py` | `trader/state/*.json` pattern used by skills |
| Runner | `bot/runner.py` | new: the main loop and schedule |
| Notifier | `dashboard/notify.py` | existing |
| Kill switch | `bot/control.py` | new: reads a flag file and Telegram commands |

Keep the bot in its own folder (`bot/`) so the dashboard and skills stay unchanged.

---

## 3. Daily timeline (New York time)

| Time | Action |
|---|---|
| 08:30 | Load config, check the Telegram and broker connections, send "bot ready" or the reason it isn't |
| 08:30 | Run the pre-market scan (existing scanner). Save the candidate list |
| 09:00 | Check the market calendar: skip the day on a holiday or early close (use the `trader-alerts` calendar) |
| 09:30 | Market open. Start the 5-minute bar stream |
| 09:45 | Opening range is complete (first 15 minutes). Compute the range high and low for each candidate |
| 09:45 to 15:30 | Entry window. Watch candidates for a 5-minute close above the range high |
| On signal | Build the exit plan, size the order, run the risk check, then send for approval (stage 5) or submit (stage 6) |
| Every hour on the hour | Telegram hourly update (9:30 to 16:00) |
| 15:30 | Stop new entries. Cancel unfilled entry orders |
| 15:55 | Flatten: close any open position at market, cancel open stop and target orders |
| 16:05 | Daily report to Telegram: trades, P&L, risk used, rule blocks, errors |
| 16:10 | Write the day's log file and state summary; stop the runner until tomorrow |

---

## 4. State machine

Each candidate moves through these states. Every transition is logged with a timestamp and reason.

```
WATCHING ──(range set)──► ARMED ──(5-min close above range high)──► SIGNAL
   │                        │                                         │
   │                        └─(15:30 reached, no signal)──► EXPIRED   │
   │                                                                  ▼
   │                                              RISK_CHECK ──FAIL──► BLOCKED (logged, reason shown)
   │                                                  │
   │                                                 PASS
   │                                                  ▼
   │                                      AWAIT_APPROVAL (stage 5 only)
   │                                                  │ approve / timeout (cancels)
   │                                                  ▼
   │                                              SUBMITTED ──► FILLED ──► OPEN_POSITION
   │                                                  │                       │
   │                                          REJECTED/EXPIRED           stop hit / target hit / 15:55 flatten
   │                                                                          ▼
   └────────────────────────────────────────────────────────────────────► CLOSED (P&L recorded)
```

**Rules:**
- A candidate can produce at most one trade per day.
- A position cannot be opened while the kill switch is on or the daily halt is active.
- A closed position cannot be reopened the same day.

---

## 5. Strategy rules (exact)

These must be written so two people would code them the same way.

**Universe (checked at 08:30):**
- Common stock, ordinary share or ADR listed on Nasdaq or NYSE (the scanner's list).
- Price at least $5.00 at the previous close.
- Average daily volume of at least 1,000,000 shares over the last 20 sessions.
- No halt or news flag from the news monitor that day.

**Opening range:**
- High and low of the first three 5-minute bars, 09:30 to 09:45 ET.
- Skip the candidate if the range is wider than 3% of price or narrower than 0.2%.

**Entry trigger:**
- A completed 5-minute bar, ending between 09:50 and 15:25 ET, closes above the range high.
- The close must be at least 0.1% above the range high (filters out one-tick breaks).
- Volume on the breakout bar is at least 1.2 times the average volume of the first three bars.
- One entry per candidate per day. The first valid trigger wins.

**Exit plan (set before the order is sent):**
- Stop: the range midpoint, rounded down to the cent.
- Target: entry plus 3R, where R is entry minus stop. Never below 2.5R (see section 7A).
- Time stop: flatten at 15:55 ET regardless.
- If the stop is less than 0.2% from entry, widen it to 0.2% or skip the trade.

**Order type:**
- Entry: limit order at the trigger price plus 0.05%. Cancel if not filled within 2 minutes.
- Stop and target: bracket legs attached to the entry order, as in `trader-budget`.

**Skip rules (any one skips the trade):**
- Earnings report today or tomorrow for the ticker.
- Market-wide move of more than 2% in the first 15 minutes (the S&P proxy is SPY).
- Spread wider than 0.1% at the trigger.

---

## 6. Position sizing

Reuse `trader-budget` with these settings (all in `bot/config.json`):

| Setting | Starting value | Meaning |
|---|---|---|
| `budget` | account equity | Money the bot may use |
| `max_loss_per_trade_usd` | 50 | Loss at the stop, including slippage allowance |
| `max_daily_loss_usd` | 150 | Halt when the day's realized plus open loss hits this |
| `max_trades_per_day` | 3 | Hard cap |
| `max_position_pct` | 75 | No single position above this share of equity |
| `cash_buffer_pct` | 10 | Keep this share in cash |
| `min_reward_risk` | 2.5 | Reject setups below this (see section 7A) |
| `max_consecutive_losses` | 2 | Stop trading for the day after this many losses in a row |

**Slippage allowance:** add 0.1% of entry price per share to the loss estimate when sizing. A setup that only fits without the allowance is skipped.

---

## 7. Risk limits (enforced in `bot/risk.py`, returns PASS or BLOCK with a reason)

Checked on every order, in this order, and stopping at the first failure:

1. Kill switch is off.
2. Daily halt is not active.
3. Trades today < `max_trades_per_day`.
4. Realized plus open loss today, plus this trade's max loss, <= `max_daily_loss_usd`.
5. Stop is set, and it is below entry.
6. Reward:risk >= `min_reward_risk`.
7. Quantity is whole shares, at least 1, and the position fits the cash buffer.
8. Current time is inside the entry window.
9. Market is open, and the data is fresh (last bar less than 2 minutes old).
10. Ticker is not on the blocked list.
11. Account is paper or live, as configured. Live requires the `live_confirmed` flag set by hand.

**Halts (stop new entries for the rest of the day):**
- Two losing trades in a row (section 7A).
- Daily loss limit hit.
- Data stale for more than 2 minutes during market hours.
- Broker error on an order or on account status.
- Kill switch on.

A halt is cleared only by a person (Telegram `/start` or the dashboard button). A new day clears daily counters, but not a manual kill switch.

---

## 7A. Win/loss logic (30% win rate, daily profit goal)

This section sets the strategy's payoff. A low win rate is only workable when each win is much larger than each loss.

**Break-even rule:**
- Break-even reward:risk = (1 − win rate) ÷ win rate.
- At a 30% win rate: 0.7 ÷ 0.3 = **2.33R**.
- Costs and slippage add about 0.2R, so the minimum target is **2.5R**. The default target is **3R**.

**Fixed risk (1R):**
- Each trade risks the same dollar amount: `max_loss_per_trade_usd` (default $50).
- Position size = max loss ÷ (entry − stop), in whole shares, from `trader-budget`.
- Never widen a stop after entry. Never average down. Never add to a losing position.

**Daily structure:**
- Max 3 trades per day (`max_trades_per_day`).
- Stop for the day after 2 losses in a row (`max_consecutive_losses`), or when the daily loss reaches `max_daily_loss_usd` (default $150).
- Trading window 09:45 to 15:30 ET. Flat by 15:55 ET.

**Expected value (default settings):**
- Per trade: 0.3 × $150 − 0.7 × $50 = **+$10**.
- At 3 trades a day: about **+$30 a day** on average.
- Daily results are uneven. With 3 trades, about 34% of days hit the loss limit and about 66% finish positive. No daily profit is guaranteed.

**Validation gate (must pass before paper trading):**
1. At least 100 historical trades from the backtest, with costs and slippage included.
2. Expectancy above zero after costs.
3. Win rate and average R reported for the same test, so the 2.33R break-even check can be verified.
4. Out-of-sample test: the rules are frozen before the test period, and results hold on data they weren't tuned on.
5. Longest losing streak and max drawdown reported. Drawdown above 10% of starting equity fails the test.

**Not allowed without a separate test:**
- Moving the stop to breakeven after a gain. It can change the win rate in ways that cannot be predicted.
- Partial profit-taking. It lowers the average win, and the break-even target assumes full 3R exits.
- Changing the target or stop based on recent results. Settings are changed only after a full review.

## 8. Broker adapter (Alpaca)

Methods the adapter must provide:

| Method | Purpose |
|---|---|
| `account()` | equity, cash, buying power, trading_blocked flag |
| `clock()` | is the market open, next open and close times |
| `submit_bracket(symbol, qty, entry_limit, stop, target)` | one order with two legs |
| `cancel(order_id)` | cancel an unfilled order |
| `positions()` | open positions for reconciliation |
| `orders(status)` | open or filled orders, for reconciliation |
| `close_position(symbol)` | flatten at market, used at 15:55 |

**Rules for the adapter:**
- Paper and live use different base URLs and different keys. The config must name which one is used, and the bot refuses to start if they don't match.
- Every request logs the method, symbol, quantity and the order id returned. Never log keys.
- Retries: up to 3 with backoff for network errors only. Never retry an order submission blindly. On an unclear result, query `orders()` to check before doing anything else.
- Reconcile at startup and every 5 minutes: the bot's state must match the broker's positions and orders. Any mismatch halts trading and alerts Telegram.

---

## 9. Data and reliability

- **Bars:** 5-minute bars from the existing Yahoo chart source for the scan and the opening range. Use the broker's market data for live decisions if your Alpaca plan includes it, since it is more timely. Record which source each bar came from.
- **Freshness:** if the last bar is older than 2 minutes during market hours, block new entries and alert.
- **Clock:** all timestamps stored in UTC, displayed in New York time. Use the broker's clock for "is the market open."
- **Restarts:** on restart, load the state file, reconcile with the broker, and resume. A candidate already traded today stays traded.
- **Storage:** JSON state under `bot/state/`, one log file per day under `bot/logs/`. Keep 90 days.

---

## 10. Telegram commands and messages

**Commands (only your chat id is allowed to send them):**

| Command | Action |
|---|---|
| `/status` | equity, open positions, trades today, risk used, halts active |
| `/stop` | kill switch on: cancel open entry orders, block new orders |
| `/start` | kill switch off (does not clear a daily loss halt) |
| `/flatten` | close all positions at market now |
| `/today` | list today's decisions with reasons |
| `/help` | list commands |

**Automatic messages:**
- 08:30 bot ready, or why not
- Hourly update, 09:30 to 16:00
- Every signal, with its risk check result
- Every order, fill, stop, target, and 15:55 flatten
- Every BLOCK, with the rule that failed
- Every halt and its cause
- 16:05 daily report

Messages must never contain keys, account numbers, or the full broker response.

---

## 11. Logging and audit

Each decision writes one JSON line:

```json
{"time":"2026-01-15T14:12:03Z","candidate":"XYZ","event":"RISK_CHECK","result":"PASS",
 "entry":50.10,"stop":49.60,"target":51.10,"qty":40,"max_loss":20.00,"reason":""}
```

Events: `SIGNAL`, `RISK_CHECK`, `SUBMIT`, `FILL`, `STOP_HIT`, `TARGET_HIT`, `FLATTEN`, `HALT`, `KILL`, `RECONCILE`, `ERROR`.

Weekly: export the log to CSV for the review in section 14.

---

## 12. Testing plan

**Unit tests (offline):**
- Opening-range math, including early closes and daylight saving changes.
- Trigger logic: close just above, just below, wick above, volume filter.
- Sizing: each limit binds in turn; zero-share results refused.
- Risk checks: each of the 11 rules fails on its own input.
- Halt logic: three losses, daily limit, stale data.
- State machine: no illegal transitions, one trade per candidate per day.

**Replay tests:** feed recorded 5-minute bars for known days through the strategy and compare the decisions to a hand-checked expected list. Start with the Tesla example already in the test fixtures.

**Broker tests:** run every adapter method against the paper account with tiny quantities. Test a rejected order, a partial fill, a cancel during a fill, and a network timeout during submission.

**Failure drills (before paper trading):**
- Kill the process mid-trade and restart. It must reconcile without double-ordering.
- Disconnect the network during a stop. It must alert and block new orders.
- Send `/stop` at each state. It must take effect within one minute.

**Pass criteria:** all tests green, every drill behaves as written, and no order can be sent without a PASS from `bot/risk.py`.

---

## 13. Financial and legal checks (do before live)

- **Pattern-day-trader rule:** check your broker's current rule for accounts under $25,000. The skill notes say FINRA changed the rule in 2026, but your broker may still apply the old one. Confirm in writing from the broker.
- **Taxes:** short-term gains are taxed as ordinary income. Frequent trading can trigger wash-sale rules. Keep the full log for your tax preparer.
- **Account terms:** confirm your broker allows automated trading through its API for your account type.
- **Keys:** create trading-only keys, enable IP restrictions if the broker offers them, and rotate them after any suspected exposure.
- **Not advice:** nothing in this plan is personal financial advice. Speak to a licensed professional about your situation.

---

## 14. Stage gates and metrics

**Metrics computed weekly from the log:**

| Metric | Definition |
|---|---|
| Trades | count of closed positions |
| Win rate | wins / trades |
| Average R | mean of (exit - entry) / (entry - stop) |
| Expectancy | win rate × average win R − loss rate × average loss R |
| Net P&L after costs | sum of fills, minus commissions and estimated slippage |
| Max drawdown | largest peak-to-trough fall in equity |
| Longest losing streak | count |
| Slippage | average (fill price − intended trigger) / trigger |
| Rule blocks | count and reasons |

**Gates:**

| Stage | Enter when | Leave when |
|---|---|---|
| 1. Paper, supervised | Tests pass, drills pass | 60+ trades, expectancy > 0 after slippage, zero rule breaches |
| 2. Paper, full auto | Stage 1 passed | 3 months, results within 30% of backtest expectancy |
| 3. Live, supervised (approve each order) | Stage 2 passed, broker terms confirmed | 60+ live trades, expectancy > 0, drawdown within limit |
| 4. Live, full auto | Stage 3 passed, a clean month | Ongoing review; any halt needs a written review |

If a gate isn't met, go back a stage. Don't skip a stage because recent results look good.

**Stop the strategy if:** drawdown exceeds 10% of starting equity, expectancy is negative over the last 50 trades, or the slippage is more than double the backtest assumption.

**Validation gate before Stage 1:** the section 7A validation gate must pass (100+ backtest trades, positive expectancy after costs, out-of-sample check).

---

## 15. Build milestones (about 12 weeks, part-time)

| Week | Build | Done when |
|---|---|---|
| 1 | Config, state store, logging, notifier wiring | Test message and a state file round-trip |
| 2 | Market data and opening-range calculation | Replays match expected output on fixture days |
| 3 | Strategy, exit plan, sizing (reuse skill code) | Unit tests pass |
| 4 | Risk module and halts | Each rule fails on its own input |
| 5 | Alpaca adapter, paper only | Every method works on paper; reconciliation works |
| 6 | Runner loop and daily timeline | A full paper day runs unattended in a replay |
| 7 | Telegram commands and kill switch | Each command works; `/stop` tested at each state |
| 8 | Backtest over 12 months with costs | Report produced; strategy accepted or rejected |
| 9 | Failure drills and hardening | All drills pass |
| 10 to 12 | Paper trading, weekly review | Stage 1 exit criteria met or plan revised |

---

## 16. Costs

| Item | Estimate |
|---|---|
| Alpaca paper account | free |
| Alpaca live account | free to open; check their current fee schedule |
| Market data | free (Yahoo) for scans; check Alpaca data plans before relying on them live |
| Server | about $5 to $10 a month if run 24/7 |
| Anthropic API (daily plan) | small; depends on usage |
| Telegram | free |

---

## 17. Decisions still needed from you

1. Confirm the strategy in section 5, or send changes.
2. Confirm Alpaca paper as the broker.
3. Confirm stage 1 is supervised: you approve each order on Telegram.
4. Confirm loss limits: per trade (section 6) and per day.
5. Confirm the universe: US stocks above $5 with 1 million shares a day, or a narrower list.
6. Confirm whether the bot may run during US holidays. The plan says no.
