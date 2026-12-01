"""
dashboard.py -- NIFTY + BANKNIFTY + SENSEX on one screen (phone friendly).

Run on your PC:   streamlit run dashboard.py
Open on phone:    the "Network URL" Streamlit prints (same Wi-Fi), e.g. http://192.168.1.5:8501

This starts the live engine (smt_engine.py) inside the dashboard, so ONE command gives you:
  * the dashboard (refreshes every 2 s, no network calls from the page itself)
  * Telegram alerts for ALL indices, seconds after each candle closes
Do not also run smt_engine.py with Telegram on, or you will get every alert twice.

Needs: pip install streamlit plotly pandas numpy requests   (+ UPSTOX_ANALYTICS_TOKEN for the Upstox feed)
Read-only: shows signals, never places orders. Educational only.
"""
from __future__ import annotations

import calendar
import hashlib
import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import live_smt as L
import smt_engine as E
import smt_strategy as smt

# Streamlit Cloud: copy secrets into environment variables (no-op on your PC when no secrets file exists)
try:
    for _k, _v in st.secrets.items():
        if isinstance(_v, (str, int, float)):
            os.environ[_k] = str(_v)           # always overwrite so a NEW token is picked up
except Exception:
    pass

st.set_page_config(page_title="SMT Live", layout="wide", initial_sidebar_state="collapsed")
st.markdown("""<style>
.block-container{padding:0.8rem 0.8rem 2rem;max-width:1100px}
.card{border-radius:12px;padding:12px 14px;margin:6px 0}
.buy{background:#E1F5EE;border:2px solid #0F6E56;color:#04342C}
.sell{background:#FCEBEB;border:2px solid #A32D2D;color:#501313}
.none{background:#F1EFE8;color:#2C2C2A}
.warn{background:#FAEEDA;color:#412402}
.big{font-size:1.25rem;font-weight:600}
.idx{border-radius:14px;padding:12px 14px;margin:4px 0;background:#F7F6F2;color:#2C2C2A;border:1.5px solid #D3D1C7}
.idx.buy{background:#E1F5EE;border:2px solid #0F6E56;color:#04342C}
.idx.sell{background:#FCEBEB;border:2px solid #A32D2D;color:#501313}
.idx .nm{font-size:.8rem;letter-spacing:.04em;opacity:.7}
.idx .px{font-size:1.7rem;font-weight:700;line-height:1.2}
.idx .sg{font-size:1.05rem;font-weight:700;margin:2px 0 4px}
.idx .ln{font-size:.78rem;line-height:1.45}
.pill{display:inline-block;border-radius:999px;padding:1px 8px;font-size:.7rem;font-weight:600;margin-right:4px;background:#00000014}
.cal{display:grid;grid-template-columns:repeat(7,1fr);gap:3px;margin:6px 0}
.ch{text-align:center;font-size:.7rem;color:gray;padding:2px 0}
.cd{border-radius:8px;min-height:58px;padding:3px 4px;font-size:.68rem;background:#F1EFE8;color:#2C2C2A;line-height:1.25}
.cd .n{font-size:.7rem;opacity:.7}
.cd .v{font-weight:600;font-size:.78rem}
.cd.w{background:#E1F5EE;border:1.5px solid #0F6E56;color:#04342C}
.cd.l{background:#FCEBEB;border:1.5px solid #A32D2D;color:#501313}
.cd.f{background:#FAEEDA;color:#412402}
.cd.e{background:transparent}
.cd.nt{opacity:.55}
/* page selector: always-visible pill buttons, independent of Streamlit light/dark theme */
div[data-testid="stRadio"] div[role="radiogroup"]{gap:6px;flex-wrap:wrap}
div[data-testid="stRadio"] label{background:#F1EFE8;border:1.5px solid #888780;border-radius:999px;padding:4px 16px;cursor:pointer}
div[data-testid="stRadio"] label p{color:#2C2C2A !important;font-weight:600}
div[data-testid="stRadio"] label:has(input:checked){background:#2C2C2A;border-color:#2C2C2A}
div[data-testid="stRadio"] label:has(input:checked) p{color:#FFFFFF !important}
div[data-testid="stRadio"] label > div:first-child{display:none}
</style>""", unsafe_allow_html=True)

