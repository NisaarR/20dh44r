#!/usr/bin/env python3
"""
One-shot runner for GitHub Actions.

Each run: for every symbol x timeframe, download candles, detect setups, and send
Telegram alerts for any setup newer than the last one already alerted. Because it
remembers progress in state.json, setups that formed while nothing was running
(GitHub delays, outages) are still sent on the next run, marked as LATE.

Uses signals_bot.py unchanged. Needs only Python 3.9+, no pip installs.
Secrets come from environment variables TELEGRAM_TOKEN and TELEGRAM_CHAT_ID.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

import signals_bot as sb

# ───────────── SETTINGS ─────────────
SYMBOLS = ["BTCUSDT", "ETHUSDT", "PAXGUSDT"]   # PAXGUSDT = gold-backed token (gold proxy)
INTERVALS = ["1m", "3m", "5m", "15m"]
STATE_FILE = "state.json"
SIGNALS_FILE = "signals.json"   # log for your website
KEEP_SIGNALS = 300
LATE_AFTER_BARS = 2             # mark alert LATE if older than this many bars
# ────────────────────────────────────


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1)


def main():
    if "PASTE_YOUR" in sb.TELEGRAM_TOKEN or "PASTE_YOUR" in sb.TELEGRAM_CHAT_ID:
        sys.exit("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID secrets are not set.")

    state = load_json(STATE_FILE, {})
    log = load_json(SIGNALS_FILE, [])
    changed = False
    ok = fail = 0

    if not state.get("started"):
        try:
            sb.tg_send("✅ Bot started on GitHub Actions: "
                       f"{', '.join(SYMBOLS)} | {', '.join(INTERVALS)}")
            state["started"] = True
            changed = True
        except Exception as e:
            sys.exit(f"Telegram test failed (check token / chat id / press Start on bot): {e}")

    for sym in SYMBOLS:
        for iv in INTERVALS:
            key = f"{sym}|{iv}"
            htf = sb.AUTO_HTF[iv]
            try:
                sb.SYMBOL, sb.INTERVAL = sym, iv   # signal_text() reads these
                D = sb.load_data(sym, iv, 1000, htf)
                if not D["t"]:
                    raise RuntimeError("no candles returned")
                if key not in state:               # first time: start from now
                    state[key] = D["t"][-1]
                    changed = True
                    ok += 1
                    continue
                sec = sb.INTERVAL_SEC[iv]
                for s in sb.detect(D, sb.CFG, with_results=False):
                    if s["t"] <= state[key]:
                        continue
                    age_min = (time.time() * 1000 - (s["t"] + sec * 1000)) / 60000
                    text = sb.signal_text(s, htf)
                    if age_min > LATE_AFTER_BARS * sec / 60:
                        text = (f"⏱ LATE ALERT ({age_min:.0f} min old). "
                                f"Check price before entering.\n") + text
                    sb.tg_send(text)
                    state[key] = s["t"]            # advance only after a successful send
                    changed = True
                    log.append(dict(time_ist=sb.fmt_time(s["t"]), symbol=sym, interval=iv,
                                    dir=s["dir"], entry=round(s["entry"], 2),
                                    stop=round(s["stop"], 2), tp1=round(s["tp1"], 2),
                                    tp2=round(s["tp2"], 2), tp3=round(s["tp3"], 2)))
                    print(f"{key} {s['dir']} signal sent ({sb.fmt_time(s['t'])} IST)")
                ok += 1
            except Exception as e:
                fail += 1
                print(f"{key}: error: {e}")

    # one tiny commit per day keeps the repo "active" so GitHub doesn't pause the schedule
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("heartbeat") != today:
        state["heartbeat"] = today
        changed = True

    if changed:
        save_json(STATE_FILE, state)
        save_json(SIGNALS_FILE, log[-KEEP_SIGNALS:])
    print(f"Done: {ok} ok, {fail} failed")
    if ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
