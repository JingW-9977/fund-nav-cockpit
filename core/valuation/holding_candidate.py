"""Holding-model comparison and source-selection validation helpers.

This module deliberately contains only pure helpers.  It does not read cache
files or make IO-side promotion decisions.  Callers pass persisted tables and
the current basket snapshot explicitly.
"""
from __future__ import annotations

import math
import re
from datetime import date as calendar_date

from core.safe_num import finite_mean, safe_finite
from core.valuation import ensemble, evaluation, holding_basket
from core.valuation.constants import (
    _CANDIDATE_FORMULA_VERSIONS,
    _PROMOTE_STALE_MAX_LAG_DAYS,
)
from core.valuation.quality import model_shadow_stats

_DEFAULT_RECENT_N = 10
_TIE_ABS_TOL = 1e-12
_CI95_Z = 1.959963984540054
_PREFIX_MIN_N = 3
_AMP_CANARY_RECENT_N = 20
# 与 0A 预注册及 fallback offset 候选保持同一价值口径：高误差基金可走 0.03pp 绝对改善，
# 低误差基金可走 8% 相对改善；两者取 OR，但仍须 bias/P90/max/双窗/Wilson 全部通过。
_AMP_CANARY_MIN_ABSOLUTE_GAIN_PP = 0.03
_AMP_CANARY_MIN_RELATIVE_GAIN = 0.08
_AMP_CANARY_ABSOLUTE_BIAS_LIMIT_PP = 0.05
_AMP_CANARY_P90_MAX_DEGRADATION = 0.05


def _compact_date(value):
    compact = re.sub(r"\D", "", str(value or ""))[:8]
    if len(compact) != 8:
        return ""
    try:
        calendar_date.fromisoformat(_iso_date(compact))
    except ValueError:
        return ""
    return compact


def _iso_date(compact):
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"


def selection_error_tables(
    incumbent_method,
    incumbent_errors,
    holding_errors,
    *,
    basket_fingerprint="",
):
    """Build strict same-day tables for an incumbent-vs-holding challenge.

    Holding rows must use the current formula, meet the live coverage floor,
    and carry a basket NAV date equal to their error date.  Existing v2 rows
    without a fingerprint are grandfathered once; rows that do carry one must
    match the current disclosed basket.  Official values must also agree with
    the incumbent row for the same day.
    """
    incumbent_by_date = {}
    if isinstance(incumbent_errors, list):
        for row in incumbent_errors:
            if not isinstance(row, dict):
                continue
            compact = _compact_date(row.get("date"))
            diff = _finite_float(row.get("diff"))
            official = _finite_float(row.get("official"))
            if not compact or diff is None or official is None:
                continue
            incumbent_by_date[compact] = {
                **row,
                "date": _iso_date(compact),
                "diff": diff,
                "official": official,
            }

    holding_by_date = {}
    if isinstance(holding_errors, list):
        for row in holding_errors:
            if not isinstance(row, dict):
                continue
            compact = _compact_date(row.get("date"))
            basket_date = _compact_date(row.get("basket_nav_date"))
            diff = _finite_float(row.get("diff"))
            official = _finite_float(row.get("official"))
            coverage = _finite_float(row.get("quote_coverage_ratio"))
            fresh_coverage = _finite_float(row.get("fresh_quote_coverage_ratio"))
            row_fingerprint = str(row.get("basket_fingerprint") or "").strip()
            if (
                not compact
                or basket_date != compact
                or diff is None
                or official is None
                or coverage is None
                or coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
                or (
                    "fresh_quote_coverage_ratio" in row
                    and (
                        fresh_coverage is None
                        or fresh_coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
                    )
                )
                or row.get("formula_version") != holding_basket.FORMULA_VERSION
                or (basket_fingerprint and row_fingerprint and row_fingerprint != basket_fingerprint)
            ):
                continue
            incumbent = incumbent_by_date.get(compact)
            if incumbent is None or not math.isclose(
                official, incumbent["official"], rel_tol=0.0, abs_tol=1e-9
            ):
                continue
            holding_by_date[compact] = {
                **row,
                "date": _iso_date(compact),
                "diff": diff,
                "official": official,
            }

    common = sorted(set(incumbent_by_date) & set(holding_by_date))
    # Do not let a stopped holding feed win forever on an old common window.
    # Reuse the established seven-calendar-day shadow-candidate staleness policy.
    if common and incumbent_by_date:
        try:
            incumbent_latest = calendar_date.fromisoformat(_iso_date(max(incumbent_by_date)))
            common_latest = calendar_date.fromisoformat(_iso_date(max(common)))
        except ValueError:
            common = []
        else:
            if (incumbent_latest - common_latest).days > _PROMOTE_STALE_MAX_LAG_DAYS:
                common = []
    return {
        incumbent_method: [incumbent_by_date[d] for d in common],
        holding_basket.MODEL_NAME: [holding_by_date[d] for d in common],
    }


