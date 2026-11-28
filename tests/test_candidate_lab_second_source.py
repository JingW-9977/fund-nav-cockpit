"""因子历史的第二来源交叉核对(v1.15.2):比涨跌幅、容差按报价精度、对不上的日子不进训练、对上了恢复;缺省关闭。"""
import json

import pytest

from core.candidate_lab import second_source as ss
from core.candidate_lab.store import LabStore, StoreError
from tests.test_candidate_lab_script import _args, cl, lab  # noqa: F401  (复用每晚任务的测试现场)

DAYS = ["2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17"]


def _prev(day):
    return dict(zip(DAYS[1:], DAYS)).get(day, "")


def _closes(rates, start=100.0, days=DAYS):
    """按给定的每日涨跌幅(百分点)从 ``start`` 复利出收盘价;第一天只当基期。"""
    out, price = {days[0]: start}, start
    for day in days[1:]:
        price *= 1.0 + rates[day] / 100.0
        out[day] = price
    return out


RATES = {"2026-11-11": 0.40, "2026-11-12": -0.78, "2026-11-13": 1.25, "2026-11-16": 0.0, "2026-11-17": -0.31}


class TestPureFunctions:
    def test_only_domestic_codes_are_covered(self):
        assert ss.symbol("sh000300") == "sh000300" and ss.symbol("sz159915") and ss.symbol("bj899050")
        for code in ("usSPY", "hkHSI", "sh00030", "SH000300", "", None, 510300):
            assert ss.symbol(code) is None
        assert ss.uncovered(["sh000300", "usSPY", "hkHSI", "usSPY"]) == ["hkHSI", "usSPY"]
        assert ss.params("sh000300") == {"symbol": "sh000300", "scale": "240", "ma": "no", "datalen": "30"}

    def test_parse_bars_is_all_or_nothing(self):
        good = [{"day": "2026-11-11", "close": "4075.709"}, {"day": "2026-11-12", "close": "4043.925"}]
        assert ss.parse_bars(good) == {"2026-11-11": 4075.709, "2026-11-12": 4043.925}
        for bad in (None, {}, [], "x", [*good, "junk"], [*good, {"day": "2026-11-12", "close": "1"}],
                    [*good, {"day": "20261113", "close": "1"}], [*good, {"day": "2026-11-13", "close": "0"}],
                    [*good, {"day": "2026-11-13", "close": "nan"}], [*good, {"day": "2026-11-13"}]):
            assert ss.parse_bars(bad) == {}

    def test_tolerance_scales_with_the_price_tick(self):
        assert ss.tolerance_pp(4000.0, 4000.0) == pytest.approx(0.02 + 100 * 0.002 / 4000)
        assert ss.tolerance_pp(0.65, 0.65) > 0.3, "低价 ETF 上一厘钱的舍入就是零点几个百分点"

    def test_matching_series_have_no_mismatch(self):
        result = ss.compare(RATES, _closes(RATES), _prev)
        assert result == {"checked": DAYS[1:], "mismatched": {}}

    def test_a_wrong_day_is_reported_with_both_numbers(self):
        closes = _closes({**RATES, "2026-11-13": -48.7})                 # 主来源没有的异常跳变
        result = ss.compare(RATES, closes, _prev)
        assert list(result["mismatched"]) == ["2026-11-13"]
        assert result["mismatched"]["2026-11-13"] == {"primary": 1.25, "secondary": -48.7}
        assert result["checked"] == DAYS[1:]

    def test_rounding_inside_the_tolerance_is_not_a_mismatch(self):
        closes = {day: round(price, 3) for day, price in _closes(RATES, start=0.652).items()}
        assert ss.compare(RATES, closes, _prev)["mismatched"] == {}
        index = {day: round(price, 3) for day, price in _closes(RATES, start=4059.111).items()}
        assert ss.compare({**RATES, "2026-11-12": -0.72}, index, _prev)["mismatched"].keys() == {"2026-11-12"}

    def test_days_that_cannot_be_compared_are_skipped(self):
        closes = _closes(RATES)
        closes.pop("2026-11-13")                                           # 第二来源缺一根:后一天变成两天的累计
        result = ss.compare({**RATES, "2026-11-12": None, "2026-11-17": True}, closes, _prev)
        assert result["checked"] == ["2026-11-11"] and result["mismatched"] == {}
        assert ss.compare(None, closes, _prev)["checked"] == []

    def test_record_adds_new_mismatches_and_clears_resolved_ones(self):
        state = ss.empty_state()
        ss.record(state, "sh510300", {"checked": DAYS[1:], "mismatched": {"2026-11-13": {"primary": 1, "secondary": 2}}},
                  "2026-11-17")
        assert state["checked"] == {"sh510300": "2026-11-17"} and list(state["excluded"]["sh510300"]) == ["2026-11-13"]
        state["excluded"]["sh510300"]["2026-10-01"] = {"primary": 0, "secondary": 1}     # 更早、这次没核到的:留着
        ss.record(state, "sh510300", {"checked": DAYS[1:], "mismatched": {}}, "2026-11-18")
        assert state["excluded"] == {"sh510300": {"2026-10-01": {"primary": 0, "secondary": 1}}}
        ss.record(state, "sh000300", {"checked": DAYS[1:], "mismatched": {}}, "2026-11-18")
        assert "sh000300" not in state["excluded"] and ss.valid_state(state)

    def test_due_codes_start_with_the_longest_unchecked(self):
        state = ss.empty_state()
        state["checked"] = {"sh000300": "2026-11-16", "sz159915": "2026-11-10"}
        codes = ["usSPY", "sh000300", "sz159915", "sh000905", "bj899050"]
        assert ss.due_codes(codes, state, 3) == ["bj899050", "sh000905", "sz159915"]
        assert ss.due_codes(codes, state, 0) == [] and len(ss.due_codes(codes, state)) == 4

    def test_masked_history_blanks_only_the_excluded_days(self):
        history = {"sh510300": dict(RATES), "sh000300": dict(RATES)}
        state = {**ss.empty_state(), "excluded": {"sh510300": {"2026-11-13": {}}, "sz159915": {"2026-11-13": {}}}}
        masked = ss.masked(history, state)
        assert masked["sh510300"]["2026-11-13"] is None and masked["sh510300"]["2026-11-12"] == -0.78
        assert masked["sh000300"] is history["sh000300"] and history["sh510300"]["2026-11-13"] == 1.25
        assert ss.masked(history, ss.empty_state()) is history

    def test_state_validation(self):
        assert ss.valid_state(ss.empty_state())
        assert ss.valid_state({**ss.empty_state(), "closes": {"hkHSI": {"2026-11-12": 24008.55}}})
        for bad_closes in ([], {"hkHSI": []}, {"hkHSI": {"2026-11-12": 0}}, {"hkHSI": {"20261112": 1.0}},
                           {"hkHSI": {"2026-11-12": True}}):
            assert not ss.valid_state({**ss.empty_state(), "closes": bad_closes})
        for bad in (None, {}, {**ss.empty_state(), "schema": 2}, {**ss.empty_state(), "checked": []},
                    {**ss.empty_state(), "excluded": {"sh510300": ["2026-11-13"]}}):
            assert not ss.valid_state(bad)


