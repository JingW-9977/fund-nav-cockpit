"""记账台候选的展示接入(v1.15.2):用记账台同一批纯函数算展示值;任何一环不满足就说明原因、沿用现行算法。"""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from core.candidate_lab import capture, contract
from core.candidate_lab.store import LabStore, StoreError
from core.valuation import candidates as quote_gate
from core.valuation import champion_display as cd
from core.valuation import champion_state, display_switch
from core.valuation.constants import _DISPLAY_POLICY_VERSION

CODE = "100001"
TARGET = "20261118"                                            # 周三,交易日
NOW = datetime(2026, 11, 18, 2, 0, tzinfo=timezone.utc)        # 北京时间 10:00
CREATED = datetime(2026, 11, 17, 16, 10, tzinfo=timezone.utc)  # 北京时间 11-18 00:10,前一晚学出来的
PARAMS = {
    "lab_track_beta": {"formula_version": "lab_track_beta_w120_l10_v1", "beta": 0.94, "anchor": "sh510300"},
    "lab_combo_core": {"formula_version": "lab_combo_core_w120_l30_v1",
                       "weights": {"sh510300": 0.5, "sh000905": 0.4, "sh000852": 0.001}, "anchor": "sh510300"},
    "lab_fi_median": {"formula_version": "lab_fi_median_w120_r005_v1", "intercept": 0.012,
                      "weights": {"sh511010": 0.5}},
}


def _quote(rate, *, day=TARGET, volume=1000.0, **extra):
    return {"price": 4.0, "change_pct": rate, "date": day, "time": "1000", "volume": volume, **extra}


PRICES = {"sh510300": _quote(1.0), "sh000905": _quote(2.0), "sh511010": _quote(0.1)}


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(cd, "DATA_DIR", tmp_path)
    monkeypatch.setattr(display_switch, "SWITCH_FILE", tmp_path / "valuation_display_switch.json")
    monkeypatch.setattr(champion_state, "STATE_FILE", tmp_path / "valuation_champion" / "state.json")
    for module in (cd, display_switch, champion_state):
        module.reset_cache()
    store = LabStore(tmp_path)
    store.publish_snapshot({"train_cutoff": "2026-11-17", "funds": {CODE: PARAMS}, "rejected": {}, "inputs": {}},
                           CREATED)
    yield tmp_path
    for module in (cd, display_switch, champion_state):
        module.reset_cache()


def _pin(candidate, *, lab_name="cn", segment_changes=0):
    kwargs = {"mode": "pin", "lab": lab_name, "candidate": candidate, "since": "2026-11-18", "updated_at": "t"}
    display_switch.change(CODE, execute=True, **kwargs)
    return cd.choice_for(CODE)


def _rate(choice, *, anchor="sh510300", prices=PRICES, target=TARGET, now=NOW):
    return cd.live_rate(CODE, choice, anchor=anchor, prices=prices, target_compact=target, now=now,
                        quote_is_live=quote_gate.quote_is_live)


def test_no_switch_means_no_choice(lab):
    assert cd.choice_for(CODE) is None and cd.needed_codes(CODE, "sh510300") == set()


def test_pinned_tracking_candidate_uses_the_lab_function(lab):
    choice = _pin("lab_track_beta")
    assert (choice.lab, choice.candidate, choice.family, choice.segment) == ("cn", "lab_track_beta", "tracking", 1)
    rate, reason, model = _rate(choice)
    assert (rate, reason) == (0.94, "")
    assert model == {"candidate": "lab_track_beta", "lab": "cn", "formula_version": "lab_track_beta_w120_l10_v1",
                     "generation": 1, "segment": 1}
    assert cd.display_model_ok(model) and cd.display_source(choice, "拟合") == "记账台·跟踪"
    assert cd.display_source(choice, "拟合(海外)") == "记账台·跟踪(海外)"


def test_tracking_prefers_the_reference_nav_when_the_quote_carries_it(lab):
    choice = _pin("lab_track_beta")
    prices = {**PRICES, "sh510300": _quote(1.0, iopv=4.08, ref_nav=4.0)}       # 参考净值涨 2%
    assert _rate(choice, prices=prices)[0] == round(0.94 * 2.0, 4)


def test_guard_also_protects_degraded_tracking_but_not_normal_price_gap(lab):
    choice = _pin("lab_combo_core")
    quotes = {"sh510300": _quote(2.0, iopv=3.9, ref_nav=4.0, etf_prev_close=4.0)}
    batch = {"target_date": "2026-11-17", "etf_closes": {"sh510300": 4.2}}
    memo = {"cn": (batch, "ok", batch)}
    assert _shown(choice, quotes, NOW, batches=memo) == (None, capture.ETF_BASIS_GUARD, None)
    assert _shown(choice, {**PRICES, **quotes}, NOW, batches=memo)[0] is not None
    batch["etf_closes"]["sh510300"] = 4.0
    assert _shown(choice, quotes, NOW, batches=memo)[1].startswith("degraded:")
    batch["target_date"] = "2026-11-16"
    batch["etf_closes"]["sh510300"] = 4.2
    assert _shown(choice, quotes, NOW, batches=memo)[1].startswith("degraded:")


@pytest.mark.parametrize("name", ["lab_track_beta", "lab_track_unit"])
def test_tracking_guard_preserves_existing_pending_slot_and_display_identity(lab, name):
    from core.valuation import champion_model

    choice = _pin(name)
    identity = f"{_DISPLAY_POLICY_VERSION}+lab.cn.{name}@{choice.formula_version}#s1"
    slot = _stamped(choice, display_policy_version=identity)
    cd.reset_cache()
    assert cd.effective_identity(CODE, _DISPLAY_POLICY_VERSION) == identity
    assert champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)
    assert champion_model.current_takeover(slot, _DISPLAY_POLICY_VERSION)
    assert cd.held_display(slot, choice, _DISPLAY_POLICY_VERSION, anchor="sh510300")[0] == 6.5


def test_combination_is_the_weighted_sum_and_small_weights_need_no_quote(lab):
    choice = _pin("lab_combo_core")
    assert cd.needed_codes(CODE, "sh510300") == {"sh510300", "sh000905"}        # 0.001 的那条腿不订也不要
    rate, reason, model = _rate(choice)
    assert (rate, reason, model["generation"]) == (round(0.5 * 1.0 + 0.4 * 2.0, 4), "", 1)


def test_display_matches_what_the_lab_would_predict_from_the_same_quotes(lab):
    """同一批纯函数:把同样的行情交给记账台的预测函数,结果一个数不差。"""
    choice = _pin("lab_combo_core")
    rate, _reason, _model = _rate(choice)
    quotes = {code: {**quote, "prev_close": None, "sec_type": ""} for code, quote in PRICES.items()}
    rates = {code: capture.quote_rate(quote) for code, quote in quotes.items()}
    snap = {"usable": True, "reason": "", "generation": 1}
    _source, _anchor_rate, preds, skipped = capture.predict_fund(
        anchor="sh510300", candidates=["lab_combo_core"], quotes=quotes, problems={code: "" for code in quotes},
        rates=rates, snap=snap, fund_params=PARAMS)
    assert skipped == {} and preds["lab_combo_core"] == rate


def test_fixed_income_adds_the_intercept(lab):
    choice = _pin("lab_fi_median")
    assert _rate(choice, anchor="")[0] == round(0.012 + 0.5 * 0.1, 4)


@pytest.mark.parametrize("prices, reason", [
    ({"sh510300": _quote(1.0)}, "missing_leg:sh000905"),                                   # 缺腿
    ({**PRICES, "sh000905": _quote(2.0, volume=0.0)}, "missing_leg:sh000905"),             # 死报价
    ({**PRICES, "sh000905": _quote(2.0, day="20261117")}, "missing_leg:sh000905"),         # 不是目标日的行情
    ({**PRICES, "sh000905": {"price": 0.0, "change_pct": 2.0, "date": TARGET}}, "missing_leg:sh000905"),
])
def test_missing_factor_leg_degrades_to_the_tracking_candidate(lab, prices, reason):
    """缺腿降级(方案第 5 节):不临时改权重,降到同一实例带系数的跟踪型候选;来源证据是实际展示的那一个。"""
    choice = _pin("lab_combo_core")
    rate, why, model = _rate(choice, prices=prices)
    assert (rate, why) == (0.94, f"degraded:lab_track_beta:{reason}")
    assert model == {"candidate": "lab_track_beta", "lab": "cn", "formula_version": "lab_track_beta_w120_l10_v1",
                     "generation": 1, "segment": 1}
    assert cd.source_for_model(model, "拟合") == "记账台·跟踪"
    assert cd.display_identity("v", model).endswith("+lab.cn.lab_track_beta@lab_track_beta_w120_l10_v1#s1")


def test_degrade_ends_at_the_unit_tracker_then_gives_up(lab):
    choice = _pin("lab_combo_core")
    no_beta = {name: value for name, value in PARAMS.items() if name != "lab_track_beta"}
    LabStore(lab).publish_snapshot(
        {"train_cutoff": "2026-11-17", "funds": {CODE: no_beta}, "rejected": {}, "inputs": {}},
        datetime(2026, 11, 17, 16, 20, tzinfo=timezone.utc))
    cd.reset_cache()
    rate, why, model = _rate(choice, prices={"sh510300": _quote(1.0)})
    assert (rate, why) == (1.0, "degraded:lab_track_unit:missing_leg:sh000905"), "没有带系数的参数:用系数 1 的对照"
    assert (model["candidate"], model["generation"]) == ("lab_track_unit", 0)
    # 锚自己也没有合格行情:跟踪型也给不出,沿用现行算法
    assert _rate(choice, prices={"sh510300": _quote(1.0, volume=0.0)}) == (
        None, "missing_leg:sh000905,sh510300", None)
    assert _rate(choice, prices=None) == (None, "no_quotes", None)


