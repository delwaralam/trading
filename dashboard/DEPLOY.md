# Running the trading dashboard 24/7 with Telegram alerts

This sets up the dashboard on an always-on server, with:
- a password-protected page you open from your phone or laptop, over HTTPS
- a daily plan at 08:30 New York time
- an hourly update during market hours (9:30 to 16:00 ET, Monday to Friday)

The bot only reads data and sends messages. It never places orders.

## 1. What you need

- A small Linux server (Ubuntu 22.04 or 24.04 is typical), about $5 to $10 a month. You create the account.
- A domain name pointing at the server, for HTTPS. Caddy gets the certificate for you.
- An Anthropic API key (for the daily plan).
- A Telegram bot token and your chat id (see `dashboard/notify.py` for the steps).

## 2. Copy the project and skills to the server

On the server, copy these two folders from your Mac (for example with `scp` or `rsync`):

- `Tradering_skill/dashboard/` and `Tradering_skill/trader/`
- your skills folder `~/.claude/skills/` (the 11 `trader-*` folders), copied to the same place on the server

Then install Python 3.9 or newer. No pip install is needed.

## 3. Set the secrets (on the server only)

Put these in a file only the server user can read, such as `/etc/trader-dashboard.env`:

```bash
ANTHROPIC_API_KEY=your-anthropic-key
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_CHAT_ID=your-chat-id
DASHBOARD_PASSWORD=a-long-password-you-choose
TRADER_SKILLS=/home/you/.claude/skills
TRADER_HOST=127.0.0.1
TRADER_PORT=8765
TRADER_BRIEF_TIME=08:30
```

`TRADER_HOST=127.0.0.1` keeps the app private; Caddy (below) is the only public door.
The server refuses to start on a public address without `DASHBOARD_PASSWORD`.

Restrict the file: `chmod 600 /etc/trader-dashboard.env`

## 4. Run it as a service

Create `/etc/systemd/system/trader-dashboard.service`:

```ini
[Unit]
Description=Day Trader dashboard and Telegram updates
After=network-online.target

[Service]
EnvironmentFile=/etc/trader-dashboard.env
WorkingDirectory=/home/you/Tradering_skill
ExecStart=/usr/bin/python3 /home/you/Tradering_skill/dashboard/server.py
Restart=always
User=you

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now trader-dashboard
sudo systemctl status trader-dashboard
```

## 5. HTTPS with Caddy

Install Caddy, then use this `/etc/caddy/Caddyfile` (replace the domain):

```
trader.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Run `sudo systemctl reload caddy`. Open `https://trader.example.com`. You get a login page;
enter your password.

### Login details
- The login page sets a session cookie (HttpOnly, SameSite=Strict) that lasts 12 hours.
- Restarting the dashboard logs everyone out (the signing key is made fresh at each start).
- Five wrong passwords within 5 minutes lock the login for the rest of those 5 minutes.
- Scripts can still use HTTP Basic with the same password.
- `/health` needs no login and returns only `ok` and problem text.
- The bot panel is at `/bot`. It cannot place orders, change settings or clear halts.
  Its one control, Emergency stop, sets a manual halt after you type STOP; Telegram /start clears it.
- The Live market tab fetches Yahoo 5-minute bars from the dashboard server (cached 60 s).
  The Execution tab reads your Alpaca account with GET requests only, when the keys are set (cached 30 s).

## 6. Check it works

- Open the page and log in.
- Press **Generate briefing**. You should get a plan within about a minute.
- You should receive a Telegram message at the next market hour, or send a test by restarting the service after 08:30.

## 7. The Tools page, step by step

The main page (`/`) runs the skill tools in the order a trade is planned. The checklist at
the top shows which steps are done, from the files the tools wrote in `trader/`.

1. **Find:** Pre-market scan (about 5 minutes for the whole list; the page shows its
   progress and you can reload while it runs), Opening-range scan (after 9:50 New York),
   News (the ticker you type, or your plan, holdings and the top 10 of the watchlist).
2. **Plan:** type a ticker (or click one in the watchlist), Check entry, then Plan exit.
   Before a trigger, give an entry price, and a New York time if you want the Time Machine.
3. **Size and check:** the first time, press **Set up rules**: it copies the example rules
   to `trader/config.json` ($5,000 budget, $50 max loss a trade, paper on) and never
   overwrites yours. Edit that file to change them. Then Size trade and Risk check.
4. **Watch:** Alerts from plan, then Check alerts.

Nothing on this page places an order. Orders go through `/trader-broker` in Claude.

## Things to know

- **Costs:** the server, your Anthropic usage (one briefing a day), and nothing for Telegram.
- **Data:** the scans use free Yahoo data. Cloud servers can be rate-limited more than your home connection. If scans fail, the page and Telegram will say so.
- **Holidays:** the hourly update does not skip market holidays. Check `trader-alerts` for the calendar.
- **Not advice:** the daily plan explains scan results and your rules. It does not tell you what to buy. Most day traders lose money. Keep paper trading until your numbers prove out.
