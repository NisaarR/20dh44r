#!/usr/bin/env python3
"""
HTF Sweep CISD  ->  Backtest + Telegram signal bot  (Python rebuild)

IMPORTANT: this is a REBUILD from the indicator's settings/tooltips, not a
line-by-line port (the Pine logic was not available). Signals will be similar
in spirit, but NOT identical to the TradingView indicator.

Needs only Python 3.9+. No pip installs.

Commands:
    python signals_bot.py chatid                 -> shows your Telegram chat id
    python signals_bot.py test                   -> sends a test message
    python signals_bot.py backtest --bars 20000  -> backtest on Binance data
    python signals_bot.py live                   -> real-time signals to Telegram
"""
import argparse
import csv
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ───────────────────────── SETTINGS ─────────────────────────
# Keep your token PRIVATE. Never share it or post it anywhere.
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "PASTE_YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "PASTE_YOUR_CHAT_ID_HERE")

SYMBOL = "BTCUSDT"
INTERVAL = "5m"          # chart timeframe: 1m 3m 5m 15m 1h 4h
HTF_OVERRIDE = None      # e.g. "4h". None = auto pairing (5m -> 1h, 15m -> 4h ...)

CFG = dict(
    direction="both",            # "both" | "long" | "short"
    pivot_len=3,                 # LTF pivot length (breaker)
    max_wait=36,                 # bars to wait for entry model after a sweep
    pre_bars=30,                 # structure lookback before trigger
    max_ctx_age=120,             # absolute max context life (bars)
    sweep_prev=True,             # sweep of previous HTF high/low
    sweep_any=True,              # sweep of any untaken HTF high/low
    liq_lookback=10,             # HTF candles tracked as liquidity
    # entry model: breaker_close | cisd_open | fvg_close | fvg_ce | fvg_open
    entry_at="breaker_close",
    req_ob=False,                # also require CISD cross
    req_fvg=False,               # also require an FVG
    req_brk=False,               # also require breaker
    req_pivot=True,              # breaker must be confirmed LTF pivot
    stop_buf=0.0,                # extra stop distance (x ATR)
    pend_expiry=60,              # cancel unfilled limit after N bars
    atr_len=14,
    min_risk=0.25,               # x ATR (0 = off)
    max_risk=3.0,                # x ATR (0 = off)
    disp=0.5,                    # displacement body (x ATR, 0 = off)
    min_fvg=0.1,                 # min FVG size (x ATR)
    preset="Balanced",           # Conservative | Balanced | Aggressive | Scalping
    be=True,                     # break-even after TP1
    conservative=True,           # stop counts first when a bar touches stop+target
    cost_r=0.05,                 # fees+slippage per trade in R
)

PRESETS = {
    "Conservative": (1.0, 2.0, 4.0),
    "Balanced": (1.0, 2.0, 3.0),
    "Aggressive": (1.5, 2.5, 4.0),
    "Scalping": (0.8, 1.5, 2.0),
}

INTERVAL_SEC = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
                "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
AUTO_HTF = {"1m": "15m", "3m": "30m", "5m": "1h", "15m": "4h", "1h": "1d", "4h": "1w"}
HOSTS = ["https://api.binance.com", "https://data-api.binance.vision",
         "https://api1.binance.com"]
STATE_FILE = "bot_state.json"
IST = timezone(timedelta(hours=5, minutes=30))


# ───────────────────────── DATA (Binance) ─────────────────────────
def binance_get(path, params):
    last_err = None
    for host in HOSTS:
        url = host + path + "?" + urllib.parse.urlencode(params)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # try next host
            last_err = e
    raise RuntimeError(f"Binance request failed: {last_err}")


def fetch_klines(symbol, interval, total, drop_forming):
    rows_all, end = [], None
    while len(rows_all) < total:
        lim = min(1000, total - len(rows_all))
        p = {"symbol": symbol, "interval": interval, "limit": lim}
        if end:
            p["endTime"] = end
        rows = binance_get("/api/v3/klines", p)
        if not rows:
            break
        rows_all = rows + rows_all
        end = rows[0][0] - 1
        if len(rows) < lim:
            break
    if drop_forming:
        now_ms = int(time.time() * 1000)
        rows_all = [r for r in rows_all if r[6] <= now_ms]
    return rows_all


