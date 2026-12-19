"""候选记账台的合同身份、参评范围、准入事实与收盘采样。"""
from datetime import date, datetime, timedelta, timezone

import pytest

from core.candidate_lab import capture, contract, factors, models, universe
from core.data import _parse_price_line
from core.valuation import evidence_ledger

TARGET = date(2026, 11, 18)                                           # 周三,A 股交易日
AT_1505 = datetime(2026, 11, 18, 7, 5, tzinfo=timezone.utc)           # 北京 15:05
SNAPSHOT_TS = "2026-11-17T15:50:00.000000Z"                           # 北京 11-17 23:50
REGISTERED = {7: "d" * 64}                                             # 记录层里登记过的参数快照


def _qt_line(code, *, price, prev, pct, stamp="20261118150003", volume="123456", sec_type="ZS",
             iopv="", ref_nav="", premium="", fields=88):
    parts = [""] * fields
    parts[0] = f'v_{code}="1'
    parts[1], parts[2] = "名称", code[2:]
    parts[3], parts[4], parts[6] = str(price), str(prev), volume
    parts[30], parts[32] = stamp, str(pct)
    if fields > 81:
        parts[61], parts[77], parts[78], parts[81] = sec_type, premium, iopv, ref_nav
    return "~".join(parts) + '";'


def _quotes(lines):
    return capture.parse_qt_text("\n".join(lines))


def _history(days=80, skip=()):
    rows = {day: 0.1 for day in universe.trading_days_before(TARGET, days)}
    for day in skip:
        rows.pop(day)
    return rows


def _profile(code, name, strategy):
    return universe.profile(code, name, {"strategy": strategy})


# ── 合同与身份 ───────────────────────────────────────────────────────
def test_candidate_identity_maps_onto_evidence_ledger_axes():
    spec = contract.CANDIDATE_BY_NAME["lab_combo_core"]
    identity = contract.identity(spec, "100001", "2026-11-18", anchor="sh510300")
    assert set(identity) == set(evidence_ledger._identity_payload(**identity))
    assert evidence_ledger.observation_id(**identity).startswith("obs-v2:")
    assert identity["alignment_mode"] == "same_target_nav_date"
    assert identity["capture_phase"] == evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
    assert identity["source_fingerprint"] == f"tencent_qt:pool:core:{factors.pool_digest('core')}"
    assert identity["is_backfill"] is False and identity["display_policy_version"] == ""
    other = contract.identity(contract.CANDIDATE_BY_NAME["lab_combo_ext"], "100001", "2026-11-18", anchor="sh510300")
    assert evidence_ledger.observation_id(**identity) != evidence_ledger.observation_id(**other)


def test_every_candidate_has_a_distinct_name_and_formula_version():
    names = [spec.name for spec in contract.CANDIDATES]
    versions = [spec.formula_version for spec in contract.CANDIDATES]
    assert len(set(names)) == len(names) == 8 and len(set(versions)) == len(versions)
    for spec in contract.CANDIDATES:
        assert evidence_ledger.candidate_contract(
            spec.name, formula_version=spec.formula_version, family=spec.family, variant=spec.name,
        )["candidate_family"] == spec.family
        if spec.pool:
            assert factors.pool(spec.pool)


def test_contract_digest_follows_the_protocol_and_the_factor_lists(monkeypatch):
    before = contract.contract_digest()
    candidates_before = contract.candidates_digest()
    summary = contract.contract_summary()
    assert summary["protocol_digest"] == contract.protocol_digest() == contract.digest(contract.load_protocol())
    assert summary["candidates"]["lab_track_beta"]["formula_version"] == "lab_track_beta_w120_l10_v1"
    monkeypatch.setitem(factors.POOLS, "core", factors.CORE_POOL + ("sh000001",))
    assert contract.contract_digest() != before and contract.candidates_digest() != candidates_before


