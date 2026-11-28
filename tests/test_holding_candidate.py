"""Pure same-day research comparison for the holding_top10 candidate."""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from core.valuation import ensemble, evaluation, holding_basket
from core.valuation.holding_candidate import (
    compare_holding_candidate,
    has_raw_mae_gain,
    holding_amp_canary_decision,
    selection_error_tables,
)
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS


def _baseline(*rows):
    return [{"date": date, "official": official, "diff": diff}
            for date, official, diff in rows]


def _candidate(*rows):
    return [{"date": date, "official": official, "est": est}
            for date, official, est in rows]


def _amp_canary_evidence(*, n=25, fingerprint="basket-v1"):
    fit, holding = [], []
    start = date(2026, 1, 1)
    for index in range(n):
        day = start + timedelta(days=index)
        date_str = day.isoformat()
        sign = 1.0 if index % 2 == 0 else -1.0
        official = sign * 2.0
        est = official * 0.35
        fit.append({
            "date": date_str,
            "est": official + sign * 2.9,
            "official": official,
            "diff": sign * 2.9,
            "formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"],
        })
        holding.append({
            "date": date_str,
            "basket_nav_date": day.strftime("%Y%m%d"),
            "est": est,
            "official": official,
            "diff": est - official,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
            "fresh_quote_coverage_ratio": 0.8,
            "basket_fingerprint": fingerprint,
        })
    return fit, holding


EMPTY_RESULT = {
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
    # v1.9.13 #3:滚动幅度校准后前向 MAE(样本 diff_amp 汇总,诊断口径)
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
    "official_mismatch_n": 0,
}


def test_empty_and_non_list_inputs_return_stable_shape():
    for baseline, candidate in ((None, None), ([], []), ({}, "bad"), (123, object())):
        assert compare_holding_candidate(baseline, candidate) == EMPTY_RESULT


def test_latest_common_dates_and_metrics_use_same_window():
    baseline = _baseline(
        ("2026-07-01", 9.0, 99.0),       # 旧共同日，recent_n=3 排除
        ("2026-07-02", 1.0, 1.0),
        ("2026-07-03", -2.0, -2.0),
        ("2026-07-04", 3.0, 2.0),
        ("2026-07-05", 1.0, 50.0),       # baseline-only，不参与
    )
    candidate = _candidate(
        ("2026-07-01", 9.0, -99.0),
        ("2026-07-02", 1.0, 0.5),
        ("2026-07-03", -2.0, -1.0),
        ("2026-07-04", 3.0, 1.5),
        ("2026-07-06", 1.0, 1.0),        # candidate-only，不参与
    )

    out = compare_holding_candidate(baseline, candidate, recent_n=3)

    assert out["dates"] == ["2026-07-04", "2026-07-03", "2026-07-02"]
    assert out["n"] == 3
    assert out["baseline_mae"] == pytest.approx(1.6667, abs=1e-4)
    assert out["baseline_bias"] == pytest.approx(0.3333, abs=1e-4)
    assert out["baseline_hit_rate"] == 1.0
    assert out["baseline_direction_n"] == 3
    assert out["baseline_corr"] is not None
    assert out["baseline_amp_ratio"] is not None
    assert out["candidate_mae"] == 1.0
    assert out["candidate_bias"] == pytest.approx(-0.3333, abs=1e-4)
    assert out["candidate_hit_rate"] == 1.0
    assert out["candidate_direction_n"] == 3
    assert out["candidate_corr"] == pytest.approx(1.0, abs=1e-6)
    assert out["candidate_amp_ratio"] == 0.5
    assert out["candidate_coverage_median"] is None
    assert out["win_rate"] == 1.0 and out["win_n"] == 3
    assert out["strict_win_rate"] == 1.0 and out["strict_compare_n"] == 3
    assert out["mae_gain"] == pytest.approx(0.6667, abs=1e-4)
    assert out["relative_gain"] == 0.4


def test_later_valid_duplicate_overwrites_same_date_on_both_sides():
    baseline = _baseline(
        ("2026-07-01", 1.0, 9.0),
        ("2026-07-01", 1.0, 0.4),
    )
    candidate = _candidate(
        ("2026-07-01", 1.0, 9.0),
        ("2026-07-01", 1.0, 1.2),
    )

    out = compare_holding_candidate(baseline, candidate)

    assert out["n"] == 1
    assert out["baseline_mae"] == 0.4
    assert out["candidate_mae"] == 0.2
    assert out["win_rate"] == 1.0


