#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一夜持股法 - A股尾盘筛股脚本
================================
数据来源（全部是公开免费行情接口，无需 token、无需券商账号）：
  1. 新浪 Market_Center.getHQNodeData  - 全市场涨幅榜
     字段：涨幅 changepercent、换手 turnoverratio、总市值 mktcap(万元)、
           流通市值 nmc(万元)、开/高/低/收、成交量/成交额
     注意：这个接口不给量比。
  2. 腾讯 qt.gtimg.cn/q=...  - 补量比（返回第 49 个 ~ 分隔字段）
     编码 GBK，分批 80 只查一次。
  3. 新浪 CN_MarketData.getKLineData - 日 K 线（不用腾讯 fqkline，
     它在这台机器上跑几只后就 501）
     用来核对：均线多头、成交量趋势、近20日有无涨停
  4. 腾讯 web.ifzq.gtimg.cn/appstock/app/minute/query
     - 当日分时（时间 价格 累计成交量 累计成交额），用来算分时均价线 VWAP，
       核对：全天在均价线上方、14:30 创当日新高后回踩均价线不破
     注意：分时成交量单位因板块而异，主板是“手”，科创板是“股”，
     脚本里按价格自适应选 VWAP = 成交额/成交量 或 /100，指数不算 VWAP。

筛选标准（按之前学的 8 步，杨永星严格版为主板）：
  前置：大盘（上证）分时在 14:30 前后不是下跌趋势，否则直接空仓。
        这里用近似判断：14:30 上证价 > 13:00 价 且 > 11:30 价，
        不是精确的 5 分钟 K 线，只能作参考（指数分时没有可靠的 VWAP）。
  1. 涨幅 3% ~ 5%
  2. 量比 > 1
  3. 换手率 5% ~ 10%
  4. 流通市值 50 ~ 200 亿（严格版用总市值 <200 亿也行，见 --cap-mode）
  5. 成交量持续放大（近 5 日量能总体向上，今日量 > 近 5 日均量）
  6. K 线在均线上方、均线多头（收盘 > MA5 > MA10 > MA20，允许小偏差）
  7. 分时全天在均价线上方、强于大盘（>=80% 分钟价 > VWAP）
  8. 入场点：14:30 左右创当日新高，随后回踩分时均价线但未有效跌破
     （收盘后复盘时：14:30 价接近当日最高，且收盘价未跌破 VWAP）
  附加（杨版）：近 20 个交易日内出现过涨停（主板按 >=9.5% 算）

用法：
  python3 screen.py                      # 现在就筛一遍（盘中在 14:30 后跑最准）
  python3 screen.py --out out.csv        # 结果写 CSV
  python3 screen.py --relaxed            # 放宽到创业板/科创板（不建议，严格版才用）
  python3 screen.py --no-kline --no-minute   # 只做前 4 步量化筛，速度快
  python3 screen.py --top 20             # K 线/分时只核对前 20 名

注意：
  - 东方财富 push2 接口在这台机器上返回 502，所以没用它，改用新浪+腾讯。
  - 盘后跑：数据是收盘价，14:30 的“当时”快照已不可得，只能复盘，
    不能当成第二天的买入信号。实战请在交易日 14:30-14:50 跑。
  - 这只是教学筛股工具，不是投资建议。
