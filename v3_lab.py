"""SMT Expert V3 research laboratory. V1/V2 code paths remain untouched.
Index OHLC experiments only: do not interpret index points as CE/PE premium P&L.
"""
from __future__ import annotations
import numpy as np
import pandas as pd
import strategies as S
import analyze_v2 as A

EXPERIMENTS = {
    "E01_trend_pullback": ("Trend pullback: VWAP + EMA + 15m trend", "vwap_pullback"),
    "E02_opening_range": ("15-minute opening-range breakout + VWAP", "orb"),
    "E03_vwap_reversal": ("VWAP stretch fade / reversal", "vwap_fade"),
    "E04_volatility_squeeze": ("Bollinger squeeze breakout", "bb_squeeze"),
    "E05_smc_sweep_choch": ("SMC liquidity sweep + CHoCH", "smc_sweep_choch"),
    "E06_regime_switch": ("Regime switch: trend pullback in directional / mean reversion in quiet", "REGIME_SWITCH"),
}


def _regime_switch(d: pd.DataFrame):
    """Causal regime selector: trend pullback in directional sessions, BB reversion in quiet sessions.
    Mid-regime is deliberately skipped. Uses prior-day efficiency ratio prepared by strategies.prepare()."""
    er = d.reg_er
    trend_fn = S.STRATEGIES["vwap_pullback"][1]
    range_fn = S.STRATEGIES["bb_revert"][1]
    tl, ts = trend_fn(d)
    rl, rs = range_fn(d)
    directional = er >= 0.25
    quiet = er <= 0.18
    return ((tl & directional) | (rl & quiet), (ts & directional) | (rs & quiet))


def load_frames(feed: str, months: int, interval: str, symbols: list[str], csvmap: dict[str,str]):
    frames = {}
    for sym in symbols:
        raw = A.load_data(sym, feed, months, interval, csvmap)
        frames[sym] = S.prepare(raw)
    return frames


def _stats(t: pd.DataFrame) -> dict:
    if t is None or t.empty:
        return {"trades":0,"win_rate":np.nan,"avg_net_R":np.nan,"net_R":0.0,"profit_factor":np.nan,"max_drawdown_R":0.0,"gross_R":0.0}
    x=t.sort_values("entry_time")
    r=x.R_net.to_numpy(float)
    wins=float(r[r>0].sum()); losses=float(-r[r<0].sum())
    eq=np.cumsum(r)
    peak=np.maximum.accumulate(np.r_[0.0,eq])[1:]
    return {"trades":len(x),"win_rate":float((r>0).mean()*100),"avg_net_R":float(r.mean()),
            "net_R":float(r.sum()),"profit_factor":float(wins/losses) if losses else (np.inf if wins else np.nan),
            "max_drawdown_R":float((peak-eq).max()) if len(eq) else 0.0,"gross_R":float(x.R.sum())}


def run_experiments(frames: dict[str,pd.DataFrame], rr: float=2.0, sl_atr: float=1.5,
                    cost_bps: float=5.0, train_fraction: float=0.70,
                    max_per_day: int=2, stop_after_losses: int=2):
    dates=sorted(set(pd.Timestamp(x).normalize() for d in frames.values() for x in d.index))
    if len(dates)<30: raise ValueError("Need at least 30 distinct trading sessions for a meaningful chronological split.")
    cut=dates[min(len(dates)-1,max(1,int(len(dates)*train_fraction)))]
    all_rows=[]; summary=[]; monthly=[]
    for sym,d0 in frames.items():
        d=d0.copy()
        for exp,(desc,key) in EXPERIMENTS.items():
            if key=="REGIME_SWITCH": long,short=_regime_switch(d)
            else: long,short=S.STRATEGIES[key][1](d)
            t=S.simulate(d,long,short,sl_atr=sl_atr,rr=rr,be=True,entry_start="09:30",entry_end="14:30",
                         eod="15:15",max_per_day=max_per_day,stop_after_losses=stop_after_losses,cost_bps=cost_bps)
            if t.empty: continue
            t["market"]=sym.upper(); t["experiment"]=exp; t["strategy"]=desc
            t["sample"] = np.where(t.entry_time < cut,"TRAIN","OUT_OF_SAMPLE")
            all_rows.append(t)
            for sample,part in [("TRAIN",t[t.entry_time<cut]),("OUT_OF_SAMPLE",t[t.entry_time>=cut])]:
                z=_stats(part); summary.append({"market":sym.upper(),"experiment":exp,"strategy":desc,"sample":sample,**z})
            mt=t.assign(month=t.entry_time.dt.to_period("M").astype(str)).groupby("month",as_index=False).agg(
                trades=("R_net","size"),win_rate_pct=("R_net",lambda x:float((x>0).mean()*100)),net_R=("R_net","sum"))
            mt.insert(0,"experiment",exp); mt.insert(0,"market",sym.upper()); monthly.append(mt)
    trades=pd.concat(all_rows,ignore_index=True) if all_rows else pd.DataFrame()
    return cut,pd.DataFrame(summary),trades,pd.concat(monthly,ignore_index=True) if monthly else pd.DataFrame()


def cost_sensitivity(trades: pd.DataFrame, bps_values=(0.0, 2.5, 5.0, 10.0)) -> pd.DataFrame:
    """Reprice index-level proxy costs without rerunning signal generation."""
    if trades is None or trades.empty:
        return pd.DataFrame()
    x = trades.copy()
    x["risk_points"] = (x["entry"] - x["sl"]).abs().replace(0, np.nan)
    rows = []
    for bps in bps_values:
        cost_r = (float(bps) / 10000.0 * x["entry"]) / x["risk_points"]
        z = x.assign(net_r=x["R"] - cost_r)
        for (market, experiment, sample), g in z.groupby(["market", "experiment", "sample"]):
            pos, neg = g.loc[g.net_r > 0, "net_r"].sum(), -g.loc[g.net_r < 0, "net_r"].sum()
            rows.append({"cost_bps_round_trip": float(bps), "market": market, "experiment": experiment,
                         "sample": sample, "trades": len(g), "net_R": float(g.net_r.sum()),
                         "avg_net_R": float(g.net_r.mean()),
                         "profit_factor": float(pos / neg) if neg else (np.inf if pos else np.nan)})
    return pd.DataFrame(rows)
