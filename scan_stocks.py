"""
scan_stocks.py -- scan many F&O stocks every minute for Smart Money Trap signals.

    python scan_stocks.py                                 # default watchlist, live (yfinance + NSE chain)
    python scan_stocks.py --symbols RELIANCE,SBIN,INFY
    python scan_stocks.py --csv-dir stock_csvs --once     # offline test: stock_csvs/RELIANCE.csv ...

Flow: price levels + volume signal on closed 5m candles -> for any signal, pull that stock's NSE option chain,
apply the OI-wall filter, and print BUY CE/PE with SL/TP. Educational only; no orders are placed.
"""
from __future__ import annotations

import argparse
import os
import time
from dataclasses import replace

import pandas as pd

import live_smt as L
import smt_strategy as smt

WATCHLIST = ["RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "TCS", "INFY", "AXISBANK", "ITC", "LT",
             "KOTAKBANK", "BAJFINANCE", "MARUTI"]


def near_level(r, atr_px):
    lv = {"PDH": r.pdh, "PDL": r.pdl, "ORH": r.orh, "ORL": r.orl, "SwH": r.swh, "SwL": r.swl}
    best = min(((abs(r.close - v) / r.atr, n, v) for n, v in lv.items() if pd.notna(v)), default=None)
    return best


def scan_symbol(sym, a, chain, bar_min):
    pre = smt.preset_for(sym)
    if a.csv_dir:
        df = smt.load_csv(os.path.join(a.csv_dir, f"{sym}.csv"))
        now = df.index[-1] + pd.Timedelta(minutes=bar_min)
    else:
        df = (smt._clean(a.gfeed.bars(pre["gx"], pre["gname"], bar_min, 7)) if a.gfeed
              else smt.load_yfinance(pre["ticker"], a.interval, "7d"))
        now = pd.Timestamp.now(tz=smt.IST)
    closed, _ = L.split_closed(df, bar_min, now)
    px = float(df.close.iloc[-1])
    cfg = replace(smt.Config(), strike_step=smt.approx_step(px), expiry_weekday=9)
    d = smt.build_signals(closed, cfg)
    r = d.iloc[-1]
    row = dict(sym=sym, px=px, trend="UP" if r.close > r.htf_ema else "DN",
               vwap="ABV" if r.close > r.vwap else "BLW", atr_pct=100 * r.atr / r.close,
               vol="SPIKE" if r.vol_spike else "-", status="-", detail="")
    sig = "LONG" if r.go_long else "SHORT" if r.go_short else None
    if sig:
        walls = None
        try:
            if a.csv_dir:
                st = cfg.strike_step
                walls = dict(call_wall=round(px * 1.01 / st) * st, put_wall=round(px * 0.99 / st) * st, step=st)
            elif not a.no_nse:
                walls = (a.gfeed.walls(pre["gx"], pre["gname"]) if a.gfeed
                         else L.parse_walls(chain.fetch(pre["nse_symbol"], True)))
        except Exception as e:
            row["detail"] = f"(NSE chain failed: {str(e)[:40]} - walls NOT applied)"
        if walls:
            cfg = replace(cfg, strike_step=int(walls.get("step") or cfg.strike_step),
                          call_wall=walls["call_wall"], put_wall=walls["put_wall"])
            d = smt.build_signals(closed, cfg)
            r = d.iloc[-1]
            sig = "LONG" if r.go_long else "SHORT" if r.go_short else None
            if not sig:
                row["status"] = "BLOCKED"
                row["detail"] = f"OI wall filter (call {walls['call_wall']:.0f} / put {walls['put_wall']:.0f})"
        if sig:
            p = L.plan_for(r, sig, cfg)
            row["status"] = f"BUY {p['opt']}"
            row["detail"] = (f"[{p['kind'].split()[0]}] entry {p['entry']:.2f} SL {p['sl']:.2f} TP {p['tp']:.2f} "
                             f"risk {p['risk']:.2f} | opt SL~{p['opt_sl']:.1f} TP~{p['opt_tp']:.1f} " + row["detail"])
    else:
        nl = near_level(r, r.atr)
        if nl and nl[0] < 0.6:
            row["status"] = "WATCH"
            row["detail"] = f"{nl[0]:.2f} ATR from {nl[1]} {nl[2]:.2f}"
    return row


def run_once(a, chain, bar_min):
    rows = []
    for s in a.symbols:
        try:
            rows.append(scan_symbol(s, a, chain, bar_min))
        except Exception as e:
            rows.append(dict(sym=s, px=float("nan"), trend="?", vwap="?", atr_pct=float("nan"), vol="?",
                             status="ERR", detail=str(e)[:70]))
    order = {"BUY": 0, "BLOCKED": 1, "WATCH": 2}
    rows.sort(key=lambda x: order.get(x["status"].split()[0], 3))
    print("=" * 100)
    print(f" SMT-v2 STOCK SCAN  {pd.Timestamp.now(tz=smt.IST):%d-%b %H:%M:%S} IST   candle {a.interval}")
    print("=" * 100)
    print(f" {'SYMBOL':<11}{'PRICE':>10} {'15m':>4} {'VWAP':>5} {'ATR%':>5} {'VOL':>6}  STATUS / PLAN")
    for x in rows:
        print(f" {x['sym']:<11}{x['px']:>10.2f} {x['trend']:>4} {x['vwap']:>5} {x['atr_pct']:>5.2f} {x['vol']:>6}  "
              f"{x['status']:<14} {x['detail']}")
    print(" Stock options: check bid-ask spread + OI of the strike before buying. Skip illiquid strikes.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", default=",".join(WATCHLIST))
    p.add_argument("--interval", default="5m")
    p.add_argument("--refresh", type=int, default=60)
    p.add_argument("--feed", choices=["yahoo", "upstox", "groww"], default="yahoo")
    p.add_argument("--no-nse", action="store_true", help="skip option-chain wall filter")
    p.add_argument("--csv-dir")
    p.add_argument("--once", action="store_true")
    a = p.parse_args()
    a.symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    chain, bar_min = L.NSEChain(), int(a.interval.rstrip("m"))
    a.gfeed = None
    if a.feed != "yahoo" and not a.csv_dir:
        a.gfeed = L.make_feed(a.feed)
    while True:
        run_once(a, chain, bar_min)
        if a.once:
            return
        time.sleep(max(1, a.refresh - (time.time() % a.refresh) + 2))


if __name__ == "__main__":
    main()
