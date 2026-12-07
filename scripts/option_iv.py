#!/usr/bin/env python3
"""Option-implied vol surface from the Nasdaq option chain.

Nasdaq's public option-chain API returns bid/ask/OI/volume but NOT implied
volatility. This script inverts Black-Scholes on the mid price to recover IV,
then derives the numbers the scoring rubric actually needs:

  - ATM IV per expiry (term structure)
  - IV30 (interpolated between the expiries bracketing 30 calendar days)
  - IV / HV20 and IV / HV60
  - 25-delta skew on the expiry closest to 30d
  - put/call ratios on open interest and on volume
  - put wall / call wall (largest OI strikes within 45 days)
  - max pain (45 days)

Usage:
  python3 option_iv.py UMAC --spot 11.57 --hv20 148.1 --hv60 112.6
  python3 option_iv.py UMAC --spot 11.57 --json

Caveats worth printing in any report built on this:
  * Mid prices on wide-spread options make wing IVs noisy; trust ATM and 25d,
    treat 5d/95d as indicative only.
  * HV20 is backward looking. After a volatility spike IV can sit far below
    HV20 purely because spike moves decay out of the window. Always report
    IV/HV60 alongside IV/HV20.
  * American options are modelled with the European BS formula; fine for ATM
    and OTM, mildly off for deep ITM.

Stdlib only.
"""

import argparse
import datetime as dt
import json
import math
import sys
import urllib.request

CHAIN_URL = (
    "https://api.nasdaq.com/api/quote/{sym}/option-chain"
    "?assetclass=stocks&limit=5000&fromdate={frm}&todate={to}"
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) else 0.0


def fetch_chain(symbol, today, months=14):
    frm = today.isoformat()
    to = (today + dt.timedelta(days=30 * months)).isoformat()
    url = CHAIN_URL.format(sym=symbol.upper(), frm=frm, to=to)
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as fh:
        payload = json.load(fh)
    table = (payload.get("data") or {}).get("table") or {}
    rows = table.get("rows") or []
    if not rows:
        sys.exit("Nasdaq returned no option rows for %s" % symbol)

    out, group = [], None
    for r in rows:
        if r.get("expirygroup"):
            group = r["expirygroup"]
        if not r.get("strike") or not group:
            continue
        try:
            exp = dt.datetime.strptime(group, "%B %d, %Y").date()
        except ValueError:
            continue
        if exp <= today:
            continue
        out.append(
            {
                "exp": exp,
                "k": _num(r.get("strike")),
                "cb": _num(r.get("c_Bid")),
                "ca": _num(r.get("c_Ask")),
                "coi": _num(r.get("c_Openinterest")),
                "cvol": _num(r.get("c_Volume")),
                "pb": _num(r.get("p_Bid")),
                "pa": _num(r.get("p_Ask")),
                "poi": _num(r.get("p_Openinterest")),
                "pvol": _num(r.get("p_Volume")),
            }
        )
    return out


def _N(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S, K, T, sigma, r, kind):
    if T <= 0 or sigma <= 0:
        return max(0.0, (S - K) if kind == "c" else (K - S))
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if kind == "c":
        return S * _N(d1) - K * math.exp(-r * T) * _N(d2)
    return K * math.exp(-r * T) * _N(-d2) - S * _N(-d1)


def bs_delta(S, K, T, sigma, r, kind):
    if T <= 0 or sigma <= 0:
        return 1.0 if (kind == "c" and S > K) else 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _N(d1) if kind == "c" else _N(d1) - 1.0


def implied_vol(price, S, K, T, r, kind, lo=1e-4, hi=10.0, iters=200):
    if price is None or price <= 0 or T <= 0:
        return None
    intrinsic = max(0.0, (S - K) if kind == "c" else (K - S))
    if price < intrinsic - 0.02:
        return None
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        if bs_price(S, K, T, mid, r, kind) > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def _mid(bid, ask):
    if bid > 0 and ask > 0 and ask >= bid:
        return 0.5 * (bid + ask)
    if ask > 0:
        return ask
    if bid > 0:
        return bid
    return None


