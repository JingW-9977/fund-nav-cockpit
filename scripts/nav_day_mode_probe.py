#!/usr/bin/env python3
'v1.8.16 净值适用日模式判定器(纯读离线诊断,只出「建议模式 + 平移 MAE 证据」)。'
import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

try:
    _ROOT = Path(__file__).resolve().parent.parent
except NameError:  # python - <script(stdin)
    _ROOT = Path.cwd()
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "scripts"))

from backfill_holding_top10 import (  # noqa: E402
    _FX_KLINE,
    _kline_change_map,
    _official_series,
    _us_kline_code,
    basket_day,
    compose_rmb,
)
from core.data import FETCHER  # noqa: E402
from core.safe_num import safe_finite  # noqa: E402
from core.valuation import nav_alignment  # noqa: E402
from core.valuation.qdii_candidates import all_curated_qdii_candidates  # noqa: E402

# 腾讯 us 指数历史 kline 须带点码(不带点只回最新一根,2026-07-06 实测)
_INDEX_KLINE_CODE = {
    "usIXIC": "us.IXIC", "usNDX": "us.NDX", "usINX": "us.INX", "usDJI": "us.DJI",
}
_MODES = (nav_alignment.NAV_DAY_MODE_US_NEXT, nav_alignment.NAV_DAY_MODE_US_SAME)
_M3_WHITELIST = ("014002", "017730", "018229", "270023")
MIN_N = 8          # 两侧样本各 ≥ 8 才判
WIN_RATIO = 0.6    # 胜侧 MAE ≤ 败侧 × 0.6 才算方向清晰


def _map_us_sessions(chg_by_session, mode):
    """us session(美东日历日)涨幅 → 按模式映射到官净日;碰撞(中国连假)复利合并。"""
    out = {}
    for d in sorted(chg_by_session):
        nav_d = nav_alignment.us_session_nav_date(d, mode)
        if len(nav_d) != 8:
            continue
        prev = out.get(nav_d)
        cur = chg_by_session[d]
        out[nav_d] = cur if prev is None else ((1 + prev / 100.0) * (1 + cur / 100.0) - 1.0) * 100.0
    return out


def _mae(errs):
    return round(sum(abs(e) for e in errs) / len(errs), 4) if errs else None


def _judge(per_mode):
    nn, ns = per_mode["us_next_day"]["n"], per_mode["us_same_day"]["n"]
    mn, ms = per_mode["us_next_day"]["mae"], per_mode["us_same_day"]["mae"]
    if min(nn, ns) < MIN_N or mn is None or ms is None:
        return "unclear(样本不足)"
    if ms <= mn * WIN_RATIO:
        return nav_alignment.NAV_DAY_MODE_US_SAME
    if mn <= ms * WIN_RATIO:
        return nav_alignment.NAV_DAY_MODE_US_NEXT
    return "unclear(差距不显著)"


def probe_index(code, qt, start, end, fx_chg):
    """单指数直连基金:官净 vs 指数⊕FX 两种映射的 MAE。"""
    official = _official_series(code)
    sessions = _kline_change_map(_INDEX_KLINE_CODE.get(qt, qt), start, end)
    if not official or not sessions:
        return {"code": code, "strategy": f"index({qt})", "error": "官净或指数 kline 序列为空"}
    per_mode, tails = {}, {}
    for mode in _MODES:
        mapped = _map_us_sessions(sessions, mode)
        errs, tail = [], []
        for d in sorted(k for k in official if start <= k <= end):
            idx = mapped.get(d)
            if idx is None:
                continue
            est = compose_rmb(idx, "USD", fx_chg.get(d))
            if est is None:
                continue
            errs.append(est - official[d])
            tail.append({"date": d, "official": official[d], "est": round(est, 3)})
        per_mode[mode] = {"n": len(errs), "mae": _mae(errs)}
        tails[mode] = tail[-5:]
    return {"code": code, "strategy": f"index({qt})", "per_mode": per_mode,
            "verdict": _judge(per_mode), "tail": tails}