def test_fixed_income_never_degrades_to_tracking(lab):
    """固收型的基金没有对口的锚(缓存里那个只是兜底值):缺腿直接沿用现行算法,不拿锚 × 系数顶替。"""
    choice = _pin("lab_fi_median")
    assert _rate(choice, prices={"sh510300": _quote(1.0)}) == (None, "missing_leg:sh511010", None)


def test_tracking_without_a_live_anchor_quote_gives_up(lab):
    choice = _pin("lab_track_beta")
    assert _rate(choice, prices={"sh510300": _quote(1.0, day="20261117")}) == (None, "anchor_unavailable", None)


def test_parameters_learned_for_another_anchor_are_not_used(lab):
    choice = _pin("lab_track_beta")
    prices = {**PRICES, "sh510500": _quote(1.5)}
    assert _rate(choice, anchor="sh510500", prices=prices) == (None, "params_anchor_mismatch", None)


def test_snapshot_must_be_fresh_and_trained_before_the_target_day(lab):
    choice = _pin("lab_track_beta")
    late = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
    assert _rate(choice, target="20261202", now=late, prices={"sh510300": _quote(1.0, day="20261202")}) \
        == (None, "snapshot_stale", None)
    eve = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)            # 目标日当天盘中
    assert _rate(choice, target="20261117", now=eve, prices={"sh510300": _quote(1.0, day="20261117")}) \
        == (None, "train_cutoff_not_before_target", None)
    assert _rate(choice, target="2026-11-18")[1] == "bad_target_date"
    assert _rate(choice, target="20261340")[1] == "bad_target_date"


def test_unit_tracking_needs_no_parameters_but_still_needs_the_anchor(lab):
    choice = _pin("lab_track_unit")
    rate, reason, model = _rate(choice)
    assert (rate, reason, model["generation"]) == (1.0, "", 0)
    assert _rate(choice, prices={}) == (None, "anchor_unavailable", None)


def test_fund_missing_from_the_snapshot_or_no_snapshot_at_all(lab):
    display_switch.change("100002", mode="pin", lab="cn", candidate="lab_track_beta", since="2026-11-18",
                          updated_at="t", execute=True)
    other = cd.choice_for("100002")
    assert cd.live_rate("100002", other, anchor="sh510300", prices=PRICES, target_compact=TARGET, now=NOW,
                        quote_is_live=quote_gate.quote_is_live) == (None, "no_params", None)
    choice = _pin("lab_track_beta")
    for path in (lab / "candidate_lab" / "params").iterdir():
        path.unlink()
    cd.reset_cache()
    assert _rate(choice) == (None, "no_snapshot:missing", None)


def test_a_damaged_snapshot_falls_back_to_the_current_algorithm(lab):
    choice = _pin("lab_track_beta")
    (lab / "candidate_lab" / "params" / "current.json").write_text("{broken", encoding="utf-8")
    cd.reset_cache()
    rate, reason, model = _rate(choice)
    assert rate is None and reason.startswith("no_snapshot:unreadable") and model is None


def test_a_failed_snapshot_read_is_not_remembered(lab, monkeypatch):
    """参数快照有一次读不出来(记账台把读盘出错与内容损坏报成同一种说明):那一次沿用现行算法;文件没动过,
    下一次调用照样读得出来——不按文件时间戳记住这次失败。读好的那一份照常记着。"""
    choice = _pin("lab_track_beta")
    real, failing, reads = LabStore.load_snapshot, [True], []

    def flaky(self):
        reads.append(1)
        return (None, "unreadable:current.json 读不出") if failing[0] else real(self)

    monkeypatch.setattr(LabStore, "load_snapshot", flaky)
    cd.reset_cache()
    assert _rate(choice)[:2] == (None, "no_snapshot:unreadable:current.json 读不出")
    assert _rate(choice)[1].startswith("no_snapshot:unreadable") and len(reads) == 2, "每次都重读"
    failing[0] = False
    assert _rate(choice)[0] == 0.94 and len(reads) == 3
    failing[0] = True
    assert _rate(choice)[0] == 0.94 and len(reads) == 3, "读好的那一份记着,文件没变不再读盘"


def test_a_snapshot_that_fell_back_to_the_previous_generation_is_not_remembered(lab, monkeypatch):
    """Review P2:当前这一代参数文件一时读不出,记账台退回上一代。这个结果按 ``current.json`` 的时间戳记住的话,
    文件其实没坏,这个进程却直到快照换代之前都用着上一代。不记住,下一次调用重读;一遍估值里只读一次
    (同一遍里各只基金用同一代参数),说不准的结果也只管这一遍。"""
    choice = _pin("lab_track_beta")
    newer = {**PARAMS, "lab_track_beta": {**PARAMS["lab_track_beta"], "beta": 0.5}}
    LabStore(lab).publish_snapshot({"train_cutoff": "2026-11-17", "funds": {CODE: newer}, "rejected": {},
                                    "inputs": {}}, CREATED + timedelta(minutes=5))
    cd.reset_cache()
    real_generation, real_load, failing, reads = LabStore._read_generation, LabStore.load_snapshot, [True], []

    def flaky(self, generation):
        if failing[0] and generation == 2:
            raise StoreError("第 2 代读不出")
        return real_generation(self, generation)

    def counting(self):
        reads.append(1)
        return real_load(self)

    monkeypatch.setattr(LabStore, "_read_generation", flaky)
    monkeypatch.setattr(LabStore, "load_snapshot", counting)
    snapshot, note = cd.load_snapshot("cn")
    assert snapshot["generation"] == 1 and note.startswith("fallback_previous") and len(reads) == 1
    this_pass = {}
    for _ in range(3):
        _shown(choice, PRICES, NOW, batches=this_pass)
    assert len(reads) == 2 and set(this_pass) == {("snapshot", "cn")}, "一遍里只读一次;窗口结束之前不读采样记录"
    failing[0] = False
    assert cd.load_snapshot("cn", this_pass)[0]["generation"] == 1 and len(reads) == 2, "这一遍读过了:同一遍用同一份"
    snapshot, note = cd.load_snapshot("cn", {})
    assert (snapshot["generation"], note) == (2, "current") and len(reads) == 3, "下一遍重读:文件没坏,读到的就是这一代"
    rate, why, model = _rate(choice)
    assert (rate, why, model["generation"]) == (0.5, "", 2)
    failing[0] = True
    assert cd.load_snapshot("cn")[1] == "current" and len(reads) == 3, "读准的那一份记着,文件没变不再读盘"


def test_a_failed_stat_of_the_snapshot_pointer_is_not_taken_for_a_missing_snapshot(lab, monkeypatch):
    """Review P2:查不到 ``current.json`` 的状态(权限、读盘出错)不等于文件不存在。拿它去对缓存里「还没有快照」
    那一条,就会在快照已经发布之后还按没有算。查不到状态 = 这一次读不出,不记住。"""
    from core.candidate_lab import overseas
    store = LabStore(lab, overseas.LABS["us"].store_name)
    assert cd.load_snapshot("us") == (None, "missing")
    store.publish_snapshot({"train_cutoff": "2026-11-17", "funds": {}, "rejected": {}, "inputs": {}}, CREATED)
    pointer = store.params_dir / "current.json"
    real_stat, denied = type(pointer).stat, [True]

    def stat(self, *args, **kwargs):
        if denied[0] and self == pointer:
            raise PermissionError("stat")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(type(pointer), "stat", stat)
    for _ in range(2):
        assert cd.load_snapshot("us") == (None, "unreadable:PermissionError")
    denied[0] = False
    snapshot, note = cd.load_snapshot("us")
    assert (snapshot["generation"], note) == (1, "current")
    denied[0] = True
    assert cd.load_snapshot("us") == (None, "unreadable:PermissionError"), "查不到状态时不拿记着的那一份顶"
    denied[0] = False
    assert cd.load_snapshot("us")[1] == "current"


def test_overseas_labs_are_not_live_yet(lab):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    assert choice.lab == "us" and _rate(choice) == (None, "lab_not_live", None)
    assert cd.needed_codes(CODE, "usSPY") == set()


def test_champion_mode_follows_the_champion_state(lab):
    display_switch.change(CODE, mode="champion", since="2026-11-18", updated_at="t", execute=True)
    assert cd.choice_for(CODE) is None                                            # 还没有冠军状态
    state = champion_state.empty_payload()
    state["funds"][CODE] = {"lab": "cn", "champion": "lab_combo_core", "previous": "", "since": "2026-11-16",
                            "cooldown_until": "2026-12-14", "retired": {}, "tries": {}}
    champion_state.STATE_FILE.parent.mkdir(parents=True)
    champion_state.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    champion_state.reset_cache()
    choice = cd.choice_for(CODE)
    assert (choice.candidate, choice.mode, choice.segment) == ("lab_combo_core", "champion", 1)
    state["funds"][CODE].update(champion="", since="2026-12-20")                  # 回退到现行算法
    champion_state.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    champion_state.reset_cache()
    assert cd.choice_for(CODE) is None


def test_display_model_validation_and_stream_identity():
    good = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
            "generation": 7, "segment": 2}
    assert cd.display_model_ok(good)
    for bad in (
        None, {}, {**good, "extra": 1}, {**good, "lab": "jp"}, {**good, "candidate": "fit"},
        {**good, "formula_version": "old"}, {**good, "generation": True}, {**good, "generation": -1},
        {**good, "segment": 0}, {**good, "segment": 1.0},
        {**good, "candidate": "lab_constant"},                    # 公式版本对不上
    ):
        assert not cd.display_model_ok(bad)
    assert cd.display_model_ok({**good, "candidate": "lab_constant", "formula_version": "lab_constant_v1"})
    assert cd.same_stream(good, {**good, "generation": 9})                        # 参数每晚换代,仍是同一段
    assert not cd.same_stream(good, {**good, "segment": 3})
    assert not cd.same_stream(good, {**good, "candidate": "lab_combo_ext",
                                     "formula_version": "lab_combo_ext_w120_l30_v1"})


