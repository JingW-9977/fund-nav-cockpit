"""A 批 first_full review 修复回归(已审 ea82e4c):

P1-1 补旧日时 holding 幅度诊断只能用严格早于该日的样本(record 侧 diff_amp 与回放侧
      amplitude_calibrated_dated_diffs 同算法,按净值日而非 append 位置);
P1-2 迟到的旧版本 model_shadow 快照只被拒绝,不得清空已重攒的新版表;
P2   目标日已在 actual 证实的官净日集合里时,不得把本轮展示值盖到保留的旧槽上。
"""
import json
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation
from core.valuation.holding_basket import FORMULA_VERSION, MODEL_NAME
from core.valuation.official_window import OFFICIAL_WINDOW_KEY

START = date(2026, 6, 1)


def _day(i):
    return (START + timedelta(days=i)).strftime("%Y%m%d")


def _dash(i):
    return (START + timedelta(days=i)).strftime("%Y-%m-%d")


def _snap(rate):
    return {MODEL_NAME: {"rate": rate, "formula_version": FORMULA_VERSION}}


def _record(entry, i, official, rate):
    evaluation.record_model_shadow_errors(entry, _day(i), official, _snap(rate))


class TestP1AmpBetaStrictlyPriorByDate:
    def test_backfilled_old_day_uses_only_earlier_samples(self):
        """先写 8..19(12 条),再补配第 5 天:它的 β 必须等于「只用 <5 天样本」=不足 → 不写 amp。"""
        entry = {}
        for i in range(8, 20):
            _record(entry, i, official=1.0, rate=0.35)
        _record(entry, 5, official=2.0, rate=0.7)
        row5 = next(r for r in entry["model_shadow_errors"][MODEL_NAME] if r["date"] == _dash(5))
        assert "amp_beta" not in row5 and "diff_amp" not in row5   # 之前没有任何样本,不得借未来学 β

    @staticmethod
    def _ratio(i):
        """前 8 天幅度比 0.35,之后 0.6 —— 让「只用更早样本」与「混入未来样本」学出的 β 明显不同。"""
        return 0.35 if i < 8 else 0.6

    def test_backfilled_middle_day_beta_matches_prior_only_recompute(self):
        """写 0..7、9..19 后补第 8 天:β == rolling_amplitude_beta(仅 0..7 行)。"""
        entry = {}
        for i in list(range(0, 8)) + list(range(9, 20)):
            _record(entry, i, official=float(i % 3 + 1), rate=self._ratio(i) * (i % 3 + 1))
        _record(entry, 8, official=1.5, rate=0.5)
        rows = entry["model_shadow_errors"][MODEL_NAME]
        row8 = next(r for r in rows if r["date"] == _dash(8))
        prior = [r for r in rows if r["date"] < _dash(8)]
        expected = evaluation.rolling_amplitude_beta(prior)
        assert expected is not None
        assert row8["amp_beta"] == round(expected, 4) == round(1 / 0.35, 4)   # β 把 est 放大到 official
        # 反证:旧实现按 append 位置取「既有样本」= 全表(含 9..19 的 0.6 段,β≈1/0.6),会被未来样本拉低
        polluted = evaluation.rolling_amplitude_beta([r for r in rows if r["date"] != _dash(8)])
        assert polluted is not None and polluted < expected

    def test_dirty_dated_rows_never_enter_prefix(self):
        entry = {"model_shadow_errors": {MODEL_NAME: [
            {"date": bad, "est": 1.0, "official": 100.0, "formula_version": FORMULA_VERSION}
            for bad in (None, "", 20260601, {"a": 1})
        ]}}
        for i in range(8):
            _record(entry, i, official=1.0, rate=0.35)
        _record(entry, 8, official=1.0, rate=0.35)
        row8 = next(r for r in entry["model_shadow_errors"][MODEL_NAME] if r.get("date") == _dash(8))
        assert row8["amp_beta"] == round(evaluation.rolling_amplitude_beta(
            [r for r in entry["model_shadow_errors"][MODEL_NAME]
             if evaluation.normalized_date(r.get("date")) and r["date"] < _dash(8)]), 4)
        assert row8["amp_beta"] == round(1 / 0.35, 4)   # 脏行 est=1/official=100(β 会被拉向 100)未混入

    def test_replay_side_same_algorithm_as_record_side(self):
        """无补配(日期递增写入)时两边逐字相等;补配中间日后,该日自身仍相等、它之前的日期不受影响,
        它之后的日期回放前缀多出这条属预期(方案 §3.2),但绝不含目标日当天或之后的样本。"""
        entry = {}
        for i in range(0, 20):
            _record(entry, i, official=float(i % 3 + 1), rate=self._ratio(i) * (i % 3 + 1))
        rows = entry["model_shadow_errors"][MODEL_NAME]
        replay = dict(evaluation.amplitude_calibrated_dated_diffs(rows))
        for r in rows:
            if "diff_amp" in r:
                assert replay[r["date"]] == pytest.approx(r["diff_amp"], abs=1e-4), r["date"]

        entry = {}
        for i in list(range(0, 8)) + list(range(9, 20)):
            _record(entry, i, official=float(i % 3 + 1), rate=self._ratio(i) * (i % 3 + 1))
        _record(entry, 8, official=1.5, rate=0.5)
        rows = entry["model_shadow_errors"][MODEL_NAME]
        replay = dict(evaluation.amplitude_calibrated_dated_diffs(rows))
        for r in rows:
            if "diff_amp" in r and r["date"] <= _dash(8):
                assert replay[r["date"]] == pytest.approx(r["diff_amp"], abs=1e-4), r["date"]
        # 输入乱序(旧日在尾部)与日期升序输入结果一致
        assert evaluation.amplitude_calibrated_dated_diffs(sorted(rows, key=lambda r: r["date"])) == \
            evaluation.amplitude_calibrated_dated_diffs(rows)

    def test_replay_same_day_later_row_wins_and_dirty_excluded(self):
        rows = [{"date": _dash(i), "est": 0.35, "official": 1.0} for i in range(9)]
        dup = dict(rows[3], est=0.7)
        dirty = {"date": {"x": 1}, "est": 9.0, "official": 9.0}
        out = dict(evaluation.amplitude_calibrated_dated_diffs(rows + [dup, dirty]))
        assert "" not in out
        clean = dict(evaluation.amplitude_calibrated_dated_diffs(rows[:3] + [dup] + rows[4:]))
        assert out == clean


