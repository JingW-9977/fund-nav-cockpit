"""候选记账台的算法、每晚学习与参数快照存取。"""
import gzip
import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from core.candidate_lab import contract, models, training
from core.candidate_lab.store import JobBusy, LabStore, StoreError

NOW = datetime(2026, 11, 17, 15, 50, tzinfo=timezone.utc)


def _days(count):
    start = date(2026, 1, 5)
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def _factor(seed, count, scale=1.5):
    rng = np.random.default_rng(seed)
    return dict(zip(_days(count), (rng.normal(0, scale, count)).round(4).tolist()))


def _combine(parts, noise_seed=99, noise=0.02, intercept=0.0):
    days = sorted(set.intersection(*(set(series) for series, _ in parts)))
    rng = np.random.default_rng(noise_seed)
    return {
        day: round(intercept + sum(series[day] * weight for series, weight in parts) + float(rng.normal(0, noise)), 4)
        for day in days
    }


# ── 预测函数 ─────────────────────────────────────────────────────────
def test_predict_tracking_rounds_and_rejects_bad_inputs():
    assert models.predict_tracking(0.95, 1.23456) == round(0.95 * 1.23456, 4)
    assert models.predict_tracking(None, 1.0) is None
    assert models.predict_tracking(1.0, float("nan")) is None
    assert models.predict_tracking("x", 1.0) is None


def test_predict_weighted_reports_missing_legs_instead_of_rescaling():
    weights = {"sh000300": 0.6, "sh000905": 0.3, "sz399006": 0.001}
    rates = {"sh000300": 1.0, "sh000905": -2.0}
    # 低于最小权重的因子不算腿,缺了也不影响
    assert models.predict_weighted(weights, rates, leg_weight=0.005) == (0.0, [])
    assert models.predict_weighted(weights, {"sh000300": 1.0}, leg_weight=0.005) == (None, ["sh000905"])
    assert models.predict_weighted(weights, rates, intercept=0.01, leg_weight=0.005) == (0.01, [])
    assert models.predict_weighted({"sh000300": -0.1}, rates) == (None, [])
    assert models.predict_weighted(None, rates) == (None, [])
    assert models.predict_weighted({}, {}, intercept=0.012) == (0.012, [])
    assert models.predict_constant() == 0.0


# ── 跟踪型系数 ───────────────────────────────────────────────────────
def test_fit_tracking_recovers_beta_and_reports_window():
    anchor = _factor(1, 200)
    nav = _combine([(anchor, 0.9)])
    params = training.fit_tracking(nav, anchor, prior=0.95)
    assert abs(params["beta"] - 0.9) < 0.02
    assert params["n"] == contract.TRAIN_WINDOW
    assert params["last"] == max(nav) and params["first"] == sorted(nav)[-contract.TRAIN_WINDOW]


def test_fit_tracking_needs_enough_common_rows_and_clamps():
    anchor = _factor(2, 59)
    assert training.fit_tracking(_combine([(anchor, 1.0)]), anchor, prior=1.0) is None
    anchor = _factor(3, 150)
    assert training.fit_tracking(_combine([(anchor, 3.0)]), anchor, prior=1.0)["beta"] == contract.TRACK_BETA_MAX
    assert training.fit_tracking(_combine([(anchor, 0.05)]), anchor, prior=1.0)["beta"] == contract.TRACK_BETA_MIN


def test_fit_tracking_ignores_outlier_and_unparseable_rows():
    anchor = _factor(4, 150)
    nav = _combine([(anchor, 0.9)])
    day = sorted(nav)[-1]
    spoiled = dict(nav, **{day: 60.0, sorted(nav)[-2]: "n/a"})
    clean = {key: value for key, value in nav.items() if key not in (day, sorted(nav)[-2])}
    assert training.fit_tracking(spoiled, anchor, prior=0.95) == training.fit_tracking(clean, anchor, prior=0.95)


