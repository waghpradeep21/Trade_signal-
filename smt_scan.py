"""
smt_scan.py -- (1) single-contract TRADE TICKET and (2) intraday STOCK SCANNER with track record.

Ticket   : one clear line per signal -> which option to BUY (strike + CE/PE), premium, SL, TP, and the
           index/commodity/stock price levels that trigger the exit. Premium and delta come from the live option chain.
Scanner  : runs the same SMT rules on every F&O stock, (a) checks the LAST closed candle for a signal and
           (b) back-tests the same rules on the last ~25 days of that stock, so you can see which stocks the
           strategy has actually been RIGHT on. Ranking = signal now + best track record.
           API-friendly: the whole universe is re-scanned every 30 min, the best ~40 stocks every candle.

Honest limits (read these):
  * ~25 days of 5m history gives only a handful of trades per stock. A 70% win rate on 6 trades is NOT proof.
    The tag HIGH needs >= 8 trades, win >= 50%, avg R >= 0.3 and profit factor >= 1.5.
  * The OI-wall filter is applied only to stocks that have a signal right now (history has no OI).
  * Stock strike step comes from the live chain when a signal fires, otherwise approximate (approx_step).
  * Past results do not predict future results. Signals only, no orders are placed. Educational only.
"""
from __future__ import annotations

import html as _html
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import numpy as np
import pandas as pd

import live_smt as L
import smt_strategy as smt

IST = smt.IST

# Fallback only: the scanner asks Upstox for the live F&O stock list (feed.fno_stocks()) and uses this if that fails.
DEFAULT_UNIVERSE = [
    "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "AXISBANK", "KOTAKBANK", "LT", "ITC",
    "BHARTIARTL", "HINDUNILVR", "BAJFINANCE", "MARUTI", "M&M", "TATASTEEL", "JSWSTEEL", "SUNPHARMA",
    "ADANIENT", "ADANIPORTS", "NTPC", "POWERGRID", "ONGC", "COALINDIA", "HCLTECH", "WIPRO", "TECHM", "ULTRACEMCO",
    "TITAN", "ASIANPAINT", "BAJAJFINSV", "INDUSINDBK", "HINDALCO", "GRASIM", "CIPLA", "DRREDDY", "EICHERMOT",
    "HEROMOTOCO", "BPCL", "VEDL", "TATAPOWER", "PNB", "BANKBARODA", "CANBK", "DLF", "IOC", "GAIL", "SAIL",
    "NMDC", "HAL", "BEL", "TRENT", "ZOMATO", "JINDALSTEL", "LUPIN", "AUROPHARMA", "TVSMOTOR", "BAJAJ-AUTO",
    "APOLLOHOSP", "DIVISLAB", "NESTLEIND", "BRITANNIA", "SBILIFE", "HDFCLIFE", "ICICIGI", "PFC", "RECLTD",
    "IRCTC", "INDIGO", "ABB", "SIEMENS", "HAVELLS", "POLYCAB", "DIXON", "PERSISTENT", "COFORGE", "MPHASIS",
]


# ----------------------------------------------------------------------------
# TRADE TICKET
# ----------------------------------------------------------------------------
def make_ticket(label: str, plan: dict, atr: float, cfg: smt.Config, walls: dict | None = None) -> dict:
    """plan = live_smt.plan_for(...). Returns ONE contract to buy with premium SL/TP when the chain gives a premium."""
    is_long = plan["side"] == "LONG"
    strike = float(plan["strike"])
    ce, pe = ((walls or {}).get("chain") or {}).get(strike, (0.0, 0.0))
    prem = ce if is_long else pe
    risk = plan["risk"]
    dl = ((walls or {}).get("greeks") or {}).get(strike)
    delta = abs(dl[0] if is_long else dl[1]) if dl else 0.0
    delta = delta if 0.15 <= delta <= 0.95 else cfg.opt_delta          # chain delta when sane, else the config default
    t = dict(name=label, action=f"BUY {plan['opt']}", side=plan["side"], strike=int(strike), kind=plan["kind"],
             level=plan["level"], und_entry=plan["entry"], und_sl=plan["sl"], und_tp=plan["tp"], risk=risk,
             rr=cfg.rr, prem=None, opt_sl=None, opt_tp=None, delta=delta,
             expiry=(walls or {}).get("expiry"),
             chase_limit=plan["entry"] + (0.3 * atr if is_long else -0.3 * atr),
             opt_sl_pts=delta * risk, opt_tp_pts=delta * risk * cfg.rr)
    if prem:
        t.update(prem=prem, opt_sl=max(prem - delta * risk, 0.05), opt_tp=prem + delta * risk * cfg.rr)
    return t


