"""scripts/stat_inference.py：纯标准库统计推断与 scipy 网格对照、退化输入一律不出值。"""
import math
import random

import pytest

from scripts import stat_inference as si

scipy_stats = pytest.importorskip("scipy.stats")
scipy_special = pytest.importorskip("scipy.special")


def _ar1(n, phi, seed):
    rng = random.Random(seed)
    out, prev = [], 0.0
    for _ in range(n):
        prev = phi * prev + rng.gauss(0.0, 1.0)
        out.append(prev)
    return out


@pytest.mark.parametrize("df", [1, 2, 3, 5, 6, 9, 19, 39, 100, 1000])
def test_t_sf_matches_scipy_grid(df):
    for t in (-8.0, -3.1, -1.0, -0.2, 0.0, 0.05, 0.7, 1.645, 2.0, 3.5, 7.9):
        assert si.t_sf(t, df) == pytest.approx(float(scipy_stats.t.sf(t, df)), abs=1e-10)


def test_betai_matches_scipy_grid():
    for a in (0.5, 1.0, 2.5, 9.5, 40.0):
        for b in (0.5, 1.0, 3.0):
            for x in (0.0, 1e-6, 0.1, 0.37, 0.5, 0.9, 0.999999, 1.0):
                assert si.betai(a, b, x) == pytest.approx(float(scipy_special.betainc(a, b, x)), abs=1e-10)


@pytest.mark.parametrize("n,seed", [(4, 1), (6, 2), (7, 3), (10, 4), (20, 5), (40, 6)])
def test_paired_t_matches_scipy_one_sided_ttest(n, seed):
    rng = random.Random(seed)
    delta = [rng.gauss(0.1, 0.5) for _ in range(n)]
    ours = si.paired_t_one_sided(delta)
    ref = scipy_stats.ttest_1samp(delta, 0.0, alternative="greater")
    assert ours["n"] == n and ours["df"] == n - 1
    assert ours["t"] == pytest.approx(float(ref.statistic), abs=1e-10)
    assert ours["p"] == pytest.approx(float(ref.pvalue), abs=1e-10)


@pytest.mark.parametrize("n", [6, 8, 10, 20, 40])
def test_dm_hln_horizon_one_is_identical_to_paired_t(n):
    rng = random.Random(100 + n)
    delta = [rng.gauss(0.05, 0.3) for _ in range(n)]
    dm = si.dm_hln_one_sided(delta, horizon=1)
    paired = si.paired_t_one_sided(delta)
    assert dm["dm_hln"] == pytest.approx(paired["t"], abs=1e-12)
    assert dm["p"] == pytest.approx(paired["p"], abs=1e-12)
    # 未修正的 DM 用总体方差，比 t 大 sqrt(n/(n−1)) 倍 —— HLN 因子正是把它拉回 t。
    assert dm["dm"] == pytest.approx(paired["t"] * math.sqrt(n / (n - 1)), rel=1e-12)


def test_lag1_autocorr_hand_value_and_direction():
    assert si.lag1_autocorr([1.0, 2.0, 3.0, 4.0]) == pytest.approx(0.25)
    assert si.lag1_autocorr(_ar1(400, 0.8, 7)) > 0.6
    assert si.lag1_autocorr([1.0, -1.0] * 20) < -0.9


def test_hac_t_matches_manual_newey_west():
    data = _ar1(60, 0.4, 11)
    data = [v + 0.3 for v in data]
    lag = 3
    n = len(data)
    mean = sum(data) / n

    def gamma(k):
        return sum((data[i] - mean) * (data[i - k] - mean) for i in range(k, n)) / n

    lrv = gamma(0) + 2 * sum((1 - k / (lag + 1)) * gamma(k) for k in range(1, lag + 1))
    result = si.hac_t_one_sided(data, lag=lag)
    assert result["lag"] == lag and result["df"] == n - 1
    assert result["t"] == pytest.approx(mean / math.sqrt(lrv / n), rel=1e-12)
    assert result["p"] == pytest.approx(float(scipy_stats.t.sf(result["t"], n - 1)), abs=1e-10)
    assert si.default_hac_lag(20) == 2 and si.default_hac_lag(40) == 3 and si.default_hac_lag(3) == 1


