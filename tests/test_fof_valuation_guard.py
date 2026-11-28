'v1.9.13 #2:FOF 类基金 robust band + 当日幅度超近窗官方区间降置信。'
from unittest.mock import patch

from core.valuation import evaluation, regions
from core.engine.monitor import LiveMonitorEngine
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS


class TestIsFofLike:
    def test_fof_suffix_hit(self):
        assert regions.is_fof_like("兴全盈鑫多元配置三个月持有混合(FOF)C")

    def test_lowercase_hit(self):
        assert regions.is_fof_like("某某养老fof目标日期")

    def test_plain_fund_miss(self):
        assert not regions.is_fof_like("易方达中证银行ETF联接(LOF)C")

    def test_none_safe(self):
        assert not regions.is_fof_like(None)


def _hist(diffs, officials=None):
    """构造 error_history:date 递增,diff/official 按序给。"""
    officials = officials or [0.5] * len(diffs)
    return [
        {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-07-{d:02d}", "est_raw": o + x, "official": o, "diff": x, "source": "拟合"}
        for d, (x, o) in enumerate(zip(diffs, officials), start=1)
    ]


class TestRobustBand:
    def test_robust_resists_single_tail_outlier(self):
        """常态 ±0.1、单日 +2.0 尾部:普通口径被单点抬高,robust 口径反映常态。"""
        diffs = [0.1, -0.1, 0.1, -0.1, 0.1, -0.1, 0.1, -0.1, 0.1, 2.0]
        hist = _hist(diffs)
        band_plain, src_plain, _ = evaluation.compute_estimate_band(hist, None, 0.0)
        band_robust, src_robust, n = evaluation.compute_estimate_band(
            hist, None, 0.0, robust=True)
        assert src_plain == "error_history_resid"
        assert src_robust == "error_history_resid_robust"
        assert n == 10
        assert band_robust < band_plain, "robust band 应显著小于被尾部单点抬高的普通 band"

    def test_robust_keeps_residual_bias_term(self):
        """系统性偏差未修正时 robust 口径同样不假精确(median − corr 残差项保留)。"""
        hist = _hist([1.0] * 6)
        band, src, _ = evaluation.compute_estimate_band(hist, None, 0.0, robust=True)
        assert src == "error_history_resid_robust"
        assert band >= 1.0, "常量偏差 1.0 未修正时 band 不得塌到下限"

    def test_default_signature_unchanged(self):
        """默认 robust=False 行为逐位不变(与既有调用方兼容)。"""
        hist = _hist([0.2, -0.3, 0.1, 0.4, -0.2, 0.3])
        assert evaluation.compute_estimate_band(hist, None, 0.0) == \
            evaluation.compute_estimate_band(hist, None, 0.0, robust=False)


class TestVolatilityRangeGuard:
    HIST = _hist(
        [0.1] * 6,
        officials=[-1.34, 0.59, 0.01, -0.77, -0.63, 1.12],
    )

    def test_overshoot_downgrades_to_low(self):
        conf, reason = evaluation.apply_volatility_range_guard(
            "medium", "在线估值(混合)", 3.06, self.HIST)
        assert conf == "low"
        assert "超近6期官方最大 1.34pp" in reason
        assert reason.startswith("在线估值(混合);")

    def test_within_range_untouched(self):
        conf, reason = evaluation.apply_volatility_range_guard(
            "medium", "在线估值(混合)", 0.8, self.HIST)
        assert (conf, reason) == ("medium", "在线估值(混合)")

    def test_boundary_equal_not_downgraded(self):
        """恰等于近窗最大不降(> 严格比较,区间内)。"""
        conf, _ = evaluation.apply_volatility_range_guard(
            "medium", "r", 1.34, self.HIST)
        assert conf == "medium"

    def test_insufficient_samples_skips(self):
        hist = _hist([0.1] * 3, officials=[0.2, 0.3, 0.1])
        conf, _ = evaluation.apply_volatility_range_guard("medium", "r", 5.0, hist)
        assert conf == "medium"

    def test_already_low_untouched(self):
        conf, reason = evaluation.apply_volatility_range_guard(
            "low", "已 low", 5.0, self.HIST)
        assert (conf, reason) == ("low", "已 low")

    def test_zero_officials_skip(self):
        hist = _hist([0.1] * 6, officials=[0.0] * 6)
        conf, _ = evaluation.apply_volatility_range_guard("medium", "r", 5.0, hist)
        assert conf == "medium"

    def test_bad_est_rate_safe(self):
        conf, _ = evaluation.apply_volatility_range_guard("medium", "r", None, self.HIST)
        assert conf == "medium"


class TestFofWiring:
    """接线:FOF 名称基金走 _estimate_fund 全链,band robust + 超区间降置信生效。"""

    def _run(self, name, fit_rate):
        eng = LiveMonitorEngine()
        item = {
            "code": "023004", "name": name, "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": [],
        }
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": {"rate": 0.1, "nav": 1.5, "base_nav": 1.5, "date": "2026-07-17"},
            "error_history": _hist(
                [0.1, -0.2, 0.15, -0.1, 0.2, 0.1],
                officials=[-1.34, 0.59, 0.01, -0.77, -0.63, 1.12],
            ),
        }
        cache = {"023004": entry}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit_rate):
            row = eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260721", is_overseas_keys=set(),
            )
        return row

    def test_fof_overshoot_low_confidence_and_robust_band(self):
        row = self._run("兴全盈鑫多元配置三个月持有混合(FOF)C", 3.06)
        assert row["confidence"] == "low"
        assert "区间外保守展示" in row["confidence_reason"]
        assert row["est_rate_band_source"] == "error_history_resid_robust"

    def test_fof_within_range_stays_medium(self):
        row = self._run("兴全盈鑫多元配置三个月持有混合(FOF)C", 0.6)
        assert row["confidence"] == "medium"
        assert row["est_rate_band_source"] == "error_history_resid_robust"

    def test_non_fof_untouched(self):
        row = self._run("普通指数增强基金", 3.06)
        assert row["est_rate_band_source"] == "error_history_resid", "非 FOF 不走 robust"
        assert "区间外保守展示" not in (row["confidence_reason"] or "")
