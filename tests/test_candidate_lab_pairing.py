"""候选记账台的官方净值观察、配对、修订、过期、缺口与每晚学习的编排。"""
from datetime import date, datetime, timedelta, timezone
import json

import numpy as np

from core.candidate_lab import contract, nightly, pairing, universe
from core.candidate_lab.chainlog import ChainLog, format_ts

T_CAPTURE = datetime(2026, 11, 18, 7, 5, tzinfo=timezone.utc)      # 北京 11-18 15:05
T_NIGHT = datetime(2026, 11, 18, 15, 50, tzinfo=timezone.utc)      # 北京 11-18 23:50
DAY = "2026-11-18"
KEY = ("100001", DAY)


def _history_row(day, official, *, est=0.5):
    return {"date": day, "official": official, "est_raw": est, "est_display": est,
            "diff": round(est - official, 4), "diff_display": round(est - official, 4),
            "source": "拟合", "display_source": "拟合", "display_status": "recorded",
            "display_policy_version": "display_policy_v4", "candidate_versions": {"fit": "fit_fx_nav_v3"}}


def _cache(history=(), window=None, actual=None, code="100001"):
    entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh510300"}, "error_history": list(history)}
    if window is not None or actual is not None:
        entry["actual"] = {**({"official_window": window} if window is not None else {}), **(actual or {})}
    return {"_version": 3, code: entry}


def _prediction_body(code="100001", day=DAY, status="eligible", reasons=(), anchor_input="iopv"):
    return {"schema": 1, "code": code, "date": day, "anchor": "sh510300", "anchor_input": anchor_input,
            "anchor_rate": 2.25, "status": status, "reasons": list(reasons), "facts": {}, "generation": 7,
            "preds": {"lab_track_unit": 2.25, "lab_track_beta": 2.115, "lab_combo_core": 1.65}, "skipped": {}}


def _batch_body(day=DAY, ref_nav=4.0):
    return {"schema": 1, "target_date": day, "quotes": {
        "sh510300": {"price": 4.1, "prev_close": 4.0, "change_pct": 2.5, "iopv": 4.09, "ref_nav": ref_nav,
                     "problem": ""},
        "sh000300": {"price": 4100.0, "prev_close": 4000.0, "change_pct": 2.5, "problem": ""},
        "sh000905": {"price": 6060.0, "prev_close": 6000.0, "change_pct": 1.0, "problem": "stale_date"},
    }}


def _ledger(tmp_path, **prediction):
    log = ChainLog(tmp_path / "ledger", mirror=tmp_path / "mirror.json")
    log.append([("batch", _batch_body()), ("fund_prediction", _prediction_body(**prediction))], now=T_CAPTURE)
    return log


def _plan(log, cache, *, now=T_NIGHT, nav_history=None, etf_prev_nav=None, today_closed=True, watched=("100001",)):
    today = now.astimezone(timezone(timedelta(hours=8))).date()
    paired = pairing.paired_labels(cache)
    latest = pairing.latest_official(cache)
    watch = frozenset((code, day) for code, days in latest.items() for day in days)
    state = nightly.scan(log, today=today, watch=watch)
    new_rows, updated = pairing.observe(latest, nav_history or {}, set(watched) | nightly.frozen_codes(state),
                                        state.observed)
    entries = nightly.plan(
        state, paired=paired, latest=latest, baselines=pairing.baselines(cache), new_rows=new_rows,
        now_ts=format_ts(now), today=today, today_closed=today_closed,
        etf_prev_nav={("sh510300", DAY): 4.0} if etf_prev_nav is None else etf_prev_nav,
    )
    return entries, updated, state


def _kinds(entries):
    """本次要追加的记录种类(缺口登记另有专门的测试,这里不看)。"""
    return [kind for kind, _ in entries if kind != "gap"]


def _only(entries, kind):
    found = [body for name, body in entries if name == kind]
    assert len(found) == 1, entries
    return found[0]


# ── 标签、最新官方观察与对照基准 ─────────────────────────────────────
def test_paired_labels_come_only_from_the_pairing_chain():
    cache = _cache(
        history=[_history_row("2026-11-17", 1.0), _history_row("2026-11-16", 0.3), _history_row("2026-11-16", 0.4),
                 {"date": "bad", "official": 1}, "x"],
        window={"20261117": 1.01, "20261113": -0.2}, actual={"date": "2026-11-18", "rate": 2.2},
    )
    assert pairing.paired_labels(cache) == {"100001": {"2026-11-17": 1.0}}      # 同一天两个值:不算标签
    assert pairing.paired_labels({"_version": 1, "x": "bad"}) == {}


def test_inconsistent_rate_removed_from_training_until_corrected():
    cache = _cache(window={"20261118": 1.2}, actual={
        "date": DAY, "rate": 1.2, "nav": 1, "base_nav": 1, "nav_event": False,
    })
    latest = pairing.latest_official(cache)
    assert latest[KEY[0]][DAY][0] is None
    _, updated = pairing.observe(latest, {KEY[0]: {DAY: 1.2}}, [KEY[0]], {})
    assert KEY[0] not in updated
    entry = cache[KEY[0]]
    entry["official_rate_rejected"] = [{"date": "20261118", "official": 1.2, "rule": "A2_nav_inconsistent"}]
    entry["actual"]["date"] = "2026-11-19"
    assert pairing.latest_official(cache)[KEY[0]][DAY][0] is None
    entry["actual"]["official_window"]["20261118"] = 0.0
    assert pairing.latest_official(cache)[KEY[0]][DAY][0] == 0.0


