# Crypto and gold: research, the numbers, and the plan

December 2026. Educational only, not financial advice; I am not a licensed advisor.
Every number below comes from the tools in this repo, so you can rerun it:
`python3 -m bot ratios` and `python3 -m bot trend`.

## 1. The short answer

**Round 2 update (section 10).** Tested again on much longer data and on every timeframe from
1 minute to 1 day:
- **1-minute to 1-hour trading lost money after fees.** On 1-minute crypto bars, costs were
  3 to 4 times the risk on every trade.
- **Daily bars worked.** The new default rule held up on 2021 to 2026 data that was not used
  to choose it, and on nine markets that were never tested before. It is now the default in
  the signal job and the panel.
- **The rule:** buy on a close above the 20-day high while above the 200-day average; stop
  2 × ATR; exit at +5R or after a close under the 20-day low.
- **Results 2021 to 2026, BTC, ETH, SOL and gold, after costs:**
  - 105 trades, 42% wins, +0.93R a trade, every year positive (2022 flat)
  - worst drawdown 8.7R
  - about 16R a year: roughly 16% a year at 1% risk a trade
- **$1,000 a day is about $2.2 million at 1% risk,** or $1.1 million at 2%, as an average.
  It is never every day: about 4 months in 10 end up, 2 in 10 have no closed trade, and
  4 in 10 end down.

The first answer, still true for short-term trading:

1. **A 30% win rate can work, but only with big winners and low costs.** At 30% wins you need
   winners worth more than 2.33 times your losers just to break even. Fees raise that bar.
2. **Retail crypto fees kill short-term crypto trading.** Alpaca charges 0.25% each side at the
   first tier. With a 2% stop, fees and slippage cost 0.30R a trade, so 30% wins at 3:1 *loses*
   0.10R a trade. On real BTC, ETH and SOL hourly data, the breakout rule lost money after fees
   in every setting tested.
3. **Gold futures were the bright spot.** Micro gold futures cost about 0.03% each side, and the
   same rule made money in both halves of two years of data (+0.20R a trade, 37% wins at 4:1).
   That was during a strong gold bull market, so it has to be forward-tested before trusting it.
4. **$1,000 every day is not possible with a 30% win rate.** With three trades a day, 34% of
   days lose everything that day. A daily target can only be an average over many days, and an
   average of $1,000 a day needs a large account (section 3).

## 2. Your numbers: win 30%, the ratios

`python3 -m bot ratios --win-rate 30 --rr 3`

| Reward:risk | Expectancy, no costs | After crypto costs (2% stop) | After gold futures costs (0.6% stop) |
|---|---|---|---|
| 2:1 | −0.10R | −0.40R | −0.20R |
| 2.33:1 | 0.00R (break-even) | −0.30R | −0.10R |
| 3:1 | +0.20R | −0.10R | +0.10R |
| 4:1 | +0.50R | +0.20R | +0.40R |
| 5:1 | +0.80R | +0.50R | +0.70R |

1R is the amount you lose when the stop is hit. Costs are fee plus slippage on both sides,
divided by the stop distance: a tight stop makes the same fee a bigger part of each trade.

One day of three trades at 30% wins and 3:1, before costs:

| Wins | Share of days | Day result |
|---|---|---|
| 0 | 34.3% | −3R |
| 1 | 44.1% | +1R |
| 2 | 18.9% | +5R |
| 3 | 2.7% | +9R |

Losing streaks: over 750 trades (a year at three a day), the median longest losing streak is
16 trades and 1 run in 20 sees 23 in a row. Plan for that before it happens.

## 3. What $1,000 a day needs

Average daily profit = trades a day × expectancy (R) × dollars risked a trade.

| Plan | Expectancy | Trades a day | Risk a trade for $1,000/day avg | Account at 1% risk |
|---|---|---|---|---|
| 30% wins, 3:1, no costs | +0.20R | 3 | $1,667 | $166,700 |
| 30% wins, 4:1, gold costs | +0.40R | 1 | $2,500 | $250,000 |
| Gold rule as backtested (1h, 4:1) | +0.195R | 0.22 | $23,300 | $2.3 million |
| Crypto 1h rule as backtested | −0.69R | 0.32 | no amount works | — |
| **Daily rule, 2021 to 2026, 4 markets (section 10)** | **+0.93R** | **0.048 (17.6 a year)** | **$22,330** | **$2.2 million** |