def test_display_residuals_only_take_rows_this_stream_actually_displayed():
    model = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
             "generation": 7, "segment": 2}
    row = {"date": "2026-11-18", "display_source": "记账台·组合", "display_policy_version": "p", "display_model": model,
           "diff_display": 0.12, "diff": 0.5}
    history = [
        row,
        {**row, "date": "2026-11-19", "display_model": {**model, "generation": 8}, "diff_display": -0.2},
        {**row, "date": "2026-11-20", "display_model": {**model, "segment": 1}},       # 上一段开关
        {**row, "date": "2026-11-21", "display_source": "拟合"},                       # 那天展示的是现行算法
        {**row, "date": "2026-11-22", "display_policy_version": "other"},
        {**row, "date": "2026-11-23", "diff_display": None},
        {**row, "date": "2026-11-24", "diff_display": True},
        {**row, "date": "20261125"},
        "junk",
    ]
    rows = cd.display_residuals(history, policy_version="p", model=model)
    assert rows == [{"date": "2026-11-18", "diff": 0.12}, {"date": "2026-11-19", "diff": -0.2}]
    assert cd.display_residual_mae(rows, recent_n=10, min_samples=2) == pytest.approx(0.16)
    assert cd.display_residual_mae(rows, recent_n=10, min_samples=3) is None
    assert cd.display_residuals(None, policy_version="p", model=model) == []
    assert cd.is_champion_source("记账台·固收(海外)") and not cd.is_champion_source("拟合·三指数")


def test_champion_state_is_strict(tmp_path):
    path = tmp_path / "state.json"
    assert champion_state.load(path) == {} and champion_state.display_champion("100001", path) is None
    base = champion_state.empty_payload()
    fund = {"lab": "cn", "champion": "lab_track_beta", "previous": "", "since": "2026-12-01", "cooldown_until": "",
            "retired": {"lab_combo_ext": "2027-02-01"},
            "tries": {"lab_track_beta": ["2026-11-24", "2026-12-01"], "": ["2026-12-08"]}}
    path.write_text(json.dumps({**base, "seq": 1, "funds": {"100001": fund}}), encoding="utf-8")
    champion_state.reset_cache()
    assert champion_state.display_champion("100001", path) == ("cn", "lab_track_beta")
    for bad in (
        {**fund, "lab": "jp"}, {**fund, "champion": "fit"}, {**fund, "since": ""}, {**fund, "since": "20261201"},
        {**fund, "retired": {"fit": "2027-02-01"}}, {**fund, "tries": {"lab_track_beta": "2026-11-24"}},
        {**fund, "extra": 1}, {key: value for key, value in fund.items() if key != "tries"},
        {**fund, "previous": "fit"}, {**fund, "previous": "lab_track_beta"}, {**fund, "retired": {"": "2027-02-01"}},
        # Review R1-3:合法 JSON 里的容器类型值必须归成格式错误,不能在查名单时抛 TypeError
        {**fund, "champion": []}, {**fund, "champion": {}}, {**fund, "previous": {}}, {**fund, "previous": []},
        {**fund, "lab": []}, {**fund, "lab": {"cn": 1}}, {**fund, "since": []}, {**fund, "cooldown_until": {}},
        {**fund, "retired": []}, {**fund, "tries": []}, {**fund, "tries": {"lab_track_beta": [[]]}},
        {**fund, "champion": None}, {**fund, "champion": 1},
    ):
        with pytest.raises(champion_state.StateFormatError):
            champion_state.parse({**base, "funds": {"100001": bad}})
    for top in ({**base, "schema": 2}, {**base, "protocol_digest": "xyz"}, {**base, "seq": -1}, [], {**base, "x": 1}):
        with pytest.raises(champion_state.StateFormatError):
            champion_state.parse(top)
    path.write_text("{broken", encoding="utf-8")
    champion_state.reset_cache()
    assert champion_state.load(path) == {}


@pytest.mark.parametrize("field, value", [("champion", []), ("previous", {}), ("lab", []), ("tries", [])])
def test_malformed_champion_state_falls_back_instead_of_raising(lab, field, value):
    """Review R1-3:状态文件里字段类型不对时,主服务按「冠军是现行算法」处理,行情收集与估值都不抛异常。"""
    from core.engine.monitor import LiveMonitorEngine
    fund = {"lab": "cn", "champion": "lab_track_beta", "previous": "", "since": "2026-12-01", "cooldown_until": "",
            "retired": {}, "tries": {}, field: value}
    champion_state.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    champion_state.STATE_FILE.write_text(
        json.dumps({**champion_state.empty_payload(), "seq": 1, "funds": {CODE: fund}}), encoding="utf-8")
    champion_state.reset_cache()
    display_switch.change(CODE, mode="champion", since="2026-11-18", updated_at="t", execute=True)
    assert champion_state.load() == {} and cd.choice_for(CODE) is None
    eng = LiveMonitorEngine()
    cache = {CODE: {"strategy": {"algo_id": "INDEX", "anchor": "sh510300", "desc": "x"}}}
    assert "sh510300" in eng._collect_needed_qt_codes([{"code": CODE, "name": "x"}], cache)
    assert eng._champion_choice(CODE) is None


def test_main_service_readers_swallow_unexpected_errors(lab, monkeypatch, caplog):
    def boom(_payload):
        raise RuntimeError("unexpected")
    champion_state.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    champion_state.STATE_FILE.write_text(json.dumps(champion_state.empty_payload()), encoding="utf-8")
    display_switch.change(CODE, mode="champion", since="2026-11-18", updated_at="t", execute=True)
    monkeypatch.setattr(champion_state, "parse", boom)
    monkeypatch.setattr(display_switch, "parse", boom)
    champion_state.reset_cache()
    display_switch.reset_cache()
    assert champion_state.load() == {} and display_switch.load() == {}
    assert "冠军状态文件处理出错" in caplog.text and "展示开关文件处理出错" in caplog.text
    champion_state.reset_cache()


@pytest.fixture(params=[display_switch, champion_state], ids=["switch", "state"])
def reader_file(request, tmp_path):
    reader = request.param
    path = tmp_path / "example.json"
    payload = reader.empty_payload()
    code = "990584"
    if reader is display_switch:
        payload["codes"][code] = {"mode": "champion", "segment": 1, "since": "2026-11-18"}
    else:
        payload["funds"][code] = {"lab": "cn", "champion": "lab_track_beta", "previous": "", "since": "2026-11-18",
                                  "cooldown_until": "", "retired": {}, "tries": {}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    reader.reset_cache()
    yield reader, path, payload
    reader.reset_cache()


@pytest.mark.parametrize(("operation", "error"), [
    ("read_bytes", OSError), ("read_bytes", RuntimeError), ("read_bytes", FileNotFoundError),
    ("stat", OSError), ("stat", RuntimeError),
])
def test_config_read_retries_without_file_change(reader_file, operation, error, monkeypatch, caplog):
    reader, path, payload = reader_file
    method = getattr(type(path), operation)
    attempts = []
    if operation == "stat":
        assert reader.load(path) == reader.parse(payload)     # 已有成功缓存时，文件状态出错仍须重试

    def intermittent(target, *args, **kwargs):
        if target == path:
            attempts.append(1)
            if len(attempts) <= 2:
                raise error("temporary")
        return method(target, *args, **kwargs)

    monkeypatch.setattr(type(path), operation, intermittent)
    assert reader.load(path) == {}
    assert reader.load(path) == {}
    assert reader.load(path) == reader.parse(payload)
    assert len(attempts) == 3
    assert sum(r.name == reader.__name__ and error.__name__ in r.getMessage() for r in caplog.records) == 1


def test_config_format_error_cached_until_file_changes(reader_file, monkeypatch, caplog):
    reader, path, payload = reader_file
    path.write_bytes(b"{")
    calls = []
    read = type(path).read_bytes

    def counted(target):
        calls.append(target)
        return read(target)

    monkeypatch.setattr(type(path), "read_bytes", counted)
    assert reader.load(path) == {}
    assert reader.load(path) == {}
    assert calls == [path] and caplog.text.count("读不懂") == 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert reader.load(path) == reader.parse(payload)
    assert calls == [path, path]


def test_contract_constants_used_for_leg_selection_exist():
    assert contract.COMBO_LEG_WEIGHT > contract.FI_LEG_WEIGHT > 0


# ── 净值恒定型、港股 / 美股截面的冻结预测、统一入口 ─────────────────────────────

def test_constant_candidate_needs_neither_quotes_nor_parameters(lab):
    choice = _pin("lab_constant")
    assert (choice.family, cd.display_source(choice, "均值")) == ("constant", "记账台·恒定")
    rate, why, model = _rate(choice, anchor="", prices={})
    assert (rate, why) == (0.0, "")
    assert model == {"candidate": "lab_constant", "lab": "cn", "formula_version": "lab_constant_v1",
                     "generation": 0, "segment": 1}
    assert cd.needed_codes(CODE, "") == set()


def _ov_batch(tmp_path, lab_name, target, funds, *, digest=None, moment=None):
    from core.candidate_lab import overseas
    spec = overseas.LABS[lab_name]
    ledger = LabStore(tmp_path, spec.store_name).ledger()
    entries = [("batch", {"target_date": target, "captured_at": "t",
                          "contract_digest": digest or overseas.contract_digest(spec), "params": {}})]
    entries += [("fund_prediction", {"code": code, "date": target, **body}) for code, body in funds.items()]
    ledger.append(entries, now=moment or datetime(2026, 11, 18, 21, 0, tzinfo=timezone.utc))
    cd.reset_cache()
    return ledger


def _ov_pred(rate=0.85, **extra):
    return {"status": "eligible", "generation": 4, "anchor": "usINX", "preds": {"lab_ov_combo_core": rate}, "skipped": {}, **extra}


def test_overseas_candidate_shows_the_prediction_frozen_in_the_ledger(lab):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET) == (None, "no_frozen_batch:no_ledger", None)
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred(), "100009": _ov_pred(0.1)})
    rate, why, model = cd.frozen_rate(CODE, choice, target_compact=TARGET, anchor="usINX")
    assert (rate, why) == (0.85, "")
    assert model == {"candidate": "lab_ov_combo_core", "lab": "us",
                     "formula_version": "lab_ov_combo_core_w120_l30_v1", "generation": 4, "segment": 1}
    assert cd.display_source(choice, "拟合(海外)") == "记账台·组合(海外)"
    # 统一入口:海外实例不看本轮行情
    assert cd.display_value(CODE, choice, anchor="usINX", prices={}, target_compact=TARGET, now=NOW,
                            quote_is_live=quote_gate.quote_is_live, overseas_source=True)[0] == 0.85
    assert cd.needed_codes(CODE, "usINX") == set()
    assert cd.display_value(CODE, choice, anchor="usIXIC", prices={}, target_compact=TARGET, now=NOW,
                            quote_is_live=quote_gate.quote_is_live, overseas_source=True)[1] == "frozen_anchor_mismatch"