def test_nav_contradiction_survives_rollover_without_pairing(monkeypatch):
    from core.engine.monitor import LiveMonitorEngine

    day, code = "20261118", KEY[0]
    for blocked in (False, True):
        cache = _cache(window={day: 1.2}, actual={
            "date": DAY, "rate": 1.2, "nav": 1, "base_nav": 1, "nav_event": False,
        })
        entry = cache[code]
        if blocked:
            entry["pending_estimates"] = {day: {"nav_date": day, "rate": 0.3, "source": "拟合"}}
        monkeypatch.setattr(LiveMonitorEngine, "_multi_session_gate_reasons",
                            staticmethod(lambda *a, **kw: ["multi_session"] if blocked else []))
        for _ in range(2):
            assert not LiveMonitorEngine._record_error_history(
                entry, day, 1.2, "官方", code=code, act=entry["actual"])
        assert not entry.get("error_history") and not entry.get("candidate_errors")
        assert entry["multi_session_diag" if blocked else "pending_missing_diag"]
        assert len(entry["official_rate_rejected"]) == 1
        restored = json.loads(json.dumps(cache))
        restored[code]["actual"] = {"date": "2026-11-19", "official_window": {day: 1.2, "20261119": 0.3}}
        latest = pairing.latest_official(restored)
        _, history = pairing.observe(latest, {code: {DAY: 1.2}}, [code], {})
        assert history[code] == {"2026-11-19": 0.3}
        restored[code]["actual"]["official_window"][day] = 0.0
        assert pairing.latest_official(restored)[code][DAY][0] == 0.0


def test_latest_official_follows_the_normalised_window_and_keeps_unusable_days():
    cache = _cache(
        history=[_history_row("2026-11-17", 1.0), _history_row("2026-10-30", 0.7)],
        window={"20261117": 1.01, "20261113": -0.2, "20261112": None},
        actual={"date": "2026-11-12", "rate": 9.9},
    )
    assert pairing.latest_official(cache) == {"100001": {
        "2026-11-17": (1.01, "official_window"),        # 只看官方窗口,不看配对链
        "2026-11-13": (-0.2, "official_window"),
        "2026-11-12": (None, "official_window"),        # 已出现但不可用:不能用 actual.rate 填回去
    }}                                                  # 10-30 不在窗口里:此刻没有观察
    legacy = _cache(actual={"date": "2026-11-18", "rate": 2.2, "base_date": "2026-11-17", "prev_rate": 1.0})
    assert pairing.latest_official(legacy) == {"100001": {
        DAY: (2.2, "official_window"), "2026-11-17": (1.0, "official_window")}}


def test_baselines_keep_only_comparison_fields_and_drop_duplicate_dates():
    cache = _cache(history=[_history_row("2026-11-17", 1.0, est=1.2), _history_row("2026-11-16", 0.3),
                            _history_row("2026-11-16", 0.3)])
    rows = pairing.baselines(cache)["100001"]
    assert list(rows) == ["2026-11-17"]
    assert rows["2026-11-17"]["est_display"] == 1.2 and rows["2026-11-17"]["diff_display"] == 0.2
    assert "official" not in rows["2026-11-17"] and "candidate_versions" not in rows["2026-11-17"]


def test_observe_records_by_what_the_ledger_has_seen_not_by_what_training_history_holds():
    latest = {"100001": {"2026-11-17": (1.0, "official_window"), DAY: (2.2, "official_window")},
              "100009": {DAY: (0.5, "official_window")}}
    history = {"100001": {"2026-11-17": 1.0, "2026-11-14": 0.5}}
    rows, updated = pairing.observe(latest, history, {"100001"}, {})
    # 第一次见到就记:11-17 的值训练历史里已有(回填来的、数值相同),照样记一行,旧值为空
    assert rows == [["100001", "2026-11-17", 1.0, "official_window", None], ["100001", DAY, 2.2, "official_window", None]]
    assert updated == {"100001": {"2026-11-14": 0.5, "2026-11-17": 1.0, DAY: 2.2}}     # 不在关注范围的基金不记
    seen = {("100001", "2026-11-17"): (1.0, "official_window"), KEY: (2.2, "official_window")}
    assert pairing.observe(latest, updated, {"100001"}, seen)[0] == []              # 与上次观察相同:不重复记
    rows, updated = pairing.observe({"100001": {DAY: (2.25, "official_window")}}, updated, {"100001"}, seen)
    assert rows == [["100001", DAY, 2.25, "official_window", 2.2]]
    seen[KEY] = (2.25, "official_window")
    rows, updated = pairing.observe({"100001": {DAY: (None, "official_window")}}, updated, {"100001"}, seen)
    assert rows == [["100001", DAY, None, "official_window", 2.25]] and DAY not in updated["100001"]
    seen[KEY] = (None, "official_window")
    assert pairing.observe({"100001": {DAY: (None, "official_window")}}, updated, {"100001"}, seen)[0] == []