# ───────────────────────── 每晚任务里的接入 ─────────────────────────

def _matching_second_source(data_dir, wrong=None):
    """按本机因子历史复利出第二来源的日线;``wrong = (代码, 日期)`` 那一天给一个对不上的价。"""
    calls = []

    def fetch(session, code):
        calls.append(code)
        rows = LabStore(data_dir).load_factor_history().get(code) or {}
        days = sorted(day for day, rate in rows.items() if rate is not None)[-ss.BAR_COUNT:]
        closes, price = {}, 100.0
        for index, day in enumerate(days):
            if index:
                price *= 1.0 + rows[day] / 100.0
            closes[day] = price * (0.5 if wrong == (code, day) else 1.0)
        return closes

    return fetch, calls


def _nightly(lab, capsys):  # noqa: F811
    capsys.readouterr()
    code = cl.cmd_nightly(_args(lab.data_dir, execute=True), clock=lab.clock)
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _backfilled(lab, capsys):  # noqa: F811
    assert cl.cmd_backfill(_args(lab.data_dir, execute=True), clock=lab.clock) == 0
    capsys.readouterr()
    return LabStore(lab.data_dir)


def test_switch_off_never_touches_the_second_source(lab, capsys, monkeypatch):  # noqa: F811
    store = _backfilled(lab, capsys)
    fetch, calls = _matching_second_source(lab.data_dir)
    monkeypatch.setattr(cl, "fetch_second_source", fetch)
    code, summary = _nightly(lab, capsys)
    assert code == 0 and "second_source" not in summary and calls == []
    assert not store.second_source_path.exists()


