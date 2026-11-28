"""v0.6.1 M2:per-candidate 误差表(record_candidate_errors / recent_candidate_mae)。

候选快照随主配对(record_error_history)逐候选累积到 cache[code]['candidate_errors'],
M3 误差驱动择源读带日期误差表构造共同窗口,再按滚动前序校正后 MAE 评分;
recent_candidate_mae 保留给展示/诊断。这里锁纯函数行为 + 与 record_error_history 的
集成(同槽配对)+ 向后兼容(老 pending 无 candidates 键)。
"""
from datetime import date, timedelta

from core.valuation import evaluation
from core.valuation.holding_basket import FORMULA_VERSION, MODEL_NAME
from core.valuation.constants import (
    _CANDIDATE_ERROR_MIN_SAMPLES,
    _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS,
    _CANDIDATE_FORMULA_VERSIONS,
    _DISPLAY_STATUS_LEGACY_MISSING,
    _DISPLAY_STATUS_MARKET_CLOSED,
    _ERROR_HISTORY_MAX,
)
from tests.valuation_fixtures import candidate_rows, select_triplet


_POOL = ("holding_top10", "fit")


def _select3(rates, errors):
    """v1.16.0:基础候选只剩 fit,生产里的择源是「持仓穿透挑战现役 fit」,候选池显式给出。"""
    return select_triplet(rates, errors, methods=_POOL)


def _day(i, start=date(2026, 1, 1)):
    """第 i 个递增净值日(YYYYMMDD)。A 批起四表按**独立日期**保留窗口,容量测试必须用不同日期。"""
    return (start + timedelta(days=i)).strftime("%Y%m%d")


def _entry_with_pending(nav_date="20260511", rate=0.5, candidates=None):
    """构造带 pending_estimates 单槽的 entry;candidates 非 None 时挂进该槽(快照)。"""
    slot = {"rate": rate, "nav_date": nav_date, "source": "混合"}
    if candidates is not None:
        slot["candidates"] = candidates
        slot["candidate_versions"] = dict(_CANDIDATE_FORMULA_VERSIONS)
    return {"pending_estimates": {nav_date: slot}}


class TestRecordErrorHistoryIntegration:
    def test_pairs_candidates_alongside_main(self):
        # 主配对成功时,同槽 candidates 逐候选与同一 official 配对入 candidate_errors。
        # v1.16.0:只有 fit 写表;旧槽里带着的 gsz / hybrid(已退役)不再建表。
        entry = _entry_with_pending(candidates={"gsz": 0.6, "fit": 0.2, "hybrid": 0.44})
        entry["pending_estimates"]["20260511"]["candidate_versions"] = {
            "gsz": "fundgz_gsz_v2", "hybrid": "hybrid_gsz_fit_fx_nav_v3", **_CANDIDATE_FORMULA_VERSIONS}
        ok = evaluation.record_error_history(entry, "20260511", 0.4, "拟合")
        assert ok is True
        assert len(entry["error_history"]) == 1          # 主 history 不受影响
        ce = entry["candidate_errors"]
        assert set(ce) == {"fit"}
        assert ce["fit"][0]["diff"] == round(0.2 - 0.4, 4)   # -0.2
        assert ce["fit"][0]["official"] == 0.4
        assert ce["fit"][0]["date"] == "2026-05-11"      # 与 error_history 同日期格式

    def test_old_pending_without_candidates_creates_no_table(self):
        # 向后兼容:老版本 pending 槽没有 'candidates' 键 → 不建空表,主配对照常。
        entry = _entry_with_pending(candidates=None)
        ok = evaluation.record_error_history(entry, "20260511", 0.4, "混合")
        assert ok is True
        assert len(entry["error_history"]) == 1
        assert "candidate_errors" not in entry

    def test_no_pairing_no_candidate_errors(self):
        # nav_date 不在 pending(未命中)→ 主配对 False,candidate_errors 不动。
        entry = _entry_with_pending(nav_date="20260511", candidates={"fit": 0.6})
        ok = evaluation.record_error_history(entry, "20260512", 0.4, "混合")
        assert ok is False
        assert "candidate_errors" not in entry

    def test_explicit_bad_display_metadata_is_not_grandfathered(self):
        entry = _entry_with_pending()
        slot = entry["pending_estimates"]["20260511"]
        slot.update({
            "display_rate": 0.45,
            "display_status": 123,
            "display_policy_version": 123,
        })

        assert evaluation.record_error_history(entry, "20260511", 0.4, "混合") is True

        row = entry["error_history"][0]
        assert row["diff_display"] == 0.05
        # A finite display pair determines recorded status, but corrupt explicit version
        # metadata must fail closed rather than being promoted into display_policy_v1.
        assert row["display_status"] == "recorded"
        assert row["display_policy_version"] == "invalid"