def test_first_observation_is_recorded_even_when_it_is_unusable_or_disagrees_with_backfill():
    rows, updated = pairing.observe({"100001": {DAY: (None, "official_window")}}, {}, {"100001"}, {})
    assert rows == [["100001", DAY, None, "official_window", None]] and updated == {}
    rows, updated = pairing.observe({"100001": {DAY: (2.2, "official_window")}}, {"100001": {DAY: 2.0}}, {"100001"}, {})
    assert rows == [["100001", DAY, 2.2, "official_window", 2.0]] and updated["100001"][DAY] == 2.2


def test_base_check_compares_quote_reference_nav_with_the_etf_official_nav():
    quote = {"ref_nav": 4.0}
    assert pairing.base_check("iopv", quote, 4.0) == "ok"
    assert pairing.base_check("iopv", quote, 4.00004) == "ok"
    assert pairing.base_check("iopv", quote, 3.9871) == "mismatch"
    assert pairing.base_check("iopv", quote, None) == "unavailable"
    assert pairing.base_check("iopv", None, 4.0) == "unavailable"
    assert pairing.base_check("index", quote, None) == "not_applicable"
    assert pairing.base_check("price", quote, 3.0) == "not_applicable"


# ── 配对 ─────────────────────────────────────────────────────────────
def test_eligible_pair_records_errors_baseline_and_times(tmp_path):
    log = _ledger(tmp_path)
    entries, updated, _ = _plan(log, _cache(history=[_history_row(DAY, 2.2, est=2.5)], window={"20261118": 2.2}))
    assert _kinds(entries) == ["nav_obs", "fund_pair"]
    pair = _only(entries, "fund_pair")
    assert pair["status"] == "eligible" and pair["reasons"] == []
    assert pair["official"] == 2.2 and pair["label_source"] == "error_history"
    assert pair["errors"] == {"lab_track_unit": 0.05, "lab_track_beta": -0.085, "lab_combo_core": -0.55}
    assert pair["excluded"] == {} and pair["base_check"] == "ok"
    assert pair["baseline"]["diff_display"] == 0.3 and pair["baseline"]["display_policy_version"] == "display_policy_v4"
    assert pair["frozen_at"] == format_ts(T_CAPTURE) and pair["official_first_seen"] == format_ts(T_NIGHT)
    assert pair["frozen_at"] < pair["official_first_seen"] and pair["prediction_seq"] == 2
    assert updated["100001"][DAY] == 2.2


def test_pair_waits_for_the_pairing_chain_label(tmp_path):
    log = _ledger(tmp_path)
    entries, nav_history, _ = _plan(log, _cache(window={"20261118": 2.2}))
    assert _kinds(entries) == ["nav_obs"]                               # 只有窗口里的值:先记观察,不配对
    log.append(entries, now=T_NIGHT)
    later = T_NIGHT + timedelta(days=1)
    entries, _, _ = _plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.2}), now=later,
                          nav_history=nav_history)
    assert _kinds(entries) == ["fund_pair"]
    pair = _only(entries, "fund_pair")
    assert pair["status"] == "eligible"
    assert pair["official_first_seen"] == format_ts(T_NIGHT)            # 首次见到的时间取第一次观察


def test_label_that_disagrees_with_the_latest_official_value_pairs_as_diagnostic(tmp_path):
    """配对链的值是配对那一刻的官方值;官方窗口此刻已经是另一个值(或不可用),说明被修订过。"""
    log = _ledger(tmp_path)
    pair = _only(_plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.31}))[0], "fund_pair")
    assert pair["status"] == "diagnostic" and pair["reasons"] == ["label_revised"] and pair["official"] == 2.2
    pair = _only(_plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": None}))[0], "fund_pair")
    assert pair["status"] == "diagnostic" and "label_revised" in pair["reasons"]


def test_label_never_seen_through_the_official_window_has_no_first_seen_time(tmp_path):
    log = _ledger(tmp_path)
    pair = _only(_plan(log, _cache(history=[_history_row(DAY, 2.2)]))[0], "fund_pair")     # 缓存里没有官方窗口
    assert pair["status"] == "diagnostic" and pair["reasons"] == ["official_first_seen_unknown"]
    assert pair["official_first_seen"] == ""


def test_revision_already_recorded_in_the_ledger_still_counts_after_the_day_left_the_window(tmp_path):
    """账本里记过这一天被修订(改了值,或变成不可用);等合格标签到的时候这一天已滚出官方窗口:

    不能拿旧标签自己跟自己比、配成合格样本。
    """
    for revised in (0.2, None):
        log = ChainLog(tmp_path / f"ledger-{revised}", mirror=tmp_path / f"mirror-{revised}.json")
        log.append([("batch", _batch_body()), ("fund_prediction", _prediction_body())], now=T_CAPTURE)
        entries, nav_history, _ = _plan(log, _cache(window={"20261118": 0.1}))
        log.append(entries, now=T_NIGHT)
        night2 = T_NIGHT + timedelta(days=1)
        entries, nav_history, _ = _plan(log, _cache(window={"20261118": revised}), now=night2, nav_history=nav_history)
        assert _only(entries, "nav_obs")["rows"] == [["100001", DAY, revised, "official_window", 0.1]]
        log.append(entries, now=night2)
        day29 = T_NIGHT + timedelta(days=29)
        rolled = _cache(history=[_history_row(DAY, 0.1)], window={"20261216": 0.3})     # 标签到了,那一天已不在窗口里
        pair = _only(_plan(log, rolled, now=day29, nav_history=nav_history)[0], "fund_pair")
        assert pair["status"] == "diagnostic" and pair["reasons"] == ["label_revised"] and pair["official"] == 0.1


def test_failed_base_check_excludes_only_tracking_candidates(tmp_path):
    log = _ledger(tmp_path)
    cache = _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.2})
    pair = _only(_plan(log, cache, etf_prev_nav={("sh510300", DAY): 3.9871})[0], "fund_pair")
    assert pair["base_check"] == "mismatch" and pair["status"] == "eligible"
    assert pair["excluded"] == {"lab_track_unit": "base_check_mismatch", "lab_track_beta": "base_check_mismatch"}
    assert set(pair["errors"]) == {"lab_track_unit", "lab_track_beta", "lab_combo_core"}
    pair = _only(_plan(log, cache, etf_prev_nav={})[0], "fund_pair")
    assert pair["base_check"] == "unavailable" and set(pair["excluded"]) == {"lab_track_unit", "lab_track_beta"}


