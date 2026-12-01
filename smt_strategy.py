"""
Smart Money Trap v2 [Options helper] -- Python port of the Pine Script strategy.
Works on Nifty / Sensex (5m or 15m data). Educational only, not financial advice.

Usage:
    python smt_strategy.py --symbol nifty  --source yfinance
    python smt_strategy.py --symbol sensex --source csv --file sensex_5m.csv
    python smt_strategy.py --symbol nifty  --source csv --file nifty_fut_5m.csv --use-oi --call-wall 25000 --put-wall 24800

CSV columns: datetime, open, high, low, close, volume [, oi]   (datetime in IST)
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

IST = "Asia/Kolkata"

# ----------------------------------------------------------------------------
# CONFIG  (same names/defaults as the Pine inputs)
# ----------------------------------------------------------------------------
@dataclass
class Config:
    # Levels
    swing_len: int = 20
    or_mins: int = 15
    # Options / OI
    call_wall: float = 0.0          # highest CALL OI strike (0 = off)
    put_wall: float = 0.0           # highest PUT OI strike (0 = off)
    wall_buf: float = 0.5           # block entry within x ATR of opposite wall
    use_fut_oi: bool = False        # needs an 'oi' column in data
    oi_len: int = 5
    strike_step: int = 50           # Nifty 50, Sensex 100
    opt_delta: float = 0.5
    avoid_expiry: bool = False
    expiry_weekday: int = 1         # Python: Mon=0 Tue=1 Wed=2 Thu=3 Fri=4  (VERIFY current expiry day)
    # Volume
    use_vol: bool = True
    vol_len: int = 20
    vol_mult: float = 1.5
    wick_min: float = 0.45
    body_min: float = 0.55
    abs_range: float = 0.6
    # Trend
    htf: str = "15min"
    htf_len: int = 50
    # Entries
    enable_long: bool = True
    enable_short: bool = True
    use_sweep: bool = True
    use_brk: bool = True
    min_score: int = 4
    entry_start: str = "09:30"
    entry_end: str = "14:45"
    eod_exit: str = "15:15"
    # Risk
    atr_len: int = 14
    sl_buf: float = 0.25
    max_risk: float = 1.5
    rr: float = 3.0                  # final target (Target 2) in R
    t1_r: float = 2.0                # first target (Target 1) in R
    exit_plan: str = "hold"          # hold  = exit all at Target 2 (3R); Target 1 is only an alert (original behaviour)
                                     # t1    = exit all at Target 1 (2R)
                                     # split = book t1_frac at Target 1 (2R), stop of the rest -> entry, rest runs to Target 2 (3R)
    t1_frac: float = 0.5             # share booked at Target 1 when exit_plan == "split"
    be_on: bool = True
    be_r: float = 1.0
    trap_exit: bool = True
    trap_bars: int = 3
    # Optional tightening (defaults = original Pine behaviour)
    strict_no_volume: bool = False   # no volume data (index feed): don't give the free volume point in the score
    trend_align: bool = False        # sweep entries must agree with the 15m trend
    use_swing_levels: bool = True    # False = ignore the noisy 20-bar swing high/low levels
    max_trades_day: int = 99
    stop_after_losses: int = 99      # stop trading the day after N losing trades in a row
    chop_atr: float = 0.0            # block entries when |close - VWAP| < x ATR (chop zone). 0 = off
    max_candle_atr: float = 0.0      # block entries on a signal candle wider than x ATR (chasing). 0 = off
    session_start: str = "09:15"     # first candle of the session (NSE/BSE 09:15, MCX 09:00)


def _mcx(name: str, step: int) -> dict:
    """MCX commodity: candles come from the nearest-expiry FUTURES contract. Hours: verify with MCX (they shift with US DST)."""
    return dict(ticker=None, strike_step=step, expiry_weekday=9, nse_symbol=None, is_stock=False, gx="MCX", gname=name,
                commodity=True, sess=("09:00", "23:30"), entry=("09:30", "22:45"), eod="23:15")


PRESETS = {
    "crudeoil":   _mcx("CRUDEOIL", 50),
    "naturalgas": _mcx("NATURALGAS", 5),
    "gold":       _mcx("GOLD", 100),
    "silver":     _mcx("SILVER", 500),
    "copper":     _mcx("COPPER", 5),
    "nifty":  dict(ticker="^NSEI",  strike_step=50,  expiry_weekday=1, nse_symbol="NIFTY", is_stock=False, gx="NSE", gname="NIFTY"),   # Tue (verify)
    "sensex": dict(ticker="^BSESN", strike_step=100, expiry_weekday=3, nse_symbol="SENSEX",    is_stock=False, gx="BSE", gname="SENSEX"),   # Thu (verify)
    "banknifty": dict(ticker="^NSEBANK", strike_step=100, expiry_weekday=1, nse_symbol="BANKNIFTY", is_stock=False, gx="NSE", gname="BANKNIFTY"),  # monthly expiry (verify)
}


def live_config() -> "Config":
    """Tighter settings for LIVE option trading. Backtest them yourself before trusting them:
         python smt_strategy.py --symbol banknifty --source yfinance
    Why each one is on:
      strict_no_volume : index feeds have NO volume, so the old code gave a free score point on every candle
      trend_align      : sweep (reversal) entries must agree with the 15m trend -> fewer counter-trend traps
      use_swing_levels : the rolling 20-bar high/low is noise; only PDH/PDL/OR/OI walls are real levels
      chop_atr         : no entries when price is glued to VWAP
      max_candle_atr   : no entries on huge candles (you would be chasing)
      max_trades_day / stop_after_losses : stop overtrading and revenge trades
    """
    return Config(strict_no_volume=True, trend_align=True, use_swing_levels=False,
                  chop_atr=0.15, max_candle_atr=2.5, max_trades_day=3, stop_after_losses=2)


def preset_for(name: str) -> dict:
    """Index preset, or any NSE F&O stock (e.g. RELIANCE). Stock strike step is read from the live option chain."""
    if name.lower() in PRESETS:
        return dict(PRESETS[name.lower()])
    s = name.upper()
    return dict(ticker=f"{s}.NS", strike_step=None, expiry_weekday=1, nse_symbol=s, is_stock=True, gx="NSE", gname=s)


def session_minutes(pre: dict) -> tuple[int, int]:
    """(open, close) of the instrument's session in minutes after midnight IST."""
    a, b = pre.get("sess", ("09:15", "15:30"))
    return hhmm_to_min(a), hhmm_to_min(b)