class TestRecordCandidateErrors:
    def test_skips_none_and_non_numeric(self):
        entry = {}
        for bad in (None, "x"):                      # None 跳过、非数字跳过
            evaluation.record_candidate_errors(entry, "20260511", 0.4, {"fit": bad},
                                               candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
            assert "candidate_errors" not in entry
        evaluation.record_candidate_errors(entry, "20260511", 0.4, {"fit": 0.6},
                                           candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        assert len(entry["candidate_errors"]["fit"]) == 1

    def test_retired_candidates_are_not_recorded(self):
        """v1.16.0:gsz / hybrid 已退役;旧槽带着它们的快照与版本也不再写表,缓存里的旧表不动。"""
        old_gsz = [{"date": "2026-05-10", "diff": 0.1, "formula_version": "fundgz_gsz_v2"}]
        entry = {"candidate_errors": {"gsz": list(old_gsz)}}
        evaluation.record_candidate_errors(
            entry, "20260511", 0.4, {"gsz": 0.6, "hybrid": 0.5, "fit": 0.3},
            candidate_versions={"gsz": "fundgz_gsz_v2", "hybrid": "hybrid_gsz_fit_fx_nav_v3",
                                **_CANDIDATE_FORMULA_VERSIONS})
        ce = entry["candidate_errors"]
        assert ce["gsz"] == old_gsz and "hybrid" not in ce and len(ce["fit"]) == 1
        assert evaluation.ensure_candidate_formula_versions(entry) is False
        assert entry["candidate_errors"]["gsz"] == old_gsz, "旧表原样留着,不清不改"
        assert set(evaluation.candidate_errors_for_current_formulas(ce)) == {"fit"}, "但不再参评"

    def test_noop_on_bad_inputs(self):
        entry = {}
        evaluation.record_candidate_errors(entry, "20260511", 0.4, None, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)      # 非 dict
        evaluation.record_candidate_errors(entry, "20260511", 0.4, {}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)        # 空
        evaluation.record_candidate_errors(entry, "20260511", float("nan"), {"fit": 0.5}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)  # official 非有限
        evaluation.record_candidate_errors(entry, "20260511", "bad", {"fit": 0.5}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)         # official 非数字
        assert "candidate_errors" not in entry

    def test_unknown_method_ignored(self):
        entry = {}
        evaluation.record_candidate_errors(entry, "20260511", 0.4, {"weird": 0.5}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        assert "candidate_errors" not in entry  # 只记录注册表里的基础候选

    def test_rolls_to_history_max(self):
        entry = {}
        for i in range(_ERROR_HISTORY_MAX + 10):
            evaluation.record_candidate_errors(entry, _day(i), 0.0, {"fit": float(i)}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        fit = entry["candidate_errors"]["fit"]
        assert len(fit) == _ERROR_HISTORY_MAX                 # 滚动上限
        assert fit[-1]["est"] == float(_ERROR_HISTORY_MAX + 9)  # 保留最近的
        assert fit[0]["est"] == 10.0                           # 最早 10 个日期被裁

    def test_new_rows_carry_candidate_formula_version(self):
        entry = {}
        evaluation.record_candidate_errors(entry, "20260511", 0.4, {"fit": 0.5}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        assert entry["candidate_errors"]["fit"][0]["formula_version"] == (
            _CANDIDATE_FORMULA_VERSIONS["fit"]
        )

    def test_formula_version_mismatch_clears_only_candidate_branch(self):
        entry = {"candidate_errors": {
            "fit": [{"date": "2026-05-10", "diff": 9.0, "formula_version": "old"}],
            MODEL_NAME: [{"date": "2026-05-10", "diff": 0.1}],
        }}
        evaluation.record_candidate_errors(
            entry,
            "20260511",
            0.4,
            {"fit": 0.5},
            candidate_versions={"fit": _CANDIDATE_FORMULA_VERSIONS["fit"]},
        )
        assert len(entry["candidate_errors"]["fit"]) == 1
        assert entry["candidate_errors"]["fit"][0]["date"] == "2026-05-11"
        assert entry["candidate_errors"][MODEL_NAME] == [{"date": "2026-05-10", "diff": 0.1}], "别的表不牵连"

    def test_preselection_version_guard_grandfathers_and_clears_per_branch(self):
        entry = {"candidate_errors": {
            "fit": [{"date": "2026-05-10", "diff": 9.0, "formula_version": "old"}],
            MODEL_NAME: [{"date": "2026-05-10", "diff": 0.2}],
        }}

        changed = evaluation.ensure_candidate_formula_versions(entry)

        assert changed is True
        assert "fit" not in entry["candidate_errors"]
        assert len(entry["candidate_errors"][MODEL_NAME]) == 1

        # 无版本的存量行归固定的 rollout 版本;它已不是当前版本 → 同样清掉。
        entry = {"candidate_errors": {"fit": [{"date": "2026-05-10", "diff": 0.1}]}}
        assert evaluation.ensure_candidate_formula_versions(entry) is True
        assert "candidate_errors" not in entry or "fit" not in entry["candidate_errors"]

    def test_bad_snapshot_version_is_rejected_without_clearing_current_branch(self):
        entry = {"candidate_errors": {
            "fit": [{"formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"], "date": "2026-05-10", "diff": 0.1}],
            MODEL_NAME: [{"date": "2026-05-10", "diff": 0.2}],
        }}
        evaluation.record_candidate_errors(
            entry,
            "20260511",
            0.4,
            {"fit": 0.5},
            candidate_versions={"fit": 123},
        )
        assert len(entry["candidate_errors"]["fit"]) == 1
        assert entry["candidate_errors"]["fit"][0]["date"] == "2026-05-10"
        assert MODEL_NAME in entry["candidate_errors"]

    def test_stale_pending_snapshot_cannot_clear_reaccumulated_current_branch(self, monkeypatch):
        """A delayed old pending is rejected, but current evidence survives a future bump."""
        new_version = "fit_fx_nav_v3_future_test"
        monkeypatch.setitem(evaluation._CANDIDATE_FORMULA_VERSIONS, "fit", new_version)
        current_row = {
            "date": "2026-05-12",
            "diff": 0.1,
            "formula_version": new_version,
        }
        entry = {"candidate_errors": {"fit": candidate_rows('fit', [current_row])}}

        evaluation.record_candidate_errors(
            entry,
            "20260511",
            0.4,
            {"fit": 0.5},
            candidate_versions={
                "fit": candidate_rows('fit', _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS["fit"]),
            },
        )

        assert entry["candidate_errors"]["fit"] == [current_row]

    def test_missing_method_in_old_pending_cannot_clear_current_branch(self, monkeypatch):
        """An old slot without a fit snapshot has no authority over the current fit branch."""
        new_version = "fit_fx_nav_v3_future_test"
        monkeypatch.setitem(evaluation._CANDIDATE_FORMULA_VERSIONS, "fit", new_version)
        current_row = {
            "date": "2026-05-12",
            "diff": 0.1,
            "formula_version": new_version,
        }
        entry = {"candidate_errors": {"fit": [current_row]}}

        evaluation.record_candidate_errors(
            entry,
            "20260511",
            0.4,
            {"gsz": 0.45},
            candidate_versions={"gsz": "fundgz_gsz_v2"},
        )

        assert entry["candidate_errors"] == {"fit": [current_row]}

    def test_rollout_grandfather_does_not_follow_a_future_formula_bump(self, monkeypatch):
        old_version = _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS["fit"]
        assert old_version != _CANDIDATE_FORMULA_VERSIONS["fit"]
        monkeypatch.setitem(
            evaluation._CANDIDATE_FORMULA_VERSIONS,
            "fit",
            "fit_fx_nav_v3_future_test",
        )
        entry = {"candidate_errors": {
            "fit": [{"date": "2026-05-10", "diff": 0.1}],
        }}

        assert evaluation.ensure_candidate_formula_versions(entry) is True
        assert "candidate_errors" not in entry

        # An orphan pending slot written before formula metadata existed also belongs to
        # the fixed rollout version, so a future formula must reject rather than relabel it.
        evaluation.record_candidate_errors(entry, "20260511", 0.4, {"fit": 0.5})
        assert "candidate_errors" not in entry

    def test_read_only_current_formula_view_fails_closed_before_monitor_cleanup(self, monkeypatch):
        monkeypatch.setitem(
            evaluation._CANDIDATE_FORMULA_VERSIONS,
            "fit",
            "fit_fx_nav_v3_future_test",
        )
        tables = {
            "fit": [{"date": "2026-05-10", "diff": 0.1}],
            "gsz": [{"formula_version": "fundgz_gsz_v2", "date": "2026-05-10", "diff": 0.2}],
            MODEL_NAME: [{"date": "2026-05-10", "diff": 0.3}],
        }

        current = evaluation.candidate_errors_for_current_formulas(tables)

        assert "fit" not in current
        assert "gsz" not in current, "退役候选的旧表不进当前视图"
        assert current[MODEL_NAME] is tables[MODEL_NAME]
        assert "gsz" in tables, "视图不改原表"


class TestRecentCandidateMae:
    def test_insufficient_returns_none(self):
        errors = [{"diff": 0.1}] * (_CANDIDATE_ERROR_MIN_SAMPLES - 1)
        assert evaluation.recent_candidate_mae(errors) is None

    def test_empty_or_non_list_returns_none(self):
        assert evaluation.recent_candidate_mae([]) is None
        assert evaluation.recent_candidate_mae(None) is None

    def test_computes_abs_mean(self):
        errors = [{"diff": 0.2}, {"diff": -0.4}] * 5   # 10 条 ≥ min(8),abs 均值 0.3
        mae = evaluation.recent_candidate_mae(errors)
        assert mae is not None and abs(mae - 0.3) < 1e-9

    def test_window_limits_to_recent_n(self):
        # 近 recent_n=10 条全是 0.1,更早的极端值不计入。
        errors = [{"diff": 99.0}] * 20 + [{"diff": 0.1}] * 10
        mae = evaluation.recent_candidate_mae(errors)
        assert mae is not None and abs(mae - 0.1) < 1e-9

    def test_bad_diffs_skipped_below_min(self):
        # 5 条坏 diff + 3 条有效 → 有效不足 min_samples → None。
        errors = [{"diff": "x"}] * 5 + [{"diff": 0.1}] * 3
        assert evaluation.recent_candidate_mae(errors) is None


class TestCandidateWinRates:
    """v1.3.1:同日比较胜率。算法详见 docs/LOGIC.md §十.9。

    candidate_win_rates 把 candidate_errors[method] 各表条目拍平到 date → {method: |diff|},
    只保留 ≥2 method 都有 entry 的日期(comparable),按日期降序取近 _CANDIDATE_ERROR_RECENT_N(10),
    每个日期 |diff| 最小的 method 获胜(并列时全算赢)。
    """

    def test_empty_or_non_dict_returns_empty(self):
        """非 dict / 空 dict / None → 返回 {}(不抛)。"""
        assert evaluation.candidate_win_rates(None) == {}
        assert evaluation.candidate_win_rates({}) == {}
        assert evaluation.candidate_win_rates("not a dict") == {}
        assert evaluation.candidate_win_rates([]) == {}

    def test_single_method_date_skipped(self):
        """单候选的日期不参与比较(无可比对象)→ 该 method 不进 result。"""
        # 同一日期只有 holding_top10 一条
        ce = {"holding_top10": candidate_rows('holding_top10', [{"date": "2026-05-10", "diff": 0.1}])}
        result = evaluation.candidate_win_rates(ce)
        assert result == {}

    def test_two_methods_same_date_compared(self):
        """同日 2 个候选才 comparable;holding_top10 |diff|=0.1 < fit |diff|=0.3 → holding_top10 win。"""
        ce = {
            "holding_top10": candidate_rows('holding_top10', [{"date": "2026-05-10", "diff": 0.1}]),
            "fit": candidate_rows('fit', [{"date": "2026-05-10", "diff": 0.3}]),
        }
        result = evaluation.candidate_win_rates(ce)
        # 两 method 都参与了 1 个 comparable 日期
        assert result["holding_top10"] == (1.0, 1)   # 全胜
        assert result["fit"] == (0.0, 1)   # 全败

    def test_three_methods_recent_window_caps_at_10(self):
        """近 10 个 comparable 日期窗口:>10 日时只取最新 10 个。"""
        # 30 个日期,每个都有 holding_top10 / fit / holding_top10_amp,holding_top10 永远最小
        ce = {"holding_top10": candidate_rows('holding_top10', []), "fit": candidate_rows('fit', []), "holding_top10_amp": candidate_rows('holding_top10_amp', [])}
        for i in range(1, 31):
            d = f"2026-05-{i:02d}"
            ce["holding_top10"].append({"date": d, "diff": 0.1})
            ce["fit"].append({"formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"], "date": d, "diff": 0.3})
            ce["holding_top10_amp"].append({"date": d, "diff": 0.2})
        result = evaluation.candidate_win_rates(ce)
        # 窗口 10:每 method 各 10 个 comparable 日期;holding_top10 全胜
        assert result["holding_top10"] == (1.0, 10)
        assert result["fit"] == (0.0, 10)
        assert result["holding_top10_amp"] == (0.0, 10)

    def test_partial_overlap_only_counts_comparable_dates(self):
        """单候选的日期不算 sample_n,只有 ≥2 method 重叠的日期计数。"""
        # 5-01 有 holding_top10+fit(comparable);5-02 只有 holding_top10(skip)
        ce = {
            "holding_top10": candidate_rows('holding_top10', [
                {"date": "2026-05-01", "diff": 0.1},
                {"date": "2026-05-02", "diff": 0.1},  # 单候选 → 不参与
            ]),
            "fit": candidate_rows('fit', [
                {"date": "2026-05-01", "diff": 0.3},
            ]),
        }
        result = evaluation.candidate_win_rates(ce)
        # holding_top10 只在 5-01 一个 comparable 日期出现,5-02 单候选不计
        assert result["holding_top10"] == (1.0, 1)
        assert result["fit"] == (0.0, 1)

    def test_tie_min_all_count_as_win(self):
        """并列最小误差时,多个候选都算 win。"""
        ce = {
            "holding_top10": candidate_rows('holding_top10', [{"date": "2026-05-10", "diff": 0.2}]),
            "fit": candidate_rows('fit', [{"date": "2026-05-10", "diff": -0.2}]),   # |diff|=0.2 并列
            "holding_top10_amp": candidate_rows('holding_top10_amp', [{"date": "2026-05-10", "diff": 0.5}]),  # 0.5 输
        }
        result = evaluation.candidate_win_rates(ce)
        assert result["holding_top10"] == (1.0, 1)   # 并列赢
        assert result["fit"] == (1.0, 1)   # 并列赢
        assert result["holding_top10_amp"] == (0.0, 1)

    def test_non_finite_and_bad_diff_skipped(self):
        """diff 为 NaN / 非数字 / 缺字段 → 该 entry 不进 by_date map(不污染分母)。"""
        ce = {
            "holding_top10": candidate_rows('holding_top10', [
                {"date": "2026-05-10", "diff": 0.1},        # 有效
                {"date": "2026-05-11", "diff": float("nan")},  # NaN 跳
                {"date": "2026-05-12", "diff": "bad"},      # 非数字
                {"date": "2026-05-13"},                     # 缺 diff
            ]),
            "fit": candidate_rows('fit', [
                {"date": "2026-05-10", "diff": 0.3},  # 5-10 才有 comparable
                {"date": "2026-05-11", "diff": 0.4},  # 5-11 fit 单独存在 → 但 holding_top10 NaN 不进 → 单候选不计
            ]),
        }
        result = evaluation.candidate_win_rates(ce)
        # 只有 5-10 是 comparable 日期(holding_top10=0.1 + fit=0.3);5-11~13 都是 holding_top10 坏数据不进 → fit 单候选
        assert result["holding_top10"] == (1.0, 1)
        assert result["fit"] == (0.0, 1)

    def test_returns_tuple_form_for_each_method(self):
        """返回 dict 形如 {method: (win_rate: float, sample_n: int)},便于 Candidate.win_rate_recent 解构。"""
        ce = {
            "holding_top10": candidate_rows('holding_top10', [{"date": "2026-05-01", "diff": 0.1}, {"date": "2026-05-02", "diff": 0.5}]),
            "fit": candidate_rows('fit', [{"date": "2026-05-01", "diff": 0.3}, {"date": "2026-05-02", "diff": 0.1}]),
        }
        result = evaluation.candidate_win_rates(ce)
        for method in ("holding_top10", "fit"):
            assert method in result
            win, n = result[method]
            assert isinstance(win, float) and isinstance(n, int)
            assert 0.0 <= win <= 1.0 and n > 0
        # holding_top10 赢 5-01(0.1 < 0.3),输 5-02(0.5 > 0.1)→ 1/2
        assert result["holding_top10"] == (0.5, 2)
        assert result["fit"] == (0.5, 2)

    def test_non_list_method_table_skipped(self):
        """某 method 的表不是 list(例如脏 cache 给了 dict)→ 跳过该 method,不抛。"""
        ce = {
            "holding_top10": candidate_rows('holding_top10', [{"date": "2026-05-10", "diff": 0.1}]),
            "fit": "bad",         # 非 list 整表跳过
            "holding_top10_amp": candidate_rows('holding_top10_amp', [{"date": "2026-05-10", "diff": 0.3}]),
        }
        result = evaluation.candidate_win_rates(ce)
        # 只有 holding_top10/holding_top10_amp 在 5-10 有 entry → holding_top10 赢
        assert result["holding_top10"] == (1.0, 1)
        assert result["holding_top10_amp"] == (0.0, 1)
        assert "fit" not in result


class TestRecordShadowErrors:
    """v1.8.0:影子锚候选误差(record_shadow_errors)搭主配对累积到 entry['shadow_errors'][qt]。"""

    def test_pairs_shadow_alongside_main(self):
        # 主配对成功时,同槽 shadow 逐候选锚与同一 official 配对入 shadow_errors。
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5, "nav_date": "20260511", "source": "混合",
            "candidates": {"gsz": 0.6, "fit": 0.2, "hybrid": 0.44},
            "shadow": {"sz399987": 0.42, "sh000300": 0.31},
            "candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS),
        }}}
        ok = evaluation.record_error_history(entry, "20260511", 0.4, "混合")
        assert ok is True
        assert len(entry["error_history"]) == 1            # 主 history 不受影响
        assert "candidate_errors" in entry                  # 三候选照常累积
        se = entry["shadow_errors"]
        assert se["sz399987"][0]["diff"] == round(0.42 - 0.4, 4)
        assert se["sh000300"][0]["diff"] == round(0.31 - 0.4, 4)
        assert se["sz399987"][0]["official"] == 0.4
        assert se["sz399987"][0]["date"] == "2026-05-11"   # 与 error_history 同日期格式

    def test_old_pending_without_shadow_creates_no_table(self):
        # 向后兼容:老槽没有 'shadow' 键 → 不建空表,主配对照常。
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5, "nav_date": "20260511", "source": "混合",
            "candidates": {"gsz": 0.6},
        }}}
        ok = evaluation.record_error_history(entry, "20260511", 0.4, "混合")
        assert ok is True
        assert "shadow_errors" not in entry

    def test_skips_none_and_non_numeric(self):
        entry = {}
        evaluation.record_shadow_errors(entry, "20260511", 0.4,
                                        {"sz399987": 0.6, "sh000300": None, "sz399986": "x"})
        se = entry["shadow_errors"]
        assert len(se["sz399987"]) == 1
        assert "sh000300" not in se   # None 跳过
        assert "sz399986" not in se   # 非数字跳过

    def test_noop_on_bad_inputs(self):
        entry = {}
        evaluation.record_shadow_errors(entry, "20260511", 0.4, None)      # 非 dict
        evaluation.record_shadow_errors(entry, "20260511", 0.4, {})        # 空
        evaluation.record_shadow_errors(entry, "20260511", float("nan"), {"sz399987": 0.5})  # official 非有限
        evaluation.record_shadow_errors(entry, "20260511", "bad", {"sz399987": 0.5})         # official 非数字
        assert "shadow_errors" not in entry

    def test_rolls_to_history_max(self):
        entry = {}
        for i in range(_ERROR_HISTORY_MAX + 10):
            evaluation.record_shadow_errors(entry, _day(i), 0.0, {"sz399987": float(i)})
        lst = entry["shadow_errors"]["sz399987"]
        assert len(lst) == _ERROR_HISTORY_MAX
        assert lst[-1]["est"] == float(_ERROR_HISTORY_MAX + 9)
        assert lst[0]["est"] == 10.0

    def test_new_entries_carry_formula_version(self):
        # v1.8.11:新样本携带当前拓扑版本。
        from core.valuation.constants import _SHADOW_ERRORS_FORMULA_VERSION
        entry = {}
        evaluation.record_shadow_errors(entry, "20260511", 0.4, {"sz399987": 0.6})
        assert entry["shadow_errors"]["sz399987"][0]["formula_version"] == _SHADOW_ERRORS_FORMULA_VERSION

    def test_grandfather_entries_without_version_kept(self):
        # 存量条目(v1.8.11 前,无 formula_version 字段)视同当前版本 —— 不清 prod 已攒
        # 的 QDII A/B 样本;新样本 append 在其后照常累积。
        entry = {"shadow_errors": {"usIXIC": [
            {"date": "2026-06-30", "est": 0.3, "official": 0.2, "diff": 0.1},
        ]}}
        evaluation.record_shadow_errors(entry, "20260701", 0.5, {"usIXIC": 0.55})
        lst = entry["shadow_errors"]["usIXIC"]
        assert len(lst) == 2                       # 旧样本保留
        assert "formula_version" not in lst[0]     # 老条目不回填
        assert lst[1]["formula_version"]           # 新条目带版本

    def test_stale_version_resets_that_anchor_only(self):
        # 表内混有其他版本(真 bump 过)→ 该锚清表重攒;其他锚不受影响。
        entry = {"shadow_errors": {
            "usIXIC": [{"date": "2026-06-30", "est": 0.3, "official": 0.2, "diff": 0.1,
                        "formula_version": "shadow_fit_fx_v0_legacy"}],
            "sz399987": [{"date": "2026-06-30", "est": 0.1, "official": 0.2, "diff": -0.1}],
        }}
        evaluation.record_shadow_errors(entry, "20260701", 0.5,
                                        {"usIXIC": 0.55, "sz399987": 0.45})
        assert len(entry["shadow_errors"]["usIXIC"]) == 1          # 旧版本样本被清,重攒
        assert entry["shadow_errors"]["usIXIC"][0]["date"] == "2026-07-01"
        assert len(entry["shadow_errors"]["sz399987"]) == 2        # grandfather 锚不动

    def test_recent_candidate_mae_reusable_on_shadow_table(self):
        # shadow_errors[qt] 与 candidate_errors[method] 同结构 → 直接复用 recent_candidate_mae。
        entry = {}
        for i in range(_CANDIDATE_ERROR_MIN_SAMPLES):
            evaluation.record_shadow_errors(entry, _day(i), 0.4, {"sz399987": 0.5})
        mae = evaluation.recent_candidate_mae(entry["shadow_errors"]["sz399987"])
        assert mae is not None and abs(mae - 0.1) < 1e-9  # |0.5-0.4|


