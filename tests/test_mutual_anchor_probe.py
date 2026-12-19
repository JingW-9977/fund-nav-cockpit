"""互认份额参照指数回测的纯计算部分。只用虚构净值与行情。"""
from datetime import date, timedelta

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
    # 没有行情的候选不参与比较，单列原因。
    assert report["skipped"] == {"usDJI:no_fx": {probe.NO_QUOTE: 24}}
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
    monkeypatch.setattr(probe, "_fetch_kline", lambda session, symbol, start, end: closes)
    monkeypatch.setattr(probe, "_fetch_fx", lambda session, secid, start, end: {})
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