def test_protocol_mirrors_the_existing_forward_gate_numbers():
    from core.valuation import constants

    protocol = contract.load_protocol()
    assert protocol["promotion"]["min_samples"] == constants._OFFSET_CANDIDATE_MIN_FORWARD_SAMPLES
    assert protocol["scoring_window"]["length"] == constants._OFFSET_CANDIDATE_FORWARD_WINDOW
    assert protocol["promotion"]["min_relative_gain"] == constants._OFFSET_CANDIDATE_MIN_RELATIVE_GAIN
    assert protocol["promotion"]["min_absolute_gain_pp"] == constants._OFFSET_CANDIDATE_MIN_ABSOLUTE_GAIN_PP
    assert protocol["promotion"]["p90_max_degradation"] == constants._OFFSET_CANDIDATE_P90_MAX_DEGRADATION
    assert protocol["scoring_window"]["stale_max_lag_days"] == constants._PROMOTE_STALE_MAX_LAG_DAYS


def test_factor_pools_are_domestic_and_unique():
    for name, codes in factors.POOLS.items():
        assert len(set(codes)) == len(codes), name
        assert all(factors.is_domestic_code(code) for code in codes), name
    assert set(factors.CORE_POOL) <= set(factors.all_factor_codes())
    assert not factors.is_domestic_code("hkHSI") and not factors.is_domestic_code(None)


# ── 参评范围与准入事实 ───────────────────────────────────────────────
def test_applicable_candidates_follow_market_anchor_and_bucket():
    equity = _profile("100001", "测试沪深300ETF联接A", {"algo_id": "INDEX", "anchor": "sh510300"})
    bond = _profile("100002", "测试纯债债券A", {"algo_id": "BOND", "anchor": "NONE"})
    convertible = _profile("100004", "测试可转债债券C", {"algo_id": "INDEX", "anchor": "sh000832"})
    overseas = _profile("100003", "测试纳斯达克100指数(QDII)", {"algo_id": "INDEX", "anchor": "usNDX"})
    proxy = _profile("100005", "测试纳斯达克100ETF联接(QDII)A", {"algo_id": "INDEX", "anchor": "sh513100"})
    names = lambda prof: [spec.name for spec in universe.applicable(prof)]  # noqa: E731
    assert names(equity) == ["lab_track_unit", "lab_track_beta", "lab_combo_core", "lab_combo_ext"]
    assert names(bond) == ["lab_fi_median", "lab_fi_mean", "lab_fi_few"]
    assert len(names(convertible)) == 7
    assert names(overseas) == [] and overseas["session_family"] == "us"
    assert names(proxy) == [] and proxy["session_family"] != "cn"       # 挂境内 ETF 代理锚的海外基金不在范围
    assert "lab_constant" not in {name for prof in (equity, bond, convertible) for name in names(prof)}


def test_admission_requires_daily_disclosure_history_and_cny():
    prof = _profile("100001", "测试沪深300ETF联接A", {"algo_id": "INDEX", "anchor": "sh510300"})
    facts, reasons = universe.admission(prof, _history(), TARGET)
    assert reasons == [] and facts["daily_disclosure"] == "observed" and facts["build_up"] == "no"
    assert facts["nav_date_rule"] == "same_target_nav_date" and facts["currency"] == "CNY"
    recent = universe.trading_days_before(TARGET, 20)
    assert universe.admission(prof, _history(skip=recent[:6]), TARGET)[1] == ["daily_disclosure_unknown"]
    assert universe.admission(prof, _history(days=40), TARGET)[1] == ["possible_build_up"]
    assert universe.admission(prof, None, TARGET)[1] == ["daily_disclosure_unknown", "possible_build_up"]
    usd = _profile("100006", "测试沪深300指数(美元现汇)", {"algo_id": "INDEX", "anchor": "sh000300"})
    assert "currency_not_cny" in universe.admission(usd, _history(), TARGET)[1]


def test_trading_days_before_skips_weekends_and_holidays():
    days = universe.trading_days_before(date(2026, 10, 9), 3)             # 国庆后首个交易日
    assert days == ["2026-10-08", "2026-09-30", "2026-09-29"]
    assert universe.trading_days_before(date(2026, 11, 16), 1) == ["2026-11-13"]


def test_fund_names_reads_only_code_and_name(tmp_path):
    user = tmp_path / "users" / "u1"
    user.mkdir(parents=True)
    (user / "funds.json").write_text(
        '{"funds": [{"code": "100001", "name": "测试基金A", "shares": "1"}, {"code": ["x"]}, "bad",'
        ' {"code": "100002", "name": "   "}]}', encoding="utf-8")
    (tmp_path / "users" / "u2").mkdir()
    (tmp_path / "users" / "u2" / "funds.json").write_text("not json", encoding="utf-8")
    assert universe.fund_names(tmp_path) == {"100001": "测试基金A", "100002": "100002"}
    assert universe.fund_names(tmp_path / "missing") == {}