class TestRecordModelShadowErrors:
    """非锚模型影子候选误差表,不与 shadow_errors 的 qt-code 晋升语义混用。"""

    def test_pairs_model_shadow_alongside_main_before_pending_pop(self):
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5, "nav_date": "20260511", "source": "混合",
            "model_shadow": {MODEL_NAME: {
                "rate": 0.42,
                "formula_version": FORMULA_VERSION,
                "quote_coverage_ratio": 0.75,
                "nav_covered_pct": 33.3,
                "disclosed_nav_pct": 44.4,
                "basket_nav_date": "20260511",
            }},
        }}}
        ok = evaluation.record_error_history(entry, "20260511", 0.4, "混合")
        assert ok is True
        assert "pending_estimates" not in entry
        me = entry["model_shadow_errors"][MODEL_NAME][0]
        assert me["diff"] == round(0.42 - 0.4, 4)
        assert me["date"] == "2026-05-11"
        assert me["formula_version"] == FORMULA_VERSION
        assert me["quote_coverage_ratio"] == 0.75
        assert me["basket_nav_date"] == "20260511"
        assert "shadow_errors" not in entry

    def test_old_pending_without_model_shadow_creates_no_table(self):
        entry = _entry_with_pending(candidates={"gsz": 0.6})
        ok = evaluation.record_error_history(entry, "20260511", 0.4, "混合")
        assert ok is True
        assert "model_shadow_errors" not in entry

    def test_skips_bad_inputs_and_unknown_models(self):
        entry = {}
        evaluation.record_model_shadow_errors(entry, "20260511", 0.4, None)
        evaluation.record_model_shadow_errors(entry, "20260511", 0.4, {})
        evaluation.record_model_shadow_errors(entry, "20260511", 0.4, {"unknown": {"rate": 0.1, "formula_version": "x"}})
        evaluation.record_model_shadow_errors(entry, "20260511", 0.4, {MODEL_NAME: {"rate": "bad", "formula_version": FORMULA_VERSION}})
        assert "model_shadow_errors" not in entry

    def test_stale_snapshot_is_rejected_without_touching_tables(self):
        """A 批 review P1-2:槽里的旧版快照只被拒绝,任何表都不动(与 record_candidate_errors 同口径)。

        旧写法 `tables.pop(model)` 在补配把迟到旧 pending 送到「新版表已重攒」之后时会反向清空
        新版证据;表内异版本行的清理改由当前版快照到达时的 `lst = []` 分支负责(下一个用例)。"""
        old_rows = [{"date": "2026-05-10", "diff": 9.0, "formula_version": "old"}]
        entry = {
            "model_shadow_errors": {
                MODEL_NAME: list(old_rows),
                "other_model": [{"date": "2026-05-10", "diff": 1.0, "formula_version": "other"}],
            }
        }
        evaluation.record_model_shadow_errors(entry, "20260511", 0.4, {
            MODEL_NAME: {"rate": 0.5, "formula_version": "old"},
        })
        assert entry["model_shadow_errors"][MODEL_NAME] == old_rows
        assert "other_model" in entry["model_shadow_errors"]
        # 新版表已重攒 + 迟到旧槽:新版证据必须原样保留
        fresh = [{"date": _day(i), "est": 0.4, "official": 0.5, "diff": -0.1, "formula_version": FORMULA_VERSION}
                 for i in range(3)]
        entry = {"model_shadow_errors": {MODEL_NAME: list(fresh)}}
        evaluation.record_model_shadow_errors(entry, "20260101", 0.4, {
            MODEL_NAME: {"rate": 0.5, "formula_version": "old"},
        })
        assert entry["model_shadow_errors"][MODEL_NAME] == fresh

    def test_current_snapshot_clears_stale_rows_of_that_branch_only(self):
        entry = {
            "model_shadow_errors": {
                MODEL_NAME: [{"date": "2026-05-10", "diff": 9.0, "formula_version": "old"}],
                "other_model": [{"date": "2026-05-10", "diff": 1.0, "formula_version": "other"}],
            }
        }
        evaluation.record_model_shadow_errors(entry, "20260511", 0.4, {
            MODEL_NAME: {"rate": 0.5, "formula_version": FORMULA_VERSION},
        })
        rows = entry["model_shadow_errors"][MODEL_NAME]
        assert [r["formula_version"] for r in rows] == [FORMULA_VERSION]
        assert rows[0]["date"] == "2026-05-11"
        assert "other_model" in entry["model_shadow_errors"]

    def test_rolls_to_history_max(self):
        entry = {}
        for i in range(_ERROR_HISTORY_MAX + 10):
            evaluation.record_model_shadow_errors(entry, _day(i), 0.0, {
                MODEL_NAME: {"rate": float(i), "formula_version": FORMULA_VERSION}
            })
        lst = entry["model_shadow_errors"][MODEL_NAME]
        assert len(lst) == _ERROR_HISTORY_MAX
        assert lst[-1]["est"] == float(_ERROR_HISTORY_MAX + 9)
        assert lst[0]["est"] == 10.0


