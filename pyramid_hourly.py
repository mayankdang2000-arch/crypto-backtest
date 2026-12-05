import json, math, sys, time, urllib.request, urllib.error
from collections import Counter
from datetime import datetime, timezone

ENDPOINTS = [
    "https://api.binance.com",
    "https://data-api.binance.vision",
    "https://api.binance.us",
]
SYMBOLS = ["BTCUSDT", "ETHUSDT", "ADAUSDT", "LINKUSDT"]

FAST, SLOW = 5, 800
ATR_LEN = 14
SL_ATR = 2                 # initial stop distance from the fill price (also 1R)
TRAIL_ATR = 3              # chandelier distance from the highest high / lowest low
TRAIL_CURRENT_ATR = True   # False: use the signal candle's ATR for the whole trade
N_ADDS = 4                 # number of adds
ADD_SIZE = 0.25            # each add = 25% of the original size
STEP_PCT = 0.75            # an add every 0.75% in favour, measured from the fill price
FEE = 0.001                # 0.1% per side on every unit
WARMUP = 3000              # candles used only to prepare the 800 EMA
HOUR = 3600 * 1000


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
        batch = get_json(f"/api/v3/klines?symbol={sym}&interval=1h&limit=1000&startTime={start}")
        if batch is None:
            return None
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 1000:
            break
        start = batch[-1][0] + HOUR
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


def opposite(d, ef, es, j):
    return cross_down(ef, es, j) if d == 1 else cross_up(ef, es, j)


def eval_trade(m, i, d, pyramid):
    """Signal on candle i, fill at the open of candle i+1. d = +1 long, -1 short.
    Returns (kind, R, % on the base position, final size, number of adds, hours in the trade)."""
    t, o, h, l, c, atr, ef, es = m
    n = len(c)
    entry, a = o[i + 1], atr[i]               # ATR of the signal candle
    stop = entry - d * SL_ATR * a
    step = entry * STEP_PCT / 100
    units = [(1.0, entry)]                    # (size, fill price)
    adds = 0
    extreme = None
    ex, kind, jx = None, None, None
    for j in range(i + 1, n):
        # 1) stop first (the adverse move is assumed to come before the favourable one)
        if d * (o[j] - stop) <= 0:
            ex, kind, jx = o[j], "stop", j; break
        worst = l[j] if d == 1 else h[j]
        if d * (worst - stop) <= 0:
            ex, kind, jx = stop, "stop", j; break
        best = h[j] if d == 1 else l[j]
        # 2) adds (filled at the level, or at the open if price gaps through it)
        if pyramid:
            while adds < N_ADDS:
                level = entry + d * step * (adds + 1)
                if d * (best - level) < 0:
                    break
                fill = level if d * (o[j] - level) < 0 else o[j]
                units.append((ADD_SIZE, fill))
                adds += 1
        # 3) chandelier: update the highest high / lowest low and trail the stop for the next candle
        extreme = best if extreme is None else (max(extreme, best) if d == 1 else min(extreme, best))
        used = atr[j] if TRAIL_CURRENT_ATR else a
        trail = extreme - d * TRAIL_ATR * used
        stop = max(stop, trail) if d == 1 else min(stop, trail)
        # 4) opposite crossover at this candle's close: reversal, exit at the next open
        if j + 1 < n and opposite(d, ef, es, j):
            ex, kind, jx = o[j + 1], "reversal", j + 1; break
    size = sum(s for s, _ in units)
    if ex is None:
        return "open", 0.0, 0.0, size, adds, n - 1 - (i + 1)
    net = sum(s * (d * (ex - f) - FEE * (f + ex)) for s, f in units)
    r = net / (SL_ATR * a)
    pct = net / entry * 100
    if kind == "stop":
        kind = "win" if r > 0 else "loss"
    return kind, r, pct, size, adds, jx - (i + 1)


def evaluate(data, pyramid):
    book = {}
    for sym, m in data.items():
        t, o, h, l, c, atr, ef, es = m
        out = []
        for i in range(WARMUP, len(c) - 1):
            if cross_up(ef, es, i):
                d, side = 1, "long"
            elif cross_down(ef, es, i):
                d, side = -1, "short"
            else:
                continue
            k, r, pct, size, adds, hrs = eval_trade(m, i, d, pyramid)
            out.append((side, k, r, pct, size, adds, hrs))
        book[sym] = out
    return book


def fn(x, dec=2):
    return "n/a" if x is None else f"{x:.{dec}f}"


def avg(lst, idx):
    return sum(x[idx] for x in lst) / len(lst) if lst else None