def test_bad_nan_and_missing_date_rows_are_skipped_without_erasing_valid_duplicate():
    baseline = [
        {"date": "", "official": 1.0, "diff": 0.1},
        {"date": 20260701, "official": 1.0, "diff": 0.1},
        {"date": "2026-07-01", "official": 1.0, "diff": 0.4},
        {"date": "2026-07-01", "official": 1.0, "diff": float("nan")},
        {"date": "2026-07-02", "official": float("inf"), "diff": 0.1},
        {"date": "2026-07-03", "official": 1.0},
    ]
    candidate = [
        None,
        {"date": "   ", "official": 1.0, "est": 1.1},
        {"date": "2026-07-01", "official": 1.0, "est": 1.2},
        {"date": "2026-07-01", "official": 1.0, "est": "bad"},
        {"date": "2026-07-02", "official": 1.0, "est": float("inf")},
    ]

    out = compare_holding_candidate(baseline, candidate)

    assert out["n"] == 1
    assert out["dates"] == ["2026-07-01"]
    assert out["baseline_mae"] == 0.4
    assert out["candidate_mae"] == 0.2


def test_official_mismatch_is_skipped_and_diagnosed():
    baseline = _baseline(
        ("2026-07-01", 1.0, 0.4),
        ("2026-07-02", 2.0, 0.3),
    )
    candidate = _candidate(
        ("2026-07-01", 1.1, 1.2),       # 同日官净冲突，整日跳过
        ("2026-07-02", 2.0, 2.1),
    )

    out = compare_holding_candidate(baseline, candidate)

    assert out["n"] == 1
    assert out["dates"] == ["2026-07-02"]
    assert out["official_mismatch_n"] == 1
    assert out["baseline_mae"] == 0.3
    assert out["candidate_mae"] == 0.1


def test_only_official_mismatches_returns_empty_shape_with_diagnostic():
    out = compare_holding_candidate(
        _baseline(("2026-07-01", 1.0, 0.2)),
        _candidate(("2026-07-01", 1.1, 1.0)),
    )

    expected = {**EMPTY_RESULT, "official_mismatch_n": 1}
    assert out == expected


def test_tie_counts_as_win_but_remains_visible():
    out = compare_holding_candidate(
        _baseline(
            ("2026-07-01", 1.0, 0.2),
            ("2026-07-02", 1.0, 0.1),
        ),
        _candidate(
            ("2026-07-01", 1.0, 0.8),   # |candidate diff|=0.2，平局
            ("2026-07-02", 1.0, 1.3),   # candidate 输
        ),
    )

    assert out["win_rate"] == 0.5
    assert out["win_n"] == 1
    assert out["tie_n"] == 1
    assert out["loss_n"] == 1
    assert out["strict_win_n"] == 0
    assert out["strict_loss_n"] == 1
    assert out["strict_compare_n"] == 1
    assert out["strict_win_rate"] == 0.0


def test_near_zero_direction_and_degenerate_corr_follow_quality_semantics():
    out = compare_holding_candidate(
        _baseline(
            ("2026-07-01", 1.0, 0.4),
            ("2026-07-02", -1.0, -0.4),
            ("2026-07-03", 1.0, 0.4),
        ),
        _candidate(
            ("2026-07-01", 1.0, 0.01),  # candidate 近零，不进方向分母
            ("2026-07-02", -1.0, 0.01),
            ("2026-07-03", 1.0, 0.01),
        ),
    )

    assert out["candidate_direction_n"] == 0
    assert out["candidate_hit_rate"] is None
    assert out["candidate_corr"] is None       # candidate 恒定，方差退化