class TestEffectiveDeviationV193:
    """v1.9.3 #2:fit_mae 有效真源 —— candidate_errors['fit'] 近窗实测优先,deviation 兜底。"""

    @staticmethod
    def _fit_table(diff, n=8):
        return [{"date": f"2026-06-{10 + i:02d}", "est": 1.0, "official": 1.0 - diff, "diff": diff}
                for i in range(n)]

    def test_live_fit_mae_overrides_deviation(self):
        dev = evaluation.effective_deviation(
            {"fit_mae": 0.2, "other": 1}, {"fit": candidate_rows('fit', self._fit_table(2.0))})
        assert dev["fit_mae"] == 2.0
        assert dev["fit_mae_source"] == "candidate_errors"
        assert dev["other"] == 1                     # 其余键原样保留

    def test_falls_back_to_deviation_when_samples_short(self):
        dev = evaluation.effective_deviation(
            {"fit_mae": 0.2}, {"fit": candidate_rows('fit', self._fit_table(2.0, n=5))})   # <8 样本不出实测值
        assert dev["fit_mae"] == 0.2
        assert "fit_mae_source" not in dev

    def test_empty_when_both_missing(self):
        assert evaluation.effective_deviation(None, None) == {}
        assert evaluation.effective_deviation("bad", {"fit": "bad"}) == {}

    def test_does_not_mutate_input(self):
        src = {"fit_mae": 0.2}
        evaluation.effective_deviation(src, {"fit": candidate_rows('fit', self._fit_table(2.0))})
        assert src == {"fit_mae": 0.2}