ALL = ["nifty", "banknifty", "sensex"]

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Settings")
    has_up = bool(os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN"))
    feed = st.selectbox("Data feed", ["upstox", "yahoo", "groww"], index=0 if has_up else 1,
                        help="Upstox gives candles within seconds. Yahoo candles arrive late -> late alerts.")
    interval = st.selectbox("Candle", ["5m", "15m"], index=0)
    chosen = st.multiselect("Indices", ALL, default=ALL, format_func=E.label)
    tg_default = bool(os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))
    tg_on = st.checkbox("Telegram alerts", value=tg_default)
    heads_up = st.checkbox("Early heads-up (not a signal)", value=False,
                           help="Telegram warning when price crosses PDH/PDL/OR mid-candle. Wait for the candle close.")
    avoid_exp = st.checkbox("Skip expiry day")
    if st.button("Restart data engine", help="Use after you change the Upstox token or if prices look frozen"):
        _old = _registry().get("eng")
        if _old:
            _old.stop()                      # otherwise the old engine keeps running and doubles the Upstox requests
        st.cache_resource.clear()
        st.rerun()
    with st.expander("Manual OI walls (0 = auto)"):
        manual = {}
        for s in ALL:
            c1, c2 = st.columns(2)
            manual[s] = (c1.number_input(f"{E.label(s)} call", 0.0, step=50.0, key=f"cw_{s}"),
                         c2.number_input(f"{E.label(s)} put", 0.0, step=50.0, key=f"pw_{s}"))

if not chosen:
    st.warning("Pick at least one index in the sidebar.")
    st.stop()


# ------------------------------------------------------------------ engine (one per settings combo, survives reruns)
@st.cache_resource
def _registry() -> dict:
    return {}


def get_engine():
    reg = _registry()
    tok = os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN") or ""
    fp = hashlib.sha256(tok.encode()).hexdigest()[:8]          # changes when you paste a new token -> engine rebuilds
    key = (tuple(chosen), feed, interval, tg_on, heads_up, avoid_exp, tuple(sorted(manual.items())), fp)
    if reg.get("key") != key:
        if reg.get("eng"):
            reg["eng"].stop()
        try:
            eng = E.Engine(chosen, feed=feed, interval=interval, telegram=tg_on, avoid_expiry=avoid_exp,
                           heads_up=heads_up, manual_walls={k: v for k, v in manual.items() if k in chosen})
            eng.start()
            reg.update(key=key, eng=eng, err=None)
        except Exception as e:
            reg.update(key=key, eng=None, err=str(e))
    return reg.get("eng"), reg.get("err")


eng, eng_err = get_engine()
if eng is None:
    st.error(f"Could not start: {eng_err}")
    st.caption("Upstox feed needs UPSTOX_ANALYTICS_TOKEN set. Or pick 'yahoo' in the sidebar.")
    st.stop()


def fmt(x, n=1):
    return "-" if x is None or pd.isna(x) else f"{x:,.{n}f}"


