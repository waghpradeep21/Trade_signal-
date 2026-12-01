"""
strategies.py -- 24 intraday strategies on one common footing, plus a fair simulator.

Every strategy answers ONE question on a closed candle: "long?" and "short?". Everything else (stop, target,
breakeven, costs, time window, daily limits) is IDENTICAL for all of them, so the comparison is fair.

Fair-test rules built into simulate():
  * signal on candle i  ->  fill at the OPEN of candle i+1 (you cannot trade the close you just saw)
  * stop and target are checked on the entry candle too; if both could be hit in one candle, the STOP counts first
  * stop = sl_atr x ATR, target = rr x stop, breakeven at +1R, square-off 15:15, no overnight
  * costs are subtracted (R_net)
All indicators use only past data (no look-ahead).  Educational only.
"""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd

import smt_strategy as smt


# ----------------------------------------------------------------------------
# INDICATORS
# ----------------------------------------------------------------------------
def _rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1 / n, adjust=False).mean()


def _supertrend(h, l, c, atr, mult=3.0) -> pd.Series:
    hl2 = ((h + l) / 2).values
    a = atr.values
    cv = c.values
    n = len(cv)
    ub, lb = hl2 + mult * a, hl2 - mult * a
    fu, fl = ub.copy(), lb.copy()
    direction = np.ones(n, dtype=int)
    start = int(np.argmax(~np.isnan(a))) if (~np.isnan(a)).any() else n
    for i in range(start + 1, n):
        fu[i] = ub[i] if (ub[i] < fu[i - 1] or cv[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (lb[i] > fl[i - 1] or cv[i - 1] < fl[i - 1]) else fl[i - 1]
        if direction[i - 1] == -1 and cv[i] > fu[i - 1]:
            direction[i] = 1
        elif direction[i - 1] == 1 and cv[i] < fl[i - 1]:
            direction[i] = -1
        else:
            direction[i] = direction[i - 1]
    return pd.Series(direction, index=c.index)


def _smc_columns(d: pd.DataFrame, n: int = 2, fvg_min_atr: float = 0.3, fvg_age: int = 24, ob_age: int = 30,
                 disp_atr: float = 1.0, sweep_window: int = 12) -> dict:
    """Smart-money concepts, computed WITHOUT look-ahead:
       * swing high/low (fractal of n bars each side) is only 'known' n candles AFTER it formed
       * structure breaks use the swing levels known at the PREVIOUS candle's close
       * every zone (FVG / order block) is created at its own candle's close and can only be used from the NEXT candle
       Everything resets each day (no overnight structure).
       Returns arrays: bos_up/dn, choch_up/dn, sweep_long/short, sc_long/short (sweep then CHoCH),
                       fvg_long/short (retest of a fair-value gap), ob_long/short (retest of an order block)."""
    H, L, O, C, A = (d[k].values.astype(float) for k in ("high", "low", "open", "close", "atr"))
    day = d.index.normalize().values.astype("int64")
    N = len(d)
    z = lambda: np.zeros(N, dtype=bool)
    bos_up, bos_dn, choch_up, choch_dn, sweep_long, sweep_short, sc_long, sc_short, fvg_long, fvg_short, ob_long, ob_short = (z() for _ in range(12))
    fvg_touch_long, fvg_touch_short, ob_touch_long, ob_touch_short = (z() for _ in range(4))
    cur_sh = cur_sl = np.nan
    trend = 0
    last_day = None
    start = 0
    last_sw_long = last_sw_short = -10**9
    fz_bull, fz_bear, oz_bull, oz_bear = [], [], [], []          # active zones: [bottom, top, age]
    for i in range(N):
        if day[i] != last_day:                                   # new day: fresh structure
            last_day, start = day[i], i
            cur_sh = cur_sl = np.nan
            trend, last_sw_long, last_sw_short = 0, -10**9, -10**9
            fz_bull, fz_bear, oz_bull, oz_bear = [], [], [], []
        a = A[i]
        prev_sh, prev_sl = cur_sh, cur_sl                        # levels known at the previous close
        # ---- 1) retests of zones that already existed before this candle
        for zones, flag, touch, longside, limit in ((fz_bull, fvg_long, fvg_touch_long, True, fvg_age),
                                                    (fz_bear, fvg_short, fvg_touch_short, False, fvg_age),
                                                    (oz_bull, ob_long, ob_touch_long, True, ob_age),
                                                    (oz_bear, ob_short, ob_touch_short, False, ob_age)):
            keep = []
            for zb in zones:
                bot, top, age = zb
                broken = (C[i] < bot) if longside else (C[i] > top)
                if broken or age >= limit:
                    continue
                if (longside and L[i] <= top and C[i] >= bot) or ((not longside) and H[i] >= bot and C[i] <= top):
                    touch[i] = True                              # candle is interacting with a still-valid zone
                if longside and L[i] <= top and C[i] > top and C[i] > O[i]:
                    flag[i] = True                               # price dipped into the zone and closed back out: rejection
                    continue                                     # zone used once
                if (not longside) and H[i] >= bot and C[i] < bot and C[i] < O[i]:
                    flag[i] = True
                    continue
                zb[2] = age + 1
                keep.append(zb)
            zones[:] = keep
        # ---- 2) structure: BOS / CHoCH / liquidity sweep against the levels known at the previous close
        if i > start and not np.isnan(prev_sh) and C[i] > prev_sh >= C[i - 1]:
            if trend == -1:
                choch_up[i] = True
            else:
                bos_up[i] = True
            trend = 1
        if i > start and not np.isnan(prev_sl) and C[i] < prev_sl <= C[i - 1]:
            if trend == 1:
                choch_dn[i] = True
            else:
                bos_dn[i] = True
            trend = -1
        if not np.isnan(prev_sl) and L[i] < prev_sl < C[i]:      # sell-side liquidity taken, price closed back above
            sweep_long[i] = True
            last_sw_long = i
        if not np.isnan(prev_sh) and H[i] > prev_sh > C[i]:      # buy-side liquidity taken, price closed back below
            sweep_short[i] = True
            last_sw_short = i
        if choch_up[i] and i - last_sw_long <= sweep_window:
            sc_long[i] = True
        if choch_dn[i] and i - last_sw_short <= sweep_window:
            sc_short[i] = True
        # ---- 3) new zones created at THIS close (usable from the next candle)
        if i - start >= 2 and np.isfinite(a) and a > 0:
            if L[i] > H[i - 2] and (L[i] - H[i - 2]) >= fvg_min_atr * a and C[i - 1] > O[i - 1]:
                fz_bull.append([H[i - 2], L[i], 0])              # bullish fair value gap (gap between candle i-2 high and candle i low)
            if H[i] < L[i - 2] and (L[i - 2] - H[i]) >= fvg_min_atr * a and C[i - 1] < O[i - 1]:
                fz_bear.append([H[i], L[i - 2], 0])
            body = C[i] - O[i]
            if body >= disp_atr * a and (bos_up[i] or choch_up[i]):          # strong up move that breaks structure
                for k in range(i - 1, max(start, i - 8) - 1, -1):
                    if C[k] < O[k]:
                        oz_bull.append([L[k], H[k], 0])           # order block = last down candle before the impulse
                        break
            if -body >= disp_atr * a and (bos_dn[i] or choch_dn[i]):
                for k in range(i - 1, max(start, i - 8) - 1, -1):
                    if C[k] > O[k]:
                        oz_bear.append([L[k], H[k], 0])
                        break
        # ---- 4) swing points confirmed by this candle (swing at i-n needs n candles on each side)
        j = i - n
        if j - n >= start:
            if H[j] > H[j - n:j].max() and H[j] > H[j + 1:i + 1].max():
                cur_sh = H[j]
            if L[j] < L[j - n:j].min() and L[j] < L[j + 1:i + 1].min():
                cur_sl = L[j]
    return dict(bos_up=bos_up, bos_dn=bos_dn, choch_up=choch_up, choch_dn=choch_dn, sweep_long=sweep_long,
                sweep_short=sweep_short, sc_long=sc_long, sc_short=sc_short, fvg_long=fvg_long, fvg_short=fvg_short,
                ob_long=ob_long, ob_short=ob_short, fvg_touch_long=fvg_touch_long, fvg_touch_short=fvg_touch_short,
                ob_touch_long=ob_touch_long, ob_touch_short=ob_touch_short)


def market_context(idx_prepared: pd.DataFrame) -> pd.DataFrame:
    """From a prepared INDEX frame (e.g. NIFTY): is the market above its VWAP, and how far from today's open."""
    return pd.DataFrame({"mkt_up": (idx_prepared.close > idx_prepared.vwap).astype(float),
                         "mkt_ret": idx_prepared.close / idx_prepared.day_open - 1})


def prepare(df: pd.DataFrame, mkt: pd.DataFrame | None = None) -> pd.DataFrame:
    """Add every indicator the strategies need. Input: columns open/high/low/close/volume, IST index.
    mkt = optional market_context() of NIFTY on the same candle size (lets stock strategies check the market)."""
    d = df.copy()
    idx = d.index
    day = idx.normalize()
    dser = pd.Series(day, index=idx)
    d["tod"] = idx.hour * 60 + idx.minute
    o, h, l, c = d.open, d.high, d.low, d.close
    v = d.volume.fillna(0)
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    d["atr"] = _rma(tr, 14)
    d["ema9"], d["ema21"], d["ema50"] = (c.ewm(span=n, adjust=False).mean() for n in (9, 21, 50))
    dl = c.diff()
    up, dn = dl.clip(lower=0), -dl.clip(upper=0)
    d["rsi2"] = 100 - 100 / (1 + _rma(up, 2) / _rma(dn, 2).replace(0, np.nan))
    has_vol = bool(v.sum() > 0)
    d["has_vol"] = has_vol
    hlc3 = (h + l + c) / 3
    if has_vol:
        d["vwap"] = (hlc3 * v).groupby(day).cumsum() / v.groupby(day).cumsum().replace(0, np.nan)
        d["relvol"] = v / v.rolling(20).mean()
    else:
        d["vwap"] = hlc3.groupby(day).cumsum() / (hlc3.groupby(day).cumcount() + 1)
        d["relvol"] = np.nan
    m, sd = c.rolling(20).mean(), c.rolling(20).std()
    d["bb_u"], d["bb_l"] = m + 2 * sd, m - 2 * sd
    d["bw"] = 4 * sd / m
    d["bw_q"] = d["bw"].rolling(100).quantile(0.25)
    d["pdh"] = dser.map(h.groupby(day).max().shift(1))
    d["pdl"] = dser.map(l.groupby(day).min().shift(1))
    d["pdc"] = dser.map(c.groupby(day).last().shift(1))
    d["day_open"] = o.groupby(day).transform("first")
    d["gap"] = d.day_open / d.pdc - 1
    in_or = (d.tod >= 555) & (d.tod < 570)
    or_done = d.tod >= 570
    d["orh"] = dser.map(h.where(in_or).groupby(day).max()).where(or_done)
    d["orl"] = dser.map(l.where(in_or).groupby(day).min()).where(or_done)
    d["hh20"] = h.rolling(20).max().shift(1)
    d["ll20"] = l.rolling(20).min().shift(1)
    htf_close = c.resample("15min", offset="15min").last().dropna()
    d["htf_ema"] = htf_close.ewm(span=50, adjust=False).mean().shift(1).reindex(idx, method="ffill")
    d["htf_up"] = c > d.htf_ema
    d["st_dir"] = _supertrend(h, l, c, _rma(tr, 10), 3.0)
    for k_, v_ in _smc_columns(d).items():                  # smart-money concepts (FVG, BOS/CHoCH, sweep, order block)
        d["smc_" + k_] = v_
    # --- "stock in play" measures: today's volume so far vs the average of the previous 5 days at the same time
    if has_vol:
        cv = v.groupby(day).cumsum()
        tkey = pd.Series(d.tod.values, index=idx)
        prev_avg = cv.groupby(tkey.values).transform(lambda x: x.shift(1).rolling(5).mean())
        d["rvol_tod"] = cv / prev_avg.replace(0, np.nan)
    else:
        d["rvol_tod"] = np.nan
    d["ret_open"] = c / d.day_open - 1
    # regime: how DIRECTIONAL were the previous 10 days? (efficiency ratio of daily closes, known before today opens)
    dclose = c.groupby(day).last()
    er = dclose.diff(10).abs() / dclose.diff().abs().rolling(10).sum().replace(0, np.nan)
    d["reg_er"] = dser.map(er.shift(1))
    if mkt is not None:
        d["mkt_up"] = mkt["mkt_up"].reindex(idx)
        d["mkt_ret"] = mkt["mkt_ret"].reindex(idx)
    else:
        d["mkt_up"] = np.nan
        d["mkt_ret"] = np.nan
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    d["macd_hist"] = macd - macd.ewm(span=9, adjust=False).mean()
    return d


# ----------------------------------------------------------------------------
# THE 24 STRATEGIES   each returns (long_mask, short_mask)
# ----------------------------------------------------------------------------
def s_orb(d):
    ok = d.orh.notna()
    return (ok & (d.close > d.orh) & (d.close.shift(1) <= d.orh) & (d.close > d.vwap),
            ok & (d.close < d.orl) & (d.close.shift(1) >= d.orl) & (d.close < d.vwap))


def s_vwap_pullback(d):
    above = d.close > d.vwap
    was_up = above.rolling(8).sum().shift(1) >= 6
    was_dn = (~above).rolling(8).sum().shift(1) >= 6
    up = d.htf_up & (d.ema9 > d.ema21)
    dn = (~d.htf_up) & (d.ema9 < d.ema21)
    return (up & was_up & (d.low <= d.vwap + 0.1 * d.atr) & above & (d.close > d.open),
            dn & was_dn & (d.high >= d.vwap - 0.1 * d.atr) & ~above & (d.close < d.open))


def s_ema_cross(d):
    cu = (d.ema9 > d.ema21) & (d.ema9.shift(1) <= d.ema21.shift(1))
    cd = (d.ema9 < d.ema21) & (d.ema9.shift(1) >= d.ema21.shift(1))
    return cu & (d.close > d.vwap) & d.htf_up, cd & (d.close < d.vwap) & ~d.htf_up


def s_supertrend(d):
    return ((d.st_dir == 1) & (d.st_dir.shift(1) == -1)), ((d.st_dir == -1) & (d.st_dir.shift(1) == 1))


def s_rsi2(d):
    return (d.rsi2 < 10) & d.htf_up, (d.rsi2 > 90) & ~d.htf_up


def s_bb_revert(d):
    return ((d.close.shift(1) < d.bb_l.shift(1)) & (d.close > d.bb_l) & (d.close > d.open),
            (d.close.shift(1) > d.bb_u.shift(1)) & (d.close < d.bb_u) & (d.close < d.open))


def s_bb_squeeze(d):
    sq = d.bw.shift(1) < d.bw_q.shift(1)
    return (sq & (d.close > d.bb_u) & (d.close.shift(1) <= d.bb_u.shift(1)),
            sq & (d.close < d.bb_l) & (d.close.shift(1) >= d.bb_l.shift(1)))


def s_pdh_pdl(d):
    return ((d.close > d.pdh) & (d.close.shift(1) <= d.pdh) & (d.close > d.vwap),
            (d.close < d.pdl) & (d.close.shift(1) >= d.pdl) & (d.close < d.vwap))


def make_gap_go(th: float = 0.003):
    def s_gap_go(d):
        ok = d.orh.notna()
        return ((d.gap > th) & ok & (d.close > d.orh) & (d.close.shift(1) <= d.orh) & (d.close > d.vwap),
                (d.gap < -th) & ok & (d.close < d.orl) & (d.close.shift(1) >= d.orl) & (d.close < d.vwap))
    return s_gap_go


s_gap_go = make_gap_go(0.003)


def s_nr_break(d):
    rng = d.high - d.low
    nr = rng.shift(1) <= rng.rolling(7).min().shift(1)
    return nr & (d.close > d.high.shift(1)) & d.htf_up, nr & (d.close < d.low.shift(1)) & ~d.htf_up


def s_vol_break(d):
    if not bool(d.has_vol.iloc[0]):
        f = pd.Series(False, index=d.index)
        return f, f
    spike = d.relvol > 2
    return spike & (d.close > d.hh20) & (d.close > d.vwap), spike & (d.close < d.ll20) & (d.close < d.vwap)


def s_vwap_fade(d):
    rng = (d.high - d.low).clip(lower=1e-9)
    lo_w = (np.minimum(d.open, d.close) - d.low) / rng
    up_w = (d.high - np.maximum(d.open, d.close)) / rng
    return ((d.close < d.vwap - 2 * d.atr) & (d.close > d.open) & (lo_w >= 0.4),
            (d.close > d.vwap + 2 * d.atr) & (d.close < d.open) & (up_w >= 0.4))


def s_macd(d):
    cu = (d.macd_hist > 0) & (d.macd_hist.shift(1) <= 0)
    cd = (d.macd_hist < 0) & (d.macd_hist.shift(1) >= 0)
    return cu & d.htf_up & (d.close > d.vwap), cd & ~d.htf_up & (d.close < d.vwap)


def s_sip_orb(d):
    """'Stock in play' opening-range breakout: big gap + unusual volume + market agrees. (needs volume + NIFTY)"""
    play = (d.gap.abs() >= 0.008) & (d.rvol_tod >= 1.5)
    ok = d.orh.notna() & play
    L = ok & (d.gap > 0) & (d.close > d.orh) & (d.close.shift(1) <= d.orh) & (d.close > d.vwap) & (d.mkt_up == 1)
    Sh = ok & (d.gap < 0) & (d.close < d.orl) & (d.close.shift(1) >= d.orl) & (d.close < d.vwap) & (d.mkt_up == 0)
    return L.fillna(False), Sh.fillna(False)


def s_sip_pdh(d):
    """Stock in play breaking yesterday's high/low with the market behind it."""
    play = (d.gap.abs() >= 0.005) & (d.rvol_tod >= 1.5)
    L = play & (d.close > d.pdh) & (d.close.shift(1) <= d.pdh) & (d.close > d.vwap) & (d.mkt_up == 1)
    Sh = play & (d.close < d.pdl) & (d.close.shift(1) >= d.pdl) & (d.close < d.vwap) & (d.mkt_up == 0)
    return L.fillna(False), Sh.fillna(False)


def s_rs_break(d):
    """Relative strength: stock is >0.5% stronger/weaker than NIFTY since the open and breaks its 20-bar high/low."""
    rs = d.ret_open - d.mkt_ret
    L = (rs >= 0.005) & (d.close > d.hh20) & (d.close > d.vwap) & (d.relvol > 1.5) & (d.mkt_up == 1)
    Sh = (rs <= -0.005) & (d.close < d.ll20) & (d.close < d.vwap) & (d.relvol > 1.5) & (d.mkt_up == 0)
    return L.fillna(False), Sh.fillna(False)


# ---- Smart Money Concepts (all causal; see _smc_columns) ------------------------------------------------
def s_fvg_retest(d):
    """Fair value gap: price returns into the gap and closes back out in the trend direction."""
    return d.smc_fvg_long & d.htf_up, d.smc_fvg_short & ~d.htf_up


def s_bos_trend(d):
    """Break of structure = continuation: first close beyond the last swing, with VWAP and 15m trend agreeing."""
    return d.smc_bos_up & d.htf_up & (d.close > d.vwap), d.smc_bos_dn & ~d.htf_up & (d.close < d.vwap)


def s_choch_reversal(d):
    """Change of character: structure breaks AGAINST the prevailing intraday trend."""
    ok = d.tod >= 585                                           # after the first 30 minutes
    return d.smc_choch_up & ok, d.smc_choch_dn & ok


def s_order_block(d):
    """Order block: last opposite candle before a strong structure-breaking move; enter on a rejected retest."""
    return d.smc_ob_long & d.htf_up, d.smc_ob_short & ~d.htf_up


def s_smc_sweep_choch(d):
    """The classic SMC sequence: liquidity swept, then a change of character confirms the reversal."""
    return d.smc_sc_long, d.smc_sc_short


def s_liq_sweep(d):
    """Pure liquidity sweep of the last confirmed swing high/low with a rejection wick."""
    rng = (d.high - d.low).clip(lower=1e-9)
    lo_w = (np.minimum(d.open, d.close) - d.low) / rng
    up_w = (d.high - np.maximum(d.open, d.close)) / rng
    return d.smc_sweep_long & (lo_w >= 0.4) & (d.close > d.open), d.smc_sweep_short & (up_w >= 0.4) & (d.close < d.open)


def s_smt_smc(d):
    """ONE combined strategy: your old SMT trigger (sweep/trap or breakout) CONFIRMED by Smart-Money concepts
    (structure break, fair-value gap, order block, swing sweep). Parameters live in smt_smc.ComboParams."""
    import smt_smc
    cfg = replace(smt.live_config(), max_trades_day=99, stop_after_losses=99)
    g = smt.build_signals(d[["open", "high", "low", "close", "volume"]], cfg)
    for c in d.columns:
        if c.startswith("smc_"):
            g[c] = d[c]                                         # reuse the causal SMC columns already computed
    g = smt_smc.apply(g)
    last = g.iloc[-1]
    d.attrs["info_smt_smc"] = dict(combo_score_long=float(last.combo_score_long), combo_score_short=float(last.combo_score_short),
                                   long_sweep=bool(last.long_sweep), short_sweep=bool(last.short_sweep))
    return g.go_long.fillna(False).astype(bool), g.go_short.fillna(False).astype(bool)


def s_smt_sweep(d):
    """Your current liquidity-sweep + breakout logic, run through the same fair simulator."""
    cfg = replace(smt.live_config(), max_trades_day=99, stop_after_losses=99)
    g = smt.build_signals(d[["open", "high", "low", "close", "volume"]], cfg)
    last = g.iloc[-1]                                      # only a few NUMBERS are kept (a whole table in attrs breaks pandas)
    d.attrs["info_smt_sweep"] = dict(score_long=float(last.score_long), score_short=float(last.score_short),
                                     long_sweep=bool(last.long_sweep), short_sweep=bool(last.short_sweep))
    return g.go_long.fillna(False).astype(bool), g.go_short.fillna(False).astype(bool)


STRATEGIES = {
    "orb":            ("Opening-range breakout (15 min) + VWAP side", s_orb),
    "vwap_pullback":  ("Trend day: pullback to VWAP in direction of trend", s_vwap_pullback),
    "ema_cross":      ("EMA 9/21 cross, VWAP + 15m trend agree", s_ema_cross),
    "supertrend":     ("Supertrend (10,3) flip", s_supertrend),
    "rsi2_pullback":  ("RSI(2) extreme pullback inside 15m trend", s_rsi2),
    "bb_revert":      ("Bollinger band re-entry (mean reversion)", s_bb_revert),
    "bb_squeeze":     ("Bollinger squeeze breakout", s_bb_squeeze),
    "pdh_pdl":        ("Previous-day high/low breakout + VWAP", s_pdh_pdl),
    "gap_go":         ("Gap & go: gap >0.3% then opening-range break", s_gap_go),
    "nr_break":       ("Narrow-range candle breakout with 15m trend", s_nr_break),
    "vol_break":      ("Volume-spike 20-bar breakout (needs volume: stocks)", s_vol_break),
    "vwap_fade":      ("Fade 2 ATR stretch from VWAP (reversal candle)", s_vwap_fade),
    "macd_trend":     ("MACD histogram cross with trend + VWAP", s_macd),
    "sip_orb":        ("Stock in play (gap+volume) opening breakout, market agrees", s_sip_orb),
    "sip_pdh":        ("Stock in play breaking prev-day high/low, market agrees", s_sip_pdh),
    "rs_break":       ("Relative strength vs NIFTY + 20-bar breakout + volume", s_rs_break),
    "fvg_retest":     ("SMC: fair-value-gap retest with rejection, trend agrees", s_fvg_retest),
    "bos_trend":      ("SMC: break of structure (continuation), trend + VWAP agree", s_bos_trend),
    "choch_reversal": ("SMC: change of character (structure break against trend)", s_choch_reversal),
    "order_block":    ("SMC: order-block retest with rejection, trend agrees", s_order_block),
    "smc_sweep_choch": ("SMC: liquidity sweep followed by change of character", s_smc_sweep_choch),
    "liq_sweep":      ("SMC: liquidity sweep of swing high/low with rejection wick", s_liq_sweep),
    "smt_smc":        ("COMBINED: your SMT signal + Smart-Money confirmation (FVG/BOS-CHoCH/OB/sweep)", s_smt_smc),
    "smt_sweep":      ("Your liquidity-sweep / breakout (old SMT alone)", s_smt_sweep),
}


# ----------------------------------------------------------------------------
# SIMULATOR
# ----------------------------------------------------------------------------
def simulate(d: pd.DataFrame, long: pd.Series, short: pd.Series, sl_atr: float = 1.5, rr: float = 2.0,
             be: bool = True, entry_start: str = "09:30", entry_end: str = "14:45", eod: str = "15:15",
             max_per_day: int = 2, stop_after_losses: int = 2, cost_bps: float = 0.0) -> pd.DataFrame:
    n = len(d)
    O, H, Lw, C = (d[k].values for k in ("open", "high", "low", "close"))
    A, tod = d.atr.values, d.tod.values
    ER = d["reg_er"].values if "reg_er" in d.columns else np.full(n, np.nan)
    days = d.index.normalize().values.astype("int64")
    Lv, Sv = long.fillna(False).values.astype(bool), short.fillna(False).values.astype(bool)
    e0, e1, ex = smt.hhmm_to_min(entry_start), smt.hhmm_to_min(entry_end), smt.hhmm_to_min(eod)
    cnt, loss_run, rows = {}, {}, []
    last_exit = -1
    for i in np.flatnonzero(Lv | Sv):
        if i <= last_exit or i + 1 >= n or days[i + 1] != days[i] or not (e0 <= tod[i] <= e1):
            continue
        a = A[i]
        if not np.isfinite(a) or a <= 0:
            continue
        dk = days[i]
        if cnt.get(dk, 0) >= max_per_day or loss_run.get(dk, 0) >= stop_after_losses:
            continue
        side = 1 if (Lv[i] and not Sv[i]) else -1 if (Sv[i] and not Lv[i]) else 0
        if side == 0:
            continue
        j = i + 1
        ent, risk = O[j], sl_atr * a
        sl, tp, sl0 = ent - side * risk, ent + side * rr * risk, ent - side * risk
        be_done, k, px, reason = False, j, None, None
        while k < n and days[k] == dk:
            if side == 1:
                if Lw[k] <= sl:
                    px, reason = min(O[k], sl), ("SL/BE" if be_done else "SL")
                elif H[k] >= tp:
                    px, reason = max(O[k], tp), "TP"
            else:
                if H[k] >= sl:
                    px, reason = max(O[k], sl), ("SL/BE" if be_done else "SL")
                elif Lw[k] <= tp:
                    px, reason = min(O[k], tp), "TP"
            if px is None:
                if be and not be_done:
                    if side == 1 and H[k] >= ent + risk:
                        sl, be_done = max(sl, ent), True
                    if side == -1 and Lw[k] <= ent - risk:
                        sl, be_done = min(sl, ent), True
                if tod[k] >= ex:
                    px, reason = C[k], "EOD"
            if px is not None:
                break
            k += 1
        if px is None:                                         # data ended before square-off
            k -= 1
            px, reason = C[k], "EOD"
        pts = (px - ent) * side
        rows.append(dict(entry_time=d.index[j], exit_time=d.index[k], side="LONG" if side == 1 else "SHORT",
                         entry=ent, sl=sl0, tp=tp, exit=px, reason=reason, points=pts, R=pts / risk,
                         cost_R=(cost_bps / 1e4 * ent) / risk, risk_pct=100 * risk / ent, reg_er=float(ER[i])))
        cnt[dk] = cnt.get(dk, 0) + 1
        loss_run[dk] = loss_run.get(dk, 0) + 1 if pts < 0 else 0 if pts > 0 else loss_run.get(dk, 0)
        last_exit = k
    t = pd.DataFrame(rows)
    if not t.empty:
        t["R_net"] = t.R - t.cost_R
        t["date"] = t.entry_time.dt.date
    return t


def stats(t: pd.DataFrame, col: str = "R_net") -> dict:
    if t is None or t.empty:
        return dict(n=0, win=np.nan, avgR=np.nan, totR=0.0, pf=np.nan, dd=0.0)
    r = t.sort_values("entry_time")[col].values
    wins, loss = r[r > 0].sum(), -r[r < 0].sum()
    eq = np.cumsum(r)
    return dict(n=len(r), win=100 * (r > 0).mean(), avgR=float(r.mean()), totR=float(r.sum()),
                pf=float(wins / loss) if loss > 0 else np.inf, dd=float((np.maximum.accumulate(eq) - eq).max()))