def test_candidate_coverage_median_uses_aligned_window_only():
    baseline = _baseline(
        ("2026-07-01", 1.0, 0.4),
        ("2026-07-02", 1.0, 0.3),
        ("2026-07-03", 1.0, 0.2),
    )
    candidate = [
        {"date": "2026-07-01", "official": 1.0, "est": 1.1, "quote_coverage_ratio": 0.6},
        {"date": "2026-07-02", "official": 1.0, "est": 1.1, "quote_coverage_ratio": 0.7},
        {"date": "2026-07-03", "official": 1.0, "est": 1.1, "quote_coverage_ratio": 0.8},
        {"date": "2026-07-04", "official": 1.0, "est": 1.1, "quote_coverage_ratio": 0.1},
    ]

    out = compare_holding_candidate(baseline, candidate)

    assert out["candidate_coverage_median"] == 0.7
    assert out["candidate_coverage_min"] == 0.6
    assert out["candidate_coverage_n"] == 3


def test_small_sample_intervals_and_loo_expose_uncertainty():
    baseline = []
    candidate = []
    for index in range(7):
        date = f"2026-07-{index + 1:02d}"
        official = float(index + 1)
        baseline.append({"date": date, "official": official, "diff": 1.0})
        candidate_diff = 0.5 if index < 6 else 2.0
        candidate.append({"date": date, "official": official, "est": official + candidate_diff})

    out = compare_holding_candidate(baseline, candidate)

    assert out["strict_win_n"] == 6
    assert out["strict_loss_n"] == 1
    assert out["strict_win_rate_ci95"] == [0.4869, 0.9743]
    assert out["candidate_hit_rate_ci95"] == [0.6457, 1.0]
    assert out["loo_mae_gain_min"] == 0.25
    assert out["loo_mae_gain_max"] == 0.5
    assert out["prefix_mae_gain_min_from_3"] == pytest.approx(0.2857, abs=1e-4)
    assert out["candidate_corr_ci95"] is not None


def test_time_split_and_prefix_are_chronological():
    baseline = []
    candidate = []
    for index, gain in enumerate((1, 2, 3, 4, 5, 6), start=1):
        date = f"2026-07-{index:02d}"
        baseline.append({"date": date, "official": 20.0, "diff": 10.0})
        candidate.append({"date": date, "official": 20.0, "est": 30.0 - gain})

    out = compare_holding_candidate(baseline, candidate)

    assert out["early_mae_gain"] == 2.0
    assert out["late_mae_gain"] == 5.0
    assert out["prefix_mae_gain_min_from_3"] == 2.0
    assert out["paired_days"][0]["date"] == "2026-07-06"


def test_zero_baseline_mae_has_no_relative_gain():
    out = compare_holding_candidate(
        _baseline(("2026-07-01", 1.0, 0.0)),
        _candidate(("2026-07-01", 1.0, 1.1)),
    )

    assert out["mae_gain"] == -0.1
    assert out["relative_gain"] is None


@pytest.mark.parametrize("recent_n", [0, -1, 1.5, True, "10"])
def test_recent_n_must_be_positive_integer(recent_n):
    with pytest.raises(ValueError, match="positive integer"):
        compare_holding_candidate([], [], recent_n=recent_n)


def test_inputs_are_not_mutated():
    baseline = _baseline(("2026-07-01", 1.0, 0.2))
    candidate = _candidate(("2026-07-01", 1.0, 1.1))
    before = deepcopy((baseline, candidate))

    compare_holding_candidate(baseline, candidate)

    assert (baseline, candidate) == before


def test_selection_tables_require_current_version_coverage_date_and_official():
    incumbent = [
        {"date": "2026-07-01", "official": 1.0, "diff": 1.0},
        {"date": "2026-07-02", "official": 2.0, "diff": 1.0},
        {"date": "2026-07-03", "official": 3.0, "diff": 1.0},
        {"date": "2026-07-04", "official": 4.0, "diff": 1.0},
        {"date": "2026-07-05", "official": 5.0, "diff": 1.0},
        {"date": "2026-07-06", "official": 6.0, "diff": 1.0},
        {"date": "2026-07-07", "official": 7.0, "diff": 1.0},
    ]
    holding = []
    for index, base in enumerate(incumbent, start=1):
        holding.append({
            "date": base["date"],
            "basket_nav_date": base["date"].replace("-", ""),
            "official": base["official"],
            "diff": 0.1,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
            "basket_fingerprint": "current",
        })
    holding[1]["formula_version"] = "old"
    holding[2]["quote_coverage_ratio"] = 0.59
    holding[3]["basket_nav_date"] = "20260703"
    holding[4]["official"] = 99.0
    holding[5]["basket_fingerprint"] = "other"
    holding[6]["fresh_quote_coverage_ratio"] = 0.59

    tables = selection_error_tables(
        "fit", incumbent, holding, basket_fingerprint="current",
    )

    assert [row["date"] for row in tables["fit"]] == ["2026-07-01"]
    assert [row["date"] for row in tables[holding_basket.MODEL_NAME]] == ["2026-07-01"]


