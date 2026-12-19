'v1.12.12 收益日历(月度收益)：计算内核、份额对账、服务层单飞 / 计算缓存 / 固化账本。'
from __future__ import annotations

import json
import threading
from datetime import date
from decimal import Decimal as D

import pytest

from core.data import DataFetcher
from core.monthly_earnings import (
    DAY_COMPLETE,
    DAY_PARTIAL,
    DAY_PENDING,
    PERIOD_COMPLETE,
    PERIOD_IN_PROGRESS,
    PERIOD_PARTIAL,
    EarningsFund,
    build_monthly_earnings,
    timeline_is_approximate,
    us_sessions_closed_for_nav_day,
)
from core.portfolio_returns import (
    PRECISION_EXACT,
    PRECISION_INFERRED,
    REASON_CASH_FLOW_DATE_ADJUSTED,
    REASON_OPENING_SHARES_INFERRED,
    REASON_TRANSACTIONS_UNRECONCILED,
    OfficialNavSeries,
    build_share_timeline,
    nav_series_from_total_return_rows,
)
from core.valuation.nav_alignment import NAV_DAY_MODE_US_NEXT, NAV_DAY_MODE_US_SAME
from tests.store_helpers import FakeStore
from web.services import earnings_service as es
from web.services.official_nav_history import OfficialNavFetch


def _records(*rows):
    return [{"FSRQ": day, "DWJZ": str(nav), **extra} for day, nav, extra in rows]


def _nav(*rows) -> OfficialNavSeries:
    return nav_series_from_total_return_rows(DataFetcher._build_total_return_series(_records(*rows)))


def _buy(day, shares):
    return {"type": "buy", "date": day, "shares": str(shares), "nav": "1"}


def _sell(day, shares):
    return {"type": "sell", "date": day, "shares": str(shares), "nav": "1"}


def _fund(code, shares, history=(), created=None, name="测试基金", **extra):
    fund = {"code": code, "name": name, "shares": str(shares), "history": list(history), **extra}
    if created:
        fund["created"] = created
    return fund


def _input(fund, nav, *, mode=None, stale=False):
    return EarningsFund(fund["code"], build_share_timeline(fund, nav), nav, mode, stale)


def _day(result, iso):
    return next(day for day in result["days"] if day["date"] == date.fromisoformat(iso))


def _month(result, key):
    return next(month for month in result["months"] if month["month"] == key)


# ── 份额时间线对账(与收益走势共用 core.portfolio_returns.build_share_timeline)──────────────

class TestShareTimelineReconciliation:
    def test_dca_buys_from_zero_are_exact(self):
        timeline = build_share_timeline(_fund("A", 300, [_buy("2026-03-02", 100), _buy("2026-03-09", 200)]))
        assert timeline.precision == PRECISION_EXACT
        assert timeline.shares_at(date(2026, 3, 5)) == D("100")
        assert timeline.shares_at(date(2026, 3, 9)) == D("300")

    def test_residual_within_per_row_rounding_reconciles_exactly(self):
        # 3 笔流水各差 0.01 份内(按 0.01 量化落账)：残差 −0.03 可归因于逐笔舍入。
        history = [_buy("2026-03-02", "100.01"), _buy("2026-03-03", "100.01"), _buy("2026-03-04", "100.01")]
        timeline = build_share_timeline(_fund("A", "300.00", history))
        assert timeline.precision == PRECISION_EXACT
        assert timeline.residual_shares is None

    def test_positive_residual_within_per_row_rounding_reconciles_exactly(self):
        # 与负向对称：2 笔流水、当前多 0.02 份，同样归因于逐笔舍入，不当作期初持仓。
        history = [_buy("2026-03-02", "100.00"), _buy("2026-03-03", "100.00")]
        timeline = build_share_timeline(_fund("A", "200.02", history))
        assert timeline.precision == PRECISION_EXACT
        assert timeline.opening_shares is None
        assert timeline.shares_at(date(2026, 3, 1)) == D("0")

    def test_opening_shares_beyond_rounding_are_inferred_and_approximate(self):
        # 流水净买入 100 份、当前 150 份：多出的 50 份没有交易记录佐证，不能当精确份额。
        timeline = build_share_timeline(_fund("A", 150, [_buy("2026-03-04", 100)], created="2026-03-02"))
        assert timeline.reason == REASON_OPENING_SHARES_INFERRED
        assert timeline.opening_shares == D("50")
        assert timeline_is_approximate(timeline)
        # 只有建仓记录时，份额全部归入推断的期初。
        bare = build_share_timeline(_fund("998206", "63.50", created="2025-03-03"))
        assert bare.opening_shares == D("63.50") and timeline_is_approximate(bare)

    def test_unexplained_residual_keeps_ledger_steps_instead_of_constant_current_shares(self):
        # 四笔虚构买入合计 40 份，和当前份额不符，保留流水与差额。
        history = [_buy("2025-03-05", "8.25"), _buy("2025-03-12", "14.50"),
                   _buy("2025-03-19", "6.75"), _buy("2025-03-26", "10.50")]
        timeline = build_share_timeline(_fund("998207", "36.25", history, created="2025-03-03"))
        assert timeline.precision == PRECISION_INFERRED
        assert timeline.reason == REASON_TRANSACTIONS_UNRECONCILED
        assert timeline_is_approximate(timeline)
        assert timeline.residual_shares == D("-3.75")
        # 首次买入前为零，后续逐笔累加。
        assert timeline.shares_at(date(2025, 3, 4)) == D("0")
        assert timeline.shares_at(date(2025, 3, 6)) == D("8.25")
        assert timeline.shares_at(date(2025, 3, 13)) == D("22.75")
        assert timeline.shares_at(date(2025, 3, 20)) == D("29.50")
        assert timeline.shares_at(date(2025, 3, 27)) == D("40.00")

    def test_oversold_midway_clamps_to_zero_and_stays_approximate(self):
        # 卖超已记买入(漏记买入)且期末又对不平：只按流水前推，负值截到 0 份。
        history = [_buy("2026-03-02", 100), _sell("2026-03-05", 150), _buy("2026-03-06", 60)]
        timeline = build_share_timeline(_fund("A", 0, history))
        assert timeline_is_approximate(timeline)
        assert timeline.shares_at(date(2026, 3, 5)) == D("0")
        assert timeline.shares_at(date(2026, 3, 6)) == D("60")
        assert timeline.residual_shares == D("-60")

    def test_pending_failed_and_legacy_sells_are_part_of_the_ledger(self):
        fund = _fund(
            "A", 40, [_buy("2026-03-02", 100)],
            pending_sells=[{"sell_date": "2026-03-10", "sell_shares": "30"}],
            failed_pending=[{"sell_date": "2026-03-11", "sell_shares": "20"}],
            pending_sell={"sell_date": "2026-03-12", "sell_shares": "10"},
        )
        timeline = build_share_timeline(fund)
        assert timeline.precision == PRECISION_EXACT
        assert timeline.shares_at(date(2026, 3, 9)) == D("100")
        assert timeline.shares_at(date(2026, 3, 12)) == D("40")

    def test_dividend_reinvestment_and_share_conversion_are_explained_sources(self):
        nav = _nav(
            ("2026-03-02", "1.00", {}),
            ("2026-03-03", "0.90", {"FHFCZ": "0.10", "FHFCBZ": "0"}),
            ("2026-03-04", "0.99", {}),
        )
        reinvested = D("100") * (D("1") + D("0.10") / D("0.90"))
        timeline = build_share_timeline(_fund("A", reinvested, [_buy("2026-03-02", 100)]), nav)
        assert timeline.reason == "dividend_reinvestment_inferred"
        assert not timeline_is_approximate(timeline)


