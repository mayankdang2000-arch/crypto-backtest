import json, math, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

ENDPOINTS = [
    "https://api.binance.com",
    "https://data-api.binance.vision",
    "https://api.binance.us",
]
SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "ZECUSDT", "HYPEUSDT", "TRXUSDT", "BNBUSDT", "WBTCUSDT", "PAXGUSDT", "ADAUSDT", "SUIUSDT", "AVAXUSDT", "NEARUSDT", "UNIUSDT", "DOGEUSDT", "LTCUSDT", "PEPEUSDT", "LINKUSDT", "DOTUSDT", "BCHUSDT", "HBARUSDT", "XLMUSDT", "AAVEUSDT", "ICPUSDT", "SHIBUSDT", "INJUSDT", "NEXOUSDT", "WLDUSDT", "FETUSDT", "FILUSDT", "STXUSDT"]

FAST, SLOW = 5, 200
ATR_LEN = 14
TP_ATR = 2             # take profit distance from the fill price
SL_ATR = 2             # stop loss distance from the fill price
FEE = 0.001            # 0.1% per side, used only for the break-even column
WARMUP = 400           # daily candles used only to prepare the 200 EMA
DAY_MS = 24 * 3600 * 1000

amb = {"both": 0, "unresolved": 0}


def get_json(path):
    for base in list(ENDPOINTS):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(base + path, timeout=20) as r:
                    data = json.load(r)
                ENDPOINTS.remove(base)
                ENDPOINTS.insert(0, base)      # remember the endpoint that works
                return data
            except urllib.error.HTTPError as e:
                if e.code in (429, 418, 503):
                    time.sleep(5 * (attempt + 1))
                    continue
                break                           # 451, 400...: try the next endpoint
            except Exception:
                time.sleep(2)
    return None


def fetch_all(sym, now_ms):
    out, start = [], 0
    while True:
        batch = get_json(f"/api/v3/klines?symbol={sym}&interval=1d&limit=1000&startTime={start}")
        if batch is None:
            return None
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 1000:
            break
        start = batch[-1][0] + DAY_MS
        time.sleep(0.1)
    return [c for c in out if c[6] < now_ms]    # closed candles only


