# SMT Expert V2 changes

## Added
- `smt_v2.py`: independent V2 signal modes and next-bar-open simulator.
- `analyze_v2.py`: NIFTY/BANKNIFTY/SENSEX experiments across trend, reversal and breakout modes and RR 1.0/1.2/1.5/2.0; chronological 70/30 train/test reporting.
- `dashboard_v2.py`: separate Streamlit research dashboard; does not launch the V1 live engine.
- `selftest_v2.py`: deterministic test of next-bar fill and conservative stop-first handling.
- `UpstoxFeed.history(...)`: chunked historical candle retrieval for V2 research.

## V1 preservation
- Existing V1 strategy, live engine, settings and dashboard logic were not rewritten.
- The only V1-adjacent source change is adding the separate `history()` method to `upstox_feed.py`.

## Validation performed
- Python compilation: passed for all source files.
- `selftest_v2.py`: passed.
- Synthetic-data smoke test of all three modes and train/test report generation: passed (synthetic data is not evidence of trading performance).
- Existing `selftest.py`: sections 1-5 passed, but section 6 failed at the existing assertion `BUY shown for a signal that was not taken`. This failure is in the V1 live/dashboard test path and was not changed, in order to preserve V1.

## Limitations
- The current tests use index OHLC candles. They do not model option-premium fills, theta, IV, bid/ask spread, option contract selection, brokerage or exchange charges.
- Upstox's actual historical depth depends on API plan and interval. A requested 36-month range may be rejected or unavailable; the downloader surfaces errors rather than fabricating data.
- No win-rate target is guaranteed. Treat out-of-sample results as validation evidence only, and paper trade before considering live use.