def stats(trs):
    closed = [x for x in trs if x[1] != "open"]
    n = len(closed)
    if n == 0:
        return None
    w = [x for x in closed if x[1] == "win"]
    lo = [x for x in closed if x[1] == "loss"]
    rv = [x for x in closed if x[1] == "reversal"]
    rs = [x[2] for x in closed]
    mean = sum(rs) / n
    sd = math.sqrt(sum((v - mean) ** 2 for v in rs) / (n - 1)) if n > 1 else 0
    gp = sum(v for v in rs if v > 0)
    gl = -sum(v for v in rs if v <= 0)
    cum = peak = dd = 0.0
    for v in rs:
        cum += v
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    size_sum = sum(x[4] for x in closed)
    return {
        "n": n, "open": len(trs) - n,
        "winp": len(w) / n * 100, "lossp": len(lo) / n * 100, "revp": len(rv) / n * 100,
        "avgW": avg(w, 2), "avgL": avg(lo, 2), "avgRv": avg(rv, 2),
        "avgWp": avg(w, 3), "avgLp": avg(lo, 3), "avgRvp": avg(rv, 3),
        "mean": mean, "se": sd / math.sqrt(n) if n > 1 else None,
        "tot": sum(rs), "pf": gp / gl if gl > 0 else float("inf"),
        "dd": dd, "worst": min(rs), "size": size_sum / n, "eff": sum(rs) / size_sum,
        "adds": Counter(x[5] for x in closed),
        "prof": sum(1 for v in rs if v > 0) / n * 100,
        "hours": sum(x[6] for x in closed) / n,
    }


def coin_table(title, book, order):
    print(f"\n{title}")
    print(f"{'pair':<11}{'trades':>7}{'win %':>8}{'loss %':>8}{'rev %':>8}{'avg win R':>11}{'avg loss R':>12}{'avg rev R':>11}{'avg R':>8}{'total R':>9}{'avg size':>10}")
    for sym in order:
        s = stats(book[sym])
        if not s:
            print(f"{sym:<11}{0:>7}   no closed trades")
            continue
        print(f"{sym:<11}{s['n']:>7}{s['winp']:>8.1f}{s['lossp']:>8.1f}{s['revp']:>8.1f}{fn(s['avgW']):>11}{fn(s['avgL']):>12}{fn(s['avgRv']):>11}{s['mean']:>8.2f}{s['tot']:>9.1f}{s['size']:>9.2f}x")


def summary(title, book, order, with_adds):
    trs = [x for sym in order for x in book[sym]]
    s = stats(trs)
    print(f"\n{title}")
    if not s:
        print("  no closed trades")
        return None
    pf = "inf" if s["pf"] == float("inf") else f"{s['pf']:.2f}"
    print(f"  {s['n']} closed trades ({s['open']} still open at the end, not counted), average length {s['hours']:.0f} hours")
    print(f"  win {s['winp']:.1f}%   loss {s['lossp']:.1f}%   reversal {s['revp']:.1f}%")
    print(f"  average win:      {fn(s['avgW'])} R  ({fn(s['avgWp'])}% on the base position)")
    print(f"  average loss:     {fn(s['avgL'])} R  ({fn(s['avgLp'])}% on the base position)")
    print(f"  average reversal: {fn(s['avgRv'])} R  ({fn(s['avgRvp'])}% on the base position)  [reversals end in profit or loss]")
    print(f"  worst single trade: {s['worst']:.2f} R")
    print(f"  average per trade: {s['mean']:+.2f} R (+-{fn(s['se'])}), total {s['tot']:+.1f} R, profit factor {pf}, {s['prof']:.1f}% of trades ended in profit")
    print(f"  average position size: {s['size']:.2f}x the base size, result per unit of size: {s['eff']:+.2f} R")
    if with_adds:
        print("  trades by number of adds reached: " + ", ".join(f"{k}: {s['adds'].get(k, 0)}" for k in range(N_ADDS + 1)))
    for sd in ("long", "short"):
        ss = stats([x for x in trs if x[0] == sd])
        if ss:
            print(f"    {sd:<6}{ss['n']:>5} trades: win {ss['winp']:.0f}%, loss {ss['lossp']:.0f}%, reversal {ss['revp']:.0f}%, avg {ss['mean']:+.2f} R")
    return s


