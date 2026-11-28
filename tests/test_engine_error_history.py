"""v0.5.64 盘后误差回测 + 滚动校准偏移 单元测试。

锁住核心契约:
1. _record_error_history 按 nav_date 从 pending_estimates dict 精确配对(三轮多槽改造);
2. T-N 延迟基金:T 与 T+1 估值各占独立槽位,T 的 official 公布配对 T 槽不影响 T+1 槽;
3. _compute_error_offset 样本不足时返回 0;clamp 到 ±0.5;
4. 历史滚动保留 _ERROR_HISTORY_MAX 条,前端不会拿到无界历史。

v0.5.66 hotfix:_estimate_fund 加 act-based 独立配对分支(act.date 命中 pending 就 pair),
与 path A 的 `nav_date >= max_price_date` 守门解耦。修复"服务在当日 NAV 公布之后才启动"
或"用户只在盘后开机"两种场景下 error_history 永远积累不起来的死锁。
"""
import statistics
from unittest.mock import patch

from core.engine.monitor import (
    LiveMonitorEngine,
    _BAND_MAX_PP,
    _BAND_MIN_PP,
    _BAND_MIN_SAMPLES,
    _BAND_RECENT_N,
    _ERROR_HISTORY_MAX,
    _ERROR_OFFSET_CLAMP,
    _ERROR_OFFSET_MIN_SAMPLES,
)
from core.valuation import evaluation
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS


