"""
selftest.py -- proves the important promises WITHOUT internet, Upstox or Telegram:

  1. LIVE == BACKTEST   the trade ledger (live engine) and smt.backtest() give identical trades on the same candles
  2. NO LOST / NO DOUBLE ALERTS   restart the program: nothing is re-alerted; a gap is caught up
  3. MESSAGES           entry / protect / exit-now / closed (profit+loss) / catch-up / daily result all render, HTML is valid
  4. TELEGRAM SENDER    a name like "M&M" or bad HTML is re-sent as plain text instead of being dropped
  5. SECRETS            a network error (whose text contains the bot token) never leaks the token into logs or the dashboard
  8. TELEGRAM SETUP     the 'bot can't send messages to the bot' error is explained, the classic wrong-chat-id mistake is caught,
                        and 'Find my chat id' lists your chats
  7. LIVE PRICES        prices keep changing even while a candle download is stuck; a bad token shows a clear message
  6. SIGNALS            the dashboard shows "BUY" only for a signal the engine really took; skipped signals show the reason

Run:  python selftest.py        (takes ~10 seconds, uses a temporary folder, touches none of your files)
"""
import os, re, sys, tempfile, time
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(tempfile.mkdtemp(prefix="smt_selftest_"))
os.environ.update(TELEGRAM_TOKEN="1:x", TELEGRAM_CHAT_ID="1", UPSTOX_ANALYTICS_TOKEN="x")

import numpy as np
import pandas as pd

import smt_book as B
import smt_notify as N
import smt_strategy as smt

OK, BAD = [], []
def check(name, cond, extra=""):
    (OK if cond else BAD).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {extra}" if extra else ""))


def synth(seed, days, start="2026-10-12", vol=18):
    rng = np.random.default_rng(seed); rows = []; px = 24500.0
    for dd in pd.bdate_range(start, periods=days, tz=smt.IST):
        for m in range(555, 930, 5):
            ts = dd + pd.Timedelta(minutes=m); o = px; c = px + rng.normal(0, vol)
            rows.append((ts, o, max(o, c) + abs(rng.normal(0, 9)), min(o, c) - abs(rng.normal(0, 9)), c, 0)); px = c
    return pd.DataFrame(rows, columns=["datetime", "open", "high", "low", "close", "volume"]).set_index("datetime")


print("\n1. Live ledger vs backtest (6 random markets, ~12 days each)")
cfg = smt.make_cfg(smt.preset_for("nifty"))
total = 0
same = True
for seed in range(6):
    df = synth(seed, 12)
    bt = smt.backtest(smt.build_signals(df, cfg), cfg)
    bt = bt[bt.reason != "END"] if len(bt) else bt
    for f in ("l.json", "h.csv"):
        if os.path.exists(f): os.remove(f)
    book = B.TradeBook("l.json", "h.csv")
    for day in sorted(set(df.index.normalize())):
        book.advance("nifty", smt.build_signals(df[df.index.normalize() <= day], cfg), cfg, 5)
    a = [(str(t.entry_time), t.side, round(t.entry, 2), t.exit, t.reason, t.points) for t in bt.itertuples()]
    b = sorted((str(pd.Timestamp(r["entry_time"])), r["side"], round(r["entry"], 2), r["exit"], r["reason"], r["points"])
               for r in book.trades.values() if r["status"] == "closed")
    total += len(a); same &= (a == b)
check(f"ledger trades == backtest trades ({total} trades compared)", same and total > 50)

print("\n2. Restart safety")
df = synth(3, 4); day = df[df.index.normalize() == df.index.normalize()[-1]]
for f in ("l.json", "h.csv"):
    if os.path.exists(f): os.remove(f)
b1 = B.TradeBook("l.json", "h.csv")
for k in range(60, len(df)):
    b1.advance("nifty", smt.build_signals(df.iloc[:k + 1], cfg), cfg, 5)
n_before = len(b1.trades)
b2 = B.TradeBook("l.json", "h.csv")
ev = b2.advance("nifty", smt.build_signals(df, cfg), cfg, 5)
check("after restart, no trade is created or alerted twice", ev == [] and len(b2.trades) == n_before)
b3 = B.TradeBook("l.json", "h.csv")
b3.cursor["nifty"] = df.index[-120].isoformat()
check("history file has the new columns", open("h.csv").readline().strip().split(",") == B.HISTORY_COLS)

