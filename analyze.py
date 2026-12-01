"""
analyze.py -- find out WHERE the strategy makes and loses money, on a longer history, with an honest
out-of-sample check. Run it on your PC (it needs your Upstox token for long history).

    python analyze.py --feed upstox --months 6
    python analyze.py --feed yahoo                       (max ~59 days)
    python analyze.py --feed csv --csv "nifty=nifty5m.csv,banknifty=bn5m.csv"

It prints a report and saves analysis_report.txt and analysis_trades.csv. Paste the report to Claude to
decide what to change.

How to read it (important, this is where most people fool themselves):
  * 30 trades is NOT enough to judge anything. Aim for 100+ trades per conclusion.
  * A setting is only believable if it is positive in BOTH the in-sample (first 70% of days) and the
    out-of-sample (last 30%) columns. A setting that wins only in-sample is curve fitting.
  * Results are in INDEX points / R, after a rough cost. Real option trades also pay theta decay, bid-ask spread
    and brokerage, so real results are usually WORSE than this report.
Educational only. No result here predicts future profit.
"""
from __future__ import annotations

import argparse
import os
from dataclasses import replace

import numpy as np
import pandas as pd

import smt_strategy as smt

IST = smt.IST


# ------------------------------------------------------------------ data
def load(sym: str, a, bar_min: int) -> pd.DataFrame:
    pre = smt.preset_for(sym)
    if a.feed == "upstox":
        import live_smt as L
        df = L.make_feed("upstox").history(pre["gx"], pre["gname"], bar_min, a.months)
        df = smt._clean(df)
    elif a.feed == "csv":
        paths = dict(x.split("=") for x in a.csv.split(","))
        df = smt.load_csv(paths[sym])
    else:
        df = smt.load_yfinance(pre["ticker"], f"{bar_min}m", "59d")
    now = pd.Timestamp.now(tz=IST)
    df = df[df.index + pd.Timedelta(minutes=bar_min) <= now]                  # closed candles only
    return smt.drop_short_sessions(df, bar_min, keep_date=now.date())


def make_cfg(sym: str, df: pd.DataFrame, **over) -> smt.Config:
    pre = smt.preset_for(sym)
    step = pre["strike_step"] or smt.approx_step(float(df.close.iloc[-1]))
    return replace(smt.live_config(), strike_step=int(step), expiry_weekday=pre["expiry_weekday"], **over)


COMBO_MIN = 0          # >0 = apply Smart-Money confirmation (set by --combo N)


def run(sym: str, df: pd.DataFrame, cost_bps: float, **over) -> pd.DataFrame:
    cfg = make_cfg(sym, df, **over)
    d = smt.build_signals(df, cfg)
    if COMBO_MIN > 0:
        import smt_smc
        import strategies as S
        for k_, v_ in S._smc_columns(d).items():
            d["smc_" + k_] = v_
        d = smt_smc.apply(d, smt_smc.ComboParams(min_confirm=COMBO_MIN))
    t = smt.backtest(d, cfg)
    if t.empty:
        return t
    t = t[t.reason != "END"].copy()
    risk = (t.entry - t.sl).abs()
    t["cost_R"] = (cost_bps / 1e4 * t.entry) / risk
    t["R_net"] = t.R - t.cost_R
    t["symbol"] = sym
    t["date"] = t.entry_time.dt.date
    t["hour"] = t.entry_time.dt.hour
    t["weekday"] = t.entry_time.dt.day_name().str[:3]
    t["month"] = t.entry_time.dt.strftime("%Y-%m")
    return t


# ------------------------------------------------------------------ stats
def stats(t: pd.DataFrame, col: str = "R_net") -> dict:
    if t is None or t.empty:
        return dict(n=0, win=np.nan, avgR=np.nan, totR=0.0, pf=np.nan, dd=0.0, streak=0)
    r = t.sort_values("entry_time")[col].values
    wins, loss = r[r > 0].sum(), -r[r < 0].sum()
    eq = np.cumsum(r)
    streak = cur = 0
    for x in r:
        cur = cur + 1 if x < 0 else 0
        streak = max(streak, cur)
    return dict(n=len(r), win=100 * (r > 0).mean(), avgR=r.mean(), totR=r.sum(),
                pf=wins / loss if loss > 0 else np.inf, dd=(np.maximum.accumulate(eq) - eq).max(), streak=streak)


def fmt(s: dict) -> str:
    if s["n"] == 0:
        return "no trades"
    return (f"n={s['n']:>3}  win={s['win']:>4.0f}%  avgR={s['avgR']:+.2f}  totalR={s['totR']:+7.1f}  "
            f"PF={min(s['pf'], 99):>4.2f}  maxDD={s['dd']:.1f}R  losing streak={s['streak']}")


def breakdown(t: pd.DataFrame, by: str, title: str, out: list):
    out.append(f"\n-- {title}")
    for k, g in t.groupby(by):
        s = stats(g)
        warn = "  (too few trades to trust)" if s["n"] < 15 else ""
        out.append(f"   {str(k):<10} {fmt(s)}{warn}")


