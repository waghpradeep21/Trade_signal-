"""
ui_html.py -- all the HTML/CSS of the dashboard in ONE place (no Streamlit import, so it can be tested on its own).

Look: dark "trading terminal", works on a phone (cards stack) and on a wide screen (grid).
Every function returns an HTML string for st.markdown(..., unsafe_allow_html=True).
"""
from __future__ import annotations

import calendar
import html as _h

import pandas as pd

CSS = """
<style>
:root{
  --bg:#0A0E14; --s1:#111722; --s2:#18202D; --bd:#243044; --tx:#E8EDF5; --mut:#8C99AD;
  --gr:#22C55E; --gr2:#0F3D28; --rd:#F0524F; --rd2:#43181A; --am:#F5A524; --am2:#3E2C0A;
  --bl:#4C8DFF; --bl2:#14284A; --tl:#2DD4BF; --tl2:#0D3A38;
}
.stApp{background:var(--bg);color:var(--tx)}
header[data-testid="stHeader"]{background:transparent}
.block-container{padding:.7rem .8rem 2.5rem;max-width:1240px}
section[data-testid="stSidebar"]{background:var(--s1)}
section[data-testid="stSidebar"] *{color:var(--tx)}
h1,h2,h3,h4,p,label,span,div{font-family:Inter,-apple-system,Segoe UI,Roboto,sans-serif}
.mut{color:var(--mut)} .mono{font-variant-numeric:tabular-nums}
.up{color:var(--gr)} .dn{color:var(--rd)} .am{color:var(--am)}

/* ---------- header ---------- */
.hdr{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;background:linear-gradient(135deg,#111A29,#0E1420);
  border:1px solid var(--bd);border-radius:16px;padding:10px 14px;margin-bottom:10px}
.brand{font-size:1.15rem;font-weight:800;letter-spacing:.02em}
.brand b{color:var(--tl)} .brand i{font-style:normal;font-size:.65rem;color:var(--mut);margin-left:6px;font-weight:600}
.chips{display:flex;flex-wrap:wrap;gap:6px;flex:1}
.clock{font-size:.85rem;color:var(--mut);font-variant-numeric:tabular-nums}
.chip{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:3px 10px;font-size:.72rem;font-weight:600;
  background:var(--s2);border:1px solid var(--bd);color:var(--tx);white-space:nowrap}
.chip .dot{width:7px;height:7px;border-radius:50%;background:var(--mut)}
.chip.ok .dot{background:var(--gr);box-shadow:0 0 6px var(--gr)} .chip.bad .dot{background:var(--rd);box-shadow:0 0 6px var(--rd)}
.chip.warn .dot{background:var(--am)} .chip.plan{border-color:var(--tl);color:var(--tl)}

/* ---------- KPI strip ---------- */
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:8px 0 14px}
.kpi{color:var(--tx);background:var(--s1);border:1px solid var(--bd);border-radius:14px;padding:10px 12px}
.kpi .k{font-size:.68rem;letter-spacing:.06em;text-transform:uppercase;color:var(--mut)}
.kpi .v{font-size:1.45rem;font-weight:800;line-height:1.25;font-variant-numeric:tabular-nums}
.kpi .s{font-size:.72rem;color:var(--mut)}

/* ---------- section titles ---------- */
.sec{display:flex;align-items:center;gap:8px;margin:16px 0 6px;font-size:.78rem;letter-spacing:.09em;text-transform:uppercase;color:var(--mut);font-weight:700}
.sec:after{content:"";flex:1;height:1px;background:var(--bd)}
.sec .n{background:var(--s2);border:1px solid var(--bd);border-radius:999px;padding:0 8px;font-size:.68rem;color:var(--tx)}

/* ---------- grids / cards ---------- */
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(255px,1fr));gap:10px}
.grid2{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:10px}
.card{background:var(--s1);border:1px solid var(--bd);border-radius:16px;padding:12px 14px;color:var(--tx)}
.card.buy{border-color:#1E7F4A;background:linear-gradient(160deg,#0F2A1D,#111722 60%)}
.card.sell{border-color:#9B3A3A;background:linear-gradient(160deg,#2E1517,#111722 60%)}
.card.mute{opacity:.62}
.card .top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.card .nm{font-size:.82rem;font-weight:700;letter-spacing:.04em}
.tag{font-size:.6rem;font-weight:700;letter-spacing:.07em;text-transform:uppercase;border-radius:6px;padding:1px 6px;
  background:var(--s2);color:var(--mut);border:1px solid var(--bd)}
.card .px{font-size:1.65rem;font-weight:800;line-height:1.2;margin:2px 0;font-variant-numeric:tabular-nums}
.badge{display:inline-block;border-radius:8px;padding:3px 9px;font-size:.78rem;font-weight:800;letter-spacing:.02em}
.badge.buy{background:var(--gr2);color:#6EF0A0;border:1px solid #1E7F4A}
.badge.sell{background:var(--rd2);color:#FF9A98;border:1px solid #9B3A3A}
.badge.none{background:var(--s2);color:var(--mut);border:1px solid var(--bd)}
.badge.exit{background:var(--am2);color:var(--am);border:1px solid #7A5410;animation:pulse 1.1s infinite}
.badge.t1{background:var(--tl2);color:var(--tl);border:1px solid #1B7F78}
@keyframes pulse{50%{opacity:.55}}
.pills{margin:6px 0 2px;display:flex;flex-wrap:wrap;gap:4px}
.pill{border-radius:999px;padding:1px 8px;font-size:.66rem;font-weight:700;background:var(--s2);border:1px solid var(--bd);color:var(--mut)}
.pill.g{color:var(--gr);border-color:#1E7F4A} .pill.r{color:var(--rd);border-color:#9B3A3A} .pill.a{color:var(--am);border-color:#7A5410}
.ln{font-size:.74rem;color:var(--mut);line-height:1.5}
.ln b{color:var(--tx)}

/* ---------- trade ladder (SL -> Entry -> T1 -> T2) ---------- */
.lad{position:relative;height:46px;margin:14px 6px 4px}
.lad .rail{position:absolute;left:0;right:0;top:20px;height:6px;border-radius:6px;background:var(--s2);border:1px solid var(--bd)}
.lad .fill{position:absolute;top:20px;height:6px;border-radius:6px}
.lad .mk{position:absolute;top:8px;transform:translateX(-50%);text-align:center;font-size:.6rem;line-height:1.1;font-weight:700;white-space:nowrap}
.lad .mk:after{content:"";display:block;width:2px;height:30px;margin:2px auto 0;background:currentColor;opacity:.55}
.lad .mk.sl{color:var(--rd)} .lad .mk.en{color:var(--tx)} .lad .mk.t1{color:var(--tl)} .lad .mk.t2{color:var(--gr)}
.lad .mk.done{opacity:1;text-decoration:underline}
.lad .now{position:absolute;top:14px;width:16px;height:16px;border-radius:50%;transform:translateX(-50%);background:#fff;border:3px solid var(--bl);
  box-shadow:0 0 10px var(--bl)}
.lvls{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin-top:6px}
.lvl{background:var(--s2);border:1px solid var(--bd);border-radius:10px;padding:5px 7px}
.lvl .k{font-size:.58rem;letter-spacing:.07em;text-transform:uppercase;color:var(--mut)}
.lvl .v{font-size:.92rem;font-weight:800;font-variant-numeric:tabular-nums}
.lvl .s{font-size:.62rem;color:var(--mut)}
.lvl.sl .v{color:var(--rd)} .lvl.t1 .v{color:var(--tl)} .lvl.t2 .v{color:var(--gr)}
.lvl.hit{outline:2px solid var(--tl)}
.alert{border-radius:12px;padding:9px 12px;margin:6px 0;font-size:.85rem;font-weight:700}
.alert.exit{background:var(--am2);border:1px solid #7A5410;color:var(--am)}
.alert.t1{background:var(--tl2);border:1px solid #1B7F78;color:var(--tl)}
.alert.bad{background:var(--rd2);border:1px solid #9B3A3A;color:#FF9A98}
.alert.info{background:var(--bl2);border:1px solid #2B4F8F;color:#9DBEFF}
.alert.ok{background:var(--gr2);border:1px solid #1E7F4A;color:#6EF0A0}
.bl{margin:0;padding:0;list-style:none}
.bl li{font-size:.8rem;color:var(--am);padding:2px 0}
.bl li:before{content:"\\26A0\\FE0F  "}

/* ---------- tables ---------- */
.tbl{width:100%;border-collapse:collapse;font-size:.78rem;font-variant-numeric:tabular-nums}
.tbl th{font-size:.64rem;letter-spacing:.07em;text-transform:uppercase;color:var(--mut);text-align:right;padding:6px 8px;border-bottom:1px solid var(--bd);white-space:nowrap}
.tbl td{padding:6px 8px;border-bottom:1px solid #1A2332;text-align:right;white-space:nowrap}
.tbl th:first-child,.tbl td:first-child{text-align:left}
.tbl tr.hl td{background:#16243A}
.tbl td.t,.tbl th.t{text-align:left;white-space:normal}
.feed{background:var(--s1);border:1px solid var(--bd);border-radius:14px;padding:4px 12px}
.feed .it{display:flex;gap:10px;padding:7px 0;border-bottom:1px solid #1A2332;font-size:.8rem;line-height:1.35}
.feed .it:last-child{border-bottom:none}
.feed .tm{color:var(--mut);font-variant-numeric:tabular-nums;white-space:nowrap}
.cap{font-size:.75rem;color:var(--mut);margin:8px 0}
.tw{overflow-x:auto;background:var(--s1);border:1px solid var(--bd);border-radius:14px;padding:4px 6px}

/* ---------- calendar ---------- */
.cal{display:grid;grid-template-columns:repeat(7,1fr);gap:4px;margin:6px 0}
.ch{text-align:center;font-size:.66rem;color:var(--mut);padding:2px 0;text-transform:uppercase;letter-spacing:.06em}
.cd{border-radius:10px;min-height:60px;padding:4px 5px;font-size:.66rem;background:var(--s1);border:1px solid var(--bd);line-height:1.3}
.cd .n{font-size:.68rem;color:var(--mut)} .cd .v{font-weight:800;font-size:.76rem}
.cd.w{background:var(--gr2);border-color:#1E7F4A} .cd.l{background:var(--rd2);border-color:#9B3A3A}
.cd.f{background:var(--am2);border-color:#7A5410} .cd.e{background:transparent;border:none} .cd.nt{opacity:.45}

/* ---------- Streamlit widgets: nav pills ---------- */
div[data-testid="stRadio"] div[role="radiogroup"]{gap:6px;flex-wrap:wrap}
div[data-testid="stRadio"] label{background:var(--s1);border:1px solid var(--bd);border-radius:999px;padding:4px 16px;cursor:pointer}
div[data-testid="stRadio"] label p{color:var(--mut) !important;font-weight:700;font-size:.85rem}
div[data-testid="stRadio"] label:has(input:checked){background:var(--tl2);border-color:var(--tl)}
div[data-testid="stRadio"] label:has(input:checked) p{color:var(--tl) !important}
div[data-testid="stRadio"] label > div:first-child{display:none}
div[data-testid="stMetric"]{background:var(--s1);border:1px solid var(--bd);border-radius:14px;padding:8px 12px}
@media (max-width:640px){
  .lvls{grid-template-columns:repeat(2,1fr)} .card .px{font-size:1.45rem} .kpi .v{font-size:1.2rem}
}
</style>
"""