def has_raw_mae_gain(
    tables,
    incumbent_method,
    *,
    min_samples,
    min_gain_pp,
):
    """Whether holding beats the incumbent raw MAE on the same evidence window."""
    stats = evaluation.comparable_candidate_stats(tables, min_samples=min_samples)
    incumbent = stats.get(incumbent_method)
    holding = stats.get(holding_basket.MODEL_NAME)
    if incumbent is None or holding is None:
        return False
    return (incumbent[0] - holding[0]) + _TIE_ABS_TOL >= min_gain_pp


def _amp_canary_empty(reason):
    """Stable fail-closed result shape for the independent amp canary gate."""
    return {
        "eligible": False,
        "reason": reason,
        "sample_n": 0,
        "dates": [],
        "beta": None,
        "dated_diffs": [],
        "fit_raw_mae": None,
        "fit_mae": None,
        "value_baseline_kind": None,
        "value_baseline_mae": None,
        "amp_mae": None,
        "gain_pp": None,
        "relative_gain": None,
        "fit_raw_bias": None,
        "fit_bias": None,
        "bias_baseline_kind": None,
        "relative_bias_limit": None,
        "amp_bias": None,
        "fit_raw_p90": None,
        "fit_p90": None,
        "p90_baseline_kind": None,
        "value_baseline_p90": None,
        "amp_p90": None,
        "fit_raw_max": None,
        "fit_max": None,
        "max_baseline_kind": None,
        "value_baseline_max": None,
        "amp_max": None,
        "fit_raw_early_gain_pp": None,
        "fit_early_gain_pp": None,
        "early_baseline_kind": None,
        "early_gain_pp": None,
        "fit_raw_late_gain_pp": None,
        "fit_late_gain_pp": None,
        "late_baseline_kind": None,
        "late_gain_pp": None,
        "strict_baseline_kind": None,
        "fit_raw_strict_win_rate_ci95": None,
        "fit_strict_win_rate_ci95": None,
        "strict_win_n": 0,
        "strict_loss_n": 0,
        "strict_compare_n": 0,
        "strict_win_rate": None,
        "strict_win_rate_ci95": None,
        "bias_exception_used": False,
    }