def test_diagnostic_predictions_and_missing_baselines_stay_diagnostic(tmp_path):
    log = _ledger(tmp_path, status="diagnostic", reasons=["possible_build_up"])
    row = _history_row(DAY, 2.2)
    row.pop("diff_display")
    pair = _only(_plan(log, _cache(history=[row], window={"20261118": 2.2}))[0], "fund_pair")
    assert pair["status"] == "diagnostic"
    assert pair["reasons"] == ["possible_build_up", "no_baseline"] and pair["baseline"] is None


def test_frozen_predictions_pair_even_when_the_fund_left_the_current_universe(tmp_path):
    """采样之后基金被移出账户:已经冻结的预测照样配对、照样记净值观察。"""
    log = _ledger(tmp_path)
    entries, updated, state = _plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.2}),
                                    watched=())
    assert nightly.frozen_codes(state) == {"100001"}
    assert _kinds(entries) == ["nav_obs", "fund_pair"] and updated["100001"][DAY] == 2.2


# ── 期限 ─────────────────────────────────────────────────────────────
def test_label_arriving_after_the_deadline_is_never_eligible(tmp_path):
    log = _ledger(tmp_path)
    late = T_NIGHT + timedelta(days=pairing.PENDING_EXPIRE_DAYS + 1)
    cache = _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.2})
    pair = _only(_plan(log, cache, now=late)[0], "fund_pair")
    assert pair["status"] == "diagnostic" and pair["reasons"] == ["paired_after_expiry"]
    assert pair["label_source"] == "error_history"
    on_time = T_NIGHT + timedelta(days=pairing.PENDING_EXPIRE_DAYS)
    assert _only(_plan(log, cache, now=on_time)[0], "fund_pair")["status"] == "eligible"


def test_expired_prediction_uses_an_official_value_seen_earlier_even_after_it_left_the_cache(tmp_path):
    log = _ledger(tmp_path)
    entries, nav_history, _ = _plan(log, _cache(window={"20261118": 2.2}))
    log.append(entries, now=T_NIGHT)                                    # 当晚只见到窗口里的值
    late = T_NIGHT + timedelta(days=pairing.PENDING_EXPIRE_DAYS + 1)
    entries, _, _ = _plan(log, _cache(window={"20261218": 0.1}), now=late, nav_history=nav_history)   # 那一天已滚出缓存
    pair = _only(entries, "fund_pair")
    assert pair["status"] == "diagnostic" and pair["official"] == 2.2 and pair["label_source"] == "official_window"
    assert pair["reasons"] == ["label_not_from_pairing_chain", "paired_after_expiry", "no_baseline"]
    assert "fund_unpaired" not in dict(entries)


def test_a_day_first_seen_as_unusable_is_remembered_after_it_left_the_window(tmp_path):
    log = _ledger(tmp_path)
    entries, nav_history, _ = _plan(log, _cache(window={"20261118": None}))
    assert _only(entries, "nav_obs")["rows"] == [["100001", DAY, None, "official_window", None]]
    log.append(entries, now=T_NIGHT)
    late = T_NIGHT + timedelta(days=pairing.PENDING_EXPIRE_DAYS + 1)
    entries, _, _ = _plan(log, _cache(window={"20261218": 0.1}), now=late, nav_history=nav_history)
    assert _only(entries, "fund_unpaired")["reason"] == "official_unusable"


