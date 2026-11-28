"""v1.8.6 估值质量榜纯函数:fund_error_metrics(近窗实测误差指标)+ rank_board(降序、None 落末尾)。

口径要点:date 降序取近窗、跳非有限 diff、n 是窗口内实际数 / sample_count 是全量、max_err 是近窗最坏单日。
"""
import json

import pytest

from core.valuation.constants import (
    _DISPLAY_POLICY_VERSION,
    _normalise_display_policy_version,
)
from core.valuation.quality import (
    aggregate_display_coverage,
    display_coverage,
    display_error_metrics,
    fund_error_metrics,
    rank_board,
)
from tests.valuation_fixtures import candidate_rows


def _eh(pairs):
    """[(date, diff), ...] → error_history 行列表(其余字段无关)。"""
    return [{"date": d, "est_raw": 0.0, "official": 0.0, "diff": v} for d, v in pairs]


class TestFundErrorMetrics:
    def test_empty_or_bad_input_returns_null_shape(self):
        for bad in (None, [], "x", 123, [{"diff": "nan-str"}], [{"no_diff": 1}]):
            m = fund_error_metrics(bad)
            assert m == {"mae": None, "bias": None, "max_err": None,
                         "last_error": None, "n": 0, "sample_count": 0}

    def test_non_finite_diffs_skipped(self):
        m = fund_error_metrics(_eh([("2026-06-01", float("nan")), ("2026-06-02", float("inf"))]))
        assert m["n"] == 0 and m["sample_count"] == 0 and m["mae"] is None

    def test_basic_mae_bias_maxerr(self):
        # diffs +0.2 / -0.4 / +0.6 → MAE (0.2+0.4+0.6)/3 = 0.4,bias (0.2-0.4+0.6)/3 = 0.1333,max 0.6
        m = fund_error_metrics(_eh([("2026-06-01", 0.2), ("2026-06-02", -0.4), ("2026-06-03", 0.6)]))
        assert abs(m["mae"] - 0.4) < 1e-9
        assert abs(m["bias"] - 0.1333) < 1e-3
        assert abs(m["max_err"] - 0.6) < 1e-9
        assert m["n"] == 3 and m["sample_count"] == 3

    def test_last_error_is_latest_by_date(self):
        # 乱序写入,date 最新的是 06-05 diff=-1.5 → last_error 取它(不是列表最后一个)
        m = fund_error_metrics(_eh([("2026-06-05", -1.5), ("2026-06-01", 0.3), ("2026-06-03", 0.2)]))
        assert abs(m["last_error"] - (-1.5)) < 1e-9

    def test_recent_window_limits_and_picks_latest(self):
        # 12 条:旧 7 条都是大误差 5.0(date 早),近 5 条是 0.1(date 新)。recent_n=5 → 只算近 5 条
        old = [(f"2026-05-{d:02d}", 5.0) for d in range(1, 8)]
        new = [(f"2026-06-{d:02d}", 0.1) for d in range(1, 6)]
        m = fund_error_metrics(_eh(old + new), recent_n=5)
        assert abs(m["mae"] - 0.1) < 1e-9        # 旧大误差在窗外
        assert abs(m["max_err"] - 0.1) < 1e-9
        assert m["n"] == 5 and m["sample_count"] == 12   # 窗口 5、全量 12

    def test_sample_count_full_n_windowed(self):
        m = fund_error_metrics(_eh([(f"2026-06-{d:02d}", 0.2) for d in range(1, 21)]), recent_n=10)
        assert m["n"] == 10 and m["sample_count"] == 20


