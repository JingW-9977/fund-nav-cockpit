"""记账台候选接管展示(v1.15.2,统一估值系统分支三)在主估值函数里的整条链路。

锁住:
1. 开关文件不存在 / 没有这只基金:输出、待配对槽与现行算法逐项相同;
2. 开关打开且合格:只换展示值——``est_rate_raw`` / ``pending.rate`` / ``source`` / ``candidates`` / 候选误差表仍是
   现行算法的;展示标签、``display_rate`` 与 ``display_model`` 成对盖;不叠现行算法学出来的偏移;
3. 配对:误差表的 ``diff`` 是现行算法的,``diff_display`` 是候选的,``display_model`` 整组固化;
4. 任一条件不满足(缺腿、死报价、参数不是为这个锚学的、没有参数快照、海外来源)回退现行算法;
5. 区间与可信度只吃候选在这一段开关里自己的展示误差;
6. 原本走均值的债基被固收型候选接管后按真估值处理;
7. 来源标签词表、行情补订、状态变化日志。
"""
from __future__ import annotations

import contextlib
import copy
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from core.candidate_lab.store import LabStore
from core.engine import monitor as monitor_module
from core.engine.monitor import LiveMonitorEngine
from core.valuation import champion_display as cd
from core.valuation import champion_model, champion_state, display_switch, evaluation
from core.valuation import shadow as shadow_helper
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS, _DISPLAY_POLICY_VERSION

CODE, BOND = "100001", "100002"
HISTORY_END = "2026-10-20"      # 周二:最新官净日
SESSION = "20261021"            # 周三:其后第一个 A 股交易日
CREATED = datetime(2026, 10, 20, 16, 10, tzinfo=timezone.utc)   # 北京时间 10-21 00:10,前一晚学出来的
INTRADAY = datetime(2026, 10, 21, 2, 0, tzinfo=timezone.utc)    # 北京时间 10-21 10:00,目标净值日盘中
PARAMS = {
    CODE: {
        "lab_track_beta": {"formula_version": "lab_track_beta_w120_l10_v1", "beta": 0.94, "anchor": "sh000300"},
        "lab_combo_core": {"formula_version": "lab_combo_core_w120_l30_v1",
                           "weights": {"sh000300": 0.5, "sh000905": 0.4}, "anchor": "sh000300"},
    },
    BOND: {
        "lab_fi_median": {"formula_version": "lab_fi_median_w120_r005_v1", "intercept": 0.012,
                          "weights": {"sh511010": 0.5}},
    },
}
COMBO = round(0.5 * 1.0 + 0.4 * 2.0, 4)
COMBO_MODEL = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
               "generation": 1, "segment": 1}
# 接管期间这只基金的展示身份:全局展示策略版本 + 实例、候选、公式版本、第几段开关
IDENTITY = f"{_DISPLAY_POLICY_VERSION}+lab.cn.lab_combo_core@lab_combo_core_w120_l30_v1#s1"


def _quote(rate, **extra):
    return {"date": SESSION, "change_pct": rate, "volume": 1000.0, "price": 4.0, **extra}


def _prices(**overrides):
    prices = {"sh000300": _quote(1.0), "sh000905": _quote(2.0), "sh511010": _quote(0.1)}
    for qt_code, quote in overrides.items():
        if quote is None:
            prices.pop(qt_code, None)
        else:
            prices[qt_code] = dict(prices.get(qt_code, {}), **quote)
    return prices


@pytest.fixture(autouse=True)
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(cd, "DATA_DIR", tmp_path)
    monkeypatch.setattr(display_switch, "SWITCH_FILE", tmp_path / "valuation_display_switch.json")
    monkeypatch.setattr(champion_state, "STATE_FILE", tmp_path / "valuation_champion" / "state.json")
    for module in (cd, display_switch, champion_state):
        module.reset_cache()
    LabStore(tmp_path).publish_snapshot(
        {"train_cutoff": HISTORY_END, "funds": PARAMS, "rejected": {}, "inputs": {}}, CREATED)
    # 境内候选只现算到目标净值日的收盘采样窗口结束:把主估值函数的时钟钉在当天盘中(要别的时刻的用例自己再打桩)。
    monkeypatch.setattr(monitor_module, "_bjt_now_aware", lambda: INTRADAY)
    yield tmp_path
    for module in (cd, display_switch, champion_state):
        module.reset_cache()


def _pin(code, candidate, lab_name="cn"):
    display_switch.change(code, mode="pin", lab=lab_name, candidate=candidate, since="2026-10-21",
                          updated_at="t", execute=True)


def _fit_history(n=12):
    rows = []
    for i in range(n):
        off = 0.3 if i % 2 else -0.3
        rows.append({"date": f"2026-09-{i + 1:02d}", "est": off + 0.1, "official": off, "diff": 0.1})
    return rows


def _cache(**entry_overrides):
    fit_rows = _fit_history()
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300跟踪", "anchor_source": "manual"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": HISTORY_END},
        "deviation": {"fit_mae": 0.2},
        "candidate_errors": {"fit": [
            {"formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"], **row} for row in fit_rows
        ]},
        "error_history": [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": r["date"],
             "est_raw": r["est"], "official": r["official"], "diff": r["diff"], "source": "拟合"}
            for r in fit_rows
        ],
    }
    entry.update(entry_overrides)
    return {CODE: entry}


def _bond_cache():
    return {BOND: {"strategy": {"algo_id": "BOND", "anchor": "sh000300", "desc": "纯债"},
                   "actual": {"rate": 0.01, "nav": 1.1, "base_nav": 1.1, "date": HISTORY_END}}}