class TestRecordErrorHistory:
    def test_empty_pending_returns_false(self):
        entry = {}
        assert LiveMonitorEngine._record_error_history(entry, "20260511", 0.5, "拟合(海外)") is False
        assert "pending_estimates" not in entry
        assert "error_history" not in entry
        assert entry["pending_missing_diag"][-1]["reason"] == "official_without_pending_slot"

    def test_empty_published_date_skips(self):
        """v0.5.64 codex P2:_resolve_official_rate 在 GSZ jzrq=None / 字段污染时返
        published_date="",_record_error_history 必须早退,不动 pending_estimates。
        """
        entry = {"pending_estimates": {"20260510": {"rate": 0.4, "nav_date": "20260510", "source": "拟合"}}}
        assert LiveMonitorEngine._record_error_history(entry, "", 0.5, "官方") is False
        # 空 published_date 不应吃掉其他 nav_date 的待结算估值
        assert entry["pending_estimates"]["20260510"]["rate"] == 0.4
        assert "error_history" not in entry

    def test_exact_nav_date_pairs(self):
        """命中 nav_date 槽位 → 写 history + pop 该槽位。整 dict 空时 pending_estimates key 也清掉。"""
        entry = {"pending_estimates": {"20260511": {"rate": 0.8, "nav_date": "20260511", "source": "拟合(海外)"}}}
        ok = LiveMonitorEngine._record_error_history(entry, "20260511", 0.5, "官方")
        assert ok is True
        # 唯一槽位被取走 → 整 dict 应一并 pop(避免空 dict 残留)
        assert "pending_estimates" not in entry
        history = entry["error_history"]
        assert len(history) == 1
        h = history[0]
        assert h["est_raw"] == 0.8
        assert h["official"] == 0.5
        assert h["diff"] == 0.3
        assert h["source"] == "拟合(海外)"
        assert h["date"] == "2026-05-11"

        # 下一轮仍会看到同一条官净；已成功入账的日期不能反写为缺槽诊断。
        assert LiveMonitorEngine._record_error_history(entry, "20260511", 0.5, "官方") is False
        assert "pending_missing_diag" not in entry

    def test_unmatched_nav_date_keeps_all_slots(self):
        """published_date 没对应 nav_date 槽位 → False,所有槽位原样保留。
        v0.5.64 P2 三轮:旧单槽设计里"估值陈旧"会被 pop 早退,多槽下每个槽各等各自的 official,
        published 没匹配的就是没匹配,不应殃及其他 nav_date。
        """
        entry = {"pending_estimates": {
            "20260509": {"rate": 0.4, "nav_date": "20260509", "source": "拟合"},
            "20260512": {"rate": 0.6, "nav_date": "20260512", "source": "拟合"},
        }}
        ok = LiveMonitorEngine._record_error_history(entry, "20260511", 0.5, "官方")
        assert ok is False
        # 两个槽位都应保留 —— 各等自己 nav_date 对应的 official
        assert entry["pending_estimates"]["20260509"]["rate"] == 0.4
        assert entry["pending_estimates"]["20260512"]["rate"] == 0.6
        assert "error_history" not in entry
        assert entry["pending_missing_diag"] == [{
            "date": "20260511", "reason": "official_without_pending_slot",
        }]

    def test_delayed_official_pairs_t_keeps_t_plus_1(self):
        """v0.5.64 codex P2(三轮)核心反退化场景。

        QDII T-N 延迟基金时间线(多槽设计):
        - day 1 (5-09 trading):monitor 写 pending["20260509"] = {rate: r_9}
        - day 2 (5-10 trading):monitor 写 pending["20260510"] = {rate: r_10}(不再 overwrite!)
        - day 3 (5-11):5-09 的 official 终于公布,published_date="20260509"
          → 精确匹配 pending["20260509"],r_9 配对写 history,该槽 pop;
          → pending["20260510"] 仍在,等 5-10 的 official 后续公布。
        旧版单槽 bug:pending(last_est) 在 day 2 已被 r_10 覆盖,nav_date="20260510",
        day 3 published_date="20260509" 不匹配 → False,r_9 永远丢失。新设计必须能配上 r_9。
        """
        entry = {"pending_estimates": {
            "20260509": {"rate": 0.30, "nav_date": "20260509", "source": "拟合(海外)"},
            "20260510": {"rate": 0.42, "nav_date": "20260510", "source": "拟合(海外)"},
        }}
        ok = LiveMonitorEngine._record_error_history(entry, "20260509", 0.25, "官方")
        assert ok is True
        # 5-09 槽位被取走配对成功
        assert "20260509" not in entry["pending_estimates"]
        # 5-10 槽位完整保留,等 5-10 的 official
        assert entry["pending_estimates"]["20260510"]["rate"] == 0.42
        # history 写的是 5-09 的配对,不是 5-10
        assert len(entry["error_history"]) == 1
        h = entry["error_history"][0]
        assert h["date"] == "2026-05-09"
        assert h["est_raw"] == 0.30
        assert h["official"] == 0.25

    def test_history_rolls_at_max(self):
        # 已存满 _ERROR_HISTORY_MAX 条时,新配对应替换最旧的一条
        seeded = [{"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-04-{i:02d}", "est_raw": 0.1, "official": 0.0, "diff": 0.1, "source": "拟合"}
                  for i in range(1, _ERROR_HISTORY_MAX + 1)]
        entry = {
            "error_history": list(seeded),
            "pending_estimates": {"20260511": {"rate": 0.9, "nav_date": "20260511", "source": "拟合"}},
        }
        LiveMonitorEngine._record_error_history(entry, "20260511", 0.7, "官方")
        assert len(entry["error_history"]) == _ERROR_HISTORY_MAX
        # 最旧一条被推出去
        assert entry["error_history"][0]["date"] != "2026-04-01"
        # 最新一条是刚配对的
        assert entry["error_history"][-1]["est_raw"] == 0.9

    def test_bad_rate_drops_only_matched_slot(self):
        """异常槽位(rate 非数字)被隔离 pop,不影响其他 nav_date 槽位。"""
        entry = {"pending_estimates": {
            "20260511": {"rate": "BAD", "nav_date": "20260511", "source": "拟合"},
            "20260512": {"rate": 0.5, "nav_date": "20260512", "source": "拟合"},
        }}
        assert LiveMonitorEngine._record_error_history(entry, "20260511", 0.5, "官方") is False
        # 异常的 5-11 槽位被清,5-12 不受影响
        assert "20260511" not in entry["pending_estimates"]
        assert entry["pending_estimates"]["20260512"]["rate"] == 0.5


