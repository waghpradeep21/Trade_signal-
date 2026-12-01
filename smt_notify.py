"""
smt_notify.py -- Telegram sender + all message texts (plain language).

Fixes vs the old sender:
  * Names like "M&M" or "BAJAJ-AUTO" broke Telegram's HTML parser (HTTP 400) and the alert was DROPPED silently.
    Now every dynamic text is escaped, and if Telegram still rejects the HTML the message is re-sent as plain text.
  * Every send attempt is logged (telegram_log.csv + dashboard "Alerts" page): sent / failed + reason.
  * Failed sends retry with back-off instead of giving up after a few quick tries.
"""
from __future__ import annotations

import csv
import html as _html
import os
import queue
import re
import threading
import time
from collections import deque

import pandas as pd
import requests

IST = "Asia/Kolkata"
TG_LOG = "telegram_log.csv"


def scrub(text) -> str:
    """Remove any secret (bot token, Upstox token, chat id, dashboard password) from a text before it is shown or saved.
    requests' error messages contain the full URL, and Telegram's URL contains the bot token."""
    t = str(text)
    for k in ("TELEGRAM_TOKEN", "UPSTOX_ANALYTICS_TOKEN", "UPSTOX_ACCESS_TOKEN", "TELEGRAM_CHAT_ID", "DASHBOARD_PASSWORD"):
        v = os.getenv(k)
        if v and len(v) >= 4:
            t = t.replace(v, "***")
    return re.sub(r"/bot[^/\s]+/", "/bot***/", t)


def explain(err) -> str:
    """Turn a Telegram error into what to DO about it (empty string if we have no advice)."""
    e = str(err or "").lower()
    if "can't send messages to the bot" in e or "bots can't send messages to bots" in e:
        return ("The chat id you saved belongs to a BOT, not to you - usually your own bot's number (the digits before the ':' in the token). "
                "You need YOUR chat id: open your bot in Telegram, press Start, send it 'hi', then press 'Find my chat id' below.")
    if "chat not found" in e:
        return ("Telegram cannot find that chat. Open your bot in Telegram, press Start and send 'hi', then press 'Find my chat id'. "
                "For a group: add the bot to the group first and send a message there.")
    if "blocked by the user" in e:
        return "You blocked this bot in Telegram. Open the bot and press Unblock / Start."
    if "not enough rights" in e or "have no rights" in e or "need administrator" in e:
        return "The bot is in that group/channel but may not post. Make the bot an admin (or allow it to send messages)."
    if "upgraded to a supergroup" in e:
        return "Telegram changed this group's id (it became a supergroup). Press 'Find my chat id' again after sending a message in the group."
    if "401" in e or "unauthorized" in e:
        return "The bot token is wrong or was revoked. Create/copy it again from @BotFather and save it in Setup."
    if "409" in e or "webhook" in e:
        return "This bot has a webhook set, so chats cannot be listed. Use @userinfobot in Telegram to read your id instead."
    return ""


def esc(s) -> str:
    return _html.escape(str(s), quote=False)