class TestP1StaleSnapshotViaBackfill:
    def test_old_version_pending_backfill_keeps_new_table(self):
        entry = {}
        for i in range(10, 15):
            _record(entry, i, official=1.0, rate=0.35)
        fresh = json.dumps(entry["model_shadow_errors"], sort_keys=True)
        entry["pending_estimates"] = {_day(2): {
            "rate": 0.4, "nav_date": _day(2), "source": "拟合",
            "model_shadow": {MODEL_NAME: {"rate": 0.3, "formula_version": "holding_top10_old_v1"}},
        }}
        assert evaluation.record_error_history(entry, _day(2), 1.0, "拟合") is True   # 主表照常配
        assert json.dumps(entry["model_shadow_errors"], sort_keys=True) == fresh      # 新版表原样


CODE = "000001"


def _run(cache, *, max_price_date, gd=None):
    eng = LiveMonitorEngine()
    item = {"code": CODE, "name": "测试基金", "shares": 100.0, "cost": 1.0, "history": [], "pending_sells": []}
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
        eng._estimate_fund(item, cache, prices={}, bond_avg={},
                           max_price_date=max_price_date, is_overseas_keys=set())
    return cache[CODE]


class TestP2NoDisplayStampOnKnownOfficialDay:
    def _cache(self, window_value):
        old_slot = {"rate": 0.8, "nav_date": "20260513", "source": "拟合",
                    "display_rate": 0.77, "display_source": "拟合", "display_policy_version": "display_policy_v3",
                    "display_status": "recorded"}
        return {CODE: {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": {"rate": 0.3, "nav": 1.5, "base_nav": 1.49, "date": "2026-05-12",
                       OFFICIAL_WINDOW_KEY: {"20260512": 0.3, "20260513": window_value}},
            "deviation": {"fit_mae": 0.2},
            "pending_estimates": {"20260513": dict(old_slot)},
        }}

    def test_known_but_unpairable_day_keeps_original_stamp(self):
        entry = _run(self._cache(None), max_price_date="20260513")
        slot = entry["pending_estimates"]["20260513"]                  # 旧槽保留待配
        assert slot["display_rate"] == 0.77 and slot["display_source"] == "拟合"
        assert slot["display_policy_version"] == "display_policy_v3"
        assert slot["rate"] == 0.8

    def test_unknown_day_still_stamped(self):
        cache = self._cache(None)
        cache[CODE]["actual"][OFFICIAL_WINDOW_KEY] = {"20260512": 0.3}   # 5-13 未知 → 照常盖章
        entry = _run(cache, max_price_date="20260513")
        slot = entry["pending_estimates"]["20260513"]
        assert slot["display_rate"] != 0.77
        assert slot["display_source"].startswith("拟合")