class TestComputeErrorOffset:
    def _make_history(self, diffs):
        return [{"date": f"2026-05-{i:02d}", "diff": d} for i, d in enumerate(diffs, start=1)]

    def test_empty_history_returns_zero(self):
        assert LiveMonitorEngine._compute_error_offset([]) == 0.0
        assert LiveMonitorEngine._compute_error_offset(None) == 0.0

    def test_below_min_samples_returns_zero(self):
        history = self._make_history([0.3] * (_ERROR_OFFSET_MIN_SAMPLES - 1))
        assert LiveMonitorEngine._compute_error_offset(history) == 0.0

    def test_min_samples_computes_mean(self):
        history = self._make_history([0.2] * _ERROR_OFFSET_MIN_SAMPLES)
        assert abs(LiveMonitorEngine._compute_error_offset(history) - 0.2) < 1e-9

    def test_clamp_positive(self):
        # 全是 +1.0 diff,均值 1.0,clamp 到 _ERROR_OFFSET_CLAMP
        history = self._make_history([1.0] * _ERROR_OFFSET_MIN_SAMPLES)
        assert LiveMonitorEngine._compute_error_offset(history) == _ERROR_OFFSET_CLAMP

    def test_clamp_negative(self):
        history = self._make_history([-1.0] * _ERROR_OFFSET_MIN_SAMPLES)
        assert LiveMonitorEngine._compute_error_offset(history) == -_ERROR_OFFSET_CLAMP

    def test_skips_non_numeric_diff(self):
        # diff 字段类型异常应被忽略,不进入分母;若有效样本不足仍返回 0
        history = [
            {"diff": "BAD"},
            {"diff": None},
            {"diff": 0.3},
            {"diff": 0.4},
        ]
        # 仅 2 个有效样本 < _ERROR_OFFSET_MIN_SAMPLES,返 0
        assert LiveMonitorEngine._compute_error_offset(history) == 0.0


class TestSelectFallbackErrorOffset:
    @staticmethod
    def _history(diffs, source="拟合(海外)"):
        return [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS),
                "date": f"2026-05-{index:02d}",
                "diff": diff,
                "source": source,
            }
            for index, diff in enumerate(diffs, start=1)
        ]

    def test_stable_same_source_bias_promotes_after_twenty_forward_days(self):
        decision = evaluation.select_fallback_error_offset(
            self._history([0.4] * 30), "拟合(海外)",
        )

        assert decision["applied"] is True
        assert decision["reason"] == "historical_forward_gain"
        assert decision["forward_n"] == 20
        assert decision["offset"] == 0.4
        assert decision["raw_mae"] == 0.4
        assert decision["corrected_mae"] == 0.0

    def test_insufficient_history_keeps_raw_even_when_cached_bias_is_obvious(self):
        decision = evaluation.select_fallback_error_offset(
            self._history([0.4] * 24), "拟合(海外)",
        )

        assert decision["applied"] is False
        assert decision["forward_n"] == 19
        assert decision["offset"] == 0.0

    def test_regime_reversal_fails_historical_guards(self):
        decision = evaluation.select_fallback_error_offset(
            self._history(([0.4] * 15) + ([-0.4] * 15)), "拟合(海外)",
        )

        assert decision["applied"] is False
        assert decision["offset"] == 0.0
        assert decision["reason"] != "historical_forward_gain"

    def test_sources_are_never_mixed(self):
        history = self._history([0.4] * 30, "混合") + self._history(
            [0.4] * 5, "拟合(海外)",
        )
        decision = evaluation.select_fallback_error_offset(history, "拟合(海外)")

        assert decision["applied"] is False
        assert decision["forward_n"] == 0