def ticket_from_trade(label: str, t, atr: float, cfg: smt.Config, walls: dict | None = None) -> dict:
    """Ticket for a trade row produced by smt.backtest (used for the entry alert)."""
    is_long = t.side.startswith("LONG")
    plan = dict(side="LONG" if is_long else "SHORT", kind=t.type, level=None, entry=float(t.entry), sl=float(t.sl),
                tp=float(t.tp), risk=abs(float(t.entry) - float(t.sl)), strike=int(t.atm_strike),
                opt=f"{int(t.atm_strike)} {'CE' if is_long else 'PE'}")
    return make_ticket(label, plan, atr, cfg, walls)


def ticket_from_open(label: str, ot, state: dict, cfg: smt.Config) -> dict:
    """Ticket-shaped dict for a trade that is already open (so the board shows SL/TP to manage it)."""
    is_long = ot.side.startswith("LONG")
    return dict(name=label, action=f"HOLD {int(ot.atm_strike)} {'CE' if is_long else 'PE'}", side="LONG" if is_long else "SHORT",
                strike=int(ot.atm_strike), kind=ot.type, level=None, und_entry=ot.entry, und_sl=state["cur_sl"],
                und_tp=state["tp"], risk=state["risk"], rr=cfg.rr, prem=None, opt_sl=None, opt_tp=None,
                chase_limit=None, opt_sl_pts=cfg.opt_delta * state["risk"], opt_tp_pts=cfg.opt_delta * state["risk"] * cfg.rr,
                open=True, hit=state.get("hit"), be=state.get("be"))


def ticket_html(t: dict, px: float | None = None) -> str:
    cls = "buy" if t["side"] == "LONG" else "sell"
    f = lambda v, n=1: "-" if v is None else f"{v:,.{n}f}"
    exp = f" <small>(exp {t['expiry']})</small>" if t.get("expiry") and t["expiry"] != "-" else ""
    head = t["action"] + exp + (" - EXIT NOW" if t.get("hit") else "")
    prem = (f"Premium ~Rs {f(t['prem'])} &nbsp; Option SL <b>{f(t['opt_sl'])}</b> &nbsp; Option TP <b>{f(t['opt_tp'])}</b>"
            if t.get("prem") else
            f"Premium: check live (est. option move: SL ~{t['opt_sl_pts']:.0f} pts, TP ~{t['opt_tp_pts']:.0f} pts)")
    lines = [f"Entry (underlying) <b>{f(t['und_entry'])}</b> &nbsp; SL <b>{f(t['und_sl'])}</b>"
             f"{' (breakeven)' if t.get('be') else ''} &nbsp; TP <b>{f(t['und_tp'])}</b>", prem]
    if t.get("chase_limit") is not None:
        lines.append(f"<small>{t['kind']} &middot; risk {t['risk']:.0f} pts &middot; RR 1:{t['rr']:g} &middot; "
                     f"SKIP if underlying is already beyond {f(t['chase_limit'])}</small>")
    else:
        lines.append("<small>Open trade &middot; manage with the levels above</small>")
    now = f"<small>Now {f(px, 2)}</small><br>" if px else ""
    return (f"<div class='card {cls}'><div style='font-size:.8rem;opacity:.7'>{t['name']}</div>"
            f"<div class='big'>{head}</div>{now}" + "<br>".join(lines) + "</div>")