def make_cfg(pre: dict, **kw) -> "Config":
    """live_config() adapted to the instrument (session hours, strike step, expiry day). kw overrides win."""
    base = live_config()
    if pre.get("commodity"):
        base = replace(base, session_start=pre["sess"][0], entry_start=pre["entry"][0],
                       entry_end=pre["entry"][1], eod_exit=pre["eod"])
    base = replace(base, strike_step=pre["strike_step"] or 50, expiry_weekday=pre["expiry_weekday"])
    return replace(base, **kw)


def approx_step(price: float) -> int:
    """Fallback only when the option chain is unreachable - VERIFY against the real chain."""
    return 5 if price < 500 else 10 if price < 1000 else 20 if price < 2000 else 50 if price < 5000 else 100


def hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


# ----------------------------------------------------------------------------
# DATA LOADERS
# ----------------------------------------------------------------------------
def _clean(df: pd.DataFrame, session: tuple[int, int] = (555, 930)) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).lower() for c in df.columns]
    if df.index.tz is None:
        df.index = df.index.tz_localize(IST)
    else:
        df.index = df.index.tz_convert(IST)
    for c in ("open", "high", "low", "close"):
        if c not in df.columns:
            raise ValueError(f"missing column: {c}")
    if "volume" not in df.columns:
        df["volume"] = 0.0
    df = df[~df.index.duplicated()].sort_index()
    # keep NSE/BSE cash session only
    t = df.index.hour * 60 + df.index.minute
    df = df[(t >= session[0]) & (t <= session[1])]
    return df.dropna(subset=["open", "high", "low", "close"])


def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    tcol = next(c for c in df.columns if c.lower() in ("datetime", "date", "time", "timestamp"))
    df[tcol] = pd.to_datetime(df[tcol])
    df = df.set_index(tcol)
    return _clean(df)


