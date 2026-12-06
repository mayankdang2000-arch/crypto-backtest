import json, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

ENDPOINTS = [
    "https://api.binance.com",
    "https://data-api.binance.vision",
    "https://api.binance.us",
]
SYMBOLS = ["ETHUSDT", "BTCUSDT", "SOLUSDT"]
FAST, SLOW = 5, 800
TOTAL = 8000            # closed hourly candles to fetch (more history = closer to TradingView)
SHOW = 6                # latest closed candles to print
MIN_CROSS_INDEX = 3000  # crossovers are only listed once the EMA 800 has had time to settle
IST = timezone(timedelta(hours=5, minutes=30))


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


def fetch_recent(sym, total, now_ms):
    """The latest `total` closed hourly candles, fetched backwards in pages of 1000."""
    out, end = [], None
    while len(out) < total + 1:
        path = f"/api/v3/klines?symbol={sym}&interval=1h&limit=1000"
        if end is not None:
            path += f"&endTime={end}"
        batch = get_json(path)
        if not batch:
            break
        out = batch + out
        end = batch[0][0] - 1
        if len(batch) < 1000:
            break
        time.sleep(0.1)
    out = [c for c in out if c[6] < now_ms]     # closed candles only
    return out[-total:]


def ema(vals, n):
    a = 2 / (n + 1)
    out = [vals[0]]                              # starts from the first close
    for v in vals[1:]:
        out.append(a * v + (1 - a) * out[-1])
    return out


def ema_check(vals, n):
    """Second way of writing the same formula, only used as a typo check."""
    a = 2 / (n + 1)
    e = vals[0]
    for v in vals[1:]:
        e = e + a * (v - e)
    return e


def fmt(x):
    if x < 0.01:
        return f"{x:.8f}"
    if x < 100:
        return f"{x:.4f}"
    return f"{x:.2f}"


def stamp(ms):
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M"), dt.astimezone(IST).strftime("%d %b %H:%M")


now_ms = int(time.time() * 1000)
failed = False

for sym in SYMBOLS:
    candles = fetch_recent(sym, TOTAL, now_ms)
    if not candles:
        print(f"\n{sym}: FAILED to fetch candles")
        failed = True
        continue
    n = len(candles)
    t = [x[0] for x in candles]
    c = [float(x[4]) for x in candles]
    e5, e8 = ema(c, FAST), ema(c, SLOW)

    print(f"\n{sym} 1h: {n} closed candles, from {stamp(t[0])[0]} UTC to {stamp(t[-1])[0]} UTC")
    if n < TOTAL:
        print(f"  (this coin has less history than {TOTAL} candles, so its EMA {SLOW} is approximate)")
    print(f"  {'candle open (UTC)':<19}{'(IST)':<14}{'close':>14}{'EMA ' + str(FAST):>14}{'EMA ' + str(SLOW):>14}")
    for i in range(n - SHOW, n):
        u, ist = stamp(t[i])
        print(f"  {u:<19}{ist:<14}{fmt(c[i]):>14}{fmt(e5[i]):>14}{fmt(e8[i]):>14}")

    print(f"  EMA {SLOW} of the latest closed candle, using only the last N candles:")
    ref = e8[-1]
    for k in (1000, 2000, 3000, 5000, 8000):
        if k > n:
            continue
        v = ema(c[-k:], SLOW)[-1]
        print(f"    last {k:>5} candles: {fmt(v):>14}   vs full history: {(v - ref) / ref * 100:+.4f}%")

    diff = max(abs(ema_check(c, FAST) - e5[-1]), abs(ema_check(c, SLOW) - e8[-1]))
    print(f"  self-check with a second formula, largest difference: {diff:.10f}")

    crosses = []
    for i in range(max(MIN_CROSS_INDEX, 1), n):
        if e5[i - 1] <= e8[i - 1] and e5[i] > e8[i]:
            crosses.append((i, "UP"))
        elif e5[i - 1] >= e8[i - 1] and e5[i] < e8[i]:
            crosses.append((i, "DOWN"))
    print("  last 3 crossovers (the candle whose close completed the cross):")
    for i, kind in crosses[-3:]:
        u, ist = stamp(t[i])
        print(f"    {kind:<5}{u} UTC / {ist} IST   EMA {FAST} {fmt(e5[i])}   EMA {SLOW} {fmt(e8[i])}")
    if not crosses:
        print("    none")

if failed:
    sys.exit(1)
