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
    from bot import control, live, notify as notify_mod, poll, watch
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
        heartbeat_fn=lambda t: watch.write_heartbeat(heartbeat, t))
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


def broker_error():
    from bot.broker import BrokerError
    return BrokerError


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