# ── 行情解析与取数规则 ───────────────────────────────────────────────
@pytest.mark.parametrize("line", [
    _qt_line("sh000300", price=4075.71, prev=4059.11, pct=0.41),
    _qt_line("sh512480", price=0.809, prev=0.785, pct=3.06, sec_type="ETF", iopv="0.8082", ref_nav="0.8084",
             premium="0.10"),
    _qt_line("sz161005", price=1.234, prev=1.2, pct=2.83, sec_type="LOF", iopv="", ref_nav="1.2301", premium="0.3"),
    _qt_line("usNDX", price=20000.5, prev=19900.0, pct=0.51, fields=73, stamp="2026-11-17 16:00:00"),
    _qt_line("sh000300", price="--", prev=4059.11, pct=0.41),
    "v_pv_none_match=\"1\";",
])
def test_quote_parser_matches_the_main_service_parser(line):
    mine, theirs = capture.parse_qt_line(line), _parse_price_line(line)
    if theirs is None:
        assert mine is None
        return
    assert mine[0] == theirs[0]
    for key in ("price", "change_pct", "date", "time", "volume"):
        assert mine[1][key] == theirs[1][key], key
    for key in ("iopv", "ref_nav"):
        assert mine[1].get(key) == theirs[1].get(key), key


def test_quote_rate_prefers_price_over_prev_close():
    quote = _quotes([_qt_line("sh000300", price=4075.71, prev=4059.11, pct=0.41)])["sh000300"]
    assert capture.quote_rate(quote) == round((4075.71 / 4059.11 - 1) * 100, 4) == 0.409
    assert capture.quote_rate(dict(quote, prev_close=None)) == 0.41
    assert capture.quote_rate({"price": 1.0, "prev_close": 0.0, "change_pct": None}) is None


def test_close_quote_problem_lists_each_rejection():
    good = _quotes([_qt_line("sh000300", price=4075.71, prev=4059.11, pct=0.41)])["sh000300"]
    assert capture.close_quote_problem(good, "20261118") == ""
    assert capture.close_quote_problem(None, "20261118") == "no_quote"
    assert capture.close_quote_problem(dict(good, price=0.0), "20261118") == "no_price"
    assert capture.close_quote_problem(good, "20261119") == "stale_date"
    assert capture.close_quote_problem(dict(good, time="1459"), "20261118") == "before_close"
    assert capture.close_quote_problem(dict(good, time=""), "20261118") == "before_close"
    assert capture.close_quote_problem(dict(good, volume=0.0), "20261118") == "dead_quote"
    assert capture.close_quote_problem(dict(good, volume=None), "20261118") == ""


def test_anchor_input_priority_index_then_reference_nav_then_price():
    quotes = _quotes([
        _qt_line("sh000300", price=4075.71, prev=4059.11, pct=0.41),
        _qt_line("sz399481", price=128.21, prev=128.22, pct=-0.01, sec_type="ZS-ZQ"),
        _qt_line("sh512480", price=0.809, prev=0.785, pct=3.06, sec_type="ETF", iopv="0.8090", ref_nav="0.7850"),
        _qt_line("sh511360", price=112.5, prev=112.4, pct=0.09, sec_type="ETF", iopv="", ref_nav="112.41"),
    ])
    assert capture.anchor_input(quotes["sh000300"]) == ("index", 0.409)
    assert capture.anchor_input(quotes["sz399481"])[0] == "index"
    assert capture.anchor_input(quotes["sh512480"]) == ("iopv", round((0.8090 / 0.7850 - 1) * 100, 4))
    assert capture.anchor_input(quotes["sh511360"]) == ("price", round((112.5 / 112.4 - 1) * 100, 4))


