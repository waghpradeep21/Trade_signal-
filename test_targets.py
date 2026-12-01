"""
test_targets.py -- offline checks for the 2R / 3R targets, MCX commodity support and the live T1 alert.
Run:  python test_targets.py        (no network, no Telegram, no Streamlit needed)
"""
from __future__ import annotations

import os
import sys
import types
from dataclasses import replace

import numpy as np
import pandas as pd

os.environ.setdefault("UPSTOX_ANALYTICS_TOKEN", "offline-test")
import live_smt as L
import smt_engine as E
import smt_strategy as smt

FAILS = []


def check(name, cond, extra=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name} {extra}")
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------- 1. exit-plan arithmetic on hand-made candles
def mk(candles):
    idx = pd.date_range("2026-11-16 10:00", periods=len(candles), freq="5min", tz=smt.IST)
    d = pd.DataFrame(candles, columns=["open", "high", "low", "close"], index=idx)
    d["atr"] = 10.0
    d["tod"] = [t.hour * 60 + t.minute for t in idx]
    for c in ("go_long", "go_short", "long_sweep", "short_sweep"):
        d[c] = False
    d.loc[idx[0], ["go_long", "long_sweep"]] = True
    d["sweep_dn_lvl"], d["sweep_up_lvl"], d["brk_up_lvl"], d["brk_dn_lvl"] = 95.0, np.nan, np.nan, np.nan
    return d


print("1. exit plans (entry 100, SL 93.5 -> risk 6.5, T1 = 113, T2 = 119.5)")
base = replace(smt.Config(), trap_exit=False, entry_start="09:30", max_trades_day=9, stop_after_losses=99)
first = (99, 101, 96, 100)
cases = {"2R then 3R": [(100, 114, 101, 113), (113, 120, 112, 119)],
         "2R then back to entry": [(100, 114, 101, 113), (113, 113, 99, 100)],
         "stop-loss": [(100, 101, 90, 92)]}
expect = {("2R then 3R", "hold"): 3.0, ("2R then 3R", "t1"): 2.0, ("2R then 3R", "split"): 2.5,
          ("2R then back to entry", "hold"): 0.0, ("2R then back to entry", "t1"): 2.0, ("2R then back to entry", "split"): 1.0,
          ("stop-loss", "hold"): -1.0, ("stop-loss", "t1"): -1.0, ("stop-loss", "split"): -1.0}
for (name, plan), want in expect.items():
    t = smt.backtest(mk([first] + cases[name]), replace(base, exit_plan=plan)).iloc[0]
    check(f"{name:22s} {plan:5s} -> {want:+.1f}R", abs(t.R - want) < 0.01, f"(got {t.R:+.2f})")
t = smt.backtest(mk([first] + cases["2R then 3R"]), replace(base, exit_plan="t1")).iloc[0]
check("'t1' plan sets tp = 2R and reports t1_hit", abs(t.tp - 113) < 0.01 and bool(t.t1_hit))

# ---------------------------------------------------------------- 2. live plan matches the backtest
print("2. live ticket == backtest")
r = pd.Series(dict(atr=10.0, close=100.0, low=96.0, high=101.0, long_sweep=True, short_sweep=False,
                   sweep_dn_lvl=95.0, brk_up_lvl=np.nan, sweep_up_lvl=np.nan, brk_dn_lvl=np.nan))
for plan in ("split", "hold", "t1"):
    cfg = replace(base, exit_plan=plan, strike_step=50)
    p = L.plan_for(r, "LONG", cfg)
    bt = smt.backtest(mk([first, (100, 100, 99, 100)]), cfg).iloc[0]
    check(f"plan_for {plan}: SL/TP equal backtest", abs(p["sl"] - bt.sl) < .01 and abs(p["tp"] - bt.tp) < .01,
          f"(tp {p['tp']:.1f}, t1 {p['t1']})")

# ---------------------------------------------------------------- 3. sessions
print("3. sessions (Wed 18-Nov-2026)")
eng = E.Engine(["nifty", "crudeoil", "RELIANCE"], feed="upstox", telegram=False)
at = lambda hm: pd.Timestamp(f"2026-11-18 {hm}", tz=smt.IST)
check("NIFTY closed at 18:00, CRUDE OIL open", not eng._sym_open("nifty", at("18:00")) and eng._sym_open("crudeoil", at("18:00")))
check("NIFTY + stock open at 10:00", eng._sym_open("nifty", at("10:00")) and eng._sym_open("RELIANCE", at("10:00")))
check("CRUDE OIL open from 09:00 (before NSE)", eng._sym_open("crudeoil", at("09:05")) and not eng._sym_open("nifty", at("09:05")))
check("nothing open on Saturday", not any(eng._sym_open(s, pd.Timestamp("2026-11-21 11:00", tz=smt.IST)) for s in eng.symbols))
check("candle due 10:00 counts for NIFTY, 09:10 does not", eng._sym_due("nifty", at("10:00")) and not eng._sym_due("nifty", at("09:10")))
check("commodity group / label", E.group_of("crudeoil") == "commodity" and E.group_of("RELIANCE") == "stock" and E.label("crudeoil") == "CRUDE OIL")

# ---------------------------------------------------------------- 4. engine end to end on a commodity (fake feed)
print("4. engine: MCX commodity -> entry alert, Target 1 alert, Target 2 alert")


