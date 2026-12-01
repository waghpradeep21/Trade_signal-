"""SMT Expert V2 research engine. Separate from V1; signals are evaluated on closed bars
and orders are filled at the next bar open. Index-price proxy only, not option-premium P&L.
"""
from __future__ import annotations
from dataclasses import dataclass
import numpy as np
import pandas as pd
import smt_strategy as smt
import strategies as S

MODES = ("trend", "reversal", "breakout")
RRS = (1.0, 1.2, 1.5, 2.0)

@dataclass
class V2Config:
    rr: float = 1.5
    cost_bps: float = 3.0       # round-trip index-price proxy; set conservatively
    sl_atr_buffer: float = 0.15
    max_risk_atr: float = 1.8
    max_trades_day: int = 2
    entry_start: str = "09:30"
    entry_end: str = "14:30"
    eod_exit: str = "15:15"
    cooldown_bars: int = 2


def _mins(s):
    h,m = s.split(":"); return int(h)*60+int(m)


def signals(df: pd.DataFrame, mode: str) -> pd.DataFrame:
    if mode not in MODES: raise ValueError(f"mode must be one of {MODES}")
    cfg = smt.live_config()
    # Use the established V1 indicator preparation, but V2 owns its entry conditions.
    d = smt.build_signals(smt._clean(df), cfg)
    smc = S._smc_columns(d)
    for k,v in smc.items(): d["smc_"+k] = v
    c,o,h,l = d.close,d.open,d.high,d.low
    ema21 = c.ewm(span=21, adjust=False).mean()
    ema50 = c.ewm(span=50, adjust=False).mean()
    atr = d.atr.replace(0,np.nan)
    uptrend = (ema21 > ema50) & (c > d.vwap) & (c > d.htf_ema)
    downtrend = (ema21 < ema50) & (c < d.vwap) & (c < d.htf_ema)
    # Rolling confirmation flags are causal: current/past bars only.
    recent = lambda col,n: d["smc_"+col].astype(int).rolling(n,min_periods=1).max().astype(bool)
    if mode == "trend":
        long = uptrend & (recent("bos_up",6) | recent("fvg_long",4) | recent("ob_long",4))
        short = downtrend & (recent("bos_dn",6) | recent("fvg_short",4) | recent("ob_short",4))
    elif mode == "reversal":
        long = d.smc_sweep_long & (recent("choch_up",5) | recent("bos_up",5)) & (c > o)
        short = d.smc_sweep_short & (recent("choch_dn",5) | recent("bos_dn",5)) & (c < o)
    else:
        # Previous 20 completed bars only; breakout signal is confirmed at current close.
        prior_hi = h.rolling(20,min_periods=20).max().shift(1)
        prior_lo = l.rolling(20,min_periods=20).min().shift(1)
        has_vol = bool(d.volume.fillna(0).sum() > 0)
        vol_ma = d.volume.rolling(20,min_periods=10).mean()
        vol_ok = (d.volume > 1.2*vol_ma) if has_vol else pd.Series(True,index=d.index)
        long = (c > prior_hi) & (c.shift(1) <= prior_hi.shift(1)) & uptrend & vol_ok & (c > o)
        short = (c < prior_lo) & (c.shift(1) >= prior_lo.shift(1)) & downtrend & vol_ok & (c < o)
    tod = d.index.hour*60+d.index.minute
    in_window = (tod >= _mins("09:30")) & (tod <= _mins("14:30"))
    d["v2_long"] = long.fillna(False) & in_window & atr.notna()
    d["v2_short"] = short.fillna(False) & in_window & atr.notna()
    d["v2_mode"] = mode
    d["v2_ema21"] = ema21; d["v2_ema50"] = ema50
    return d


