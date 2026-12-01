"""
smt_engine.py -- ONE process watches NIFTY + BANKNIFTY + SENSEX together and sends Telegram alerts
within seconds of the 5m candle closing. No separate windows.

Run (headless, alerts only):
    python smt_engine.py --feed upstox
    python smt_engine.py --feed upstox --symbols nifty,banknifty,sensex --heads-up
    python smt_engine.py --feed yahoo            # works, but Yahoo candles arrive late -> alerts are late

Or just run the dashboard (it starts this engine inside itself):
    streamlit run dashboard.py
(Run EITHER the dashboard OR this file with Telegram on -- not both, or you get duplicate alerts.)

Env vars: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, UPSTOX_ANALYTICS_TOKEN (for --feed upstox)

How the speed works:
  * Sleeps until the exact 5m boundary (e.g. 10:15:00), then polls every ~1.5 s until the new closed
    candle shows up in the feed, evaluates all indices in parallel, and fires Telegram immediately.
  * Between boundaries it polls the live price every few seconds to catch SL / TP / breakeven touches
    on an open trade in real time (not only at candle close).
  * Telegram sending runs in its own thread so a slow Telegram call never delays the next signal.

A signal on a 5m strategy is only confirmed when the candle CLOSES -- nothing can be "exact" before that
without repainting. --heads-up gives an early, clearly-labelled WARNING when price crosses a key level
mid-candle; it is NOT a trade signal.

Educational only. Signals only - no orders are placed.
"""
from __future__ import annotations

import argparse
import csv
import os
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pandas as pd
import requests

import live_smt as L
import smt_strategy as smt

IST = smt.IST
DEFAULT_SYMBOLS = ["nifty", "banknifty", "sensex"]
INDICES = ["nifty", "banknifty", "sensex"]
COMMODITIES = ["crudeoil", "naturalgas", "gold", "silver", "copper"]
LABEL = {"nifty": "NIFTY", "banknifty": "BANKNIFTY", "sensex": "SENSEX", "crudeoil": "CRUDE OIL",
         "naturalgas": "NATURAL GAS", "gold": "GOLD", "silver": "SILVER", "copper": "COPPER"}
DEFAULT_EXIT = dict(exit_plan="hold", t1_r=2.0, rr=3.0, t1_frac=0.5)


HISTORY_FILE = "trade_history.csv"      # every closed trade, appended forever -> feeds the dashboard calendar
HISTORY_COLS = ["symbol", "entry_time", "exit_time", "side", "type", "atm_strike", "entry", "sl", "tp",
                "exit", "reason", "points", "R", "t1_hit"]


def _migrate_history():
    """Older trade_history.csv files have 13 columns. Add the new `t1_hit` column once so new rows line up."""
    try:
        if not os.path.exists(HISTORY_FILE):
            return
        h = pd.read_csv(HISTORY_FILE)
        if "t1_hit" not in h.columns:
            h["t1_hit"] = ""
            h[HISTORY_COLS].to_csv(HISTORY_FILE, index=False)
    except Exception:
        pass


def label(sym: str) -> str:
    return LABEL.get(sym, sym.upper())


def group_of(sym: str) -> str:
    """'index' | 'commodity' | 'stock' - drives session hours, colours and which alerts are sent."""
    if sym in INDICES:
        return "index"
    return "commodity" if smt.PRESETS.get(sym.lower(), {}).get("commodity") else "stock"


def plan_text(plan: str, t1_r: float, rr: float, frac: float = 0.5) -> str:
    return {"hold": f"Hold to Target 2 ({rr:g}R) - Target 1 ({t1_r:g}R) is an alert only",
            "t1": f"Exit everything at Target 1 ({t1_r:g}R)",
            "split": f"Book {frac * 100:.0f}% at Target 1 ({t1_r:g}R), SL of the rest to entry, rest to Target 2 ({rr:g}R)"}[plan]


# ----------------------------------------------------------------------------
# TELEGRAM (background sender, retries, never blocks the signal loop)
# ----------------------------------------------------------------------------
class Telegram:
    def __init__(self, enabled: bool = True):
        self.tok = os.getenv("TELEGRAM_TOKEN")
        self.chat = os.getenv("TELEGRAM_CHAT_ID")
        self.configured = bool(self.tok and self.chat)
        self.enabled = enabled and self.configured
        self.last_error: str | None = None
        self.sent = 0
        self.q: queue.Queue = queue.Queue()
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True, name="telegram").start()

    def send(self, html: str):
        if self.enabled:
            self.q.put(html)

    def _worker(self):
        sess = requests.Session()
        url = f"https://api.telegram.org/bot{self.tok}/sendMessage"
        while True:
            msg = self.q.get()
            for _ in range(4):
                try:
                    r = sess.post(url, data={"chat_id": self.chat, "text": msg, "parse_mode": "HTML",
                                             "disable_web_page_preview": True}, timeout=8)
                    if r.status_code == 200:
                        self.sent += 1
                        self.last_error = None
                        break
                    if r.status_code == 429:
                        try:
                            time.sleep(float(r.json().get("parameters", {}).get("retry_after", 2)))
                        except ValueError:
                            time.sleep(2)
                        continue
                    self.last_error = f"HTTP {r.status_code}: {r.text[:80]}"
                except requests.RequestException as e:
                    self.last_error = str(e)[:80]
                time.sleep(1)