def build(chain, spot, r, today):
    by_exp = {}
    for x in chain:
        T = (x["exp"] - today).days / 365.0
        rec = dict(x)
        rec["T"] = T
        rec["days"] = (x["exp"] - today).days
        for kind, bid, ask in (("c", x["cb"], x["ca"]), ("p", x["pb"], x["pa"])):
            px = _mid(bid, ask)
            vol = implied_vol(px, spot, x["k"], T, r, kind) if px else None
            rec[kind + "_iv"] = vol
            rec[kind + "_px"] = px
            rec[kind + "_d"] = bs_delta(spot, x["k"], T, vol, r, kind) if vol else None
        by_exp.setdefault(x["exp"], []).append(rec)
    return by_exp


def atm_iv(rows, spot):
    near = min(rows, key=lambda z: abs(z["k"] - spot))
    vals = [v for v in (near["c_iv"], near["p_iv"]) if v]
    if not vals:
        return None, near["k"]
    return sum(vals) / len(vals), near["k"]


def iv_at_delta(rows, target):
    pts = []
    for rec in rows:
        for kind in ("c", "p"):
            d, v = rec[kind + "_d"], rec[kind + "_iv"]
            if d is not None and v:
                pts.append((d, v))
    pts.sort(key=lambda z: z[0])
    for i in range(len(pts) - 1):
        (d1, v1), (d2, v2) = pts[i], pts[i + 1]
        if d1 <= target <= d2 and d2 > d1:
            return v1 + (v2 - v1) * (target - d1) / (d2 - d1)
    return None


def max_pain(rows):
    strikes = sorted({x["k"] for x in rows})
    best = None
    for cand in strikes:
        pain = 0.0
        for x in rows:
            if cand > x["k"]:
                pain += (cand - x["k"]) * x["coi"]
            elif cand < x["k"]:
                pain += (x["k"] - cand) * x["poi"]
        if best is None or pain < best[1]:
            best = (cand, pain)
    return best[0] if best else None


def summarise(chain, spot, r, today, hv20=None, hv60=None):
    by_exp = build(chain, spot, r, today)
    term = []
    for exp in sorted(by_exp):
        v, k = atm_iv(by_exp[exp], spot)
        if v:
            term.append({"expiry": str(exp), "days": (exp - today).days, "atm_strike": k, "atm_iv_pct": round(v * 100, 1)})
    term.sort(key=lambda z: z["days"])

    iv30 = None
    below = [t for t in term if t["days"] <= 30]
    above = [t for t in term if t["days"] >= 30]
    if below and above:
        a, b = below[-1], above[0]
        if a["days"] == b["days"]:
            iv30 = a["atm_iv_pct"]
        else:
            w = (30 - a["days"]) / (b["days"] - a["days"])
            iv30 = a["atm_iv_pct"] + (b["atm_iv_pct"] - a["atm_iv_pct"]) * w

    ref = min(term, key=lambda z: abs(z["days"] - 30)) if term else None
    skew = None
    if ref:
        rows = by_exp[dt.date.fromisoformat(ref["expiry"])]
        p25, c25 = iv_at_delta(rows, -0.25), iv_at_delta(rows, 0.25)
        if p25 and c25:
            skew = {
                "expiry": ref["expiry"],
                "put_25d_iv_pct": round(p25 * 100, 1),
                "call_25d_iv_pct": round(c25 * 100, 1),
                "skew_pts": round((p25 - c25) * 100, 1),
                "inverted": p25 < c25,
            }

    near = [x for x in chain if (x["exp"] - today).days <= 45]
    coi = sum(x["coi"] for x in near)
    poi = sum(x["poi"] for x in near)
    cvol = sum(x["cvol"] for x in near)
    pvol = sum(x["pvol"] for x in near)
    tally = {}
    for x in near:
        tally.setdefault(x["k"], [0.0, 0.0])
        tally[x["k"]][0] += x["coi"]
        tally[x["k"]][1] += x["poi"]
    call_wall = sorted(((k, v[0]) for k, v in tally.items()), key=lambda z: -z[1])[:5]
    put_wall = sorted(((k, v[1]) for k, v in tally.items()), key=lambda z: -z[1])[:5]

    out = {
        "spot": spot,
        "risk_free_pct": round(r * 100, 2),
        "as_of": str(today),
        "term_structure": term,
        "iv30_pct": iv30,
        "skew_25d": skew,
        "pc_oi_45d": round(poi / coi, 2) if coi else None,
        "pc_vol_45d": round(pvol / cvol, 2) if cvol else None,
        "call_oi_45d": round(coi),
        "put_oi_45d": round(poi),
        "call_wall": [{"strike": k, "oi": round(v)} for k, v in call_wall if v],
        "put_wall": [{"strike": k, "oi": round(v)} for k, v in put_wall if v],
        "max_pain": max_pain(near),
    }
    if iv30 and hv20:
        out["iv_over_hv20"] = round((iv30 / 100.0) / (hv20 / 100.0), 2)
    if iv30 and hv60:
        out["iv_over_hv60"] = round((iv30 / 100.0) / (hv60 / 100.0), 2)
    return out