# ----------------------------------------------------------------------------
# STOCK SCANNER
# ----------------------------------------------------------------------------
def track_record(trades: pd.DataFrame) -> dict:
    done = trades[trades.reason != "END"] if len(trades) else trades
    if not len(done):
        return dict(n=0, win=0.0, avg_r=0.0, pf=0.0, net_r=0.0, score=-9.0, tag="NO DATA")
    wins, loss = done[done.points > 0], done[done.points <= 0]
    gl = -loss.points.sum()
    pf = float(wins.points.sum() / gl) if gl > 0 else (99.0 if len(wins) else 0.0)
    n = len(done)
    sd = float(done.R.std(ddof=1)) if n > 1 else 1.0
    rec = dict(n=n, win=100.0 * len(wins) / n, avg_r=float(done.R.mean()), pf=pf, net_r=float(done.R.sum()),
               score=float(done.R.mean()) - sd / np.sqrt(n))       # avg R minus one standard error: small samples are punished
    if rec["n"] >= 8 and rec["win"] >= 50 and rec["avg_r"] >= 0.3 and rec["pf"] >= 1.5:
        rec["tag"] = "HIGH"
    elif rec["n"] >= 5 and rec["avg_r"] > 0 and rec["pf"] >= 1.0:
        rec["tag"] = "MEDIUM"
    elif rec["n"] < 5:
        rec["tag"] = "TOO FEW TRADES"
    else:
        rec["tag"] = "WEAK"
    return rec


TAG_RANK = {"HIGH": 0, "MEDIUM": 1, "TOO FEW TRADES": 2, "WEAK": 3, "NO DATA": 4}


def rank_key(row: dict):
    rec = row.get("rec") or {}
    live = 0 if (row.get("sig") and row.get("fresh")) else 1
    return (live, TAG_RANK.get(rec.get("tag", "NO DATA"), 4), -rec.get("score", -9.0), row.get("sym", ""))


def stock_alert_msg(row: dict) -> str:
    t, rec = row["ticket"], row["rec"]
    f = lambda v, n=1: "-" if v is None else f"{v:,.{n}f}"
    icon = "\U0001F7E2" if t["side"] == "LONG" else "\U0001F534"
    prem = (f"Premium ~Rs {f(t['prem'])} | option SL {f(t['opt_sl'])} | option TP {f(t['opt_tp'])}"
            if t.get("prem") else "Premium: check live in your app")
    return (f"{icon} <b>STOCK {_html.escape(row['sym'])} - {t['action']}</b>  [{rec['tag']}]\n"
            f"Stock entry {f(t['und_entry'], 2)} | SL {f(t['und_sl'], 2)} | TP {f(t['und_tp'], 2)}\n{prem}\n"
            f"Track record (last ~25d): {rec['n']} trades, win {rec['win']:.0f}%, avg {rec['avg_r']:+.2f}R, PF {rec['pf']:.1f}\n"
            f"Skip if the stock is already beyond {f(t['chase_limit'], 2)}\n\u23F1 {pd.Timestamp.now(tz=IST):%H:%M:%S} IST")