# ------------------------------------------------------------------ what-if variants
VARIANTS = [
    ("baseline (live settings)", {}),
    ("target 1.5R", dict(rr=1.5)),
    ("target 2.5R", dict(rr=2.5)),
    ("target 3R", dict(rr=3.0)),
    ("no breakeven move", dict(be_on=False)),
    ("breakeven at 0.7R", dict(be_r=0.7)),
    ("no trap exit", dict(trap_exit=False)),
    ("sweep trades only", dict(use_brk=False)),
    ("breakout trades only", dict(use_sweep=False)),
    ("no trend filter on sweeps", dict(trend_align=False)),
    ("min score 3 (more trades)", dict(min_score=3)),
    ("min score 5 (fewer trades)", dict(min_score=5)),
    ("chop filter 0.3 ATR", dict(chop_atr=0.3)),
    ("no chop filter", dict(chop_atr=0.0)),
    ("start 09:45", dict(entry_start="09:45")),
    ("start 10:00", dict(entry_start="10:00")),
    ("stop entries 14:00", dict(entry_end="14:00")),
    ("stop entries 13:00", dict(entry_end="13:00")),
    ("max 2 trades/day", dict(max_trades_day=2)),
    ("max 1 trade/day", dict(max_trades_day=1)),
    ("tighter stop (max risk 1.0 ATR)", dict(max_risk=1.0)),
    ("wider stop (max risk 2.0 ATR)", dict(max_risk=2.0)),
    ("longs only (CE)", dict(enable_short=False)),
    ("shorts only (PE)", dict(enable_long=False)),
]


def split_days(frames: dict[str, pd.DataFrame], frac: float = 0.7):
    days = sorted({d for df in frames.values() for d in df.index.date})
    cut = days[int(len(days) * frac)]
    return cut


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="nifty,banknifty,sensex")
    ap.add_argument("--feed", choices=["upstox", "yahoo", "csv"], default="upstox")
    ap.add_argument("--months", type=int, default=6)
    ap.add_argument("--csv", help='e.g. "nifty=n.csv,banknifty=b.csv"')
    ap.add_argument("--interval", default="5m")
    ap.add_argument("--cost-bps", type=float, default=1.5,
                    help="round-trip cost as basis points of index price (slippage+charges proxy). 1.5 = ~3.7 pts on Nifty 25000")
    ap.add_argument("--no-variants", action="store_true")
    ap.add_argument("--combo", type=int, default=0, help="N>0: require N of 4 Smart-Money confirmations on top of the SMT signal")
    a = ap.parse_args()
    global COMBO_MIN
    COMBO_MIN = a.combo
    bar_min = int(a.interval.rstrip("m"))
    syms = [s.strip().lower() for s in a.symbols.split(",") if s.strip()]

    out: list[str] = []
    frames = {}
    for s in syms:
        print(f"loading {s} ...", flush=True)
        try:
            frames[s] = load(s, a, bar_min)
            out.append(f"{s.upper():<10} {frames[s].index[0]:%d-%b-%Y} -> {frames[s].index[-1]:%d-%b-%Y}  "
                       f"({len(set(frames[s].index.date))} full trading days)")
        except Exception as e:
            out.append(f"{s.upper():<10} FAILED to load: {e}")
    if not frames:
        print("\n".join(out))
        return

    base = pd.concat([run(s, df, a.cost_bps) for s, df in frames.items()], ignore_index=True)
    if base.empty:
        print("\n".join(out), "\nNo trades produced.")
        return

    out.append(f"\nCost assumed: {a.cost_bps} bps of index price per trade (R_net = R minus cost). "
               f"Raw R without cost is shown in 'gross'.")
    out.append("\n=== OVERALL (live settings) ===")
    out.append(f"   ALL        {fmt(stats(base))}")
    out.append(f"   gross(R)   {fmt(stats(base, 'R'))}")
    for s in syms:
        if s in set(base.symbol):
            out.append(f"   {s.upper():<10} {fmt(stats(base[base.symbol == s]))}")

    out.append("\n=== WHERE THE MONEY IS MADE / LOST ===")
    breakdown(base, "type", "by entry type", out)
    breakdown(base, "side", "by direction", out)
    breakdown(base, "hour", "by entry hour (IST)", out)
    breakdown(base, "weekday", "by weekday", out)
    breakdown(base, "reason", "by how the trade ended", out)
    breakdown(base, "month", "by month", out)

    if not a.no_variants:
        cut = split_days(frames)
        out.append(f"\n=== WHAT-IF TESTS  (in-sample = before {cut}, out-of-sample = from {cut}) ===")
        out.append("Look for settings positive in BOTH columns with enough trades. One-sided wins = curve fitting.")
        out.append(f"{'setting':<34}{'IN-SAMPLE':<46}{'OUT-OF-SAMPLE'}")
        for name, over in VARIANTS:
            print(f"testing: {name}", flush=True)
            try:
                t = pd.concat([run(s, df, a.cost_bps, **over) for s, df in frames.items()], ignore_index=True)
            except Exception as e:
                out.append(f"{name:<34}failed: {e}")
                continue
            if t.empty:
                out.append(f"{name:<34}no trades")
                continue
            i, o = stats(t[t.date < cut]), stats(t[t.date >= cut])
            tag = "  <-- both positive" if (i["n"] >= 30 and o["n"] >= 15 and i["totR"] > 0 and o["totR"] > 0) else ""
            out.append(f"{name:<34}n={i['n']:>3} R={i['totR']:+6.1f} avg={i['avgR']:+.2f}   "
                       f"n={o['n']:>3} R={o['totR']:+6.1f} avg={o['avgR']:+.2f}{tag}")

    out.append("\nReminder: index-point results ignore option theta decay, spread and brokerage; real option "
               "results are usually lower. Never size up on a backtest alone.")
    text = "\n".join(out)
    print("\n" + text)
    with open("analysis_report.txt", "w", encoding="utf-8") as f:
        f.write(text)
    base.drop(columns=["date"]).to_csv("analysis_trades.csv", index=False)
    print("\nSaved analysis_report.txt and analysis_trades.csv")


if __name__ == "__main__":
    main()
