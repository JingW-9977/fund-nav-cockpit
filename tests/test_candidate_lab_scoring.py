"""最小评价协议的参考实现:窗口统计、P90 取法、晋升闸、配对检验、整批控制、选谁。"""
import math
from pathlib import Path

import pytest
from scipy import stats

from core.candidate_lab import contract, scoring

ROOT = Path(__file__).resolve().parents[1]


def _series(count, value):
    return [value] * count


def test_protocol_names_an_existing_reference_implementation():
    protocol = contract.load_protocol()
    assert (ROOT / protocol["reference_implementation"]).is_file()
    for section in ("sample", "scoring_window", "statistics", "promotion", "batch_control", "cadence", "rollback",
                    "false_promotion_trial"):
        assert section in protocol
    assert protocol["batch_control"]["retry"]["max_attempts_per_60_trading_days"] == 3
    assert protocol["false_promotion_trial"]["equal_skill"]["replications"] == 200
    assert protocol["rollback"]["standard"].startswith("a roll-back is a promotion of the previous champion")


def test_p90_uses_nearest_rank_not_interpolation():
    values = [0.1] * 17 + [1.0, 1.6, 2.0]
    assert scoring.p90(values) == 1.0                                    # 线性插值会得到 1.06,结论相反
    assert scoring.p90([-3.0]) == 3.0 and scoring.p90([0.2, -0.5]) == 0.5
    assert scoring.p90(list(range(1, 11))) == 9
    with pytest.raises(ValueError):
        scoring.p90([])


def test_window_takes_the_most_recent_twenty_common_samples():
    cand, base = list(range(30)), list(range(100, 130))
    picked = scoring.window(cand, base)
    assert picked == ([float(v) for v in range(10, 30)], [float(v) for v in range(110, 130)])
    assert scoring.window(cand[:19], base[:19]) is None and scoring.metrics(cand[:19], base[:19]) is None
    with pytest.raises(ValueError):
        scoring.window(cand, base[:-1])


def test_metrics_and_gates_follow_the_frozen_numbers():
    cand = [0.10, -0.10] * 10
    base = [0.20, -0.14] * 10
    result = scoring.metrics(cand, base)
    assert result["n"] == 20
    assert result["candidate_mae"] == pytest.approx(0.10) and result["baseline_mae"] == pytest.approx(0.17)
    assert result["gain_pp"] == pytest.approx(0.07) and result["relative_gain"] == pytest.approx(0.07 / 0.17)
    assert result["candidate_bias"] == pytest.approx(0.0) and result["baseline_bias"] == pytest.approx(0.03)
    assert result["candidate_p90"] == pytest.approx(0.10) and result["baseline_p90"] == pytest.approx(0.20)
    assert result["early_gain_pp"] == pytest.approx(0.07) and result["late_gain_pp"] == pytest.approx(0.07)
    assert scoring.promotion_gates(result) == {"value": True, "bias": True, "p90": True, "stability": True,
                                               "passed": True}


@pytest.mark.parametrize("cand, base, failed", [
    ([0.19, -0.19] * 10, [0.20, -0.20] * 10, "value"),                    # 只好了 0.01 个百分点、5%
    ([0.10] * 20, [0.20, -0.20] * 10, "bias"),                           # 平均误差小了,但偏向一边
    ([0.01] * 17 + [0.9] * 3, [0.30] * 20, "p90"),                       # 少数几天错得更离谱
    ([0.30] * 10 + [0.01] * 10, [0.25] * 20, "stability"),               # 前半段其实更差
])
def test_each_gate_can_fail_on_its_own(cand, base, failed):
    gates = scoring.promotion_gates(scoring.metrics(cand, base))
    assert gates[failed] is False and gates["passed"] is False


def test_relative_gain_is_zero_when_the_baseline_has_no_error():
    result = scoring.metrics(_series(20, 0.0), _series(20, 0.0))
    assert result["relative_gain"] == 0.0 and scoring.promotion_gates(result)["value"] is False


def test_paired_p_value_matches_a_one_sided_t_test_and_handles_zero_variance():
    cand = [0.10, -0.12, 0.08, -0.15, 0.11] * 4
    base = [0.20, -0.14, 0.16, -0.13, 0.21] * 4
    gains = [abs(b) - abs(c) for c, b in zip(cand, base)]
    expected = stats.ttest_1samp(gains, 0.0, alternative="greater").pvalue
    assert scoring.paired_p_value(cand, base) == pytest.approx(expected)
    assert scoring.paired_p_value(_series(20, 0.1), _series(20, 0.2)) == 0.0     # 每天都好同样多
    assert scoring.paired_p_value(_series(20, 0.2), _series(20, 0.2)) == 1.0     # 完全一样
    assert scoring.paired_p_value(_series(20, 0.3), _series(20, 0.2)) == 1.0
    assert scoring.paired_p_value(base, cand) > 0.5
    with pytest.raises(ValueError):
        scoring.paired_p_value(cand[:10], base[:10])


def test_retry_multiplies_the_p_value_by_the_attempt_number():
    assert scoring.adjusted_p_value(0.02, 1) == 0.02
    assert scoring.adjusted_p_value(0.02, 3) == pytest.approx(0.06)
    assert scoring.adjusted_p_value(0.6, 2) == 1.0
    with pytest.raises(ValueError):
        scoring.adjusted_p_value(0.02, 0)


def test_benjamini_hochberg_follows_the_step_up_procedure():
    assert scoring.benjamini_hochberg([0.001, 0.04, 0.03, 0.5]) == [True, True, True, False]
    assert scoring.benjamini_hochberg([0.06, 0.07]) == [True, True]        # 最大的那个过线,前面的一并通过
    assert scoring.benjamini_hochberg([0.06, 0.2]) == [False, False]
    assert scoring.benjamini_hochberg([0.03, 0.03, 0.9]) == [True, True, False]
    assert scoring.benjamini_hochberg([]) == []
    many = [0.004] + [0.5] * 39                                            # 40 个里只有 1 个:门槛是 0.0025
    assert scoring.benjamini_hochberg(many) == [False] * 40


def test_winner_is_the_largest_gain_then_lower_error_then_candidate_order():
    def stat(gain, mae):
        return {"gain_pp": gain, "candidate_mae": mae}

    assert scoring.pick_winner({}) is None
    assert scoring.pick_winner({"lab_combo_ext": stat(0.05, 0.2), "lab_track_beta": stat(0.08, 0.3)}) == "lab_track_beta"
    assert scoring.pick_winner({"lab_combo_ext": stat(0.05, 0.2), "lab_combo_core": stat(0.05, 0.25)}) == "lab_combo_ext"
    assert scoring.pick_winner({"lab_combo_ext": stat(0.05, 0.2), "lab_combo_core": stat(0.05, 0.2)}) == "lab_combo_core"
    assert math.isclose(contract.load_protocol()["batch_control"]["q"], 0.10)
