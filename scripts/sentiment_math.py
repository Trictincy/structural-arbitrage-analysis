#!/usr/bin/env python3
"""Deterministic math for structural arbitrage analysis.

Two subcommands:
  technicals  - MA / RSI / realized vol / ATR / volume ratios from daily bars
  score       - weighted four-dimension score -> regime band

Usage:
  python3 sentiment_math.py technicals --file bars.csv
  python3 sentiment_math.py technicals --file ibkr_bars.json --format json
  python3 sentiment_math.py score --a -1 --b -0.5 --c -0.5 --d -1

Input formats
  CSV   header row with date/open/high/low/close/volume (case-insensitive,
        common aliases c/o/h/l/v accepted). A TradingView "Date,Open,High,..."
        export works as-is.
  JSON  either a bare list of bar objects, or {"bars": [...]} / {"data": [...]}.
        IBKR historical-bars payloads and yfinance .to_json() output both work.

Stdlib only. No network calls.
"""

import argparse
import csv
import io
import json
import math
import sys

WEIGHTS = {"a": 0.35, "b": 0.25, "c": 0.25, "d": 0.15}

# (lo, hi, lo_closed, hi_closed, label, note)
# Mirrors the source framework: [-2,-1.2] / (-1.2,-0.4] / (-0.4,0.4) / [0.4,1.2) / [1.2,2]
REGIMES = [
    (-2.0, -1.2, True, True, "极端出清区", "高赔率逆向买点窗口"),
    (-1.2, -0.4, False, True, "偏冷观察区", "情绪偏弱，尚未极端错杀"),
    (-0.4, 0.4, False, False, "中性噪音区", "机动仓按兵不动"),
    (0.4, 1.2, True, False, "偏热警戒区", "叙事升温，注意拥挤"),
    (1.2, 2.0, True, True, "极端拥挤区", "高赔率减仓 / 对冲窗口"),
]

DATE_KEYS = ("date", "datetime", "time", "t", "timestamp")
CLOSE_KEYS = ("close", "c", "adj close", "adj_close", "last", "price")
OPEN_KEYS = ("open", "o")
HIGH_KEYS = ("high", "h")
LOW_KEYS = ("low", "l")
VOL_KEYS = ("volume", "v", "vol")


def _norm_key(k):
    return str(k).strip().lower().replace("-", "_")


def _pick(row, keys, default=None):
    for k in keys:
        if k in row and row[k] not in (None, "", "null", "None"):
            return row[k]
    return default


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_rows(raw, fmt):
    """Return a list of already key-normalised dicts."""
    head = raw.lstrip()[:1]
    is_json = fmt == "json" or head in ("[", "{")
    if is_json:
        data = json.loads(raw)
        if isinstance(data, dict):
            for key in ("bars", "data", "rows", "result", "values"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                data = []
        return [{_norm_key(k): v for k, v in item.items()} for item in data if isinstance(item, dict)]

    out = []
    reader = csv.DictReader(io.StringIO(raw))
    for r in reader:
        out.append({_norm_key(k): v for k, v in r.items() if k is not None})
    return out


def load_bars(path, fmt="csv"):
    if path == "-":
        raw = sys.stdin.read()
    else:
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    rows = _parse_rows(raw, fmt)

    bars = []
    for r in rows:
        close = _num(_pick(r, CLOSE_KEYS))
        if not close or close <= 0:
            continue
        # IBKR sometimes sends epoch millis in "t"; keep only the leading date.
        date = str(_pick(r, DATE_KEYS, ""))
        if date.isdigit() and len(date) >= 10:
            date = date[:10] if len(date) == 10 else date[:10]
        bars.append(
            {
                "date": date[:10],
                "open": _num(_pick(r, OPEN_KEYS)) or close,
                "high": _num(_pick(r, HIGH_KEYS)) or close,
                "low": _num(_pick(r, LOW_KEYS)) or close,
                "close": close,
                "volume": _num(_pick(r, VOL_KEYS)) or 0.0,
            }
        )

    # Chronological order, de-duplicated by date (last wins).
    bars.sort(key=lambda b: b["date"])
    dedup = {}
    for b in bars:
        dedup[b["date"]] = b
    return [dedup[k] for k in sorted(dedup)]


def sma(values, n):
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def rsi(values, n=14):
    """Wilder RSI."""
    if len(values) < n + 1:
        return None
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    avg_g = sum(gains[:n]) / n
    avg_l = sum(losses[:n]) / n
    for i in range(n, len(deltas)):
        avg_g = (avg_g * (n - 1) + gains[i]) / n
        avg_l = (avg_l * (n - 1) + losses[i]) / n
    if avg_l == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + avg_g / avg_l)


