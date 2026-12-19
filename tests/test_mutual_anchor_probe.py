"""互认份额参照指数回测的纯计算部分。只用虚构净值与行情。"""
from datetime import date, timedelta

from decimal import Decimal

import pytest

from scripts import mutual_anchor_probe as probe

PRICES = {"2025-01-02": "1.0000", "2025-01-03": "1.0100", "2025-01-06": "1.0000", "2025-01-08": "1.0200"}
# 01-07 这一场没有对应净值日（香港放假），它和 01-08 的行情一起累进 01-08 的净值。
CLOSES = {"2025-01-02": 100.0, "2025-01-03": 101.0, "2025-01-06": 101.0, "2025-01-07": 102.01, "2025-01-08": 103.0301}


def test_official_return_adds_back_dividend_on_first_nav_day_after_ex_date():
    plain = probe.official_returns(PRICES, [])
    assert plain["2025-01-06"] == pytest.approx(-0.990099, abs=1e-5)
    paid = probe.official_returns(PRICES, [("2025-01-04", "0.0100")])
    assert paid["2025-01-06"] == pytest.approx(0.0, abs=1e-9)
    assert "2025-01-02" not in paid and paid["2025-01-03"] == pytest.approx(1.0)


def test_sessions_compound_into_first_nav_day_not_earlier_than_them():
    estimates = probe.session_estimates(sorted(PRICES), CLOSES)
    assert estimates["2025-01-03"] == (pytest.approx(1.0), 1)
    assert estimates["2025-01-06"] == (pytest.approx(0.0), 1)
    rate, sessions = estimates["2025-01-08"]
    assert sessions == 2 and rate == pytest.approx(2.01)          # 两场各涨 1%，按场次复利
    # 行情没有覆盖到的净值日不出估算，也不拿零顶替。
    problems = {}
    late = probe.session_estimates(sorted(PRICES), {"2025-01-06": 1.0, "2025-01-08": 1.0}, problems=problems)
    assert "2025-01-03" not in late and problems["2025-01-03"] == probe.NO_QUOTE


# ── 第 13 项：与页面估值同一算式，缺数不顶替 ─────────────────────────────────────

WEEK = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]      # 两地和美股都开市的平常日


def test_index_and_fx_changes_are_added_within_a_session_like_the_runtime():
    closes = {"2026-12-07": 100.0, "2026-12-08": 101.0, "2026-12-09": 102.01}
    fx = {"2026-12-07": 7.0, "2026-12-08": 7.07, "2026-12-09": 7.1407}
    estimates = probe.session_estimates(WEEK[:3], closes, fx, family="us")
    # 指数和汇率各涨 1%：一场之内直接相加是 2.00%，不是相乘的 2.01%。
    assert estimates["2026-12-08"] == (pytest.approx(2.0), 1)
    # 两场都算进同一个净值日：每场 2%，场与场之间复利。
    assert probe.session_estimates(["2026-12-07", "2026-12-09"], closes, fx, family="us")["2026-12-09"] == (
        pytest.approx(4.04), 2)
    # 不叠汇率（对冲份额）只有指数。
    assert probe.session_estimates(WEEK[:3], closes, family="us")["2026-12-08"][0] == pytest.approx(1.0)


def test_missing_quote_is_not_filled_with_the_previous_close():
    problems = {}
    closes = {"2026-12-07": 100.0, "2026-12-08": 101.0, "2026-12-10": 102.0}     # 12-09 开市却没有行情
    estimates = probe.session_estimates(WEEK, closes, family="us", problems=problems)
    assert set(estimates) == {"2026-12-08"}
    # 缺的那一场所在的净值日，和把两场涨跌并成一笔的下一个净值日，都不出估算。
    assert problems == {"2026-12-09": probe.MISSING_QUOTE, "2026-12-10": probe.MISSING_QUOTE}


def test_exchange_holiday_is_a_real_zero_session_day():
    problems = {}
    days = ["2026-11-25", "2026-11-26", "2026-11-27"]            # 11-26 美股感恩节休市，两地照常出净值
    estimates = probe.session_estimates(days, {"2026-11-25": 100.0, "2026-11-27": 101.0}, family="us",
                                        problems=problems)
    assert estimates["2026-11-26"] == (0.0, 0) and estimates["2026-11-27"] == (pytest.approx(1.0), 1)
    assert problems == {}