class TestComparableCandidateStatsV193:
    """v1.9.3 #3:共同日期窗口统计 —— 只有同一组日期上的 MAE/bias 才互相可比。"""

    @staticmethod
    def _tbl(diff, days):
        return [{"date": f"2026-06-{d:02d}", "diff": diff} for d in days]

    def test_window_truncates_to_recent_n(self):
        # 共同日期 15 个 → 只取最近 10 个(_CANDIDATE_ERROR_RECENT_N)。
        a = self._tbl(0.2, range(1, 16))
        b = self._tbl(0.4, range(1, 16))
        stats = evaluation.comparable_candidate_stats({"a": a, "b": b})
        assert stats["a"][2] == 10 and stats["b"][2] == 10
        assert abs(stats["a"][0] - 0.2) < 1e-9 and abs(stats["b"][0] - 0.4) < 1e-9

    def test_no_unified_window_returns_empty_symmetrically(self):
        # codex round-3 P2:直测 comparable_candidate_stats(择源真源)—— 两份同窗历史 +
        # 一份不相交(三份自身样本都 ≥8 合格)→ {} 整体不可比;与挂在哪个 key 无关
        # (旧版按 (覆盖数, key 字典序) 淘汰,结论随挂码改变:一种挂法返两候选、另一种返 {})。
        jun_a = self._tbl(0.1, range(1, 11))
        jun_b = self._tbl(0.2, range(1, 11))
        may = [{"date": f"2026-05-{d:02d}", "diff": 0.05} for d in range(1, 11)]
        assert evaluation.comparable_candidate_stats({"a": jun_a, "b": jun_b, "c": may}) == {}
        assert evaluation.comparable_candidate_stats({"a": may, "b": jun_a, "c": jun_b}) == {}
        assert evaluation.comparable_candidate_stats({"a": jun_b, "b": may, "c": jun_a}) == {}

    def test_same_date_later_append_wins(self):
        # 同日多条按 append 序后来者覆盖(与 _recent_finite_diffs 同日语义一致)。
        a = self._tbl(9.0, range(1, 9)) + self._tbl(0.2, range(1, 9))
        b = self._tbl(0.4, range(1, 9))
        stats = evaluation.comparable_candidate_stats({"a": a, "b": b})
        assert abs(stats["a"][0] - 0.2) < 1e-9

    def test_baseline_common_stats_order_and_none(self):
        # v1.9.3 codex P1-1:基线+候选统一窗口版(成对版 paired_common_stats 已删,防误用)。
        base = self._tbl(0.4, range(1, 9))
        cand = self._tbl(0.1, range(1, 9))
        stats = evaluation.baseline_common_stats(base, {"cand": cand})
        assert stats is not None
        base_mae, cand_maes, n = stats
        assert abs(base_mae - 0.4) < 1e-9 and abs(cand_maes["cand"] - 0.1) < 1e-9 and n == 8
        # 共同日期不足 → None;候选空表 → None;基线缺 → None
        assert evaluation.baseline_common_stats(base, {"cand": self._tbl(0.1, range(1, 6))}) is None
        assert evaluation.baseline_common_stats(base, {"cand": None}) is None
        assert evaluation.baseline_common_stats(None, {"cand": cand}) is None
        assert not hasattr(evaluation, "paired_common_stats")   # 成对版确已摘除

    def test_baseline_common_stats_unqualified_candidate_prefiltered(self):
        # 资格预筛(证据行为,codex round-2 P2):A 与基线仅 5 个共同日 < 8 → 自身证据不足
        # 剔除;合格的 B 与基线照常成窗。
        base = self._tbl(0.4, range(1, 11))
        cand_a = self._tbl(0.05, range(1, 6))     # 与基线共同日仅 5 天 → 不合格
        cand_b = self._tbl(0.2, range(1, 11))     # 10 天
        stats = evaluation.baseline_common_stats(base, {"a": cand_a, "b": cand_b})
        assert stats is not None
        _base_mae, cand_maes, n = stats
        assert "a" not in cand_maes and abs(cand_maes["b"] - 0.2) < 1e-9 and n == 10

    def test_baseline_common_stats_no_unified_window_returns_none(self):
        # codex round-2 P2:多个**合格**候选凑不出统一 ≥8 日窗口 → 整体不可比(None),
        # 不再按 (覆盖数, key 字典序) 淘汰到单候选 —— 那会让 winner 随挂码改变。
        base = self._tbl(0.5, range(1, 17))                 # 16 天
        hist_x = self._tbl(0.0, range(1, 9))                # 06-01~08,与基线 8 共同日,合格
        hist_y = self._tbl(0.2, range(8, 16))               # 06-08~15,与基线 8 共同日,合格
        assert evaluation.baseline_common_stats(base, {"sh000001": hist_x, "sz399999": hist_y}) is None
        # 交换挂码结论不变(对称性 = 去字典序化的直接验证)
        assert evaluation.baseline_common_stats(base, {"sh000001": hist_y, "sz399999": hist_x}) is None


