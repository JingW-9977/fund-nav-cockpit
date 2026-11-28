"""海外候选记账的纯函数:汇率中间价、因子与公司行动、场次与净值日、归属与准入、预测与批次。"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.candidate_lab import contract, fx_mid, models
from core.candidate_lab import overseas as ov

BJ = timezone(timedelta(hours=8))
US, HK = ov.LABS["us"], ov.LABS["hk"]


def bj(*parts):
    return datetime(*parts, tzinfo=BJ)


# ── 汇率中间价 ───────────────────────────────────────────────────────
def _cfets(rows, labels=("USD/CNY", "EUR/CNY", "HKD/CNY"), rep="200", pages=1):
    return {"head": {"rep_code": rep}, "data": {"head": list(labels), "pageTotal": pages},
            "records": [{"date": day, "values": list(values)} for day, values in rows]}


def _safe_page(rows):
    head = "<tr><th>日期</th><th>美元</th><th>欧元</th><th>港元</th></tr>"
    body = "".join(f"<tr><td>{d}</td><td>{u}</td><td>700</td><td>{h}</td></tr>" for d, u, h in rows)
    return f'<html><table id="InfoTable">{head}{body}</table></html>'


def test_cfets_parse_keeps_only_usd_and_hkd_as_decimals():
    parsed = fx_mid.parse_cfets(_cfets([("2026-11-10", ["6.7167", "7.8", "0.85642"]),
                                        ("2026-11-11", ["6.7191", "7.9", "0.85643"])]))
    assert parsed == {"2026-11-10": {"USD": Decimal("6.7167"), "HKD": Decimal("0.85642")},
                      "2026-11-11": {"USD": Decimal("6.7191"), "HKD": Decimal("0.85643")}}


@pytest.mark.parametrize("payload", [
    None,
    _cfets([], rep="500"),
    _cfets([("2026-11-10", ["6.7", "7.8", "0.85"])], labels=("USD/CNY", "EUR/CNY", "JPY/CNY")),
    _cfets([("2026-11-10", ["6.7", "7.8", "0.85"])], pages=2),
    _cfets([("2026-11-10", ["6.7", "7.8", "0.85"]), ("2026-11-10", ["6.7", "7.8", "0.85"])]),
    _cfets([("2026-11-10", ["6.7", "7.8"])]),
    _cfets([("not-a-day", ["6.7", "7.8", "0.85"])]),
])
def test_cfets_parse_rejects_malformed_payloads(payload):
    with pytest.raises(ValueError):
        fx_mid.parse_cfets(payload)


def test_cfets_form_refuses_spans_that_would_paginate():
    assert fx_mid.cfets_form(date(2026, 8, 5), date(2026, 11, 12))["pageSize"] == "100"
    with pytest.raises(ValueError):
        fx_mid.cfets_form(date(2026, 8, 4), date(2026, 11, 12))
    with pytest.raises(ValueError):
        fx_mid.cfets_form(date(2026, 11, 12), date(2026, 11, 11))


def test_safe_parse_converts_per_hundred_units():
    parsed = fx_mid.parse_safe(_safe_page([("2026-11-10", "671.67", "85.642"), ("2026-11-11", "671.91", "85.643")]))
    assert parsed["2026-11-11"] == {"USD": Decimal("6.7191"), "HKD": Decimal("0.85643")}
    with pytest.raises(ValueError):
        fx_mid.parse_safe("<html>维护中</html>")
    with pytest.raises(ValueError):
        fx_mid.parse_safe('<table id="InfoTable"><tr><th>日期</th><th>美元</th></tr></table>')


def test_fx_leg_cross_checks_the_second_source():
    cfets = fx_mid.parse_cfets(_cfets([("2026-11-10", ["6.7167", "7.8", "0.85642"]),
                                       ("2026-11-11", ["6.7191", "7.9", "0.85643"])]))
    safe = fx_mid.parse_safe(_safe_page([("2026-11-10", "671.67", "85.642"), ("2026-11-11", "671.91", "85.643")]))
    leg = fx_mid.leg(cfets, safe, "2026-11-10", "2026-11-11")
    assert leg["check"] == fx_mid.CHECK_OK and leg["compared"] == 4
    assert leg["rates"]["USD"] == {"prev": "6.7167", "cur": "6.7191"}
    assert fx_mid.change_pct(leg, "USD") == pytest.approx((6.7191 / 6.7167 - 1) * 100)
    # 第二来源没取到:单来源,照常可用并标注
    single = fx_mid.leg(cfets, None, "2026-11-10", "2026-11-11")
    assert single["check"] == fx_mid.CHECK_UNAVAILABLE and fx_mid.change_pct(single, "HKD") is not None
    # 两个来源对不上:那个币种不可用,另一个币种不受影响
    bad = fx_mid.parse_safe(_safe_page([("2026-11-10", "671.67", "85.642"), ("2026-11-11", "671.90", "85.643")]))
    leg = fx_mid.leg(cfets, bad, "2026-11-10", "2026-11-11")
    assert leg["check"] == fx_mid.CHECK_MISMATCH and leg["rates"]["USD"] == {"problem": "mid_mismatch"}
    assert fx_mid.change_pct(leg, "USD") is None and fx_mid.change_pct(leg, "HKD") is not None
    # 主来源缺一天:不可用
    missing = fx_mid.leg(cfets, safe, "2026-11-09", "2026-11-11")
    assert missing["rates"]["USD"] == {"problem": "mid_missing"} and fx_mid.change_pct(missing, "USD") is None


# ── 因子清单与合同身份 ───────────────────────────────────────────────
def test_factor_universe_is_consistent():
    assert ov.market_of("usNDX") == "us" and ov.kline_symbol("usNDX") == "us.NDX"
    assert ov.market_of("usQQQ") == "us" and ov.kline_symbol("usQQQ") == "usQQQ.OQ"
    assert ov.market_of("hkHSI") == "hk" and ov.kline_symbol("hkHSI") == "hkHSI"
    assert ov.market_of("sh513100") == "cn" and ov.kline_symbol("sh513100") == ""
    assert ov.market_of("usTSLA") == "" and ov.market_of("hk00700") == "" and ov.market_of(None) == ""
    for name, codes in ov.POOLS.items():
        lab = ov.LABS[name.split("_")[0]]
        assert len(set(codes)) == len(codes)
        assert all(ov.market_of(code) in ov.lab_markets(lab) for code in codes), name
    assert set(ov.POOLS["us_core"]) <= set(ov.POOLS["us_ext"]) and set(ov.POOLS["hk_core"]) <= set(ov.POOLS["hk_ext"])
    assert not any(code.startswith("us") for code in ov.POOLS["hk_ext"])      # 港股截面时美股当场还没收盘


def test_overseas_contract_does_not_touch_the_domestic_identities():
    domestic = {spec.name for spec in contract.CANDIDATES}
    overseas = {spec.name for spec in ov.CANDIDATES}
    assert not domestic & overseas
    assert set(contract.contract_summary()["candidates"]) == domestic
    assert ov.contract_digest(US) != ov.contract_digest(HK) != contract.contract_digest()
    assert ov.candidates_digest(US) != ov.candidates_digest(HK) != contract.candidates_digest()
    summary = ov.contract_summary(US)
    assert summary["protocol_digest"] == contract.protocol_digest()
    assert summary["candidates"]["lab_ov_combo_ext"]["source_fingerprint"].startswith(
        "tencent_kline+tencent_qt+cfets_mid:us:pool:ext:")
    ident = ov.identity(US, ov.CANDIDATE_BY_NAME["lab_ov_track_beta"], "160213", "2026-11-11",
                        anchor="usNDX", session_family="us")
    assert ident["session_family"] == "us" and ident["alignment_mode"] == "us_nav_day:us_same_day"
    assert ident["candidate_identity"] == "anchor:usNDX" and ident["candidate_family"] == "tracking"


# ── 归属与准入 ───────────────────────────────────────────────────────
def _entry(anchor, algo="INDEX", desc=""):
    return {"strategy": {"algo_id": algo, "anchor": anchor, "desc": desc}}


def test_profile_assigns_the_lab_from_the_existing_market_contract():
    us = ov.profile("160213", "国泰纳斯达克100指数", _entry("usNDX"))
    assert us["lab"] == "us" and us["anchor"] == "usNDX" and ov.applicable(us, US) and not ov.applicable(us, HK)
    hk = ov.profile("012349", "天弘恒生科技ETF联接C", _entry("hkHSTECH"))
    assert hk["lab"] == "hk" and hk["anchor"] == "hkHSTECH" and ov.applicable(hk, HK)
    proxy = ov.profile("014425", "博时恒生医疗保健ETF发起式联接(QDII)C", _entry("sh513060"))
    assert proxy["lab"] == "hk" and proxy["anchor"] == "sh513060"
    cn = ov.profile("100001", "测试沪深300ETF联接A", _entry("sh510300"))
    assert cn["lab"] == "" and not ov.applicable(cn, US) and not ov.applicable(cn, HK)
    unknown_anchor = ov.profile("999001", "测试纳斯达克精选(QDII)", _entry("usTSLA"))
    assert unknown_anchor["lab"] == "us" and unknown_anchor["anchor"] == "" and not ov.applicable(unknown_anchor, US)
    bond = ov.profile("000274", "广发亚太中高收益债(QDII)A", _entry("NONE", algo="BOND"))
    assert bond["anchor"] == "" and not ov.applicable(bond, HK)


def test_admission_reasons():
    rows = {d.isoformat(): 0.1 for d in (date(2026, 11, 10) - timedelta(days=n) for n in range(140))}
    target = date(2026, 11, 11)
    ok = ov.profile("160213", "国泰纳斯达克100指数", _entry("usNDX"))
    facts, reasons = ov.admission(ok, rows, target)
    assert reasons == [] and facts["nav_date_rule"] == "us_nav_day:us_same_day" and facts["anchor_market"] == "us"
    asia = ov.profile("021189", "南方亚太精选ETF联接(QDII)A", _entry("sz159687"))
    assert asia["lab"] == "hk"
    assert "session_unverified" in ov.admission(asia, rows, target)[1]
    usd = ov.profile("999002", "测试纳斯达克100指数美元现汇", _entry("usNDX"))
    assert "currency_not_cny" in ov.admission(usd, rows, target)[1]
    assert set(ov.admission(ok, {}, target)[1]) == {"daily_disclosure_unknown", "possible_build_up"}


def test_required_codes_cover_the_pool_and_usable_anchors():
    profiles = {"1": {"anchor": "sh513060"}, "2": {"anchor": "hkHSF"}}
    codes = ov.required_codes(HK, profiles)
    assert set(ov.POOLS["hk_ext"]) <= set(codes) and "sh513060" in codes
    assert not any(code.startswith("us") for code in codes)
    assert "usRWR" in ov.required_codes(US, {"1": {"anchor": "usRWR"}})


# ── 场次与净值日 ─────────────────────────────────────────────────────
def test_day_status_only_accepts_exactly_one_session():
    assert ov.day_status(US, "2026-11-11") == {"sessions": ["2026-11-11"], "reason": ""}
    assert ov.day_status(US, "2026-10-08")["reason"] == "multi_session_target"        # 国庆期间的多场
    assert ov.day_status(US, "2026-11-26") == {"sessions": [], "reason": "no_session"}  # 感恩节:A 股开、美股休
    assert ov.day_status(HK, "2026-11-11") == {"sessions": ["2026-11-11"], "reason": ""}
    assert ov.day_status(HK, "2026-10-08")["reason"] == "multi_session_target"
    assert ov.day_status(HK, "2026-10-19") == {"sessions": [], "reason": "no_session"}  # 重阳节:港股休、A 股开
    assert ov.day_status(US, "2029-01-04")["reason"] == "session_calendar_unknown"
    assert ov.day_status(HK, "2025-06-10")["reason"] == "session_calendar_unknown"    # 港股休市表没覆盖这一年


def test_hk_capture_target_window():
    assert ov.capture_target(HK, bj(2026, 11, 11, 16, 14)) == ("", "", "outside_window")
    assert ov.capture_target(HK, bj(2026, 11, 11, 16, 15)) == ("2026-11-11", "2026-11-11", "")
    assert ov.capture_target(HK, bj(2026, 11, 11, 17, 29))[2] == ""
    assert ov.capture_target(HK, bj(2026, 11, 11, 17, 30))[2] == "outside_window"
    assert ov.capture_target(HK, bj(2026, 11, 14, 16, 20))[2] == "not_trading_day"       # 周六
    assert ov.capture_target(HK, bj(2026, 10, 19, 16, 20))[2] == "no_session"
    assert ov.capture_target(HK, bj(2026, 10, 8, 16, 20))[2] == "multi_session_target"


def test_us_capture_target_follows_the_eastern_close():
    # 冬令时:美东 16:00 = 北京次日 05:00。收盘 25 分钟之后、6 小时以内。
    assert ov.capture_target(US, bj(2026, 11, 12, 5, 24)) == ("", "2026-11-11", "outside_window")
    assert ov.capture_target(US, bj(2026, 11, 12, 5, 25)) == ("2026-11-11", "2026-11-11", "")
    assert ov.capture_target(US, bj(2026, 11, 12, 10, 59))[2] == ""
    assert ov.capture_target(US, bj(2026, 11, 12, 11, 0))[2] == "outside_window"
    # 夏令时:美东 16:00 = 北京次日 04:00。
    assert ov.capture_target(US, bj(2026, 7, 8, 4, 24))[2] == "outside_window"
    assert ov.capture_target(US, bj(2026, 7, 8, 4, 25)) == ("2026-07-07", "2026-07-07", "")
    # 半日市(感恩节次日 13:00 收盘 = 北京次日 02:00)。
    assert ov.capture_target(US, bj(2026, 11, 28, 2, 30)) == ("2026-11-27", "2026-11-27", "")
    assert ov.capture_target(US, bj(2026, 11, 28, 8, 0))[2] == "outside_window"
    # 美股休市日、周末、多场目标日。
    assert ov.capture_target(US, bj(2026, 11, 27, 5, 30))[2] == "no_session"            # 感恩节当天
    assert ov.capture_target(US, bj(2026, 11, 15, 5, 30))[2] == "no_session"            # 美东周六
    assert ov.capture_target(US, bj(2026, 10, 2, 4, 30)) == ("2026-10-08", "2026-10-01", "multi_session_target")
    assert ov.gap_reason(US, "2026-10-08") == "multi_session_target" and ov.gap_reason(US, "2026-11-11") == "no_capture_batch"


# ── 日线、公司行动与收盘事实 ─────────────────────────────────────────
@pytest.mark.parametrize("info, expected", [
    (None, (0.0, 1.0, True)),
    ({}, (0.0, 1.0, True)),
    ({"FHcontent": "每股分配0.358美元", "hgcgContent": "", "cqr": "2025-09-22"}, (0.358, 1.0, True)),
    ({"FHcontent": "", "hgcgContent": "每1股拆分成2股", "cqr": "2025-12-05"}, (0.0, 2.0, True)),
    ({"FHcontent": "每股分配0.2美元", "hgcgContent": "每10股合并成1股"}, (0.2, 0.1, True)),
    ({"FHcontent": "每股分配0.2港元", "hgcgContent": ""}, (0.0, 1.0, False)),
    ({"FHcontent": "", "hgcgContent": "10送3"}, (0.0, 1.0, False)),
    ({"FHcontent": "", "hgcgContent": "", "cqr": "2026-01-02"}, (0.0, 1.0, False)),
    ("每股分配0.2美元", (0.0, 1.0, False)),
])
def test_parse_event(info, expected):
    cash, factor, known = ov.parse_event(info)
    assert (pytest.approx(cash), pytest.approx(factor), known) == expected


def _kline(symbol, rows, *, key="day", qt=None):
    node = {key: [[d, "1", str(c), "1", "1", "1", info or {}] for d, c, info in rows]}
    if qt is not None:
        fields = [""] * 40
        fields[3], fields[4], fields[30] = str(qt[0]), str(qt[1]), qt[2]
        node["qt"] = {symbol: fields}
    return {"code": 0, "data": {symbol: node}}


def test_parse_kline_reads_raw_rows_and_refuses_adjusted_series():
    payload = _kline("usQQQ.OQ", [("2026-11-10", 674.76, None), ("2026-11-11", 690.38, None)],
                     qt=(690.38, 674.76, "2026-11-11 16:00:01"))
    parsed = ov.parse_kline(payload, "usQQQ.OQ")
    assert parsed["rows"] == [("2026-11-10", 674.76, None), ("2026-11-11", 690.38, None)]
    assert parsed["qt"] == {"price": 690.38, "prev_close": 674.76, "date": "20261111", "time": "1600"}
    with pytest.raises(ValueError, match="复权"):
        ov.parse_kline(_kline("usQQQ.OQ", [("2026-11-11", 690.38, None)], key="qfqday"), "usQQQ.OQ")
    with pytest.raises(ValueError):
        ov.parse_kline(_kline("usQQQ.OQ", [("2026-11-11", 1, None), ("2026-11-10", 1, None)]), "usQQQ.OQ")
    with pytest.raises(ValueError):
        ov.parse_kline({"data": {"usSPY.AM": {}}}, "usQQQ.OQ")
    with pytest.raises(ValueError):
        ov.parse_kline(_kline("usQQQ.OQ", []), "usQQQ.OQ")
    hk = ov.parse_kline(_kline("hkHSI", [("2026-11-11", 24315.92, None)], qt=(24315.92, 24557.04, "2026/11/11 16:08:28")),
                        "hkHSI")
    assert hk["qt"]["date"] == "20261111" and hk["qt"]["time"] == "1608"


def _fact(rows, qt, session="2026-11-11", code="usXLK", close="1600", recorded=None, reference=None):
    return ov.session_fact(code, ov.parse_kline(_kline(ov.kline_symbol(code), rows, qt=qt), ov.kline_symbol(code)),
                           session, close, recorded, reference)


def test_session_fact_restores_dividends_and_splits():
    plain = _fact([("2026-11-10", 100.0, None), ("2026-11-11", 101.0, None)], (101.0, 100.0, "2026-11-11 16:00:01"))
    assert plain["problem"] == "" and ov.local_rate(plain) == 1.0 and "basis" not in plain
    rows = [("2026-11-10", 100.0, None), ("2026-11-11", 99.5, {"FHcontent": "每股分配0.5美元", "hgcgContent": ""})]
    live = (99.5, 100.0, "2026-11-11 16:00:01")
    # 分红那一场:还原之前要确认日线没有为这次分红复权过——用前复权对照序列(上一场 100 → 99.5)
    dividend = _fact(rows, live, reference={"2026-11-10": 99.5, "2026-11-11": 99.5})
    assert dividend["problem"] == "" and dividend["cash"] == 0.5 and ov.local_rate(dividend) == 0.0
    assert dividend["basis"] == "reference"
    # 或者取到的行里之前有一场与采样时记下的收盘一致
    assert _fact(rows, live, recorded={"2026-11-10": 100.0})["basis"] == "recorded"
    # 两样都没有:这个因子当天不用
    assert _fact(rows, live)["problem"] == "dividend_basis_unverified"
    split = _fact([("2026-11-10", 280.0, None), ("2026-11-11", 141.4, {"FHcontent": "", "hgcgContent": "每1股拆分成2股"})],
                  (141.4, 140.0, "2026-11-11 16:00:01"))
    assert split["problem"] == "" and split["split"] == 2.0 and ov.local_rate(split) == 1.0


@pytest.mark.parametrize("rows, qt, session, problem", [
    ([("2026-11-09", 100, None), ("2026-11-10", 101, None)], (101, 100, "2026-11-10 16:00:01"), "2026-11-11", "session_row_missing"),
    ([("2026-11-11", 100, None), ("2026-11-12", 101, None)], (101, 100, "2026-11-12 16:00:01"), "2026-11-11", "session_row_not_last"),
    ([("2026-11-11", 100, None)], (100, 99, "2026-11-11 16:00:01"), "2026-11-11", "no_prev_row"),
    ([("2026-11-10", 100, None), ("2026-11-11", 101, {"FHcontent": "", "hgcgContent": "10送3"})],
     (101, 100, "2026-11-11 16:00:01"), "2026-11-11", "unknown_corporate_action"),
    ([("2026-11-10", 100, None), ("2026-11-11", 101, None)], (101, 100, "2026-11-10 16:00:01"), "2026-11-11", "stale_quote"),
    ([("2026-11-10", 100, None), ("2026-11-11", 101, None)], None, "2026-11-11", "stale_quote"),
    ([("2026-11-10", 100, None), ("2026-11-11", 101, None)], (101, 100, "2026-11-11 15:59:58"), "2026-11-11", "before_close"),
    ([("2026-11-10", 100, None), ("2026-11-11", 101, None)], (101.5, 100, "2026-11-11 16:00:01"), "2026-11-11", "close_mismatch"),
])
def test_session_fact_problems(rows, qt, session, problem):
    assert _fact(rows, qt, session)["problem"] == problem


def test_half_day_close_is_honoured():
    rows = [("2026-11-25", 100.0, None), ("2026-11-27", 101.0, None)]
    assert _fact(rows, (101.0, 100.0, "2026-11-27 13:00:02"), "2026-11-27", close="1300")["problem"] == ""
    assert _fact(rows, (101.0, 100.0, "2026-11-27 13:00:02"), "2026-11-27", close="1600")["problem"] == "before_close"


def test_leg_rates_convert_each_foreign_leg_exactly_once():
    fx = {"rates": {"USD": {"prev": "6.70", "cur": "6.767"}, "HKD": {"problem": "mid_missing"}}}
    quotes = {
        "usNDX": {"market": "us", "close": 110.0, "prev_close": 100.0, "cash": 0.0, "split": 1.0, "problem": ""},
        "hkHSI": {"market": "hk", "close": 101.0, "prev_close": 100.0, "cash": 0.0, "split": 1.0, "problem": ""},
        "sh000300": {"market": "cn", "price": 4040.0, "prev_close": 4000.0, "change_pct": 1.0, "problem": ""},
        "usQQQ": {"market": "us", "problem": "fetch_failed"},
    }
    rates = ov.leg_rates(quotes, fx)
    assert rates == {"usNDX": 11.1, "sh000300": 1.0}          # 指数涨 10%、汇率涨 1% → 11.1%,不是 11%
    assert ov.to_cny(None, 1.0) is None and ov.to_cny(1.0, None) is None


def test_history_rates_match_the_capture_formula():
    dividend = {"FHcontent": "每股分配0.5美元", "hgcgContent": ""}
    rows = [("2026-11-09", 100.0, None), ("2026-11-10", 99.5, dividend), ("2026-11-11", 101.49, None)]
    reference = {"2026-11-09": 99.5, "2026-11-10": 99.5}    # 前复权对照:分红之前那一行打了一次分红的折扣
    assert ov.history_rates(rows, "us", reference=reference) == {"2026-11-10": 0.0, "2026-11-11": 2.0}
    assert ov.history_rates(rows, "us", {"2026-11-09": 100.0}) == {"2026-11-10": 0.0, "2026-11-11": 2.0}
    # 分红行的口径没有着落:到那一天为止都不出数(不是 None,已有的值不动)
    assert ov.history_rates(rows, "us") == {"2026-11-11": 2.0}
    # 之后有一行除权信息认不得:那一天明确不能用;里面可能有分红、核不了,所以它之前的日子也都不出数——有没有旁证都一样
    unknown = rows + [("2026-11-12", 50.0, {"FHcontent": "", "hgcgContent": "看不懂"})]
    assert ov.history_rates(unknown, "us", reference=reference) == {"2026-11-12": None}
    assert ov.history_rates(unknown, "us", {"2026-11-09": 100.0}) == {"2026-11-12": None}
    assert ov.unusable_days(unknown, "us") == {"2026-11-12"}
    assert ov.basis_check(unknown, {"2026-11-09": 100.0}, reference) == (3, "dividend_basis_unverified")
    assert ov.basis_check(rows, None, reference) == (0, "") and ov.basis_check(rows, None, None) == (1, "dividend_basis_unverified")


def test_backfill_uses_the_same_numbers_as_a_capture_of_that_day():
    mid = {"2026-11-10": {"USD": Decimal("6.70"), "HKD": Decimal("0.85")},
           "2026-11-11": {"USD": Decimal("6.767"), "HKD": Decimal("0.85")}}
    filled = ov.backfill_factor_history(US, {"usNDX": {"2026-11-11": 10.0}, "hkHSI": {"2026-11-11": 1.0}},
                                        {"sh000300": {"2026-11-11": 1.0, "2026-11-10": 0.5}}, mid,
                                        ["2026-11-10", "2026-11-11"])
    assert filled == {"usNDX": {"2026-11-11": 11.1}, "hkHSI": {"2026-11-11": 1.0}, "sh000300": {"2026-11-11": 1.0}}
    # 多场的净值日(国庆后首日)不回填
    assert ov.backfill_factor_history(US, {"usNDX": {"2026-10-07": 1.0}}, {}, {}, ["2026-09-30", "2026-10-08"]) == {}


# ── 预测、批次与重算 ─────────────────────────────────────────────────
NOW = datetime(2026, 11, 11, 21, 30, tzinfo=timezone.utc)        # 北京 11-12 05:30


def _snapshot(lab, funds, created=NOW - timedelta(hours=6)):
    # 整份快照的训练截止日故意写成目标日当天:同一个截面里别的基金披露得快,不影响这只基金的参数
    return {"generation": 1, "digest": "d" * 64, "train_cutoff": "2026-11-11",
            "created_at": created.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "candidates_digest": ov.candidates_digest(lab),
            "funds": funds}


def _batch_inputs():
    quotes = {
        "usNDX": {"market": "us", "symbol": "us.NDX", "session": "2026-11-11", "close": 102.0, "prev_close": 100.0,
                  "cash": 0.0, "split": 1.0, "event": None, "problem": ""},
        "usQQQ": {"market": "us", "symbol": "usQQQ.OQ", "session": "2026-11-11", "close": 101.0, "prev_close": 100.0,
                  "cash": 0.0, "split": 1.0, "event": None, "problem": ""},
        "sh000300": {"market": "cn", "price": 4020.0, "prev_close": 4000.0, "change_pct": 0.5, "problem": ""},
        "hkHSI": {"market": "hk", "symbol": "hkHSI", "session": "2026-11-11", "problem": "fetch_failed"},
    }
    fx = {"date": "2026-11-11", "prev_date": "2026-11-10", "source": "cfets", "check": "safe_ok",
          "rates": {"USD": {"prev": "6.70", "cur": "6.70"}, "HKD": {"prev": "0.85", "cur": "0.85"}}}
    return quotes, fx


def test_build_batch_and_replay():
    quotes, fx = _batch_inputs()
    prof = ov.profile("160213", "国泰纳斯达克100指数", _entry("usNDX"))
    params = {
        "lab_ov_track_beta": {"beta": 0.9, "anchor": "usNDX", "formula_version": "lab_ov_track_beta_w120_l10_v1",
                              "last": "2026-11-10"},
        "lab_ov_combo_core": {"weights": {"usNDX": 0.6, "usQQQ": 0.3, "sh000300": 0.004}, "anchor": "usNDX",
                              "formula_version": "lab_ov_combo_core_w120_l30_v1", "last": "2026-11-10"},
        "lab_ov_combo_ext": {"weights": {"usNDX": 0.5, "hkHSI": 0.2}, "anchor": "usNDX",
                             "formula_version": "lab_ov_combo_ext_w120_l30_v1", "last": "2026-11-10"},
    }
    snapshot = _snapshot(US, {"160213": params})
    nav = {d.isoformat(): 0.1 for d in (date(2026, 11, 10) - timedelta(days=n) for n in range(140))}
    entries = ov.build_batch(
        lab=US, target=date(2026, 11, 11), session="2026-11-11", now=NOW, profiles={"160213": prof},
        nav_history={"160213": nav}, quotes=quotes, fx_leg=fx, snapshot=snapshot, snapshot_note="current",
        registered_snapshots={1: "d" * 64}, known_official={}, fetch_meta={"requests": 3},
    )
    batch, fund = entries[0][1], entries[1][1]
    assert entries[0][0] == "batch" and batch["lab"] == "us" and batch["session"] == "us:2026-11-11"
    assert batch["params"]["usable"] and batch["contract_digest"] == ov.contract_digest(US) and batch["eligible_funds"] == 1
    assert fund["status"] == "eligible" and fund["anchor_input"] == "close" and fund["anchor_rate"] == 2.0
    assert fund["preds"] == {"lab_ov_track_unit": 2.0, "lab_ov_track_beta": 1.8, "lab_ov_combo_core": 1.5}
    assert fund["skipped"] == {"lab_ov_combo_ext": "missing_leg:hkHSI"}
    assert fund["legs"]["lab_ov_combo_core"] == ["usNDX", "usQQQ"]        # 低于最小权重的腿不算用到
    again = ov.recompute(batch, fund, snapshot["funds"])
    assert all(again[key] == fund[key] for key in again)

    # 参数是按另一套候选定义学的(例如境内实例的快照):需要参数的候选不出预测
    foreign = dict(snapshot, candidates_digest=contract.candidates_digest())
    entries = ov.build_batch(
        lab=US, target=date(2026, 11, 11), session="2026-11-11", now=NOW, profiles={"160213": prof},
        nav_history={"160213": nav}, quotes=quotes, fx_leg=fx, snapshot=foreign, snapshot_note="current",
        registered_snapshots={1: "d" * 64}, known_official={"160213": {"2026-11-11"}}, fetch_meta={},
    )
    fund = entries[1][1]
    assert fund["preds"] == {"lab_ov_track_unit": 2.0} and fund["generation"] == 0
    assert set(fund["skipped"].values()) == {"snapshot_contract_mismatch"}
    assert fund["status"] == "diagnostic" and fund["reasons"] == ["official_already_known"]


def test_params_of_another_anchor_or_version_are_not_used():
    quotes, fx = _batch_inputs()
    rates = ov.leg_rates(quotes, fx)
    snap = {"usable": True, "reason": ""}
    stale = {"lab_ov_track_beta": {"beta": 0.9, "anchor": "usINX", "formula_version": "lab_ov_track_beta_w120_l10_v1",
                                   "last": "2026-11-10"},
             "lab_ov_combo_core": {"weights": {"usNDX": 1.0}, "anchor": "usNDX", "formula_version": "old",
                                   "last": "2026-11-10"}}
    _rate, preds, skipped, _legs = ov.predict_fund(anchor="usNDX", candidates=[s.name for s in ov.CANDIDATES],
                                                   rates=rates, snap=snap, fund_params=stale, target_iso="2026-11-11")
    assert preds == {"lab_ov_track_unit": 2.0}
    assert skipped == {"lab_ov_track_beta": "params_anchor_mismatch", "lab_ov_combo_core": "params_version_mismatch",
                       "lab_ov_combo_ext": "no_params"}


@pytest.mark.parametrize("last", ["2026-11-11", "2026-11-12", "", None])
def test_params_trained_through_the_target_day_are_not_used(last):
    """训练窗口已经含目标净值日(这只基金的净值先于预测见到了)、或说不清训练到哪一天:参数不用。"""
    quotes, fx = _batch_inputs()
    params = {"lab_ov_track_beta": {"beta": 0.9, "anchor": "usNDX", "formula_version": "lab_ov_track_beta_w120_l10_v1",
                                    "last": last},
              "lab_ov_combo_core": {"weights": {"usNDX": 1.0}, "anchor": "usNDX",
                                    "formula_version": "lab_ov_combo_core_w120_l30_v1", "last": last}}
    _rate, preds, skipped, _legs = ov.predict_fund(
        anchor="usNDX", candidates=["lab_ov_track_unit", "lab_ov_track_beta", "lab_ov_combo_core"],
        rates=ov.leg_rates(quotes, fx), snap={"usable": True, "reason": ""}, fund_params=params, target_iso="2026-11-11")
    assert preds == {"lab_ov_track_unit": 2.0}
    assert skipped == {"lab_ov_track_beta": "params_cutoff_not_before_target",
                       "lab_ov_combo_core": "params_cutoff_not_before_target"}


def test_late_corporate_actions_exclude_only_the_candidates_that_used_the_factor():
    quotes, _fx = _batch_inputs()
    batch = {"quotes": quotes}
    same = {"usQQQ": {"rows": [("2026-11-10", 100.0, None), ("2026-11-11", 101.0, None)]}}
    assert ov.late_events(batch, same) == ({}, set())
    event = {"FHcontent": "每股分配0.5美元", "hgcgContent": ""}
    changed, unverified = ov.late_events(
        batch, {"usQQQ": {"rows": [("2026-11-10", 100.0, None), ("2026-11-11", 101.0, event)]}})
    assert changed == {"usQQQ": event} and unverified == set()
    body = {"legs": {"lab_ov_track_unit": ["usNDX"], "lab_ov_combo_core": ["usNDX", "usQQQ"],
                     "lab_ov_combo_ext": ["usNDX", "usQQQ", "hkHSI"]}}
    assert ov.exclusions_for(body, changed) == {"lab_ov_combo_core": "late_corporate_action:usQQQ",
                                                 "lab_ov_combo_ext": "late_corporate_action:usQQQ"}
    # 重新取的日线里已经没有采样的那一场、或者根本没取到:没法核对
    rolled = {"usQQQ": {"rows": [("2026-11-12", 101.0, None), ("2026-11-13", 102.0, None)]}, "usNDX": None}
    assert ov.late_events(batch, rolled) == ({}, {"usQQQ", "usNDX"})
    assert ov.exclusions_for(body, {}, {"usQQQ"}) == {"lab_ov_combo_core": "corporate_action_unverified:usQQQ",
                                                      "lab_ov_combo_ext": "corporate_action_unverified:usQQQ"}
    assert ov.exclusions_for(body, changed, {"usNDX"})["lab_ov_track_unit"] == "corporate_action_unverified:usNDX"
    assert ov.exclusions_for(body, changed, {"usNDX"})["lab_ov_combo_core"] == "late_corporate_action:usQQQ"


def test_history_is_only_used_when_the_latest_row_matches_the_live_price():
    """整段历史的旁证:最后一行的收盘 = 实时行情的现价。供应商把字段换成后复权价时这里会对不上。"""
    rows = [("2026-11-10", 100.0, None), ("2026-11-11", 101.0, None)]
    live = {"price": 101.0, "prev_close": 100.0, "date": "20261111", "time": "1600"}
    assert ov.raw_series_problem({"rows": rows, "qt": live}) == ""
    # 最后一行是还在交易的一场、与现价不同步:改核上一行与昨收,对得上就能用
    assert ov.raw_series_problem({"rows": rows, "qt": dict(live, price=101.6)}) == ""
    assert ov.raw_series_problem({"rows": rows, "qt": dict(live, price=None)}) == ""
    # 两处都对不上(整条被放大过):不用
    assert ov.raw_series_problem({"rows": rows, "qt": dict(live, price=50.5, prev_close=50.0)}) == "close_mismatch"
    assert ov.raw_series_problem({"rows": rows, "qt": dict(live, price=202.0, prev_close=None)}) == "close_mismatch"
    assert ov.raw_series_problem({"rows": rows[-1:], "qt": dict(live, price=202.0)}) == "close_mismatch"
    assert ov.raw_series_problem({"rows": rows, "qt": dict(live, date="20261112")}) == "stale_quote"
    assert ov.raw_series_problem({"rows": rows, "qt": None}) == "no_live_quote"
    assert ov.raw_series_problem({"rows": [], "qt": live}) == "no_live_quote"


def test_train_uses_the_shared_training_rules():
    days = [(date(2026, 11, 10) - timedelta(days=n)).isoformat() for n in range(200) if (date(2026, 11, 10) - timedelta(days=n)).weekday() < 5][::-1]
    anchor = {d: ((i * 37) % 21 - 10) / 10 for i, d in enumerate(days)}
    other = {d: ((i * 53) % 19 - 9) / 10 for i, d in enumerate(days)}
    nav = {d: round(0.8 * anchor[d] + 0.2 * other[d], 4) for d in days}
    prof = ov.profile("160213", "国泰纳斯达克100指数", _entry("usNDX"))
    body = ov.train(US, {"160213": prof}, {"160213": nav}, {"usNDX": anchor, "usQQQ": other}, None)
    params = body["funds"]["160213"]
    assert body["train_cutoff"] == days[-1] and set(params) == {"lab_ov_track_beta", "lab_ov_combo_core", "lab_ov_combo_ext"}
    assert params["lab_ov_track_beta"]["anchor"] == "usNDX" and 0.6 < params["lab_ov_track_beta"]["beta"] < 1.0
    weights = params["lab_ov_combo_ext"]["weights"]
    assert weights["usNDX"] == pytest.approx(0.8, abs=0.1) and weights["usQQQ"] == pytest.approx(0.2, abs=0.1)
    again = ov.train(US, {"160213": prof}, {"160213": nav}, {"usNDX": anchor, "usQQQ": other}, body)
    assert again["funds"] == body["funds"]                      # 训练窗口没变:原样沿用
    assert models.predict_weighted(weights, {"usNDX": 1.0, "usQQQ": 1.0}, leg_weight=contract.COMBO_LEG_WEIGHT)[0] is not None


# ── 首轮独立复审的回归:收益基期、除权口径、逐市场场次、结果已知、汇率核对 ─────────
def test_prev_session_follows_each_market_calendar():
    assert ov.prev_session("us", "2026-11-27") == "2026-11-25"          # 感恩节休市
    assert ov.prev_session("us", "2026-11-09") == "2026-11-06"          # 周末
    assert ov.prev_session("hk", "2026-11-11") == "2026-11-10"
    assert ov.prev_session("cn", "2026-10-08") == "2026-09-30"          # 国庆长假
    assert ov.prev_session("us", "2031-01-06") == "" and ov.prev_session("hk", "2025-06-03") == ""   # 休市表没覆盖


SPLIT_2 = {"FHcontent": "", "hgcgContent": "每1股拆分成2股"}


@pytest.mark.parametrize("rows, qt, problem", [
    # 日线缺了 11-10 那一行:上一行不是上一场,不能把两场的累计(+10%)当成当天的收益
    ([("2026-11-09", 100.0, None), ("2026-11-11", 110.0, None)], (110.0, 109.0, "2026-11-11 16:00:01"),
     "prev_row_not_prev_session"),
    # 除权信息那一列有内容但不是认识的结构(这里是一个字符串):没核清,不能当成没有公司行动
    ([("2026-11-10", 200.0, None), ("2026-11-11", 101.0, "每1股拆分成2股")], (101.0, 200.0, "2026-11-11 16:00:01"),
     "unknown_corporate_action"),
    ([("2026-11-10", 200.0, None), ("2026-11-11", 101.0, ["x"])], (101.0, 200.0, "2026-11-11 16:00:01"),
     "unknown_corporate_action"),
    # 一拆二那天价格没有跟着跳:这条日线已经复权过,再还原就成了 +102%
    ([("2026-11-10", 100.0, None), ("2026-11-11", 101.0, SPLIT_2)], (101.0, 100.0, "2026-11-11 16:00:01"),
     "adjusted_series_suspected"),
    # 倍数太接近 1,分不清有没有复权
    ([("2026-11-10", 100.0, None), ("2026-11-11", 98.0, {"FHcontent": "", "hgcgContent": "每100股拆分成102股"})],
     (98.0, 100.0, "2026-11-11 16:00:01"), "split_unverifiable"),
])
def test_session_fact_checks_the_return_base_and_the_adjustment_basis(rows, qt, problem):
    fact = _fact(rows, qt)
    assert fact["problem"] == problem
    assert ov.leg_rates({"usXLK": fact}, {"rates": {"USD": {"prev": "6.7", "cur": "6.7"}}}) == {}      # 不进预测


def test_session_fact_without_a_known_previous_session_is_not_used():
    rows = [("2025-06-02", 100.0, None), ("2025-06-03", 101.0, None)]          # 港股休市表不覆盖 2025 年
    assert _fact(rows, (101.0, 100.0, "2025/06/03 16:08:28"), "2025-06-03", code="hkHSI")["problem"] == "prev_session_unknown"


def test_reverse_split_is_restored_and_passes_the_basis_check():
    merge = _fact([("2026-11-10", 10.0, None), ("2026-11-11", 101.0, {"FHcontent": "", "hgcgContent": "每10股合并成1股"})],
                  (101.0, 10.0, "2026-11-11 16:00:01"))
    assert merge["problem"] == "" and merge["split"] == 0.1 and ov.local_rate(merge) == 1.0
    assert ov.split_problem(280.0, 141.4, 2.0) == "" and ov.split_problem(100.0, 101.0, 1.0) == ""


def test_session_fact_compares_the_previous_close_with_the_recorded_one():
    symbol = ov.kline_symbol("usXLK")
    rows = [("2026-11-10", 99.5, None), ("2026-11-11", 100.5, {"FHcontent": "每股分配0.5美元", "hgcgContent": ""})]
    parsed = ov.parse_kline(_kline(symbol, rows, qt=(100.5, 99.5, "2026-11-11 16:00:01")), symbol)
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", {"2026-11-10": 99.5})["problem"] == ""
    # 上一批核对过现价的收盘是 100.0,现在日线里成了 99.5(像是按今天的分红复权过):不用
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", {"2026-11-10": 100.0})["problem"] == "recorded_close_changed"
    # 记下的是取到的行里没有的日子:等于没有旁证,这一场的分红要靠对照序列
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", {"2026-11-09": 1.0})["problem"] == "dividend_basis_unverified"
    reference = {"2026-11-10": 99.0, "2026-11-11": 100.5}
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", {"2026-11-09": 1.0}, reference)["problem"] == ""


def test_a_restated_earlier_row_blocks_the_restoration_of_a_later_event():
    """供应商把日线换成了前复权价:分红之前的收盘被整体调低。有没有采样旁证、漏没漏采,都要拦得住。"""
    symbol = ov.kline_symbol("usXLK")
    recorded = {"2026-11-09": 100.0}                           # 11-09 采到过,当时核对过现价的收盘是 100;11-10 漏采
    dividend = {"FHcontent": "每股分配1美元", "hgcgContent": ""}
    restated = [("2026-11-09", 99.0, None), ("2026-11-10", 99.0, None), ("2026-11-11", 100.0, dividend)]   # 前复权后
    qfq = {"2026-11-09": 99.0, "2026-11-10": 99.0, "2026-11-11": 100.0}       # 供应商的前复权序列:与这条日线一模一样
    parsed = ov.parse_kline(_kline(symbol, restated, qt=(100.0, 99.0, "2026-11-11 16:00:01")), symbol)
    # 采样:没有任何旁证也看得出来(对照序列与日线一样,说明日线已经复权过);对照序列取不到就是没法核,同样不用
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", None, qfq)["problem"] == "adjusted_series_suspected"
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded, qfq)["problem"] == "adjusted_series_suspected"
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600")["problem"] == "dividend_basis_unverified"
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded)["problem"] == "dividend_basis_unverified"
    # 读历史:整条先过 reference_problem;history_rates 自己也不会把这次分红还原出来
    pending = ov.unconfirmed_dividend_rows(restated, recorded)
    assert pending == [2] and ov.reference_problem(restated, pending, qfq) == "adjusted_series_suspected"
    assert ov.reference_problem(restated, pending, None) == "dividend_basis_unverified"
    assert ov.history_rates(restated, "us", recorded) == {} and ov.history_rates(restated, "us") == {}
    # 不复权的同一段:之前有一行与记下的收盘一致,不需要对照序列,照常还原成 1%
    raw = [("2026-11-09", 100.0, None), ("2026-11-10", 100.0, None), ("2026-11-11", 100.0, dividend)]
    parsed = ov.parse_kline(_kline(symbol, raw, qt=(100.0, 100.0, "2026-11-11 16:00:01")), symbol)
    assert ov.unconfirmed_dividend_rows(raw, recorded) == [] and not ov.needs_reference(raw, recorded)
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded)["basis"] == "recorded"
    assert ov.history_rates(raw, "us", recorded) == {"2026-11-10": 0.0, "2026-11-11": 1.0}
    # 没有旁证的不复权日线:对照序列在分红之前那一行低一次分红 → 核得上
    true_qfq = {"2026-11-09": 99.0, "2026-11-10": 99.0, "2026-11-11": 100.0}
    assert ov.needs_reference(raw, None) and ov.needs_reference(raw, None, "2026-11-11") and not ov.needs_reference(raw, None, "2026-11-10")
    assert ov.reference_problem(raw, ov.unconfirmed_dividend_rows(raw, None), true_qfq) == ""
    assert ov.history_rates(raw, "us", None, true_qfq) == {"2026-11-10": 0.0, "2026-11-11": 1.0}
    # 更早的一行对不上,但这一场没有除权、上一场也没被改:这一场的收益(两行相除)不受影响,照常用
    plain = [("2026-11-09", 99.0, None), ("2026-11-10", 100.0, None), ("2026-11-11", 101.0, None)]
    parsed = ov.parse_kline(_kline(symbol, plain, qt=(101.0, 100.0, "2026-11-11 16:00:01")), symbol)
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded)["problem"] == ""
    assert ov.history_rates(plain, "us", recorded) == {"2026-11-11": 1.0}
    # 分红行没有着落时,到它为止的日子都不出数,它之后的日子照常
    later = restated + [("2026-11-12", 101.0, None), ("2026-11-13", 102.01, None)]
    assert ov.history_rates(later, "us", recorded) == {"2026-11-12": 1.0, "2026-11-13": 1.0}


def test_history_rows_drop_a_last_bar_that_only_the_previous_close_can_vouch_for():
    rows = [("2026-11-11", 100.0, None), ("2026-11-12", 101.0, None), ("2026-11-13", 96.7, None)]
    live = {"price": 96.7, "prev_close": 101.0, "date": "20261113", "time": "1600"}
    assert ov.history_rows({"rows": rows, "qt": live}) == (rows, "")
    # 最后一行与现价对不上(不管是还在交易,还是已收盘的一行本身不对):只有上一行核得上,最后一行不用
    assert ov.history_rows({"rows": rows, "qt": dict(live, price=95.74)}) == (rows[:-1], "")
    assert ov.history_rates(ov.history_rows({"rows": rows, "qt": dict(live, price=95.74)})[0], "us") == {"2026-11-12": 1.0}
    assert ov.history_rows({"rows": rows, "qt": dict(live, price=95.74, prev_close=99.0)}) == ([], "close_mismatch")
    assert ov.history_rows({"rows": rows, "qt": dict(live, date="20261116")}) == ([], "stale_quote")
    assert ov.history_rows({"rows": [], "qt": live}) == ([], "no_live_quote")


def test_history_rates_refuse_gaps_unknown_columns_and_restated_rows():
    rows = [("2026-11-06", 100.0, None), ("2026-11-09", 101.0, None), ("2026-11-11", 111.1, None),      # 缺 11-10
            ("2026-11-12", 112.211, "看不懂的一列"), ("2026-11-13", 113.3331, None)]
    # 11-11 缺了上一场、11-12 的除权信息认不得:两天都明确不能用;认不得的那一行里可能有分红,它之前的日子也不出数
    assert ov.history_rates(rows, "us") == {"2026-11-11": None, "2026-11-12": None, "2026-11-13": 1.0}
    assert ov.history_rates(rows[:3], "us") == {"2026-11-09": 1.0, "2026-11-11": None}
    # 与采样时记下的收盘对不上的行:用到它的两天都不出数(结果里没有这两天),其余照常
    rows = [("2026-11-09", 100.0, None), ("2026-11-10", 101.0, None), ("2026-11-11", 102.01, None),
            ("2026-11-12", 103.0301, None)]
    assert ov.history_rates(rows, "us", {"2026-11-10": 101.5}) == {"2026-11-12": 1.0}
    assert ov.history_rates(rows, "us", {"2026-11-10": 101.0, "2026-11-12": 103.0301}) == {
        "2026-11-10": 1.0, "2026-11-11": 1.0, "2026-11-12": 1.0}
    # 日历判不清上一场的行(港股 2025 年)同样明确不能用
    assert ov.history_rates([("2025-06-02", 100.0, None), ("2025-06-03", 101.0, None)], "hk") == {"2025-06-03": None}


def test_a_forward_adjusted_series_is_caught_at_a_split_row():
    live = {"price": 101.0, "prev_close": 100.0, "date": "20261111", "time": "1600"}
    raw = [("2026-11-09", 198.0, None), ("2026-11-10", 200.0, None), ("2026-11-11", 101.0, SPLIT_2)]
    adjusted = [("2026-11-09", 99.0, None), ("2026-11-10", 100.0, None), ("2026-11-11", 101.0, SPLIT_2)]   # 最新一行没变
    assert ov.raw_series_problem({"rows": raw, "qt": live}) == ""
    assert ov.raw_series_problem({"rows": adjusted, "qt": live}) == "adjusted_series_suspected"
    assert ov.history_rates(raw, "us")["2026-11-11"] == 1.0 and ov.history_rates(adjusted, "us")["2026-11-11"] is None


def test_recorded_closes_only_keep_live_verified_foreign_closes():
    quotes, _fx = _batch_inputs()
    assert ov.recorded_closes([{"quotes": quotes}, {}]) == {"usNDX": {"2026-11-11": 102.0}, "usQQQ": {"2026-11-11": 101.0}}


def test_backfill_checks_each_market_leg_the_way_capture_does():
    day = "2027-01-04"                      # 元旦后首日:美股恰好一场,港股按现行学习闸不是恰好一场
    assert ov.day_status(US, day) == {"sessions": [day], "reason": ""} and ov.day_status(HK, day)["reason"]
    assert ov.leg_session(US, "us", day, day) == (day, "")
    assert ov.leg_session(US, "hk", day, day) == (day, "hk_" + ov.day_status(HK, day)["reason"])
    assert ov.leg_session(US, "cn", day, day) == (day, "")
    assert ov.leg_session(HK, "hk", "2026-11-11", "2026-11-11") == ("2026-11-11", "")
    # 美股因子取映射到这个净值日的那一场,港股因子取净值日当天——两者不是同一天时也一样
    assert ov.leg_session(US, "us", "2026-11-11", "2026-11-10") == ("2026-11-10", "")
    assert ov.leg_session(US, "hk", "2026-11-11", "2026-11-10") == ("2026-11-11", "")
    rate = {"USD": Decimal("6.70"), "HKD": Decimal("0.85")}
    filled = ov.backfill_factor_history(US, {"usNDX": {day: 1.0}, "hkHSI": {day: 2.0}}, {}, {"2026-12-31": rate, day: rate},
                                        ["2026-12-31", day])
    assert filled == {"usNDX": {day: 1.0}, "hkHSI": {day: None}}       # 港股因子这一天按规则不用:已有的值要拿掉


def test_backfill_tells_unusable_days_from_days_it_cannot_judge():
    mid = {"2026-11-10": {"USD": Decimal("6.70"), "HKD": Decimal("0.85")}, "2026-11-11": {"HKD": Decimal("0.85")}}
    local = {"usNDX": {"2026-11-11": None},          # 日线在,但那一场明确不能用 → None,调用方拿掉已有的值
             "usQQQ": {},                            # 日线里没有那一场 → 不出现,已有的值不动
             "usSPY": {"2026-11-11": 1.0},           # 美元中间价缺 → 不出现
             "hkHSI": {"2026-11-11": 1.0}}
    assert ov.backfill_factor_history(US, local, {}, mid, ["2026-11-10", "2026-11-11"]) == {
        "usNDX": {"2026-11-11": None}, "hkHSI": {"2026-11-11": 1.0}}


def test_only_domestic_factors_enter_history_from_batches():
    quotes, fx = _batch_inputs()
    history = ov.ingest_factor_history({"2026-11-11": {"quotes": quotes, "fx": fx}}, {"usNDX": {"2026-11-10": 0.3}})
    assert history == {"usNDX": {"2026-11-10": 0.3}, "sh000300": {"2026-11-11": 0.5}}


def test_outcome_is_known_once_the_lab_itself_has_seen_the_target_nav():
    assert not ov.outcome_known("160213", "2026-11-11", {}, {"160213": {"2026-11-10": 0.1}})
    assert ov.outcome_known("160213", "2026-11-11", {"160213": {"2026-11-11"}}, {})
    assert ov.outcome_known("160213", "2026-11-11", {}, {"160213": {"2026-11-11": 0.1}})          # 回填或补历史取到了
    assert ov.outcome_known("160213", "2026-11-11", {}, {"160213": {"2026-11-12": 0.1}})          # 已经见到更晚的
    assert not ov.outcome_known("160213", "2026-11-11", {}, {"000001": {"2026-11-11": 0.1}})
    quotes, fx = _batch_inputs()
    prof = ov.profile("160213", "国泰纳斯达克100指数", _entry("usNDX"))
    nav = {d.isoformat(): 0.1 for d in (date(2026, 11, 11) - timedelta(days=n) for n in range(140))}     # 含目标日
    entries = ov.build_batch(
        lab=US, target=date(2026, 11, 11), session="2026-11-11", now=NOW, profiles={"160213": prof},
        nav_history={"160213": nav}, quotes=quotes, fx_leg=fx, snapshot=_snapshot(US, {}), snapshot_note="current",
        registered_snapshots={1: "d" * 64}, known_official={}, fetch_meta={},
    )
    assert entries[1][1]["status"] == "diagnostic" and entries[1][1]["reasons"] == ["official_already_known"]
    assert entries[0][1]["eligible_funds"] == 0


def test_fx_check_is_only_ok_when_every_used_value_was_compared():
    cfets = fx_mid.parse_cfets(_cfets([("2026-11-10", ["6.7167", "7.8", "0.85642"]),
                                       ("2026-11-11", ["6.7191", "7.9", "0.85643"])]))
    full = fx_mid.parse_safe(_safe_page([("2026-11-10", "671.67", "85.642"), ("2026-11-11", "671.91", "85.643")]))
    leg = fx_mid.leg(cfets, full, "2026-11-10", "2026-11-11")
    assert leg["check"] == fx_mid.CHECK_OK
    assert leg["checked"] == {"USD": {"prev": "ok", "cur": "ok"}, "HKD": {"prev": "ok", "cur": "ok"}}
    # 第二来源只有前一天的港元:美元腿其实一个值都没核到,不能标成全部核过
    partial = fx_mid.parse_safe(_safe_page([("2026-11-10", "", "85.642")]))
    leg = fx_mid.leg(cfets, partial, "2026-11-10", "2026-11-11")
    assert leg["check"] == fx_mid.CHECK_PARTIAL and leg["compared"] == 1
    assert leg["checked"] == {"USD": {"prev": "missing", "cur": "missing"}, "HKD": {"prev": "ok", "cur": "missing"}}
    assert fx_mid.change_pct(leg, "USD") is not None and fx_mid.change_pct(leg, "HKD") is not None     # 照常可用
    single = fx_mid.leg(cfets, None, "2026-11-10", "2026-11-11")
    assert single["check"] == fx_mid.CHECK_UNAVAILABLE and single["compared"] == 0
    assert single["checked"]["USD"] == {"prev": "missing", "cur": "missing"}
    bad = fx_mid.parse_safe(_safe_page([("2026-11-10", "671.67", "85.642"), ("2026-11-11", "671.90", "85.643")]))
    leg = fx_mid.leg(cfets, bad, "2026-11-10", "2026-11-11")
    assert leg["check"] == fx_mid.CHECK_MISMATCH and leg["checked"]["USD"] == {"prev": "ok", "cur": "mismatch"}


# ── 第三轮独立复审的回归 ──────────────────────────────────────────────
@pytest.mark.parametrize("bad_row, expected, earlier_day_written", [
    # 除权信息认不得:里面可能有分红,它之前的日子也不出数
    (("2026-11-10", 98.0, {"FHcontent": "", "hgcgContent": "10送3"}), {"2026-11-10": None, "2026-11-11": 1.0}, False),
    # 拆并倍数太接近 1,分不清有没有复权(除权信息本身认得,没有分红)
    (("2026-11-10", 98.0, {"FHcontent": "", "hgcgContent": "每100股拆分成102股"}), {"2026-11-10": None, "2026-11-11": 1.0}, True),
    # 除权信息那一列不是认识的结构
    (("2026-11-10", 98.0, "看不懂的一列"), {"2026-11-10": None, "2026-11-11": 1.0}, False),
])
def test_definitely_unusable_days_are_reported_even_when_recorded_closes_disagree(bad_row, expected, earlier_day_written):
    """更早的一行与记下的收盘对不上、之后又有除权行:那个除权行本身明确不能用时,必须照样报成 None
    (拿掉已有的值),不能被「分不清、不出数」盖住。"""
    recorded = {"2026-11-06": 100.0}
    rows = [("2026-11-06", 99.0, None), ("2026-11-09", 99.0, None), bad_row, ("2026-11-11", 98.98, None)]
    assert ov.history_rates(rows, "us", recorded) == expected
    assert ov.history_rates(rows, "us") == ({"2026-11-09": 0.0, **expected} if earlier_day_written else expected)


def test_a_gap_is_reported_even_inside_a_range_held_back_by_reconciliation():
    recorded = {"2026-11-06": 100.0}
    dividend = {"FHcontent": "每股分配1美元", "hgcgContent": ""}
    rows = [("2026-11-06", 99.0, None), ("2026-11-09", 99.0, None), ("2026-11-11", 99.0, None),      # 缺 11-10
            ("2026-11-12", 99.0, dividend), ("2026-11-13", 99.99, None)]
    # 11-11 的上一行不是上一场:明确不能用;11-12(除权行)及之前其余的日子因对账不出数;11-13 照常
    assert ov.history_rates(rows, "us", recorded) == {"2026-11-11": None, "2026-11-13": 1.0}


def test_which_legs_need_a_corporate_action_check_is_frozen_with_the_fact():
    assert ov.fact_stub("usQQQ", "2026-11-11") == {"market": "us", "symbol": "usQQQ.OQ", "kind": "etf",
                                                   "session": "2026-11-11"}
    assert ov.fact_stub("usNDX", "2026-11-11")["kind"] == "index" and ov.fact_stub("hkHSI", "2026-11-11")["kind"] == "index"
    fact = _fact([("2026-11-10", 100.0, None), ("2026-11-11", 101.0, None)], (101.0, 100.0, "2026-11-11 16:00:01"))
    assert fact["kind"] == "etf" and fact["symbol"] == "usXLK.AM"
    # 按冻结的事实判,不看现在的清单:清单里已经没有这只 ETF 也要核;价格指数不用核
    assert ov.needs_action_check("usGONE", {"market": "us", "kind": "etf", "symbol": "usGONE.N"})
    assert not ov.needs_action_check("usQQQ", {"market": "us", "kind": "index"})
    # 没有这一项的记录按现在的清单判
    assert ov.needs_action_check("usQQQ", {"market": "us"}) and not ov.needs_action_check("usNDX", {"market": "us"})
    assert not ov.needs_action_check("usGONE", None)


def test_reference_series_parsing_and_the_basis_rules():
    payload = {"data": {"usQQQ.OQ": {"qfqday": [["2026-11-10", "1", "99.50", "1", "1", "1"], ["bad", "1", "2"],
                                                 ["2026-11-11", "1", "100.25", "1", "1", "1", {}]]}}}
    assert ov.reference_closes(payload, "usQQQ.OQ") == {"2026-11-10": 99.5, "2026-11-11": 100.25}
    for bad in ({}, {"data": {"usQQQ.OQ": {"day": [["2026-11-10", "1", "2"]]}}}, {"data": {"usQQQ.OQ": {"qfqday": []}}}):
        with pytest.raises(ValueError, match="前复权"):
            ov.reference_closes(bad, "usQQQ.OQ")
    dividend = {"FHcontent": "每股分配0.4美元", "hgcgContent": ""}
    rows = [("2026-11-09", 50.0, None), ("2026-11-10", 50.0, dividend), ("2026-11-11", 50.5, None)]

    def verdict(before, on_the_day=50.0):
        return ov.reference_problem(rows, [1], {"2026-11-09": before, "2026-11-10": on_the_day})

    assert verdict(49.6) == ""                                           # 对照价在分红之前低一次分红:反推值 0.4
    assert verdict(48.91, 49.3) == ""                                    # 之后还有分红:两行都低,比掉了,反推值仍约 0.4
    assert verdict(49.93) == "adjusted_series_suspected"                 # 反推值 0.07,算上舍入也不到四分之一次
    assert verdict(50.0) == "adjusted_series_suspected"                  # 两行的对照价与日线价一样:已经复权过
    assert verdict(49.9) == "dividend_basis_unverified"                  # 反推值 0.1,卡在舍入的缝里:分不清
    assert ov.reference_problem(rows, [1], {"2026-11-10": 50.0}) == "dividend_basis_unverified"    # 对照里没有上一行
    assert ov.reference_problem(rows, [1], {"2026-11-09": 49.6}) == "dividend_basis_unverified"    # 没有分红当天那一行
    assert ov.reference_problem(rows, [1], {}) == "dividend_basis_unverified"
    assert ov.reference_problem(rows, [], None) == ""
    tiny = [("2026-11-09", 50.0, None), ("2026-11-10", 50.0, {"FHcontent": "每股分配0.004美元", "hgcgContent": ""})]
    assert ov.reference_problem(tiny, [1], {"2026-11-09": 50.0, "2026-11-10": 50.0}) == "dividend_basis_unverified"
    # 哪些分红行还没有旁证:之前有一行与记下的收盘一致、而且这次分红大到「复权过就一定对不上」才算有
    two = rows + [("2026-11-12", 50.5, dividend)]
    assert ov.unconfirmed_dividend_rows(two, None) == [1, 3]
    assert ov.unconfirmed_dividend_rows(two, {"2026-11-09": 50.0}) == []
    assert ov.unconfirmed_dividend_rows(two, {"2026-11-11": 50.5}) == [1]                     # 只证实得了它之后的
    assert ov.unconfirmed_dividend_rows(two, {"2026-11-09": 49.0, "2026-11-10": 50.0}) == [1]  # 当天自己的收盘不算
    assert ov.unconfirmed_dividend_rows(two, {"2026-11-12": 50.5}) == [1, 3]
    assert ov.unconfirmed_dividend_rows([("2026-11-09", 50.0, dividend)], None) == []          # 第一行没有上一行,本来就不出数


def test_a_dividend_smaller_than_the_matching_tolerance_is_not_confirmed_by_a_matching_close():
    """价格 200、分红 0.011:复权只会让之前的收盘变 0.0055%,落在「一致」的容差里。这时一致说明不了问题,要取对照;
    而这么小的分红在两位小数的对照价上也分不清——没法核,不用。"""
    small = {"FHcontent": "每股分配0.011美元", "hgcgContent": ""}
    recorded = {"2026-11-10": 200.0}
    raw = [("2026-11-10", 200.0, None), ("2026-11-11", 199.989, small)]
    restated = [("2026-11-10", 199.989, None), ("2026-11-11", 199.989, small)]          # 已经被前复权
    assert ov.unconfirmed_dividend_rows(raw, recorded) == [1] and ov.unconfirmed_dividend_rows(restated, recorded) == [1]
    assert ov.needs_reference(raw, recorded, "2026-11-11")
    qfq = {"2026-11-10": 199.99, "2026-11-11": 199.99}                                  # 两位小数的前复权价
    assert ov.reference_problem(raw, [1], qfq) == ov.reference_problem(restated, [1], qfq) == "dividend_basis_unverified"
    symbol = ov.kline_symbol("usXLK")
    parsed = ov.parse_kline(_kline(symbol, restated, qt=(199.989, 199.989, "2026-11-11 16:00:01")), symbol)
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded, qfq)["problem"] == "dividend_basis_unverified"
    assert ov.history_rates(restated, "us", recorded, qfq) == {} == ov.history_rates(raw, "us", recorded, qfq)
    # 同样的价格,分红大到容差盖不住(0.05 > 200 × 0.01% + 半分钱):有一致的旁证就够了
    big = {"FHcontent": "每股分配0.05美元", "hgcgContent": ""}
    assert ov.unconfirmed_dividend_rows([("2026-11-10", 200.0, None), ("2026-11-11", 199.95, big)], recorded) == []


def test_the_reference_gap_is_measured_in_the_share_basis_of_the_day_before_the_dividend():
    """反推值只用分红前后两行:当天的拆并按倍数折回上一行的股数口径,之后的拆并与分红在两行上都有、比掉了。"""
    cash = {"FHcontent": "每股分配0.1美元", "hgcgContent": ""}
    # 分红与十股并一股在同一天:上一场不复权收盘 10,两行的前复权价都是 99
    same_day = [("2026-11-10", 10.0, None), ("2026-11-11", 99.0, {"FHcontent": "每股分配0.1美元", "hgcgContent": "每10股合并成1股"})]
    assert ov.reference_problem(same_day, [1], {"2026-11-10": 99.0, "2026-11-11": 99.0}) == ""
    assert ov.history_rates(same_day, "us", None, {"2026-11-10": 99.0, "2026-11-11": 99.0}) == {"2026-11-11": 0.0}
    # 分红之后另一天并股:之前那次分红照样核得上
    later = [("2026-11-09", 10.0, None), ("2026-11-10", 9.9, cash), ("2026-11-11", 99.0, {"FHcontent": "", "hgcgContent": "每10股合并成1股"})]
    assert ov.reference_problem(later, [1], {"2026-11-09": 99.0, "2026-11-10": 99.0, "2026-11-11": 99.0}) == ""
    # 分红之后一拆二:两行的前复权价都减半
    split = [("2026-11-09", 100.0, None), ("2026-11-10", 99.0, {"FHcontent": "每股分配1美元", "hgcgContent": ""}),
             ("2026-11-11", 49.5, SPLIT_2)]
    assert ov.reference_problem(split, [1], {"2026-11-09": 49.5, "2026-11-10": 49.5}) == ""       # (100 − 1) ÷ 2 与 99 ÷ 2
    assert ov.reference_problem(split, [1], {"2026-11-09": 50.0, "2026-11-10": 49.5}) == "adjusted_series_suspected"
    # 采样旁证隔着拆并:按减法算的那一项,每股现金先折到旁证那一行的股数口径(这里 0.05 × 2 ÷ 100 = 0.1%)
    evidence_before_split = [("2026-11-09", 100.0, None), ("2026-11-10", 50.0, SPLIT_2),
                             ("2026-11-11", 49.95, {"FHcontent": "每股分配0.05美元", "hgcgContent": ""})]
    assert ov.unconfirmed_dividend_rows(evidence_before_split, {"2026-11-09": 100.0}) == []     # 0.1% > 0.01% + 一分钱 ÷ 100
    assert ov.unconfirmed_dividend_rows(evidence_before_split, {"2026-11-10": 50.0}) == []      # 0.1% > 0.01% + 一分钱 ÷ 50
    small_after_split = evidence_before_split[:2] + [("2026-11-11", 49.99, {"FHcontent": "每股分配0.01美元", "hgcgContent": ""})]
    assert ov.unconfirmed_dividend_rows(small_after_split, {"2026-11-09": 100.0}) == [2]        # 0.02% 不大于 0.01% + 0.01%
    assert ov.unconfirmed_dividend_rows(small_after_split, {"2026-11-10": 50.0}) == [2]         # 0.02% < 0.01% + 0.02%
    # 对照价舍入到两位小数:不复权 50.002、分红 0.006、前复权 49.996 记成 50.00——分不清,按没法核,不是「已复权」
    fine = [("2026-11-10", 50.002, None), ("2026-11-11", 49.996, {"FHcontent": "每股分配0.006美元", "hgcgContent": ""})]
    assert ov.reference_problem(fine, [1], {"2026-11-10": 50.0, "2026-11-11": 50.0}) == "dividend_basis_unverified"


def test_a_domestic_factor_resuming_after_a_day_without_a_valid_close_is_not_ingested():
    """上一个交易日的批次里这个境内因子没有合格的收盘(多半是停牌):当天的涨跌是几天的累计,不并进训练历史。"""
    good = {"market": "cn", "price": 4020.0, "prev_close": 4000.0, "change_pct": 0.5, "problem": ""}
    halted = {"market": "cn", "problem": "stale_quote"}
    batches = {"2026-11-10": {"quotes": {"sh000300": good, "sh513100": halted}},
               "2026-11-11": {"quotes": {"sh000300": good, "sh513100": good, "sz159941": good}}}
    history = ov.ingest_factor_history(batches, {})
    assert history == {"sh000300": {"2026-11-10": 0.5, "2026-11-11": 0.5},
                       "sz159941": {"2026-11-11": 0.5}}          # 上一批里没有这个因子:无从判断,照常并入
    # 上一个交易日没有批次(漏采):同样无从判断,照常并入
    assert ov.ingest_factor_history({"2026-11-11": batches["2026-11-11"]}, {})["sh513100"] == {"2026-11-11": 0.5}


# ── 第六轮独立复审的回归 ──────────────────────────────────────────────
def test_the_batch_that_just_left_the_recent_window_still_counts_as_evidence():
    """停牌那一批刚滚出最近若干批、复牌那一批还在:不能把「没载入」当成「没有这回事」。"""
    good = {"market": "cn", "price": 4020.0, "prev_close": 4000.0, "change_pct": 0.5, "problem": ""}
    recent = {"2026-11-11": {"quotes": {"sh513100": good, "sh000300": good}}}
    evicted = ("2026-11-10", frozenset({"sh513100"}))            # 上一个交易日那一批里 sh513100 的报价不合格
    assert ov.ingest_factor_history(recent, {}, evicted) == {"sh000300": {"2026-11-11": 0.5}}
    assert ov.ingest_factor_history(recent, {}, ("2026-11-09", frozenset({"sh513100"})))["sh513100"] == {"2026-11-11": 0.5}
    assert ov.ingest_factor_history(recent, {})["sh513100"] == {"2026-11-11": 0.5}
    # 日线已经标成不能用的日子(值为空):批次并入时不覆盖
    assert ov.ingest_factor_history(recent, {"sh513100": {"2026-11-11": None}})["sh513100"] == {"2026-11-11": None}


# ── 第七轮独立复审的回归 ──────────────────────────────────────────────
def test_days_before_an_unsettled_dividend_are_not_written_either():
    """前复权会改写除权日之前的每一行,连普通交易日相邻两行的比值都可能变:分红的口径没有着落时,到它为止的日子都不能出数。"""
    dividend = {"FHcontent": "每股分配10美元", "hgcgContent": ""}
    raw = [("2026-11-09", 100.0, None), ("2026-11-10", 101.0, None), ("2026-11-11", 91.0, dividend), ("2026-11-12", 91.91, None)]
    restated = [("2026-11-09", 90.0, None), ("2026-11-10", 91.0, None), ("2026-11-11", 91.0, dividend), ("2026-11-12", 91.91, None)]
    qfq = {"2026-11-09": 90.0, "2026-11-10": 91.0, "2026-11-11": 91.0, "2026-11-12": 91.91}
    assert ov.history_rates(raw, "us", None, qfq) == {"2026-11-10": 1.0, "2026-11-11": 0.0, "2026-11-12": 1.0}
    # 主序列已经被前复权(11-10 的「涨跌」成了 1.1111%),而对照取不到:11-10 与 11-11 都不出数,只算分红之后的
    assert ov.history_rates(restated, "us") == {"2026-11-12": 1.0}
    assert ov.reference_problem(restated, [2], None) == "dividend_basis_unverified"
    assert ov.reference_problem(restated, [2], qfq) == "adjusted_series_suspected"      # 取得到对照:整条不写新值
    assert ov.basis_check(restated, None, qfq) == (3, "adjusted_series_suspected")
    # 有采样旁证证实没复权过的,照常
    assert ov.history_rates(raw, "us", {"2026-11-09": 100.0}) == {"2026-11-10": 1.0, "2026-11-11": 0.0, "2026-11-12": 1.0}


def test_a_dividend_proven_adjusted_wins_over_an_earlier_one_that_cannot_be_checked():
    tiny = {"FHcontent": "每股分配0.004美元", "hgcgContent": ""}          # 小到核不了
    big = {"FHcontent": "每股分配1美元", "hgcgContent": ""}
    rows = [("2026-11-09", 100.0, None), ("2026-11-10", 100.0, tiny), ("2026-11-11", 100.0, None), ("2026-11-12", 100.0, big)]
    same = dict.fromkeys(("2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"), 100.0)   # 对照与日线一样
    assert ov.reference_problem(rows, [1], same) == "dividend_basis_unverified"
    assert ov.reference_problem(rows, [3], same) == "adjusted_series_suspected"
    assert ov.reference_problem(rows, [1, 3], same) == "adjusted_series_suspected"      # 不让前面的「没法核」盖住
    assert ov.basis_check(rows, None, same) == (3, "adjusted_series_suspected")
    proper = {"2026-11-09": 99.0, "2026-11-10": 99.0, "2026-11-11": 99.0, "2026-11-12": 100.0}
    assert ov.reference_problem(rows, [1, 3], proper) == "dividend_basis_unverified"
    assert ov.basis_check(rows, None, proper) == (1, "dividend_basis_unverified")       # 只有小的那次没着落:到它为止


def test_splits_in_a_dropped_last_bar_still_count_when_rescaling_the_reference():
    """最后一行的价格没核上而不用:它那天的并股不影响之前那次分红的核对(反推值只用分红前后两行);
    但它那天如果有认不得的除权信息或没有着落的分红,之前的日子都要等。"""
    rows = [("2026-11-09", 10.0, None), ("2026-11-10", 9.9, {"FHcontent": "每股分配0.1美元", "hgcgContent": ""}),
            ("2026-11-11", 99.0, {"FHcontent": "", "hgcgContent": "每10股合并成1股"})]
    qfq = {"2026-11-09": 99.0, "2026-11-10": 99.0, "2026-11-11": 99.0}
    assert ov.reference_problem(rows, [1], qfq) == ""
    live = {"price": 98.0, "prev_close": 9.9, "date": "20261111", "time": "1200"}        # 盘中:最后一行与现价不同步
    usable, problem = ov.history_rows({"rows": rows, "qt": live})
    assert problem == "" and usable == rows[:2]
    assert ov.reference_problem(usable, [1], qfq) == ""
    assert ov.basis_check(usable, None, qfq, rows[2:]) == (0, "")
    assert ov.history_rates(usable, "us", None, qfq, rows[2:]) == {"2026-11-10": 0.0}
    unknown_tail = [("2026-11-11", 99.0, {"FHcontent": "", "hgcgContent": "看不懂"})]
    assert ov.basis_check(usable, None, qfq, unknown_tail) == (1, "dividend_basis_unverified")
    assert ov.history_rates(usable, "us", None, qfq, unknown_tail) == {}

# ── 第八轮独立复审的回归 ──────────────────────────────────────────────
def test_an_unreadable_event_holds_back_every_day_before_it():
    """认不得的除权信息里可能有分红:只把它那一天拿掉不够,它之前的日子也不能写(前复权会改写之前的每一行)。"""
    first = {"FHcontent": "每股分配1美元", "hgcgContent": ""}
    for unreadable in ({"FHcontent": "", "hgcgContent": "看不懂"}, "不是字典", {"FHcontent": "每股分配10美元", "hgcgContent": "看不懂"}):
        restated = [("2026-11-09", 90.0, None), ("2026-11-10", 90.0, first), ("2026-11-11", 91.0, None),
                    ("2026-11-12", 91.0, unreadable), ("2026-11-13", 91.91, None)]
        qfq = {"2026-11-09": 90.0, "2026-11-10": 90.0, "2026-11-11": 91.0, "2026-11-12": 91.0, "2026-11-13": 91.91}
        assert ov.basis_check(restated, None, None) == (3, "dividend_basis_unverified")
        # 对照取不到:认不得的那一天拿掉,它之前的日子都不出数,只算它之后的
        assert ov.history_rates(restated, "us", {"2026-11-09": 101.0}) == {"2026-11-12": None, "2026-11-13": 1.0}
        # 对照取得到也一样:之后有认不得的除权信息,对照价折不回当时的股数口径,第一次分红核不了
        assert ov.basis_check(restated, None, qfq) == (3, "dividend_basis_unverified")
        assert ov.history_rates(restated, "us", {"2026-11-09": 101.0}, qfq) == {"2026-11-12": None, "2026-11-13": 1.0}


def test_a_dividend_in_the_dropped_last_bar_holds_back_the_whole_series():
    """没用的最后一行里有分红(它的价格不可信,对照核不了):没有够分量的采样旁证时,这一晚这条日线一天都不写。"""
    tiny = {"FHcontent": "每股分配0.01美元", "hgcgContent": ""}
    rows = [("2026-11-09", 196.0, None), ("2026-11-10", 199.99, None)]            # 11-10 实际是 200,已被前复权成 199.99
    trailing = [("2026-11-11", 198.0, tiny)]
    recorded = {"2026-11-10": 200.0}                                               # 在容差以内,看不出来
    assert ov.unconfirmed_dividend_rows(rows + trailing, recorded) == [2]
    assert ov.basis_check(rows, recorded, None, trailing) == (1, "dividend_basis_unverified")
    assert ov.history_rates(rows, "us", recorded, None, trailing) == {}
    # 分红够大、之前又有一行与记下的收盘一致:有着落,照常
    big = [("2026-11-11", 198.0, {"FHcontent": "每股分配1美元", "hgcgContent": ""})]
    honest = [("2026-11-09", 196.0, None), ("2026-11-10", 200.0, None)]
    assert ov.basis_check(honest, recorded, None, big) == (0, "")
    assert ov.history_rates(honest, "us", recorded, None, big) == {"2026-11-10": 2.0408}


def test_a_later_dividend_cannot_hide_that_an_earlier_one_was_already_adjusted():
    """主序列只为第一次分红复权过:之前那一行与对照之间仍差着第二次分红,但那不是第一次分红的证据。"""
    one = {"FHcontent": "每股分配1美元", "hgcgContent": ""}
    raw = [("2026-11-09", 100.0, None), ("2026-11-10", 99.0, one), ("2026-11-11", 100.0, None), ("2026-11-12", 99.0, one)]
    partly = [("2026-11-09", 99.0, None)] + raw[1:]
    qfq = {"2026-11-09": 98.0, "2026-11-10": 98.0, "2026-11-11": 99.0, "2026-11-12": 99.0}
    assert ov.reference_problem(raw, [1, 3], qfq) == ""
    assert ov.history_rates(raw, "us", None, qfq) == {"2026-11-10": 0.0, "2026-11-11": 1.0101, "2026-11-12": 0.0}
    assert ov.reference_problem(partly, [1], qfq) == "adjusted_series_suspected"
    assert ov.reference_problem(partly, [3], qfq) == ""
    assert ov.basis_check(partly, None, qfq) == (3, "adjusted_series_suspected")
    # 最后一行进了 trailing(价格没核上)也一样拦得住
    assert ov.basis_check(partly[:3], None, qfq, partly[3:]) == (2, "adjusted_series_suspected")


def test_the_reference_check_does_not_depend_on_how_the_vendor_applies_later_dividends():
    """之后各次分红的调整,供应商按比例做还是按减法做,两种都算一遍:结论一致才下结论,不一致就是没法核。"""
    small = {"FHcontent": "每股分配0.2美元", "hgcgContent": ""}
    large = {"FHcontent": "每股分配10美元", "hgcgContent": ""}
    # 不复权:100 →(分红 0.2,当天大涨)103 → … →(之后又分红 10)。对照按减法做:分红之前 89.8,当天 93
    raw = [("2026-11-09", 100.0, None), ("2026-11-10", 103.0, small), ("2026-11-11", 103.0, None), ("2026-11-12", 93.0, large)]
    subtractive = {"2026-11-09": 89.8, "2026-11-10": 93.0, "2026-11-11": 93.0, "2026-11-12": 93.0}
    assert ov.reference_problem(raw, [1], subtractive) == ""                   # 两种算法下反推值都明显是一次分红
    # 主序列已经为第一次分红复权过(99.8):按减法算反推值是 0,按比例算却有 0.34——结论不一,不放行
    restated = [("2026-11-09", 99.8, None)] + raw[1:]
    assert ov.reference_problem(restated, [1], subtractive) == "dividend_basis_unverified"
    assert ov.basis_check(restated, None, subtractive) == (1, "dividend_basis_unverified")
    assert ov.history_rates(restated, "us", None, subtractive) == {"2026-11-11": 0.0, "2026-11-12": 0.0}
    # 对照按比例做(实测的做法):分红之前 (100 − 0.2) × (1 − 10/103),当天 103 × (1 − 10/103)
    # 之后的分红这么大、当天又大涨,两种算法差出来的比这次分红还多:不复权的也核不了(保守不写);已复权的两种算法下都是零
    proportional = {"2026-11-09": 90.11, "2026-11-10": 93.0, "2026-11-11": 93.0, "2026-11-12": 93.0}
    assert ov.reference_problem(raw, [1], proportional) == "dividend_basis_unverified"
    assert ov.reference_problem(restated, [1], proportional) == "adjusted_series_suspected"
    # 寻常的情形(之后的分红 1、当天涨 1%):两种算法几乎一样,不复权的核得上,已复权的核得出
    mild_raw = [("2026-11-09", 100.0, None), ("2026-11-10", 100.8, small), ("2026-11-11", 99.8, {"FHcontent": "每股分配1美元", "hgcgContent": ""})]
    mild_ref = {"2026-11-09": 98.81, "2026-11-10": 99.8, "2026-11-11": 99.8}
    assert ov.reference_problem(mild_raw, [1], mild_ref) == ""
    assert ov.reference_problem([("2026-11-09", 99.8, None)] + mild_raw[1:], [1], mild_ref) == "adjusted_series_suspected"
    # 之后没有别的分红时两种算法是一回事:已复权的明确核得出来
    alone = {"2026-11-09": 99.8, "2026-11-10": 103.0}
    assert ov.reference_problem(raw[:2], [1], alone) == ""
    assert ov.reference_problem(restated[:2], [1], alone) == "adjusted_series_suspected"


# ── 第九轮独立复审的回归 ──────────────────────────────────────────────
def test_evidence_must_rule_out_a_proportional_adjustment_too():
    """按比例复权时,更早一行被调低的幅度是「每股现金 ÷ 分红前一场收盘」这个比例,与每股现金的绝对数无关:
    旁证那一行与记下的收盘「一致」,只有在这个比例明显超出容差时才说明问题。"""
    cash = {"FHcontent": "每股分配0.0558美元", "hgcgContent": ""}
    recorded = {"2026-11-09": 500.0}
    rows = [("2026-11-09", 499.9501786, None), ("2026-11-10", 560.0, None), ("2026-11-11", 559.9442, cash)]   # 11-09 已按比例复权
    assert abs(rows[0][1] / 500.0 - 1) <= ov.CLOSE_MATCH_TOL                 # 与记下的收盘「一致」
    assert ov.unconfirmed_dividend_rows(rows, recorded) == [2]              # 但这证明不了没复权过:要取对照
    assert ov.needs_reference(rows, recorded, "2026-11-11")
    symbol = ov.kline_symbol("usXLK")
    parsed = ov.parse_kline(_kline(symbol, rows, qt=(559.9442, 560.0, "2026-11-11 16:00:01")), symbol)
    assert ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded)["problem"] == "dividend_basis_unverified"
    assert ov.history_rates(rows, "us", recorded) == {}
    # 分红够大(占价格的比例明显超过容差):同样的旁证就够了,不用取对照
    big = {"FHcontent": "每股分配0.56美元", "hgcgContent": ""}
    honest = [("2026-11-09", 500.0, None), ("2026-11-10", 560.0, None), ("2026-11-11", 559.44, big)]
    assert ov.unconfirmed_dividend_rows(honest, recorded) == [] and not ov.needs_reference(honest, recorded)
    assert ov.history_rates(honest, "us", recorded) == {"2026-11-10": 12.0, "2026-11-11": 0.0}


def test_reference_rounding_is_bounded_per_quote_not_by_one_lump_allowance():
    """对照价是两位小数的报价:两个价各按上下半分钱取最不利的一端。小额分红叠上当天大跌时,一个笼统的余量会放行已复权的主序列。"""
    tiny = {"FHcontent": "每股分配0.006美元", "hgcgContent": ""}
    later = {"FHcontent": "每股分配3美元", "hgcgContent": ""}
    tail = [("2026-11-10", 70.026, tiny), ("2026-11-11", 70.0, later)]
    rounded = {"2026-11-09": 97.00, "2026-11-10": 67.93, "2026-11-11": 70.0}       # 真值 97.00485、67.92522 按分报价
    restated = [("2026-11-09", 100.005, None)] + tail                             # 11-09 原为 100.011,已为这次分红复权
    assert ov.reference_problem(restated, [1], rounded) == "dividend_basis_unverified"
    assert ov.basis_check(restated, None, rounded) == (1, "dividend_basis_unverified")
    assert "2026-11-10" not in ov.history_rates(restated, "us", None, rounded)
    # 这么小的分红(0.006)在按分报的价上本来就分不清:不复权的同一段也核不了,同样不写
    assert ov.reference_problem([("2026-11-09", 100.011, None)] + tail, [1], rounded) == "dividend_basis_unverified"
    # 寻常的情形(分红 0.3、当天涨半个点、之后再分 0.5):两头都分得清——不复权的核得上,已复权的核得出
    half = {"FHcontent": "每股分配0.5美元", "hgcgContent": ""}
    usual = [("2026-11-10", 100.5, {"FHcontent": "每股分配0.3美元", "hgcgContent": ""}), ("2026-11-11", 100.0, half)]
    refs = {"2026-11-09": 99.2, "2026-11-10": 100.0, "2026-11-11": 100.0}          # (100 − 0.3) 与 100.5 各打 1 − 0.5/100.5 的折扣
    assert ov.reference_problem([("2026-11-09", 100.0, None)] + usual, [1], refs) == ""
    assert ov.reference_problem([("2026-11-09", 99.7, None)] + usual, [1], refs) == "adjusted_series_suspected"
    # 对照价小到半分钱的舍入就能让它变成零:没法核
    penny = [("2026-11-09", 0.012, None), ("2026-11-10", 0.006, tiny)]
    assert ov.reference_problem(penny, [1], {"2026-11-09": 0.005, "2026-11-10": 0.005}) == "dividend_basis_unverified"


# ── 第十轮独立复审的回归 ──────────────────────────────────────────────
def test_the_main_bars_are_quotes_too_when_judging_evidence():
    """日线价也是按分报的:上一行如果已经被复权、再按分报出来,原价最多比它高出这次分红再加半分钱。"""
    cash = {"FHcontent": "每股分配0.055001美元", "hgcgContent": ""}
    recorded = {"2026-11-09": 500.0}
    # 原价 500 → 500.01,分红 0.055001;整条已按比例复权并按分报价:两行都成了 499.95
    restated = [("2026-11-09", 499.95, None), ("2026-11-10", 499.95, None), ("2026-11-11", 499.95, cash)]
    assert abs(restated[0][1] / 500.0 - 1) <= ov.CLOSE_MATCH_TOL
    assert ov.unconfirmed_dividend_rows(restated, recorded) == [2]          # 这点分红证明不了没复权过
    symbol = ov.kline_symbol("usXLK")
    parsed = ov.parse_kline(_kline(symbol, restated, qt=(499.95, 499.95, "2026-11-11 16:00:01")), symbol)
    fact = ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded)
    assert fact["problem"] == "dividend_basis_unverified" and "basis" not in fact
    assert ov.history_rates(restated, "us", recorded) == {}


def test_the_main_bars_are_quotes_too_when_checking_against_the_reference():
    """原价 100、分红 0.014,主序列已复权成 99.986 并按分报成 99.99:把日线价也按上下半分钱算,就不会被放行。"""
    tiny = {"FHcontent": "每股分配0.014美元", "hgcgContent": ""}
    later = {"FHcontent": "每股分配0.1349美元", "hgcgContent": ""}
    restated = [("2026-11-09", 99.99, None), ("2026-11-10", 89.19, tiny), ("2026-11-11", 89.06, later)]
    refs = {"2026-11-09": 99.83, "2026-11-10": 89.06, "2026-11-11": 89.06}
    assert ov.reference_problem(restated, [1], refs) == "dividend_basis_unverified"
    assert ov.basis_check(restated, None, refs) == (1, "dividend_basis_unverified")
    assert ov.history_rates(restated, "us", None, refs) == {"2026-11-11": 0.0055}       # 只写分红之后的


# ── 第十一轮独立复审的回归 ────────────────────────────────────────────
def test_the_recorded_close_is_a_quote_too():
    """当时记下的收盘也是按分报的价:它往下舍、复权后的那一行往上舍,两头一凑就可能「一致」。"""
    cash = {"FHcontent": "每股分配0.0598美元", "hgcgContent": ""}
    recorded = {"2026-11-09": 500.0}
    # 分红前一场原价 500.01;整条已按比例复权:较早一行 499.9451006、上一行 499.9502,都报成 499.95
    restated = [("2026-11-09", 499.95, None), ("2026-11-10", 499.95, None), ("2026-11-11", 499.95, cash)]
    assert abs(restated[0][1] / 500.0 - 1) <= ov.CLOSE_MATCH_TOL
    assert ov.unconfirmed_dividend_rows(restated, recorded) == [2]
    symbol = ov.kline_symbol("usXLK")
    parsed = ov.parse_kline(_kline(symbol, restated, qt=(499.95, 499.95, "2026-11-11 16:00:01")), symbol)
    fact = ov.session_fact("usXLK", parsed, "2026-11-11", "1600", recorded)
    assert fact["problem"] == "dividend_basis_unverified" and "basis" not in fact
    assert ov.history_rates(restated, "us", recorded) == {}
    # 中间隔着一拆二的同类情形(拆之前记下 1000.00,每股 0.053:比例 0.0106%,不大于 0.01% + 一分钱 ÷ 1000 = 0.011%)
    smaller = {"FHcontent": "每股分配0.053美元", "hgcgContent": ""}
    split_between = [("2026-11-06", 999.9, None), ("2026-11-09", 499.95, SPLIT_2), ("2026-11-10", 499.95, None),
                     ("2026-11-11", 499.95, smaller)]
    assert abs(split_between[0][1] / 1000.0 - 1) <= ov.CLOSE_MATCH_TOL
    assert ov.unconfirmed_dividend_rows(split_between, {"2026-11-06": 1000.0}) == [3]
    # 分红占价格的比例明显超出「容差 + 一分钱 ÷ 价格」(这里 0.028% 对 0.0205%):同样的旁证就够了
    xbi = {"FHcontent": "每股分配0.027美元", "hgcgContent": ""}
    assert ov.unconfirmed_dividend_rows([("2026-11-10", 95.6, None), ("2026-11-11", 95.6, xbi)], {"2026-11-10": 95.6}) == []