def test_uncovered_calendar_year_is_reported_as_unknown_not_as_holiday():
    problems = {}
    days = ["2030-01-02", "2030-01-03", "2030-01-04"]
    estimates = probe.session_estimates(days, {"2030-01-02": 100.0, "2030-01-04": 101.0}, family="us",
                                        problems=problems)
    assert estimates == {}
    assert problems == {"2030-01-03": probe.CALENDAR_UNKNOWN, "2030-01-04": probe.CALENDAR_UNKNOWN}


def test_missing_fx_drops_the_day_instead_of_reusing_an_old_rate():
    closes = {"2026-12-07": 100.0, "2026-12-08": 101.0, "2026-12-09": 102.0}
    problems = {}
    fx = {"2026-12-07": 7.0, "2026-12-09": 7.0}                    # 12-08 没有汇率
    estimates = probe.session_estimates(WEEK[:3], closes, fx, family="us", problems=problems)
    # 12-08 当天没有汇率；12-09 的汇率涨跌是相对 12-07 算的，跨了两天，同样不能用。
    assert estimates == {}
    assert problems == {"2026-12-08": probe.FX_MISSING, "2026-12-09": probe.FX_MISSING}
    # 周末不算缺：周五到周一是相邻两笔。
    assert probe.fx_changes({"2026-12-04": 7.0, "2026-12-07": 7.07}) == {"2026-12-07": pytest.approx(1.0)}


# ── 第 12 项：净值归属日的逐只证据 ──────────────────────────────────────────────

def test_nav_days_are_checked_against_the_runtime_dealing_calendar():
    # 2026-12-25 内地开市、香港放假：运行时认为这天没有净值。
    good = probe.nav_day_evidence(["2026-12-23", "2026-12-24", "2026-12-28"])
    assert good["consistent"] is True and good["checked"] == 4 and good["calendar_unknown"] == 0
    bad = probe.nav_day_evidence(["2026-12-23", "2026-12-25", "2026-12-28"])
    assert bad["consistent"] is False
    assert bad["nav_on_closed_day"] == ["2026-12-25"] and bad["open_day_without_nav"] == ["2026-12-24"]
    # 香港休市表没有覆盖的年份：不能说对得上，也不能说对不上。
    unknown = probe.nav_day_evidence(["2025-01-02", "2025-01-03", "2025-01-06"])
    assert unknown["consistent"] is None and unknown["checked"] == 0 and unknown["calendar_unknown"] == 3
    # 只看 since 之后。
    assert probe.nav_day_evidence(["2026-12-23", "2026-12-25", "2026-12-28"], since="2026-12-28")["consistent"]


def _weekdays(start, count):
    day, out = date.fromisoformat(start), []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _synthetic_month():
    """2026 年 8 月起 25 个工作日（三地都没有假日）：净值每天的涨跌等于同一天指数的涨跌。"""
    days = _weekdays("2026-08-03", 25)
    moves = [((index * 37) % 11 - 5) * 0.2 for index in range(len(days))]
    closes, prices, level, nav = {}, {}, 100.0, 1.0
    for day, move in zip(days, moves):
        level *= 1 + move / 100
        nav *= 1 + move / 100
        closes[day] = level
        prices[day] = f"{nav:.6f}"
    return days, closes, prices


def test_evaluate_compares_candidates_on_common_days_and_reports_attribution():
    days, closes, prices = _synthetic_month()
    gappy = {day: value for day, value in closes.items() if day != days[8]}       # 另一个候选缺一场行情
    report = probe.evaluate(prices, [], {"usNDX": closes, "usINX": gappy, "usDJI": {}}, {})
    assert report["nav_days"] == 24
    full, partial = report["candidates"]["usNDX:no_fx"], report["candidates"]["usINX:no_fx"]
    assert full["n"] == 24 and full["coverage"] == 1 and full["excluded"] == {}
    assert partial["n"] == 22 and partial["excluded"] == {probe.MISSING_QUOTE: 2}
    # 没有行情的候选不参与比较，单列原因；要叠的汇率没给的也写明，不悄悄消失。
    assert report["skipped"] == {
        "usDJI:no_fx": {probe.NO_QUOTE: 24},
        **{f"{anchor}:with_fx": {probe.FX_UNAVAILABLE: 24} for anchor in ("usNDX", "usINX", "usDJI")}}
    # 共同净值日 = 两个候选都有估算、且「沿用上一日」基准也有读数的日子（少掉第一天）。
    assert report["common_days"] == 21
    assert full["common"]["n"] == partial["common"]["n"] == 21
    assert report["baselines"]["zero"]["common"]["n"] == report["baselines"]["previous_official"]["common"]["n"] == 21
    assert report["baselines"]["zero"]["n"] == 24 and report["baselines"]["previous_official"]["n"] == 23
    # 净值跟的是当天那一场：按当天归属误差接近 0，按前一场归属明显更大。
    align = full["alignment"]
    assert align["n"] >= 20 and align["same_day_mae"] < 0.001 < align["previous_day_mae"]
    assert align["same_day_better"] is True
    assert report["nav_day_evidence"]["consistent"] is True


