"""逐代码的展示身份在展示账本里的落地(v1.15.2,统一估值系统分支三)。

被候选记账台的候选接管展示的行,按它自己那一段的身份记进展示账本;没被接管的行照旧按全局展示策略版本。
身份不同的样本各配各的、各进各的历史;官净到达时开关已经变了,采集那天的样本仍按它自己的身份配对。
"""
from datetime import datetime

import pytest

from core.timeutil import BJT
from core.valuation import champion_model, display_evidence, evidence_gate
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from web.services import api_service

MODEL = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
         "generation": 3, "segment": 1}
IDENTITY = champion_model.display_identity(_DISPLAY_POLICY_VERSION, MODEL)
IDENTITY_2 = champion_model.display_identity(_DISPLAY_POLICY_VERSION, {**MODEL, "segment": 3})
BASE = {"code": "A", "effective_date": "2026-09-28", "actual": {"date": "2026-09-25", "rate": 0.0}}
TAKEN = {**BASE, "est_source": "记账台·组合", "_display_identity": IDENTITY}
PLAIN = {**BASE, "est_source": "拟合"}
OFFICIAL = {"code": "A", "est_rate": 0.1, "est_source": "官方", "effective_date": "2026-09-28",
            "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": "2.0"}}


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "display_evidence.json")
    display_evidence._LAST_SEEN.clear()
    yield
    display_evidence._LAST_SEEN.clear()


def _at(monkeypatch, moment):
    fixed = datetime.fromisoformat(moment).replace(tzinfo=BJT)
    monkeypatch.setattr(display_evidence, "now_bjt", lambda: fixed)


def _record(rows, scope="u1"):
    return display_evidence.record_display_batch(rows, display_policy_version=_DISPLAY_POLICY_VERSION, scope=scope)


def _pending(code="A", day="20260928"):
    return display_evidence.load_display_evidence()["pending"].get(code, {}).get(day, {})


def _history(version, code="A"):
    return display_evidence.display_histories(display_policy_version=version).get(code, [])


def test_taken_over_row_is_recorded_and_paired_under_its_own_identity(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    assert _record([{**TAKEN, "est_rate": 0.3}])
    assert set(_pending()) == {IDENTITY}
    _at(monkeypatch, "2026-09-28T21:00:00")
    assert _record([OFFICIAL])
    assert _pending() == {}
    rows = _history(IDENTITY)
    assert len(rows) == 1 and rows[0]["estimate"] == 0.3 and rows[0]["diff"] == pytest.approx(0.2)
    assert rows[0]["display_policy_version"] == IDENTITY and rows[0]["source"] == "记账台·组合"
    assert _history(_DISPLAY_POLICY_VERSION) == [], "候选展示的日子不进现行算法那一段的统计"


def test_ordinary_rows_are_unchanged(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    assert _record([{**PLAIN, "est_rate": 0.2}])
    assert set(_pending()) == {_DISPLAY_POLICY_VERSION}
    _at(monkeypatch, "2026-09-28T21:00:00")
    assert _record([OFFICIAL])
    assert len(_history(_DISPLAY_POLICY_VERSION)) == 1 and _history(IDENTITY) == []


def test_sample_still_pairs_after_the_switch_changed_overnight(monkeypatch):
    """采集那天展示的是候选;官净到达时今天的行已不带这个身份(开关关了),样本照样按原身份配对。"""
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**TAKEN, "est_rate": 0.3}])
    _at(monkeypatch, "2026-09-29T10:00:00")
    next_day = {"code": "A", "est_rate": 0.5, "est_source": "拟合", "effective_date": "2026-09-29",
                "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": "2.0"}}
    assert _record([next_day])
    assert len(_history(IDENTITY)) == 1 and _history(IDENTITY)[0]["diff"] == pytest.approx(0.2)
    assert set(_pending(day="20260929")) == {_DISPLAY_POLICY_VERSION}
    assert _pending(day="20260928") == {}


def test_two_segments_of_one_day_each_get_their_own_row(monkeypatch):
    """同一天先按现行算法展示、打开开关后按候选展示:两个身份各留一个样本,各配各的。"""
    _at(monkeypatch, "2026-09-28T10:00:00")
    _record([{**PLAIN, "est_rate": 0.2}])
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**TAKEN, "est_rate": 0.3}])
    assert set(_pending()) == {_DISPLAY_POLICY_VERSION, IDENTITY}
    _at(monkeypatch, "2026-09-28T21:00:00")
    _record([OFFICIAL])
    assert _pending() == {}
    assert [row["estimate"] for row in _history(IDENTITY)] == [0.3]
    # 现行算法那个样本最后一次展示在收盘前:按既有规则记诊断,不当成最终展示配对
    diag = display_evidence.display_diagnostic_rows(display_policy_version=_DISPLAY_POLICY_VERSION).get("A", [])
    assert [row["reason"] for row in diag] == ["display_pre_close"]
    assert _history(_DISPLAY_POLICY_VERSION) == []