def test_tracking_prior_only_depends_on_the_name():
    assert training.tracking_prior("某某沪深300ETF联接A") == contract.TRACK_PRIOR_PASSIVE
    assert training.tracking_prior("某某中证500指数增强A") == contract.TRACK_PRIOR_DEFAULT
    assert training.tracking_prior("某某成长混合") == contract.TRACK_PRIOR_DEFAULT
    assert training.tracking_prior(None) == contract.TRACK_PRIOR_DEFAULT


# ── 组合型 ───────────────────────────────────────────────────────────
def test_fit_combination_recovers_weights_with_anchor_prior():
    f1, f2, f3 = _factor(11, 200), _factor(12, 200), _factor(13, 200)
    nav = _combine([(f1, 0.6), (f2, 0.3)])
    params = training.fit_combination(nav, {"a": f1, "b": f2, "c": f3}, ("a", "b", "c"), anchor="a", prior=1.0)
    weights = params["weights"]
    assert abs(weights["a"] - 0.6) < 0.08 and abs(weights["b"] - 0.3) < 0.05
    assert weights.get("c", 0.0) < 0.03
    assert params["anchor"] == "a" and params["n"] == contract.TRAIN_WINDOW
    assert params["stats"]["capped"] == []
    assert all(weight >= contract.COMBO_LEG_WEIGHT for weight in weights.values())


def test_fit_combination_adds_anchor_outside_the_pool_and_drops_gappy_factors():
    f1, f2, f3 = _factor(21, 200), _factor(22, 200), _factor(23, 200)
    gappy = dict(f3)
    gappy.pop(sorted(gappy)[-5])
    nav = _combine([(f1, 0.9), (f3, 0.4)])
    params = training.fit_combination(nav, {"anchor": f1, "b": f2, "c": gappy}, ("b", "c"), anchor="anchor", prior=1.0)
    assert "anchor" in params["weights"] and "c" not in params["weights"]
    assert training.fit_combination(nav, {"b": f2}, ("b",), anchor="anchor", prior=1.0) is None


def test_second_source_removes_only_the_affected_pool_days_and_preserves_replay():
    from core.candidate_lab import second_source
    from core.valuation.offline import _before

    n = contract.TRAIN_WINDOW + 4
    a, b = _factor(21, n), _factor(22, n)
    days = sorted(a)
    nav = _combine([(a, 0.5), (b, 0.5)])
    source = {"a": a, "b": b, "local:b": b, "other": a}
    excluded = {"b": {days[-3]: {}}, "other": {days[-4]: {}}}
    masked = second_source.masked(source, {"excluded": excluded})

    def fit(rows, previous=None):
        return training.fit_combination(nav, rows, ("b",), anchor="a", prior=1.0, previous=previous)

    params = fit(masked)
    assert params["n"] == contract.TRAIN_WINDOW and params["first"] == days[3]
    assert params["excluded_days"] == [days[-3]] and params["weights"]["b"] > 0.4
    assert fit(masked, params) == params
    assert fit(_before(masked, "2027-01-01")) == params
    assert _before(masked, days[-3])["local:b"].excluded == set()
    assert b[days[-3]] is not None and masked["local:b"][days[-3]] is None
    # 相同边界内换了排除日，旧拒发不应锁住新窗口。
    previous = {**params, "rejected": ["test"], "excluded_days": [days[-2]]}
    previous.pop("weights")
    assert fit(masked, previous) == params
    assert fit({"a": a, "b": {**b, days[-3]: None}})["first"] == days[4]
    fi = {d: rate / 100 for d, rate in a.items()}
    fixed = training.fit_fixed_income(fi, masked, ("local:b",), intercept_mode="mean")
    assert fixed["n"] == contract.TRAIN_WINDOW and fixed["first"] == days[3]


def test_fit_combination_caps_single_weight():
    f1 = _factor(31, 200)
    params = training.fit_combination(_combine([(f1, 1.8)]), {"a": f1}, ("a",), anchor="a", prior=1.0)
    assert params["weights"]["a"] == contract.COMBO_MAX_SINGLE_WEIGHT
    assert "single_weight" in params["stats"]["capped"]