@pytest.mark.parametrize("funds, target, reason", [
    ({CODE: _ov_pred()}, "20261119", "frozen_batch_other_day"),                       # 盘中:最近一批还是上一场的
    ({"100009": _ov_pred()}, TARGET, "no_frozen_prediction"),
    ({CODE: _ov_pred(status="diagnostic")}, TARGET, "frozen_prediction_diagnostic"),
    ({CODE: {"status": "eligible", "generation": 4, "anchor": "usINX", "preds": {}, "skipped": {"lab_ov_combo_core": "missing_leg:usXLK"}}},
     TARGET, "missing_leg:usXLK"),
    ({CODE: _ov_pred(float("nan"))}, TARGET, "no_prediction"),
    ({CODE: _ov_pred(generation=-1)}, TARGET, "bad_frozen_prediction"),
])
def test_overseas_candidate_gives_up_when_the_frozen_prediction_does_not_fit(lab, funds, target, reason):
    choice = _pin("lab_ov_combo_core", lab_name="hk")
    _ov_batch(lab, "hk", "2026-11-18", funds)
    assert cd.frozen_rate(CODE, choice, target_compact=target, anchor="usINX") == (None, reason, None)


def test_frozen_batch_recorded_under_another_contract_is_not_shown(lab):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred()}, digest="0" * 64)
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET) == (None, "no_frozen_batch:contract_mismatch", None)


def test_latest_batch_follows_new_captures_and_skips_later_nightly_records(lab):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    ledger = _ov_batch(lab, "us", "2026-11-17", {CODE: _ov_pred(0.2)})
    ledger.append([("nav_obs", {"rows": []}), ("fund_pair", {"code": CODE, "date": "2026-11-17"})],
                  now=datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc))
    cd.reset_cache()
    assert cd.frozen_rate(CODE, choice, target_compact="20261117", anchor="usINX")[0] == 0.2, "每晚任务后面追加的记录不挡住这一批"
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred(0.6)}, moment=datetime(2026, 11, 18, 23, 0, tzinfo=timezone.utc))
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET, anchor="usINX")[0] == 0.6
    assert cd.frozen_rate(CODE, choice, target_compact="20261117") == (None, "frozen_batch_other_day", None)


def test_overseas_candidate_keeps_its_frozen_prediction_when_the_ledger_cannot_be_read(lab, monkeypatch):
    """Review P1:港股、美股截面读不到记录的那一遍,同样不让现行算法的值盖掉已经盖下的冻结预测。这个进程读准过
    的那一批接着用;没读准过(换了进程)就沿用槽里上一遍替这个候选盖下的章——主估值函数给海外基金盖的标签带
    海外后缀,带不带都认。槽里没有这样的章才原样返回读不到的原因。"""
    choice = _pin("lab_ov_combo_core", lab_name="us")
    ledger = _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred()})
    kwargs = {"anchor": "usINX", "prices": {}, "target_compact": TARGET, "now": NOW,
              "quote_is_live": quote_gate.quote_is_live, "overseas_source": True}
    frozen = cd.display_value(CODE, choice, **kwargs)
    assert frozen[:2] == (0.85, "")
    ledger.append([("nav_obs", {"rows": []})], now=datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc))
    _failing_reads(monkeypatch)
    assert cd.latest_batch("us") == (None, "unreadable:ChainError")
    assert cd.display_value(CODE, choice, **kwargs) == frozen, "这个进程读准过这一批:接着用它"
    assert cd.frozen_rate(CODE, choice, target_compact="20261117") == (None, "frozen_batch_other_day", None), \
        "读准过的那一批比这一天晚:结论不变"
    unreadable = (None, "no_frozen_batch:unreadable:ChainError", None)
    assert cd.frozen_rate(CODE, choice, target_compact="20261119") == unreadable, "更晚的净值日仍然说不准"
    cd.reset_cache()                                                     # 换进程:没读准过
    assert cd.display_value(CODE, choice, **kwargs) == unreadable, "槽里没有章:原样返回读不到的原因"
    model, held = frozen[2], {"policy_version": _DISPLAY_POLICY_VERSION}
    for label in ("拟合(海外)", "拟合"):
        slot = {**_stamped(choice, rate=0.85), "display_source": cd.source_for_model(model, label)}
        assert cd.display_value(CODE, choice, slot=slot, **held, **kwargs) == unreadable
        slot["display_anchor"] = "usSPY"
        assert cd.display_value(CODE, choice, slot=slot, **held, **kwargs) == unreadable
        slot["display_anchor"] = "usINX"
        assert cd.display_value(CODE, choice, slot=slot, **held, **kwargs) == (0.85, cd.REASON_HELD, model)
    other = _stamped(replace(choice, segment=9), rate=0.85)              # 上一段开关盖下的章
    assert cd.display_value(CODE, choice, slot=other, **held, **kwargs) == unreadable
    cn_choice = replace(choice, lab="cn", candidate="lab_combo_core", formula_version="lab_combo_core_w120_l30_v1")
    suffixed = {**_stamped(cn_choice), "display_source": "记账台·组合(海外)"}
    assert cd.held_display(suffixed, cn_choice, _DISPLAY_POLICY_VERSION, anchor="sh510300") is None, "境内实例的标签不带海外后缀"


@pytest.mark.parametrize("market", ["cn", "hk", "us"])
def test_failed_read_of_new_head_does_not_reactivate_retired_batch(lab, monkeypatch, market):
    """第二个进程已按新批次回退;第一个进程新链头读不全时,不能把旧批次盖回权威槽。"""
    if market == "cn":
        choice = _pin("lab_track_beta")
        ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    else:
        choice = _pin("lab_ov_combo_core", lab_name=market)
        ledger = _ov_batch(lab, market, "2026-11-18", {CODE: _ov_pred()})
    assert cd.batch_state(market, TARGET)[0] == cd.BATCH_CAPTURED
    ledger.append([("batch", {"target_date": "2026-11-19", "contract_digest": cd._contract_digest(market)})],
                  now=_at(22, 0, day=19))
    _failing_reads(monkeypatch)
    slot = {"display_rate": 1.0, "display_source": "拟合", "display_policy_version": _DISPLAY_POLICY_VERSION}
    rate, reason, model = _shown(choice, {}, _at(22, 1, day=19), slot=slot, policy_version=_DISPLAY_POLICY_VERSION)
    assert rate is None and model is None and cd.ledger_unreadable(reason)


def test_reasons_that_mean_the_ledger_could_not_be_read():
    for reason in (cd.REASON_HELD, cd.REASON_LEDGER_UNKNOWN, "no_frozen_batch:unreadable:ChainError",
                   "no_frozen_batch:unreadable:tail_exhausted"):
        assert cd.ledger_unreadable(reason) is True
    for reason in ("", None, "frozen_batch_other_day", "no_frozen_batch:no_ledger", "no_frozen_batch:contract_mismatch",
                   cd.REASON_LIVE_CLOSED, "frozen_anchor_mismatch", "no_snapshot:unreadable:OSError"):
        assert cd.ledger_unreadable(reason) is False


def test_damaged_ledger_tail_is_treated_as_no_prediction(lab, caplog):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    ledger = _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred()})
    segment = ledger.segments()[-1]
    segment.write_bytes(segment.read_bytes().replace(b"0.85", b"0.95"))
    cd.reset_cache()
    rate, why, model = cd.frozen_rate(CODE, choice, target_compact=TARGET, anchor="usINX")
    assert rate is None and why == "no_frozen_batch:unreadable:ChainError" and model is None


def test_display_value_keeps_domestic_candidates_off_overseas_sources(lab):
    choice = _pin("lab_combo_core")
    kwargs = {"anchor": "sh510300", "prices": PRICES, "target_compact": TARGET, "now": NOW,
              "quote_is_live": quote_gate.quote_is_live}
    assert cd.display_value(CODE, choice, overseas_source=True, **kwargs) == (
        None, "overseas_source_not_supported", None)
    assert cd.display_value(CODE, choice, overseas_source=False, **kwargs)[0] == round(0.5 * 1.0 + 0.4 * 2.0, 4)


# ── 境内实例:收盘采样窗口结束之后取记账台冻结的预测,不再现算 ────────────────────
# 锚是场内 ETF 时,跟踪型候选用的是参考净值 ÷ 行情行里的「最新已公布单位净值」:后者盘中是前一日的,
# 当晚 ETF 公布当天净值后换成当天的,此后再现算就退化成接近 0。

BJT = timezone(timedelta(hours=8))
ETF_AT_CLOSE = {"iopv": 1.07, "ref_nav": 1.0, "time": "1500"}            # 行内净值还是前一日的 → +7%
ETF_BASE_SWITCHED = {"iopv": 1.07, "ref_nav": 1.0702, "time": "1614"}    # 换成当天的 → 再算只剩 −0.02%
TRACK_MODEL = {"candidate": "lab_track_beta", "lab": "cn", "formula_version": "lab_track_beta_w120_l10_v1",
               "generation": 4, "segment": 1}
