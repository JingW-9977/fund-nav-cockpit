"""记账台候选的展示接入(v1.15.2):用记账台同一批纯函数算展示值;任何一环不满足就说明原因、沿用现行算法。"""
import json
from datetime import datetime, timezone

import pytest

from core.candidate_lab import capture, contract
from core.candidate_lab.store import LabStore
from core.valuation import candidates as quote_gate
from core.valuation import champion_display as cd
from core.valuation import champion_state, display_switch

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
    assert _rate(choice, target="20261117", prices={"sh510300": _quote(1.0, day="20261117")}) \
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
    return {"status": "eligible", "generation": 4, "preds": {"lab_ov_combo_core": rate}, "skipped": {}, **extra}


def test_overseas_candidate_shows_the_prediction_frozen_in_the_ledger(lab):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET) == (None, "no_frozen_batch:no_ledger", None)
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred(), "100009": _ov_pred(0.1)})
    rate, why, model = cd.frozen_rate(CODE, choice, target_compact=TARGET)
    assert (rate, why) == (0.85, "")
    assert model == {"candidate": "lab_ov_combo_core", "lab": "us",
                     "formula_version": "lab_ov_combo_core_w120_l30_v1", "generation": 4, "segment": 1}
    assert cd.display_source(choice, "拟合(海外)") == "记账台·组合(海外)"
    # 统一入口:海外实例不看本轮行情
    assert cd.display_value(CODE, choice, anchor="usINX", prices={}, target_compact=TARGET, now=NOW,
                            quote_is_live=quote_gate.quote_is_live, overseas_source=True)[0] == 0.85
    assert cd.needed_codes(CODE, "usINX") == set()


@pytest.mark.parametrize("funds, target, reason", [
    ({CODE: _ov_pred()}, "20261119", "frozen_batch_other_day"),                       # 盘中:最近一批还是上一场的
    ({"100009": _ov_pred()}, TARGET, "no_frozen_prediction"),
    ({CODE: _ov_pred(status="diagnostic")}, TARGET, "frozen_prediction_diagnostic"),
    ({CODE: {"status": "eligible", "generation": 4, "preds": {}, "skipped": {"lab_ov_combo_core": "missing_leg:usXLK"}}},
     TARGET, "missing_leg:usXLK"),
    ({CODE: _ov_pred(float("nan"))}, TARGET, "no_prediction"),
    ({CODE: _ov_pred(generation=-1)}, TARGET, "bad_frozen_prediction"),
])
def test_overseas_candidate_gives_up_when_the_frozen_prediction_does_not_fit(lab, funds, target, reason):
    choice = _pin("lab_ov_combo_core", lab_name="hk")
    _ov_batch(lab, "hk", "2026-11-18", funds)
    assert cd.frozen_rate(CODE, choice, target_compact=target) == (None, reason, None)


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
    assert cd.frozen_rate(CODE, choice, target_compact="20261117")[0] == 0.2, "每晚任务后面追加的记录不挡住这一批"
    _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred(0.6)}, moment=datetime(2026, 11, 18, 23, 0, tzinfo=timezone.utc))
    assert cd.frozen_rate(CODE, choice, target_compact=TARGET)[0] == 0.6
    assert cd.frozen_rate(CODE, choice, target_compact="20261117") == (None, "frozen_batch_other_day", None)


def test_damaged_ledger_tail_is_treated_as_no_prediction(lab, caplog):
    choice = _pin("lab_ov_combo_core", lab_name="us")
    ledger = _ov_batch(lab, "us", "2026-11-18", {CODE: _ov_pred()})
    segment = ledger.segments()[-1]
    segment.write_bytes(segment.read_bytes().replace(b"0.85", b"0.95"))
    cd.reset_cache()
    rate, why, model = cd.frozen_rate(CODE, choice, target_compact=TARGET)
    assert rate is None and why == "no_frozen_batch:unreadable:ChainError" and model is None


def test_display_value_keeps_domestic_candidates_off_overseas_sources(lab):
    choice = _pin("lab_combo_core")
    kwargs = {"anchor": "sh510300", "prices": PRICES, "target_compact": TARGET, "now": NOW,
              "quote_is_live": quote_gate.quote_is_live}
    assert cd.display_value(CODE, choice, overseas_source=True, **kwargs) == (
        None, "overseas_source_not_supported", None)
    assert cd.display_value(CODE, choice, overseas_source=False, **kwargs)[0] == round(0.5 * 1.0 + 0.4 * 2.0, 4)
