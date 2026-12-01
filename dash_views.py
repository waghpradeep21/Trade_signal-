"""
dash_views.py -- turns the live engine state into the HTML of the dashboard (no Streamlit import, so it can be tested offline).

Everything visual is in ui_html.py (CSS + small HTML builders); this file decides WHAT to show for each instrument:
  * an open trade  -> ladder card  SL ... ENTRY ... TARGET 1 (2R) ... TARGET 2 (3R)  with live price marker
  * a fresh signal -> BUY CE / BUY PE card
  * nothing        -> compact card (price, trend, VWAP, trap, OI walls, last trade)
"""
from __future__ import annotations

import pandas as pd

import live_smt as L
import smt_engine as E
import smt_strategy as smt
import ui_html as U

GROUP_NAME = {"index": "INDEX", "commodity": "MCX", "stock": "STOCK"}
GROUP_TITLE = {"index": "Indices", "commodity": "Commodities (MCX)", "stock": "Stocks (intraday F&O)"}
STATE = {"long": "buy", "short": "sell"}


def now_ist() -> pd.Timestamp:
    return pd.Timestamp.now(tz=smt.IST)


# ------------------------------------------------------------------ small helpers
def t2_of(entry: float, sl: float, rr: float) -> float:
    """Final target (Target 2) of a trade, always entry +/- rr x risk (also when the plan exits everything at Target 1)."""
    risk = abs(entry - sl)
    return entry + (1 if sl < entry else -1) * rr * risk


def market_state(eng, sym: str, now: pd.Timestamp) -> tuple[bool, str]:
    """(is it trading now?, short text)"""
    if eng.holiday_syms.get(sym) == now.date():
        return False, "Exchange holiday today"
    if eng._sym_open(sym, now):
        return True, "Market open"
    op, cl = smt.session_minutes(eng.pre[sym])
    return False, f"Market closed ({op // 60:02d}:{op % 60:02d}-{cl // 60:02d}:{cl % 60:02d})"


def open_pnl(x: dict) -> tuple[float, float]:
    """(points, R) of the OPEN trade incl. the half already booked at Target 1 when the plan is 'split'."""
    ot, s = x["open_t"], x["open_state"]
    pts = L.blended_points(s["side"], ot.entry, x["px"], s["t1"], s["t1_hit"], x["cfg"])
    return pts, (pts / s["risk"] if s["risk"] else 0.0)


# ------------------------------------------------------------------ cards
def trade_card(eng, sym: str) -> str | None:
    """Ladder card for the open trade of `sym` (None when there is none)."""
    x = eng.get(sym)
    ot, s = x.get("open_t"), x.get("open_state")
    if x.get("d") is None or ot is None or s is None:
        return None
    pts, r_now = open_pnl(x)
    return U.active_trade_html(
        E.label(sym), GROUP_NAME[E.group_of(sym)], ot.side, ot.atm_strike, ot.entry, s["sl0"], s["cur_sl"], s["t1"],
        s["tp"], x["px"], pts, r_now, f"{ot.entry_time:%H:%M}", s.get("hit"), s["t1_hit"], s["be"], s["plan"],
        s["t1_r"], s["tp_r"], money=f"option ~{0.5 * pts:+.0f} pts")