def test_reopened_switch_is_a_separate_segment(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**TAKEN, "est_rate": 0.3}])
    _record([{**TAKEN, "est_rate": 0.35, "_display_identity": IDENTITY_2}])
    assert set(_pending()) == {IDENTITY, IDENTITY_2}
    _at(monkeypatch, "2026-09-28T21:00:00")
    _record([OFFICIAL])
    assert [row["estimate"] for row in _history(IDENTITY)] == [0.3]
    assert [row["estimate"] for row in _history(IDENTITY_2)] == [0.35]


def test_candidate_identity_on_an_ordinary_row_is_ignored(monkeypatch):
    """身份对、来源标签却不是候选的:按全局版本记。"""
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**PLAIN, "_display_identity": IDENTITY, "est_rate": 0.3}])
    assert set(_pending()) == {_DISPLAY_POLICY_VERSION}


@pytest.mark.parametrize("identity", ["display_policy_v9", None, {"x": 1}, _DISPLAY_POLICY_VERSION])
def test_candidate_display_without_its_identity_is_not_recorded(monkeypatch, identity):
    """标签是记账台候选的展示,却没带着候选身份:身份不明,不记——不能落到全局版本那一段里。"""
    _at(monkeypatch, "2026-09-28T15:05:00")
    assert not _record([{**TAKEN, "_display_identity": identity, "est_rate": 0.3}])
    assert _pending() == {}


def test_cross_account_conflict_is_judged_within_one_identity(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    quote = {"_display_revision": "quote:1:1"}
    _record([{**TAKEN, **quote, "est_rate": 0.3}], scope="u1")
    _record([{**TAKEN, **quote, "est_rate": 0.4}], scope="u2")          # 同一快照、不同账户、同一身份、值不同
    assert len(_pending()[IDENTITY]["conflicts"]) == 1
    display_evidence._LAST_SEEN.clear()
    _record([{**PLAIN, **quote, "est_rate": 0.2}], scope="u3")          # 另一个身份:不与候选那一段互相判冲突
    assert _pending()[_DISPLAY_POLICY_VERSION]["conflicts"] == []


def test_unchanged_value_does_not_rewrite_the_ledger(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    assert _record([{**TAKEN, "est_rate": 0.3}])
    assert not _record([{**TAKEN, "est_rate": 0.3}])


def test_gate_checks_the_rows_own_identity(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**TAKEN, "est_rate": 0.3}])
    _at(monkeypatch, "2026-09-28T21:00:00")
    _record([OFFICIAL])
    # 这一天按候选身份已经配对过:同一身份不许再开一个新样本;现行算法的身份没配过,不受影响
    reasons = evidence_gate.check([{**TAKEN, "est_rate": 0.31}], display_policy_version=_DISPLAY_POLICY_VERSION)
    assert reasons == {"A": evidence_gate.REASON_TARGET_DAY_OBSERVED}
    assert evidence_gate.check([{**PLAIN, "est_rate": 0.2}], display_policy_version=_DISPLAY_POLICY_VERSION) == {}


def test_slot_identity_is_only_used_for_the_value_that_slot_holds():
    """海外回显的行取的是槽里那一笔:身份用那个槽的章,且章成组成立、盖的值与标签正是这一行展示的。"""
    slot = {"display_rate": 0.3, "display_source": "记账台·组合", "display_policy_version": IDENTITY,
            "display_model": dict(MODEL)}
    pending = {"20260928": slot, "20260929": {"display_policy_version": "x"}, "20260930": "junk"}
    row = {"est_rate": 0.3, "est_source": "记账台·组合"}
    assert api_service._slot_display_identity(pending, "2026-09-28", row) == IDENTITY
    assert api_service._slot_display_identity(pending, "2026-09-28", {**row, "est_rate": 0.35}) is None
    assert api_service._slot_display_identity(pending, "2026-09-28", {**row, "est_source": "记账台·跟踪"}) is None
    for broken in ({**slot, "display_model": None}, {**slot, "display_policy_version": IDENTITY_2},
                   {**slot, "display_policy_version": _DISPLAY_POLICY_VERSION}):
        assert api_service._slot_display_identity({"20260928": broken}, "2026-09-28", row) is None
    for day in ("2026-09-29", "2026-09-30", "2026-10-08", ""):
        assert api_service._slot_display_identity(pending, day, row) is None
    assert api_service._slot_display_identity(None, "2026-09-28", row) is None