def holding_amp_canary_decision(
    fit_errors,
    holding_errors,
    *,
    basket_fingerprint,
    recent_n=_AMP_CANARY_RECENT_N,
    min_samples=_AMP_CANARY_RECENT_N,
    allow_bias_exception=False,
):
    """Evaluate ``holding_top10_amp`` against fit on one strict forward window.

    This is deliberately independent from the raw-holding selector.  Amp residuals are
    recomputed from current-formula raw rows with prefix-only β learning, then paired with
    current-formula fit rows on the exact same official NAV dates.  The fit baseline uses a
    prefix-only approximation of its adaptive display correction: this replay uses fit's own valid
    dates rather than the selector's cross-candidate common window, and applies the correction on
    every scored date rather than only when error-driven selection chooses fit.  Because that
    approximation can either help or hurt fit, every statistical gate must pass against both raw
    and corrected fit: scalar thresholds use the stricter summary, while the Wilson daily-win gate
    is checked on both complete sequences.  Current basket identity, capture-date alignment and
    both quote-coverage fields are evidence boundaries.

    The absolute 0.05pp bias limit is intentionally separate from the relative-bias guard.
    ``allow_bias_exception`` may bypass only that absolute limit; every other gate remains
    mandatory.  No additive correction is applied to the amp sequence or returned for live use.
    """
    if (
        isinstance(recent_n, bool)
        or not isinstance(recent_n, int)
        or recent_n <= 0
        or isinstance(min_samples, bool)
        or not isinstance(min_samples, int)
        or min_samples <= 0
        or min_samples > recent_n
    ):
        raise ValueError("recent_n/min_samples must be positive integers with min_samples <= recent_n")

    fingerprint = str(basket_fingerprint or "").strip()
    if not fingerprint:
        return _amp_canary_empty("missing_current_basket")
    if not isinstance(fit_errors, list) or not isinstance(holding_errors, list):
        return _amp_canary_empty("missing_evidence")

    fit_version = _CANDIDATE_FORMULA_VERSIONS["fit"]
    if any(
        isinstance(row, dict) and row.get("formula_version") != fit_version
        for row in fit_errors
    ):
        return _amp_canary_empty("fit_formula_mismatch")
    if any(
        isinstance(row, dict)
        and row.get("formula_version") != holding_basket.FORMULA_VERSION
        for row in holding_errors
    ):
        return _amp_canary_empty("holding_formula_mismatch")
    if any(
        isinstance(row, dict)
        and str(row.get("basket_fingerprint") or "").strip()
        and str(row.get("basket_fingerprint") or "").strip() != fingerprint
        for row in holding_errors
    ):
        return _amp_canary_empty("basket_fingerprint_mismatch")

    fit_by_date = {}
    for row in fit_errors:
        if not isinstance(row, dict):
            continue
        compact = _compact_date(row.get("date"))
        diff = _finite_float(row.get("diff"))
        official = _finite_float(row.get("official"))
        if not compact or diff is None or official is None:
            continue
        fit_by_date[compact] = {
            **row,
            "date": _iso_date(compact),
            "diff": diff,
            "official": official,
        }

    holding_by_date = {}
    for row in holding_errors:
        if not isinstance(row, dict):
            continue
        compact = _compact_date(row.get("date"))
        basket_date = _compact_date(row.get("basket_nav_date"))
        est = _finite_float(row.get("est"))
        official = _finite_float(row.get("official"))
        coverage = _finite_float(row.get("quote_coverage_ratio"))
        fresh_coverage = _finite_float(row.get("fresh_quote_coverage_ratio"))
        row_fingerprint = str(row.get("basket_fingerprint") or "").strip()
        if (
            not compact
            or basket_date != compact
            or est is None
            or official is None
            or coverage is None
            or coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
            or fresh_coverage is None
            or fresh_coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
            or row_fingerprint != fingerprint
        ):
            continue
        holding_by_date[compact] = {
            **row,
            "date": _iso_date(compact),
            "est": est,
            "official": official,
        }

    strict_holding = [holding_by_date[key] for key in sorted(holding_by_date)]
    beta = evaluation.rolling_amplitude_beta(strict_holding)
    if beta is None:
        return _amp_canary_empty("beta_unavailable")
    amp_by_date = {
        _compact_date(date_value): diff
        for date_value, diff in evaluation.amplitude_calibrated_dated_diffs(strict_holding)
        if _compact_date(date_value)
    }
    fit_corrected = ensemble.rolling_corrected_dated_diffs(
        [
            (compact, fit_by_date[compact]["diff"])
            for compact in sorted(fit_by_date)
        ],
        prior_n=_DEFAULT_RECENT_N,
    )
    if fit_corrected is None:
        return _amp_canary_empty("fit_correction_unavailable")
    fit_corrected_by_date = dict(fit_corrected)

    common = []
    for compact in sorted(set(fit_by_date) & set(fit_corrected_by_date) & set(amp_by_date)):
        fit_row = fit_by_date[compact]
        holding_row = holding_by_date.get(compact)
        fit_corrected_diff = _finite_float(fit_corrected_by_date[compact])
        amp_diff = _finite_float(amp_by_date[compact])
        if holding_row is None or fit_corrected_diff is None or amp_diff is None or not math.isclose(
            fit_row["official"], holding_row["official"], rel_tol=0.0, abs_tol=1e-9,
        ):
            continue
        common.append((compact, fit_row["diff"], fit_corrected_diff, amp_diff))

    if common and fit_by_date:
        fit_latest = calendar_date.fromisoformat(_iso_date(max(fit_by_date)))
        common_latest = calendar_date.fromisoformat(_iso_date(common[-1][0]))
        if (fit_latest - common_latest).days > _PROMOTE_STALE_MAX_LAG_DAYS:
            return _amp_canary_empty("stale_common_window")

    scored = common[-recent_n:]
    if len(scored) < min_samples:
        result = _amp_canary_empty("insufficient_forward_samples")
        result["sample_n"] = len(scored)
        result["dates"] = [_iso_date(row[0]) for row in scored]
        result["dated_diffs"] = [(_iso_date(row[0]), round(row[3], 4)) for row in scored]
        result["beta"] = beta
        return result

    fit_raw_diffs = [row[1] for row in scored]
    fit_diffs = [row[2] for row in scored]
    amp_diffs = [row[3] for row in scored]
    fit_raw_abs = [abs(value) for value in fit_raw_diffs]
    fit_abs = [abs(value) for value in fit_diffs]
    amp_abs = [abs(value) for value in amp_diffs]
    n = len(scored)
    fit_raw_mae = sum(fit_raw_abs) / n
    fit_mae = sum(fit_abs) / n
    amp_mae = sum(amp_abs) / n
    fit_raw_bias = sum(fit_raw_diffs) / n
    fit_bias = sum(fit_diffs) / n
    amp_bias = sum(amp_diffs) / n


    use_raw_baseline = fit_raw_mae <= fit_mae
    value_baseline_kind = "fit_raw" if use_raw_baseline else "fit_corrected"
    value_baseline_mae = min(fit_raw_mae, fit_mae)
    gain_pp = value_baseline_mae - amp_mae
    relative_gain = (
        gain_pp / value_baseline_mae if value_baseline_mae > _TIE_ABS_TOL else 0.0
    )

    def _p90(values):
        ordered = sorted(values)
        return ordered[max(1, math.ceil(0.9 * len(ordered))) - 1]

    def _baseline_kind(raw_value, corrected_value):
        return "fit_raw" if raw_value <= corrected_value else "fit_corrected"

    def _strict_stats(baseline_abs):
        win_n = sum(
            amp_value < fit_value - _TIE_ABS_TOL
            for fit_value, amp_value in zip(baseline_abs, amp_abs)
        )
        loss_n = sum(
            amp_value > fit_value + _TIE_ABS_TOL
            for fit_value, amp_value in zip(baseline_abs, amp_abs)
        )
        compare_n = win_n + loss_n
        return win_n, loss_n, compare_n, _wilson_ci95(win_n, compare_n)

    split = n // 2
    fit_raw_early_gain = (
        sum(fit_raw_abs[:split]) / split - sum(amp_abs[:split]) / split
        if split else None
    )
    fit_early_gain = (
        sum(fit_abs[:split]) / split - sum(amp_abs[:split]) / split
        if split else None
    )
    early_gain = min(fit_raw_early_gain, fit_early_gain) if split else None
    early_baseline_kind = (
        _baseline_kind(fit_raw_early_gain, fit_early_gain) if split else None
    )
    late_n = n - split
    fit_raw_late_gain = (
        sum(fit_raw_abs[split:]) / late_n - sum(amp_abs[split:]) / late_n
        if late_n else None
    )
    fit_late_gain = (
        sum(fit_abs[split:]) / late_n - sum(amp_abs[split:]) / late_n
        if late_n else None
    )
    late_gain = min(fit_raw_late_gain, fit_late_gain) if late_n else None
    late_baseline_kind = (
        _baseline_kind(fit_raw_late_gain, fit_late_gain) if late_n else None
    )
    fit_raw_strict = _strict_stats(fit_raw_abs)
    fit_strict = _strict_stats(fit_abs)
    raw_ci_lower = fit_raw_strict[3][0] if fit_raw_strict[3] is not None else -math.inf
    fit_ci_lower = fit_strict[3][0] if fit_strict[3] is not None else -math.inf
    if raw_ci_lower <= fit_ci_lower:
        strict_baseline_kind = "fit_raw"
        strict_win_n, strict_loss_n, strict_compare_n, win_ci = fit_raw_strict
    else:
        strict_baseline_kind = "fit_corrected"
        strict_win_n, strict_loss_n, strict_compare_n, win_ci = fit_strict
    absolute_bias_failed = abs(amp_bias) > _AMP_CANARY_ABSOLUTE_BIAS_LIMIT_PP + _TIE_ABS_TOL
    bias_baseline_kind = _baseline_kind(abs(fit_raw_bias), abs(fit_bias))
    relative_bias_limit = min(abs(fit_raw_bias), abs(fit_bias))
    fit_raw_p90 = _p90(fit_raw_abs)
    fit_p90 = _p90(fit_abs)
    p90_baseline_kind = _baseline_kind(fit_raw_p90, fit_p90)
    value_baseline_p90 = min(fit_raw_p90, fit_p90)
    amp_p90 = _p90(amp_abs)
    fit_raw_max = max(fit_raw_abs)
    fit_max = max(fit_abs)
    max_baseline_kind = _baseline_kind(fit_raw_max, fit_max)
    value_baseline_max = min(fit_raw_max, fit_max)
    amp_max = max(amp_abs)

    result = _amp_canary_empty("eligible")
    result.update({
        "sample_n": n,
        "dates": [_iso_date(row[0]) for row in scored],
        "beta": beta,
        "dated_diffs": [(_iso_date(row[0]), round(row[3], 4)) for row in scored],
        "fit_raw_mae": round(fit_raw_mae, 4),
        "fit_mae": round(fit_mae, 4),
        "value_baseline_kind": value_baseline_kind,
        "value_baseline_mae": round(value_baseline_mae, 4),
        "amp_mae": round(amp_mae, 4),
        "gain_pp": round(gain_pp, 4),
        "relative_gain": round(relative_gain, 4),
        "fit_raw_bias": round(fit_raw_bias, 4),
        "fit_bias": round(fit_bias, 4),
        "bias_baseline_kind": bias_baseline_kind,
        "relative_bias_limit": round(relative_bias_limit, 4),
        "amp_bias": round(amp_bias, 4),
        "fit_raw_p90": round(fit_raw_p90, 4),
        "fit_p90": round(fit_p90, 4),
        "p90_baseline_kind": p90_baseline_kind,
        "value_baseline_p90": round(value_baseline_p90, 4),
        "amp_p90": round(amp_p90, 4),
        "fit_raw_max": round(fit_raw_max, 4),
        "fit_max": round(fit_max, 4),
        "max_baseline_kind": max_baseline_kind,
        "value_baseline_max": round(value_baseline_max, 4),
        "amp_max": round(amp_max, 4),
        "fit_raw_early_gain_pp": (
            round(fit_raw_early_gain, 4) if fit_raw_early_gain is not None else None
        ),
        "fit_early_gain_pp": round(fit_early_gain, 4) if fit_early_gain is not None else None,
        "early_baseline_kind": early_baseline_kind,
        "early_gain_pp": round(early_gain, 4) if early_gain is not None else None,
        "fit_raw_late_gain_pp": (
            round(fit_raw_late_gain, 4) if fit_raw_late_gain is not None else None
        ),
        "fit_late_gain_pp": round(fit_late_gain, 4) if fit_late_gain is not None else None,
        "late_baseline_kind": late_baseline_kind,
        "late_gain_pp": round(late_gain, 4) if late_gain is not None else None,
        "strict_baseline_kind": strict_baseline_kind,
        "fit_raw_strict_win_rate_ci95": fit_raw_strict[3],
        "fit_strict_win_rate_ci95": fit_strict[3],
        "strict_win_n": strict_win_n,
        "strict_loss_n": strict_loss_n,
        "strict_compare_n": strict_compare_n,
        "strict_win_rate": (
            round(strict_win_n / strict_compare_n, 4) if strict_compare_n else None
        ),
        "strict_win_rate_ci95": win_ci,
        "bias_exception_used": bool(absolute_bias_failed and allow_bias_exception),
    })

    value_pass = (
        gain_pp + _TIE_ABS_TOL >= _AMP_CANARY_MIN_ABSOLUTE_GAIN_PP
        or relative_gain + _TIE_ABS_TOL >= _AMP_CANARY_MIN_RELATIVE_GAIN
    )
    if not value_pass:
        result["reason"] = "insufficient_historical_gain"
    elif abs(amp_bias) > relative_bias_limit + _TIE_ABS_TOL:
        result["reason"] = "relative_bias_guard_failed"
    elif absolute_bias_failed and not allow_bias_exception:
        result["reason"] = "absolute_bias_guard_failed"
    elif amp_p90 > value_baseline_p90 * (1 + _AMP_CANARY_P90_MAX_DEGRADATION) + _TIE_ABS_TOL:
        result["reason"] = "p90_guard_failed"
    elif amp_max > value_baseline_max + _TIE_ABS_TOL:
        result["reason"] = "max_guard_failed"
    elif early_gain is None or late_gain is None or early_gain < -_TIE_ABS_TOL or late_gain < -_TIE_ABS_TOL:
        result["reason"] = "window_stability_failed"
    elif (
        fit_raw_strict[3] is None
        or fit_raw_strict[3][0] <= 0.5 + _TIE_ABS_TOL
        or fit_strict[3] is None
        or fit_strict[3][0] <= 0.5 + _TIE_ABS_TOL
    ):
        result["reason"] = "strict_win_rate_guard_failed"
    else:
        result["eligible"] = True
    return result


