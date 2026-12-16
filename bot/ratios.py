"""The numbers behind a low-win-rate, high-reward plan.

For a win rate and a reward:risk (R) ratio this works out:
  - the reward:risk needed just to break even, before and after costs
  - the expectancy per trade, in R (1R = the amount lost when the stop is hit)
  - what a daily profit target needs: risk per trade and account size
  - how often a whole day loses, from the binomial spread of wins
  - losing streaks and drawdowns, from a seeded Monte Carlo

Pure math, standard library only. Nothing here sends an order. Educational only, not
financial advice: a target is an average over many days, never a promise for one day.
"""
import math
import random


def cost_r(fee_pct, slip_pct, stop_pct):
    """Round-trip fees and slippage as a fraction of 1R. Both sides pay fee + slippage,
    and the stop distance (in percent of price) is what 1R is worth."""
    if stop_pct <= 0:
        raise ValueError("stop distance must be above 0%")
    return 2 * (fee_pct + slip_pct) / stop_pct


def breakeven_rr(win_rate, cost=0.0):
    """Reward:risk where the expectancy is exactly 0: p*RR - (1-p) - cost = 0."""
    if not 0 < win_rate < 1:
        raise ValueError("win rate must be between 0 and 1")
    return ((1 - win_rate) + cost) / win_rate


def expectancy(win_rate, rr, cost=0.0):
    """Average result per trade in R, after costs. Costs are paid on every trade."""
    return win_rate * rr - (1 - win_rate) - cost


def day_outcomes(win_rate, rr, trades, cost=0.0):
    """Every way a day of `trades` trades can end: (wins, probability, result in R)."""
    out = []
    for k in range(trades + 1):
        prob = math.comb(trades, k) * win_rate ** k * (1 - win_rate) ** (trades - k)
        out.append((k, prob, k * rr - (trades - k) - trades * cost))
    return out


def risk_for_target(target_usd, trades_per_day, exp_r):
    """Dollars to risk per trade so that the AVERAGE day reaches the target.
    None when the expectancy is 0 or below: no amount of risk makes a losing edge pay."""
    if exp_r <= 0 or trades_per_day <= 0:
        return None
    return target_usd / (trades_per_day * exp_r)


def capital_for_risk(risk_usd, risk_pct):
    """Account size where `risk_usd` is `risk_pct` percent of the account."""
    if risk_pct <= 0:
        raise ValueError("risk per trade must be above 0%")
    return risk_usd / (risk_pct / 100)


def likely_longest_streak(trades, loss_rate):
    """The longest losing streak to expect in `trades` trades (the usual approximation
    log(n * p) / log(1 / q)); the Monte Carlo gives the spread around it."""
    if trades < 1 or not 0 < loss_rate < 1:
        return 0
    return max(1, round(math.log(trades * (1 - loss_rate)) / math.log(1 / loss_rate)))


def _pct(sorted_vals, q):
    if not sorted_vals:
        return None
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


def monte_carlo(win_rate, rr, cost, risk_pct, trades, runs=2000, seed=7, stop_dd_pct=20.0):
    """Fixed-fraction sizing: each trade risks `risk_pct` percent of the current equity.
    Returns percentiles of the final return, the max drawdown and the longest losing
    streak, and the chance the drawdown reaches `stop_dd_pct`. Same seed, same numbers."""
    rng = random.Random(seed)
    finals, dds, streaks, hit = [], [], [], 0
    f = risk_pct / 100
    for _ in range(runs):
        eq = peak = 1.0
        worst = streak = longest = 0
        for _ in range(trades):
            r = (rr if rng.random() < win_rate else -1.0) - cost
            eq *= max(0.0, 1 + f * r)
            if r < 0:
                streak += 1
                longest = max(longest, streak)
            else:
                streak = 0
            peak = max(peak, eq)
            worst = max(worst, (peak - eq) / peak)
        finals.append((eq - 1) * 100)
        dds.append(worst * 100)
        streaks.append(longest)
        hit += worst * 100 >= stop_dd_pct
    finals.sort(), dds.sort(), streaks.sort()
    pick = lambda xs, nd=1: {k: round(_pct(xs, q), nd) for k, q in (("p5", .05), ("p50", .5), ("p95", .95))}  # noqa: E731
    return {"runs": runs, "trades": trades, "seed": seed, "risk_pct": risk_pct,
            "final_return_pct": pick(finals), "max_drawdown_pct": pick(dds),
            "longest_losing_streak": pick(streaks, 0), "stop_dd_pct": stop_dd_pct,
            "chance_drawdown_over_stop": round(hit / runs, 4),
            "chance_losing_overall": round(sum(x < 0 for x in finals) / runs, 4)}


