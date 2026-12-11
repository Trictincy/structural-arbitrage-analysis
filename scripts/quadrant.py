#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
二维定位矩阵：把标的在「现货预期出清度 E」x「期权定价出清度 P」平面上定位。

E（横轴，-2..+2）负=一致乐观/未出清，正=一致悲观/已出清
P（纵轴，-2..+2）负=保险贵/未出清， 正=保险便宜/已出清

四格语义：
  左上 E<0,P<0  一致乐观 + 保险贵   拥挤顶部：减仓或买保险
  右上 E>0,P<0  一致悲观 + 保险贵   恐慌高峰：等 IV 回落再买
  左下 E<0,P>0  一致乐观 + 保险便宜  买凸性，不买股票
  右下 E>0,P>0  一致悲观 + 保险便宜  教科书底部：买股票

仅依赖标准库。

用法：
  python3 quadrant.py calc --bars UMAC.csv \
      --buy-ratio 1.0 --tp-premium 1.66 \
      --iv30 95.0 --skew -9.5 --iv-front 117.8 --iv-back 89.3 \
      --symbol UMAC --date 2026-12-04 --trace 20

  python3 quadrant.py calc ... --svg out.svg        # 同时渲染图
  python3 quadrant.py calc ... --out result.json    # 存 JSON

口径警示：
  1. E1 用现价/VWAP120，深度浮亏时天然为负；横盘越久 VWAP 越贴近现价，指标自会回正。
  2. E4 用 HV10/HV60 比值，>1 表示波动在加速（未出清），不是波动率绝对水平。
  3. P1 用 IV30 除以 HV20/HV60 的几何平均，避开单一窗口的后视镜偏差。
  4. P3 方向：期限结构倒挂（前端贵）= 近期事件风险已定价 = 未出清 = 负分。
  5. 轨迹只重算 E1/E2/E4 三项，E3 与全部 P 子项冻结在当前值，是「部分轨迹」。
