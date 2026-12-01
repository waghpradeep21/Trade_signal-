# SMT Live v5 - indices + MCX commodities + F&O stocks

Signals only. No orders are ever placed. Educational - paper trade first.

## Start in 3 steps
1. `pip install -r requirements.txt`
2. `streamlit run dashboard.py`  (Windows: double-click **run_dashboard.bat**)
3. Open the **Setup** page. Paste your keys once, press **Send a test message to my phone**. Done.
   Keys are saved in a `.env` file on your PC (see `.env.example`) and are **never displayed** on any page, log or error message.
   If you open the dashboard on your phone, also set a **Dashboard password** (Setup page) so nobody else on your Wi-Fi can use it.

Headless, no dashboard: `python smt_engine.py --feed upstox` (run **either** this **or** the dashboard, never both).

## What you get on Telegram (every trade, start to finish)
| Message | When |
|---|---|
| NEW TRADE - BUY CALL/PUT | candle closed with a signal: what to buy, premium, stop-loss, target, "do not chase" price |
| PROTECT YOUR TRADE | trade is +1R: move stop-loss to your buy price |
| EXIT NOW | live price touched stop-loss or target |
| TRADE CLOSED - PROFIT / LOSS / BREAK-EVEN | final result: points, R, option estimate, rupees per lot (if you set lot size), time held, today's totals |
| CATCH-UP | trades found after the engine was off or the feed was late (nothing is silently lost) |
| DAILY RESULT | after close: indices, commodities, stocks |

Stocks use the same messages. Sidebar -> "Telegram alerts for stocks": ALL / HIGH+MEDIUM / HIGH / OFF.
Option profit/loss is an **estimate** (index points x delta). Your real P&L depends on your fill, brokerage and charges.

## Why alerts were missing in v4 (found in your logs) and what changed
Your 06-Nov log: 16 trades, only 7 entry alerts, and nothing sent between 10:22 and 18:50 while the engine was not running.
* v4 only alerted trades from the last 1-2 candles. After a restart, PC sleep or slow feed, older trades were silently written to history.
* v4 kept alert memory in RAM, so every Streamlit reload / settings change forgot what had been sent.
* Names like `M&M` broke Telegram's HTML and the message was dropped without a trace.
* Non-watchlist stocks were scanned only every 30 min, so most stock signals expired before anyone looked.

v5: every trade is saved in `trade_ledger.json` the moment it is found, with "entry alerted / result alerted" flags.
A restart cannot lose or repeat an alert; gaps produce one CATCH-UP message; a late candle is re-checked every 10 s;
all text is escaped and falls back to plain text; every send is logged (Alerts page, `telegram_log.csv`); all stocks are scanned every 2nd candle
(`fast` = every candle), best stocks every candle, with an automatic guard for Upstox's 2000-calls/30-min limit.
**If the PC sleeps, no program can send alerts** - set Windows Sleep to *Never* during market hours.

## Why live log and backtest differed and what changed
* v4 re-simulated the whole day with the *current* OI walls on every candle, so a trade could move or appear twice (BANKNIFTY 06-Nov had two overlapping trades).
* The two also covered different days (live = days you ran it, backtest = ~4 weeks).
v5: a trade is **frozen** when signalled and then managed with exactly the backtest rules. `python selftest.py` proves the live ledger and `smt.backtest()` give
identical trades on the same candles. What can still differ: the OI-wall filter (no OI history exists for the backtest), days the engine was off, and small candle revisions.
**Results -> Compare live vs backtest** compares only the days your live log covers and tells you, trade by trade, why any row differs.
Your old `trade_history.csv` is imported automatically (marked *legacy*) and keeps working.