def ema(vals, n):
    a = 2 / (n + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(a * v + (1 - a) * out[-1])
    return out


def atr_rma(h, l, c, length):
    n = len(c)
    tr = [h[0] - l[0]]
    for i in range(1, n):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    out = [None] * n
    a = sum(tr[:length]) / length
    out[length - 1] = a
    for i in range(length, n):
        a = (a * (length - 1) + tr[i]) / length
        out[i] = a
    return out


def cross_up(a, b, i):
    return a[i - 1] <= b[i - 1] and a[i] > b[i]


def cross_down(a, b, i):
    return a[i - 1] >= b[i - 1] and a[i] < b[i]


def first_hit_intraday(sym, day_start, d, target, stop):
    """One daily candle touched both levels: use the hourly candles of that day to see which came first."""
    raw = get_json(f"/api/v3/klines?symbol={sym}&interval=1h&limit=24&startTime={day_start}")
    if not raw:
        return None
    for k in raw:
        hh, hl = float(k[2]), float(k[3])
        worst = hl if d == 1 else hh
        best = hh if d == 1 else hl
        stop_hit = d * (worst - stop) <= 0
        tp_hit = d * (best - target) >= 0
        if stop_hit and tp_hit:
            return None                      # even one hour touched both: unclear
        if stop_hit:
            return "loss"
        if tp_hit:
            return "win"
    return None


def backtest(sym, t, o, h, l, c):
    n = len(c)
    e_fast, e_slow = ema(c, FAST), ema(c, SLOW)
    atr = atr_rma(h, l, c, ATR_LEN)
    trades = []                              # (side, outcome, break-even accuracy)
    i = WARMUP
    while i < n - 1:
        side = None
        if cross_up(e_fast, e_slow, i):
            side = "long"
        elif cross_down(e_fast, e_slow, i):
            side = "short"
        if side is None:
            i += 1
            continue
        d = 1 if side == "long" else -1
        entry = o[i + 1]                     # fill price: next day's open
        a = atr[i]                           # ATR of the signal candle, fixed for the trade
        stop = entry - d * SL_ATR * a
        target = entry + d * TP_ATR * a
        outcome, resume = None, n
        j = i + 1
        while j < n:
            worst = l[j] if d == 1 else h[j]
            best = h[j] if d == 1 else l[j]
            stop_hit = d * (worst - stop) <= 0
            tp_hit = d * (best - target) >= 0
            if stop_hit and tp_hit:
                amb["both"] += 1
                outcome = first_hit_intraday(sym, t[j], d, target, stop)
                if outcome is None:
                    amb["unresolved"] += 1
                    outcome = "loss"         # cautious choice when the order cannot be told
                resume = j
                break
            if stop_hit:
                outcome, resume = "loss", j
                break
            if tp_hit:
                outcome, resume = "win", j
                break
            if j + 1 < n:                    # opposite crossover at the close of day j
                opp = cross_down(e_fast, e_slow, j) if d == 1 else cross_up(e_fast, e_slow, j)
                if opp:
                    outcome, resume = "reversal", j
                    break
            j += 1
        if outcome is None:
            outcome = "open"                 # data ended before anything happened
        p_be = 0.5 + FEE * entry / (TP_ATR * a)
        trades.append((side, outcome, p_be))
        i = resume                           # after a reversal, that same cross starts the next trade
    return trades


def summarize(trades):
    w = sum(1 for x in trades if x[1] == "win")
    lo = sum(1 for x in trades if x[1] == "loss")
    rv = sum(1 for x in trades if x[1] == "reversal")
    op = sum(1 for x in trades if x[1] == "open")
    dec = w + lo
    acc = w / dec * 100 if dec else None
    se = math.sqrt(acc / 100 * (1 - acc / 100) / dec) * 100 if dec else None
    be = sum(x[2] for x in trades if x[1] in ("win", "loss")) / dec * 100 if dec else None
    return {"n": len(trades), "w": w, "l": lo, "r": rv, "o": op, "acc": acc, "se": se, "be": be}


def p(x, suffix="%", dec=1):
    return "n/a" if x is None else f"{x:.{dec}f}{suffix}"


def day(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


prices = get_json("/api/v3/ticker/price")
if not prices:
    print("Could not reach Binance")
    sys.exit(1)
exists = {d["symbol"] for d in prices}

now_ms = int(time.time() * 1000)
rows, all_trades, skipped = [], [], []

for sym in SYMBOLS:
    if sym not in exists:
        skipped.append(f"{sym}: not found on Binance")
        continue
    candles = fetch_all(sym, now_ms)
    if candles is None:
        skipped.append(f"{sym}: could not fetch candles (try again)")
        continue
    n = len(candles)
    if n <= WARMUP + 100:
        skipped.append(f"{sym}: NOT ENOUGH HISTORY ({n} daily candles, needs more than {WARMUP + 100})")
        continue
    t = [x[0] for x in candles]
    o = [float(x[1]) for x in candles]
    h = [float(x[2]) for x in candles]
    l = [float(x[3]) for x in candles]
    c = [float(x[4]) for x in candles]
    trades = backtest(sym, t, o, h, l, c)
    all_trades.extend(trades)
    rows.append((sym, (n - WARMUP) / 365, summarize(trades)))
    print(f"{sym}: {n} daily candles from {day(t[0])}, {len(trades)} signals", flush=True)

rows.sort(key=lambda r: (r[2]["acc"] is None, -(r[2]["acc"] or 0)))

print(f"\nACCURACY TEST: {FAST} EMA vs {SLOW} EMA crossover, daily candles, long and short")
print(f"Take profit {TP_ATR} x ATR{ATR_LEN}, stop loss {SL_ATR} x ATR{ATR_LEN}, both from the fill price (next day's open)")
print("accuracy = wins / (wins + losses). A reversal (opposite crossover first) is neither a win nor a loss.")
print("break-even = accuracy needed to cover fees of {:.1f}% per side.\n".format(FEE * 100))
print(f"{'pair':<11}{'years':>6}{'trades':>8}{'wins':>6}{'losses':>8}{'reversals':>10}{'accuracy':>10}{'+-SE':>8}{'break-even':>12}{'reversal %':>12}")
for sym, years, s in rows:
    fin = s["w"] + s["l"] + s["r"]
    rev = s["r"] / fin * 100 if fin else None
    print(f"{sym:<11}{years:>6.1f}{s['n']:>8}{s['w']:>6}{s['l']:>8}{s['r']:>10}{p(s['acc']):>10}{p(s['se']):>8}{p(s['be']):>12}{p(rev):>12}")

def line(label, trades):
    s = summarize(trades)
    if s["acc"] is None:
        return f"  {label}: no decided trades"
    fin = s["w"] + s["l"] + s["r"]
    z = (s["acc"] - 50) / s["se"] if s["se"] else 0
    return (f"  {label:<10}{s['n']:>5} trades: {s['w']} wins, {s['l']} losses, {s['r']} reversals ({s['r'] / fin * 100:.0f}%), "
            f"accuracy {s['acc']:.1f}% (+-{s['se']:.1f}), break-even {s['be']:.1f}%, {z:+.1f} standard errors from 50%")

print("\nALL COINS COMBINED:")
print(line("all", all_trades))
print(line("long", [x for x in all_trades if x[0] == "long"]))
print(line("short", [x for x in all_trades if x[0] == "short"]))

print(f"\nDaily candles that touched both levels: {amb['both']}, resolved with hourly data: {amb['both'] - amb['unresolved']}, "
      f"unclear and counted as a loss: {amb['unresolved']}")

if skipped:
    print("\nNot included:")
    for x in skipped:
        print("  " + x)