class TestComputeEstimateBand:
    """v0.5.64 P1-4 → v1.9.3 #4:估值不确定性 band 半宽计算(校正后残差口径)。

    优先级:近 _BAND_RECENT_N=10 条 error_history.diff 的校正后残差
    sqrt(std² + (mean − applied_correction)²)(_BAND_MIN_SAMPLES>=5,source=error_history_resid),
    退到 fit_mae 兜底,两源都缺返 (None, None, 0)。限幅 [_BAND_MIN_PP=0.05, _BAND_MAX_PP=1.50]。
    """

    def _make_history(self, diffs):
        return [{"date": f"2026-05-{i:02d}", "diff": d} for i, d in enumerate(diffs, start=1)]

    def test_no_sources_returns_none(self):
        band, src, n = LiveMonitorEngine._compute_estimate_band([], None)
        assert band is None and src is None and n == 0
        band, src, n = LiveMonitorEngine._compute_estimate_band(None, None)
        assert band is None and src is None and n == 0

    def test_zero_or_negative_fit_mae_treated_as_unavailable(self):
        # fit_mae=0 / 负数 不是有效不确定性信号
        band, src, n = LiveMonitorEngine._compute_estimate_band([], 0.0)
        assert band is None and src is None
        band, src, n = LiveMonitorEngine._compute_estimate_band([], -0.5)
        assert band is None and src is None

    def test_history_below_min_samples_falls_back_to_fit_mae(self):
        history = self._make_history([0.3] * (_BAND_MIN_SAMPLES - 1))
        band, src, n = LiveMonitorEngine._compute_estimate_band(history, 0.4)
        assert src == "fit_mae"
        assert band == 0.4
        assert n == 0  # fit_mae 兜底不暴露 history 计数

    def test_history_at_min_samples_uses_corrected_residual(self):
        # v1.9.3 #4:band = sqrt(std² + (mean − applied_correction)²)。
        # 5 条 [0.1, 0.3, 0.5, 0.7, 0.9]:std ≈ 0.316,mean 0.5。
        diffs = [0.1, 0.3, 0.5, 0.7, 0.9]
        history = self._make_history(diffs)
        s = statistics.stdev(diffs)
        # 无修正:残差偏差 = mean = 0.5 全额计入
        band, src, n = LiveMonitorEngine._compute_estimate_band(history, 0.2)
        assert src == "error_history_resid"
        assert abs(band - round((s * s + 0.5 ** 2) ** 0.5, 4)) < 1e-9
        assert n == 5
        # 修正 0.5 全吃掉 bias:band 回落纯 std
        band, src, _n = LiveMonitorEngine._compute_estimate_band(history, 0.2, 0.5)
        assert abs(band - round(s, 4)) < 1e-9
        # history 残差优先于 fit_mae(传 0.2 不应被采)

    def test_constant_history_fully_corrected_clamped_to_min(self):
        # 全部 diff 相同且修正全吃掉 → std=0 且残差 0,clamp 到 _BAND_MIN_PP
        # (避免数值上"完全确定"的假象)
        history = self._make_history([0.3] * _BAND_MIN_SAMPLES)
        band, src, n = LiveMonitorEngine._compute_estimate_band(history, None, 0.3)
        assert src == "error_history_resid"
        assert band == _BAND_MIN_PP

    def test_constant_bias_no_correction_shows_residual(self):
        # v1.9.3 #4 假精确探针:连续固定高估 2pp、修正只有 0.5(clamp)→ 剩余偏差 1.5pp。
        # 旧口径 std=0 → band=0.05(±0.05 假精确);新口径 = 1.5(触上限,真实残差量级)。
        history = self._make_history([2.0] * 8)
        band, src, n = LiveMonitorEngine._compute_estimate_band(history, None, 0.5)
        assert src == "error_history_resid"
        assert band == _BAND_MAX_PP          # sqrt(0 + 1.5²) = 1.5
        # 完全不修正时残差 2.0 → 仍 clamp 到上限
        band2, _src, _n = LiveMonitorEngine._compute_estimate_band(history, None)
        assert band2 == _BAND_MAX_PP

    def test_extreme_history_clamped_to_max(self):
        # 极端波动让 stdev 超过 _BAND_MAX_PP → clamp,防展示失去意义
        history = self._make_history([10.0, -10.0, 8.0, -8.0, 9.0])
        band, src, n = LiveMonitorEngine._compute_estimate_band(history, None)
        assert src == "error_history_resid"
        assert band == _BAND_MAX_PP

    def test_only_recent_n_used(self):
        # 老条目恒为 0(stdev 接近 0),最后 10 条波动大;只用最后 N 条
        old = self._make_history([0.0] * 10)
        recent_diffs = [0.2, -0.3, 0.4, -0.2, 0.5, -0.4, 0.3, -0.5, 0.2, -0.3]
        recent = [{"date": f"2026-06-{i:02d}", "diff": d}
                  for i, d in enumerate(recent_diffs, start=1)]
        band, src, n = LiveMonitorEngine._compute_estimate_band(old + recent, None)
        assert src == "error_history_resid"
        assert n == _BAND_RECENT_N
        # 若误把全部 20 条入算会被前 10 条拉低;残差口径 = sqrt(std² + mean²)(无修正)
        s = statistics.stdev(recent_diffs)
        m = sum(recent_diffs) / len(recent_diffs)
        expected = round((s * s + m * m) ** 0.5, 4)
        assert abs(band - expected) < 1e-9

    def test_fit_mae_clamped(self):
        # fit_mae 也走限幅(异常 deviation 数据保护)
        band, src, _ = LiveMonitorEngine._compute_estimate_band([], 2.5)
        assert src == "fit_mae"
        assert band == _BAND_MAX_PP
        band, src, _ = LiveMonitorEngine._compute_estimate_band([], 0.01)
        assert src == "fit_mae"
        assert band == _BAND_MIN_PP

    def test_skips_non_numeric_diff_then_falls_back(self):
        # 含非数字 diff:有效样本不足 _BAND_MIN_SAMPLES → fit_mae 兜底
        history = [
            {"diff": "BAD"},
            {"diff": None},
            {"diff": 0.3},
            {"diff": 0.4},
            {"diff": 0.5},
        ]
        band, src, n = LiveMonitorEngine._compute_estimate_band(history, 0.6)
        assert src == "fit_mae"
        assert band == 0.6