def load_data(symbol, interval, total, htf):
    cs, hs = INTERVAL_SEC[interval], INTERVAL_SEC[htf]
    ch = fetch_klines(symbol, interval, total, drop_forming=True)
    need_htf = int(total * cs / hs) + CFG["liq_lookback"] + 10
    hh = fetch_klines(symbol, htf, need_htf, drop_forming=False)  # keep forming HTF candle
    return dict(
        t=[r[0] for r in ch], o=[float(r[1]) for r in ch], h=[float(r[2]) for r in ch],
        l=[float(r[3]) for r in ch], c=[float(r[4]) for r in ch],
        ht=[r[0] for r in hh], hh=[float(r[2]) for r in hh], hl=[float(r[3]) for r in hh],
    )


def mirror(D):
    """Flip prices (x -> -x) so the same LONG engine can find SHORT setups."""
    return dict(
        t=D["t"], o=[-x for x in D["o"]], h=[-x for x in D["l"]],
        l=[-x for x in D["h"]], c=[-x for x in D["c"]],
        ht=D["ht"], hh=[-x for x in D["hl"]], hl=[-x for x in D["hh"]],
    )


# ───────────────────────── INDICATOR MATH ─────────────────────────
def calc_atr(h, l, c, n):
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
                          for i in range(1, len(h))]
    atr = [0.0] * len(h)
    for i in range(len(h)):
        if i < n:
            atr[i] = sum(tr[:i + 1]) / (i + 1)
        else:
            atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
    return atr


def pivot_highs(h, pl):
    n = len(h)
    res = [False] * n
    for q in range(pl, n - pl):
        v = h[q]
        if all(v > h[q - k] for k in range(1, pl + 1)) and all(v > h[q + k] for k in range(1, pl + 1)):
            res[q] = True
    return res