def get_rate(default=0.04):
    try:
        url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS3MO"
        req = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"]})
        with urllib.request.urlopen(req, timeout=15) as fh:
            lines = fh.read().decode().strip().splitlines()
        for line in reversed(lines[1:]):
            val = line.split(",")[-1].strip()
            if val not in ("", "."):
                return float(val) / 100.0
    except Exception:
        pass
    return default


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("symbol")
    p.add_argument("--spot", type=float, required=True, help="underlying price used for the inversion")
    p.add_argument("--hv20", type=float, help="annualised realised vol over 20d, in percent")
    p.add_argument("--hv60", type=float, help="annualised realised vol over 60d, in percent")
    p.add_argument("--rate", type=float, help="risk-free rate in percent (default: 3M T-bill from FRED)")
    p.add_argument("--date", help="reference date YYYY-MM-DD (default: today)")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = p.parse_args()

    today = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
    r = (args.rate / 100.0) if args.rate is not None else get_rate()
    chain = fetch_chain(args.symbol, today)
    res = summarise(chain, args.spot, r, today, args.hv20, args.hv60)

    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    print("%s  spot %.2f  r %.2f%%  as_of %s" % (args.symbol.upper(), res["spot"], res["risk_free_pct"], res["as_of"]))
    print("\n%-12s%6s%10s%9s" % ("expiry", "days", "ATM K", "ATM IV"))
    for t in res["term_structure"]:
        print("%-12s%6d%10.2f%8.1f%%" % (t["expiry"], t["days"], t["atm_strike"], t["atm_iv_pct"]))
    print("\nIV30 = %.1f%%" % res["iv30_pct"] if res["iv30_pct"] else "\nIV30 = n/a")
    if "iv_over_hv20" in res:
        print("  IV/HV20 = %.2f" % res["iv_over_hv20"])
    if "iv_over_hv60" in res:
        print("  IV/HV60 = %.2f" % res["iv_over_hv60"])
    s = res["skew_25d"]
    if s:
        print("\n25d skew (%s): put %.1f%% / call %.1f%%  -> %+.1f pts%s"
              % (s["expiry"], s["put_25d_iv_pct"], s["call_25d_iv_pct"], s["skew_pts"],
                 "  [INVERTED: calls bid over puts]" if s["inverted"] else ""))
    print("\n45d flow: call OI %d / put OI %d  -> P/C OI %.2f   P/C vol %.2f"
          % (res["call_oi_45d"], res["put_oi_45d"], res["pc_oi_45d"] or 0, res["pc_vol_45d"] or 0))
    print("call wall: " + ", ".join("%.1f(%d)" % (w["strike"], w["oi"]) for w in res["call_wall"]))
    print("put wall : " + ", ".join("%.1f(%d)" % (w["strike"], w["oi"]) for w in res["put_wall"]))
    print("max pain : %s" % res["max_pain"])


if __name__ == "__main__":
    main()
