#!/usr/bin/env python3
'离线回测:QDII 主锚 A(CN ETF 代理)vs B(真外盘指数+FX)谁更贴官净。纯读零写。'
import argparse
import json
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def _fnum(v):
    """上游数值 → 有限 float;不可转 / 非有限 / 超大整数 → None(v1.10.21 T42,本脚本不引 core)。"""
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None
_ALLOWED_HTTP_HOSTS = {"web.ifzq.gtimg.cn", "api.fund.eastmoney.com"}

# code: (名称, ETF 代理 qt, 外盘指数 qt(gtimg 历史线要带点), 汇率 qt)
FUNDS = {
    "016452": ("南方纳斯达克100A", "sh513100", "us.IXIC", "whUSDCNY"),
    "160213": ("国泰纳斯达克100", "sh513100", "us.IXIC", "whUSDCNY"),
    "539001": ("建信纳斯达克100A", "sh513100", "us.IXIC", "whUSDCNY"),
    "050025": ("博时标普500联接A", "sh513500", "us.INX", "whUSDCNY"),
}


def http_json(url, referer=None):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HTTP_HOSTS:
        raise ValueError(f"非白名单 HTTPS URL:{url}")
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    # 上方已把 scheme + hostname 收紧到固定白名单，urlopen 不接受任意协议。
    with urllib.request.urlopen(req, timeout=20) as r:  # nosec B310
        return json.loads(r.read().decode("utf-8"))


def fetch_kline_closes(symbol, n):
    """gtimg 日线 {date: close}。us 指数历史须带点码(us.IXIC),不带点只回最新一根。"""
    d = http_json(f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{n},qfq")
    node = d["data"][symbol]
    rows = node.get("qfqday") or node.get("day")
    out = {}
    for r in rows:
        f = _fnum(r[2])
        if f is not None:
            out[r[0]] = f
    return out


def fetch_nav_history(code, n):
    """天天基金 lsjz 披露净值 [(date, nav)] 升序(需 Referer)。"""
    d = http_json(
        f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize={n}",
        referer=f"http://fundf10.eastmoney.com/jjjz_{code}.html",
    )
    rows = d["Data"]["LSJZList"]
    return sorted((r["FSRQ"], _fnum(r["DWJZ"])) for r in rows if r.get("DWJZ") and _fnum(r["DWJZ"]) is not None)


def last_close_leq(closes, date):
    """date(含)前最近交易日收盘;无则 None。区间比值法天然处理假日/跳日。"""
    ds = [d for d in closes if d <= date]
    return closes[max(ds)] if ds else None


def main() -> int:
    ap = argparse.ArgumentParser(description="QDII 主锚 A(ETF 代理)vs B(外盘指数+FX)离线回测")
    ap.add_argument("--days", type=int, default=15, help="对比区间数(默认 15)")
    ap.add_argument("--cache", help="可选:prod quant_engine_cache.json 快照,附打线上实录 diff 对照")
    args = ap.parse_args()

    kn = args.days * 3 + 20   # 日线多拉一截,覆盖假日/停牌空洞
    cache = {}
    if args.cache:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from core.quant_cache_store import read_cache_at
        try:
            cache = read_cache_at(Path(args.cache), codes=FUNDS)
        except (OSError, ValueError, RuntimeError) as exc:
            ap.error(f"cache 不可读或损坏: {exc}")
    etf_syms = {f[1] for f in FUNDS.values()}
    idx_syms = {f[2] for f in FUNDS.values()}
    fx_syms = {f[3] for f in FUNDS.values()}
    closes = {s: fetch_kline_closes(s, kn) for s in etf_syms | idx_syms | fx_syms}

    grand, failed = {}, []
    for code, (name, etf_sym, idx_sym, fx_sym) in FUNDS.items():
        try:
            navs = fetch_nav_history(code, args.days + 15)[-(args.days + 1):]
        except Exception as e:  # noqa: BLE001 - 单只失败不拖垮整场回测
            print(f"[{code}] 净值历史拉取失败: {e}")
            failed.append(code)
            continue
        eh = {r.get("date"): r for r in (cache.get(code, {}).get("error_history") or [])}

        print("=" * 100)
        print(f"[{code}] {name}  A={etf_sym}  B={idx_sym}+{fx_sym}  (近 {len(navs) - 1} 个披露区间)")
        print(f"{'净值日':<12}{'官净%':>8}{'A估':>8}{'errA':>8}{'B估':>8}{'errB':>8}{'更准':>6}{'线上errA':>10}")
        rows = []
        for (d0, n0), (d1, n1) in zip(navs, navs[1:]):
            official = (n1 / n0 - 1) * 100
            vals = [last_close_leq(closes[s], d) for s, d in
                    ((etf_sym, d1), (etf_sym, d0), (idx_sym, d1), (idx_sym, d0), (fx_sym, d1), (fx_sym, d0))]
            if None in vals:
                print(f"{d1:<12}  行情缺行,跳过")
                continue
            ec1, ec0, ic1, ic0, fc1, fc0 = vals
            a = (ec1 / ec0 - 1) * 100
            b = ((ic1 / ic0) * (fc1 / fc0) - 1) * 100
            ea, eb = a - official, b - official
            win = "B" if abs(eb) < abs(ea) else ("A" if abs(ea) < abs(eb) else "=")
            prod = eh.get(d1, {}).get("diff")
            rows.append((official, ea, eb, win))
            print(f"{d1:<12}{official:>8.2f}{a:>8.2f}{ea:>8.2f}{b:>8.2f}{eb:>8.2f}{win:>6}"
                  f"{('' if prod is None else format(prod, '+.2f')):>10}")
        if not rows:
            failed.append(code)
            continue
        mae_a = sum(abs(r[1]) for r in rows) / len(rows)
        mae_b = sum(abs(r[2]) for r in rows) / len(rows)
        wins_a = sum(1 for r in rows if r[3] == "A")
        wins_b = sum(1 for r in rows if r[3] == "B")
        grand[code] = (name, len(rows), mae_a, mae_b,
                       max(abs(r[1]) for r in rows), max(abs(r[2]) for r in rows), wins_a, wins_b)
        print(f"  MAE: A={mae_a:.3f}pp  B={mae_b:.3f}pp  → B {'改善' if mae_b < mae_a else '变差'} "
              f"{abs(1 - mae_b / mae_a) * 100:.0f}%  |  胜场 A {wins_a} / B {wins_b}\n")

    if grand:
        print("=" * 100)
        print(f"{'基金':<10}{'名称':<16}{'区间':>4}{'MAE_A':>8}{'MAE_B':>8}{'B改善':>7}{'maxA':>7}{'maxB':>7}{'A胜':>5}{'B胜':>5}")
        for code, (name, n, ma, mb, xa, xb, wa, wb) in grand.items():
            print(f"{code:<10}{name:<16}{n:>4}{ma:>8.3f}{mb:>8.3f}{(1 - mb / ma) * 100:>6.0f}%{xa:>7.2f}{xb:>7.2f}{wa:>5}{wb:>5}")
    if failed:
        print(f"★ 拉取失败/无样本: {','.join(failed)}")
    return 0 if grand and not failed else (1 if not grand else 0)


if __name__ == "__main__":
    raise SystemExit(main())
