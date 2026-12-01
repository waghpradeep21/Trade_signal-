"""
dashboard.py -- SMT Live v6: indices + MCX commodities + intraday F&O stocks on one dark, phone-friendly screen.

Run on your PC:   streamlit run dashboard.py        (Windows: double-click run_dashboard.bat)
Open on phone:    the "Network URL" Streamlit prints (same Wi-Fi), e.g. http://192.168.1.5:8501

This starts the live engine (smt_engine.py) inside the dashboard, so ONE command gives you the dashboard AND the Telegram alerts.
Do not also run smt_engine.py with Telegram on, or every alert arrives twice.

Targets: every trade has Target 1 (2R) and Target 2 (3R). Sidebar -> "Exit plan" decides what they mean:
  hold  = exit everything at Target 2, Target 1 is an alert only (the original behaviour)
  t1    = exit everything at Target 1
  split = book half at Target 1, move the stop of the rest to entry, rest runs to Target 2

Read-only: shows signals, never places orders. Educational only.
"""
from __future__ import annotations

import calendar
import hashlib
import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import dash_views as V
import live_smt as L
import smt_engine as E
import smt_settings as S
import smt_strategy as smt
import ui_html as U

S.load_env()                                       # .env next to this file (tokens)
try:                                               # Streamlit Cloud secrets -> environment variables
    for _k, _v in st.secrets.items():
        if isinstance(_v, (str, int, float)):
            os.environ[_k] = str(_v)
except Exception:
    pass

st.set_page_config(page_title="SMT Live", page_icon="\U0001F4C8", layout="wide", initial_sidebar_state="collapsed")
st.markdown(U.CSS, unsafe_allow_html=True)

CFG = S.load_settings()
PLANS = {"Hold to Target 2 (Target 1 = alert only)": "hold",
         "Exit everything at Target 1": "t1",
         "Book half at Target 1, rest to Target 2": "split"}


def stock_universe() -> list[str]:
    try:
        with open("stocks.txt", encoding="utf-8") as f:
            return sorted({ln.strip().upper() for ln in f if ln.strip() and not ln.startswith("#")})
    except OSError:
        return []


# ------------------------------------------------------------------ engine registry (survives reruns)
@st.cache_resource
def _registry() -> dict:
    return {}


# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Settings")
    has_up = bool(os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN"))
    feeds = ["upstox", "yahoo", "groww"]
    feed = st.selectbox("Data feed", feeds, index=feeds.index(CFG.get("feed")) if has_up and CFG.get("feed") in feeds else (0 if has_up else 1),
                        help="Upstox gives candles within seconds and is REQUIRED for MCX commodities. Yahoo candles arrive late.")
    interval = st.selectbox("Candle", ["5m", "15m"], index=0 if CFG.get("interval") != "15m" else 1)

    st.subheader("What to watch")
    chosen_idx = st.multiselect("Indices", E.INDICES, default=[s for s in CFG.get("indices", E.INDICES) if s in E.INDICES], format_func=E.label)
    chosen_com = st.multiselect("Commodities (MCX options)", E.COMMODITIES, default=[s for s in CFG.get("commodities", []) if s in E.COMMODITIES],
                                format_func=E.label, help="Signals come from the nearest MCX futures contract; you buy the matching option.")
    uni = stock_universe()
    chosen_stk = st.multiselect("Stocks (intraday)", uni, default=[s for s in CFG.get("stocks", []) if s in uni])
    extra = st.text_input("More stocks (comma separated)", value=CFG.get("custom_stocks", ""), placeholder="e.g. TATAMOTORS, ZOMATO")
    extra_l = [x.strip().upper() for x in extra.split(",") if x.strip()]
    chosen_stk = list(dict.fromkeys(chosen_stk + extra_l))
    chosen = chosen_idx + chosen_com + chosen_stk
    if len(chosen_stk) > 20:
        st.warning("More than 20 stocks can hit Upstox rate limits. Keep the list short.")
    if feed == "yahoo" and chosen_com:
        st.warning("MCX commodities need the Upstox feed - they are skipped while 'yahoo' is selected.")

    st.subheader("Targets")
    plan_names = list(PLANS)
    cur_plan = next((i for i, v in enumerate(PLANS.values()) if v == CFG.get("exit_plan", "hold")), 0)
    exit_plan = PLANS[st.radio("Exit plan", plan_names, index=cur_plan)]
    c1, c2 = st.columns(2)
    t1_r = c1.number_input("Target 1 (R)", 0.5, 5.0, float(CFG.get("t1_r", 2.0)), 0.5)
    rr = c2.number_input("Target 2 (R)", 1.0, 8.0, float(CFG.get("rr", 3.0)), 0.5)
    if exit_plan != "t1" and rr <= t1_r:
        st.error("Target 2 must be bigger than Target 1.")
        rr = t1_r + 1.0
    t1_frac = 0.5
    if exit_plan == "split":
        t1_frac = st.slider("Share booked at Target 1", 0.25, 0.75, float(CFG.get("t1_frac", 0.5)), 0.25)

    st.subheader("Alerts")
    tg_default = bool(os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))
    tg_on = st.checkbox("Telegram alerts", value=tg_default)
    heads_up = st.checkbox("Early heads-up (not a signal)", value=False,
                           help="Telegram warning when price crosses PDH/PDL/OR mid-candle. Wait for the candle close.")
    avoid_exp = st.checkbox("Skip expiry day", value=bool(CFG.get("avoid_expiry", False)))

    with st.expander("Manual OI walls (0 = auto)"):
        manual = {}
        for s in chosen_idx + chosen_com:
            a, b = st.columns(2)
            manual[s] = (a.number_input(f"{E.label(s)} call", 0.0, step=50.0, key=f"cw_{s}"),
                         b.number_input(f"{E.label(s)} put", 0.0, step=50.0, key=f"pw_{s}"))

    b1, b2 = st.columns(2)
    if b1.button("Save settings"):
        S.save_settings({**CFG, "feed": feed, "interval": interval, "indices": chosen_idx, "commodities": chosen_com,
                         "stocks": [x for x in chosen_stk if x not in extra_l], "custom_stocks": extra, "exit_plan": exit_plan,
                         "t1_r": t1_r, "rr": rr, "t1_frac": t1_frac, "avoid_expiry": avoid_exp})
        st.toast("Settings saved")
    if b2.button("Restart engine", help="Use after you change the Upstox token or if prices look frozen"):
        old = _registry().get("eng")
        if old:
            old.stop()                            # otherwise the old engine keeps running and doubles the Upstox requests
        st.cache_resource.clear()
        st.rerun()

if not chosen:
    st.warning("Pick at least one instrument in the sidebar.")
    st.stop()


def get_engine():
    reg = _registry()
    tok = os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN") or ""
    fp = hashlib.sha256(tok.encode()).hexdigest()[:8]          # changes when you paste a new token -> engine rebuilds
    exit_kw = dict(exit_plan=exit_plan, t1_r=float(t1_r), rr=float(rr), t1_frac=float(t1_frac))
    key = (tuple(chosen), feed, interval, tg_on, heads_up, avoid_exp, tuple(sorted(manual.items())), tuple(sorted(exit_kw.items())), fp)
    if reg.get("key") != key:
        if reg.get("eng"):
            reg["eng"].stop()
        try:
            eng = E.Engine(chosen, feed=feed, interval=interval, telegram=tg_on, avoid_expiry=avoid_exp, heads_up=heads_up,
                           manual_walls={k: v for k, v in manual.items() if k in chosen}, exit_kw=exit_kw)
            eng.start()
            reg.update(key=key, eng=eng, err=None)
        except Exception as e:
            reg.update(key=key, eng=None, err=str(e))
    return reg.get("eng"), reg.get("err")


eng, eng_err = get_engine()
if eng is None:
    st.error(f"Could not start: {eng_err}")
    st.caption("Upstox feed needs UPSTOX_ANALYTICS_TOKEN (put it in a .env file). Or pick 'yahoo' in the sidebar.")
    st.stop()
