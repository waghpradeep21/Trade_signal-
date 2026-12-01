"""
smt_book.py -- the TRADE LEDGER: one saved record per trade, from signal to close.

WHY THIS EXISTS (the two problems it fixes)
  1. Missed Telegram alerts. The old engine re-ran the whole day on every candle and only alerted trades from the
     last candle or two. After a restart / PC sleep / slow feed, older trades were silently written to history and
     never alerted. Now every trade is stored the moment it is found, with flags (alerted entry? alerted exit?),
     and the file survives restarts, so nothing is lost and nothing is sent twice.
  2. Live log != backtest. The old engine re-simulated the day with the *current* OI walls every candle, so a trade
     could move or appear later (BANKNIFTY had two overlapping trades on 06-Nov). Now a trade is FROZEN when it is
     signalled (entry, SL, TP never change) and managed candle by candle with exactly the same rules as
     smt_strategy.backtest(). selftest.py proves the two give identical trades on the same candles.

File: trade_ledger.json  (all trades + per-symbol cursor)   trade_history.csv (closed trades, for the calendar)
"""
from __future__ import annotations

import csv
import json
import os
import threading

import numpy as np
import pandas as pd

import smt_strategy as smt

IST = smt.IST
LEDGER_FILE = "trade_ledger.json"
HISTORY_FILE = "trade_history.csv"
HISTORY_COLS = ["symbol", "entry_time", "exit_time", "side", "type", "atm_strike", "entry", "sl", "tp", "exit",
                "reason", "points", "R", "mode", "prem_in", "delta", "opt_pts", "opt_pct", "kind"]
# mode: live = alerted on time | late = alerted late | recovered = found after a gap, never alerted at entry
#       legacy = imported from the old trade_history.csv