def simulate(d: pd.DataFrame, symbol: str, mode: str, cfg: V2Config) -> pd.DataFrame:
    """Signal on bar i, entry at bar i+1 open. If stop and target both hit in one bar,
    assume stop first. No overnight positions. Cost deducted from net R."""
    rows=[]; pos=0; entry=sl=tp=risk=np.nan; entry_i=-1; day_count=0; last_day=None; last_exit_i=-999
    O,H,L,C = (d[k].to_numpy(float) for k in ("open","high","low","close"))
    A=d.atr.to_numpy(float); days=d.index.normalize().to_numpy(); eod=_mins(cfg.eod_exit)
    for i in range(len(d)):
        day=days[i]
        if last_day is None or day != last_day:
            day_count=0; last_day=day
        tod=d.index[i].hour*60+d.index[i].minute
        if pos:
            reason=None; px=None
            if days[i] != days[entry_i]: reason,px="EOD",O[i]
            elif pos==1:
                if L[i] <= sl: reason,px="SL",min(O[i],sl)
                elif H[i] >= tp: reason,px="TP",max(O[i],tp)
            else:
                if H[i] >= sl: reason,px="SL",max(O[i],sl)
                elif L[i] <= tp: reason,px="TP",min(O[i],tp)
            if reason is None and tod >= eod: reason,px="EOD",C[i]
            if reason:
                pts=(px-entry)*pos
                cost=(cfg.cost_bps/10000.0)*entry
                gross_r=pts/risk if risk>0 else np.nan
                cost_r=cost/risk if risk>0 else np.nan
                rows.append(dict(symbol=symbol.upper(),mode=mode,side="CE" if pos==1 else "PE",
                    signal_time=d.index[entry_i-1],entry_time=d.index[entry_i],exit_time=d.index[i],
                    entry=entry,stop=sl,target=tp,exit=px,reason=reason,points=pts,
                    R_gross=gross_r,R_cost=cost_r,R_net=gross_r-cost_r,rr=cfg.rr))
                pos=0; last_exit_i=i
        # Enter only when flat; next bar open is used, never the signal close.
        if not pos and i>0 and i < len(d)-1 and day_count < cfg.max_trades_day and i-last_exit_i > cfg.cooldown_bars:
            sig_i=i
            if bool(d.v2_long.iloc[sig_i]) or bool(d.v2_short.iloc[sig_i]):
                side=1 if bool(d.v2_long.iloc[sig_i]) else -1
                fill_i=i+1
                if days[fill_i] != days[i]: continue
                fill=O[fill_i]; a=A[i]
                if not np.isfinite(a) or a<=0: continue
                raw=(L[i]-cfg.sl_atr_buffer*a) if side==1 else (H[i]+cfg.sl_atr_buffer*a)
                stop=(max(raw,fill-cfg.max_risk_atr*a) if side==1 else min(raw,fill+cfg.max_risk_atr*a))
                r=(fill-stop) if side==1 else (stop-fill)
                if not np.isfinite(r) or r<=0: continue
                entry,sl,risk=fill,stop,r; tp=fill+side*cfg.rr*r
                pos=side; entry_i=fill_i; day_count+=1
    # Deliberately close remaining position at last available close; excluded from strict stats via END tag.
    if pos:
        px=C[-1]; pts=(px-entry)*pos; cost=cfg.cost_bps/10000*entry
        rows.append(dict(symbol=symbol.upper(),mode=mode,side="CE" if pos==1 else "PE",signal_time=d.index[entry_i-1],
            entry_time=d.index[entry_i],exit_time=d.index[-1],entry=entry,stop=sl,target=tp,exit=px,reason="END",
            points=pts,R_gross=pts/risk,R_cost=cost/risk,R_net=(pts-cost)/risk,rr=cfg.rr))
    return pd.DataFrame(rows)


def stats(t: pd.DataFrame) -> dict:
    if t.empty: return dict(trades=0,win_rate=np.nan,pf=np.nan,avg_r=np.nan,total_r=0.0,max_dd=0.0)
    x=t[t.reason!="END"].sort_values("entry_time")
    if x.empty: return dict(trades=0,win_rate=np.nan,pf=np.nan,avg_r=np.nan,total_r=0.0,max_dd=0.0)
    r=x.R_net.to_numpy(float); gains=r[r>0].sum(); losses=-r[r<0].sum(); eq=np.cumsum(r)
    return dict(trades=len(x),win_rate=100*(r>0).mean(),pf=gains/losses if losses>0 else (np.inf if gains>0 else 0),
                avg_r=float(np.mean(r)),total_r=float(np.sum(r)),max_dd=float((np.maximum.accumulate(eq)-eq).max()))


def split_date(frames: dict[str,pd.DataFrame], frac=.70):
    dates=sorted({x for f in frames.values() for x in f.index.normalize().unique()})
    if len(dates)<10: raise ValueError("Need at least 10 distinct trading dates for train/test split")
    return pd.Timestamp(dates[int(len(dates)*frac)])