def test_matching_second_source_excludes_nothing(lab, capsys, monkeypatch):  # noqa: F811
    store = _backfilled(lab, capsys)
    fetch, calls = _matching_second_source(lab.data_dir)
    monkeypatch.setattr(cl, "fetch_second_source", fetch)
    monkeypatch.setenv(cl.SECOND_SOURCE_ENV, cl.SECOND_SOURCE_CHECK)
    code, summary = _nightly(lab, capsys)
    report = summary["second_source"]
    assert code == 0 and report["mismatched"] == {} and report["excluded_days"] == 0
    assert report["requests"] == len(calls) == report["checked_codes"] <= ss.CHECK_BUDGET
    assert report["checked_days"] > 0 and report["unavailable"] == []
    state = store.load_second_source()
    assert set(state["checked"]) == set(calls) and state["excluded"] == {}


def test_a_mismatching_day_is_excluded_from_training_but_kept_on_disk(lab, capsys, monkeypatch):  # noqa: F811
    store = _backfilled(lab, capsys)
    history = store.load_factor_history()
    code = sorted(c for c in history if ss.symbol(c))[0]
    day = sorted(history[code])[-3]
    fetch, _calls = _matching_second_source(lab.data_dir, wrong=(code, day))
    monkeypatch.setattr(cl, "fetch_second_source", fetch)
    monkeypatch.setenv(cl.SECOND_SOURCE_ENV, cl.SECOND_SOURCE_CHECK)
    seen = {}
    from core.candidate_lab import nightly as nightly_module
    original = nightly_module.train

    def spy(profiles, nav_history, factor_history, previous):
        seen["value"] = (factor_history.get(code) or {}).get(day, "absent")
        return original(profiles, nav_history, factor_history, previous)

    monkeypatch.setattr(nightly_module, "train", spy)
    rc, summary = _nightly(lab, capsys)
    assert rc == 0
    # 对不上的那一天,以及紧跟着的一天(它的涨跌幅是相对那根坏日线算的)
    assert day in summary["second_source"]["mismatched"][code]
    assert summary["second_source"]["excluded_days"] == len(summary["second_source"]["mismatched"][code])
    assert seen["value"] is None, "训练看到的这一天是空的"
    assert store.load_factor_history()[code][day] == history[code][day], "落盘的历史不改"
    assert day in store.load_second_source()["excluded"][code]

    # 之后第二来源对上了:恢复使用
    fetch, _calls = _matching_second_source(lab.data_dir)
    monkeypatch.setattr(cl, "fetch_second_source", fetch)
    state = store.load_second_source()
    state["checked"] = {}
    store.save_second_source(state, lab.clock())
    rc, summary = _nightly(lab, capsys)
    assert rc == 0 and store.load_second_source()["excluded"] == {} and seen["value"] == history[code][day]


