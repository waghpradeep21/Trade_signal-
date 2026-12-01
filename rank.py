"""
rank.py -- test all 24 strategies on NIFTY / BANKNIFTY / SENSEX and on your stock list, rank them fairly,
and write validated.json (the ONLY strategies the live scanner is allowed to alert on).

    python rank.py --feed upstox --months 6                 # indices + stocks.txt
    python rank.py --feed upstox --only indices
    python rank.py --feed upstox --only stocks --stocks-file stocks.txt
    python rank.py --feed csv --csv-dir data                # offline: data/NIFTY.csv, data/RELIANCE.csv ...
    python rank.py --feed upstox --tf 15                    # 15-minute candles: bigger stops, so costs hurt less
    python rank.py --feed upstox --tune                     # pick stop/target per strategy on the first 70% of days,
                                                            # then test ONLY on the last 30% (honest walk-forward)

Needs UPSTOX_ANALYTICS_TOKEN for --feed upstox. Downloaded candles are cached in data_cache/ (re-runs are fast;
use --refresh to download again).

WHAT "VALIDATED" MEANS (deliberately strict)
  A strategy passes only if it is profitable AFTER COSTS in BOTH the first 70% of days (in-sample) and the last
  30% (out-of-sample), with enough trades and a decent profit factor.
  Indices : tested per index.            Stocks : tested pooled over ALL your stocks (so there are hundreds of trades).
With 24 strategies tested, a few will pass by pure luck. So: paper trade first, and treat validation as
"not obviously fake", never as a guarantee. Educational only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time

import numpy as np
import pandas as pd

import smt_strategy as smt
import strategies as S

IST = smt.IST
INDICES = ["nifty", "banknifty", "sensex"]


# ------------------------------------------------------------------ data
GRID = [(sl, rr) for sl in (1.0, 1.5, 2.5) for rr in (1.0, 2.0, 3.0)]      # exits tried by --tune


def to_tf(df: pd.DataFrame, tf: int) -> pd.DataFrame:
    if tf == 5:
        return df
    o = df.resample(f"{tf}min").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return o.dropna(subset=["open"])


def read_stocks(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path, encoding="utf-8"):
        s = line.split("#")[0].strip().upper()
        if s:
            out.append(s)
    return list(dict.fromkeys(out))


def load_df(sym: str, kind: str, a, feed) -> pd.DataFrame:
    if a.csv_dir:
        match = next((f for f in os.listdir(a.csv_dir) if f.lower() == f"{sym}.csv".lower()), None)   # case-insensitive
        if not match:
            raise FileNotFoundError(f"{sym}.csv not found in {a.csv_dir}")
        df = smt.load_csv(os.path.join(a.csv_dir, match))
    else:
        os.makedirs("data_cache", exist_ok=True)
        fn = os.path.join("data_cache", f"{re.sub(r'[^A-Za-z0-9]', '_', sym)}_{a.months}m_{pd.Timestamp.now(tz=IST):%Y%m%d}.csv.gz")
        if os.path.exists(fn) and not a.refresh:
            df = pd.read_csv(fn, index_col=0, parse_dates=True)
            df.index = pd.to_datetime(df.index, utc=True).tz_convert(IST)
        else:
            if kind == "index":
                pre = smt.preset_for(sym)
                raw = feed.history(pre["gx"], pre["gname"], 5, a.months, pause=a.pause)
            else:
                raw = feed.history("NSE", sym, 5, a.months, pause=a.pause)
            raw.to_csv(fn)
            df = raw
        df = smt._clean(df)
    now = pd.Timestamp.now(tz=IST)
    df = smt.drop_short_sessions(df[df.index + pd.Timedelta(minutes=5) <= now], 5, keep_date=now.date())
    df = to_tf(df, a.tf)
    return df[df.index + pd.Timedelta(minutes=a.tf) <= now]


# ------------------------------------------------------------------ run
def run_symbol(sym: str, kind: str, df: pd.DataFrame, a, mkt=None) -> list[pd.DataFrame]:
    d = S.prepare(df, mkt=mkt if kind == "stock" else None)
    cost = a.cost_index if kind == "index" else a.cost_stock
    combos = GRID if a.tune else [(a.sl_atr, a.rr)]
    out = []
    for key, (_, fn) in S.STRATEGIES.items():
        try:
            L, Sh = fn(d)
            if not bool((L | Sh).any()):
                continue
            for sl, rr in combos:
                t = S.simulate(d, L, Sh, sl_atr=sl, rr=rr, max_per_day=a.max_per_day, cost_bps=cost)
                if not t.empty:
                    t["symbol"], t["strategy"], t["kind"], t["sl_atr"], t["rr"] = sym, key, kind, sl, rr
                    out.append(t)
        except Exception as e:                                     # one bad strategy never stops the run
            print(f"   {sym}/{key}: skipped ({e})")
    return out


def split_stats(t: pd.DataFrame, cut, tune: bool = False) -> dict:
    i, o, al = S.stats(t[t.date < cut]), S.stats(t[t.date >= cut]), S.stats(t)
    r = (t[t.date >= cut] if tune else t).R_net.values          # tuned: judge ONLY on data not used for tuning
    tstat = float(r.mean() / (r.std(ddof=1) / np.sqrt(len(r)))) if len(r) > 2 and r.std(ddof=1) > 0 else 0.0
    return dict(tstat=tstat, n=al["n"], n_is=i["n"], n_oos=o["n"], avgR_is=i["avgR"], avgR_oos=o["avgR"],
                totR=al["totR"], totR_oos=o["totR"], win=al["win"], pf=al["pf"], dd=al["dd"],
                gross_oos=float(t[t.date >= cut].R.mean()) if o["n"] else np.nan, cost_R=float(t.cost_R.mean()))


def f2(x, w=6, d=2, sign=True):
    if x is None or (isinstance(x, float) and not np.isfinite(x)):
        return " " * (w - 1) + "-"
    return f"{x:+{w}.{d}f}" if sign else f"{x:{w}.{d}f}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feed", choices=["upstox", "csv"], default="upstox")
    ap.add_argument("--csv-dir")
    ap.add_argument("--only", choices=["indices", "stocks", "both"], default="both")
    ap.add_argument("--stocks-file", default="stocks.txt")
    ap.add_argument("--limit", type=int, default=0, help="only first N stocks (quick test)")
    ap.add_argument("--months", type=int, default=6)
    ap.add_argument("--pause", type=float, default=0.5, help="seconds between Upstox history requests (rate limit)")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--tf", type=int, choices=[5, 15], default=5, help="candle size in minutes")
    ap.add_argument("--tune", action="store_true", help="choose stop/target per strategy on in-sample days only")
    ap.add_argument("--sl-atr", type=float, default=1.5)
    ap.add_argument("--rr", type=float, default=2.0)
    ap.add_argument("--max-per-day", type=int, default=2)
    ap.add_argument("--cost-index", type=float, default=1.5, help="round-trip cost, bps of price (index proxy)")
    ap.add_argument("--cost-stock", type=float, default=6.0, help="round-trip cost, bps of price (brokerage+STT+slippage)")
    ap.add_argument("--min-r", type=float, default=0.05, help="min avg R (after cost) in BOTH halves for an index strategy")
    ap.add_argument("--min-t", type=float, default=2.0,
                    help="min t-statistic of avg R over all trades (2 = about 95%% confidence it is not luck)")
    ap.add_argument("--min-r-stock", type=float, default=0.03, help="same, pooled stocks")
    a = ap.parse_args()

    feed = None
    if a.feed == "upstox":
        import live_smt as L
        feed = L.make_feed("upstox")

    jobs = []
    if a.only in ("indices", "both"):
        jobs += [(s, "index") for s in INDICES]
    if a.only in ("stocks", "both"):
        stocks = read_stocks(a.stocks_file)
        if a.csv_dir and not stocks:
            stocks = sorted(os.path.splitext(f)[0].upper() for f in os.listdir(a.csv_dir)
                            if f.lower().endswith(".csv") and os.path.splitext(f)[0].lower() not in INDICES)
        if a.limit:
            stocks = stocks[:a.limit]
        jobs += [(s, "stock") for s in stocks]
        if not stocks:
            print(f"(no stocks found in {a.stocks_file}; testing indices only)")

    mkt = None
    if any(k == "stock" for _, k in jobs):
        try:
            mdf = load_df("nifty", "index", a, feed)
            mkt = S.market_context(S.prepare(mdf))
            print("market context (NIFTY) loaded for the stock-in-play / relative-strength strategies")
        except Exception as e:
            print(f"WARNING: NIFTY not available ({e}); sip_orb / sip_pdh / rs_break will have no signals")
    frames, days_all, failed = [], set(), []
    for n, (sym, kind) in enumerate(jobs, 1):
        print(f"[{n}/{len(jobs)}] {sym} ...", flush=True)
        try:
            df = load_df(sym, kind, a, feed)
            if len(df) < 200:
                raise ValueError(f"only {len(df)} candles")
            days_all |= set(df.index.date)
            frames += run_symbol(sym, kind, df, a, mkt)
        except Exception as e:
            failed.append((sym, str(e)[:80]))
            print(f"   skipped: {e}")
    if not frames:
        print("No trades produced.")
        return
    T = pd.concat(frames, ignore_index=True)
    days = sorted(days_all)
    cut = days[int(len(days) * 0.7)]
    print(f"\nTested {len(set(T.symbol))} symbols, {len(days)} days ({days[0]} -> {days[-1]}). "
          f"In-sample before {cut}, out-of-sample from {cut}.")
    chosen = {}
    if a.tune:
        keep = []
        for (kind, strat), g in T.groupby(["kind", "strategy"]):
            scopes = list(g.groupby("symbol")) if kind == "index" else [("*", g)]
            for scope, gs in scopes:
                best = None
                for (sl, rr), gc in gs[gs.date < cut].groupby(["sl_atr", "rr"]):
                    if len(gc) >= (20 if kind == "index" else 200):
                        m = gc.R_net.mean()
                        if best is None or m > best[0]:
                            best = (m, sl, rr)
                best = best or (0.0, 1.5, 2.0)
                chosen[(kind, strat, scope)] = (best[1], best[2])
                keep.append(gs[(gs.sl_atr == best[1]) & (gs.rr == best[2])])
        T = pd.concat(keep, ignore_index=True)
        print(f"TUNED: stop/target chosen per strategy on in-sample days only (grid {len(GRID)} combos). "
              f"Results below judge ONLY the out-of-sample days.")
    else:
        print(f"Exits for ALL strategies: stop {a.sl_atr} ATR, target {a.rr}R, breakeven at 1R, square-off 15:15.")
    print(f"Candles: {a.tf} min. Costs: index {a.cost_index} bps, stock {a.cost_stock} bps (round trip).")

    # ---------------- per symbol x strategy
    rows = []
    for (kind, sym, strat), g in T.groupby(["kind", "symbol", "strategy"]):
        rows.append(dict(kind=kind, symbol=sym, strategy=strat, **split_stats(g, cut, a.tune)))
    R = pd.DataFrame(rows)
    R.to_csv("rank_results.csv", index=False)

    validated = dict(generated=str(pd.Timestamp.now(tz=IST)), months=a.months, cut=str(cut), tf=a.tf, tuned=a.tune,
                     exits=dict(sl_atr=a.sl_atr, rr=a.rr, max_per_day=a.max_per_day),
                     cost_bps=dict(index=a.cost_index, stock=a.cost_stock), indices={}, stocks={})
    lines = []

    # ---------------- indices
    idx = R[R.kind == "index"]
    if not idx.empty:
        lines.append("\n================ INDICES (per index) ================")
        for sym in INDICES:
            g = idx[idx.symbol == sym].sort_values("avgR_oos", ascending=False)
            if g.empty:
                continue
            lines.append(f"\n{sym.upper()}   strategy          trades  IS avgR  OOS avgR  grossOOS  PF   win%  signif   exits   verdict")
            ok_list = []
            for _, r in g.iterrows():
                ok = (r.n_is >= 30 and r.n_oos >= 12 and r.avgR_is >= a.min_r and r.avgR_oos >= a.min_r and r.pf >= 1.15
                      and r.tstat >= a.min_t)
                why = "VALIDATED" if ok else ("few trades" if (r.n_is < 30 or r.n_oos < 12) else "fails test")
                tt = f"t={r.tstat:+.1f}"
                sl_, rr_ = chosen.get(("index", r.strategy, sym), (a.sl_atr, a.rr))
                lines.append(f"      {r.strategy:<16}{int(r.n):>6}  {f2(r.avgR_is)}  {f2(r.avgR_oos)}  "
                             f"{f2(r.gross_oos)}  {f2(min(r.pf, 99), 4, 2, False)}  {r.win:>4.0f}  {tt:<7} {sl_:g}/{rr_:g}   {why}")
                if ok:
                    ok_list.append(dict(strategy=r.strategy, avgR_is=round(r.avgR_is, 3), avgR_oos=round(r.avgR_oos, 3),
                                        n=int(r.n), n_oos=int(r.n_oos), pf=round(float(min(r.pf, 99)), 2),
                                        sl_atr=sl_, rr=rr_))
            validated["indices"][sym] = ok_list

    # ---------------- stocks, pooled
    stk = T[T.kind == "stock"]
    if not stk.empty:
        lines.append("\n================ STOCKS (all stocks pooled) ================")
        lines.append("strategy          trades  IS avgR  OOS avgR  grossOOS  costR   PF   win%  breadth  exits   verdict")
        per_stock = R[R.kind == "stock"]
        pooled_rows, ok_list = [], []
        for strat, g in stk.groupby("strategy"):
            st = split_stats(g, cut)
            ps = per_stock[per_stock.strategy == strat]
            ps = ps[ps.n >= 10]
            breadth = float((ps.totR > 0).mean()) if len(ps) else np.nan
            ok = (st["n_is"] >= 300 and st["n_oos"] >= 120 and st["avgR_is"] >= a.min_r_stock
                  and st["avgR_oos"] >= a.min_r_stock and st["pf"] >= 1.1 and st["tstat"] >= a.min_t
                  and (breadth >= 0.5 if np.isfinite(breadth) else False))
            pooled_rows.append(dict(strategy=strat, breadth=breadth, validated=ok, **st))
        P = pd.DataFrame(pooled_rows).sort_values("avgR_oos", ascending=False)
        P.to_csv("rank_pooled.csv", index=False)
        for _, r in P.iterrows():
            why = "VALIDATED" if r.validated else ("few trades" if (r.n_is < 300 or r.n_oos < 120) else "fails test")
            sl_, rr_ = chosen.get(("stock", r.strategy, "*"), (a.sl_atr, a.rr))
            lines.append(f"{r.strategy:<16}{int(r.n):>7}  {f2(r.avgR_is)}  {f2(r.avgR_oos)}  {f2(r.gross_oos)}  {f2(r.cost_R, 6, 2, False)}  "
                         f"{f2(min(r.pf, 99), 5, 2, False)}  {r.win:>4.0f}  {r.breadth * 100 if np.isfinite(r.breadth) else float('nan'):>5.0f}%  "
                         f"{sl_:g}/{rr_:g}   {why}")
            if r.validated:
                ok_list.append(dict(strategy=r.strategy, avgR_is=round(r.avgR_is, 3), avgR_oos=round(r.avgR_oos, 3),
                                    n=int(r.n), n_oos=int(r.n_oos), pf=round(float(min(r.pf, 99)), 2),
                                    breadth=round(float(r.breadth), 2), sl_atr=sl_, rr=rr_))
        good = {x["strategy"] for x in ok_list}
        per = {}
        for _, r in per_stock[per_stock.strategy.isin(good)].iterrows():
            per.setdefault(r.symbol, {})[r.strategy] = dict(avgR_oos=None if pd.isna(r.avgR_oos) else round(r.avgR_oos, 3),
                                                              n_oos=int(r.n_oos), totR=round(r.totR, 2))
        validated["stocks"] = dict(strategies=ok_list, per_stock=per)

    with open("validated.json", "w") as f:
        json.dump(validated, f, indent=1)

    # ---------------- regime check: do strategies win only in trending (or only in choppy) markets?
    Tr = T[T.reg_er.notna()].copy() if "reg_er" in T.columns else T.iloc[0:0]
    if not Tr.empty:
        lo, hi = Tr.reg_er.quantile([1 / 3, 2 / 3])
        Tr["regime"] = np.where(Tr.reg_er >= hi, "trending", np.where(Tr.reg_er <= lo, "choppy", "mixed"))
        lines.append("\n================ REGIME CHECK ================")
        lines.append(f"Regime = how directional the PREVIOUS 10 days were (known before the day starts): "
                     f"choppy <= {lo:.2f}, trending >= {hi:.2f}.")
        lines.append("Shows average R (after cost) per regime, first part (IS) and last part (OOS). A flag appears only when "
                     "a regime is positive in BOTH parts with >=30 trades each.")
        for kind in ("index", "stock"):
            g = Tr[Tr.kind == kind]
            if g.empty:
                continue
            lines.append(f"\n{'INDICES' if kind == 'index' else 'STOCKS'}   strategy        trending: IS (n)  OOS (n)        choppy: IS (n)  OOS (n)")
            for strat, gs in g.groupby("strategy"):
                cells, flags = [], []
                for reg in ("trending", "choppy"):
                    x = gs[gs.regime == reg]
                    i_, o_ = x[x.date < cut].R_net, x[x.date >= cut].R_net
                    cells.append(f"{i_.mean() if len(i_) else float('nan'):+.2f} ({len(i_):>4})  {o_.mean() if len(o_) else float('nan'):+.2f} ({len(o_):>4})")
                    if len(i_) >= 30 and len(o_) >= 30 and i_.mean() > 0.05 and o_.mean() > 0.05:
                        flags.append(reg)
                lines.append(f"      {strat:<15}  {cells[0]:<30}  {cells[1]:<28}" + (f"  <-- positive in BOTH parts when {'/'.join(flags)}" if flags else ""))
        lines.append("A flag is a LEAD to test further (e.g. on 3 years of data), not a validated strategy.")

    lines.append("\n================ DIAGNOSIS ================")
    for kind in ("index", "stock"):
        g = R[R.kind == kind]
        if g.empty:
            continue
        lines.append(f"{kind.upper():<6} average cost per trade = {g.cost_R.mean():.2f}R | average gross OOS result before cost = "
                     f"{g.gross_oos.mean():+.2f}R | after cost = {g.avgR_oos.mean():+.2f}R")
        if g.gross_oos.mean() <= 0.02:
            lines.append("       -> gross result is about zero: the SIGNALS have no edge on this data (costs only make it worse).")
        elif g.avgR_oos.mean() < 0:
            lines.append("       -> signals show a small gross edge but COSTS erase it: try --tf 15 (wider stops) or fewer trades.")
    ni = sum(len(v) for v in validated["indices"].values())
    lines.append("\n================ SUMMARY ================")
    lines.append(f"Validated index strategy/index pairs: {ni}")
    lines.append(f"Validated stock strategies          : {len(validated['stocks'].get('strategies', []))}")
    if ni == 0 and not validated["stocks"].get("strategies"):
        lines.append("NOTHING passed the out-of-sample test. That is a real and useful result: do not trade these "
                     "signals with money. Try more months of data, or ask Claude to test other ideas.")
    lines.append("Files: validated.json (used by the live scanner), rank_results.csv, rank_pooled.csv")
    lines.append(f"Caution: {len(S.STRATEGIES)} strategies were tested, so some passes can be luck. Paper trade 100+ signals before real money.")
    if failed:
        lines.append(f"\nSkipped symbols ({len(failed)}): " + ", ".join(f"{s}" for s, _ in failed[:25]))
    text = "\n".join(lines)
    print(text)
    with open("rank_report.txt", "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    main()
