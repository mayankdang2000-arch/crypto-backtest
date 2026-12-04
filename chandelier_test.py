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
SL_ATR = 2             # initial stop distance (also 1R) and the fixed stop of the comparison strategy
TP_ATR = 2             # fixed target of the comparison strategy
TRAIL_ATR = 3          # chandelier distance from the highest high (lowest low for shorts)
TRAIL_USES_CURRENT_ATR = True   # False: use the ATR of the signal candle for the whole trade
FEE = 0.001            # 0.1% per side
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


def opposite(d, ef, es, j):
    return cross_down(ef, es, j) if d == 1 else cross_up(ef, es, j)


def result(d, entry, ex, a):
    """Net result after fees: in R (initial stop distance) and in % of the position."""
    net = d * (ex - entry) - FEE * (entry + ex)
    return net / (SL_ATR * a), net / entry * 100


def first_hit_intraday(sym, day_start, d, target, stop):
    """One daily candle touched both levels: the hourly candles of that day show which came first."""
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
            return None
        if stop_hit:
            return "loss"
        if tp_hit:
            return "win"
    return None


def eval_chandelier(m, i, d):
    t, o, h, l, c, atr, ef, es = m
    n = len(c)
    entry, a = o[i + 1], atr[i]
    stop = entry - d * SL_ATR * a
    extreme = None
    ex, kind = None, None
    for j in range(i + 1, n):
        # 1) was the stop (as set after the previous day) hit today?
        if d * (o[j] - stop) <= 0:
            ex, kind = o[j], "stop"; break
        worst = l[j] if d == 1 else h[j]
        if d * (worst - stop) <= 0:
            ex, kind = stop, "stop"; break
        # 2) still in: update the highest high / lowest low and trail the stop for tomorrow
        best = h[j] if d == 1 else l[j]
        extreme = best if extreme is None else (max(extreme, best) if d == 1 else min(extreme, best))
        used = atr[j] if TRAIL_USES_CURRENT_ATR else a
        trail = extreme - d * TRAIL_ATR * used
        stop = max(stop, trail) if d == 1 else min(stop, trail)
        # 3) opposite crossover at today's close -> reversal, exit at tomorrow's open
        if j + 1 < n and opposite(d, ef, es, j):
            ex, kind = o[j + 1], "reversal"; break
    if ex is None:
        return "open", 0.0, 0.0
    r, pct = result(d, entry, ex, a)
    if kind == "stop":
        kind = "win" if r > 0 else "loss"
    return kind, r, pct


def eval_fixed(sym, m, i, d):
    t, o, h, l, c, atr, ef, es = m
    n = len(c)
    entry, a = o[i + 1], atr[i]
    stop = entry - d * SL_ATR * a
    target = entry + d * TP_ATR * a
    ex, kind = None, None
    for j in range(i + 1, n):
        if d * (o[j] - stop) <= 0:
            ex, kind = o[j], "loss"; break
        if d * (o[j] - target) >= 0:
            ex, kind = o[j], "win"; break
        worst = l[j] if d == 1 else h[j]
        best = h[j] if d == 1 else l[j]
        sh = d * (worst - stop) <= 0
        th = d * (best - target) >= 0
        if sh and th:
            amb["both"] += 1
            res = first_hit_intraday(sym, t[j], d, target, stop)
            if res is None:
                amb["unresolved"] += 1
                res = "loss"                 # cautious choice when the order cannot be told
            ex, kind = (target, "win") if res == "win" else (stop, "loss")
            break
        if sh:
            ex, kind = stop, "loss"; break
        if th:
            ex, kind = target, "win"; break
        if j + 1 < n and opposite(d, ef, es, j):
            ex, kind = o[j + 1], "reversal"; break
    if ex is None:
        return "open", 0.0, 0.0
    r, pct = result(d, entry, ex, a)
    return kind, r, pct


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
    return {
        "n": n, "open": len(trs) - n,
        "winp": len(w) / n * 100, "lossp": len(lo) / n * 100, "revp": len(rv) / n * 100,
        "avgW": avg(w, 2), "avgWp": avg(w, 3), "avgL": avg(lo, 2), "avgLp": avg(lo, 3),
        "avgRv": avg(rv, 2), "avgRvp": avg(rv, 3),
        "mean": mean, "se": sd / math.sqrt(n) if n > 1 else None, "tot": sum(rs),
        "pf": gp / gl if gl > 0 else float("inf"),
        "prof": sum(1 for v in rs if v > 0) / n * 100,
    }


def fn(x, dec=2):
    return "n/a" if x is None else f"{x:.{dec}f}"