# ── 计算内核 ────────────────────────────────────────────────────────────────

class TestMonthlyEngine:
    def test_buy_earns_from_next_nav_day_with_historical_shares(self):
        fund = _fund("A", 150, [_buy("2026-03-02", 100), _buy("2026-03-04", 50)])
        nav = _nav(("2026-03-02", "1.00", {}), ("2026-03-03", "1.10", {}),
                   ("2026-03-04", "1.20", {}), ("2026-03-05", "1.30", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 3, 5))
        assert [day["date"].isoformat() for day in result["days"]] == ["2026-03-03", "2026-03-04", "2026-03-05"]
        assert _day(result, "2026-03-03")["pnl"] == pytest.approx(D("10"))
        assert _day(result, "2026-03-04")["pnl"] == pytest.approx(D("10"))   # 03-04 新买不享当日
        assert _day(result, "2026-03-05")["pnl"] == pytest.approx(D("15"))
        assert _month(result, "2026-03")["status"] == PERIOD_IN_PROGRESS     # 月未结束

    def test_portfolio_sums_funds_and_closed_month_is_complete(self):
        a = _fund("A", 100, [_buy("2026-03-30", 100)])
        b = _fund("B", 200, [_buy("2026-03-30", 200)])
        nav_a = _nav(("2026-03-30", "1.00", {}), ("2026-03-31", "1.10", {}))
        nav_b = _nav(("2026-03-30", "2.00", {}), ("2026-03-31", "1.90", {}))
        result = build_monthly_earnings([_input(a, nav_a), _input(b, nav_b)], end_day=date(2026, 4, 10))
        assert _day(result, "2026-03-31")["pnl"] == pytest.approx(D("-10"))
        month = _month(result, "2026-03")
        assert month["status"] == PERIOD_COMPLETE
        assert month["confirmed_through"] == date(2026, 3, 31)

    def test_missing_official_day_is_not_zero_nor_shifted_to_the_next_day(self):
        fund = _fund("A", 1000, [_buy("2026-08-28", 1000)])
        other = _fund("B", 1, [_buy("2026-08-28", 1)])
        nav_a = _nav(("2026-08-28", "1.0", {}), ("2026-09-01", "1.2", {}))           # 缺 08-31(交易日)
        nav_b = _nav(("2026-08-28", "1.0", {}), ("2026-08-31", "1.0", {}), ("2026-09-01", "1.0", {}))
        result = build_monthly_earnings([_input(fund, nav_a), _input(other, nav_b)], end_day=date(2026, 9, 30))
        for iso in ("2026-08-31", "2026-09-01"):
            day = _day(result, iso)
            assert day["status"] == DAY_PARTIAL
            assert day["missing_codes"] == ["A"]
            assert day["pnl"] == 0                                               # 只累加已确认部分
        assert _month(result, "2026-08")["status"] == PERIOD_PARTIAL
        assert _month(result, "2026-08")["missing_dates"] == [date(2026, 8, 31)]

    def test_trading_day_missing_for_every_fund_is_not_merged_into_the_next_month(self):
        # 只持有一只境内基金、正常交易日 08-31 缺官净：缺口单独成为未确认日，08-28→09-01 的
        # 整段变化既不记进 9 月，也不把 8 月标成完整。
        fund = _fund("A", 1000, [_buy("2026-08-28", 1000)])
        nav = _nav(("2026-08-28", "1.0", {}), ("2026-09-01", "1.2", {}), ("2026-09-02", "1.3", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 9, 2))
        assert _day(result, "2026-08-31")["status"] == DAY_PARTIAL
        assert _day(result, "2026-09-01")["status"] == DAY_PARTIAL
        august = _month(result, "2026-08")
        assert august["status"] == PERIOD_PARTIAL and august["missing_dates"] == [date(2026, 8, 31)]
        assert august["pnl"] is None                                          # 8 月没有已确认金额
        september = _month(result, "2026-09")
        assert september["status"] == PERIOD_PARTIAL
        assert september["pnl"] == D("100.00")                                # 只含 09-02

    def test_known_weekend_carries_friday_nav(self):
        fund = _fund("A", 1000, [_buy("2026-08-28", 1000)])
        nav = _nav(("2026-08-28", "1.0", {}), ("2026-08-31", "1.2", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 9, 30))
        day = _day(result, "2026-08-31")
        assert day["status"] == DAY_COMPLETE
        assert day["pnl"] == pytest.approx(D("200"))

    def test_us_holiday_gap_is_carried_only_for_confirmed_us_closure(self):
        # 539001 式：美股 2026-04-03 Good Friday 休市不出净值，A 股照常交易。
        us = _fund("539001", 1000, [_buy("2026-04-01", 1000)], name="建信纳斯达克100指数(QDII)A人民币")
        a_share = _fund("000001", 100, [_buy("2026-04-01", 100)])
        nav_us = _nav(("2026-04-01", "2.00", {}), ("2026-04-02", "2.10", {}), ("2026-04-07", "2.30", {}))
        nav_a = _nav(("2026-04-01", "1.00", {}), ("2026-04-02", "1.00", {}),
                     ("2026-04-03", "1.10", {}), ("2026-04-07", "1.10", {}))
        end = date(2026, 4, 30)
        confirmed = build_monthly_earnings(
            [_input(us, nav_us, mode=NAV_DAY_MODE_US_SAME), _input(a_share, nav_a)], end_day=end,
        )
        holiday = _day(confirmed, "2026-04-03")
        assert holiday["status"] == DAY_COMPLETE
        assert holiday["pnl"] == pytest.approx(D("10"))                         # 美股基金当日 0
        after = _day(confirmed, "2026-04-07")
        assert after["status"] == DAY_COMPLETE
        assert after["pnl"] == pytest.approx(D("200"))                           # 变化归后一个官净日

        unconfirmed = build_monthly_earnings([_input(us, nav_us), _input(a_share, nav_a)], end_day=end)
        assert _day(unconfirmed, "2026-04-03")["status"] == DAY_PARTIAL
        assert _day(unconfirmed, "2026-04-07")["status"] == DAY_PARTIAL
        assert _month(unconfirmed, "2026-04")["missing_codes"] == ["539001"]

    def test_next_day_mapping_does_not_treat_us_holiday_as_closure(self):
        # us_next_day：04-03 的净值承载 04-02 那场美股，04-03 缺净值不是休市。
        assert us_sessions_closed_for_nav_day(date(2026, 4, 3), NAV_DAY_MODE_US_SAME) is True
        assert us_sessions_closed_for_nav_day(date(2026, 4, 3), NAV_DAY_MODE_US_NEXT) is False
        # 2026-04-07(A 股清明后首日)映射到的场次含 04-06 美股开市日。
        assert us_sessions_closed_for_nav_day(date(2026, 4, 7), NAV_DAY_MODE_US_SAME) is False

    def test_uncovered_us_year_is_never_confirmed(self):
        assert us_sessions_closed_for_nav_day(date(2023, 7, 4), NAV_DAY_MODE_US_SAME) is None
        us = _fund("539001", 10, [_buy("2023-07-03", 10)])
        nav = _nav(("2023-07-03", "1.0", {}), ("2023-07-05", "1.1", {}))
        other = _fund("B", 1, [_buy("2023-07-03", 1)])
        nav_b = _nav(("2023-07-03", "1.0", {}), ("2023-07-04", "1.0", {}), ("2023-07-05", "1.0", {}))
        result = build_monthly_earnings(
            [_input(us, nav, mode=NAV_DAY_MODE_US_SAME), _input(other, nav_b)], end_day=date(2023, 7, 31),
        )
        assert _day(result, "2023-07-04")["status"] == DAY_PARTIAL

    def test_latest_unpublished_is_pending_but_refresh_failure_is_missing(self):
        qdii = _fund("Q", 100, [_buy("2026-10-12", 100)])
        a_share = _fund("A", 100, [_buy("2026-10-12", 100)])
        nav_q = _nav(("2026-10-12", "1.0", {}), ("2026-10-13", "1.1", {}))
        nav_a = _nav(("2026-10-12", "1.0", {}), ("2026-10-13", "1.0", {}), ("2026-10-14", "1.2", {}))
        end = date(2026, 10, 15)
        pending = build_monthly_earnings([_input(qdii, nav_q), _input(a_share, nav_a)], end_day=end)
        day = _day(pending, "2026-10-14")
        assert day["status"] == DAY_PENDING and day["pending_codes"] == ["Q"]
        assert day["pnl"] == pytest.approx(D("20"))
        assert pending["confirmed_through"] == date(2026, 10, 13)
        assert _month(pending, "2026-10")["status"] == PERIOD_IN_PROGRESS
        # 10-15 是交易日、两只都还没有官净：同样是待公布的一天，不是缺口。
        assert _month(pending, "2026-10")["pending_dates"] == [date(2026, 10, 14), date(2026, 10, 15)]

        stale = build_monthly_earnings([_input(qdii, nav_q, stale=True), _input(a_share, nav_a)], end_day=end)
        assert _day(stale, "2026-10-14")["status"] == DAY_PARTIAL
        assert _day(stale, "2026-10-14")["missing_codes"] == ["Q"]

    def test_weekend_inside_us_holiday_gap_is_walked(self):
        # 2026-01-19 马丁·路德·金纪念日：周五官净之后跨周末、周一美股休市，周二才有新官净。
        us = _fund("539001", 100, [_buy("2026-01-15", 100)])
        other = _fund("B", 1, [_buy("2026-01-15", 1)])
        nav_us = _nav(("2026-01-15", "1.0", {}), ("2026-01-16", "1.1", {}), ("2026-01-20", "1.3", {}))
        nav_b = _nav(("2026-01-15", "1.0", {}), ("2026-01-16", "1.0", {}),
                     ("2026-01-19", "1.0", {}), ("2026-01-20", "1.0", {}))
        result = build_monthly_earnings(
            [_input(us, nav_us, mode=NAV_DAY_MODE_US_SAME), _input(other, nav_b)], end_day=date(2026, 1, 31),
        )
        assert _day(result, "2026-01-19")["status"] == DAY_COMPLETE
        assert _day(result, "2026-01-19")["pnl"] == 0
        assert _day(result, "2026-01-20")["pnl"] == pytest.approx(D("20"))

    def test_sold_out_fund_with_lagging_nav_does_not_block(self):
        sold = _fund("S", 0, [_buy("2026-03-02", 100), _sell("2026-03-03", 100)])
        held = _fund("H", 100, [_buy("2026-03-02", 100)])
        nav_s = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.1", {}))
        nav_h = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.0", {}), ("2026-03-04", "1.5", {}))
        result = build_monthly_earnings([_input(sold, nav_s), _input(held, nav_h)], end_day=date(2026, 3, 31))
        assert _day(result, "2026-03-03")["pnl"] == pytest.approx(D("10"))      # 卖出日仍享当日
        assert _day(result, "2026-03-04")["status"] == DAY_COMPLETE

    def test_unavailable_nav_or_timeline_never_counts_as_zero(self):
        held = _fund("H", 100, [_buy("2026-03-02", 100)])
        nav_h = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.1", {}))
        missing_nav = _fund("M", 100, [_buy("2026-03-02", 100)])
        broken = _fund("X", 100, [{"type": "buy", "date": 20260302, "shares": "100"}])
        result = build_monthly_earnings([
            _input(held, nav_h),
            _input(missing_nav, OfficialNavSeries((), ())),
            _input(broken, OfficialNavSeries((), ())),
        ], end_day=date(2026, 3, 31))
        day = _day(result, "2026-03-03")
        assert day["status"] == DAY_PARTIAL
        assert day["missing_codes"] == ["M", "X"]
        assert result["unavailable_codes"] == ["M", "X"]

    def test_approximate_timeline_marks_held_days_and_reports_residual(self):
        fund = _fund("160213", "90", [_buy("2026-03-02", 100)], name="国泰纳斯达克100指数")
        nav = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.1", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 3, 31))
        assert _day(result, "2026-03-03")["approximate_codes"] == ["160213"]
        assert _month(result, "2026-03")["approximate"] is True
        assert result["approximate_funds"] == [{
            "code": "160213", "reasons": [REASON_TRANSACTIONS_UNRECONCILED],
            "residual_shares": D("-10"), "opening_shares": None,
        }]
        assert result["years"][0]["approximate"] is True

    def test_inferred_opening_shares_mark_the_whole_holding_period_approximate(self):
        fund = _fund("A", 150, [_buy("2026-03-04", 100)], created="2026-03-02")
        nav = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.1", {}),
                   ("2026-03-04", "1.2", {}), ("2026-03-05", "1.3", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 3, 5))
        assert [day["approximate_codes"] for day in result["days"]] == [["A"], ["A"], ["A"]]
        assert result["approximate_funds"] == [{
            "code": "A", "reasons": [REASON_OPENING_SHARES_INFERRED],
            "residual_shares": None, "opening_shares": D("50"),
        }]

    def test_flow_date_adjustment_marks_only_intervals_that_depend_on_it(self):
        # 美股基金 04-03(Good Friday，A 股交易日)记了一笔买入，顺延到下一官净日 04-07：
        # 只有以 04-03 收盘份额计的 04-07 取决于这次顺延。
        us = _fund("539001", 150, [_buy("2026-04-01", 100), _buy("2026-04-03", 50)])
        nav_us = _nav(("2026-04-01", "2.00", {}), ("2026-04-02", "2.10", {}), ("2026-04-07", "2.30", {}))
        result = build_monthly_earnings(
            [_input(us, nav_us, mode=NAV_DAY_MODE_US_SAME)], end_day=date(2026, 4, 7),
        )
        assert _day(result, "2026-04-02")["approximate_codes"] == []
        assert _day(result, "2026-04-03")["approximate_codes"] == []
        assert _day(result, "2026-04-07")["approximate_codes"] == ["539001"]
        assert _day(result, "2026-04-07")["pnl"] == D("20.00")
        assert result["approximate_funds"] == [{
            "code": "539001", "reasons": [REASON_CASH_FLOW_DATE_ADJUSTED],
            "residual_shares": None, "opening_shares": None,
        }]
        # 周末记账顺延到下一交易日：中间没有网格日，不影响任何区间。
        weekend = _fund("A", 150, [_buy("2026-03-02", 100), _buy("2026-03-07", 50)])
        nav_a = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.0", {}), ("2026-03-04", "1.0", {}),
                     ("2026-03-05", "1.0", {}), ("2026-03-06", "1.1", {}), ("2026-03-09", "1.2", {}))
        clean = build_monthly_earnings([_input(weekend, nav_a)], end_day=date(2026, 3, 9))
        assert build_share_timeline(weekend, nav_a).adjusted_flows == ((date(2026, 3, 7), date(2026, 3, 9)),)
        assert clean["approximate_funds"] == []

    def test_first_buy_on_a_missing_nav_day_keeps_the_affected_interval(self):
        # 首笔买入记在 08-31，该日官净缺失、下一笔是 09-01：时间线把买入顺延到 09-01，网格仍按
        # 原记录日起算，受影响的 09-01 照样出行——按原记录日持有缺 08-31 官净，标缺失与近似。
        fund = _fund("A", 100, [_buy("2026-08-31", 100)])
        nav = _nav(("2026-08-28", "1.0", {}), ("2026-09-01", "1.2", {}), ("2026-09-02", "1.3", {}))
        assert build_share_timeline(fund, nav).adjusted_flows == ((date(2026, 8, 31), date(2026, 9, 1)),)
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 9, 2))
        first = _day(result, "2026-09-01")
        assert first["status"] == DAY_PARTIAL and first["missing_codes"] == ["A"]
        assert first["approximate_codes"] == ["A"]
        assert _day(result, "2026-09-02")["pnl"] == D("10.00")
        assert _month(result, "2026-09")["status"] == PERIOD_PARTIAL
        assert _month(result, "2026-09")["missing_dates"] == [date(2026, 9, 1)]

        # 原记录日本就是该基金已确认休市日(美股 Good Friday)：只标近似，按 0 计，不算缺失。
        us = _fund("539001", 100, [_buy("2026-04-03", 100)])
        nav_us = _nav(("2026-04-02", "2.00", {}), ("2026-04-07", "2.30", {}), ("2026-04-08", "2.40", {}))
        closed = build_monthly_earnings(
            [_input(us, nav_us, mode=NAV_DAY_MODE_US_SAME)], end_day=date(2026, 4, 8),
        )
        day = _day(closed, "2026-04-07")
        assert day["status"] == DAY_COMPLETE and day["approximate_codes"] == ["539001"]
        assert day["pnl"] == D("0.00")
        assert _day(closed, "2026-04-08")["pnl"] == D("10.00")

    def test_frozen_days_override_recomputation(self):
        fund = _fund("A", 100, [_buy("2026-03-02", 100)])
        nav = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.1", {}), ("2026-03-04", "1.2", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 3, 31),
                                        frozen={date(2026, 3, 3): D("7.77")})
        day = _day(result, "2026-03-03")
        assert day["frozen"] is True and day["pnl"] == D("7.77") and day["status"] == DAY_COMPLETE
        assert _month(result, "2026-03")["pnl"] == pytest.approx(D("7.77") + D("10"))

    def test_frozen_days_survive_when_their_funds_are_gone(self):
        frozen = {date(2026, 3, 3): D("12.34"), date(2026, 3, 4): D("-2.00")}
        result = build_monthly_earnings([], end_day=date(2026, 4, 10), frozen=frozen)
        assert [day["date"] for day in result["days"]] == sorted(frozen)
        month = _month(result, "2026-03")
        assert month["pnl"] == D("10.34") and month["status"] == PERIOD_COMPLETE
        # 剩余基金建仓较晚：更早的固化日照样计入。
        late = _fund("B", 100, [_buy("2026-03-20", 100)])
        nav = _nav(("2026-03-20", "1.0", {}), ("2026-03-23", "1.1", {}))
        mixed = build_monthly_earnings([_input(late, nav)], end_day=date(2026, 3, 23), frozen=frozen)
        assert _month(mixed, "2026-03")["pnl"] == D("20.34")
        assert mixed["start"] == date(2026, 3, 3)

    def test_days_after_an_unsettled_buy_are_pending_not_complete(self):
        """v1.14.2:在途买入从买入日的下一个净值日起缺份额,这些天不算完整;买入日当天不受影响。"""
        fund = _fund("A", 100, [_buy("2026-03-02", 100)])
        nav = _nav(("2026-03-02", "1.00", {}), ("2026-03-03", "1.10", {}),
                   ("2026-03-04", "1.20", {}), ("2026-03-05", "1.30", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 3, 5),
                                        unsettled_buys={"A": date(2026, 3, 3)})
        assert _day(result, "2026-03-03")["status"] == DAY_COMPLETE          # 买入日当天不享收益
        for iso in ("2026-03-04", "2026-03-05"):
            day = _day(result, iso)
            assert day["status"] == DAY_PENDING and day["pending_codes"] == ["A"]
            assert day["pnl"] == pytest.approx(D("10")) and day["confirmed"] is True   # 已有份额照常计
        month = _month(result, "2026-03")
        assert month["pending_dates"] == [date(2026, 3, 4), date(2026, 3, 5)]
        assert month["confirmed_through"] == date(2026, 3, 3)

    def test_unsettled_buy_of_a_fund_without_holdings_still_blocks_the_day(self):
        """只有一笔在途申购的新基金没有份额时间线,仍让其它基金凑不成「完整日」。"""
        fund = _fund("A", 100, [_buy("2026-03-02", 100)])
        nav = _nav(("2026-03-02", "1.00", {}), ("2026-03-03", "1.10", {}), ("2026-03-04", "1.20", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 3, 4),
                                        unsettled_buys={"NEW": date(2026, 3, 3)})
        assert _day(result, "2026-03-03")["status"] == DAY_COMPLETE
        late = _day(result, "2026-03-04")
        assert late["status"] == DAY_PENDING and late["pending_codes"] == ["NEW"]
        # 仅有在途：买入日无收益，次日起显示待公布，金额不能补零。
        only = build_monthly_earnings([], end_day=date(2026, 3, 4),
                                      unsettled_buys={"NEW": date(2026, 3, 3)})
        assert [row["date"] for row in only["days"]] == [date(2026, 3, 4)]
        assert only["days"][0]["status"] == DAY_PENDING and only["months"][0]["pnl"] is None
        assert not build_monthly_earnings([], end_day=date(2026, 3, 4), unsettled_buys={"X": date.min})["days"]

    def test_days_without_any_holding_produce_no_rows(self):
        sold = _fund("S", 0, [_buy("2026-03-02", 100), _sell("2026-03-04", 100)])
        nav = _nav(("2026-03-02", "1.0", {}), ("2026-03-03", "1.1", {}), ("2026-03-04", "1.2", {}),
                   ("2026-03-05", "1.3", {}), ("2026-03-06", "1.4", {}))
        result = build_monthly_earnings([_input(sold, nav)], end_day=date(2026, 4, 30))
        assert [day["date"].isoformat() for day in result["days"]] == ["2026-03-03", "2026-03-04"]
        assert [month["month"] for month in result["months"]] == ["2026-03"]

    def test_month_with_only_unpublished_days_has_no_amount(self):
        fund = _fund("A", 100, [_buy("2026-03-30", 100)])
        nav = _nav(("2026-03-30", "1.0", {}), ("2026-03-31", "1.1", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 4, 1))
        april = _month(result, "2026-04")
        assert april["pnl"] is None and april["pending_dates"] == [date(2026, 4, 1)]
        assert april["status"] == PERIOD_IN_PROGRESS and april["confirmed_through"] is None
        assert {year["year"]: year["pnl"] for year in result["years"]} == {"2026": D("10.00")}

    def test_daily_amounts_are_rounded_before_summing_so_freezing_never_moves_totals(self):
        # 三个完整日各赚 0.014 元：逐日量化后月合计 0.03，固化前两天之后仍是 0.03。
        fund = _fund("A", 1, [_buy("2026-03-02", 1)])
        nav = _nav(("2026-03-02", "10.000", {}), ("2026-03-03", "10.014", {}),
                   ("2026-03-04", "10.028", {}), ("2026-03-05", "10.042", {}))
        end = date(2026, 3, 5)
        live = build_monthly_earnings([_input(fund, nav)], end_day=end)
        assert [day["pnl"] for day in live["days"]] == [D("0.01")] * 3
        assert _month(live, "2026-03")["pnl"] == D("0.03")
        frozen = {day["date"]: day["pnl"] for day in live["days"][:2]}
        again = build_monthly_earnings([_input(fund, nav)], end_day=end, frozen=frozen)
        assert _month(again, "2026-03")["pnl"] == D("0.03")

    def test_years_aggregate_status(self):
        fund = _fund("A", 100, [_buy("2025-12-30", 100)])
        nav = _nav(("2025-12-30", "1.0", {}), ("2025-12-31", "1.1", {}), ("2026-01-05", "1.2", {}))
        result = build_monthly_earnings([_input(fund, nav)], end_day=date(2026, 1, 10))
        years = {year["year"]: year for year in result["years"]}
        assert years["2025"]["status"] == PERIOD_COMPLETE
        assert years["2026"]["status"] == PERIOD_IN_PROGRESS
        assert years["2025"]["pnl"] == pytest.approx(D("10"))