# ───────────────────────── SETUP ENGINE (LONG only) ─────────────────────────
def engine_long(D, cfg):
    """Finds LONG setups: HTF low swept -> CISD / breaker / FVG -> limit entry.
    SHORT setups are found by running this on mirror(D)."""
    t, o, h, l, c = D["t"], D["o"], D["h"], D["l"], D["c"]
    ht, hl = D["ht"], D["hl"]
    n = len(t)
    atr = calc_atr(h, l, c, cfg["atr_len"])
    pl = cfg["pivot_len"]
    pivH = pivot_highs(h, pl)
    tpm = PRESETS[cfg["preset"]]
    em = cfg["entry_at"]
    pre = cfg["pre_bars"]

    setups, ctx = [], None
    j, prev_j, cur_min = -1, -2, math.inf

    for i in range(n):
        while j + 1 < len(ht) and ht[j + 1] <= t[i]:
            j += 1
        if j != prev_j:
            cur_min, prev_j = math.inf, j
        if j < 1 or i < cfg["atr_len"]:
            cur_min = min(cur_min, l[i])
            continue

        # 1) HTF trigger: a previous HTF low that was still untaken gets swept
        if cfg["sweep_any"]:
            ks = range(max(0, j - cfg["liq_lookback"]), j)
        elif cfg["sweep_prev"]:
            ks = [j - 1]
        else:
            ks = []
        swept = False
        for k in ks:
            lvl = hl[k]
            m_after = cur_min
            if k + 1 < j:
                m_after = min(m_after, min(hl[k + 1:j]))
            if lvl <= m_after and l[i] < lvl:
                swept = True
                break
        cur_min = min(cur_min, l[i])

        # 2) context life
        if ctx and (i - ctx["last"] > cfg["max_wait"] or i - ctx["start"] > cfg["max_ctx_age"]):
            ctx = None
        if swept:
            if ctx is None:
                ctx = dict(start=i, last=i, cross=None, brk=None, fvg=None)
            else:
                ctx["last"] = i
        if ctx is None:
            continue

        st = ctx["start"]
        lo = max(0, st - pre)
        e = min(range(st, i + 1), key=lambda x: l[x])      # sweep-low bar

        # CISD: open of the down-closing run that delivered the sweep low
        s = e
        while s >= lo and c[s] >= o[s]:
            s -= 1
        cisd, rs = None, None
        if s >= lo:
            rs = s
            while rs - 1 >= lo and c[rs - 1] < o[rs - 1]:
                rs -= 1
            cisd = o[rs]

        bull = c[i] > o[i]
        disp_ok = (c[i] - o[i]) >= cfg["disp"] * atr[i]
        ev_cross = ev_brk = ev_fvg = False

        if ctx["cross"] is None and cisd is not None and bull and disp_ok and i > s and c[i] > cisd:
            ctx["cross"], ev_cross = cisd, True

        if ctx["brk"] is None and bull and disp_ok:
            q = None
            if cfg["req_pivot"]:
                for x in range(min(e - 1, i - 1 - pl), lo - 1, -1):
                    if pivH[x]:
                        q = x
                        break
            elif rs is not None and rs - 1 >= 0:
                q = rs - 1
            if q is not None and c[i] > h[q]:
                ctx["brk"], ev_brk = dict(q=q, H=h[q], C=c[q]), True

        if i - 2 >= e and l[i] > h[i - 2] and (l[i] - h[i - 2]) >= cfg["min_fvg"] * atr[i]:
            ctx["fvg"], ev_fvg = dict(top=l[i], bot=h[i - 2]), True

        # 3) are all required arrays present, and did the entry array just form?
        need_brk = em.startswith("breaker") or cfg["req_brk"]
        need_fvg = em.startswith("fvg") or cfg["req_fvg"]
        need_x = em == "cisd_open" or cfg["req_ob"]
        if need_brk and not ctx["brk"]:
            continue
        if need_fvg and not ctx["fvg"]:
            continue
        if need_x and not ctx["cross"]:
            continue
        trigger = {"breaker_close": ev_brk, "cisd_open": ev_cross}.get(em, ev_fvg)
        if not trigger:
            continue

        if em == "breaker_close":
            entry = ctx["brk"]["C"]
        elif em == "cisd_open":
            entry = ctx["cross"]
        elif em == "fvg_close":
            entry = ctx["fvg"]["top"]
        elif em == "fvg_ce":
            entry = (ctx["fvg"]["top"] + ctx["fvg"]["bot"]) / 2
        else:  # fvg_open
            entry = ctx["fvg"]["bot"]

        stop = min(l[st:i + 1]) - cfg["stop_buf"] * atr[i]
        risk = entry - stop
        if risk <= 0:
            continue
        if cfg["min_risk"] > 0 and risk < cfg["min_risk"] * atr[i]:
            continue
        if cfg["max_risk"] > 0 and risk > cfg["max_risk"] * atr[i]:
            continue

        setups.append(dict(i=i, t=t[i], entry=entry, stop=stop, risk=risk, atr=atr[i],
                           tp1=entry + tpm[0] * risk, tp2=entry + tpm[1] * risk,
                           tp3=entry + tpm[2] * risk))
        ctx = None
    return setups


# ───────────────────────── TRADE SIMULATION ─────────────────────────
def simulate(s, D, cfg):
    """Walk forward from the signal bar (long-space). Returns outcome in R."""
    h, l, c, n = D["h"], D["l"], D["c"], len(D["t"])
    entry, stop = s["entry"], s["stop"]
    tp1, tp3 = s["tp1"], s["tp3"]
    m3 = PRESETS[cfg["preset"]][2]
    cons = cfg["conservative"]
    cost = cfg["cost_r"]

    kf = None
    for k in range(s["i"] + 1, min(n, s["i"] + 1 + cfg["pend_expiry"])):
        if h[k] >= tp1 and l[k] > entry:
            return dict(status="cancelled", tp1=False, R=0.0)
        if l[k] <= entry:
            kf = k
            break
    if kf is None:
        return dict(status="unfilled", tp1=False, R=0.0)

    if (cons and l[kf] <= stop) or ((not cons) and c[kf] < stop):
        return dict(status="stop", tp1=False, R=-1.0 - cost)

    cur_stop, tp1_hit = stop, False
    for k in range(kf + 1, n):
        sb = cur_stop
        if cons and l[k] <= sb:
            return _stop_result(tp1_hit, cost)
        if not tp1_hit and h[k] >= tp1:
            tp1_hit = True
            if cfg["be"]:
                cur_stop = entry
        if h[k] >= tp3:
            return dict(status="tp3", tp1=True, R=m3 - cost)
        if (not cons) and l[k] <= sb and c[k] < sb:
            return _stop_result(tp1_hit, cost)
    return dict(status="open", tp1=tp1_hit, R=0.0)


