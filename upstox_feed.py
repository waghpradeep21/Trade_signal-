"""
upstox_feed.py -- Upstox API data feed (candles + option-chain OI walls) for the SMT strategy. FREE data, read-only.

One-time setup:
  1. Open an Upstox account, go to the Upstox Developer Apps page -> "Analytics" tab -> Generate Token.
     (Analytics Token = valid 1 year, read-only, no daily login, covers Historical Data + Option Chain.
      It cannot place orders - which is what we want.)
  2. Save it as an environment variable:
        Windows (cmd):   setx UPSTOX_ANALYTICS_TOKEN "your_token_here"     (then reopen the terminal)
        Mac/Linux:       export UPSTOX_ANALYTICS_TOKEN="your_token_here"
  3. pip install requests pandas numpy

Endpoints (from Upstox docs):
  GET /v3/historical-candle/{key}/{unit}/{interval}/{to_date}/{from_date}   past days
  GET /v3/historical-candle/intraday/{key}/{unit}/{interval}                today
  GET /v2/option/chain?instrument_key=..&expiry_date=..                     OI per strike
Instrument keys: NSE_INDEX|Nifty 50, BSE_INDEX|SENSEX, stocks NSE_EQ|<ISIN> (auto-looked-up, or put your own in upstox_keys.json).
"""
from __future__ import annotations

import gzip
import io
import json
import os
import re
import time
from collections import deque
from datetime import date, timedelta
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests

IST = "Asia/Kolkata"
BASE = "https://api.upstox.com"
MASTER_URL = "https://assets.upstox.com/market-quote/instruments/exchange/{ex}.json.gz"
SESSIONS = {"NSE": (9 * 60 + 20, 15 * 60 + 30), "BSE": (9 * 60 + 20, 15 * 60 + 30), "MCX": (9 * 60 + 5, 23 * 60 + 30)}   # minutes (IST) in which today's candles must exist
KEYS_FILE = "upstox_keys.json"
INDEX_KEYS = {("NSE", "NIFTY"): "NSE_INDEX|Nifty 50", ("BSE", "SENSEX"): "BSE_INDEX|SENSEX",
              ("NSE", "BANKNIFTY"): "NSE_INDEX|Nifty Bank"}


class UpstoxError(RuntimeError):
    pass