def _empty_result(*, official_mismatch_n=0):
    """Return the comparator's stable empty shape."""
    return {
        "n": 0,
        "dates": [],
        "paired_days": [],
        "baseline_mae": None,
        "baseline_bias": None,
        "baseline_hit_rate": None,
        "baseline_direction_n": 0,
        "baseline_corr": None,
        "baseline_amp_ratio": None,
        "candidate_mae": None,
        "candidate_bias": None,
        "candidate_hit_rate": None,
        "candidate_hit_rate_ci95": None,
        "candidate_direction_n": 0,
        "candidate_corr": None,
        "candidate_amp_ratio": None,
        "candidate_amp_mae": None,
        "candidate_amp_n": 0,
        "candidate_coverage_median": None,
        "candidate_coverage_min": None,
        "candidate_coverage_n": 0,
        "win_rate": None,
        "win_rate_ci95": None,
        "strict_win_rate": None,
        "strict_win_rate_ci95": None,
        "strict_win_n": 0,
        "strict_loss_n": 0,
        "strict_compare_n": 0,
        "win_n": 0,
        "tie_n": 0,
        "loss_n": 0,
        "mae_gain": None,
        "relative_gain": None,
        "candidate_corr_ci95": None,
        "loo_mae_gain_min": None,
        "loo_mae_gain_max": None,
        "early_mae_gain": None,
        "late_mae_gain": None,
        "prefix_mae_gain_min_from_3": None,
        "official_mismatch_n": official_mismatch_n,
    }