class TestDisplayErrorMetricsV1930:
    def test_current_policy_only_and_missing_never_uses_raw(self):
        rows = [
            {
                "date": "2026-07-01", "diff": 99.0, "diff_display": 0.2,
                "display_policy_version": _DISPLAY_POLICY_VERSION,
            },
            {
                "date": "2026-07-02", "diff": 88.0, "diff_display": 0.4,
                "display_policy_version": "old_policy",
            },
            {
                "date": "2026-07-03", "diff": 77.0,
                "display_policy_version": _DISPLAY_POLICY_VERSION,
                "display_status": "market_closed_removed",
            },
        ]

        metrics = display_error_metrics(rows)

        assert metrics["mae"] == 0.2
        assert metrics["n"] == 1
        assert metrics["sample_count"] == 1

    def test_finite_pre_version_display_row_is_grandfathered_to_v1(self):
        rows = [{"date": "2026-07-01", "diff": 9.0, "diff_display": -0.3}]

        metrics = display_error_metrics(rows)

        assert _normalise_display_policy_version(rows[0], has_display=True) == "display_policy_v1"
        assert metrics["mae"] is None and metrics["n"] == 0

    def test_explicit_bad_version_is_not_treated_as_absent_grandfather(self):
        rows = [{
            "date": "2026-07-01",
            "diff": 9.0,
            "diff_display": -0.3,
            "display_policy_version": 123,
        }]

        assert display_error_metrics(rows)["n"] == 0
        coverage = display_coverage(rows)
        assert coverage["recorded"] == 1
        assert coverage["current_policy_recorded"] == 0
        assert coverage["version_counts"] == {"invalid": 1}

    def test_coverage_does_not_depend_on_raw_and_version_only_is_unattributed(self):
        rows = [
            {
                "date": "2026-07-01",
                "official": 0.1,
                "diff": "corrupt-raw",
                "diff_display": 0.2,
                "display_policy_version": _DISPLAY_POLICY_VERSION,
            },
            {
                "date": "2026-07-02",
                "official": 0.1,
                "display_policy_version": _DISPLAY_POLICY_VERSION,
            },
        ]

        coverage = display_coverage(rows)

        assert coverage["recorded"] == 1
        assert coverage["current_policy_recorded"] == 1
        assert coverage["total"] == 2
        assert coverage["missing_reasons"]["unattributed"] == 1
        assert coverage["missing_reasons"]["legacy_missing"] == 0

    def test_coverage_has_four_reasons_and_version_segments(self):
        rows = [
            {
                "date": "2026-07-01", "diff": 1.0, "diff_display": 0.1,
                "display_policy_version": _DISPLAY_POLICY_VERSION,
            },
            {
                "date": "2026-07-02", "diff": 1.0, "diff_display": 0.2,
                "display_policy_version": "old_policy",
            },
            {
                "date": "2026-07-03", "diff": 1.0,
                "display_status": "market_closed_removed",
                "display_policy_version": _DISPLAY_POLICY_VERSION,
            },
            {"date": "2026-07-04", "diff": 1.0},
            {
                "date": "2026-07-05", "diff": 1.0,
                "display_status": "recorded",
                "display_policy_version": _DISPLAY_POLICY_VERSION,
            },
        ]

        coverage = display_coverage(rows)

        assert coverage["recorded"] == 2
        assert coverage["current_policy_recorded"] == 1
        assert coverage["total"] == 5
        assert coverage["ratio"] == 0.4
        assert coverage["missing_reasons"] == {
            "recorded": 2,
            "legacy_missing": 1,
            "market_closed_removed": 1,
            "unattributed": 1,
        }
        assert coverage["version_counts"] == {
            _DISPLAY_POLICY_VERSION: 3,
            "legacy": 1,
            "old_policy": 1,
        }

    def test_shared_aggregator_matches_combined_per_fund_histories(self):
        first = [{"official": 0.1, "diff_display": 0.2}]
        second = [{"official": 0.1, "display_status": "market_closed_removed"}]

        aggregate = aggregate_display_coverage((first, second))
        combined = display_coverage(first + second)

        assert aggregate == combined


