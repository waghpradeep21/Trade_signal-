"""
smt_settings.py -- one place for setup: .env file (tokens) + saved dashboard settings.

Why: `set TOKEN=...` in Windows only lasts for that one terminal window, so people lose their tokens and get
"no alerts". Put the 3 values in a file called  .env  next to dashboard.py and they are loaded every time.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
SETTINGS_FILE = BASE_DIR / "smt_settings.json"
KEYS = ("UPSTOX_ANALYTICS_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "DASHBOARD_PASSWORD")

DEFAULTS = dict(
    feed="upstox", interval="5m",
    indices=["nifty", "banknifty", "sensex"],
    commodities=["crudeoil", "naturalgas", "gold", "silver", "copper"],
    refresh_s=3,
    telegram=True, heads_up=False, avoid_expiry=False, daily_summary=True,
    scan_on=True, stock_alert="ALL",            # OFF | HIGH | HIGH+MEDIUM | ALL
    scan_speed="balanced",                      # balanced = all stocks every 2nd candle | fast = every candle
    custom_stocks="",
    stocks=[],                                  # intraday stock watchlist shown on the dashboard
    exit_plan="hold",                           # hold = exit at Target 2 | t1 = exit at Target 1 | split = half at Target 1
    t1_r=2.0, rr=3.0, t1_frac=0.5,              # Target 1 / Target 2 in R, share booked at Target 1 ('split')
    lots={},                                    # {"nifty": 65, ...}  0/blank = Rs value not shown
    manual_walls={},
)


def load_env(path: Path = ENV_FILE) -> int:
    """Read KEY=VALUE lines from .env into os.environ (the file wins). Returns how many keys were set."""
    n = 0
    try:
        if path.exists():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v:
                    os.environ[k] = v
                    n += 1
    except OSError:
        pass
    return n


def save_env(values: dict) -> None:
    """Update only the given keys in .env (other lines are kept)."""
    lines, seen = [], set()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
            k = line.split("=", 1)[0].strip()
            if k in values and values[k]:
                lines.append(f"{k}={values[k]}")
                seen.add(k)
            else:
                lines.append(line)
    for k, v in values.items():
        if v and k not in seen:
            lines.append(f"{k}={v}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for k, v in values.items():
        if v:
            os.environ[k] = v


def clear_env(keys=KEYS) -> None:
    """Delete the saved keys from the .env file and from this running program."""
    try:
        if ENV_FILE.exists():
            keep = [ln for ln in ENV_FILE.read_text(encoding="utf-8-sig").splitlines() if ln.split("=", 1)[0].strip() not in keys]
            ENV_FILE.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    except OSError:
        pass
    for k in keys:
        os.environ.pop(k, None)


def load_settings() -> dict:
    s = json.loads(json.dumps(DEFAULTS))
    try:
        if SETTINGS_FILE.exists():
            s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s: dict) -> None:
    try:
        SETTINGS_FILE.write_text(json.dumps(s, indent=1), encoding="utf-8")
    except OSError:
        pass