# ------------------------------------------------------------------ helpers
def esc(x) -> str:
    return _h.escape(str(x), quote=True)


def fmt(x, n: int = 1) -> str:
    return "-" if x is None or (isinstance(x, float) and pd.isna(x)) else f"{x:,.{n}f}"


def sgn_cls(v: float) -> str:
    return "up" if v > 0 else "dn" if v < 0 else "mut"


def chip(text: str, state: str = "") -> str:
    return f"<span class='chip {state}'><span class='dot'></span>{esc(text)}</span>"


def section(title: str, n: int | None = None) -> str:
    return f"<div class='sec'>{esc(title)}" + (f"<span class='n'>{n}</span>" if n is not None else "") + "</div>"


# ------------------------------------------------------------------ header + KPIs
def header_html(chips: list[tuple[str, str]], clock: str, plan_txt: str) -> str:
    c = "".join(chip(t, s) for t, s in chips) + f"<span class='chip plan'>{esc(plan_txt)}</span>"
    return (f"<div class='hdr'><div class='brand'>SMT <b>Live</b><i>v6</i></div><div class='chips'>{c}</div>"
            f"<div class='clock'>{esc(clock)}</div></div>")


def kpi_html(items: list[tuple[str, str, str, str]]) -> str:
    """items = (label, value, sub, css class of the value)"""
    out = "".join(f"<div class='kpi'><div class='k'>{esc(k)}</div><div class='v {c}'>{esc(v)}</div><div class='s'>{esc(s)}</div></div>"
                  for k, v, s, c in items)
    return f"<div class='kpis'>{out}</div>"