# ------------------------------------------------------------------ overview card
def idx_card(sym: str) -> str:
    x = eng.get(sym)
    lab = E.label(sym)
    if x.get("d") is None:
        msg = x.get("err") or "loading..."
        return f"<div class='idx'><div class='nm'>{lab}</div><div class='ln'>{msg}</div></div>"
    plan, ot, s = x.get("plan"), x.get("open_t"), x.get("open_state")
    cls, head = "", "No signal"
    if ot is not None and s is not None:
        pnl = (x["px"] - ot.entry) * s["side"]
        cls = "buy" if s["side"] == 1 else "sell"
        head = f"IN TRADE: {ot.side.split('/')[1]} {ot.atm_strike} &nbsp; {pnl:+.0f} pts ({pnl / s['risk']:+.2f}R)"
        if s.get("hit"):
            head = f"{'TARGET' if s['hit'] == 'TP' else 'STOP'} HIT - EXIT NOW"
    elif plan:
        cls = "buy" if plan["side"] == "LONG" else "sell"
        head = f"BUY {plan['opt']}"
    trap = "BULL TRAP" if x["r"].bull_trap else "BEAR TRAP" if x["r"].bear_trap else "no trap"
    w = x.get("walls") or {}
    wl = f"CALL {fmt(w.get('call_wall'), 0)} | PUT {fmt(w.get('put_wall'), 0)}" if w else "walls n/a"
    lines = []
    if plan and ot is None:
        lines.append(f"Entry <b>{plan['entry']:,.1f}</b> · SL <b>{plan['sl']:,.1f}</b> · TP <b>{plan['tp']:,.1f}</b>")
    elif ot is not None and s is not None:
        lines.append(f"Entry {ot.entry:,.1f} · SL <b>{s['cur_sl']:,.1f}</b>{' (BE)' if s['be'] else ''} · TP <b>{s['tp']:,.1f}</b>")
    td = x.get("td")
    last = ""
    if td is not None and len(td):
        t = td.iloc[-1]
        last = f"Last: {t.entry_time:%H:%M} {t.side.split('/')[1]} {t.atm_strike}"
        if t.reason != "END":
            last += f" → {t.reason} {t.points:+.0f} pts"
    now_i = pd.Timestamp.now(tz=smt.IST)
    age = (now_i - x["tick_ts"]).total_seconds()
    old_day = x["bar_ts"].date() != now_i.date() and eng._in_session(now_i) and not eng.is_holiday
    stale = " · <b>feed stale!</b>" if x.get("stale") or age > 90 else ""
    if eng.is_holiday:
        stale = f" · <b>market closed today - last session {x['bar_ts']:%d-%b}</b>"
    elif old_day:
        stale = f" · <b style='color:#A32D2D'>OLD DATA from {x['bar_ts']:%d-%b} - today's candles not received</b>"
    lines += [f"<span class='pill'>15m {'UP' if x['up'] else 'DOWN'}</span><span class='pill'>VWAP "
              f"{'ABOVE' if x['above_vwap'] else 'BELOW'}</span><span class='pill'>{trap}</span>",
              f"{wl}", f"{last}", f"candle {x['bar_ts']:%d-%b %H:%M} · price {int(age)}s ago{stale}"]
    return (f"<div class='idx {cls}'><div class='nm'>{lab} · {interval}</div>"
            f"<div class='px'>{x['px']:,.2f}</div><div class='sg'>{head}</div>"
            + "".join(f"<div class='ln'>{l}</div>" for l in lines if l) + "</div>")