def instrument_card(eng, sym: str, interval: str) -> str:
    x = eng.get(sym)
    lab, grp = E.label(sym), GROUP_NAME[E.group_of(sym)]
    now = now_ist()
    is_open, mtxt = market_state(eng, sym, now)
    if x.get("d") is None:
        return U.instrument_card_html(lab, grp, None, "", U.esc(x.get("err") or "loading..."), [], [], is_open)

    plan, ot, s, r = x.get("plan"), x.get("open_t"), x.get("open_state"), x["r"]
    state, head = "", "No signal"
    if ot is not None and s is not None:
        pts, r_now = open_pnl(x)
        state = "long" if s["side"] == 1 else "short"
        head = f"IN TRADE {pts:+.0f} pts ({r_now:+.2f}R)"
        if s.get("hit"):
            state, head = "exit", f"{'TARGET' if s['hit'] == 'TP' else 'STOP'} HIT - EXIT"
        elif s["t1_hit"] and s["plan"] != "t1":
            state, head = "t1", f"TARGET 1 HIT {pts:+.0f} pts"
    elif plan and is_open:
        state = "long" if plan["side"] == "LONG" else "short"
        head = f"BUY {U.esc(plan['opt'])}"
    elif not is_open:
        head = U.esc(mtxt)

    pills = [("15m " + ("UP" if x["up"] else "DOWN"), "g" if x["up"] else "r"),
             ("VWAP " + ("ABOVE" if x["above_vwap"] else "BELOW"), "g" if x["above_vwap"] else "r")]
    if r.bull_trap:
        pills.append(("BULL TRAP", "a"))
    elif r.bear_trap:
        pills.append(("BEAR TRAP", "a"))

    lines = []
    if plan and ot is None and is_open:
        lines.append(f"Entry <b>{plan['entry']:,.1f}</b> &middot; SL <b>{plan['sl']:,.1f}</b> &middot; "
                     f"T1 <b>{plan['t1']:,.1f}</b> ({plan['t1_r']:g}R) &middot; T2 <b>{t2_of(plan['entry'], plan['sl'], x['cfg'].rr):,.1f}</b> ({x['cfg'].rr:g}R)")
    w = x.get("walls") or {}
    if w and w.get("call_wall"):
        lines.append(f"OI walls: CALL {U.fmt(w.get('call_wall'), 0)} | PUT {U.fmt(w.get('put_wall'), 0)}")
    elif x.get("wall_err"):
        lines.append("OI walls: n/a (premium estimates only)")
    td = x.get("td")
    if td is not None and len(td):
        t = td.iloc[-1]
        last = f"Last: {t.entry_time:%H:%M} {t.side.split('/')[1]} {int(t.atm_strike)}"
        if t.reason != "END":
            last += f" &rarr; {U.esc(t.reason)} {t.points:+.0f} pts ({t.R:+.2f}R)" + (" &middot; T1 hit" if bool(t.get("t1_hit")) else "")
        lines.append(last)
    age = int((now - x["tick_ts"]).total_seconds())
    tail = f"candle {x['bar_ts']:%d-%b %H:%M} &middot; price {age}s ago"
    if is_open and (x.get("stale") or age > 90):
        tail += " &middot; <b style='color:var(--am)'>feed stale</b>"
    elif not is_open:
        tail += " &middot; " + U.esc(mtxt)
    lines.append(tail)
    return U.instrument_card_html(f"{lab} \u00b7 {interval}", grp, x["px"], state, head, pills, lines, is_open)


# ------------------------------------------------------------------ KPI strip / header
def day_stats(eng) -> dict:
    n = wins = losses = open_n = t1 = 0
    net_r = 0.0
    for s in eng.symbols:
        td = eng.get(s).get("td")
        if td is None or not len(td):
            continue
        for _, t in td.iterrows():
            if t.reason == "END":
                open_n += 1
                continue
            n += 1
            wins += int(t.points > 0)
            losses += int(t.points < 0)
            net_r += float(t.R)
            t1 += int(bool(t.get("t1_hit")))
    for s in eng.symbols:                     # open trades that already passed Target 1
        st_ = eng.get(s).get("open_state")
        if st_ and st_.get("t1_hit"):
            t1 += 1
    return dict(n=n, wins=wins, losses=losses, open=open_n, net_r=round(net_r, 2), t1=t1)


def kpis(eng) -> str:
    d = day_stats(eng)
    wr = f"{100 * d['wins'] / d['n']:.0f}%" if d["n"] else "-"
    items = [("Net R today", f"{d['net_r']:+.2f}R", f"{d['n']} closed trade(s)", U.sgn_cls(d["net_r"])),
             ("Win rate", wr, f"{d['wins']} win \u00b7 {d['losses']} loss", ""),
             ("Open trades", str(d["open"]), "managed live", "am" if d["open"] else ""),
             ("Target 1 hits", str(d["t1"]), f"{eng.exit_kw['t1_r']:g}R reached today", "up" if d["t1"] else "")]
    return U.kpi_html(items)


