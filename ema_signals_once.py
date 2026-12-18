"""
21/55 EMA pullback signals -> Telegram (single run, built for GitHub Actions)
BTC, ETH, Gold (PAXG) | 5m + 15m | RR 1:3 | alerts only, no trading
"""
import json
import os
import time
from pathlib import Path

import pandas as pd
import requests

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# GitHub servers are in the US, where Binance Futures is blocked.
# data-api.binance.vision is Binance's public market-data mirror (spot) and works there.
# PAXGUSDT = tokenized gold (1 token = 1 oz), tracks spot gold closely.
SYMBOLS = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "PAXGUSDT": "GOLD"}
TIMEFRAMES = ["5m", "15m"]
BASE = "https://data-api.binance.vision"

FAST, SLOW = 21, 55
RSI_LEN, ATR_LEN = 14, 14
USE_RSI = True
SWING_LEN = 10
ATR_BUF = 0.5
SMOOTH_LEN = 8
MIN_SLOPE = 0.05
RR = 3.0

CHECK_LAST_N = 3          # look at the last N closed candles each run
MAX_AGE_MIN = 20          # ignore signals from candles that closed longer ago than this
STATE_FILE = Path("state.json")


def get_candles(symbol, tf, limit=300):
    r = requests.get(f"{BASE}/api/v3/klines",
                     params={"symbol": symbol, "interval": tf, "limit": limit},
                     timeout=20)
    r.raise_for_status()
    cols = ["open_time", "open", "high", "low", "close", "volume",
            "close_time", "qv", "n", "tbv", "tqv", "ig"]
    df = pd.DataFrame(r.json(), columns=cols)
    for c in ["open", "high", "low", "close"]:
        df[c] = df[c].astype(float)
    now_ms = int(time.time() * 1000)
    df = df[df["close_time"] < now_ms]          # keep closed candles only
    return df.reset_index(drop=True)


def add_indicators(df):
    df["emaF"] = df["close"].ewm(span=FAST, adjust=False).mean()
    df["emaS"] = df["close"].ewm(span=SLOW, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / RSI_LEN, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / RSI_LEN, adjust=False).mean()
    df["rsi"] = 100 - 100 / (1 + gain / loss)

    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - pc).abs(),
                    (df["low"] - pc).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / ATR_LEN, adjust=False).mean()
    return df


def check_signal(df, i):
    if i < SLOW + SMOOTH_LEN + SWING_LEN:
        return None
    row = df.iloc[i]
    ef, es = df["emaF"], df["emaS"]

    fast_d = ef.diff().iloc[i - SMOOTH_LEN + 1: i + 1]
    slow_d = es.diff().iloc[i - SMOOTH_LEN + 1: i + 1]
    slope = (ef.iloc[i] - ef.iloc[i - SMOOTH_LEN]) / SMOOTH_LEN / row["atr"]
    smooth_up = (fast_d > 0).all() and (slow_d > 0).all() and slope > MIN_SLOPE
    smooth_dn = (fast_d < 0).all() and (slow_d < 0).all() and slope < -MIN_SLOPE

    up = row.emaF > row.emaS and row.close > row.emaS and smooth_up
    dn = row.emaF < row.emaS and row.close < row.emaS and smooth_dn

    long_sig = (up and row.low <= row.emaF and row.close > row.emaF
                and row.close > row.open and (not USE_RSI or 45 < row.rsi < 70))
    short_sig = (dn and row.high >= row.emaF and row.close < row.emaF
                 and row.close < row.open and (not USE_RSI or 30 < row.rsi < 55))

    window = df.iloc[i - SWING_LEN + 1: i + 1]
    entry = row.close
    if long_sig:
        sl = window["low"].min() - row.atr * ATR_BUF
        risk = entry - sl
        if risk > 0:
            return {"side": "LONG", "entry": entry, "sl": sl,
                    "tp": entry + RR * risk, "time": int(row.open_time),
                    "close_time": int(row.close_time)}
    if short_sig:
        sl = window["high"].max() + row.atr * ATR_BUF
        risk = sl - entry
        if risk > 0:
            return {"side": "SHORT", "entry": entry, "sl": sl,
                    "tp": entry - RR * risk, "time": int(row.open_time),
                    "close_time": int(row.close_time)}
    return None


def fmt(x):
    return f"{x:,.2f}" if x >= 100 else f"{x:.4f}"


def send_telegram(text):
    r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=20)
    if not r.ok:
        print("Telegram error:", r.text)
    return r.ok


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    now_ms = int(time.time() * 1000)

    for symbol, name in SYMBOLS.items():
        for tf in TIMEFRAMES:
            key = f"{symbol}_{tf}"
            sent = state.get(key, [])
            try:
                df = add_indicators(get_candles(symbol, tf))
                for i in range(len(df) - CHECK_LAST_N, len(df)):
                    sig = check_signal(df, i)
                    if not sig or sig["time"] in sent:
                        continue
                    if now_ms - sig["close_time"] > MAX_AGE_MIN * 60_000:
                        continue
                    icon = "🟢" if sig["side"] == "LONG" else "🔴"
                    risk_pct = abs(sig["entry"] - sig["sl"]) / sig["entry"] * 100
                    ok = send_telegram(
                        f"{icon} {sig['side']} {name} ({tf})\n"
                        f"Entry: {fmt(sig['entry'])}\n"
                        f"SL: {fmt(sig['sl'])}  (risk {risk_pct:.2f}%)\n"
                        f"TP: {fmt(sig['tp'])}  (RR 1:{RR:.0f})\n"
                        f"Strategy: 21/55 EMA pullback"
                    )
                    if ok:
                        sent.append(sig["time"])
                        print("Sent:", name, tf, sig["side"])
            except Exception as e:
                print(f"Error {name} {tf}: {e}")
            state[key] = sent[-50:]

    STATE_FILE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