if not eng.symbols:
    st.warning("Nothing to watch: commodities need the Upstox feed. Pick Upstox or add indices / stocks.")
    st.stop()


# ------------------------------------------------------------------ pages
@st.fragment(run_every=1)
def page_overview():
    st.markdown(V.header(eng, interval), unsafe_allow_html=True)
    now = V.now_ist()
    errtxt = " ".join([eng.tick_err or ""] + [str(eng.get(s).get("err") or "") for s in eng.symbols])
    if "401" in errtxt or "nvalid token" in errtxt:
        st.markdown("<div class='alert bad'>Upstox rejected the token (expired or wrong). Put a new one in .env, then press "
                    "'Restart engine' in the sidebar.</div>", unsafe_allow_html=True)
    elif eng.tick_err and any(eng._sym_open(s, now) for s in eng.symbols):
        st.markdown(f"<div class='alert bad'>Live price problem: {U.esc(eng.tick_err)}</div>", unsafe_allow_html=True)
    st.markdown(V.overview(eng, interval), unsafe_allow_html=True)
    errs = [f"{E.label(s)}: {eng.get(s)['err']}" for s in eng.symbols if eng.get(s).get("err") and eng.get(s).get("d") is None]
    if errs:
        st.markdown("<div class='alert info'>" + U.esc(" | ".join(errs)) + "</div>", unsafe_allow_html=True)
    st.markdown(U.section("Latest alerts") + V.alerts_feed(eng), unsafe_allow_html=True)
    with st.expander("Diagnostics (open this if something is missing)"):
        tg = eng.tg
        rows = [("Server time (IST)", f"{now:%d-%b %H:%M:%S}"), ("Feed", eng.feed_name),
                ("Upstox token found", "yes" if (os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN")) else "NO - add it to .env"),
                ("Telegram secrets found", "yes" if tg.configured else "NO"),
                ("Telegram sent / last error", f"{tg.sent} / {tg.last_error or 'none'}"),
                ("Engine thread alive", "yes" if eng._thread and eng._thread.is_alive() else "NO"),
                ("Live-price error", eng.tick_err or "none"),
                ("Price check every", f"{eng.cur_tick:.1f} s" + (" (slowed down: rate limit)" if eng.cur_tick > eng.tick else "")),
                ("Upstox requests last 60 s / 30 min",
                 f"{eng.feed.requests_in(60)} / {eng.feed.requests_in(1800)}  (limits 500 / 2000)" if getattr(eng.feed, "requests_in", None) else "n/a")]
        for s in eng.symbols:
            rows.append((f"{E.label(s)} market", V.market_state(eng, s, now)[1]))
            rows.append((f"{E.label(s)} candle error", eng.get(s).get("err") or "none"))
            rows.append((f"{E.label(s)} OI-wall error", eng.wall_err.get(s) or "none"))
        st.markdown(U.table_html(pd.DataFrame(rows, columns=["Check", "Status"])), unsafe_allow_html=True)
    st.markdown("<div class='cap'>Signals fire when a candle CLOSES; price, Target 1, Target 2, SL and breakeven are checked every few seconds. "
                "Educational only. Not financial advice. Paper trade first.</div>", unsafe_allow_html=True)


@st.fragment(run_every=3)
def page_trades():
    st.markdown(V.header(eng, interval), unsafe_allow_html=True)
    st.markdown(V.kpis(eng), unsafe_allow_html=True)
    df = V.trades_frame(eng)
    if df.empty:
        st.markdown("<div class='alert info'>No trades yet today.</div>", unsafe_allow_html=True)
        return
    st.markdown(U.section("Today's trades", len(df)), unsafe_allow_html=True)
    st.markdown(U.table_html(df, {"Entry": "{:,.1f}", "SL": "{:,.1f}", "T1": "{:,.1f}", "T2": "{:,.1f}", "Exit": "{:,.1f}",
                                  "Points": "{:+.1f}", "R": "{:+.2f}"}), unsafe_allow_html=True)
    st.markdown("<div class='cap'>T1 = Target 1 (2R by default), T2 = Target 2 (3R by default). 'T1 hit' says whether the trade reached "
                "Target 1 before it ended. Open trades show their current result.</div>", unsafe_allow_html=True)


@st.fragment(run_every=2)
def page_detail(sym: str):
    st.markdown(V.detail(eng, sym, interval), unsafe_allow_html=True)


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
                                   name="Price", showlegend=False, increasing_line_color="#22C55E", decreasing_line_color="#F0524F"))
    fig.add_trace(go.Scatter(x=tail.index, y=tail.vwap, name="VWAP", line=dict(color="#F5A524", width=1.5)))
    for n, v in lv:
        if abs(v - px) < 12 * r.atr:
            fig.add_hline(y=v, line=dict(width=1, dash="dot", color="#5B687C"), annotation_text=n, annotation_position="right")
    s, ot = x.get("open_state"), x.get("open_t")
    if s is not None and ot is not None:
        fig.add_hline(y=ot.entry, line=dict(color="#E8EDF5", width=1.2), annotation_text="ENTRY")
        fig.add_hline(y=s["cur_sl"], line=dict(color="#F0524F", width=2), annotation_text="SL")
        fig.add_hline(y=s["t1"], line=dict(color="#2DD4BF", width=2), annotation_text=f"T1 {s['t1_r']:g}R")
        if s["plan"] != "t1":
            fig.add_hline(y=V.t2_of(ot.entry, s["sl0"], cfg.rr), line=dict(color="#22C55E", width=2), annotation_text=f"T2 {cfg.rr:g}R")
    elif plan:
        fig.add_hline(y=plan["sl"], line=dict(color="#F0524F", width=2), annotation_text="SL")
        fig.add_hline(y=plan["t1"], line=dict(color="#2DD4BF", width=2), annotation_text=f"T1 {plan['t1_r']:g}R")
        if plan["plan"] != "t1":
            fig.add_hline(y=V.t2_of(plan["entry"], plan["sl"], cfg.rr), line=dict(color="#22C55E", width=2), annotation_text=f"T2 {cfg.rr:g}R")
    op, cl = smt.session_minutes(eng.pre[sym])
    fig.update_layout(height=400, margin=dict(l=0, r=48, t=10, b=0), xaxis_rangeslider_visible=False, template="plotly_dark",
                      paper_bgcolor="#0A0E14", plot_bgcolor="#0A0E14", legend=dict(orientation="h", y=1.05))
    fig.update_xaxes(rangebreaks=[dict(bounds=[cl / 60, op / 60], pattern="hour"), dict(bounds=["sat", "mon"])])
    st.plotly_chart(fig, use_container_width=True)


