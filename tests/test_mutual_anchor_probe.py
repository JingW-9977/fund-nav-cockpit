"""互认份额参照指数回测的纯计算部分。只用虚构净值与行情。"""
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
    assert sessions == 2 and rate == pytest.approx(2.01)          # 两场各涨 1% 复利
    # 叠加汇率：同期汇率涨 1%，估算是两者相乘。
    fx = {"2025-01-02": 7.0, "2025-01-03": 7.07, "2025-01-06": 7.07, "2025-01-08": 7.07}
    assert probe.session_estimates(sorted(PRICES), CLOSES, fx)["2025-01-03"][0] == pytest.approx(2.01)
    # 行情没有覆盖到的净值日不出估算，也不拿零顶替。
    assert "2025-01-03" not in probe.session_estimates(sorted(PRICES), {"2025-01-06": 1.0, "2025-01-08": 1.0})


def test_evaluate_reports_candidates_and_baselines_on_same_days():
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
    assert probe.evaluate(PRICES, [], {}, {}, since="2030-01-01")["nav_days"] == 0