# ── 服务层 ──────────────────────────────────────────────────────────────────

TODAY = date(2026, 3, 10)
NAV_RECORDS = _records(("2026-03-02", "1.00", {}), ("2026-03-03", "1.10", {}),
                       ("2026-03-04", "1.20", {}), ("2026-03-05", "1.20", {}),
                       ("2026-03-06", "1.20", {}), ("2026-03-09", "1.30", {}))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(es, "today_bjt", lambda: TODAY)
    return FakeStore([_fund("000001", 100, [_buy("2026-03-02", 100)], created="2026-03-02")],
                     username="alice", root=tmp_path)


@pytest.fixture
def fetch(monkeypatch):
    calls = []

    def fake(funds, **kwargs):
        calls.append({"codes": [fund["code"] for fund in funds], **kwargs})
        return OfficialNavFetch(records_by_code={fund["code"]: list(NAV_RECORDS) for fund in funds})

    monkeypatch.setattr(es, "fetch_official_nav_records", fake)
    return calls


def _ledger(store):
    path = store.root / ".fc_earnings_ledger.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


class TestEarningsService:
    def test_sync_read_computes_once_then_serves_fresh_result(self, store, fetch):
        tasks = es.MonthlyEarningsTasks()
        first = tasks.read(store)
        assert first["state"] == es.STATE_READY
        months = first["result"]["months"]
        assert months == [{
            "month": "2026-03", "pnl": 30.0, "status": "in_progress", "approximate": False,
            "approximate_codes": [], "missing_dates": [], "missing_codes": [],
            "pending_dates": ["2026-03-10"],                                  # 今天的官净尚未公布
            "confirmed_through": "2026-03-09",
        }]
        assert fetch[0]["allow_stale"] is True and fetch[0]["require_complete"] is True
        assert tasks.read(store)["state"] == es.STATE_READY
        assert len(fetch) == 1                                                # 5 分钟内不重算
        assert (store.root / ".fc_earnings_monthly_cache.json").exists()

    def test_ledger_change_invalidates_and_never_shows_old_result(self, store, fetch):
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        store.funds[0]["history"].append(_buy("2026-03-04", 50))
        store.funds[0]["shares"] = "150"
        again = tasks.read(store)
        assert len(fetch) == 2
        assert again["result"]["months"][0]["pnl"] == 35.0

    def test_cached_result_survives_restart_only_with_same_ledger_and_code(self, store, fetch, monkeypatch):
        es.MonthlyEarningsTasks().read(store)
        fresh_process = es.MonthlyEarningsTasks()
        fresh_process.start()
        try:
            restored = fresh_process.read(store)
            assert restored["state"] == es.STATE_READY and restored["result"] is not None
            assert len(fetch) == 1
            monkeypatch.setattr(es, "_code_identity", lambda: "other-build")
            assert es._load_cached_result(store, es.ledger_fingerprint(es.earnings_funds(store))) is None
        finally:
            fresh_process.stop()

    def test_background_single_flight_reports_calibrating_then_ready(self, store, monkeypatch):
        gate = threading.Event()
        calls = []

        def slow_fetch(funds, **kwargs):
            calls.append(kwargs)
            gate.wait(5)
            return OfficialNavFetch(records_by_code={fund["code"]: list(NAV_RECORDS) for fund in funds})

        monkeypatch.setattr(es, "fetch_official_nav_records", slow_fetch)
        tasks = es.MonthlyEarningsTasks()
        tasks.start()
        try:
            first = tasks.read(store)
            second = tasks.read(store)
            assert first["state"] == second["state"] == es.STATE_CALIBRATING
            assert first["result"] is None and first["retry_after_ms"] == es.RETRY_AFTER_MS
            gate.set()
            tasks._state((store.username, str(store.root))).future.result(timeout=5)
            done = tasks.read(store)
            assert done["state"] == es.STATE_READY and done["result"]["months"]
            assert len(calls) == 1
        finally:
            tasks.stop()

    def test_failure_keeps_last_result_and_backs_off_until_forced(self, store, fetch, monkeypatch):
        clock = {"now": 1000.0}
        tasks = es.MonthlyEarningsTasks(clock=lambda: clock["now"])
        tasks.read(store)
        tasks.start()
        try:
            def boom(*_args, **_kwargs):
                raise RuntimeError("upstream")

            monkeypatch.setattr(es, "fetch_official_nav_records", boom)
            refreshing = tasks.read(store, force=True)
            assert refreshing["state"] == es.STATE_REFRESHING and refreshing["result"] is not None
            state = tasks._state((store.username, str(store.root)))
            state.future.result(timeout=5)
            failed = tasks.read(store, force=False)
            assert failed["state"] == es.STATE_FAILED and failed["error"]
            assert state.failures == 1 and state.retry_at == 1000.0 + 15.0
            assert failed["result"] is not None                                # 失败不吞已有结果
            # 退避期内普通读取不再起任务；刚提交过的 15 秒内，重试也只按普通读取处理。
            assert tasks.read(store)["state"] == es.STATE_FAILED
            assert tasks.read(store, force=True)["state"] == es.STATE_FAILED
            assert state.future.done()
            clock["now"] += es.FORCE_MIN_INTERVAL_SECONDS
            assert tasks.read(store, force=True)["state"] == es.STATE_REFRESHING
            state.future.result(timeout=5)
            assert state.failures == 2 and state.retry_at == clock["now"] + 60.0
            # 第二次失败退避 60 秒；过了重试间隔的 refresh=1 越过退避，成功后回到 ready。
            clock["now"] += es.FORCE_MIN_INTERVAL_SECONDS
            assert tasks.read(store)["state"] == es.STATE_FAILED
            monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
                records_by_code={fund["code"]: list(NAV_RECORDS) for fund in funds}))
            assert tasks.read(store, force=True)["state"] == es.STATE_REFRESHING
            state.future.result(timeout=5)
            assert tasks.read(store)["state"] == es.STATE_READY
        finally:
            tasks.stop()

    def test_concurrent_retries_cannot_both_bypass_the_interval(self, store, fetch, monkeypatch):
        # 两个「重试」几乎同时到达：第二个在读取缓存的间隙里，第一个已提交并算完。
        # 重试间隔与新鲜度都在提交任务的同一把锁内复核，第二个不会再起一次计算。
        tasks = es.MonthlyEarningsTasks(clock=lambda: 1000.0)
        tasks.start()
        account = (store.username, str(store.root))
        original = es._load_cached_result
        nested = {"done": False}

        def first_request_lands_in_between(*args, **kwargs):
            if not nested["done"]:
                nested["done"] = True
                assert tasks.read(store, force=True)["state"] == es.STATE_CALIBRATING
                tasks._state(account).future.result(timeout=5)
            return original(*args, **kwargs)

        monkeypatch.setattr(es, "_load_cached_result", first_request_lands_in_between)
        try:
            second = tasks.read(store, force=True)
            assert second["state"] == es.STATE_READY and second["result"] is not None
            assert len(fetch) == 1
        finally:
            tasks.stop()

    @pytest.mark.parametrize("bad", [None, {"name": "缺少代码", "shares": 10}, "损坏行"])
    def test_quarantine_cannot_freeze_or_reuse_filtered_cache(self, store, fetch, bad):
        tasks = es.MonthlyEarningsTasks()
        assert tasks.read(store)["state"] == es.STATE_READY
        original = store.earnings_ledger_file.read_bytes()
        store.funds.append(bad)
        for reader in (tasks, es.MonthlyEarningsTasks()):
            response = reader.read(store)
            assert response["state"] == es.STATE_FAILED and response["result"] is None
        assert len(fetch) == 1 and store.earnings_ledger_file.read_bytes() == original
        store.funds.pop()
        assert tasks.read(store, force=True)["state"] == es.STATE_READY

    def test_duplicate_holding_cannot_freeze_an_ambiguous_amount(self, store, fetch):
        store.funds.append(dict(store.funds[0]))
        assert es.MonthlyEarningsTasks().read(store)["result"] is None
        assert not fetch and _ledger(store) is None

    def test_broken_file_never_initializes_ledger(self, store, fetch):
        store.status = "decode_error"
        result = es.MonthlyEarningsTasks().read(store)
        assert result["result"] is None and not fetch and _ledger(store) is None

    def test_row_quarantined_after_fetch_cannot_freeze_same_visible_subset(self, store, fetch, monkeypatch):
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))

        def change(funds, **kwargs):
            store.funds.append({"shares": "100", "name": "异常基金"})
            return OfficialNavFetch(records_by_code={"000001": records})

        monkeypatch.setattr(es, "fetch_official_nav_records", change)
        assert tasks.read(store, force=True)["result"] is None
        assert _ledger(store)["days"] == {}
        store.funds.pop()
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda *a, **k: OfficialNavFetch(
            records_by_code={"000001": records}))
        assert tasks.read(store, force=True)["state"] == es.STATE_READY
        assert _ledger(store)["days"] == {"2026-03-10": "10.00", "2026-03-11": "10.00"}

    @pytest.mark.parametrize("kind", ["late", "deferred"])
    def test_cost_review_affects_days_after_buy_and_fingerprint(self, store, kind):
        original = es.ledger_fingerprint(*es.earnings_snapshot(store))
        store.funds.append(_fund("000002", 0, cost_review={kind: ["2026-03-08"]}))
        funds, pending = es.earnings_snapshot(store)
        assert pending["000002"] == date(2026, 3, 8)
        assert es.ledger_fingerprint(funds, pending) != original

    def test_frozen_ledger_starts_today_without_backfill_and_never_rewrites(self, store, fetch, monkeypatch):
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        ledger = _ledger(store)
        assert ledger["enabled_from"] == "2026-03-10" and ledger["days"] == {}  # 启用日前不追溯

        # 两天后：03-10、03-11 完整且已过去 → 固化；之后上游更正也不改写已固化值。
        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={fund["code"]: list(records) for fund in funds}))
        tasks.read(store, force=True)
        assert _ledger(store)["days"] == {"2026-03-10": "10.00", "2026-03-11": "10.00"}

        corrected = list(NAV_RECORDS) + _records(("2026-03-10", "1.35", {}), ("2026-03-11", "1.50", {}))
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={fund["code"]: list(corrected) for fund in funds}))
        result = tasks.read(store, force=True)["result"]
        assert _ledger(store)["days"] == {"2026-03-10": "10.00", "2026-03-11": "10.00"}
        assert result["months"][0]["pnl"] == 50.0                            # 30 + 固化 10 + 10

    @pytest.mark.parametrize("queue", ["pending_buys", "failed_pending_buys"])
    @pytest.mark.parametrize("missing", ["mutual_hk", "fee_rate", None])
    def test_only_eligible_mutual_buys_hold_future_days_open(self, store, fetch, monkeypatch, queue, missing):
        pending = {"buy_date": "2026-03-10", "buy_amount": "50.00", "mutual_hk": "9999999998", "fee_rate": "0"}
        if missing:
            pending.pop(missing)
        elif queue == "failed_pending_buys":
            pending["mutual_missing_nav_date"] = pending["buy_date"]
        store.funds.append(_fund("968998", 0, **{queue: [pending]}))
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        assert es.earnings_snapshot(store)[1] == ({} if missing else {"968998": date(2026, 3, 10)})
        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={"000001": records}))
        day = "2026-03-11"
        result = es.MonthlyEarningsTasks().read(store, force=True)["result"]
        assert (day in result["months"][0]["pending_dates"]) == (missing is None)
        assert _ledger(store)["days"].get(day) == ("10.00" if missing else None)

    def test_days_after_an_unsettled_buy_wait_for_settlement_before_freezing(self, store, fetch, monkeypatch):
        """v1.14.2:新基金的申购还在途时,买入日之后的日子不固化;落账后按含这笔买入的金额固化。

        修复前这笔买入不在计算集合里:03-11 被另一只基金凑成完整日、按 10.00 固化,落账后再也补不进。"""
        store.funds.append(_fund("000002", 0, name="新买基金", created="2026-03-10", pending_buys=[{
            "buy_amount": "1000.00", "fee_rate": "0", "buy_date": "2026-03-10",
            "submitted_at": "2026-03-10T10:00:00+08:00", "retry_count": 0, "last_error": None,
            "cutoff_mode": "before15"}]))
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        assert _ledger(store)["days"] == {}

        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = {
            "000001": list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {})),
            "000002": _records(("2026-03-10", "1.00", {}), ("2026-03-11", "1.01", {})),
        }
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={fund["code"]: list(records[fund["code"]]) for fund in funds}))
        waiting = tasks.read(store, force=True)["result"]
        assert _ledger(store)["days"] == {"2026-03-10": "10.00"}              # 买入日当天不受这笔买入影响
        assert "2026-03-11" in waiting["months"][0]["pending_dates"]

        # 结算失败归档并重启：这笔买入依然阻止次日固化。
        fund = store.funds[1]
        fund["failed_pending_buys"] = fund.pop("pending_buys")
        tasks = es.MonthlyEarningsTasks()
        archived = tasks.read(store, force=True)["result"]
        assert "2026-03-11" in archived["months"][0]["pending_dates"]
        assert _ledger(store)["days"] == {"2026-03-10": "10.00"}
        fund.pop("failed_pending_buys")

        # 官净公布、申购落账:1000 份,03-11 这只赚 1000 × (1.01 − 1.00) = 10.00
        store.funds[1].update(shares="1000", history=[_buy("2026-03-10", 1000)], pending_buys=[])
        settled = tasks.read(store, force=True)["result"]
        assert _ledger(store)["days"] == {"2026-03-10": "10.00", "2026-03-11": "20.00"}
        assert "2026-03-11" not in settled["months"][0]["pending_dates"]

    def test_unsettled_buys_enter_the_fingerprint_only_when_present(self, store):
        funds, unsettled = es.earnings_snapshot(store)
        assert unsettled == {}
        assert es.ledger_fingerprint(funds, unsettled) == es.ledger_fingerprint(funds)   # 无在途买入:指纹不变
        store.funds.append(_fund("000002", 0, pending_buys=[
            {"buy_amount": "500.00", "fee_rate": "0", "buy_date": "2026-03-09", "submitted_at": "2026-03-09T16:00:00+08:00"},
            {"buy_amount": "500.00", "fee_rate": "0", "buy_date": "2026-03-06", "submitted_at": "2026-03-06T10:00:00+08:00"},
        ]))
        funds_after, unsettled_after = es.earnings_snapshot(store)
        assert [fund["code"] for fund in funds_after] == ["000001"]          # 相关基金集合不变(官净缓存同源)
        assert unsettled_after == {"000002": date(2026, 3, 6)}               # 取最早一笔
        assert es.ledger_fingerprint(funds_after, unsettled_after) != es.ledger_fingerprint(funds)

    @pytest.mark.parametrize(("entry", "expected"), [
        ({"buy_date": "2026-03-09"}, date(2026, 3, 9)),
        ({"buy_date": "坏日期", "submitted_at": "2026-03-08T16:00:00+08:00"}, date(2026, 3, 8)),
        ({"buy_date": None, "submitted_at": None}, date.min),
    ], ids=["buy-date", "falls-back-to-submitted-at", "unreadable-blocks-everything"])
    def test_unsettled_buy_start_fallbacks(self, entry, expected):
        fund = _fund("000002", 0, pending_buys=[{"buy_amount": "500.00", "fee_rate": "0", **entry}])
        assert es._unsettled_buy_starts([fund]) == {"000002": expected}

    def test_approximate_days_are_never_frozen(self, store, fetch, monkeypatch):
        store.funds[0]["shares"] = "90"                                       # 流水对不平
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={fund["code"]: list(records) for fund in funds}))
        result = tasks.read(store, force=True)["result"]
        assert _ledger(store)["days"] == {}
        assert result["approximate_funds"] == [{
            "code": "000001", "name": "测试基金", "reasons": ["transactions_do_not_reconcile"],
            "residual_shares": -10.0, "opening_shares": None,
        }]

    def test_inferred_opening_shares_are_never_frozen(self, store, fetch, monkeypatch):
        store.funds[0]["shares"] = "150"                                      # 多出 50 份没有交易记录
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)
        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={fund["code"]: list(records) for fund in funds}))
        result = tasks.read(store, force=True)["result"]
        assert _ledger(store)["days"] == {}
        assert result["approximate_funds"] == [{
            "code": "000001", "name": "测试基金", "reasons": ["opening_shares_inferred"],
            "residual_shares": None, "opening_shares": 50.0,
        }]

    def test_frozen_days_stay_after_the_fund_is_deleted(self, store, fetch, monkeypatch):
        tasks = es.MonthlyEarningsTasks()
        tasks.read(store)                                                     # 03-10 启用账本
        monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
        records = list(NAV_RECORDS) + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={fund["code"]: list(records) for fund in funds}))
        tasks.read(store, force=True)
        assert _ledger(store)["days"] == {"2026-03-10": "10.00", "2026-03-11": "10.00"}
        store.funds.clear()
        months = tasks.read(store)["result"]["months"]
        assert [(month["month"], month["pnl"]) for month in months] == [("2026-03", 20.0)]

    def test_trade_landing_during_compute_is_not_frozen(self, store, fetch, monkeypatch):
        # 计算期间写入交易：锁内复核流水指纹不符，本轮结果照常返回，但不固化、不启用账本。
        original = es.build_monthly_earnings

        def build_then_trade(*args, **kwargs):
            raw = original(*args, **kwargs)
            store.funds[0]["history"].append(_buy("2026-03-09", 1))
            store.funds[0]["shares"] = "101"
            return raw

        monkeypatch.setattr(es, "build_monthly_earnings", build_then_trade)
        payload = es.MonthlyEarningsTasks().read(store)
        assert payload["state"] == es.STATE_READY and payload["result"]["months"]
        assert _ledger(store) is None

    def test_cached_result_is_bound_to_its_account(self, store, fetch):
        es.MonthlyEarningsTasks().read(store)
        other = FakeStore(store.funds, username="bob", root=store.root)        # 同目录、换账户
        fingerprint = es.ledger_fingerprint(es.earnings_funds(other))
        assert es._load_cached_result(store, fingerprint) is not None
        assert es._load_cached_result(other, fingerprint) is None

    @pytest.mark.parametrize("content", [
        '{"schema": "monthly_earnings_ledger_v1", "enabled_from": "bad", "days": {}}',  # 字段损坏
        '{"schema": "monthly_earnings_ledger_v1", "enabled_from": "2026-03-0',         # 写入截断
        "null",
        "",
        "[]",
    ], ids=["bad-field", "truncated", "null", "empty", "not-object"])
    def test_corrupt_ledger_is_neither_projected_nor_overwritten(self, store, fetch, content):
        # 只有文件不存在才算「尚未启用」；读得到但解析不了 / 结构不符的账本原样保留待人工处理。
        path = store.root / ".fc_earnings_ledger.json"
        path.write_text(content, encoding="utf-8")
        before = path.read_bytes()
        result = es.MonthlyEarningsTasks().read(store)["result"]
        assert path.read_bytes() == before
        assert result["frozen_from"] is None

    def test_gap_codes_get_one_targeted_deep_refresh_per_day(self, store, monkeypatch):
        store.funds.append(_fund("000002", 100, [_buy("2026-03-02", 100)], created="2026-03-02"))
        gap_records = [row for row in NAV_RECORDS if row["FSRQ"] != "2026-03-03"]
        calls = []

        def fake(funds, **kwargs):
            calls.append(list(kwargs.get("force_full_codes") or ()))
            return OfficialNavFetch(records_by_code={
                fund["code"]: list(gap_records if fund["code"] == "000002" else NAV_RECORDS) for fund in funds
            })

        monkeypatch.setattr(es, "fetch_official_nav_records", fake)
        tasks = es.MonthlyEarningsTasks()
        first = tasks.read(store)["result"]
        assert first["months"][0]["status"] == "partial"
        assert first["months"][0]["missing_dates"] == ["2026-03-03", "2026-03-04"]
        tasks.read(store, force=True)
        tasks.read(store, force=True)
        assert calls == [[], ["000002"], []]

    def test_gap_retry_skips_stale_and_unavailable_codes(self, store, monkeypatch):
        store.funds.append(_fund("000002", 100, [_buy("2026-03-02", 100)], created="2026-03-02"))
        store.funds.append(_fund("000003", 100, [_buy("2026-03-02", 100)], created="2026-03-02"))
        gap = [row for row in NAV_RECORDS if row["FSRQ"] != "2026-03-03"]
        monkeypatch.setattr(es, "fetch_official_nav_records", lambda funds, **_: OfficialNavFetch(
            records_by_code={"000001": list(gap), "000002": list(gap)},            # 000003 没有官净
            stale_codes=["000002"],
        ))
        funds = es.earnings_funds(store)
        result = es.compute_monthly_earnings(store, funds, es.ledger_fingerprint(funds))
        assert result.gap_codes == frozenset({"000001"})
        assert result.payload["stale_codes"] == ["000002"]
        assert "000003" in result.payload["unavailable_codes"]

    def test_route_returns_payload_and_forwards_refresh(self, monkeypatch):
        from web.routes import api_routes

        seen = []
        monkeypatch.setattr(api_routes, "get_monthly_earnings_payload",
                            lambda store, force=False: seen.append(force) or {"state": "ready"})
        assert api_routes.api_portfolio_monthly_earnings(refresh=1, user="u", store=object()) == {"state": "ready"}
        assert api_routes.api_portfolio_monthly_earnings(refresh=0, user="u", store=object()) == {"state": "ready"}
        assert seen == [True, False]

    def test_history_endpoint_no_longer_enriches_or_leaks_stored_values(self, tmp_path):
        from web.services import snapshot_service as snap
        from web.services.api_service import get_portfolio_history_payload

        local = FakeStore([], root=tmp_path)
        snap._save_history([
            {"date": "2026-03-02", "market_val": 100, "total_cost": 100, "actual_daily_pnl": 5,
             "actual_pnl_basis": "official_ljjz_v1", "_earnings_persist_from": "2026-03-02"},
        ], local)
        payload = get_portfolio_history_payload(days=0, store=local)
        assert payload["days"] == 0 and len(payload["history"]) == 1
        point = payload["history"][0]
        assert point["date"] == "2026-03-02" and point["market_val"] == 100
        assert not {"actual_daily_pnl", "actual_pnl_basis", "_earnings_persist_from"} & point.keys()
        assert "earnings_degraded_codes" not in payload

    def test_dirty_rows_reach_the_fingerprint_and_fetch(self, store, fetch):
        store.funds.append({"code": "000003", "name": "脏行", "shares": "10", "created": "2026-03-02",
                            "history": [{"type": "buy", "date": 20260302, "shares": "10"}]})
        result = es.MonthlyEarningsTasks().read(store)["result"]
        assert "000003" in fetch[0]["codes"]
        assert "000003" in result["unavailable_codes"]
        assert result["months"][0]["status"] == "partial"


