# Code review and maintenance changes

## What changed in this package
- Replaced the outdated `selftest.py`, which called APIs that no longer exist (`smt.make_cfg`, `N.Notifier`, and the old trade-book interface), with offline smoke tests for the current modules.
- Added a deterministic test proving that `strategies.simulate()` fills a signal on the next candle's OPEN, as its own documentation promises.
- Added tests for the SMT signal-building/backtest pipeline and trade-ledger cursor persistence.
- Updated strategy-count documentation from 14/23 to the 24 strategies actually registered in `strategies.STRATEGIES`.
- Hardened `.gitignore` so `.env`, `upstox_keys.json`, Streamlit secrets, runtime state, and trade logs are not accidentally committed.
- Removed credential and runtime-data files from this shareable ZIP. Create your own local `.env` and, only if needed, `upstox_keys.json`.

## Validation performed
- All Python files passed `py_compile`.
- `python selftest.py` passed all 7 offline smoke checks.
- No live Upstox or Telegram calls were made.

## Important strategy caveats (not silently changed)
1. The `strategies.py` simulator explicitly enters at the next candle OPEN.
2. The older SMT-specific `smt_strategy.backtest()` enters at the signal candle CLOSE. The live engine confirms a signal after that candle closes, so the close-fill assumption may be optimistic. The older SMT backtest and live ledger should be reconciled to a next-available-price execution model before relying on its performance report.
3. The uploaded backtest report is only mildly positive overall (+11.1R, PF 1.08) with 19.9R maximum drawdown after the stated cost assumption. This is not strong evidence of a robust edge.
4. Index-point backtests do not fully model option bid/ask spread, theta decay, slippage, liquidity, or brokerage. Paper trade and validate with realistic option fills before risking capital.

## Credential safety
The original archive contained populated `.env` and `upstox_keys.json` files. Treat every credential in those files as exposed: rotate the Upstox token and Telegram bot token, then create fresh local files. Never upload those files or commit them to GitHub. The sanitized archive intentionally does not contain them.
