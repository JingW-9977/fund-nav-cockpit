"""A 批(方案 §3.1.4-7 / §3.2 / §3.3):多日官净逐日补配、已知官净日禁开槽、0B 零前视。

全部走 `_estimate_fund` 真实调用链(prices/gsz mock),不联网。`actual` 内的窗口直接构造
(get_actual_nav 的整理逻辑见 tests/test_official_window.py)。
"""
import json
from unittest.mock import patch

from core.engine.monitor import LiveMonitorEngine
from core.valuation import evidence_ledger
from core.valuation.official_window import OFFICIAL_WINDOW_KEY

CODE = "000001"


def _item():
    return {"code": CODE, "name": "测试基金", "shares": 100.0, "cost": 1.0, "history": [], "pending_sells": []}


def _cache(act, pending=None, **entry_extra):
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
        "actual": act,
        "deviation": {"fit_mae": 0.2},
        **entry_extra,
    }
    if pending is not None:
        entry["pending_estimates"] = pending
    return {CODE: entry}


def _slot(day, rate=0.8, source="拟合"):
    return {"rate": rate, "nav_date": day, "source": source}


def _run(cache, *, max_price_date, gd=None, gsz_rate=None, fit_rate=0.4, eng=None):
    eng = eng or LiveMonitorEngine()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit_rate):
        row = eng._estimate_fund(
            _item(), cache, prices={}, bond_avg={}, max_price_date=max_price_date, is_overseas_keys=set(),
        )
    return row, cache[CODE]


def _hist_dates(entry):
    return [h["date"] for h in entry.get("error_history", [])]


def _pending_days(entry):
    return sorted((entry.get("pending_estimates") or {}).keys())


# actual 形态:最新官净 5-12(rate 0.3),窗口回看到 5-08。盘中场景 max_price_date=5-13。
ACT_WINDOW = {
    "rate": 0.3, "nav": 1.5, "base_nav": 1.49, "date": "2026-05-12",
    "base_date": "2026-05-11", "prev_rate": -0.2,
    OFFICIAL_WINDOW_KEY: {"20260508": 0.05, "20260509": 0.0, "20260511": -0.2, "20260512": 0.3},
}


class TestBackfillPairing:
    def test_three_day_disclosure_pairs_all_pending_days_in_order(self):
        """5-08 / 5-09 / 5-11 三个中间日 pending 各自配上自己的官净;act.date=5-12 无 pending 不造样本。"""
        cache = _cache(ACT_WINDOW, pending={
            "20260511": _slot("20260511", 0.8), "20260508": _slot("20260508", 0.1), "20260509": _slot("20260509", 0.2),
        })
        row, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == ["2026-05-08", "2026-05-09", "2026-05-11"]      # 升序写入
        diffs = {h["date"]: h["diff"] for h in entry["error_history"]}
        assert abs(diffs["2026-05-08"] - (0.1 - 0.05)) < 1e-9
        assert abs(diffs["2026-05-09"] - (0.2 - 0.0)) < 1e-9                         # 合法 0 官净
        assert abs(diffs["2026-05-11"] - (0.8 + 0.2)) < 1e-9
        assert _pending_days(entry) == ["20260513"]                                  # 今日槽照开
        assert row["effective_date"] == "20260513"

    def test_latest_day_already_cleared_still_backfills_middle_day(self):
        """方案 §3.1.5:最新日 5-12 已在前轮清槽(不在 pending),中间日 5-11 照样补,不依赖最新日这次配上。"""
        cache = _cache(ACT_WINDOW, pending={"20260511": _slot("20260511", 0.8)},
                       error_history=[{"date": "2026-05-12", "est_raw": 0.4, "official": 0.3, "diff": 0.1, "source": "拟合"}])
        _, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == ["2026-05-12", "2026-05-11"]
        assert "pending_estimates" in entry and _pending_days(entry) == ["20260513"]

    def test_act_branch_keeps_priority_over_window_for_same_day(self):
        """act.date 由既有 act 分支配对;补配段对同日 continue,不双写。"""
        cache = _cache(ACT_WINDOW, pending={"20260512": _slot("20260512", 0.5)})
        _, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == ["2026-05-12"]
        assert len(entry["error_history"]) == 1

    def test_legacy_actual_backfills_adjacent_day_only(self):
        """旧形态 actual(无窗口键):base_date/prev_rate 兼容补配相邻一日;更早日期保持待配。"""
        legacy = {k: v for k, v in ACT_WINDOW.items() if k != OFFICIAL_WINDOW_KEY}
        cache = _cache(legacy, pending={"20260511": _slot("20260511", 0.8), "20260508": _slot("20260508", 0.1)})
        _, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == ["2026-05-11"]
        assert "20260508" in _pending_days(entry)                                    # 窗口外:保持待配

    def test_legacy_without_prev_rate_does_not_fabricate_label(self):
        legacy = {k: v for k, v in ACT_WINDOW.items() if k not in (OFFICIAL_WINDOW_KEY, "prev_rate")}
        cache = _cache(legacy, pending={"20260511": _slot("20260511", 0.8)})
        _, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == []
        assert "20260511" in _pending_days(entry)

    def test_conflict_day_is_not_paired_and_slot_waits(self):
        """窗口里 None(同日冲突 / 涨幅不可用)的日期:不配对、不造标签,槽保留走现有容量策略。"""
        act = dict(ACT_WINDOW, **{OFFICIAL_WINDOW_KEY: {**ACT_WINDOW[OFFICIAL_WINDOW_KEY], "20260511": None}})
        cache = _cache(act, pending={"20260511": _slot("20260511", 0.8), "20260509": _slot("20260509", 0.2)})
        _, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == ["2026-05-09"]
        assert "20260511" in _pending_days(entry)

    def test_out_of_window_pending_is_left_alone(self):
        cache = _cache(ACT_WINDOW, pending={"20260401": _slot("20260401", 0.9)})
        _, entry = _run(cache, max_price_date="20260513")
        assert _hist_dates(entry) == []
        assert "20260401" in _pending_days(entry)

    def test_dirty_history_row_does_not_break_backfill_or_latest_official(self):
        cache = _cache(ACT_WINDOW, pending={"20260511": _slot("20260511", 0.8), "20260512": _slot("20260512", 0.5)},
                       error_history=[{"date": {"bad": 1}, "diff": "nan"}, 42])
        row, entry = _run(cache, max_price_date="20260513")
        assert sorted(h["date"] for h in entry["error_history"] if isinstance(h, dict) and isinstance(h.get("date"), str)) \
            == ["2026-05-11", "2026-05-12"]
        assert row["actual"]["rate"] == 0.3 and row["actual"]["date"] == "2026-05-12"