def _nonempty_date(row):
    if not isinstance(row, dict):
        return None
    raw = row.get("date")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    return value or None


def _finite_float(value):
    """委托 `core.safe_num.safe_finite`(v1.9.26 收敛到真源)。

    与 `holding_basket._finite_float` 原为两份逐字重复的实现,都少捕 `OverflowError`。
    """
    return safe_finite(value)


def _baseline_by_date(rows):
    """Index valid error_history rows; a later valid duplicate wins."""
    indexed = {}
    if not isinstance(rows, list):
        return indexed
    for row in rows:
        date = _nonempty_date(row)
        if date is None:
            continue
        diff = _finite_float(row.get("diff"))
        official = _finite_float(row.get("official"))
        if diff is None or official is None:
            continue
        indexed[date] = {"diff": diff, "official": official}
    return indexed


def _candidate_by_date(rows):
    """Index valid model_shadow_errors rows; a later valid duplicate wins."""
    indexed = {}
    if not isinstance(rows, list):
        return indexed
    for row in rows:
        date = _nonempty_date(row)
        if date is None:
            continue
        est = _finite_float(row.get("est"))
        official = _finite_float(row.get("official"))
        if est is None or official is None:
            continue
        indexed[date] = {
            "est": est,
            "official": official,
            "quote_coverage_ratio": _finite_float(row.get("quote_coverage_ratio")),
            # v1.9.13 #3:滚动幅度校准后误差(样本配对当日 forward 学出);老样本无此键 → None。
            "diff_amp": _finite_float(row.get("diff_amp")),
        }
    return indexed