# ------------------------------------------------------------------ results calendar (backtest of the same rules)
@st.cache_data(ttl=600, show_spinner="Loading history for calendar...")
def history_trades(symbol, feed_name, interval, avoid_exp, plan, t1_r, rr, t1_frac):
    """NOTE: historical OI walls are not available, so the OI-wall filter is OFF here."""
    pre = smt.preset_for(symbol)
    bar_min = int(interval.rstrip("m"))
    if feed_name != "yahoo":
        df = smt._clean(L.make_feed(feed_name).bars(pre["gx"], pre["gname"], bar_min, 28), smt.session_minutes(pre))
    else:
        df = smt.load_yfinance(pre["ticker"], interval, "59d")
    closed, _ = L.split_closed(df, bar_min, V.now_ist())
    step = pre["strike_step"] or smt.approx_step(float(df.close.iloc[-1]))
    cfg = smt.make_cfg(pre, strike_step=int(step), avoid_expiry=avoid_exp, exit_plan=plan, t1_r=t1_r, rr=rr, t1_frac=t1_frac)
    t = smt.backtest(smt.build_signals(closed, cfg), cfg)
    return t.copy() if len(t) else t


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
        t = history_trades(s, feed, interval, avoid_exp, exit_plan, float(t1_r), float(rr), float(t1_frac))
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
               "Flat": len(dm) - w - l, "Win %": round(100 * w / len(dm)), "Trades": int(dm.n.sum()), "Net R": round(dm.R.sum(), 2)}
        if show_pts:
            row["Net pts"] = round(dm.points.sum())
        rows.append(row)
    return pd.DataFrame(rows)


