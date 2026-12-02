import json, sys, time, urllib.request, urllib.error
from collections import Counter
from datetime import datetime, timezone

ENDPOINTS = [
    "https://api.binance.com",
    "https://data-api.binance.vision",
    "https://api.binance.us",
]
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]

FAST, SLOW = 5, 800
ATR_LEN = 14
STOP_ATR, TARGET_ATR = 2, 10
FEE = 0.001            # 0.1% per side
WARMUP = 3000          # candles used only to prepare the 800 EMA
HOUR = 3600 * 1000

STEP = 0.20            # size increase after each loss
START_EQUITY = 100.0
MAX_MULT = None        # set e.g. to 3 to cap the size at 3x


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


def backtest(t, o, h, l, c):
    n = len(c)
    e5, e8 = ema(c, FAST), ema(c, SLOW)
    atr = atr_rma(h, l, c, ATR_LEN)
    trades = []
    i = WARMUP
    while i < n - 1:
        if not (e5[i - 1] <= e8[i - 1] and e5[i] > e8[i]):
            i += 1
            continue
        entry = o[i + 1]                     # trade at the next candle's open
        a = atr[i]
        stop = entry - STOP_ATR * a
        target = entry + TARGET_ATR * a
        j, ex, reason = i + 1, None, None
        while j < n:
            if o[j] <= stop:
                ex, reason = o[j], "stop"; break
            if l[j] <= stop:
                ex, reason = stop, "stop"; break      # stop first if both are touched
            if o[j] >= target:
                ex, reason = o[j], "target"; break
            if h[j] >= target:
                ex, reason = target, "target"; break
            j += 1
        if ex is None:
            j, ex, reason = n - 1, c[n - 1], "open"
        net = (ex * (1 - FEE)) / (entry * (1 + FEE)) - 1
        r = (ex - entry - FEE * (entry + ex)) / (STOP_ATR * a)
        trades.append((t[i + 1], t[j], j - i, reason, net * 100, r))
        i = j
    return trades


def stats(trades):
    n = len(trades)
    if n == 0:
        return None
    wins = sum(1 for x in trades if x[5] > 0)
    gw = sum(x[5] for x in trades if x[5] > 0)
    gl = -sum(x[5] for x in trades if x[5] <= 0)
    total = sum(x[5] for x in trades)
    cum = peak = dd = 0
    for x in trades:
        cum += x[5]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    pf = gw / gl if gl > 0 else float("inf")
    return n, wins / n * 100, total / n, total, pf, dd


def sizing_sim(trades, step):
    equity, mult = START_EQUITY, 1.0
    peak, max_dd, max_mult, streak, max_streak = equity, 0.0, 1.0, 0, 0
    for tr in trades:
        net = tr[4] / 100                  # return on the position, after fees
        equity *= 1 + mult * net
        if equity <= 0:
            return 0.0, 100.0, max_mult, max_streak, True
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100)
        if net > 0:
            mult, streak = 1.0, 0
        else:
            streak += 1
            max_streak = max(max_streak, streak)
            mult *= 1 + step
            if MAX_MULT:
                mult = min(mult, MAX_MULT)
        max_mult = max(max_mult, mult)
    return equity, max_dd, max_mult, max_streak, False


def day(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


prices = get_json("/api/v3/ticker/price")
if not prices:
    print("Could not reach Binance")
    sys.exit(1)
exists = {d["symbol"] for d in prices}

now_ms = int(time.time() * 1000)
rows, all_trades, skipped, sim_rows = [], [], [], []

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
        skipped.append(f"{sym}: NOT ENOUGH HISTORY ({n} hourly candles, needs more than {WARMUP + 100})")
        continue
    t = [x[0] for x in candles]
    o = [float(x[1]) for x in candles]
    h = [float(x[2]) for x in candles]
    l = [float(x[3]) for x in candles]
    c = [float(x[4]) for x in candles]
    trades = backtest(t, o, h, l, c)
    all_trades.extend(trades)
    sim_rows.append((sym, sizing_sim(trades, 0), sizing_sim(trades, STEP)))
    years = (n - WARMUP) / 8760
    bh = (c[-1] / c[WARMUP] - 1) * 100
    rows.append((sym, years, stats(trades), bh))
    print(f"{sym}: {n} candles from {day(t[0])}, {len(trades)} trades", flush=True)

rows.sort(key=lambda r: r[2][3] if r[2] else -999, reverse=True)

print(f"\nBACKTEST: long only, {FAST} EMA crosses above {SLOW} EMA, 1h candles")
print(f"Stop {STOP_ATR} x ATR{ATR_LEN}, target {TARGET_ATR} x ATR{ATR_LEN}, fee {FEE*100:.1f}% per side")
print("R = the stop distance of each trade. A target hit is about +5R before fees.\n")
print(f"{'pair':<11}{'years':>6}{'trades':>8}{'win %':>8}{'avg R':>8}{'total R':>9}{'PF':>7}{'maxDD R':>9}{'buy&hold':>10}")
for sym, years, s, bh in rows:
    if s is None:
        print(f"{sym:<11}{years:>6.1f}{0:>8}   no trades{'':>26}{bh:>+9.0f}%")
        continue
    n, win, avg, total, pf, dd = s
    pfs = "inf" if pf == float("inf") else f"{pf:.2f}"
    print(f"{sym:<11}{years:>6.1f}{n:>8}{win:>8.1f}{avg:>8.2f}{total:>9.1f}{pfs:>7}{dd:>9.1f}{bh:>+9.0f}%")

s = stats(all_trades)
if s:
    n, win, avg, total, pf, _ = s
    reasons = Counter(x[3] for x in all_trades)
    avg_bars = sum(x[2] for x in all_trades) / n
    print(f"\nALL COINS: {n} trades, win rate {win:.1f}%, average {avg:+.2f} R per trade, total {total:+.1f} R, profit factor {pf:.2f}")
    print(f"Exits: {reasons['stop']} stop, {reasons['target']} target, {reasons['open']} still open at the end")
    print(f"Average trade length: {avg_bars:.0f} hours")

print(f"\nPOSITION SIZING TEST: size x{1 + STEP:.1f} after each loss, back to 1x after a win")
print(f"Each coin has its own account starting at {START_EQUITY:.0f}. 'flat' = always 1x of equity.\n")
print(f"{'pair':<11}{'flat end':>10}{'flat DD':>9}{'scaled end':>12}{'scaled DD':>11}{'max size':>10}{'max loss streak':>17}")
for sym, f, s2 in sim_rows:
    note = "  WIPED OUT" if s2[4] else ""
    print(f"{sym:<11}{f[0]:>10.1f}{f[1]:>8.1f}%{s2[0]:>12.1f}{s2[1]:>10.1f}%{s2[2]:>9.1f}x{s2[3]:>17}{note}")

if skipped:
    print("\nNot included:")
    for x in skipped:
        print("  " + x)
