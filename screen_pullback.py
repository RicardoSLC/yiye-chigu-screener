#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
涨停回马枪 - A股筛股脚本
========================
规则见 strategies/limit_up_pullback.md，全部条件满足才入选。

数据来源（公开免费行情接口，无需 token、无需券商账号）：
  1. 新浪 Market_Center.getHQNodeData - 全市场涨幅榜，先筛出今天涨幅 >=2% 的候选，
     再逐只查 K 线，避免全市场 5500 只逐只查 K 线太慢。
  2. 新浪 CN_MarketData.getKLineData - 日 K 线（近 30 日），用来找涨停日、
     算回调不破位、回调缩量、今天放量。

用法：
  python3 screen_pullback.py                 # 今天收盘后复盘
  python3 screen_pullback.py --out out.csv   # 结果写 CSV
  python3 screen_pullback.py --limit 100     # 只核对涨幅前 100 名候选
  python3 screen_pullback.py --no-ma         # 不要求收盘价 >= MA5

注意：这只是教学筛股工具，不是投资建议。信号出现不代表明天会涨，
请先回测、控制仓位。
"""
import argparse
import csv
import json
import sys
import time
import urllib.request
from datetime import datetime

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
SINA_LIST_URL = (
    "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1"
    "&node=hs_a&symbol=&_s_r_a=init"
)
SINA_KLINE_URL = (
    "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol={code}&scale=240&ma=no&datalen={n}"
)


def http_get(url, headers=None, timeout=15, encoding="utf-8"):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(encoding, errors="ignore")


def fetch_all_sina():
    out, page = [], 1
    while True:
        data = None
        for attempt in range(3):
            try:
                data = json.loads(http_get(SINA_LIST_URL.format(page=page), timeout=20))
                break
            except Exception as e:
                print(f"[warn] 新浪第 {page} 页失败（第 {attempt+1} 次）: {e}", file=sys.stderr)
                time.sleep(1 + attempt)
        if not data:
            break
        out.extend(data)
        if len(data) < 100 or page > 80:
            break
        page += 1
        time.sleep(0.05)
    return out


def is_main_board(symbol):
    return symbol.startswith("sh60") or symbol.startswith("sz00")


def fetch_kline(code, n=30):
    """返回 [(date, open, close, high, low, volume), ...]，失败返回 []。"""
    url = SINA_KLINE_URL.format(code=code, n=n)
    try:
        data = json.loads(http_get(url, headers={"Referer": "https://finance.sina.com.cn/"}))
        if not isinstance(data, list):
            return []
        return [(r["day"], float(r["open"]), float(r["close"]),
                 float(r["high"]), float(r["low"]), float(r["volume"])) for r in data]
    except Exception as e:
        print(f"[warn] {code} K线失败: {e}", file=sys.stderr)
        return []


def ma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def check_pullback(rows):
    """rows 是按日期升序的日 K 线，最后一个是今天。
    返回 (通过?, 原因 dict)。"""
    if len(rows) < 12:
        return False, {"reason": "K线不足12日"}
    closes = [r[2] for r in rows]
    vols = [r[5] for r in rows]
    lows = [r[4] for r in rows]
    # 今天：涨幅 >=2%，量 >= 昨天 1.5 倍
    today_chg = closes[-1] / closes[-2] - 1 if closes[-2] else 0
    if today_chg < 0.02:
        return False, {"reason": f"今天涨幅 {today_chg:.2%} < 2%"}
    if not (vols[-1] >= vols[-2] * 1.5):
        return False, {"reason": f"今天量 {vols[-1]:.0f} < 昨天 1.5 倍"}
    # 找涨停日：2-10 个交易日前，涨幅 >=9.5%，取最近的一个
    limit_idx = None
    for i in range(len(closes) - 2, max(0, len(closes) - 11), -1):
        if closes[i - 1] and closes[i] / closes[i - 1] - 1 >= 0.095:
            limit_idx = i
            break
    if limit_idx is None:
        return False, {"reason": "近10日无涨停"}
    limit_close, limit_vol = closes[limit_idx], vols[limit_idx]
    # 回调：涨停日之后、今天之前，最低价 >= 涨停收盘 x 95%，最大量 < 涨停量 x 0.5
    pullback_lows = lows[limit_idx + 1:-1]
    pullback_vols = vols[limit_idx + 1:-1]
    if not pullback_lows:
        return False, {"reason": "涨停就是昨天，无回调期"}
    min_low = min(pullback_lows)
    max_vol = max(pullback_vols)
    if min_low < limit_close * 0.95:
        return False, {"reason": f"回调破位：最低 {min_low:.2f} < 涨停收盘 {limit_close:.2f}x95%"}
    if max_vol >= limit_vol * 0.5:
        return False, {"reason": f"回调未缩量：最大量 {max_vol:.0f} >= 涨停量一半"}
    return True, {
        "limit_date": rows[limit_idx][0],
        "limit_close": limit_close,
        "days_since_limit": len(closes) - 1 - limit_idx,
        "min_low": min_low,
        "max_pullback_vol": max_vol,
        "limit_vol": limit_vol,
        "today_chg": today_chg,
        "vol_ratio": vols[-1] / vols[-2] if vols[-2] else None,
    }


def main():
    ap = argparse.ArgumentParser(description="涨停回马枪 A股筛股")
    ap.add_argument("--out", default="", help="结果写到哪个 CSV 文件")
    ap.add_argument("--limit", type=int, default=200, help="只核对涨幅前 N 名候选（默认 200）")
    ap.add_argument("--no-ma", action="store_true", help="不要求收盘价 >= MA5")
    args = ap.parse_args()

    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 开始拉全市场数据（新浪）…")
    all_stocks = fetch_all_sina()
    print(f"  拉到 {len(all_stocks)} 只")

    # 预筛：主板、去 ST、今天涨幅 >=2%
    pool = []
    for s in all_stocks:
        try:
            chg = float(s.get("changepercent") or 0)
        except Exception:
            continue
        symbol, name = s.get("symbol", ""), s.get("name", "")
        if "ST" in name or "退" in name:
            continue
        if not is_main_board(symbol):
            continue
        if chg < 2.0:
            continue
        pool.append({"code": symbol, "name": name, "price": float(s.get("trade") or 0),
                     "chg": chg, "turnover": float(s.get("turnoverratio") or 0)})
    pool.sort(key=lambda x: -x["chg"])
    pool = pool[: args.limit]
    print(f"今天涨幅 >=2%（仅主板、去 ST，取前 {args.limit} 名）：{len(pool)} 只，逐只查 K 线…")

    rows_out = []
    for i, p in enumerate(pool):
        rows = fetch_kline(p["code"], 30)
        ok, info = check_pullback(rows)
        # MA5 加强项
        ma_ok = None
        if ok and not args.no_ma and len(rows) >= 5:
            closes = [r[2] for r in rows]
            ma5 = ma(closes, 5)
            ma_ok = bool(closes[-1] >= ma5) if ma5 else None
            if ma_ok is False:
                ok = False
                info = {"reason": f"收盘 {closes[-1]:.2f} < MA5 {ma5:.2f}"}
        p.update({"verdict": "完全通过" if ok else "未通过",
                  "ma5_ok": ma_ok, "detail": str(info)})
        if ok:
            p.update(info)
            rows_out.append(p)
            print(f"  {i+1}. {p['name']} {p['code']} +{p['chg']:.2f}% "
                  f"涨停日 {info['limit_date']}（{info['days_since_limit']}天前）"
                  f" 今天量比昨天 {info['vol_ratio']:.2f}x -> 完全通过")
        time.sleep(0.15)

    print()
    print(f"结论：候选 {len(pool)} 只，涨停回马枪完全通过 {len(rows_out)} 只。")
    if args.out:
        fields = ["code", "name", "price", "chg", "turnover", "verdict",
                  "limit_date", "days_since_limit", "limit_close", "ma5_ok", "detail"]
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            for p in rows_out:
                w.writerow(p)
        print(f"结果已写到 {args.out}（{len(rows_out)} 行）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