def test_unavailable_second_source_changes_nothing(lab, capsys, monkeypatch):  # noqa: F811
    store = _backfilled(lab, capsys)

    def broken(session, code):
        raise cl.InputError("HTTP 500")

    monkeypatch.setattr(cl, "fetch_second_source", broken)
    monkeypatch.setenv(cl.SECOND_SOURCE_ENV, cl.SECOND_SOURCE_CHECK)
    code, summary = _nightly(lab, capsys)
    report = summary["second_source"]
    assert code == 0 and report["checked_codes"] == 0 and len(report["unavailable"]) == report["requests"] > 0
    assert store.load_second_source()["checked"] == {}, "没核成的下次还排在前面"


def test_no_network_keeps_using_the_recorded_exclusions(lab, capsys, monkeypatch):  # noqa: F811
    store = _backfilled(lab, capsys)
    code = sorted(c for c in store.load_factor_history() if ss.symbol(c))[0]
    state = ss.empty_state()
    state["excluded"] = {code: {"2026-11-12": {"primary": 1.0, "secondary": 9.0}}}
    store.save_second_source(state, lab.clock())
    monkeypatch.setattr(cl, "fetch_second_source", lambda session, code: pytest.fail("不该联网"))
    monkeypatch.setenv(cl.SECOND_SOURCE_ENV, cl.SECOND_SOURCE_CHECK)
    capsys.readouterr()
    rc = cl.cmd_nightly(_args(lab.data_dir, execute=True, no_network=True), clock=lab.clock)
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0 and summary["second_source"] == {"skipped": True, "excluded_days": 1}
    assert store.load_second_source()["excluded"] == state["excluded"]


def test_unreadable_state_stops_the_job(lab, capsys, monkeypatch):  # noqa: F811
    store = _backfilled(lab, capsys)
    store.second_source_path.write_text("{broken", encoding="utf-8")
    monkeypatch.setenv(cl.SECOND_SOURCE_ENV, cl.SECOND_SOURCE_CHECK)
    with pytest.raises(StoreError):
        cl.cmd_nightly(_args(lab.data_dir, execute=True), clock=lab.clock)
    store.second_source_path.write_text(json.dumps({"schema": 9}), encoding="utf-8")
    with pytest.raises(StoreError):
        store.load_second_source()


# ── 外盘因子:美股日线、港股实时行情(v1.15.2 补做) ─────────────────────────────

US_JSONP = ("/*<script>location.href='//sina.com';</script>*/ var _x=("
            '[{"d":"2026-11-09","o":"1","h":"1","l":"1","c":"752.69","v":"1","a":"0"},'
            '{"d":"2026-11-10","o":"1","h":"1","l":"1","c":"749.92","v":"1","a":"0"},'
            '{"d":"2026-11-11","o":"1","h":"1","l":"1","c":"759.81","v":"1","a":"0"}]);')
HK_LINES = ('var hq_str_rt_hkHSI="HSI,恒生指数,24121.400,24315.920,24132.200,23942.740,24008.551,-307.370,-1.260,'
            '0.000,0.000,202652361.355,12282356421,0.000,0.000,28056.100,22518.000,2026/11/12,16:08:30,,,,,,";\n'
            'var hq_str_rt_hkHSTECH="HSTECH,恒生科技指数,3995.000,4027.060,3998.360,3918.420,3931.930,-95.130,-2.360,'
            '0.000,0.000,65490790.435,1648368371,0.000,0.000,6025.530,3706.300,2026/11/12,16:08:30,,,,,,";\n'
            'var hq_str_rt_hkHSF="";\n')


def test_us_symbols_and_bars():
    assert ss.us_symbol("usINX") == ".inx" and ss.us_symbol("usIXIC") == ".ixic"
    assert ss.us_symbol("usXLK") == "xlk" and ss.us_symbol("usSPY") == "spy"
    for bad in ("hkHSI", "sh000300", "us", "usxlk", None, 5):
        assert ss.us_symbol(bad) is None
    assert ss.us_params(".inx") == {"symbol": ".inx", "___qn": "3"}
    assert ss.parse_us_bars(US_JSONP) == {"2026-11-09": 752.69, "2026-11-10": 749.92, "2026-11-11": 759.81}
    for broken in ("", None, "var _x=({\"__ERROR\":3});", US_JSONP.replace('"c":"749.92"', '"c":"0"'),
                   US_JSONP.replace("2026-11-10", "2026-11-09"), US_JSONP.replace("2026-11-10", "20261110"),
                   "var _x=([1,2]);", "var _x=([{broken]);"):
        assert ss.parse_us_bars(broken) == {}