@st.fragment(run_every=1)
def overview():
    cols = st.columns(len(eng.symbols))
    for c, s in zip(cols, eng.symbols):
        c.markdown(idx_card(s), unsafe_allow_html=True)
    # live-data health banner
    now_ist = pd.Timestamp.now(tz=smt.IST)
    if eng.is_holiday:
        st.info("Market is closed today (NSE and BSE exchange holiday - Upstox has no candles for today). "
                "Cards show the last trading session. Live prices and signals resume automatically on the next trading day.")
    elif eng._in_session(now_ist):
        ages = [(now_ist - eng.get(s_)["tick_ts"]).total_seconds() for s_ in eng.symbols if eng.get(s_).get("tick_ts") is not None]
        errtxt = " ".join([eng.tick_err or ""] + [str(eng.get(s_).get("err") or "") for s_ in eng.symbols])
        if "401" in errtxt or "nvalid token" in errtxt:
            st.error("Upstox rejected the token (expired or wrong). Update it in Settings -> Secrets, then press "
                     "'Restart data engine' in the sidebar. Normal access tokens expire every day.")
        elif not ages or max(ages) > 10:
            st.error("Live price is not updating" + (f": {eng.tick_err}" if eng.tick_err else " (no price received yet)")
                     + ". Open Diagnostics below, or press 'Restart data engine' in the sidebar.")
    # engine status line
    tg = eng.tg
    tg_txt = ("ON" + (f" · {tg.sent} sent" if tg.sent else "") + (f" · ERROR {tg.last_error}" if tg.last_error else "")
              if tg.enabled else ("OFF (set TELEGRAM_TOKEN / TELEGRAM_CHAT_ID)" if not tg.configured else "OFF"))
    st.caption(f"Feed: {eng.feed_name} · Telegram: {tg_txt}" + (f" · live-price error: {eng.tick_err}" if eng.tick_err else "")
               + f" · {pd.Timestamp.now(tz=smt.IST):%H:%M:%S} IST")
    errs = [f"{E.label(s)}: {eng.get(s)['err']}" for s in eng.symbols if eng.get(s).get("err")]
    if errs:
        st.warning(" | ".join(errs))
    with st.expander("Diagnostics (open this if something is missing)"):
        now_ist = pd.Timestamp.now(tz=smt.IST)
        rows = [("Server time (IST)", f"{now_ist:%d-%b %H:%M:%S}"),
                ("Market session now", "CLOSED - exchange holiday today (no candles from Upstox)" if eng.is_holiday else
                 "OPEN" if eng._in_session(now_ist) else "CLOSED (price/signals only update 9:15-15:30 Mon-Fri)"),
                ("Feed", eng.feed_name),
                ("Token fingerprint (changes when token changes)", hashlib.sha256((os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN") or "").encode()).hexdigest()[:8]),
                ("Upstox token found", "yes" if (os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN")) else "NO - add it in Secrets"),
                ("Telegram secrets found", "yes" if tg.configured else "NO"),
                ("Engine threads alive", "yes" if eng._thread and eng._thread.is_alive() else "NO"),
                ("Live-price error", eng.tick_err or "none"),
                ("Price check every", f"{eng.cur_tick:.1f} s" + (" (slowed down: rate limit)" if eng.cur_tick > eng.tick else "")),
                ("Upstox requests last 60 s / 30 min",
                 f"{eng.feed.requests_in(60)} / {eng.feed.requests_in(1800)}  (limits: 500 / 2000)"
                 if getattr(eng.feed, "requests_in", None) else "n/a")]
        for s_ in eng.symbols:
            x_ = eng.get(s_)
            rows.append((f"{E.label(s_)} candle error", x_.get("err") or "none"))
            rows.append((f"{E.label(s_)} OI-wall error", eng.wall_err.get(s_) or "none"))
        st.dataframe(pd.DataFrame(rows, columns=["Check", "Status"]), hide_index=True, use_container_width=True)
    if eng.log:
        st.markdown("**Latest alerts**")
        st.dataframe(pd.DataFrame([(f"{t:%H:%M:%S}", m) for t, m in eng.log[:12]], columns=["Time", "Alert"]),
                     hide_index=True, use_container_width=True)


# ------------------------------------------------------------------ detail view for one index
@st.fragment(run_every=1)
def detail(sym: str):
    x = eng.get(sym)
    if x.get("d") is None:
        st.info(x.get("err") or "loading...")
        return
    d, r, cfg, px = x["d"], x["r"], x["cfg"], x["px"]
    w = x.get("walls") or {}
    cw, pw = cfg.call_wall or None, cfg.put_wall or None

    c1, c2 = st.columns([3, 2])
    c1.markdown(f"<div style='font-size:.8rem;color:gray'>{E.label(sym)} · {interval} · {w.get('source', feed)}</div>"
                f"<div style='font-size:1.9rem;font-weight:600'>{px:,.2f}</div>", unsafe_allow_html=True)
    c2.markdown(f"<div style='text-align:right;font-size:.8rem;color:gray'>Price at {x['tick_ts']:%H:%M:%S}<br>"
                f"last closed candle {x['bar_ts']:%H:%M}</div>", unsafe_allow_html=True)
    k1, k2, k3 = st.columns(3)
    k1.metric("15m trend", "UP" if x["up"] else "DOWN")
    k2.metric("vs VWAP", "ABOVE" if x["above_vwap"] else "BELOW", f"{r.vwap:,.0f}", delta_color="off")
    k3.metric("Trap", "BULL TRAP" if r.bull_trap else "BEAR TRAP" if r.bear_trap else "none")
    if cw or pw:
        st.caption(f"OI walls: CALL {fmt(cw, 0)} | PUT {fmt(pw, 0)}" + (f" | PCR {w['pcr']}" if w.get("pcr") else "")
                   + f" | expiry {w.get('expiry', '-')}")
    if x.get("wall_err"):
        st.warning(f"OI walls: {x['wall_err']}")

    plan = x.get("plan")
    if plan:
        cls = "buy" if plan["side"] == "LONG" else "sell"
        st.markdown(f"<div class='card {cls}'><div class='big'>BUY {plan['opt']}</div>"
                    f"<div>{plan['kind']} on level {plan['level']:,.0f}</div><hr style='margin:6px 0;opacity:.3'>"
                    f"Entry <b>{plan['entry']:,.1f}</b> &nbsp; SL <b>{plan['sl']:,.1f}</b> &nbsp; TP <b>{plan['tp']:,.1f}</b><br>"
                    f"Risk {plan['risk']:.0f} pts · option est. SL ~{plan['opt_sl']:.0f}, TP ~{plan['opt_tp']:.0f}<br>"
                    f"<small>Skip if price already moved &gt;{0.3 * r.atr:.0f} pts past entry. Check real premium and spread.</small></div>",
                    unsafe_allow_html=True)
    else:
        st.markdown("<div class='card none'><b>No signal</b> on the last closed candle</div>", unsafe_allow_html=True)

    bl = x.get("blockers") or []
    if bl:
        st.markdown("<div class='card warn'><b>Do not enter if</b><br>" + "<br>".join("• " + b for b in bl) + "</div>",
                    unsafe_allow_html=True)
    else:
        st.success("Entry filters: all clear")

    lv = [(n, v) for n, v in L.levels_list(r, cw, pw) if n != "VWAP"]
    up_l = min([y for y in lv if y[1] > px], key=lambda y: y[1], default=None)
    dn_l = max([y for y in lv if y[1] < px], key=lambda y: y[1], default=None)
    g1, g2 = st.columns(2)
    if up_l:
        g1.markdown(f"<div class='card buy' style='padding:8px 10px'><b>Buy CE if</b><br>{interval} closes above {up_l[1]:,.0f}<br><small>{up_l[0]}</small></div>",
                    unsafe_allow_html=True)
    if dn_l:
        g2.markdown(f"<div class='card sell' style='padding:8px 10px'><b>Buy PE if</b><br>{interval} closes below {dn_l[1]:,.0f}<br><small>{dn_l[0]}</small></div>",
                    unsafe_allow_html=True)

    ot, s = x.get("open_t"), x.get("open_state")
    if ot is not None and s is not None:
        pnl = (px - ot.entry) * s["side"]
        st.markdown(f"<div class='card none'><b>Open paper trade:</b> {ot.side} {ot.atm_strike} since {ot.entry_time:%H:%M}<br>"
                    f"entry {ot.entry:,.1f} · SL {s['cur_sl']:,.1f}{' (breakeven)' if s['be'] else ''} · TP {s['tp']:,.1f}<br>"
                    f"Now <b>{pnl:+.1f} pts ({pnl / s['risk']:+.2f}R)</b></div>", unsafe_allow_html=True)
        if s.get("hit"):
            st.error(f"{s['hit']} touched live - exit now")

    rows = [(n, v, v - px) for n, v in L.levels_list(r, cw, pw)] + [("PRICE NOW", px, 0.0)]
    rows.sort(key=lambda y: -y[1])
    st.subheader("Key levels")
    st.dataframe(pd.DataFrame(rows, columns=["Level", "Price", "Distance"]).style.format({"Price": "{:,.1f}", "Distance": "{:+.0f}"}),
                 hide_index=True, use_container_width=True)

    td = x.get("td")
    if td is not None and len(td):
        done = td[td.reason != "END"]
        st.subheader(f"Today: {len(td)} trade(s), closed {done.points.sum():+.1f} pts")
        st.dataframe(td[["entry_time", "side", "type", "entry", "sl", "tp", "exit", "reason", "points", "R"]]
                     .assign(entry_time=lambda y: y.entry_time.dt.strftime("%H:%M")),
                     hide_index=True, use_container_width=True)


@st.fragment(run_every=15)
def chart(sym: str):
    """Chart redraws less often than the numbers (it is the heavy part)."""
    x = eng.get(sym)
    if x.get("d") is None:
        return
    d, r, px, plan = x["d"], x["r"], x["px"], x.get("plan")
    cfg = x["cfg"]
    lv = [(n, v) for n, v in L.levels_list(r, cfg.call_wall or None, cfg.put_wall or None) if n != "VWAP"]
    tail = d.tail(78)
    fig = go.Figure(go.Candlestick(x=tail.index, open=tail.open, high=tail.high, low=tail.low, close=tail.close,
                                   name="Price", showlegend=False))
    fig.add_trace(go.Scatter(x=tail.index, y=tail.vwap, name="VWAP", line=dict(color="orange", width=1.5)))
    for n, v in lv:
        if abs(v - px) < 12 * r.atr:
            fig.add_hline(y=v, line=dict(width=1, dash="dot", color="gray"), annotation_text=n, annotation_position="right")
    if plan:
        fig.add_hline(y=plan["sl"], line=dict(color="red", width=2), annotation_text="SL")
        fig.add_hline(y=plan["tp"], line=dict(color="green", width=2), annotation_text="TP")
    fig.update_layout(height=380, margin=dict(l=0, r=40, t=10, b=0), xaxis_rangeslider_visible=False,
                      legend=dict(orientation="h", y=1.05))
    fig.update_xaxes(rangebreaks=[dict(bounds=[15.5, 9.25], pattern="hour"), dict(bounds=["sat", "mon"])])
    st.plotly_chart(fig, use_container_width=True)


# ------------------------------------------------------------------ results calendar (backtest of the same rules)
@st.cache_data(ttl=600, show_spinner="Loading history for calendar...")
def history_trades(symbol, feed_name, interval, avoid_exp):
    """NOTE: historical OI walls are not available, so the OI-wall filter is OFF here."""
    from dataclasses import replace
    pre = smt.preset_for(symbol)
    bar_min = int(interval.rstrip("m"))
    if feed_name != "yahoo":
        df = smt._clean(L.make_feed(feed_name).bars(pre["gx"], pre["gname"], bar_min, 28))
    else:
        df = smt.load_yfinance(pre["ticker"], interval, "59d")
    now = pd.Timestamp.now(tz=smt.IST)
    closed, _ = L.split_closed(df, bar_min, now)
    step = pre["strike_step"] or smt.approx_step(float(df.close.iloc[-1]))
    cfg = replace(smt.live_config(), strike_step=int(step), expiry_weekday=pre["expiry_weekday"], avoid_expiry=avoid_exp)
    d = smt.build_signals(closed, cfg)
    t = smt.backtest(d, cfg)
    return t.copy() if len(t) else t


def calendar_html(year, month, daily, show_pts=True):
    out = ["<div class='cal'>"] + [f"<div class='ch'>{x}</div>" for x in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")]
    for week in calendar.Calendar(0).monthdayscalendar(year, month):
        for dd in week:
            if dd == 0:
                out.append("<div class='cd e'></div>")
                continue
            day = pd.Timestamp(year=year, month=month, day=dd).date()
            if day in daily.index:
                r = daily.loc[day]
                cls = "w" if r.R > 0 else "l" if r.R < 0 else "f"
                word = "WIN" if r.R > 0 else "LOSS" if r.R < 0 else "FLAT"
                pts = f"<div>{r.points:+.0f} pts</div>" if show_pts else ""
                out.append(f"<div class='cd {cls}'><div class='n'>{dd}</div><div class='v'>{word} {r.R:+.2f}R</div>"
                           f"{pts}<div>{int(r.n)} trade{'s' if r.n != 1 else ''}</div></div>")
            else:
                out.append(f"<div class='cd nt'><div class='n'>{dd}</div></div>")
    out.append("</div>")
    return "".join(out)


def load_trades(source: str, syms: list[str]) -> pd.DataFrame:
    if source.startswith("My live"):
        if not os.path.exists(E.HISTORY_FILE):
            return pd.DataFrame()
        df = pd.read_csv(E.HISTORY_FILE)
        df = df[df.symbol.isin(syms)].copy()
        df["entry_time"] = pd.to_datetime(df.entry_time, utc=True).dt.tz_convert(smt.IST)
        return df
    frames = []
    for s in syms:
        t = history_trades(s, feed, interval, avoid_exp)
        if len(t):
            frames.append(t[t.reason != "END"].assign(symbol=s))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def month_table(daily: pd.DataFrame, show_pts: bool) -> pd.DataFrame:
    rows = []
    ym = pd.Series([(d.year, d.month) for d in daily.index], index=daily.index)
    for key in sorted(set(ym), reverse=True):
        dm = daily[ym == key]
        w, l = int((dm.R > 0).sum()), int((dm.R < 0).sum())
        row = {"Month": f"{calendar.month_abbr[key[1]]} {key[0]}", "Days": len(dm), "Win days": w, "Loss days": l,
               "Flat": len(dm) - w - l, "Win %": round(100 * w / len(dm)), "Trades": int(dm.n.sum()),
               "Net R": round(dm.R.sum(), 2)}
        if show_pts:
            row["Net pts"] = round(dm.points.sum())
        rows.append(row)
    return pd.DataFrame(rows)


def calendar_view():
    st.subheader("Results calendar")
    c1, c2 = st.columns(2)
    source = c1.radio("Source", ["My live log", "Backtest (past weeks)"], horizontal=True,
                      help="Live log = every trade this engine has signalled since you started it (saved in trade_history.csv, "
                           "keeps growing). Backtest = same rules replayed on the feed's history (OI-wall filter off).")
    pick = c2.selectbox("Index", ["All indices"] + [E.label(s) for s in eng.symbols])
    syms = list(eng.symbols) if pick == "All indices" else [next(s for s in eng.symbols if E.label(s) == pick)]
    single = len(syms) == 1
    try:
        tr = load_trades(source, syms)
    except Exception as e:
        st.warning(f"Calendar unavailable: {e}")
        return
    if tr is None or not len(tr):
        st.info("No closed trades yet. The live log fills as signals close - leave the app running during market hours."
                if source.startswith("My live") else "No closed trades in the available history.")
        return
    tr = tr.assign(date=tr.entry_time.dt.date)
    daily = tr.groupby("date").agg(n=("R", "size"), points=("points", "sum"), R=("R", "sum"))
    months = sorted({(y.year, y.month) for y in daily.index}, reverse=True)
    sel = st.selectbox("Month", months, format_func=lambda ym: f"{calendar.month_name[ym[1]]} {ym[0]}")
    dm = daily[[(y.year, y.month) == sel for y in daily.index]]

    wins, losses = int((dm.R > 0).sum()), int((dm.R < 0).sum())
    flat = len(dm) - wins - losses
    a1, a2, a3 = st.columns(3)
    a1.metric("Win days", wins)
    a2.metric("Loss days", losses)
    a3.metric("Day win rate", f"{100 * wins / len(dm):.0f}%")
    b1, b2, b3 = st.columns(3)
    b1.metric("Net R", f"{dm.R.sum():+.2f}")
    b2.metric("Net pts" if single else "Trades", f"{dm.points.sum():+.0f}" if single else int(dm.n.sum()))
    b3.metric("Best / worst day", f"{dm.R.max():+.1f} / {dm.R.min():+.1f}R")
    st.markdown(calendar_html(sel[0], sel[1], dm, show_pts=single), unsafe_allow_html=True)
    st.caption(f"Green = win day, red = loss day, amber = flat ({flat} flat). A day's result is the sum of its trades. "
               + ("" if single else "Points are not added across indices (different scales) - R is the common measure. "))

    st.markdown("**Month-wise summary**")
    st.dataframe(month_table(daily, single), hide_index=True, use_container_width=True)
    with st.expander("Day-wise table"):
        t2 = dm.reset_index().rename(columns={"date": "Date", "n": "Trades", "points": "Points"})
        t2["Result"] = t2.R.apply(lambda v: "WIN" if v > 0 else "LOSS" if v < 0 else "FLAT")
        st.dataframe(t2.sort_values("Date", ascending=False).style.format({"Points": "{:+.1f}", "R": "{:+.2f}"}),
                     hide_index=True, use_container_width=True)
    st.caption("Educational only. Past results do not predict future results.")


# ------------------------------------------------------------------ page
st.markdown("<div style='font-size:.8rem;color:#5F5E5A'><b>SMT Live</b> · v3 · pages: Overview | Calendar | NIFTY | BANKNIFTY | SENSEX</div>",
            unsafe_allow_html=True)
view = st.radio("Page", ["Overview", "Calendar"] + [E.label(s) for s in eng.symbols], horizontal=True,
                label_visibility="collapsed")
if view == "Overview":
    overview()
elif view == "Calendar":
    calendar_view()
else:
    sym = next(s for s in eng.symbols if E.label(s) == view)
    detail(sym)
    chart(sym)
st.caption("Signals fire when a candle CLOSES; price, SL/TP and breakeven are checked every few seconds. "
           "Educational only. Not financial advice. Paper trade first.")