def test_observation_of_a_pending_prediction_survives_a_long_outage(tmp_path):
    """每晚任务停跑到第 41 天:还在等的预测,它的净值观察不能被回看期限清掉。"""
    log = _ledger(tmp_path)
    entries, nav_history, _ = _plan(log, _cache(window={"20261118": 2.2}))
    log.append(entries, now=T_NIGHT)
    late = T_NIGHT + timedelta(days=nightly.REVISION_LOOKBACK_DAYS + 1)
    entries, _, state = _plan(log, _cache(window={"20261228": 0.1}), now=late, nav_history=nav_history)
    assert state.observed[KEY] == (2.2, "official_window") and state.first_seen[KEY] == format_ts(T_NIGHT)
    pair = _only(entries, "fund_pair")
    assert pair["official"] == 2.2 and pair["status"] == "diagnostic" and "paired_after_expiry" in pair["reasons"]
    assert "fund_unpaired" not in dict(entries)


def test_expired_prediction_without_any_official_value_is_closed_as_unpaired(tmp_path):
    log = _ledger(tmp_path)
    late = T_NIGHT + timedelta(days=pairing.PENDING_EXPIRE_DAYS + 1)
    assert _only(_plan(log, _cache(), now=late)[0], "fund_unpaired") == {
        "schema": 1, "code": "100001", "date": DAY, "prediction_seq": 2, "reason": "no_official_label"}
    assert _only(_plan(log, _cache(window={"20261118": None}), now=late)[0], "fund_unpaired")["reason"] == "official_unusable"
    before = T_NIGHT + timedelta(days=pairing.PENDING_EXPIRE_DAYS)
    assert "fund_unpaired" not in dict(_plan(log, _cache(), now=before)[0])


# ── 修订 ─────────────────────────────────────────────────────────────
def test_revision_is_detected_even_though_the_pairing_chain_never_rewrites_a_date(tmp_path):
    """生产配对链对已有日期不改写:修订只能从最新官方观察里看出来。"""
    log = _ledger(tmp_path)
    paired_cache = _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.2})
    entries, nav_history, _ = _plan(log, paired_cache)
    log.append(entries, now=T_NIGHT)
    next_night = T_NIGHT + timedelta(days=1)
    revised = _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.31})       # 配对链仍是旧值
    entries, nav_history, _ = _plan(log, revised, now=next_night, nav_history=nav_history)
    assert _kinds(entries) == ["nav_obs", "pair_revision"]
    assert _only(entries, "nav_obs")["rows"] == [["100001", DAY, 2.31, "official_window", 2.2]]
    assert _only(entries, "pair_revision") == {"schema": 1, "code": "100001", "date": DAY, "old": 2.2, "new": 2.31,
                                               "label_source": "official_window"}
    assert nav_history["100001"][DAY] == 2.31                           # 训练历史跟着最新官方值走
    log.append(entries, now=next_night)
    entries, _, state = _plan(log, revised, now=next_night + timedelta(days=1), nav_history=nav_history)
    assert _kinds(entries) == [] and state.pending == {} and state.paired_official[KEY] == 2.31


def test_revision_to_unusable_and_fund_outside_the_universe_are_still_tracked(tmp_path):
    log = _ledger(tmp_path)
    entries, nav_history, _ = _plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": 2.2}))
    log.append(entries, now=T_NIGHT)
    next_night = T_NIGHT + timedelta(days=1)
    entries, nav_history, _ = _plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": None}),
                                    now=next_night, nav_history=nav_history, watched=())
    assert _only(entries, "pair_revision")["new"] is None
    assert _only(entries, "nav_obs")["rows"] == [["100001", DAY, None, "official_window", 2.2]]
    assert DAY not in nav_history.get("100001", {})
    log.append(entries, now=next_night)
    again, _, _ = _plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261118": None}),
                        now=next_night + timedelta(days=1), nav_history=nav_history, watched=())
    assert _kinds(again) == []
    # 那一天滚出官方窗口之后,没有新的观察可比,不再报修订
    rolled, _, _ = _plan(log, _cache(history=[_history_row(DAY, 2.2)], window={"20261230": 0.1}),
                         now=next_night + timedelta(days=2), nav_history=nav_history, watched=())
    assert "pair_revision" not in dict(rolled)


# ── 缺口与记录层现状 ─────────────────────────────────────────────────
def test_missing_capture_days_become_gap_records(tmp_path):
    log = _ledger(tmp_path)
    monday = datetime(2026, 11, 23, 15, 50, tzinfo=timezone.utc)       # 北京 11-23(周一)23:50
    entries, _, _ = _plan(log, _cache(), now=monday)
    assert [body["date"] for kind, body in entries if kind == "gap"] == ["2026-11-19", "2026-11-20", "2026-11-23"]
    entries, _, _ = _plan(log, _cache(), now=monday, today_closed=False)
    assert [body["date"] for kind, body in entries if kind == "gap"] == ["2026-11-19", "2026-11-20"]
    log.append([("gap", {"schema": 1, "date": "2026-11-19", "reason": "no_capture_batch"})], now=monday)
    entries, _, _ = _plan(log, _cache(), now=monday, today_closed=False)
    assert [body["date"] for kind, body in entries if kind == "gap"] == ["2026-11-20"]