class TestRankBoard:
    def test_sorts_desc_by_mae_none_to_end(self):
        rows = [
            {"code": "A", "mae": 0.1},
            {"code": "B", "mae": None},      # 样本不足 → 末尾
            {"code": "C", "mae": 3.9},
            {"code": "D", "mae": 0.8},
        ]
        out = rank_board(rows, key="mae")
        assert [r["code"] for r in out] == ["C", "D", "A", "B"]

    def test_none_block_stable_order(self):
        rows = [
            {"code": "B", "mae": None},
            {"code": "E", "mae": None},
            {"code": "C", "mae": 1.0},
        ]
        out = rank_board(rows, key="mae")
        assert [r["code"] for r in out] == ["C", "B", "E"]   # None 段保持原序

    def test_custom_key_and_no_mutation(self):
        rows = [{"code": "A", "weight_pct": 5.0}, {"code": "B", "weight_pct": 40.0}]
        out = rank_board(rows, key="weight_pct")
        assert [r["code"] for r in out] == ["B", "A"]
        assert [r["code"] for r in rows] == ["A", "B"]       # 入参未被改动


class TestSourceSelectionStatsV1814:
    """v1.8.14 选源后悔度:所选源(error_history)vs 当日事后最优候选(candidate_errors)。"""

    @staticmethod
    def _eh(*rows):
        return [{"date": d, "diff": diff, "source": src} for d, diff, src in rows]

    def test_null_shape_on_empty(self):
        from core.valuation.quality import source_selection_stats
        out = source_selection_stats(None, None)
        assert out == {"regret": None, "regret_n": 0, "switches": None, "switch_n": 0}

    def test_regret_zero_when_chosen_is_best(self):
        from core.valuation.quality import source_selection_stats
        eh = self._eh(("2026-07-01", 0.1, "持仓穿透(海外)"))
        ce = {"fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": 0.5}]),
              "holding_top10": [{"date": "2026-07-01", "diff": 0.1}]}
        out = source_selection_stats(eh, ce)
        assert out["regret"] == 0.0 and out["regret_n"] == 1

    def test_regret_positive_when_better_candidate_existed(self):
        from core.valuation.quality import source_selection_stats
        # 选了拟合(|0.4|),当日持仓穿透只错 |0.1| → 后悔 0.3;第三个候选更差不影响 min。
        eh = self._eh(("2026-07-01", -0.4, "拟合"))
        ce = {"holding_top10": [{"date": "2026-07-01", "diff": 0.1}],
              "other": [{"date": "2026-07-01", "diff": -1.2}],
              "fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": -0.4}])}
        out = source_selection_stats(eh, ce)
        assert out["regret"] == 0.3

    def test_single_candidate_days_excluded(self):
        from core.valuation.quality import source_selection_stats
        # 单候选日(只有 fit 表)没有"选择"可言 → 不进 regret;切换统计仍工作。
        eh = self._eh(("2026-07-01", -0.4, "拟合(海外)"), ("2026-07-02", 0.2, "拟合(海外)"))
        ce = {"fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": -0.4}, {"date": "2026-07-02", "diff": 0.2}])}
        out = source_selection_stats(eh, ce)
        assert out["regret"] is None and out["regret_n"] == 0
        assert out["switches"] == 0 and out["switch_n"] == 2

    def test_switches_normalized_across_suffixes(self):
        from core.valuation.quality import source_selection_stats
        # 旧记录里的来源标签照常认:实时(海外) → 实时(降级) 同为 gsz 不算切换;→ 混合 算 1 次;date 乱序输入按日期升序数。
        eh = self._eh(
            ("2026-07-02", 0.1, "实时(降级)"),
            ("2026-07-01", 0.1, "实时(海外)"),
            ("2026-07-03", 0.1, "混合"),
        )
        out = source_selection_stats(eh, {})
        assert out["switches"] == 1 and out["switch_n"] == 3

    def test_recent_window_applies(self):
        from core.valuation.quality import source_selection_stats
        # recent_n=2 → 只看最新两天;更早的大后悔日被窗口排除。
        eh = self._eh(("2026-06-01", 5.0, "拟合"), ("2026-07-01", 0.2, "拟合"), ("2026-07-02", 0.2, "拟合"))
        ce = {"holding_top10": [{"date": d, "diff": 0.2} for d in ("2026-06-01", "2026-07-01", "2026-07-02")],
              "fit": candidate_rows('fit', [{"date": d, "diff": 0.2} for d in ("2026-06-01", "2026-07-01", "2026-07-02")])}
        out = source_selection_stats(eh, ce, recent_n=2)
        assert out["regret"] == 0.0 and out["regret_n"] == 2

    def test_holding_source_and_versioned_table_join_regret_and_switches(self):
        from core.valuation import holding_basket
        from core.valuation.quality import source_selection_stats

        eh = self._eh(
            ("2026-07-01", 0.1, "持仓穿透(海外)"),
            ("2026-07-02", 0.2, "拟合(海外)"),
        )
        ce = {"fit": candidate_rows('fit', [
            {"date": "2026-07-01", "diff": 0.5},
            {"date": "2026-07-02", "diff": 0.2},
        ])}
        model = {holding_basket.MODEL_NAME: [{
            "date": "2026-07-01",
            "basket_nav_date": "20260701",
            "diff": 0.1,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
        }]}

        out = source_selection_stats(eh, ce, model_shadow_errors=model)

        assert out["regret"] == 0.0 and out["regret_n"] == 1
        assert out["switches"] == 1 and out["switch_n"] == 2

    def test_missing_holding_table_after_basket_change_does_not_make_negative_regret(self):
        from core.valuation.quality import source_selection_stats

        eh = self._eh(("2026-07-01", 0.1, "持仓穿透(海外)"))
        ce = {
            "gsz": candidate_rows('gsz', [{"date": "2026-07-01", "diff": 0.8}]),
            "fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": 1.0}]),
        }

        out = source_selection_stats(eh, ce, model_shadow_errors={})

        assert out["regret"] is None and out["regret_n"] == 0

    def test_future_holding_sample_with_stale_freshness_does_not_enter_regret(self):
        from core.valuation import holding_basket
        from core.valuation.quality import source_selection_stats

        eh = self._eh(("2026-07-01", 0.1, "持仓穿透(海外)"))
        ce = {
            "fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": 0.5}]),
            "gsz": candidate_rows('gsz', [{"date": "2026-07-01", "diff": 0.4}]),
        }
        model = {holding_basket.MODEL_NAME: [{
            "date": "2026-07-01", "basket_nav_date": "20260701", "diff": 0.1,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8, "fresh_quote_coverage_ratio": 0.0,
        }]}

        out = source_selection_stats(eh, ce, model_shadow_errors=model)

        assert out["regret"] is None and out["regret_n"] == 0