def test_capture_window_is_half_open_in_beijing_time():
    def at(hour, minute, second=0):
        return datetime(2026, 11, 18, hour, minute, second, tzinfo=timezone(timedelta(hours=8)))
    assert not capture.in_capture_window(at(15, 1, 59))
    assert capture.in_capture_window(at(15, 2))
    assert capture.in_capture_window(at(15, 29, 59))
    assert not capture.in_capture_window(at(15, 30))
    assert capture.in_capture_window(AT_1505)


def test_qt_urls_batch_and_sort_codes():
    urls = capture.qt_urls([f"sh{600000 + i}" for i in range(120)] + ["sh600000"])
    assert len(urls) == 3 and urls[0].startswith("https://qt.gtimg.cn/q=sh600000,")
    assert sum(url.count(",") + 1 for url in urls) == 120


# ── 参数快照可用性 ───────────────────────────────────────────────────
def _snapshot(funds, *, cutoff="2026-11-17", created=SNAPSHOT_TS):
    return {"generation": 7, "digest": "d" * 64, "train_cutoff": cutoff, "created_at": created, "funds": funds,
            "candidates_digest": contract.candidates_digest()}


def test_snapshot_status_checks_cutoff_creation_time_and_age():
    ok = capture.snapshot_status(_snapshot({}), "current", TARGET, AT_1505, REGISTERED)
    assert ok["usable"] and ok["generation"] == 7 and ok["source"] == "current"
    assert capture.snapshot_status(None, "missing", TARGET, AT_1505, REGISTERED) == {
        "usable": False, "reason": "no_snapshot:missing", "generation": 0}
    late = capture.snapshot_status(_snapshot({}, cutoff="2026-11-18"), "current", TARGET, AT_1505, REGISTERED)
    assert (late["usable"], late["reason"]) == (False, "train_cutoff_not_before_target")
    future = capture.snapshot_status(_snapshot({}, created="2026-11-18T07:05:00.000000Z"), "current", TARGET, AT_1505, REGISTERED)
    assert (future["usable"], future["reason"]) == (False, "snapshot_not_before_capture")
    # 当天凌晨生成的快照可以用(训练截止日仍早于目标日)
    assert capture.snapshot_status(_snapshot({}, created="2026-11-17T17:30:00.000000Z"), "current", TARGET,
                                   AT_1505, REGISTERED)["usable"]
    stale = capture.snapshot_status(_snapshot({}, cutoff="2026-11-06", created="2026-11-10T15:50:00.000000Z"),
                                    "current", TARGET, AT_1505, REGISTERED)
    assert (stale["usable"], stale["reason"]) == (False, "snapshot_stale")
    edge = capture.snapshot_status(_snapshot({}, cutoff="2026-11-10", created="2026-11-11T15:50:00.000000Z"),
                                   "current", TARGET, AT_1505, REGISTERED)
    assert edge["usable"]                                                  # 正好第 5 个交易日前生成
    drifted = dict(_snapshot({}), candidates_digest="0" * 64)              # 学它时的候选定义与现在不同
    stale_contract = capture.snapshot_status(drifted, "current", TARGET, AT_1505, REGISTERED)
    assert (stale_contract["usable"], stale_contract["reason"]) == (False, "snapshot_contract_mismatch")
    legacy = {key: value for key, value in _snapshot({}).items() if key != "candidates_digest"}
    assert capture.snapshot_status(legacy, "current", TARGET, AT_1505, REGISTERED)["reason"] == "snapshot_contract_mismatch"
    for registry in ({}, {7: "e" * 64}, {6: "d" * 64}):                   # 没登记、摘要不同、登记的是别的代次
        loose = capture.snapshot_status(_snapshot({}), "current", TARGET, AT_1505, registry)
        assert (loose["usable"], loose["reason"]) == (False, "snapshot_not_registered")