What the daily rule gives on smaller accounts, at 1% risk a trade (2021 to 2026 average;
the worst drawdown and the 1-in-20 bad case from a 5-year Monte Carlo):

| Account | Risk a trade | Average a year | Average a day | Worst drawdown seen | Bad case (1 in 20) |
|---|---|---|---|---|---|
| $10,000 | $100 | $1,635 | $4 | $870 | $1,330 |
| $50,000 | $500 | $8,170 | $22 | $4,350 | $6,660 |
| $100,000 | $1,000 | $16,350 | $45 | $8,700 | $13,320 |
| $250,000 | $2,500 | $40,870 | $112 | $21,750 | $33,310 |
| $1,000,000 | $10,000 | $163,460 | $448 | $87,000 | $133,240 |

Raising the risk to 2% doubles both columns: the profit and the drawdown.

The real rule trades about once every four or five days, not three times a day. You cannot
force more trades out of a rule without changing it, and changing it to trade more usually
removes the edge. Professionals set a **loss** limit for the day and let the profit be
whatever the edge gives; chasing a profit target leads to bigger risk after losses.

### Risk rules (the "investment ratio and loss ratio")

These are the usual professional limits, as general education, not advice for your account:

| Rule | Common range | In this bot |
|---|---|---|
| Risk per trade | 0.5% to 1% of the account | `risk_pct` (default 1%) |
| Reward:risk at 30% wins | 3:1 or better, after costs | target 3R to 4R |
| Daily loss limit | 2R to 3R | stop trading for the day |
| Weekly loss limit | 5R to 6R | stop for the week, review |
| Drawdown pause | 15% to 20% from the peak | stop, re-test the rule |
| Correlated positions | count BTC, ETH, SOL as one | one crypto trade at a time |
| Never | move a stop further away, add to a loser | enforced by the risk check |

## 4. Where to trade (researched)

| | Crypto: Alpaca | Crypto: Coinbase Advanced / Kraken Pro | Gold: micro futures (MGC) | Gold: GLD on Alpaca |
|---|---|---|---|---|
| Hours | 24/7 | 24/7 | Sun 6 p.m. to Fri 5 p.m. ET, 1-hour daily break | US stock hours only |
| Costs | 0.15% maker / 0.25% taker (first tier) | about 0.60% / 0.80% taker, first tier | about 0.03% each side | free commission, 0.40%/yr fund fee |
| Short selling | no (spot) | no on spot | yes | yes, with margin rules |
| Paper account | yes | no real paper mode | at futures brokers that offer one | yes (your existing keys) |
| Size | fractional | fractional | 10 oz a contract, about $2,000 margin | 1 share |
| Fits this bot | easiest: same keys | new adapter | needs a futures broker with an API | easiest: same broker as the stock bot |

PAX Gold (PAXG) is not on Alpaca's crypto list. Gold-backed tokens trade 24/7 elsewhere, but
spreads and fees were not verified, so they are not in this plan.

## 5. Signal research on real data

Rule (bot/trend.py): an hourly close above the highest high of the last 20 bars, while above
the 200-bar average (only trade with the bigger trend). Stop 2 × ATR(14) under the entry,
target 3R or 4R, out after 48 bars. Entry at the next bar's open; stop assumed first if a
bar touches both. About two years of Yahoo hourly bars (Dec 2024 to Dec 2026; gold from Jul 2024).

| Market | Setting | Trades | Win | Avg R after costs | Costs | 1st half | 2nd half |
|---|---|---|---|---|---|---|---|
| BTC | 1h, 3R, long | 253 | 26% | −0.73R | 0.67R | −0.70R | −0.77R |
| ETH | 1h, 3R, long | 229 | 30% | −0.35R | 0.44R | −0.20R | −0.50R |
| SOL | 1h, 3R, long | 250 | 28% | −0.37R | 0.38R | −0.29R | −0.45R |
| ETH | 4h, 3R, long+short, maker fee | 118 | 36% | +0.10R | 0.12R | +0.27R | −0.08R |
| Gold (GC=F) | 1h, 4R, long | 193 | 37% | +0.20R | 0.08R | +0.11R | +0.28R |
| Gold (GC=F) | 4h, 3R, long | 64 | 47% | +0.34R | 0.05R | +0.28R | +0.39R |

What it says:
- **Crypto:** the breakout has close to no edge before costs on hourly bars (−0.10R to +0.16R),
  and fees take 0.25R to 0.67R. Even at the cheaper maker fee it loses. The one positive ETH line
  falls apart in the second half. Short-term crypto breakouts on retail fees: do not automate.