LIVE = round(0.94 * 7.0, 4)


def _at(hour, minute, day=18):
    return datetime(2026, 11, day, hour, minute, tzinfo=BJT)


def _cn_batch(tmp_path, target, funds, *, digest=None, moment=None):
    """记账台境内实例的一批收盘采样:一条批次记录 + 各基金的预测。"""
    ledger = LabStore(tmp_path).ledger()
    entries = [("batch", {"target_date": target, "captured_at": "t",
                          "contract_digest": digest or contract.contract_digest(), "params": {}})]
    entries += [("fund_prediction", {"code": code, "date": target, **body}) for code, body in funds.items()]
    ledger.append(entries, now=moment or datetime(2026, 11, 18, 7, 5, tzinfo=timezone.utc))
    cd.reset_cache()
    return ledger


def _cn_pred(rate=6.5, **extra):
    return {"status": "eligible", "generation": 4, "anchor": "sh510300", "skipped": {},
            "preds": {"lab_track_beta": rate, "lab_combo_core": 1.31, "lab_track_unit": 7.0}, **extra}


def _shown(choice, prices, moment, target=TARGET, **extra):
    return cd.display_value(CODE, choice, anchor="sh510300", prices=prices, target_compact=target, now=moment,
                            quote_is_live=quote_gate.quote_is_live, overseas_source=False, **extra)


def _stamped(choice, rate=6.5, generation=4, shown=None, **over):
    """槽里上一轮替 ``choice`` 盖下的记账台候选章(``shown`` = 实际展示的候选,缺腿降级时不是它自己)。"""
    model = cd.display_model(shown or choice, generation)
    return {"display_rate": rate, "display_source": cd.source_for_model(model, "拟合"),
            "display_policy_version": cd.display_identity(_DISPLAY_POLICY_VERSION, model),
            "display_model": model,
            **({"display_anchor": "sh510300"} if choice.lab == "cn" else {}), **over}


def _failing_reads(monkeypatch, error=None):
    """让读记账台记录失败(``flag[0]`` 为真时)。记账台自己的读取函数把读盘出错与内容损坏都报成 ChainError。"""
    from core.candidate_lab.chainlog import ChainError
    real, flag = cd._read_latest_batch, [True]

    def flaky(lab_name, ledger):
        if flag[0]:
            raise error or ChainError("head 读不出")
        return real(lab_name, ledger)

    monkeypatch.setattr(cd, "_read_latest_batch", flaky)
    return flag


def test_live_computation_ends_with_the_capture_window_of_the_target_day():
    assert (contract.CAPTURE_WINDOW_START_HHMM, contract.CAPTURE_WINDOW_END_HHMM) == ("1502", "1530"), \
        "用例里的时刻按这个窗口写"
    assert cd.live_closed(TARGET, _at(15, 29)) is False and cd.live_closed(TARGET, _at(15, 30)) is True
    assert cd.live_closed(TARGET, _at(9, 0, day=19)) is True, "之后的任何一天"
    assert cd.live_closed(TARGET, _at(23, 59, day=17)) is False, "目标日还没到"
    assert cd.live_closed(TARGET, datetime(2026, 11, 18, 7, 30, tzinfo=timezone.utc)) is True, "带别的时区的时刻换算成北京时间"
    assert cd.live_closed(TARGET, datetime(2026, 11, 18, 15, 29)) is False, "没带时区的按北京时间读"
    assert cd.live_closed(TARGET, datetime(2026, 11, 18, 15, 30)) is True


def test_domestic_candidate_is_not_computed_after_the_capture_window(lab):
    choice = _pin("lab_track_beta")
    at_close = {"sh510300": _quote(4.9, **ETF_AT_CLOSE)}
    assert _rate(choice, prices=at_close, now=_at(15, 29))[0] == LIVE
    switched = {"sh510300": _quote(4.71, **ETF_BASE_SWITCHED)}
    assert _rate(choice, prices=switched, now=_at(15, 29))[0] == round(0.94 * (1.07 / 1.0702 - 1) * 100, 4), \
        "用例前提:净值基期换掉以后照旧现算,得到的是接近 0 的数"
    for moment in (_at(15, 30), _at(20, 35), _at(8, 30, day=19)):
        assert _rate(choice, prices=switched, now=moment) == (None, cd.REASON_LIVE_CLOSED, None)
    constant = _pin("lab_constant")
    assert _rate(constant, anchor="", prices={}, now=_at(20, 35))[:2] == (0.0, ""), "净值恒定型不靠行情,不受此限"


def test_domestic_candidate_shows_the_frozen_prediction_once_the_capture_window_is_over(lab):
    """Review P1:换成冻结预测的时刻固定在收盘采样窗口结束,不跟着批次落盘的时刻走。批次落盘之后、窗口结束
    之前照常现算(那是收盘之后、净值基期更换之前的有效值);窗口结束之后只取记录里那条预测。"""
    choice = _pin("lab_track_beta")
    at_close = {"sh510300": _quote(4.9, **ETF_AT_CLOSE)}
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_ABSENT, None) and cd.captured("cn", TARGET) is False
    live = (LIVE, "", {**TRACK_MODEL, "generation": 1})
    assert _shown(choice, at_close, _at(15, 3)) == live
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred(), "100009": _cn_pred(0.1)})
    assert cd.captured("cn", TARGET) is True and cd.batch_state("cn", TARGET)[0] == cd.BATCH_CAPTURED
    for bad in ("2026-11-18", "2026111x", None, 20261118):
        assert cd.captured("cn", bad) is False, "目标日写法不对:不算采过,也不抛异常"
    for moment in (_at(15, 6), _at(15, 29)):
        assert _shown(choice, at_close, moment) == live, "批次已经落盘、窗口还没结束:照常现算"
    frozen = (6.5, "", TRACK_MODEL)
    switched = {"sh510300": _quote(4.71, **ETF_BASE_SWITCHED)}
    for prices, moment in ((at_close, _at(15, 30)), (switched, _at(20, 35)), ({}, _at(23, 59)),
                           (switched, _at(8, 30, day=19))):
        assert _shown(choice, prices, moment) == frozen, "窗口结束以后只取记录里那条预测,与这一遍的行情、时刻无关"
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET, anchor="sh510300") == frozen
    assert _shown(_pin("lab_combo_core"), {}, _at(20, 35))[:2] == (1.31, ""), "换了候选:取同一条记录里它的那个预测"


def test_live_etf_guard_uses_only_confirmed_prior_close_when_tail_is_short(lab, monkeypatch):
    choice = _pin("lab_track_beta")
    ledger = LabStore(lab).ledger()
    prior = {"target_date": "2026-11-17", "session": "cn:2026-11-17", "contract_digest": contract.contract_digest(),
             "quotes": {"sh510300": _quote(0, day="20261117", time="1500", price=4.0, sec_type="ETF")}}
    ledger.append([("batch", prior)], now=_at(15, 5, day=17))
    quotes = {"sh510300": _quote(0, price=3.97, iopv=3.97, ref_nav=4.0, etf_prev_close=3.97)}
    blocked = (None, capture.ETF_BASIS_GUARD, None)
    assert _shown(choice, quotes, NOW) == blocked

    # 尾部读不全，两个链头仍确认昨天的收盘批次。它只提供前收，不能当作今天的预测。
    ledger.append([("nav_obs", {"rows": ["x" * 3000]})], now=_at(8, 30))
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (1000,))
    memo = {}
    assert cd.batch_state("cn", TARGET, memo) == (cd.BATCH_UNKNOWN, None)
    assert _shown(choice, quotes, NOW, batches=memo) == blocked

    # 有新批次时，不能拿未获确认的旧收盘当证据，也不能放行异常的现算值。
    ledger.append([("batch", {**prior, "target_date": "2026-11-18", "session": "cn:2026-11-18"}),
                   ("nav_obs", {"rows": ["y" * 3000]})], now=_at(15, 5))
    assert _shown(choice, quotes, _at(15, 10)) == (None, cd.REASON_LEDGER_UNKNOWN, None)
    cd.reset_cache()
    assert _shown(choice, quotes, _at(15, 10)) == (None, cd.REASON_LEDGER_UNKNOWN, None)
    slot = _stamped(choice, rate=0.12)
    assert _shown(choice, quotes, _at(15, 10), slot=slot, policy_version=_DISPLAY_POLICY_VERSION) == (
        0.12, cd.REASON_HELD, TRACK_MODEL)


def test_normal_quote_does_not_read_ledger_before_capture_window_ends(lab, monkeypatch):
    """无需 ETF 昨收核对时，采样窗口结束前一律现算，不读冻结记录。"""
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    monkeypatch.setattr(cd, "_load_batch", lambda lab_name: (_ for _ in ()).throw(AssertionError("不该读记录")))
    quotes = {"sh510300": _quote(4.9, iopv=1.03, ref_nav=1.0)}
    for moment in (_at(10, 0), _at(15, 1), _at(15, 29)):
        assert _shown(choice, quotes, moment)[0] == round(0.94 * 3.0, 4)
    assert _shown(choice, quotes, _at(9, 0), target="20261119")[1] == "anchor_unavailable", \
        "目标日在明天:同样不读记录,走的是现算那条路(行情不是那一天的)"