def strip_tags(h: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", h))


# ----------------------------------------------------------------------------
# SENDER
# ----------------------------------------------------------------------------
class Telegram:
    def __init__(self, enabled: bool = True, worker: bool = True):
        self.tok = os.getenv("TELEGRAM_TOKEN")
        self.chat = os.getenv("TELEGRAM_CHAT_ID")
        self.configured = bool(self.tok and self.chat)
        self.enabled = enabled and self.configured
        self.last_error: str | None = None
        self.sent = self.failed = 0
        self.log: deque = deque(maxlen=300)          # (time, tag, status, detail, text)
        self.q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        if self.configured and worker:
            threading.Thread(target=self._worker, daemon=True, name="telegram").start()

    # ---- public
    def send(self, html: str, tag: str = ""):
        if self.enabled:
            self.q.put((html, tag))

    def check(self) -> tuple[bool, str]:
        """Is the bot token valid? (no message is sent)"""
        if not self.tok:
            return False, "TELEGRAM_TOKEN not set"
        try:
            r = requests.get(f"https://api.telegram.org/bot{self.tok}/getMe", timeout=8)
            j = r.json()
            return (True, "bot @" + j["result"]["username"]) if j.get("ok") else (False, scrub(j.get("description", f"HTTP {r.status_code}")))
        except Exception as e:
            return False, scrub(e)[:100]

    def own_id_mistake(self) -> bool:
        """True if the saved chat id is just the bot's own number (the part of the token before ':')."""
        return bool(self.tok and self.chat and self.tok.split(":")[0].strip() == str(self.chat).strip())

    def find_chats(self) -> tuple[bool, str, list]:
        """List the chats that have written to this bot (so you never have to look up a chat id by hand)."""
        if not self.tok:
            return False, "TELEGRAM_TOKEN not set", []
        try:
            j = requests.get(f"https://api.telegram.org/bot{self.tok}/getUpdates", params={"limit": 100, "timeout": 0}, timeout=10).json()
        except Exception as e:
            return False, scrub(e)[:120], []
        if not j.get("ok"):
            return False, scrub(j.get("description", "request failed")), []
        seen = {}
        for u in j.get("result", []):
            for k in ("message", "edited_message", "channel_post", "my_chat_member"):
                c = (u.get(k) or {}).get("chat")
                if c and c.get("id") is not None:
                    name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or c.get("username") or "unknown"
                    seen[c["id"]] = dict(id=c["id"], type=c.get("type", "?"), name=name)
        return True, "", list(seen.values())

    def test(self) -> tuple[bool, str]:
        """Send a test message right now and report the exact result."""
        if not self.configured:
            return False, "TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set"
        if self.own_id_mistake():
            return False, "The saved chat id is your bot's own number, not your chat id."
        ok, why = self._post("\u2705 <b>SMT test message</b>\nIf you can read this, alerts will reach you.", "test")
        return ok, why

    # ---- internals
    def _log(self, tag, status, detail, text):
        now = pd.Timestamp.now(tz=IST)
        self.log.appendleft((now, tag, status, detail, strip_tags(text)[:90].replace("\n", " ")))
        try:
            new = not os.path.exists(TG_LOG)
            with open(TG_LOG, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "type", "status", "detail", "text"])
                w.writerow([now.isoformat(), tag, status, detail, strip_tags(text)[:120].replace("\n", " ")])
        except OSError:
            pass

    def _post(self, html: str, tag: str) -> tuple[bool, str]:
        url = f"https://api.telegram.org/bot{self.tok}/sendMessage"
        plain_mode = False
        last = "unknown"
        for attempt in range(6):
            data = {"chat_id": self.chat, "disable_web_page_preview": True}
            if plain_mode:
                data["text"] = strip_tags(html)
            else:
                data.update(text=html, parse_mode="HTML")
            try:
                r = requests.post(url, data=data, timeout=10)
            except requests.RequestException as e:
                last = scrub(e)[:80]
                time.sleep(min(2 ** attempt, 20))
                continue
            if r.status_code == 200:
                with self._lock:
                    self.sent += 1
                    self.last_error = None
                self._log(tag, "sent", "plain-text fallback" if plain_mode else "", html)
                return True, "sent"
            body = scrub(r.text[:120])
            if r.status_code == 429:
                try:
                    time.sleep(float(r.json().get("parameters", {}).get("retry_after", 3)) + 0.5)
                except ValueError:
                    time.sleep(3)
                last = "rate limited"
                continue
            if r.status_code == 400 and "parse" in body.lower() and not plain_mode:
                plain_mode = True                         # bad HTML -> resend as plain text, do NOT drop
                continue
            last = f"HTTP {r.status_code}: {body}"
            if r.status_code in (401, 403, 404):         # wrong token / chat id / bot blocked: retrying will not help
                break
            time.sleep(min(2 ** attempt, 20))
        with self._lock:
            self.failed += 1
            self.last_error = scrub(last)
        self._log(tag, "FAILED", scrub(last), html)
        return False, last

    def _worker(self):
        while True:
            html, tag = self.q.get()
            self._post(html, tag)
            time.sleep(0.15)                              # stay far below Telegram's flood limit