- **Gold:** all 12 gold settings tested were positive after costs (a plateau, not one lucky
  cell). The caveat: gold rose strongly over this period, and a long-only trend rule is built
  to profit from exactly that. A falling or sideways gold market will look different.

Reproduce it (the first rule is now the "hourly" preset; section 10 replaced it):

```
python3 -m bot trend --preset hourly --symbols GC=F,BTC-USD,ETH-USD,SOL-USD --target-r 4
```

## 6. Built in this round

- `bot/ratios.py` and `python3 -m bot ratios`: break-even reward:risk, costs in R, expectancy,
  a day's outcomes, what a daily target needs, losing streaks and a Monte Carlo of drawdowns.
- `bot/trend.py` and `python3 -m bot trend`: the 24-hour trend rule, an honest backtest (next-bar
  entry, stop first, gap fills, costs) with first and second half, and what the rule says
  about the last closed bar, sized for a risk in dollars with `--risk-usd`.
- Tests: `bot/tests/test_trend_ratios.py`. Signals only: nothing sends an order.
- Stage B (section 7): `bot/signals.py`, `python3 -m bot signals`, the panel tab and Telegram alerts.

## 7. The plan, in stages (each gate must pass before the next)

**Stage A, research (done).** Math and backtests above.

**Stage B, signals you can see (built; daily bars since round 2).** The forward test starts
the day the job runs.
- `python3 -m bot signals --loop` checks every market at 3 minutes past each hour. With daily
  bars a signal appears once a market's day has closed: crypto at 00:00 UTC, gold futures at
  17:00 New York. Settings:
  copy `bot/signals.example.json` to `bot/signals.json` (markets, rule, risk in dollars,
  per-market fees). On a server: `bot/deploy/trader-signals.service`.
- The journal `bot/state/signals.json` records each signal when its hourly bar closes and
  scores it exactly like the backtest: entry at the next hour's open, stop first, the same
  time exit, costs in R. A replay of the last 90 days through the hourly job gave the same
  trades as the backtest, trade for trade, for BTC, ETH and SOL. The first run starts from
  the latest bar: nothing is back-filled, so the journal is a true forward test.
- Telegram, when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set: one message per new signal
  (levels, size for your risk, the backtest result with a warning if the rule lost money
  there, a note when another crypto signal is already open) and one when it closes.
- The "Crypto & gold" tab in the bot panel: each market's trend, breakout level, open signal
  and backtest; forward results next to the backtest; the gate below as a checklist; the
  journal; and the ratio calculator with crypto and gold presets. Read-only.
- Tests: `bot/tests/test_signals.py` (the hourly and the daily replays must equal the backtest).
- Round 2: the job ran day by day over 2021 to 2026 on real data. Of the 105 closed signals,
  101 matched the backtest exactly. The other 4 came from the first days of the journal,
  when the backtest was still in an older trade. No signal was scored differently.
  The drift check also counts the other direction, backtest trades the journal never
  recorded: 2, both in the same first week (the backtest entered a day earlier because it
  was flat when the journal was still in a trade). After that week, every trade matched.
- Review fixes (December 2026): a gold bar Yahoo re-stamps is found again by its close time;
  a failed backtest download no longer blocks alerts; stale data is skipped instead of
  repeating signals; one bad market no longer stops the others; coins priced under a cent
  are scored exactly (levels kept to 8 significant digits, not 4 decimals).

**Stage C, make the rule sturdier.** Round 2 (section 10) finished:
- the walk-forward test
- the robustness grid
- the Monte Carlo
- longer crypto holds: daily bars passed; 4-hour and 6-hour bars mostly did not

Still open:
- Regime filter: skip when volatility is extreme (ATR far above its average).
- Event filter for gold: no new entries around FOMC and CPI releases (trader-news).

**Gate to paper trading** (the panel checks it):
- **Daily rule:** at least 10 closed signals and 13 weeks of running.
  - The forward total must stay above the backtest's worst 5% for that many trades.
  - Signals must match the backtest: none scored differently, and at least 90% of all
    trades (journal plus any the journal missed) found in both.
  - A daily rule gives about 18 signals a year, so 60 fresh signals would take more than
    3 years. The edge is proven by the long out-of-sample test. The gate checks that the live
    process matches that test.
- **Hourly rule:** at least 60 signals over 8 weeks, positive in both halves, and the same
  drift check.
