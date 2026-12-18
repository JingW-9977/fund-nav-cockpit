#!/usr/bin/env python3
"""香港互认份额参照指数回测（只读）：登记参照指数之前，用历史数据说明该用哪个指数、要不要叠加汇率。

做法与页面估值同一口径：每个净值日的估算 = 映射到这一天的各场指数涨跌复利（非对冲再乘汇率变动），
与官方含息涨幅比较。估算只用到当天及以前的行情，没有需要训练的参数，所以不存在用未来数据的问题。
净值日取自份额自己的历史（只在沪深与香港都开市的日子出净值），某场行情映射到「不早于它的第一个
净值日」；一个净值日对应多场时照常复利并单独统计。

用法（联网，只读；目录、净值和分红表缓存写在数据目录的 hk_mutual/ 下，可用 --data-dir 另指一处）：
    .venv/bin/python scripts/mutual_anchor_probe.py 968998 --since 2025-01-01
    .venv/bin/python scripts/mutual_anchor_probe.py 968998 --candidates usNDX,usINX --json out.json

输出每个候选（指数 × 是否叠加汇率）的样本数、覆盖率、平均绝对误差、偏差、九成分位、最大误差，
以及「当作没涨没跌」「沿用上一日官方涨幅」两个简单基准的同窗读数。结果只是登记依据，
登记本身仍由管理员在页面或换锚脚本里完成。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from bisect import bisect_left, bisect_right
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 行情池里的真外盘指数在日线接口上的写法；境内与港股指数两边写法相同。
KLINE_SYMBOL = {"usINX": "us.INX", "usNDX": "us.NDX", "usDJI": "us.DJI", "usIXIC": "us.IXIC"}
FX_SECID = {"USDCNH": "133.USDCNH", "HKDCNH": "133.HKDCNH"}
DEFAULT_CANDIDATES = ("usNDX", "usINX", "usIXIC", "hkHSI", "hkHSTECH", "sh000300")


def official_returns(prices: dict, events) -> dict:
    """{净值日: 含息涨幅 %}。除息日把当日每份分红加回；第一个净值日没有前值，不出数。"""
    days = sorted(prices)
    bonus: dict = {}
    for ex, amount in events or ():
        index = bisect_left(days, ex)
        if 0 < index < len(days):
            bonus[days[index]] = bonus.get(days[index], Decimal(0)) + Decimal(str(amount))
    out = {}
    for previous, day in zip(days, days[1:]):
        base = Decimal(str(prices[previous]))
        out[day] = float(((Decimal(str(prices[day])) + bonus.get(day, 0)) / base - 1) * 100)
    return out


def session_estimates(nav_days, closes: dict, fx: dict | None = None) -> dict:
    """{净值日: (估算涨幅 %, 场次数)}。每场行情归到不早于它的第一个净值日，多场复利。

    ``closes`` 为 {行情日: 收盘价}；``fx`` 为 {日期: 汇率}，给了就把同期汇率变动乘进去。
    两个相邻净值日之间没有新行情（对应市场休市）时估算为 0、场次数 0。
    """
    nav_days = sorted(nav_days)
    sessions = sorted(closes)
    fx_days = sorted(fx) if fx else []

    def level(series, ordered, day):
        index = bisect_right(ordered, day)       # 不晚于这一天的最后一笔
        return series[ordered[index - 1]] if index else None

    out = {}
    for previous, day in zip(nav_days, nav_days[1:]):
        start, end = level(closes, sessions, previous), level(closes, sessions, day)
        if start is None or end is None or start <= 0:
            continue
        growth = end / start
        count = bisect_right(sessions, day) - bisect_right(sessions, previous)
        if fx:
            before, after = level(fx, fx_days, previous), level(fx, fx_days, day)
            if before is None or after is None or before <= 0:
                continue
            growth *= after / before
        out[day] = ((growth - 1) * 100, count)
    return out


def summarize(pairs) -> dict | None:
    """pairs = [(净值日, 估算, 官方)] → 样本数、平均绝对误差、偏差、九成分位和最大误差。"""
    if not pairs:
        return None
    errors = [(day, estimate - official) for day, estimate, official in pairs]
    ordered = sorted(abs(diff) for _day, diff in errors)
    worst = sorted(errors, key=lambda item: -abs(item[1]))[:5]
    return {
        "n": len(errors), "first": errors[0][0], "last": errors[-1][0],
        "mae": round(sum(ordered) / len(ordered), 4),
        "bias": round(sum(diff for _day, diff in errors) / len(errors), 4),
        "p90": round(ordered[min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1))))], 4),
        "max": round(ordered[-1], 4),
        "worst": [{"date": day, "error": round(diff, 4)} for day, diff in worst],
    }


def evaluate(prices, events, closes_by_anchor, fx_by_pair, *, since=None) -> dict:
    """纯计算入口：各候选与两个简单基准在同一批净值日上的读数。"""
    from core.valuation.constants import _ANCHOR_CURRENCY

    official = official_returns(prices, events)
    days = [day for day in sorted(official) if since is None or day >= since]
    report = {"nav_days": len(days), "candidates": {}, "baselines": {}}
    if not days:
        return report
    report["baselines"]["zero"] = summarize([(day, 0.0, official[day]) for day in days])
    all_days = sorted(official)
    echo = [(day, official[all_days[index - 1]], official[day])
            for index, day in enumerate(all_days) if index and day in set(days)]
    report["baselines"]["previous_official"] = summarize(echo)
    for anchor, closes in closes_by_anchor.items():
        pair = _ANCHOR_CURRENCY.get(anchor)
        variants = {"no_fx": None}
        if pair and fx_by_pair.get(pair):
            variants["with_fx"] = fx_by_pair[pair]
        for label, fx in variants.items():
            estimates = session_estimates(sorted(prices), closes, fx)
            pairs = [(day, estimates[day][0], official[day]) for day in days if day in estimates]
            entry = summarize(pairs)
            if entry is None:
                continue
            entry["coverage"] = round(len(pairs) / len(days), 4)
            single = [(day, estimates[day][0], official[day]) for day in days
                      if day in estimates and estimates[day][1] == 1]
            entry["single_session"] = {key: (summarize(single) or {}).get(key) for key in ("n", "mae", "bias")}
            entry["multi_session_days"] = sum(1 for day in days if day in estimates and estimates[day][1] > 1)
            report["candidates"][f"{anchor}:{label}"] = entry
    return report


def _fetch_kline(session, symbol, start, end):
    closes = {}
    year = int(start[:4])
    while year <= int(end[:4]):
        lo, hi = max(start, f"{year}-01-01"), min(end, f"{year + 1}-12-31")
        url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
               f"{symbol},day,{lo},{hi},640,qfq")
        data = session.get(url, timeout=10).json().get("data", {}).get(symbol, {})
        for row in data.get("day") or data.get("qfqday") or []:
            closes[row[0]] = float(row[2])
        year += 2
        time.sleep(0.4)
    return closes


def _fetch_fx(session, secid, start, end):
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {"secid": secid, "klt": 101, "fqt": 0, "beg": start.replace("-", ""), "end": end.replace("-", ""),
              "lmt": 4000, "fields1": "f1,f2,f3", "fields2": "f51,f53"}
    payload = session.get(url, params=params, headers={"Referer": "https://quote.eastmoney.com/"}, timeout=10).json()
    rows = (payload.get("data") or {}).get("klines") or []
    return {line.split(",")[0]: float(line.split(",")[1]) for line in rows}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("code")
    parser.add_argument("--candidates", default=",".join(DEFAULT_CANDIDATES))
    parser.add_argument("--since", default=None, help="只统计这一天及以后的净值日 YYYY-MM-DD")
    parser.add_argument("--json", default=None, help="把完整结果写到这个文件")
    parser.add_argument("--data-dir", default=None, help="目录与净值缓存改放这里，不碰运行中的数据目录")
    args = parser.parse_args(argv)

    from core import config, hk_mutual

    if args.data_dir:
        config.DATA_DIR = Path(args.data_dir)
    from core.data import FETCHER
    from core.valuation.constants import _ANCHOR_CURRENCY

    anchors = [item.strip() for item in args.candidates.split(",") if item.strip()]
    bad = [item for item in anchors if not config.is_valid_anchor(item)]
    if bad:
        print(f"不在行情池里的候选：{bad}", file=sys.stderr)
        return 2
    session = FETCHER.mutual_session
    row = hk_mutual.catalog(session).get(args.code)
    if not row:
        print("目录里没有这只人民币互认份额，或目录暂不可用", file=sys.stderr)
        return 2
    prices, stale = hk_mutual.history(session, args.code)
    if stale or len(prices) < 3:
        print("历史净值不完整，稍后重试", file=sys.stderr)
        return 3
    events = hk_mutual.dividends(session, row)
    if events is None:
        print("分红表取不到：按没有分红计算，除息日的读数会偏", file=sys.stderr)
    start, end = min(prices), date.today().isoformat()
    closes = {anchor: _fetch_kline(FETCHER.session, KLINE_SYMBOL.get(anchor, anchor), start, end) for anchor in anchors}
    pairs = {pair for anchor in anchors if (pair := _ANCHOR_CURRENCY.get(anchor))}
    fx = {pair: _fetch_fx(FETCHER.session, FX_SECID[pair], start, end) for pair in pairs if pair in FX_SECID}
    report = evaluate(prices, [(item[1], item[3]) for item in events or ()], closes, fx, since=args.since)
    report.update(code=args.code, share_class=hk_mutual.profile(row), since=args.since,
                  dividend_events=len(events or ()), dividend_table_available=events is not None)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{args.code} 净值日 {report['nav_days']} 个，分红事件 {report['dividend_events']} 次")
    for name, entry in report["baselines"].items():
        if entry:
            print(f"  基准 {name:<18} n={entry['n']:<5} 平均绝对误差 {entry['mae']:.4f} 偏差 {entry['bias']:+.4f}")
    for name, entry in sorted(report["candidates"].items(), key=lambda item: item[1]["mae"]):
        print(f"  候选 {name:<18} n={entry['n']:<5} 覆盖 {entry['coverage']:.1%} 平均绝对误差 {entry['mae']:.4f} "
              f"偏差 {entry['bias']:+.4f} 九成分位 {entry['p90']:.4f} 最大 {entry['max']:.4f} "
              f"多场日 {entry['multi_session_days']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
