# Trading bot plan

Goal: a bot that finds setups, checks them against your rules, and places orders
on a broker account, with a daily summary and hourly updates on Telegram.

Not financial advice. Most day traders lose money. A bot does not change that:
it makes the same mistakes faster unless the rules are strict and tested.

## 0. Principles (non-negotiable)

1. **Paper first.** No real money until the bot has a documented record on a paper account.
2. **Hard limits in code, not in prompts.** Risk limits are enforced by `trader-risk`, not by a model's judgment.
3. **Kill switch.** One command or Telegram message stops all new orders instantly.
4. **Every order is logged** with the reason, the risk check result, and the fill.
5. **No margin, no shorting, no options** until the strategy has proven itself for months.
6. **The bot never sees your broker password.** Use API keys with trading-only scope, stored in environment variables.

## 1. Decide the strategy (week 1)

Write one strategy in plain words before any code. Example: long-only opening-range breakout on liquid stocks.

- Universe: US common stocks above $5 with at least 1M shares a day (the scanner's filter).
- Setup: price closes above the first 15-minute range high after 9:45 AM ET.
- Entry window: 9:45 AM to 3:30 PM ET.
- Stop: opening-range midpoint, or your own rule.
- Target: 3R (never below 2.5R, see section 7A of BOT_PLAN_DETAILED.md).
- Exit: flat by 3:55 PM ET.

Also write what would make you stop the strategy (for example, 20 losing trades in a row, or drawdown over 10%).

## 2. Build on what already exists (weeks 1 to 2)

The 11 skills already cover most of the pipeline. The bot is mostly glue:

| Step | Existing tool | Bot action |
|---|---|---|
| Find candidates | `trader-scanner` | Run at 9:35 ET and keep hits |
| Watch for entry | `trader-entry` | Poll every minute until triggered or expired |
| Plan exit | `trader-exit` | Set stop and target before entry |
| Size position | `trader-budget` | Whole shares within max loss |
| Check rules | `trader-risk` | Must return PASS, or no order |
| Place order | `trader-broker` (Alpaca) | Submit bracket order |
| Watch position | `trader-alerts` | Alert on stop, target, 3:55 PM flatten |

New code needed: a runner loop, the broker adapter (order submit, cancel, positions), and a state file for the day.

## 3. Backtest (weeks 2 to 3)

- Replay the strategy over at least 12 months of 5-minute data using the Time Machine approach.
- Count trades, win rate, average R, expectancy (average profit per trade in R), max drawdown, longest losing streak.
- Include commissions and a slippage estimate of at least 0.05% per side.
- Accept the strategy only if expectancy is positive after costs and results hold in more than one market period.
- Expect to reject most ideas. That is the point of this step.

## 4. Paper trading (months 1 to 3)

- Run the bot on an Alpaca paper account, all day, every trading day.
- Log every signal, skipped trade and fill. Compare fills to the backtest.
- Review weekly: expectancy, slippage, missed fills, rule violations.
- Stop and fix if real results differ from the backtest by more than a set margin.

Exit criteria to move on: at least 60 paper trades, expectancy still positive, no rule breaches, drawdown within your limit.

## 5. Supervised live (after paper passes)

- Start with a small account you can afford to lose completely.
- Keep the risk limits from `trader-config` (for example, $50 per trade, $150 per day).
- Keep the human approval step: the bot sends each order to Telegram with Approve and Reject buttons, and only an Approve places it. This is the safest first live stage.
- Move to full automation only after a clean month of supervised live trading.

## 6. Monitoring and controls

- Telegram: hourly update, daily plan, every order and fill, every stop hit, every rule block.
- Dashboard: positions, day P&L, risk used today, last 20 decisions.
- Kill switch: `/stop` in Telegram cancels open orders and blocks new ones until you send `/start`.
- Daily reset at 9:00 ET. Losses do not carry over, but a daily stop does not reset until the next day.
- Automatic halt if: 2 consecutive losses, daily loss limit hit, data feed stale for more than 2 minutes, broker error.

## 7. Risks to plan for

- **Data risk:** free Yahoo data can lag or fail. Halt if data is stale.
- **Execution risk:** fills can differ from the plan, especially at the open. Use limit orders where possible.
- **Overfitting:** a strategy that looks great on past data often fails live. Use out-of-sample testing.
- **Software risk:** bugs can place wrong orders. Test every order path on paper first.
- **Account risk:** keep keys trading-only and rotate them if exposed. Never post keys in chat, logs or code.
- **Regulatory:** check the pattern-day-trader rules for your account size and broker before going live.

## 8. Milestones

| Week | Deliverable |
|---|---|
| 1 | Written strategy and risk rules, Alpaca paper account and API keys in environment variables |
| 2 | Runner loop connected to the skills, paper orders work end to end, kill switch works |
| 3 | Backtest report with costs, accept or reject the strategy |
| 4 to 12 | Paper trading with weekly review, 60+ trades logged |
| 13+ | Supervised live with per-order approval, only if paper passed |

## 9. What I need from you before building

1. Confirm the strategy in section 1, or choose a different one.
2. Confirm the broker: Alpaca paper is the default in the existing skills.
3. Confirm the first stage is supervised (approve each order) and not full automation.
4. Confirm your loss limits: per trade and per day.