def day(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


prices = get_json("/api/v3/ticker/price")
if not prices:
    print("Could not reach Binance")
    sys.exit(1)
exists = {d["symbol"] for d in prices}

now_ms = int(time.time() * 1000)
chand, fixed, skipped, order = {}, {}, [], []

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
    ef, es = ema(c, FAST), ema(c, SLOW)
    atr = atr_rma(h, l, c, ATR_LEN)
    m = (t, o, h, l, c, atr, ef, es)
    chand[sym], fixed[sym] = [], []
    for i in range(WARMUP, n - 1):
        if cross_up(ef, es, i):
            d, side = 1, "long"
        elif cross_down(ef, es, i):
            d, side = -1, "short"
        else:
            continue
        k, r, pct = eval_chandelier(m, i, d)
        chand[sym].append((side, k, r, pct))
        k, r, pct = eval_fixed(sym, m, i, d)
        fixed[sym].append((side, k, r, pct))
    order.append(sym)
    print(f"{sym}: {n} daily candles from {day(t[0])}, {len(chand[sym])} signals", flush=True)


def coin_table(title, book):
    print(f"\n{title}")
    print(f"{'pair':<11}{'trades':>7}{'win %':>8}{'loss %':>8}{'rev %':>8}{'avg win R':>11}{'avg loss R':>12}{'avg rev R':>11}{'avg R':>8}{'total R':>9}")
    for sym in order:
        s = stats(book[sym])
        if not s:
            print(f"{sym:<11}{0:>7}   no closed trades")
            continue
        print(f"{sym:<11}{s['n']:>7}{s['winp']:>8.1f}{s['lossp']:>8.1f}{s['revp']:>8.1f}{fn(s['avgW']):>11}{fn(s['avgL']):>12}{fn(s['avgRv']):>11}{s['mean']:>8.2f}{s['tot']:>9.1f}")


def summary(title, book):
    trs = [x for sym in order for x in book[sym]]
    s = stats(trs)
    print(f"\n{title}")
    if not s:
        print("  no closed trades")
        return
    pf = "inf" if s["pf"] == float("inf") else f"{s['pf']:.2f}"
    print(f"  {s['n']} closed trades ({s['open']} still open at the end, not counted)")
    print(f"  win {s['winp']:.1f}%   loss {s['lossp']:.1f}%   reversal {s['revp']:.1f}%")
    print(f"  average win:      {fn(s['avgW'])} R  ({fn(s['avgWp'])}% on the position)")
    print(f"  average loss:     {fn(s['avgL'])} R  ({fn(s['avgLp'])}% on the position)")
    print(f"  average reversal: {fn(s['avgRv'])} R  ({fn(s['avgRvp'])}% on the position)  [reversals end in profit or loss]")
    print(f"  average per trade: {s['mean']:+.2f} R (+-{fn(s['se'])}), total {s['tot']:+.1f} R, profit factor {pf}, {s['prof']:.1f}% of trades ended in profit")
    for sd in ("long", "short"):
        ss = stats([x for x in trs if x[0] == sd])
        if ss:
            print(f"    {sd:<6}{ss['n']:>4} trades: win {ss['winp']:.0f}%, loss {ss['lossp']:.0f}%, reversal {ss['revp']:.0f}%, avg {ss['mean']:+.2f} R")
    return s


print(f"\nTEST: {FAST} EMA vs {SLOW} EMA crossover, daily candles, long and short, same entries for both exits")
print(f"Fees {FEE*100:.1f}% per side. R = the initial stop distance ({SL_ATR} x ATR{ATR_LEN}) of each trade.")
print("win/loss/reversal rates are shares of all closed trades.")

coin_table(f"A) CHANDELIER EXIT: initial stop {SL_ATR} x ATR, then {TRAIL_ATR} x ATR from the highest high / lowest low, exit on reversal", chand)
coin_table(f"B) FIXED EXIT: stop {SL_ATR} x ATR, target {TP_ATR} x ATR, exit on reversal", fixed)

print("\nCOMPARISON PER COIN (average result per trade, in R)")
print(f"{'pair':<11}{'signals':>8}{'chand avg R':>13}{'fixed avg R':>13}{'chand total R':>15}{'fixed total R':>15}")
for sym in order:
    a, b = stats(chand[sym]), stats(fixed[sym])
    if a and b:
        print(f"{sym:<11}{len(chand[sym]):>8}{a['mean']:>13.2f}{b['mean']:>13.2f}{a['tot']:>15.1f}{b['tot']:>15.1f}")

sa = summary("ALL COINS COMBINED, A) CHANDELIER EXIT", chand)
sb = summary("ALL COINS COMBINED, B) FIXED EXIT", fixed)

if sa and sb:
    diff = sa["mean"] - sb["mean"]
    print(f"\nCHANDELIER minus FIXED: {diff:+.2f} R per trade "
          f"(chandelier {sa['mean']:+.2f} +-{fn(sa['se'])}, fixed {sb['mean']:+.2f} +-{fn(sb['se'])})")
    print("If the difference is smaller than the +- margins, it could be luck.")

print(f"\nFixed strategy: daily candles that touched both levels: {amb['both']}, resolved with hourly data: "
      f"{amb['both'] - amb['unresolved']}, unclear and counted as a loss: {amb['unresolved']}")

if skipped:
    print("\nNot included:")
    for x in skipped:
        print("  " + x)