def header(eng, interval: str, banners: list | None = None) -> str:
    now = now_ist()
    open_g = {g: any(eng._sym_open(s, now) and eng.holiday_syms.get(s) != now.date() for s in eng.symbols if E.group_of(s) == g)
              for g in ("index", "commodity", "stock")}
    have = {g: any(E.group_of(s) == g for s in eng.symbols) for g in open_g}
    chips = []
    ages = [(now - eng.get(s)["tick_ts"]).total_seconds() for s in eng.symbols
            if eng.get(s).get("tick_ts") is not None and eng._sym_open(s, now)]
    if ages:
        chips.append((f"Live data {int(max(ages))}s", "ok" if max(ages) < 15 else "bad"))
    else:
        chips.append(("Live data idle", "warn"))
    for g, name in (("index", "NSE/BSE"), ("commodity", "MCX"), ("stock", "Stocks")):
        if have[g]:
            chips.append((f"{name} {'open' if open_g[g] else 'closed'}", "ok" if open_g[g] else ""))
    tg = eng.tg
    chips.append(("Telegram ON" if tg.enabled and not tg.last_error else "Telegram error" if tg.last_error else "Telegram OFF",
                  "ok" if tg.enabled and not tg.last_error else "bad" if tg.last_error else "warn"))
    k = eng.exit_kw
    short = {"hold": f"Hold to {k['rr']:g}R (alert {k['t1_r']:g}R)", "t1": f"Exit all at {k['t1_r']:g}R",
             "split": f"Half at {k['t1_r']:g}R, rest to {k['rr']:g}R"}[k["exit_plan"]]
    return U.header_html(chips, f"{now:%a %d %b \u00b7 %H:%M:%S} IST", short)


# ------------------------------------------------------------------ overview body
def overview(eng, interval: str) -> str:
    out = [kpis(eng)]
    hits = []
    for s in eng.symbols:
        stt = eng.get(s).get("open_state")
        if stt and stt.get("hit"):
            hits.append(f"<div class='alert exit'>{U.esc(E.label(s))}: {'TARGET' if stt['hit'] == 'TP' else 'STOP'} touched live - EXIT the option now</div>")
        elif stt and stt.get("t1_hit") and stt["plan"] != "t1":
            todo = {"hold": "you may book part profit", "split": f"book {eng.exit_kw['t1_frac'] * 100:.0f}% - stop of the rest is at entry"}[stt["plan"]]
            hits.append(f"<div class='alert t1'>{U.esc(E.label(s))}: Target 1 ({stt['t1_r']:g}R) reached - {todo}</div>")
    out += hits
    cards = [c for c in (trade_card(eng, s) for s in eng.symbols) if c]
    if cards:
        out.append(U.section("Active trades", len(cards)))
        out.append(f"<div class='grid2'>{''.join(cards)}</div>")
    for g in ("index", "commodity", "stock"):
        syms = [s for s in eng.symbols if E.group_of(s) == g]
        if syms:
            out.append(U.section(GROUP_TITLE[g], len(syms)))
            out.append(f"<div class='grid'>{''.join(instrument_card(eng, s, interval) for s in syms)}</div>")
    if getattr(eng, "skipped", None):
        out.append(f"<div class='alert info'>Skipped (needs the Upstox feed): {U.esc(', '.join(E.label(s) for s in eng.skipped))}</div>")
    return "".join(out)


def alerts_feed(eng, n: int = 14) -> str:
    return U.feed_html([(f"{t:%H:%M:%S}", m) for t, m in eng.log[:n]]) if eng.log else "<div class='cap'>No alerts yet today.</div>"