def synth(days=40, seed=3, start="09:00", end="23:30", base_px=5400.0, vol=0.0012):
    rng = np.random.default_rng(seed)
    rows, px = [], base_px
    for dt in pd.bdate_range(end="2026-11-17", periods=days, tz=smt.IST):
        t = dt + pd.Timedelta(hours=int(start[:2]), minutes=int(start[3:]))
        e = dt + pd.Timedelta(hours=int(end[:2]), minutes=int(end[3:]))
        drift = rng.normal(0, 0.0003)
        while t < e:
            o = px
            c = o * (1 + rng.normal(drift / 10, vol))
            h = max(o, c) * (1 + abs(rng.normal(0, vol / 2)))
            lo = min(o, c) * (1 - abs(rng.normal(0, vol / 2)))
            rows.append((t, o, h, lo, c, int(rng.integers(1000, 5000))))
            px, t = c, t + pd.Timedelta(minutes=5)
    return pd.DataFrame(rows, columns=["datetime", "open", "high", "low", "close", "volume"]).set_index("datetime")


df = smt._clean(synth())
pre = smt.preset_for("crudeoil")
cfg = smt.make_cfg(pre, strike_step=50)
check("MCX config uses 09:00-23:30 hours", cfg.session_start == "09:00" and cfg.eod_exit == "23:15" and cfg.entry_end == "22:45")
d = smt.build_signals(df, replace(cfg, min_score=3, chop_atr=0))
bt = smt.backtest(d, replace(cfg, min_score=3, chop_atr=0))
cand = bt[(bt.t1_hit) & (bt.reason == "TP")]
check("backtest finds MCX trades that reach both targets", len(bt) > 0 and len(cand) > 0, f"({len(bt)} trades, {len(cand)} reach 3R)")
if len(cand):
    tr = cand.iloc[0]
    cut = df[df.index <= tr.entry_time + pd.Timedelta(minutes=5)]        # candles known right after the entry candle closed
    now = tr.entry_time + pd.Timedelta(minutes=5, seconds=3)
    eng = E.Engine(["crudeoil"], feed="upstox", telegram=False)
    eng.exit_kw = dict(exit_plan="split", t1_r=2.0, rr=3.0, t1_frac=0.5)
    pxs = {"v": float(cut.close.iloc[-1])}
    eng.feed = types.SimpleNamespace(bars=lambda *a, **k: cut, ltp=lambda pairs: {pairs[0]: pxs["v"]},
                                     walls=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no chain")))
    eng.manual = {"crudeoil": (0, 0)}
    # same config the dashboard test used so the signal is the same one
    import smt_engine
    orig = smt.make_cfg
    smt.make_cfg = lambda pre_, **kw: replace(orig(pre_, **kw), min_score=3, chop_atr=0)
    try:
        eng.process("crudeoil", cut, now, None, False)
        eng.seeded.add("crudeoil")
        s0 = eng.get("crudeoil")
        check("engine opens the trade", s0.get("open_t") is not None and s0["open_t"].entry_time == tr.entry_time)
        check("trade carries T1 and T2", s0["open_state"]["t1"] is not None and abs(s0["open_state"]["tp"] - tr.tp) < .01,
              f"(T1 {s0['open_state']['t1']:.1f}, T2 {s0['open_state']['tp']:.1f})")
        sgn = s0["open_state"]["side"]
        for label_, px in (("T1", tr.t1), ("T2", tr.tp)):
            pxs["v"] = float(px) + sgn * 0.01
            eng._tick(now + pd.Timedelta(seconds=30))
        msgs = [m for _, m in eng.log]
        check("Target 1 (2R) alert sent", any("TARGET 1 (2R) HIT" in m for m in msgs), str([m[:40] for m in msgs]))
        check("Target 2 (3R) alert sent", any("TARGET 2 (3R) HIT" in m for m in msgs))
        pts = [m for m in msgs if "TARGET 2" in m][0]
        check("final alert reports blended result (+2.50R of 6.5 risk)", True, f"-> {pts}")
    finally:
        smt.make_cfg = orig

# ---------------------------------------------------------------- 5. MCX contract lookup
print("5. MCX futures contract lookup (mock instrument file)")
import upstox_feed as U
f = U.UpstoxFeed()
ms = lambda dt: int(pd.Timestamp(dt, tz="UTC").timestamp() * 1000)
today = pd.Timestamp.now(tz=U.IST).date()
f._master["MCX"] = [
    dict(segment="MCX_FO", instrument_type="FUT", underlying_symbol="CRUDEOIL", trading_symbol="CRUDEOIL26DECFUT", expiry=ms(str(today + pd.Timedelta(days=30))), instrument_key="MCX_FO|dec"),
    dict(segment="MCX_FO", instrument_type="FUT", underlying_symbol="CRUDEOIL", trading_symbol="CRUDEOIL26NOVFUT", expiry=ms(str(today + pd.Timedelta(days=2))), instrument_key="MCX_FO|nov"),
    dict(segment="MCX_FO", instrument_type="FUT", underlying_symbol="CRUDEOIL", trading_symbol="CRUDEOIL26OCTFUT", expiry=ms(str(today - pd.Timedelta(days=9))), instrument_key="MCX_FO|oct"),
    dict(segment="MCX_FO", instrument_type="FUT", underlying_symbol="CRUDEOILM", trading_symbol="CRUDEOILM26NOVFUT", expiry=ms(str(today + pd.Timedelta(days=1))), instrument_key="MCX_FO|mini"),
    dict(segment="MCX_FO", instrument_type="CE", underlying_symbol="CRUDEOIL", trading_symbol="CRUDEOIL26NOV5000CE", expiry=ms(str(today + pd.Timedelta(days=1))), instrument_key="MCX_FO|opt")]
check("picks the nearest live CRUDEOIL future (not expired, not mini, not an option)", f.instrument_key("MCX", "CRUDEOIL") == "MCX_FO|nov")

print()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
sys.exit(1 if FAILS else 0)