## Pages
Overview (status chips + today's trades + cards) | Trade Plans | Stocks | Results (Live / Backtest / Compare) | Alerts (delivery log + alert status of every trade) | Instrument | Setup (checklist, test message, keys, engine health)

## Files
dashboard.py, smt_engine.py, smt_scan.py, upstox_feed.py (counts API calls), smt_strategy.py + live_smt.py (unchanged), **new:** smt_book.py (trade ledger),
smt_notify.py (Telegram sender + all message texts), smt_settings.py (.env + saved settings), selftest.py.
Data files it creates: trade_ledger.json, trade_history.csv, live_signals.csv, telegram_log.csv, smt_settings.json, .env.

## Commodities - verify these
* Candles come from the nearest-expiry FUTURES contract. History restarts at each roll.
* MCX hours are 09:00-23:30 (entries 09:30-22:45, square-off 23:15); they shift with US daylight saving: check `_mcx()` in smt_strategy.py.
* Strike steps are defaults; the live chain's step wins when available. No option chain -> ticket falls back to point estimates.
* Lot sizes: set them in the sidebar (they change - check the exchange circular). Blank = no rupee amount shown.

## No alerts? Check in this order
1. Setup page: all three keys green? Press *Send a test message*. 2. Alerts page: any red FAILED row? 3. Was the PC awake and the program running?
4. Only ONE program running? 5. Sidebar: "Send Telegram alerts" ticked, stock alerts not OFF? 6. Overview chip "Data delayed"? (Upstox token expired / wrong.)

## Signals on the dashboard
A card shows **BUY** only for a signal on the last candle that the engine really took as a trade (the same one sent to Telegram). A signal that was skipped
(already in a trade, daily limit, stopped after losses) shows **Signal skipped + the reason**; when the market is closed it shows **Market closed**.
Stock signals show whether Telegram was sent, and if not, why.

## Live prices
Prices come from the Upstox LTP feed every **3 seconds** (change it in the sidebar: "Price refresh", 2-10 s) in their own thread, so a slow candle download can
never freeze them. The Overview shows "Live prices: updated N s ago" (red if older than 15 s). A red banner appears if Upstox rejects the token (401) or no data arrives.
**When the exchanges are closed (nights, Saturday, Sunday, holidays) prices cannot change** - the dashboard says so and shows the last traded price.
NSE/BSE trade Mon-Fri 09:15-15:30, MCX Mon-Fri 09:00-23:30 IST. Setup -> **Test live data now** makes one real Upstox request and shows the result.
Each refresh is ONE request for all instruments (about 600 per 30 min at 3 s); the stock scanner automatically slows down to stay under Upstox's 2000-per-30-min limit.

## Telegram error "the bot can't send messages to the bot"
The saved **chat id** is a bot's id (usually your own bot's number - the digits before the ":" in the token). Fix: open your bot in Telegram, press **Start**,
send it "hi", then on the Setup page press **Find my chat id** and click your chat. No need to look up or type any number.

## SMT Expert V2 (separate research dashboard)
V2 is an isolated research/backtest path. It does not start the V1 live engine, alter V1 settings, or place orders.

Run the V2 dashboard:
```bash
streamlit run dashboard_v2.py
```

Or run all three market experiments from PowerShell:
```powershell
python analyze_v2.py --feed upstox --months 6 --interval 5m
```

CSV mode:
```powershell
python analyze_v2.py --feed csv --interval 5m --csv "nifty=nifty_5m.csv,banknifty=banknifty_5m.csv,sensex=sensex_5m.csv"
```

V2 tests trend continuation, liquidity reversal and breakout separately at 1R, 1.2R, 1.5R and 2R. Signals are generated on closed bars and entries fill at the next bar open. If a stop and target are both touched in one candle, the stop is assumed first. Reports split dates chronologically into 70% training and 30% out-of-sample testing.

**Limitations:** results are based on index candles, not actual option premiums. The round-trip cost is an index-level proxy. Theta, implied volatility, option bid/ask spread, strike/expiry selection, brokerage and exchange charges are not modelled. Upstox historical availability can depend on API entitlement and interval; V2 reports API errors rather than claiming unavailable history was loaded. No 80% win rate is promised.

Check the deterministic V2 execution assumptions with:
```bash
python selftest_v2.py
```

## SMT Expert V3 Research Lab (new, isolated)
V3 adds a separate strategy research dashboard and does not alter V1/V2:
```bash
streamlit run dashboard_v3.py
```
See `SMT_V3_SETUP.md` for setup and limitations. V3 runs six independent index-candle experiments; it is not yet a historical CE/PE premium backtester and does not place orders.


## SMT Expert V3 options data downloader
The separate `dashboard_v3.py` includes an automatic Upstox 5-minute CE/PE historical downloader. It uses the V3 index signals to select relevant expiries/strikes, writes `data/options/options_5m.csv`, and feeds the Options Premium Lab. Expired-contract history requires Upstox Plus. See `UPSTOX_OPTIONS_DOWNLOADER.md` for setup and limitations.
