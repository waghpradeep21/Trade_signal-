"""Download historical 5-minute CE/PE candles for SMT Expert V3.

Research-only. Uses Upstox expired-instrument APIs (Upstox Plus required) for
expired contracts and Historical Candle V3 for currently active contracts.
No orders are placed. Tokens are read only from environment variables.
"""
from __future__ import annotations

import hashlib
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests

BASE = "https://api.upstox.com"
MARKET_KEYS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "SENSEX": "BSE_INDEX|SENSEX",
}
OUTPUT_COLUMNS = [
    "timestamp", "market", "expiry", "strike", "option_type",
    "open", "high", "low", "close", "volume", "oi",
    "instrument_key", "trading_symbol", "lot_size",
]


class UpstoxDownloadError(RuntimeError):
    pass


class UpstoxPlusRequired(UpstoxDownloadError):
    pass


class UpstoxOptionsDownloader:
    def __init__(self, token: str | None = None, cache_dir: str = "data_cache/options_5m",
                 pause_seconds: float = 0.25, session: requests.Session | None = None):
        token = token or os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN")
        if not token:
            raise UpstoxDownloadError(
                "Upstox token not found. Set UPSTOX_ANALYTICS_TOKEN or UPSTOX_ACCESS_TOKEN "
                "in your local environment or Streamlit secrets. Never paste it into chat."
            )
        token = token.strip().strip("\"'")
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        self.session = session or requests.Session()
        self.session.headers.update({"Accept": "application/json", "Authorization": f"Bearer {token}"})
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.pause_seconds = max(0.0, float(pause_seconds))
        self.logs: list[str] = []

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = BASE + path
        last_error = "unknown error"
        for attempt in range(5):
            try:
                response = self.session.get(url, params=params, timeout=30)
            except requests.RequestException as exc:
                last_error = str(exc)[:160]
                if attempt < 4:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise UpstoxDownloadError(f"Network request failed: {last_error}") from exc
            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                if attempt < 4:
                    time.sleep(min(2 ** attempt, 8))
                    continue
            try:
                body = response.json()
            except ValueError:
                raise UpstoxDownloadError(f"Upstox returned a non-JSON response (HTTP {response.status_code}).")
            if response.ok and body.get("status") == "success":
                if self.pause_seconds:
                    time.sleep(self.pause_seconds)
                return body
            errors = body.get("errors") or []
            err = errors[0] if errors and isinstance(errors[0], dict) else {}
            code = str(err.get("errorCode") or err.get("code") or "")
            message = str(err.get("message") or body.get("message") or body)[:240]
            if code == "UDAPI1149":
                raise UpstoxPlusRequired(
                    "Upstox expired-instruments API returned UDAPI1149: this endpoint requires Upstox Plus. "
                    "The expired CE/PE history cannot be downloaded on the current entitlement."
                )
            raise UpstoxDownloadError(f"Upstox API error HTTP {response.status_code} {code}: {message}")
        raise UpstoxDownloadError(f"Upstox request failed after retries ({last_error}).")

    @staticmethod
    def _expiry_list(body: dict) -> list[str]:
        data = (body.get("data") or [])
        if isinstance(data, dict):
            data = data.get("expiries") or data.get("expiry_dates") or []
        out = []
        for item in data:
            value = item.get("expiry") or item.get("expiry_date") if isinstance(item, dict) else item
            if value:
                try:
                    out.append(pd.Timestamp(value).date().isoformat())
                except Exception:
                    pass
        return sorted(set(out))

    @staticmethod
    def _contract_rows(body: dict) -> list[dict]:
        data = body.get("data") or []
        if isinstance(data, dict):
            data = data.get("contracts") or data.get("option_contracts") or []
        return [x for x in data if isinstance(x, dict)]

    def _get_expiries(self, underlying_key: str) -> list[str]:
        body = self._get("/v2/expired-instruments/expiries", {"instrument_key": underlying_key})
        return self._expiry_list(body)

    def _get_expired_contracts(self, underlying_key: str, expiry: str) -> list[dict]:
        body = self._get("/v2/expired-instruments/option/contract",
                         {"instrument_key": underlying_key, "expiry_date": expiry})
        return self._contract_rows(body)

    def _get_active_contracts(self, underlying_key: str) -> list[dict]:
        # Current active contracts are a separate endpoint and may include the nearest future expiry.
        body = self._get("/v2/option/contract", {"instrument_key": underlying_key})
        return self._contract_rows(body)

    def _candles_expired(self, contract_key: str, start: date, end: date) -> list:
        encoded = quote(contract_key, safe="")
        path = f"/v2/expired-instruments/historical-candle/{encoded}/5minute/{end.isoformat()}/{start.isoformat()}"
        return ((self._get(path).get("data") or {}).get("candles") or [])

    def _candles_active(self, contract_key: str, start: date, end: date) -> list:
        # Upstox V3 1–15 minute history is limited to one month per request.
        rows: list = []
        cursor = start
        encoded = quote(contract_key, safe="")
        while cursor <= end:
            chunk_end = min(end, cursor + timedelta(days=27))
            path = f"/v3/historical-candle/{encoded}/minutes/5/{chunk_end.isoformat()}/{cursor.isoformat()}"
            rows.extend(((self._get(path).get("data") or {}).get("candles") or []))
            cursor = chunk_end + timedelta(days=1)
        return rows

    @staticmethod
    def _normalise_candles(candles: list, market: str, contract: dict) -> pd.DataFrame:
        rows = []
        for c in candles:
            if not isinstance(c, (list, tuple)) or len(c) < 5:
                continue
            rows.append({
                "timestamp": c[0], "market": market,
                "expiry": contract.get("expiry"),
                "strike": contract.get("strike_price"),
                "option_type": str(contract.get("instrument_type", "")).upper(),
                "open": c[1], "high": c[2], "low": c[3], "close": c[4],
                "volume": c[5] if len(c) > 5 else None,
                "oi": c[6] if len(c) > 6 else None,
                "instrument_key": contract.get("instrument_key"),
                "trading_symbol": contract.get("trading_symbol"),
                "lot_size": contract.get("lot_size"),
            })
        return pd.DataFrame(rows, columns=OUTPUT_COLUMNS)

    @staticmethod
    def _contract_expiry(contract: dict) -> str | None:
        try:
            return pd.Timestamp(contract.get("expiry")).date().isoformat()
        except Exception:
            return None

    def download(self, index_trades: pd.DataFrame, markets: list[str], *, months: int = 6,
                 strike_band_steps: int = 0, output_csv: str = "data/options/options_5m.csv",
                 progress=None) -> tuple[pd.DataFrame, list[str]]:
        """Download only contracts needed by V3 index signals, plus optional adjacent strikes.

        For each signal the downloader finds the first available expiry on/after the signal date,
        then selects the nearest listed strike (and optional neighbouring strike steps). Both CE
        and PE contracts are downloaded for each selected strike.
        """
        if index_trades is None or index_trades.empty:
            raise UpstoxDownloadError("Run the V3 Index Research Lab first; no index signal trades are available.")
        if months < 1 or months > 6:
            raise ValueError("Expired expiry discovery currently supports a maximum of six months.")
        if strike_band_steps < 0 or strike_band_steps > 5:
            raise ValueError("Strike band must be between 0 and 5 steps.")
        trades = index_trades.copy()
        if "entry_time" not in trades or "entry" not in trades:
            raise UpstoxDownloadError("V3 index trades must contain entry_time and entry columns.")
        trades["entry_time"] = pd.to_datetime(trades["entry_time"], errors="coerce")
        trades["market"] = trades["market"].astype(str).str.upper()
        trades["entry"] = pd.to_numeric(trades["entry"], errors="coerce")
        trades = trades.dropna(subset=["entry_time", "entry"])
        today = pd.Timestamp.now(tz="Asia/Kolkata").date()
        end_date = min(today - timedelta(days=1), trades.entry_time.max().date())
        start_date = max(today - timedelta(days=30 * months), trades.entry_time.min().date())
        if start_date > end_date:
            raise UpstoxDownloadError("No completed index signals found in the selected historical window.")
        trades = trades[(trades.entry_time.dt.date >= start_date) & (trades.entry_time.dt.date <= end_date)]
        selected_markets = [m.upper() for m in markets if m.upper() in MARKET_KEYS]
        if not selected_markets:
            raise UpstoxDownloadError("Select at least one supported market.")

        self.logs = [f"Window: {start_date} to {end_date} | 5-minute candles | strike band ±{strike_band_steps} steps"]
        all_contracts: list[tuple[str, dict]] = []
        for market in selected_markets:
            mt = trades[trades.market == market]
            if mt.empty:
                self.logs.append(f"{market}: no V3 signals in the selected date window; skipped.")
                continue
            underlying = MARKET_KEYS[market]
            # This is the entitlement gate. The expired endpoints are Plus-only.
            expired_dates = self._get_expiries(underlying)
            try:
                active_contracts = self._get_active_contracts(underlying)
            except UpstoxDownloadError as exc:
                self.logs.append(f"{market}: active contracts not available ({exc}).")
                active_contracts = []
            by_expiry: dict[str, list[dict]] = {}
            for expiry in expired_dates:
                if start_date.isoformat() <= expiry <= today.isoformat():
                    rows = self._get_expired_contracts(underlying, expiry)
                    by_expiry[expiry] = rows
            for c in active_contracts:
                exp = self._contract_expiry(c)
                if exp:
                    by_expiry.setdefault(exp, []).append(c)
            # Deduplicate contracts and retain valid CE/PE records.
            for exp, rows in list(by_expiry.items()):
                uniq = {}
                for c in rows:
                    cexp = self._contract_expiry(c)
                    typ = str(c.get("instrument_type", "")).upper()
                    key = c.get("instrument_key")
                    if cexp == exp and typ in {"CE", "PE"} and key:
                        uniq[key] = c
                by_expiry[exp] = list(uniq.values())
            available_expiries = sorted(by_expiry)
            if not available_expiries:
                self.logs.append(f"{market}: Upstox returned no expiries/contracts in the requested period.")
                continue

            needed: dict[str, set[float]] = {}
            for _, tr in mt.iterrows():
                entry_day = tr.entry_time.date().isoformat()
                future = [x for x in available_expiries if x >= entry_day]
                if not future:
                    continue
                exp = future[0]
                rows = by_expiry[exp]
                strikes = sorted({float(c["strike_price"]) for c in rows if c.get("strike_price") is not None})
                if not strikes:
                    continue
                nearest_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - float(tr.entry)))
                lo = max(0, nearest_idx - strike_band_steps)
                hi = min(len(strikes), nearest_idx + strike_band_steps + 1)
                needed.setdefault(exp, set()).update(strikes[lo:hi])
            count_market = 0
            for exp, strikes in needed.items():
                for c in by_expiry[exp]:
                    if c.get("strike_price") is not None and float(c["strike_price"]) in strikes and str(c.get("instrument_type", "")).upper() in {"CE", "PE"}:
                        all_contracts.append((market, c))
                        count_market += 1
            self.logs.append(f"{market}: {len(available_expiries)} expiry dates checked; {count_market} CE/PE contracts selected from V3 signals.")

        # Contract-level cache lets long runs resume safely after interruption.
        contract_map = {}
        for market, c in all_contracts:
            contract_map[(market, c["instrument_key"])] = c
        contracts = list(contract_map.items())
        if not contracts:
            raise UpstoxDownloadError("No option contracts matched the selected V3 signals. Check signal dates, markets and Upstox contract coverage.")
        frames = []
        cache_hits = 0
        output_path = Path(output_csv)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        cache_start = start_date.isoformat()
        cache_end = end_date.isoformat()
        for i, ((market, key), contract) in enumerate(contracts, start=1):
            digest = hashlib.sha1(f"{market}|{key}|{cache_start}|{cache_end}".encode()).hexdigest()[:16]
            cache_file = self.cache_dir / f"{digest}.csv"
            if cache_file.exists():
                try:
                    frame = pd.read_csv(cache_file)
                    cache_hits += 1
                except Exception:
                    cache_file.unlink(missing_ok=True)
                    frame = pd.DataFrame()
            else:
                frame = pd.DataFrame()
            if frame.empty:
                expiry = pd.Timestamp(contract["expiry"]).date()
                if expiry < today:
                    candles = self._candles_expired(key, start_date, min(end_date, expiry))
                else:
                    # Active contract V3 minute history has a one-month maximum window.
                    active_start = max(start_date, today - timedelta(days=30))
                    active_end = min(end_date, today - timedelta(days=1))
                    candles = self._candles_active(key, active_start, active_end) if active_start <= active_end else []
                frame = self._normalise_candles(candles, market, contract)
                if not frame.empty:
                    frame.to_csv(cache_file, index=False)
            if not frame.empty:
                frames.append(frame)
            if progress:
                progress(i / len(contracts), f"Downloading option contracts {i}/{len(contracts)} — {market}")
        if not frames:
            raise UpstoxDownloadError("Upstox returned zero candles for the selected contracts.")
        result = pd.concat(frames, ignore_index=True)
        result["timestamp"] = pd.to_datetime(result["timestamp"], errors="coerce")
        # Keep exchange-local wall-clock timestamps exactly as Upstox returned them.
        result = result.dropna(subset=["timestamp"])
        result = result.sort_values(["market", "expiry", "strike", "option_type", "timestamp"])
        result = result.drop_duplicates(["timestamp", "market", "expiry", "strike", "option_type"], keep="last")
        result["timestamp"] = result["timestamp"].map(lambda x: x.isoformat())
        result.to_csv(output_path, index=False)
        self.logs.append(f"Saved {len(result):,} candles from {len(contracts):,} contracts to {output_path}.")
        self.logs.append(f"Contract cache reused: {cache_hits:,}. Bid/ask are not provided by these OHLC endpoints; V3 uses its fallback spread estimate.")
        return result, self.logs
