"""Run SMT Expert V2 experiments. Example:
python analyze_v2.py --feed upstox --months 6 --interval 5m
python analyze_v2.py --feed csv --csv "nifty=nifty.csv,banknifty=bn.csv,sensex=sx.csv"
"""
from __future__ import annotations
import argparse, os
import numpy as np
import pandas as pd
import smt_strategy as smt
import smt_v2 as v2

EXCH={"nifty":("NSE","NIFTY"),"banknifty":("NSE","BANKNIFTY"),"sensex":("BSE","SENSEX")}

def drop_short_sessions(df, bar_min, keep_date=None, min_fraction=0.80):
    """Remove partial historical sessions; optionally retain the current session."""
    if df.empty: return df
    expected=int(np.ceil((15*60+30-(9*60+15))/bar_min))
    counts=pd.Series(1,index=df.index).groupby(df.index.date).sum()
    keep=set(counts[counts >= max(20,int(expected*min_fraction))].index)
    if keep_date is not None and keep_date in counts.index: keep.add(keep_date)
    return df[[x in keep for x in df.index.date]]

def load_data(sym, feed, months, interval, csvmap):
    mins=int(interval[:-1])
    if feed=="upstox":
        from upstox_feed import UpstoxFeed
        df=UpstoxFeed().history(*EXCH[sym],minutes=mins,months=months)
    elif feed=="csv":
        if sym not in csvmap: raise ValueError(f"CSV path missing for {sym}")
        df=smt.load_csv(csvmap[sym])
    else:
        raise ValueError("V2 currently supports upstox or csv. Yahoo intraday history is too short for reliable multi-month tests.")
    df=smt._clean(df)
    now=pd.Timestamp.now(tz=smt.IST)
    df=df[df.index+pd.Timedelta(minutes=mins)<=now]  # closed candles only
    df=drop_short_sessions(df,mins,keep_date=now.date())
    if len(df)<300: raise ValueError(f"Only {len(df)} usable candles; need more history for warm-up and testing")
    return df

def run_all(frames, cost_bps):
    cut=v2.split_date(frames)
    all_trades=[]; report=[]
    report.append(f"Chronological split: train before {cut.date()} (70% of dates); test from {cut.date()} (30%).")
    report.append("Execution: signal at closed 5m candle; entry at next candle OPEN; stop-first if SL and TP both touched in same candle.")
    report.append(f"Costs: {cost_bps} bps round-trip of index level (proxy only; NOT actual option premium costs).")
    for sym,df in frames.items():
        report.append(f"\n{sym.upper()}: {df.index.min()} -> {df.index.max()} | {len(df)} candles | {df.index.normalize().nunique()} sessions")
        for mode in v2.MODES:
            d=v2.signals(df,mode)
            for rr in v2.RRS:
                cfg=v2.V2Config(rr=rr,cost_bps=cost_bps)
                t=v2.simulate(d,sym,mode,cfg)
                if t.empty:
                    report.append(f"  {mode:9s} RR {rr:>3.1f}: no trades")
                    continue
                all_trades.append(t)
                train=t[t.entry_time < cut]; test=t[t.entry_time >= cut]
                a=v2.stats(train); b=v2.stats(test)
                report.append(f"  {mode:9s} RR {rr:>3.1f} | TRAIN n={a['trades']:3d} WR={a['win_rate'] if np.isfinite(a['win_rate']) else float('nan'):5.1f}% PF={a['pf']:.2f} avgR={a['avg_r']:+.3f} sumR={a['total_r']:+.2f} | TEST n={b['trades']:3d} WR={b['win_rate'] if np.isfinite(b['win_rate']) else float('nan'):5.1f}% PF={b['pf']:.2f} avgR={b['avg_r']:+.3f} sumR={b['total_r']:+.2f} DD={b['max_dd']:.2f}R")
    trades=pd.concat(all_trades,ignore_index=True) if all_trades else pd.DataFrame()
    report += ["", "Interpretation: no setting is selected as 'best' automatically. Compare TRAIN and untouched TEST, require adequate trade counts, and paper-trade next.",
               "Important: this tests index direction, not buying CE/PE option contracts. Option theta, IV, strike selection, spreads, brokerage and actual fills are not modelled.",
               "No 80% win-rate claim is made. A high win rate can still lose money if average losses exceed average wins."]
    return cut, trades, "\n".join(report)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--symbols",default="nifty,banknifty,sensex")
    ap.add_argument("--feed",choices=["upstox","csv"],default="upstox")
    ap.add_argument("--months",type=int,default=36)
    ap.add_argument("--interval",default="5m")
    ap.add_argument("--csv",default="",help='nifty=n.csv,banknifty=bn.csv,sensex=sx.csv')
    ap.add_argument("--cost-bps",type=float,default=3.0)
    a=ap.parse_args()
    csvmap=dict(x.split("=",1) for x in a.csv.split(",") if "=" in x)
    frames={}
    for sym in [x.strip().lower() for x in a.symbols.split(",") if x.strip()]:
        print(f"Loading {sym.upper()} ...",flush=True)
        try: frames[sym]=load_data(sym,a.feed,a.months,a.interval,csvmap)
        except Exception as e: print(f"  FAILED: {type(e).__name__}: {e}")
    if not frames: raise SystemExit("No market data loaded; check token, API history entitlement, or CSV paths.")
    cut,trades,report=run_all(frames,a.cost_bps)
    print("\n"+report)
    with open("v2_experiment_report.txt","w",encoding="utf-8") as f: f.write(report)
    if not trades.empty: trades.to_csv("v2_experiment_trades.csv",index=False)
    print("\nSaved v2_experiment_report.txt and v2_experiment_trades.csv")

if __name__=="__main__": main()