def _project(row, entry):
    data = {"results": [row], "quote_snapshot": {}}
    _funds, capture_rows, _blocked = api_service.project_valuation(data, {"A": entry}, [{"code": "A"}])
    return capture_rows[0]


def test_projection_takes_the_identity_from_the_engine_result_not_from_the_slot():
    """Review R1-2:待配对槽可能被保留着上一轮的章;引擎本轮的值只认引擎给的身份。"""
    stale_slot = {"rate": 1.0, "source": "拟合", "display_rate": 0.94, "display_source": "记账台·跟踪",
                  "display_policy_version": IDENTITY_2, "display_model": {**MODEL, "segment": 3}}
    entry = {"pending_estimates": {"20260928": stale_slot}, "actual": {"date": "2026-09-25", "rate": 0.0}}
    row = {"code": "A", "name": "测试基金", "effective_date": "20260928", "est_rate": 1.3,
           "est_source": "记账台·组合", "actual": {"date": "2026-09-25", "rate": 0.0}, "is_today_real": True}
    assert _project({**row, "display_identity": IDENTITY}, entry)["_display_identity"] == IDENTITY
    assert "_display_identity" not in _project(row, entry), "引擎没给身份:不从槽里捡一个"
    assert "_display_identity" not in _project({**row, "display_identity": _DISPLAY_POLICY_VERSION}, entry)
    plain = {**row, "est_source": "拟合", "est_rate": 1.0, "display_identity": IDENTITY}
    assert "_display_identity" not in _project(plain, entry), "标签不是候选的:不带身份"


# ───────────────────────── 查询按每只基金生效的展示身份取数 ─────────────────────────

def _seed_two_funds(monkeypatch):
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**TAKEN, "est_rate": 0.3}, {**PLAIN, "code": "B", "est_rate": 0.2}])
    _record([{**PLAIN, "est_rate": 0.25}])                               # A 同一天也有一条现行算法身份的样本
    _at(monkeypatch, "2026-09-28T21:00:00")
    _record([OFFICIAL, {**OFFICIAL, "code": "B"}])


def test_histories_follow_each_funds_effective_identity(monkeypatch):
    _seed_two_funds(monkeypatch)
    plain = display_evidence.display_histories(display_policy_version=_DISPLAY_POLICY_VERSION)
    assert [row["estimate"] for row in plain["A"]] == [0.25] and [row["estimate"] for row in plain["B"]] == [0.2]
    mixed = display_evidence.display_histories(
        display_policy_version=_DISPLAY_POLICY_VERSION, identities={"A": IDENTITY})
    assert [row["estimate"] for row in mixed["A"]] == [0.3], "被接管的基金只看它那一段候选身份的样本"
    assert [row["estimate"] for row in mixed["B"]] == [0.2], "别的基金不受影响"
    same = display_evidence.display_histories(
        display_policy_version=_DISPLAY_POLICY_VERSION, identities={"A": _DISPLAY_POLICY_VERSION, "B": ""})
    assert same == plain


def test_diagnostics_cover_both_segments_for_a_taken_over_fund(monkeypatch):
    _at(monkeypatch, "2026-09-28T10:00:00")
    _record([{**PLAIN, "est_rate": 0.2}])                                # 收盘前的现行算法样本 → 诊断在全局版本下
    quote = {"_display_revision": "quote:1:1"}
    _at(monkeypatch, "2026-09-28T15:05:00")
    _record([{**TAKEN, **quote, "est_rate": 0.3}], scope="u1")
    _record([{**TAKEN, **quote, "est_rate": 0.4}], scope="u2")           # 跨账户冲突 → 诊断在候选身份下
    _at(monkeypatch, "2026-09-28T21:00:00")
    _record([OFFICIAL])
    kwargs = {"display_policy_version": _DISPLAY_POLICY_VERSION}
    assert display_evidence.display_diagnostics(**kwargs)["A"] == {"display_pre_close": 1}
    both = display_evidence.display_diagnostics(**kwargs, identities={"A": IDENTITY})["A"]
    assert both == {"display_pre_close": 1, "account_projection_conflict": 1}
    rows = display_evidence.display_diagnostic_rows(**kwargs, identities={"A": IDENTITY})["A"]
    assert sorted(row["reason"] for row in rows) == ["account_projection_conflict", "display_pre_close"]
    assert display_evidence.display_incomparable_blocks(**kwargs, identities={"A": IDENTITY}) == {}