def test_attribution_reports_previous_session_when_nav_lags_one_day():
    days, closes, prices = _synthetic_month()
    # 把行情整体提前一天：某个净值日的涨跌等于前一场指数的涨跌，这只份额就不适用同日规则。
    lead = dict(zip(days[:-1], [closes[day] for day in days[1:]]))
    align = probe.evaluate(prices, [], {"usNDX": lead}, {})["candidates"]["usNDX:no_fx"]["alignment"]
    assert align["n"] >= 20 and align["previous_day_mae"] < 0.001 < align["same_day_mae"]
    assert align["same_day_better"] is False


def test_attribution_withholds_verdict_on_few_samples():
    report = probe.evaluate(PRICES, [], {"usNDX": CLOSES}, {})
    assert report["candidates"]["usNDX:no_fx"]["alignment"]["same_day_better"] is None


def test_evaluate_keeps_fx_variants_and_handles_empty_window():
    report = probe.evaluate(PRICES, [("2025-01-04", "0.0100")], {"sh000300": CLOSES, "usNDX": CLOSES},
                            {"USDCNH": {day: 7.0 for day in CLOSES}}, since="2025-01-03")
    assert report["nav_days"] == 3
    assert set(report["candidates"]) == {"sh000300:no_fx", "usNDX:no_fx", "usNDX:with_fx"}
    best = report["candidates"]["usNDX:no_fx"]
    assert best["n"] == 3 and best["coverage"] == 1 and best["multi_session_days"] == 1
    # 官方含息涨幅：+1%、0%、+2%；估算：+1%、0%、+2.01%。
    assert best["mae"] == pytest.approx(0.0033, abs=1e-4) and best["single_session"]["n"] == 2
    assert report["baselines"]["zero"]["mae"] == pytest.approx(1.0, abs=1e-4)
    assert report["baselines"]["previous_official"]["n"] == 2
    assert probe.summarize([]) is None
    empty = probe.evaluate(PRICES, [], {}, {}, since="2030-01-01")
    assert empty["nav_days"] == 0 and empty["candidates"] == {}


# ── 分红表取不到：不按没有分红算 ─────────────────────────────────────────────────

@pytest.fixture
def offline_main(monkeypatch):
    from core import config, hk_mutual

    days, closes, prices = _synthetic_month()
    state = {"events": None}
    monkeypatch.setattr(config, "DATA_DIR", config.DATA_DIR)      # --data-dir 会改它，用完还原
    monkeypatch.setattr(hk_mutual, "catalog", lambda session: {"968998": {"FCODE": "968998"}})
    monkeypatch.setattr(hk_mutual, "history", lambda session, code: (prices, False))
    monkeypatch.setattr(hk_mutual, "dividends", lambda session, row: state["events"])
    monkeypatch.setattr(hk_mutual, "profile", lambda row: {})
    monkeypatch.setattr(probe, "_fetch_kline", lambda session, symbol, start, end, **kw: closes)
    monkeypatch.setattr(probe, "_fetch_fx", lambda session, secid, start, end: {})
    # 副源：累计净值恒等于单价（没有分红台阶），整段都有读数。
    state["secondary"] = ({day: (Decimal(nav), Decimal(nav)) for day, nav in prices.items()}, 0)
    monkeypatch.setattr(probe, "_fetch_secondary", lambda session, code, days: state["secondary"])
    return state


