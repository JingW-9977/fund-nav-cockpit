#!/usr/bin/env python3
"""只读换源原因报表：逐日对齐 error_history 中选来源与证据账本 session_closed 的
eligible / selected / gate_reasons，按基金列出翻转序列与原因分类，并附滞回反事实。

- 原因分类（逐个翻转日）：
  ``gate_or_availability`` 现任候选当日被门控 / 不可用（账本行 eligible=false）；
  ``score`` 双方当日都 eligible，挑战者按得分中选；
  ``no_ledger_row`` 当日缺任一方账本行（早期历史、账本未覆盖），无法判定；
  ``non_selector_source`` 任一方是均值 / 官方 / 未知来源，不是择源器的候选；
  ``unclassified`` 账本与中选来源自相矛盾等其余情形。
- 滞回反事实：挑战者对现任在决策日**之前**最近 ``--window`` 个共同日上做单侧配对 t，
  p<``--alpha`` 才切换（``stat_inference.hysteresis_decision``）；现任当日被门控则强制切换，
  可用性无从得知时随实际（单列计数），样本不足标 ``insufficient`` 并保持现任。
  误差表是近似复刻（candidate_errors 当前公式行 + model_shadow_errors.holding_top10 当前公式行），
  不复原运行时 holding 严格表的覆盖率 / 篮子 / 官净一致性守门，结论只能看方向。

只读契约：quant cache 走 ``read_cache_at``（不加锁、不建文件）；账本直接读
``valuation_ledger/funds/<sha256(code)>/CURRENT`` 指向的 ``paired_session_closed.json`` 并校验摘要，
不走带锁的 ``ledger_v3.read_store``。不改运行时择源，不写任何文件。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.quant_cache_store import read_cache_at  # noqa: E402
from core.valuation import holding_basket  # noqa: E402
from core.valuation.evaluation import (  # noqa: E402
    _dated_diff_map,
    candidate_errors_for_current_formulas,
)
from scripts import stat_inference  # noqa: E402

SCHEMA = "selection_flip_report_v1"
DEFAULT_ALPHA = 0.10
DEFAULT_WINDOW = 10
DEFAULT_MIN_N = 6
# 中选来源标签前缀 → 候选族（也是账本 candidate 名）；均值 / 官方不是择源器候选。
# 「实时」「混合」是已退役候选（gsz / hybrid，v1.16.0）的标签，留着只为认旧记录。
_SOURCE_FAMILIES = (
    ("持仓穿透", holding_basket.MODEL_NAME),
    ("拟合", "fit"),
    ("实时", "gsz"),
    ("混合", "hybrid"),
    ("均值", "mean"),
    ("官方", "official"),
)
_SELECTOR_FAMILIES = frozenset({"fit", "gsz", "hybrid", holding_basket.MODEL_NAME})


class ReportError(ValueError):
    """输入不可读时显式失败，不按空表出报告。"""


def source_family(label) -> str:
    text = label if isinstance(label, str) else ""
    for prefix, family in _SOURCE_FAMILIES:
        if text.startswith(prefix):
            return family
    return "other"


def _iso_day(value):
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())[:8]
    if len(digits) != 8:
        return None
    try:
        return datetime.strptime(digits, "%Y%m%d").date().isoformat()
    except ValueError:
        return None


def read_ledger_session_closed(ledger_root: Path, code: str):
    """只读取 CURRENT 指向的 paired_session_closed 分区并校验摘要；返回 (status, {(date, candidate): row})。"""
    fund_dir = ledger_root / "funds" / hashlib.sha256(code.encode("utf-8")).hexdigest()
    pointer = fund_dir / "CURRENT"
    try:
        if fund_dir.is_symlink() or not pointer.is_file() or pointer.is_symlink():
            return "missing", {}
        current = json.loads(pointer.read_bytes().decode("utf-8"))
        generation = current.get("generation") if isinstance(current, dict) else None
        digest = (current.get("digests") or {}).get("paired_session_closed") if isinstance(current, dict) else None
        if (not isinstance(generation, str) or not generation.isalnum() or current.get("code") != code
                or not isinstance(digest, str)):
            return "invalid_current", {}
        partition = fund_dir / "generations" / generation / "paired_session_closed.json"
        if partition.is_symlink():
            return "invalid_current", {}
        payload = partition.read_bytes()
    except (OSError, ValueError, AttributeError):
        return "unreadable", {}
    if hashlib.sha256(payload).hexdigest() != digest:
        return "digest_mismatch", {}
    try:
        rows = json.loads(payload.decode("utf-8")).get("rows")
    except (ValueError, AttributeError):
        return "unreadable", {}
    if not isinstance(rows, list):
        return "unreadable", {}
    latest = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("capture_phase") != "session_closed":
            continue
        day, candidate = _iso_day(row.get("target_nav_date")), row.get("candidate")
        if not day or not isinstance(candidate, str):
            continue
        key = (day, candidate)
        stamp = str(row.get("captured_at") or "")
        if key not in latest or stamp >= str(latest[key].get("captured_at") or ""):
            latest[key] = row
    summary = {
        key: {"eligible": row.get("eligible") is True, "selected": row.get("selected") is True,
              "gate_reasons": [r for r in row.get("gate_reasons") or [] if isinstance(r, str)],
              "captured_at": row.get("captured_at")}
        for key, row in latest.items()
    }
    return "ok", summary


def error_tables(entry):
    """近似复刻的逐族带日期误差表 {family: {date: diff}}（当前公式行）。"""
    tables = {}
    current = candidate_errors_for_current_formulas(entry.get("candidate_errors"))
    for family in ("fit",):       # gsz / hybrid 已退役(v1.16.0),当前公式视图里没有它们的表
        dated = _dated_diff_map(current.get(family))
        if dated:
            tables[family] = dated
    shadow = entry.get("model_shadow_errors")
    holding = shadow.get(holding_basket.MODEL_NAME) if isinstance(shadow, dict) else None
    if isinstance(holding, list):
        rows = [row for row in holding if isinstance(row, dict)
                and row.get("formula_version") in (None, holding_basket.FORMULA_VERSION)]
        dated = _dated_diff_map(rows)
        if dated:
            tables[holding_basket.MODEL_NAME] = dated
    return tables


def classify_flip(day, incumbent, challenger, ledger):
    """单个翻转日的原因分类与账本细节。"""
    detail = {"incumbent_row": ledger.get((day, incumbent)), "challenger_row": ledger.get((day, challenger))}
    if incumbent not in _SELECTOR_FAMILIES or challenger not in _SELECTOR_FAMILIES:
        return "non_selector_source", detail
    inc, chal = detail["incumbent_row"], detail["challenger_row"]
    if inc is not None and not inc["eligible"]:
        return "gate_or_availability", detail
    if inc is None or chal is None:
        return "no_ledger_row", detail
    if inc["eligible"] and chal["eligible"] and chal["selected"]:
        return "score", detail
    # 账本与中选来源矛盾:常见于终态槽保留了更早一轮的中选,而账本只留同日最后一次 session_closed 采样。
    detail["note"] = ("challenger_ineligible_in_ledger" if not chal["eligible"]
                      else "challenger_not_selected_in_ledger")
    return "unclassified", detail


def _prior_common(tables, incumbent, challenger, day, window):
    inc, chal = tables.get(incumbent) or {}, tables.get(challenger) or {}
    common = sorted(d for d in set(inc) & set(chal) if d < day)[-window:]
    return [inc[d] for d in common], [chal[d] for d in common]


def fund_report(entry, ledger, *, alpha, window, min_n):
    history = []
    for row in entry.get("error_history") or []:
        if not isinstance(row, dict):
            continue
        day = _iso_day(row.get("date"))
        if day:
            history.append((day, source_family(row.get("source")), row.get("source") or "",
                            stat_inference.finite_values([row.get("diff")])))
    history.sort(key=lambda item: item[0])
    tables = error_tables(entry)
    flips, sequence, counterfactual = [], [], []
    held = None
    cf_counts = {"switch": 0, "stay": 0, "insufficient": 0, "forced_by_gate": 0,
                 "availability_unknown": 0, "non_selector_follow_actual": 0}
    actual_errors, cf_errors = [], []
    for index, (day, family, label, diff) in enumerate(history):
        sequence.append([day, family])
        if index == 0:
            held = family
        else:
            previous = history[index - 1][1]
            if family != previous:
                reason, detail = classify_flip(day, previous, family, ledger)
                flips.append({"date": day, "from": previous, "to": family, "source_label": label,
                              "reason": reason, **detail})
            if family != held:
                inc_row = ledger.get((day, held))
                if held in _SELECTOR_FAMILIES and inc_row is not None and not inc_row["eligible"]:
                    held = family
                    cf_counts["forced_by_gate"] += 1
                elif held not in _SELECTOR_FAMILIES or family not in _SELECTOR_FAMILIES:
                    held = family
                    cf_counts["non_selector_follow_actual"] += 1
                elif inc_row is None:
                    # 账本无现任当日行：无从判断现任是否可用，随实际（单列计数，不算滞回结论）。
                    held = family
                    cf_counts["availability_unknown"] += 1
                else:
                    inc_errors, chal_errors = _prior_common(tables, held, family, day, window)
                    decision = stat_inference.hysteresis_decision(
                        inc_errors, chal_errors, alpha=alpha, min_n=min_n)
                    cf_counts[decision["status"]] += 1
                    if decision["status"] == "switch":
                        held = family
                    if flips and flips[-1]["date"] == day:
                        flips[-1]["hysteresis"] = decision
        counterfactual.append([day, held])
        cf_diff = diff[0] if diff and held == family else (tables.get(held) or {}).get(day)
        if diff and cf_diff is not None:
            actual_errors.append(abs(diff[0]))
            cf_errors.append(abs(cf_diff))
    cf_switches = sum(1 for a, b in zip(counterfactual, counterfactual[1:]) if a[1] != b[1])
    return {
        "days": len(history),
        "switch_count": len(flips),
        "reasons": _count(flip["reason"] for flip in flips),
        "flips": flips,
        "sequence": sequence,
        "counterfactual": {
            "rule": f"one_sided_paired_t_p<{alpha}_prior_{window}_common_days_min_n_{min_n}",
            "sequence": counterfactual,
            "switch_count": cf_switches,
            "decisions": cf_counts,
            "realized_raw_mae": {
                "days": len(actual_errors),
                "actual": round(sum(actual_errors) / len(actual_errors), 6) if actual_errors else None,
                "counterfactual": round(sum(cf_errors) / len(cf_errors), 6) if cf_errors else None,
                "note": "raw 误差（未含展示修正），近似误差表，仅看方向",
            },
        },
    }


def _count(values):
    out = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items()))


def build_report(cache, ledger_root: Path, *, funds=None, alpha=DEFAULT_ALPHA, window=DEFAULT_WINDOW,
                 min_n=DEFAULT_MIN_N, include_all=False):
    selected = None if funds is None else set(funds)
    result_funds, ledger_status = {}, {}
    totals = {"reasons": {}, "actual_switches": 0, "counterfactual_switches": 0}
    scanned = 0
    for code in sorted(c for c in cache if isinstance(c, str) and not c.startswith("_")):
        if selected is not None and code not in selected:
            continue
        entry = cache.get(code)
        if not isinstance(entry, dict):
            continue
        scanned += 1
        status, ledger = read_ledger_session_closed(ledger_root, code)
        ledger_status[status] = ledger_status.get(status, 0) + 1
        report = fund_report(entry, ledger, alpha=alpha, window=window, min_n=min_n)
        report["ledger_status"] = status
        totals["actual_switches"] += report["switch_count"]
        totals["counterfactual_switches"] += report["counterfactual"]["switch_count"]
        for reason, count in report["reasons"].items():
            totals["reasons"][reason] = totals["reasons"].get(reason, 0) + count
        if include_all or report["switch_count"]:
            result_funds[code] = report
    totals["reasons"] = dict(sorted(totals["reasons"].items()))
    return {
        "schema": SCHEMA,
        "read_only": True,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "params": {"alpha": alpha, "window": window, "min_n": min_n},
        "note": "只读审计：不改运行时择源；反事实为近似复刻，只看方向；滞回是否上线另行拍板",
        "summary": {"funds_scanned": scanned, "funds_with_flips": sum(
            1 for r in result_funds.values() if r["switch_count"]), "ledger_status": ledger_status, **totals},
        "funds": result_funds,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--fund", action="append", default=[], help="只看指定基金；可重复")
    parser.add_argument("--alpha", type=float, default=DEFAULT_ALPHA)
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    parser.add_argument("--min-n", type=int, default=DEFAULT_MIN_N)
    parser.add_argument("--all", action="store_true", help="无翻转的基金也输出")
    args = parser.parse_args(argv)
    if not 0.0 < args.alpha < 1.0 or args.window < 2 or args.min_n < 2:
        parser.error("--alpha 须在 (0,1)，--window / --min-n 须 ≥2")
    try:
        try:
            cache = read_cache_at(args.data_dir / "quant_cache")
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReportError(f"quant cache 不可读:{exc}") from exc
        report = build_report(cache, args.data_dir / "valuation_ledger", funds=args.fund or None,
                              alpha=args.alpha, window=args.window, min_n=args.min_n, include_all=args.all)
    except ReportError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