def _mean(values):
    # T42(v1.10.17):委托 finite_mean —— 单值有限不代表和有限(1e308+1e308 → inf)
    return finite_mean(values) if values else None


def _wilson_ci95(successes, n):
    """Two-sided Wilson score interval for a binomial proportion."""
    if n <= 0:
        return None
    p = successes / n
    z2 = _CI95_Z ** 2
    denominator = 1 + z2 / n
    center = (p + z2 / (2 * n)) / denominator
    half = (
        _CI95_Z
        * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
        / denominator
    )
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def _fisher_corr_ci95(corr, n):
    """Approximate Pearson-r interval; unavailable for fewer than four pairs."""
    if corr is None or n <= 3:
        return None
    if corr <= -1.0:
        return [-1.0, -1.0]
    if corr >= 1.0:
        return [1.0, 1.0]
    center = math.atanh(corr)
    half = _CI95_Z / math.sqrt(n - 3)
    return [round(math.tanh(center - half), 4), round(math.tanh(center + half), 4)]


def _robust_gain_metrics(pairs):
    """Small-sample diagnostics based only on already matched forward days."""
    chronological = list(reversed(pairs))
    gains = [
        abs(row["baseline_diff"]) - abs(row["candidate_est"] - row["official"])
        for row in chronological
    ]
    n = len(gains)

    loo = []
    if n >= 2:
        total = sum(gains)
        loo = [(total - value) / (n - 1) for value in gains]

    early_gain = late_gain = None
    split = n // 2
    if split >= 2 and n - split >= 2:
        early_gain = _mean(gains[:split])
        late_gain = _mean(gains[split:])

    prefixes = [
        _mean(gains[:size])
        for size in range(_PREFIX_MIN_N, n + 1)
    ]
    return {
        "loo_mae_gain_min": round(min(loo), 4) if loo else None,
        "loo_mae_gain_max": round(max(loo), 4) if loo else None,
        "early_mae_gain": round(early_gain, 4) if early_gain is not None else None,
        "late_mae_gain": round(late_gain, 4) if late_gain is not None else None,
        "prefix_mae_gain_min_from_3": round(min(prefixes), 4) if prefixes else None,
    }