def test_unavailable_dividend_table_stops_the_run(offline_main, capsys, tmp_path):
    assert probe.main(["968998", "--candidates", "usNDX", "--data-dir", str(tmp_path)]) == 3
    captured = capsys.readouterr()
    assert "分红表取不到" in captured.err and "候选" not in captured.out
    # 明确要求只做初筛时才继续，结果标明不能作登记依据。
    out = tmp_path / "report.json"
    assert probe.main(["968998", "--candidates", "usNDX", "--data-dir", str(tmp_path),
                       "--allow-missing-dividends", "--json", str(out)]) == 0
    assert "只能初筛" in capsys.readouterr().out
    import json
    assert json.loads(out.read_text(encoding="utf-8"))["dividend_table_available"] is False


def test_available_dividend_table_runs_normally(offline_main, capsys, tmp_path):
    offline_main["events"] = []
    assert probe.main(["968998", "--candidates", "usNDX", "--data-dir", str(tmp_path)]) == 0
    text = capsys.readouterr().out
    assert "净值日与运行时日历：对得上" in text and "当天那一场更小" in text and "只能初筛" not in text
    # 历史最早一天没有前值，本来就不在 24 天里；第二天落在边界上不计入，其余 23 天两处来源都对得上。
    assert "分红核对：23 / 24 个净值日两处来源对得上" in text and "历史最早 1 天" in text


def test_unavailable_secondary_source_stops_the_run(offline_main, capsys, tmp_path):
    offline_main["events"] = []
    offline_main["secondary"] = ({}, 12)
    assert probe.main(["968998", "--candidates", "usNDX", "--data-dir", str(tmp_path)]) == 3
    captured = capsys.readouterr()
    assert "副源累计净值取不到" in captured.err and "候选" not in captured.out
    # 明确只做初筛时才继续：不核对分红，结果标明。
    out = tmp_path / "report.json"
    assert probe.main(["968998", "--candidates", "usNDX", "--data-dir", str(tmp_path),
                       "--allow-missing-dividends", "--json", str(out)]) == 0
    assert "没有对照副源累计净值核对分红" in capsys.readouterr().out
    import json
    check = json.loads(out.read_text(encoding="utf-8"))["dividend_check"]
    assert check["cross_checked"] is False and check["secondary_failed_chunks"] == 12


def test_unreachable_fx_source_skips_only_the_fx_variant(offline_main, monkeypatch, capsys, tmp_path):
    offline_main["events"] = []

    def refused(session, secid, start, end):
        raise ConnectionError("remote closed")

    monkeypatch.setattr(probe, "_fetch_fx", refused)
    out = tmp_path / "report.json"
    assert probe.main(["968998", "--candidates", "usNDX", "--json", str(out)]) == 0
    captured = capsys.readouterr()
    # 汇率取不到：只有不叠汇率的候选出数，结果里写明，不拿空表当成「汇率没变」。
    assert "取不到 USDCNH 汇率" in captured.err and "不代表它们不合适" in captured.out
    import json
    report = json.loads(out.read_text(encoding="utf-8"))
    assert set(report["candidates"]) == {"usNDX:no_fx"} and report["unavailable"] == ["USDCNH 汇率（ConnectionError）"]
    assert report["skipped"] == {"usNDX:with_fx": {probe.FX_UNAVAILABLE: report["nav_days"]}}


# ── 接口限流：空数据不当成「没有」 ───────────────────────────────────────────────

class _Reply:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        return self.payload


class _Session:
    def __init__(self, reply):
        self.reply, self.calls = reply, 0

    def get(self, *args, **kwargs):
        self.calls += 1
        return self.reply


@pytest.mark.parametrize("reply, error", [
    (_Reply({"rc": 0, "data": None}), ValueError),                      # 限流时回 200，不带数据
    (_Reply({"rc": 0, "data": {"klines": []}}), ValueError),
    (_Reply({}, status=502), Exception),
])
def test_empty_or_failed_fx_reply_is_an_error_and_is_not_retried(reply, error):
    session = _Session(reply)
    with pytest.raises(error):
        probe._fetch_fx(session, "133.USDCNH", "2025-01-01", "2025-02-01")
    assert session.calls == 1


