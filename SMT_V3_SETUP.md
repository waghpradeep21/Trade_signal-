# SMT Expert V3 Research Setup

## Safety and compatibility
- `dashboard.py` (existing V1 live dashboard) is not changed.
- `dashboard_v2.py` and its V2 engine are not changed.
- V3 runs separately and never places orders.
- Keep `.env`, Upstox tokens and `.streamlit/secrets.toml` private. Never upload secrets.

## Run on Windows
1. Extract the ZIP into a new folder (do not overwrite your current V1 folder).
2. Open PowerShell in the extracted `trading_guide-main` folder.
3. Install packages: `pip install -r requirements.txt`
4. Set your existing Upstox analytics token in the environment, or use the same secure local secrets setup already configured for V2.
5. Start V3: `streamlit run dashboard_v3.py`
6. V1 remains: `streamlit run dashboard.py` (run separately; avoid duplicate live engines if Telegram is enabled).

## V3 experiments
- E01 trend pullback (VWAP + EMA + higher-timeframe trend)
- E02 15-minute opening-range breakout
- E03 VWAP stretch fade / reversal
- E04 Bollinger squeeze breakout
- E05 SMC liquidity sweep + CHoCH
- E06 regime switch: trend pullback in directional regimes, mean reversion in quiet regimes, skip middle regime

Signals are computed on closed 5-minute candles. Entry is next candle open. Stop/target same-candle ambiguity is stop-first. Breakeven at +1R; intraday square-off; daily trade and loss limits. Train/OOS split is chronological by trading date. Summary includes market, strategy, sample, trades, win rate, average net R, net R, profit factor and max drawdown.

## Data caveat — important
The V3 index results are **index-direction research**, not actual CE/PE premium returns. The configured bps cost is an index-level proxy, not brokerage + option spread + slippage. Do not deploy from these reports. Use the Options Premium Lab downloader below to retrieve actual option-contract OHLC candles before evaluating option P&L.

## CSV mode
Provide 5-minute underlying candles with datetime, open, high, low, close and volume columns. Map files in the sidebar, e.g. `nifty=nifty.csv,banknifty=banknifty.csv`. Timestamps must be parseable and represent India market time. Use complete sessions; partial sessions are filtered by the existing loader.

## Workflow
1. Run all three markets (NIFTY, BANKNIFTY and SENSEX) over 12–36 months if Upstox entitlement permits.
2. Keep the 30% chronological OOS untouched while iterating on training data.
3. Compare all experiments; do not choose a parameter only because its test-set result is highest.
4. Add rolling walk-forward folds and verify enough independent trades before concluding.
5. Only after premium-level OOS validation, paper trade. Live order execution is deliberately not included.

## V3.1 options premium lab
The Options Premium Lab is a separate research section below the index experiments. It reuses the index signal timestamps and maps LONG to CE and SHORT to PE. It then selects the nearest available expiry and the available strike closest to the index entry price. Premium stop and target are calculated independently from the option entry premium; the index signal exit time is the maximum holding horizon. If both premium stop and target are touched in one candle, stop is assumed first.

You can either upload a historical option CSV or use the **Automatic Upstox 5-minute CE/PE CSV downloader** in the V3 dashboard. Run the Index Research Lab first; the downloader uses those index signals to find the nearest expiry and nearest listed strike for each signal, then downloads both CE and PE at the selected strike. Default strike band is zero extra strikes; adding neighbouring strikes increases API calls. The output is saved to `data/options/options_5m.csv` and can be downloaded from the dashboard.

The required CSV columns are `timestamp, market, expiry, strike, option_type, open, high, low, close`. The downloader also writes `volume, oi, instrument_key, trading_symbol, lot_size`. Market values are `NIFTY`, `BANKNIFTY`, or `SENSEX`; option type is `CE` or `PE`. Option candle timestamps are preserved as returned by Upstox; the engine still requires exact matches with index signal entry timestamps.

Enter the current lot size for each market from the applicable exchange contract specification. The charges input is a user-editable all-in round-trip estimate per lot, not a verified broker fee calculation. If bid/ask is present and selected, the engine uses ask for entry and bid for time-horizon exits; otherwise it applies the configured spread estimate. Premium stop/target fills are conservative OHLC assumptions, not tick-level fills.

**Important limitations:** Upstox expired-instruments APIs require an Upstox Plus entitlement (`UDAPI1149` means access is unavailable). Upstox documents expiry discovery as covering up to six months of historical expiries. The downloader checks Plus access and stops with a clear message if unavailable. It downloads only contracts required by V3 signal dates/strikes, not the entire option chain. The OHLC endpoints do not provide historical bid/ask; the backtest uses the configured fallback spread unless quotes are supplied separately. Current active-contract history is fetched through Historical Candle V3 in one-month chunks. Verify contract coverage, expiry calendar, lot size, actual charges and quote quality before relying on results. This remains research-only; no live orders are placed.
