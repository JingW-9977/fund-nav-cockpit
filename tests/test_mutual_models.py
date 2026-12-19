"""互认份额按已登记的市场、计价和共同开市日估值与评估。"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from core import hk_mutual
from core.candidate_lab import nightly, pairing, second_source, universe
from core.candidate_lab import overseas as ov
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