def test_empty_or_failed_kline_reply_is_an_error(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda seconds: None)
    with pytest.raises(ValueError):
        probe._fetch_kline(_Session(_Reply({"data": {"us.NDX": {"day": []}}})), "us.NDX", "2025-01-01", "2025-02-01")
    with pytest.raises(Exception):
        probe._fetch_kline(_Session(_Reply({}, status=503)), "us.NDX", "2025-01-01", "2025-02-01")
    rows = {"data": {"us.NDX": {"day": [["2025-01-02", "1", "100.5"]]}}}
    assert probe._fetch_kline(_Session(_Reply(rows)), "us.NDX", "2025-01-01", "2025-02-01") == {"2025-01-02": 100.5}


def test_probe_session_never_retries():
    session = probe._plain_session()
    assert all(adapter.max_retries.total == 0 for adapter in session.adapters.values())
    assert session.headers.get("User-Agent")


# ── 分红核对：与运行时同一判据 ─────────────────────────────────────────────────

def _distribution_month():
    """每天净值不变的 25 个净值日，第 12 天除息 0.0100（单价从 1.0000 掉到 0.9900）。"""
    days, _closes, _prices = _synthetic_month()
    prices = {day: ("1.0000" if index < 12 else "0.9900") for index, day in enumerate(days)}
    # 副源的累计净值一直是 1.0500：单价掉了 0.0100，累计净值没跟着掉，差出来的就是那笔分红。
    stepped = {day: (Decimal(nav), Decimal("1.0500")) for day, nav in prices.items()}
    flat = {day: 100.0 for day in days}
    return days, prices, stepped, flat


def test_cross_check_drops_ex_dividend_days_the_primary_table_does_not_list():
    days, prices, stepped, flat = _distribution_month()
    # 主源分红表是空的（停更）：不核对的话，除息那天被算成净值跌了 1%。
    naive = probe.evaluate(prices, [], {"usNDX": flat}, {})
    assert naive["dividend_check"]["cross_checked"] is False
    assert naive["candidates"]["usNDX:no_fx"]["max"] == pytest.approx(1.0)
    # 对照副源：累计净值没跟着掉，说明有一笔主源没有的分红。除息日前后存疑的日子剔除并计数，误差不再虚高。
    checked = probe.evaluate(prices, [], {"usNDX": flat}, {}, secondary=stepped, cross_check=True)
    check = checked["dividend_check"]
    assert check["cross_checked"] is True and days[12] in check["disputed_days"]
    assert check["unverified"]["dividend"] == len(check["disputed_days"]) >= 1
    assert check["unverified"]["boundary"] == 1 and checked["nav_days_total"] == 24
    assert checked["nav_days"] == 24 - sum(check["unverified"].values())
    assert checked["candidates"]["usNDX:no_fx"]["max"] == pytest.approx(0.0)
    assert checked["baselines"]["zero"]["mae"] == pytest.approx(0.0)


def test_cross_check_keeps_dividend_days_both_sources_agree_on():
    days, prices, stepped, flat = _distribution_month()
    official, unverified = probe.checked_returns(prices, [(days[12], "0.0100")], stepped)
    assert official[days[12]] == pytest.approx(0.0) and days[12] not in unverified
    assert unverified == {days[1]: "boundary"}
    # 副源缺一段读数：那几天和紧随其后的一天只算证据不全，不出数。
    holes = {day: value for day, value in stepped.items() if day not in days[5:8]}
    _official, unverified = probe.checked_returns(prices, [(days[12], "0.0100")], holes)
    assert {unverified[day] for day in days[5:9]} == {"coverage"}
    # 主源分红表不可用时无从核对：全部剔除，由调用方退回初筛。
    assert probe.checked_returns(prices, None, stepped)[0] == {}


def test_secondary_history_is_fetched_in_chunks_and_tolerates_gaps(monkeypatch):
    from core import hk_mutual

    asked = []

    def window(session, code, first, last, on_request):
        asked.append((first, last))
        return None if first == "2025-01-30" else {first: (Decimal("1"), Decimal("1"))}

    monkeypatch.setattr(hk_mutual, "_secondary_window", window)
    monkeypatch.setattr(probe.time, "sleep", lambda seconds: None)
    got, failed = probe._fetch_secondary(None, "968998", ["2025-01-02", "2025-03-10"])
    assert asked == [("2025-01-02", "2025-01-29"), ("2025-01-30", "2025-02-26"), ("2025-02-27", "2025-03-10")]
    assert failed == 1 and sorted(got) == ["2025-01-02", "2025-02-27"]


