# Upstox V3 historical-candle fix

This patch changes only `upstox_feed.py`; V1 strategy files and V2 strategy logic are unchanged.

Changes:
- Uses the documented Upstox V3 REST unit spelling `minutes` only.
- Preserves the actual Upstox error code and request URL in failures (Authorization headers are not printed).
- Uses 28-day chunks for 1-15 minute history requests to remain within Upstox's one-month retrieval limit.

Run from the project folder:
```powershell
python -c "from upstox_feed import UpstoxFeed; import pandas as pd; d=UpstoxFeed().history('NSE','NIFTY',minutes=5,months=1); print(d.tail()); print('rows:',len(d))"
```

If it still fails, copy the full error including its `[UDAPI....]` code and URL. Do not share your access token.
