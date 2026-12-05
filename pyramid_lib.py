import json, math, sys, time, urllib.request, urllib.error
from collections import Counter
from datetime import datetime, timezone

ENDPOINTS = [
    "https://api.binance.com",
    "https://data-api.binance.vision",
    "https://api.binance.us",
]
SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "ZECUSDT", "HYPEUSDT", "TRXUSDT", "BNBUSDT", "WBTCUSDT", "PAXGUSDT", "ADAUSDT", "SUIUSDT", "AVAXUSDT", "NEARUSDT", "UNIUSDT", "DOGEUSDT", "LTCUSDT", "PEPEUSDT", "LINKUSDT", "DOTUSDT", "BCHUSDT", "HBARUSDT", "XLMUSDT", "AAVEUSDT", "ICPUSDT", "SHIBUSDT", "INJUSDT", "NEXOUSDT", "WLDUSDT", "FETUSDT", "FILUSDT", "STXUSDT"]

FAST, SLOW = 5, 200
ATR_LEN = 14
SL_ATR = 2             # stop distance from the fill price (also 1R)
FEE = 0.001            # 0.1% per side
WARMUP = 400           # daily candles used only to prepare the 200 EMA
DAY_MS = 24 * 3600 * 1000

DEFAULTS = {
    "n_adds": 4,                # number of adds
    "add_size": 0.25,           # each add = 25% of the ORIGINAL size
    "compound_adds": False,     # True: each add = 25% of the CURRENT size instead
    "step_pct": 2.0,            # an add every 2% in favour, measured from the fill price
    "step_atr": None,           # e.g. 0.5 to space adds by ATR instead of percent
    "be_after_adds": None,      # e.g. 2: once 2 adds are done, move the stop to the fill price
    "target_atr": 10,           # fixed version: target distance in ATR
    "trail_atr": 3,             # chandelier version: distance from the highest high / lowest low
    "trail_current_atr": True,  # False: use the signal candle's ATR for the whole trade
}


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


def eval_trade(m, i, d, mode, cfg, pyramid):
    """Signal on candle i, fill at the open of candle i+1. d = +1 long, -1 short.
    Returns (kind, R, % on the base position, final size, number of adds)."""
    t, o, h, l, c, atr, ef, es = m
    n = len(c)
    entry, a = o[i + 1], atr[i]
    stop = entry - d * SL_ATR * a
    target = entry + d * cfg["target_atr"] * a if mode == "fixed" else None
    step = cfg["step_atr"] * a if cfg["step_atr"] else entry * cfg["step_pct"] / 100
    units = [(1.0, entry)]                    # (size, fill price)
    adds = 0
    extreme = None
    ex, kind = None, None
    for j in range(i + 1, n):
        # 1) stop first (the adverse move is assumed to come before the favourable one)
        if d * (o[j] - stop) <= 0:
            ex, kind = o[j], "stop"; break
        worst = l[j] if d == 1 else h[j]
        if d * (worst - stop) <= 0:
            ex, kind = stop, "stop"; break
        best = h[j] if d == 1 else l[j]
        tgt_hit = target is not None and d * (best - target) >= 0
        # 2) open gaps beyond the target: exit at the open, no adds
        if tgt_hit and d * (o[j] - target) >= 0:
            ex, kind = o[j], "target"; break
        # 3) adds
        if pyramid:
            while adds < cfg["n_adds"]:
                level = entry + d * step * (adds + 1)
                if target is not None and d * (level - target) >= 0:
                    break                     # the target comes before this add level
                if d * (best - level) < 0:
                    break                     # level not reached today
                fill = level if d * (o[j] - level) < 0 else o[j]
                size_now = sum(s for s, _ in units)
                units.append((cfg["add_size"] * (size_now if cfg["compound_adds"] else 1.0), fill))
                adds += 1
            if cfg["be_after_adds"] and adds >= cfg["be_after_adds"]:
                stop = max(stop, entry) if d == 1 else min(stop, entry)
        # 4) fixed target reached during the day
        if tgt_hit:
            ex, kind = target, "target"; break
        # 5) chandelier: update the highest high / lowest low and trail the stop for tomorrow
        if mode == "chandelier":
            extreme = best if extreme is None else (max(extreme, best) if d == 1 else min(extreme, best))
            used = atr[j] if cfg["trail_current_atr"] else a
            trail = extreme - d * cfg["trail_atr"] * used
            stop = max(stop, trail) if d == 1 else min(stop, trail)
        # 6) opposite crossover at today's close: reversal, exit at tomorrow's open
        if j + 1 < n and opposite(d, ef, es, j):
            ex, kind = o[j + 1], "reversal"; break
    size = sum(s for s, _ in units)
    if ex is None:
        return "open", 0.0, 0.0, size, adds
    net = sum(s * (d * (ex - f) - FEE * (f + ex)) for s, f in units)
    r = net / (SL_ATR * a)
    pct = net / entry * 100
    if kind == "target":
        kind = "win"
    elif kind == "stop":
        kind = "win" if r > 0 else "loss"
    return kind, r, pct, size, adds


