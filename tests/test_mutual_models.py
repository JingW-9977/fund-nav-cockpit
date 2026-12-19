"""互认份额按已登记的市场、计价和共同开市日估值与评估。"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from core import hk_mutual
from core.candidate_lab import nightly, pairing, second_source, universe
from core.candidate_lab import overseas as ov
from core.candidate_lab.chainlog import format_ts
from core.candidate_lab.store import LabStore
from core.engine.monitor import LiveMonitorEngine
from core.valuation import champion, champion_display, mutual_sessions as ms, overnight_identity
from core.valuation import evidence_ledger
from scripts import candidate_lab

CODE = "968997"
CN = "sh000300"
DAY = "2026-11-11"
BJ = timezone(timedelta(hours=8))


def entry(anchor=CN, hedge=None):
    strategy = {"anchor": anchor, "desc": "示例参考", "algo_id": "BOND" if anchor == ms.MEAN else "INDEX", "anchor_source": "manual"}
    if hedge is None:
        strategy["mutual_alignment"] = ms.JOINT
    else:
        strategy["fx_hedged"] = hedge
    return {"strategy": strategy,
            "actual": {"date": DAY, "base_date": "2026-11-10", "official_source": "hk_mutual", "nav": "1.0100",
                       "base_nav": "1.0000", "rate": 1, "dividend": "0", "official_window": {"20261111": 1},
                       "mutual_days": {DAY: {"state": "verified", "base_nav": "1.0000", "base_date": "2026-11-10"}}},
            "error_history": [{"date": DAY, "official": 1, "diff_display": 0.2}]}


def quote(day, rate, time="1500"):
    return {"date": day, "change_pct": rate, "volume": 1, "time": time}


def test_joint_session_waits_for_earlier_closes_and_keeps_them_across_restart(monkeypatch):
    initial = entry()
    engine = LiveMonitorEngine()
    now = datetime(2026, 12, 28, 15, 30, tzinfo=BJ)
    monkeypatch.setattr("core.engine.monitor._now_bjt", lambda: now)
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: now.date())
    # 圣诞节内地照常开市，下一净值日含 25 日和 28 日两场。
    assert ms.market_sessions("20261228", "cn") == ["20261225", "20261228"]
    strategy = initial["strategy"]
    def rate(data, q):
        return engine._model_inputs(strategy, {CN: q}, {}, False, "20261224", code=CODE, entry=data)[0]

    assert rate(initial, quote("20261225", 3.0, "1400")) is None
    assert ms.daytime_rate(initial, strategy, quote("20261224", 2.0), 2.0, 0, now)[0] is None
    assert rate(initial, quote("20261228", -1.0)) is None
    assert rate(initial, quote("20261225", 2.0)) is None
    fresh = json.loads(json.dumps(initial))
    assert rate(fresh, quote("20261228", -1.0)) == pytest.approx(0.98)
    assert rate(fresh, quote("20261228", -1.0)) == pytest.approx(0.98)
    assert engine._multi_session_gate_reasons(CODE, "示例", "20261228", CN) == ("multi_session_target",)
    assert engine._multi_session_gate_reasons(CODE, "示例", "20261229", CN) == ()
    fresh[ms.QUOTES_KEY]["20261225"]["anchor"] = "sh000905"
    assert rate(fresh, quote("20261228", -1.0)) is None
    engine._clear_anchor_derived(initial)
    assert ms.QUOTES_KEY not in initial


def test_hk_daytime_uses_hk_calendar_and_explicit_session_instead_of_name():
    day, anchor = "20261008", "hkHSI"
    sessions = ms.market_sessions(day, "hk")
    assert len(sessions) > 1 and sessions[-1] == day
    assert ms.learning_gate(day, "hk") == "multi_session_target"
    assert ms.learning_gate("20250109", "hk") == "session_calendar_unknown"
    assert LiveMonitorEngine._multi_session_gate_reasons(CODE, "", "20261111", anchor) == ()
    assert overnight_identity.classify("示例环球", anchor, CODE) == overnight_identity.DAYTIME
    assert overnight_identity.classify("示例", "usNDX", CODE) == overnight_identity.OVERNIGHT
    item = entry(anchor, False)
    for s in sessions:
        now = datetime.strptime(s + "1700", "%Y%m%d%H%M")
        value, fx = ms.daytime_rate(item, item["strategy"], quote(s, 1.0, "1610"), 1.2, .2, now)
        if s != day:
            assert value is None
    assert value == pytest.approx((1.012 ** len(sessions) - 1) * 100)
    assert fx == pytest.approx((1.012 ** len(sessions) - 1.01 ** len(sessions)) * 100, abs=1e-6)


def test_daytime_joint_strategy_is_manual_only_and_mean_needs_five_verified_days(monkeypatch):
    data = entry(ms.MEAN)
    engine = LiveMonitorEngine()
    target, decided = engine._mutual_strategy(CODE, {"anchor": ms.MEAN, "mutual_alignment": "joint"}, None)
    assert decided and hk_mutual.strategy_ready(target)
    assert not hk_mutual.strategy_ready({**target, "mutual_alignment": None})
    assert not hk_mutual.strategy_ready({**target, "anchor_source": "auto"})
    assert not hk_mutual.strategy_ready({**target, "fx_hedged": True})
    assert not hk_mutual.strategy_ready({**target, "anchor": CN})
    assert not engine._mutual_strategy(CODE, {"anchor": CN}, None)[1]
    assert not engine._compute_bond_averages([CODE], {CODE: data})
    act = data["actual"]
    for d in ("20261105", "20261106", "20261109", "20261110"):
        act["official_window"][d] = 0.5
        act["mutual_days"][date.fromisoformat(d).isoformat()] = {"state": "verified"}
    cache = {CODE: data}
    assert engine._compute_bond_averages([CODE], cache) == {CODE: 0.6}
    fund = {"code": CODE, "name": "示例债券", "shares": Decimal(100), "cost": Decimal(1), "total_cost": Decimal(100)}
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2026, 11, 12))
    row = engine._estimate_fund(fund, cache, {}, {CODE: 0.6}, "20261112", set())
    assert row["est_source"] == "均值" and row["est_rate"] == 0.6
    assert "20261112" in data["pending_estimates"]
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2026, 12, 25))
    row = engine._estimate_fund(fund, cache, {}, {CODE: 0.6}, "20261225", set())
    assert row["est_source"] == "官方"
    assert "20261225" not in data["pending_estimates"]
    act["mutual_days"]["2026-11-09"]["state"] = "coverage"
    assert not engine._compute_bond_averages([CODE], cache)


def test_mean_day_after_hk_holiday_uses_previous_joint_day():
    from web.services.daily_pnl_service import _day_mean_estimate_rate, _should_echo_yesterday
    row = {"code": CODE, "anchor_code": ms.MEAN, "est_rate": 0.12, "est_source": "均值", "effective_date": "20261228"}
    act = {"date": "2026-12-24"}
    assert _day_mean_estimate_rate(row, "20261228", act) == Decimal("0.12")
    assert not _should_echo_yesterday(act, row, False, "2026-12-28")
    assert _day_mean_estimate_rate(row, "20261228", {"date": "2026-12-23"}) is None
    assert _day_mean_estimate_rate({**row, "effective_date": "20261225"}, "20261225", act) is None


def test_labels_follow_verified_conclusions_without_premature_pair_or_legacy_label():
    data = entry()
    cache = {CODE: data}
    assert pairing.paired_labels(cache) == {CODE: {DAY: 1}}
    assert pairing.latest_official(cache)[CODE][DAY][0] == 1
    data["actual"]["mutual_days"][DAY]["state"] = "dividend"
    assert pairing.latest_official(cache)[CODE][DAY][0] is None
    assert pairing.paired_labels(cache) == {}
    data["actual"]["mutual_days"][DAY]["state"] = "verified"
    data["actual"].update(nav="1.0200", rate=2, official_window={"20261111": 2})
    assert pairing.paired_labels(cache) == {}
    data["error_history"][0]["official"] = 2
    assert pairing.paired_labels(cache)[CODE][DAY] == 2
    del data["actual"]["official_source"]
    assert not pairing.latest_official(cache) and not pairing.paired_labels(cache)
    assert not universe.applicable(universe.profile(CODE, "示例", data))
    assert not ov.applicable(ov.profile(CODE, "示例", data), ov.LABS["us"])


def test_joint_capture_and_training_gate_and_history_isolation(monkeypatch, tmp_path):
    from core import config, mutual_history
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    records = [{"_mutual_code": CODE, "FSRQ": DAY, "JZZZL": "1.0", "FHFCZ": "0"},
               {"_mutual_code": CODE, "FSRQ": "2026-11-10", "JZZZL": "1.0", "PENDING": "coverage"},
               {"_mutual_code": "968999", "FSRQ": "2026-11-09", "JZZZL": "9", "FHFCZ": "1"}]
    monkeypatch.setattr(mutual_history, "records", lambda *a, **kw: records)
    assert candidate_lab._nav_pages(None, CODE, 1, data_dir=tmp_path) == {DAY: 1.0}
    assert candidate_lab._nav_pages(None, CODE, 1, data_dir=tmp_path / "other") is None
    prof = universe.profile(CODE, "示例美国成长", entry())
    assert prof["session_family"] == "cn" and universe.applicable(prof)
    assert evidence_ledger.alignment_mode_for(CODE, "cn") == "cn_nav_day:mutual_joint"
    assert universe.training_nav(prof, {DAY: 1, "2026-12-28": 4}) == {DAY: 1}
    assert "multi_session_target" in universe.admission(prof, {}, date(2026, 12, 28))[1]
    fixed = universe.profile(CODE, "示例", entry(ms.MEAN))
    assert {s.family for s in universe.applicable(fixed)} == {"fixed_income"}
    assert nightly.train({CODE: fixed}, {}, {}, None)["funds"] == {}


def test_hedge_separates_rates_history_and_replay():
    lab = ov.LABS["us"]
    hedge = ov.profile(CODE, "示例", entry("usNDX", True))
    other = "968999"
    unhedged = ov.profile(other, "示例", entry("usNDX", False))
    assert hedge["lab"] == "us" and ov.applicable(hedge, lab)
    assert "multi_session_target" in ov.admission(hedge, {}, date(2026, 10, 8))[1]
    day = date(2026, 11, 11)
    history = {(day - timedelta(days=n)).isoformat(): n / 1000 for n in range(1, 120)}
    quotes = {"usNDX": {"market": "us", "close": 101, "prev_close": 100, "cash": 0, "split": 1}}
    entries = ov.build_batch(lab=lab, target=day, session=DAY, now=datetime(2026, 11, 12, 6, tzinfo=BJ),
                             profiles={CODE: hedge, other: unhedged}, nav_history={CODE: history, other: history},
                             quotes=quotes, fx_leg={"rates": {"USD": {"prev": "1.0", "cur": "1.01"}}},
                             snapshot=None, snapshot_note="", registered_snapshots={}, known_official={}, fetch_meta={})
    batch, left, right = (item[1] for item in entries)
    assert left["status"] == right["status"] == "eligible"
    assert left["preds"]["lab_ov_track_unit"] == 1
    assert right["preds"]["lab_ov_track_unit"] == pytest.approx(2.01)
    for row in [left, right]:
        assert ov.recompute(batch, row, {})["preds"] == row["preds"]
    choice = champion_display.Choice("us", "lab_ov_track_unit", "tracking", "lab_ov_track_unit_v1", 1, "fixed")
    assert champion_display._frozen_prediction(CODE, choice, {"funds": {CODE: left}},
                                                "usNDX", mutual_strategy=entry("usNDX", False)["strategy"])[0] is None
    current = entry("usNDX", True)["strategy"]
    assert champion_display._frozen_prediction(CODE, choice, {"funds": {CODE: left}},
                                                "usNDX", mutual_strategy=current)[0] == pytest.approx(1.0)
    assert champion_display._frozen_prediction(CODE, choice, {"funds": {CODE: left}},
                                                "usNDX", mutual_strategy={**current, "started": "changed"})[0] is None
    rows = ov.backfill_factor_history(lab, {"usNDX": {DAY: 1.0}}, {}, {}, ["2026-11-10", DAY], include_local=True)
    assert rows == {"local:usNDX": {DAY: 1.0}}
    rows = second_source.masked(rows, {"excluded": {"usNDX": {DAY: True}}})
    assert rows["local:usNDX"][DAY] is None


def test_mutual_pair_revision_withdrawal_and_registration_boundary():
    data = entry("usNDX", True)
    data["strategy_ts"] = 1
    reg = universe.registration(CODE, data)
    prediction = {"body": {"code": CODE, "date": DAY, "facts": reg, "status": "eligible",
                           "preds": {"test": 1.1}}, "seq": 1, "ts": "2026-11-11"}
    def pair():
        return pairing.build_pair(prediction, official=1.0, label_source=pairing.LABEL_PAIRED, current=1.0,
                                  first_seen="2026-11-12", baseline=pairing.baselines({CODE: data})[CODE][DAY],
                                  check="not_applicable", expired=False)
    saved = pair()
    assert saved["status"] == "eligible"
    records = [{"kind": "fund_pair", "body": saved, "ts": "2026-11-12"}]
    assert champion.samples_from_records(records, before_ts="2026-11-15",
                                         mutual_registrations={CODE: reg["mutual_registration"]})[CODE]
    data["strategy_ts"] = 2
    assert pair()["reasons"] == ["mutual_registration_changed"]
    current = universe.registration(CODE, data)
    assert not champion.samples_from_records(records, before_ts="2026-11-15",
                                             mutual_registrations={CODE: current["mutual_registration"]})
    # 最早日失去前值不作旧标签作废处理。窗口中间撤日，从训练和合格样本两侧移除。
    data["actual"]["mutual_days"]["2026-11-09"] = {"state": "boundary"}
    data["actual"]["official_window"]["20261109"] = None
    assert set(pairing.latest_official({CODE: data})[CODE]) == {DAY}
    latest = {CODE: {"2026-11-10": (1.0, pairing.LABEL_WINDOW), "2026-11-12": (2.0, pairing.LABEL_WINDOW)}}
    changed, new = pairing.observe(latest, {CODE: {DAY: 1.0}}, [CODE], {})
    assert DAY not in new[CODE]
    state = nightly.LedgerState()
    state.paired_official[(CODE, DAY)] = 1.0
    events = nightly.plan(state, paired={}, latest=latest, baselines={}, new_rows=changed, now_ts="2026-11-13",
                          today=date(2026, 11, 13), today_closed=False, etf_prev_nav={})
    assert any(kind == "pair_revision" and row["date"] == DAY and row["new"] is None for kind, row in events)


@pytest.mark.parametrize("lab,anchor", [("hk", "hkHSI"), ("us", "usNDX")])
def test_offline_hedge_uses_local_leg_for_baseline_and_candidate_and_excludes_multi(lab, anchor):
    from core.valuation import offline

    other = "968999"
    profiles = {code: ov.profile(code, "示例", entry(anchor, hedge)) for code, hedge in ((CODE, True), (other, False))}
    multi, absent = "2026-10-08", "2026-11-12"
    nav = {code: {multi: 4.1, DAY: 1.1, absent: 2.1} for code in profiles}
    factors = {anchor: {multi: 3.4, DAY: 2, absent: 2}, "local:" + anchor: {multi: 3, DAY: 1}}
    panel = offline.walk_forward(profiles, nav, factors, days=[multi, DAY, absent], lab=lab)["panel"]
    assert [row["day"] for row in panel[CODE]] == [DAY]
    assert [row["day"] for row in panel[other]] == [DAY, absent]
    for code, expected in ((CODE, 1), (other, 2)):
        assert panel[code][0]["baseline"] == panel[code][0]["preds"]["lab_ov_track_unit"] == expected


def test_offline_panel_skips_disputed_local_and_converted_legs(tmp_path, monkeypatch):
    from scripts import valuation_offline as script

    anchor, prior = "usNDX", "2026-11-10"
    store = LabStore(tmp_path, ov.LABS["us"].store_name)
    profiles = {code: ov.profile(code, "示例", entry(anchor, hedged))
                for code, hedged in ((CODE, True), ("968998", False))}
    monkeypatch.setattr(script, "_lab_inputs", lambda data_dir, lab: (profiles, store))
    monkeypatch.setattr(script.base, "_second_source_on", lambda: True)
    now = datetime(2026, 11, 12, tzinfo=BJ)
    history = {day: 0.5 for day in universe.trading_days_before(now.date(), 100)}
    store.save_nav_history(dict.fromkeys(profiles, history), now)
    store.save_factor_history({anchor: {prior: 2, DAY: 2}, "local:" + anchor: {prior: 1, DAY: 1}}, now)
    store.save_second_source({**second_source.empty_state(), "excluded": {anchor: {DAY: True}}}, now)
    panel = script.build_panel(tmp_path, days=2, retrain_every=2, lab="us")["panel"]
    assert set(panel) == set(profiles)
    assert all([row["day"] for row in rows] == [prior] for rows in panel.values())
    assert store.load_factor_history()["local:" + anchor][DAY] == 1


def test_mean_after_holiday_uses_joint_gate_for_admission_training_display_and_replay(monkeypatch):
    from core.valuation import offline

    data = entry(ms.MEAN)
    prof = universe.profile(CODE, "示例", data)
    target = "2026-12-28"
    nav = {"2026-12-18": 1, "2026-12-21": 2, "2026-12-22": 3, "2026-12-23": 4, "2026-12-24": 5,
           "2026-12-25": 9, target: 6}
    filtered = universe.training_nav(prof, nav)
    assert target in filtered and "2026-12-25" not in filtered
    assert "multi_session_target" not in universe.admission(prof, nav, date.fromisoformat(target))[1]
    assert offline._baseline_proxy(prof, filtered, None, target) == 3
    filtered.pop("2026-12-21")
    assert offline._baseline_proxy(prof, filtered, None, target) is None
    data["strategy"]["mutual_family"] = "fixed_income"
    choice = champion_display.Choice("cn", "示例", "fixed_income", "v1", 1, "fixed")
    monkeypatch.setattr(champion_display, "live_rate", lambda *a, **k: (0.2, "", {}))
    result = champion_display.display_value(
        CODE, choice, anchor=ms.MEAN, prices={}, target_compact="20261228",
        now=datetime(2026, 12, 28, 13, tzinfo=BJ), quote_is_live=True, overseas_source=False,
        mutual_strategy=data["strategy"])
    assert result[0] == 0.2


def _seed_prediction(tmp_path, data):
    row = {"code": CODE, "date": DAY, "facts": universe.registration(CODE, data), "status": "eligible",
           "preds": {"test": 1.1}}
    LabStore(tmp_path).ledger().append([("fund_prediction", row)], now=datetime(2026, 11, 11, 7, tzinfo=BJ))


def _night(tmp_path, data, stamp, *, crash=False):
    # 每轮重开实例。模拟追加记录后、训练历史保存前崩溃。
    store = LabStore(tmp_path)
    ledger = store.ledger()
    cache = {CODE: data}
    latest = pairing.latest_official(cache)
    watch = {(CODE, day) for day in latest[CODE]}
    state, history = candidate_lab._resume_nav(store, ledger, stamp.date(), watch)
    rows, history = pairing.observe(latest, history, [CODE], state.observed)
    writes = nightly.plan(
        state, paired=pairing.paired_labels(cache), latest=latest, baselines=pairing.baselines(cache),
        new_rows=rows, now_ts=format_ts(stamp), today=stamp.date(), today_closed=False, etf_prev_nav={})
    candidate_lab._include_resumed_labels(writes, history)
    if crash:
        ledger.append(writes, now=stamp)
    else:
        candidate_lab._save_observations(store, ledger, state, writes, history, stamp)
    return writes


@pytest.mark.parametrize("withdraw", [True, False])
def test_ledger_retry_after_revision_restores_only_reverified_original_pair(tmp_path, withdraw):
    data = entry()
    actual = data["actual"]
    _seed_prediction(tmp_path, data)
    start = datetime(2026, 11, 12, tzinfo=BJ)
    _night(tmp_path, data, start)
    assert LabStore(tmp_path).load_nav_history()[CODE][DAY] == 1

    def scoring(before):
        ledger = LabStore(tmp_path).ledger()
        ledger.verify()
        scores = champion.samples_from_records(
            ledger.iter_records(), before_ts=format_ts(before),
            mutual_registrations={CODE: universe.registration(CODE, data)["mutual_registration"]})
        return scores.get(CODE, [])

    # 滚动回看期之后仍能识别同一窗口内的撤回，缺日和显式待核均只追加一次。
    later = start + timedelta(days=48)
    for day in ("20261110", "20261112"):
        actual["official_window"][day] = 0.5
        actual["mutual_days"][pairing.iso_day(day)] = {"state": "verified"}
    if withdraw:
        del actual["official_window"]["20261111"]
        del actual["mutual_days"][DAY]
    else:
        actual["mutual_days"][DAY]["state"] = "coverage"
    written = _night(tmp_path, data, later, crash=True)
    assert [kind for kind, _ in written] == ["nav_obs", "pair_revision"]
    assert _night(tmp_path, data, later) == []
    assert DAY not in LabStore(tmp_path).load_nav_history()[CODE]
    assert scoring(later)[0].official == 1
    verified = later + timedelta(days=1)
    assert scoring(verified) == []
    actual["official_window"]["20261111"] = 1.5
    actual["mutual_days"][DAY] = {"state": "verified"}
    actual.update(nav="1.0150", rate=1.5)
    # 主链仍是旧标签时只观察，不让旧误差重新入选。
    assert [kind for kind, _ in _night(tmp_path, data, verified)] == ["nav_obs"]
    restored = verified + timedelta(minutes=5)
    data["error_history"][0].update(official=1.5, diff_display=-0.3)
    assert [kind for kind, _ in _night(tmp_path, data, restored)] == ["pair_revision"]
    assert not _night(tmp_path, data, restored)
    assert scoring(restored) == []
    assert scoring(restored + timedelta(minutes=1)) == [champion.Sample(DAY, {"test": -0.4}, -0.3, 1.5)]
    data["strategy_ts"] = 2
    assert not scoring(restored + timedelta(minutes=2))


def test_restart_replays_only_uncommitted_observations_and_keeps_later_dividend(tmp_path):
    first, second = "2026-11-09", "2026-11-10"
    store = LabStore(tmp_path)
    stamp = datetime(2026, 11, 12, tzinfo=BJ)
    store.save_nav_history({CODE: {first: 2, second: 3}}, stamp, observed_through=0)
    ledger = store.ledger()
    ledger.append([("nav_obs", {"rows": [[CODE, first, None, pairing.LABEL_WINDOW, 2],
                                         [CODE, second, 0.4, pairing.LABEL_WINDOW, 3]]})], now=stamp)
    # 模拟追加成功，训练历史仍是旧的。重启时实时窗口已前移。
    latest = {CODE: {DAY: (1, pairing.LABEL_WINDOW)}}
    state, history = candidate_lab._resume_nav(LabStore(tmp_path), ledger, stamp.date())
    rows, history = pairing.observe(latest, history, [CODE], state.observed)
    assert rows == [[CODE, DAY, 1, pairing.LABEL_WINDOW, None]]
    assert history == {CODE: {second: 0.4, DAY: 1}}
    candidate_lab._save_observations(store, ledger, state, [("nav_obs", {"rows": rows})], history, stamp)
    # 分红证据补齐，当日收益从 0.4 修订为 0.8。再次重启不重新套用早已落地的 0.4。
    candidate_lab._merge_history(history[CODE], {second: 0.8, DAY: 2}, None, code=CODE, latest=latest)
    store.save_nav_history(history, stamp, observed_through=2)
    state, restored = candidate_lab._resume_nav(LabStore(tmp_path), ledger, stamp.date())
    assert not state.unapplied
    assert pairing.observe(latest, restored, [CODE], state.observed) == ([], {CODE: {second: 0.8, DAY: 1}})


def test_legacy_training_keeps_newer_history_and_handles_crash_while_upgrading(tmp_path, monkeypatch):
    store = LabStore(tmp_path)
    stamp = datetime(2026, 11, 12, tzinfo=BJ)
    store.save_nav_history({CODE: {DAY: 1.5}}, stamp)
    ledger = store.ledger()
    ledger.append([("nav_obs", {"rows": [[CODE, DAY, 1, pairing.LABEL_WINDOW, None]]})], now=stamp)
    state, history = candidate_lab._resume_nav(store, ledger, stamp.date())
    assert history[CODE][DAY] == 1.5
    original = store.save_nav_history

    def crash(rows, stamp, *, observed_through):
        if observed_through == 2:
            raise OSError("模拟中断")
        original(rows, stamp, observed_through=observed_through)

    monkeypatch.setattr(store, "save_nav_history", crash)
    day = "2026-11-12"
    with pytest.raises(OSError, match="模拟中断"):
        candidate_lab._save_observations(store, ledger, state, [
            ("nav_obs", {"rows": [[CODE, day, 0.5, pairing.LABEL_WINDOW, None]]})
        ], {CODE: {DAY: 1.5, day: 0.5}}, stamp)
    assert store.load_nav_checkpoint() == ({CODE: {DAY: 1.5}}, 1)
    _, history = candidate_lab._resume_nav(LabStore(tmp_path), ledger, stamp.date() + timedelta(days=60))
    assert history == {CODE: {DAY: 1.5, day: 0.5}}


@pytest.mark.parametrize("age,eligible", [(29, True), (31, False)])
def test_outage_uses_primary_pair_outside_window_without_backdating_or_extending_expiry(tmp_path, age, eligible):
    data = entry()
    _seed_prediction(tmp_path, data)
    data["actual"].update(date="2026-12-09", official_window={"20261209": 1},
                          mutual_days={"2026-12-09": {"state": "verified"}})
    now = datetime(2026, 11, 11, tzinfo=BJ) + timedelta(days=age)
    writes = _night(tmp_path, data, now)
    [pair] = [body for kind, body in writes if kind == "fund_pair"]
    assert pair["official_first_seen"] == format_ts(now)
    assert (pair["status"] == "eligible") is eligible
    assert not _night(tmp_path, data, now)


@pytest.mark.parametrize("error", [FileNotFoundError, RuntimeError, ValueError])
def test_champion_cache_failure_becomes_input_error(tmp_path, monkeypatch, error):
    from core import quant_cache_store
    from scripts import valuation_champion as vc

    def broken(*a):
        raise error("缓存变化")

    (tmp_path / "quant_cache").mkdir()
    monkeypatch.setattr(universe, "fund_names", lambda root: {CODE: "示例"})
    monkeypatch.setattr(quant_cache_store, "read_cache_at", broken)
    with pytest.raises(vc.InputError, match="缓存变化") as caught:
        vc._load_samples(tmp_path, "2026-12-01", None)
    assert isinstance(caught.value.__cause__, error)


def test_weekly_counts_only_ready_mutual_shares(tmp_path):
    from scripts import valuation_weekly as weekly

    path = tmp_path / "users" / "u1" / "funds.json"
    path.parent.mkdir(parents=True)
    funds = [{"code": code, "name": "示例", "shares": "1", "cost": "1"} for code in (CODE, "968996")]
    path.write_text(json.dumps({"funds": funds}))
    (tmp_path / "quant_engine_cache.json").write_text(json.dumps({CODE: entry(), "968996": {}}))
    report = weekly.build_report(tmp_path, datetime(2026, 12, 21, tzinfo=BJ))
    assert report["funds"] == report["share_classes"]["portfolios"] == report["profile"]["unprofiled"] == 1


def test_new_local_columns_backfill_in_batches_without_delaying_recent_repairs(tmp_path, monkeypatch):
    from scripts import candidate_lab_ov as job
    from core.candidate_lab import contract

    codes = sorted(ov.US_ETF)[:job.LOCAL_BACKFILL_LIMIT + 2]
    assert len(codes) > job.LOCAL_BACKFILL_LIMIT
    stamp = datetime(2026, 11, 12, tzinfo=BJ)
    last = date.fromisoformat(DAY)
    old = job._span(last, 100)[:-job.REPAIR_NAV_DAYS]
    history = {code: dict.fromkeys(old, 2) for code in codes}
    parsed = dict.fromkeys(codes)
    long_calls = []
    regular = []

    def inputs(session, group, count, *, parsed, recorded):
        if parsed is None:
            long_calls.append(set(group))
            days = job._span(last, job.BACKFILL_DAYS)
        else:
            regular.append(set(group))
            days = [DAY]
        return {"local": {code: dict.fromkeys(days, 1) for code in group}, "cn": {}, "references": 0,
                "partial": {}, "failed": {}}

    monkeypatch.setattr(job, "_history_inputs", inputs)
    monkeypatch.setattr(job, "fetch_mid", lambda *a, **k: ({}, None))
    for i in range(3):
        store = LabStore(tmp_path, ov.LABS["us"].store_name)
        if i:
            history = store.load_factor_history()
        report = job._repair_factor_history(
            None, ov.LABS["us"], history, codes, last, last + timedelta(days=i), parsed, None, include_local=True,
            store=store)
        store.save_factor_history(history, stamp + timedelta(days=i))
        assert len(report["local_backfill"]) <= job.LOCAL_BACKFILL_LIMIT
        assert all(history["local:" + code][DAY] == 1 and history[code][old[-1]] == 2 for code in codes)
        assert bool(report["local_deferred"]) == (i == 0)
    assert regular == [set(codes)] * 3
    assert len(long_calls) == 2 and long_calls[0].isdisjoint(long_calls[1])
    assert all(len(history["local:" + code]) >= contract.TRAIN_MIN_ROWS for code in codes)