def test_hk_quotes_give_the_latest_two_closes_only():
    assert ss.hk_symbols(["hkHSTECH", "hkHSI", "usINX", "hkHSI"]) == "rt_hkHSI,rt_hkHSTECH"
    quotes = ss.parse_hk_quotes(HK_LINES)
    assert quotes == {"hkHSI": {"day": "2026-11-12", "close": 24008.551, "prev_close": 24315.92},
                      "hkHSTECH": {"day": "2026-11-12", "close": 3931.93, "prev_close": 4027.06}}
    assert ss.parse_hk_quotes("") == {} and ss.parse_hk_quotes(None) == {}
    bad = HK_LINES.replace("24008.551", "0").replace("2026/11/12,16:08:30,,,,,,\";\nvar hq_str_rt_hkHSTECH", "bad\";\nvar x")
    assert "hkHSI" not in ss.parse_hk_quotes(bad)


def test_hk_daily_bars_from_the_second_provider():
    """v1.16.0:港股指数的历史日线(东方财富)。问的是哪只指数,返回的就得是哪只;任何一行不对整份不要。"""
    assert ss.hk_bars_params("hkHSI")["secid"] == "100.HSI" and ss.hk_bars_params("hkHSTECH")["secid"] == "124.HSTECH"
    assert ss.hk_bars_params("hkHSCEI")["secid"] == "100.HSCEI" and ss.hk_bars_params("hkHSF")["secid"] == "124.HSF"
    query = ss.hk_bars_params("hkHSI")
    assert query["klt"] == "101" and query["fqt"] == "0" and query["fields2"] == "f51,f53"
    assert int(query["lmt"]) >= ss.BAR_COUNT
    for unknown in ("hkHSNEW", "usINX", "sh000300", None, 5):
        assert ss.hk_bars_params(unknown) is None

    def body(code="HSI", rows=("2026-11-13,23637.60", "2026-11-16,23753.84"), rc=0):
        return json.dumps({"rc": rc, "data": {"code": code, "market": 100, "klines": list(rows)}})

    good = {"2026-11-13": 23637.60, "2026-11-16": 23753.84}
    assert ss.parse_hk_bars(body(), "hkHSI") == good
    assert ss.parse_hk_bars(body().encode("utf-8"), "hkHSI") == good, "正文是字节也认"
    assert ss.parse_hk_bars(body(), "hkHSCEI") == {}, "返回的不是问的那只指数"
    assert ss.parse_hk_bars(body(), "hkHSNEW") == {} and ss.parse_hk_bars(body(), None) == {}
    for broken in ("", None, b"\xff", "[]", "{broken", json.dumps({"rc": 0, "data": None}), body(rc=100),
                   body(rows=()), body(rows=("2026-11-13,0",)), body(rows=("20261113,1.0",)),
                   body(rows=("2026-11-13,1.0", "2026-11-13,2.0")), body(rows=("2026-11-13",)),
                   body(rows=(["2026-11-13", 1.0],)), body(rows=("2026-11-13,abc",))):
        assert ss.parse_hk_bars(broken, "hkHSI") == {}


def test_raw_closes_are_compared_with_a_rounding_tolerance():
    local = {"2026-11-09": 752.69, "2026-11-10": 749.92, "2026-11-11": 759.81, "2026-11-12": 760.0}
    second = {"2026-11-09": 752.694, "2026-11-10": 749.95, "2026-11-11": 759.81, "2026-11-06": 1.0}
    result = ss.compare_closes(local, second)
    assert result["checked"] == ["2026-11-09", "2026-11-10", "2026-11-11"], "只比两边都有的场次"
    assert result["mismatched"] == {"2026-11-10": {"primary": 749.92, "secondary": 749.95}}
    index = ss.compare_closes({"d": 24008.55}, {"d": 24008.551})
    assert index["mismatched"] == {}, "指数多报一位小数:四舍五入的差在容差内"
    assert ss.compare_closes({"d": 100.0}, {"d": None}) == {"checked": [], "mismatched": {}}