# ── 组装批次 ─────────────────────────────────────────────────────────
def _batch_inputs():
    profiles = {
        "100001": _profile("100001", "测试沪深300ETF联接A", {"algo_id": "INDEX", "anchor": "sh510300"}),
        "100002": _profile("100002", "测试纯债债券A", {"algo_id": "BOND", "anchor": "NONE"}),
        "100007": _profile("100007", "测试中证500指数A", {"algo_id": "INDEX", "anchor": "sh000905"}),
    }
    quotes = _quotes([
        _qt_line("sh510300", price=4.10, prev=4.00, pct=2.5, sec_type="ETF", iopv="4.0900", ref_nav="4.0000"),
        _qt_line("sh000300", price=4100.0, prev=4000.0, pct=2.5),
        _qt_line("sh000905", price=6060.0, prev=6000.0, pct=1.0),
        _qt_line("sh511010", price=141.4141, prev=141.4, pct=0.01, sec_type="ETF", iopv="141.41", ref_nav="141.40"),
        _qt_line("sh000832", price=462.0, prev=460.0, pct=0.43, stamp="20261117150003"),          # 报价停在昨天
    ])
    funds = {
        "100001": {
            "lab_track_beta": {"formula_version": "lab_track_beta_w120_l10_v1", "beta": 0.94, "anchor": "sh510300"},
            "lab_combo_core": {"formula_version": "lab_combo_core_w120_l30_v1",
                               "weights": {"sh510300": 0.5, "sh000905": 0.4}, "anchor": "sh510300"},
            "lab_combo_ext": {"formula_version": "lab_combo_ext_w120_l30_v0",
                              "weights": {"sh510300": 0.9}, "anchor": "sh510300"},
        },
        "100002": {
            "lab_fi_median": {"formula_version": "lab_fi_median_w120_r005_v1", "intercept": 0.012,
                              "weights": {"sh511010": 0.5}},
            "lab_fi_mean": {"formula_version": "lab_fi_mean_w120_r005_v1", "intercept": 0.011,
                            "weights": {"sh511010": 0.5, "sh000832": 0.02}},
        },
    }
    nav_history = {"100001": _history(), "100002": _history(), "100007": _history(days=30)}
    return profiles, quotes, funds, nav_history


def _build(**overrides):
    profiles, quotes, funds, nav_history = _batch_inputs()
    kwargs = dict(
        target=TARGET, now=AT_1505, profiles=profiles, nav_history=nav_history, quotes=quotes,
        snapshot=_snapshot(funds), snapshot_note="current", registered_snapshots=REGISTERED, known_official={},
        fetch_meta={"requests": 1, "failed_requests": 0},
    )
    kwargs.update(overrides)
    entries = capture.build_batch(**kwargs)
    return entries[0][1], {body["code"]: body for kind, body in entries[1:]}, entries


@pytest.mark.parametrize("price", [1.231, 1.232, 1.233])
def test_small_etf_distribution_survives_one_tick_either_way(price):
    """虚构昨收下调 0.96%，三档成交价让价差跨过 1 个百分点，判定应一致。"""
    code = "sh999901"
    quote = _quotes([_qt_line(code, price=price, prev=1.238, pct=round((price / 1.238 - 1) * 100, 2),
                              sec_type="ETF", iopv="1.2313", ref_nav="1.25")])[code]
    source, rate = capture.anchor_input(quote)
    assert source == "iopv" and rate == -1.496
    assert capture.etf_gap(quote, rate)
    assert capture.etf_basis_risk(quote, rate, 1.25)


@pytest.mark.parametrize("prev, rate, expected", [
    (1.991, -0.8, False), (1.990, -0.5, True), (1.985, -0.75, True), (1.981, -0.95, True),
    (1.990, -0.25, False), (1.990, -0.2501, True), (1.990, 0.5, False),
    (1.920, -1.1, True), (1.920, -0.9, False),
])
def test_etf_guard_needs_minimum_adjustment_and_matching_gap(prev, rate, expected):
    quote = {"sec_type": "ETF", "prev_close": prev, "change_pct": 0.0}
    assert capture.etf_basis_risk(quote, rate, 2.0) is expected


def test_etf_gap_is_directional_and_does_not_correct_cash():
    quote = {"sec_type": "ETF", "prev_close": 1.96, "change_pct": 0.1}
    assert not capture.etf_basis_risk(quote, -0.9, 2.0)
    assert not capture.etf_basis_risk(quote, 1.5, 2.0)
    assert capture.etf_basis_risk(quote, -0.9001, 2.0)
    for bad in (None, 0, float("nan"), True, "2.0"):
        assert not capture.etf_basis_risk({**quote, "prev_close": bad}, -2, 2.0)
    assert not capture.etf_basis_risk({**quote, "sec_type": "LOF"}, -2, 2.0)


