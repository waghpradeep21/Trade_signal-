"""
live_smt.py -- Live monitor for Smart Money Trap v2 (uses smt_strategy.py).

What it does every cycle (default 60 s):
  1. Pulls latest 5m candles (yfinance) and drops the still-forming candle for signals
  2. Pulls NSE option chain every few minutes -> Call wall / Put wall (highest OI strikes)
  3. Runs the strategy on CLOSED candles, shows: levels, buy/sell plan, SL, TP, no-entry reasons
  4. Tracks today's paper trades (live SL/TP check) and alerts on new signals/exits

Run:
    python live_smt.py --symbol nifty
    python live_smt.py --symbol nifty --telegram          # needs TELEGRAM_TOKEN, TELEGRAM_CHAT_ID env vars
    python live_smt.py --symbol sensex --call-wall 85000 --put-wall 83000   # Sensex: NSE chain N/A -> manual walls
    python live_smt.py --replay sample_5m.csv --start-bar 1000              # offline demo

Educational only. Signals only - no orders are placed.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from dataclasses import replace

import numpy as np
import pandas as pd
import requests

import smt_strategy as smt

IST = smt.IST
NSE_HOME = "https://www.nseindia.com"
NSE_API_IDX = NSE_HOME + "/api/option-chain-indices"
NSE_API_EQ = NSE_HOME + "/api/option-chain-equities"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": NSE_HOME + "/option-chain",
}


# ----------------------------------------------------------------------------
# NSE OPTION CHAIN  ->  OI walls
# ----------------------------------------------------------------------------
class NSEChain:
    """NSE needs browser-like headers + cookies from a normal page first."""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(HEADERS)

    def _warm(self):
        self.s.get(NSE_HOME, timeout=10)
        self.s.get(NSE_HOME + "/option-chain", timeout=10)

    def fetch(self, symbol: str = "NIFTY", is_stock: bool = False) -> dict:
        last = "unknown"
        for attempt in range(3):
            try:
                if attempt == 0 and not self.s.cookies:
                    self._warm()
                r = self.s.get(NSE_API_EQ if is_stock else NSE_API_IDX, params={"symbol": symbol}, timeout=10)
                if r.status_code == 200 and r.text.lstrip().startswith("{") and r.json().get("records"):
                    return r.json()
                last = f"HTTP {r.status_code}"
                self._warm()
            except requests.RequestException as e:
                last = str(e)[:120]
                time.sleep(1.5)
        raise RuntimeError(f"NSE option chain not reachable ({last})")


def parse_walls(payload: dict, expiry: str | None = None) -> dict:
    """Highest Call OI strike ABOVE spot = resistance; highest Put OI strike BELOW spot = support."""
    rec = payload["records"]
    spot = float(rec["underlyingValue"])
    exp = expiry or rec["expiryDates"][0]                 # nearest expiry
    rows = [x for x in rec["data"] if x.get("expiryDate") == exp]
    ce = {x["strikePrice"]: x["CE"].get("openInterest", 0) for x in rows if "CE" in x}
    pe = {x["strikePrice"]: x["PE"].get("openInterest", 0) for x in rows if "PE" in x}
    above = {k: v for k, v in ce.items() if k >= spot}
    below = {k: v for k, v in pe.items() if k <= spot}
    top = lambda dct, n=3: sorted(dct, key=dct.get, reverse=True)[:n]
    return dict(
        spot=spot, expiry=exp,
        call_wall=float(top(above, 1)[0]) if above else 0.0,
        put_wall=float(top(below, 1)[0]) if below else 0.0,
        call_top3=top(above), put_top3=top(below),
        pcr=round(sum(pe.values()) / max(sum(ce.values()), 1), 2),
        step=(int(min(np.diff(sorted(ce))) if len(ce) > 1 else 0) or None),
        fetched=pd.Timestamp.now(tz=IST),
    )


# ----------------------------------------------------------------------------
# HELPERS
# ----------------------------------------------------------------------------
def telegram(msg: str):
    tok, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": msg}, timeout=8)
    except requests.RequestException:
        pass


def split_closed(df: pd.DataFrame, bar_min: int, now: pd.Timestamp):
    """Closed candles for signals; the forming candle (if any) only for live price/H/L."""
    closed = df[df.index + pd.Timedelta(minutes=bar_min) <= now]
    forming = df[df.index + pd.Timedelta(minutes=bar_min) > now]
    return closed, (forming.iloc[-1] if len(forming) else None)


def plan_for(r, side: str, cfg: smt.Config) -> dict:
    """Same SL/TP maths as the backtest, for the signal candle."""
    a, c = r.atr, r.close
    if side == "LONG":
        sweep = bool(r.long_sweep)
        lvl = r.sweep_dn_lvl if sweep else r.brk_up_lvl
        raw = r.low - cfg.sl_buf * a if sweep else min(r.low, lvl) - cfg.sl_buf * a
        sl = max(raw, c - cfg.max_risk * a)
        risk = c - sl
        t1, tp = c + cfg.t1_r * risk, c + (cfg.t1_r if cfg.exit_plan == "t1" else cfg.rr) * risk
    else:
        sweep = bool(r.short_sweep)
        lvl = r.sweep_up_lvl if sweep else r.brk_dn_lvl
        raw = r.high + cfg.sl_buf * a if sweep else max(r.high, lvl) + cfg.sl_buf * a
        sl = min(raw, c + cfg.max_risk * a)
        risk = sl - c
        t1, tp = c - cfg.t1_r * risk, c - (cfg.t1_r if cfg.exit_plan == "t1" else cfg.rr) * risk
    strike = int(round(c / cfg.strike_step) * cfg.strike_step)
    return dict(side=side, kind="SWEEP (trap reversal)" if sweep else "BREAKOUT", level=lvl, entry=c, sl=sl, tp=tp,
                t1=t1, t1_r=cfg.t1_r, tp_r=(cfg.t1_r if cfg.exit_plan == "t1" else cfg.rr), plan=cfg.exit_plan,
                risk=risk, strike=strike, opt=f"{strike} {'CE' if side == 'LONG' else 'PE'}",
                opt_sl=cfg.opt_delta * risk, opt_t1=cfg.opt_delta * risk * cfg.t1_r,
                opt_tp=cfg.opt_delta * risk * (cfg.t1_r if cfg.exit_plan == "t1" else cfg.rr))


def blockers(r, cfg: smt.Config, now: pd.Timestamp, cw, pw) -> list[str]:
    """Reasons NOT to enter right now."""
    out = []
    t = r.tod
    if t < smt.hhmm_to_min(cfg.entry_start):
        out.append(f"Before {cfg.entry_start} - opening noise, no entries")
    if t > smt.hhmm_to_min(cfg.entry_end):
        out.append(f"After {cfg.entry_end} - no new entries, square-off {cfg.eod_exit}")
    if cfg.avoid_expiry and now.weekday() == cfg.expiry_weekday:
        out.append("Expiry day filter ON - no entries")
    if not r.wall_ok_long:
        out.append(f"NO CE: price within {cfg.wall_buf} ATR of CALL wall {cw:.0f}")
    if not r.wall_ok_short:
        out.append(f"NO PE: price within {cfg.wall_buf} ATR of PUT wall {pw:.0f}")
    if r.oi_state == "Short buildup":
        out.append("NO CE: futures OI shows fresh shorts")
    if r.oi_state == "Long buildup":
        out.append("NO PE: futures OI shows fresh longs")
    if abs(r.close - r.vwap) < 0.15 * r.atr:
        out.append("Price glued to VWAP - chop zone, wait")
    return out


def levels_list(r, cw, pw):
    items = [("VWAP", r.vwap), ("Prev Day High", r.pdh), ("Prev Day Low", r.pdl),
             ("OR High", r.orh), ("OR Low", r.orl), ("Swing High", r.swh), ("Swing Low", r.swl),
             ("CALL wall (OI)", cw), ("PUT wall (OI)", pw)]
    return sorted([(n, float(v)) for n, v in items if v is not None and not pd.isna(v) and v > 0],
                  key=lambda x: -x[1])


def blended_points(side: int, entry: float, px: float, t1: float | None, t1_hit: bool, cfg) -> float:
    """Index points of the WHOLE position if it is closed at `px`. With the 'split' plan half was already sold at Target 1."""
    if cfg.exit_plan == "split" and t1_hit and t1 is not None:
        f = cfg.t1_frac
        return f * (t1 - entry) * side + (1 - f) * (px - entry) * side
    return (px - entry) * side


def open_trade_state(trade, d, live_hi, live_lo, cfg):
    """Current SL (after breakeven / after Target 1), Target 1 / Target 2 status and live SL/TP hit check for an open trade."""
    side = 1 if trade["side"].startswith("LONG") else -1
    ent, tp, sl0 = trade["entry"], trade["tp"], trade["sl"]
    risk = abs(ent - sl0)
    t1 = trade.get("t1") if hasattr(trade, "get") else None
    if t1 is None or (isinstance(t1, float) and np.isnan(t1)):
        t1 = ent + side * cfg.t1_r * risk
    after = d[d.index > trade["entry_time"]]
    hi = np.nanmax([after.high.max() if len(after) else np.nan, live_hi])
    lo = np.nanmin([after.low.min() if len(after) else np.nan, live_lo])
    t1_reached = bool((side == 1 and hi >= t1) or (side == -1 and lo <= t1))
    cur_sl = sl0
    if cfg.be_on and ((side == 1 and hi >= ent + cfg.be_r * risk) or (side == -1 and lo <= ent - cfg.be_r * risk)):
        cur_sl = ent
    if cfg.exit_plan == "split" and t1_reached:
        cur_sl = ent                                       # rest of the position is risk-free after Target 1
    hit = None
    if side == 1:
        hit = "SL" if live_lo <= cur_sl else "TP" if live_hi >= tp else None
    else:
        hit = "SL" if live_hi >= cur_sl else "TP" if live_lo <= tp else None
    return dict(side=side, cur_sl=cur_sl, sl0=sl0, entry=ent, tp=tp, t1=t1, t1_hit=t1_reached, plan=cfg.exit_plan,
                t1_r=cfg.t1_r, tp_r=(cfg.t1_r if cfg.exit_plan == "t1" else cfg.rr), risk=risk, hit=hit, be=cur_sl != sl0)


# ----------------------------------------------------------------------------
# ONE CYCLE
# ----------------------------------------------------------------------------
def make_feed(name: str):
    if name == "upstox":
        from upstox_feed import UpstoxFeed
        return UpstoxFeed()
    from groww_feed import GrowwFeed
    return GrowwFeed()


class Monitor:
    def __init__(self, a):
        self.a = a
        pre = smt.preset_for(a.symbol)
        self.pre = pre
        self.cfg = replace(smt.live_config(), strike_step=pre["strike_step"] or 50, expiry_weekday=pre["expiry_weekday"],
                           avoid_expiry=a.avoid_expiry)
        self.chain = NSEChain()
        self.gfeed = None
        if a.feed != "yahoo" and not a.replay:
            self.gfeed = make_feed(a.feed)
        self.walls = None
        self.wall_err = None
        self.alerted: set[str] = set()
        self.bar_min = int(a.interval.rstrip("m"))
        self.full = smt.load_csv(a.replay) if a.replay else None
        self.k = a.start_bar

    # --- option-chain walls (manual override wins; NSE only supports NIFTY here)
    def refresh_walls(self, now):
        a = self.a
        if a.call_wall or a.put_wall:
            self.walls = dict(call_wall=a.call_wall, put_wall=a.put_wall, source="manual", pcr=None, expiry="-",
                              fetched=now)
            return
        if a.replay:   # demo: fake chain around price so the filters can be seen working
            px = self.full.close.iloc[self.k - 1]
            st = self.pre["strike_step"] or smt.approx_step(px)
            self.walls = dict(call_wall=round(px * 1.005 / st) * st, put_wall=round(px * 0.995 / st) * st,
                              source="DEMO", pcr=None, expiry="-", fetched=now)
            return
        if self.gfeed is None and self.pre.get("nse_symbol") is None:
            self.wall_err = "Sensex is BSE - NSE chain not available; pass --call-wall/--put-wall manually"
            return
        due = self.walls is None or (now - self.walls["fetched"]).total_seconds() >= a.wall_refresh
        if not due:
            return
        try:
            if self.gfeed:
                w = self.gfeed.walls(self.pre["gx"], self.pre["gname"])
            else:
                w = parse_walls(self.chain.fetch(self.pre["nse_symbol"], self.pre["is_stock"]))
                w["source"] = "NSE live"
            self.walls, self.wall_err = w, None
        except Exception as e:                      # keep last good walls, show warning
            self.wall_err = str(e)

    def get_bars(self):
        if self.full is not None:
            df = self.full.iloc[:self.k]
            now = df.index[-1] + pd.Timedelta(minutes=self.bar_min)
            return df, now
        now = pd.Timestamp.now(tz=IST)
        if self.gfeed:
            return smt._clean(self.gfeed.bars(self.pre["gx"], self.pre["gname"], self.bar_min, 7)), now
        return smt.load_yfinance(self.pre["ticker"], self.a.interval, "7d"), now

    def cycle(self, last_step=True):
        now_wall = pd.Timestamp.now(tz=IST)
        df, now = self.get_bars()
        closed, forming = split_closed(df, self.bar_min, now)
        self.refresh_walls(now)
        w = self.walls or {}
        step = self.pre["strike_step"] or w.get("step") or smt.approx_step(float(df.close.iloc[-1]))
        cfg = replace(self.cfg, strike_step=int(step), call_wall=float(w.get("call_wall") or 0),
                      put_wall=float(w.get("put_wall") or 0))
        if self.pre["is_stock"] and self.a.avoid_expiry:      # stock options: expiry date comes from the chain
            try:
                is_exp = pd.to_datetime(w.get("expiry"), format="%d-%b-%Y").date() == now.date()
            except (ValueError, TypeError):
                is_exp = False
            cfg = replace(cfg, expiry_weekday=now.weekday() if is_exp else 9)
        cw, pw = cfg.call_wall or None, cfg.put_wall or None

        d = smt.build_signals(closed, cfg)
        r = d.iloc[-1]
        live_px = float(df.close.iloc[-1])
        live_hi = float(forming.high) if forming is not None else float(r.high)
        live_lo = float(forming.low) if forming is not None else float(r.low)

        # ---- today's paper trades (re-simulated from closed candles every cycle)
        trades = smt.backtest(d, cfg)
        today = d.index[-1].normalize()
        td = trades[trades.entry_time >= today] if len(trades) else trades
        fresh_after = d.index[-1] - pd.Timedelta(minutes=self.bar_min)
        events = []
        for _, t in td.iterrows():
            key_e = f"E{t.entry_time}"
            if t.entry_time >= fresh_after and key_e not in self.alerted:
                self.alerted.add(key_e)
                events.append(("ENTRY", t))
            if t.reason != "END" and t.exit_time >= fresh_after and f"X{t.exit_time}" not in self.alerted:
                self.alerted.add(f"X{t.exit_time}")
                events.append(("EXIT", t))
        open_t = td.iloc[-1] if len(td) and td.iloc[-1].reason == "END" else None

        # ---- build screen
        L = []
        bar = "=" * 64
        L += [bar, f" SMT-v2 LIVE  {self.a.symbol.upper()}   {now_wall:%d-%b %H:%M:%S} IST   (candle {self.a.interval})", bar]
        L.append(f" Price {live_px:,.2f}   last closed candle {d.index[-1]:%H:%M}   ATR {r.atr:.1f}")
        L.append(f" 15m trend: {'UP' if r.close > r.htf_ema else 'DOWN'}   VWAP: {r.vwap:,.1f} "
                 f"({'ABOVE' if r.close > r.vwap else 'BELOW'})   OI-trap: "
                 f"{'BULL TRAP' if r.bull_trap else 'BEAR TRAP' if r.bear_trap else 'none'}")
        if w:
            L.append(f" OI walls [{w.get('source')}]  CALL {cfg.call_wall:.0f} | PUT {cfg.put_wall:.0f}"
                     + (f" | PCR {w['pcr']}" if w.get("pcr") else "") + f" | expiry {w.get('expiry')}")
        if self.wall_err:
            L.append(f" ! walls: {self.wall_err}")

        L += ["", " KEY LEVELS (price marker >>)"]
        placed = False
        for n, v in levels_list(r, cw, pw):
            if not placed and v < live_px:
                L.append(f"  >> {live_px:>10,.1f}   PRICE NOW"); placed = True
            L.append(f"     {v:>10,.1f}   {n}   ({v - live_px:+.0f})")
        if not placed:
            L.append(f"  >> {live_px:>10,.1f}   PRICE NOW")

        lv = [(n, v) for n, v in levels_list(r, cw, pw) if n != "VWAP"]
        up_l = min([x for x in lv if x[1] > live_px], key=lambda x: x[1], default=None)
        dn_l = max([x for x in lv if x[1] < live_px], key=lambda x: x[1], default=None)
        L += ["", " WATCH PLAN (signals fire only when a 5m candle CLOSES)"]
        if up_l:
            L.append(f"  BUY CE : 5m close ABOVE {up_l[1]:,.0f} ({up_l[0]})  [breakout]  or sweep below {dn_l[1] if dn_l else 0:,.0f} and close back above [bear trap]")
        if dn_l:
            L.append(f"  BUY PE : 5m close BELOW {dn_l[1]:,.0f} ({dn_l[0]})  [breakdown] or sweep above {up_l[1] if up_l else 0:,.0f} and close back below [bull trap]")
        L.append(f"  Typical risk ~{r.atr:.0f} pts index (cap {cfg.max_risk * r.atr:.0f}) -> option ~{cfg.opt_delta * r.atr:.0f} pts; targets {cfg.t1_r:g}R / {cfg.rr:g}R")

        if self.pre["is_stock"]:
            L.append("  Stock option: check bid-ask spread + OI of the strike BEFORE buying; skip if illiquid")
        bl = blockers(r, cfg, d.index[-1] + pd.Timedelta(minutes=self.bar_min), cw or 0, pw or 0)
        L += ["", " DO NOT ENTER IF:" if bl else " Entry filters: all clear"]
        L += [f"  x {b}" for b in bl]

        L += ["", " SIGNAL"]
        sig = "LONG" if r.go_long else "SHORT" if r.go_short else None
        if sig:
            p = plan_for(r, sig, cfg)
            L += [f"  >>> BUY {p['opt']}  [{p['kind']}] on level {p['level']:,.0f}",
                  f"      Underlying entry {p['entry']:,.1f} | SL {p['sl']:,.1f} | TP {p['tp']:,.1f} | risk {p['risk']:.0f} pts",
                  f"      Option est: SL ~{p['opt_sl']:.0f} pts, TP ~{p['opt_tp']:.0f} pts  (check real premium!)",
                  f"      Skip if price already moved >0.3 ATR ({0.3 * r.atr:.0f} pts) beyond entry."]
        else:
            L.append("  none on last closed candle")

        if open_t is not None:
            s = open_trade_state(open_t, d, live_hi, live_lo, cfg)
            pnl = (live_px - open_t.entry) * s["side"]
            L += ["", f" OPEN PAPER TRADE: {open_t.side} {open_t.atm_strike} ({open_t.type}) since {open_t.entry_time:%H:%M}",
                  f"  entry {open_t.entry:,.1f} | SL {s['cur_sl']:,.1f}{' (breakeven)' if s['be'] else ''} | TP {s['tp']:,.1f}"
                  f" | now {pnl:+.1f} pts ({pnl / s['risk']:+.2f}R)"]
            if s["hit"]:
                L.append(f"  !!! {s['hit']} touched live - exit now")
        if len(td):
            done = td[td.reason != "END"]
            L += ["", f" TODAY: {len(td)} trade(s), closed P&L {done.points.sum():+.1f} pts"]
        L.append(bar)

        if last_step:
            if sys.stdout.isatty() and not self.a.replay:
                print("\033[2J\033[H", end="")
            print("\n".join(L))

        for kind, t in events:
            if kind == "ENTRY":
                msg = (f"SMT {self.a.symbol.upper()} {t.entry_time:%H:%M} ENTRY {t.side} {t.atm_strike} [{t.type}] "
                       f"entry {t.entry} SL {t.sl} TP {t.tp}")
            else:
                msg = f"SMT {self.a.symbol.upper()} EXIT {t.side} {t.reason} {t.points:+.1f} pts ({t.R:+.2f}R)"
            print(f"ALERT> {msg}")
            telegram(msg)
            with open("live_signals.csv", "a", newline="") as f:
                csv.writer(f).writerow([pd.Timestamp.now(tz=IST).isoformat(), msg])

    def run(self):
        if self.a.replay:
            while self.k <= len(self.full):
                self.cycle(last_step=(self.k == len(self.full)) or self.a.show_all)
                self.k += 1
                if self.a.delay:
                    time.sleep(self.a.delay)
            return
        while True:
            try:
                self.cycle()
            except Exception as e:
                print(f"[{pd.Timestamp.now(tz=IST):%H:%M:%S}] cycle error: {e}")
            if self.a.once:
                return
            time.sleep(max(1, self.a.refresh - (time.time() % self.a.refresh) + 2))   # align to the minute


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default="nifty", help="nifty | sensex | any NSE F&O stock e.g. RELIANCE")
    p.add_argument("--interval", default="5m")
    p.add_argument("--feed", choices=["yahoo", "upstox", "groww"], default="yahoo", help="price/OI data source")
    p.add_argument("--refresh", type=int, default=60, help="seconds between updates")
    p.add_argument("--wall-refresh", type=int, default=180, help="seconds between NSE option-chain pulls")
    p.add_argument("--call-wall", type=float, default=0.0, help="manual override")
    p.add_argument("--put-wall", type=float, default=0.0, help="manual override")
    p.add_argument("--avoid-expiry", action="store_true")
    p.add_argument("--telegram", action="store_true", help="(uses TELEGRAM_TOKEN / TELEGRAM_CHAT_ID env vars)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--replay", help="CSV of 5m bars: offline demo, steps one candle per cycle")
    p.add_argument("--start-bar", type=int, default=300)
    p.add_argument("--delay", type=float, default=0.0)
    p.add_argument("--show-all", action="store_true", help="replay: print dashboard every step")
    a = p.parse_args()
    Monitor(a).run()


if __name__ == "__main__":
    main()