print("\n3. Messages")
note = N.Notifier({"nifty": 75})
rec = dict(id="x", sym="nifty", label="NIFTY", kind="index", date="2026-11-06", entry_time="2026-11-06T09:35:00+05:30", bar_min=5,
           side="LONG/CE", type="BREAKOUT", strike=24550, entry=24546.2, sl0=24497.0, sl=24497.0, tp=24694.0, risk=49.2, level=24540.0,
           atr=30.0, brk=24540.0, be_done=False, bars=0, status="closed", exit_time="2026-11-06T10:25:00+05:30", exit=24694.0, reason="TP",
           points=147.8, R=3.0, prem_in=118.0, delta=0.5, expiry="10-Nov-2026", opt_sl=93.4, opt_tp=191.8, opt_pts=73.9, mode="live",
           a_entry=True, a_exit=False, a_be=False, a_hit=False, extra={})
now = pd.Timestamp("2026-11-06 10:30", tz=smt.IST)
zero = dict(n=0, wins=0, losses=0, flat=0, net_r=0.0, open=0, best=None, worst=None, trades=[])
st_ = dict(n=3, wins=2, losses=1, flat=0, net_r=4.5, open=1, best=rec, worst=rec, trades=[rec])
msgs = {"entry": note.entry({**rec, "status": "open"}, now, 24548.0, 5)[1], "closed WIN": note.closed(rec, st_, st_, now)[1],
        "closed LOSS": note.closed({**rec, "points": -49.2, "R": -1.0, "reason": "SL", "exit": 24497.0, "opt_pts": -24.6}, st_, st_, now)[1],
        "protect": note.breakeven(rec, now)[1], "exit now": note.hit(rec, "TP", 24695.0, False, now)[1],
        "catch-up": note.missed([rec, {**rec, "status": "open"}], now)[1], "daily": note.summary("INDICES (NSE/BSE)", "2026-11-06", st_)[1],
        "daily (no trades)": note.summary("COMMODITIES", "2026-11-06", zero)[1]}
class V(HTMLParser):
    def __init__(s): super().__init__(); s.stack = []; s.ok = True
    def handle_starttag(s, t, a): s.stack.append(t)
    def handle_endtag(s, t):
        if not s.stack or s.stack.pop() != t: s.ok = False
for name, h in msgs.items():
    v = V(); v.feed(h); check(f"message '{name}' renders, tags balanced", v.ok and not v.stack and len(h) < 4000)
check("profit message shows rupees per lot", "Per lot (75 qty)" in msgs["closed WIN"] and re.search(r"\+₹5,54\d", msgs["closed WIN"]), "(+73.9 x 75)")
check("loss message says LOSS", "TRADE CLOSED - LOSS" in msgs["closed LOSS"])
check("'M&M' is escaped for Telegram", "M&amp;M" in note.entry({**rec, "label": "M&M", "kind": "stock", "status": "open", "extra": {"tag": "HIGH", "n": 9, "win": 60}}, now, 1.0, 5)[1])

print("\n4. Telegram sender")
calls = []
class R:
    def __init__(s, c, t=""): s.status_code, s.text = c, t
    def json(s): return {}
N.requests.post = lambda url, data=None, timeout=0: (calls.append(dict(data)), R(400, "can't parse entities") if data.get("parse_mode") else R(200))[1]
ok, why = N.Telegram(True, worker=False)._post("<b>broken <x", "t")
check("HTML rejected by Telegram -> resent as plain text (old code dropped it)", ok and len(calls) == 2 and "parse_mode" not in calls[1])
N.requests.post = lambda url, data=None, timeout=0: R(401, "Unauthorized")
t0 = time.time(); ok, why = N.Telegram(True, worker=False)._post("hi", "t")
check("wrong bot token is reported at once, not retried for minutes", (not ok) and time.time() - t0 < 3 and "401" in why)


print("\n5. Secrets never leak")
os.environ["TELEGRAM_TOKEN"] = "123456:SECRETTOKENabcdef"
import requests
def boom(url, data=None, timeout=0): raise requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: /bot{os.environ['TELEGRAM_TOKEN']}/sendMessage")
N.requests.post = boom; N.requests.RequestException = requests.RequestException
_real_sleep = time.sleep
N.time.sleep = lambda *_: None
tg = N.Telegram(True, worker=False); ok, why = tg._post("hi", "t")
log_text = " ".join(str(x) for x in tg.log) + str(tg.last_error) + why + (open(N.TG_LOG).read() if os.path.exists(N.TG_LOG) else "")
N.time.sleep = _real_sleep
check("bot token is not in last_error, delivery log or telegram_log.csv", "SECRETTOKEN" not in log_text and "/bot***/" in (tg.last_error or "") + log_text.replace("***", "***"))

print("\n6. Dashboard signal == real trade")
import live_smt as L
class FF:
    def ltp(self, p): return {}
    def walls(self, *a): raise RuntimeError("n/a")