def test_fit_combination_caps_exposure_by_fund_volatility():
    f1 = _factor(41, 200)
    params = training.fit_combination(_combine([(f1, 0.02)], noise=0.001), {"a": f1}, ("a",), anchor="a", prior=1.0)
    assert "vol_ratio" in params["stats"]["capped"]
    assert params["stats"]["vol_ratio"] <= contract.COMBO_MAX_VOL_RATIO + 1e-4


def test_fit_combination_caps_active_factor_count():
    series = {f"f{i:02d}": _factor(100 + i, 200) for i in range(24)}
    nav = _combine([(values, 0.06) for values in series.values()], noise=0.005)
    params = training.fit_combination(nav, series, tuple(series), anchor="f00", prior=0.06)
    assert "active_factors" in params["stats"]["capped"]
    assert params["stats"]["active"] <= contract.COMBO_MAX_ACTIVE_FACTORS
    assert "f00" in params["weights"]


def test_fit_combination_limits_nightly_change():
    f1, f2 = _factor(51, 200), _factor(52, 200)
    nav = _combine([(f1, 0.9)])
    free = training.fit_combination(nav, {"a": f1, "b": f2}, ("a", "b"), anchor="a", prior=1.0)
    previous = {"a": 0.2, "b": 0.3}
    limited = training.fit_combination(nav, {"a": f1, "b": f2}, ("a", "b"), anchor="a", prior=1.0,
                                       previous={"weights": previous})
    assert "nightly_change" in limited["stats"]["capped"]
    moved = sum(abs(limited["weights"].get(code, 0.0) - previous.get(code, 0.0)) for code in ("a", "b"))
    assert moved <= contract.COMBO_MAX_NIGHTLY_CHANGE + 1e-5
    assert previous["a"] < limited["weights"]["a"] < free["weights"]["a"]
    close = training.fit_combination(nav, {"a": f1, "b": f2}, ("a", "b"), anchor="a", prior=1.0,
                                     previous={"weights": free["weights"]})
    assert close["weights"] == free["weights"] and "nightly_change" not in close["stats"]["capped"]


def test_fit_combination_reuses_previous_params_when_the_window_is_unchanged():
    """同一晚重跑、或没有新净值时再跑,不能让权重朝目标多挪一步。"""
    f1, f2 = _factor(53, 200), _factor(54, 200)
    nav = _combine([(f1, 0.9)])
    series = {"a": f1, "b": f2}
    first = training.fit_combination(nav, series, ("a", "b"), anchor="a", prior=1.0, previous={"weights": {"b": 0.6}})
    assert "nightly_change" in first["stats"]["capped"]
    again = training.fit_combination(nav, series, ("a", "b"), anchor="a", prior=1.0, previous=first)
    assert again == first
    # 多了一个净值日:窗口变了,才以上一份为基准再挪一步
    extra = (date.fromisoformat(max(nav)) + timedelta(days=1)).isoformat()
    f1[extra], f2[extra] = 1.0, -0.5
    moved = training.fit_combination(dict(nav, **{extra: 0.9}), series, ("a", "b"), anchor="a", prior=1.0, previous=first)
    assert moved["last"] == extra and moved["weights"] != first["weights"]
    step = sum(abs(moved["weights"].get(code, 0.0) - first["weights"].get(code, 0.0)) for code in ("a", "b"))
    assert step <= contract.COMBO_MAX_NIGHTLY_CHANGE + 1e-5


def _moved(params, previous):
    weights = params["weights"]
    return sum(abs(weights.get(code, 0.0) - previous.get(code, 0.0)) for code in set(weights) | set(previous))


def test_active_factor_cap_counts_the_anchor():
    """锚的贡献排不进前 16 时,也不能在 16 个之外再多留一个。"""
    series = {f"f{i:02d}": _factor(300 + i, 200) for i in range(24)}
    parts = [(series["f00"], 0.03)] + [(series[f"f{i:02d}"], 0.06) for i in range(1, 24)]
    params = training.fit_combination(_combine(parts, noise=0.005), series, tuple(series), anchor="f00", prior=0.03)
    assert "active_factors" in params["stats"]["capped"]
    assert params["stats"]["active"] <= contract.COMBO_MAX_ACTIVE_FACTORS
    assert sum(1 for w in params["weights"].values() if w >= contract.COMBO_ACTIVE_WEIGHT) <= 16