def test_selection_tables_grandfather_missing_fingerprint_and_gain_uses_common_window():
    incumbent = [
        {"date": f"2026-07-{day:02d}", "official": 0.0, "diff": 1.0}
        for day in range(1, 7)
    ]
    holding = [
        {
            "date": row["date"],
            "basket_nav_date": row["date"].replace("-", ""),
            "official": 0.0,
            "diff": 0.2,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
        }
        for row in incumbent
    ]
    tables = selection_error_tables(
        "fit", incumbent, holding, basket_fingerprint="new-fingerprint",
    )

    assert len(tables[holding_basket.MODEL_NAME]) == 6
    assert has_raw_mae_gain(tables, "fit", min_samples=6, min_gain_pp=0.1) is True
    assert has_raw_mae_gain(tables, "fit", min_samples=7, min_gain_pp=0.1) is False

    for row, diff in zip(tables["fit"], [0.04] * 5 + [0.46]):
        row["diff"] = diff  # MAE 0.11
    for row in tables[holding_basket.MODEL_NAME]:
        row["diff"] = 0.01  # MAE 0.01，数学 gain 恰 0.1
    assert has_raw_mae_gain(tables, "fit", min_samples=6, min_gain_pp=0.1) is True


def test_selection_tables_reject_common_window_over_seven_days_behind_incumbent():
    incumbent = [
        {"date": f"2026-07-{day:02d}", "official": 0.0, "diff": 1.0}
        for day in range(1, 16)
    ]
    holding = [
        {
            "date": row["date"],
            "basket_nav_date": row["date"].replace("-", ""),
            "official": 0.0,
            "diff": 0.1,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
        }
        for row in incumbent[:7]
    ]

    tables = selection_error_tables("fit", incumbent, holding)

    assert tables == {"fit": [], holding_basket.MODEL_NAME: []}
    assert has_raw_mae_gain(tables, "fit", min_samples=7, min_gain_pp=0.1) is False


def test_selection_tables_reject_invalid_calendar_date_without_raising():
    incumbent = [{"date": "2026-02-30", "official": 0.0, "diff": 1.0}]
    holding = [{
        "date": "2026-02-30", "basket_nav_date": "20260230", "official": 0.0,
        "diff": 0.1, "formula_version": holding_basket.FORMULA_VERSION,
        "quote_coverage_ratio": 0.8,
    }]

    assert selection_error_tables("fit", incumbent, holding) == {
        "fit": [], holding_basket.MODEL_NAME: [],
    }


def test_selection_tables_reject_invalid_calendar_date_inside_valid_window():
    incumbent = [
        {"date": "2026-02-30", "official": 0.0, "diff": 1.0},
        {"date": "2026-03-01", "official": 0.0, "diff": 1.0},
    ]
    holding = [
        {
            "date": row["date"], "basket_nav_date": row["date"].replace("-", ""),
            "official": 0.0, "diff": 0.1,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
        }
        for row in incumbent
    ]

    tables = selection_error_tables("fit", incumbent, holding)

    assert [row["date"] for row in tables["fit"]] == ["2026-03-01"]
    assert [row["date"] for row in tables[holding_basket.MODEL_NAME]] == ["2026-03-01"]


def test_amp_canary_passes_strict_20_day_forward_window_without_raw_promotion():
    fit, holding = _amp_canary_evidence()
    before = deepcopy((fit, holding))

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )

    assert out["eligible"] is True
    assert out["reason"] == "eligible"
    assert out["sample_n"] == 20
    assert out["beta"] == pytest.approx(1 / 0.35, abs=1e-6)
    assert out["fit_raw_mae"] == 2.9
    assert out["fit_mae"] == 2.9658
    assert out["value_baseline_kind"] == "fit_raw"
    assert out["value_baseline_mae"] == 2.9
    assert out["amp_mae"] == pytest.approx(0.0, abs=1e-4)
    assert out["strict_win_n"] == 20
    assert out["strict_win_rate_ci95"][0] > 0.5
    assert out["bias_exception_used"] is False
    assert (fit, holding) == before


