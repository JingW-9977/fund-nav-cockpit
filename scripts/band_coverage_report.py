#!/usr/bin/env python3
"""只读估值区间覆盖率报表：[low, high] 覆盖率、k68/k80、interval score，按市场桶与区间来源分组。

两种口径：
- 默认 ``recorded``：只用 error_history 行里随配对落盘的区间审计五元组（display_band /
  display_band_low / display_band_high / display_band_source / display_band_n），即展示时
  实际给出的区间，覆盖 = ``low ≤ official ≤ high``。这是前向积累的唯一权威口径；冷启动
  fit_mae×1.5、fit β 校准残差、误差驱动 winner 窗等路径的覆盖率只能靠它。
- ``--reconstruct``：对当前展示策略的历史配对日，用此前 error_history（当前公式行）按回退
  阶梯公式 ``compute_estimate_band``（修正量取 est_raw − est_display，FOF 用 robust）事前重建
  区间作对照基线。排除均值 / 官方来源（运行时这些行 band 恒为 None、用户从未看到区间）与
  持仓穿透 / 校准路径（band 走另一套残差）。前序（与运行时同取当前公式行）不足 5 条时：
  不分公式也够 5 条的标 ``formula_version_boundary``（候选公式 bump 前的样本已不可比），
  30 条窗口已满的标 ``window_truncated``（FIFO 截掉了更早样本），其余标
  ``cold_start_not_reconstructable``（运行时走 fit_mae×1.5，历史 fit_mae 无从复原）。
  重建会把展示时尚未公布的晚到官净也算进前序（QDII 常见），只能当近似基线。

指标：k68 / k80 = 覆盖 68.27% / 80% 所需的 |误差| / band 倍数（最近秩分位）；interval score
按 α=0.2（把 ±band 当 80% 区间）与 α=0.3173（当 1σ 区间）各算一次，越小越好。band 名义水平
尚未定义，报表只描述实测，不改任何展示或学习口径。

只读契约：quant cache 走 ``read_cache_at``（不加锁、不建文件）；基金名称只从
``data/users/*/funds.json`` 取 name 用于市场桶 / FOF 判定，不读份额与成本，输出不含用户信息。
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.quant_cache_store import read_cache_at  # noqa: E402
from core.safe_num import safe_finite  # noqa: E402
from core.valuation import champion_model, evaluation, evidence_ledger, regions  # noqa: E402
from core.valuation.convertible_mix import DISPLAY_SOURCE as _CONVERTIBLE_DISPLAY_SOURCE  # noqa: E402
from core.valuation.constants import (  # noqa: E402
    _BAND_MIN_PP,
    _BAND_MIN_SAMPLES,
    _DISPLAY_BAND_FIELDS,
    _DISPLAY_POLICY_VERSION,
    _ERROR_HISTORY_MAX,
    _normalise_display_policy_version,
)

SCHEMA = "band_coverage_report_v1"
BUCKETS = ("qdii", "domestic", "bond", "fof")
ALPHAS = (("0.2", 0.2), ("0.3173", 0.3173))
_FLOOR_EPS = 1e-9


class ReportError(ValueError):
    """输入不可读时显式失败，不按空表出报告。"""


def fund_names(data_dir: Path) -> dict:
    """各用户持仓的基金名称（只取 code → name，首见为准）；缺目录返回空。"""
    names = {}
    users = data_dir / "users"
    if not users.is_dir():
        return names
    for path in sorted(users.glob("*/funds.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = payload.get("funds") if isinstance(payload, dict) else payload
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, dict) and isinstance(row.get("code"), str) and isinstance(row.get("name"), str):
                names.setdefault(row["code"].strip(), row["name"])
    return names


def fund_bucket(entry, name, code=None) -> tuple[str, bool]:
    """(市场桶, 是否 FOF)。bond_fof 再按 FOF 判定拆成 fof / bond；FOF 口径与运行时同为名称含 FOF。
    给了基金代码时与运行时一样带上正式资料里的官方市场证据(v1.16.0)。"""
    labels = (name,) if name else ()
    contract = evidence_ledger.target_market_contract_for(code, strategy=entry.get("strategy"), fund_labels=labels)
    is_fof = regions.is_fof_like(name)
    bucket = contract["bucket"]
    if bucket == "bond_fof":
        source = str(contract.get("bucket_source") or "")
        bucket = "fof" if is_fof or source.startswith(("algo_id:FOF", "label_fof")) else "bond"
    return (bucket if bucket in BUCKETS else "domestic"), is_fof


def _day(value):
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())[:8]
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}" if len(digits) == 8 else None


def interval_score(low, high, observed, alpha):
    """Gneiting-Raftery interval score：宽度 + 越界罚分（2/α 倍越界量）。"""
    penalty = 0.0
    if observed < low:
        penalty = (2.0 / alpha) * (low - observed)
    elif observed > high:
        penalty = (2.0 / alpha) * (observed - high)
    return (high - low) + penalty


def _nearest_rank(sorted_values, q):
    if not sorted_values:
        return None
    return sorted_values[max(0, math.ceil(q * len(sorted_values)) - 1)]


def summarize(samples):
    """samples: [{"low", "high", "center", "official"}]；返回覆盖率与分位、IS。"""
    if not samples:
        return {"n": 0}
    covered = sum(1 for s in samples if s["low"] <= s["official"] <= s["high"])
    ratios = sorted(abs(s["official"] - s["center"]) / ((s["high"] - s["low"]) / 2.0)
                    for s in samples if s["high"] > s["low"])
    halves = [(s["high"] - s["low"]) / 2.0 for s in samples]
    out = {
        "n": len(samples),
        "coverage": round(covered / len(samples), 4),
        "k68": round(_nearest_rank(ratios, 0.6827), 4) if ratios else None,
        "k80": round(_nearest_rank(ratios, 0.8), 4) if ratios else None,
        "median_band": round(statistics.median(halves), 4),
        "share_band_at_floor": round(sum(1 for h in halves if h <= _BAND_MIN_PP + _FLOOR_EPS) / len(samples), 4),
    }
    for label, alpha in ALPHAS:
        scores = [interval_score(s["low"], s["high"], s["official"], alpha) for s in samples]
        out[f"interval_score_alpha_{label}"] = round(statistics.fmean(scores), 4)
    return out


def _current_display_row(row):
    """当前展示策略、展示误差有效的配对行 → (date, est_display, official, diff_display, est_raw) 或 None。"""
    if not isinstance(row, dict):
        return None
    diff_display = safe_finite(row.get("diff_display"))
    if diff_display is None:
        return None
    # v1.15.2:被记账台候选接管展示的行记在它自己那一段的身份下;身份、标签、来源证据成组成立的照样算
    # 「当前展示」(它就是那一天页面上的值与区间)。不成组的、别的版本的都不要。
    # 身份里的全局版本也要是当前的(Review 第二轮 P2-6):以后升全局展示策略时,旧版本下的候选行不混进来。
    if champion_model.claims_takeover(row):
        if not champion_model.current_takeover(row, _DISPLAY_POLICY_VERSION):
            return None
    elif _normalise_display_policy_version(row, has_display=True) != _DISPLAY_POLICY_VERSION:
        return None
    day = _day(row.get("date"))
    official = safe_finite(row.get("official"))
    estimate = safe_finite(row.get("est_display"))
    if day is None or official is None or estimate is None:
        return None
    return day, estimate, official, diff_display, safe_finite(row.get("est_raw"))


def recorded_samples(entry, excluded):
    out = []
    for row in entry.get("error_history") or []:
        parsed = _current_display_row(row)
        if parsed is None:
            continue
        group = evaluation.display_band_group(*(row.get(key) for key in _DISPLAY_BAND_FIELDS))
        if group is None:
            excluded["no_recorded_band"] = excluded.get("no_recorded_band", 0) + 1
            continue
        _day_s, estimate, official, _diff, _raw = parsed
        out.append({"low": group["display_band_low"], "high": group["display_band_high"],
                    "center": estimate, "official": official, "source": group["display_band_source"]})
    return out


def reconstructed_samples(entry, is_fof, excluded):
    history = entry.get("error_history") if isinstance(entry.get("error_history"), list) else []
    current = [row for row in evaluation.raw_history_for_current_formulas(history) if _day(row.get("date"))]
    window_full = len(history) >= _ERROR_HISTORY_MAX
    out = []

    def skip(reason):
        excluded[reason] = excluded.get(reason, 0) + 1

    for row in history:
        parsed = _current_display_row(row)
        if parsed is None:
            continue
        day, estimate, official, _diff, raw = parsed
        source = str(row.get("source") or "")
        display_source = str(row.get("display_source") or "")
        if source == "均值" or source.startswith("官方"):
            skip("mean_or_official_source")
            continue
        # 持仓穿透、两条「·校准」与 v1.12.43 三指数 canary 的区间都不走回退口径(各用自己的残差序列),
        # 不能拿 raw 混合表重建。
        # v1.15.2 记账台候选接管的行同理:区间只吃候选自己的展示残差。
        if (
            source.startswith("持仓穿透")
            or "校准" in display_source
            or display_source == _CONVERTIBLE_DISPLAY_SOURCE
            or champion_model.claims_takeover(row)
        ):
            skip("non_fallback_band_path")
            continue
        if raw is None:
            skip("missing_est_raw")
            continue
        prior = [r for r in current if _day(r.get("date")) < day]
        band, band_source, _n = evaluation.compute_estimate_band(
            prior, None, applied_correction=raw - estimate, robust=is_fof)
        if band is None:
            prior_all = sum(1 for r in history if isinstance(r, dict) and (_day(r.get("date")) or "9") < day
                            and safe_finite(r.get("diff")) is not None)
            if prior_all >= _BAND_MIN_SAMPLES:
                skip("formula_version_boundary")
            else:
                skip("window_truncated" if window_full else "cold_start_not_reconstructable")
            continue
        out.append({"low": estimate - band, "high": estimate + band, "center": estimate,
                    "official": official, "source": band_source})
    return out


def build_report(cache, names, *, reconstruct=False, funds=None):
    selected = None if funds is None else set(funds)
    by_bucket = {bucket: [] for bucket in BUCKETS}
    by_source, everything, excluded = {}, [], {}
    scanned = 0
    for code in sorted(c for c in cache if isinstance(c, str) and not c.startswith("_")):
        entry = cache.get(code)
        if not isinstance(entry, dict) or (selected is not None and code not in selected):
            continue
        scanned += 1
        bucket, is_fof = fund_bucket(entry, names.get(code), code)
        samples = (reconstructed_samples(entry, is_fof, excluded) if reconstruct
                   else recorded_samples(entry, excluded))
        for sample in samples:
            by_bucket[bucket].append(sample)
            by_source.setdefault(sample["source"], []).append(sample)
            everything.append(sample)
    limitations = ["error_history 每只只留最近 30 个净值日，长期覆盖率需定期跑本报表留档"]
    if reconstruct:
        limitations += [
            "重建只覆盖回退阶梯路径；误差驱动 winner 窗 / fit β / 持仓 / 冷启动区间以 recorded 口径为准",
            "重建前序含展示时尚未公布的晚到官净，非展示当时的精确区间",
        ]
    return {
        "schema": SCHEMA,
        "read_only": True,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "reconstruct" if reconstruct else "recorded",
        "display_policy_version": _DISPLAY_POLICY_VERSION,
        "note": "只描述实测：band 名义水平未定义；k68/k80 为覆盖 68.27%/80% 所需倍数；"
                "IS α=0.2 把 ±band 当 80% 区间、α=0.3173 当 1σ 区间",
        "funds_scanned": scanned,
        "overall": summarize(everything),
        "by_bucket": {bucket: summarize(samples) for bucket, samples in by_bucket.items()},
        "by_band_source": {source: summarize(samples) for source, samples in sorted(by_source.items())},
        "excluded": dict(sorted(excluded.items())),
        "limitations": limitations,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--reconstruct", action="store_true", help="按回退公式事前重建历史区间作对照基线")
    parser.add_argument("--fund", action="append", default=[], help="只看指定基金；可重复")
    args = parser.parse_args(argv)
    try:
        try:
            cache = read_cache_at(args.data_dir / "quant_cache")
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReportError(f"quant cache 不可读:{exc}") from exc
        from core.valuation import market_facts     # 延迟导入:本脚本 import 时不载入运行时配置
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            report = build_report(cache, fund_names(args.data_dir), reconstruct=args.reconstruct,
                                  funds=args.fund or None)
    except ReportError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