class TestDisplayErrorRecordingV193:
    """v1.9.3 #6(codex P1-2 收编):最终展示误差 —— 只认槽位 display_rate(后处理完成后
    盖章的真实展示值),配对时记 est_display/diff_display;无该键不产出(宁缺勿错)。"""

    def test_display_rate_slot_records_display_fields(self):
        # 探针场景:守门/后处理让展示值(0.4)≠ raw(9.9)—— est_display 必须是 0.4。
        entry = {"pending_estimates": {"20260511": {
            "rate": 9.9, "nav_date": "20260511", "source": "混合", "display_rate": 0.4,
        }}}
        assert evaluation.record_error_history(entry, "20260511", 0.3, "混合") is True
        rec = entry["error_history"][-1]
        assert rec["est_raw"] == 9.9 and abs(rec["diff"] - 9.6) < 1e-9   # raw 口径不变
        assert rec["est_display"] == 0.4                                 # 用户真看到的
        assert abs(rec["diff_display"] - 0.1) < 1e-9                     # 0.4 − 0.3
        assert rec["display_status"] == "recorded"

    def test_slot_without_display_rate_no_display_fields(self):
        # 老槽 / 休市摘除 / 未获归因:不产出展示误差。
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5, "nav_date": "20260511", "source": "混合",
        }}}
        assert evaluation.record_error_history(entry, "20260511", 0.3, "混合") is True
        rec = entry["error_history"][-1]
        assert "est_display" not in rec and "diff_display" not in rec
        assert rec["display_status"] == _DISPLAY_STATUS_LEGACY_MISSING

    def test_bad_display_rate_value_skipped(self):
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5, "nav_date": "20260511", "source": "混合", "display_rate": "bad",
        }}}
        assert evaluation.record_error_history(entry, "20260511", 0.3, "混合") is True
        rec = entry["error_history"][-1]
        assert "est_display" not in rec and rec["diff"] == 0.2
        assert rec["display_status"] == "unattributed"

    def test_recorded_label_without_finite_pair_is_downgraded_to_unattributed(self):
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5,
            "nav_date": "20260511",
            "source": "混合",
            "display_status": "recorded",
            "display_policy_version": "display_policy_v1",
        }}}

        assert evaluation.record_error_history(entry, "20260511", 0.3, "混合") is True

        rec = entry["error_history"][-1]
        assert rec["display_status"] == "unattributed"
        assert "diff_display" not in rec

    def test_explicit_missing_reason_and_policy_version_are_preserved(self):
        entry = {"pending_estimates": {"20260511": {
            "rate": 0.5,
            "nav_date": "20260511",
            "source": "拟合",
            "display_status": _DISPLAY_STATUS_MARKET_CLOSED,
            "display_policy_version": "display_policy_v1",
        }}}
        assert evaluation.record_error_history(entry, "20260511", 0.3, "拟合") is True
        rec = entry["error_history"][-1]
        assert rec["display_status"] == _DISPLAY_STATUS_MARKET_CLOSED
        assert rec["display_policy_version"] == "display_policy_v1"
        assert "diff_display" not in rec