def test_amp_canary_compares_against_forward_corrected_fit(monkeypatch):
    fit, holding = _amp_canary_evidence()
    for row in fit:
        row["diff"] = 1.0
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], 0.3 if index % 2 == 0 else -0.3)
            for index, row in enumerate(rows[5:])
        ],
    )

    out = holding_amp_canary_decision(
        fit,
        holding,
        basket_fingerprint="basket-v1",
        allow_bias_exception=True,
    )

    assert out["fit_raw_mae"] == 1.0
    assert out["fit_mae"] == 0.2
    assert out["value_baseline_kind"] == "fit_corrected"
    assert out["value_baseline_mae"] == 0.2
    assert out["amp_mae"] == 0.3
    assert out["eligible"] is False
    assert out["reason"] == "insufficient_historical_gain"


def test_amp_canary_value_gate_cannot_profit_from_correction_noise(monkeypatch):
    fit, holding = _amp_canary_evidence()
    fit_diffs = [1.0 if index % 2 == 0 else -1.0 for index in range(20)]
    for row, diff in zip(fit[-20:], fit_diffs):
        row["diff"] = diff
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], 1.04 if index % 2 == 0 else -1.04)
            for index, row in enumerate(seq[-20:])
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], 1.01 if index % 2 == 0 else -1.01)
            for index, row in enumerate(rows[5:])
        ],
    )

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )

    assert out["fit_raw_mae"] == 1.0
    assert out["fit_mae"] == 1.04
    assert out["value_baseline_kind"] == "fit_raw"
    assert out["value_baseline_mae"] == 1.0
    assert out["amp_mae"] == 1.01
    assert out["gain_pp"] == -0.01
    assert out["eligible"] is False
    assert out["reason"] == "insufficient_historical_gain"


def test_amp_canary_tail_gate_must_clear_raw_fit_when_raw_is_stricter(monkeypatch):
    fit, holding = _amp_canary_evidence()
    signs = [1.0 if index % 2 == 0 else -1.0 for index in range(20)]
    fit_raw_diffs = [sign * (3.0 if index >= 18 else 1.0) for index, sign in enumerate(signs)]
    fit_corrected_diffs = [
        sign * (3.4 if index >= 18 else 1.4) for index, sign in enumerate(signs)
    ]
    amp_diffs = [sign * (3.2 if index >= 18 else 0.5) for index, sign in enumerate(signs)]
    for row, diff in zip(fit[-20:], fit_raw_diffs):
        row["diff"] = diff
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], diff) for row, diff in zip(seq[-20:], fit_corrected_diffs)
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], diff) for row, diff in zip(rows[5:], amp_diffs)
        ],
    )

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1", allow_bias_exception=True,
    )

    assert out["value_baseline_kind"] == "fit_raw"
    assert out["fit_raw_max"] == 3.0
    assert out["fit_max"] == 3.4
    assert out["max_baseline_kind"] == "fit_raw"
    assert out["value_baseline_max"] == 3.0
    assert out["amp_max"] == 3.2
    assert out["strict_win_n"] == 18
    assert out["eligible"] is False
    assert out["reason"] == "max_guard_failed"


def test_amp_canary_tail_gate_must_also_clear_corrected_fit(monkeypatch):
    fit, holding = _amp_canary_evidence()
    signs = [1.0 if index % 2 == 0 else -1.0 for index in range(20)]
    fit_raw_diffs = [sign * (4.4 if index >= 18 else 1.0) for index, sign in enumerate(signs)]
    fit_corrected_diffs = [
        sign * (3.6 if index >= 18 else 1.4) for index, sign in enumerate(signs)
    ]
    amp_diffs = [sign * (3.9 if index >= 18 else 0.5) for index, sign in enumerate(signs)]
    for row, diff in zip(fit[-20:], fit_raw_diffs):
        row["diff"] = diff
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], diff) for row, diff in zip(seq[-20:], fit_corrected_diffs)
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], diff) for row, diff in zip(rows[5:], amp_diffs)
        ],
    )

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1", allow_bias_exception=True,
    )

    assert out["value_baseline_kind"] == "fit_raw"
    assert out["fit_raw_max"] == 4.4
    assert out["fit_max"] == 3.6
    assert out["max_baseline_kind"] == "fit_corrected"
    assert out["value_baseline_max"] == 3.6
    assert out["amp_max"] == 3.9
    assert out["eligible"] is False
    assert out["reason"] == "max_guard_failed"


