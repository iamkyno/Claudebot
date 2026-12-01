# Claudebot — Exness Scalper (Exness Trader API)

Scalps **XAUUSD** and **BTCUSD** on Exness with two entry models: a smart-money-concepts
setup and a faster M1 trend-pullback scalp. Built from the
[Exness Scalping Execution Script plan](https://claude.ai/artifact/KpyhnAw33Q7hPt3LtrVn6v).

It runs in plain Python on your Mac and talks to the
[Exness Trader API](https://www.exness-api.com) over signed HTTPS. Nothing else is
installed: no MetaTrader, no Wine, no unsigned apps. Alerts go to your phone over iMessage.

## How a trade happens

Every closed M1 candle is checked by both models, SMC first. Only one trade per symbol can be
open at a time. Every number below is in `config/config.yaml`.

**SMC** (M5 structure sets the direction, M1 times the entry)

| Step | Rule |
| --- | --- |
| 1. Bias (M5) | Direction of the last close through a confirmed M5 swing point |
| 2. Liquidity sweep (M1) | Price wicks past the last swing low (long) / high (short), by at most 1.5 ATR |
| 3. Change of character | M1 closes through the swing high/low that came before the sweep |
| 4. FVG retest | First pullback into the fair value gap left by that move triggers a market order |
| Stop / target | Stop beyond the sweep wick (+0.1 ATR, at least 0.5 ATR); target 1.8R; closed after 30 min |

**Scalp** (M1 trend pullback)

| Step | Rule |
| --- | --- |
| 1. Trend (M5) | EMA20 above EMA50 and price above EMA50 (shorts: the mirror) |
| 2. Pullback (M1) | Price dips to the EMA21 within the last 8 candles |
| 3. Trigger | A bullish candle closes back above the EMA9 and the previous candle's high |
| Stop / target | Under the pullback low, 0.5–2 ATR; target 1R; closed after 15 min |

**Filters** (`signals/filters.py`, the same code in the live bot and the backtest). They were
chosen on 30 days of real bid/ask data: picked on the first 20 days, kept only where they also
helped on the last 10.

- SMC: skipped when the M5 EMA20/50 trend points against the trade.
- Scalp: skipped when the spread is over 10% of the stop, or the market is quiet (M1
  volatility in the bottom third of the last 24 hours).
- BTC has its own model, **`btc_scalp`** (`strategies.btc_scalp`, `type: scalp`). It copies
  every scalp setting, then adds BTC-only rules: trade 04:00–20:00 SAST only (`hours`), a firm
  M5 trend (`min_trend_atr: 0.5`), a 1.5R target and a 30-minute hold. `symbols:` limits where
  a model runs at all. SMC only logs signals on BTC; nothing fixed its BTC losses in testing.

Each setup trades once.

## Risk guard (checked before every order)

- Fixed **0.01 lots** per trade, skipped if that would lose more than **$2** at the stop
  (`sizing: fixed`). `sizing: percent` sizes by `risk_per_trade_pct` of equity instead
- Spread must be under 25% of the stop distance (10% for the scalp)
- At most 10 trades per SAST day (10 for the scalp), and 1 open position per symbol
- Trading halts for the day after a **$3** loss from the SAST day's start equity
  (`max_daily_loss_usd`; without it, 2%). Stored, so a restart doesn't reset it
- Session hours: gold Mon–Fri 09:00–22:00 SAST, BTC 24/7
- Kill switch: create a file called `KILL` in the project folder (or press **Pause new
  trades** on the dashboard) and no new trades open

## Modes and why they're safe

The Exness API has no demo/real flag, so the safety comes from the key and the config:

| Mode | What it does | What stops a mistake |
| --- | --- | --- |
| `dry-run` (default) | Reads live prices and logs `would BUY 0.01 XAUUSDm @ … SL … TP …` | The client refuses every order call locally. Use a **Read-only** key and the Exness server refuses them too |
| `live` | Sends real orders | Needs `allow_live: true` **and** `live_account_id` equal to the key's account. A Full-access key can only reach one account, which you choose in Key Management |

The bot only time-stops positions it opened itself. Trades you place by hand are left alone,
but they do count as "a position is open" on that symbol.

## Setup (Mac)

1. **Create an API key.** In Exness Personal Area, open **Key Management** and create a key.
   For the dry-run, choose the **Trading → Read-only** scope. Trading scopes need an active
   Exness trading account; Key Management greys out scopes you can't use.
   Save the API key, the private signing key (shown once) and the account ID. Then copy the
   **Gateway host** from the DNS widget. If you set "allowed IPs" on the key, include your
   Mac's public IP.
2. **Store and test the key:**
   ```bash
   python3 -m bot.setup
   ```
   It asks for the API key, private key (hidden prompt), account ID and Gateway host, writes
   them to `.env` (git-ignored, readable only by you), and tests them. It shows equity, the
   instruments and live bid/ask. Then it asks you to type the account number to pin it for live
   trading. `python3 -m bot.setup --check` re-tests later. Keep the private key out of chats and
   screenshots.
3. **Run it.** The config is set to `mode: live`; it refuses to trade until step 2 pins the account:
   ```bash
   ./run.sh
   ```
   `run.sh` needs Python 3.9+ (`brew install python@3.12` if you don't have it). It keeps
   the Mac awake with `caffeinate`; closing the lid still sleeps it unless it's on power with
   an external display.

### iMessage alerts

Set `IMESSAGE_TO` in `.env` to your phone number (`+27…`) or Apple ID email, and
`imessage.enabled: true` in the config. The Mac must be signed in to Messages. The first
alert makes macOS ask whether Terminal may control Messages: allow it.

## Going live with one trade

1. Run dry-run for a session and compare the logged signals against your charts.
2. Create a second key with **Trading → Full access** for the one account you want to trade,
   and put it in `.env`.
3. In `config/config.yaml` set `allow_live: true` and `live_account_id: "<that account>"`.
   Leave `max_lots_per_trade: 0.01`.
4. Run `./run.sh --mode live`, watch the first 0.01-lot order appear in your Exness terminal,
   and close it if you want.

## Dashboard

`./run.sh` also starts a local dashboard at **http://127.0.0.1:8080**. It shows whether the bot
is running (heartbeat), equity and today's P/L against the daily loss limit, trades today, each
symbol's last candle, bias and status, every order and signal (with the reason a signal was
skipped), and the live log. Its **Pause new trades** button toggles the `KILL` file. It listens on
your Mac only (`127.0.0.1`). Turn it off or change the port under `dashboard:` in the config, or
run it on its own with `python -m dashboard.server`.

## Custom indicator (MetaTrader 5)

`indicators/ClaudebotSMC.mq5` draws the same setups on a chart: buy/sell arrows, the FVG box,
and entry/SL/TP lines, with optional pop-up and MT5 mobile push alerts. It never trades.
The Exness web terminal can't load custom indicators, so this is for Exness MetaTrader 5
(desktop, including the official Mac app):

1. In MT5: File → Open Data Folder → `MQL5/Indicators`, and copy `ClaudebotSMC.mq5` there.
2. Open it in MetaEditor (F4) and press Compile (F7).
3. Drag **Claudebot SMC** from the Navigator onto an M1 XAUUSD or BTCUSD chart.

## Backtest

Replays M1 history through the same signal and risk code. Results are in R (multiples of the
stop distance). The API serves a year of M1 history.

```bash
python -m backtest.run --symbol XAUUSD --api --days 30 --strategy both
python -m backtest.run --symbol XAUUSD --csv XAUUSD_M1.csv --trades-csv trades.csv
python -m backtest.run --symbol XAUUSD --api --days 30 --walk-forward   # tune on 20 days, test on 10
```

Fills are at the next bar's open, with the spread from `backtest.spread`. When a stop and a
target are both hit in the same bar, it assumes the stop.

## Journal

Every signal, the decision on it (placed / blocked + why / refused / failed /
unconfirmed), every order and
its closed P/L goes to `journal/journal.db` (SQLite). `python -m journal.export` writes
`signals.csv` and `orders.csv`.

### Unconfirmed orders

Each live order is saved as `pending` before it's sent. If its result is unclear (a timeout, a
crash, a 5xx error), the bot never resends it. It blocks new trades on that symbol, even after a
restart, and checks Exness using the operation ID if there is one, plus open positions and deal
history. It starts tracking the trade only if there's exactly one new trade with the same symbol,
side and volume, opened within 60 seconds of the order. With no operation ID, it treats the order
as not placed only if no possible match opened within 5 minutes. Exness doesn't return order
comments, so an identical trade you place by hand within that minute could be mistaken for the
bot's.

If it still can't tell, it alerts you and keeps the symbol blocked. Check Exness, then run one of
these with the venv active (`source venv/bin/activate`):

```
python -m journal.resolve                   # list unconfirmed orders
python -m journal.resolve 12 --ticket 345   # it was placed: track this position
python -m journal.resolve 12 --not-placed   # it wasn't placed: unblock the symbol
```

## Layout

```
bot/         main loop, engine, iMessage notifier
signals/     SMC swing, structure, sweep, FVG logic (pure Python)
risk/        risk guard, lot sizing, SAST sessions
execution/   dry-run and live executors and the mode checks
exness/      Exness Trader API client (Ed25519 signing, host discovery, rate limits)
journal/     SQLite journal and CSV export
backtest/    M1 replay
tests/       pytest suite (the API is faked; signing is checked against the docs' example)
```

Run the tests with `python -m pytest`.