def compare_holding_candidate(
    baseline_errors,
    candidate_errors,
    *,
    recent_n=_DEFAULT_RECENT_N,
):
    """Compare baseline and holding candidate on their latest common NAV days.

    ``baseline_errors`` is an ``error_history`` list whose valid rows provide
    ``date``, ``official`` and signed ``diff``. ``candidate_errors`` is a
    ``model_shadow_errors['holding_top10']`` list whose valid rows provide
    ``date``, ``official`` and ``est``.

    Rules are intentionally conservative:

    * dates must be non-empty strings and align exactly;
    * only finite numeric values participate;
    * later valid rows overwrite earlier rows for the same date;
    * differing official values invalidate that common date and increment
      ``official_mismatch_n``;
    * the latest ``recent_n`` remaining common dates form the comparison set.

    ``mae_gain`` is ``baseline_mae - candidate_mae`` in percentage points, so
    positive is better. ``relative_gain`` is that gain divided by the unrounded
    baseline MAE (a ratio, not a percentage). Daily ties count as candidate wins,
    matching ``candidate_win_rates`` semantics; ``tie_n`` keeps them visible.

    The return shape is stable even when no valid pair exists. This function is
    diagnostic only: it performs no promotion or source-selection decision.
    """
    if isinstance(recent_n, bool) or not isinstance(recent_n, int) or recent_n <= 0:
        raise ValueError("recent_n must be a positive integer")

    baseline = _baseline_by_date(baseline_errors)
    candidate = _candidate_by_date(candidate_errors)
    common_dates = sorted(set(baseline) & set(candidate), reverse=True)

    official_mismatch_n = 0
    valid_pairs = []
    for date in common_dates:
        baseline_row = baseline[date]
        candidate_row = candidate[date]
        if baseline_row["official"] != candidate_row["official"]:
            official_mismatch_n += 1
            continue
        valid_pairs.append({
            "date": date,
            "baseline_diff": baseline_row["diff"],
            "candidate_est": candidate_row["est"],
            "official": baseline_row["official"],
            "quote_coverage_ratio": candidate_row["quote_coverage_ratio"],
            "candidate_diff_amp": candidate_row.get("diff_amp"),
        })

    pairs = valid_pairs[:recent_n]
    if not pairs:
        return _empty_result(official_mismatch_n=official_mismatch_n)

    baseline_diffs = [row["baseline_diff"] for row in pairs]
    baseline_samples = [
        {
            "est": row["official"] + row["baseline_diff"],
            "official": row["official"],
        }
        for row in pairs
    ]
    candidate_samples = [
        {
            "est": row["candidate_est"],
            "official": row["official"],
            "quote_coverage_ratio": row["quote_coverage_ratio"],
        }
        for row in pairs
    ]
    baseline_stats = model_shadow_stats(baseline_samples)
    candidate_stats = model_shadow_stats(candidate_samples)
    candidate_diffs = [row["candidate_est"] - row["official"] for row in pairs]

    n = len(pairs)
    baseline_mae_raw = sum(abs(value) for value in baseline_diffs) / n
    baseline_bias_raw = sum(baseline_diffs) / n
    candidate_mae_raw = sum(abs(value) for value in candidate_diffs) / n
    mae_gain_raw = baseline_mae_raw - candidate_mae_raw

    win_n = 0
    tie_n = 0
    paired_days = []
    for baseline_diff, candidate_diff in zip(baseline_diffs, candidate_diffs):
        baseline_abs = abs(baseline_diff)
        candidate_abs = abs(candidate_diff)
        is_tie = math.isclose(candidate_abs, baseline_abs, rel_tol=0.0, abs_tol=_TIE_ABS_TOL)
        if candidate_abs < baseline_abs or is_tie:
            win_n += 1
        if is_tie:
            tie_n += 1

    for row, baseline_diff, candidate_diff in zip(pairs, baseline_diffs, candidate_diffs):
        baseline_abs = abs(baseline_diff)
        candidate_abs = abs(candidate_diff)
        paired_days.append({
            "date": row["date"],
            "baseline_abs_error": round(baseline_abs, 6),
            "candidate_abs_error": round(candidate_abs, 6),
            "mae_gain": round(baseline_abs - candidate_abs, 6),
            "candidate_win": candidate_abs <= baseline_abs + _TIE_ABS_TOL,
        })

    robust = _robust_gain_metrics(pairs)
    candidate_directional = [
        row
        for row in pairs
        if abs(row["candidate_est"]) >= 0.05 and abs(row["official"]) >= 0.05
    ]
    candidate_hit_n = sum(
        row["candidate_est"] * row["official"] > 0
        for row in candidate_directional
    )
    coverages = [
        row["quote_coverage_ratio"]
        for row in pairs
        if row["quote_coverage_ratio"] is not None
    ]
    # v1.9.13 #3:滚动幅度校准后前向 MAE(样本自带 diff_amp,配对当日 forward 学出的
    # β 已含在内)。只汇总带该键的样本 —— 校准冷启动期(前 _AMP_BETA_MIN_SAMPLES 条)
    # 与老样本天然缺席,n 单独透出防「校准更好」被小样本假象误读。诊断口径,零决策。
    amp_diffs = [
        row["candidate_diff_amp"]
        for row in pairs
        if row["candidate_diff_amp"] is not None
    ]
    candidate_amp_mae = (
        round(sum(abs(value) for value in amp_diffs) / len(amp_diffs), 4)
        if amp_diffs else None
    )
    strict_win_n = win_n - tie_n
    strict_loss_n = n - win_n
    strict_compare_n = strict_win_n + strict_loss_n

    return {
        "n": n,
        "dates": [row["date"] for row in pairs],
        "paired_days": paired_days,
        "baseline_mae": round(baseline_mae_raw, 4),
        "baseline_bias": round(baseline_bias_raw, 4),
        "baseline_hit_rate": baseline_stats["hit_rate"],
        "baseline_direction_n": sum(
            1
            for row in baseline_samples
            if abs(row["est"]) >= 0.05 and abs(row["official"]) >= 0.05
        ),
        "baseline_corr": baseline_stats["corr"],
        "baseline_amp_ratio": baseline_stats["amp_ratio"],
        "candidate_mae": candidate_stats["mae"],
        "candidate_bias": candidate_stats["bias"],
        "candidate_hit_rate": candidate_stats["hit_rate"],
        "candidate_hit_rate_ci95": _wilson_ci95(candidate_hit_n, len(candidate_directional)),
        "candidate_direction_n": len(candidate_directional),
        "candidate_corr": candidate_stats["corr"],
        "candidate_amp_ratio": candidate_stats["amp_ratio"],
        "candidate_amp_mae": candidate_amp_mae,
        "candidate_amp_n": len(amp_diffs),
        "candidate_coverage_median": candidate_stats["coverage_median"],
        "candidate_coverage_min": round(min(coverages), 4) if coverages else None,
        "candidate_coverage_n": len(coverages),
        "win_rate": round(win_n / n, 4),
        "win_rate_ci95": _wilson_ci95(win_n, n),
        "strict_win_rate": (
            round(strict_win_n / strict_compare_n, 4)
            if strict_compare_n else None
        ),
        "strict_win_rate_ci95": _wilson_ci95(strict_win_n, strict_compare_n),
        "strict_win_n": strict_win_n,
        "strict_loss_n": strict_loss_n,
        "strict_compare_n": strict_compare_n,
        "win_n": win_n,
        "tie_n": tie_n,
        "loss_n": n - win_n,
        "mae_gain": round(mae_gain_raw, 4),
        "relative_gain": (
            round(mae_gain_raw / baseline_mae_raw, 4)
            if baseline_mae_raw > 0
            else None
        ),
        "candidate_corr_ci95": _fisher_corr_ci95(candidate_stats["corr"], n),
        **robust,
        "official_mismatch_n": official_mismatch_n,
    }