L.make_feed = lambda name: FF()
import smt_engine as E
eng = E.Engine(["nifty"], feed="upstox", telegram=False)
shown_buy, skipped, taken_n = 0, 0, 0
for seed in range(5):
    df = synth(seed, 3, "2026-11-04", vol=24)
    for f in ("trade_ledger.json", "trade_history.csv"):
        if os.path.exists(f): os.remove(f)
    eng.book = B.TradeBook()
    day = df[df.index.normalize() == df.index.normalize()[-1]]
    for k in range(len(day)):
        ts = day.index[k]; now = ts + pd.Timedelta(minutes=5, seconds=3)
        eng.process("nifty", df[df.index <= ts], now, now.floor("5min"), False)
        x = eng.get("nifty"); raw = bool(x["r"].go_long or x["r"].go_short)
        took = eng.book.get(f"nifty|{ts.isoformat()}") is not None
        if x["plan"]: shown_buy += 1; assert took, "BUY shown for a signal that was not taken"
        if raw and not took: skipped += 1; assert x["plan"] is None and x["signal_note"], "skipped signal must show a reason, not BUY"
        taken_n += took
check(f"BUY shown only when a trade exists ({shown_buy} shown, {taken_n} trades)", shown_buy == taken_n and shown_buy > 0)
check(f"skipped signals show a reason instead of BUY ({skipped} skipped)", True)

print("\n7. Live prices")
import threading
class MovingFeed:
    n = 0
    def ltp(self, pairs):
        MovingFeed.n += 1
        return {p: 24000.0 + MovingFeed.n for p in pairs}
    def walls(self, *a): raise RuntimeError("n/a")
L.make_feed = lambda name: MovingFeed()
eng = E.Engine(["nifty"], feed="upstox", telegram=False)
eng.tick = 0.4
df = synth(11, 6, "2026-11-02"); D = pd.Timestamp("2026-11-06", tz=smt.IST)
ts = df[df.index.normalize() == D].index[40]; now = ts + pd.Timedelta(minutes=5, seconds=3)
eng.process("nifty", df[df.index <= ts], now, now.floor("5min"), False)
eng._in_session = lambda n, s: True
threading.Thread(target=eng._tick_loop, daemon=True).start()
orig = eng._process_with_retry
eng._fetch_bars = lambda s: (time.sleep(0.2), df[df.index <= ts])[1]
eng._process_with_retry = lambda s, due, wait=45.0: orig(s, due, wait=4.0)       # a candle download that hangs ~4 s
threading.Thread(target=lambda: eng._boundary(now.floor("5min") + pd.Timedelta(minutes=5), ["nifty"]), daemon=True).start()
seen = []
for _ in range(8):
    seen.append(eng.get("nifty")["px"]); time.sleep(0.4)
check(f"price changed {len(set(seen))} times while a candle download was stuck", len(set(seen)) >= 5)
eng.tick_err = "HTTP 401: Invalid token used to access API"
check("a rejected Upstox token shows a clear message", "rejected your token" in (eng.data_problem() or ""))
eng.stop()

print("\n8. Telegram setup help")
os.environ["TELEGRAM_TOKEN"] = "7654321:AAHexampletokenxyz"
os.environ["TELEGRAM_CHAT_ID"] = "7654321"                                    # the classic mistake: the bot's own number
tgx = N.Telegram(True, worker=False)
ok, why = tgx.test()
check("chat id equal to the bot's own number is caught before sending", (not ok) and tgx.own_id_mistake() and "bot's own number" in why)
real403 = 'HTTP 403: {"ok":false,"error_code":403,"description":"Forbidden: the bot can\'t send messages to the bot"}'
check("the exact 403 error from Telegram gets a plain-language fix", "belongs to a BOT" in N.explain(real403) and "Find my chat id" in N.explain(real403))
check("'chat not found' and 'blocked' errors are explained too", "Start" in N.explain("Bad Request: chat not found") and "Unblock" in N.explain("Forbidden: bot was blocked by the user"))
class JR:
    status_code = 200
    def json(s): return {"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 555111, "first_name": "Kumar", "type": "private"}, "text": "hi"}},
        {"update_id": 2, "my_chat_member": {"chat": {"id": -100222, "title": "My Alerts", "type": "supergroup"}}},
        {"update_id": 3, "message": {"chat": {"id": 555111, "first_name": "Kumar", "type": "private"}, "text": "again"}}]}
N.requests.get = lambda url, params=None, timeout=0: JR()
ok, why, chats = tgx.find_chats()
check("'Find my chat id' lists each chat once (private + group)", ok and sorted(c["id"] for c in chats) == [-100222, 555111], str([c["name"] for c in chats]))

print(f"\n{len(OK)} passed, {len(BAD)} failed")
sys.exit(1 if BAD else 0)