def scan_one(feed, sym: str, bar_min: int, days: int, walls_cache: dict | None = None) -> dict:
    pre = smt.preset_for(sym)
    df = smt._clean(feed.bars(pre["gx"], pre["gname"], bar_min, days))
    now = pd.Timestamp.now(tz=IST)
    closed, _ = L.split_closed(df, bar_min, now)
    if len(closed) < 60:
        raise RuntimeError("not enough candles")
    px = float(df.close.iloc[-1])
    cfg = smt.make_cfg(pre, strike_step=smt.approx_step(px))
    d = smt.build_signals(closed, cfg)
    trades = smt.backtest(d, cfg)
    r = d.iloc[-1]
    sig = "LONG" if r.go_long else "SHORT" if r.go_short else None
    age = (now - (d.index[-1] + pd.Timedelta(minutes=bar_min))).total_seconds()
    fresh = age < 2 * bar_min * 60 + 30
    plan = ticket = walls = None
    blockers = L.blockers(r, cfg, d.index[-1] + pd.Timedelta(minutes=bar_min), 0, 0)
    if sig and fresh:                       # only now spend API calls: real strike step, premium, OI-wall filter
        try:
            walls = feed.walls(pre["gx"], pre["gname"])
            cfg = replace(cfg, strike_step=int(walls.get("step") or cfg.strike_step),
                          call_wall=float(walls.get("call_wall") or 0), put_wall=float(walls.get("put_wall") or 0))
            d = smt.build_signals(closed, cfg)
            r = d.iloc[-1]
            sig = "LONG" if r.go_long else "SHORT" if r.go_short else None
            if sig is None:
                blockers = ["OI wall filter blocked this signal (price too close to the opposite OI wall)"]
        except Exception as e:
            blockers = blockers + [f"option chain unavailable ({str(e)[:60]}) - check strike/premium manually"]
    if sig:
        plan = L.plan_for(r, sig, cfg)
        ticket = make_ticket(sym, plan, float(r.atr), cfg, walls)
    return dict(sym=sym, px=px, sig=sig, plan=plan, ticket=ticket, rec=track_record(trades),
                trades=trades.tail(12).copy() if len(trades) else trades, bar_ts=d.index[-1], fresh=fresh,
                age_s=age, trend="UP" if r.close > r.htf_ema else "DOWN", vwap="ABOVE" if r.close > r.vwap else "BELOW",
                blockers=blockers, scanned=now, err=None, d=d, cfg=cfg, walls=walls)