class TestIdempotencyAcrossRounds:
    def test_two_rounds_nav_cache_hit_and_reload_pair_each_day_once(self):
        cache = _cache(ACT_WINDOW, pending={"20260511": _slot("20260511", 0.8), "20260509": _slot("20260509", 0.2)})
        eng = LiveMonitorEngine()
        _run(cache, max_price_date="20260513", eng=eng)
        first = json.dumps(cache[CODE].get("error_history"), sort_keys=True)
        # 第二轮:同一 actual(NAV 缓存命中),今日槽已存在
        _run(cache, max_price_date="20260513", eng=eng)
        assert json.dumps(cache[CODE].get("error_history"), sort_keys=True) == first
        # 重载持久化结果后再跑一轮
        reloaded = json.loads(json.dumps(cache))
        _run(reloaded, max_price_date="20260513")
        assert json.dumps(reloaded[CODE].get("error_history"), sort_keys=True) == first
        assert _pending_days(reloaded[CODE]) == ["20260513"]

    def test_existing_same_day_row_is_not_rewritten(self):
        """表内已有 5-11 行、pending 又留了 5-11 槽(历史脏数据):不改写、不追加,槽 pop。"""
        old_row = {"date": "2026-05-11", "est_raw": 0.1, "official": -0.2, "diff": 0.3, "source": "拟合"}
        cache = _cache(ACT_WINDOW, pending={"20260511": _slot("20260511", 9.9)}, error_history=[dict(old_row)])
        _, entry = _run(cache, max_price_date="20260513")
        assert entry["error_history"] == [old_row]
        assert "20260511" not in _pending_days(entry)


class TestKnownOfficialDaysGuard:
    def test_restart_after_nav_advanced_goes_official_path_and_never_opens_past_slot(self):
        """真实链路:行情停在 T=5-11、NAV 已出到 T+1=5-12(base_date=T)。
        既有 path A 闸(`nav_date >= max_price_date` → 官方已发布)让估值走官方分支,**不会**对 T 开槽
        —— 「T+2 启动对 T=base_date 开槽」在该闸下不可达,本 case 如实锁这一行为;
        同时 pending[T] 经 legacy 相邻日兼容补配。开槽守门本身见下一个 case。"""
        legacy = {k: v for k, v in ACT_WINDOW.items() if k != OFFICIAL_WINDOW_KEY}
        cache = _cache(legacy, pending={"20260511": _slot("20260511", 0.8)})
        row, entry = _run(cache, max_price_date="20260511")
        assert row["est_source"] == "官方" and row["effective_date"] == "20260512"
        assert _hist_dates(entry) == ["2026-05-11"]
        assert "pending_estimates" not in entry

    def test_target_day_in_known_official_set_does_not_open_slot(self):
        """开槽守门语义(非真实上游形态:窗口比 date 更新,模拟脏 / 超前 cache):
        目标日 5-13 已在 actual 证实的官净日集合 → 不开槽、不盖展示证据。"""
        act = dict(ACT_WINDOW, **{OFFICIAL_WINDOW_KEY: {**ACT_WINDOW[OFFICIAL_WINDOW_KEY], "20260513": None}})
        cache = _cache(act)
        row, entry = _run(cache, max_price_date="20260513")
        assert row["est_source"].startswith("拟合")                    # 仍是模型估值展示
        assert entry.get("pending_estimates") in (None, {})            # 但不再开「事前」槽
        # 对照:同构造去掉 5-13 → 照常开槽
        cache2 = _cache(ACT_WINDOW)
        _, entry2 = _run(cache2, max_price_date="20260513")
        assert _pending_days(entry2) == ["20260513"]

    def test_base_date_without_prev_rate_is_known(self):
        act = {"rate": 0.3, "nav": 1.5, "base_nav": 1.49, "date": "2026-05-12", "base_date": "2026-05-13"}
        cache = _cache(act)
        _, entry = _run(cache, max_price_date="20260513")
        assert entry.get("pending_estimates") in (None, {})