# ── 上一日基准、有效覆盖与退出码 ───────────────────────────────────────────────

def test_previous_day_baseline_never_reaches_past_an_excluded_day():
    days = _weekdays("2026-12-07", 6)
    prices = dict(zip(days, ["1.0000", "1.0000", "1.0200", "1.0200", "1.0200", "1.0200"]))
    # 副源缺 12-10 这一天：它和后一天（12-11）都没法核对，被剔除；12-09 涨 2%，12-14 没有涨跌。
    secondary = {day: (Decimal(nav), Decimal(nav)) for day, nav in prices.items() if day != days[3]}
    report = probe.evaluate(prices, [], {"usNDX": {day: 100.0 for day in days}}, {}, secondary=secondary,
                            cross_check=True)
    assert report["dividend_check"]["unverified"] == {"boundary": 1, "coverage": 2} and report["nav_days"] == 2
    # 12-14 的前一个净值日是被剔除的 12-11：这个基准没有读数，不拿更早的 12-09 的 +2% 顶替。
    assert report["baselines"]["previous_official"] is None and report["common_days"] == 0
    assert report["baselines"]["zero"]["n"] == 2 and report["status"] == probe.STATUS_OK
    # 不做核对时每个净值日都有前一天：只有历史第二天没有这个基准（它的前一天没有涨幅）。
    plain = probe.evaluate(prices, [], {"usNDX": {day: 100.0 for day in days}}, {})
    assert plain["baselines"]["previous_official"]["n"] == 4 and plain["status"] == probe.STATUS_SCREENING


def run_main(tmp_path, *extra):
    import json
    out = tmp_path / "report.json"
    code = probe.main(["968998", "--candidates", "usNDX", "--data-dir", str(tmp_path), "--json", str(out), *extra])
    return code, json.loads(out.read_text(encoding="utf-8")) if out.exists() else None


def test_no_secondary_reading_inside_the_window_is_not_a_success(offline_main, capsys, tmp_path):
    offline_main["events"] = []
    window, _failed = offline_main["secondary"]
    early = sorted(window)[:4]
    offline_main["secondary"] = ({day: window[day] for day in early}, 3)
    since = sorted(window)[10]
    # 副源只有统计起点之前的几天：区间内一天都核对不了。默认不算成功。
    code, report = run_main(tmp_path, "--since", since)
    captured = capsys.readouterr()
    assert code == 3 and "一天读数都没有" in captured.err and "候选" not in captured.out
    assert report["status"] == probe.STATUS_NO_SECONDARY and report["candidates"] == {}
    assert report["dividend_check"]["secondary_days_in_range"] == 0 and report["nav_days"] == 0
    # 明确只做初筛：退回不核对的算法，结果写明没有核对、为什么。
    code, report = run_main(tmp_path, "--since", since, "--allow-missing-dividends")
    out = capsys.readouterr().out
    assert code == 0 and report["status"] == probe.STATUS_SCREENING and report["candidates"]
    check = report["dividend_check"]
    assert check["cross_checked"] is False and check["fallback_from"] == probe.STATUS_NO_SECONDARY
    assert "只能初筛" in out and "一天读数都没有" in out


def test_window_where_nothing_verifies_is_not_a_success(offline_main, capsys, tmp_path):
    offline_main["events"] = []
    window, _failed = offline_main["secondary"]
    # 副源每天都有读数，但单价和主源对不上：没有一天核实得了。
    offline_main["secondary"] = ({day: (nav + Decimal("0.01"), total) for day, (nav, total) in window.items()}, 0)
    code, report = run_main(tmp_path)
    assert code == 3 and "没有一天两处来源对得上" in capsys.readouterr().err
    assert report["status"] == probe.STATUS_NO_VERIFIED and report["dividend_check"]["unverified"] == {"dividend": 24}


def test_empty_window_and_missing_quotes_are_reported_as_failures(offline_main, monkeypatch, capsys, tmp_path):
    offline_main["events"] = []
    code, report = run_main(tmp_path, "--since", "2030-01-01")
    assert code == 3 and report["status"] == probe.STATUS_NO_NAV_DAYS and "没有净值日" in capsys.readouterr().err

    def down(session, symbol, start, end, **kwargs):
        raise probe.ProbeDataError("2026-01-01～2026-12-19 没有数据")

    monkeypatch.setattr(probe, "_fetch_kline", down)
    code, report = run_main(tmp_path)
    assert code == 3 and report["status"] == probe.STATUS_NO_CANDIDATES
    assert report["unavailable"] == ["usNDX 行情（2026-01-01～2026-12-19 没有数据）"]
    assert "没有一个候选出得了数" in capsys.readouterr().err