class UpstoxFeed:
    def __init__(self, token: str | None = None, session=None):
        token = token or os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN")
        if not token:
            raise RuntimeError("Set UPSTOX_ANALYTICS_TOKEN (Upstox Developer Apps -> Analytics -> Generate Token)")
        self.s = session or requests.Session()
        # clean copy/paste damage: spaces, line breaks, quotes, a leading "Bearer "
        token = token.strip().strip("\"'").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        self.s.headers.update({"Accept": "application/json", "Authorization": f"Bearer {token}"})
        self._keys: dict[str, str] = {}
        self.calls: deque = deque(maxlen=6000)     # timestamps of every API request (for the rate-limit diagnostics)
        self._hist_cache: dict = {}       # (key, minutes) -> (date, rows, fetched_at): past days rarely change
        self._exp_cache: dict = {}
        self._master: dict[str, list] = {}     # exchange -> instrument master rows (downloaded once, public file)
        self._fut_cache: dict = {}             # (exchange, name) -> (date, instrument_key)
        if os.path.exists(KEYS_FILE):
            try:
                self._keys = json.load(open(KEYS_FILE))
            except (ValueError, OSError):
                pass

    # ------------------------------------------------------------ http
    def requests_in(self, seconds: int) -> int:
        cut = time.time() - seconds
        return sum(1 for t in list(self.calls) if t >= cut)

    def _get(self, url: str, params: dict | None = None, retries: int = 3) -> dict:
        err = "unknown"
        for attempt in range(retries):
            self.calls.append(time.time())
            try:
                r = self.s.get(url, params=params, timeout=15)
            except requests.RequestException as e:
                err = str(e)[:100]
                time.sleep(1.5)
                continue
            if r.status_code == 429:                       # rate limited -> back off
                err = "HTTP 429 rate limit"
                if attempt + 1 >= retries:
                    break
                time.sleep(2 * (attempt + 1))
                continue
            try:
                body = r.json()
            except ValueError:
                raise UpstoxError(f"HTTP {r.status_code}: non-JSON reply")
            if r.status_code == 200 and body.get("status") == "success":
                return body
            msg = (body.get("errors") or [{}])[0].get("message") if isinstance(body, dict) else None
            raise UpstoxError(f"HTTP {r.status_code}: {msg or str(body)[:120]}")
        raise UpstoxError(f"request failed ({err})")

    # ------------------------------------------------------------ instrument keys
    def _load_master(self, exchange: str) -> list:
        if exchange not in self._master:
            raw = self.s.get(MASTER_URL.format(ex=exchange), timeout=60, headers={"Authorization": ""}).content   # public file, no auth
            self._master[exchange] = json.load(io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(raw)), encoding="utf-8"))
        return self._master[exchange]

    def _mcx_future_key(self, name: str) -> str:
        """MCX commodity candles come from the NEAREST live FUTURES contract (the contract rolls, so this is looked up daily).
        Exact underlying match: CRUDEOIL does not pick CRUDEOILM (mini), options are ignored, expired contracts are ignored."""
        today = pd.Timestamp.now(tz=IST).date()
        c = self._fut_cache.get(("MCX", name))
        if c and c[0] == today:
            return c[1]
        best = None
        for x in self._load_master("MCX"):
            if (x.get("segment") != "MCX_FO" or x.get("instrument_type") != "FUT"
                    or str(x.get("underlying_symbol", "")).upper() != name.upper() or not x.get("expiry")):
                continue
            exp = pd.Timestamp(int(x["expiry"]), unit="ms", tz="UTC").tz_convert(IST).date()
            if exp >= today and (best is None or exp < best[0]):
                best = (exp, x["instrument_key"])
        if best is None:
            raise UpstoxError(f"{name}: no live MCX futures contract found in the Upstox instrument file")
        self._fut_cache[("MCX", name)] = (today, best[1])
        return best[1]

    def instrument_key(self, exchange: str, name: str) -> str:
        if (exchange, name) in INDEX_KEYS:
            return INDEX_KEYS[(exchange, name)]
        if exchange == "MCX":
            return self._mcx_future_key(name)
        cache_id = f"{exchange}:{name}"
        if cache_id not in self._keys:
            rows = self._load_master("NSE")
            hit = next((x for x in rows if x.get("segment") == "NSE_EQ" and x.get("trading_symbol") == name), None)
            if not hit:
                raise UpstoxError(f"{name}: no NSE_EQ instrument found; add it to {KEYS_FILE} as "
                                  f'{{"{cache_id}": "NSE_EQ|<ISIN>"}}')
            self._keys[cache_id] = hit["instrument_key"]
            try:
                json.dump(self._keys, open(KEYS_FILE, "w"), indent=1)
            except OSError:
                pass
        return self._keys[cache_id]

    # ------------------------------------------------------------ candles
    def _candle_rows(self, make_url) -> list:
        """Docs show unit 'minutes' (REST) and 'minute' (SDK) - try both."""
        last = None
        for unit in ("minutes", "minute"):
            try:
                return self._get(make_url(unit))["data"].get("candles") or []
            except UpstoxError as e:
                last = e
        raise last

    def bars(self, exchange: str, name: str, minutes: int = 5, days: int = 7, strict: bool = True) -> pd.DataFrame:
        """Past days + today's candles (incl. the forming one) -> DataFrame for smt_strategy."""
        key = quote(self.instrument_key(exchange, name), safe="")
        today = pd.Timestamp.now(tz=IST).date()
        frm, to = today - timedelta(days=days), today - timedelta(days=1)
        ck = (key, minutes, days)
        cached = self._hist_cache.get(ck)
        if cached and cached[0] == today and time.time() - cached[2] < 1800:
            hist = cached[1]                                # history cached -> live refresh = ONE fast request
        else:
            hist = self._candle_rows(lambda u: f"{BASE}/v3/historical-candle/{key}/{u}/{minutes}/{to}/{frm}")
            self._hist_cache[ck] = (today, hist, time.time())
        now = pd.Timestamp.now(tz=IST)
        lo_m, hi_m = SESSIONS.get(exchange, SESSIONS["NSE"])
        in_session = now.weekday() < 5 and lo_m <= now.hour * 60 + now.minute <= hi_m
        try:
            intra = self._candle_rows(lambda u: f"{BASE}/v3/historical-candle/intraday/{key}/{u}/{minutes}")
        except UpstoxError as e:
            if in_session:                                  # market should be open: do NOT silently show yesterday's data
                raise UpstoxError(f"today's candles failed: {e}")
            intra = []                                      # weekend / before open
        if in_session and not intra and strict:
            raise UpstoxError("Upstox has no candles for today yet (market holiday? or feed delay)")
        rows = [r[:7] + [0] * (7 - len(r)) for r in (hist + intra)]
        if not rows:
            raise UpstoxError("Upstox returned no candles")
        df = pd.DataFrame(rows, columns=["datetime", "open", "high", "low", "close", "volume", "oi"])
        df["datetime"] = pd.to_datetime(df["datetime"], utc=True).dt.tz_convert(IST)
        df = df.drop_duplicates("datetime").set_index("datetime").sort_index()      # API returns newest first
        for c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["volume"] = df["volume"].fillna(0)
        return df

    # ------------------------------------------------------------ live price (one call for all symbols)
    def ltp(self, pairs: list[tuple[str, str]]) -> dict:
        """pairs = [(exchange, name), ...] -> {(exchange, name): last_price}"""
        keys = [self.instrument_key(e, n) for e, n in pairs]
        body = self._get(f"{BASE}/v2/market-quote/ltp", params={"instrument_key": ",".join(keys)}, retries=1)
        out = {}
        for k, v in (body.get("data") or {}).items():
            tok = v.get("instrument_token")
            for pair, key in zip(pairs, keys):
                if tok == key or k == key.replace("|", ":"):
                    out[pair] = float(v["last_price"])
        return out

    # ------------------------------------------------------------ nearest option expiry
    def nearest_expiry(self, exchange: str, name: str) -> str | None:
        key = self.instrument_key(exchange, name)
        today = pd.Timestamp.now(tz=IST).date()
        c = self._exp_cache.get(key)
        if c and c[0] == today:
            return c[1]
        body = self._get(f"{BASE}/v2/option/contract", params={"instrument_key": key})
        exps = sorted({str(x.get("expiry"))[:10] for x in (body.get("data") or [])
                       if re.match(r"^\d{4}-\d{2}-\d{2}", str(x.get("expiry") or ""))})
        exps = [e for e in exps if e >= str(today)]
        exp = exps[0] if exps else None
        self._exp_cache[key] = (today, exp)
        return exp

    # ------------------------------------------------------------ option chain -> OI walls
    def walls(self, exchange: str, name: str) -> dict:
        """Highest Call OI at/above spot = call wall; highest Put OI at/below spot = put wall."""
        is_stock = (exchange, name) not in INDEX_KEYS
        try:
            expiry_arg = self.nearest_expiry(exchange, name)      # real nearest expiry date (BANKNIFTY has no weeklies)
        except UpstoxError:
            expiry_arg = None
        body = self._get(f"{BASE}/v2/option/chain",
                         params={"instrument_key": self.instrument_key(exchange, name),
                                 "expiry_date": expiry_arg or ("current_month" if is_stock else "current_week")})
        data = body.get("data") or []
        if not data:
            raise UpstoxError("empty option chain")
        spot = float(data[0]["underlying_spot_price"])
        oi = lambda x, side: float(((x.get(side) or {}).get("market_data") or {}).get("oi") or 0)
        ce = {float(x["strike_price"]): oi(x, "call_options") for x in data}
        pe = {float(x["strike_price"]): oi(x, "put_options") for x in data}
        above = {k: v for k, v in ce.items() if k >= spot}
        below = {k: v for k, v in pe.items() if k <= spot}
        top = lambda dct, n=3: sorted(dct, key=dct.get, reverse=True)[:n]
        ks = sorted(ce)
        ltp_of = lambda x, side: float(((x.get(side) or {}).get("market_data") or {}).get("ltp") or 0)
        chain = {float(x["strike_price"]): (ltp_of(x, "call_options"), ltp_of(x, "put_options")) for x in data}
        return dict(spot=spot, chain=chain, expiry=str(data[0].get("expiry", "-")), source="Upstox live",
                    call_wall=top(above, 1)[0] if above else 0.0, put_wall=top(below, 1)[0] if below else 0.0,
                    call_top3=top(above), put_top3=top(below),
                    pcr=round(sum(pe.values()) / max(sum(ce.values()), 1), 2),
                    step=int(min(np.diff(ks))) if len(ks) > 1 else None,
                    fetched=pd.Timestamp.now(tz=IST))