def test_combination_is_withheld_when_limited_turnover_cannot_restore_the_volatility_cap():
    """上一份权重在新窗口里波动已经远超上限,按变动上限挪一步也回不到上限之内:这一晚拒发。"""
    f1 = _factor(71, 200)
    nav = _combine([(f1, 0.02)], noise=0.001)
    result = training.fit_combination(nav, {"a": f1}, ("a",), anchor="a", prior=1.0, previous={"weights": {"a": 0.75}})
    assert "weights" not in result and result["rejected"] == ["vol_ratio"]
    assert result["anchor"] == "a" and result["n"] == contract.TRAIN_WINDOW
    fresh = training.fit_combination(nav, {"a": f1}, ("a",), anchor="a", prior=1.0)     # 下一晚没有上一份可比
    assert fresh["stats"]["vol_ratio"] <= contract.COMBO_MAX_VOL_RATIO + 1e-4


def test_factor_missing_from_the_new_window_must_leave_and_counts_as_turnover():
    f1, f2 = _factor(72, 200), _factor(73, 200)
    nav = _combine([(f1, 0.9)])
    series = {"a": f1, "b": f2}
    small = training.fit_combination(nav, series, ("a", "b"), anchor="a", prior=1.0,
                                     previous={"weights": {"a": 0.8, "gone": 0.1}})
    assert "gone" not in small["weights"] and _moved(small, {"a": 0.8, "gone": 0.1}) <= contract.COMBO_MAX_NIGHTLY_CHANGE + 1e-5
    large = training.fit_combination(nav, series, ("a", "b"), anchor="a", prior=1.0,
                                     previous={"weights": {"a": 0.5, "gone": 0.29}})
    assert large["rejected"] == ["nightly_change"]                       # 退出的量本身就超过了变动上限
    gappy = dict(f2)
    gappy.pop(sorted(gappy)[-3])
    dropped = training.fit_combination(nav, {"a": f1, "b": gappy}, ("a", "b"), anchor="a", prior=1.0,
                                       previous={"weights": {"a": 0.5, "b": 0.3}})
    assert dropped["rejected"] == ["nightly_change"]                     # 新窗口里缺了数的因子同样必须退出


def test_pruning_small_weights_never_pushes_turnover_past_the_cap():
    """挪一步之后小权重被清零,清零的量也算变动;最终的变动量不能超过上限。"""
    series = {"a": _factor(74, 200)}
    series.update({f"s{i:02d}": _factor(400 + i, 200) for i in range(75)})
    previous = {"a": 0.9, **{f"s{i:02d}": 0.0058 for i in range(75)}}
    params = training.fit_combination(_combine([(series["a"], 0.9)]), series, tuple(series), anchor="a", prior=1.0,
                                      previous={"weights": previous})
    assert "weights" in params and "nightly_change" in params["stats"]["capped"]
    assert _moved(params, previous) <= contract.COMBO_MAX_NIGHTLY_CHANGE + 1e-5
    assert all(weight >= contract.COMBO_LEG_WEIGHT for weight in params["weights"].values())


def test_previous_weights_of_zero_still_limit_the_next_step():
    """上一份权重全是 0(合法的空权重)不等于「没有上一份」:下一晚照样受变动上限约束。"""
    f1 = _factor(77, 200)
    nav = _combine([(f1, 0.6)])
    previous = {"weights": {}, "n": 120, "first": "x", "last": "y", "anchor": "a", "stats": {}}
    params = training.fit_combination(nav, {"a": f1}, ("a",), anchor="a", prior=1.0, previous=previous)
    assert "nightly_change" in params["stats"]["capped"]
    assert sum(params["weights"].values()) <= contract.COMBO_MAX_NIGHTLY_CHANGE + 1e-5
    free = training.fit_combination(nav, {"a": f1}, ("a",), anchor="a", prior=1.0)
    assert sum(free["weights"].values()) > 0.5