def test_scan_keeps_only_what_the_nightly_job_needs(tmp_path):
    log = _ledger(tmp_path)
    log.append([("snapshot", {"schema": 1, "generation": 3, "digest": "a" * 64}),
                ("nav_obs", {"schema": 1, "rows": [["100001", DAY, 2.2, "official_window", None]]})], now=T_NIGHT)
    state = nightly.scan(log, today=date(2026, 11, 18))
    assert state.records == 4 and state.batch_dates == {DAY: 1} and state.snapshots == {3: "a" * 64}
    assert list(state.pending) == [KEY] and state.pending[KEY]["seq"] == 2
    assert state.first_seen == {KEY: format_ts(T_NIGHT)} and state.observed == {KEY: (2.2, "official_window")}
    assert nightly.iopv_checks_needed(state, {"100001": {DAY: 2.2}}) == [("sh510300", DAY)]
    assert nightly.iopv_checks_needed(state, {}) == []
    old = nightly.scan(log, today=date(2027, 3, 1))                     # 很久以后:还在等的预测,观察证据照样留着
    assert old.first_seen == {KEY: format_ts(T_NIGHT)} and list(old.pending) == [KEY]
    log.append([("fund_unpaired", {"schema": 1, "code": "100001", "date": DAY, "prediction_seq": 2,
                                   "reason": "no_official_label"}),
                ("nav_obs", {"schema": 1, "rows": [["100001", DAY, 2.3, "official_window", 2.2]]})],
               now=T_NIGHT + timedelta(days=1))
    closed = nightly.scan(log, today=date(2027, 3, 1))                  # 结案了、又不在保留范围里:观察随即释放
    assert closed.pending == {} and closed.observed == {} and closed.first_seen == {}
    watched = nightly.scan(log, today=date(2027, 3, 1), watch=frozenset({KEY}))   # 这一天还在官方窗口里:留最后一次观察
    assert watched.observed == {KEY: (2.3, "official_window")} and watched.first_seen == {KEY: format_ts(T_NIGHT)}


def test_observation_recorded_before_its_prediction_is_kept_while_the_prediction_waits(tmp_path):
    """净值观察先于预测入账(例如预测记的是「官方净值已经见过」的诊断):只要预测还在等,观察就留着,

    哪怕这一天早已超过回看期限、也不在此刻的官方窗口里。
    """
    log = ChainLog(tmp_path / "ledger", mirror=tmp_path / "mirror.json")
    early = datetime(2026, 9, 1, 6, 0, tzinfo=timezone.utc)
    log.append([("nav_obs", {"schema": 1, "rows": [["100001", "2026-09-01", 0.4, "official_window", None]]})], now=early)
    log.append([("batch", _batch_body(day="2026-09-01")),
                ("fund_prediction", _prediction_body(day="2026-09-01", status="diagnostic",
                                                     reasons=["official_already_known"]))],
               now=datetime(2026, 9, 1, 7, 5, tzinfo=timezone.utc))
    state = nightly.scan(log, today=date(2026, 11, 18))
    key = ("100001", "2026-09-01")
    assert state.observed == {key: (0.4, "official_window")} and state.first_seen == {key: format_ts(early)}


def test_old_day_still_in_the_official_window_is_not_recorded_again_on_every_run(tmp_path):
    """暂停披露的基金,官方窗口里留着 40 多天前的净值日:每晚都在比,不能每晚都当成「第一次见到」再记一遍。"""
    log = _ledger(tmp_path)
    stale = _cache(window={"20260901": 0.1}, code="100005")
    entries, nav_history, _ = _plan(log, stale, watched=("100005",))
    assert _only(entries, "nav_obs")["rows"] == [["100005", "2026-09-01", 0.1, "official_window", None]]
    log.append(entries, now=T_NIGHT)
    for nights in (1, 2):
        entries, nav_history, state = _plan(log, stale, now=T_NIGHT + timedelta(days=nights), nav_history=nav_history,
                                            watched=("100005",))
        assert "nav_obs" not in dict(entries)
        assert state.observed[("100005", "2026-09-01")] == (0.1, "official_window")


def test_revision_after_a_prediction_was_closed_is_recorded_once_even_for_an_old_day(tmp_path):
    """预测早已结案、净值日已超过回看期限但还在官方窗口里:后来的修订只记一次,留下的是最后一次观察。"""
    old_day, key = "2026-09-01", ("100001", "2026-09-01")
    capture_time = datetime(2026, 9, 1, 7, 5, tzinfo=timezone.utc)
    night = datetime(2026, 9, 1, 15, 50, tzinfo=timezone.utc)
    log = ChainLog(tmp_path / "ledger", mirror=tmp_path / "mirror.json")
    log.append([("batch", _batch_body(day=old_day)),
                ("fund_prediction", _prediction_body(day=old_day, anchor_input="index"))], now=capture_time)
    paired_cache = _cache(history=[_history_row(old_day, 0.1)], window={"20260901": 0.1})
    entries, nav_history, _ = _plan(log, paired_cache, now=night)
    assert _only(entries, "fund_pair")["status"] == "eligible"
    log.append(entries, now=night)                                      # 当晚配对结案
    far = night + timedelta(days=nightly.REVISION_LOOKBACK_DAYS + 10)
    revised = _cache(history=[_history_row(old_day, 0.1)], window={"20260901": 0.2})
    entries, nav_history, _ = _plan(log, revised, now=far, nav_history=nav_history)
    assert _only(entries, "nav_obs")["rows"] == [["100001", old_day, 0.2, "official_window", 0.1]]
    assert _only(entries, "pair_revision")["new"] == 0.2
    log.append(entries, now=far)
    for nights in (1, 2):
        entries, nav_history, state = _plan(log, revised, now=far + timedelta(days=nights), nav_history=nav_history)
        assert _kinds(entries) == [] and state.observed[key] == (0.2, "official_window")
        assert state.paired_official[key] == 0.2