# ------------------------------------------------------------------ trades table (today, all instruments)
def trades_frame(eng) -> pd.DataFrame:
    rows = []
    rr = eng.exit_kw["rr"]
    for s in eng.symbols:
        td = eng.get(s).get("td")
        if td is None or not len(td):
            continue
        px = eng.get(s).get("px")
        for _, t in td.iterrows():
            risk = abs(t.entry - t.sl)
            open_ = t.reason == "END"
            pts, r_, t1_hit, result = t.points, t.R, bool(t.t1_hit), ("OPEN" if open_ else t.reason)
            ost = eng.get(s).get("open_state")
            if open_ and px is not None and ost:                    # live view of the open trade (price ticks between candles)
                t1_hit = bool(ost["t1_hit"])
                pts = L.blended_points(ost["side"], t.entry, px, ost["t1"], t1_hit, eng.get(s)["cfg"])
                r_ = pts / risk if risk else 0.0
                result = "EXIT NOW" if ost.get("hit") else "OPEN"
            rows.append({"Time": f"{t.entry_time:%H:%M}", "Instrument": E.label(s), "Trade": f"{t.side.split('/')[1]} {int(t.atm_strike)}",
                         "Type": t.type, "Entry": t.entry, "SL": t.sl, "T1": t.t1, "T2": round(t2_of(t.entry, t.sl, rr), 2),
                         "T1 hit": "yes" if t1_hit else "-", "Exit": None if open_ else t["exit"],
                         "Result": result, "Points": round(float(pts), 1), "R": round(float(r_), 2)})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ one instrument (detail page)
def detail(eng, sym: str, interval: str) -> str:
    x = eng.get(sym)
    if x.get("d") is None:
        return f"<div class='alert info'>{U.esc(x.get('err') or 'loading...')}</div>"
    r, cfg, px = x["r"], x["cfg"], x["px"]
    w = x.get("walls") or {}
    cw, pw = cfg.call_wall or None, cfg.put_wall or None
    out = [instrument_card(eng, sym, interval)]
    tc = trade_card(eng, sym)
    if tc:
        out += [U.section("Open trade"), tc]
    elif x.get("plan"):
        out += [U.section("Signal"), U.signal_card_html(x["plan"], float(r.atr))]
    bl = x.get("blockers") or []
    out.append(U.section("Entry filters"))
    out.append("<ul class='bl'>" + "".join(f"<li>{U.esc(b)}</li>" for b in bl) + "</ul>" if bl
               else "<div class='alert ok'>All entry filters clear</div>")
    if cw or pw:
        out.append(f"<div class='cap'>OI walls: CALL {U.fmt(cw, 0)} | PUT {U.fmt(pw, 0)}"
                   + (f" | PCR {w['pcr']}" if w.get("pcr") else "") + f" | expiry {U.esc(w.get('expiry', '-'))}</div>")
    if x.get("wall_err"):
        out.append(f"<div class='alert info'>OI walls: {U.esc(x['wall_err'])}</div>")
    lv = [(n, v) for n, v in L.levels_list(r, cw, pw) if n != "VWAP"]
    up_l = min([y for y in lv if y[1] > px], key=lambda y: y[1], default=None)
    dn_l = max([y for y in lv if y[1] < px], key=lambda y: y[1], default=None)
    trig = []
    if up_l:
        trig.append(f"<div class='card buy'><div class='nm'>BUY CE if</div><div class='ln'>{interval} closes above <b>{up_l[1]:,.1f}</b> ({U.esc(up_l[0])})</div></div>")
    if dn_l:
        trig.append(f"<div class='card sell'><div class='nm'>BUY PE if</div><div class='ln'>{interval} closes below <b>{dn_l[1]:,.1f}</b> ({U.esc(dn_l[0])})</div></div>")
    if trig:
        out += [U.section("What would trigger a trade"), f"<div class='grid'>{''.join(trig)}</div>"]
    rows = [(n, v, v - px) for n, v in L.levels_list(r, cw, pw)] + [("PRICE NOW", px, 0.0)]
    rows.sort(key=lambda y: -y[1])
    out += [U.section("Key levels"),
            U.table_html(pd.DataFrame(rows, columns=["Level", "Price", "Distance"]), {"Price": "{:,.1f}", "Distance": "{:+.1f}"})]
    return "".join(out)