@pytest.mark.parametrize("funds, reason", [
    ({"100009": _cn_pred()}, "no_frozen_prediction"),
    ({CODE: _cn_pred(status="diagnostic")}, "frozen_prediction_diagnostic"),
    ({CODE: _cn_pred(preds={}, skipped={"lab_combo_core": "missing_leg:sh000905"})}, "missing_leg:sh000905"),
    ({CODE: _cn_pred(preds={"lab_combo_core": float("nan")})}, "no_prediction"),
    ({CODE: _cn_pred(generation=-1)}, "bad_frozen_prediction"),
    ({CODE: _cn_pred(anchor="sh510500")}, "frozen_anchor_mismatch"),
    ({CODE: {k: v for k, v in _cn_pred().items() if k != "anchor"}}, "frozen_anchor_mismatch"),
])
def test_captured_day_without_a_usable_prediction_is_neither_computed_nor_degraded(lab, funds, reason):
    """记账台采过这一天,却没有这只基金这个候选可用的预测:沿用现行算法。行情齐全也不现算、不降级到跟踪型——
    采样之后展示只认记录里的数,各处读到的才是同一个。"""
    choice = _pin("lab_combo_core")
    _cn_batch(lab, "2026-11-18", funds)
    for moment in (_at(15, 30), _at(20, 35)):
        assert _shown(choice, PRICES, moment) == (None, reason, None)


def test_prediction_made_for_another_anchor_is_not_shown_after_the_fund_changed_its_anchor(lab):
    """Review P1:跟踪型和组合型的预测是对着采样时基金的那个锚算的。基金换了锚,记录里那条预测说的就不是现在
    这只基金的估法——现算时也不用对着旧锚学出来的参数(``params_anchor_mismatch``)。"""
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred(), "100002": {
        "status": "eligible", "generation": 4, "anchor": "sh000300", "skipped": {}, "preds": {"lab_fi_median": 0.07}}})
    for name in ("lab_track_beta", "lab_combo_core", "lab_track_unit"):
        choice = _pin(name)
        kwargs = {"prices": {}, "target_compact": TARGET, "now": _at(20, 35), "quote_is_live": quote_gate.quote_is_live,
                  "overseas_source": False}
        assert cd.display_value(CODE, choice, anchor="sh510300", **kwargs)[0] is not None
        for other in ("sh510500", "", None):
            assert cd.display_value(CODE, choice, anchor=other, **kwargs) == (None, "frozen_anchor_mismatch", None)
    display_switch.change("100002", mode="pin", lab="cn", candidate="lab_fi_median", since="2026-11-18",
                          updated_at="t", execute=True)
    fixed_income = cd.choice_for("100002")
    assert cd.display_value("100002", fixed_income, anchor="sh511010", prices={}, target_compact=TARGET,
                            now=_at(20, 35), quote_is_live=quote_gate.quote_is_live, overseas_source=False)[:2] == (
        0.07, ""), "固收型的预测不对着锚算:锚不参与核对"


def test_frozen_prediction_of_a_candidate_without_parameters_claims_no_parameter_generation(lab):
    """Review P2:系数为 1 的跟踪型候选不需要训练参数,来源证据的参数代次记 0——与现算一致,不借这一批的代次。"""
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    unit = _pin("lab_track_unit")
    live = cd.live_rate(CODE, unit, anchor="sh510300", prices={"sh510300": _quote(4.9, **ETF_AT_CLOSE)},
                        target_compact=TARGET, now=_at(15, 1), quote_is_live=quote_gate.quote_is_live)
    assert live[2]["generation"] == 0
    rate, why, model = _shown(unit, {}, _at(20, 35))
    assert (rate, why) == (7.0, "") and model["generation"] == 0 and model["candidate"] == "lab_track_unit"
    assert _shown(_pin("lab_track_beta"), {}, _at(20, 35))[2]["generation"] == 4, "需要参数的候选记这一批用的代次"


def test_batch_of_an_earlier_day_or_another_contract_means_the_day_is_not_captured(lab):
    choice = _pin("lab_track_beta")
    at_close = {"sh510300": _quote(4.9, **ETF_AT_CLOSE)}
    _cn_batch(lab, "2026-11-17", {CODE: _cn_pred(0.2)})                  # 最近一批还是前一天的
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_ABSENT, None) and cd.captured("cn", "20261117") is True
    assert _shown(choice, at_close, _at(15, 3))[0] == LIVE
    assert _shown(choice, at_close, _at(15, 30)) == (None, cd.REASON_LIVE_CLOSED, None), \
        "当天没采成:过了收盘采样窗口沿用现行算法,不拿前一天那一批顶"
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()}, digest="0" * 64,
              moment=datetime(2026, 11, 18, 7, 6, tzinfo=timezone.utc))
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_ABSENT, None), "这一批是按别的候选定义记的"
    assert _shown(choice, at_close, _at(15, 10))[0] == LIVE
    assert _shown(choice, at_close, _at(20, 35)) == (None, cd.REASON_LIVE_CLOSED, None)


def test_a_later_batch_means_the_earlier_day_is_no_longer_served(lab):
    """最近一批已经是更晚的净值日(这一天的净值迟迟没出):与港股、美股一样只认最近一批,这一天沿用现行算法。
    不现算,也不当成「说不准」去沿用槽里的章。"""
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    _cn_batch(lab, "2026-11-19", {CODE: _cn_pred(1.1)}, moment=datetime(2026, 11, 19, 7, 5, tzinfo=timezone.utc))
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_LATER, None)
    assert cd.batch_state("cn", "20261119")[0] == cd.BATCH_CAPTURED
    at_close = {"sh510300": _quote(4.9, **ETF_AT_CLOSE)}
    for extra in ({}, {"slot": _stamped(choice), "policy_version": _DISPLAY_POLICY_VERSION}):
        assert _shown(choice, at_close, _at(15, 10, day=19), **extra) == (None, "frozen_batch_other_day", None)


def test_constant_candidate_stays_on_the_live_path_after_the_capture(lab):
    choice = _pin("lab_constant")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})                     # 这一批里没有恒定型的预测
    rate, why, model = cd.display_value(CODE, choice, anchor="", prices={}, target_compact=TARGET,
                                        now=_at(20, 35), quote_is_live=quote_gate.quote_is_live,
                                        overseas_source=False)
    assert (rate, why) == (0.0, "") and model["candidate"] == "lab_constant"


def test_domestic_candidate_stays_off_overseas_sources_after_the_capture(lab):
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    assert cd.display_value(CODE, choice, anchor="sh510300", prices={}, target_compact=TARGET, now=_at(20, 35),
                            quote_is_live=quote_gate.quote_is_live, overseas_source=True) == (
        None, "overseas_source_not_supported", None)


def test_one_pass_sees_one_batch_even_if_records_are_appended_on_the_way(lab):
    """Review P1:记录在一遍估值途中有了追加(批次在窗口结束之后才落盘——记账台自己的异常;港股、美股截面则是
    每天都有的事)。这一遍里先估的基金按追加之前的算、后估的取冻结的预测,同一遍就交出两套数;同一只基金的前后
    两步也可能各读到一份。一遍只读一次记录:这一遍照旧,下一遍才整遍换过去。"""
    choice = _pin("lab_track_beta")
    at_close = {"sh510300": _quote(4.9, **ETF_AT_CLOSE)}
    this_pass = {}
    assert _shown(choice, at_close, _at(15, 31), batches=this_pass) == (None, cd.REASON_LIVE_CLOSED, None)
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})                     # 估到一半,这一批才落盘
    assert _shown(choice, at_close, _at(15, 31), batches=this_pass) == (None, cd.REASON_LIVE_CLOSED, None), \
        "这一遍后估的基金:同一份记录"
    assert cd.captured("cn", TARGET, this_pass) is False and set(this_pass) == {"cn"}
    assert _shown(choice, at_close, _at(15, 31), batches={}) == (6.5, "", TRACK_MODEL), "下一遍:整遍取冻结的预测"
    us = _pin("lab_ov_combo_core", lab_name="us")
    seen = {}
    assert cd.frozen_rate(CODE, us, target_compact=TARGET, batches=seen)[1] == "no_frozen_batch:no_ledger"
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred()})
    assert cd.frozen_rate(CODE, us, target_compact=TARGET, batches=seen)[1] == "no_frozen_batch:no_ledger"
    assert cd.frozen_rate(CODE, us, target_compact=TARGET, anchor="usINX", batches={})[0] == 0.85, "港股、美股截面同样一轮一份"


def test_one_fund_reads_the_ledger_once(lab, monkeypatch):
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    reads, real = [], cd._load_batch

    def counting(lab_name):
        reads.append(lab_name)
        return real(lab_name)

    monkeypatch.setattr(cd, "_load_batch", counting)
    assert _shown(choice, {}, _at(20, 35)) == (6.5, "", TRACK_MODEL) and reads == ["cn"], "判断采没采与取预测是同一次读取"
    this_round = {}
    for _ in range(3):
        _shown(choice, {}, _at(20, 35), batches=this_round)
    assert reads == ["cn", "cn"], "一轮里各只基金共用一次读取"


def test_a_failed_ledger_read_is_not_remembered(lab, monkeypatch, caplog):
    """Review P1:记账台的读取函数把读盘出错报成与内容损坏同一种异常(链头读不出也是)。读失败的结果按链头的
    时间戳记住的话,一次失败就会让这个进程直到记录再有追加之前都读不到这一批。不记住:下一次调用重读。"""
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    failing = _failing_reads(monkeypatch)
    with caplog.at_level("ERROR"):
        for _ in range(3):
            assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
            assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None)
    assert len([r for r in caplog.records if "记账台记录读取失败" in r.getMessage()]) == 1, "同一种失败只记一条"
    failing[0] = False
    assert _shown(choice, {}, _at(20, 36)) == (6.5, "", TRACK_MODEL), "记录没动过:下一次就读得出来"
    failing[0] = True
    assert _shown(choice, {}, _at(20, 37)) == (6.5, "", TRACK_MODEL), "读好的那一批记着,记录没变不再读盘"
    with caplog.at_level("ERROR"):
        cd._FROZEN.clear()
        assert cd.latest_batch("cn")[1] == "unreadable:ChainError"
    assert len([r for r in caplog.records if "记账台记录读取失败" in r.getMessage()]) == 2, "恢复之后再失败,重新记一条"