def test_a_nav_day_needs_both_of_its_sessions_checked():
    sessions = {"checked": ["s1", "s2", "s3"], "mismatched": {"s2": {"primary": 1.0, "secondary": 2.0}}}
    legs = {"n2": ("s2", "s1"), "n3": ("s3", "s2"), "n4": ("s4", "s3"), "n1": ("s1", "s0")}
    result = ss.nav_day_result(sessions, legs)
    assert result["checked"] == ["n2", "n3"], "这一场或上一场没核到的净值日不算核过"
    assert result["mismatched"] == {"n2": {"session": "s2", "primary": 1.0, "secondary": 2.0},
                                    "n3": {"session": "s2", "primary": 1.0, "secondary": 2.0}}


def test_overseas_kinds_and_rotation():
    assert [ss.overseas_kind(code) for code in ("usINX", "usXLK", "hkHSI", "sh000300", None)] == [
        "us", "us", "hk", "", ""]
    state = ss.empty_state()
    state["checked"] = {"usINX": "2026-11-12", "usXLK": "2026-11-10"}
    codes = ["usINX", "usXLK", "usSPY", "hkHSI", "sh000300"]
    assert ss.due_overseas(codes, state) == ["usSPY", "usXLK", "usINX"], "港股指数每晚都核,不占预算"
    assert ss.due_overseas(codes, state, budget=1) == ["usSPY"]


def test_remembered_closes_build_up_a_history_and_keep_the_latest():
    """Review 第二轮 P1-4:港股指数的第二来源每晚只有最新两场,记进状态攒成一段;同一场以新取到的为准。"""
    state = ss.empty_state()
    assert ss.remember_closes(state, "hkHSI", {"2026-11-11": 205.0, "2026-11-10": 204.0}) == {
        "2026-11-10": 204.0, "2026-11-11": 205.0}
    merged = ss.remember_closes(state, "hkHSI", {"2026-11-12": 206.0, "2026-11-11": 205.5, "bad": 1.0,
                                                 "2026-11-13": 0})
    assert merged == {"2026-11-10": 204.0, "2026-11-11": 205.5, "2026-11-12": 206.0}
    assert ss.valid_state(state) and state["closes"]["hkHSI"] == merged
    days = {f"2026-10-{day:02d}": float(day) for day in range(1, 31)}
    assert list(ss.remember_closes(state, "hkHSI", days, keep=5)) == [
        "2026-10-29", "2026-10-30", "2026-11-10", "2026-11-11", "2026-11-12"]


def test_a_factor_with_nothing_comparable_is_not_marked_checked(monkeypatch):
    """Review 第二轮 P1-4 同类(境内那一段,三个实例共用):取到了却一天都没比上的,不记成核过,下次再核。"""
    from datetime import datetime
    monkeypatch.setattr(cl, "fetch_second_source", lambda session, code: _closes(RATES))
    monkeypatch.setattr(cl.time, "sleep", lambda seconds: None)
    state = ss.empty_state()
    summary = cl._cross_check(object(), state, {"sh510300": {}}, ["sh510300"], datetime(2026, 11, 17, 23, 50))
    assert summary["insufficient"] == ["sh510300"] and summary["checked_codes"] == 0
    assert state["checked"] == {}
    rates = {day: round(rate, 4) for day, rate in RATES.items()}
    summary = cl._cross_check(object(), state, {"sh510300": rates}, ["sh510300"], datetime(2026, 11, 17, 23, 50))
    assert summary["insufficient"] == [] and summary["checked_codes"] == 1 and state["checked"] == {
        "sh510300": "2026-11-17"}