def test_circular_block_bootstrap_is_deterministic_isolated_and_covers_mean():
    data = _ar1(30, 0.3, 5)
    state = random.getstate()
    first = si.circular_block_bootstrap_ci(data, 3, resamples=500, seed=20261019)
    assert random.getstate() == state, "不得触碰全局随机流"
    assert first == si.circular_block_bootstrap_ci(data, 3, resamples=500, seed=20261019)
    assert first != si.circular_block_bootstrap_ci(data, 3, resamples=500, seed=20261020)
    mean = sum(data) / len(data)
    assert first[0] <= mean <= first[1]
    # L>n 退化为整段循环平移：每次重抽都是原序列的一个旋转，均值恒等于原均值。
    rotated = si.circular_block_bootstrap_ci(data, 99, resamples=50, seed=1)
    assert rotated == [pytest.approx(mean), pytest.approx(mean)]


def test_percentile_convention_matches_archive_iid_indices():
    values = list(range(2000))
    assert si._percentile_bounds(values, 0.95) == [49, 1949]


def test_holm_and_bonferroni_hand_values():
    assert si.holm_adjust([0.04]) == [0.04]
    assert si.holm_adjust({"a": 0.01, "b": 0.04}) == {"a": pytest.approx(0.02), "b": pytest.approx(0.04)}
    assert si.holm_adjust([0.01, 0.02, 0.03]) == [pytest.approx(0.03), pytest.approx(0.04), pytest.approx(0.04)]
    assert si.holm_adjust([0.6, 0.5]) == [1.0, 1.0]
    assert si.bonferroni_adjust([0.01, 0.02, 0.5]) == [pytest.approx(0.03), pytest.approx(0.06), 1.0]
    assert si.holm_adjust([0.1, float("nan")]) is None
    assert si.bonferroni_adjust([True]) is None


@pytest.mark.parametrize("bad", [
    [], [0.1], [0.1, 0.2, 0.3], [0.2] * 10, [0.1, float("nan"), 0.2, 0.3], [0.1, float("inf"), 0.2, 0.4],
    [True, 0.1, 0.2, 0.3], ["0.1", 0.1, 0.2, 0.3], None, "0.1,0.2", {"a": 1.0},
])
def test_degenerate_inputs_return_none(bad):
    assert si.paired_t_one_sided(bad) is None
    assert si.dm_hln_one_sided(bad) is None
    assert si.hac_t_one_sided(bad) is None


@pytest.mark.parametrize("bad", [
    [], [0.1, 0.2], [0.2] * 10, [0.1, float("nan"), 0.2], [True, 0.1, 0.2], None, "0.1,0.2,0.3",
])
def test_lag1_degenerate_inputs_return_none(bad):
    assert si.lag1_autocorr(bad) is None


def test_bootstrap_degenerate_inputs_return_none():
    assert si.circular_block_bootstrap_ci([0.1], 2, seed=1) is None
    assert si.circular_block_bootstrap_ci([0.1, float("nan")], 2, seed=1) is None
    assert si.circular_block_bootstrap_ci([0.1, 0.2], 0, seed=1) is None
    assert si.circular_block_bootstrap_ci([0.1, 0.2], 2, resamples=0, seed=1) is None
    assert si.circular_block_bootstrap_ci([0.1, 0.2], 2, seed=1, level=1.0) is None
    # 常数序列的块均值恒等于常数：区间退化成一个点，但这是正确的描述，不报错。
    assert si.circular_block_bootstrap_ci([0.2] * 5, 2, resamples=20, seed=1) == [0.2, 0.2]


def test_hysteresis_decision_switch_stay_and_insufficient():
    incumbent = [0.9, -0.8, 1.0, -0.7, 0.85, -0.95, 0.8, -0.9]
    better = [0.1, -0.12, 0.08, -0.1, 0.11, -0.09, 0.1, -0.1]
    assert si.hysteresis_decision(incumbent, better)["status"] == "switch"
    same = [v * 1.01 if i % 2 else v * 0.99 for i, v in enumerate(incumbent)]
    assert si.hysteresis_decision(incumbent, same)["status"] == "stay"
    assert si.hysteresis_decision(incumbent[:3], better[:3])["status"] == "insufficient"
    assert si.hysteresis_decision(incumbent, better[:-1])["status"] == "insufficient"
    assert si.hysteresis_decision(incumbent, incumbent)["status"] == "insufficient"  # 常数差 0