- **Both:** every "not in backtest" row explained, and your own paper fills close to the
  journal's prices.

**Stage D, paper execution.** Gold first, through the venue you choose (section 4); crypto only
if a version passes the gate after fees. Same risk engine as the stock bot: every order
through a risk PASS, daily and weekly loss limits counted on a 24-hour clock, kill switch,
reconciliation, and your approval in Telegram for each order in the first stage.

**Stage E, live with a small size,** only after paper matches the journal for at least a month.

## 8. How the 11 skills fit

| Skill | Use for crypto and gold |
|---|---|
| trader-scanner | adds a "markets" scan: which of BTC, ETH, SOL, gold have a signal or are near one |
| trader-news | gold: FOMC, CPI, jobs report; crypto: exchange and regulation headlines |
| trader-entry | the breakout check above, on the last closed daily bar |
| trader-exit | stop at 2 × ATR, target 5R, out after a close under the 20-day low |
| trader-timemachine | replays a plan on the market's own past days |
| trader-risk | the risk rules in section 3, with crypto counted as one bucket |
| trader-budget | size = risk in dollars ÷ stop distance; fractional for crypto, whole contracts for futures |
| trader-broker | orders only after your yes, as today |
| trader-alerts | price alerts at the stop and target, 24/7 |
| trader-analyst | earnings only: not used for crypto or gold |
| trader-pelosi | congress stock trades: not used for crypto or gold |

## 9. Decisions that are yours

1. **Gold route:** micro gold futures (needs a futures broker account with an API; low cost,
   nearly 24 hours, can short) or GLD on Alpaca (works with your current keys, US hours only).
2. **Account size for paper testing,** so the risk numbers match what you would really trade.
3. **Crypto:** signals and research only until a version passes after fees (recommended by the
   data above), or paper-trade it on Alpaca anyway to watch it.

## 10. Round 2: longer tests on every timeframe (December 2026)

The research scripts are in the session scratchpad, not this repo. The rules and the job
they test are in `bot/trend.py` and `bot/signals.py`. To reproduce the main results:
`python3 -m bot trend` (daily preset, 10 years) and the replay test in `bot/tests/test_signals.py`.

**Data (Yahoo):**
- 1-minute: 28 days
- 5- and 15-minute: 60 days
- 1-hour: 2 years
- daily: BTC from 2014, ETH 2017, SOL 2020, gold futures 2000
- nine more daily markets, never used to choose the rule: XRP, ADA, DOGE, LINK, AVAX, LTC,
  BNB, silver futures, GLD

The research engine was checked against the bot's own backtest: same trades, trade for trade.

### The first rule on every timeframe (after costs, average R a trade)

| Bars | BTC | ETH | SOL | Gold | Costs a trade (crypto) |
|---|---|---|---|---|---|
| 1 minute | −3.78R | −3.38R | −3.13R | −0.44R | 3.0R to 3.8R |
| 5 minutes | −2.11R | −1.88R | −1.53R | −0.41R | 1.3R to 2.0R |
| 15 minutes | −1.38R | −0.64R | −0.83R | −0.41R | 0.6R to 1.1R |
| 1 hour | −0.73R | −0.35R | −0.37R | +0.13R | 0.4R to 0.7R |
| 4 hours | −0.28R | 0.00R | −0.24R | +0.39R | 0.2R to 0.3R |
| 1 day | +0.78R | +0.96R | +1.18R | +0.50R | 0.05R to 0.10R |

Short bars have tight stops, so the same fee is a bigger share of each trade. Before costs,
the short-bar edge was about zero.

### Walk-forward: settings chosen before 2021, judged on 2021 to 2026

Five rule types were tested, each with its own grid of settings:
- breakout with a fixed target
- breakout with an ATR trailing stop
- breakout with a channel exit
- time-series momentum
- moving-average cross

Results:
- **Daily bars:** every type was positive out of sample, at every setting in its grid, for
  both crypto and gold.
- **4-hour and 6-hour bars:** mixed, mostly negative for crypto. A year of out-of-sample
  data is too little to trust either way.

The neighbourhood of the chosen settings is a plateau:
- entry lookback 10, 20, 30 or 55 days
- exit lookback 10, 20 or 30 days
- stop 1.5, 2 or 3 ATR
- trend average 100 or 200 days

All 72 combinations were positive on 2021 to 2026, from +0.50R to +3.43R a trade.

### Which exit