# ----------------------------------------------------------------------------
# ENGINE
# ----------------------------------------------------------------------------
class Engine:
    def __init__(self, symbols=None, feed: str = "upstox", interval: str = "5m", telegram: bool = True,
                 avoid_expiry: bool = False, heads_up: bool = False, manual_walls: dict | None = None,
                 wall_refresh: int = 90, tick: float = 2.0, boundary_lag: float = 1.0,
                 log_file: str = "live_signals.csv", verbose: bool = False, exit_kw: dict | None = None):
        syms = symbols or DEFAULT_SYMBOLS
        self.exit_kw = {**DEFAULT_EXIT, **(exit_kw or {})}
        self.symbols = [s.lower() if s.lower() in smt.PRESETS else s.upper() for s in syms]
        self.skipped: list[str] = []
        if feed == "yahoo":                                   # MCX has no free Yahoo candles: needs the Upstox feed
            self.skipped = [s for s in self.symbols if group_of(s) == "commodity"]
            self.symbols = [s for s in self.symbols if s not in self.skipped]
        self.pre = {s: smt.preset_for(s) for s in self.symbols}
        self.feed_name = feed
        self.feed = None if feed == "yahoo" else L.make_feed(feed)
        self.interval = interval
        self.bar_min = int(interval.rstrip("m"))
        self.avoid_expiry, self.heads_up = avoid_expiry, heads_up
        self.manual = manual_walls or {}
        self.wall_refresh = wall_refresh
        self.tick = tick if self.feed is not None else max(tick, 10.0)   # Yahoo is rate limited
        self.cur_tick = self.tick                                        # grows automatically if Upstox says 429
        self.rate_limited_until = 0.0
        self.lag = boundary_lag
        self.log_file, self.verbose = log_file, verbose
        self.tg = Telegram(telegram)
        self.chain = L.NSEChain()
        self.hist_keys: set[str] = set()
        _migrate_history()
        if os.path.exists(HISTORY_FILE):
            try:
                h = pd.read_csv(HISTORY_FILE)
                self.hist_keys = {f"{a}|{b}" for a, b in zip(h.symbol, h.entry_time)}
            except Exception:
                pass

        self.lock = threading.RLock()
        self.state: dict[str, dict] = {s: dict(sym=s, label=label(s), err="starting...") for s in self.symbols}
        self.walls: dict[str, dict] = {}
        self.wall_err: dict[str, str] = {}
        self.wall_next: dict[str, float] = {}             # sym -> earliest time of the next option-chain request
        self.alerted: set[str] = set()
        self.seeded: set[str] = set()
        self.live_hl: dict[str, list] = {}
        self.last_boundary: pd.Timestamp | None = None
        self.last_stale_warn: dict[str, pd.Timestamp] = {}
        self.today_empty: set[str] = set()                # symbols for which Upstox has no candles today
        self.holiday_date = None                         # set when ALL symbols have no candles today (exchange holiday)
        self.holiday_syms: dict[str, object] = {}        # sym -> date on which its exchange had no candles (holiday)
        self._hol_check = 0.0
        self.pending: dict[str, pd.Timestamp] = {}      # sym -> candle close we are still waiting for
        self.pending_try: dict[str, float] = {}
        self.log: list[tuple[pd.Timestamp, str]] = []        # newest first, for the dashboard
        self.tick_err: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="smt-engine")
        self._thread.start()
        threading.Thread(target=self._wall_loop, daemon=True, name="smt-walls").start()
        threading.Thread(target=self._price_loop, daemon=True, name="smt-price").start()

    def stop(self):
        self._stop.set()

    def get(self, sym: str) -> dict:
        with self.lock:
            return dict(self.state.get(sym, {}))

    # ------------------------------------------------------------------ data
    def _fetch_bars(self, sym: str) -> pd.DataFrame:
        pre = self.pre[sym]
        if self.feed is not None:
            try:
                df = self.feed.bars(pre["gx"], pre["gname"], self.bar_min, 7)
                self.today_empty.discard(sym)
            except Exception as e:
                if "no candles for today yet" not in str(e):
                    raise
                self.today_empty.add(sym)                      # likely exchange holiday: show last session instead of an error
                df = self.feed.bars(pre["gx"], pre["gname"], self.bar_min, 7, strict=False)
            return smt._clean(df, smt.session_minutes(pre))
        return smt.load_yfinance(pre["ticker"], self.interval, "7d")

    def _refresh_walls_one(self, sym: str):
        now = pd.Timestamp.now(tz=IST)
        man = self.manual.get(sym)
        if man and (man[0] or man[1]):
            self.walls[sym] = dict(call_wall=man[0], put_wall=man[1], source="manual", pcr=None, expiry="-", fetched=now)
            return
        pre = self.pre[sym]
        try:
            if self.feed is not None:
                w = self.feed.walls(pre["gx"], pre["gname"])
            elif pre.get("nse_symbol"):
                w = L.parse_walls(self.chain.fetch(pre["nse_symbol"], pre["is_stock"]))
                w["source"] = "NSE live"
            else:
                raise RuntimeError("no free option-chain on Yahoo for this index: use --feed upstox or manual walls")
            self.walls[sym] = w
            self.wall_err.pop(sym, None)
        except Exception as e:                                # keep the last good walls
            self.wall_err[sym] = str(e)[:150]

    def _wall_loop(self):
        """Option-chain refresh lives in its own thread so it never slows down a signal."""
        while not self._stop.is_set():
            now = pd.Timestamp.now(tz=IST)
            for s in self.symbols:
                if time.time() < self.wall_next.get(s, 0) or not self._sym_open(s, now):
                    continue
                self._refresh_walls_one(s)
                # a symbol with no option chain (e.g. some MCX contracts) is retried only every 10 min, not every cycle
                self.wall_next[s] = time.time() + (600 if s in self.wall_err else self.wall_refresh)
            self._stop.wait(5)

    def _get_ltps(self, syms: list[str] | None = None) -> dict[str, float]:
        out: dict[str, float] = {}
        syms = syms if syms is not None else self.symbols
        if not syms:
            return out
        if self.feed is not None:
            if not hasattr(self.feed, "ltp"):
                return out
            pairs = {(self.pre[s]["gx"], self.pre[s]["gname"]): s for s in syms}
            for pair, px in self.feed.ltp(list(pairs)).items():
                out[pairs[pair]] = px
            return out
        import yfinance as yf
        for s in syms:
            try:
                out[s] = float(yf.Ticker(self.pre[s]["ticker"]).fast_info["last_price"])
            except Exception:
                pass
        return out

    # ------------------------------------------------------------------ alert plumbing
    def _emit(self, plain: str, html: str):
        now = pd.Timestamp.now(tz=IST)
        self.log.insert(0, (now, plain))
        del self.log[200:]
        print(f"[{now:%H:%M:%S}] ALERT> {plain}", flush=True)
        self.tg.send(html)
        try:
            with open(self.log_file, "a", newline="") as f:
                csv.writer(f).writerow([now.isoformat(), plain])
        except OSError:
            pass

    def _premium(self, sym: str, strike: float, side: str) -> str:
        w = self.walls.get(sym) or {}
        ch = w.get("chain") or {}
        if strike in ch:
            ce, pe = ch[strike]
            px = ce if side.startswith("LONG") else pe
            if px:
                age = int((pd.Timestamp.now(tz=IST) - w["fetched"]).total_seconds())
                return f"~Rs {px:,.1f} (chain {age}s old)"
        return "check live premium"

    def _entry_msg(self, sym, t, atr, px, closed_at, late_s):
        lab = label(sym)
        is_long = t.side.startswith("LONG")
        opt = f"{int(t.atm_strike)} {'CE' if is_long else 'PE'}"
        risk = abs(t.entry - t.sl)
        side_sign = 1 if is_long else -1
        moved = (px - t.entry) * side_sign if px else 0.0
        chase = moved > 0.3 * atr
        now = pd.Timestamp.now(tz=IST)
        delay = (now - closed_at).total_seconds()
        icon = "\U0001F7E2" if is_long else "\U0001F534"
        prem = self._premium(sym, float(t.atm_strike), t.side)
        k = self.exit_kw
        grp = group_of(sym)
        what = {"index": "Index", "commodity": "Futures", "stock": "Stock"}[grp]
        plain = (f"{lab} {t.entry_time:%H:%M} ENTRY BUY {opt} [{t.type}] entry {t.entry} SL {t.sl} "
                 f"T1({k['t1_r']:g}R) {t.t1} T2({k['rr']:g}R) {round(t.entry + (1 if is_long else -1) * k['rr'] * risk, 2)}")
        t2 = t.entry + (1 if is_long else -1) * k["rr"] * risk
        html = (f"{icon} <b>{lab} - BUY {opt}</b>\n"
                f"Type: {t.type}   |   5m candle {t.entry_time:%H:%M} closed\n"
                f"{what} entry: <b>{t.entry:,.1f}</b>\n"
                f"Stop-loss: <b>{t.sl:,.1f}</b>\n"
                f"\U0001F3AF Target 1 ({k['t1_r']:g}R): <b>{t.t1:,.1f}</b>\n"
                f"\U0001F3AF Target 2 ({k['rr']:g}R): <b>{t2:,.1f}</b>\n"
                f"Plan: {plan_text(k['exit_plan'], k['t1_r'], k['rr'], k['t1_frac'])}\n"
                f"Risk {risk:.0f} pts | est. option SL ~{0.5 * risk:.0f} / T1 ~{0.5 * risk * k['t1_r']:.0f} / T2 ~{0.5 * risk * k['rr']:.0f}\n"
                f"Premium {opt}: {prem}\n"
                f"Live price now: {px:,.1f} ({moved:+.0f} pts from entry)\n"
                + (f"\u26A0\uFE0F <b>Price already moved {moved:.0f} pts (&gt;0.3 ATR) - SKIP / do not chase</b>\n" if chase else "")
                + (f"\u26A0\uFE0F Late alert (feed delay)\n" if late_s > 60 else "")
                + f"\u23F1 {now:%H:%M:%S} IST - {delay:.0f}s after candle close")
        return plain, html

    def _exit_msg(self, sym, t):
        lab = label(sym)
        icon = "\u2705" if t.points > 0 else "\u274C" if t.points < 0 else "\u2796"
        t1n = " (Target 1 was hit)" if bool(t.get("t1_hit")) and t.reason != "TP" else ""
        plain = f"{lab} EXIT {t.side} {t.reason} {t.points:+.1f} pts ({t.R:+.2f}R)"
        html = (f"{icon} <b>{lab} - EXIT {t.side.split('/')[1]} {t.atm_strike}</b>\n"
                f"Reason: {t.reason}{t1n}\nResult: <b>{t.points:+.1f} pts ({t.R:+.2f}R)</b>\n"
                f"Entry {t.entry:,.1f} -> Exit {t.exit:,.1f}\n\u23F1 {pd.Timestamp.now(tz=IST):%H:%M:%S} IST")
        return plain, html

    def _log_closed(self, sym: str, td: pd.DataFrame):
        """Append newly closed trades to trade_history.csv (each trade once)."""
        if td is None or not len(td):
            return
        rows = []
        for _, t in td.iterrows():
            if t.reason == "END":
                continue
            k = f"{sym}|{t.entry_time.isoformat()}"
            if k in self.hist_keys:
                continue
            self.hist_keys.add(k)
            rows.append([sym, t.entry_time.isoformat(), t.exit_time.isoformat(), t.side, t.type, t.atm_strike,
                         t.entry, t.sl, t.tp, t["exit"], t.reason, t.points, t.R, int(bool(t.get("t1_hit")))])
        if rows:
            try:
                new = not os.path.exists(HISTORY_FILE)
                with open(HISTORY_FILE, "a", newline="") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(HISTORY_COLS)
                    w.writerows(rows)
            except OSError:
                pass

    # ------------------------------------------------------------------ candle close: full evaluation
    def process(self, sym: str, df: pd.DataFrame, now: pd.Timestamp, due: pd.Timestamp | None, stale: bool):
        closed, forming = L.split_closed(df, self.bar_min, now)
        if closed.empty:
            raise RuntimeError("no closed candles yet")
        w = dict(self.walls.get(sym) or {})
        pre = self.pre[sym]
        step = pre["strike_step"] or w.get("step") or smt.approx_step(float(df.close.iloc[-1]))
        cfg = smt.make_cfg(pre, strike_step=int(step), expiry_weekday=pre["expiry_weekday"],
                           avoid_expiry=self.avoid_expiry, call_wall=float(w.get("call_wall") or 0),
                           put_wall=float(w.get("put_wall") or 0), **self.exit_kw)
        if pre["is_stock"] and self.avoid_expiry:
            try:
                is_exp = pd.to_datetime(w.get("expiry"), format="%d-%b-%Y").date() == now.date()
            except (ValueError, TypeError):
                is_exp = False
            cfg = replace(cfg, expiry_weekday=now.weekday() if is_exp else 9)

        d = smt.build_signals(closed, cfg)
        r = d.iloc[-1]
        last_close_ts = d.index[-1] + pd.Timedelta(minutes=self.bar_min)
        px = float(df.close.iloc[-1])
        hi = float(forming.high) if forming is not None else float(r.high)
        lo = float(forming.low) if forming is not None else float(r.low)
        cw, pw = cfg.call_wall or None, cfg.put_wall or None

        trades = smt.backtest(d, cfg)
        today = d.index[-1].normalize()
        td = trades[trades.entry_time >= today] if len(trades) else trades
        open_t = td.iloc[-1] if len(td) and td.iloc[-1].reason == "END" else None

        # ---- decide which alerts are new
        fresh_after = d.index[-1] - pd.Timedelta(minutes=self.bar_min)
        seeding = sym not in self.seeded
        age_s = (now - last_close_ts).total_seconds()
        can_alert = age_s < 3 * self.bar_min * 60          # never alert from old data (e.g. restart after market close)
        events = []
        for _, t in td.iterrows():
            ke = f"{sym}|E|{t.entry_time}"
            if ke not in self.alerted:
                if seeding and t.entry_time < d.index[-1]:
                    self.alerted.add(ke)                   # old trade seen at startup: show, don't alert
                elif t.entry_time >= fresh_after:
                    self.alerted.add(ke)
                    if can_alert:
                        events.append(("ENTRY", t))
            if t.reason != "END":
                kx = f"{sym}|X|{t.exit_time}"
                if kx not in self.alerted:
                    if seeding and t.exit_time < d.index[-1]:
                        self.alerted.add(kx)
                    elif t.exit_time >= fresh_after:
                        self.alerted.add(kx)
                        live_already = f"{sym}|H|{t.entry_time}" in self.alerted and t.reason in ("SL", "SL/BE", "TP")
                        if can_alert and not live_already:
                            events.append(("EXIT", t))
        self.seeded.add(sym)
        self._log_closed(sym, td)

        for kind, t in events:
            if kind == "ENTRY":
                atr = float(d.loc[t.entry_time, "atr"])
                plain, html = self._entry_msg(sym, t, atr, px, t.entry_time + pd.Timedelta(minutes=self.bar_min), age_s)
            else:
                plain, html = self._exit_msg(sym, t)
            self._emit(plain, html)

        sig = "LONG" if r.go_long else "SHORT" if r.go_short else None
        plan = L.plan_for(r, sig, cfg) if sig else None
        bl = L.blockers(r, cfg, last_close_ts, cw or 0, pw or 0)
        open_state = L.open_trade_state(open_t, d, hi, lo, cfg) if open_t is not None else None

        self.live_hl[sym] = [hi, lo, now.floor(f"{self.bar_min}min")]
        data_is_today = df.index[-1].date() == now.date()
        snap = dict(sym=sym, label=label(sym), px=px, tick_ts=now if data_is_today else df.index[-1], bar_ts=d.index[-1], d=d.tail(160), r=r, cfg=cfg,
                    walls=w, wall_err=self.wall_err.get(sym), sig=sig, plan=plan, blockers=bl,
                    td=td.copy() if len(td) else td, open_t=open_t, open_state=open_state,
                    upd_ts=now, lat=(now - due).total_seconds() if due is not None else None,
                    stale=stale, err=None, up=bool(r.close > r.htf_ema), above_vwap=bool(r.close > r.vwap))
        with self.lock:
            self.state[sym] = snap

    def _process_with_retry(self, sym: str, due: pd.Timestamp, wait: float = 45.0):
        """Poll until the candle that just closed is in the feed, then evaluate immediately."""
        expected = due - pd.Timedelta(minutes=self.bar_min)
        deadline = time.time() + wait
        df, err = None, None
        while True:
            try:
                df = self._fetch_bars(sym)
                err = None
                if expected in df.index:
                    self.pending.pop(sym, None)
                    return self.process(sym, df, pd.Timestamp.now(tz=IST), due, stale=False)
            except Exception as e:
                err = e
            if time.time() > deadline or self._stop.is_set():
                break
            time.sleep(1.5)
        if df is not None:                                    # feed is late: show what we have, keep retrying in background
            self.pending[sym] = due
            return self.process(sym, df, pd.Timestamp.now(tz=IST), due, stale=True)
        raise err or RuntimeError("no data")

    def _retry_pending(self):
        """Late candle (e.g. SENSEX): keep asking every 2 s until it arrives, then evaluate at once."""
        for sym, due in list(self.pending.items()):
            if time.time() - self.pending_try.get(sym, 0) < 2:
                continue
            self.pending_try[sym] = time.time()
            expected = due - pd.Timedelta(minutes=self.bar_min)
            now = pd.Timestamp.now(tz=IST)
            try:
                df = self._fetch_bars(sym)
                if expected in df.index:
                    self.pending.pop(sym, None)
                    self.process(sym, df, now, due, stale=False)
                    print(f"[{now:%H:%M:%S}] {label(sym)} late candle arrived, processed", flush=True)
                    continue
                last = df.index[-1]
            except Exception as e:
                last = None
                print(f"[{now:%H:%M:%S}] {label(sym)} retry error: {e}", flush=True)
            if (now - due).total_seconds() > 180:               # still missing after 3 minutes -> tell the user (max 1 per 30 min)
                w = self.last_stale_warn.get(sym)
                if w is None or (now - w).total_seconds() > 1800:
                    self.last_stale_warn[sym] = now
                    got = f"{last:%H:%M}" if last is not None else "none"
                    self._emit(f"{label(sym)} data feed is not updating",
                               f"\u26A0\uFE0F <b>{label(sym)}</b>: candle {expected:%H:%M} still not received after 3 min "
                               f"(latest from feed: {got}). Signals for it are paused until data arrives.")

    def _run_all(self, fn, syms: list[str] | None = None):
        syms = self.symbols if syms is None else syms
        if not syms:
            return

        def safe(s):
            try:
                fn(s)
            except Exception as e:
                with self.lock:
                    self.state[s] = {**self.state.get(s, dict(sym=s, label=label(s))), "err": str(e)[:160]}
                print(f"[{pd.Timestamp.now(tz=IST):%H:%M:%S}] {label(s)} error: {e}", flush=True)
        with ThreadPoolExecutor(max_workers=min(len(syms), 12)) as ex:
            list(ex.map(safe, syms))

    def _boundary(self, due: pd.Timestamp):
        self._run_all(lambda s: self._process_with_retry(s, due), [s for s in self.symbols if self._sym_due(s, due) and self.holiday_syms.get(s) != due.date()])
        self._check_holiday(pd.Timestamp.now(tz=IST))
        self.print_status()

    def _initial(self):
        for s in self.symbols:                                # walls first so the first evaluation has them
            self._refresh_walls_one(s)
            self.wall_next[s] = time.time() + (600 if s in self.wall_err else self.wall_refresh)
        now = pd.Timestamp.now(tz=IST)
        self._run_all(lambda s: self.process(s, self._fetch_bars(s), pd.Timestamp.now(tz=IST), None, stale=False))
        self._check_holiday(pd.Timestamp.now(tz=IST))
        due = now.floor(f"{self.bar_min}min")
        if (now - due).total_seconds() > 45:
            self.last_boundary = due                          # that candle is already included
        names = ", ".join(label(s) for s in self.symbols)
        self.tg.send(f"\u2705 <b>SMT engine started</b>\n{names}\nFeed: {self.feed_name} | {self.interval}\n"
                     f"Alerts arrive seconds after each {self.interval} candle closes.")
        self.print_status()

    # ------------------------------------------------------------------ between candles: live price
    def _tick(self, now: pd.Timestamp):
        live = [x for x in self.symbols if self._sym_active(x, now)]
        if not live:
            return
        try:
            ltps = self._get_ltps(live)
            self.tick_err = None
        except Exception as e:
            self.tick_err = str(e)[:100]
            return
        missing = [label(x) for x in live if x not in ltps]
        if self.feed is not None and hasattr(self.feed, "ltp") and missing:
            self.tick_err = f"Upstox returned no live price for {', '.join(missing)}"
        bar_start = now.floor(f"{self.bar_min}min")
        for sym, p in ltps.items():
            with self.lock:
                stt = self.state.get(sym)
            if not stt or stt.get("d") is None:
                continue
            hl = self.live_hl.get(sym)
            if not hl or hl[2] != bar_start:
                hl = [p, p, bar_start]
            hl[0], hl[1] = max(hl[0], p), min(hl[1], p)
            self.live_hl[sym] = hl
            upd = dict(px=p, tick_ts=now)

            t = stt.get("open_t")
            if t is not None:
                cfg = stt["cfg"]
                s = L.open_trade_state(t, stt["d"], hl[0], hl[1], cfg)
                hit = None
                if s["side"] == 1:
                    hit = "SL" if p <= s["cur_sl"] else "TP" if p >= s["tp"] else None
                else:
                    hit = "SL" if p >= s["cur_sl"] else "TP" if p <= s["tp"] else None
                upd["open_state"] = {**s, "hit": hit}
                lab = label(sym)
                kb, kh, kt = f"{sym}|B|{t.entry_time}", f"{sym}|H|{t.entry_time}", f"{sym}|T1|{t.entry_time}"
                k = self.exit_kw
                sd = s["side"]
                # --- Target 1 (2R): informational in 'hold', book-half in 'split', final exit in 't1'
                t1_now = (p >= s["t1"]) if sd == 1 else (p <= s["t1"])
                if t1_now and kt not in self.alerted and not (hit == "SL"):
                    self.alerted.add(kt)
                    pts1 = (s["t1"] - t.entry) * sd
                    todo = {"hold": "Option is up about 2R: you may book part profit. Plan = hold the rest for Target 2.",
                            "t1": "EXIT the whole option position now (plan = exit at Target 1).",
                            "split": f"BOOK {k['t1_frac'] * 100:.0f}% now and move the stop-loss of the rest to entry {t.entry:,.1f}."}[k["exit_plan"]]
                    self._emit(f"{lab} TARGET 1 ({k['t1_r']:g}R) HIT {pts1:+.1f} pts",
                               f"\U0001F3AF <b>{lab} - TARGET 1 ({k['t1_r']:g}R) HIT</b>\n"
                               f"Index {p:,.1f} | +{pts1:.1f} pts ({pts1 / s['risk']:+.2f}R)\n{todo}\n\u23F1 {now:%H:%M:%S} IST")
                if s["be"] and kb not in self.alerted and not hit and not (k["exit_plan"] == "split" and s["t1_hit"]):
                    self.alerted.add(kb)
                    self._emit(f"{lab} move SL to entry {t.entry}",
                               f"\U0001F6E1 <b>{lab}</b> trade reached 1R - <b>move SL to entry {t.entry:,.1f}</b> (breakeven)\n"
                               f"\u23F1 {now:%H:%M:%S} IST")
                if hit and kh not in self.alerted:
                    self.alerted.add(kh)
                    pts = L.blended_points(sd, t.entry, p, s["t1"], s["t1_hit"], cfg)
                    if hit == "TP":
                        tr_ = s["tp_r"]
                        name = f"TARGET 2 ({tr_:g}R) HIT" if k["exit_plan"] != "t1" else f"TARGET ({tr_:g}R) HIT"
                        icon = "\u2705"
                    else:
                        name = "STOP at breakeven" if s["be"] else "STOP-LOSS HIT"
                        if k["exit_plan"] == "split" and s["t1_hit"]:
                            name += " (after Target 1)"
                        icon = "\U0001F6D1"
                    extra = " - half already booked at Target 1" if k["exit_plan"] == "split" and s["t1_hit"] else ""
                    self._emit(f"{lab} {name} {pts:+.1f} pts",
                               f"{icon} <b>{lab} - {name}</b>  (EXIT the option now)\n"
                               f"Price {p:,.1f} | whole trade {pts:+.1f} pts ({pts / s['risk']:+.2f}R){extra}\n\u23F1 {now:%H:%M:%S} IST")
            elif self.heads_up and stt.get("r") is not None:
                self._heads_up(sym, stt, p, now)

            with self.lock:
                cur = self.state[sym]
                if cur.get("bar_ts") == stt.get("bar_ts"):      # a newer candle snapshot wins; don't overwrite it
                    self.state[sym] = {**cur, **upd}

    def _price_loop(self):
        """Own thread: price / SL / TP checked every `tick` seconds, never blocked by candle processing."""
        while not self._stop.is_set():
            t0 = time.time()
            try:
                now = pd.Timestamp.now(tz=IST)
                if self._in_session(now) and self.is_holiday:
                    self._stop.wait(30)
                elif self._in_session(now):
                    self._tick(now)
                    if self.tick_err and "429" in self.tick_err:           # Upstox rate limit: slow down, never hammer
                        self.cur_tick = min(self.cur_tick * 2, 10.0)
                        self._stop.wait(15)
                        continue
                    if self.tick_err is None and self.cur_tick > self.tick:   # recover slowly
                        self.cur_tick = max(self.tick, self.cur_tick * 0.8)
                    self._stop.wait(max(0.05, self.cur_tick - (time.time() - t0)))
                else:
                    self._stop.wait(15)
            except Exception as e:
                self.tick_err = str(e)[:100]
                self._stop.wait(2)

    def _heads_up(self, sym, stt, p, now):
        r, cfg = stt["r"], stt["cfg"]
        tod = now.hour * 60 + now.minute
        if not (smt.hhmm_to_min(cfg.entry_start) <= tod <= smt.hhmm_to_min(cfg.entry_end)):
            return
        prev = float(r.close)
        for name, lvl, up in (("Prev Day High", r.pdh, True), ("OR High", r.orh, True),
                              ("Prev Day Low", r.pdl, False), ("OR Low", r.orl, False)):
            if pd.isna(lvl):
                continue
            crossed = (up and prev <= lvl < p) or ((not up) and prev >= lvl > p)
            key = f"{sym}|HU|{now:%Y%m%d}|{name}"
            if crossed and key not in self.alerted:
                self.alerted.add(key)
                lab = label(sym)
                self._emit(f"{lab} heads-up: price through {name} {lvl:,.0f}",
                           f"\U0001F440 <b>{lab} HEADS-UP (not a signal)</b>\nPrice {p:,.1f} just went "
                           f"{'above' if up else 'below'} {name} {lvl:,.0f}.\n"
                           f"Wait for the {self.interval} candle to CLOSE - signal comes only if it holds.")

    @property
    def is_holiday(self) -> bool:
        """True when EVERY watched symbol's exchange has no candles today."""
        today = pd.Timestamp.now(tz=IST).date()
        return bool(self.symbols) and all(self.holiday_syms.get(s) == today for s in self.symbols)

    def _check_holiday(self, now: pd.Timestamp):
        """Per symbol: its own exchange has produced no candles 35 min after ITS open -> holiday for that symbol only
        (NSE can be closed while MCX trades in the evening)."""
        for s in self.symbols:
            op, _ = smt.session_minutes(self.pre[s])
            late_enough = now.weekday() < 5 and now.hour * 60 + now.minute >= op + 35
            if late_enough and s in self.today_empty:
                if self.holiday_syms.get(s) != now.date():
                    print(f"[{now:%H:%M:%S}] No candles today for {label(s)} -> exchange holiday. Idling it until next session.", flush=True)
                self.holiday_syms[s] = now.date()
            elif self.holiday_syms.get(s) == now.date() and s not in self.today_empty:
                self.holiday_syms.pop(s, None)

    # ------------------------------------------------------------------ per-symbol trading hours
    def _sym_open(self, sym: str, now: pd.Timestamp) -> bool:
        """Is this instrument's exchange trading right now? NSE/BSE 09:15-15:30, MCX 09:00-23:30 (Mon-Fri)."""
        op, cl = smt.session_minutes(self.pre[sym])
        tod = now.hour * 60 + now.minute
        return now.weekday() < 5 and op <= tod <= cl + 1

    def _sym_due(self, sym: str, due: pd.Timestamp) -> bool:
        """Does the candle that closes at `due` belong to this instrument's session?"""
        op, cl = smt.session_minutes(self.pre[sym])
        tod = due.hour * 60 + due.minute
        return due.weekday() < 5 and op + self.bar_min <= tod <= cl

    def _sym_active(self, sym: str, now: pd.Timestamp) -> bool:
        return self._sym_open(sym, now) and self.holiday_syms.get(sym) != now.date()

    # ------------------------------------------------------------------ main loop
    def _in_session(self, now: pd.Timestamp) -> bool:
        """True while ANY watched market is open (indices/stocks 09:15-15:30, commodities 09:00-23:30)."""
        return any(self._sym_open(s, now) for s in self.symbols)

    def _loop(self):
        try:
            self._initial()
        except Exception as e:
            print(f"startup error: {e}", flush=True)
        while not self._stop.is_set():
            try:
                now = pd.Timestamp.now(tz=IST)
                if self._in_session(now) and self.is_holiday:
                    if time.time() - self._hol_check > 300:          # re-check every 5 min in case it was a false alarm
                        self._hol_check = time.time()
                        self._run_all(lambda s: self.process(s, self._fetch_bars(s), pd.Timestamp.now(tz=IST), None, stale=False))
                        self._check_holiday(pd.Timestamp.now(tz=IST))
                    self._stop.wait(5)
                elif self._in_session(now):
                    due = now.floor(f"{self.bar_min}min")
                    due_tod = due.hour * 60 + due.minute
                    if (self.last_boundary != due and any(self._sym_due(s, due) and self.holiday_syms.get(s) != due.date() for s in self.symbols)
                            and (now - due).total_seconds() >= self.lag):
                        self.last_boundary = due
                        self._boundary(due)
                    self._retry_pending()
                    hol = [s for s in self.symbols if self.holiday_syms.get(s) == now.date() and self._sym_open(s, now)]
                    if hol and time.time() - self._hol_check > 300:        # re-check holiday symbols every 5 min
                        self._hol_check = time.time()
                        self._run_all(lambda s: self.process(s, self._fetch_bars(s), pd.Timestamp.now(tz=IST), None, stale=False), hol)
                        self._check_holiday(pd.Timestamp.now(tz=IST))
                    # sleep, but never past the next boundary (live price runs in its own thread)
                    nxt = due + pd.Timedelta(minutes=self.bar_min) + pd.Timedelta(seconds=self.lag)
                    wait = min(0.5, max(0.1, (nxt - pd.Timestamp.now(tz=IST)).total_seconds()))
                    self._stop.wait(wait)
                else:
                    self._stop.wait(20)
            except Exception as e:
                print(f"[{pd.Timestamp.now(tz=IST):%H:%M:%S}] loop error: {e}", flush=True)
                self._stop.wait(3)

    # ------------------------------------------------------------------ console
    def print_status(self):
        now = pd.Timestamp.now(tz=IST)
        print(f"\n{'=' * 78}\n SMT LIVE  {now:%d-%b %H:%M:%S} IST | feed {self.feed_name} | {self.interval} | "
              f"telegram {'ON' if self.tg.enabled else 'OFF'}\n{'=' * 78}")
        for s in self.symbols:
            x = self.get(s)
            if x.get("err") and x.get("d") is None:
                print(f" {label(s):<10} ERROR {x['err']}")
                continue
            sig = x.get("plan")
            tag = f"BUY {sig['opt']}" if sig else "no signal"
            ot = x.get("open_t")
            print(f" {label(s):<10} {x['px']:>10,.2f}  trend {'UP ' if x['up'] else 'DN '} "
                  f"VWAP {'above' if x['above_vwap'] else 'below'}  candle {x['bar_ts']:%H:%M}  {tag}"
                  + (f"  | OPEN {ot.side}" if ot is not None else "")
                  + (f"  | {x['lat']:.1f}s after close" if x.get("lat") is not None else "")
                  + ("  | STALE" if x.get("stale") else ""), flush=True)

    def join(self):
        while not self._stop.is_set():
            time.sleep(1)