"""

import argparse
import csv
import io
import json
import math
import os
import statistics as st
import sys
from datetime import datetime

# ---------- 权重 ----------
# E1 只作背景：价格位置在趋势转换期会滞后，且「缩量横盘」在假出清时也成立。
# E3（卖方信念）是「还有多少人相信故事」最直接的度量，权重最高。
W_E = {"e1": 0.20, "e2": 0.25, "e3": 0.35, "e4": 0.20}
W_P = {"p1": 0.50, "p2": 0.30, "p3": 0.20}

DEADZONE = 0.4          # |E| 与 |P| 同时小于此值 -> 噪声区
VWAP_WIN = 120
SHRINK_SHORT, SHRINK_LONG = 20, 120

# SVG 坐标映射（画布 680 x 400）
CX, CY = 350.0, 206.0   # 十字中心
HALF_X, HALF_Y = 290.0, 148.0
X_MIN, X_MAX = 60.0, 640.0
Y_MIN, Y_MAX = 58.0, 354.0


# ---------- 基础工具 ----------
def clamp(x, lo, hi):
    return lo if x < lo else (hi if x > hi else x)


def piecewise(x, pts):
    """pts 为 [(x0,s0),(x1,s1),...]，x 升序；段间线性插值，两端钳制。"""
    if x is None:
        return 0.0
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x0, s0), (x1, s1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            if x1 == x0:
                return s1
            t = (x - x0) / (x1 - x0)
            return s0 + t * (s1 - s0)
    return 0.0


def _f(s):
    """宽容地把 '$1,234.5' / '' / None 转成 float。"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().replace("$", "").replace(",", "").replace("%", "")
    if s in ("", "-", "N/A", "n/a", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


_DATE_FMTS = ("%m/%d/%Y", "%Y-%m-%d", "%Y/%m/%d", "%m/%d/%y",
              "%d-%b-%Y", "%d-%b-%y", "%Y%m%d", "%b %d, %Y")


def _dkey(s):
    """把各种日期写法归一成 datetime，用于排序；认不出就返回 None。"""
    s = str(s).strip()
    if not s:
        return None
    for fmt in _DATE_FMTS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


# ---------- 数据加载 ----------
def load_bars(path):
    """支持 CSV 与 IBKR/yfinance 风格的 JSON。返回按日期升序的 bar 列表。"""
    with io.open(path, "r", encoding="utf-8-sig") as fh:
        raw = fh.read()
    raw = raw.strip()
    bars = []
    if raw[:1] in "[{":
        obj = json.loads(raw)
        rows = obj.get("bars", obj) if isinstance(obj, dict) else obj
        if isinstance(rows, dict):
            rows = rows.get("data", [])
        for r in rows:
            if isinstance(r, dict):
                c = _f(r.get("c", r.get("close", r.get("Close"))))
                h = _f(r.get("h", r.get("high", r.get("High"))))
                l = _f(r.get("l", r.get("low", r.get("Low"))))
                v = _f(r.get("v", r.get("volume", r.get("Volume"))))
                d = str(r.get("t", r.get("date", r.get("Date", ""))))
                if c and c > 0:
                    bars.append({"d": d, "c": c, "h": h or c, "l": l or c, "v": v or 0.0})
    else:
        rdr = csv.DictReader(io.StringIO(raw))
        fmap = {}
        for k in (rdr.fieldnames or []):
            kl = k.strip().lower()
            if kl in ("date", "datetime", "time", "日期"):
                fmap["d"] = k
            elif kl in ("close", "c", "adj close", "adj_close", "收盘"):
                fmap.setdefault("c", k)
            elif kl in ("high", "h", "最高"):
                fmap["h"] = k
            elif kl in ("low", "l", "最低"):
                fmap["l"] = k
            elif kl in ("volume", "v", "成交量"):
                fmap["v"] = k
        for r in rdr:
            c = _f(r.get(fmap.get("c", "")))
            if not c or c <= 0:
                continue
            h = _f(r.get(fmap.get("h", ""))) or c
            l = _f(r.get(fmap.get("l", ""))) or c
            v = _f(r.get(fmap.get("v", ""))) or 0.0
            bars.append({"d": str(r.get(fmap.get("d", ""), "")), "c": c, "h": h, "l": l, "v": v})

    bars.sort(key=lambda b: (_dkey(b["d"]) is None, _dkey(b["d"]) or datetime.min))
    seen, out = set(), []
    for b in bars:
        if b["d"] in seen:
            continue
        seen.add(b["d"])
        out.append(b)
    return out


# ---------- 指标 ----------
def vwap(bs):
    tv = sum(b["v"] for b in bs)
    if tv <= 0:
        return None
    return sum(((b["h"] + b["l"] + b["c"]) / 3.0) * b["v"] for b in bs) / tv


def hv(bs, n):
    if len(bs) < n + 1:
        return None
    rets = [math.log(bs[i]["c"] / bs[i - 1]["c"]) for i in range(len(bs) - n, len(bs))]
    if len(rets) < 2:
        return None
    return st.stdev(rets) * math.sqrt(252) * 100.0


def avg_vol(bs, n):
    if not bs:
        return None
    seg = bs[-n:]
    if not seg:
        return None
    return sum(b["v"] for b in seg) / len(seg)


# ---------- 四个 E 子项 ----------
def e1_score(bars):
    """筹码落点：现价对 VWAP120 的偏离度。U 形。

    出清的特征是「价格趴在成本区、浮动盈亏都不大、没人有强烈动机交易」，
    所以最优点是比值贴近 1。两头都要扣分，但机理不同：
      ratio << 1  深套，卖压来自「回本就跑」的套牢盘
      ratio >> 1  浮盈，卖压来自「获利了结」，且一致乐观正在顶峰
    仅用单边「越低越出清」会把牛市顶部误判成出清区。
    """
    win = bars[-VWAP_WIN:] if len(bars) >= VWAP_WIN else bars
    v = vwap(win)
    spot = bars[-1]["c"]
    if not v or v <= 0:
        return 0.0, None
    ratio = spot / v
    dev = abs(ratio - 1.0)
    if ratio > 1.0:
        dev *= 0.9
    s = piecewise(dev, [(0.05, 1.0), (0.20, 0.0), (0.40, -1.0), (0.60, -1.0)])

    # 区间位置封顶：高位横盘同样「贴近成本」，但那是共识顶部不是出清，不得给正分
    hi = max(b["h"] for b in win)
    lo = min(b["l"] for b in win)
    pos = (spot - lo) / (hi - lo) if hi > lo else 0.5
    if pos > 0.60 and s > 0:
        s = 0.0
    if pos > 0.85:
        s = min(s, -0.5)

    # 成本仍在快速下移（60 日跌超 10%）时，正分按比例压缩，避免「正在崩」被读成「已换手」
    if s > 0 and len(bars) >= VWAP_WIN + 60:
        v_prev = vwap(bars[-VWAP_WIN - 60:-60])
        if v_prev and v_prev > 0:
            drift = v / v_prev - 1.0
            if drift < -0.10:
                s *= max(0.0, 1.0 + (drift + 0.10) / 0.20)
    return s, ratio


def e2_score(bars):
    """量能衰竭：20 日均量 / 120 日均量。放量 -> 负。"""
    s20, s120 = avg_vol(bars, SHRINK_SHORT), avg_vol(bars, SHRINK_LONG)
    if not s20 or not s120 or s120 <= 0:
        return 0.0, None
    ratio = s20 / s120
    s = piecewise(ratio, [(0.40, 1.0), (0.50, 1.0), (1.00, -0.5), (1.20, -1.0)])
    return s, ratio


def e3_score(buy_ratio=None, tp_premium=None, explicit=None):
    """卖方一致度：评级越一致看多、目标价溢价越高 -> 越负。"""
    if explicit is not None:
        return clamp(float(explicit), -1.0, 1.0), float(explicit)
    if buy_ratio is None:
        return 0.0, None
    base = -(buy_ratio - 0.5) * 2.0          # 全 Buy -> -1，五五开 -> 0，全 Sell -> +1
    if base < 0 and tp_premium is not None:
        k = clamp(tp_premium / 1.0, 0.0, 1.0)  # 溢价 100% 时放大到满
        base *= (0.6 + 0.4 * k)
    return clamp(base, -1.0, 1.0), base


def e4_score(bars):
    """波动收敛：HV10 / HV60。加速 -> 负。"""
    a, b = hv(bars, 10), hv(bars, 60)
    if not a or not b or b <= 0:
        return 0.0, None
    ratio = a / b
    s = piecewise(ratio, [(0.50, 1.0), (0.70, 1.0), (1.20, -1.0), (1.50, -1.0)])
    return s, ratio


# ---------- 三个 P 子项 ----------
def p1_score(iv30, hv20, hv60):
    """保险贵贱：IV30 / sqrt(HV20*HV60)。便宜 -> 正。"""
    if iv30 is None:
        return 0.0, None
    parts = [x for x in (hv20, hv60) if x]
    if not parts:
        return 0.0, None
    hv_geo = math.sqrt(parts[0] * parts[-1])
    if hv_geo <= 0:
        return 0.0, None
    ratio = iv30 / hv_geo
    s = piecewise(ratio, [(0.50, 1.0), (0.70, 1.0), (1.00, 0.0), (1.30, -1.0)])
    return s, ratio


def p2_score(skew):
    """skew：put IV - call IV。倒挂（负）-> 需求在 upside -> 正。"""
    if skew is None:
        return 0.0, None
    s = piecewise(skew, [(-10.0, 1.0), (-5.0, 1.0), (5.0, -1.0), (10.0, -1.0)])
    return s, skew


def p3_score(iv_front, iv_back):
    """期限结构：前端 IV / 后端 IV。倒挂（前端贵）-> 近期事件已定价 -> 负。"""
    if not iv_front or not iv_back or iv_back <= 0:
        return 0.0, None
    ratio = iv_front / iv_back
    s = piecewise(ratio, [(0.80, 1.0), (1.00, 0.0), (1.20, -0.6), (1.50, -1.0)])
    return s, ratio


# ---------- 合成 ----------
def compute(bars, args):
    spot = bars[-1]["c"]
    hv20, hv60 = hv(bars, 20), hv(bars, 60)

    s_e1, r_e1 = e1_score(bars)
    s_e2, r_e2 = e2_score(bars)
    s_e3, r_e3 = e3_score(args.buy_ratio, args.tp_premium, args.e3)
    s_e4, r_e4 = e4_score(bars)

    s_p1, r_p1 = p1_score(args.iv30, hv20, hv60)
    s_p2, r_p2 = p2_score(args.skew)
    s_p3, r_p3 = p3_score(args.iv_front, args.iv_back)

    e_raw = sum(W_E[k] * v for k, v in zip(("e1", "e2", "e3", "e4"), (s_e1, s_e2, s_e3, s_e4)))
    p_raw = sum(W_P[k] * v for k, v in zip(("p1", "p2", "p3"), (s_p1, s_p2, s_p3)))

    E = clamp(2.0 * e_raw, -2.0, 2.0)
    P = clamp(2.0 * p_raw, -2.0, 2.0)

    x = CX + (E / 2.0) * HALF_X
    y = CY + (P / 2.0) * HALF_Y

    e_cov = sum(1 for v in (r_e1, r_e2, r_e3, r_e4) if v is not None)
    p_cov = sum(1 for v in (r_p1, r_p2, r_p3) if v is not None)

    # 缺数据不等于中性：某一轴一个子项都没有时，直接拒绝判定，不要把 0 读成"居中"
    if e_cov == 0 or p_cov == 0:
        miss = "纵轴" if p_cov == 0 else "横轴"
        quad = "无法定位（%s缺数据）" % miss
        action = "补齐 IV / skew / 期限结构后再判定，缺数据不等于中性"
        dead = False
    elif abs(E) < DEADZONE and abs(P) < DEADZONE:
        quad, action = "噪声区", "坐标不提供信号，按四维总分处理"
        dead = True
    elif E < 0 and P < 0:
        quad, action = "左上：一致乐观 + 保险贵", "拥挤顶部：减仓或买保险"
        dead = False
    elif E >= 0 and P < 0:
        quad, action = "右上：一致悲观 + 保险贵", "恐慌高峰：等 IV 回落再买"
        dead = False
    elif E < 0 and P >= 0:
        quad, action = "左下：一致乐观 + 保险便宜", "买凸性，不买股票"
        dead = False
    else:
        quad, action = "右下：一致悲观 + 保险便宜", "教科书底部：买股票"
        dead = False

    coverage = "%d/%d" % (e_cov + p_cov, 7)

    return {
        "symbol": args.symbol,
        "date": args.date or bars[-1]["d"],
        "spot": spot,
        "hv20": hv20,
        "hv60": hv60,
        "E": {
            "total": round(E, 2),
            "raw_weighted": round(e_raw, 3),
            "subs": {
                "e1": {"score": round(s_e1, 2), "input": None if r_e1 is None else round(r_e1, 3),
                       "weight": W_E["e1"], "desc": "现价/VWAP120"},
                "e2": {"score": round(s_e2, 2), "input": None if r_e2 is None else round(r_e2, 3),
                       "weight": W_E["e2"], "desc": "20日均量/120日均量"},
                "e3": {"score": round(s_e3, 2), "input": None if r_e3 is None else round(r_e3, 3),
                       "weight": W_E["e3"], "desc": "卖方一致度"},
                "e4": {"score": round(s_e4, 2), "input": None if r_e4 is None else round(r_e4, 3),
                       "weight": W_E["e4"], "desc": "HV10/HV60"},
            },
        },
        "P": {
            "total": round(P, 2),
            "raw_weighted": round(p_raw, 3),
            "subs": {
                "p1": {"score": round(s_p1, 2), "input": None if r_p1 is None else round(r_p1, 3),
                       "weight": W_P["p1"], "desc": "IV30/sqrt(HV20*HV60)"},
                "p2": {"score": round(s_p2, 2), "input": None if r_p2 is None else round(r_p2, 3),
                       "weight": W_P["p2"], "desc": "25Δ skew"},
                "p3": {"score": round(s_p3, 2), "input": None if r_p3 is None else round(r_p3, 3),
                       "weight": W_P["p3"], "desc": "IV7d/IV77d"},
            },
        },
        "coord": {"x": round(x, 1), "y": round(y, 1)},
        "quadrant": quad,
        "action": action,
        "deadzone": dead,
        "axis_status": {"E": "%d/4" % e_cov, "P": "%d/3" % p_cov},
        "coverage": coverage,
    }


def trace(bars, args, n):
    """部分轨迹：只重算 E1/E2/E4，E3 与 P 全部冻结在当前值。
    窗口取最后 n*5 根，均匀采样，避免把一年的变化压成一条直线。"""
    cur = compute(bars, args)
    frozen_e3 = cur["E"]["subs"]["e3"]["score"]
    P = cur["P"]["total"]
    start = max(VWAP_WIN, 61)
    end = len(bars) - 1
    window = min(n * 5, end - start)
    if window < 2:
        return []
    step = max(1, window // max(n, 1))
    idxs = [end - window + i for i in range(0, window + 1, step)][-n:]
    if not idxs or idxs[-1] != end:
        idxs.append(end)
    pts = []
    for i in idxs:
        seg = bars[: i + 1]
        s1, _ = e1_score(seg)
        s2, _ = e2_score(seg)
        s4, _ = e4_score(seg)
        e_raw = W_E["e1"] * s1 + W_E["e2"] * s2 + W_E["e3"] * frozen_e3 + W_E["e4"] * s4
        E = clamp(2.0 * e_raw, -2.0, 2.0)
        pts.append({
            "date": seg[-1]["d"],
            "x": round(CX + (E / 2.0) * HALF_X, 1),
            "y": round(CY + (P / 2.0) * HALF_Y, 1),
            "E": round(E, 2),
        })
    return pts


# ---------- 渲染 ----------
def render_svg(res, tr, tpl_path):
    with io.open(tpl_path, "r", encoding="utf-8") as fh:
        tpl = fh.read()

    x, y = res["coord"]["x"], res["coord"]["y"]
    quad = res["quadrant"]

    # 高亮框
    cells = {"左上": (60, 58), "右上": (350, 58), "左下": (60, 206), "右下": (350, 206)}
    key = quad[:2] if quad[:2] in cells else None
    if key and not res["deadzone"]:
        hx, hy = cells[key]
        hl = ('<rect x="%d" y="%d" width="290" height="148" fill="none" '
              'stroke="#1D9E75" stroke-width="1.5"/>' % (hx, hy))
    else:
        hl = ""

    if tr and len(tr) >= 2:
        pts = " ".join("%.1f,%.1f" % (p["x"], p["y"]) for p in tr)
        trace_path = ('<polyline points="%s" fill="none" stroke="#888780" '
                      'stroke-width="1" stroke-opacity="0.55" '
                      'stroke-dasharray="3 3"/>' % pts)
        dots = "".join('<circle cx="%.1f" cy="%.1f" r="1.8" fill="#888780" fill-opacity="0.5"/>'
                       % (p["x"], p["y"]) for p in tr[:-1])
    else:
        trace_path, dots = "", ""

    # 标签避开格内说明文字：统一放点的下方；靠近右边界时改用右对齐
    if x > 560:
        tx, anchor = x - 12, "end"
    else:
        tx, anchor = x + 12, "start"
    ty = y + 20 if y > 200 else y - 12

    marker = (
        '<circle cx="%.1f" cy="%.1f" r="7" fill="#1D9E75" fill-opacity="0.22"/>'
        '<circle cx="%.1f" cy="%.1f" r="3.6" fill="#1D9E75"/>'
        '<text x="%.1f" y="%.1f" font-size="11.5" font-weight="500" text-anchor="%s" '
        'fill="var(--color-text-primary, #1c1e21)">%s</text>'
        % (x, y, x, y, tx, ty, anchor, res["symbol"])
    )

    rep = {
        "{{TRACE_PATH}}": trace_path,
        "{{TRACE_DOTS}}": dots,
        "{{HIGHLIGHT}}": hl,
        "{{MARKER}}": marker,
        "{{E_VALUE}}": "%+.2f" % res["E"]["total"],
        "{{P_VALUE}}": "%+.2f" % res["P"]["total"],
        "{{SYMBOL}}": res["symbol"],
        "{{DATE}}": str(res["date"]),
        "{{ACTION}}": res["action"],
        "{{COVERAGE}}": res["coverage"],
    }
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    return tpl


# ---------- 输出 ----------
def print_report(res, tr):
    print("=" * 62)
    print("二维定位矩阵  %s  @ %s   现价 %.2f" % (res["symbol"], res["date"], res["spot"]))
    print("=" * 62)
    print("HV20 %.1f%%   HV60 %.1f%%   数据覆盖 %s"
          % (res["hv20"] or 0, res["hv60"] or 0, res["coverage"]))
    print()
    print("横轴 E（现货预期出清度）= %+.2f   [负=一致乐观/未出清，正=一致悲观/已出清]"
          % res["E"]["total"])
    for k in ("e1", "e2", "e3", "e4"):
        s = res["E"]["subs"][k]
        inp = "n/a" if s["input"] is None else ("%.3f" % s["input"])
        print("   %s  %-22s 输入 %-8s 得分 %+.2f  权重 %.0f%%"
              % (k.upper(), s["desc"], inp, s["score"], s["weight"] * 100))
    print()
    print("纵轴 P（期权定价出清度）= %+.2f   [负=保险贵/未出清，正=保险便宜/已出清]"
          % res["P"]["total"])
    for k in ("p1", "p2", "p3"):
        s = res["P"]["subs"][k]
        inp = "n/a" if s["input"] is None else ("%.3f" % s["input"])
        print("   %s  %-22s 输入 %-8s 得分 %+.2f  权重 %.0f%%"
              % (k.upper(), s["desc"], inp, s["score"], s["weight"] * 100))
    print()
    print("坐标 (%.0f, %.0f)   ->   %s" % (res["coord"]["x"], res["coord"]["y"], res["quadrant"]))
    print("建议：%s" % res["action"])
    if res["deadzone"]:
        print("注意：落在噪声区（|E|<%.1f 且 |P|<%.1f），矩阵不提供信号。" % (DEADZONE, DEADZONE))
    if tr:
        print()
        print("部分轨迹（近 %d 个采样点，仅 E1/E2/E4 随时间变化）：" % len(tr))
        for p in tr:
            print("   %s  E=%+.2f  (%.0f, %.0f)" % (p["date"], p["E"], p["x"], p["y"]))
    print()


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    default_tpl = os.path.join(here, "..", "assets", "quadrant-template.svg")

    ap = argparse.ArgumentParser(description="二维定位矩阵：现货预期出清度 x 期权定价出清度")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("calc", help="计算坐标并可选渲染")
    p.add_argument("--bars", required=True, help="日线文件（CSV 或 JSON）")
    p.add_argument("--symbol", default="TICKER")
    p.add_argument("--date", default=None)
    p.add_argument("--buy-ratio", type=float, default=None, help="Buy 评级占比 0..1")
    p.add_argument("--tp-premium", type=float, default=None, help="目标价相对现价溢价，0.5=50%%")
    p.add_argument("--e3", type=float, default=None, help="直接指定 E3 得分 -1..+1")
    p.add_argument("--iv30", type=float, default=None, help="30 天 ATM IV（百分数，如 95）")
    p.add_argument("--skew", type=float, default=None, help="25Δ put IV - call IV（百分点）")
    p.add_argument("--iv-front", type=float, default=None, help="近月 IV（如 7 天）")
    p.add_argument("--iv-back", type=float, default=None, help="远月 IV（如 77 天）")
    p.add_argument("--trace", type=int, default=0, help="轨迹采样点数，0 关闭")
    p.add_argument("--svg", default=None, help="输出 SVG 路径")
    p.add_argument("--out", default=None, help="输出 JSON 路径")
    p.add_argument("--template", default=default_tpl)

    args = ap.parse_args(argv)
    if args.cmd != "calc":
        ap.print_help()
        return 1

    bars = load_bars(args.bars)
    if len(bars) < 30:
        print("错误：日线样本不足（%d 根），至少需要 30 根。" % len(bars), file=sys.stderr)
        return 2

    res = compute(bars, args)
    tr = trace(bars, args, args.trace) if args.trace else []
    print_report(res, tr)

    if args.out:
        with io.open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"result": res, "trace": tr}, fh, ensure_ascii=False, indent=2)
        print("JSON -> %s" % args.out)

    if args.svg:
        svg = render_svg(res, tr, args.template)
        with io.open(args.svg, "w", encoding="utf-8") as fh:
            fh.write(svg)
        print("SVG  -> %s" % args.svg)

    return 0


if __name__ == "__main__":
    sys.exit(main())