# ------------------------------------------------------------------ trade ladder
def ladder_html(entry: float, sl0: float, cur_sl: float, t1: float | None, tp: float, px: float | None,
                t1_hit: bool = False, tp_label: str = "T2", t1_label: str = "T1") -> str:
    """Direction-agnostic: position = (price - SL) / (TP - SL), so longs and shorts both run left (SL) -> right (target)."""
    span = tp - sl0
    if not span:
        return ""
    pos = lambda v: max(-4.0, min(104.0, 100.0 * (v - sl0) / span))
    marks = [("sl", "SL", sl0), ("en", "ENTRY", entry)]
    if t1 is not None:
        marks.append(("t1", t1_label + (" \u2713" if t1_hit else ""), t1))
    marks.append(("t2", tp_label, tp))
    mk = "".join(f"<div class='mk {c}{' done' if (c == 't1' and t1_hit) else ''}' style='left:{pos(v):.1f}%'>{esc(n)}</div>" for c, n, v in marks)
    e = pos(entry)
    now_pos = pos(px) if px is not None else None
    fill = ""
    if now_pos is not None:
        lo, hi = sorted((e, now_pos))
        col = "var(--gr)" if now_pos >= e else "var(--rd)"
        fill = f"<div class='fill' style='left:{lo:.1f}%;width:{hi - lo:.1f}%;background:{col}'></div>"
    dot = f"<div class='now' style='left:{now_pos:.1f}%'></div>" if now_pos is not None else ""
    return f"<div class='lad'><div class='rail'></div>{fill}{mk}{dot}</div>"


