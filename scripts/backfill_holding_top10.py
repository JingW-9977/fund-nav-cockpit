#!/usr/bin/env python3
'v1.8.14 M6-pre:holding_top10 离线回填读数(纯读网络,零写盘)。'
import argparse
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

try:
    _ROOT = Path(__file__).resolve().parent.parent
except NameError:  # python - <script(stdin)
    _ROOT = Path.cwd()
sys.path.insert(0, str(_ROOT))

from core.config import load_cache  # noqa: E402
from core.data import FETCHER  # noqa: E402
from core.safe_num import safe_finite  # noqa: E402
from core.valuation import nav_alignment  # noqa: E402
from core.valuation.evaluation import candidate_errors_for_current_formulas  # noqa: E402
from core.valuation.quality import model_shadow_stats, model_shadow_verdict  # noqa: E402

WHITELIST = ("014002", "017730", "018229", "270023")
MIN_COVERAGE = 0.6                     # 与 holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO 同阈
_FX_KLINE = {"USD": "whUSDCNY", "HKD": "whHKDCNY"}   # 在岸对,与 fx_rates 兜底同源同等价口径


def _dash(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else d


def _kline_change_map(qt_code, start, end):
    """qt_code 日线 → {yyyymmdd: change_pct}(get_index_kline 通用 appstock 接口,自带缓存)。"""
    df = FETCHER.get_index_kline(qt_code, start, end)
    if df is None or getattr(df, "empty", True):
        return {}
    out = {}
    for row in df.itertuples():
        out[row.date.strftime("%Y%m%d")] = float(row.change_pct)
    return out


_US_CODE_CACHE: dict = {}


def _us_kline_code(qt_code, start, end):
    """美股 kline 需带交易所后缀(usNVDA.OQ);plain 响应的 qt 块自带完整代码,探一次缓存。"""
    if qt_code in _US_CODE_CACHE:
        return _US_CODE_CACHE[qt_code]
    full = None
    try:
        url = (
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
            f"?param={qt_code},day,{_dash(start)},{_dash(end)},3,qfq"
        )
        r = FETCHER.session.get(url, timeout=8)
        qt = ((((r.json().get("data") or {}).get(qt_code) or {}).get("qt") or {}).get(qt_code)) or []
        raw = qt[2] if len(qt) > 2 else ""
        if raw and "." in raw:
            full = f"us{raw}"
    except Exception:  # noqa: BLE001 — 单腿探测失败按缺腿处理
        full = None
    _US_CODE_CACHE[qt_code] = full
    return full


def _leg_series(quote_code, market, start, end,
                us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT):
    '单腿日涨幅按基金 NAV 会计日索引:CN/HK 同日。'
    code = quote_code
    if market == "US":
        code = _us_kline_code(quote_code, start, end) or quote_code
    chg = _kline_change_map(code, start, end)
    if market != "US":
        return chg
    out: dict = {}
    for d in sorted(chg):
        nav_d = nav_alignment.us_session_nav_date(d, us_nav_day_mode)
        if nav_d in out:
            out[nav_d] = ((1 + out[nav_d] / 100.0) * (1 + chg[d] / 100.0) - 1.0) * 100.0
        else:
            out[nav_d] = chg[d]
    return out


def compose_rmb(local_pct, currency, fx_pct):
    """RMB 口径涨幅:CNY 原样;USD/HKD 乘性叠 FX(与 holding_basket.rmb_change_pct 同公式);
    需要 FX 而当日缺 → None(missing_fx,该腿当日不覆盖)。"""
    cur = (currency or "CNY").upper()
    if cur in ("", "CNY", "CNH"):
        return float(local_pct)
    if fx_pct is None:
        return None
    return ((1 + float(local_pct) / 100.0) * (1 + float(fx_pct) / 100.0) - 1.0) * 100.0


def basket_day(rows, day, series_by_leg, fx_by_cur):
    """单日篮子涨幅:返回 (rate, coverage) 或 (None, coverage)(coverage < 阈值 / 无披露)。
    rows 需带 position_pct/market/currency + code(与 series_by_leg 的 key 对齐)。"""
    disclosed = covered = ws = 0.0
    for leg in rows:
        # T43:cache 里的 JSON 超大整数 float() 会 OverflowError,非有限也不能当仓位;统一 safe_finite
        pos = safe_finite(leg.get("position_pct") or 0)
        if pos is None or pos <= 0:
            continue
        disclosed += pos
        series = series_by_leg.get(leg.get("code")) or {}
        local = series.get(day)
        if local is None:
            continue
        cur = (leg.get("currency") or "CNY").upper()
        fx_pct = (fx_by_cur.get(cur) or {}).get(day) if cur not in ("", "CNY", "CNH") else 0.0
        rmb = compose_rmb(local, cur, None if fx_pct is None else fx_pct)
        if rmb is None:
            continue
        covered += pos
        ws += pos * rmb
    if disclosed <= 0:
        return None, 0.0
    coverage = covered / disclosed
    if coverage < MIN_COVERAGE:
        return None, coverage
    return ws / 100.0, coverage


def _official_series(fund_code):
    """基金官方日涨幅 {yyyymmdd: JZZZL float}(天天基金 lsjz,近 ~120 行足够)。"""
    out = {}
    for rec in FETCHER.get_nav_full(fund_code, max_pages=6) or []:
        d = re.sub(r"\D", "", str(rec.get("FSRQ") or ""))[:8]
        v = rec.get("JZZZL")
        if len(d) != 8 or v in (None, "", "--"):
            continue
        parsed = safe_finite(v)
        if parsed is None:
            continue
        out[d] = parsed
    return out


def backfill_fund(code, days, start, end):
    '单基金回填:返回 (samples, fit_head_to_head, meta) 或 None(无持仓/无官方序列)。'
    rows = [r for r in ((FETCHER.get_fund_holdings(code) or {}).get("stocks") or [])
            if r.get("code")]
    if not rows:
        return None
    official = _official_series(code)
    if not official:
        return None
    target_days = sorted(d for d in official if start <= d <= end)[-days:]
    mode = nav_alignment.us_nav_day_mode(code)
    series_by_leg = {
        r["code"]: _leg_series(r.get("quote_code") or "", r.get("market"), start, end,
                               us_nav_day_mode=mode)
        for r in rows if r.get("quote_code") and r.get("market")
    }
    fx_by_cur = {cur: _kline_change_map(qt, start, end) for cur, qt in _FX_KLINE.items()}
    samples = []
    skipped_low_cov = 0
    for d in target_days:
        rate, coverage = basket_day(rows, d, series_by_leg, fx_by_cur)
        if rate is None:
            skipped_low_cov += 1
            continue
        samples.append({
            "date": _dash(d),
            "est": round(rate, 4),
            "official": official[d],
            "quote_coverage_ratio": round(coverage, 4),
        })
    stats = model_shadow_stats(samples)
    # 同日头对头:candidate_errors.fit(现行主锚,est/official 同 shape)在回填样本日期上的表现
    cache = load_cache()
    candidate_tables = candidate_errors_for_current_formulas(
        (cache.get(code) or {}).get("candidate_errors")
    )
    fit_entries = candidate_tables.get("fit") or []
    fit_by_date = {e.get("date"): e for e in fit_entries if isinstance(e, dict)}
    common = [s["date"] for s in samples if s["date"] in fit_by_date]
    head = None
    if common:
        head = {
            "n": len(common),
            "backfill": model_shadow_stats([s for s in samples if s["date"] in common]),
            "fit": model_shadow_stats([fit_by_date[d] for d in common]),
        }
    return samples, stats, head, {"skipped_low_cov": skipped_low_cov, "legs": len(rows)}


def main():
    parser = argparse.ArgumentParser(description="holding_top10 离线回填读数(M6-pre,纯读)")
    parser.add_argument("--days", type=int, default=20, help="回填的官方交易日数(默认 20)")
    parser.add_argument("--codes", default=",".join(WHITELIST), help="逗号分隔基金码(默认白名单)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    end = date.today().strftime("%Y%m%d")
    start = (date.today() - timedelta(days=args.days * 2 + 20)).strftime("%Y%m%d")
    out = []
    for code in [c.strip() for c in args.codes.split(",") if c.strip()]:
        r = backfill_fund(code, args.days, start, end)
        if r is None:
            out.append({"code": code, "error": "无持仓行/无官方序列"})
            continue
        samples, stats, head, meta = r
        out.append({"code": code, "stats": stats,
                    "verdict": model_shadow_verdict(stats),  # M6 判据同款(预读口径)
                    "head_to_head": head, **meta, "samples": samples})
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return

    print(f"== holding_top10 离线回填读数(M6-pre;近 {args.days} 官方日;口径边界见脚本 docstring)==")
    print("-" * 112)
    print(f"{'code':<8}{'样本':>4}{'低覆盖跳过':>6}{'MAE':>7}{'bias':>8}{'方向命中':>8}{'相关r':>7}{'幅度比':>7}{'覆盖中位':>8} M6判定(预读)")
    print("-" * 112)
    for r in out:
        if "error" in r:
            print(f"{r['code']:<8}  {r['error']}")
            continue
        s = r["stats"]

        def _f(v, w=7, p=3):
            return f"{v:>{w}.{p}f}" if isinstance(v, (int, float)) else f"{'--':>{w}}"
        print(f"{r['code']:<8}{s['n']:>4}{r['skipped_low_cov']:>6}{_f(s['mae'])}{_f(s['bias'], 8)}"
              f"{_f(s['hit_rate'], 8, 2)}{_f(s['corr'], 7, 2)}{_f(s['amp_ratio'], 7, 2)}"
              f"{_f(s['coverage_median'], 8, 2)} {r['verdict']}")
        if r.get("head_to_head"):
            h = r["head_to_head"]
            bf, ft = h["backfill"], h["fit"]
            print(f"        └ 同日对照 n={h['n']}:回填 MAE {_f(bf['mae'],0)} vs 现行fit {_f(ft['mae'],0)}"
                  f" | 方向 {_f(bf['hit_rate'],0,2)} vs {_f(ft['hit_rate'],0,2)}"
                  f" | 相关 {_f(bf['corr'],0,2)} vs {_f(ft['corr'],0,2)}")
    print("-" * 112)
    print("读数指引(M4 同款):保守口径幅度天然偏小(幅度比<1),先看方向命中/相关,再看绝对 MAE。")


if __name__ == "__main__":
    main()