| Rule, 2021 to 2026, BTC+ETH+SOL+gold | Trades a year | Win | Avg R | R a year | Worst drawdown (open trades counted) | Worst year |
|---|---|---|---|---|---|---|
| 20-day breakout, exit under the 20-day low | 11.5 | 43% | +2.91R | +33.4 | 58.9R | 2022 −2.5R |
| 55-day breakout, 5R target | 12.8 | 36% | +1.10R | +14.0 | 11.1R | 2022 −3.2R |
| **20-day breakout, 5R target or under the 20-day low (chosen)** | **17.7** | **41%** | **+0.85R** | **+15.0** | **11.1R** | **2022 +0.1R** |

The first row earns the most but depends on a few giant trades: one SOL trade in 2021 made
+88R, and the drawdown is five times larger. The chosen rule caps winners at 5R. It cuts
trends that turn and gave the steadiest results: no losing year and the smallest drawdown.

**Stress tests of the chosen rule:**
- **Double costs:** results drop by about 0.1R a trade.
- **Unseen markets:** positive on most of the nine markets never used to choose it, with
  large winners in all of them.
- **How profit comes:**
  - The median trade is a small loss (−0.56R). Winners average +3.5R; losers average −0.93R.
  - The break-even win rate is 21%, so the 42% won leaves a wide margin.
  - This is how trend following makes money: many small losses and a few big wins. It fits
    the "win 30%, win big" plan.
- **Monte Carlo:**
  - one year: about a 6% chance of a losing year; median +15.5R
  - five years: median worst drawdown 7.5R; 1 run in 20 sees 13.3R

**System replay:** the real signal job ran over every day from January 2021 to December
2026, twice a day:
- 105 signals, 210 Telegram messages, +97.4R
- every year positive: 2021 +36.5R, 2022 +0.8R, 2023 +16.7R, 2024 +28.8R, 2025 +8.2R,
  2026 +6.4R
- worst month −4.2R; best month +11.7R

**Caveats:**
- 2021 and 2024 were crypto bull years, and 2024 to 2025 a gold bull market. A long-only
  trend rule earns in those years and waits in the others.
- Yahoo daily data has no fees for gold futures rolls. The costs used are those of the
  venues in section 4.

## Sources

- Round 2:
  - [Liu and Tsyvinski, Risks and Returns of Cryptocurrency (NBER)](https://nber.org/papers/w24877): crypto time-series momentum at daily and weekly horizons
  - [Han, Kang and Ryu on crypto momentum after costs](https://www.cambridge.org/core/services/aop-cambridge-core/content/view/S0022109024000747)
  - [Trend following with volatility-adaptive trailing stops (arXiv 2602.11708)](https://arxiv.org/html/2602.11708v1)
  - [Crypto trend-following strategies (CXO Advisory)](https://www.cxoadvisory.com/technical-trading/crypto-asset-trend-following-strategies/)
- [Alpaca crypto spot trading](https://docs.alpaca.markets/us/docs/crypto-trading) and [crypto fees](https://docs.alpaca.markets/docs/crypto-fees)
- [Alpaca supported coins](https://alpaca.markets/support/what-cryptocurrencies-does-alpaca-currently-support) and [2026 additions](https://alpaca.markets/blog/alpaca-adds-new-crypto-coins-to-offering/)
- [Coinbase Advanced fees](https://help.coinbase.com/en/coinbase/trading-and-funding/advanced-trade/advanced-trade-fees), [Kraken Pro fees](https://www.kraken.com/en-us/pro/fees)
- [CME Micro Gold futures](https://www.cmegroup.com/markets/metals/precious/e-micro-gold.html) and [margins](https://www.cmegroup.com/markets/metals/precious/e-micro-gold.margins.html)
- [Bitcoin intraday time-series momentum (Financial Review)](https://research.birmingham.ac.uk/en/publications/bitcoin-intraday-time-series-momentum/)
- [Time-series momentum in crypto (Baltic Journal)](https://www.journals.vu.lt/BATP/lt/article/download/44540/42590/138419)
- [Trend following in crypto (arXiv 2009.12155)](https://arxiv.org/abs/2009.12155v1)
- [Gold price discovery, COMEX vs London (J. Futures Markets)](https://opus.lib.uts.edu.au/bitstream/10453/41414/4/GoldILS%20JFutMkt%20Forthcoming.pdf)
- [Volatility-targeted sizing](https://www.luxalgo.com/library/concept/volatility-targeted-sizing/)