@pytest.mark.parametrize("change", [
    {"price": 4.0}, {"price": None}, {"price": True}, {"price": 10.0}, {"price": 4.001},
    {"problem": "dead_quote"}, {"volume": 0}, {"volume": None}, {"time": "1459"},
    {"date": "20261116"}, {"sec_type": "LOF"},
])
def test_etf_guard_needs_two_independent_signals(change):
    old = dict(price=4.2, date="20261117", time="1500", volume=100, problem="",
               sec_type="ETF", change_pct=0.1)
    prior = {"target_date": "2026-11-17", "contract_digest": contract.contract_digest(),
             "quotes": {"sh510300": {**old, **change}}}
    _, quotes, _, _ = _batch_inputs()
    quotes["sh510300"].update(iopv=3.90)
    _, rows, _ = _build(quotes=quotes, previous_batch=prior)
    assert not capture.etf_guarded(rows["100001"])
    prior["quotes"]["sh510300"] = old
    assert capture.etf_guarded(_build(quotes=quotes, previous_batch=prior)[1]["100001"])
    assert not capture.etf_guarded(_build(previous_batch=prior)[1]["100001"])
    assert not capture.etf_guarded(_build(quotes=quotes, previous_batch={**prior, "target_date": "2026-11-16"})[1]["100001"])


def test_etf_guard_replay_uses_original_basis_without_rewriting_old_batches(monkeypatch):
    _, quotes, funds, _ = _batch_inputs()
    quotes["sh510300"].update(iopv=3.90)
    prior = {"target_date": "2026-11-17", "contract_digest": contract.contract_digest(),
             "quotes": {"sh510300": dict(price=4.2, date="20261117", time="1500", volume=100,
                                         sec_type="ETF", change_pct=0.1)}}
    batch, rows, _ = _build(quotes=quotes, previous_batch=prior)
    row = rows["100001"]
    assert capture.etf_guarded(row)
    row["facts"].pop("etf_guard")
    monkeypatch.setattr(universe, "trading_days_before", lambda *_: pytest.fail("重放不应查询交易日历"))
    replay = capture.recompute(batch, row, funds)
    assert capture.etf_guarded(replay)
    assert row["preds"] == replay["preds"] and not capture.etf_guarded(row)
    batch.pop("etf_prior")
    assert "facts" not in capture.recompute(batch, row, funds)


def test_build_batch_freezes_predictions_that_can_be_recomputed_from_the_batch():
    batch, funds, entries = _build()
    assert [kind for kind, _ in entries] == ["batch", "fund_prediction", "fund_prediction", "fund_prediction"]
    assert batch["target_date"] == "2026-11-18" and batch["session"] == "cn:2026-11-18"
    assert batch["contract_digest"] == contract.contract_digest() and batch["single_source"] is True
    assert batch["contract"]["protocol_digest"] == contract.protocol_digest()
    assert batch["params"]["usable"] and batch["params"]["generation"] == 7
    assert batch["quotes"]["sh000832"]["problem"] == "stale_date" and batch["quotes"]["sh000300"]["problem"] == ""
    assert batch["funds"] == 3 and batch["eligible_funds"] == 2

    equity = funds["100001"]
    iopv_rate = round((4.09 / 4.0 - 1) * 100, 4)
    assert (equity["anchor_input"], equity["anchor_rate"]) == ("iopv", iopv_rate)
    assert equity["status"] == "eligible" and equity["reasons"] == [] and equity["generation"] == 7
    # 跟踪型用参考净值;组合型用成交价口径的行情,与训练输入一致
    assert equity["preds"] == {
        "lab_track_unit": iopv_rate,
        "lab_track_beta": models.predict_tracking(0.94, iopv_rate),
        "lab_combo_core": round(0.5 * 2.5 + 0.4 * 1.0, 4),
    }
    assert equity["skipped"] == {"lab_combo_ext": "params_version_mismatch"}

    bond = funds["100002"]
    assert bond["anchor"] == "" and bond["status"] == "eligible"
    assert bond["preds"] == {"lab_fi_median": round(0.012 + 0.5 * capture.quote_rate(batch["quotes"]["sh511010"]), 4)}
    assert bond["skipped"] == {"lab_fi_mean": "missing_leg:sh000832", "lab_fi_few": "no_params"}

    young = funds["100007"]
    assert young["status"] == "diagnostic" and young["reasons"] == ["possible_build_up"]
    assert young["preds"] == {"lab_track_unit": 1.0}                 # 诊断样本照常记录,只是不算合格
    assert young["facts"]["history_rows"] == 30