class TestActBasedPair:
    """v0.5.66 hotfix:_estimate_fund 里 act-based 独立配对分支契约。

    死锁回顾(v0.5.64 / v0.5.65):
      盘中(act.date=T-1, max_price_date=T)→ is_official_published=False → else 分支
        写 pending["T"];
      盘后(act.date=T == max_price_date)→ is_official_published=True → 主分支 pair
        pending["T"] 与 act.rate。
      正确流程需要"盘中 + 盘后"两次 monitor 都跑到。但若服务在当日 NAV 公布之后才启动
      (v0.5.64 部署 2026-05-12 23:23 即如此)或只在盘后开机:第一轮 path A 触发但
      pending 是空 → 主分支 return False、且 if/else 结构令 else 写 pending 也不进 →
      该日漏样本。

    v0.5.66 修复:解耦 act.date pair 与 path A 守门 —— act.rate 永远是 act.date 那天的
    真 official,任何 monitor 跑到 "act.date 命中 pending" 都直接 pair,不再等 path A。

    本 class 锁三个契约:
      1. 盘中 + pending[act.date] 存在 → 配对成功(主死锁修复点)
      2. 盘中 + pending[act.date] 不存在 → 不动 pending(无副作用)
      3. 与 paired_delayed 不双触发 / 与主分支 noop 重合
    """

    def _make_item_cache(self, pending=None, act_date="2026-05-12", act_rate=0.5):
        item = {
            "code": "000001", "name": "测试基金", "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": [],
        }
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            # act.date 是 NAV 公布日期;act.rate 是该日真涨幅,act-based pair 用它配对 pending[act.date]
            "actual": {"rate": act_rate, "nav": 1.5, "base_nav": 1.5, "date": act_date},
            "deviation": {"fit_mae": 0.2},
        }
        if pending is not None:
            entry["pending_estimates"] = pending
        return item, {"000001": entry}

    def test_intraday_pairs_pending_at_act_date(self):
        """主修复点:盘中(max_price_date=20260513 > act.date=20260512)→ path A 不进 →
        is_official_published=False;**但 v0.5.66 act-based 应独立触发**,把昨日
        pending["20260512"]={模型估值} 与 act.rate(20260512 真涨幅)配对写 history。
        旧版(v0.5.64/v0.5.65)只在 path A 触发时 pair,这一对永远丢。
        """
        eng = LiveMonitorEngine()
        # 模拟昨日盘中 monitor 写入的待结算估值
        pending = {"20260512": {"rate": 0.8, "nav_date": "20260512", "source": "拟合"}}
        item, cache = self._make_item_cache(pending=pending, act_date="2026-05-12", act_rate=0.5)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
            )
        entry = cache["000001"]
        # act-based pair 应已把 5-12 槽位 pop、写入 history
        assert "error_history" in entry, "盘中也应能配对 pending[act.date]"
        assert len(entry["error_history"]) == 1
        h = entry["error_history"][0]
        assert h["date"] == "2026-05-12"
        assert h["est_raw"] == 0.8
        assert h["official"] == 0.5
        assert abs(h["diff"] - 0.3) < 1e-9
        # 5-12 槽 pop,新一轮估值代表的 5-13 槽位独立写入(else 分支)
        new_pending = entry.get("pending_estimates", {})
        assert "20260512" not in new_pending, "act-based pair 后 5-12 槽应已 pop"
        assert "20260513" in new_pending, "今日新估值应写入 5-13 槽"

    def test_no_pending_at_act_date_is_noop(self):
        """无 pending 槽位(冷启动场景)→ act-based 分支无副作用、不动 error_history。"""
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(pending=None, act_date="2026-05-12")
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
            )
        entry = cache["000001"]
        assert "error_history" not in entry, "无 pending 时不应写 history"
        # 但 else 分支仍应写今日 pending
        assert "20260513" in entry.get("pending_estimates", {})

    def test_no_double_pair_with_path_a(self):
        """path A 触发场景(act.date == max_price_date == 20260513,is_official_published=True):
        act-based 与主分支用同一 nav_date,只能 pair 一次。act-based 先 pop,主分支 noop。
        history 长度应 == 1,不是 2。
        """
        eng = LiveMonitorEngine()
        pending = {"20260513": {"rate": 0.7, "nav_date": "20260513", "source": "拟合"}}
        item, cache = self._make_item_cache(pending=pending, act_date="2026-05-13", act_rate=0.4)
        # path A 触发条件:not is_overseas + max_price_date == nav_date == act.date
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
            )
        entry = cache["000001"]
        assert len(entry.get("error_history", [])) == 1, "act-based 与主分支不应双计数同一 nav_date"
        # 唯一的一条 diff 是 0.7 - 0.4 = 0.3
        assert abs(entry["error_history"][0]["diff"] - 0.3) < 1e-9

    def test_overseas_act_day_pairs_exactly_once(self):
        """海外 QDII:官净日的待配对槽由 act 配一次,同一轮里不会再被别的入口重复配。
        (v1.16.0 之前另有「已结算盘中估值」的延迟配对入口,靠 paired_delayed_date 防双计;该入口已删除。)
        """
        eng = LiveMonitorEngine()
        pending = {"20260509": {"rate": 0.7, "nav_date": "20260509", "source": "拟合(海外)"}}
        item, cache = self._make_item_cache(pending=pending, act_date="2026-05-09", act_rate=0.4)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=2.0), \
             patch.object(LiveMonitorEngine, "_detect_overseas", return_value=True):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
            )
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
            )
        entry = cache["000001"]
        assert [(h["date"], h["est_raw"], h["official"]) for h in entry.get("error_history", [])] == [
            ("2026-05-09", 0.7, 0.4)], "同一官净日只配一条,再跑一轮也不重复"

    def test_path_a_pair_after_postmarket_restart(self):
        """v0.5.66 回归场景(用户真实问题):服务在当日 NAV 公布后才重启 →
        立即跑 monitor 时 act.date == max_price_date == today,path A 触发但 pending 是空。
        - 旧版:主分支 _record_error_history 返 False,if/else 结构令 else 分支不进,
          **不写新 pending → 第二轮 act.date 仍 == today 仍配不上 → 死锁**。
        - v0.5.66:act-based 也只是 noop(没 pending 命中),但 else 分支仍不进(is_official_published
          为真)。死锁部分修复点不在这一轮,而在第二天盘中(act.date 跳到 T-1,max_price_date=T,
          path A 不进 → else 写 pending → 接下来 act-based 命中)。本 case 锁"重启首轮不崩"。
        """
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(pending=None, act_date="2026-05-13", act_rate=0.4)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
            )
        entry = cache["000001"]
        # 重启首轮:pending 空 + path A 触发 → 无 history(没东西可 pair)、无 pending(else 不进)
        # 这是预期行为;不崩 + 不污染 cache 即可。
        assert entry.get("error_history") in (None, [])
        assert entry.get("pending_estimates") in (None, {})