def test_slot_identity_must_match_its_own_evidence():
    slot = {"display_policy_version": IDENTITY, "display_model": dict(MODEL), "display_source": "记账台·组合"}
    assert champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)
    assert champion_model.slot_identity_ok({"display_policy_version": _DISPLAY_POLICY_VERSION}, _DISPLAY_POLICY_VERSION)
    for bad in (
        {**slot, "display_policy_version": IDENTITY_2},                  # 身份与来源证据不是同一段
        {**slot, "display_source": "拟合"},
        {**slot, "display_model": {"candidate": "lab_combo_core"}},
        {**slot, "display_policy_version": "display_policy_v3"},
        {key: value for key, value in slot.items() if key != "display_model"},
        None,
    ):
        assert not champion_model.slot_identity_ok(bad, _DISPLAY_POLICY_VERSION)
    assert champion_model.slot_identity_ok(
        {**slot, "display_model": {**MODEL, "generation": 99}}, _DISPLAY_POLICY_VERSION), "参数代次不进身份"


def test_disclosure_preview_accepts_a_consistent_candidate_slot():
    from web.services import disclosure_preview_service as preview
    slot = {"nav_date": "20260928", "display_status": "recorded", "display_rate": 0.3, "source": "拟合",
            "display_source": "记账台·组合", "display_policy_version": IDENTITY, "display_model": dict(MODEL)}
    entry = {"pending_estimates": {"20260928": slot}}
    assert float(preview._stored_rate(entry, "A", "2026-09-28")) == pytest.approx(0.3)
    slot["display_policy_version"] = IDENTITY_2
    assert preview._stored_rate(entry, "A", "2026-09-28") is None
    slot.update(display_policy_version=_DISPLAY_POLICY_VERSION, display_source="拟合")
    slot.pop("display_model")
    assert float(preview._stored_rate(entry, "A", "2026-09-28")) == pytest.approx(0.3)


def test_effective_identity_follows_the_switch(tmp_path, monkeypatch):
    from core.valuation import champion_display, champion_state, display_switch
    monkeypatch.setattr(display_switch, "SWITCH_FILE", tmp_path / "valuation_display_switch.json")
    monkeypatch.setattr(champion_state, "STATE_FILE", tmp_path / "valuation_champion" / "state.json")
    for module in (display_switch, champion_state):
        module.reset_cache()
    try:
        assert champion_display.effective_identities(_DISPLAY_POLICY_VERSION) == {}
        assert champion_display.effective_identity("100001", _DISPLAY_POLICY_VERSION) == _DISPLAY_POLICY_VERSION
        display_switch.change("100001", mode="pin", lab="cn", candidate="lab_combo_core", since="2026-09-28",
                              updated_at="t", execute=True)
        display_switch.change("100002", mode="champion", since="2026-09-28", updated_at="t", execute=True)
        display_switch.change("100003", mode="pin", lab="us", candidate="lab_ov_combo_core", since="2026-09-28",
                              updated_at="t", execute=True)
        identities = champion_display.effective_identities(_DISPLAY_POLICY_VERSION)
        assert identities == {
            "100001": IDENTITY,
            "100003": f"{_DISPLAY_POLICY_VERSION}+lab.us.lab_ov_combo_core@lab_ov_combo_core_w120_l30_v1#s1",
        }, "跟随冠军而还没有冠军的仍是全局版本;境内、海外实例锁定的候选各有自己的身份"
        display_switch.change("100004", mode="none", since="2026-09-28", updated_at="t", execute=True)
        assert "100004" not in champion_display.effective_identities(_DISPLAY_POLICY_VERSION), "不估没有候选身份"
        display_switch.change("100003", mode="off", since="2026-09-29", updated_at="t2", execute=True)
        display_switch.change("100001", mode="off", since="2026-09-29", updated_at="t2", execute=True)
        assert champion_display.effective_identities(_DISPLAY_POLICY_VERSION) == {}
    finally:
        for module in (display_switch, champion_state):
            module.reset_cache()


def test_quality_metrics_can_be_asked_for_one_identity():
    from core.valuation import quality
    rows = [
        {"date": f"2026-09-{day:02d}", "official": 0.1, "diff": 0.5, "diff_display": 0.4,
         "display_status": "recorded", "display_policy_version": _DISPLAY_POLICY_VERSION}
        for day in range(1, 9)
    ] + [
        {"date": f"2026-09-{day:02d}", "official": 0.1, "diff": 0.5, "diff_display": 0.1,
         "display_status": "recorded", "display_policy_version": IDENTITY}
        for day in range(11, 19)
    ]
    base = quality.display_error_metrics(rows)
    own = quality.display_error_metrics(rows, display_policy_version=IDENTITY)
    assert base["sample_count"] == 8 and own["sample_count"] == 8
    assert base["mae"] == pytest.approx(0.4) and own["mae"] == pytest.approx(0.1)
    assert quality.display_coverage(rows)["current_policy_recorded"] == 8
    assert quality.display_coverage(rows, current_version=IDENTITY)["current_policy_recorded"] == 8
    assert quality.display_coverage(rows)["recorded"] == 16