def evaluate(data, cfg, mode, pyramid):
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
            k, r, pct, size, adds = eval_trade(m, i, d, mode, cfg, pyramid)
            out.append((side, k, r, pct, size, adds))
        book[sym] = out
    return book


def step_in_atr(data, cfg):
    vals = []
    for sym, m in data.items():
        t, o, h, l, c, atr, ef, es = m
        for i in range(WARMUP, len(c) - 1):
            if cross_up(ef, es, i) or cross_down(ef, es, i):
                vals.append(o[i + 1] * cfg["step_pct"] / 100 / atr[i])
    vals.sort()
    if not vals:
        return None, None
    return sum(vals) / len(vals), vals[len(vals) // 2]


def avg(lst, idx):
    return sum(x[idx] for x in lst) / len(lst) if lst else None


def fn(x, dec=2):
    return "n/a" if x is None else f"{x:.{dec}f}"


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
    cum = peak = dd = 0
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


def summary(title, book, order, n_adds):
    trs = [x for sym in order for x in book[sym]]
    s = stats(trs)
    print(f"\n{title}")
    if not s:
        print("  no closed trades")
        return None
    pf = "inf" if s["pf"] == float("inf") else f"{s['pf']:.2f}"
    print(f"  {s['n']} closed trades ({s['open']} still open at the end, not counted)")
    print(f"  win {s['winp']:.1f}%   loss {s['lossp']:.1f}%   reversal {s['revp']:.1f}%")
    print(f"  average win:      {fn(s['avgW'])} R  ({fn(s['avgWp'])}% on the base position)")
    print(f"  average loss:     {fn(s['avgL'])} R  ({fn(s['avgLp'])}% on the base position)")
    print(f"  average reversal: {fn(s['avgRv'])} R  ({fn(s['avgRvp'])}% on the base position)  [reversals end in profit or loss]")
    print(f"  worst single trade: {s['worst']:.2f} R")
    print(f"  average per trade: {s['mean']:+.2f} R (+-{fn(s['se'])}), total {s['tot']:+.1f} R, profit factor {pf}, {s['prof']:.1f}% of trades ended in profit")
    print(f"  average position size: {s['size']:.2f}x the base size, result per unit of size: {s['eff']:+.2f} R")
    if n_adds:
        print("  trades by number of adds reached: " + ", ".join(f"{k}: {s['adds'].get(k, 0)}" for k in range(n_adds + 1)))
    for sd in ("long", "short"):
        ss = stats([x for x in trs if x[0] == sd])
        if ss:
            print(f"    {sd:<6}{ss['n']:>4} trades: win {ss['winp']:.0f}%, loss {ss['lossp']:.0f}%, reversal {ss['revp']:.0f}%, avg {ss['mean']:+.2f} R")
    return s


def day(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def load_data():
    prices = get_json("/api/v3/ticker/price")
    if not prices:
        print("Could not reach Binance")
        sys.exit(1)
    exists = {d["symbol"] for d in prices}
    now_ms = int(time.time() * 1000)
    data, skipped = {}, []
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
        data[sym] = (t, o, h, l, c, atr_rma(h, l, c, ATR_LEN), ema(c, FAST), ema(c, SLOW))
        print(f"{sym}: {n} daily candles from {day(t[0])}", flush=True)
    return data, skipped


def run(mode, sweep=None, **overrides):
    cfg = dict(DEFAULTS)
    cfg.update(overrides)
    data, skipped = load_data()
    order = list(data)
    with_adds = evaluate(data, cfg, mode, True)
    no_adds = evaluate(data, cfg, mode, False)

    if mode == "fixed":
        exit_text = f"stop {SL_ATR} x ATR (never moved), fixed target {cfg['target_atr']} x ATR from the fill price, exit on reversal"
        label = f"FIXED TARGET {cfg['target_atr']} x ATR"
    else:
        exit_text = (f"initial stop {SL_ATR} x ATR, then {cfg['trail_atr']} x ATR from the highest high / lowest low "
                     f"(only moves in favour), exit on reversal")
        label = "CHANDELIER EXIT"
    size_text = "of the current size" if cfg["compound_adds"] else "of the original size"
    step_text = f"{cfg['step_atr']} x ATR" if cfg["step_atr"] else f"{cfg['step_pct']}%"
    print(f"\nPYRAMIDING TEST ({label}): {FAST} EMA vs {SLOW} EMA crossover, daily candles, long and short")
    print(f"Exit: {exit_text}")
    print(f"Adds: +{cfg['add_size'] * 100:.0f}% {size_text} every {step_text} in your favour from the fill price, up to {cfg['n_adds']} times")
    if cfg["be_after_adds"]:
        print(f"Stop moves to the fill price once {cfg['be_after_adds']} adds are done")
    print(f"Fees {FEE * 100:.1f}% per side on every unit. R = the base unit's stop distance ({SL_ATR} x ATR{ATR_LEN}).")
    print("win/loss/reversal rates are shares of all closed trades.")
    if not cfg["step_atr"]:
        mean_s, med_s = step_in_atr(data, cfg)
        if mean_s:
            print(f"A {cfg['step_pct']}% step equals {mean_s:.2f} ATR on average (median {med_s:.2f}) at the signals, so all "
                  f"{cfg['n_adds']} adds are done after about {cfg['n_adds'] * mean_s:.1f} ATR, with the stop {SL_ATR} ATR away.")

    coin_table(f"A) WITH ADDS ({label})", with_adds, order)
    coin_table(f"B) WITHOUT ADDS, same exit ({label})", no_adds, order)

    print("\nCOMPARISON PER COIN: with adds vs without adds")
    print(f"{'pair':<11}{'signals':>8}{'avg R adds':>12}{'avg R none':>12}{'total R adds':>14}{'total R none':>14}{'maxDD adds':>12}{'maxDD none':>12}")
    for sym in order:
        a, b = stats(with_adds[sym]), stats(no_adds[sym])
        if a and b:
            print(f"{sym:<11}{len(with_adds[sym]):>8}{a['mean']:>12.2f}{b['mean']:>12.2f}{a['tot']:>14.1f}{b['tot']:>14.1f}{a['dd']:>12.1f}{b['dd']:>12.1f}")

    sa = summary(f"ALL COINS COMBINED, WITH ADDS ({label})", with_adds, order, cfg["n_adds"])
    sb = summary(f"ALL COINS COMBINED, WITHOUT ADDS ({label})", no_adds, order, 0)
    if sa and sb:
        print(f"\nWITH ADDS minus WITHOUT ADDS: {sa['mean'] - sb['mean']:+.2f} R per trade, total {sa['tot'] - sb['tot']:+.1f} R")
        print(f"  average size {sa['size']:.2f}x vs {sb['size']:.2f}x, result per unit of size {sa['eff']:+.2f} R vs {sb['eff']:+.2f} R")
        print(f"  worst single trade {sa['worst']:.2f} R vs {sb['worst']:.2f} R")
        print(f"  (with adds {sa['mean']:+.2f} +-{fn(sa['se'])}, without {sb['mean']:+.2f} +-{fn(sb['se'])} per trade)")
        print("  A difference smaller than these margins could be luck. Bigger positions also make bigger R numbers by themselves,")
        print("  so look at 'result per unit of size' and the worst trade as well.")

    if sweep and mode == "fixed":
        print("\nTARGET SWEEP (all coins combined). Picking the best row fits the past, so judge the shape of the whole table.")
        print(f"{'target':>9}{'trades':>8}{'win %':>8}{'loss %':>8}{'rev %':>8}{'avg R adds':>12}{'avg R none':>12}{'total R adds':>14}{'total R none':>14}")
        for T in sweep:
            c2 = dict(cfg)
            c2["target_atr"] = T
            b1 = evaluate(data, c2, mode, True)
            b2 = evaluate(data, c2, mode, False)
            s1 = stats([x for sym in b1 for x in b1[sym]])
            s2 = stats([x for sym in b2 for x in b2[sym]])
            if s1 and s2:
                print(f"{str(T) + ' ATR':>9}{s1['n']:>8}{s1['winp']:>8.1f}{s1['lossp']:>8.1f}{s1['revp']:>8.1f}{s1['mean']:>12.2f}{s2['mean']:>12.2f}{s1['tot']:>14.1f}{s2['tot']:>14.1f}")

    if skipped:
        print("\nNot included:")
        for x in skipped:
            print("  " + x)
