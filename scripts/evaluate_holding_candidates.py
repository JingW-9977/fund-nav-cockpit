#!/usr/bin/env python3
"""Strictly read-only holding_top10 head-to-head evaluator.

The script reads an explicitly selected quant cache JSON file and compares the
persisted baseline ``error_history`` with ``model_shadow_errors.holding_top10``
on identical official NAV dates. It performs no network requests and never
writes cache data.

Examples::

    .venv/bin/python scripts/evaluate_holding_candidates.py
    .venv/bin/python scripts/evaluate_holding_candidates.py --codes 017730,018229
    .venv/bin/python scripts/evaluate_holding_candidates.py --json
    .venv/bin/python scripts/evaluate_holding_candidates.py --v2

``--v2``(2026-10)改为评估 ``holding_top10_v2`` 影子:只取公式版本与**当前 v2 篮子指纹**
一致的行,分别以 raw ``holding_top10`` 与 ``candidate_errors.fit`` 为基线做同日共同样本比较,
并按 fx 中性(含日韩腿)/ 休市零收益 / 两者皆无 分桶。纯诊断,不给晋升结论。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.quant_cache_store import read_cache_at  # noqa: E402
from core.safe_num import safe_finite  # noqa: E402
from core.valuation import holding_basket  # noqa: E402
from core.valuation.evaluation import candidate_errors_for_current_formulas  # noqa: E402
from core.valuation.holding_candidate import compare_holding_candidate  # noqa: E402

MODEL_NAME = "holding_top10"
V2_MODEL_NAME = holding_basket.V2_MODEL_NAME
# all = 全部当前指纹行;fx_neutral = 含日韩 FX 中性腿;holiday_zero = 含日历确认休市零收益腿;
# plain = 两者皆无(与 raw 同口径的那部分)。
V2_BUCKETS = ("all", "fx_neutral", "holiday_zero", "plain")
V2_BASELINES = ("raw", "fit")
DEFAULT_RECENT_N = 10
DEFAULT_MIN_SAMPLES = 8


def _mean(values):
    return sum(values) / len(values) if values else None


def cluster_comparisons(rows):
    """Aggregate fund-day pairs with equal weight per independent NAV date.

    Several funds often share the same overseas market shock. Treating every
    fund-day row as independent would overstate the evidence, so each date is
    collapsed first and dates are then weighted equally. This remains a
    diagnostic summary, not a promotion verdict.
    """
    by_date = {}
    funds = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        row_added = False
        for day in row.get("paired_days") or []:
            if not isinstance(day, dict):
                continue
            date = day.get("date")
            # T43:safe_finite 同时挡住 JSON 超大整数的 OverflowError 与 inf / nan
            baseline = safe_finite(day.get("baseline_abs_error"))
            candidate = safe_finite(day.get("candidate_abs_error"))
            if baseline is None or candidate is None:
                continue
            if not isinstance(date, str) or not date.strip():
                continue
            by_date.setdefault(date.strip(), []).append((baseline, candidate))
            row_added = True
        if row_added:
            code = row.get("code")
            funds.add(code if isinstance(code, str) and code else f"row:{id(row)}")

    if not by_date:
        return {
            "date_n": 0,
            "fund_date_n": 0,
            "fund_n": 0,
            "dates": [],
            "baseline_mae": None,
            "candidate_mae": None,
            "mae_gain": None,
            "relative_gain": None,
            "date_win_rate": None,
            "positive_gain_date_n": 0,
            "negative_gain_date_n": 0,
            "date_gain_min": None,
            "date_gain_max": None,
            "loo_mae_gain_min": None,
            "loo_mae_gain_max": None,
        }

    date_rows = []
    for date in sorted(by_date):
        pairs = by_date[date]
        baseline = _mean([pair[0] for pair in pairs])
        candidate = _mean([pair[1] for pair in pairs])
        date_rows.append({
            "date": date,
            "n": len(pairs),
            "baseline": baseline,
            "candidate": candidate,
            "gain": baseline - candidate,
            "win_rate": sum(candidate < baseline for baseline, candidate in pairs) / len(pairs),
        })

    baseline_mae = _mean([row["baseline"] for row in date_rows])
    candidate_mae = _mean([row["candidate"] for row in date_rows])
    gains = [row["gain"] for row in date_rows]
    n = len(gains)
    loo = []
    if n >= 2:
        total = sum(gains)
        loo = [(total - gain) / (n - 1) for gain in gains]
    return {
        "date_n": n,
        "fund_date_n": sum(row["n"] for row in date_rows),
        "fund_n": len(funds),
        "dates": [row["date"] for row in date_rows],
        "baseline_mae": round(baseline_mae, 4),
        "candidate_mae": round(candidate_mae, 4),
        "mae_gain": round(baseline_mae - candidate_mae, 4),
        "relative_gain": (
            round((baseline_mae - candidate_mae) / baseline_mae, 4)
            if baseline_mae > 0 else None
        ),
        "date_win_rate": round(_mean([row["win_rate"] for row in date_rows]), 4),
        "positive_gain_date_n": sum(gain > 0 for gain in gains),
        "negative_gain_date_n": sum(gain < 0 for gain in gains),
        "date_gain_min": round(min(gains), 4),
        "date_gain_max": round(max(gains), 4),
        "loo_mae_gain_min": round(min(loo), 4) if loo else None,
        "loo_mae_gain_max": round(max(loo), 4) if loo else None,
    }


def parse_codes(raw: str | None) -> list[str] | None:
    """Parse a comma-separated code filter, preserving order and uniqueness."""
    if raw is None:
        return None
    out = []
    seen = set()
    for item in raw.split(","):
        code = item.strip()
        if code and code not in seen:
            out.append(code)
            seen.add(code)
    return out


def _candidate_table(entry: dict) -> list:
    tables = entry.get("model_shadow_errors")
    if not isinstance(tables, dict):
        return []
    rows = tables.get(MODEL_NAME)
    return rows if isinstance(rows, list) else []


def _formula_versions(rows: list) -> tuple[list[str], int]:
    versions = set()
    unversioned_n = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        version = row.get("formula_version")
        if isinstance(version, str) and version.strip():
            versions.add(version.strip())
        else:
            unversioned_n += 1
    return sorted(versions), unversioned_n


def evaluate_cache(cache, *, codes=None, recent_n=DEFAULT_RECENT_N,
                   min_samples=DEFAULT_MIN_SAMPLES):
    """Return JSON-ready comparison rows without mutating ``cache``.

    With no explicit ``codes`` filter, only entries carrying a holding_top10
    sample table are included. Explicit filters retain missing/empty entries as
    stable ``n=0`` rows, which makes scheduled evidence checks auditable.
    ``sample_gate_met`` reports only the requested count gate; it is not a
    promotion verdict.
    """
    if not isinstance(cache, dict):
        raise ValueError("cache root must be an object")
    if isinstance(recent_n, bool) or not isinstance(recent_n, int) or recent_n <= 0:
        raise ValueError("recent_n must be a positive integer")
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples <= 0:
        raise ValueError("min_samples must be a positive integer")

    explicit = codes is not None
    selected = list(codes) if explicit else sorted(
        code
        for code, entry in cache.items()
        if isinstance(code, str)
        and not code.startswith("_")
        and isinstance(entry, dict)
        and _candidate_table(entry)
    )

    rows = []
    for code in selected:
        entry = cache.get(code)
        entry = entry if isinstance(entry, dict) else {}
        candidate_rows = _candidate_table(entry)
        comparison = compare_holding_candidate(
            entry.get("error_history"),
            candidate_rows,
            recent_n=recent_n,
        )
        versions, unversioned_n = _formula_versions(candidate_rows)
        rows.append({
            "code": code,
            "sample_gate": min_samples,
            "sample_gate_met": comparison["n"] >= min_samples,
            "formula_versions": versions,
            "unversioned_sample_n": unversioned_n,
            **comparison,
        })
    return rows


def _nonempty_str_list(value) -> bool:
    return isinstance(value, list) and any(isinstance(item, str) and item for item in value)


def v2_row_in_bucket(row: dict, bucket: str) -> bool:
    """v2 样本行是否属于分桶(行内 fx_neutral_markets / holiday_zero_markets 决定)。"""
    fx_neutral = _nonempty_str_list(row.get("fx_neutral_markets"))
    holiday_zero = _nonempty_str_list(row.get("holiday_zero_markets"))
    if bucket == "all":
        return True
    if bucket == "fx_neutral":
        return fx_neutral
    if bucket == "holiday_zero":
        return holiday_zero
    if bucket == "plain":
        return not fx_neutral and not holiday_zero
    raise ValueError(f"unknown v2 bucket: {bucket}")


def current_v2_rows(entry: dict) -> dict:
    """当前 v2 篮子指纹 + 可评估行(公式版本与指纹都对得上);其余按原因计数,不静默丢。"""
    tables = entry.get("model_shadow_errors")
    rows = tables.get(V2_MODEL_NAME) if isinstance(tables, dict) else None
    rows = rows if isinstance(rows, list) else []
    diags = entry.get("model_shadow_diag")
    diag = diags.get(V2_MODEL_NAME) if isinstance(diags, dict) else None
    current = (
        str(diag.get("last_basket_fingerprint") or diag.get("basket_fingerprint") or "").strip()
        if isinstance(diag, dict) else ""
    )
    kept = []
    excluded = {"formula_version": 0, "fingerprint": 0}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("formula_version") != holding_basket.V2_FORMULA_VERSION:
            excluded["formula_version"] += 1
        elif not current or str(row.get("basket_fingerprint") or "").strip() != current:
            excluded["fingerprint"] += 1
        else:
            kept.append(row)
    return {"fingerprint": current, "rows": kept, "total_n": len(rows), "excluded": excluded}


def _v2_baseline_rows(entry: dict) -> dict:
    tables = entry.get("model_shadow_errors")
    raw_rows = tables.get(MODEL_NAME) if isinstance(tables, dict) else None
    raw_rows = [
        row for row in (raw_rows if isinstance(raw_rows, list) else [])
        if isinstance(row, dict) and row.get("formula_version") == holding_basket.FORMULA_VERSION
    ]
    fit_rows = candidate_errors_for_current_formulas(entry.get("candidate_errors")).get("fit")
    return {"raw": raw_rows, "fit": fit_rows if isinstance(fit_rows, list) else []}


def evaluate_v2_cache(cache, *, codes=None, recent_n=DEFAULT_RECENT_N):
    """holding_top10_v2 对 raw / fit 的同日共同样本比较(只读,不改 ``cache``)。

    无显式 ``codes`` 时只列带 v2 样本表的基金;显式过滤保留缺失基金的稳定空行。每只基金
    ``comparisons[baseline][bucket]`` 是 ``compare_holding_candidate`` 的稳定形状(baseline = 基线
    误差表,candidate = 该桶 v2 行)。纯诊断,不含晋升判定。
    """
    if not isinstance(cache, dict):
        raise ValueError("cache root must be an object")
    if isinstance(recent_n, bool) or not isinstance(recent_n, int) or recent_n <= 0:
        raise ValueError("recent_n must be a positive integer")

    def _has_v2(entry):
        tables = entry.get("model_shadow_errors")
        rows = tables.get(V2_MODEL_NAME) if isinstance(tables, dict) else None
        return isinstance(rows, list) and bool(rows)

    explicit = codes is not None
    selected = list(codes) if explicit else sorted(
        code
        for code, entry in cache.items()
        if isinstance(code, str)
        and not code.startswith("_")
        and isinstance(entry, dict)
        and _has_v2(entry)
    )
    out = []
    for code in selected:
        entry = cache.get(code)
        entry = entry if isinstance(entry, dict) else {}
        current = current_v2_rows(entry)
        baselines = _v2_baseline_rows(entry)
        comparisons = {
            baseline: {
                bucket: compare_holding_candidate(
                    baselines[baseline],
                    [row for row in current["rows"] if v2_row_in_bucket(row, bucket)],
                    recent_n=recent_n,
                )
                for bucket in V2_BUCKETS
            }
            for baseline in V2_BASELINES
        }
        out.append({
            "code": code,
            "basket_fingerprint": current["fingerprint"],
            "v2_sample_n": current["total_n"],
            "v2_current_n": len(current["rows"]),
            "v2_excluded": current["excluded"],
            "comparisons": comparisons,
        })
    return out


def print_v2_table(rows, *, recent_n):
    print(f"== {V2_MODEL_NAME} vs raw / fit strictly matched comparison "
          f"(latest {recent_n} common NAV days; current basket only) ==")
    print("code      base  bucket          n  baseMAE   v2MAE    gain    win%")
    print("-" * 72)
    for row in rows:
        excluded = row.get("v2_excluded") or {}
        print(f"{row['code']:<9}v2 rows {row['v2_current_n']}/{row['v2_sample_n']} "
              f"(excluded: version={excluded.get('formula_version', 0)} "
              f"fingerprint={excluded.get('fingerprint', 0)})")
        for baseline in V2_BASELINES:
            for bucket in V2_BUCKETS:
                comp = row["comparisons"][baseline][bucket]
                win = comp.get("win_rate")
                print(
                    f"{'':<9}{baseline:<6}{bucket:<14}{comp['n']:>3}"
                    f"{_fmt(comp.get('baseline_mae'), 9)}{_fmt(comp.get('candidate_mae'))}"
                    f"{_fmt(comp.get('mae_gain'), 8)}"
                    f"{_fmt(win * 100 if win is not None else None, 8, 1)}"
                )
    for baseline in V2_BASELINES:
        cluster = cluster_comparisons([
            {"code": row["code"], "paired_days": row["comparisons"][baseline]["all"].get("paired_days")}
            for row in rows
        ])
        if cluster["date_n"]:
            print(
                f"date-cluster vs {baseline}: dates={cluster['date_n']} funds={cluster['fund_n']} "
                f"baseMAE={cluster['baseline_mae']:.4f} v2MAE={cluster['candidate_mae']:.4f} "
                f"gain={cluster['mae_gain']:+.4f}pp "
                f"positive-days={cluster['positive_gain_date_n']}/{cluster['date_n']}"
            )


def load_cache_file(path: Path):
    """读取显式旧 JSON 快照或当前分片缓存。"""
    return read_cache_at(path)


def _fmt(value, width=7, precision=3):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:>{width}.{precision}f}"
    return f"{'--':>{width}}"


def _fmt_interval(value, precision=3):
    if isinstance(value, list) and len(value) == 2:
        return f"[{value[0]:.{precision}f},{value[1]:.{precision}f}]"
    return "--"


def print_table(rows, *, recent_n):
    print(f"== {MODEL_NAME} strictly matched comparison (latest {recent_n} common NAV days) ==")
    print("code      n/gate  baseMAE candMAE  ampMAE(n)    gain    win%    hit%   corr    amp    cov versions")
    print("-" * 116)
    for row in rows:
        gate = f"{row['n']}/{row['sample_gate']}"
        win = row.get("win_rate")
        hit = row.get("candidate_hit_rate")
        versions = ",".join(row.get("formula_versions") or []) or "--"
        if row.get("unversioned_sample_n"):
            versions = f"{versions}+unversioned:{row['unversioned_sample_n']}"
        # v1.9.13 #3:ampMAE = 滚动幅度校准后前向 MAE(样本自带 diff_amp);n 单独示出,
        # 校准冷启动期/老样本缺席时防小样本假象。
        amp_n = row.get("candidate_amp_n") or 0
        amp_col = f"{_fmt(row.get('candidate_amp_mae'))}({amp_n})"
        print(
            f"{row['code']:<9}{gate:>7}"
            f"{_fmt(row.get('baseline_mae'))}{_fmt(row.get('candidate_mae'))}"
            f"{amp_col:>11}"
            f"{_fmt(row.get('mae_gain'))}"
            f"{_fmt(win * 100 if win is not None else None, precision=1)}"
            f"{_fmt(hit * 100 if hit is not None else None, precision=1)}"
            f"{_fmt(row.get('candidate_corr'))}"
            f"{_fmt(row.get('candidate_amp_ratio'))}"
            f"{_fmt(row.get('candidate_coverage_median'))} {versions}"
        )
        print(
            "         "
            f"strict-win95={_fmt_interval(row.get('strict_win_rate_ci95'))} "
            f"hit95={_fmt_interval(row.get('candidate_hit_rate_ci95'))} "
            f"corr95={_fmt_interval(row.get('candidate_corr_ci95'))} "
            f"LOO gain=[{_fmt(row.get('loo_mae_gain_min'), 0)},"
            f"{_fmt(row.get('loo_mae_gain_max'), 0)}] "
            f"early/late={_fmt(row.get('early_mae_gain'), 0)}/"
            f"{_fmt(row.get('late_mae_gain'), 0)}"
        )

    cluster = cluster_comparisons(rows)
    if cluster["date_n"]:
        print("-" * 104)
        print(
            "date-cluster "
            f"dates={cluster['date_n']} funds={cluster['fund_n']} "
            f"fund-days={cluster['fund_date_n']} "
            f"baseMAE={cluster['baseline_mae']:.4f} "
            f"candMAE={cluster['candidate_mae']:.4f} "
            f"gain={cluster['mae_gain']:+.4f}pp "
            f"positive-days={cluster['positive_gain_date_n']}/{cluster['date_n']} "
            f"date-win={cluster['date_win_rate']:.1%}"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="holding_top10 same-day read-only evaluator")
    parser.add_argument("--cache", type=Path, default=Path("data/quant_engine_cache.json"))
    parser.add_argument("--codes", help="comma-separated fund codes; default discovers holding tables")
    parser.add_argument("--recent", type=int, default=DEFAULT_RECENT_N)
    parser.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--v2", action="store_true",
        help="evaluate holding_top10_v2 against raw holding_top10 and fit (current basket only)",
    )
    args = parser.parse_args(argv)

    try:
        cache = load_cache_file(args.cache)
        if args.v2:
            rows = evaluate_v2_cache(cache, codes=parse_codes(args.codes), recent_n=args.recent)
        else:
            rows = evaluate_cache(
                cache,
                codes=parse_codes(args.codes),
                recent_n=args.recent,
                min_samples=args.min_samples,
            )
    except (OSError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, sort_keys=True))
    elif args.v2:
        print_v2_table(rows, recent_n=args.recent)
    else:
        print_table(rows, recent_n=args.recent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
