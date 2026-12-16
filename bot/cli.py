"""Command line for the bot (T18). Run from the project folder:

  python3 -m bot config-check
  python3 -m bot replay fixtures/TSLA-2026-10-19-5m.json TSLA 2026-10-19
  python3 -m bot backup
  python3 -m bot restore bot/backups/bot-20261019-153005.db --force

`replay` never contacts a broker: it uses a simulated fill (see bot/runner.py).
No command here sends an order to a real account.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from bot import backup, config, data, health, market_calendar as mc, runner, state as st, store as store_module

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_DB = HERE / "data" / "bot.db"
DEFAULT_BACKUPS = HERE / "backups"


class _SimBroker:
    """Stands in for the broker during replay: accepts every entry, never rejects."""

    def submit_bracket(self, client_order_id, symbol, qty, limit_c, stop_c, target_c):
        return f"sim-{client_order_id}"


def cmd_config_check(args):
    try:
        cfg = config.load(args.path)
    except config.ConfigError as e:
        problems = e.args[0] if e.args and isinstance(e.args[0], list) else [str(e)]
        print("config has problems:")
        for p in problems:
            print("  -", p)
        return 1
    except FileNotFoundError:
        print(f"no config file at {args.path or config.DEFAULT_PATH}")
        return 1
    print(f"config OK: mode={cfg['mode']} budget=${cfg['budget']} "
          f"max_loss_per_trade=${cfg['max_loss_per_trade_usd']} target_r={cfg['target_r']}")
    return 0


def cmd_replay(args):
    cfg = config.load(args.config)
    chart = data.load_file(args.chart, args.symbol)
    day = date.fromisoformat(args.day)
    s = store_module.Store(":memory:")
    try:
        summary = runner.replay_day(chart, cfg, s, st.StateManager(s), _SimBroker(), day)
    finally:
        s.close()
    out = {"day": summary["day"], "trades": summary["trades"],
           "events": [e["event"] for e in summary["events"]]}
    if "note" in summary:
        out["note"] = summary["note"]
    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_health(args):
    from bot import health
    report = health.check(args.db, args.config, datetime.now(timezone.utc))
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] else 1


def cmd_backup(args):
    out = backup.backup(args.db, args.dest, datetime.now(timezone.utc))
    print(f"backup written: {out}")
    return 0


def cmd_restore(args):
    live = backup.restore(args.backup_file, args.db, force=args.force)
    print(f"restored into {live}")
    return 0


def _real_stack(cfg_path, db_path):
    """Broker, store and states for the real run. Keys come from the environment only."""
    from bot import broker as broker_mod, state as st_mod
    cfg = config.load(cfg_path)
    s = store_module.Store(db_path)
    broker = broker_mod.AlpacaBroker.from_env(cfg["mode"])
    return cfg, s, st_mod.StateManager(s), broker


def cmd_run(args):
    import os
    import time as time_mod
    from bot import candidates, control, live, logs, notify as notify_mod, poll, watch
    cfg, s, states, broker = _real_stack(args.config, args.db)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    now = lambda: datetime.now(timezone.utc)  # noqa: E731
    heartbeat = HERE / "state" / "heartbeat.json"
    send = lambda text: notify_mod.send(text, token, chat)  # noqa: E731
    sid_today = lambda: _sid_for(s, now())  # noqa: E731
    ctl = control.Controller(s, states, broker, chat, sid_today, cfg, now)
    poller = poll.Poller(token, ctl, notify_mod.send)
    live_bot = live.Live(
        cfg, s, states, broker, cfg["watchlist"], send=send,
        fetch=lambda sym: data.fetch_yahoo(sym), clock=now,
        health_fn=lambda: health.check(args.db, args.config, now())["problems"],
        backup_fn=lambda t: (backup.backup(args.db, DEFAULT_BACKUPS, t),
                             backup.prune(DEFAULT_BACKUPS, t)),
        heartbeat_fn=lambda t: watch.write_heartbeat(heartbeat, t),
        stats_fn=lambda sym: data.daily_stats(sym),
        quote_fn=getattr(broker, "latest_quote", None),
        prune_fn=lambda t: logs.prune(HERE / "logs", t),
        scan_fn=lambda day: candidates.load_scan(ROOT / "trader" / "watchlist.json", day),
        universe=candidates.load_universe(ROOT / "trader" / "universe.txt"),
        state_dir=HERE / "state")
    ctl.approver = live_bot                 # Telegram /approve and /reject go to the live loop
    s.mirror = logs.FileMirror(HERE / "logs")  # every event also goes to logs/YYYY-MM-DD.jsonl
    print("bot running. Ctrl-C to stop.", flush=True)
    try:
        live.run_forever(live_bot, lambda: poller.poll(chat), time_mod.sleep,
                         log=lambda text: print(text, flush=True))
    except KeyboardInterrupt:
        print("stopped.", flush=True)
    return 0


def _sid_for(store, now):
    sess = store.get_session(mc.to_ny(now).date().isoformat())
    return sess["id"] if sess else None


def cmd_status(args):
    from bot import web
    print(json.dumps(web.status(args.db), indent=2, default=str))
    return 0


def cmd_flatten(args):
    """Manual flatten from the terminal. Needs --yes: it sends market orders."""
    if not args.yes:
        print("flatten sends market orders for every open position. Re-run with --yes to do it.")
        return 2
    cfg, s, states, broker = _real_stack(args.config, args.db)
    sent = []
    for pos in broker.positions():
        broker.close_position(pos["symbol"])
        sent.append(f"{pos['symbol']} {pos['qty']} sh")
    print("flatten sent: " + (", ".join(sent) or "no open positions"))
    s.close()
    return 0


def cmd_watch(args):
    """Run from a timer, outside the bot process: alerts Telegram if the heartbeat stops."""
    import os
    from bot import health, notify as notify_mod, watch
    now = datetime.now(timezone.utc)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    hp = health.check(args.db, args.config, now)["problems"]
    text = watch.run_once(HERE / "state" / "heartbeat.json", HERE / "state" / "incident.txt",
                          now, hp, lambda msg: notify_mod.send(msg, token, chat))
    print(text or "no change")
    return 0


def _days(args):
    from datetime import date
    d_to = date.fromisoformat(args.to) if args.to else mc.to_ny(datetime.now(timezone.utc)).date()
    d_from = date.fromisoformat(args.frm) if args.frm else d_to.replace(year=d_to.year - 1)
    if d_from > d_to:
        raise ValueError("--from must be on or before --to")
    return d_from, d_to


def _symbols(args, cfg):
    syms = [x.strip().upper() for x in (args.symbols or "").split(",") if x.strip()] or list(cfg["watchlist"])
    if not syms:
        raise ValueError("no symbols: pass --symbols or set watchlist in the config")
    return syms


def cmd_history(args):
    """Download 5-minute history from Alpaca into bot/history/ (keys from the environment)."""
    import time as time_mod
    from bot import broker as broker_mod, history
    cfg = config.load(args.config)
    syms = _symbols(args, cfg)
    if cfg.get("check_market_move", True) and "SPY" not in syms:
        syms.append("SPY")                       # the market-move rule needs SPY
    d_from, d_to = _days(args)
    b = broker_mod.AlpacaBroker.from_env("paper")   # data calls only; no orders
    out = history.download(b, syms, d_from, d_to, datetime.now(timezone.utc),
                           cache_dir=args.cache, sleep=time_mod.sleep, feed=args.feed,
                           log=lambda m: print(m, flush=True))
    print(f"history: {out['fetched']} month file(s) fetched, {out['cached']} already cached, "
          f"{out['bars']} bars, feed {', '.join(out['feeds']) or '-'}")
    return 0


def cmd_research(args):
    """Portfolio backtest, gate, period stability, Monte Carlo, exit variants and, with
    --grid, the robustness grid. Reads bot/history/; writes the JSON report."""
    from bot import history, research
    cfg = config.load(args.config)
    syms = _symbols(args, cfg)
    d_from, d_to = _days(args)
    hist = history.load(syms + (["SPY"] if "SPY" not in syms else []), d_from, d_to, cache_dir=args.cache)
    if not hist["days"]:
        raise ValueError("no history in the cache for that range; run `python3 -m bot history` first")
    now = datetime.now(timezone.utc)
    rep = research.report(hist, cfg, symbols=syms, runs=args.runs, with_grid=args.grid, now=now,
                          progress=lambda i, n: print(f"grid {i}/{n}", end="\r", flush=True))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=1, default=str))
    sm, g, mc_ = rep["summary"], rep["gate"], rep["monte_carlo"]
    print(f"\n{rep['data']['days']} days {rep['data']['first_day']} to {rep['data']['last_day']}, "
          f"{', '.join(syms)} (feed {', '.join(rep['data']['feeds'])})")
    print(f"trades {sm['trades']}, win rate {sm['win_rate']:.1%}, avg {sm['avg_r']}R, "
          f"expectancy ${sm['expectancy_usd']}, total ${sm['total_pnl_usd']}, "
          f"max drawdown {sm['max_drawdown_pct']}%")
    print("gate: " + ("PASS" if g["passed"] else "NOT PASSED: " + "; ".join(g["failures"])))
    if mc_.get("available"):
        print(f"Monte Carlo: drawdown p95 {mc_['max_drawdown_pct']['p95']}%, chance of a "
              f"{mc_['stop_dd_pct']}% drawdown {mc_['chance_drawdown_over_stop']:.1%}")
    for v, m in rep["variants"].items():
        print(f"  {v:14} trades {m['trades']:4}  avg {m['avg_r']:+.3f}R  expectancy ${m['expectancy_usd']}")
    print(f"report written: {out}")
    return 0


def broker_error():
    from bot.broker import BrokerError
    return BrokerError


def cmd_ratios(args):
    from bot import ratios
    rep = ratios.report(win_rate=args.win_rate / 100, rr=args.rr, target_usd=args.target,
                        trades_per_day=args.trades_per_day, risk_pct=args.risk_pct, fee_pct=args.fee_pct,
                        slip_pct=args.slip_pct, stop_pct=args.stop_pct, days=args.days, runs=args.runs)
    print(json.dumps(rep, indent=2) if args.json else ratios.text(rep))
    return 0


def cmd_trend(args):
    """Backtest the trend rule on Yahoo bars and say what it shows now. Read-only."""
    from bot import trend
    params = dict(trend.PRESETS[args.preset])
    given = {"lookback": args.lookback, "stop_atr": args.stop_atr, "target_r": args.target_r,
             "trend_ema": args.trend_ema, "max_hold": args.max_hold, "exit_low": args.exit_low}
    params.update({k: v for k, v in given.items() if v is not None})
    params["allow_short"] = args.short
    interval = args.interval or ("1d" if args.preset == "daily" else "1h")
    rng = args.range or trend.RANGES[interval]
    out = {}
    for sym in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
        fee, slip = trend.costs_for(sym)
        fee = args.fee_pct if args.fee_pct is not None else fee
        slip = args.slip_pct if args.slip_pct is not None else slip
        bars = trend.fetch(sym, interval=interval, rng=rng)
        trades = trend.backtest(bars, params, fee, slip)
        sm, live = trend.summary(trades, bars), trend.latest(bars, params, args.risk_usd)
        out[sym] = {"summary": sm, "now": live, "fee_pct": fee, "slip_pct": slip}
        if not args.json:
            print(trend.text(sym, sm, live, params, fee, slip), end="\n\n")
    if args.json:
        print(json.dumps({"params": params, "interval": interval, "range": rng, "symbols": out}, indent=2))
    else:
        print("A backtest is not a promise. Signals only: nothing was sent to a broker. Not financial advice.")
    return 0


def cmd_signals(args):
    """Crypto and gold signals with a forward-test journal and Telegram alerts. No orders."""
    import os
    import time as time_mod
    from bot import notify as notify_mod, signals
    cfg = signals.load_config(args.config)
    if args.no_telegram:
        cfg["telegram"] = False
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    send = (lambda text: notify_mod.send(text, token, chat)) if token and chat else None
    if cfg["telegram"] and not send:
        print("Telegram is not set up (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID): signals go to the journal only.")
    log = lambda text: print(text, flush=True)  # noqa: E731
    while True:
        try:
            _, messages = signals.run_once(cfg, args.journal, send=send, log=log)
        except Exception as e:  # noqa: BLE001 - the hourly loop must survive one bad run
            if not args.loop:
                raise
            log(f"signal run failed: {type(e).__name__}: {e}")
            messages = []
        for text in messages:
            log("\n" + text)
        if not args.loop:
            return 0
        wait = signals.seconds_to_next_run(int(time_mod.time()))
        log(f"next check in {wait // 60} min")
        try:
            time_mod.sleep(wait)
        except KeyboardInterrupt:
            return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="bot")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("config-check", help="validate the config file")
    c.add_argument("--path", default=None)
    c.set_defaults(fn=cmd_config_check)

    r = sub.add_parser("replay", help="replay one day from a saved chart (no broker)")
    r.add_argument("chart")
    r.add_argument("symbol")
    r.add_argument("day", help="YYYY-MM-DD, New York trading day")
    r.add_argument("--config", default=None)
    r.set_defaults(fn=cmd_replay)

    run = sub.add_parser("run", help="run the bot on the real clock (paper unless config says live)")
    run.add_argument("--config", default=str(HERE / "config.json"))
    run.add_argument("--db", default=str(DEFAULT_DB))
    run.set_defaults(fn=cmd_run)

    st_ = sub.add_parser("status", help="print today's bot status from the database")
    st_.add_argument("--db", default=str(DEFAULT_DB))
    st_.set_defaults(fn=cmd_status)

    w = sub.add_parser("watch", help="check the heartbeat from outside the bot; alerts Telegram")
    w.add_argument("--config", default=str(HERE / "config.json"))
    w.add_argument("--db", default=str(DEFAULT_DB))
    w.set_defaults(fn=cmd_watch)

    fl = sub.add_parser("flatten", help="close every open position at market (needs --yes)")
    fl.add_argument("--config", default=str(HERE / "config.json"))
    fl.add_argument("--db", default=str(DEFAULT_DB))
    fl.add_argument("--yes", action="store_true")
    fl.set_defaults(fn=cmd_flatten)

    h = sub.add_parser("health", help="check the database, config and halts; exit 1 on problems")
    h.add_argument("--db", default=str(DEFAULT_DB))
    h.add_argument("--config", default=None)
    h.set_defaults(fn=cmd_health)

    b = sub.add_parser("backup", help="back up the bot database")
    b.add_argument("--db", default=str(DEFAULT_DB))
    b.add_argument("--dest", default=str(DEFAULT_BACKUPS))
    b.set_defaults(fn=cmd_backup)

    for name, fn, helptext in (("history", cmd_history, "download 5-minute history from Alpaca"),
                               ("research", cmd_research, "portfolio backtest and robustness report")):
        q = sub.add_parser(name, help=helptext)
        q.add_argument("--config", default=str(HERE / "config.example.json"))
        q.add_argument("--symbols", default=None, help="comma list; default: config watchlist")
        q.add_argument("--from", dest="frm", default=None, help="YYYY-MM-DD; default: a year before --to")
        q.add_argument("--to", default=None, help="YYYY-MM-DD; default: today")
        q.add_argument("--cache", default=str(HERE / "history"))
        if name == "history":
            q.add_argument("--feed", choices=("sip", "iex"), default="sip")
        else:
            q.add_argument("--runs", type=int, default=2000, help="Monte Carlo runs")
            q.add_argument("--grid", action="store_true", help="also run the robustness grid (slow)")
            q.add_argument("--out", default=str(HERE / "state" / "research.json"))
        q.set_defaults(fn=fn)

    ra = sub.add_parser("ratios", help="win rate, reward:risk, costs: what a daily target really needs")
    ra.add_argument("--win-rate", type=float, default=30.0, help="percent of trades that win (30)")
    ra.add_argument("--rr", type=float, default=3.0, help="reward:risk of a winner (3)")
    ra.add_argument("--target", type=float, default=1000.0, help="average daily profit wanted, USD (1000)")
    ra.add_argument("--trades-per-day", type=float, default=3, help="can be under 1: 0.05 is about 18 a year")
    ra.add_argument("--risk-pct", type=float, default=1.0, help="percent of the account risked a trade (1)")
    ra.add_argument("--fee-pct", type=float, default=0.25, help="fee each side, percent (0.25: Alpaca crypto)")
    ra.add_argument("--slip-pct", type=float, default=0.05, help="slippage each side, percent")
    ra.add_argument("--stop-pct", type=float, default=2.0, help="stop distance, percent of price")
    ra.add_argument("--days", type=int, default=250)
    ra.add_argument("--runs", type=int, default=2000)
    ra.add_argument("--json", action="store_true")
    ra.set_defaults(fn=cmd_ratios)

    tr = sub.add_parser("trend", help="crypto and gold trend signals: backtest plus what the rule says now")
    tr.add_argument("--symbols", default="BTC-USD,ETH-USD,SOL-USD,GC=F", help="Yahoo symbols (GC=F is gold futures)")
    tr.add_argument("--preset", default="daily", choices=("daily", "hourly"),
                    help="daily: 5R target or a close under the 20-day low (default); hourly: the first rule")
    tr.add_argument("--interval", default=None, choices=("1h", "1d"), help="defaults to the preset's")
    tr.add_argument("--range", default=None, help="Yahoo range (defaults: 10y daily, 730d hourly)")
    tr.add_argument("--lookback", type=int, default=None)
    tr.add_argument("--stop-atr", type=float, default=None)
    tr.add_argument("--target-r", type=float, default=None, help="0 = no fixed target")
    tr.add_argument("--trend-ema", type=int, default=None)
    tr.add_argument("--max-hold", type=int, default=None, help="bars before a time exit (0 = none)")
    tr.add_argument("--exit-low", type=int, default=None, help="exit after a close under the N-bar low (0 = off)")
    tr.add_argument("--short", action="store_true", help="also take sell signals (futures only)")
    tr.add_argument("--fee-pct", type=float, default=None, help="override the fee each side")
    tr.add_argument("--slip-pct", type=float, default=None, help="override the slippage each side")
    tr.add_argument("--risk-usd", type=float, default=None, help="size a live signal for this risk")
    tr.add_argument("--json", action="store_true")
    tr.set_defaults(fn=cmd_trend)

    sg = sub.add_parser("signals", help="crypto and gold signals: journal, Telegram alerts (no orders)")
    sg.add_argument("--config", default=str(HERE / "signals.json"), help="settings (defaults if missing)")
    sg.add_argument("--journal", default=str(HERE / "state" / "signals.json"))
    sg.add_argument("--loop", action="store_true", help="keep running: check at 3 minutes past each hour")
    sg.add_argument("--no-telegram", action="store_true")
    sg.set_defaults(fn=cmd_signals)

    rs = sub.add_parser("restore", help="restore a verified backup")
    rs.add_argument("backup_file")
    rs.add_argument("--db", default=str(DEFAULT_DB))
    rs.add_argument("--force", action="store_true")
    rs.set_defaults(fn=cmd_restore)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (config.ConfigError, data.DataError, backup.BackupError, broker_error(), ValueError,
            FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