def test_ingest_factor_history_takes_valid_close_quotes_only(tmp_path):
    state = nightly.scan(_ledger(tmp_path), today=date(2026, 11, 18))
    history = nightly.ingest_factor_history(state, {"sh000300": {DAY: 9.99, "2026-11-17": 0.1}})
    assert history["sh000300"] == {DAY: 9.99, "2026-11-17": 0.1}        # 已有的日期不覆盖
    assert history["sh510300"] == {DAY: 2.5}                            # 成交价口径,不是参考净值
    assert "sh000905" not in history                                    # 当天报价不合格的不进历史


def test_ingest_skips_the_day_after_a_factor_had_no_valid_close():
    """停牌后复牌那一天的涨跌是相对停牌前收盘的(跨了几天):上一个交易日的批次里它没有合格收盘时,不并入。"""
    state = nightly.LedgerState()
    state.recent_batches["2026-11-17"] = _batch_body(day="2026-11-17")      # sh000905 这一天的报价不合格
    resumed = _batch_body(day=DAY)
    resumed["quotes"]["sh000905"] = {"price": 6060.0, "prev_close": 6000.0, "change_pct": 1.0, "problem": ""}
    state.recent_batches[DAY] = resumed
    history = nightly.ingest_factor_history(state, {})
    assert "sh000905" not in history and history["sh000300"] == {"2026-11-17": 2.5, DAY: 2.5}
    assert nightly.spans_more_than_a_day(state.recent_batches, DAY, "sh000905")
    assert not nightly.spans_more_than_a_day(state.recent_batches, DAY, "sh000300")
    assert not nightly.spans_more_than_a_day(state.recent_batches, "2026-11-17", "sh000905")    # 再上一个交易日没有批次
    assert not nightly.spans_more_than_a_day(state.recent_batches, DAY, "sz159941")             # 上一批里没有这个因子


# ── 每晚学习 ─────────────────────────────────────────────────────────
def _training_inputs():
    days = universe.trading_days_before(date(2026, 11, 19), 150)[::-1]
    rng = np.random.default_rng(5)
    etf = dict(zip(days, rng.normal(0, 1.4, len(days)).round(4).tolist()))
    mid = dict(zip(days, rng.normal(0, 1.6, len(days)).round(4).tolist()))
    bond = dict(zip(days, rng.normal(0, 0.05, len(days)).round(4).tolist()))
    noise = rng.normal(0, 0.02, len(days))
    nav_equity = {d: round(0.7 * etf[d] + 0.2 * mid[d] + float(n), 4) for d, n in zip(days, noise)}
    nav_bond = {d: round(0.01 + 0.6 * bond[d] + float(n) / 10, 4) for d, n in zip(days, noise)}
    profiles = {
        "100001": universe.profile("100001", "测试沪深300ETF联接A", {"strategy": {"algo_id": "INDEX", "anchor": "sh510300"}}),
        "100002": universe.profile("100002", "测试纯债债券A", {"strategy": {"algo_id": "BOND", "anchor": "NONE"}}),
        "100009": universe.profile("100009", "测试新基金指数A", {"strategy": {"algo_id": "INDEX", "anchor": "sh510300"}}),
    }
    nav_history = {"100001": nav_equity, "100002": nav_bond, "100009": dict(list(nav_equity.items())[-20:])}
    factor_history = {"sh510300": etf, "sh000905": mid, "sh511010": bond}
    return profiles, nav_history, factor_history, days


def test_train_builds_params_for_every_applicable_candidate():
    profiles, nav_history, factor_history, days = _training_inputs()
    body = nightly.train(profiles, nav_history, factor_history, None)
    assert body["train_cutoff"] == days[-1] and set(body["funds"]) == {"100001", "100002"}
    assert body["rejected"] == {}
    assert body["inputs"]["profiles"] == 3 and body["inputs"]["trained_funds"] == 2
    equity = body["funds"]["100001"]
    assert set(equity) == {"lab_track_beta", "lab_combo_core", "lab_combo_ext"}
    for name, params in equity.items():
        assert params["formula_version"] == contract.CANDIDATE_BY_NAME[name].formula_version
        assert params["anchor"] == "sh510300" and params["last"] == days[-1]
    assert abs(equity["lab_combo_core"]["weights"]["sh510300"] - 0.7) < 0.08
    assert abs(equity["lab_combo_core"]["weights"]["sh000905"] - 0.2) < 0.05
    bond = body["funds"]["100002"]
    assert set(bond) == {"lab_fi_median", "lab_fi_mean", "lab_fi_few"}
    assert abs(bond["lab_fi_median"]["intercept"] - 0.01) < 0.003 and "sh511010" in bond["lab_fi_median"]["weights"]
    assert body == nightly.train(profiles, nav_history, factor_history, None)        # 同样的输入,结果逐位相同