def day(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


prices = get_json("/api/v3/ticker/price")
if not prices:
    print("Could not reach Binance")
    sys.exit(1)
exists = {d["symbol"] for d in prices}

now_ms = int(time.time() * 1000)
data, skipped, years = {}, [], {}
for sym in SYMBOLS:
    if sym not in exists:
        skipped.append(f"{sym}: not found on Binance")
        continue
    candles = fetch_all(sym, now_ms)
    if candles is None:
        skipped.append(f"{sym}: could not fetch candles (try again)")
        continue
    n = len(candles)
    if n <= WARMUP + 500:
        skipped.append(f"{sym}: NOT ENOUGH HISTORY ({n} hourly candles, needs more than {WARMUP + 500})")
        continue
    t = [x[0] for x in candles]
    o = [float(x[1]) for x in candles]
    h = [float(x[2]) for x in candles]
    l = [float(x[3]) for x in candles]
    c = [float(x[4]) for x in candles]
    data[sym] = (t, o, h, l, c, atr_rma(h, l, c, ATR_LEN), ema(c, FAST), ema(c, SLOW))
    years[sym] = (n - WARMUP) / 8760
    print(f"{sym}: {n} hourly candles from {day(t[0])}", flush=True)

if not data:
    print("No coin could be tested")
    sys.exit(1)

order = list(data)
with_adds = evaluate(data, True)
no_adds = evaluate(data, False)

steps = []
for sym, m in data.items():
    t, o, h, l, c, atr, ef, es = m
    for i in range(WARMUP, len(c) - 1):
        if cross_up(ef, es, i) or cross_down(ef, es, i):
            steps.append(o[i + 1] * STEP_PCT / 100 / atr[i])
steps.sort()

print(f"\nPYRAMIDING TEST: {FAST} EMA vs {SLOW} EMA crossover, hourly candles, long and short")
print(f"Exit: initial stop {SL_ATR} x ATR{ATR_LEN}, then {TRAIL_ATR} x ATR from the highest high / lowest low (only moves in favour), exit on reversal")
print(f"Adds: +{ADD_SIZE * 100:.0f}% of the original size every {STEP_PCT}% in your favour from the fill price, up to {N_ADDS} times")
print(f"Fees {FEE * 100:.1f}% per side on every unit. R = the base unit's stop distance ({SL_ATR} x ATR{ATR_LEN}).")
print("win/loss/reversal rates are shares of all closed trades. Years tested: " + ", ".join(f"{s} {years[s]:.1f}" for s in order))
if steps:
    mean_s, med_s = sum(steps) / len(steps), steps[len(steps) // 2]
    print(f"A {STEP_PCT}% step equals {mean_s:.2f} ATR on average (median {med_s:.2f}) at the signals, so all {N_ADDS} adds are done "
          f"after about {N_ADDS * mean_s:.1f} ATR, with the stop {SL_ATR} ATR away at the start.")

coin_table("A) WITH ADDS", with_adds, order)
coin_table("B) WITHOUT ADDS, same exit", no_adds, order)

print("\nCOMPARISON PER COIN: with adds vs without adds")
print(f"{'pair':<11}{'signals':>8}{'avg R adds':>12}{'avg R none':>12}{'total R adds':>14}{'total R none':>14}{'maxDD adds':>12}{'maxDD none':>12}")
for sym in order:
    a, b = stats(with_adds[sym]), stats(no_adds[sym])
    if a and b:
        print(f"{sym:<11}{len(with_adds[sym]):>8}{a['mean']:>12.2f}{b['mean']:>12.2f}{a['tot']:>14.1f}{b['tot']:>14.1f}{a['dd']:>12.1f}{b['dd']:>12.1f}")

sa = summary("ALL COINS COMBINED, WITH ADDS", with_adds, order, True)
sb = summary("ALL COINS COMBINED, WITHOUT ADDS", no_adds, order, False)
if sa and sb:
    print(f"\nWITH ADDS minus WITHOUT ADDS: {sa['mean'] - sb['mean']:+.2f} R per trade, total {sa['tot'] - sb['tot']:+.1f} R")
    print(f"  average size {sa['size']:.2f}x vs {sb['size']:.2f}x, result per unit of size {sa['eff']:+.2f} R vs {sb['eff']:+.2f} R")
    print(f"  worst single trade {sa['worst']:.2f} R vs {sb['worst']:.2f} R")
    print(f"  (with adds {sa['mean']:+.2f} +-{fn(sa['se'])}, without {sb['mean']:+.2f} +-{fn(sb['se'])} per trade)")
    print("  A difference smaller than these margins could be luck. Bigger positions also make bigger R numbers by themselves,")
    print("  so look at 'result per unit of size' and the worst trade as well.")

if skipped:
    print("\nNot included:")
    for x in skipped:
        print("  " + x)