def test_only_verified_single_market_can_freeze_holiday(tmp_path, monkeypatch):
    from core.valuation import nav_alignment
    code = "990882"
    fund = _fund(code, 1000, [_buy("2026-04-01", 1000)], name="示例标普全球指数")
    store = FakeStore([fund], root=tmp_path)
    monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 4, 8))
    monkeypatch.setattr(es, "fetch_official_nav_records", lambda *a, **kw: OfficialNavFetch(
        records_by_code={code: _records(("2026-04-01", "1", {}), ("2026-04-02", "1.02", {}),
                                       ("2026-04-07", "1.04", {}))}))
    store.earnings_ledger_file.write_text(json.dumps({
        "schema": es._LEDGER_SCHEMA, "enabled_from": "2026-04-01", "days": {}}))
    cfg = {"mode": NAV_DAY_MODE_US_SAME}
    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, code, cfg)
    before = es.ledger_fingerprint([fund])
    es.compute_monthly_earnings(store, [fund], before)
    assert _ledger(store)["days"] == {"2026-04-02": "20.00"}
    cfg["single_us_market"] = True
    assert es.ledger_fingerprint([fund]) != before
    fund["name"] = "示例改名"
    es.compute_monthly_earnings(store, [fund], es.ledger_fingerprint([fund]))
    assert _ledger(store)["days"]["2026-04-03"] == "0.00"