def test_withheld_result_persists_for_the_same_window_and_restarts_on_a_new_one():
    f1 = _factor(78, 200)
    nav = _combine([(f1, 0.9)])
    withheld = training.fit_combination(nav, {"a": f1}, ("a",), anchor="a", prior=1.0,
                                        previous={"weights": {"a": 0.5, "gone": 0.4}})
    assert withheld["rejected"] == ["nightly_change"]
    again = training.fit_combination(nav, {"a": f1}, ("a",), anchor="a", prior=1.0, previous=withheld)
    assert again == withheld                                             # 同一个训练窗口:保持拒发
    extra = (date.fromisoformat(max(nav)) + timedelta(days=1)).isoformat()
    f1[extra] = 1.0
    restarted = training.fit_combination(dict(nav, **{extra: 0.9}), {"a": f1}, ("a",), anchor="a", prior=1.0,
                                         previous=withheld)
    assert "weights" in restarted and restarted["last"] == extra and restarted["stats"]["capped"] == []


def test_final_weights_always_pass_the_violation_check():
    import numpy as np

    f1, f2 = _factor(75, 200), _factor(76, 200)
    nav = _combine([(f1, 0.7), (f2, 0.2)])
    params = training.fit_combination(nav, {"a": f1, "b": f2}, ("a", "b"), anchor="a", prior=1.0,
                                      previous={"weights": {"b": 0.9}})
    days = sorted(nav)[-contract.TRAIN_WINDOW:]
    matrix = np.array([[f1[d], f2[d]] for d in days])
    target = np.array([nav[d] for d in days])
    assert training.combination_violations(params["weights"], codes=["a", "b"], matrix=matrix, target=target,
                                           previous={"b": 0.9}) == []
    assert training.combination_violations({"a": 1.4, "zz": 0.1}, codes=["a", "b"], matrix=matrix, target=target,
                                           previous={"a": 0.2}) == [
        "unusable_factor", "single_weight", "vol_ratio", "nightly_change"]


# ── 固收型 ───────────────────────────────────────────────────────────
def test_fit_fixed_income_separates_intercept_from_factor_weights():
    bond, stock = _factor(61, 200, scale=0.05), _factor(62, 200, scale=1.2)
    nav = _combine([(bond, 0.8), (stock, 0.05)], noise=0.002, intercept=0.012)
    median = training.fit_fixed_income(nav, {"b": bond, "s": stock}, ("b", "s"), intercept_mode="median")
    mean = training.fit_fixed_income(nav, {"b": bond, "s": stock}, ("b", "s"), intercept_mode="mean")
    assert abs(median["intercept"] - 0.012) < 0.002 and abs(mean["intercept"] - 0.012) < 0.002
    # 岭惩罚按涨跌幅的原始单位加:波动很小的债券因子权重会被明显收缩(这里约收到 0.68),属于公式本身。
    assert 0.6 < median["weights"]["b"] < 0.8 and abs(median["weights"]["s"] - 0.05) < 0.01
    assert median["weights"] == mean["weights"]
    assert median["n"] == contract.TRAIN_WINDOW


def test_fit_fixed_income_without_usable_factors_keeps_only_the_intercept():
    nav = {day: 0.01 for day in _days(100)}
    params = training.fit_fixed_income(nav, {}, ("b",), intercept_mode="median")
    assert params == {"intercept": 0.01, "weights": {}, "n": 100, "first": _days(100)[0], "last": _days(100)[-1]}
    assert training.fit_fixed_income({day: 0.01 for day in _days(59)}, {}, ("b",), intercept_mode="mean") is None
    with pytest.raises(ValueError):
        training.fit_fixed_income(nav, {}, ("b",), intercept_mode="mode")


# ── 参数快照与历史 ───────────────────────────────────────────────────
def _body(beta=0.9):
    return {
        "train_cutoff": "2026-11-17",
        "funds": {"100001": {"lab_track_beta": {"beta": beta, "formula_version": "lab_track_beta_w120_l10_v1"}}},
        "inputs": {"profiles": 1},
    }