class Scanner:
    """Background scan of the F&O stock universe.
       * full pass at start and every `full_every` s (stats + signals for every stock)
       * every candle: watchlist (best ~40 by record + any stock with a signal or an open trade)
       * every `every`-th candle (default 2 = every 10 min on 5m): ALL stocks, so no stock is left unwatched
       * ~35 s after each candle: re-check stocks whose newest candle had not arrived yet (feed lag)
       * API guard: if the last 30 min already used > 1700 requests, scan only the watchlist
       on_scan(row) is called for every scanned stock - the engine uses it to create/alert/track stock trades."""

    def __init__(self, feed, symbols=None, interval: str = "5m", days: int = 25, workers: int = 4,
                 watch_n: int = 40, full_every: int = 1800, every: int = 2, on_scan=None, extra_watch=None):
        self.feed, self.interval, self.days, self.workers = feed, interval, days, workers
        self.bar_min = int(interval.rstrip("m"))
        self.watch_n, self.full_every, self.every = watch_n, full_every, max(1, int(every))
        self.on_scan, self.extra_watch = on_scan, extra_watch
        self.symbols = [s.strip().upper() for s in (symbols or []) if s.strip()]
        self.rows: dict[str, dict] = {}
        self.updated: pd.Timestamp | None = None
        self.scanning = False
        self.done = self.total = 0
        self.mode = "starting"
        self.universe_note = ""
        self.budget_note = ""
        self.bar_no = 0
        self.lock = threading.RLock()
        self._stop = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="smt-scanner").start()

    def stop(self):
        self._stop.set()

    def snapshot(self) -> dict:
        with self.lock:
            rows = sorted(self.rows.values(), key=rank_key)
            return dict(rows=rows, updated=self.updated, scanning=self.scanning, done=self.done, total=self.total,
                        mode=self.mode, note=self.universe_note, budget=self.budget_note)

    def _universe(self):
        if self.symbols:
            self.universe_note = f"custom list ({len(self.symbols)} stocks)"
            return
        try:
            self.symbols = self.feed.fno_stocks()
            self.universe_note = f"all {len(self.symbols)} F&O stocks (live list from Upstox)"
        except Exception as e:
            self.symbols = list(DEFAULT_UNIVERSE)
            self.universe_note = f"Upstox F&O list unavailable ({str(e)[:60]}) - using built-in {len(self.symbols)}-stock list"

    def _deliver(self, row: dict):
        if self.on_scan and not row.get("err") and row.get("d") is not None:
            try:
                self.on_scan(row)
            except Exception as e:                       # never let an alert problem stop the scan
                print(f"[scanner] on_scan error {row.get('sym')}: {e}", flush=True)
        if row.get("d") is not None:
            row["d"] = row["d"].tail(160)                # keep memory small

    def _scan(self, syms: list[str], mode: str):
        with self.lock:
            self.scanning, self.done, self.total, self.mode = True, 0, len(syms), mode
        for s in syms:                                   # resolve ISIN keys first (one shared master download)
            try:
                self.feed.instrument_key("NSE", s)
            except Exception as e:
                with self.lock:
                    self.rows[s] = dict(sym=s, err=str(e)[:120], sig=None, rec=track_record(pd.DataFrame()))

        def one(s):
            if self._stop.is_set():
                return
            try:
                row = scan_one(self.feed, s, self.bar_min, self.days)
                self._deliver(row)
            except Exception as e:
                row = dict(sym=s, err=str(e)[:120], sig=None, rec=track_record(pd.DataFrame()))
            with self.lock:
                self.rows[s] = row
                self.done += 1
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            list(ex.map(one, syms))
        with self.lock:
            self.scanning, self.updated = False, pd.Timestamp.now(tz=IST)

    def _watchlist(self) -> list[str]:
        with self.lock:
            rows = [r for r in self.rows.values() if not r.get("err")]
        good = sorted((r for r in rows if r["rec"]["tag"] in ("HIGH", "MEDIUM")), key=rank_key)[: self.watch_n]
        extra = set(self.extra_watch() or []) if self.extra_watch else set()
        return sorted({r["sym"] for r in good} | {r["sym"] for r in rows if r.get("sig")} | extra)

    def _loop(self):
        self._universe()
        last_full, last_bar, recheck_at, expected = 0.0, None, None, None
        while not self._stop.is_set():
            now = pd.Timestamp.now(tz=IST)
            tod = now.hour * 60 + now.minute
            live = now.weekday() < 5 and 9 * 60 + 20 <= tod <= 15 * 60 + 31
            try:
                if last_full == 0.0 or time.time() - last_full >= (self.full_every if live else 7200):
                    self._scan(self.symbols, "full")
                    last_full, last_bar = time.time(), now.floor(f"{self.bar_min}min")
                elif live:
                    bar = now.floor(f"{self.bar_min}min")
                    if bar != last_bar and (now - bar).total_seconds() >= 10:
                        last_bar = bar
                        self.bar_no += 1
                        wl = self._watchlist()
                        all_turn = self.every <= 1 or self.bar_no % self.every == 0
                        syms = self.symbols if all_turn else wl
                        used = self.feed.calls_30m() if hasattr(self.feed, "calls_30m") else 0
                        self.budget_note = ""
                        if all_turn and used + len(syms) > 1700:
                            syms, all_turn = wl, False
                            self.budget_note = f"API budget protection ({used} calls in 30 min): scanning the watchlist only this candle"
                        if syms:
                            self._scan(syms, "all stocks" if all_turn else "watchlist")
                        recheck_at, expected = time.time() + 35, bar - pd.Timedelta(minutes=self.bar_min)
                    elif recheck_at and time.time() >= recheck_at:
                        recheck_at = None
                        with self.lock:
                            late = [r["sym"] for r in self.rows.values()
                                    if r.get("bar_ts") is not None and r["bar_ts"] < expected][:80]
                        if late:
                            self._scan(late, "re-check (feed was late)")
            except Exception as e:
                with self.lock:
                    self.scanning = False
                print(f"[scanner] error: {e}", flush=True)
            self._stop.wait(5)