def realized_vol(values, n):
    """Annualised stdev of log returns over the last n bars, in percent."""
    if len(values) < n + 1:
        return None
    rets = []
    for i in range(len(values) - n, len(values)):
        if values[i - 1] > 0 and values[i] > 0:
            rets.append(math.log(values[i] / values[i - 1]))
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(252) * 100.0


def atr_pct(bars, n=14):
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < n:
        return None
    return sum(trs[-n:]) / n / bars[-1]["close"] * 100.0


def pct_change(values, lookback):
    if len(values) <= lookback:
        return None
    base = values[-1 - lookback]
    return (values[-1] / base - 1.0) * 100.0 if base else None


def _r(v, digits=2):
    return None if v is None else round(v, digits)


def technicals(path, fmt="csv"):
    bars = load_bars(path, fmt)
    if len(bars) < 21:
        sys.exit("Need at least 21 daily bars, got %d" % len(bars))
    closes = [b["close"] for b in bars]
    last = closes[-1]

    out = {
        "as_of": bars[-1]["date"],
        "last_close": _r(last),
        "bars_used": len(bars),
        "ma": {},
        "return_pct": {},
    }
    for n in (20, 50, 200):
        m = sma(closes, n)
        if m:
            out["ma"]["sma%d" % n] = _r(m)
            out["ma"]["dist_sma%d_pct" % n] = _r((last / m - 1) * 100)
        else:
            out["ma"]["dist_sma%d_pct" % n] = None

    out["rsi14"] = _r(rsi(closes, 14), 1)
    out["hv20_pct"] = _r(realized_vol(closes, 20), 1)
    out["hv60_pct"] = _r(realized_vol(closes, 60), 1)
    out["atr14_pct"] = _r(atr_pct(bars, 14))

    for label, lb in (("1w_5d", 5), ("1m_20d", 20), ("3m_60d", 60)):
        out["return_pct"][label] = _r(pct_change(closes, lb))

    vols = [b["volume"] for b in bars if b["volume"]]
    if len(vols) >= 20:
        avg20 = sum(vols[-20:]) / 20
        out["avg_volume_20d"] = round(avg20)
        out["last_volume_ratio"] = _r(vols[-1] / avg20) if avg20 else None
        out["max_volume_ratio_20d"] = _r(max(vols[-20:]) / avg20) if avg20 else None

    window = bars[-252:]
    hi = max(b["high"] for b in window)
    lo = min(b["low"] for b in window)
    out["range"] = {
        "period": "52w" if len(bars) >= 252 else "%dd" % len(bars),
        "high": _r(hi),
        "low": _r(lo),
        "from_high_pct": _r((last / hi - 1) * 100),
        "from_low_pct": _r((last / lo - 1) * 100),
    }
    out["vs_hv"] = {
        "note": "compare hv20 with option IV30: iv_over_hv > 1 => option sellers paid; < 1 => buyers advantaged",
    }
    return out


def score(a, b, c, d):
    raw_total = a * WEIGHTS["a"] + b * WEIGHTS["b"] + c * WEIGHTS["c"] + d * WEIGHTS["d"]
    total = round(raw_total, 3)
    regime, note = REGIMES[-1][4], REGIMES[-1][5]
    for lo, hi, lo_c, hi_c, name, desc in REGIMES:
        ok_lo = total >= lo if lo_c else total > lo
        ok_hi = total <= hi if hi_c else total < hi
        if ok_lo and ok_hi:
            regime, note = name, desc
            break
    return {
        "scores": {"a": a, "b": b, "c": c, "d": d},
        "weights": WEIGHTS,
        "contrib": {k: round(v * WEIGHTS[k], 3) for k, v in (("a", a), ("b", b), ("c", c), ("d", d))},
        "weighted_total": total,
        "regime": regime,
        "regime_note": note,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("technicals", help="MA/RSI/HV/ATR/volume from daily bars")
    t.add_argument("--file", required=True, help="path to CSV/JSON, or - for stdin")
    t.add_argument("--format", default="csv", choices=["csv", "json"])

    s = sub.add_parser("score", help="weighted four-dimension score -> regime band")
    for k in ("a", "b", "c", "d"):
        s.add_argument("-" + k, "--" + k, type=float, required=True,
                       help="score -2..+2 for dimension %s" % k.upper())

    args = p.parse_args()
    if args.cmd == "technicals":
        result = technicals(args.file, args.format)
    else:
        result = score(args.a, args.b, args.c, args.d)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