def test_verified_us_index_carries_thanksgiving_without_losing_next_day(tmp_path, monkeypatch):
    from core.valuation.nav_alignment import single_us_market_mode

    # 使用已有的产品配置，交易、名称和净值全部虚构。
    code = "018966"
    fund = _fund(code, 1000, [_buy("2026-11-24", 1000)], created="2026-11-24")
    store = FakeStore([fund], root=tmp_path)
    monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 12, 1))
    records = _records(("2026-11-24", "1", {}), ("2026-11-25", "1.02", {}),
                       ("2026-11-27", "1.04", {}), ("2026-11-30", "1.05", {}))
    monkeypatch.setattr(es, "fetch_official_nav_records", lambda *a, **kw: OfficialNavFetch(
        records_by_code={code: records}))
    result = es.compute_monthly_earnings(store, [fund], es.ledger_fingerprint([fund]))
    month = next(row for row in result.payload["months"] if row["month"] == "2026-11")
    assert month["pnl"] == 50.0
    assert month["status"] == PERIOD_COMPLETE and not month["missing_dates"]
    assert single_us_market_mode(code) == NAV_DAY_MODE_US_SAME
    for multi_market in ("014002", "017730", "270023", "018229"):
        assert single_us_market_mode(multi_market) is None


def test_only_unit_nav_is_partial_and_cannot_freeze(store, fetch, monkeypatch):
    mutual = _fund("968998", 1000, [_buy("2026-03-02", 1000)], created="2026-03-02")
    nav = _nav(("2026-03-02", "1.00", {}), ("2026-03-03", "1.10", {}))
    raw = build_monthly_earnings(
        [_input(store.funds[0], nav), _input(mutual, OfficialNavSeries((), ()))],
        end_day=TODAY, unsettled_buys={"968998": date(2026, 3, 2)},
    )
    day = _day(raw, "2026-03-03")
    assert day["status"] == DAY_PARTIAL and day["missing_codes"] == ["968998"]
    assert day["pending_codes"] == ["968998"]
    store.funds.append(mutual)
    tasks = es.MonthlyEarningsTasks()
    result = tasks.read(store)["result"]
    assert result["nav_only_excluded_count"] == 0
    assert fetch[0]["codes"] == ["000001", "968998"]
    assert result["months"][0]["missing_codes"] == ["968998"]
    monkeypatch.setattr(es, "today_bjt", lambda: date(2026, 3, 12))
    records = NAV_RECORDS + _records(("2026-03-10", "1.40", {}), ("2026-03-11", "1.50", {}))
    monkeypatch.setattr(es, "fetch_official_nav_records", lambda *a, **k: OfficialNavFetch(
        records_by_code={"000001": records}))
    assert tasks.read(store, force=True)["state"] == es.STATE_READY
    assert _ledger(store)["days"] == {}