def probe_basket(code, start, end, fx_by_cur):
    """多腿基金:前十持仓篮子在两种 US 腿映射下的整篮 MAE(差异全来自 US 腿)。"""
    rows = [r for r in ((FETCHER.get_fund_holdings(code) or {}).get("stocks") or [])
            if r.get("code")]
    official = _official_series(code)
    if not rows or not official:
        return {"code": code, "strategy": "basket", "error": "无持仓行或官净序列"}
    us_weight = sum((safe_finite(r.get("position_pct")) or 0.0) for r in rows   # T42:脏权重按 0
                    if (r.get("market") or "").upper() in ("US", "NASDAQ", "NYSE", "NASD", "AMEX"))
    raw_by_leg, us_legs = {}, set()
    for r in rows:
        qc, mk = r.get("quote_code") or "", (r.get("market") or "").upper()
        if not qc or not mk:
            continue
        if mk in ("US", "NASDAQ", "NYSE", "NASD", "AMEX"):
            us_legs.add(r["code"])
            qc = _us_kline_code(qc, start, end) or qc
        raw_by_leg[r["code"]] = _kline_change_map(qc, start, end)
    per_mode, tails = {}, {}
    for mode in _MODES:
        series_by_leg = {
            leg: (_map_us_sessions(chg, mode) if leg in us_legs else chg)
            for leg, chg in raw_by_leg.items()
        }
        errs, tail = [], []
        for d in sorted(k for k in official if start <= k <= end):
            rate, coverage = basket_day(rows, d, series_by_leg, fx_by_cur)
            if rate is None:
                continue
            errs.append(rate - official[d])
            tail.append({"date": d, "official": official[d], "est": round(rate, 3),
                         "coverage": round(coverage, 2)})
        per_mode[mode] = {"n": len(errs), "mae": _mae(errs)}
        tails[mode] = tail[-5:]
    return {"code": code, "strategy": "basket", "us_weight_pct": round(us_weight, 1),
            "per_mode": per_mode, "verdict": _judge(per_mode), "tail": tails}


def main():
    parser = argparse.ArgumentParser(description="净值适用日模式判定器(纯读,只出建议)")
    parser.add_argument("--days", type=int, default=45, help="回看自然日窗口(默认 45)")
    curated = all_curated_qdii_candidates()
    default_codes = ",".join(list(curated) + [c for c in _M3_WHITELIST if c not in curated])
    parser.add_argument("--codes", default=default_codes)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    end = date.today().strftime("%Y%m%d")
    start = (date.today() - timedelta(days=args.days)).strftime("%Y%m%d")
    fx_by_cur = {cur: _kline_change_map(qt, start, end) for cur, qt in _FX_KLINE.items()}
    out = []
    for code in [c.strip() for c in args.codes.split(",") if c.strip()]:
        if code in curated and curated[code]:
            r = probe_index(code, curated[code][0], start, end, fx_by_cur.get("USD") or {})
        else:
            r = probe_basket(code, start, end, fx_by_cur)
        r["configured_mode"] = nav_alignment.us_nav_day_mode(code)
        v = r.get("verdict")
        r["action"] = ("符合现配置" if v == r["configured_mode"]
                       else ("建议改配置(过人工核对)" if v in _MODES else "维持默认,继续观察"))
        out.append(r)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    for r in out:
        print(f"\n== {r['code']}({r['strategy']})配置={r['configured_mode']}")
        if r.get("error"):
            print(f"   × {r['error']}")
            continue
        if "us_weight_pct" in r:
            print(f"   US 腿披露权重 ≈ {r['us_weight_pct']}%")
        for mode in _MODES:
            pm = r["per_mode"][mode]
            print(f"   {mode:<12} n={pm['n']:>3}  MAE={pm['mae']}")
        print(f"   ★ 判定: {r['verdict']} → {r['action']}")
        for row in r["tail"].get(r["verdict"], r["tail"][_MODES[1]])[-3:]:
            print(f"     {row}")


if __name__ == "__main__":
    main()
