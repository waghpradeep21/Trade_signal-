# Upstox 5-minute CE/PE history downloader (SMT Expert V3)

## What it does
- Runs only inside the separate V3 research dashboard; it does not modify the V1 live dashboard or place orders.
- Checks Upstox expired-instrument API access before downloading.
- Uses the V3 index signal trades to choose the first available expiry on/after each signal date.
- Selects the closest listed strike to the V3 index entry price. By default it downloads both CE and PE for that strike. You can add one to three neighbouring strike steps in the dashboard if you want a wider comparison.
- Downloads 5-minute OHLC, volume and open interest, then writes `data/options/options_5m.csv` in the `options_lab.py` schema.
- Caches each contract's result under `data_cache/options_5m/` so a rerun can resume without re-fetching completed contracts.

## Account entitlement
The Upstox **Get Expiries**, **Get Expired Option Contracts**, and **Get Expired Historical Candle Data** endpoints are restricted to Upstox Plus. If the API returns `UDAPI1149`, your current account/token cannot access expired option history. The dashboard displays this clearly. It cannot recover six months of expired CE/PE candles without that API entitlement or another licensed historical options data source.

Upstox documents Get Expiries as returning historical expiries covering up to six months. The downloader limits its expired-history window to six months. Active contracts are discovered through the regular option-contract endpoint and their 5-minute history is fetched through Historical Candle V3; Upstox limits V3 minute requests to one month per request.

## Run on Windows
1. Open PowerShell in the extracted `trading_guide-main` folder.
2. Install dependencies: `pip install -r requirements.txt`.
3. Set the same local Upstox read-only token already used by V3. Example for the current PowerShell window:
   ```powershell
   $env:UPSTOX_ANALYTICS_TOKEN = "YOUR_TOKEN"
   ```
   You may instead use `UPSTOX_ACCESS_TOKEN` or your existing local Streamlit secrets. Never put the token in Python source, CSV, GitHub, screenshots, or chat.
4. Start the separate V3 research dashboard:
   ```powershell
   streamlit run dashboard_v3.py
   ```
5. Run the Index Research Lab for NIFTY, BANKNIFTY and SENSEX first.
6. Expand **Automatic Upstox 5-minute CE/PE CSV downloader** and click **Check Upstox access and download options CSV**.
7. If access is available, download `options_5m_upstox.csv` or use the data already loaded in the Options Premium Lab. Enter current lot sizes and run the actual premium backtest.

## Output schema
Required by `options_lab.py`:
`timestamp, market, expiry, strike, option_type, open, high, low, close`

Additional downloader fields:
`volume, oi, instrument_key, trading_symbol, lot_size`

The endpoint's OHLC candle response does not include historical bid/ask. Therefore the options backtest applies its configured fallback spread unless you add trustworthy bid/ask data separately. The all-in charges input remains a user estimate, not an Upstox contract-note calculation.

## Important research limitations
- This is signal-driven contract collection, not a full historical option-chain archive. It fetches contracts needed for V3 signal dates and their nearest listed strikes, not every strike for every expiry.
- Exact timestamp alignment is required by the existing options backtest. If Upstox option candles do not exist at the V3 index entry timestamp, that signal will be listed as skipped.
- Strike selection is nearest to the index signal entry price, not a delta, premium, liquidity, or moneyness filter.
- OHLC fills are not tick-level executable fills. Same-candle stop/target ambiguity remains stop-first.
- Validate downloaded rows, expiry/strike mapping, current lot sizes, charges and out-of-sample results. Do not connect this research tool to live order placement.