class TestModelShadowStatsV1814:
    """v1.8.14 M4:持仓穿透影子读数指标(方向命中/相关/幅度比先于绝对 MAE)。"""

    @staticmethod
    def _samples(*rows):
        return [{"date": d, "est": e, "official": o, "quote_coverage_ratio": c}
                for d, e, o, c in rows]

    def test_null_shape_on_empty(self):
        from core.valuation.quality import model_shadow_stats
        out = model_shadow_stats(None)
        assert out["n"] == 0 and out["mae"] is None and out["hit_rate"] is None
        assert out["corr"] is None and out["amp_ratio"] is None and out["coverage_median"] is None

    def test_scale_shrunk_but_direction_perfect(self):
        from core.valuation.quality import model_shadow_stats
        # est = 0.5×official(保守口径尺度收缩):方向全中、相关≈1、幅度比 0.5
        offs = [1.0, -2.0, 0.6, -0.8, 1.4]
        s = self._samples(*[(f"2026-07-0{i+1}", o * 0.5, o, 0.8) for i, o in enumerate(offs)])
        out = model_shadow_stats(s)
        assert out["n"] == 5
        assert out["hit_rate"] == 1.0
        assert out["corr"] == pytest.approx(1.0, abs=1e-6)
        assert out["amp_ratio"] == pytest.approx(0.5, abs=1e-6)
        assert out["coverage_median"] == 0.8

    def test_near_zero_days_excluded_from_hit_rate(self):
        from core.valuation.quality import model_shadow_stats
        # 近零日(|值|<0.05)不进方向分母:两条方向日 1 中 1 错 → 0.5
        s = self._samples(
            ("2026-07-01", 0.3, 0.4, 0.7),    # 命中
            ("2026-07-02", -0.3, 0.4, 0.7),   # 方向错
            ("2026-07-03", 0.01, 0.4, 0.7),   # est 近零 → 剔除
        )
        out = model_shadow_stats(s)
        assert out["hit_rate"] == 0.5

    def test_corr_needs_variance_and_samples(self):
        from core.valuation.quality import model_shadow_stats
        # n=2 → corr None;est 恒定(方差退化)→ corr None
        s2 = self._samples(("2026-07-01", 0.5, 1.0, 0.7), ("2026-07-02", 0.4, 0.8, 0.7))
        assert model_shadow_stats(s2)["corr"] is None
        flat = self._samples(*[(f"2026-07-0{i+1}", 0.5, o, 0.7) for i, o in enumerate([1.0, -1.0, 0.5])])
        assert model_shadow_stats(flat)["corr"] is None

    def test_finite_extremes_make_derived_stats_unavailable(self):
        """输入逐个有限，但均值/差值/平方溢出时不得抛或产出 NaN/Infinity。"""
        from core.valuation.quality import model_shadow_stats

        huge = 1e308
        cases = [
            [(huge, -huge)] * 3,
            [(huge, huge), (-huge, -huge), (huge, -huge), (-huge, huge)],
        ]
        for pairs in cases:
            samples = self._samples(
                *[
                    (f"2026-07-{day:02d}", est, official, 0.8)
                    for day, (est, official) in enumerate(pairs, start=1)
                ]
            )
            out = model_shadow_stats(samples)
            assert out["mae"] is None
            assert out["bias"] is None
            assert out["corr"] is None
            assert out["amp_ratio"] is None
            json.dumps(out, allow_nan=False)

        ratio_overflow = model_shadow_stats(
            self._samples(("2026-07-01", huge, 1e-8, 0.8))
        )
        assert ratio_overflow["mae"] == huge
        assert ratio_overflow["amp_ratio"] is None
        json.dumps(ratio_overflow, allow_nan=False)