def test_empty_later_kline_segment_is_reported_with_its_range(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda seconds: None)

    class Segments:
        def __init__(self, replies):
            self.replies = list(replies)

        def get(self, url, **kwargs):
            return _Reply({"data": {"us.NDX": {"day": self.replies.pop(0)}}})

    first = [["2025-06-02", "1", "100.0"]]
    # 前一段有数据、后一段回 200 却是空的：不能只拿前一段当成取到了。
    with pytest.raises(probe.ProbeDataError, match="2027-01-01～2027-03-01 没有数据"):
        probe._fetch_kline(Segments([first, []]), "us.NDX", "2025-01-01", "2027-03-01")
    # 新的一段刚开头、还没有交易日（元旦假期）：空着是正常的。
    assert probe._fetch_kline(Segments([first, []]), "us.NDX", "2025-01-01", "2027-01-03") == {"2025-06-02": 100.0}


def test_tool_text_points_to_the_page_for_registration():
    assert "换锚脚本里完成" not in probe.__doc__ and "页面的参照指数入口" in probe.__doc__
    assert "退出码" in probe.__doc__


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_invalid_prices_exclude_both_affected_days(bad):
    prices = dict.fromkeys(WEEK, 100.0)
    dirty = {**prices, WEEK[1]: bad}
    for closes, fx, reason in [(dirty, None, probe.MISSING_QUOTE), (prices, dirty, probe.FX_MISSING)]:
        problems = {}
        rows = probe.session_estimates(WEEK, closes, fx, family="us", problems=problems)
        assert rows == {WEEK[3]: (0.0, 1)}
        assert problems == {day: reason for day in WEEK[1:3]}
    assert not probe.evaluate(PRICES, [], {"usNDX": dict.fromkeys(CLOSES, bad)}, {})["candidates"]
    assert probe.summarize([(WEEK[0], float("nan"), 0.0)]) is None


@pytest.mark.parametrize("bad", ["0", "NaN", "Infinity"])
def test_bad_kline_never_produces_success(offline_main, monkeypatch, tmp_path, bad):
    offline_main["events"] = []
    days = sorted(offline_main["secondary"][0])
    monkeypatch.setattr(probe, "_fetch_kline", lambda *a, **kw: dict.fromkeys(days, float(bad)))
    code, report = run_main(tmp_path)
    assert code == 3 and report["status"] == probe.STATUS_NO_CANDIDATES
    assert "NaN" not in (tmp_path / "report.json").read_text()


@pytest.mark.parametrize("fail", ["history", "dividend", "secondary"])
def test_early_failure_replaces_old_success_report(offline_main, monkeypatch, tmp_path, fail):
    from core import hk_mutual

    offline_main["events"] = []
    assert run_main(tmp_path)[1]["status"] == "ok"
    if fail == "history":
        monkeypatch.setattr(hk_mutual, "history", lambda *a: ({}, True))
    elif fail == "dividend":
        offline_main["events"] = None
    else:
        offline_main["secondary"] = ({}, 1)
    rc, report = run_main(tmp_path, "--since", "2026-08-07")
    assert rc == 3 and report["status"] not in ("ok", "screening")
    assert report["code"] == "968998" and report["since"] == "2026-08-07"
    assert report["reason"] and not report["candidates"]


def test_ignore_pre_window_missing_quotes(offline_main, monkeypatch, tmp_path):
    from core import hk_mutual

    days, closes, prices = _synthetic_month()
    offline_main["events"] = []
    monkeypatch.setattr(hk_mutual, "history", lambda *a: ({"2024-01-02": "1.0000", **prices}, False))
    intervals = []

    def fetch(session, symbol, start, end, **kwargs):
        intervals.append((start, end))
        if start < "2026-01-01":
            raise probe.ProbeDataError("统计期外没有行情")
        return closes

    monkeypatch.setattr(probe, "_fetch_kline", fetch)
    rc, report = run_main(tmp_path, "--since", days[2])
    assert rc == 0 and report["candidates"]["usNDX:no_fx"]["n"] == len(days) - 2
    assert days[0] <= intervals[0][0] <= days[1] and intervals[0][1] == days[-1]