def _previous(weights, formula_version="lab_combo_core_w120_l30_v1", anchor="sh510300"):
    return {"funds": {"100001": {"lab_combo_core": {"formula_version": formula_version, "anchor": anchor,
                                                    "weights": weights}}}}


def test_train_limits_nightly_change_only_for_the_same_formula_and_anchor():
    profiles, nav_history, factor_history, _ = _training_inputs()
    free = nightly.train(profiles, nav_history, factor_history, None)["funds"]["100001"]["lab_combo_core"]
    far = {"sh000905": 0.5}
    limited = nightly.train(profiles, nav_history, factor_history, _previous(far))["funds"]["100001"]["lab_combo_core"]
    assert "nightly_change" in limited["stats"]["capped"] and limited["weights"] != free["weights"]
    for stale in (_previous(far, formula_version="lab_combo_core_w120_l30_v0"), _previous(far, anchor="sh000300")):
        assert nightly.train(profiles, nav_history, factor_history, stale)["funds"]["100001"]["lab_combo_core"] == free


def test_train_withholds_a_candidate_whose_caps_cannot_all_hold():
    """上一份里的因子在新窗口没有数据、必须退出,而退出的量已超过变动上限:这一晚不发这个候选的参数。"""
    profiles, nav_history, factor_history, days = _training_inputs()
    body = nightly.train(profiles, nav_history, factor_history, _previous({"sh510300": 0.5, "sh999999": 0.4}))
    withheld = body["rejected"]["100001"]["lab_combo_core"]
    assert withheld["rejected"] == ["nightly_change"] and withheld["last"] == days[-1]
    assert withheld["formula_version"] == "lab_combo_core_w120_l30_v1" and withheld["anchor"] == "sh510300"
    assert set(body["funds"]["100001"]) == {"lab_track_beta", "lab_combo_ext"}
    # 同一晚重跑(训练窗口没变):保持拒发,结果逐位相同,不会因为「上一份里没有这个候选」而重新起步
    again = nightly.train(profiles, nav_history, factor_history, {"funds": body["funds"], "rejected": body["rejected"]})
    assert again["rejected"] == body["rejected"] and again["funds"] == body["funds"]
    # 下一个训练夜(多了一个净值日):重新起步,按目标权重发
    extra = universe.trading_days_before(date(2026, 11, 20), 1)[0]
    assert extra > days[-1]
    for series in factor_history.values():
        series[extra] = 0.5
    nav_history["100001"][extra] = 0.45
    nav_history["100002"][extra] = 0.01
    later = nightly.train(profiles, nav_history, factor_history, {"funds": body["funds"], "rejected": body["rejected"]})
    assert later["rejected"] == {} and later["funds"]["100001"]["lab_combo_core"]["last"] == extra


def test_the_halt_batch_is_remembered_after_it_leaves_the_recent_window(tmp_path):
    """停牌那一批之后又采了 30 批:它滚出了最近 30 批,但复牌那一批(现在最早的一批)仍然知道上一个交易日没有合格收盘。"""
    days = universe.trading_days_before(date(2026, 11, 19), nightly.RECENT_BATCHES + 1)[::-1]
    log = ChainLog(tmp_path / "ledger", mirror=tmp_path / "mirror.json")
    halted = _batch_body(day=days[0])
    halted["quotes"]["sh000300"] = {"price": 4100.0, "prev_close": 4000.0, "change_pct": 2.5, "problem": "stale_date"}
    log.append([("batch", halted)] + [("batch", _batch_body(day=day)) for day in days[1:]], now=T_CAPTURE)
    state = nightly.scan(log, today=date(2026, 11, 19))
    assert list(state.recent_batches)[0] == days[1] and state.evicted == (days[0], frozenset({"sh000300", "sh000905"}))
    history = nightly.ingest_factor_history(state, {})
    assert days[1] not in history["sh000300"] and history["sh000300"][days[2]] == 2.5 and history["sh510300"][days[1]] == 2.5
    # 再采一批:复牌那一批也滚出去了,滚出去的换成它(它的报价合格)
    log.append([("batch", _batch_body(day="2026-11-19"))], now=T_NIGHT)
    state = nightly.scan(log, today=date(2026, 11, 20))
    assert state.evicted == (days[1], frozenset({"sh000905"})) and days[2] in nightly.ingest_factor_history(state, {})["sh000300"]
    # 日线已经标成不能用的日子(值为空),批次并入时不覆盖
    assert nightly.ingest_factor_history(state, {"sh000300": {days[2]: None}})["sh000300"][days[2]] is None


def test_mutual_is_not_a_training_label_even_with_legacy_window():
    cache = _cache([_history_row(DAY, 1.0)], {"20261118": 1.0}, {"date": DAY}, code="968998")
    assert not pairing.paired_labels(cache)
    assert not pairing.latest_official(cache)