class TestModelShadowVerdictV1814:
    """v1.8.14 M6:per-fund 晋升判据(candidate/observe/stop,阈值集中常量拍板可调)。"""

    @staticmethod
    def _stats(n=10, hit=0.7, corr=0.6):
        return {"n": n, "hit_rate": hit, "corr": corr}

    def test_insufficient_samples_observe(self):
        from core.valuation.quality import model_shadow_verdict
        assert model_shadow_verdict(self._stats(n=7)) == "observe"
        assert model_shadow_verdict({"n": 0}) == "observe"
        assert model_shadow_verdict(None) == "observe"

    def test_promote_needs_both_hit_and_corr(self):
        from core.valuation.quality import model_shadow_verdict
        assert model_shadow_verdict(self._stats(hit=0.79, corr=0.80)) == "candidate"   # 018229 预读档
        assert model_shadow_verdict(self._stats(hit=0.62, corr=0.45)) == "observe"     # 相关不够
        assert model_shadow_verdict(self._stats(hit=0.58, corr=0.70)) == "observe"     # 命中不够(未到 stop 线)

    def test_stop_on_bad_direction_or_corr(self):
        from core.valuation.quality import model_shadow_verdict
        assert model_shadow_verdict(self._stats(hit=0.42, corr=0.08)) == "stop"        # 017730 预读档
        assert model_shadow_verdict(self._stats(hit=0.70, corr=0.10)) == "stop"        # 相关塌了也 stop

    def test_unmeasurable_direction_observes(self):
        from core.valuation.quality import model_shadow_verdict
        assert model_shadow_verdict({"n": 10, "hit_rate": None, "corr": 0.9}) == "observe"