def report(win_rate=0.30, rr=3.0, target_usd=1000.0, trades_per_day=3, risk_pct=1.0,
           fee_pct=0.25, slip_pct=0.05, stop_pct=2.0, days=250, runs=2000, seed=7):
    """Everything above for one plan, as a dict (the CLI prints it with text())."""
    c = cost_r(fee_pct, slip_pct, stop_pct)
    gross, net = expectancy(win_rate, rr), expectancy(win_rate, rr, c)
    # Fewer than one trade a day (daily-bar rules): the day table shows a day that has a trade.
    outcomes = day_outcomes(win_rate, rr, max(1, int(round(trades_per_day))), c)
    risk_usd = risk_for_target(target_usd, trades_per_day, net)
    n = max(1, int(round(trades_per_day * days)))
    grid = [{"win_rate": w, "rr": r, "expectancy_r": round(expectancy(w, r, c), 3)}
            for w in (0.25, 0.30, 0.35, 0.40, 0.50) for r in (1.5, 2.0, 2.5, 3.0, 4.0, 5.0)]
    return {
        "inputs": {"win_rate": win_rate, "rr": rr, "target_usd": target_usd, "trades_per_day": trades_per_day,
                   "risk_pct": risk_pct, "fee_pct": fee_pct, "slip_pct": slip_pct, "stop_pct": stop_pct,
                   "days": days},
        "cost_r": round(c, 3),
        "breakeven_rr": round(breakeven_rr(win_rate), 3),
        "breakeven_rr_after_costs": round(breakeven_rr(win_rate, c), 3),
        "expectancy_r": round(gross, 3),
        "expectancy_r_after_costs": round(net, 3),
        "day": {"outcomes": [{"wins": k, "chance": round(p, 4), "result_r": round(r, 2)} for k, p, r in outcomes],
                "chance_losing_day": round(sum(p for _, p, r in outcomes if r < 0), 4),
                "average_r": round(sum(p * r for _, p, r in outcomes), 3)},
        "target": {"risk_per_trade_usd": None if risk_usd is None else round(risk_usd, 2),
                   "account_needed_usd": None if risk_usd is None else round(capital_for_risk(risk_usd, risk_pct), 2),
                   "worst_day_usd": None if risk_usd is None else round(min(r for _, _, r in outcomes) * risk_usd, 2)},
        "likely_longest_losing_streak": likely_longest_streak(n, 1 - win_rate),
        "monte_carlo": monte_carlo(win_rate, rr, c, risk_pct, n, runs=runs, seed=seed) if net > -1 else None,
        "grid": grid,
    }


def text(rep):
    i, t, d = rep["inputs"], rep["target"], rep["day"]
    w = i["win_rate"]
    lines = [
        f"Plan: win {w * 100:.0f}% of trades, winners {i['rr']:g}R, {i['trades_per_day']:g} trade(s) a day, "
        f"risk {i['risk_pct']:g}% a trade.",
        f"Costs: {i['fee_pct']:g}% fee + {i['slip_pct']:g}% slippage each side, stop {i['stop_pct']:g}% away "
        f"= {rep['cost_r']:.2f}R a trade.",
        "",
        f"Break-even reward:risk at {w * 100:.0f}% wins: {rep['breakeven_rr']:.2f}:1 before costs, "
        f"{rep['breakeven_rr_after_costs']:.2f}:1 after.",
        f"Expectancy: {rep['expectancy_r']:+.3f}R a trade before costs, {rep['expectancy_r_after_costs']:+.3f}R after.",
    ]
    if t["risk_per_trade_usd"] is None:
        lines.append("This plan loses money on average after costs: no risk size reaches any target.")
    else:
        lines += [
            f"For an AVERAGE day of ${i['target_usd']:,.0f}: risk ${t['risk_per_trade_usd']:,.0f} a trade, "
            f"which is {i['risk_pct']:g}% of an account of ${t['account_needed_usd']:,.0f}.",
            f"Worst day (every trade stops out): {t['worst_day_usd']:+,.0f} USD.",
        ]
    tpd = i["trades_per_day"]
    if tpd < 1:
        lines += ["", f"About one trade every {1 / tpd:.0f} days. When a trade closes:"]
        for o in d["outcomes"]:
            lines.append(f"  {'win ' if o['wins'] else 'loss'}: {o['chance'] * 100:5.1f}% of trades, {o['result_r']:+.2f}R")
        lines.append("Most days nothing happens; profit comes in lumps. A daily target cannot be hit every day.")
    else:
        lines += ["", f"One day of {tpd:g} trade(s):"]
        for o in d["outcomes"]:
            lines.append(f"  {o['wins']} win(s): {o['chance'] * 100:5.1f}% of days, {o['result_r']:+.2f}R")
        lines.append(f"Losing days: {d['chance_losing_day'] * 100:.1f}%. A daily target cannot be hit every day.")
    mc = rep["monte_carlo"]
    if mc:
        lines += ["", f"Monte Carlo, {mc['runs']:,} runs of {mc['trades']:,} trades ({i['days']} days), "
                      f"{mc['risk_pct']:g}% risk a trade:",
                  f"  longest losing streak: median {mc['longest_losing_streak']['p50']:.0f}, "
                  f"95th percentile {mc['longest_losing_streak']['p95']:.0f} (rule of thumb {rep['likely_longest_losing_streak']})",
                  f"  max drawdown: median {mc['max_drawdown_pct']['p50']}%, 95th percentile {mc['max_drawdown_pct']['p95']}%",
                  f"  chance of a {mc['stop_dd_pct']:g}% drawdown: {mc['chance_drawdown_over_stop'] * 100:.1f}%",
                  f"  return: 5th to 95th percentile {mc['final_return_pct']['p5']}% to {mc['final_return_pct']['p95']}%; "
                  f"chance of ending down {mc['chance_losing_overall'] * 100:.1f}%"]
    lines += ["", "Expectancy after these costs (R a trade), win rate across, reward:risk down:"]
    wins = sorted({g["win_rate"] for g in rep["grid"]})
    lines.append("  RR    " + "".join(f"{x * 100:>7.0f}%" for x in wins))
    for r in sorted({g["rr"] for g in rep["grid"]}):
        row = {g["win_rate"]: g["expectancy_r"] for g in rep["grid"] if g["rr"] == r}
        lines.append(f"  {r:<4g}  " + "".join(f"{row[x]:>+8.2f}" for x in wins))
    lines += ["", "Educational only, not financial advice. Most day traders lose money."]
    return "\n".join(lines)