def _stop_result(tp1_hit, cost):
    if tp1_hit:
        return dict(status="be", tp1=True, R=-cost)  # stopped at break-even
    return dict(status="stop", tp1=False, R=-1.0 - cost)


# ───────────────────────── DETECT (both directions) ─────────────────────────
def detect(D, cfg=CFG, with_results=False):
    found = []
    spaces = {}
    if cfg["direction"] in ("both", "long"):
        spaces["LONG"] = D
    if cfg["direction"] in ("both", "short"):
        spaces["SHORT"] = mirror(D)
    for name, space in spaces.items():
        for s in engine_long(space, cfg):
            s["dir"] = name
            s["_space"] = space
            found.append(s)

    # long & short on the same bar -> skip both
    count = {}
    for s in found:
        count[s["t"]] = count.get(s["t"], 0) + 1
    found = [s for s in found if count[s["t"]] == 1]

    for s in found:
        if with_results:
            s["res"] = simulate(s, s.pop("_space"), cfg)
        else:
            s.pop("_space")
        if s["dir"] == "SHORT":  # convert back to real prices
            for key in ("entry", "stop", "tp1", "tp2", "tp3"):
                s[key] = -s[key]
    return sorted(found, key=lambda x: x["t"])


# ───────────────────────── BACKTEST ─────────────────────────
def fmt_time(ms):
    return datetime.fromtimestamp(ms / 1000, tz=IST).strftime("%Y-%m-%d %H:%M")


def run_backtest(bars):
    htf = HTF_OVERRIDE or AUTO_HTF.get(INTERVAL)
    if not htf:
        sys.exit("No auto HTF for this interval; set HTF_OVERRIDE.")
    print(f"Downloading {bars} x {INTERVAL} candles of {SYMBOL} (HTF {htf}) ...")
    D = load_data(SYMBOL, INTERVAL, bars, htf)
    print(f"Got {len(D['t'])} candles: {fmt_time(D['t'][0])} -> {fmt_time(D['t'][-1])} IST")
    sigs = detect(D, CFG, with_results=True)
    print_stats(sigs)
    with open("trades.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_ist", "dir", "entry", "stop", "tp1", "tp2", "tp3", "status", "R"])
        for s in sigs:
            w.writerow([fmt_time(s["t"]), s["dir"], round(s["entry"], 2), round(s["stop"], 2),
                        round(s["tp1"], 2), round(s["tp2"], 2), round(s["tp3"], 2),
                        s["res"]["status"], round(s["res"]["R"], 3)])
    print("Trade list saved to trades.csv")


def print_stats(sigs):
    closed = [s for s in sigs if s["res"]["status"] in ("tp3", "stop", "be")]
    filled = closed + [s for s in sigs if s["res"]["status"] == "open"]
    print("\n========== BACKTEST RESULT ==========")
    print(f"Signals: {len(sigs)} | filled: {len(filled)} | "
          f"cancelled: {sum(s['res']['status'] == 'cancelled' for s in sigs)} | "
          f"unfilled: {sum(s['res']['status'] == 'unfilled' for s in sigs)}")
    if not closed:
        print("No closed trades. Try more bars (--bars).")
        return
    for label, subset in (("ALL", closed),
                          ("LONG", [s for s in closed if s["dir"] == "LONG"]),
                          ("SHORT", [s for s in closed if s["dir"] == "SHORT"])):
        if not subset:
            continue
        rs = [s["res"]["R"] for s in subset]
        wins = sum(s["res"]["tp1"] for s in subset)
        gp = sum(r for r in rs if r > 0)
        gl = -sum(r for r in rs if r < 0)
        pf = gp / gl if gl > 0 else float("inf")
        print(f"[{label}] trades {len(subset)} | win rate (TP1 touched) {wins / len(subset) * 100:.1f}% | "
              f"TP3 {sum(s['res']['status'] == 'tp3' for s in subset)} | "
              f"BE {sum(s['res']['status'] == 'be' for s in subset)} | "
              f"stops {sum(s['res']['status'] == 'stop' for s in subset)} | "
              f"Net R {sum(rs):.2f} | Avg R {sum(rs) / len(rs):.3f} | PF {pf:.2f}")
    print("R is for the full position: stop = -1R, break-even = 0R, TP3 = full target.")
    print("=====================================\n")