def test_amp_canary_relative_bias_must_clear_raw_and_corrected_fit(monkeypatch):
    fit, holding = _amp_canary_evidence()
    fit_raw_diffs = [1.0 if index % 2 == 0 else -1.0 for index in range(20)]
    fit_corrected_diffs = [1.2 if index % 2 == 0 else -0.8 for index in range(20)]
    amp_diffs = [0.8 if index % 2 == 0 else -0.6 for index in range(20)]
    for row, diff in zip(fit[-20:], fit_raw_diffs):
        row["diff"] = diff
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], diff) for row, diff in zip(seq[-20:], fit_corrected_diffs)
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], diff) for row, diff in zip(rows[5:], amp_diffs)
        ],
    )

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1", allow_bias_exception=True,
    )

    assert out["fit_raw_bias"] == 0.0
    assert out["fit_bias"] == 0.2
    assert out["bias_baseline_kind"] == "fit_raw"
    assert out["relative_bias_limit"] == 0.0
    assert out["amp_bias"] == 0.1
    assert out["eligible"] is False
    assert out["reason"] == "relative_bias_guard_failed"


def test_amp_canary_wilson_gate_must_clear_raw_and_corrected_fit(monkeypatch):
    fit, holding = _amp_canary_evidence()
    signs = [1.0 if index % 2 == 0 else -1.0 for index in range(20)]
    fit_raw_diffs = [sign * 1.2 for sign in signs]
    fit_corrected_abs = [0.8] * 6 + [1.4] * 14
    fit_corrected_diffs = [
        sign * value for sign, value in zip(signs, fit_corrected_abs)
    ]
    amp_diffs = [sign * 0.9 for sign in signs]
    for row, diff in zip(fit[-20:], fit_raw_diffs):
        row["diff"] = diff
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], diff) for row, diff in zip(seq[-20:], fit_corrected_diffs)
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], diff) for row, diff in zip(rows[5:], amp_diffs)
        ],
    )

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )

    assert out["value_baseline_kind"] == "fit_raw"
    assert out["fit_raw_strict_win_rate_ci95"][0] > 0.5
    assert out["fit_strict_win_rate_ci95"][0] < 0.5
    assert out["strict_baseline_kind"] == "fit_corrected"
    assert out["strict_win_n"] == 14
    assert out["strict_loss_n"] == 6
    assert out["eligible"] is False
    assert out["reason"] == "strict_win_rate_guard_failed"


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (
            lambda fit, holding: fit[0].__setitem__("formula_version", "old"),
            "fit_formula_mismatch",
        ),
        (
            lambda fit, holding: holding[0].__setitem__("formula_version", "old"),
            "holding_formula_mismatch",
        ),
        (
            lambda fit, holding: holding[0].__setitem__("basket_fingerprint", "old"),
            "basket_fingerprint_mismatch",
        ),
    ],
)
def test_amp_canary_rejects_formula_or_basket_axis_mismatch(mutate, reason):
    fit, holding = _amp_canary_evidence()
    mutate(fit, holding)

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )

    assert out["eligible"] is False
    assert out["reason"] == reason


@pytest.mark.parametrize("field", ["fresh_quote_coverage_ratio", "basket_nav_date"])
def test_amp_canary_bad_capture_row_reduces_forward_window_and_fails_closed(field):
    fit, holding = _amp_canary_evidence()
    holding[-1][field] = 0.59 if field == "fresh_quote_coverage_ratio" else "20260124"

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )

    assert out["eligible"] is False
    assert out["reason"] == "insufficient_forward_samples"
    assert out["sample_n"] == 19


def test_amp_canary_rejects_official_mismatch_and_stale_common_window():
    fit, holding = _amp_canary_evidence()
    holding[-1]["official"] = 99.0
    insufficient = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )
    assert insufficient["reason"] == "insufficient_forward_samples"
    assert insufficient["sample_n"] == 19

    fit, holding = _amp_canary_evidence()
    fit.append({
        "date": "2026-02-02",
        "official": 0.0,
        "diff": 1.0,
        "formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"],
    })
    stale = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )
    assert stale["eligible"] is False
    assert stale["reason"] == "stale_common_window"