def _run(eng, cache, prices=None, code=CODE, name="测试沪深300指数", bond_avg=None, overseas=()):
    with patch.object(eng, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(
            code, name, cache, prices=_prices() if prices is None else prices,
            bond_avg=bond_avg or {}, max_price_date=SESSION, is_overseas_keys=set(overseas),
            has_position=True, fx_rates={},
        )


def _slot(cache, code=CODE):
    return cache[code]["pending_estimates"][SESSION]


class TestSwitchOff:
    def test_no_switch_file_keeps_the_current_algorithm(self, lab):
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "拟合" and vr.est_rate == pytest.approx(1.0)
        slot = _slot(cache)
        assert slot["display_source"] == "拟合" and "display_model" not in slot
        assert not (lab / "valuation_display_switch.json").exists()

    def test_other_funds_switches_do_not_touch_this_fund(self):
        _pin("999999", "lab_combo_core")
        baseline, cache = _cache(), _cache()
        with patch.object(display_switch, "active_entries", return_value={}):
            expected = _run(LiveMonitorEngine(), baseline)
        vr = _run(LiveMonitorEngine(), cache)
        assert (vr.est_source, vr.est_rate, vr.est_rate_band) == (
            expected.est_source, expected.est_rate, expected.est_rate_band)
        assert cache[CODE]["pending_estimates"] == baseline[CODE]["pending_estimates"]

    def test_switched_off_entry_behaves_like_no_entry(self):
        _pin(CODE, "lab_combo_core")
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t2", execute=True)
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "拟合" and "display_model" not in _slot(cache)


class TestSwitchOn:
    def test_swaps_display_only(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "记账台·组合"
        assert vr.est_rate == pytest.approx(COMBO)
        assert vr.est_rate_raw == pytest.approx(1.0), "训练口径仍是现行 fit"
        assert vr.error_offset == 0.0
        assert vr.effective_date == SESSION
        assert [(c.method, c.selected) for c in vr.candidates] == [("fit", False), ("lab_combo_core", True)], \
            "对外候选明细列出接管展示的候选并标入选;现行候选照常列出、不入选"
        shown = vr.candidates[-1]
        assert shown.rate == pytest.approx(COMBO) and shown.error_recent is None and shown.sample_n == 0
        slot = _slot(cache)
        assert slot["rate"] == pytest.approx(1.0) and slot["source"] == "拟合"
        assert slot["candidates"] == {"fit": 1.0}
        assert slot["display_rate"] == pytest.approx(COMBO)
        assert slot["display_source"] == "记账台·组合"
        assert slot["display_policy_version"] == IDENTITY, "这一段展示用自己的身份,不与现行算法的展示误差拼窗"
        assert slot["display_model"] == COMBO_MODEL
        assert slot["base_display_rate"] == pytest.approx(1.0) and slot["base_display_source"] == "拟合"

    def test_tracking_candidate(self):
        _pin(CODE, "lab_track_beta")
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "记账台·跟踪" and vr.est_rate == pytest.approx(0.94)
        assert _slot(cache)["display_model"]["candidate"] == "lab_track_beta"

    def test_champion_mode_follows_the_champion_state(self):
        display_switch.change(CODE, mode="champion", since="2026-10-21", updated_at="t", execute=True)
        cache = _cache()
        assert _run(LiveMonitorEngine(), cache).est_source == "拟合", "还没有冠军状态:现行算法"
        state = champion_state.empty_payload()
        state["funds"][CODE] = {"lab": "cn", "champion": "lab_combo_core", "previous": "", "since": "2026-10-19",
                                "cooldown_until": "", "retired": {}, "tries": {}}
        champion_state.STATE_FILE.parent.mkdir(parents=True)
        import json
        champion_state.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        champion_state.reset_cache()
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "记账台·组合" and vr.est_rate == pytest.approx(COMBO)

    def test_pairing_keeps_current_training_and_records_display_evidence(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        assert evaluation.record_error_history(entry, SESSION, 1.25, "拟合")
        row = entry["error_history"][-1]
        assert row["source"] == "拟合" and row["diff"] == pytest.approx(1.0 - 1.25)
        assert row["display_source"] == "记账台·组合"
        assert row["diff_display"] == pytest.approx(COMBO - 1.25)
        assert row["display_model"] == COMBO_MODEL
        assert row["display_policy_version"] == IDENTITY and row["display_taken_over"] is True
        assert row["est_display_base"] == pytest.approx(1.0), "现行算法那天本来要展示的值照常记账"
        assert row["diff_display_base"] == pytest.approx(1.0 - 1.25)
        assert row["display_source_base"] == "拟合"
        fit_tail = entry["candidate_errors"]["fit"][-1]
        assert fit_tail["est"] == pytest.approx(1.0), "候选表照旧记 fit"

    def test_display_model_not_copied_without_a_valid_stamp(self):
        entry = {"pending_estimates": {SESSION: {
            "rate": 1.0, "source": "拟合", "display_rate": 1.3, "display_source": "记账台·组合",
            "display_policy_version": _DISPLAY_POLICY_VERSION, "display_model": {"candidate": "lab_combo_core"},
        }}}
        assert evaluation.record_error_history(entry, SESSION, 1.25, "拟合")
        row = entry["error_history"][-1]
        assert "display_model" not in row
        assert row["display_policy_version"] == "invalid", "标签是候选的、证据却不成组:哪一段统计都不收"

    @pytest.mark.parametrize("damage", [
        {"display_model": {**COMBO_MODEL, "formula_version": "old_formula"}},     # 公式版本已不被认可
        {"display_model": None},                                                   # 来源证据丢了
        {"display_policy_version": IDENTITY.replace("#s1", "#s9")},                # 身份与证据对不上
        {"display_source": "拟合"},                                                # 标签被改回现行算法的
    ])
    def test_broken_takeover_evidence_never_becomes_the_current_algorithms_baseline(self, damage):
        """Review R1-4:候选的来源证据缺损时,它的展示误差不能被当成现行算法的对照。"""
        from core.candidate_lab import pairing
        slot = {"rate": 1.0, "source": "拟合", "display_rate": 1.5, "display_source": "记账台·组合",
                "display_policy_version": IDENTITY, "display_model": dict(COMBO_MODEL),
                "base_display_rate": 1.0, "base_display_source": "拟合", **damage}
        entry = {"pending_estimates": {SESSION: slot}}
        assert evaluation.record_error_history(entry, SESSION, 1.2, "拟合")
        row = entry["error_history"][-1]
        assert row["diff"] == pytest.approx(-0.2) and row["diff_display"] == pytest.approx(0.3)
        assert "display_model" not in row and row["display_policy_version"] == "invalid"
        assert row["diff_display_base"] == pytest.approx(-0.2), "现行算法那一份照常留下"
        day = f"{SESSION[:4]}-{SESSION[4:6]}-{SESSION[6:]}"
        base = pairing.baselines({CODE: entry})[CODE][day]
        assert base["display_taken_over"] is True
        assert base["diff_display"] == pytest.approx(-0.2), "对照是现行算法的 −0.2,不是候选的 +0.3"
        # 现行算法那一份也没留下:没有对照(记诊断),仍然不拿候选的顶替
        for key in ("base_display_rate", "base_display_source"):
            slot.pop(key)
        entry = {"pending_estimates": {SESSION: slot}}
        assert evaluation.record_error_history(entry, SESSION, 1.2, "拟合")
        base = pairing.baselines({CODE: entry})[CODE][day]
        assert base["display_taken_over"] is True and "diff_display" not in base

    @pytest.mark.parametrize("case", ["missing_leg", "dead_leg", "stale_leg"])
    def test_missing_factor_leg_degrades_to_the_tracking_candidate(self, lab, case):
        """缺腿降级:展示值、标签、来源证据、展示身份都是实际展示的跟踪型候选的;训练口径照旧。"""
        _pin(CODE, "lab_combo_core")
        prices = {"missing_leg": _prices(sh000905=None), "dead_leg": _prices(sh000905={"volume": 0.0}),
                  "stale_leg": _prices(sh000905={"date": "20261020"})}[case]
        cache = _cache()
        eng = LiveMonitorEngine()
        vr = _run(eng, cache, prices=prices)
        assert vr.est_source == "记账台·跟踪" and vr.est_rate == pytest.approx(0.94)
        assert vr.est_rate_raw == pytest.approx(1.0)
        slot = _slot(cache)
        assert (slot["rate"], slot["source"]) == (pytest.approx(1.0), "拟合")
        assert slot["display_model"] == {**COMBO_MODEL, "candidate": "lab_track_beta",
                                         "formula_version": "lab_track_beta_w120_l10_v1"}
        assert slot["display_policy_version"] == (
            f"{_DISPLAY_POLICY_VERSION}+lab.cn.lab_track_beta@lab_track_beta_w120_l10_v1#s1")
        assert slot["base_display_rate"] == pytest.approx(1.0) and slot["base_display_source"] == "拟合"
        assert champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)
        assert eng._champion_state[CODE] == "degraded:lab_track_beta:missing_leg:sh000905"
        assert [(c.method, c.selected) for c in vr.candidates][-1] == ("lab_track_beta", True)

    @pytest.mark.parametrize("case", ["anchor_changed", "no_snapshot"])
    def test_any_failed_condition_falls_back_to_the_current_algorithm(self, lab, case):
        _pin(CODE, "lab_combo_core")
        prices, cache = _prices(), _cache()
        if case == "anchor_changed":
            cache[CODE]["strategy"]["anchor"] = "sh000905"
            cache[CODE]["candidate_errors"] = {}
        else:
            for path in (lab / "candidate_lab" / "params").iterdir():
                path.unlink()
            cd.reset_cache()
        vr = _run(LiveMonitorEngine(), cache, prices=prices)
        assert vr.est_source == "拟合"
        slot = _slot(cache)
        assert slot["display_source"] == "拟合" and "display_model" not in slot

    def test_current_offset_is_never_applied_to_the_candidate(self):
        def seeded():
            cache = _cache()
            cache[CODE]["error_offset"] = 0.3
            return cache
        with patch.object(evaluation, "select_fallback_error_offset", return_value={"offset": 0.3}):
            base = _run(LiveMonitorEngine(), seeded())
            assert base.est_rate == pytest.approx(1.0 - 0.3), "前提:现行算法确实叠了偏移"
            _pin(CODE, "lab_combo_core")
            vr = _run(LiveMonitorEngine(), seeded())
        assert vr.est_rate == pytest.approx(COMBO) and vr.error_offset == 0.0

    def test_base_display_keeps_the_current_algorithms_own_correction(self):
        """留下来的是现行算法**本来要展示**的值(含它自己的偏移),不是 raw。"""
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        with patch.object(evaluation, "select_fallback_error_offset", return_value={"offset": 0.3}):
            _run(LiveMonitorEngine(), cache)
        slot = _slot(cache)
        assert slot["rate"] == pytest.approx(1.0)
        assert slot["base_display_rate"] == pytest.approx(0.7) and slot["display_rate"] == pytest.approx(COMBO)

    def test_switch_off_removes_stale_display_evidence_from_slot(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache)
        assert "display_model" in _slot(cache)
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t2", execute=True)
        vr = _run(eng, cache)
        slot = _slot(cache)
        assert vr.est_source == "拟合"
        assert slot["display_source"] == "拟合" and "display_model" not in slot
        assert slot["display_policy_version"] == _DISPLAY_POLICY_VERSION
        assert "base_display_rate" not in slot and "base_display_source" not in slot

    def test_pairing_ignores_base_fields_without_a_valid_candidate_stamp(self):
        entry = {"pending_estimates": {SESSION: {
            "rate": 1.0, "source": "拟合", "display_rate": 1.0, "display_source": "拟合",
            "display_policy_version": _DISPLAY_POLICY_VERSION, "base_display_rate": 0.7,
            "base_display_source": "拟合",
        }}}
        assert evaluation.record_error_history(entry, SESSION, 1.25, "拟合")
        row = entry["error_history"][-1]
        assert not any(key in row for key in ("est_display_base", "diff_display_base", "display_source_base"))

    @pytest.mark.parametrize("base", [
        {"base_display_rate": True, "base_display_source": "拟合"},
        {"base_display_rate": float("nan"), "base_display_source": "拟合"},
        {"base_display_rate": 0.7, "base_display_source": ""},
        {"base_display_rate": 0.7, "base_display_source": "记账台·组合"},
        {"base_display_rate": 0.7},
    ])
    def test_pairing_writes_base_fields_only_as_a_valid_group(self, base):
        entry = {"pending_estimates": {SESSION: {
            "rate": 1.0, "source": "拟合", "display_rate": 1.3, "display_source": "记账台·组合",
            "display_policy_version": IDENTITY, "display_model": dict(COMBO_MODEL), **base,
        }}}
        assert evaluation.record_error_history(entry, SESSION, 1.25, "拟合")
        row = entry["error_history"][-1]
        assert row["display_model"] == COMBO_MODEL
        assert not any(key in row for key in ("est_display_base", "diff_display_base", "display_source_base"))

    def test_domestic_candidate_is_not_used_on_an_overseas_source(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        eng = LiveMonitorEngine()
        with patch.object(eng, "_detect_overseas", return_value=True):
            vr = _run(eng, cache)
        assert not cd.is_champion_source(vr.est_source)
        assert eng._champion_state[CODE] == "overseas_source_not_supported"

    def _candidate_history(self, diffs, model=None):
        model = model or COMBO_MODEL
        return [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-10-{i + 1:02d}",
             "est_raw": 0.3, "official": 0.2, "diff": 0.1, "source": "拟合",
             "est_display": 0.2 + d, "diff_display": d, "display_source": "记账台·组合",
             "display_policy_version": cd.display_identity(_DISPLAY_POLICY_VERSION, model),
             "display_status": "recorded", "display_model": model}
            for i, d in enumerate(diffs)
        ]

    def test_band_needs_the_candidates_own_display_residuals(self):
        _pin(CODE, "lab_combo_core")
        vr = _run(LiveMonitorEngine(), _cache())
        assert vr.est_rate_band is None, "候选的展示误差不足不给区间,不退回现行算法的误差"
        cache = _cache()
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + self._candidate_history(
            [0.05, -0.04, 0.06, -0.05, 0.03, -0.02])
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_rate_band_source.startswith("champion_resid"), vr.est_rate_band_source
        assert vr.est_rate_low == pytest.approx(vr.est_rate - vr.est_rate_band, abs=1e-4)

    def test_residuals_from_an_earlier_switch_segment_do_not_count(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + self._candidate_history(
            [0.05, -0.04, 0.06, -0.05, 0.03, -0.02], model={**COMBO_MODEL, "segment": 7})
        assert _run(LiveMonitorEngine(), cache).est_rate_band is None

    def test_rows_displayed_under_the_global_identity_do_not_count_either(self):
        """身份与来源证据都要对得上:证据对、身份却是全局版本的行(不该出现)不进候选的区间。"""
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        rows = self._candidate_history([0.05, -0.04, 0.06, -0.05, 0.03, -0.02])
        for row in rows:
            row["display_policy_version"] = _DISPLAY_POLICY_VERSION
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + rows
        assert _run(LiveMonitorEngine(), cache).est_rate_band is None

    def test_confidence_uses_the_candidates_residuals_once_warm(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + self._candidate_history(
            [0.6, -0.7, 0.65, -0.6, 0.7, -0.65, 0.6, -0.7])
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.confidence == "low" and "校正后 MAE" in vr.confidence_reason

    def test_confidence_reason_does_not_show_the_internal_label(self):
        _pin(CODE, "lab_combo_core")
        vr = _run(LiveMonitorEngine(), _cache())
        assert "记账台" not in vr.confidence_reason and "新估值模型" in vr.confidence_reason

    def test_state_changes_are_logged_once(self, caplog):
        _pin(CODE, "lab_combo_core")
        eng = LiveMonitorEngine()
        with caplog.at_level(logging.INFO, logger="core.engine.monitor"):
            _run(eng, _cache())
            _run(eng, _cache())
            _run(eng, _cache(), prices=_prices(sh000905=None))
            cache = _cache()
            cache[CODE]["strategy"]["anchor"] = "sh000905"      # 换了锚:参数不是为它学的,跟踪型也用不了
            cache[CODE]["candidate_errors"] = {}
            _run(eng, cache, prices=_prices(sh000300=None))
        messages = [r.getMessage() for r in caplog.records if "记账台候选展示" in r.getMessage()]
        assert messages == [
            f"记账台候选展示生效 {CODE}",
            f"记账台候选展示降级 {CODE}: degraded:lab_track_beta:missing_leg:sh000905",
            f"记账台候选展示未生效 {CODE}: params_anchor_mismatch",
        ]

    def test_seed_covers_enabled_model_and_convertible_after_restart(self, monkeypatch):
        from types import SimpleNamespace
        from core import user_store
        from core.engine import quote_stream
        from core.valuation import shadow
        funds = [{"code": CODE}, {"code": "470058"}]
        owner = SimpleNamespace(load_funds_raw_with_status=lambda: (funds, "ok"))
        cache = _cache()
        cache["470058"] = {"strategy": {"algo_id": "INDEX", "anchor": "sh000832"}}
        monkeypatch.setattr(user_store, "iter_user_stores", lambda: [owner])
        monkeypatch.setattr(quote_stream, "load_cache_readonly", lambda: cache)
        monkeypatch.setattr(shadow, "convertible_mix_canary_enabled", lambda code: True)
        _pin(CODE, "lab_combo_core")
        needed = LiveMonitorEngine()._collect_needed_qt_codes(funds, cache)
        qt, _, _ = quote_stream.QuoteStream._build_seed()
        assert {"sh000905", "sz399481"} <= set(needed) <= qt

    def test_collect_needed_quotes_adds_legs_only_when_switched_on(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        fund_list = [{"code": CODE, "name": "x"}]
        assert "sh000905" not in eng._collect_needed_qt_codes(fund_list, cache)
        _pin(CODE, "lab_combo_core")
        assert {"sh000300", "sh000905"} <= set(eng._collect_needed_qt_codes(fund_list, cache))
        assert set(eng._cycle_display_switch) == {CODE}


class TestMeanFundTakenOver:
    def test_bond_fund_on_the_mean_path_becomes_a_real_estimate(self):
        base_cache = _bond_cache()
        base = _run(LiveMonitorEngine(), base_cache, code=BOND, name="测试纯债债券", bond_avg={BOND: 0.02})
        assert base.est_source == "均值" and base.is_today_real is False
        _pin(BOND, "lab_fi_median")
        cache = _bond_cache()
        vr = _run(LiveMonitorEngine(), cache, code=BOND, name="测试纯债债券", bond_avg={BOND: 0.02})
        expected = round(0.012 + 0.5 * 0.1, 4)
        assert vr.est_source == "记账台·固收" and vr.est_rate == pytest.approx(expected)
        assert vr.is_today_real is True and vr.est_rate_raw == pytest.approx(0.02)
        slot = _slot(cache, BOND)
        assert slot["rate"] == pytest.approx(0.02) and slot["source"] == "均值", "均值照常记账"
        assert slot["display_rate"] == pytest.approx(expected)
        assert slot["display_source"] == "记账台·固收"
        assert slot["display_model"]["candidate"] == "lab_fi_median"

    def test_bond_fund_falls_back_to_the_mean_when_a_leg_is_missing(self):
        _pin(BOND, "lab_fi_median")
        cache = _bond_cache()
        vr = _run(LiveMonitorEngine(), cache, prices=_prices(sh511010=None), code=BOND, name="测试纯债债券",
                  bond_avg={BOND: 0.02})
        assert vr.est_source == "均值" and vr.is_today_real is False
        assert "display_model" not in _slot(cache, BOND)


class TestSourceVocabulary:
    def test_candidate_labels_are_known_and_pair_with_current_sources(self):
        for base in shadow_helper.CHAMPION_DISPLAY_BASES:
            assert shadow_helper.known_source_label(base)
            assert shadow_helper.known_source_label(base + "(海外)")
        assert cd.DISPLAY_BASES == shadow_helper.CHAMPION_DISPLAY_BASES
        assert shadow_helper.source_pair_ok("拟合", "记账台·组合")
        assert shadow_helper.source_pair_ok("持仓穿透(海外)", "记账台·跟踪(海外)")
        # v1.16.0:「实时 / 混合」是已退役来源的标签,仍算认得的标签,但不再是现行算法能产出的训练来源
        for retired in ("实时", "实时(降级)", "混合"):
            assert shadow_helper.known_source_label(retired)
            assert not shadow_helper.source_pair_ok(retired, "记账台·跟踪")
        assert shadow_helper.source_pair_ok("均值", "记账台·固收")
        assert shadow_helper.source_pair_ok("拟合(海外)", "记账台·组合(海外)")
        assert not shadow_helper.source_pair_ok("拟合(海外)", "记账台·组合")
        assert not shadow_helper.source_pair_ok("拟合", "记账台·组合(海外)")
        assert not shadow_helper.source_pair_ok("官方", "记账台·组合")
        assert not shadow_helper.source_pair_ok("拟合", "记账台·别的")
        assert not shadow_helper.source_pair_ok(None, "记账台·组合")

    def test_snapshot_with_candidate_display_is_a_valid_runtime_state(self):
        state = {"est_source": "拟合", "display_source": "记账台·组合"}
        assert shadow_helper.holding_runtime_state_allowed({}, state, CODE)
        assert not shadow_helper.holding_runtime_state_allowed(
            {}, {"est_source": "拟合(海外)", "display_source": "记账台·组合"}, CODE)

    def test_slot_copy_is_independent_of_the_engine_state(self):
        _pin(CODE, "lab_combo_core")
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        stamped = _slot(cache)["display_model"]
        clone = copy.deepcopy(stamped)
        stamped["segment"] = 99
        cache2 = _cache()
        _run(LiveMonitorEngine(), cache2)
        assert _slot(cache2)["display_model"] == clone


class TestIdentity:
    def test_identity_names_the_policy_candidate_formula_and_segment(self):
        assert cd.display_identity("display_policy_v4", COMBO_MODEL) == \
            "display_policy_v4+lab.cn.lab_combo_core@lab_combo_core_w120_l30_v1#s1"
        assert cd.display_identity("p", {**COMBO_MODEL, "generation": 9}) == cd.display_identity("p", COMBO_MODEL)
        assert cd.display_identity("p", {**COMBO_MODEL, "segment": 2}) != cd.display_identity("p", COMBO_MODEL)
        assert cd.is_champion_identity(IDENTITY) and not cd.is_champion_identity(_DISPLAY_POLICY_VERSION)
        assert not cd.is_champion_identity(None)

    def test_reopening_the_switch_starts_a_new_identity(self):
        _pin(CODE, "lab_combo_core")
        first = _cache()
        _run(LiveMonitorEngine(), first)
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t2", execute=True)
        _pin(CODE, "lab_combo_core")
        again = _cache()
        _run(LiveMonitorEngine(), again)
        assert _slot(first)["display_policy_version"].endswith("#s1")
        assert _slot(again)["display_policy_version"].endswith("#s3"), "关掉再打开是新的一段,不与上一段拼窗"


class TestLabBaseline:
    """记账台配对时的「对照」始终是现行算法:被接管的日子要换回现行算法本来要展示的值。"""

    def _row(self, **extra):
        return {"date": "2026-10-21", "est_raw": 1.0, "official": 1.25, "diff": -0.25, "source": "拟合",
                "est_display": 1.0, "diff_display": -0.25, "display_source": "拟合",
                "display_status": "recorded", "display_policy_version": _DISPLAY_POLICY_VERSION, **extra}

    def _baselines(self, row):
        from core.candidate_lab import pairing
        return pairing.baselines({CODE: {"error_history": [row]}})[CODE]["2026-10-21"]

    def test_ordinary_rows_are_unchanged(self):
        base = self._baselines(self._row())
        assert base["diff_display"] == -0.25 and base["display_source"] == "拟合"
        assert "display_taken_over" not in base

    def test_taken_over_rows_use_what_the_current_algorithm_would_have_shown(self):
        row = self._row(est_display=1.3, diff_display=0.05, display_source="记账台·组合",
                        display_policy_version=IDENTITY, display_model=dict(COMBO_MODEL),
                        est_display_base=0.7, diff_display_base=-0.55, display_source_base="拟合")
        base = self._baselines(row)
        assert base["display_taken_over"] is True
        assert (base["est_display"], base["diff_display"], base["display_source"]) == (0.7, -0.55, "拟合")
        assert base["diff"] == -0.25 and base["display_policy_version"] == IDENTITY

    @pytest.mark.parametrize("signs", [
        {"display_policy_version": IDENTITY},                                # 只剩身份
        {"display_source": "记账台·组合"},                                    # 只剩标签
        {"display_model": dict(COMBO_MODEL)},                                # 只剩来源证据
        {"display_source": "记账台·组合", "display_policy_version": "invalid"},
    ])
    def test_any_single_sign_of_a_takeover_is_enough(self, signs):
        """Review R1-4:身份、标签、来源证据任一项表明接管过,就不走普通对照分支。"""
        with_base = self._baselines(self._row(est_display=1.3, diff_display=0.05, est_display_base=0.7,
                                              diff_display_base=-0.55, display_source_base="拟合", **signs))
        assert with_base["display_taken_over"] is True and with_base["diff_display"] == -0.55
        without = self._baselines(self._row(est_display=1.3, diff_display=0.05, **signs))
        assert without["display_taken_over"] is True and "diff_display" not in without
        # 留下的那一份「现行算法的值」标签竟是候选的:不可信,同样没有对照
        odd = self._baselines(self._row(est_display=1.3, diff_display=0.05, est_display_base=0.7,
                                        diff_display_base=-0.55, display_source_base="记账台·跟踪", **signs))
        assert "diff_display" not in odd

    def test_taken_over_rows_without_the_base_value_have_no_baseline(self):
        row = self._row(est_display=1.3, diff_display=0.05, display_source="记账台·组合",
                        display_policy_version=IDENTITY, display_model=dict(COMBO_MODEL))
        base = self._baselines(row)
        assert base["display_taken_over"] is True and "diff_display" not in base and "est_display" not in base


class TestNoEstimateAndConstant:
    """合同 3.5:「不估」与「净值恒定型」都由展示开关逐只设定(方案 8.5:类型变化只出建议)。"""

    def _none(self, code=CODE):
        display_switch.change(code, mode="none", since="2026-10-21", updated_at="t", execute=True)

    def test_no_estimate_echoes_the_last_official_value_and_keeps_the_training_path(self):
        base_cache = _cache(actual={"rate": 0.37, "nav": 1.5, "base_nav": 1.4945, "date": HISTORY_END})
        assert _run(LiveMonitorEngine(), base_cache).est_source == "拟合"
        self._none()
        cache = _cache(actual={"rate": 0.37, "nav": 1.5, "base_nav": 1.4945, "date": HISTORY_END})
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "官方" and vr.est_rate == pytest.approx(0.37)
        assert vr.is_today_real is False and vr.est_rate_band is None
        assert float(vr.est_nav) == pytest.approx(1.5), "回显的涨幅已经在最近一次官方净值里,不再乘一次"
        assert vr.effective_date == HISTORY_END.replace("-", "")
        assert (vr.confidence, vr.confidence_reason) == ("low", "已设为不估值,只显示最近一次官方净值")
        assert not any(c.selected for c in vr.candidates)
        slot, base_slot = _slot(cache), _slot(base_cache)
        assert (slot["rate"], slot["source"], slot["candidates"]) == (
            base_slot["rate"], base_slot["source"], base_slot["candidates"]), "训练口径照常记账"
        assert "display_rate" not in slot and "display_model" not in slot, "没有展示过模型值,不盖展示章"
        assert cache[CODE]["candidate_errors"] == base_cache[CODE]["candidate_errors"]

    def test_no_estimate_missing_official_rate_does_not_become_flat(self):
        self._none()
        cache = _cache(actual={"rate": None, "nav": 1.5, "base_nav": 1.4945, "date": HISTORY_END})
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.no_estimate and vr.official_rate_unusable
        assert "display_rate" not in _slot(cache)

    def test_no_estimate_leaves_a_published_official_value_alone(self):
        self._none()
        cache = _cache(actual={"rate": 0.37, "nav": 1.5, "base_nav": 1.4945,
                               "date": f"{SESSION[:4]}-{SESSION[4:6]}-{SESSION[6:]}"})
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "官方" and vr.confidence == "high"

    def test_no_estimate_also_covers_the_mean_path(self):
        self._none(BOND)
        cache = _bond_cache()
        vr = _run(LiveMonitorEngine(), cache, code=BOND, name="测试纯债债券", bond_avg={BOND: 0.02})
        assert vr.est_source == "官方" and vr.est_rate == pytest.approx(0.01) and vr.is_today_real is False
        slot = _slot(cache, BOND)
        assert slot["source"] == "均值" and "display_rate" not in slot

    def test_switching_back_restores_the_current_algorithm(self):
        self._none()
        _run(LiveMonitorEngine(), _cache())
        display_switch.change(CODE, mode="off", since="2026-10-22", updated_at="t2", execute=True)
        vr = _run(LiveMonitorEngine(), _cache())
        assert vr.est_source == "拟合" and vr.is_today_real is True

    def test_constant_candidate_shows_a_flat_value_on_a_money_fund(self):
        _pin(BOND, "lab_constant")
        cache = _bond_cache()
        vr = _run(LiveMonitorEngine(), cache, code=BOND, name="测试货币A", bond_avg={BOND: 0.02})
        assert vr.est_source == "记账台·恒定" and vr.est_rate == 0.0 and vr.is_today_real is True
        slot = _slot(cache, BOND)
        assert (slot["rate"], slot["source"]) == (pytest.approx(0.02), "均值"), "现行算法照常记账"
        assert slot["display_rate"] == 0.0 and slot["display_source"] == "记账台·恒定"
        assert slot["display_model"]["candidate"] == "lab_constant" and slot["display_model"]["generation"] == 0
        assert slot["display_policy_version"].endswith("+lab.cn.lab_constant@lab_constant_v1#s1")
        assert slot["base_display_rate"] == pytest.approx(0.02) and slot["base_display_source"] == "均值"


class TestFrozenOverseasCandidate:
    """港股、美股截面的候选:取记账台收盘后冻结进记录层的预测;隔夜回放带着候选身份。"""

    US_IDENTITY = f"{_DISPLAY_POLICY_VERSION}+lab.us.lab_ov_combo_core@lab_ov_combo_core_w120_l30_v1#s1"
    US_MODEL = {"candidate": "lab_ov_combo_core", "lab": "us", "formula_version": "lab_ov_combo_core_w120_l30_v1",
                "generation": 4, "segment": 1}

    def _batch(self, lab, rate=0.85, target=None, anchor="sh000300"):
        from core.candidate_lab import overseas
        spec = overseas.LABS["us"]
        target = target or f"{SESSION[:4]}-{SESSION[4:6]}-{SESSION[6:]}"
        LabStore(lab, spec.store_name).ledger().append([
            ("batch", {"target_date": target, "captured_at": "t", "contract_digest": overseas.contract_digest(spec),
                       "params": {}}),
            ("fund_prediction", {"code": CODE, "date": target, "status": "eligible", "generation": 4,
                                 "anchor": anchor, "preds": {"lab_ov_combo_core": rate}, "skipped": {}}),
        ], now=CREATED)
        cd.reset_cache()

    def _overseas_run(self, eng, cache, **patches):
        with patch.object(eng, "_detect_overseas", return_value=True):
            if not patches:
                return _run(eng, cache)
            with patch.multiple(eng, **patches):
                return _run(eng, cache)

    @pytest.mark.parametrize("frozen", [0.70, 0.0])
    def test_us_champion_is_independent_of_raw_reference(self, lab, monkeypatch, frozen):
        """真实跟随开关 + 冻结账本。收盘后同一笔人民币预测贯穿估值、金额、展示证据。"""
        from decimal import Decimal

        from core.timeutil import clock_override
        from core.valuation import champion, display_evidence
        from web.services import api_service, daily_pnl_service

        now = datetime(2026, 10, 22, 0, 30, tzinfo=timezone.utc)
        monkeypatch.setattr(monitor_module, "_bjt_now_aware", lambda: now)
        monkeypatch.setenv("FC_FX_FALLBACK", "1")
        state = champion_state.empty_payload()
        state["funds"][CODE] = dict(champion.empty_fund("us"), champion="lab_ov_combo_core", since="2026-10-19")
        champion_state.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        champion_state.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        champion_state.reset_cache()
        display_switch.change(CODE, mode="champion", since="2026-10-20", updated_at="t", execute=True)
        self._batch(lab, rate=frozen, anchor="usIXIC")
        cache = _cache()
        entry = cache[CODE]
        entry["strategy"]["anchor"] = "usIXIC"
        name = "合成纳斯达克指数(QDII)"
        with clock_override(now):
            vr = _run(LiveMonitorEngine(), cache, prices={"usIXIC": _quote(1.0, time="1600")}, name=name)
            slot = _slot(cache)
            assert slot["rate"] == 1.0 and slot["learning_block"] == "fx_neutral_reference"
            assert slot["display_rate"] == vr.est_rate == frozen
            row = dict(code=CODE, name=name, region="US", anchor_code="usIXIC", actual=entry["actual"],
                       is_today_real=vr.is_today_real, est_rate=vr.est_rate, est_source=vr.est_source,
                       display_identity=vr.display_identity)
            item = dict(code=CODE, name=name, shares="100")
            funds, captures, _ = api_service.project_valuation({"results": [row]}, cache, [item])
            shown = funds[0]
            assert shown["est_rate"] == frozen
            assert shown["est_source"] == "记账台·组合(海外)"
            assert shown["est_nav"] == Decimal("1.5") * (1 + Decimal(str(frozen)) / 100)
            assert captures[0]["_display_identity"] == self.US_IDENTITY
            detail = shown["est_accumulation"]
            assert not detail["reference"] and not detail["fx_unknown_sessions"] and not detail["fx_modes"]
            assert "缺汇率" not in shown["confidence_reason"]
            pnl = daily_pnl_service._compute_position_daily_pnl(
                CODE, cache, row, "20261022", Decimal("100"), Decimal("1.5"), Decimal("150"),
                Decimal("150"), name=name, closed_session=SESSION, inflight_session=None,
            )
            assert pnl["preview_daily_pnl"] == Decimal("1.5") * Decimal(str(frozen))
            assert slot["learning_block"] == "fx_neutral_reference"
            # 官净到达后，原算法仍只进诊断，展示账本按实际看到的候选单独配对。
            monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", lab / "display_evidence.json")
            policy = _DISPLAY_POLICY_VERSION
            assert display_evidence.record_display_batch(captures, display_policy_version=policy)
            unverified = copy.deepcopy(cache)
            unverified[CODE]["pending_estimates"][SESSION]["display_model"]["segment"] += 1
            funds, captures, _ = api_service.project_valuation({"results": [row]}, unverified, [item])
            assert funds[0]["est_rate"] == 1.0 and funds[0]["est_accumulation"]["reference"]
            assert "_display_identity" not in captures[0]
            assert display_evidence.record_display_batch(captures, display_policy_version=policy)
            before = copy.deepcopy(entry["error_history"])
            act = {"date": "2026-10-21", "rate": 1.2, "nav": 1.518, "base_nav": 1.5}
            assert LiveMonitorEngine.pair_official(entry, code=CODE, name=name, act=act) == []
            assert entry["error_history"] == before
            assert entry["multi_session_diag"][-1]["block"] == "fx_neutral_reference"
            entry["actual"] = act
            official = dict(row, actual=act, est_source="官方", est_rate=1.2, is_today_real=True)
            _, settled, blocked = api_service.project_valuation({"results": [official]}, cache, [item])
            assert display_evidence.record_display_batch(
                settled, display_policy_version=policy, incomparable_dates=blocked)
            ledger = display_evidence.load_display_evidence()
            assert [(r["display_policy_version"], r["estimate"], r["diff"])
                    for r in ledger["history"].get(CODE, [])] == [(self.US_IDENTITY, frozen, round(frozen - 1.2, 4))]
            assert ledger["diagnostics"][CODE][-1]["display_policy_version"] == policy
            assert ledger["diagnostics"][CODE][-1]["block"] == "fx_neutral_reference"

    @pytest.mark.parametrize("previous", ["20261030", "20261102"], ids=["disclosure-gap", "adjacent"])
    def test_us_champion_display_pairing_checks_private_disclosure_window(self, lab, monkeypatch, previous):
        """监控行对外剥离官净窗口，展示账本仍须区分单场预测和跨披露涨幅。"""
        from core.timeutil import clock_override
        from core.valuation import display_evidence
        from web.services import api_service

        now = datetime(2026, 11, 4, 0, 30, tzinfo=timezone.utc)
        monkeypatch.setattr(monitor_module, "_bjt_now_aware", lambda: now)
        monkeypatch.setenv("FC_FX_FALLBACK", "1")
        monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", lab / "display_evidence.json")
        monkeypatch.setattr(display_evidence, "_LAST_SEEN", {})
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        self._batch(lab, rate=.70, target="2026-11-03", anchor="usIXIC")
        item = dict(code=CODE, name="合成纳斯达克指数(QDII)", shares="100", cost="150")
        cache = _cache()
        entry = cache[CODE]
        entry["strategy"]["anchor"] = "usIXIC"
        prior_day = datetime.strptime(previous, "%Y%m%d").date().isoformat()
        entry["actual"] = {"date": prior_day, "nav": 1.5, "base_nav": 1.5, "rate": 0.0}
        prices = {"usIXIC": _quote(1.0, date="20261103", time="1600")}
        eng = LiveMonitorEngine()

        def visit():
            row = eng._estimate_fund(item, cache, prices, {}, "20261103", set(), fx_rates={})
            assert "official_window" not in row["actual"]
            funds, captures, blocked = api_service.project_valuation({"results": [row]}, cache, [item])
            assert "official_window" not in funds[0]["actual"]
            assert "_us_display_label" not in funds[0] and "official_window" not in captures[0]["actual"]
            if entry["actual"]["date"] == "2026-11-03":
                expected = "official_nav_gap" if previous == "20261030" else "ok"
                assert captures[0]["_us_display_label"] == {"day": "20261103", "verdict": expected}
            assert api_service.record_valuation_evidence(captures, blocked, scope="test")["persisted"]
            return funds[0]

        with clock_override(now):
            assert visit()["est_rate"] == .70
            pending = display_evidence.load_display_evidence()["pending"][CODE]["20261103"]
            assert self.US_IDENTITY in pending
            entry["actual"] = {"date": "2026-11-03", "nav": 1.518, "base_nav": 1.5, "rate": 1.2,
                               "official_window": {previous: 0.0, "20261103": 1.2}}
            assert visit()["actual"]["rate"] == 1.2
            assert entry["actual"]["official_window"] == {previous: 0.0, "20261103": 1.2}

        ledger = display_evidence.load_display_evidence()
        history = ledger["history"].get(CODE, [])
        if previous == "20261030":
            assert not history
            assert any(row["date"] == "20261103" and row["display_policy_version"] == self.US_IDENTITY
                       and row["block"] == "official_nav_gap" for row in ledger["diagnostics"][CODE])
        else:
            assert [(r["date"], r["display_policy_version"], r["estimate"], r["official"], r["diff"])
                    for r in history] == [("2026-11-03", self.US_IDENTITY, .70, 1.2, -.5)]

    def test_frozen_prediction_takes_over_after_the_capture(self, lab):
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        eng = LiveMonitorEngine()
        before = self._overseas_run(eng, _cache())
        assert before.est_source == "拟合(海外)", "还没有这一场的采样:沿用现行算法"
        assert eng._champion_state[CODE] == "no_frozen_batch:no_ledger"
        self._batch(lab)
        cache = _cache()
        vr = self._overseas_run(eng, cache)
        assert vr.est_source == "记账台·组合(海外)" and vr.est_rate == pytest.approx(0.85)
        assert vr.fx_adjustment_pp == 0.0 and vr.fx_pair is None, "候选的值已经是人民币口径"
        slot = _slot(cache)
        assert slot["source"] == "拟合(海外)" and slot["display_source"] == "记账台·组合(海外)"
        assert slot["display_model"] == self.US_MODEL and slot["display_policy_version"] == self.US_IDENTITY
        assert slot["base_display_source"] == "拟合(海外)"
        assert champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)
        assert [(c.method, c.selected) for c in vr.candidates][-1] == ("lab_ov_combo_core", True)

    def test_unreadable_ledger_does_not_replace_the_frozen_prediction(self, lab, monkeypatch):
        """Review P1:美股截面读不到记录的那一遍。同一个进程读准过这一批 → 接着用;换了进程 → 沿用槽里上一遍盖下
        的章(海外基金的标签带海外后缀);槽里没有章才沿用现行算法。"""
        from core.candidate_lab import overseas
        from core.candidate_lab.chainlog import ChainError
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        self._batch(lab)
        cache, eng = _cache(), LiveMonitorEngine()
        assert self._overseas_run(eng, cache).est_rate == pytest.approx(0.85)
        LabStore(lab, overseas.LABS["us"].store_name).ledger().append(
            [("nav_obs", {"rows": []})], now=CREATED + timedelta(hours=1))          # 记录有了追加,要重读

        def failing(lab_name, ledger):
            raise ChainError("head 读不出")

        monkeypatch.setattr(cd, "_read_latest_batch", failing)
        vr = self._overseas_run(eng, cache)
        assert vr.est_source == "记账台·组合(海外)" and vr.est_rate == pytest.approx(0.85)
        assert eng._champion_state[CODE] == "active", "这个进程读准过这一批"
        cd.reset_cache()                                               # 换进程
        eng = LiveMonitorEngine()
        vr = self._overseas_run(eng, cache)
        assert vr.est_source == "记账台·组合(海外)" and vr.est_rate == pytest.approx(0.85)
        assert eng._champion_state[CODE] == cd.REASON_HELD
        slot = _slot(cache)
        assert slot["display_model"] == self.US_MODEL and slot["display_policy_version"] == self.US_IDENTITY
        assert slot["display_rate"] == pytest.approx(0.85) and slot["display_source"] == "记账台·组合(海外)"
        vr = self._overseas_run(eng, _cache())                         # 槽里没有章
        assert vr.est_source == "拟合(海外)" and eng._champion_state[CODE] == "no_frozen_batch:unreadable:ChainError"

    def test_post_capture_refresh_preserves_prior_day_when_domestic_quote_rolls(self, lab, monkeypatch):
        """境内代理锚与美股预测同日才接管。次日开盘后仍用昨晨的展示章对账。"""
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        self._batch(lab, target="2026-10-20")
        eng, cache = LiveMonitorEngine(), _cache()
        zone = timezone(timedelta(hours=8))
        now = datetime(2026, 10, 22, 4, 2, tzinfo=zone)
        monkeypatch.setattr(monitor_module, "_bjt_now_aware", lambda: now)
        assert self._overseas_run(eng, cache).est_source == "拟合(海外)"
        self._batch(lab)
        now = now.replace(minute=37)
        assert self._overseas_run(eng, cache).est_rate == pytest.approx(0.85)
        assert _slot(cache)["display_policy_version"] == self.US_IDENTITY
        now = now.replace(hour=9, minute=35)
        with patch.object(eng, "_detect_overseas", return_value=True):
            _run(eng, cache, prices=_prices(sh000300={"date": "20261022"}))
        assert eng._champion_state[CODE] == "frozen_batch_other_day"
        assert _slot(cache)["display_model"] == self.US_MODEL
        assert _slot(cache)["display_rate"] == pytest.approx(0.85)
        assert "display_model" not in cache[CODE]["pending_estimates"]["20261022"]

    def test_a_batch_for_another_day_is_not_used(self, lab):
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        self._batch(lab, target="2026-10-20")
        eng = LiveMonitorEngine()
        vr = self._overseas_run(eng, _cache())
        assert vr.est_source == "拟合(海外)" and eng._champion_state[CODE] == "frozen_batch_other_day"

    def test_evening_carry_replays_the_candidate_with_its_identity(self, lab):
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        self._batch(lab)
        eng = LiveMonitorEngine()
        cache = _cache()
        self._overseas_run(eng, cache, _us_has_today_quote=lambda prices: False, _us_in_session=lambda: False)
        carry = cache[CODE]["intraday_carry"]
        assert carry["display_source"] == "记账台·组合(海外)" and carry["display_model"] == self.US_MODEL
        assert carry["display_policy_version"] == _DISPLAY_POLICY_VERSION, "快照的版本闸仍按全局版本"
        assert carry["base_display_source"] == "拟合(海外)"
        # 晚间冻结窗口:记录层里最近一批已经是下一场的,本轮现算不出候选值;页面回放白天那一笔——
        # 连同候选的来源证据与身份
        self._batch(lab, rate=0.1, target="2026-10-22")
        slot = _slot(cache)
        for key in ("display_model", "display_policy_version", "base_display_rate", "base_display_source"):
            slot.pop(key, None)
        vr = self._overseas_run(eng, cache, _is_overnight_carry_window=lambda *a, **k: True)
        assert vr.est_source == "记账台·组合(海外)" and vr.est_rate == pytest.approx(0.85)
        slot = _slot(cache)
        assert slot["display_model"] == self.US_MODEL and slot["display_policy_version"] == self.US_IDENTITY
        assert slot["base_display_source"] == "拟合(海外)"

    def test_carry_is_dropped_when_the_switch_no_longer_points_at_that_candidate(self, lab):
        _pin(CODE, "lab_ov_combo_core", lab_name="us")
        self._batch(lab)
        eng = LiveMonitorEngine()
        cache = _cache()
        self._overseas_run(eng, cache, _us_has_today_quote=lambda prices: False, _us_in_session=lambda: False)
        _pin(CODE, "lab_ov_track_unit", lab_name="us")           # 换了锁定的候选 = 新的一段
        vr = self._overseas_run(eng, cache, _is_overnight_carry_window=lambda *a, **k: True)
        assert not vr.est_source.startswith("记账台·组合"), "旧快照不回放,回落本轮路径"


class TestCycleContext:
    """Review R1-1:展示开关与选定的候选属于「这一轮」,并发的另一轮、覆盖层重算都不能改它。"""

    FUNDS = [{"code": CODE, "name": "x"}]

    def test_a_nested_cycle_does_not_change_the_outer_selection(self):
        _pin(CODE, "lab_combo_core")
        eng = LiveMonitorEngine()
        with eng.cycle_scope():
            eng._collect_needed_qt_codes(self.FUNDS, _cache())
            before = eng._champion_choice(CODE)
            assert before is not None and before.candidate == "lab_combo_core"
            with eng.cycle_scope():
                display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t4", execute=True)
                eng._collect_needed_qt_codes(self.FUNDS, _cache())
                assert eng._champion_choice(CODE) is None
            assert eng._champion_choice(CODE) == before, "外层那一轮的选择不随里层重读开关而变"

    def test_overlay_recomputes_with_the_selection_of_its_base_cycle(self):
        _pin(CODE, "lab_combo_core")
        eng = LiveMonitorEngine()
        with eng.cycle_scope():
            eng._collect_needed_qt_codes(self.FUNDS, _cache())
            seed = eng.cycle_state_snapshot()
        assert {"display_switch", "display_choices"} <= set(seed)
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t4", execute=True)
        other = LiveMonitorEngine()
        with other.cycle_scope(seed):
            vr = _run(other, _cache())
        assert vr.est_source == "记账台·组合" and vr.est_rate == pytest.approx(COMBO), \
            "覆盖层拿基底那一轮的 seed 重算:选择与基底一致,不因开关文件后来变了而换回现行算法"
        assert _run(LiveMonitorEngine(), _cache()).est_source == "拟合", "新的一轮按新开关"

    def test_champion_state_change_mid_cycle_is_not_picked_up(self, lab):
        display_switch.change(CODE, mode="champion", since="2026-10-21", updated_at="t", execute=True)
        eng = LiveMonitorEngine()
        with eng.cycle_scope():
            eng._collect_needed_qt_codes(self.FUNDS, _cache())
            assert eng._champion_choice(CODE) is None, "还没有冠军"
            with patch.object(cd, "champion_for", return_value=("cn", "lab_combo_core")):
                assert eng._champion_choice(CODE) is None, "这一轮已经定了:途中出现的冠军下一轮才生效"


class TestPreservedSlot:
    """Review R1-2:保留槽的轮次,展示章、页面上的值、展示账本的身份三者一致。

    v1.16.0:新版本自己写的槽会被保留的情形只有两种——持仓穿透终态章、汇率保底轮(各有专门的测试);原来的
    「盘后降级覆盖守门」只对旧版本留在盘上、带着 gsz / hybrid 候选的槽还会命中(tests/test_pending_slot_guard.py)。
    这里借「终态章允许保留」这一个判断把后面的轮次变成保留轮,并让那几轮的拟合值
    变成 9.9:槽里的训练口径仍是第一轮的,就证明槽确实被保留;测的是保留轮里盖章逻辑本身。"""

    NOW = datetime(2026, 10, 21, 7, 20, tzinfo=timezone.utc)       # 北京时间 15:20
    TRACK_IDENTITY = f"{_DISPLAY_POLICY_VERSION}+lab.cn.lab_track_beta@lab_track_beta_w120_l10_v1#s1"

    def _go(self, eng, cache, first=False):
        naive = self.NOW.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(monitor_module, "_bjt_now_aware", return_value=self.NOW))
            stack.enter_context(patch.object(monitor_module, "_now_bjt", return_value=naive))
            stack.enter_context(patch.object(eng, "_anchor_traded_today", return_value=True))
            if not first:
                stack.enter_context(patch.object(LiveMonitorEngine, "_terminal_holding_slot_allowed",
                                                 return_value=True))
                stack.enter_context(patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=9.9))
            return eng.estimate_one(
                CODE, "测试沪深300指数", cache, prices=_prices(), bond_avg={},
                max_price_date=SESSION, is_overseas_keys=set(), has_position=True, fx_rates={})

    def _full_round_then_preserved(self, cache, eng):
        """先正常跑一轮写下槽;之后的 `_go` 都是保留轮。"""
        first = self._go(eng, cache, first=True)
        kept = copy.deepcopy(_slot(cache))
        assert kept["candidates"] == {"fit": pytest.approx(1.0)} and kept["rate"] == pytest.approx(1.0)
        return first, kept

    def test_switching_candidates_restamps_the_slot_with_the_one_on_the_page(self):
        _pin(CODE, "lab_track_beta")
        cache, eng = _cache(), LiveMonitorEngine()
        first, kept = self._full_round_then_preserved(cache, eng)
        assert first.est_source == "记账台·跟踪" and kept["display_policy_version"] == self.TRACK_IDENTITY
        _pin(CODE, "lab_combo_core")                               # 换了锁定的候选 = 第 2 段
        second = self._go(eng, cache)
        slot = _slot(cache)
        assert slot["candidates"] == kept["candidates"] and slot["rate"] == kept["rate"], "训练口径的槽确实被保留"
        combo_identity = IDENTITY.replace("#s1", "#s2")
        assert second.est_source == "记账台·组合" and second.display_identity == combo_identity
        assert slot["display_rate"] == pytest.approx(COMBO) and slot["display_source"] == "记账台·组合"
        assert slot["display_policy_version"] == combo_identity
        assert slot["display_model"] == {**COMBO_MODEL, "segment": 2}
        assert (slot["base_display_rate"], slot["base_display_source"]) == (
            kept["base_display_rate"], kept["base_display_source"]), "现行算法那一份沿用保留槽里原先留下的"
        assert champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)

    def test_switching_off_restores_the_current_algorithms_stamp(self):
        _pin(CODE, "lab_track_beta")
        cache, eng = _cache(), LiveMonitorEngine()
        _first, kept = self._full_round_then_preserved(cache, eng)
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t3", execute=True)
        third = self._go(eng, cache)
        slot = _slot(cache)
        assert not cd.is_champion_source(third.est_source) and third.display_identity is None
        assert slot["candidates"] == kept["candidates"]
        assert slot["display_policy_version"] == _DISPLAY_POLICY_VERSION
        assert (slot["display_rate"], slot["display_source"]) == (
            kept["base_display_rate"], kept["base_display_source"]), "退回保留槽里现行算法原先的那一章"
        assert not any(key in slot for key in ("display_model", "base_display_rate", "base_display_source"))
        assert slot["display_status"] == "recorded"

    def test_a_candidate_stamp_without_its_base_is_removed_not_guessed(self):
        _pin(CODE, "lab_track_beta")
        cache, eng = _cache(), LiveMonitorEngine()
        self._full_round_then_preserved(cache, eng)
        for key in ("base_display_rate", "base_display_source"):
            _slot(cache).pop(key)
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t3", execute=True)
        self._go(eng, cache)
        slot = _slot(cache)
        assert "display_rate" not in slot and "display_source" not in slot and "display_model" not in slot
        assert slot["display_policy_version"] == _DISPLAY_POLICY_VERSION
        assert slot["display_status"] == "unattributed"

    def test_takeover_starting_on_a_preserved_slot_keeps_the_earlier_stamp_as_the_base(self):
        cache, eng = _cache(), LiveMonitorEngine()
        first, kept = self._full_round_then_preserved(cache, eng)
        assert not cd.is_champion_source(first.est_source)
        _pin(CODE, "lab_combo_core")
        second = self._go(eng, cache)
        slot = _slot(cache)
        assert second.est_source == "记账台·组合" and slot["display_policy_version"] == IDENTITY
        assert (slot["base_display_rate"], slot["base_display_source"]) == (
            kept["display_rate"], kept["display_source"]), "保留槽里现行算法原先的展示章就是「本来要展示的值」(不是本轮的 9.9)"

    def test_ordinary_preserved_rounds_are_untouched(self):
        cache, eng = _cache(), LiveMonitorEngine()
        _first, kept = self._full_round_then_preserved(cache, eng)
        self._go(eng, cache)
        assert _slot(cache) == kept, "没有候选章的保留槽:与改之前一样原样保留"


class TestCandidateMaturity:
    """Review R1-13:候选接管时,「验证够不够」看候选自己在这一段里展示过几天。"""

    def test_cold_start_follows_the_candidates_own_display_samples(self):
        _pin(CODE, "lab_combo_core")
        fresh = _run(LiveMonitorEngine(), _cache())
        assert fresh.error_history_n == 0, "现行算法有 12 条历史也不算数"
        assert fresh.confidence == "low" and "验证" in fresh.confidence_reason
        cache = _cache()
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + TestSwitchOn()._candidate_history(
            [0.05, -0.04, 0.06, -0.05, 0.03, -0.02])
        seasoned = _run(LiveMonitorEngine(), cache)
        assert seasoned.error_history_n == 6 and seasoned.confidence == "medium"

    def test_etf_guard_falls_back_under_the_actual_base_identity(self, lab):
        from core.candidate_lab import capture, contract

        _pin(CODE, "lab_track_unit")
        anchor = "sh999902"
        prior = {"target_date": HISTORY_END, "session": f"cn:{HISTORY_END}",
                 "contract_digest": contract.contract_digest(),
                 "quotes": {anchor: _quote(0.0, date="20261020", time="1500", sec_type="ETF")}}
        LabStore(lab).ledger().append([("batch", prior)], now=CREATED)
        cache = _cache()
        cache[CODE]["strategy"]["anchor"] = anchor
        prices = {anchor: _quote(0.0, price=3.97, time="1000", etf_prev_close=3.97, iopv=3.97, ref_nav=3.97)}
        assert cd.is_champion_source(_run(LiveMonitorEngine(), cache, prices).est_source)
        assert _slot(cache)["display_model"]["candidate"] == "lab_track_unit"

        # 参考基准异常时，展示和待配记录都只留下原算法的身份与数值。
        prices[anchor]["ref_nav"] = 4.0
        cd.reset_cache()
        eng = LiveMonitorEngine()
        vr = _run(eng, cache, prices)
        assert eng._champion_state[CODE] == capture.ETF_BASIS_GUARD
        assert vr.est_source == _slot(cache)["display_source"] == "拟合"
        assert vr.est_rate == _slot(cache)["display_rate"] == 0.0
        assert _slot(cache)["display_policy_version"] == _DISPLAY_POLICY_VERSION
        assert "display_model" not in _slot(cache)

    def test_tracking_keeps_band_and_maturity_from_before_the_etf_guard(self):
        _pin(CODE, "lab_track_beta")
        model = {**COMBO_MODEL, "candidate": "lab_track_beta", "formula_version": "lab_track_beta_w120_l10_v1"}
        identity = f"{_DISPLAY_POLICY_VERSION}+lab.cn.lab_track_beta@lab_track_beta_w120_l10_v1#s1"
        rows = TestSwitchOn()._candidate_history([0.05, -0.04, 0.06, -0.05] * 3, model=model)
        for row in rows:
            row.update(display_policy_version=identity, display_source="记账台·跟踪")
        cache = _cache(error_history=rows)
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.error_history_n == 12 and vr.confidence != "low"
        assert vr.est_rate_band_source.startswith("champion_resid")
        assert _slot(cache)["display_policy_version"] == identity

    def test_the_current_algorithm_keeps_its_own_count(self):
        assert _run(LiveMonitorEngine(), _cache()).error_history_n == 12


class TestEvidenceLedgerKeepsRecordingTheCurrentAlgorithm:
    """证据账本记的是现行算法:候选接管展示的轮次,现行候选的「是否中选」仍按现行算法自己的选择记。"""

    def _selected(self, eng):
        return {row["candidate"]: row["selected"] for _code, row in eng._cycle_replay_observations
                if row.get("candidate") == "fit"}

    def test_selected_flag_follows_the_current_algorithms_own_choice(self):
        plain = LiveMonitorEngine()
        with plain.cycle_scope():
            plain._cycle_known_official_dates = {}
            _run(plain, _cache())
            before = self._selected(plain)
        assert before == {"fit": True}
        _pin(CODE, "lab_combo_core")
        taken = LiveMonitorEngine()
        with taken.cycle_scope():
            taken._cycle_known_official_dates = {}
            vr = _run(taken, _cache())
            after = self._selected(taken)
            versions = {row["display_policy_version"] for _code, row in taken._cycle_replay_observations}
        assert vr.est_source == "记账台·组合" and not any(c.selected for c in vr.candidates if c.method == "fit")
        assert after == before, "页面换成了候选,这本账里现行算法的选择照旧"
        assert versions == {_DISPLAY_POLICY_VERSION}, "这本账的展示版本轴恒为全局版本"



class TestNoEstimateDownstream:
    """Review 第二轮 P1-1:「不估」要一直传到下游——今日已有盘中快照、海外待配对槽里有模型值,下游也只回显官方。"""

    ITEM = {"code": CODE, "name": "测试沪深300指数", "shares": 100, "cost": 150}

    def _row(self, eng, cache):
        with patch.object(eng, "_anchor_traded_today", return_value=True):
            return eng._estimate_fund(dict(self.ITEM), cache, _prices(), {}, SESSION, set(), {})

    def _pnl(self, cache, row):
        from decimal import Decimal
        from web.services import daily_pnl_service as pnl
        return pnl._compute_position_daily_pnl(CODE, cache, row, SESSION, Decimal(100), Decimal("1.5"),
                                               Decimal(150), Decimal(150), name=self.ITEM["name"])

    def _with_morning_snapshot(self):
        eng = LiveMonitorEngine()
        cache = _cache(actual={"rate": 0.37, "nav": 1.5, "base_nav": 1.4945, "date": HISTORY_END})
        first = self._row(eng, cache)
        assert first["no_estimate"] is False and first["est_source"] == "拟合"
        cache[CODE]["intraday_pnl_snapshot"] = LiveMonitorEngine._build_intraday_pnl_snapshot(cache[CODE], first, SESSION)
        return eng, cache, first

    def test_the_engine_row_carries_the_no_estimate_mark(self):
        eng, cache, first = self._with_morning_snapshot()
        assert self._pnl(cache, first)["estimated_daily_pnl_status"] == "locked_intraday", "对照:没设不估时用盘中快照"
        display_switch.change(CODE, mode="none", since="2026-10-21", updated_at="t", execute=True)
        row = self._row(eng, cache)
        assert row["no_estimate"] is True and row["est_source"] == "官方" and row["is_today_real"] is False
        out = self._pnl(cache, row)
        assert out["estimated_daily_pnl_status"] == "echo_official", "不再拿早上的盘中快照当今日预估"
        assert out["estimated_daily_pnl_source"] == "官方"
        assert cache[CODE]["intraday_pnl_snapshot"]["est_source"] == "拟合", "快照本身不删(训练与配对不受影响)"

    def test_overseas_echo_does_not_bring_back_the_model_value_in_the_slot(self):
        from web.services import api_service as api
        eng, cache, _first = self._with_morning_snapshot()
        display_switch.change(CODE, mode="none", since="2026-10-21", updated_at="t", execute=True)
        row = dict(self._row(eng, cache), name="测试纳斯达克100(QDII)", anchor_code="sh513100")
        ov_cache = copy.deepcopy(cache)
        ov_cache[CODE]["strategy"]["anchor"] = "sh513100"
        ov_cache[CODE]["pending_estimates"][SESSION] = {
            "rate": 1.2, "source": "拟合(海外)", "display_rate": 1.2, "display_source": "拟合(海外)",
            "display_policy_version": _DISPLAY_POLICY_VERSION, "display_status": "recorded",
            "nav_date": SESSION, "key_shifted": False,
        }
        now = datetime(2026, 10, 21, 7, 20, tzinfo=timezone.utc)
        with patch.object(api, "today_bjt", return_value=now.date()), \
                patch.object(api.nav_alignment, "last_closed_us_session", return_value=SESSION), \
                patch.object(api.nav_alignment, "us_session_in_progress", return_value=None):
            projected, _captures, _ = api.project_valuation({"results": [row]}, ov_cache, [dict(self.ITEM)])
            plain, _c, _ = api.project_valuation({"results": [dict(row, no_estimate=False)]}, ov_cache,
                                                 [dict(self.ITEM)])
        assert plain[0]["est_source"] == "拟合(海外)", "对照:没设不估时海外回显取槽里的估值"
        assert projected[0]["est_source"] == "官方" and projected[0]["est_rate"] == pytest.approx(0.37)

        assert projected[0]["confidence"] == "low" and "不估值" in projected[0]["confidence_reason"]

    def test_overnight_echo_rejects_a_rate_that_contradicts_nav(self):
        from web.services.daily_pnl_service import echo_valuation_override
        act = {"date": "2026-10-19", "base_date": "2026-10-16", "nav": 1.01,
               "base_nav": 1, "nav_event": False, "rate": -9.0}
        row = {"name": "模拟纳斯达克100", "code": "990001", "is_today_real": False}
        override = echo_valuation_override({"actual": act, "strategy": {"anchor": "usIXIC"}}, row,
                                           "20261021", code="990001")
        assert override["est_rate"] is None and override["est_rate_raw"] is None
        assert override["est_nav"] == 1.01 and override["confidence"] == "low"

    def test_disclosure_preview_has_no_estimate_for_the_fund(self):
        from web.services import disclosure_preview_service as preview
        entry = _cache()[CODE]
        entry["pending_estimates"] = {SESSION: {
            "rate": 0.5, "source": "拟合", "nav_date": SESSION, "display_rate": 0.5, "display_source": "拟合",
            "display_policy_version": _DISPLAY_POLICY_VERSION, "display_status": "recorded"}}
        item = {**self.ITEM, "shares": "100"}
        args = ("2026-10-21", datetime(2026, 10, 21, 20, 0), "20261020")
        assert preview._estimate(item, None, entry, {}, *args) is not None, "对照:没设不估时按早先的展示章估"
        assert preview._estimate(item, None, entry, {"no_estimate": True}, *args) is None


class TestHoldingTakeover:
    """Review 第二轮 P1-2:持仓穿透基金被候选接管时,训练槽的终态章与校准来源证据仍按现行算法写;
    下一轮持仓报价缺失时,训练槽照样受终态章保护。展示章照常是候选的。"""

    MODEL = {"candidate": "lab_ov_combo_core", "lab": "us", "formula_version": "lab_ov_combo_core_w120_l30_v1",
             "generation": 4, "segment": 1}

    def _two_rounds(self, code, taken):
        from core.valuation import evidence_ledger
        from tests import test_holding_amp_live as hf
        from tests import test_holding_shadow_wiring as hw
        pick = cd.Choice("us", self.MODEL["candidate"], "combination", self.MODEL["formula_version"], 1, "pin")
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {code: hf._rows()}
        cache = hf._cache(code)
        cache[code]["actual"]["date"] = "2026-05-07"
        if code == "017730":
            hf._seed_amp_canary_evidence(cache)
        else:
            hw._seed_selection_evidence(cache, code, n=10)
        with patch.object(eng, "_champion_choice", return_value=pick if taken else None), \
                patch.object(cd, "display_value", return_value=(0.85, "", dict(self.MODEL))), \
                patch.object(eng, "_replay_capture_phase",
                             return_value=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED):
            vr = hf._run(eng, cache, code)
        first = copy.deepcopy(cache[code]["pending_estimates"][vr.effective_date])
        eng._cycle_holding_map = {}                               # 下一轮:持仓报价取不到,只剩拟合
        with patch.object(eng, "_champion_choice", return_value=None):
            hf._run(eng, cache, code)
        return vr, first, cache[code]["pending_estimates"][vr.effective_date]

    @staticmethod
    def _training(slot):
        out = {key: slot.get(key) for key in ("rate", "source", "candidates", *monitor_module._HOLDING_AMP_PROVENANCE_FIELDS)}
        terminal = dict(slot.get("terminal_selection") or {})
        terminal.pop("captured_at", None)
        return {**out, "terminal_selection": terminal}

    @pytest.mark.parametrize("code", ["017730", "018229", "270023"])
    def test_training_slot_and_terminal_protection_are_unchanged(self, code, monkeypatch):
        from tests.valuation_fixtures import fx_at_session
        from tests import test_holding_amp_live as hf
        for key in ("FC_MODEL_SHADOW", "FC_HOLDING_CANDIDATE", "FC_HOLDING_AMP", "FC_HOLDING_AMP_017730"):
            monkeypatch.setenv(key, "1")
        with fx_at_session(hf.FX, "20260508"):
            _base_vr, base_first, base_next = self._two_rounds(code, taken=False)
            vr, first, after = self._two_rounds(code, taken=True)
        assert base_first["source"].startswith("持仓穿透") and base_first.get("terminal_selection"), "对照组走的是持仓穿透终态"
        assert self._training(first) == self._training(base_first), "训练槽与没接管时逐项相同"
        assert vr.est_source == "记账台·组合(海外)"
        assert first["display_source"] == "记账台·组合(海外)" and first["display_rate"] == pytest.approx(0.85)
        assert first["display_model"] == self.MODEL
        assert first["display_policy_version"] == champion_model.display_identity(_DISPLAY_POLICY_VERSION, self.MODEL)
        assert first["base_display_source"] == base_first["display_source"]
        assert first["base_display_rate"] == pytest.approx(base_first["display_rate"])
        assert (after["rate"], after["source"]) == (base_next["rate"], base_next["source"]), "下一轮仍受终态章保护"


class TestSnapshotAfterTakeover:
    """候选接管轮的盘中快照:值与标签是页面上的(今日预估用),`method` 按快照自己的标签取。

    v1.16.0:此前另存 `guard_source` / `guard_method` 给盘后失真守门认来源;守门随盘中估值 GSZ 清理删除,
    这两个键不再写。引擎仍如实报出「现行算法本来要展示的标签」(展示章、隔夜回放还要用)。"""

    DAY = SESSION
    BASE = {"est_rate": -2.303, "est_rate_raw": -2.303, "est_source": "拟合", "effective_date": SESSION,
            "daily_est_pnl": -3.4545}
    TAKEN = {**BASE, "est_rate": -1.3, "est_source": "记账台·组合", "display_identity": IDENTITY,
             "daily_est_pnl": -1.95, "base_display_source": "拟合"}

    def test_takeover_snapshot_keeps_the_page_value_and_stores_no_guard_identity(self):
        base_snap = LiveMonitorEngine._build_intraday_pnl_snapshot({}, self.BASE, self.DAY)
        snap = LiveMonitorEngine._build_intraday_pnl_snapshot({}, self.TAKEN, self.DAY)
        assert base_snap["method"] == "fit" and base_snap["est_rate_raw"] == -2.303
        assert snap["est_source"] == "记账台·组合" and snap["est_rate"] == -1.3, "快照仍是页面上的值(今日预估用)"
        assert snap["est_rate_raw"] == -2.303, "raw 仍是现行算法的"
        assert "method" not in snap, "method 按快照自己的标签取(候选标签映射不到),下游持仓穿透校验才不误拒(Review 第三轮 P1-1)"
        for stamp in (base_snap, snap):
            assert "guard_source" not in stamp and "guard_method" not in stamp
        assert not hasattr(LiveMonitorEngine, "_revert_guard_prior")

    def test_the_engine_reports_what_the_current_algorithm_would_have_shown(self):
        _pin(CODE, "lab_combo_core")
        vr = _run(LiveMonitorEngine(), _cache())
        assert vr.est_source == "记账台·组合" and vr.base_display_source == "拟合"
        display_switch.change(CODE, mode="off", since="2026-10-22", updated_at="t2", execute=True)
        assert _run(LiveMonitorEngine(), _cache()).base_display_source is None



class TestHoldingTakeoverSnapshots:
    """Review 第三轮:持仓穿透基金被候选接管后,盘中快照下游照常可用(P1-1);隔夜快照带着现行算法的持仓校准证据,
    冻结窗口里候选与持仓行情都取不到时照样回放白天那一笔,原始值与没接管时相同(P1-2)。"""

    MODEL = TestHoldingTakeover.MODEL

    def _day_then_freeze(self, code, taken):
        from datetime import date
        from core.valuation import evidence_ledger
        from tests import test_holding_amp_live as hf
        from tests import test_holding_shadow_wiring as hw
        from web.services import daily_pnl_service as pnl
        pick = cd.Choice("us", self.MODEL["candidate"], "combination", self.MODEL["formula_version"], 1, "pin")
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {code: hf._rows()}
        cache = hf._cache(code)
        cache[code]["actual"]["date"] = "2026-05-07"
        if code == "017730":
            hf._seed_amp_canary_evidence(cache)
        else:
            hw._seed_selection_evidence(cache, code, n=10)
        with patch.object(eng, "_champion_choice", return_value=pick if taken else None), \
                patch.object(cd, "display_value", return_value=(0.85, "", dict(self.MODEL))), \
                patch.object(eng, "_replay_capture_phase",
                             return_value=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED), \
                patch.object(eng, "_is_overnight_carry_window", return_value=False), \
                patch.object(eng, "_us_in_session", return_value=False), \
                patch.object(monitor_module, "today_bjt", return_value=date(2026, 5, 11)):
            vr = hf._run(eng, cache, code)
        row = {key: getattr(vr, key) for key in ("est_rate", "est_rate_raw", "est_source", "effective_date",
                                                 "est_rate_raw_fallback", "base_display_source", "is_today_real")}
        row["daily_est_pnl"] = "0.85" if taken else "0.7693"
        snapshot = eng._build_intraday_pnl_snapshot(cache[code], row, "20260511")
        cache[code]["intraday_pnl_snapshot"] = snapshot
        day = {"vr": vr, "snapshot": snapshot,
               "snapshot_usable": pnl._usable_intraday_snapshot(cache[code], code) is not None,
               "carry": copy.deepcopy(cache[code].get("intraday_carry"))}
        # 官方净值到了、待配对槽清空之后,卖出补差仍从这张快照取今天的估值
        settled = copy.deepcopy(cache[code])
        settled["pending_estimates"] = {}
        settled["actual"]["date"] = "2026-05-08"
        official_row = {"code": code, "name": "测试纳斯达克QDII", "est_source": "官方", "is_today_real": False,
                        "est_rate": 0.0, "effective_date": "20260508"}
        day["sell_rate"] = pnl._resolve_today_est_rate(settled, official_row, "20260511", code=code,
                                                       closed_session="20260508", inflight_session=None)
        eng._cycle_holding_map = {}                                # 冻结窗口:持仓行情取不到
        with patch.object(eng, "_champion_choice", return_value=pick if taken else None), \
                patch.object(cd, "display_value", return_value=(None, "no_frozen_prediction", None)), \
                patch.object(eng, "_is_overnight_carry_window", return_value=True), \
                patch.object(eng, "_us_in_session", return_value=False), \
                patch.object(monitor_module, "today_bjt", return_value=date(2026, 5, 11)):
            later = hf._run(eng, cache, code)
        return day, later, "intraday_carry" in cache[code]

    @pytest.mark.parametrize("code", ["017730", "018229", "270023"])
    def test_snapshot_and_overnight_replay_survive_the_takeover(self, code, monkeypatch):
        from tests import test_holding_amp_live as hf
        from tests.valuation_fixtures import fx_at_session
        for key in ("FC_MODEL_SHADOW", "FC_HOLDING_CANDIDATE", "FC_HOLDING_AMP", "FC_HOLDING_AMP_017730"):
            monkeypatch.setenv(key, "1")
        with fx_at_session(hf.FX, "20260508"):
            base_day, base_later, base_carry = self._day_then_freeze(code, taken=False)
            day, later, carry_kept = self._day_then_freeze(code, taken=True)
        assert base_day["vr"].est_source.startswith("持仓穿透") and base_carry, "对照组走持仓穿透、隔夜照常回放"
        assert day["vr"].est_source == "记账台·组合(海外)"
        # P1-1:接管快照下游照常可用(v1.16.0 起不再另存失真守门用的身份)
        assert day["snapshot_usable"] is True
        assert "method" not in day["snapshot"] and "guard_method" not in day["snapshot"]
        rate, available = day["sell_rate"]
        assert available is True and float(rate) == pytest.approx(0.85)
        # P1-2:隔夜快照带着现行算法的持仓校准证据,回放守门放行;冻结窗口回放白天那一笔
        assert carry_kept, "隔夜快照没有被当成无效删掉"
        assert later.est_source == "记账台·组合(海外)" and later.est_rate == pytest.approx(0.85)
        assert later.est_rate_raw == pytest.approx(base_later.est_rate_raw), "原始值与没接管时相同"
        if code == "017730":
            for key in ("display_candidate", "display_formula_version", "display_beta"):
                assert key in day["carry"], f"017730 只允许校准后的持仓穿透:隔夜快照要带 {key}"



class TestLedgerSelectionDuringReplay:
    """Review 第四轮:冻结窗口里回放候选白天那一笔时,证据账本仍按现行算法**本轮**自己的选择记「是否中选」。"""

    MODEL = TestHoldingTakeover.MODEL

    def _freeze_round(self, code, taken, available):
        from datetime import date
        from core.valuation import evidence_ledger
        from tests import test_holding_amp_live as hf
        from tests import test_holding_shadow_wiring as hw
        pick = cd.Choice("us", self.MODEL["candidate"], "combination", self.MODEL["formula_version"], 1, "pin")
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {code: hf._rows()}
        cache = hf._cache(code)
        cache[code]["actual"]["date"] = "2026-05-07"
        if code == "017730":
            hf._seed_amp_canary_evidence(cache)
        else:
            hw._seed_selection_evidence(cache, code, n=10)
        closed = evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
        with patch.object(eng, "_champion_choice", return_value=pick if taken else None), \
                patch.object(cd, "display_value", return_value=(0.85, "", dict(self.MODEL))), \
                patch.object(eng, "_replay_capture_phase", return_value=closed), \
                patch.object(eng, "_is_overnight_carry_window", return_value=False), \
                patch.object(eng, "_us_in_session", return_value=False), \
                patch.object(monitor_module, "today_bjt", return_value=date(2026, 5, 11)):
            hf._run(eng, cache, code)
        eng._cycle_holding_map = {}                                # 冻结窗口:持仓行情取不到,本轮现行算法改选拟合
        prediction = (0.85, "", dict(self.MODEL)) if available else (None, "no_frozen_prediction", None)
        with patch.object(eng, "_champion_choice", return_value=pick if taken else None), \
                patch.object(cd, "display_value", return_value=prediction), \
                patch.object(eng, "_replay_capture_phase", return_value=closed), \
                patch.object(eng, "_is_overnight_carry_window", return_value=True), \
                patch.object(eng, "_us_in_session", return_value=False), \
                patch.object(monitor_module, "today_bjt", return_value=date(2026, 5, 11)), \
                patch.object(eng, "_collect_replay_observations", wraps=eng._collect_replay_observations) as capture:
            later = hf._run(eng, cache, code)
        return later, capture.call_args.kwargs["selected_method"]

    @pytest.mark.parametrize("available", [False, True])
    @pytest.mark.parametrize("code", ["017730", "018229", "270023"])
    def test_replaying_the_candidate_does_not_rewrite_this_rounds_selection(self, code, available, monkeypatch):
        from tests import test_holding_amp_live as hf
        from tests.valuation_fixtures import fx_at_session
        for key in ("FC_MODEL_SHADOW", "FC_HOLDING_CANDIDATE", "FC_HOLDING_AMP", "FC_HOLDING_AMP_017730"):
            monkeypatch.setenv(key, "1")
        with fx_at_session(hf.FX, "20260508"):
            base_later, base_selected = self._freeze_round(code, taken=False, available=available)
            later, selected = self._freeze_round(code, taken=True, available=available)
        assert later.est_source == "记账台·组合(海外)" and later.est_rate == pytest.approx(0.85)
        assert later.est_rate_raw == pytest.approx(base_later.est_rate_raw)
        assert base_selected == "fit", "对照组:冻结窗口里本轮现行算法选的是拟合"
        assert selected == base_selected, "接管组传给证据账本的是本轮自己的选择,不是白天的持仓穿透"



class TestLedgerSelectionUnderNoEstimate:
    """Review 第五轮:「不估」只换展示,证据账本的「是否中选」仍按现行算法本轮自己的选择记。"""

    def _selected(self, run, eng):
        from core.valuation import evidence_ledger
        with patch.object(eng, "_collect_replay_observations", wraps=eng._collect_replay_observations) as capture, \
                patch.object(eng, "_replay_capture_phase", return_value=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED), \
                patch.object(eng, "_is_overnight_carry_window", return_value=False), \
                patch.object(eng, "_us_in_session", return_value=False):
            vr = run()
        return vr, capture.call_args.kwargs["selected_method"]

    def test_domestic_fit_keeps_its_selection(self):
        now = datetime(2026, 10, 21, 15, 20, tzinfo=timezone(timedelta(hours=8)))
        out = {}
        for mode in ("off", "none"):
            display_switch.change(CODE, mode=mode, since="2026-10-21", updated_at=mode, execute=True)
            eng, cache = LiveMonitorEngine(), _cache()
            with patch.object(monitor_module, "_bjt_now_aware", return_value=now), \
                    patch.object(monitor_module, "_now_bjt", return_value=now.replace(tzinfo=None)), \
                    patch.object(monitor_module, "today_bjt", return_value=now.date()):
                out[mode] = (*self._selected(lambda: _run(eng, cache), eng), _slot(cache))
        (base_vr, base_selected, base_slot), (vr, selected, slot) = out["off"], out["none"]
        assert vr.no_estimate is True and vr.est_source == "官方" and base_vr.est_source == "拟合"
        assert base_selected == "fit" and selected == base_selected
        assert {k: slot[k] for k in ("rate", "source", "candidates")} == {
            k: base_slot[k] for k in ("rate", "source", "candidates")}

    @pytest.mark.parametrize("code", ["018229", "270023"])
    def test_holding_fund_keeps_its_selection(self, code, monkeypatch):
        from datetime import date
        from tests import test_holding_amp_live as hf
        from tests import test_holding_shadow_wiring as hw
        from tests.valuation_fixtures import fx_at_session
        for key in ("FC_MODEL_SHADOW", "FC_HOLDING_CANDIDATE", "FC_HOLDING_AMP", "FC_HOLDING_AMP_017730"):
            monkeypatch.setenv(key, "1")
        out = {}
        with fx_at_session(hf.FX, "20260508"):
            for mode in ("off", "none"):
                display_switch.change(code, mode=mode, since="2026-05-11", updated_at=mode, execute=True)
                eng = LiveMonitorEngine()
                eng._cycle_holding_map = {code: hf._rows()}
                cache = hf._cache(code)
                cache[code]["actual"]["date"] = "2026-05-07"
                hw._seed_selection_evidence(cache, code, n=10)
                with patch.object(monitor_module, "today_bjt", return_value=date(2026, 5, 11)):
                    out[mode] = self._selected(lambda: hf._run(eng, cache, code), eng)
        (base_vr, base_selected), (vr, selected) = out["off"], out["none"]
        assert base_vr.est_source.startswith("持仓穿透") and vr.no_estimate is True
        assert base_selected == "holding_top10" and selected == base_selected


class TestDomesticFrozenAfterCapture:
    """境内候选:过了目标净值日的收盘采样窗口(15:30),页面取记录层里那条预测,不再用行情现算。

    锚是场内 ETF 时,跟踪型候选用的是参考净值 ÷ 行情行里的「最新已公布单位净值」:后者盘中是前一日的,当晚 ETF
    公布净值后换成当天的,此后再现算就退化成接近 0,还会随配对记进展示误差。测试借锚的那一行带上这两个字段来
    表示 ETF 行。主服务自己不保存「收盘值」:记录层里那条预测不会变,哪一遍、哪个进程、哪一份缓存副本读到的都一样。
    换班的时刻是固定的,不跟着批次落盘(15:05)的时刻走;一遍估值按它开始的那一刻算。
    """

    AT_CLOSE = {"iopv": 1.07, "ref_nav": 1.0, "time": "1500"}           # 行内净值还是前一日的 → +7%
    BASE_SWITCHED = {"iopv": 1.07, "ref_nav": 1.0702, "time": "1614"}   # 换成当天的 → 再现算只剩 −0.02%
    LIVE = 6.58                                                         # 0.94 × 7
    FROZEN = 6.5                                                        # 记账台记下的那条预测
    MODEL = {"candidate": "lab_track_beta", "lab": "cn", "formula_version": "lab_track_beta_w120_l10_v1",
             "generation": 4, "segment": 1}

    @staticmethod
    def _at(hour, minute, day=21):
        return datetime(2026, 10, day, hour, minute, tzinfo=timezone(timedelta(hours=8)))

    def _go(self, cache, moment, eng=None, **quotes):
        with patch.object(monitor_module, "_bjt_now_aware", return_value=moment), \
                patch.object(monitor_module, "_now_bjt", return_value=moment.replace(tzinfo=None)):
            return _run(eng or LiveMonitorEngine(), cache, prices=_prices(**quotes))

    @staticmethod
    def _capture(lab, **row):
        """记账台境内实例采下 10-21 的收盘截面(北京时间 15:05)。"""
        from core.candidate_lab import contract
        target = f"{SESSION[:4]}-{SESSION[4:6]}-{SESSION[6:]}"
        body = {"status": "eligible", "generation": 4, "anchor": "sh000300", "skipped": {},
                "preds": {"lab_track_beta": TestDomesticFrozenAfterCapture.FROZEN, "lab_combo_core": 1.31}, **row}
        LabStore(lab).ledger().append([
            ("batch", {"target_date": target, "captured_at": "t", "contract_digest": contract.contract_digest(),
                       "params": {}}),
            ("fund_prediction", {"code": CODE, "date": target, **body}),
        ], now=datetime(2026, 10, 21, 7, 5, tzinfo=timezone.utc))
        cd.reset_cache()

    def _frozen(self, vr, cache):
        assert vr.est_source == "记账台·跟踪" and vr.est_rate == pytest.approx(self.FROZEN)
        assert vr.est_rate_raw == pytest.approx(1.0), "训练口径仍是现行算法的"
        slot = _slot(cache)
        assert slot["display_rate"] == pytest.approx(self.FROZEN) and slot["display_source"] == "记账台·跟踪"
        assert slot["display_model"] == self.MODEL
        assert slot["base_display_rate"] == pytest.approx(1.0) and slot["base_display_source"] == "拟合"

    def _current(self, vr, cache):
        assert vr.est_source == "拟合" and vr.est_rate == pytest.approx(1.0)
        slot = _slot(cache)
        assert slot["display_source"] == "拟合" and slot["display_rate"] == pytest.approx(1.0)
        assert "display_model" not in slot and slot["display_policy_version"] == _DISPLAY_POLICY_VERSION

    def test_until_the_capture_window_is_over_the_page_follows_the_quotes(self, lab):
        """Review P1:批次落盘不是换班的信号。批次落盘之后、窗口结束之前照常现算——跟着批次换班,就有「这一遍算的
        时候还没落盘、存盘的时候已经落了」的缝。这段时间算出的是收盘之后、净值基期更换之前的有效值:下一遍估值
        之前净值就到了的话,配对用的就是它。"""
        _pin(CODE, "lab_track_beta")
        cache, eng = _cache(), LiveMonitorEngine()
        vr = self._go(cache, self._at(10, 0), eng, sh000300={"iopv": 1.03, "ref_nav": 1.0})
        assert vr.est_source == "记账台·跟踪" and vr.est_rate == pytest.approx(0.94 * 3.0, abs=1e-4)
        vr = self._go(cache, self._at(15, 3), eng, sh000300=self.AT_CLOSE)       # 收盘采样窗口里,记账台还没采
        assert vr.est_rate == pytest.approx(self.LIVE, abs=1e-4)
        assert _slot(cache)["display_model"]["generation"] == 1, "现算用的是参数快照这一代"
        self._capture(lab)
        for moment in (self._at(15, 6), self._at(15, 29)):
            vr = self._go(cache, moment, eng, sh000300=self.AT_CLOSE)
            assert vr.est_source == "记账台·跟踪" and vr.est_rate == pytest.approx(self.LIVE, abs=1e-4)
            assert _slot(cache)["display_model"]["generation"] == 1
        entry = copy.deepcopy(cache[CODE])
        assert evaluation.record_error_history(entry, SESSION, 6.4, "拟合")
        assert entry["error_history"][-1]["diff_display"] == pytest.approx(self.LIVE - 6.4, abs=1e-4)

    def test_after_the_capture_window_the_page_shows_the_recorded_prediction(self, lab):
        _pin(CODE, "lab_track_beta")
        cache, eng = _cache(), LiveMonitorEngine()
        self._go(cache, self._at(15, 3), eng, sh000300=self.AT_CLOSE)
        self._capture(lab)
        rounds = ((self._at(15, 30), self.AT_CLOSE), (self._at(20, 35), self.BASE_SWITCHED),
                  (self._at(23, 59), self.BASE_SWITCHED), (self._at(8, 30, day=22), self.BASE_SWITCHED))
        for moment, quote in rounds:
            self._frozen(self._go(cache, moment, eng, sh000300=quote), cache)
        entry = cache[CODE]
        assert evaluation.record_error_history(entry, SESSION, 6.4, "拟合")
        row = entry["error_history"][-1]
        assert row["diff_display"] == pytest.approx(self.FROZEN - 6.4, abs=1e-4), "配对用的是记账台那条预测"
        assert row["display_model"] == self.MODEL and row["display_taken_over"] is True
        assert row["est_display_base"] == pytest.approx(1.0)

    def test_a_new_process_and_an_older_cache_copy_read_the_same_prediction(self, lab):
        """换进程(重启、发版、构建子进程新起)、首页在较早的缓存副本上重算:读的都是记录层里那一条,不靠缓存里存着什么。"""
        _pin(CODE, "lab_track_beta")
        before = _cache()
        self._go(before, self._at(14, 0), sh000300={"iopv": 1.03, "ref_nav": 1.0})     # 采样之前的缓存:盘中的章
        assert _slot(before)["display_rate"] == pytest.approx(0.94 * 3.0, abs=1e-4)
        self._capture(lab)
        for moment in (self._at(15, 30), self._at(15, 31), self._at(20, 35)):
            copied = copy.deepcopy(before)
            self._frozen(self._go(copied, moment, LiveMonitorEngine(), sh000300=self.BASE_SWITCHED), copied)
        cd.reset_cache()
        reloaded = json.loads(json.dumps(before))
        self._frozen(self._go(reloaded, self._at(20, 40), LiveMonitorEngine(), sh000300=self.BASE_SWITCHED), reloaded)

    def test_a_day_the_lab_did_not_capture_ends_on_the_current_algorithm(self, caplog):
        _pin(CODE, "lab_track_beta")
        cache, eng = _cache(), LiveMonitorEngine()
        vr = self._go(cache, self._at(15, 29), eng, sh000300=self.AT_CLOSE)
        assert vr.est_rate == pytest.approx(self.LIVE, abs=1e-4), "收盘采样窗口结束之前照常现算"
        with caplog.at_level(logging.INFO, logger="core.engine.monitor"):
            for moment in (self._at(15, 30), self._at(20, 35), self._at(8, 30, day=22)):
                self._current(self._go(cache, moment, eng, sh000300=self.BASE_SWITCHED), cache)
        assert [r.getMessage() for r in caplog.records if "记账台候选展示" in r.getMessage()] == [
            f"记账台候选展示未生效 {CODE}: {cd.REASON_LIVE_CLOSED}"], "原因只在状态变化时记一条"

    def test_captured_day_without_a_prediction_for_the_candidate_uses_the_current_algorithm(self, lab):
        """这一批里所选候选被跳过(采样时缺腿):沿用现行算法——行情齐全也不现算,不降级到跟踪型。"""
        _pin(CODE, "lab_combo_core")
        self._capture(lab, preds={"lab_track_beta": self.FROZEN}, skipped={"lab_combo_core": "missing_leg:sh000905"})
        cache, eng = _cache(), LiveMonitorEngine()
        for moment in (self._at(15, 30), self._at(20, 35)):
            self._current(self._go(cache, moment, eng, sh000300=self.AT_CLOSE), cache)
        assert eng._champion_state[CODE] == "missing_leg:sh000905"

    def test_changing_the_switch_after_the_capture_reads_the_other_candidates_prediction(self, lab):
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        cache, eng = _cache(), LiveMonitorEngine()
        self._frozen(self._go(cache, self._at(20, 35), eng, sh000300=self.BASE_SWITCHED), cache)
        _pin(CODE, "lab_combo_core")
        vr = self._go(cache, self._at(20, 36), eng, sh000300=self.BASE_SWITCHED)
        assert vr.est_source == "记账台·组合" and vr.est_rate == pytest.approx(1.31)
        assert _slot(cache)["display_model"] == {**COMBO_MODEL, "generation": 4, "segment": 2}
        display_switch.change(CODE, mode="off", since="2026-10-21", updated_at="t3", execute=True)
        self._current(self._go(cache, self._at(20, 37), eng, sh000300=self.BASE_SWITCHED), cache)

    @staticmethod
    def _failing_reads(monkeypatch):
        """让读记账台记录失败(``flag[0]`` 为真时);记账台的读取函数把读盘出错与内容损坏都报成 ChainError。"""
        from core.candidate_lab.chainlog import ChainError
        real, flag = cd._read_latest_batch, [True]

        def flaky(lab_name, ledger):
            if flag[0]:
                raise ChainError("head 读不出")
            return real(lab_name, ledger)

        monkeypatch.setattr(cd, "_read_latest_batch", flaky)
        return flag

    def test_unreadable_ledger_round_keeps_the_recorded_prediction_on_the_page_and_in_the_slot(
            self, lab, monkeypatch, caplog):
        """Review P1:这个进程刚起、头一回读记录就失败。那一轮说不准采没采:槽里上一轮盖下的冻结预测原样沿用,
        不让现行算法的值盖上去——否则净值这时到了,配对用上的就是现行算法的值。"""
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        cache, eng = _cache(), LiveMonitorEngine()
        self._frozen(self._go(cache, self._at(20, 35), eng, sh000300=self.BASE_SWITCHED), cache)
        cache = json.loads(json.dumps(cache))                          # 换进程:缓存落盘再读回
        cd.reset_cache()
        failing = self._failing_reads(monkeypatch)
        eng = LiveMonitorEngine()
        with caplog.at_level(logging.INFO, logger="core.engine.monitor"):
            for moment in (self._at(20, 36), self._at(20, 37)):
                self._frozen(self._go(cache, moment, eng, sh000300=self.BASE_SWITCHED), cache)
        assert [r.getMessage() for r in caplog.records if "记账台候选展示" in r.getMessage()] == [
            f"记账台候选展示降级 {CODE}: {cd.REASON_HELD}"]
        entry = copy.deepcopy(cache[CODE])
        assert evaluation.record_error_history(entry, SESSION, 6.4, "拟合")
        row = entry["error_history"][-1]
        assert row["diff_display"] == pytest.approx(self.FROZEN - 6.4, abs=1e-4) and row["display_model"] == self.MODEL
        failing[0] = False
        self._frozen(self._go(cache, self._at(20, 38), eng, sh000300=self.BASE_SWITCHED), cache)
        assert eng._champion_state[CODE] == "active", "读得出来了:照常取记录里的预测"

    def test_unreadable_ledger_right_after_the_window_keeps_the_value_computed_at_the_close(self, lab, monkeypatch):
        """窗口结束后的头一遍就读不到记录:槽里是窗口结束之前现算的章(收盘时的有效值),原样沿用;读得出来再换。"""
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        cache, eng = _cache(), LiveMonitorEngine()
        self._go(cache, self._at(15, 10), eng, sh000300=self.AT_CLOSE)
        failing = self._failing_reads(monkeypatch)
        for moment in (self._at(15, 30), self._at(20, 35)):
            vr = self._go(cache, moment, eng, sh000300=self.BASE_SWITCHED)
            assert vr.est_source == "记账台·跟踪" and vr.est_rate == pytest.approx(self.LIVE, abs=1e-4), "不现算,也不换成现行算法"
            assert eng._champion_state[CODE] == cd.REASON_HELD
        failing[0] = False
        self._frozen(self._go(cache, self._at(20, 36), eng, sh000300=self.BASE_SWITCHED), cache)

    def test_unreadable_ledger_round_without_a_stamp_to_keep_uses_the_current_algorithm(self, lab, monkeypatch):
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        self._failing_reads(monkeypatch)
        cache, eng = _cache(), LiveMonitorEngine()
        self._current(self._go(cache, self._at(20, 35), eng, sh000300=self.BASE_SWITCHED), cache)
        assert eng._champion_state[CODE] == cd.REASON_LEDGER_UNKNOWN
        _pin(CODE, "lab_combo_core")                                   # 槽里的章是别的候选、上一段开关的:不沿用
        stamped = _cache()
        self._go(stamped, self._at(14, 0), LiveMonitorEngine(), sh000300={"iopv": 1.03, "ref_nav": 1.0})
        _pin(CODE, "lab_track_beta")
        self._current(self._go(stamped, self._at(20, 35), eng, sh000300=self.BASE_SWITCHED), stamped)

    FUNDS = [{"code": CODE, "name": "测试沪深300指数"}, {"code": CODE, "name": "测试沪深300指数"}]

    def _one_pass(self, eng, clock, *, between=None, cache=None, scope=True):
        """主估值循环跑一遍(两只基金)→ 各只的展示值。``clock`` 是每次取钟的返回值(函数);``between`` 在估完
        第一只之后调一次。这一遍记下的「读不到记录」的基金留在 ``self.unreadable``。``scope=False`` 时不另开
        一轮上下文(调用方自己开:写缓存冲突后的重算与前一遍在同一轮上下文里)。"""
        real, done = eng._estimate_fund, []

        def estimate(item, *args, **kwargs):
            row = real(item, *args, **kwargs)
            if between is not None and not done:
                done.append(between())
            return row

        fixed = self._at(15, 0).replace(tzinfo=None)
        with patch.object(monitor_module, "_bjt_now_aware", side_effect=clock), \
                patch.object(monitor_module, "_now_bjt", return_value=fixed), \
                patch.object(eng, "_anchor_traded_today", return_value=True), \
                patch.object(eng, "_estimate_fund", estimate), (eng.cycle_scope() if scope else contextlib.nullcontext()):
            rows = eng._estimate_cycle_results(self.FUNDS, _cache() if cache is None else cache,
                                               _prices(sh000300=self.AT_CLOSE), {}, SESSION, set(), {})
            assert eng._cycle_frozen_batches is None and eng._cycle_champion_now is None, \
                "一遍结束就摘掉:下一遍、单独估一只基金都重新取"
            self.unreadable = list(eng._cycle_champion_unreadable)
            return [row["est_rate"] for row in rows]

    def test_a_pass_that_cannot_read_the_ledger_names_the_funds_it_could_not_settle(self, lab, monkeypatch):
        """Review P1:读不到记录的那一遍,展示值沿用的是这一遍所用缓存里的章(或现行算法),只在权威缓存上作数。
        主估值循环把这些基金记下来,首页状态机(在基底的副本上重算)见到就整拍不出候选。靠这个进程读准过的
        那一批给出的结果是准的,不在名单里。"""
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        eng, stamped = LiveMonitorEngine(), _cache()

        def late():
            return self._at(15, 31)

        assert self._one_pass(eng, late, cache=stamped) == [pytest.approx(self.FROZEN)] * 2 and self.unreadable == []
        LabStore(lab).ledger().append([("nav_obs", {"rows": []})], now=datetime(2026, 10, 21, 8, 0, tzinfo=timezone.utc))
        failing = self._failing_reads(monkeypatch)
        assert self._one_pass(eng, late) == [pytest.approx(self.FROZEN)] * 2 and self.unreadable == [], \
            "这个进程读准过这一批"
        cd.reset_cache()                                               # 换进程:没读准过
        assert self._one_pass(eng, late, cache=stamped) == [pytest.approx(self.FROZEN)] * 2, "沿用槽里的章"
        assert self.unreadable == [CODE, CODE]
        assert self._one_pass(eng, late) == [pytest.approx(1.0)] * 2 and self.unreadable == [CODE, CODE], \
            "没有章可沿用、沿用现行算法的也在名单里"
        failing[0] = False
        assert self._one_pass(eng, late) == [pytest.approx(self.FROZEN)] * 2 and self.unreadable == [], "每一遍重新记"
        with eng.cycle_scope():                                        # 同一轮上下文里连着两遍(写缓存冲突后重算)
            failing[0] = True
            cd.reset_cache()
            self._one_pass(eng, late, scope=False)
            assert self.unreadable == [CODE, CODE]
            failing[0] = False
            self._one_pass(eng, late, scope=False)
            assert self.unreadable == [], "重算的那一遍不带着上一遍的名单"

    def test_a_later_batch_already_read_keeps_the_earlier_day_off_the_old_stamp_when_reads_fail(self, lab, monkeypatch):
        """Review P1:这个进程读准过更晚的一批,21 日已经改用现行算法。下一次读盘失败时不能退回「说不准」去沿用
        旧缓存里 21 日那一章——它会重新被展示、拿去和官方净值配对。"""
        from core.candidate_lab import contract
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        cache, eng = _cache(), LiveMonitorEngine()
        self._frozen(self._go(cache, self._at(20, 35), eng, sh000300=self.BASE_SWITCHED), cache)
        stale = copy.deepcopy(cache)                                   # 槽里盖着 21 日冻结预测的旧缓存
        ledger = LabStore(lab).ledger()
        ledger.append([("batch", {"target_date": "2026-10-22", "captured_at": "t",
                                  "contract_digest": contract.contract_digest(), "params": {}})],
                      now=datetime(2026, 10, 22, 0, 10, tzinfo=timezone.utc))
        self._current(self._go(cache, self._at(8, 30, day=22), eng, sh000300=self.BASE_SWITCHED), cache)
        assert eng._champion_state[CODE] == "frozen_batch_other_day"
        ledger.append([("nav_obs", {"rows": []})], now=datetime(2026, 10, 22, 0, 20, tzinfo=timezone.utc))
        self._failing_reads(monkeypatch)
        self._current(self._go(stale, self._at(8, 31, day=22), eng, sh000300=self.BASE_SWITCHED), stale)
        assert eng._champion_state[CODE] == "frozen_batch_other_day"

    def test_a_pass_running_across_the_end_of_the_window_treats_every_fund_alike(self, lab):
        """Review P1:一遍估值途中钟走过了窗口结束的时刻。每只基金各取各的钟的话,先估的现算、后估的取冻结的预测,
        同一遍就交出两套数。一遍按它开始的那一刻算:这一遍照旧现算,下一遍才整遍换成冻结的预测。"""
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        eng, asked = LiveMonitorEngine(), []

        def crossing():
            asked.append(1)
            return self._at(15, 29) if len(asked) == 1 else self._at(15, 31)

        assert self._one_pass(eng, crossing) == [pytest.approx(self.LIVE, abs=1e-4)] * 2, "这一遍:两只都现算"
        assert self._one_pass(eng, lambda: self._at(15, 31)) == [pytest.approx(self.FROZEN)] * 2, "下一遍:整遍取冻结的预测"

    def test_records_appended_during_a_pass_do_not_split_the_pass(self, lab):
        """Review P1:记录在一遍估值途中有了追加(这里是批次在窗口结束之后才落盘,记账台自己的异常)。主估值循环
        一遍只读一次记录:这一遍两只都按追加之前的算,下一遍才整遍换成冻结的预测。"""
        _pin(CODE, "lab_track_beta")
        eng = LiveMonitorEngine()

        def late():
            return self._at(15, 31)

        assert self._one_pass(eng, late, between=lambda: self._capture(lab)) == [pytest.approx(1.0)] * 2, \
            "这一遍:两只都沿用现行算法"
        assert self._one_pass(eng, late) == [pytest.approx(self.FROZEN)] * 2, "下一遍:整遍取冻结的预测"

    def test_changing_the_anchor_after_the_capture_stops_showing_the_old_anchors_prediction(self, lab):
        """Review P1:记录里那条预测是对着采样时的锚算的。基金换了锚,它就不该再展示、也不该进展示误差。"""
        _pin(CODE, "lab_track_beta")
        self._capture(lab)
        cache, eng = _cache(), LiveMonitorEngine()
        self._frozen(self._go(cache, self._at(20, 35), eng, sh000300=self.BASE_SWITCHED), cache)
        cache[CODE]["strategy"]["anchor"] = "sh000905"                  # 换锚
        vr = self._go(cache, self._at(20, 36), eng, sh000300=self.BASE_SWITCHED)
        assert vr.est_source == "拟合" and eng._champion_state[CODE] == "frozen_anchor_mismatch"
        slot = _slot(cache)
        assert slot["display_source"] == "拟合" and "display_model" not in slot
        entry = cache[CODE]
        assert evaluation.record_error_history(entry, SESSION, 6.4, "拟合")
        assert "display_model" not in entry["error_history"][-1], "配对记的是现行算法的展示"