def test_a_failed_head_stat_is_unknown_not_an_empty_ledger(lab, monkeypatch):
    choice = _pin("lab_track_beta")
    head = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()}).head_path
    real_stat = type(head).stat

    def denied(self, *args, **kwargs):
        if self == head:
            raise PermissionError("stat")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(type(head), "stat", denied)
    assert cd.latest_batch("cn") == (None, "unreadable:PermissionError")
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None), "查不到链头的状态不等于还没有记录"
    assert _shown(choice, {}, _at(20, 35)) == (None, cd.REASON_LEDGER_UNKNOWN, None)


def test_segment_files_that_cannot_be_listed_are_unknown_not_an_empty_ledger(lab, monkeypatch):
    """Review P1:段文件目录有一次没列出来,读到的记录就是零条。链头明明在,不能当成「没有批次」按链头记住——
    那样这个进程直到记录再有追加之前都按「没采」算,晚上一直沿用现行算法。"""
    choice = _pin("lab_track_beta")
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    real, listed = type(ledger).segments, [False]
    monkeypatch.setattr(type(ledger), "segments", lambda self: real(self) if listed[0] else [])
    for _ in range(2):
        assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
        assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None)
    assert _shown(choice, {}, _at(20, 35)) == (None, cd.REASON_LEDGER_UNKNOWN, None)
    listed[0] = True
    assert _shown(choice, {}, _at(20, 36)) == (6.5, "", TRACK_MODEL), "目录列得出来了:不用等记录再有追加"


def test_head_seen_but_no_record_read_is_unknown_not_an_empty_ledger(lab, monkeypatch):
    """查链头状态时它还在,读的时候却读不到(一条记录都没给):同样说不准,不记成「没有批次」。"""
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    real, gone = type(ledger).read_head, [True]
    monkeypatch.setattr(type(ledger), "read_head", lambda self: None if gone[0] else real(self))
    assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
    gone[0] = False
    assert cd.batch_state("cn", TARGET)[0] == cd.BATCH_CAPTURED


def test_missing_head_file_with_records_on_disk_is_unknown_not_an_empty_ledger(lab, monkeypatch):
    """Review P1:链头文件不见了,段文件和另存的链头都还在(记账台自己的完整核对会报错)。这不是「还没有记录」:
    当成没采的话,窗口结束以后已经采下的这一天会被现行算法的值盖掉、拿去配对。核过记录层确实是空的才算没有。"""
    choice = _pin("lab_track_beta")
    assert cd.latest_batch("cn") == (None, "no_ledger") and cd.batch_state("cn", TARGET) == (cd.BATCH_ABSENT, None)
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    aside = ledger.head_path.with_name("head.json.aside")
    ledger.head_path.rename(aside)
    cd.reset_cache()
    for _ in range(2):
        assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
        assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None)
    slot = {"slot": _stamped(choice), "policy_version": _DISPLAY_POLICY_VERSION}
    assert _shown(choice, {}, _at(20, 35), **slot) == (6.5, cd.REASON_HELD, TRACK_MODEL)
    for old in (None, "sh000905"):
        stale = _stamped(choice, display_anchor=old)
        if old is None:
            del stale["display_anchor"]
        assert _shown(choice, {}, _at(20, 35), slot=stale, policy_version=_DISPLAY_POLICY_VERSION) == (
            None, cd.REASON_LEDGER_UNKNOWN, None)
    assert _shown(choice, {}, _at(20, 35)) == (None, cd.REASON_LEDGER_UNKNOWN, None)
    aside.rename(ledger.head_path)
    assert _shown(choice, {}, _at(20, 36)) == (6.5, "", TRACK_MODEL)
    ledger.head_path.rename(aside)  # 无法确认是否仍为最新,只能沿用权威槽。
    assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
    assert _shown(choice, {}, _at(20, 37), **slot) == (6.5, cd.REASON_HELD, TRACK_MODEL)
    assert _shown(choice, {}, _at(20, 37)) == (None, cd.REASON_LEDGER_UNKNOWN, None)


def test_cached_absence_rechecks_the_directory_when_the_head_is_still_missing(lab):
    """另一个进程采过、但主链头缺失时,上次确认的空目录已经过期。"""
    assert cd.latest_batch("cn") == (None, "no_ledger")
    ledger = LabStore(lab).ledger()
    ledger.append([("batch", {"target_date": "2026-11-18", "contract_digest": contract.contract_digest()})], now=NOW)
    ledger.head_path.rename(ledger.head_path.with_suffix(".aside"))
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None)


def test_later_batch_this_process_already_read_still_counts_when_the_next_read_fails(lab, monkeypatch):
    """Review P1:这个进程已经读准「最近一批是更晚的净值日」,这一天沿用现行算法。下一次读盘失败时这个结论不能
    退回「说不准」——那样槽里更早盖下的冻结预测会重新被沿用、拿去配对。记录只追加,最近一批的净值日只会往后走。"""
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    ledger = _cn_batch(lab, "2026-11-19", {CODE: _cn_pred(1.1)}, moment=datetime(2026, 11, 19, 7, 5, tzinfo=timezone.utc))
    slot = {"slot": _stamped(choice), "policy_version": _DISPLAY_POLICY_VERSION}
    other_day = (None, "frozen_batch_other_day", None)
    assert _shown(choice, {}, _at(15, 31, day=19), **slot) == other_day
    ledger.append([("nav_obs", {"rows": []})], now=datetime(2026, 11, 19, 8, 0, tzinfo=timezone.utc))
    _failing_reads(monkeypatch)
    assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_LATER, None)
    assert _shown(choice, {}, _at(15, 32, day=19), **slot) == other_day, "不沿用槽里更早盖下的那一章"
    assert cd.batch_state("cn", "20261119")[0] == cd.BATCH_CAPTURED
    assert cd.batch_state("cn", "20261120") == (cd.BATCH_UNKNOWN, None), "更晚的净值日仍然说不准"


def test_newest_record_longer_than_the_first_tail_window_widens_the_window(lab, monkeypatch):
    """Review P2:最新一条记录比先读的那一段还长,这一段里一整行都没有,读到的是零条。那不是读失败(每一遍只重试
    最小的一段,永远读不到):逐级加大再读;最大的一段也装不下才是「说不准」,按链头记住。"""
    choice = _pin("lab_track_beta")
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    ledger.append([("nav_obs", {"rows": ["x" * 3000]})], now=datetime(2026, 11, 18, 15, 40, tzinfo=timezone.utc))
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (1000, 1 << 20))
    cd.reset_cache()
    assert list(ledger.tail_records(1000)) == [], "用例前提:最小的一段装不下最新一条"
    assert _shown(choice, {}, _at(23, 50)) == (6.5, "", TRACK_MODEL)
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (1000, 2000))
    ledger.append([("nav_obs", {"rows": ["y" * 3000]})], now=datetime(2026, 11, 18, 15, 41, tzinfo=timezone.utc))
    assert cd.latest_batch("cn") == (None, "unreadable:tail_exhausted")
    assert cd.batch_state("cn", TARGET)[0] == cd.BATCH_CAPTURED, "读准过的那一批照样作数"


def test_overseas_ledger_read_failure_is_not_remembered_either(lab, monkeypatch):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred()})
    failing = _failing_reads(monkeypatch)
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET) == (None, "no_frozen_batch:unreadable:ChainError", None)
    failing[0] = False
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET, anchor="usINX")[0] == 0.85


def test_unreadable_ledger_keeps_what_the_slot_holds_instead_of_falling_back(lab, monkeypatch):
    """Review P1:读不到记录的那一轮说不准采没采。不现算;槽里上一轮替这个候选盖下的章原样沿用——让现行算法的值
    盖上去,已经确认的冻结预测就被换掉了,配对用上的是现行算法的值。槽里没有这样的章才沿用现行算法。"""
    choice = _pin("lab_track_beta")
    _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    _failing_reads(monkeypatch)
    at_close = {"sh510300": _quote(4.9, **ETF_AT_CLOSE)}
    slot = _stamped(choice)
    for moment in (_at(15, 30), _at(20, 35), _at(8, 30, day=19)):
        assert _shown(choice, at_close, moment, slot=slot, policy_version=_DISPLAY_POLICY_VERSION) == (
            6.5, cd.REASON_HELD, TRACK_MODEL), "行情齐全也不现算"
        assert _shown(choice, at_close, moment) == (None, cd.REASON_LEDGER_UNKNOWN, None)
    assert _shown(choice, at_close, _at(15, 29), slot=slot, policy_version=_DISPLAY_POLICY_VERSION)[:2] == (LIVE, ""), \
        "收盘采样窗口结束之前不看记录,也就没有「说不准」"


def test_only_a_stamp_made_for_this_very_choice_is_held(lab):
    choice = _pin("lab_track_beta")
    good = _stamped(choice)
    assert cd.held_display(good, choice, _DISPLAY_POLICY_VERSION, anchor="sh510300") == (6.5, cd.REASON_HELD, TRACK_MODEL)
    assert cd.held_display(good, choice, _DISPLAY_POLICY_VERSION, anchor="sh510300")[2] is not good["display_model"]
    combo = _pin("lab_combo_core")                                       # 改了开关:新的一段
    refused = [
        (good, combo), (_stamped(combo, shown=replace(combo, candidate="lab_track_beta", family="tracking",
                                                      formula_version="lab_track_beta_w120_l10_v1")), combo),
        ({**_stamped(combo), "display_source": "记账台·跟踪"}, combo),
        ({**_stamped(combo), "display_source": "拟合"}, combo),
        ({**_stamped(combo), "display_policy_version": _DISPLAY_POLICY_VERSION}, combo),
        ({**_stamped(combo), "display_policy_version": "old-policy+lab.cn.lab_combo_core@lab_combo_core_w120_l30_v1#s2"},
         combo),
        (_stamped(combo, rate=float("nan")), combo), (_stamped(combo, rate=True), combo),
        (_stamped(combo, rate="1.31"), combo),
        ({k: v for k, v in _stamped(combo).items() if k != "display_model"}, combo), (None, combo), ({}, combo),
    ]
    assert cd.held_display(_stamped(combo, rate=1.31), combo, _DISPLAY_POLICY_VERSION, anchor="sh510300")[0] == 1.31
    for slot, pick in refused:
        assert cd.held_display(slot, pick, _DISPLAY_POLICY_VERSION, anchor="sh510300") is None