def levels_row(entry: float, sl: float, t1: float | None, tp: float, risk: float, t1_r: float, tp_r: float,
               opt_dl: float = 0.5, be: bool = False, t1_hit: bool = False) -> str:
    def box(cls, k, v, sub=""):
        return f"<div class='lvl {cls}'><div class='k'>{k}</div><div class='v'>{fmt(v)}</div><div class='s'>{sub}</div></div>"
    out = box("", "Entry", entry, "underlying")
    out += box("sl", "Stop-loss" + (" (BE)" if be else ""), sl, f"-{risk:,.1f} pts \u00b7 opt ~-{opt_dl * risk:.0f}")
    out += box("t1" + (" hit" if t1_hit else ""), f"Target 1 \u00b7 {t1_r:g}R" if t1 is not None else "-", t1 if t1 is not None else None,
               f"+{abs(t1 - entry):,.1f} pts \u00b7 opt ~+{opt_dl * abs(t1 - entry):.0f}" if t1 is not None else "off")
    out += box("t2", f"Target {'2' if t1 is not None else ''} \u00b7 {tp_r:g}R", tp,
               f"+{abs(tp - entry):,.1f} pts \u00b7 opt ~+{opt_dl * abs(tp - entry):.0f}")
    return f"<div class='lvls'>{out}</div>"


# ------------------------------------------------------------------ cards
def active_trade_html(lab: str, group: str, side: str, strike, entry: float, sl0: float, cur_sl: float, t1, tp: float,
                      px: float, pts: float, r_now: float, since: str, hit: str | None, t1_reached: bool, be: bool,
                      plan: str, t1_r: float, tp_r: float, money: str = "") -> str:
    long = side.startswith("LONG")
    cls = "buy" if long else "sell"
    badge = (f"<span class='badge exit'>{'TARGET' if hit == 'TP' else 'STOP'} HIT \u2013 EXIT NOW</span>" if hit else
             f"<span class='badge t1'>TARGET 1 HIT</span>" if t1_reached and plan != "t1" else
             f"<span class='badge {cls}'>IN TRADE</span>")
    side_txt = f"BUY {int(strike)} {'CE' if long else 'PE'}"
    risk = abs(entry - sl0)
    note = {"split": "Half booked at Target 1 \u2192 SL of the rest at entry" if t1_reached else "At Target 1: book half, SL of the rest to entry",
            "hold": "Holding to the final target (Target 1 is only an alert)",
            "t1": "Single target: exit everything at the target"}.get(plan, "")
    lad = ladder_html(entry, sl0, cur_sl, t1, tp, px, t1_reached, tp_label=f"T{'2' if t1 is not None else ''} {tp_r:g}R",
                      t1_label=f"T1 {t1_r:g}R")
    return (f"<div class='card {cls}'><div class='top'><div><span class='nm'>{esc(lab)}</span> <span class='tag'>{esc(group)}</span></div>{badge}</div>"
            f"<div class='top'><div class='px {sgn_cls(pts)}'>{pts:+,.1f} pts <span style='font-size:.85rem'>({r_now:+.2f}R)</span></div>"
            f"<div class='ln' style='text-align:right'><b>{esc(side_txt)}</b><br>since {esc(since)}</div></div>"
            f"{lad}{levels_row(entry, cur_sl, t1, tp, risk, t1_r, tp_r, be=be, t1_hit=t1_reached)}"
            f"<div class='ln' style='margin-top:6px'>Price now <b>{px:,.2f}</b> \u00b7 {esc(note)}"
            + (f" \u00b7 <b>{esc(money)}</b>" if money else "") + "</div></div>")