def test_empty_short_segment_uses_exchange_calendar(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda seconds: None)
    with pytest.raises(probe.ProbeDataError, match="2026-01-01～2026-01-05"):
        probe._fetch_kline(_Session(_Reply({"data": {}})), "us.NDX", "2026-01-01", "2026-01-05")


def test_partial_history_retains_usable_quotes_and_reports_missing_segments(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda seconds: None)

    class Quotes:
        def get(self, url, **kwargs):
            rows = [] if "2024-01-02" in url else [[d, "1", "100"] for d in WEEK]
            return _Reply({"data": {"us.NDX": {"day": rows}}})

    gaps = []
    got = probe._fetch_kline(Quotes(), "us.NDX", "2024-01-02", WEEK[-1], gaps=gaps)
    assert got == dict.fromkeys(WEEK, 100.0)
    assert gaps == ["2024-01-02～2025-12-31 没有数据"]


def test_invalid_upstream_values_do_not_bridge_price_or_fx(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda seconds: None)
    values = ["10", "NaN", "11", "12"]
    quotes = _Session(_Reply({"data": {"us.NDX": {"day": [[d, "0", v] for d, v in zip(WEEK, values)]}}}))
    rates = _Session(_Reply({"data": {"klines": [f"{d},{v}" for d, v in zip(WEEK, values)]}}))
    closes = probe._fetch_kline(quotes, "us.NDX", WEEK[0], WEEK[-1])
    fx = probe._fetch_fx(rates, "133.USDCNH", WEEK[0], WEEK[-1])
    assert closes[WEEK[1]] is fx[WEEK[1]] is None
    assert set(probe.session_changes(closes)[0]) == set(probe.fx_changes(fx)) == {WEEK[-1]}


@pytest.mark.parametrize("cause", ["nonfinite", "bad_type", "calculation", "serializer", "first_write"])
def test_unexpected_probe_failure_replaces_old_report(offline_main, tmp_path, monkeypatch, capsys, cause):
    from core import config, hk_mutual

    offline_main["events"] = []
    assert run_main(tmp_path)[1]["status"] == "ok"
    capsys.readouterr()

    def fail(*args, **kwargs):
        raise ValueError("private response")

    if cause in {"nonfinite", "bad_type"}:
        value = float("nan") if cause == "nonfinite" else object()
        monkeypatch.setattr(hk_mutual, "profile", lambda row: {"unexpected": value})
    elif cause == "calculation":
        monkeypatch.setattr(probe, "evaluate", fail)
    elif cause == "serializer":
        monkeypatch.setattr(probe.json, "dumps", fail)
    else:
        save = config.save_json_file
        attempts = []

        def fail_first(path, data, **kwargs):
            attempts.append(data["status"])
            if len(attempts) == 1:
                raise OSError("private response")
            save(path, data, **kwargs)

        monkeypatch.setattr(config, "save_json_file", fail_first)

    rc, report = run_main(tmp_path, "--since", "2026-08-07")
    err = capsys.readouterr().err
    assert rc == 3 and report["status"] == "probe_failed"
    assert report["code"] == "968998" and report["since"] == "2026-08-07"
    assert report["candidates"] == {} and report["nav_days"] == report["common_days"] == 0
    assert report["reason"] in err and "private response" not in err
    if cause == "first_write":
        assert attempts == ["ok", "probe_failed"]


def test_failure_report_cannot_be_written_warns_about_existing_output(offline_main, tmp_path, monkeypatch, capsys):
    from core import config

    offline_main["events"] = []
    assert run_main(tmp_path)[1]["status"] == "ok"
    capsys.readouterr()
    saved = (tmp_path / "report.json").read_bytes()
    attempts = []

    def deny(path, data, **kwargs):
        attempts.append(data["status"])
        raise PermissionError("private response")

    monkeypatch.setattr(config, "save_json_file", deny)
    rc, _ = run_main(tmp_path)
    err = capsys.readouterr().err
    assert rc == 3 and attempts == ["ok", "probe_failed"]
    assert "旧报告" in err and "PermissionError" in err and "private response" not in err
    assert (tmp_path / "report.json").read_bytes() == saved