# ----------------------------------------------------------------------------
# MESSAGE TEXTS
# ----------------------------------------------------------------------------
REASON_TEXT = {
    "TP": "Target reached \U0001F3AF",
    "SL": "Stop-loss hit",
    "SL/BE": "Stopped at your entry price (breakeven) - no loss",
    "TRAP EXIT": "Breakout failed - price fell back inside the level, early exit",
    "EOD": "Market closing - end-of-day square-off",
}


def num(x, nd=None) -> str:
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return "-"
    nd = (1 if abs(x) >= 100 else 2) if nd is None else nd
    if abs(x) < 0.5 * 10 ** -nd:
        x = 0.0                                           # never print -0.0
    return f"{x:,.{nd}f}"


def fr(x) -> str:
    """R multiple with sign, e.g. +3.00 / -1.00 / 0.00 (never -0.00)"""
    return "0.00" if abs(x) < 0.005 else f"{x:+.2f}"


def signed(x, nd=None) -> str:
    return "-" if x is None else ("+" if x > 0 else "") + num(x, nd)


def rs(x) -> str:
    return f"{'+' if x > 0 else '-' if x < 0 else ''}\u20B9{abs(x):,.0f}"


def rs2(x) -> str:
    """signed rupee amount with 2 decimals, e.g. +Rs 12.35 / -Rs 3.10"""
    return f"{'+' if x > 0.004 else '-' if x < -0.004 else ''}\u20B9{abs(x):,.2f}"


def pts0(x) -> str:
    """signed whole points; never prints '-0'"""
    r = round(x)
    return f"{r:+d}" if r else "0"


WORD = {"index": "Index", "commodity": "Commodity price", "stock": "Stock price"}