class TestSelectErrorDrivenRollingCorrectedMae:
    """v1.9.6 P2-1:择源打分改滚动前序「校正后 MAE」—— 与展示目标(est=raw−correction)一致。"""

    @staticmethod
    def _tbl(diffs, start=1):
        return [{"date": f"2026-05-{i:02d}", "diff": d} for i, d in enumerate(diffs, start)]

    def test_stable_bias_candidate_beats_lower_raw_mae(self):
        """探针主场景:holding_top10 恒 bias 0.6(raw MAE 0.6,warm-up 后评分窗校正后 = 0)vs fit
        交替 ±0.5(raw MAE 0.5,bias≈0 无可校正,评分 ≈0.55)。旧键(raw MAE)选 fit;
        新键选 holding_top10,correction = 全窗 bias 0.6(clamp limit 0.68 内全额)。"""
        errors = {
            "holding_top10": candidate_rows('holding_top10', self._tbl([0.6] * 8)),
            "fit": candidate_rows('fit', self._tbl([0.5 if i % 2 else -0.5 for i in range(8)])),
        }
        got = _select3({"holding_top10": 1.0, "fit": 0.8}, errors)
        assert got is not None
        method, rate, correction = got
        assert method == "holding_top10" and rate == 1.0
        assert abs(correction - 0.6) < 1e-9

    def test_constant_small_mae_still_wins(self):
        """回归:两候选都是恒定偏差(0.1 vs 0.5)→ warm-up 剔除后校正后 MAE 同为 0,
        平手落到二级键 |bias|(0.1 < 0.5)仍选小者,与旧 raw MAE 键同向
        (estimate_one 集成测试的 0.1/0.5 构造不受影响)。"""
        errors = {
            "holding_top10": candidate_rows('holding_top10', self._tbl([0.1] * 8)),
            "fit": candidate_rows('fit', self._tbl([0.5] * 8)),
        }
        got = _select3({"holding_top10": 1.0, "fit": 0.8}, errors)
        assert got is not None
        method, _rate, correction = got
        assert method == "holding_top10"
        assert abs(correction - 0.1) < 1e-9

    def test_rolling_warmup_not_scored(self):
        """滚动无泄漏 + warm-up 不计入评分(codex R3-#1):前 _ROLLING_CORR_MIN_PRIOR(=2)条
        仅累积前序、不评分;恒 0.6 序列从第 3 条起 corr=0.6(limit 0.68 内全额)→ 评分窗
        全 0 → 校正后 MAE = 0.0(旧算含 warm-up raw 得 0.15,短窗里 25% 冷启动惩罚会稀释
        可校正候选的真实优势)。"""
        from core.valuation.ensemble import _rolling_corrected_mae
        seq = [(f"2026-05-{i:02d}", 0.6) for i in range(1, 9)]
        assert abs(_rolling_corrected_mae(seq) - 0.0) < 1e-9

    def test_codex_probe_constant_correctable_beats_alternating(self):
        """codex R3-#1 实跑探针:恒 +1.0(可校正,评分窗残差 |1.0−clamp(1.0→0.8)|=0.2)必须
        胜 ±0.3 交替(不可校正 ≈0.33)。旧算含 warm-up:holding_top10 (1+1+0.2×6)/8=0.4 反输给 fit。"""
        errors = {
            "holding_top10": candidate_rows('holding_top10', self._tbl([1.0] * 8)),
            "fit": candidate_rows('fit', self._tbl([0.3 if i % 2 else -0.3 for i in range(8)])),
        }
        got = _select3({"holding_top10": 1.0, "fit": 0.8}, errors)
        assert got is not None
        method, _rate, correction = got
        assert method == "holding_top10"
        assert abs(correction - 0.8) < 1e-9   # 全窗 bias 1.0 clamp 到 limit=0.5+0.3×1.0=0.8

    def test_no_common_window_returns_none(self):
        """共同日期凑不齐 → comparable_dated_diffs 空 → 不够资格返 None(回退现状阶梯)。"""
        errors = {
            "holding_top10": candidate_rows('holding_top10', self._tbl([0.1] * 8, start=1)),
            "fit": candidate_rows('fit', [{"date": f"2026-06-{i:02d}", "diff": 0.5} for i in range(1, 9)]),
        }
        assert _select3({"holding_top10": 1.0, "fit": 0.8}, errors) is None


class TestComparableDatedDiffs:
    """v1.9.6 P2-1 底层:共同窗口带日期序列(升序);comparable_candidate_stats 已改为其薄壳。"""

    def test_ascending_common_window(self):
        a = [{"date": f"2026-05-{i:02d}", "diff": 0.1 * i} for i in range(1, 10)]
        b = [{"date": f"2026-05-{i:02d}", "diff": 0.2} for i in range(1, 10)]
        seqs = evaluation.comparable_dated_diffs({"a": a, "b": b})
        assert set(seqs) == {"a", "b"}
        dates = [d for d, _ in seqs["a"]]
        assert dates == sorted(dates)                      # 时间升序
        assert len(dates) >= _CANDIDATE_ERROR_MIN_SAMPLES  # 共同窗口达资格
        # 与 stats 薄壳同窗同值:mae/bias/n 从同一序列可复算
        stats = evaluation.comparable_candidate_stats({"a": a, "b": b})
        diffs_a = [v for _, v in seqs["a"]]
        assert abs(stats["a"][0] - sum(abs(v) for v in diffs_a) / len(diffs_a)) < 1e-9
        assert stats["a"][2] == len(diffs_a)
