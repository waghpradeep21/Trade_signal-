"""Historical CE/PE premium backtest engine for SMT Expert V3.

Input is user-supplied historical option OHLC CSV. No orders are placed.
Required columns: timestamp, market, expiry, strike, option_type, open, high, low, close.
Optional columns: bid, ask, volume. option_type must be CE or PE.
"""
from __future__ import annotations
import numpy as np
import pandas as pd

REQUIRED = {"timestamp", "market", "expiry", "strike", "option_type", "open", "high", "low", "close"}


def prepare_options(raw: pd.DataFrame) -> pd.DataFrame:
    missing = REQUIRED - set(raw.columns)
    if missing:
        raise ValueError("Options CSV is missing required columns: " + ", ".join(sorted(missing)))
    d = raw.copy()
    d["timestamp"] = pd.to_datetime(d["timestamp"], errors="coerce")
    if getattr(d["timestamp"].dt, "tz", None) is not None:
        d["timestamp"] = d["timestamp"].dt.tz_localize(None)  # preserve exchange-local clock time
    d["expiry"] = pd.to_datetime(d["expiry"], errors="coerce").dt.normalize()
    d["market"] = d["market"].astype(str).str.strip().str.upper()
    d["option_type"] = d["option_type"].astype(str).str.strip().str.upper()
    for c in ["strike", "open", "high", "low", "close"]:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    if "bid" in d: d["bid"] = pd.to_numeric(d["bid"], errors="coerce")
    if "ask" in d: d["ask"] = pd.to_numeric(d["ask"], errors="coerce")
    d = d.dropna(subset=["timestamp", "expiry", "strike", "open", "high", "low", "close"])
    d = d[d.option_type.isin(["CE", "PE"]) & (d.expiry.dt.date >= d.timestamp.dt.date)]
    d = d.sort_values("timestamp").drop_duplicates(["timestamp", "market", "expiry", "strike", "option_type"], keep="last")
    if d.empty:
        raise ValueError("No valid CE/PE option candles remain after validation.")
    return d


def _stats(x: pd.DataFrame) -> dict:
    if x.empty:
        return {"trades": 0, "win_rate_pct": np.nan, "gross_pnl_inr": 0.0, "net_pnl_inr": 0.0,
                "avg_net_pnl_inr": np.nan, "profit_factor": np.nan, "max_drawdown_inr": 0.0}
    z = x.sort_values("entry_time").net_pnl_inr.astype(float)
    gains, losses = z[z > 0].sum(), -z[z < 0].sum()
    eq = z.cumsum(); peak = eq.cummax().clip(lower=0)
    return {"trades": len(x), "win_rate_pct": float((z > 0).mean() * 100),
            "gross_pnl_inr": float(x.gross_pnl_inr.sum()), "net_pnl_inr": float(z.sum()),
            "avg_net_pnl_inr": float(z.mean()),
            "profit_factor": float(gains / losses) if losses else (np.inf if gains else np.nan),
            "max_drawdown_inr": float((peak - eq).max())}