class TestMultiSessionGate:
    def test_backfilled_multi_session_target_only_diagnoses_and_does_not_rebuild(self):
        cache = _cache(ACT_WINDOW, pending={"20260511": _slot("20260511", 0.8, source="拟合(海外)")})
        eng = LiveMonitorEngine()
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=("multi_session_target",)):
            _run(cache, max_price_date="20260513", eng=eng)
            entry = cache[CODE]
            assert _hist_dates(entry) == []
            assert "candidate_errors" not in entry
            assert [d["date"] for d in entry["multi_session_diag"]] == ["2026-05-11"]
            assert "20260511" not in _pending_days(entry)
            _run(cache, max_price_date="20260513", eng=eng)               # 第二轮不重建
            assert "20260511" not in _pending_days(cache[CODE])
            assert len(cache[CODE]["multi_session_diag"]) == 1


class TestZeroLookAhead:
    def test_known_official_dates_includes_window_and_base_date(self):
        legacy_no_prev = {"date": "2026-05-12", "rate": 0.3, "base_date": "2026-05-11"}
        conflict = dict(ACT_WINDOW, **{OFFICIAL_WINDOW_KEY: {**ACT_WINDOW[OFFICIAL_WINDOW_KEY], "20260511": None}})
        cache = {
            "A": {"actual": ACT_WINDOW},
            "B": {"actual": legacy_no_prev},
            "C": {"actual": conflict},
            "_meta": {"actual": {"date": "2026-01-01"}},
        }
        known = evidence_ledger.known_official_dates(cache)
        assert known["A"] == frozenset({"2026-05-08", "2026-05-09", "2026-05-11", "2026-05-12"})
        assert known["B"] == frozenset({"2026-05-11", "2026-05-12"})
        assert known["C"] == frozenset({"2026-05-08", "2026-05-09", "2026-05-11", "2026-05-12"})
        assert "_meta" not in known
        # 窗口不是标签:official_rates_from_cache 仍只输出已配 history
        assert evidence_ledger.official_rates_from_cache(cache) == {}

    def test_collector_rejects_history_target_revealed_by_window(self):
        eng = LiveMonitorEngine()
        eng._cycle_replay_observations = []
        eng._cycle_known_official_dates = {}
        eng._cycle_replay_producer_diagnostics = {"attempted": 0, "accepted": 0, "discarded": 0, "discard_reasons": {}}
        eng._collect_replay_observations(
            code=CODE, entry={"actual": ACT_WINDOW}, strat={"anchor": "sh000300", "algo_id": "INDEX"},
            target_date="20260509", candidate_rates={"fit": 0.2}, shadow_rates={}, model_shadow_snap={},
            selected_method="fit", holding_candidate_rate=None, prices={}, fx_rates={},
        )
        assert eng._cycle_replay_observations == []
        assert eng._cycle_replay_producer_diagnostics["discard_reasons"] == {"official_already_known": 1}
        # 真正事前的目标(5-13)照常采集
        eng._collect_replay_observations(
            code=CODE, entry={"actual": ACT_WINDOW}, strat={"anchor": "sh000300", "algo_id": "INDEX"},
            target_date="20260513", candidate_rates={"fit": 0.2}, shadow_rates={}, model_shadow_snap={},
            selected_method="fit", holding_candidate_rate=None, prices={}, fx_rates={},
        )
        assert len(eng._cycle_replay_observations) == 1


class TestMoneyContractUnchanged:
    def test_row_amounts_and_public_actual_do_not_depend_on_window(self):
        with_window = _cache(ACT_WINDOW)
        without = _cache({k: v for k, v in ACT_WINDOW.items() if k != OFFICIAL_WINDOW_KEY})
        row_w, _ = _run(with_window, max_price_date="20260513")
        row_o, _ = _run(without, max_price_date="20260513")
        for key in ("market_val", "daily_actual_pnl", "daily_est_pnl", "cost", "est_rate", "est_nav", "effective_date"):
            assert row_w[key] == row_o[key], key
        assert OFFICIAL_WINDOW_KEY not in row_w["actual"]
        assert row_w["actual"] == row_o["actual"]
        assert OFFICIAL_WINDOW_KEY in with_window[CODE]["actual"]        # cache 内保留窗口