def test_build_batch_marks_funds_whose_official_nav_is_already_known():
    _, funds, _ = _build(known_official={"100001": frozenset({"2026-11-18"}), "100002": frozenset({"2026-11-17"})})
    assert funds["100001"]["status"] == "diagnostic" and funds["100001"]["reasons"] == ["official_already_known"]
    assert funds["100002"]["status"] == "eligible"


def test_build_batch_without_usable_snapshot_keeps_only_the_unit_control():
    batch, funds, _ = _build(snapshot=None, snapshot_note="missing")
    assert not batch["params"]["usable"]
    assert funds["100001"]["preds"] == {"lab_track_unit": round((4.09 / 4.0 - 1) * 100, 4)}
    assert funds["100001"]["generation"] == 0
    assert set(funds["100001"]["skipped"].values()) == {"no_snapshot:missing"}
    assert funds["100002"]["preds"] == {} and batch["eligible_funds"] == 1


def test_build_batch_skips_tracking_when_the_anchor_quote_is_not_a_close_quote():
    profiles, quotes, funds, nav_history = _batch_inputs()
    quotes["sh510300"]["time"] = "1458"
    _, rows, _ = _build(quotes=quotes)
    equity = rows["100001"]
    assert equity["anchor_input"] == "invalid:before_close" and equity["anchor_rate"] is None
    assert equity["skipped"]["lab_track_unit"] == "anchor_unavailable"
    assert equity["skipped"]["lab_track_beta"] == "anchor_unavailable"
    assert equity["skipped"]["lab_combo_core"] == "missing_leg:sh510300"
    assert equity["preds"] == {}


def test_params_trained_for_another_anchor_are_not_used_after_an_anchor_change():
    """换锚之后,旧锚学出来的系数和权重不能套到新锚上;等重新训练之前只留系数 1 的对照。"""
    profiles, quotes, funds, nav_history = _batch_inputs()
    profiles["100001"] = _profile("100001", "测试沪深300ETF联接A", {"algo_id": "INDEX", "anchor": "sh000905"})
    funds["100001"]["lab_combo_ext"]["formula_version"] = "lab_combo_ext_w120_l30_v1"
    _, rows, _ = _build(profiles=profiles, snapshot=_snapshot(funds))
    equity = rows["100001"]
    assert equity["anchor"] == "sh000905" and equity["preds"] == {"lab_track_unit": 1.0}
    assert equity["skipped"] == {name: "params_anchor_mismatch"
                                 for name in ("lab_track_beta", "lab_combo_core", "lab_combo_ext")}
    assert rows["100002"]["preds"]                                       # 固收型没有锚,不受影响


def test_unregistered_snapshot_is_not_used_for_predictions():
    batch, rows, _ = _build(registered_snapshots={})
    assert batch["params"]["reason"] == "snapshot_not_registered" and not batch["params"]["usable"]
    assert set(rows["100001"]["preds"]) == {"lab_track_unit"} and rows["100002"]["preds"] == {}


def test_valid_quote_count_only_counts_close_quotes_of_the_target_day():
    quotes = _quotes([
        _qt_line("sh000300", price=4100.0, prev=4000.0, pct=2.5),
        _qt_line("sh000905", price=6060.0, prev=6000.0, pct=1.0, stamp="20261118145903"),
        _qt_line("sh000832", price=462.0, prev=460.0, pct=0.43, stamp="20261117150003"),
    ])
    assert capture.valid_quote_count(quotes, ["sh000300", "sh000905", "sh000832", "sh000016"], TARGET) == 1
    assert capture.valid_quote_count({}, ["sh000300"], TARGET) == 0


def test_required_codes_cover_factors_and_anchors():
    profiles, *_ = _batch_inputs()
    codes = capture.required_codes(profiles)
    assert set(factors.all_factor_codes()) <= set(codes) and "sh510300" in codes and "NONE" not in codes
    assert codes == sorted(set(codes))
