"""
scanner.py -- live intraday scanner: NIFTY / BANKNIFTY / SENSEX + your stock list, many strategies, Telegram alerts.

    python scanner.py --feed upstox                       # alerts only from strategies in validated.json
    python scanner.py --feed upstox --capital 200000 --risk-pct 0.5 --top 5
    python scanner.py --all-strategies                    # TEST MODE: every strategy (not validated!) - paper only

Run  python rank.py  first: it creates validated.json. With no validated strategy there is nothing to alert on,
and the scanner tells you so instead of guessing.

What it does every 5-minute candle close (within seconds):
  * INDICES : every validated strategy for that index -> instant alert (BUY CE / BUY PE, SL, TP)
  * STOCKS  : scans your whole stocks.txt with the validated strategies, ranks the signals, sends the TOP N
              (best strategy quality + that stock's own record + volume) with entry/SL/TP and share quantity
  * Tracks every alerted trade: breakeven, stop, target and 15:15 square-off alerts (live price every few seconds)
Fair-test rules: signal on candle i, you enter at the OPEN of candle i+1 (alert says "enter at market").
Educational only. No orders are placed. Not financial advice.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

import live_smt as L
import smt_engine as E
import smt_strategy as smt
import strategies as S

IST = smt.IST
INDICES = ["nifty", "banknifty", "sensex"]
LAB = {"nifty": "NIFTY", "banknifty": "BANKNIFTY", "sensex": "SENSEX"}
TRADES_FILE = "scanner_trades.csv"


def read_stocks(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path, encoding="utf-8"):
        s = line.split("#")[0].strip().upper()
        if s:
            out.append(s)
    return list(dict.fromkeys(out))


class Scanner:
    def __init__(self, feed, validated: dict, stocks: list[str], bar_min: int = 5, top_n: int = 5,
                 capital: float = 0.0, risk_pct: float = 0.5, telegram: bool = True, max_open: int = 5,
                 max_stock_alerts_day: int = 0, min_turnover: float = 5e7, lag: float = 1.0, workers: int = 6,
                 all_strategies: bool = False, state_file: str = "scanner_state.json", tick: float = 3.0,
                 include_indices: bool = True, tg=None, stock_mode: str | None = None,
                 stop_after_losses: int = 2, max_trades_symbol_day: int = 3):
        self.feed, self.val = feed, validated
        self.bar_min = int(validated.get("tf", bar_min))          # must match the candle size rank.py tested
        self.hist_days = 12                                        # enough days for the "same time yesterday" volume baseline
        self.stocks = stocks
        self.top_n, self.capital, self.risk_pct = top_n, capital, risk_pct
        self.max_open, self.max_day, self.min_turnover = max_open, max_stock_alerts_day, min_turnover
        self.lag, self.workers, self.tick = lag, workers, tick
        self.state_file = state_file
        ex = validated.get("exits", {})
        self.sl_atr, self.rr, self.max_per_day = ex.get("sl_atr", 1.5), ex.get("rr", 2.0), ex.get("max_per_day", 2)
        self.cfg = smt.Config()                                   # breakeven / square-off rules for step_position
        self.tg = tg or E.Telegram(telegram)
        self.all_strategies = all_strategies
        self.include_indices = include_indices
        self.stop_after_losses, self.max_sym_day = stop_after_losses, max_trades_symbol_day
        # strategy lists
        every = list(S.STRATEGIES)
        self.idx_strats = {i: ([x["strategy"] for x in validated.get("indices", {}).get(i, [])] if not all_strategies else every)
                           for i in INDICES}
        sv = validated.get("stocks", {})
        # which strategies scan the STOCKS:  validated (from rank.py) | smt (your own logic, unvalidated) | all (test)
        validated_stock = [x["strategy"] for x in sv.get("strategies", [])]
        self.stock_mode = "all" if all_strategies else (stock_mode or ("validated" if validated_stock else "smt"))
        self.stock_strats = {"validated": validated_stock, "smt": ["smt_smc"], "all": every}[self.stock_mode]
        self.stock_q = {x["strategy"]: x["avgR_oos"] for x in sv.get("strategies", [])}
        self.per_stock = sv.get("per_stock", {})
        self.idx_q = {(i, x["strategy"]): x["avgR_oos"] for i, v in validated.get("indices", {}).items() for x in v}
        self.idx_conf = {(i, x["strategy"]): x.get("confidence", "weak") for i, v in validated.get("indices", {}).items() for x in v}
        self.stock_conf = {x["strategy"]: x.get("confidence", "weak") for x in sv.get("strategies", [])}
        self.idx_exit = {(i, x["strategy"]): (x.get("sl_atr", self.sl_atr), x.get("rr", self.rr))
                         for i, v in validated.get("indices", {}).items() for x in v}
        self.stock_exit = {x["strategy"]: (x.get("sl_atr", self.sl_atr), x.get("rr", self.rr)) for x in sv.get("strategies", [])}
        # live state
        self.lock = threading.RLock()
        self.pos: list[dict] = []
        self.alerted: set[str] = set()
        self.day = dict(date=None, stock_alerts=0)
        self.sym_day: dict[str, dict] = {}                        # PER SYMBOL: date, trades today, losses in a row
        self.sig_log: list[dict] = []                              # ranked signals sent today (newest first) for the dashboard
        self.last_scan: dict = {}
        self.state: dict[str, dict] = {}                          # per symbol: price, last bar, error (for console / dashboard)
        self.log: list[tuple[pd.Timestamp, str]] = []
        self.holiday_date = None
        self._stop = threading.Event()
        self._load()

    # ------------------------------------------------------------------ persistence
    def _save(self):
        try:
            with open(self.state_file, "w") as f:
                json.dump(dict(date=str(pd.Timestamp.now(tz=IST).date()), pos=self.pos, alerted=sorted(self.alerted),
                               day=self.day, sym_day=self.sym_day, sig_log=self.sig_log[:100]), f, default=str)
        except Exception:
            pass

    def _load(self):
        try:
            data = json.load(open(self.state_file))
        except Exception:
            return
        if data.get("date") != str(pd.Timestamp.now(tz=IST).date()):
            return
        self.pos, self.alerted, self.day = data.get("pos", []), set(data.get("alerted", [])), data.get("day", self.day)
        self.sym_day, self.sig_log = data.get("sym_day", {}), data.get("sig_log", [])

    def _sd(self, sym: str) -> dict:
        today = str(pd.Timestamp.now(tz=IST).date())
        d = self.sym_day.get(sym)
        if not d or d.get("date") != today:
            d = dict(date=today, count=0, loss_run=0)
            self.sym_day[sym] = d
        return d

    def paused_reason(self, sym: str) -> str | None:
        d = self._sd(sym)
        if d["loss_run"] >= self.stop_after_losses:
            return f"{d['loss_run']} loss{'es' if d['loss_run'] != 1 else ''} in a row"
        if d["count"] >= self.max_sym_day:
            return f"{d['count']} trades today (limit)"
        return None

    def paused_symbols(self) -> dict:
        return {s: r for s in list(self.sym_day) if (r := self.paused_reason(s))}

    def _emit(self, plain: str, html: str):
        now = pd.Timestamp.now(tz=IST)
        self.log.insert(0, (now, plain))
        del self.log[200:]
        print(f"[{now:%H:%M:%S}] {plain}", flush=True)
        self.tg.send(html)

    # ------------------------------------------------------------------ data
    def _pair(self, sym: str):
        if sym in INDICES:
            pre = smt.preset_for(sym)
            return pre["gx"], pre["gname"]
        return "NSE", sym

    def _fetch(self, sym: str) -> pd.DataFrame:
        ex, name = self._pair(sym)
        for attempt in range(3):
            try:
                return smt._clean(self.feed.bars(ex, name, self.bar_min, self.hist_days))
            except Exception as e:
                if "429" in str(e) and attempt < 2:
                    time.sleep(4 * (attempt + 1))
                    continue
                raise

    def _fetch_fresh(self, sym: str, expected: pd.Timestamp, wait: float):
        deadline, df, err = time.time() + wait, None, None
        while True:
            try:
                df = self._fetch(sym)
                err = None
                if expected in df.index:
                    return df
            except Exception as e:
                err = e
                if "no candles for today" in str(e):
                    raise
            if time.time() > deadline or self._stop.is_set():
                break
            time.sleep(1.5)
        if df is None:
            raise err or RuntimeError("no data")
        return df

    # ------------------------------------------------------------------ priority score (stocks)
    def _priority(self, d: pd.DataFrame, r, side: int, key: str, q, own_r: float) -> tuple[float, list[str]]:
        """Higher = better. Every point is explained in the alert so you can see WHY a stock ranks first."""
        pts, why = 0.0, []
        if q is not None:
            pts += 4 * q
            why.append(f"strategy tested {q:+.2f}R")
        if own_r:
            pts += 2 * own_r
            why.append(f"this stock's record {own_r:+.2f}R")
        info = d.attrs.get(f"info_{key}") if key in ("smt_sweep", "smt_smc") else None
        if info is not None:
            is_sweep = bool(info["long_sweep"] if side == 1 else info["short_sweep"])
            kind_txt = "sweep" if is_sweep else "breakout"
            if key == "smt_smc":
                sc = float(info["combo_score_long"] if side == 1 else info["combo_score_short"])
                pts += 0.5 * sc
                why.append(f"SMT {kind_txt} + SMC score {int(sc)}/10")
            else:
                sc = float(info["score_long"] if side == 1 else info["score_short"])
                pts += 0.5 * sc
                why.append(f"SMT {kind_txt} score {int(sc)}/6")
        rv = float(r.relvol) if pd.notna(r.relvol) else 0.0
        if rv > 0:
            pts += 0.8 * min(rv, 3.0)
            if rv >= 1.5:
                why.append(f"volume {rv:.1f}x")
        if pd.notna(r.mkt_ret):
            rs = (float(r.ret_open) - float(r.mkt_ret)) * side
            pts += float(np.clip(rs / 0.005, -1, 2))
            if rs >= 0.003:
                why.append("stronger than NIFTY" if side == 1 else "weaker than NIFTY")
        if pd.notna(r.mkt_up):
            agree = (r.mkt_up == 1) == (side == 1)
            pts += 1.0 if agree else -1.0
            why.append("market agrees" if agree else "AGAINST market")
        if bool(r.htf_up) == (side == 1):
            pts += 1.0
            why.append("15m trend agrees")
        ap = float(r.atr / r.close)
        if ap >= 0.002:
            pts += 0.5
        elif ap < 0.001:
            pts -= 1.0
            why.append("tight range (costs bite)")
        return round(pts, 2), why

    # ------------------------------------------------------------------ signal evaluation
    def evaluate(self, sym: str, df: pd.DataFrame, now: pd.Timestamp, mkt=None) -> list[dict]:
        closed, forming = L.split_closed(df, self.bar_min, now)
        closed = smt.drop_short_sessions(closed, self.bar_min, keep_date=now.date())
        if len(closed) < (120 if self.bar_min == 5 else 80):
            return []
        d = S.prepare(closed, mkt=mkt if sym not in INDICES else None)
        r, ts = d.iloc[-1], d.index[-1]
        px = float(df.close.iloc[-1])
        age = (now - (ts + pd.Timedelta(minutes=self.bar_min))).total_seconds()
        turnover = None
        if sym not in INDICES and r.has_vol:
            dv = (closed.close * closed.volume).groupby(closed.index.normalize()).sum()
            turnover = float(dv.iloc[:-1].tail(5).mean()) if len(dv) > 1 else None
        with self.lock:
            self.state[sym] = dict(px=px, bar=ts, age=age, atr=float(r.atr), up=bool(r.htf_up),
                                   above_vwap=bool(r.close > r.vwap), err=None, turnover=turnover)
        if age > 3 * self.bar_min * 60 or not (smt.hhmm_to_min("09:30") <= r.tod <= smt.hhmm_to_min("14:45")):
            return []
        strats = self.idx_strats.get(sym, []) if sym in INDICES else self.stock_strats
        if sym not in INDICES and turnover is not None and turnover < self.min_turnover:
            return []                                              # illiquid stock: skip
        out = []
        for key in strats:
            try:
                Lm, Sm = S.STRATEGIES[key][1](d)
            except Exception:
                continue
            lg, sh = bool(Lm.iloc[-1]), bool(Sm.iloc[-1])
            if lg == sh:
                continue
            side = 1 if lg else -1
            q = self.idx_q.get((sym, key)) if sym in INDICES else self.stock_q.get(key)
            own = (self.per_stock.get(sym, {}).get(key) or {}) if sym not in INDICES else {}
            own_r = own.get("avgR_oos") if (own.get("n_oos") or 0) >= 8 and own.get("avgR_oos") is not None else 0.0
            rv = float(r.relvol) if pd.notna(r.relvol) else 0.0
            if sym in INDICES:
                score, why = (q or 0.0), []
            else:
                score, why = self._priority(d, r, side, key, q, own_r)
            sl_a, rr_ = (self.idx_exit.get((sym, key)) if sym in INDICES else self.stock_exit.get(key)) or (self.sl_atr, self.rr)
            out.append(dict(sym=sym, strategy=key, side=side, ref=float(r.close), atr=float(r.atr), ts=ts.isoformat(),
                            sl_atr=sl_a, rr=rr_, conf=(self.idx_conf.get((sym, key)) if sym in INDICES else self.stock_conf.get(key)) or "weak",
                            px=px, score=float(score), why=why, q=q, own=own_r, relvol=rv, age=age))
        return out

    # ------------------------------------------------------------------ alert text + positions
    def _qty(self, sl_dist: float) -> int | None:
        if self.capital <= 0 or sl_dist <= 0:
            return None
        return int((self.capital * self.risk_pct / 100) // sl_dist)

    def _signal_html(self, s: dict, now: pd.Timestamp, rank: int | None = None) -> tuple[str, str]:
        sym, kind = s["sym"], ("index" if s["sym"] in INDICES else "stock")
        lab = LAB.get(sym, sym)
        sl_d = s.get("sl_atr", self.sl_atr) * s["atr"]
        tp_d = s.get("rr", self.rr) * sl_d
        buy = s["side"] == 1
        icon = "\U0001F7E2" if buy else "\U0001F534"
        sl_px, tp_px = s["ref"] - s["side"] * sl_d, s["ref"] + s["side"] * tp_d
        desc = S.STRATEGIES[s["strategy"]][0]
        if s.get("q") is not None:
            qual = f" (tested OOS {s['q']:+.2f}R, evidence: {s.get('conf', 'weak').upper()} - paper trade first)"
        elif s["strategy"] in ("smt_sweep", "smt_smc"):
            qual = " (your SMT+SMC logic - NOT validated on stocks, paper trade)"
        else:
            qual = " (NOT validated - test mode)"
        if kind == "index":
            step = smt.preset_for(sym)["strike_step"] or 50
            strike = int(round(s["ref"] / step) * step)
            head = f"{icon} <b>{lab} - BUY {strike} {'CE' if buy else 'PE'}</b>"
            extra = f"Option: ATM {strike} {'CE' if buy else 'PE'} - check live premium and spread"
        else:
            head = f"{icon} <b>{'#' + str(rank) + ' ' if rank else ''}{'BUY' if buy else 'SELL (short)'} {lab}</b>  intraday"
            q = self._qty(sl_d)
            extra = (f"Qty for {self.risk_pct:g}% risk of Rs {self.capital:,.0f}: <b>{q}</b> shares" if q is not None
                     else "Set --capital to get share quantity")
        age = (now - (pd.Timestamp(s["ts"]) + pd.Timedelta(minutes=self.bar_min))).total_seconds()
        pri = (f"Priority <b>{s['score']:.1f}</b>: " + ", ".join(s["why"]) + "\n") if (kind == "stock" and s.get("why")) else ""
        html = (f"{head}\nStrategy: {desc}{qual}\n{pri}"
                f"Ref price {s['ref']:,.2f} ({self.bar_min}m candle {pd.Timestamp(s['ts']):%H:%M} closed)\n"
                f"<b>Enter at market on the next candle</b>\n"
                f"Stop: entry {'-' if buy else '+'} {sl_d:,.2f}  (~{sl_px:,.2f})\n"
                f"Target: entry {'+' if buy else '-'} {tp_d:,.2f}  (~{tp_px:,.2f})  | risk {100 * sl_d / s['ref']:.2f}%\n"
                f"{extra}\n"
                + (f"Live price now: {s['px']:,.2f}\n" if abs(s['px'] - s['ref']) > 0 else "")
                + f"\u23F1 {now:%H:%M:%S} IST - {age:.0f}s after candle close")
        plain = f"{lab} {'BUY' if buy else 'SELL'} [{s['strategy']}] ref {s['ref']:.2f}"
        return plain, html

    def _open(self, s: dict):
        sl_d = s.get("sl_atr", self.sl_atr) * s["atr"]
        self.pos.append(dict(id=f"{s['sym']}|{s['strategy']}|{s['ts']}", sym=s["sym"], strategy=s["strategy"],
                             side=s["side"], signal_bar=s["ts"], ref=s["ref"], risk=sl_d, tp_dist=s.get("rr", self.rr) * sl_d,
                             entry=None, sl=None, sl0=None, tp=None, be_done=False, n_done=0, brk=None, status="pending"))

    # ------------------------------------------------------------------ one scan at a candle close
    def scan_once(self, now: pd.Timestamp, due: pd.Timestamp | None = None, dfs: dict | None = None):
        symbols = (INDICES if self.include_indices else ["nifty"]) + self.stocks
        if dfs is None:
            expected = (due - pd.Timedelta(minutes=self.bar_min)) if due is not None else None

            def get(sym):
                try:
                    return sym, (self._fetch_fresh(sym, expected, 30.0) if expected is not None else self._fetch(sym)), None
                except Exception as e:
                    return sym, None, e
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                res = list(ex.map(get, symbols))
            dfs, errs = {}, {}
            for sym, df, e in res:
                if df is not None:
                    dfs[sym] = df
                else:
                    errs[sym] = e
            for sym, e in errs.items():
                with self.lock:
                    self.state[sym] = dict(self.state.get(sym, {}), err=str(e)[:100])
            if errs and len(errs) == len(symbols) and all("no candles for today" in str(e) for e in errs.values()):
                self.holiday_date = now.date()
                print("No candles today for any symbol -> exchange holiday. Idling.", flush=True)
                return
        today = now.date()
        with self.lock:
            if self.day.get("date") != str(today):
                self.day = dict(date=str(today), stock_alerts=0)
            # 1) advance tracked trades with the candles that just closed
            self._advance_positions(dfs, now)
            # 2) new signals
            found = []
            mkt = None
            if "nifty" in dfs:
                try:
                    nc, _ = L.split_closed(dfs["nifty"], self.bar_min, now)
                    mkt = S.market_context(S.prepare(smt.drop_short_sessions(nc, self.bar_min, keep_date=now.date())))
                except Exception:
                    mkt = None
            for sym, df in dfs.items():
                if sym in INDICES and not self.include_indices:
                    continue                                       # indices are handled by the index engine
                try:
                    found += self.evaluate(sym, df, now, mkt)
                except Exception as e:
                    self.state[sym] = dict(self.state.get(sym, {}), err=f"eval: {e}"[:100])
            # PER-SYMBOL stop: a symbol with N losses in a row (or its trade limit) is skipped. Others are unaffected.
            skipped = {}
            allowed = []
            for s_ in found:
                why = self.paused_reason(s_["sym"])
                if why:
                    skipped[s_["sym"]] = why
                else:
                    allowed.append(s_)
            idx_sig = [s_ for s_ in allowed if s_["sym"] in INDICES]
            stk_sig = [s_ for s_ in allowed if s_["sym"] not in INDICES]
            open_keys = {(p["sym"], p["strategy"]) for p in self.pos}
            for s_ in idx_sig:
                key = f"{s_['sym']}|{s_['strategy']}|{s_['ts']}"
                if key in self.alerted or (s_["sym"], s_["strategy"]) in open_keys:
                    continue
                self.alerted.add(key)
                self._sd(s_["sym"])["count"] += 1
                plain, html = self._signal_html(s_, now)
                self._open(s_)
                self._emit(plain, html)
            # STOCKS: highest priority first; only the best few per candle are sent
            fresh = []
            for s_ in sorted(stk_sig, key=lambda x: -x["score"]):
                key = f"{s_['sym']}|{s_['strategy']}|{s_['ts']}"
                day_key = f"{s_['sym']}|{s_['strategy']}|{s_['side']}|{today}"
                if key in self.alerted or day_key in self.alerted or any(p["sym"] == s_["sym"] for p in self.pos):
                    continue
                fresh.append((s_, key, day_key))
            room = self.top_n
            if self.max_day:
                room = min(room, self.max_day - self.day.get("stock_alerts", 0))
            if self.max_open:
                room = min(room, self.max_open - len([p for p in self.pos if p["sym"] not in INDICES]))
            room = max(0, room)
            for rank, (s_, key, day_key) in enumerate(fresh[:room], 1):
                self.alerted.update([key, day_key])
                self.day["stock_alerts"] = self.day.get("stock_alerts", 0) + 1
                self._sd(s_["sym"])["count"] += 1
                plain, html = self._signal_html(s_, now, rank)
                self._open(s_)
                self._emit(plain, html)
                sl_d = s_.get("sl_atr", self.sl_atr) * s_["atr"]
                self.sig_log.insert(0, dict(time=now.strftime("%H:%M:%S"), sym=s_["sym"], side=s_["side"], strategy=s_["strategy"],
                                            priority=s_["score"], why=", ".join(s_["why"]), ref=s_["ref"],
                                            sl=s_["ref"] - s_["side"] * sl_d, tp=s_["ref"] + s_["side"] * s_.get("rr", self.rr) * sl_d,
                                            qty=self._qty(sl_d)))
            del self.sig_log[100:]
            self.last_scan = dict(time=now.strftime("%H:%M:%S"), symbols=len(dfs), signals=len(found),
                                  waiting=max(0, len(fresh) - room), skipped=skipped)
            self._save()
        self.print_status(len(dfs), len(found))

    # ------------------------------------------------------------------ track trades
    def _advance_positions(self, dfs: dict, now: pd.Timestamp):
        for p in list(self.pos):
            df = dfs.get(p["sym"])
            if df is None:
                continue
            closed, _ = L.split_closed(df, self.bar_min, now)
            sb = pd.Timestamp(p["signal_bar"])
            bars = closed[closed.index > sb]
            if bars.empty:
                continue
            if p["status"] == "pending":                           # entry = open of the candle after the signal
                p["entry"] = float(bars.iloc[0].open)
                p["sl"] = p["sl0"] = p["entry"] - p["side"] * p["risk"]
                p["tp"] = p["entry"] + p["side"] * p["tp_dist"]
                p["status"] = "open"
            tod = bars.index.hour * 60 + bars.index.minute
            for k in range(p["n_done"], len(bars)):
                b = bars.iloc[k]
                p["n"] = k + 1
                res = smt.step_position(p, float(b.open), float(b.high), float(b.low), float(b.close), int(tod[k]), self.cfg)
                p["n_done"] = k + 1
                if res is not None:
                    self._close(p, res[0], res[1], bars.index[k], now, live=False)
                    break

    def _close(self, p: dict, px: float, reason: str, ts: pd.Timestamp, now: pd.Timestamp, live: bool):
        if p not in self.pos:
            return
        self.pos.remove(p)
        pts = (px - p["entry"]) * p["side"]
        R = pts / p["risk"]
        lab = LAB.get(p["sym"], p["sym"])
        sd = self._sd(p["sym"])                                    # this symbol's own streak (not shared with others)
        sd["loss_run"] = sd["loss_run"] + 1 if pts < 0 else 0 if pts > 0 else sd["loss_run"]
        if pts < 0 and sd["loss_run"] == self.stop_after_losses:
            nl = f"{sd['loss_run']} loss{'es' if sd['loss_run'] != 1 else ''}"
            self._emit(f"{lab} paused for today ({nl} in a row)",
                       f"\u23F8 <b>{lab} PAUSED for today</b> - {nl} in a row.\n"
                       f"No more signals for {lab} until tomorrow. Other symbols are NOT affected.")
        icon = "\u2705" if pts > 0 else "\u274C" if pts < 0 else "\u2796"
        name = {"TP": "TARGET HIT", "SL": "STOP-LOSS HIT", "SL/BE": "STOPPED AT BREAKEVEN", "EOD": "SQUARE-OFF (15:15)"}.get(reason, reason)
        self._emit(f"{lab} {name} {pts:+.2f} ({R:+.2f}R) [{p['strategy']}]",
                   f"{icon} <b>{lab} - {name}</b>  (exit now)\nStrategy: {p['strategy']}\n"
                   f"Entry {p['entry']:,.2f} -> Exit {px:,.2f} | <b>{R:+.2f}R</b>\n\u23F1 {now:%H:%M:%S} IST")
        try:
            new = not os.path.exists(TRADES_FILE)
            with open(TRADES_FILE, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["symbol", "strategy", "side", "signal_bar", "entry", "exit", "reason", "points", "R"])
                w.writerow([p["sym"], p["strategy"], p["side"], p["signal_bar"], round(p["entry"], 2), round(px, 2),
                            reason, round(pts, 2), round(R, 2)])
        except OSError:
            pass

    def tick_once(self, now: pd.Timestamp):
        """Live price for OPEN trades only (few symbols): breakeven / stop / target touched between candles."""
        with self.lock:
            live = [p for p in self.pos if p["status"] == "open"]
        if not live or not hasattr(self.feed, "ltp"):
            return
        pairs = {self._pair(p["sym"]): p["sym"] for p in live}
        try:
            px = self.feed.ltp(list(pairs))
        except Exception:
            return
        with self.lock:
            for pair, price in px.items():
                sym = pairs[pair]
                for p in [q for q in self.pos if q["sym"] == sym and q["status"] == "open"]:
                    side, lab = p["side"], LAB.get(sym, sym)
                    if self.cfg.be_on and not p["be_done"] and ((price >= p["entry"] + p["risk"]) if side == 1 else (price <= p["entry"] - p["risk"])):
                        p["be_done"], p["sl"] = True, p["entry"]
                        self._emit(f"{lab} move SL to entry [{p['strategy']}]",
                                   f"\U0001F6E1 <b>{lab}</b> reached 1R - <b>move stop to entry {p['entry']:,.2f}</b>\n"
                                   f"Strategy: {p['strategy']} | \u23F1 {now:%H:%M:%S} IST")
                    hit = ("SL" if price <= p["sl"] else "TP" if price >= p["tp"] else None) if side == 1 else \
                          ("SL" if price >= p["sl"] else "TP" if price <= p["tp"] else None)
                    if hit:
                        self._close(p, p["tp"] if hit == "TP" else price, "TP" if hit == "TP" else ("SL/BE" if p["be_done"] else "SL"), now, now, True)
            self._save()

    # ------------------------------------------------------------------ loops
    def _in_session(self, now: pd.Timestamp) -> bool:
        tod = now.hour * 60 + now.minute
        return now.weekday() < 5 and 9 * 60 + 15 <= tod <= 15 * 60 + 31 and self.holiday_date != now.date()

    def print_status(self, n_sym: int, n_sig: int):
        now = pd.Timestamp.now(tz=IST)
        print(f"[{now:%H:%M:%S}] scanned {n_sym} symbols | signals this candle: {n_sig} | open trades: {len(self.pos)}", flush=True)
        for i in INDICES:
            x = self.state.get(i)
            if x and x.get("px"):
                print(f"   {LAB[i]:<10}{x['px']:>11,.2f}  trend {'UP' if x['up'] else 'DN'}  "
                      f"VWAP {'above' if x['above_vwap'] else 'below'}  strategies: {', '.join(self.idx_strats.get(i, [])) or 'none validated'}",
                      flush=True)

    def _tick_loop(self):
        while not self._stop.is_set():
            try:
                now = pd.Timestamp.now(tz=IST)
                if self._in_session(now):
                    self.tick_once(now)
            except Exception as e:
                print(f"tick error: {e}", flush=True)
            self._stop.wait(self.tick)

    def run(self):
        threading.Thread(target=self._tick_loop, daemon=True).start()
        n_idx = sum(len(v) for v in self.idx_strats.values())
        mode_txt = {"validated": "validated strategies only", "smt": "YOUR SMT logic (not validated on stocks - paper trade)",
                    "all": "TEST MODE: all strategies, not validated"}[self.stock_mode]
        self.tg.send(f"\u2705 <b>Stock scanner started</b>\nStocks: {len(self.stocks)} | mode: {mode_txt}\n"
                     f"Top {self.top_n} by priority per candle | each stock pauses after {self.stop_after_losses} losses in a row"
                     + ("" if not self.include_indices else
                        f"\nIndices: {', '.join(LAB[i] + ' (' + str(len(self.idx_strats[i])) + ')' for i in INDICES)}"))
        print(f"Scanner: {len(self.stocks)} stocks, index strategies {n_idx}, stock strategies {len(self.stock_strats)}", flush=True)
        if self.include_indices and n_idx == 0 and not self.stock_strats:
            print("NO validated strategies in validated.json -> nothing to alert on. Run rank.py (or use --all-strategies for paper testing).")
        last_due = None
        try:
            now = pd.Timestamp.now(tz=IST)
            self.scan_once(now, None)                               # startup picture (alerts only if a fresh signal exists)
        except Exception as e:
            print(f"startup scan error: {e}", flush=True)
        while not self._stop.is_set():
            try:
                now = pd.Timestamp.now(tz=IST)
                if self._in_session(now):
                    due = now.floor(f"{self.bar_min}min")
                    if due != last_due and (due.hour * 60 + due.minute) >= 9 * 60 + 15 + self.bar_min and (now - due).total_seconds() >= self.lag:
                        last_due = due
                        self.scan_once(now, due)
                    self._stop.wait(0.5)
                else:
                    self._stop.wait(20)
            except Exception as e:
                print(f"loop error: {e}", flush=True)
                self._stop.wait(3)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="scanner").start()

    def open_view(self) -> list[dict]:
        """Open tracked trades with live P&L in R (for the dashboard)."""
        out = []
        with self.lock:
            for p in self.pos:
                st = self.state.get(p["sym"], {})
                px = st.get("px")
                row = dict(sym=p["sym"], side=p["side"], strategy=p["strategy"], status=p["status"], entry=p["entry"],
                           sl=p["sl"], tp=p["tp"], px=px, be=p["be_done"])
                if p["status"] == "open" and px:
                    row["R"] = (px - p["entry"]) * p["side"] / p["risk"]
                out.append(row)
        return out

    def stop(self):
        self._stop.set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feed", choices=["upstox"], default="upstox")
    ap.add_argument("--validated", default="validated.json")
    ap.add_argument("--stocks-file", default="stocks.txt")
    ap.add_argument("--top", type=int, default=5, help="max stock alerts per candle")
    ap.add_argument("--capital", type=float, default=0.0, help="your capital in Rs (for share quantity)")
    ap.add_argument("--risk-pct", type=float, default=0.5, help="percent of capital risked per stock trade")
    ap.add_argument("--max-open", type=int, default=5, help="max open stock trades at once")
    ap.add_argument("--max-stock-alerts-day", type=int, default=0, help="0 = no daily cap (default)")
    ap.add_argument("--stock-mode", choices=["validated", "smt", "all"], help="validated = rank.py results; smt = your own SMT logic (unvalidated); all = test")
    ap.add_argument("--stop-after-losses", type=int, default=2, help="pause a symbol for the day after N losses in a row")
    ap.add_argument("--max-trades-symbol-day", type=int, default=3)
    ap.add_argument("--no-indices", action="store_true", help="scan stocks only (use when the index engine runs separately)")
    ap.add_argument("--min-turnover", type=float, default=5e7, help="skip stocks below this avg daily turnover (Rs)")
    ap.add_argument("--all-strategies", action="store_true", help="TEST MODE: alert on every strategy, validated or not")
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args()
    val = {}
    if os.path.exists(a.validated):
        val = json.load(open(a.validated))
    elif not a.all_strategies and a.stock_mode != "smt":
        print(f"{a.validated} not found. Run:  python rank.py --feed upstox --months 6   (or use --stock-mode smt / --all-strategies)")
        return
    feed = L.make_feed(a.feed)
    sc = Scanner(feed, val, read_stocks(a.stocks_file), top_n=a.top, capital=a.capital, risk_pct=a.risk_pct,
                 telegram=not a.no_telegram, max_open=a.max_open, max_stock_alerts_day=a.max_stock_alerts_day,
                 min_turnover=a.min_turnover, all_strategies=a.all_strategies, stock_mode=a.stock_mode,
                 stop_after_losses=a.stop_after_losses, max_trades_symbol_day=a.max_trades_symbol_day,
                 include_indices=not a.no_indices)
    try:
        sc.run()
    except KeyboardInterrupt:
        sc.stop()


if __name__ == "__main__":
    main()
