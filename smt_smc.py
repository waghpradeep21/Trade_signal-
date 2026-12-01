"""
smt_smc.py -- ONE strategy = your OLD SMT logic + the four Smart-Money concepts.

HOW THEY ARE COMBINED (confluence, not a pile of separate signals)
  TRIGGER    : your old SMT signal, exactly as before (smt_strategy.build_signals):
               liquidity sweep / trap reversal, or breakout, with its score, VWAP/trend/OI filters.
  CONFIRM    : at least `min_confirm` of these 4 Smart-Money checks must agree with the trade direction:
     1. STRUCTURE : a break of structure (BOS) or change of character (CHoCH) in the trade direction
                    within the last `structure_bars` candles.
     2. FVG       : a candle touched a still-unfilled fair value gap (bullish gap for longs, bearish for shorts)
                    within the last `fvg_bars` candles.
     3. ORDER BLOCK: a candle touched a still-valid order block in the trade direction within `ob_bars` candles.
     4. SWEEP     : price swept the last confirmed swing low (longs) / swing high (shorts) and closed back
                    inside within `sweep_bars` candles  (liquidity taken, trap set).
  RESULT     : go_long / go_short only when SMT fires AND enough SMC checks agree.
               (A plain SMT signal with too little confirmation is kept in raw_go_long/raw_go_short and shown as
                "waiting" so you can see what was filtered.)

  combo_score = old SMT score (0-6) + number of SMC confirmations (0-4)  ->  used to rank signals.

CHANGE THE RULES HERE: edit ComboParams below. Typical changes:
  min_confirm = 1  -> more signals, weaker filter      min_confirm = 3 -> far fewer, stricter
  turn a check off with use_fvg=False, use_ob=False, ...
Then TEST the change with:  python rank.py --feed upstox --months 36 --tf 15   (strategy name: smt_smc)

All SMC columns are computed with NO look-ahead (see strategies._smc_columns). Educational only.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class ComboParams:
    min_confirm: int = 2          # how many of the enabled SMC checks must agree (1..4)
    structure_bars: int = 6       # BOS / CHoCH within the last N candles
    sweep_bars: int = 6           # swing-liquidity sweep within the last N candles
    fvg_bars: int = 3             # touched an unfilled fair-value gap within the last N candles
    ob_bars: int = 3              # touched a valid order block within the last N candles
    use_structure: bool = True
    use_fvg: bool = True
    use_ob: bool = True
    use_sweep: bool = True


DEFAULT = ComboParams()


def _recent(d: pd.DataFrame, col: str, n: int) -> pd.Series:
    return d[col].astype(float).rolling(n, min_periods=1).max() > 0


def apply(d: pd.DataFrame, p: ComboParams = DEFAULT) -> pd.DataFrame:
    """d = output of smt_strategy.build_signals() that ALSO has the smc_* columns.
    Returns a copy where go_long / go_short are the CONFIRMED signals."""
    if "smc_bos_up" not in d.columns:                       # compute them if the caller did not
        import strategies as S
        d = d.copy()
        for k, v in S._smc_columns(d).items():
            d["smc_" + k] = v
    out = d.copy()
    n_enabled = sum([p.use_structure, p.use_fvg, p.use_ob, p.use_sweep])
    need = min(p.min_confirm, max(n_enabled, 1))
    zero = pd.Series(False, index=d.index)
    flags = {}
    for side, (bos, choch, fvg, ob, sweep) in (("long", ("smc_bos_up", "smc_choch_up", "smc_fvg_touch_long", "smc_ob_touch_long", "smc_sweep_long")),
                                                ("short", ("smc_bos_dn", "smc_choch_dn", "smc_fvg_touch_short", "smc_ob_touch_short", "smc_sweep_short"))):
        st = (_recent(d, bos, p.structure_bars) | _recent(d, choch, p.structure_bars)) if p.use_structure else zero
        fv = _recent(d, fvg, p.fvg_bars) if p.use_fvg else zero
        obk = _recent(d, ob, p.ob_bars) if p.use_ob else zero
        sw = _recent(d, sweep, p.sweep_bars) if p.use_sweep else zero
        out[f"c_struct_{side}"], out[f"c_fvg_{side}"], out[f"c_ob_{side}"], out[f"c_sweep_{side}"] = st, fv, obk, sw
        flags[side] = st.astype(int) + fv.astype(int) + obk.astype(int) + sw.astype(int)
    out["smc_long_n"], out["smc_short_n"] = flags["long"], flags["short"]
    out["raw_go_long"], out["raw_go_short"] = d["go_long"].astype(bool), d["go_short"].astype(bool)
    out["go_long"] = out["raw_go_long"] & (out["smc_long_n"] >= need)
    out["go_short"] = out["raw_go_short"] & (out["smc_short_n"] >= need)
    out["combo_score_long"] = d["score_long"] + out["smc_long_n"]
    out["combo_score_short"] = d["score_short"] + out["smc_short_n"]
    out["combo_need"] = need
    return out


def describe(r: pd.Series, side: str) -> str:
    """Human-readable confirmation list for an alert, e.g.  'structure OK, FVG OK, order block no, sweep OK (3/4)'"""
    parts = [("structure", f"c_struct_{side}"), ("FVG", f"c_fvg_{side}"), ("order block", f"c_ob_{side}"), ("sweep", f"c_sweep_{side}")]
    txt = ", ".join(f"{name} {'OK' if bool(r.get(col, False)) else 'no'}" for name, col in parts)
    return f"{txt} ({int(r.get(f'smc_{side}_n', 0))}/4, need {int(r.get('combo_need', 0))})"