def test_batch_read_earlier_keeps_serving_its_day_when_a_later_read_fails(lab, monkeypatch):
    """记录只追加不改写:这个进程读到过这一天的那一批,之后记录有了追加(每晚任务)而重读失败——那一批照样是真的,
    接着用它;别的净值日仍然说不准。"""
    choice = _pin("lab_track_beta")
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    assert _shown(choice, {}, _at(20, 35)) == (6.5, "", TRACK_MODEL)
    ledger.append([("nav_obs", {"rows": []})], now=datetime(2026, 11, 18, 15, 40, tzinfo=timezone.utc))
    _failing_reads(monkeypatch)
    assert cd.latest_batch("cn") == (None, "unreadable:ChainError")
    assert cd.batch_state("cn", TARGET)[0] == cd.BATCH_CAPTURED
    assert _shown(choice, {}, _at(23, 50)) == (6.5, "", TRACK_MODEL)
    assert cd.batch_state("cn", "20261119") == (cd.BATCH_UNKNOWN, None)


def test_reaching_the_end_of_the_tail_window_keeps_the_batch_this_process_already_read(lab, monkeypatch, caplog):
    """Review P2:最大的一段尾部也读不到批次(说不准)这个结论是按链头记住的。记的时候不能把这个进程此前读准的
    那一批顶掉——那一批照样是真的,这个净值日接着用它。读准了「最近一批不能用」才不再用它。"""
    choice = _pin("lab_track_beta")
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    assert _shown(choice, {}, _at(20, 35)) == (6.5, "", TRACK_MODEL)
    ledger.append([("nav_obs", {"rows": ["x" * 200]}) for _ in range(30)],
                  now=datetime(2026, 11, 18, 15, 40, tzinfo=timezone.utc))
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (2000, 4000))
    with caplog.at_level("ERROR"):
        for _ in range(2):
            assert cd.latest_batch("cn") == (None, "unreadable:tail_exhausted")
            assert cd.batch_state("cn", TARGET)[0] == cd.BATCH_CAPTURED
    assert len([r for r in caplog.records if "没有找到最近一批采样" in r.getMessage()]) == 1, "按链头记住:只读一次、只记一条"
    assert _shown(choice, {}, _at(23, 50)) == (6.5, "", TRACK_MODEL)
    assert cd.batch_state("cn", "20261119") == (cd.BATCH_UNKNOWN, None), "别的净值日仍然说不准"
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (1 << 20,))
    ledger.append([("batch", {"target_date": "2026-11-19", "captured_at": "t", "contract_digest": "0" * 64,
                              "params": {}})], now=datetime(2026, 11, 19, 7, 5, tzinfo=timezone.utc))
    assert cd.latest_batch("cn") == (None, "contract_mismatch"), "读准了:最近一批是按别的候选定义记的"
    ledger.append([("nav_obs", {"rows": []})], now=datetime(2026, 11, 19, 8, 0, tzinfo=timezone.utc))
    _failing_reads(monkeypatch)
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None), "此前那一批不再顶用"


def test_batch_buried_deeper_than_the_first_tail_window_is_still_found(lab, monkeypatch):
    """Review P2:一批完整合法的采样(加上它后面追加的记录)可能比先读的那一段尾部长。逐级加大再读;
    最大的一段也够不着、记录还更长,是「说不准」而不是「没有批次」。"""
    choice = _pin("lab_track_beta")
    ledger = _cn_batch(lab, "2026-11-18", {CODE: _cn_pred()})
    filler = [("nav_obs", {"rows": ["x" * 200]}) for _ in range(30)]
    ledger.append(filler, now=datetime(2026, 11, 18, 15, 40, tzinfo=timezone.utc))
    total = sum(path.stat().st_size for path in ledger.segments())
    assert total > 6000, "用例前提:批次埋在 6000 字节之外"
    budgets = []
    real = cd._scan_tail

    def scanning(ledger_, budget, expected):
        budgets.append(budget)
        return real(ledger_, budget, expected)

    monkeypatch.setattr(cd, "_scan_tail", scanning)
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (2000, total + 1000))
    cd.reset_cache()
    assert _shown(choice, {}, _at(20, 35)) == (6.5, "", TRACK_MODEL) and budgets == [2000, total + 1000]
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (2000, 4000))
    cd.reset_cache()
    budgets.clear()
    assert cd.latest_batch("cn") == (None, "unreadable:tail_exhausted")
    assert cd.batch_state("cn", TARGET) == (cd.BATCH_UNKNOWN, None), "够不着不等于没采"
    assert cd.latest_batch("cn")[1] == "unreadable:tail_exhausted" and budgets == [2000, 4000], \
        "这个结论只跟记录内容有关:按链头记住,不每次重读"


def test_ledger_without_any_batch_is_read_once_and_means_not_captured(lab, monkeypatch):
    LabStore(lab).ledger().append([("nav_obs", {"rows": []})], now=datetime(2026, 11, 18, 7, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (4000, 8000))
    cd.reset_cache()
    assert cd.latest_batch("cn") == (None, "no_batch") and cd.batch_state("cn", TARGET) == (cd.BATCH_ABSENT, None)
    ledger = LabStore(lab).ledger()
    ledger.append([("nav_obs", {"rows": ["x" * 200]}) for _ in range(60)],
                  now=datetime(2026, 11, 18, 7, 1, tzinfo=timezone.utc))
    assert cd.latest_batch("cn") == (None, "unreadable:tail_exhausted"), \
        "没读到第一条记录就不能说「没有批次」:更早的地方可能有"
    monkeypatch.setattr(cd, "_FROZEN_TAIL_STEPS", (4000, 1 << 20))
    cd.reset_cache()
    assert cd.latest_batch("cn") == (None, "no_batch"), "一直读到了第一条记录:确实没有"


def test_overseas_extension_only_changes_followers_and_separates_display_errors(lab):
    pinned, follower, unset = "990931", "990932", "990933"
    unit, ext = "lab_ov_track_unit", "lab_ov_combo_ext"
    display_switch.change(pinned, mode="pin", lab="us", candidate=unit, since="2027-01-04", updated_at="t",
                          execute=True)
    display_switch.change(follower, mode="champion", since="2027-01-04", updated_at="t", execute=True)
    switches = display_switch.SWITCH_FILE.read_bytes()
    state = champion_state.empty_payload()
    champion_state.STATE_FILE.parent.mkdir(parents=True)
    codes = (pinned, follower, unset)

    def publish(candidate, since):
        for code in codes:
            state["funds"][code] = {"lab": "us", "champion": candidate, "previous": unit if candidate == ext else "",
                                    "since": since, "cooldown_until": "", "retired": {}, "tries": {}}
        champion_state.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        champion_state.reset_cache()
        return [cd.effective_identity(code, _DISPLAY_POLICY_VERSION) for code in codes]

    before = publish(unit, "2027-01-04")
    previous = cd.display_model(cd.choice_for(follower), 4)
    after = publish(ext, "2027-02-01")
    assert [a != b for a, b in zip(before, after)] == [False, True, False]
    assert cd.choice_for(unset) is None and after[2] == _DISPLAY_POLICY_VERSION
    assert display_switch.SWITCH_FILE.read_bytes() == switches
    _ov_batch(lab, "us", "2027-02-02", {code: _ov_pred(preds={unit: .3, ext: .7}) for code in codes},
              moment=datetime(2027, 2, 2, 22, tzinfo=timezone.utc))
    models = {}
    for code, expected, rate in ((pinned, unit, .3), (follower, ext, .7)):
        value, why, model = cd.frozen_rate(code, cd.choice_for(code), target_compact="20270202", anchor="usINX")
        assert (value, why, model["candidate"]) == (rate, "", expected)
        assert cd.display_identity(_DISPLAY_POLICY_VERSION, model) == cd.effective_identity(code, _DISPLAY_POLICY_VERSION)
        models[code] = model
    history = [{"date": day, "display_model": identity, "display_policy_version": policy, "diff_display": diff,
                "display_source": cd.source_for_model(identity, "拟合(海外)")}
               for day, identity, policy, diff in (("2027-01-29", previous, before[1], .1),
                                                   ("2027-02-02", models[follower], after[1], .5))]
    assert cd.display_residuals(history, policy_version=after[1], model=models[follower]) == [
        {"date": "2027-02-02", "diff": .5}]


def test_mutual_overseas_frozen_extension_requires_registered_combination(lab):
    code, ext, unit = "968997", "lab_ov_combo_ext", "lab_ov_track_unit"
    registration = {"anchor": "usINX", "hedged": True, "started": "t"}
    strategy = {"anchor_source": "manual", "anchor": "usINX", "algo_id": "INDEX", "fx_hedged": True,
                "started": "t", "mutual_family": "tracking"}
    _ov_batch(lab, "us", "2026-11-18", {code: _ov_pred(
        preds={ext: .8, unit: .3}, facts={"mutual_registration": registration, "fx_hedged": True})})

    def show(candidate):
        display_switch.change(code, mode="pin", lab="us", candidate=candidate,
                              since="2026-11-18", updated_at="t", execute=True)
        return cd.display_value(code, cd.choice_for(code), anchor="usINX", prices={}, target_compact=TARGET,
                                now=NOW, quote_is_live=quote_gate.quote_is_live, overseas_source=True,
                                mutual_strategy=strategy)

    assert show(ext) == (None, "mutual_policy_mismatch", None)
    assert show(unit)[:2] == (.3, "")
    strategy["mutual_family"] = "combination"
    assert show(ext)[:2] == (.8, "")
    strategy["started"] = "later"
    assert show(ext) == (None, "frozen_registration_mismatch", None)
