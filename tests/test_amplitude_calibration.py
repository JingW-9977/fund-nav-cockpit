"""v1.9.13 #3:holding_top10 影子滚动幅度校准(纯记账,不进主估值)。

017730 实证:影子方向 11/11 全对、相关 0.926、幅度比 0.352 ≈ 披露覆盖率 40.15%
(篮子只盖四成净值 → 幅度结构性缩水)。β = Σ(est·official)/Σ(est²) 零截距回归,
配对时只用既有历史学(pure forward),随样本附 amp_beta/est_amp/diff_amp 诊断字段;
评估工具汇总 candidate_amp_mae。主估值/中选输出零改动。
"""
from core.valuation import evaluation
from core.valuation.holding_basket import FORMULA_VERSION, MODEL_NAME
from core.valuation.holding_candidate import compare_holding_candidate


def _samples(pairs, version=FORMULA_VERSION, start_day=1):
    return [
        {"date": f"2026-07-{d:02d}", "est": e, "official": o,
         "diff": round(e - o, 4), "formula_version": version}
        for d, (e, o) in enumerate(pairs, start=start_day)
    ]


class TestRollingAmplitudeBeta:
    def test_learns_shrunk_amplitude(self):
        """est = official × 0.35(缩幅)→ β ≈ 1/0.35 ≈ 2.857。"""
        officials = [1.0, -2.0, 3.0, -1.5, 2.5, -0.8]
        errs = _samples([(o * 0.35, o) for o in officials])
        beta = evaluation.rolling_amplitude_beta(errs)
        assert beta is not None
        assert abs(beta - 1 / 0.35) < 1e-6

    def test_insufficient_samples_none(self):
        errs = _samples([(0.35, 1.0)] * 4)
        assert evaluation.rolling_amplitude_beta(errs) is None

    def test_inverted_direction_none(self):
        """方向反了(β ≤ 0)不校准。"""
        officials = [1.0, -2.0, 3.0, -1.5, 2.5]
        errs = _samples([(-o * 0.4, o) for o in officials])
        assert evaluation.rolling_amplitude_beta(errs) is None

    def test_clamped_to_max(self):
        """极端缩幅(est=official×0.05 → 原始 β=20)clamp 到上限 5.0。"""
        officials = [1.0, -2.0, 3.0, -1.5, 2.5]
        errs = _samples([(o * 0.05, o) for o in officials])
        assert evaluation.rolling_amplitude_beta(errs) == 5.0

    def test_zero_est_denominator_none(self):
        errs = _samples([(0.0, 1.0)] * 6)
        assert evaluation.rolling_amplitude_beta(errs) is None

    def test_recent_window_by_date(self):
        """近窗按 date 降序:老的强反向样本被 10 条窗口挤出,不污染 β。"""
        old = _samples([(-5.0, 1.0)] * 3, start_day=1)
        recent = _samples([(o * 0.35, o) for o in
                           [1.0, -2.0, 3.0, -1.5, 2.5, -0.8, 1.2, -1.1, 0.9, 2.0]],
                          start_day=10)
        beta = evaluation.rolling_amplitude_beta(old + recent)
        assert beta is not None
        assert abs(beta - 1 / 0.35) < 1e-6


class TestRecordAttachesAmpFields:
    def _entry_with_history(self, n):
        officials = [1.0, -2.0, 3.0, -1.5, 2.5, -0.8, 1.2][:n]
        return {"model_shadow_errors": {
            MODEL_NAME: _samples([(o * 0.35, o) for o in officials]),
        }}

    def _record_one(self, entry, est=0.5, official=2.0):
        evaluation.record_model_shadow_errors(
            entry, "20260720", official,
            {MODEL_NAME: {"rate": est, "formula_version": FORMULA_VERSION}},
        )
        return entry["model_shadow_errors"][MODEL_NAME][-1]

    def test_forward_beta_attached(self):
        """历史 ≥5 条 → 新样本带 amp 字段;β 只从历史学(不含本条)。"""
        entry = self._entry_with_history(6)
        rec = self._record_one(entry, est=0.5, official=2.0)
        assert abs(rec["amp_beta"] - round(1 / 0.35, 4)) < 1e-3
        assert abs(rec["est_amp"] - round(0.5 * rec["amp_beta"], 4)) < 1e-3
        assert abs(rec["diff_amp"] - round(0.5 * rec["amp_beta"] - 2.0, 4)) < 1e-3

    def test_cold_start_no_fields(self):
        """历史 <5 条(校准冷启动)→ 不附字段,宁缺勿错。"""
        entry = self._entry_with_history(3)
        rec = self._record_one(entry)
        assert "amp_beta" not in rec
        assert "est_amp" not in rec
        assert "diff_amp" not in rec

    def test_version_bump_resets_calibration(self):
        """formula_version 升级清表重攒 → 新版首样本不带 amp 字段。"""
        entry = {"model_shadow_errors": {
            MODEL_NAME: _samples([(o * 0.35, o) for o in [1.0, -2.0, 3.0, -1.5, 2.5]],
                                 version="stale_version_v0"),
        }}
        rec = self._record_one(entry)
        assert len(entry["model_shadow_errors"][MODEL_NAME]) == 1, "旧版本样本应被清"
        assert "amp_beta" not in rec


class TestCompareAmpMae:
    def _base_hist(self, officials, start_day=1):
        return [
            {"date": f"2026-07-{d:02d}", "est_raw": o + 2.0, "official": o,
             "diff": 2.0, "source": "拟合(海外)"}
            for d, o in enumerate(officials, start=start_day)
        ]

    def test_amp_mae_aggregated(self):
        officials = [1.0, -2.0, 3.0, -1.5, 2.5]
        cand = _samples([(o * 0.35, o) for o in officials])
        for row in cand:
            row["diff_amp"] = 0.1
        result = compare_holding_candidate(self._base_hist(officials), cand)
        assert result["n"] == 5
        assert result["candidate_amp_n"] == 5
        assert abs(result["candidate_amp_mae"] - 0.1) < 1e-9

    def test_missing_diff_amp_none(self):
        """老样本无 diff_amp → amp_mae None / amp_n 0,主对比不受影响。"""
        officials = [1.0, -2.0, 3.0]
        cand = _samples([(o * 0.35, o) for o in officials])
        result = compare_holding_candidate(self._base_hist(officials), cand)
        assert result["n"] == 3
        assert result["candidate_amp_mae"] is None
        assert result["candidate_amp_n"] == 0

    def test_partial_diff_amp_counts_only_present(self):
        officials = [1.0, -2.0, 3.0, -1.5]
        cand = _samples([(o * 0.35, o) for o in officials])
        cand[-1]["diff_amp"] = 0.3
        cand[-2]["diff_amp"] = 0.5
        result = compare_holding_candidate(self._base_hist(officials), cand)
        assert result["candidate_amp_n"] == 2
        assert abs(result["candidate_amp_mae"] - 0.4) < 1e-9