def page_calendar():
    st.markdown(V.header(eng, interval), unsafe_allow_html=True)
    c1, c2 = st.columns(2)
    source = c1.radio("Source", ["My live log", "Backtest (past weeks)"], horizontal=True,
                      help="Live log = every trade this engine signalled since you started it (trade_history.csv). "
                           "Backtest = same rules + your exit plan replayed on the feed's history (OI-wall filter off).")
    pick = c2.selectbox("Instrument", ["All"] + [E.label(s) for s in eng.symbols])
    syms = list(eng.symbols) if pick == "All" else [next(s for s in eng.symbols if E.label(s) == pick)]
    single = len(syms) == 1
    try:
        tr = load_trades(source, syms)
    except Exception as e:
        st.markdown(f"<div class='alert bad'>Calendar unavailable: {U.esc(e)}</div>", unsafe_allow_html=True)
        return
    if tr is None or not len(tr):
        st.markdown("<div class='alert info'>No closed trades yet. The live log fills as signals close - leave the app running during market hours.</div>"
                    if source.startswith("My live") else "<div class='alert info'>No closed trades in the available history.</div>", unsafe_allow_html=True)
        return
    tr = tr.assign(date=tr.entry_time.dt.date)
    daily = tr.groupby("date").agg(n=("R", "size"), points=("points", "sum"), R=("R", "sum"))
    months = sorted({(y.year, y.month) for y in daily.index}, reverse=True)
    sel = st.selectbox("Month", months, format_func=lambda ym: f"{calendar.month_name[ym[1]]} {ym[0]}")
    dm = daily[[(y.year, y.month) == sel for y in daily.index]]
    wins, losses = int((dm.R > 0).sum()), int((dm.R < 0).sum())
    month_tr = tr[[(y.year, y.month) == sel for y in tr.date]]
    th = pd.to_numeric(month_tr["t1_hit"], errors="coerce") if "t1_hit" in month_tr else pd.Series(dtype=float)
    t1_rate = f"{100 * th.mean():.0f}%" if th.notna().any() else "-"
    st.markdown(U.kpi_html([("Net R", f"{dm.R.sum():+.2f}R", f"{int(dm.n.sum())} trades", U.sgn_cls(dm.R.sum())),
                            ("Win days", str(wins), f"{100 * wins / len(dm):.0f}% of {len(dm)} days", "up"),
                            ("Loss days", str(losses), f"{len(dm) - wins - losses} flat", "dn" if losses else ""),
                            ("Reached Target 1", t1_rate, "share of trades", ""),
                            ("Best / worst day", f"{dm.R.max():+.1f} / {dm.R.min():+.1f}", "in R", "")]), unsafe_allow_html=True)
    st.markdown(U.calendar_html(sel[0], sel[1], dm, show_pts=single), unsafe_allow_html=True)
    st.markdown("<div class='cap'>Green = win day, red = loss day, amber = flat. A day's result is the sum of its trades. "
                + ("" if single else "Points are not added across instruments (different scales) - R is the common measure.") + "</div>",
                unsafe_allow_html=True)
    st.markdown(U.section("Month-wise summary") + U.table_html(month_table(daily, single)), unsafe_allow_html=True)
    st.markdown("<div class='cap'>Educational only. Past results do not predict future results.</div>", unsafe_allow_html=True)


# ------------------------------------------------------------------ router
labels = [E.label(s) for s in eng.symbols]
view = st.radio("Page", ["Overview", "Trades", "Calendar", "Instrument"], horizontal=True, label_visibility="collapsed")
if view == "Overview":
    page_overview()
elif view == "Trades":
    page_trades()
elif view == "Calendar":
    page_calendar()
else:
    pick = st.selectbox("Instrument", labels, label_visibility="collapsed")
    sym = next(s for s in eng.symbols if E.label(s) == pick)
    page_detail(sym)
    chart(sym)