def backtest_options(index_trades: pd.DataFrame, options_raw: pd.DataFrame, *, lot_sizes: dict[str, int],
                     lots: int = 1, stop_pct: float = 0.25, reward_risk: float = 2.0,
                     charges_per_lot_roundtrip: float = 80.0, spread_pct: float = 0.5,
                     use_bid_ask: bool = True) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Translate LONG index signals to CE and SHORT signals to PE, then trade premium OHLC.

    Entry is at the option candle open at the index signal's already-confirmed entry_time.
    Premium stop/target are independently defined from option entry premium. If both hit in
    one candle, stop is assumed first. The index trade exit_time is a maximum holding horizon.
    Costs are an editable all-in estimate per lot round trip; spread_pct is a fallback when
    bid/ask are unavailable. This is not a broker fee calculator.
    """
    if index_trades.empty: raise ValueError("No index signal trades were supplied.")
    if lots < 1 or stop_pct <= 0 or reward_risk <= 0: raise ValueError("Lots, stop %, and reward/risk must be positive.")
    opt = prepare_options(options_raw)
    it = index_trades.copy()
    it["entry_time"] = pd.to_datetime(it["entry_time"])
    it["exit_time"] = pd.to_datetime(it["exit_time"])
    if getattr(it["entry_time"].dt, "tz", None) is not None:
        it["entry_time"] = it["entry_time"].dt.tz_localize(None)
        it["exit_time"] = it["exit_time"].dt.tz_localize(None)
    it["market"] = it["market"].astype(str).str.upper()
    rows, skipped = [], []
    for _, tr in it.iterrows():
        market = tr.market
        if market not in lot_sizes or not lot_sizes[market]:
            skipped.append({"market": market, "entry_time": tr.entry_time, "reason": "Missing lot size"}); continue
        typ = "CE" if str(tr.side).upper() == "LONG" else "PE"
        pool = opt[(opt.market == market) & (opt.option_type == typ) & (opt.expiry >= tr.entry_time.normalize())]
        if pool.empty:
            skipped.append({"market": market, "entry_time": tr.entry_time, "reason": "No matching market/type/valid expiry"}); continue
        expiry = pool.expiry.min()
        pool = pool[pool.expiry == expiry]
        strike = float(pool.strike.iloc[(pool.strike - float(tr.entry)).abs().argmin()])
        contract = pool[pool.strike == strike].sort_values("timestamp")
        entry_rows = contract[contract.timestamp == tr.entry_time]
        if entry_rows.empty:
            skipped.append({"market": market, "entry_time": tr.entry_time, "reason": "No exact option candle at signal entry time"}); continue
        e = entry_rows.iloc[0]
        # Bid/ask quotes are used only when both are valid at the corresponding candle.
        has_quotes = use_bid_ask and "ask" in contract.columns and "bid" in contract.columns
        quoted_entry = float(e.ask) if has_quotes and pd.notna(e.get("ask")) and float(e.ask) > 0 else np.nan
        entry = quoted_entry if np.isfinite(quoted_entry) else float(e.open) * (1 + spread_pct / 200)
        risk = entry * stop_pct
        sl, tp = entry - risk, entry + risk * reward_risk
        horizon = contract[(contract.timestamp >= tr.entry_time) & (contract.timestamp <= tr.exit_time)]
        if horizon.empty:
            skipped.append({"market": market, "entry_time": tr.entry_time, "reason": "No option candles during holding window"}); continue
        exit_px = None; reason = None; exit_time = None
        for _, bar in horizon.iterrows():
            # Conservative gap and same-bar handling: stop takes precedence over target.
            if float(bar.low) <= sl:
                exit_px = min(float(bar.open), sl); reason = "PREMIUM_SL"; exit_time = bar.timestamp
                if has_quotes and pd.notna(bar.get("bid")) and float(bar.bid) > 0: exit_px = min(exit_px, float(bar.bid))
                break
            if float(bar.high) >= tp:
                exit_px = max(float(bar.open), tp); reason = "PREMIUM_TP"; exit_time = bar.timestamp
                if has_quotes and pd.notna(bar.get("bid")) and float(bar.bid) > 0: exit_px = min(exit_px, float(bar.bid))
                break
        if exit_px is None:
            b = horizon.iloc[-1]
            quoted_exit = float(b.bid) if has_quotes and pd.notna(b.get("bid")) and float(b.bid) > 0 else np.nan
            exit_px = quoted_exit if np.isfinite(quoted_exit) else float(b.close) * (1 - spread_pct / 200)
            reason = "INDEX_EXIT_HORIZON"; exit_time = b.timestamp
        qty = int(lot_sizes[market]) * int(lots)
        gross = (exit_px - entry) * qty
        charges = float(charges_per_lot_roundtrip) * int(lots)
        net = gross - charges
        rows.append({"market": market, "experiment": tr.get("experiment", ""), "sample": tr.get("sample", ""),
                     "side": tr.side, "option_type": typ, "expiry": expiry.date().isoformat(), "strike": strike,
                     "entry_time": tr.entry_time, "exit_time": exit_time, "entry_premium": entry,
                     "exit_premium": exit_px, "stop_premium": sl, "target_premium": tp, "exit_reason": reason,
                     "lot_size": lot_sizes[market], "lots": lots, "quantity": qty,
                     "gross_pnl_inr": gross, "estimated_charges_inr": charges, "net_pnl_inr": net,
                     "risk_inr": risk * qty, "R_net": net / (risk * qty) if risk * qty else np.nan,
                     "spread_model_pct": spread_pct, "used_bid_ask": bool(has_quotes and pd.notna(e.get("ask")) and pd.notna(horizon.iloc[-1].get("bid")))})
    trades = pd.DataFrame(rows)
    diagnostics = pd.DataFrame(skipped, columns=["market", "entry_time", "reason"])
    if trades.empty:
        return trades, pd.DataFrame([{"sample": "ALL", **_stats(trades)}]), diagnostics
    summaries = []
    group_cols = [c for c in ["sample", "market", "experiment"] if c in trades.columns]
    for keys, part in trades.groupby(group_cols, dropna=False):
        if not isinstance(keys, tuple): keys = (keys,)
        summaries.append({**dict(zip(group_cols, keys)), **_stats(part)})
    return trades, pd.DataFrame(summaries), diagnostics