class TradeBook:
    def __init__(self, ledger_file: str = LEDGER_FILE, history_file: str = HISTORY_FILE):
        self.ledger_file, self.history_file = ledger_file, history_file
        self.lock = threading.RLock()
        self.trades: dict[str, dict] = {}
        self.cursor: dict[str, str] = {}
        self.meta: dict = {"summaries": {}}
        self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self):
        if os.path.exists(self.ledger_file):
            try:
                with open(self.ledger_file, encoding="utf-8") as f:
                    j = json.load(f)
                self.trades, self.cursor = j.get("trades", {}), j.get("cursor", {})
                self.meta = j.get("meta", {"summaries": {}})
                self.meta.setdefault("summaries", {})
            except (OSError, ValueError):
                pass
        elif os.path.exists(self.history_file):
            self._import_legacy()
        self._migrate_history_header()

    def _save(self):
        tmp = self.ledger_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"trades": self.trades, "cursor": self.cursor, "meta": self.meta}, f)
            os.replace(tmp, self.ledger_file)
        except OSError:
            pass

    def _import_legacy(self):
        """First start after the upgrade: bring the old trade_history.csv in as closed 'legacy' trades."""
        try:
            h = pd.read_csv(self.history_file)
        except Exception:
            return
        for _, r in h.iterrows():
            try:
                risk = abs(float(r.entry) - float(r.sl)) or 1.0
                rid = f"{r.symbol}|{r.entry_time}"
                self.trades[rid] = dict(
                    id=rid, sym=str(r.symbol), label=str(r.symbol).upper(), kind="index", date=str(r.entry_time)[:10],
                    entry_time=str(r.entry_time), side=str(r.side), type=str(r.type), strike=int(r.atm_strike),
                    entry=float(r.entry), sl0=float(r.sl), sl=float(r.sl), tp=float(r.tp), risk=risk, brk=None,
                    be_done=False, bars=0, bar_min=5, status="closed", exit_time=str(r.exit_time), exit=float(r.exit),
                    reason=str(r.reason), points=float(r.points), R=float(r.R), prem_in=None, delta=0.5, expiry=None,
                    opt_sl=None, opt_tp=None, opt_pts=0.5 * float(r.points), mode="legacy", a_entry=True, a_exit=True,
                    a_be=True, a_hit=True, extra={})
                cur = self.cursor.get(str(r.symbol))
                x = str(r.exit_time)
                if str(r.exit_time)[:10] == str(r.entry_time)[:10] and (cur is None or x > cur):
                    self.cursor[str(r.symbol)] = x
            except Exception:
                continue
        self._save()

    def _migrate_history_header(self):
        """Old trade_history.csv has 13 columns; add the new ones once so appends line up."""
        if not os.path.exists(self.history_file):
            return
        try:
            with open(self.history_file, newline="", encoding="utf-8") as f:
                head = next(csv.reader(f), [])
            if head == HISTORY_COLS:
                return
            h = pd.read_csv(self.history_file)
            for c in HISTORY_COLS:
                if c not in h.columns:
                    h[c] = "legacy" if c == "mode" else ("index" if c == "kind" else "")
            h[HISTORY_COLS].to_csv(self.history_file, index=False)
        except Exception:
            pass

    def _append_history(self, rec: dict):
        row = [rec["sym"], rec["entry_time"], rec["exit_time"], rec["side"], rec["type"], rec["strike"],
               round(rec["entry"], 2), round(rec["sl0"], 2), round(rec["tp"], 2), rec["exit"], rec["reason"],
               rec["points"], rec["R"], rec["mode"], rec.get("prem_in") or "", rec.get("delta") or "",
               round(rec.get("opt_pts") or 0, 2), self.opt_pct(rec) if self.opt_pct(rec) is not None else "",
               rec.get("kind", "index")]
        try:
            new = not os.path.exists(self.history_file)
            with open(self.history_file, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(HISTORY_COLS)
                w.writerow(row)
        except OSError:
            pass

    # ------------------------------------------------------------------ small accessors
    def get(self, rid: str) -> dict | None:
        with self.lock:
            r = self.trades.get(rid)
            return dict(r) if r else None

    def update(self, rid: str, **kw):
        with self.lock:
            if rid in self.trades:
                self.trades[rid].update(kw)
                self._save()

    def open_rec(self, sym: str) -> dict | None:
        with self.lock:
            for r in self.trades.values():
                if r["sym"] == sym and r["status"] == "open":
                    return dict(r)
        return None

    def open_syms(self, kind: str | None = None) -> list[str]:
        with self.lock:
            return sorted({r["sym"] for r in self.trades.values()
                           if r["status"] == "open" and (kind is None or r.get("kind") == kind)})

    def _day_counters(self, sym: str, date: str) -> tuple[int, int]:
        """(# trades already taken that day, current run of losing trades) - same rule as smt.backtest."""
        recs = [r for r in self.trades.values() if r["sym"] == sym and r["date"] == date]
        loss_run = 0
        for r in sorted((x for x in recs if x["status"] == "closed"), key=lambda x: x["exit_time"]):
            loss_run = loss_run + 1 if r["points"] < 0 else 0 if r["points"] > 0 else loss_run
        return len(recs), loss_run

    def day_counters(self, sym: str, date: str) -> tuple[int, int]:
        with self.lock:
            return self._day_counters(sym, date)

    @staticmethod
    def opt_pct(rec: dict):
        p = rec.get("prem_in")
        if p and rec.get("opt_pts") is not None:
            return round(100.0 * rec["opt_pts"] / p, 1)
        return None

    # ------------------------------------------------------------------ option info frozen at entry
    @staticmethod
    def option_info(rec: dict, walls: dict | None, cfg) -> dict:
        is_long = rec["side"].startswith("LONG")
        strike = float(rec["strike"])
        ce, pe = ((walls or {}).get("chain") or {}).get(strike, (0.0, 0.0))
        prem = ce if is_long else pe
        dl = ((walls or {}).get("greeks") or {}).get(strike)
        delta = abs(dl[0] if is_long else dl[1]) if dl else 0.0
        delta = delta if 0.15 <= delta <= 0.95 else cfg.opt_delta
        out = dict(delta=delta, expiry=(walls or {}).get("expiry"), prem_in=prem or None, opt_sl=None, opt_tp=None)
        if prem:
            out.update(opt_sl=max(prem - delta * rec["risk"], 0.05), opt_tp=prem + delta * rec["risk"] * cfg.rr)
        return out

    # ------------------------------------------------------------------ trade rules (mirror of smt.backtest)
    @staticmethod
    def _make_entry(d: pd.DataFrame, k: int, cfg) -> dict | None:
        c, h, lo, a = float(d.close.values[k]), float(d.high.values[k]), float(d.low.values[k]), float(d.atr.values[k])
        if np.isnan(a):
            return None
        if d.go_long.values[k]:
            sweep = bool(d.long_sweep.values[k])
            lvl = d.sweep_dn_lvl.values[k] if sweep else d.brk_up_lvl.values[k]
            raw = lo - cfg.sl_buf * a if sweep else min(lo, lvl) - cfg.sl_buf * a
            s = max(raw, c - cfg.max_risk * a)
            r = c - s
            if r <= 0:
                return None
            side, tp = "LONG/CE", c + cfg.rr * r
        else:
            sweep = bool(d.short_sweep.values[k])
            lvl = d.sweep_up_lvl.values[k] if sweep else d.brk_dn_lvl.values[k]
            raw = h + cfg.sl_buf * a if sweep else max(h, lvl) + cfg.sl_buf * a
            s = min(raw, c + cfg.max_risk * a)
            r = s - c
            if r <= 0:
                return None
            side, tp = "SHORT/PE", c - cfg.rr * r
        return dict(side=side, type="SWEEP" if sweep else "BREAKOUT", entry=c, sl0=s, sl=s, tp=tp, risk=r,
                    level=None if lvl is None or (isinstance(lvl, float) and np.isnan(lvl)) else float(lvl),
                    brk=None if sweep or np.isnan(lvl) else float(lvl), atr=a,
                    strike=int(round(c / cfg.strike_step) * cfg.strike_step))

    def _step(self, rec: dict, ts, o, h, lo, c, tod: int, cfg) -> bool:
        """Manage an open trade with one newly CLOSED candle. True if the trade closed on it."""
        pos = 1 if rec["side"].startswith("LONG") else -1
        ent, risk = rec["entry"], rec["risk"]
        rec["bars"] += 1
        if ts.date().isoformat() != rec["date"]:
            self._close(rec, ts, o, "EOD")
            return True
        sl, tp = rec["sl"], rec["tp"]
        tag = lambda: "SL" if not rec["be_done"] else "SL/BE"
        if pos == 1:
            if lo <= sl:
                self._close(rec, ts, min(o, sl), tag())
                return True
            if h >= tp:
                self._close(rec, ts, max(o, tp), "TP")
                return True
        else:
            if h >= sl:
                self._close(rec, ts, max(o, sl), tag())
                return True
            if lo <= tp:
                self._close(rec, ts, min(o, tp), "TP")
                return True
        if cfg.be_on and not rec["be_done"]:
            if pos == 1 and h >= ent + cfg.be_r * risk:
                rec["sl"], rec["be_done"] = max(sl, ent), True
            if pos == -1 and lo <= ent - cfg.be_r * risk:
                rec["sl"], rec["be_done"] = min(sl, ent), True
        brk = rec.get("brk")
        if (cfg.trap_exit and brk is not None and rec["bars"] <= cfg.trap_bars
                and ((pos == 1 and c < brk) or (pos == -1 and c > brk))):
            self._close(rec, ts, c, "TRAP EXIT")
            return True
        if tod >= smt.hhmm_to_min(cfg.eod_exit):
            self._close(rec, ts, c, "EOD")
            return True
        return False

    def _close(self, rec: dict, ts, px: float, reason: str):
        pos = 1 if rec["side"].startswith("LONG") else -1
        pts = (px - rec["entry"]) * pos
        rec.update(status="closed", exit_time=ts.isoformat(), exit=round(float(px), 2), reason=reason,
                   points=round(float(pts), 2), R=round(float(pts / rec["risk"]), 2),
                   opt_pts=(rec.get("delta") or 0.5) * float(pts))
        self._append_history(rec)

    # ------------------------------------------------------------------ MAIN ENTRY POINT
    def advance(self, sym: str, d: pd.DataFrame, cfg, bar_min: int, label: str | None = None, walls: dict | None = None,
                kind: str = "index", allow_entry=None, max_catchup: int | None = None, extra: dict | None = None
                ) -> list[tuple[str, str]]:
        """Process every CLOSED candle of today that was not processed yet (in order), like the backtest does.
        Returns [("ENTRY"|"EXIT", trade_id), ...] for the caller to alert on.
        max_catchup: stocks only - take new entries only from the last N candles (no day-long catch-up flood)."""
        events: list[tuple[str, str]] = []
        if d is None or not len(d):
            return events
        with self.lock:
            idx = d.index
            today = idx[-1].normalize()
            cur = self.cursor.get(sym)
            mask = np.asarray(idx >= today)
            if cur:
                mask &= np.asarray(idx > pd.Timestamp(cur))
            pos_ix = np.where(mask)[0]
            if not len(pos_ix):
                return events
            enter_from = idx[-max_catchup] if (max_catchup and len(idx) >= max_catchup) else None
            O, H, L, C = (d[k].values for k in ("open", "high", "low", "close"))
            eod = smt.hhmm_to_min(cfg.eod_exit)
            for k in pos_ix:
                ts = idx[k]
                tod = int(d.tod.values[k])
                rec = next((r for r in self.trades.values() if r["sym"] == sym and r["status"] == "open"), None)
                was_flat = rec is None
                if rec is not None and pd.Timestamp(rec["entry_time"]) < ts:
                    if self._step(rec, ts, float(O[k]), float(H[k]), float(L[k]), float(C[k]), tod, cfg):
                        events.append(("EXIT", rec["id"]))
                if not was_flat or not (d.go_long.values[k] or d.go_short.values[k]) or tod >= eod:
                    continue
                if enter_from is not None and ts < enter_from:
                    continue
                n_day, loss_run = self._day_counters(sym, ts.date().isoformat())
                rid = f"{sym}|{ts.isoformat()}"
                if n_day >= cfg.max_trades_day or loss_run >= cfg.stop_after_losses or rid in self.trades:
                    continue
                e = self._make_entry(d, k, cfg)
                if e is None or (allow_entry and not allow_entry(e)):
                    continue
                rec = dict(id=rid, sym=sym, label=label or sym.upper(), kind=kind, date=ts.date().isoformat(),
                           entry_time=ts.isoformat(), bar_min=bar_min, bars=0, be_done=False, status="open",
                           exit_time=None, exit=None, reason=None, points=None, R=None, opt_pts=None, mode="live",
                           a_entry=False, a_exit=False, a_be=False, a_hit=False, extra=dict(extra or {}), **e)
                rec.update(self.option_info(rec, walls, cfg))
                self.trades[rid] = rec
                events.append(("ENTRY", rid))
            self.cursor[sym] = idx[pos_ix[-1]].isoformat()
            self._save()
        return events

    # ------------------------------------------------------------------ views for the dashboard / alerts
    def open_series(self, sym: str, px: float | None = None) -> pd.Series | None:
        r = self.open_rec(sym)
        return self.series(r, px) if r else None

    @staticmethod
    def series(r: dict, px: float | None = None) -> pd.Series:
        pos = 1 if r["side"].startswith("LONG") else -1
        open_ = r["status"] == "open"
        pts = (px - r["entry"]) * pos if (open_ and px is not None) else (r["points"] or 0.0)
        return pd.Series(dict(
            entry_time=pd.Timestamp(r["entry_time"]), exit_time=pd.Timestamp(r["exit_time"]) if r["exit_time"] else pd.NaT,
            side=r["side"], type=r["type"], atm_strike=r["strike"], entry=r["entry"], sl=r["sl0"], tp=r["tp"],
            exit=(px if open_ and px is not None else r["exit"]), reason="END" if open_ else r["reason"],
            points=round(pts, 2), R=round(pts / r["risk"], 2) if r["risk"] else 0.0))

    def today_df(self, sym: str, date: str, px: float | None = None) -> pd.DataFrame:
        with self.lock:
            rows = [self.series(r, px) for r in sorted(
                (x for x in self.trades.values() if x["sym"] == sym and x["date"] == date), key=lambda x: x["entry_time"])]
        return pd.DataFrame(rows).reset_index(drop=True) if rows else pd.DataFrame()

    def stats(self, date: str, syms: list[str] | None = None, kind: str | None = None) -> dict:
        with self.lock:
            rs = [r for r in self.trades.values() if r["date"] == date and r["status"] == "closed"
                  and (syms is None or r["sym"] in syms) and (kind is None or r.get("kind") == kind)]
            n_open = sum(1 for r in self.trades.values() if r["date"] == date and r["status"] == "open"
                         and (syms is None or r["sym"] in syms) and (kind is None or r.get("kind") == kind))
        wins = sum(1 for r in rs if r["points"] > 0)
        losses = sum(1 for r in rs if r["points"] < 0)
        best = max(rs, key=lambda r: r["R"], default=None)
        worst = min(rs, key=lambda r: r["R"], default=None)
        return dict(n=len(rs), wins=wins, losses=losses, flat=len(rs) - wins - losses, net_r=round(sum(r["R"] for r in rs), 2),
                    open=n_open, best=best, worst=worst, trades=sorted(rs, key=lambda r: r["entry_time"]))

    def day_trades(self, date: str) -> list[dict]:
        """Every trade of a day (open + closed), oldest first - for the dashboard tables."""
        with self.lock:
            return [dict(r) for r in sorted((x for x in self.trades.values() if x["date"] == date),
                                            key=lambda x: x["entry_time"])]

    def all_trades(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.trades.values()]

    def summary_sent(self, key: str) -> bool:
        return key in self.meta["summaries"]

    def mark_summary(self, key: str):
        with self.lock:
            self.meta["summaries"][key] = pd.Timestamp.now(tz=IST).isoformat()
            self._save()