def instrument_card_html(lab: str, group: str, px: float | None, state: str, head: str, pills: list[tuple[str, str]],
                         lines: list[str], market_open: bool = True) -> str:
    cls = {"long": "buy", "short": "sell"}.get(state, "")
    badge_cls = {"long": "buy", "short": "sell", "exit": "exit", "t1": "t1"}.get(state, "none")
    p = "".join(f"<span class='pill {c}'>{esc(t)}</span>" for t, c in pills)
    ls = "".join(f"<div class='ln'>{l}</div>" for l in lines if l)
    mute = "" if market_open else " mute"
    return (f"<div class='card {cls}{mute}'><div class='top'><span class='nm'>{esc(lab)}</span><span class='tag'>{esc(group)}</span></div>"
            f"<div class='px'>{fmt(px, 2)}</div><span class='badge {badge_cls}'>{head}</span>"
            f"<div class='pills'>{p}</div>{ls}</div>")


def signal_card_html(plan: dict, atr: float, lot_txt: str = "") -> str:
    long = plan["side"] == "LONG"
    cls = "buy" if long else "sell"
    lad = ladder_html(plan["entry"], plan["sl"], plan["sl"], plan.get("t1"), plan["tp"], None, False,
                      tp_label=f"T{'2' if plan.get('t1') is not None else ''} {plan['tp_r']:g}R", t1_label=f"T1 {plan.get('t1_r') or 0:g}R")
    return (f"<div class='card {cls}'><div class='top'><div class='nm' style='font-size:1.1rem'>BUY {esc(plan['opt'])}</div>"
            f"<span class='badge {cls}'>NEW SIGNAL</span></div>"
            f"<div class='ln'>{esc(plan['kind'])} on level {fmt(plan['level'], 0)}</div>{lad}"
            f"{levels_row(plan['entry'], plan['sl'], plan.get('t1'), plan['tp'], plan['risk'], plan.get('t1_r') or 0, plan['tp_r'])}"
            f"<div class='ln' style='margin-top:6px'>Skip if price already moved &gt; {0.3 * atr:,.0f} pts past entry. "
            f"Check the real premium and spread.{(' ' + esc(lot_txt)) if lot_txt else ''}</div></div>")


# ------------------------------------------------------------------ tables
def table_html(df: pd.DataFrame, fmts: dict | None = None, hl_col: str | None = None) -> str:
    fmts = fmts or {}
    is_text = {c: df[c].dtype == object and c not in fmts for c in df.columns}
    head = "".join(f"<th{' class=t' if (is_text[c] and i > 0) else ''}>{esc(c)}</th>" for i, c in enumerate(df.columns))
    rows = []
    for _, r in df.iterrows():
        tds = []
        for c in df.columns:
            v = r[c]
            if c in fmts and v is not None and not (isinstance(v, float) and pd.isna(v)):
                try:
                    v = fmts[c].format(v)
                except (ValueError, TypeError):
                    pass
            txt = "-" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)
            cls = " class='t'" if (is_text[c] and c != df.columns[0] and not str(v).replace(',', '').replace('.', '').replace('-', '').replace('+', '').isdigit()) else ""
            if c in ("Points", "R", "Net R", "Net pts", "pts") and isinstance(r[c], (int, float)) and not pd.isna(r[c]):
                cls = f" class='{sgn_cls(r[c])}'"
            tds.append(f"<td{cls}>{esc(txt)}</td>")
        rows.append("<tr>" + "".join(tds) + "</tr>")
    return f"<div class='tw'><table class='tbl'><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"


def feed_html(rows: list[tuple[str, str]]) -> str:
    """Latest alerts as a wrapping list (a table scrolls sideways on a phone)."""
    items = "".join(f"<div class='it'><span class='tm'>{esc(t)}</span><span>{esc(m)}</span></div>" for t, m in rows)
    return f"<div class='feed'>{items}</div>"


def calendar_html(year: int, month: int, daily: pd.DataFrame, show_pts: bool = True) -> str:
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
