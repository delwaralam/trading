# Trading bot: server deployment

These are the steps for a Linux server. They are written, not run: no server has been
set up yet. Do them in order, and check each step's output before the next.

## 1. Prepare the server
- A Linux box with Python 3.9 or newer and the system clock on UTC (`timedatectl`).
- A user with no login: `sudo useradd --system --create-home trader`.
- Copy the project to `/opt/trader-bot` (owned by `trader`). Do not copy `bot/data/`.

## 2. Keys (never in git, never in chat)
Create `/etc/trader-bot.env`, readable only by root and the service:

    ALPACA_KEY_ID=...
    ALPACA_SECRET_KEY=...
    TELEGRAM_BOT_TOKEN=...
    TELEGRAM_CHAT_ID=...

Then `sudo chown root:trader /etc/trader-bot.env && sudo chmod 640 /etc/trader-bot.env`.

## 3. Config
    cd /opt/trader-bot && sudo -u trader cp bot/config.example.json bot/config.json
    sudo -u trader python3 -m bot config-check --path bot/config.json

Keep `"mode": "paper"`. `live_confirmed` stays false until the stage gates pass.

## 4. Check before the first run
    sudo -u trader python3 -m bot health      # creates nothing; reports missing pieces
    sudo -u trader python3 -m bot status      # shows an empty day until the bot runs

## 5. Install the services
    sudo cp bot/deploy/trader-bot.service bot/deploy/trader-watch.* /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now trader-bot trader-watch.timer

## 6. Verify
- `systemctl status trader-bot` shows active.
- Telegram gets "Bot ready" at 08:30 New York on the next trading day.
- Stop the bot (`sudo systemctl stop trader-bot`). Within 10 minutes during market hours,
  the watchdog sends an alert. Start it again. The watchdog sends "Recovered".
- Reboot the server. The bot comes back by itself.
- Dashboard: `curl http://127.0.0.1:8765/health` returns `{"ok": true, ...}` on a healthy day.

## 7. Backups
The live loop backs up at 16:10 New York and keeps 30 days in `bot/backups/`. Test a
restore on a copy, never on the live database:

    python3 -m bot restore bot/backups/<file>.db --db /tmp/restore-test.db --force

## 8. Things this does NOT do
- It does not install the trader-* skills; copy `~/.claude/skills/` to the server separately if you use them there.
- It does not set up a reverse proxy or HTTPS for the dashboard. Keep the dashboard on 127.0.0.1 unless you add HTTPS and a password.
- The bot's data source is Yahoo's unofficial feed. Its reliability on a server is not proven; see BOT_RUNBOOK.md section 2.
