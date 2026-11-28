#!/usr/bin/env python3
'v1.8.6 估值质量榜(纯读,零网络)—— 「最精准基金估值」路线的方向盘。'
import argparse
import json
import logging
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

# scripts/ 不在默认 sys.path:先把 project root 插进去再 import core.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import load_cache  # noqa: E402
from core.money import D  # noqa: E402
from core.user_store import UserStore, iter_user_stores  # noqa: E402
from core.valuation import anchor_iopv, champion_display  # noqa: E402
from core.valuation.constants import _DISPLAY_POLICY_VERSION  # noqa: E402
from core.valuation.evaluation import (  # noqa: E402
    candidate_errors_for_current_formulas,
    recent_candidate_mae,
)
from core.valuation.quality import (  # noqa: E402
    display_coverage,
    display_error_metrics,
    fund_error_metrics,
    model_shadow_stats,
    model_shadow_verdict,
    rank_board,
    source_selection_stats,
)

_SORT_KEYS = {"mae": "mae", "max_err": "max_err", "weight": "weight_pct"}


def _market_val(fund, entry):
    """shares × actual.nav(Decimal);任一缺失 / 非法 → None(占比按 0 计,不崩)。"""
    try:
        shares = Decimal(str(fund.get("shares")))
        nav = Decimal(str(((entry or {}).get("actual") or {}).get("nav")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if shares <= 0 or nav <= 0:
        return None
    return shares * nav


def _has_position(fund):
    """持仓身份只由合法正份额决定，不能被官净缺失改成自选。"""
    try:
        return Decimal(str(fund.get("shares"))) > 0
    except (InvalidOperation, TypeError, ValueError):
        return False


def _cand_mae(entry, method):
    """候选近窗 MAE,**放宽 min_samples=1** 只为展示诊断(非择源判据,故不要 8 门槛)。"""
    ce = candidate_errors_for_current_formulas((entry or {}).get("candidate_errors"))
    return recent_candidate_mae(ce.get(method), min_samples=1)


def build_rows(funds, cache, *, recent_n):
    """组装榜单行(未排序)。每行含实测误差指标 + 资产占比 + winner 源 + 候选分项 MAE。"""
    rows = []
    total_mv = Decimal("0")
    # v1.15.2:被候选记账台的候选接管展示的基金,展示误差按它那一段的展示身份算;其余按全局版本。
    identities = champion_display.effective_identities(_DISPLAY_POLICY_VERSION)
    for fund in funds:
        code = fund.get("code")
        if not code:
            continue
        entry = cache.get(code) or {}
        history = entry.get("error_history")
        metrics = display_error_metrics(history, recent_n=recent_n, display_policy_version=identities.get(code))
        raw_metrics = fund_error_metrics(history, recent_n=recent_n)
        coverage = display_coverage(history, current_version=identities.get(code))
        mv = _market_val(fund, entry)
        if mv is not None:
            total_mv += mv
        history_rows = history if isinstance(history, list) else []
        latest_history = max(
            (row for row in history_rows if isinstance(row, dict)),
            key=lambda row: str(row.get("date") or ""),
            default={},
        )
        # v1.8.14:选源后悔度(所选源 vs 当日事后最优候选)+ 近窗切换次数,回答"择源选得好不好"。
        sel = source_selection_stats(
            entry.get("error_history"),
            entry.get("candidate_errors"),
            model_shadow_errors=entry.get("model_shadow_errors"),
            recent_n=recent_n,
        )
        rows.append({
            "code": code,
            "name": fund.get("name") or "",
            **metrics,
            "raw_mae": raw_metrics["mae"],
            "raw_bias": raw_metrics["bias"],
            "raw_n": raw_metrics["n"],
            "display_coverage": coverage,
            "market_val": float(mv) if mv is not None else None,
            "has_position": _has_position(fund),
            "weight_pct": None,  # 末尾按 total 回填
            # intraday_pnl_snapshot 已迁到 user_cache，质量榜只读全局 cache 时取不到。
            # 最近一条已配对误差行才是这里可复现的「本期实际采用来源」。
            "winner": latest_history.get("display_source") or latest_history.get("source") or "",
            "winner_date": latest_history.get("date") or "",
            "fit_mae": _cand_mae(entry, "fit"),
            "regret": sel["regret"],
            "regret_n": sel["regret_n"],
            "switches": sel["switches"],
            "diagnostics": {
                "multi_session_blocked": len(entry.get("multi_session_diag") or []) if isinstance(entry.get("multi_session_diag"), list) else 0,
                "official_rate_rejected": len(entry.get("official_rate_rejected") or []) if isinstance(entry.get("official_rate_rejected"), list) else 0,
                "pending_orphaned": len(entry.get("pending_orphan_diag") or []) if isinstance(entry.get("pending_orphan_diag"), list) else 0,
                "pending_missing": len(entry.get("pending_missing_diag") or []) if isinstance(entry.get("pending_missing_diag"), list) else 0,
            },
        })
    if total_mv > 0:
        for r in rows:
            if r["market_val"] is not None:
                r["weight_pct"] = round(r["market_val"] / float(total_mv) * 100, 2)
    return rows, float(total_mv)


def _portfolio_weighted_mae(rows):
    """组合层资产加权 MAE(只计同时有 mae 与 weight 的基金);无则 None。"""
    num = den = 0.0
    for r in rows:
        if isinstance(r.get("mae"), (int, float)) and isinstance(r.get("weight_pct"), (int, float)):
            num += r["mae"] * r["weight_pct"]
            den += r["weight_pct"]
    return round(num / den, 4) if den > 0 else None


def _fmt(v, width, prec=3):
    return (f"{v:>{width}.{prec}f}" if isinstance(v, (int, float)) else f"{'--':>{width}}")


def print_table(rows, total_mv, weighted_mae, held_count, recent_n):
    print(f"== 估值质量榜(diff_display 当前策略近 {recent_n};raw 仅诊断;MAE/bias 单位 pp)==")
    # 组合层指标恒按全量(held_count/total_mv/weighted_mae),--top 只截显示行,不混口径。
    watch_count = len(rows) - held_count
    diag_count = sum(sum((row.get("diagnostics") or {}).values()) for row in rows)
    missing_mv = sum(1 for row in rows if row.get("has_position") and row.get("market_val") is None)
    print(f"持仓 {held_count} 只 | 自选 {watch_count} 只 | 缺市值持仓 {missing_mv} 只 | 隔离/缺槽 {diag_count} 条 | 组合市值 {total_mv:,.0f} | 资产加权 MAE {weighted_mae}")
    print("-" * 118)
    print("code    name                  dMAE  rawMAE    bias  d覆盖   n/全   fit  遗憾 换  wt%   最近配对源")
    print("-" * 118)
    for r in rows:
        n_all = f"{r['n']}/{r['sample_count']}"
        # 遗憾 = 近窗「所选源 |diff| − 当日事后最优候选 |diff|」均值(pp,0=天天选中最优);
        # 换 = 近窗 method 切换次数。单候选基金无可比日 → '--'。
        sw = r.get("switches")
        coverage = r.get("display_coverage") or {}
        cov_text = (
            f"{coverage.get('current_policy_recorded', 0)}/{coverage.get('total', 0)}"
            if coverage.get("total") else "--"
        )
        print(
            f"{r['code']:<7} {r['name'][:18]:<19}"
            f"{_fmt(r['mae'],6)} {_fmt(r['raw_mae'],7)} {_fmt(r['bias'],7)}"
            f" {cov_text:>6} {n_all:>5}"
            f" {_fmt(r['fit_mae'],5,2)}"
            f" {_fmt(r.get('regret'),5,2)} {(f'{sw:>2d}' if isinstance(sw, int) else ' --')}"
            f" {_fmt(r['weight_pct'],5,1)}  {r['winner']}"
        )


def build_model_shadow_rows(funds, cache):
    """v1.8.14 M4:持仓穿透影子读数行 —— 有 model_shadow_errors 样本或 model_shadow_diag
    诊断的基金各出一行(白名单 4 只多腿 QDII;样本未攒时只显示诊断空态)。
    2026-10:境内 ETF 锚 IOPV 影子(anchor_iopv)不在此表,另见 build_anchor_iopv_rows。"""
    rows = []
    name_by_code = {f.get("code"): f.get("name") or "" for f in funds if f.get("code")}
    for code, entry in cache.items():
        if str(code).startswith("_") or not isinstance(entry, dict):
            continue
        tables = entry.get("model_shadow_errors") or {}
        diags = entry.get("model_shadow_diag") or {}
        models = (set(tables) | set(diags)) - {anchor_iopv.MODEL_NAME}
        for model in sorted(models):
            stats = model_shadow_stats(tables.get(model))
            rows.append({
                "code": code,
                "name": name_by_code.get(code, ""),
                "model": model,
                **stats,
                # M6 判定(per-fund):candidate=值得进 versioned 候选试点 / observe / stop
                "verdict": model_shadow_verdict(stats),
                "diag": diags.get(model),
            })
    rows.sort(key=lambda r: (r["code"], r["model"]))
    return rows


def _sample_identity(sample) -> tuple[str, str]:
    anchor = sample.get("anchor")
    version = sample.get("formula_version")
    return (anchor.strip() if isinstance(anchor, str) else "",
            version.strip() if isinstance(version, str) else "")


def build_anchor_iopv_rows(cache):
    """2026-10 境内 ETF 锚 IOPV 影子(anchor_iopv,只观察)读数:有样本或状态机的基金各一行。

    只统计**当前身份**(entry 当前 strategy.anchor + 当前公式版本)的样本:换锚路径不清
    model_shadow_errors,旧锚样本若并入新锚读数,样本数 / MAE / bias 都会失真;不同身份的样本只计数
    (`excluded_other_identity`)。状态机的最近截面也只在其锚 = 当前锚时展示。样本未做 ref_nav
    基期离线复核前,读数只能看方向 / 量级,不作晋升依据。"""
    rows = []
    for code, entry in cache.items():
        if str(code).startswith("_") or not isinstance(entry, dict):
            continue
        tables = entry.get("model_shadow_errors")
        diags = entry.get("model_shadow_diag")
        samples = tables.get(anchor_iopv.MODEL_NAME) if isinstance(tables, dict) else None
        state = diags.get(anchor_iopv.MODEL_NAME) if isinstance(diags, dict) else None
        if not isinstance(samples, list) and not isinstance(state, dict):
            continue
        state = state if isinstance(state, dict) else {}
        strategy = entry.get("strategy") if isinstance(entry.get("strategy"), dict) else {}
        raw_anchor = strategy.get("anchor")
        current_anchor = raw_anchor.strip() if isinstance(raw_anchor, str) else ""
        current_identity = (current_anchor, anchor_iopv.FORMULA_VERSION)
        current_samples, other_identity = [], 0
        for sample in samples if isinstance(samples, list) else []:
            if not isinstance(sample, dict):
                continue
            if current_anchor and _sample_identity(sample) == current_identity:
                current_samples.append(sample)
            else:
                other_identity += 1
        rows.append({
            "code": code,
            "anchor": current_anchor or None,
            "formula_version": anchor_iopv.FORMULA_VERSION,
            **model_shadow_stats(current_samples),
            "excluded_other_identity": other_identity,
            "last_capture": (
                state.get("last_capture") if current_anchor and state.get("anchor") == current_anchor else None
            ),
        })
    rows.sort(key=lambda r: r["code"])
    return rows


def print_anchor_iopv(rows):
    if not rows:
        return
    sampled = [r for r in rows if r.get("n")]
    excluded = sum(int(r.get("excluded_other_identity") or 0) for r in rows)
    print()
    print(f"== 境内 ETF 锚 IOPV 影子(anchor_iopv;只观察)== 采样基金 {len(rows)} 只,"
          f"已有配对样本 {len(sampled)} 只(只计当前锚 + 当前公式)")
    if excluded:
        print(f"   另有 {excluded} 条旧锚 / 旧公式样本未计入")
    if not sampled:
        return
    print(f"{'code':<8}{'anchor':<10}{'样本':>4}{'MAE':>7}{'bias':>8}{'方向命中':>8}{'相关r':>7}"
          f"{'幅度比':>7} 最近截面")
    for r in sampled:
        last = r.get("last_capture") or {}
        print(f"{r['code']:<8}{str(r.get('anchor') or '-'):<10}{r['n']:>4}{_fmt(r['mae'],7)}"
              f"{_fmt(r['bias'],8)}{_fmt(r['hit_rate'],8,2)}{_fmt(r['corr'],7,2)}"
              f"{_fmt(r['amp_ratio'],7,2)} {last.get('target', '-')}:{last.get('status', '-')}")


def print_model_shadow(rows):
    if not rows:
        return
    print()
    print("== 持仓穿透影子读数(model_shadow_errors;保守口径幅度偏小,先看方向/相关,再看 MAE)==")
    print("-" * 128)
    print(f"{'code':<8}{'model':<14}{'样本':>4}{'MAE':>7}{'bias':>8}{'方向命中':>8}{'相关r':>7}"
          f"{'幅度比':>7}{'覆盖中位':>8} {'M6判定':<10} 最新诊断")
    print("-" * 128)
    for r in rows:
        diag = r.get("diag") or {}
        diag_s = ""
        if diag:
            missing = diag.get("missing") or {}
            extra = ",".join(diag.get("diagnostics") or []) or "-"
            miss_s = ",".join(f"{k}×{v}" for k, v in sorted(missing.items())) or "-"
            diag_s = (f"{diag.get('date', '?')} eligible={diag.get('eligible')} "
                      f"cov={diag.get('quote_coverage_ratio')} 诊断:{extra} 缺失:{miss_s}")
        print(f"{r['code']:<8}{r['model']:<14}{r['n']:>4}{_fmt(r['mae'],7)}{_fmt(r['bias'],8)}"
              f"{_fmt(r['hit_rate'],8,2)}{_fmt(r['corr'],7,2)}{_fmt(r['amp_ratio'],7,2)}"
              f"{_fmt(r['coverage_median'],8,2)} {r.get('verdict',''):<10} {diag_s}")


def _funds_union(user=None):
    """v1.9.0 多用户:榜单持仓口径。--user 指定 → 该用户;缺省 → 全部用户并集
    (同 code shares 求和 —— 误差表按 code 全局,资产占比按系统总持仓加权)。"""
    if user:
        return UserStore(user).load_funds()
    merged = {}
    for store in iter_user_stores():
        for f in store.load_funds():
            code = f.get("code")
            if not code:
                continue
            if code in merged:
                merged[code]["shares"] = D(merged[code].get("shares")) + D(f.get("shares"))
            else:
                merged[code] = dict(f)
    return list(merged.values())


def main():
    parser = argparse.ArgumentParser(description="估值质量榜(纯读)")
    parser.add_argument("--recent", type=int, default=10, help="近窗样本数(默认 10)")
    parser.add_argument("--sort", choices=list(_SORT_KEYS), default="mae", help="排序键(默认 mae)")
    parser.add_argument("--top", type=int, default=0, help="只显示前 N(0=全部)")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--user", help="只看指定用户的持仓口径(默认全部用户并集,shares 按 code 求和)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    funds = _funds_union(args.user)
    cache = load_cache()
    rows, total_mv = build_rows(funds, cache, recent_n=max(1, args.recent))
    rows = rank_board(rows, key=_SORT_KEYS[args.sort])
    # 组合层指标恒按全量算(--top 截显示行前先算),避免 --top 把"组合加权 MAE"算成子集口径误读。
    weighted_mae = _portfolio_weighted_mae(rows)
    held_count = sum(1 for row in rows if row.get("has_position"))
    watch_count = len(rows) - held_count
    display = rows[: args.top] if args.top > 0 else rows

    model_shadow_rows = build_model_shadow_rows(funds, cache)
    anchor_iopv_rows = build_anchor_iopv_rows(cache)

    if args.json:
        print(json.dumps({
            "recent_n": args.recent,
            "sort": args.sort,
            "held_count": held_count,
            "watch_count": watch_count,
            "total_market_val": total_mv,
            "weighted_mae": weighted_mae,
            "rows": display,
            "model_shadow": model_shadow_rows,
            "anchor_iopv": anchor_iopv_rows,
        }, ensure_ascii=False))
    else:
        print_table(display, total_mv, weighted_mae, held_count, args.recent)
        print_model_shadow(model_shadow_rows)
        print_anchor_iopv(anchor_iopv_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