def test_snapshot_publish_and_load_roundtrip(tmp_path):
    store = LabStore(tmp_path)
    assert store.load_snapshot() == (None, "missing")
    first = store.publish_snapshot(_body(), NOW)
    assert first["generation"] == 1 and first["contract_digest"] == contract.contract_digest()
    loaded, note = store.load_snapshot()
    assert note == "current" and loaded == first
    second = store.publish_snapshot(_body(0.91), NOW + timedelta(days=1))
    assert second["generation"] == 2
    assert store.load_snapshot()[0]["funds"]["100001"]["lab_track_beta"]["beta"] == 0.91
    body = {key: value for key, value in second.items() if key != "digest"}
    assert contract.digest(body) == second["digest"]


def test_damaged_snapshot_falls_back_to_previous_generation(tmp_path):
    store = LabStore(tmp_path)
    first = store.publish_snapshot(_body(), NOW)
    store.publish_snapshot(_body(0.91), NOW + timedelta(days=1))
    path = store.params_dir / "gen-000002.json.gz"
    tampered = json.loads(gzip.decompress(path.read_bytes()))
    tampered["funds"]["100001"]["lab_track_beta"]["beta"] = 1.9
    path.write_bytes(gzip.compress(json.dumps(tampered).encode()))
    loaded, note = store.load_snapshot()
    assert loaded == first and note.startswith("fallback_previous:")
    (store.params_dir / "gen-000001.json.gz").write_bytes(b"not gzip")
    loaded, note = store.load_snapshot()
    assert loaded is None and note.startswith("unreadable:")


@pytest.mark.parametrize("field, value", [
    ("created_at", None), ("created_at", "2026-11-17 15:50:00"), ("created_at", 20261117), ("contract_digest", None),
])
def test_snapshot_without_the_fields_registration_needs_is_malformed(tmp_path, field, value):
    """登记要用的字段(生成时间、合同摘要)缺失或格式不对:即使自身摘要自洽,也按结构不对处理。"""
    store = LabStore(tmp_path)
    snapshot = dict(store.publish_snapshot(_body(), NOW))
    if value is None:
        snapshot.pop(field)
    else:
        snapshot[field] = value
    snapshot["digest"] = contract.digest({key: item for key, item in snapshot.items() if key != "digest"})
    (store.params_dir / "gen-000001.json.gz").write_bytes(gzip.compress(json.dumps(snapshot).encode()))
    with pytest.raises(StoreError, match="结构不对"):
        store.read_generation(1)
    loaded, note = store.load_snapshot()
    assert loaded is None and note.startswith("unreadable:")


def test_unreadable_current_pointer_never_becomes_generation_one(tmp_path):
    store = LabStore(tmp_path)
    store.publish_snapshot(_body(), NOW)
    (store.params_dir / "current.json").write_text("{", encoding="utf-8")
    assert store.load_snapshot()[0] is None
    with pytest.raises(StoreError):
        store.publish_snapshot(_body(), NOW + timedelta(days=1))


def test_history_roundtrip_trims_and_rejects_damage(tmp_path):
    store = LabStore(tmp_path)
    assert store.load_nav_history() == {} and store.load_factor_history() == {}
    long_rows = {day: 0.1 for day in _days(450)}
    store.save_nav_history({"100001": long_rows, "100002": {}}, NOW)
    loaded = store.load_nav_history()
    assert list(loaded) == ["100001"] and len(loaded["100001"]) == 400
    assert max(loaded["100001"]) == max(long_rows)
    store.save_factor_history({"sh000300": {"2026-11-17": 0.4}}, NOW)
    assert store.load_factor_history() == {"sh000300": {"2026-11-17": 0.4}}
    store.nav_history_path.write_text("[]", encoding="utf-8")
    with pytest.raises(StoreError):
        store.load_nav_history()


def test_job_lock_is_exclusive_and_non_blocking(tmp_path):
    store = LabStore(tmp_path)
    with store.job_lock():
        with pytest.raises(JobBusy):
            with LabStore(tmp_path).job_lock():
                pass
    with store.job_lock():
        pass