def load_yfinance(ticker: str, interval: str = "5m", period: str = "30d") -> pd.DataFrame:
    import yfinance as yf
    df = yf.download(ticker, interval=interval, period=period, progress=False, auto_adjust=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if df.empty:
        raise RuntimeError("yfinance returned no data (market closed / ticker blocked?)")
    return _clean(df)


# ----------------------------------------------------------------------------
# INDICATORS + SIGNALS  (vectorised; mirrors the Pine logic line by line)
# ----------------------------------------------------------------------------
def _first_level(conds, levels) -> pd.Series:
    """Pine: a ? x : b ? y : c ? z : na  -> first true condition wins."""
    return pd.Series(np.select([c.values for c in conds], [l.values for l in levels], default=np.nan),
                     index=conds[0].index)


def build_signals(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    d = df.copy()
    idx = d.index
    day = idx.normalize()
    d["tod"] = idx.hour * 60 + idx.minute
    o, h, l, c, v = d.open, d.high, d.low, d.close, d.volume.fillna(0)

    # --- ATR (Wilder / RMA, same as ta.atr)
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean()
    atr = d["atr"]

    # --- VWAP, resets every day (falls back to avg price when index has no volume)
    hlc3 = (h + l + c) / 3
    has_vol = bool(v.sum() > 0)
    if has_vol:
        d["vwap"] = (hlc3 * v).groupby(day).cumsum() / v.groupby(day).cumsum().replace(0, np.nan)
    else:
        d["vwap"] = hlc3.groupby(day).cumsum() / (hlc3.groupby(day).cumcount() + 1)
    vwap = d["vwap"]

    # --- candle anatomy
    rng = (h - l).clip(lower=0.05)
    body = (c - o).abs()
    up_wr = (h - np.maximum(o, c)) / rng
    lo_wr = (np.minimum(o, c) - l) / rng
    body_r = body / rng

    # --- volume
    vol_ma = v.rolling(cfg.vol_len).mean()
    vol_spike = has_vol & (v > vol_ma * cfg.vol_mult)
    vol_ok = (not cfg.use_vol) or (not has_vol) or vol_spike
    vol_ok = vol_ok if isinstance(vol_ok, pd.Series) else pd.Series(bool(vol_ok), index=idx)
    d["vol_spike"] = vol_spike if isinstance(vol_spike, pd.Series) else pd.Series(False, index=idx)
    d["absorb"] = d["vol_spike"] & (rng < cfg.abs_range * atr)

    # --- levels
    d["pdh"] = pd.Series(day, index=idx).map(h.groupby(day).max().shift(1))
    d["pdl"] = pd.Series(day, index=idx).map(l.groupby(day).min().shift(1))
    or_start = hhmm_to_min(cfg.session_start)
    in_or = (d.tod >= or_start) & (d.tod < or_start + cfg.or_mins)
    or_done = d.tod >= or_start + cfg.or_mins
    d["orh"] = pd.Series(day, index=idx).map(h.where(in_or).groupby(day).max()).where(or_done)
    d["orl"] = pd.Series(day, index=idx).map(l.where(in_or).groupby(day).min()).where(or_done)
    d["swh"] = h.rolling(cfg.swing_len).max().shift(1)
    d["swl"] = l.rolling(cfg.swing_len).min().shift(1)
    cw = pd.Series(cfg.call_wall if cfg.call_wall > 0 else np.nan, index=idx)
    pw = pd.Series(cfg.put_wall if cfg.put_wall > 0 else np.nan, index=idx)

    # --- higher-timeframe trend: EMA of the PREVIOUS completed HTF bar (no look-ahead)
    htf_close = c.resample(cfg.htf, offset="15min").last().dropna()   # offset aligns bins to 09:15
    htf_ema = htf_close.ewm(span=cfg.htf_len, adjust=False).mean().shift(1)
    d["htf_ema"] = htf_ema.reindex(idx, method="ffill")
    htf_up = c > d["htf_ema"]

    # --- futures OI buildup
    has_oi = cfg.use_fut_oi and ("oi" in d.columns) and d["oi"].notna().any()
    if has_oi:
        oi_chg = d["oi"] - d["oi"].shift(cfg.oi_len)
        pr_chg = c - c.shift(cfg.oi_len)
        long_build = (pr_chg > 0) & (oi_chg > 0)
        short_build = (pr_chg < 0) & (oi_chg > 0)
        short_cover = (pr_chg > 0) & (oi_chg < 0)
        long_unwind = (pr_chg < 0) & (oi_chg < 0)
    else:
        long_build = short_build = short_cover = long_unwind = pd.Series(False, index=idx)
    d["oi_state"] = np.select(
        [long_build, short_build, short_cover, long_unwind],
        ["Long buildup", "Short buildup", "Short covering", "Long unwinding"],
        default="N/A" if not has_oi else "Flat")
    oi_ok_long, oi_ok_short = ~short_build, ~long_build

    # --- OI wall filter
    wall_ok_long = ~((cw > c) & ((cw - c) < cfg.wall_buf * atr))
    wall_ok_short = ~((pw < c) & ((c - pw) < cfg.wall_buf * atr))
    d["wall_ok_long"], d["wall_ok_short"] = wall_ok_long, wall_ok_short

    # --- trap / sweep
    sweep_up = lambda lvl: lvl.notna() & (h > lvl) & (c < lvl)
    sweep_dn = lambda lvl: lvl.notna() & (l < lvl) & (c > lvl)
    brk_up = lambda lvl: lvl.notna() & (c > lvl) & (c.shift(1) <= lvl)
    brk_dn = lambda lvl: lvl.notna() & (c < lvl) & (c.shift(1) >= lvl)

    ups = [cw, d.pdh, d.orh] + ([d.swh] if cfg.use_swing_levels else [])
    dns = [pw, d.pdl, d.orl] + ([d.swl] if cfg.use_swing_levels else [])
    d["sweep_up_lvl"] = _first_level([sweep_up(x) for x in ups], ups)
    d["sweep_dn_lvl"] = _first_level([sweep_dn(x) for x in dns], dns)
    d["brk_up_lvl"] = _first_level([brk_up(x) for x in ups], ups)
    d["brk_dn_lvl"] = _first_level([brk_dn(x) for x in dns], dns)
    d["bull_trap"] = d.sweep_up_lvl.notna()
    d["bear_trap"] = d.sweep_dn_lvl.notna()

    i = lambda s: s.astype(int)
    vol_pt = i(vol_ok) * (0 if (cfg.strict_no_volume and not has_vol) else 1)
    d["score_long"] = (i(d.bear_trap) + i(lo_wr >= cfg.wick_min) + vol_pt + i(c > vwap)
                       + i(htf_up) + i(c > o))
    d["score_short"] = (i(d.bull_trap) + i(up_wr >= cfg.wick_min) + vol_pt + i(c < vwap)
                        + i(~htf_up) + i(c < o))

    long_brk = (cfg.use_brk & d.brk_up_lvl.notna() & (body_r >= cfg.body_min) & (up_wr < 0.3)
                & vol_ok & (c > vwap) & htf_up)
    short_brk = (cfg.use_brk & d.brk_dn_lvl.notna() & (body_r >= cfg.body_min) & (lo_wr < 0.3)
                 & vol_ok & (c < vwap) & ~htf_up)
    d["long_sweep"] = cfg.use_sweep & d.bear_trap & (d.score_long >= cfg.min_score) & (htf_up | (not cfg.trend_align))
    d["short_sweep"] = cfg.use_sweep & d.bull_trap & (d.score_short >= cfg.min_score) & (~htf_up | (not cfg.trend_align))
    d["long_brk"], d["short_brk"] = long_brk, short_brk

    # --- final entry flags
    in_win = (d.tod >= hhmm_to_min(cfg.entry_start)) & (d.tod <= hhmm_to_min(cfg.entry_end))
    exp_ok = not (cfg.avoid_expiry) or pd.Series(idx.weekday != cfg.expiry_weekday, index=idx)
    exp_ok = exp_ok if isinstance(exp_ok, pd.Series) else pd.Series(True, index=idx)
    raw_long = cfg.enable_long & (d.long_sweep | d.long_brk) & oi_ok_long & wall_ok_long
    raw_short = cfg.enable_short & (d.short_sweep | d.short_brk) & oi_ok_short & wall_ok_short
    ok = in_win & exp_ok
    if cfg.chop_atr > 0:
        ok = ok & ((c - vwap).abs() >= cfg.chop_atr * atr)
    if cfg.max_candle_atr > 0:
        ok = ok & ((h - l) <= cfg.max_candle_atr * atr)
    d["go_long"] = ok & raw_long & ~raw_short
    d["go_short"] = ok & raw_short & ~raw_long
    return d


# ----------------------------------------------------------------------------
# BACKTEST ENGINE (bar by bar; one position at a time, like the Pine strategy)
# ----------------------------------------------------------------------------
def backtest(d: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    n = len(d)
    O, H, L, C = (d[k].values for k in ("open", "high", "low", "close"))
    A = d.atr.values
    tod = d.tod.values
    days = d.index.normalize().values
    eod = hhmm_to_min(cfg.eod_exit)

    trades, pos = [], 0
    ent = sl = tp = risk = brk = np.nan
    ent_i = 0
    be_done = False
    kind = ""
    strike = 0

    day_cnt = loss_run = 0
    cur_day = days[0]
    t1 = np.nan
    t1_hit = False
    booked = 0.0            # share of the position already sold at Target 1 ("split" plan)
    booked_pts = 0.0        # points made on that share (per whole unit)
    plan = cfg.exit_plan

    def close_trade(i, px, reason):
        nonlocal pos, loss_run
        pts = booked_pts + (1.0 - booked) * (px - ent) * pos
        loss_run = loss_run + 1 if pts < 0 else 0 if pts > 0 else loss_run
        trades.append(dict(
            entry_time=d.index[ent_i], exit_time=d.index[i], side="LONG/CE" if pos == 1 else "SHORT/PE",
            type=kind, atm_strike=strike, entry=round(ent, 2), sl=round(sl0, 2), tp=round(tp, 2),
            exit=round(px, 2), reason=reason, points=round(pts, 2), R=round(pts / risk, 2),
            est_option_pts=round(cfg.opt_delta * pts, 2), t1=round(t1, 2), t1_hit=bool(t1_hit or reason == "TP")))
        pos = 0

    sl0 = np.nan
    for i in range(n):
        if days[i] != cur_day:
            cur_day, day_cnt, loss_run = days[i], 0, 0
        was_flat = pos == 0

        # ---------- manage open position
        if pos != 0 and i > ent_i:
            if days[i] != days[ent_i]:                     # safety: never hold overnight
                close_trade(i, O[i], "EOD"); 
            else:
                exited = False
                if pos == 1:
                    if L[i] <= sl:
                        close_trade(i, min(O[i], sl), "SL" if not be_done else "SL/BE"); exited = True
                    elif H[i] >= tp:
                        close_trade(i, max(O[i], tp), "TP"); exited = True
                    elif not t1_hit and H[i] >= t1:
                        t1_hit = True
                        if plan == "split":
                            booked, booked_pts = cfg.t1_frac, cfg.t1_frac * (max(O[i], t1) - ent)
                            sl, be_done = max(sl, ent), True
                else:
                    if H[i] >= sl:
                        close_trade(i, max(O[i], sl), "SL" if not be_done else "SL/BE"); exited = True
                    elif L[i] <= tp:
                        close_trade(i, min(O[i], tp), "TP"); exited = True
                    elif not t1_hit and L[i] <= t1:
                        t1_hit = True
                        if plan == "split":
                            booked, booked_pts = cfg.t1_frac, cfg.t1_frac * (ent - min(O[i], t1))
                            sl, be_done = min(sl, ent), True
                if not exited:
                    # breakeven
                    if cfg.be_on and not be_done:
                        if pos == 1 and H[i] >= ent + cfg.be_r * risk:
                            sl, be_done = max(sl, ent), True
                        if pos == -1 and L[i] <= ent - cfg.be_r * risk:
                            sl, be_done = min(sl, ent), True
                    # trap exit: breakout closed back inside the level
                    if (cfg.trap_exit and not np.isnan(brk) and i - ent_i <= cfg.trap_bars
                            and ((pos == 1 and C[i] < brk) or (pos == -1 and C[i] > brk))):
                        close_trade(i, C[i], "TRAP EXIT")
                    elif tod[i] >= eod:
                        close_trade(i, C[i], "EOD")

        # ---------- new entry (decided on bar close, filled at that close)
        if was_flat and pos == 0 and (d.go_long.values[i] or d.go_short.values[i]) and tod[i] < eod \
                and day_cnt < cfg.max_trades_day and loss_run < cfg.stop_after_losses:
            a = A[i]
            if np.isnan(a):
                continue
            if d.go_long.values[i]:
                sweep = bool(d.long_sweep.values[i])
                lvl = d.sweep_dn_lvl.values[i] if sweep else d.brk_up_lvl.values[i]
                raw = L[i] - cfg.sl_buf * a if sweep else min(L[i], lvl) - cfg.sl_buf * a
                s = max(raw, C[i] - cfg.max_risk * a)
                r = C[i] - s
                if r <= 0:
                    continue
                pos, ent, sl, risk = 1, C[i], s, r
                t1 = C[i] + cfg.t1_r * r
                tp = t1 if plan == "t1" else C[i] + cfg.rr * r
            else:
                sweep = bool(d.short_sweep.values[i])
                lvl = d.sweep_up_lvl.values[i] if sweep else d.brk_dn_lvl.values[i]
                raw = H[i] + cfg.sl_buf * a if sweep else max(H[i], lvl) + cfg.sl_buf * a
                s = min(raw, C[i] + cfg.max_risk * a)
                r = s - C[i]
                if r <= 0:
                    continue
                pos, ent, sl, risk = -1, C[i], s, r
                t1 = C[i] - cfg.t1_r * r
                tp = t1 if plan == "t1" else C[i] - cfg.rr * r
            sl0, brk = sl, (np.nan if sweep else lvl)
            ent_i, be_done = i, False
            t1_hit, booked, booked_pts = False, 0.0, 0.0
            day_cnt += 1
            kind = "SWEEP" if sweep else "BREAKOUT"
            strike = int(round(C[i] / cfg.strike_step) * cfg.strike_step)

    if pos != 0:                                           # data ended while in trade
        close_trade(n - 1, C[-1], "END")
    return pd.DataFrame(trades)


def summarize(t: pd.DataFrame) -> str:
    if t.empty:
        return "No trades generated."
    wins, losses = t[t.points > 0], t[t.points <= 0]
    gp, gl = wins.points.sum(), -losses.points.sum()
    eq = t.points.cumsum()
    dd = (eq.cummax() - eq).max()
    return (f"Trades        : {len(t)}\n"
            f"Win rate      : {len(wins) / len(t) * 100:.1f}%\n"
            f"Total points  : {t.points.sum():.1f}   (est. option pts @delta: {t.est_option_pts.sum():.1f})\n"
            f"Avg R         : {t.R.mean():.2f}\n"
            f"Profit factor : {gp / gl if gl > 0 else float('inf'):.2f}\n"
            f"Max drawdown  : {dd:.1f} pts")


def snapshot(d: pd.DataFrame) -> str:
    """Dashboard equivalent of the Pine info table for the latest bar."""
    r = d.iloc[-1]
    trap = "BULL TRAP" if r.bull_trap else "BEAR TRAP" if r.bear_trap else "None"
    sig = "BUY CE" if r.go_long else "BUY PE" if r.go_short else "-"
    return (f"[{d.index[-1]}]  close {r.close:.2f}\n"
            f"HTF trend: {'UP' if r.close > r.htf_ema else 'DOWN'} | VWAP: {'ABOVE' if r.close > r.vwap else 'BELOW'}"
            f" | Trap: {trap} | OI: {r.oi_state} | Absorb: {'YES' if r.absorb else 'No'}\n"
            f"Signal on last bar: {sig}")


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default="nifty", help="nifty | banknifty | sensex | NSE stock e.g. RELIANCE")
    p.add_argument("--source", choices=["yfinance", "csv"], default="yfinance")
    p.add_argument("--file")
    p.add_argument("--interval", default="5m")
    p.add_argument("--call-wall", type=float, default=0.0)
    p.add_argument("--put-wall", type=float, default=0.0)
    p.add_argument("--use-oi", action="store_true")
    p.add_argument("--avoid-expiry", action="store_true")
    p.add_argument("--out", default="trades.csv")
    a = p.parse_args()

    pre = preset_for(a.symbol)
    cfg = replace(live_config(), strike_step=pre["strike_step"] or 50, expiry_weekday=pre["expiry_weekday"],
                  call_wall=a.call_wall, put_wall=a.put_wall, use_fut_oi=a.use_oi,
                  avoid_expiry=a.avoid_expiry)

    df = load_csv(a.file) if a.source == "csv" else load_yfinance(pre["ticker"], a.interval)
    print(f"Loaded {len(df)} bars  {df.index[0]} -> {df.index[-1]}")
    if df.volume.sum() == 0:
        print("NOTE: no volume in data (index feed). Volume filter auto-disabled -> use futures data for real volume/OI.")

    if pre["strike_step"] is None:
        cfg = replace(cfg, strike_step=approx_step(float(df.close.iloc[-1])))
    d = build_signals(df, cfg)
    trades = backtest(d, cfg)
    print(summarize(trades))
    if not trades.empty:
        trades.to_csv(a.out, index=False)
        print(f"Trades saved to {a.out}")
    print(snapshot(d))


if __name__ == "__main__":
    main()