class Notifier:
    """Builds (plain, html) message pairs. `lots` = {symbol: quantity per lot} for the rupee estimate (optional)."""

    def __init__(self, lots: dict | None = None):
        self.lots = lots or {}

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _opt_name(rec) -> str:
        return f"{rec['strike']} {'CE' if rec['side'].startswith('LONG') else 'PE'}"

    @staticmethod
    def _title(rec) -> str:
        return (f"STOCK {rec['label']}" if rec.get("kind") == "stock" else rec["label"])

    def _opt_result(self, rec) -> list[str]:
        """Option profit/loss ESTIMATE (index points x delta). Honest label: real P&L depends on the fill."""
        pts = rec.get("opt_pts")
        if pts is None:
            return []
        out = []
        if rec.get("prem_in"):
            a, b = rec["prem_in"], rec["prem_in"] + pts
            b = max(b, 0.05)
            pct = 100.0 * (b - a) / a
            out.append(f"Option (estimate): \u20B9{a:,.2f} \u2192 \u20B9{b:,.2f} = <b>{rs2(b - a)} per unit ({pct:+.0f}%)</b>")
        else:
            out.append(f"Option (estimate): about <b>{signed(pts, 1)} points per unit</b> (price move x delta {rec.get('delta', 0.5):.2f})")
        lot = self.lots.get(rec["sym"]) or 0
        if lot:
            out.append(f"Per lot ({lot} qty): about <b>{rs(pts * lot)}</b>  <i>(before brokerage and charges)</i>")
        return out

    # ---------------------------------------------------------------- 1. NEW TRADE
    def entry(self, rec: dict, now: pd.Timestamp, px_now: float | None, delay_s: float) -> tuple[str, str]:
        long = rec["side"].startswith("LONG")
        lab, opt = esc(self._title(rec)), self._opt_name(rec)
        nm = esc(rec["label"])
        bar = pd.Timedelta(minutes=rec.get("bar_min", 5))
        ct = pd.Timestamp(rec["entry_time"]) + bar
        icon, act = ("\U0001F7E2", "BUY CALL (CE)") if long else ("\U0001F534", "BUY PUT (PE)")
        late = delay_s > 90
        rr = abs(rec["tp"] - rec["entry"]) / rec["risk"] if rec["risk"] else 0
        exp = f"  <i>expiry {esc(rec['expiry'])}</i>" if rec.get("expiry") and rec["expiry"] != "-" else ""
        why = (f"Trap reversal: price swept {num(rec['level'])} and came back" if rec["type"] == "SWEEP" and rec.get("level")
               else f"Breakout {'above' if long else 'below'} {num(rec['level'])}" if rec.get("level")
               else rec["type"].title())
        lines = []
        if late:
            lines.append(f"\u23F0 <b>LATE ALERT</b> - signal is {delay_s / 60:.0f} min old. Take it only if price is still near the entry.")
        lines += [f"{icon} <b>NEW TRADE: {act}</b>", f"<b>{lab} {opt}</b>{exp}",
                  f"Why: {esc(why)} ({rec.get('bar_min', 5)}m candle closed {ct:%H:%M})", ""]
        if rec.get("prem_in"):
            lines += [f"\u27A1\uFE0F <b>BUY</b> {nm} {opt} at about <b>\u20B9{rec['prem_in']:,.2f}</b>",
                      f"\U0001F6D1 <b>Stop-loss</b> \u20B9{rec['opt_sl']:,.2f}  (sell if the option falls to this)",
                      f"\U0001F3AF <b>Target</b> \u20B9{rec['opt_tp']:,.2f}  (sell if it reaches this)"]
        else:
            lines += [f"\u27A1\uFE0F <b>BUY</b> {nm} {opt} - check the live price in your broker app",
                      f"\U0001F6D1 Stop-loss: about {num(rec['delta'] * rec['risk'], 0)} points below your buy price",
                      f"\U0001F3AF Target: about {num(rec['delta'] * rec['risk'] * rr, 0)} points above your buy price"]
        lines += ["", f"{WORD.get(rec.get('kind'), 'Price')} levels: entry {num(rec['entry'])} | stop {num(rec['sl0'])} | target {num(rec['tp'])}",
                  f"Risk {num(rec['risk'], 0)} pts, reward {rr:.0f}x the risk"]
        ex = rec.get("extra") or {}
        if ex.get("tag"):
            lines.append(f"Past record (last ~25 days): {ex.get('n', 0)} trades, {ex.get('win', 0):.0f}% wins - rated {esc(ex['tag'])}")
        lim = rec["entry"] + (0.3 * rec["atr"] if long else -0.3 * rec["atr"])
        lines.append(f"\u26A0\uFE0F Do NOT buy if the price is already {'above' if long else 'below'} {num(lim)} (too late, do not chase).")
        if px_now:
            mv = (px_now - rec["entry"]) * (1 if long else -1)
            lines.append(f"Price now: {num(px_now)} ({pts0(mv)} pts from entry)")
        lines.append(f"\u23F1 {now:%H:%M:%S} IST, {delay_s:.0f}s after candle close")
        plain = f"{self._title(rec)} {pd.Timestamp(rec['entry_time']):%H:%M} ENTRY BUY {opt} [{rec['type']}] entry {rec['entry']:.2f} SL {rec['sl0']:.2f} TP {rec['tp']:.2f}"
        return plain, "\n".join(lines)

    # ---------------------------------------------------------------- 2. LIVE: breakeven / SL / TP touched
    def breakeven(self, rec: dict, now) -> tuple[str, str]:
        lab = esc(self._title(rec))
        return (f"{self._title(rec)} move SL to entry {rec['entry']:.2f}",
                f"\U0001F6E1 <b>{lab} - PROTECT YOUR TRADE</b>\nThe trade is now in profit by 1x your risk.\n"
                f"<b>Move your stop-loss to your buy price</b> (index level {num(rec['entry'])}).\n"
                f"After this you should not lose money on this trade.\n\u23F1 {now:%H:%M:%S} IST")

    def hit(self, rec: dict, hit: str, p: float, be: bool, now) -> tuple[str, str]:
        lab, long = esc(self._title(rec)), rec["side"].startswith("LONG")
        pts = (p - rec["entry"]) * (1 if long else -1)
        r = pts / rec["risk"] if rec["risk"] else 0
        if hit == "TP":
            icon, head, do = "\U0001F3AF", "TARGET REACHED - BOOK PROFIT NOW", "Sell your option now to lock the profit."
        elif be:
            icon, head, do = "\u26AA", "STOP AT ENTRY PRICE - EXIT NOW", "Sell your option now. You should be about break-even."
        else:
            icon, head, do = "\U0001F6D1", "STOP-LOSS HIT - EXIT NOW", "Sell your option now to limit the loss."
        plain = f"{self._title(rec)} {head} {pts:+.1f} pts"
        return plain, (f"{icon} <b>{lab} - {head}</b>\n{do}\nPrice {num(p)} ({signed(pts, 1)} pts, {fr(r)}R)\n"
                       f"<i>The final result message follows when the candle closes.</i>\n\u23F1 {now:%H:%M:%S} IST")

    # ---------------------------------------------------------------- 3. TRADE CLOSED  (profit / loss)
    def closed(self, rec: dict, st_sym: dict, st_all: dict, now, late_note: str = "") -> tuple[str, str]:
        win, loss = rec["points"] > 0, rec["points"] < 0
        icon, head = ("\u2705", "PROFIT") if win else ("\u274C", "LOSS") if loss else ("\u2796", "BREAK-EVEN")
        lab, opt = esc(self._title(rec)), self._opt_name(rec)
        bar = pd.Timedelta(minutes=rec.get("bar_min", 5))
        t0, t1 = pd.Timestamp(rec["entry_time"]) + bar, pd.Timestamp(rec["exit_time"]) + bar
        mins = max(int((t1 - t0).total_seconds() // 60), 0)
        dur = f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins} min"
        lines = [f"{icon} <b>TRADE CLOSED - {head}</b>", f"<b>{lab} {opt}</b>  ({'BUY CALL' if rec['side'].startswith('LONG') else 'BUY PUT'})",
                 f"How it ended: {esc(REASON_TEXT.get(rec['reason'], rec['reason']))}"]
        if late_note:
            lines.append(f"<i>{esc(late_note)}</i>")
        lines += ["", f"{WORD.get(rec.get('kind'), 'Price')}: {num(rec['entry'])} \u2192 {num(rec['exit'])}  = <b>{signed(rec['points'], 1)} pts</b>",
                  f"Result: <b>{fr(rec['R'])}R</b>  (you risked {num(rec['risk'], 0)} pts)"]
        lines += self._opt_result(rec)
        lines += [f"Time: {t0:%H:%M} \u2192 {t1:%H:%M} ({dur})", "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501"]
        lines.append(f"Today {lab}: {st_sym['n']} closed trade{'s' if st_sym['n'] != 1 else ''}, "
                     f"{st_sym['wins']} win / {st_sym['losses']} loss, net <b>{fr(st_sym['net_r'])}R</b>")
        lines.append(f"All markets today: {st_all['n']} closed, {st_all['wins']} win / {st_all['losses']} loss, net <b>{fr(st_all['net_r'])}R</b>"
                     + (f"  ({st_all['open']} still open)" if st_all["open"] else ""))
        plain = f"{self._title(rec)} CLOSED {rec['reason']} {rec['points']:+.1f} pts ({fr(rec['R'])}R)"
        return plain, "\n".join(lines)

    # ---------------------------------------------------------------- 4. found after a gap (engine was off / feed late)
    def missed(self, recs: list[dict], now) -> tuple[str, str]:
        lines = ["\u23EA <b>CATCH-UP: trades found that you were not alerted about live</b>",
                 "<i>(engine was off or the data feed was late - these are for your record, do NOT enter old trades)</i>", ""]
        for r in sorted(recs, key=lambda x: x["entry_time"]):
            t0 = pd.Timestamp(r["entry_time"])
            when = f"{t0:%H:%M}" if t0.date() == now.date() else f"{t0:%d-%b %H:%M}"
            head = f"\u2022 {esc(self._title(r))} {when} {self._opt_name(r)}"
            if r["status"] == "closed":
                ic = "\u2705" if r["points"] > 0 else "\u274C" if r["points"] < 0 else "\u2796"
                lines.append(f"{head} \u2192 {ic} {esc(REASON_TEXT.get(r['reason'], r['reason']).split(' - ')[0])}, "
                             f"<b>{fr(r['R'])}R</b> ({signed(r['points'], 1)} pts)")
            else:
                lines.append(f"{head} \u2192 still OPEN (entered {(now - t0).total_seconds() / 60:.0f} min ago). "
                             f"You will get the exit message when it closes.")
        plain = "CATCH-UP: " + "; ".join(f"{r['label']} {pd.Timestamp(r['entry_time']):%H:%M}" for r in recs)
        return plain, "\n".join(lines)

    # ---------------------------------------------------------------- 5. daily summary
    def summary(self, title: str, date: str, st: dict) -> tuple[str, str]:
        rs_ = st["trades"]
        lines = [f"\U0001F4CA <b>{esc(title)} - RESULT FOR {pd.Timestamp(date):%d %b %Y}</b>"]
        if not rs_ and not st["open"]:
            lines.append("No trades today (no valid signal).")
        else:
            for r in rs_:
                ic = "\u2705" if r["points"] > 0 else "\u274C" if r["points"] < 0 else "\u2796"
                lines.append(f"{ic} {esc(self._title(r))} {pd.Timestamp(r['entry_time']):%H:%M} {self._opt_name(r)} "
                             f"\u2192 <b>{fr(r['R'])}R</b> ({esc(r['reason'])})")
            if st["open"]:
                lines.append(f"\u23F3 {st['open']} trade(s) still open")
            lines += ["\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501",
                      f"Closed: {st['n']} | Wins {st['wins']} | Losses {st['losses']} | Flat {st['flat']}",
                      f"<b>Net result: {fr(st['net_r'])}R</b>"]
            if st["best"] and st["worst"] and st["n"] > 1:
                lines.append(f"Best: {esc(st['best']['label'])} {fr(st['best']['R'])}R | Worst: {esc(st['worst']['label'])} {fr(st['worst']['R'])}R")
        lines.append("<i>R = multiples of the risk you took per trade (1R = the stop-loss distance).</i>")
        return f"{title} summary {date}: {st['n']} trades {fr(st['net_r'])}R", "\n".join(lines)

    # ---------------------------------------------------------------- 6. misc
    def started(self, names: str, feed: str, interval: str, open_now: str) -> str:
        return ("\u2705 <b>SMT engine is running</b>\n"
                f"Watching: {esc(names)}\nFeed: {esc(feed)} | candle: {esc(interval)}\nMarkets open now: {esc(open_now) or 'none'}\n\n"
                "You will get these messages:\n\U0001F7E2/\U0001F534 NEW TRADE (what to buy, stop-loss, target)\n"
                "\U0001F6E1 PROTECT (move stop-loss to entry)\n\U0001F3AF/\U0001F6D1 EXIT NOW (target or stop touched)\n"
                "\u2705/\u274C TRADE CLOSED (profit or loss)\n\U0001F4CA DAILY RESULT at market close")

    @staticmethod
    def stale(lab: str) -> str:
        return (f"\u26A0\uFE0F <b>{esc(lab)}: data delayed</b>\nThe latest candle has not arrived from the data feed, so a signal may come a little late. "
                "Nothing is lost - it will be sent as soon as the data arrives.")

    @staticmethod
    def heads_up(lab, p, name, lvl, up, interval) -> str:
        return (f"\U0001F440 <b>{esc(lab)} HEADS-UP (not a trade signal)</b>\nPrice {num(p)} just went {'above' if up else 'below'} {esc(name)} {num(lvl, 0)}.\n"
                f"Wait for the {esc(interval)} candle to CLOSE - a trade message comes only if it holds.")