# ───────────────────────── TELEGRAM ─────────────────────────
def tg_api(method, params=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
        return json.loads(r.read().decode())


def tg_send(text):
    tg_api("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": text})


def signal_text(s, htf):
    arrow = "🟢 LONG" if s["dir"] == "LONG" else "🔴 SHORT"
    closed_at = fmt_time(s["t"] + INTERVAL_SEC[INTERVAL] * 1000)
    return (f"{arrow}  {SYMBOL}  ({INTERVAL}, HTF {htf})\n"
            f"Limit entry: {s['entry']:.2f}\n"
            f"Stop loss:   {s['stop']:.2f}\n"
            f"TP1: {s['tp1']:.2f}\nTP2: {s['tp2']:.2f}\nTP3: {s['tp3']:.2f}\n"
            f"Risk: {s['risk']:.2f} ({s['risk'] / s['atr']:.2f} x ATR)\n"
            f"Cancel if unfilled after {CFG['pend_expiry']} bars or if TP1 is hit first.\n"
            f"Move SL to entry after TP1.\n"
            f"Signal candle closed: {closed_at} IST\n"
            f"Not financial advice. Use your own risk management.")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f)


def run_live():
    htf = HTF_OVERRIDE or AUTO_HTF.get(INTERVAL)
    if not htf:
        sys.exit("No auto HTF for this interval; set HTF_OVERRIDE.")
    state = load_state()
    sec = INTERVAL_SEC[INTERVAL]
    print(f"Live: {SYMBOL} {INTERVAL} (HTF {htf}). Press Ctrl+C to stop.")
    while True:
        try:
            D = load_data(SYMBOL, INTERVAL, 1000, htf)
            last_t = D["t"][-1]
            sigs = detect(D, CFG, with_results=False)
            if "last_t" not in state:
                state["last_t"] = last_t
                save_state(state)
                tg_send(f"✅ Bot started: {SYMBOL} {INTERVAL} (HTF {htf}). Waiting for setups.")
            for s in [x for x in sigs if x["t"] > state["last_t"]]:
                tg_send(signal_text(s, htf))
                print(f"{fmt_time(s['t'])} {s['dir']} signal sent")
            state["last_t"] = last_t
            save_state(state)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print("Error:", e, "- retrying in 30s")
            time.sleep(30)
            continue
        now = time.time()
        time.sleep(max(5, (math.floor(now / sec) + 1) * sec + 3 - now))


# ───────────────────────── MAIN ─────────────────────────
def main():
    global SYMBOL, INTERVAL
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["chatid", "test", "backtest", "live"])
    ap.add_argument("--bars", type=int, default=20000)
    ap.add_argument("--symbol", default=SYMBOL)
    ap.add_argument("--interval", default=INTERVAL)
    a = ap.parse_args()
    SYMBOL, INTERVAL = a.symbol.upper(), a.interval

    if a.cmd == "chatid":
        res = tg_api("getUpdates")
        ids = {u["message"]["chat"]["id"] for u in res.get("result", []) if "message" in u}
        print("Your chat id(s):", ids or "none yet - send /start to your bot first, then run again")
    elif a.cmd == "test":
        tg_send("✅ Test message from your signals bot")
        print("Sent.")
    elif a.cmd == "backtest":
        run_backtest(a.bars)
    elif a.cmd == "live":
        run_live()


if __name__ == "__main__":
    main()