def test_amp_canary_absolute_bias_needs_separate_explicit_exception(monkeypatch):
    fit, holding = _amp_canary_evidence()
    for row in fit:
        row["diff"] = 1.0
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [(row["date"], -0.1) for row in rows[5:]],
    )

    blocked = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )
    allowed = holding_amp_canary_decision(
        fit,
        holding,
        basket_fingerprint="basket-v1",
        allow_bias_exception=True,
    )

    assert blocked["eligible"] is False
    assert blocked["reason"] == "absolute_bias_guard_failed"
    assert blocked["amp_bias"] == -0.1
    assert allowed["eligible"] is True
    assert allowed["bias_exception_used"] is True


def test_amp_canary_wilson_lower_bound_blocks_weak_daily_win_evidence(monkeypatch):
    fit, holding = _amp_canary_evidence()
    scored_fit_abs = [0.8] * 6 + [1.2] * 14
    for index, row in enumerate(fit[-20:]):
        row["diff"] = scored_fit_abs[index] * (1 if index % 2 == 0 else -1)
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], diff)
            for row, diff in zip(seq[-20:], [
                value * (1 if index % 2 == 0 else -1)
                for index, value in enumerate(scored_fit_abs)
            ])
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], 0.9 * (1 if index % 2 == 0 else -1))
            for index, row in enumerate(rows[5:])
        ],
    )

    out = holding_amp_canary_decision(
        fit, holding, basket_fingerprint="basket-v1",
    )

    assert out["strict_win_n"] == 14
    assert out["strict_loss_n"] == 6
    assert out["strict_win_rate_ci95"][0] < 0.5
    assert out["eligible"] is False
    assert out["reason"] == "strict_win_rate_guard_failed"


@pytest.mark.parametrize(
    ("fit_diffs", "amp_diffs", "reason"),
    [
        (
            [1 if index % 2 == 0 else -1 for index in range(20)],
            [0.1] * 20,
            "relative_bias_guard_failed",
        ),
        (
            [1 if index % 2 == 0 else -1 for index in range(20)],
            [0.0] * 16 + [1.06, -1.06, 1.06, -1.06],
            "p90_guard_failed",
        ),
        (
            [10.0, -10.0] + [1 if index % 2 == 0 else -1 for index in range(18)],
            [11.0, -11.0] + [0.0] * 18,
            "max_guard_failed",
        ),
        (
            [1 if index % 2 == 0 else -1 for index in range(10)]
            + [1.1]
            + [-1 if index % 2 == 0 else 1 for index in range(9)],
            [1.04 if index % 2 == 0 else -1.04 for index in range(10)]
            + [0.0] * 10,
            "window_stability_failed",
        ),
    ],
)
def test_amp_canary_individual_distribution_guards(
    monkeypatch, fit_diffs, amp_diffs, reason,
):
    fit, holding = _amp_canary_evidence()
    for row, diff in zip(fit[-20:], fit_diffs):
        row["diff"] = diff
    monkeypatch.setattr(
        ensemble,
        "rolling_corrected_dated_diffs",
        lambda seq, prior_n=None: tuple(
            (row[0], diff) for row, diff in zip(seq[-20:], fit_diffs)
        ),
    )
    monkeypatch.setattr(
        evaluation,
        "amplitude_calibrated_dated_diffs",
        lambda rows: [
            (row["date"], diff)
            for row, diff in zip(rows[5:], amp_diffs)
        ],
    )

    out = holding_amp_canary_decision(
        fit,
        holding,
        basket_fingerprint="basket-v1",
        allow_bias_exception=True,
    )

    assert out["eligible"] is False
    assert out["reason"] == reason


@pytest.mark.parametrize("recent_n,min_samples", [(0, 20), (20, 0), (10, 20), (True, 1)])
def test_amp_canary_window_arguments_are_validated(recent_n, min_samples):
    with pytest.raises(ValueError, match="positive integers"):
        holding_amp_canary_decision(
            [], [], basket_fingerprint="basket-v1",
            recent_n=recent_n, min_samples=min_samples,
        )