def parse_walls(arg: str | None) -> dict:
    """--walls nifty=25200/24800,banknifty=55000/53500  (call/put)"""
    out = {}
    for part in (arg or "").split(","):
        if "=" in part:
            k, v = part.split("=")
            c, _, p = v.partition("/")
            out[k.strip().lower()] = (float(c or 0), float(p or 0))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--feed", choices=["yahoo", "upstox", "groww"], default="upstox")
    ap.add_argument("--interval", default="5m")
    ap.add_argument("--tick", type=float, default=2.0, help="seconds between live-price checks (price, SL/TP)")
    ap.add_argument("--wall-refresh", type=int, default=90)
    ap.add_argument("--walls", help="manual OI walls, e.g. nifty=25200/24800,sensex=83000/81000")
    ap.add_argument("--avoid-expiry", action="store_true")
    ap.add_argument("--heads-up", action="store_true", help="early warning (NOT a signal) when price crosses PDH/PDL/OR mid-candle")
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args()
    eng = Engine([s.strip() for s in a.symbols.split(",") if s.strip()], a.feed, a.interval, not a.no_telegram,
                 a.avoid_expiry, a.heads_up, parse_walls(a.walls), a.wall_refresh, a.tick)
    if not eng.tg.enabled and not a.no_telegram:
        print("NOTE: TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set -> console alerts only.")
    eng.start()
    try:
        eng.join()
    except KeyboardInterrupt:
        eng.stop()


if __name__ == "__main__":
    main()