"""
import argparse
import csv
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
SINA_LIST_URL = (
    "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1"
    "&node=hs_a&symbol=&_s_r_a=init"
)
TENCENT_Q_URL = "https://qt.gtimg.cn/q={codes}"
SINA_KLINE_URL = (
    "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol={code}&scale=240&ma=no&datalen={n}"
)
TENCENT_KLINE_URL = (
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    "?param={code},day,,,{n},qfq"
)
TENCENT_MINUTE_URL = (
    "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={code}"
)


def http_get(url, headers=None, timeout=15, encoding="utf-8"):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return raw.decode(encoding, errors="ignore")


def fetch_all_sina():
    """拉全市场 A 股（hs_a），返回 list[dict]。"""
    out = []
    page = 1
    while True:
        url = SINA_LIST_URL.format(page=page)
        data = None
        for attempt in range(3):
            try:
                data = json.loads(http_get(url, timeout=20))
                break
            except Exception as e:
                print(f"[warn] 新浪第 {page} 页拉取失败（第 {attempt+1} 次）: {e}", file=sys.stderr)
                time.sleep(1 + attempt)
        if not data:
            break
        out.extend(data)
        if len(data) < 100:
            break
        page += 1
        if page > 80:  # 安全上限，约 8000 只
            break
        time.sleep(0.05)
    return out


def is_main_board(symbol):
    # 严格版只留沪深主板：sh600/601/603/605、sz000/001/002/003
    # sh688 是科创板、sz300/301 是创业板、bj92 是北交所，都要排除
    if symbol.startswith("sh60"):
        return True
    if symbol.startswith("sz00"):
        return True
    return False


def to_tencent_code(symbol):
    # sh601360 -> sh601360, sz002049 -> sz002049（腾讯就是这个格式）
    return symbol


def fetch_liangbi(codes):
    """腾讯批量查量比，codes 是 ['sh601360', ...]，返回 {code: 量比 float}。"""
    result = {}
    for i in range(0, len(codes), 80):
        batch = codes[i : i + 80]
        url = TENCENT_Q_URL.format(codes=",".join(batch))
        try:
            text = http_get(url, encoding="gbk")
        except Exception as e:
            print(f"[warn] 腾讯量比批次失败: {e}", file=sys.stderr)
            continue
        for line in text.splitlines():
            # v_sh601360="1~三六零~601360~8.60~...~1.91~...";
            if '="' not in line:
                continue
            left, right = line.split('="', 1)
            code = left[2:]  # v_sh601360 -> sh601360
            fields = right.strip().rstrip('";').split("~")
            try:
                # 第 49 个字段（下标 49）是量比，见实测
                result[code] = float(fields[49])
            except Exception:
                pass
        time.sleep(0.1)
    return result


def fetch_kline(code, n=30):
    """日 K 线，优先新浪（稳定），腾讯 fqkline 作备用。
    返回 [(date, open, close, high, low, volume), ...]。"""
    # 新浪：symbol 要带市场前缀，如 sz002670 / sh600343
    sina_code = code
    url = SINA_KLINE_URL.format(code=sina_code, n=n)
    try:
        data = json.loads(
            http_get(url, headers={"Referer": "https://finance.sina.com.cn/"})
        )
        if not isinstance(data, list):
            raise ValueError(f"新浪K线返回非列表: {str(data)[:120]}")
        out = []
        for r in data:
            out.append((r["day"], float(r["open"]), float(r["close"]),
                        float(r["high"]), float(r["low"]), float(r["volume"])))
        if len(out) >= 5:
            return out
    except Exception as e:
        print(f"[warn] {code} 新浪K线失败: {e}", file=sys.stderr)
    # 备用：腾讯 fqkline（有时 501，只试一次）
    url = TENCENT_KLINE_URL.format(code=code, n=n)
    try:
        data = json.loads(
            http_get(url, headers={"Referer": "https://gu.qq.com/"})
        )
        rows = data["data"][code]["qfqday"]
        out = []
        for r in rows:
            out.append((r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
        return out
    except Exception as e:
        print(f"[warn] {code} K线失败: {e}", file=sys.stderr)
        return []


def fetch_minute(code):
    """腾讯分时，返回 [(HHMM, price, cum_vol, cum_amt), ...]。"""
    url = TENCENT_MINUTE_URL.format(code=code)
    try:
        data = json.loads(
            http_get(url, headers={"Referer": "https://gu.qq.com/"})
        )
    except Exception as e:
        print(f"[warn] {code} 分时失败: {e}", file=sys.stderr)
        return []
    try:
        rows = data["data"][code]["data"]["data"]
    except Exception:
        return []
    out = []
    for s in rows:
        parts = s.split()
        if len(parts) < 4:
            continue
        try:
            out.append((parts[0], float(parts[1]), float(parts[2]), float(parts[3])))
        except Exception:
            continue
    return out


def ma(values, n):
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def check_kline(rows):
    """返回 dict：均线多头、量能放大、近20日涨停。缺数据时为 None（未核实）。"""
    if len(rows) < 21:
        return {"ma_ok": None, "vol_ok": None, "limit_up_20d": None, "detail": "K线不足21日"}
    closes = [r[2] for r in rows]
    vols = [r[5] for r in rows]
    ma5, ma10, ma20 = ma(closes, 5), ma(closes, 10), ma(closes, 20)
    close = closes[-1]
    ma_ok = bool(close >= ma5 >= ma10 >= ma20) if None not in (ma5, ma10, ma20) else None
    # 量能：今日量 > 近5日（不含今日）均量，且近5日量能上涨天数 >=3
    avg5 = sum(vols[-6:-1]) / 5 if len(vols) >= 6 else None
    ups = sum(1 for i in range(len(vols) - 4, len(vols)) if vols[i] > vols[i - 1]) if len(vols) >= 5 else 0
    vol_ok = bool(avg5 and vols[-1] > avg5 and ups >= 2) if avg5 else None
    # 近20日涨停：任一日涨幅 >=9.5%（主板）
    limit = False
    for i in range(max(1, len(closes) - 20), len(closes)):
        if closes[i - 1] and (closes[i] / closes[i - 1] - 1) >= 0.095:
            limit = True
            break
    return {
        "ma_ok": ma_ok,
        "vol_ok": vol_ok,
        "limit_up_20d": limit,
        "detail": f"收{close:.2f} MA5 {ma5:.2f} MA10 {ma10:.2f} MA20 {ma20:.2f}",
    }


def _vwap(price, vol, amt):
    """分时均价线。主板成交量单位是手（VWAP=amt/vol/100），
    科创板是股（VWAP=amt/vol），按哪个更接近当时价自动选。"""
    if not vol or not amt:
        return None
    cands = [amt / vol, amt / vol / 100.0]
    return min(cands, key=lambda v: abs(v / price - 1) if price else 9e9)


def check_minute(rows):
    """返回 dict：分时在均价线上方比例、14:30 是否近高点、收盘是否破均价线。"""
    if len(rows) < 30:
        return {"vwap_ok": None, "entry_ok": None, "detail": "分时不足30分钟"}
    above = 0
    vwap_last = None
    for _, price, vol, amt in rows:
        vwap = _vwap(price, vol, amt)
        if vwap is None:
            continue
        vwap_last = vwap
        if price >= vwap:
            above += 1
    pct_above = above / len(rows)
    vwap_ok = pct_above >= 0.8
    # 14:30 前后的价：找 1430 那根，没有就找最接近的
    target = None
    for t, price, vol, amt in rows:
        if t >= "1430":
            target = (t, price)
            break
    if target is None:
        target = rows[-1][0], rows[-1][1]
    day_high = max(r[1] for r in rows)
    # 14:30 价离当日最高不超过 2%，且收盘价不低于 VWAP（未有效跌破）
    entry_ok = bool(target[1] >= day_high * 0.98 and rows[-1][1] >= (vwap_last or 0) * 0.995) if vwap_last else None
    return {
        "vwap_ok": vwap_ok,
        "entry_ok": entry_ok,
        "detail": f"在均价线上方 {pct_above:.0%}，14:30价 {target[1]:.2f}（当日最高 {day_high:.2f}），收盘 {rows[-1][1]:.2f} VWAP {vwap_last:.2f}",
    }


def market_check():
    """大盘前置近似判断：上证 14:30 价 > 13:00 价 且 > 11:30 价。
    指数分时没有可靠的 VWAP，所以不用 VWAP 判断。"""
    rows = fetch_minute("sh000001")
    if len(rows) < 30:
        return {"ok": None, "detail": "上证分时拉不到"}
    def price_at(t0):
        for t, p, *_ in rows:
            if t >= t0:
                return p
        return rows[-1][1]
    p1430, p1300, p1130 = price_at("1430"), price_at("1300"), price_at("1130")
    ok = bool(p1430 > p1300 and p1430 > p1130)
    return {
        "ok": ok,
        "detail": f"上证 11:30 {p1130:.2f} -> 13:00 {p1300:.2f} -> 14:30 {p1430:.2f}，{'上升' if ok else '不上升/震荡'}",
    }


def main():
    ap = argparse.ArgumentParser(description="一夜持股法 A股筛股")
    ap.add_argument("--out", default="", help="结果写到哪个 CSV 文件")
    ap.add_argument("--top", type=int, default=20, help="K线/分时只核对前 N 名（默认 20）")
    ap.add_argument("--relaxed", action="store_true", help="放宽到创业板/科创板/北交所")
    ap.add_argument("--cap-mode", choices=["circ", "total"], default="circ",
                    help="市值用流通市值 circ（默认）还是总市值 total")
    ap.add_argument("--no-kline", action="store_true", help="跳过 K 线核对（只做前 4 步）")
    ap.add_argument("--no-minute", action="store_true", help="跳过分时核对")
    args = ap.parse_args()

    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 开始拉全市场数据（新浪）…")
    all_stocks = fetch_all_sina()
    print(f"  拉到 {len(all_stocks)} 只")

    print("大盘前置检查（上证分时，近似判断）…")
    mkt = market_check()
    print(f"  {mkt['detail']}  -> {'通过' if mkt['ok'] else '不通过/未核实，严格版应空仓'}")

    # 第 1 步：涨幅 3-5%，先筛，再分主板/ST
    pool = []
    for s in all_stocks:
        try:
            chg = float(s.get("changepercent") or 0)
            turnover = float(s.get("turnoverratio") or 0)
            nmc_yi = float(s.get("nmc") or 0) / 10000.0      # 流通市值，万元 -> 亿元
            mktcap_yi = float(s.get("mktcap") or 0) / 10000.0
        except Exception:
            continue
        symbol = s.get("symbol", "")
        name = s.get("name", "")
        if "ST" in name or "退" in name:
            continue
        if not args.relaxed and not is_main_board(symbol):
            continue
        if not (3.0 <= chg <= 5.0):
            continue
        pool.append({
            "code": symbol, "name": name, "price": float(s.get("trade") or 0),
            "chg": chg, "turnover": turnover, "nmc_yi": nmc_yi,
            "mktcap_yi": mktcap_yi, "open": float(s.get("open") or 0),
            "high": float(s.get("high") or 0), "low": float(s.get("low") or 0),
            "volume": s.get("volume"), "amount": s.get("amount"),
        })
    print(f"涨幅 3-5%（{'放宽' if args.relaxed else '仅主板'}、去 ST 后）：{len(pool)} 只")

    # 第 3、4 步：换手 5-10%、流通市值 50-200 亿
    pool2 = []
    for p in pool:
        cap = p["nmc_yi"] if args.cap_mode == "circ" else p["mktcap_yi"]
        p["cap_yi"] = cap
        p["turnover_ok"] = 5.0 <= p["turnover"] <= 10.0
        p["cap_ok"] = 50.0 <= cap <= 200.0
        if p["turnover_ok"] and p["cap_ok"]:
            pool2.append(p)
    print(f"再过换手 5-10% + 市值 50-200 亿：{len(pool2)} 只")

    # 第 2 步：量比 > 1（腾讯补）
    codes = [p["code"] for p in pool2]
    lb = fetch_liangbi(codes) if codes else {}
    pool3 = []
    for p in pool2:
        p["liangbi"] = lb.get(p["code"])
        p["liangbi_ok"] = bool(p["liangbi"] is not None and p["liangbi"] > 1)
        if p["liangbi_ok"]:
            pool3.append(p)
    print(f"再过量比 > 1：{len(pool3)} 只（量比拉不到的算未通过）")
    pool3.sort(key=lambda x: -x["chg"])

    # 第 5-8 步：K 线 + 分时，只核对前 N 名
    rows_out = []
    for i, p in enumerate(pool3[: args.top] if not (args.no_kline and args.no_minute) else pool3):
        p["ma_ok"] = p["vol_ok"] = p["limit_up_20d"] = None
        p["vwap_ok"] = p["entry_ok"] = None
        p["kline_detail"] = p["minute_detail"] = ""
        if not args.no_kline:
            k = check_kline(fetch_kline(p["code"], 30))
            p.update({k2: k[k2] for k2 in ("ma_ok", "vol_ok", "limit_up_20d")})
            p["kline_detail"] = k["detail"]
            time.sleep(0.15)
        if not args.no_minute:
            m = check_minute(fetch_minute(p["code"]))
            p.update({k2: m[k2] for k2 in ("vwap_ok", "entry_ok")})
            p["minute_detail"] = m["detail"]
            time.sleep(0.15)
        #  verdict
        checks = [p["liangbi_ok"], p["turnover_ok"], p["cap_ok"],
                  p["ma_ok"], p["vol_ok"], p["vwap_ok"], p["entry_ok"]]
        known = [c for c in checks if c is not None]
        p["verdict"] = "完全通过" if known and all(known) and len(known) == len(checks) else (
            "接近（有未通过/未核实项）" if any(c is False for c in checks) or any(c is None for c in checks) else "未通过")
        rows_out.append(p)
        print(f"  {i+1}. {p['name']} {p['code']} +{p['chg']:.2f}% 量比{p['liangbi']} "
              f"换手{p['turnover']:.2f}% 市值{p['cap_yi']:.1f}亿 -> {p['verdict']}")

    # 没做 K 线/分时的，补进结果表（verdict 按前 4 步）
    if args.no_kline and args.no_minute:
        rows_out = pool3
        for p in rows_out:
            p["verdict"] = "前4步通过（K线/分时未核对）"
            p.setdefault("ma_ok", None); p.setdefault("vol_ok", None)
            p.setdefault("limit_up_20d", None); p.setdefault("vwap_ok", None)
            p.setdefault("entry_ok", None); p.setdefault("kline_detail", "")
            p.setdefault("minute_detail", "")

    if args.out:
        fields = ["code", "name", "price", "chg", "liangbi", "turnover", "cap_yi",
                  "nmc_yi", "mktcap_yi", "verdict", "ma_ok", "vol_ok", "limit_up_20d",
                  "vwap_ok", "entry_ok", "kline_detail", "minute_detail"]
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            for p in rows_out:
                w.writerow(p)
        print(f"结果已写到 {args.out}（{len(rows_out)} 行）")

    print()
    print(f"结论：大盘前置{'通过' if mkt['ok'] else '不通过/未核实'}；"
          f"前 4 步通过 {len(pool3)} 只；"
          f"其中完全通过 K 线+分时核对的 "
          f"{sum(1 for p in rows_out if p.get('verdict') == '完全通过')} 只。")
    if not mkt["ok"]:
        print("提醒：大盘前置不通过时，严格版应空仓，上面只是复盘/教学筛股，不是买入信号。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
