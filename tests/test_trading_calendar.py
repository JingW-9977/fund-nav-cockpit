"""core.trading_calendar:A 股交易所交易日 = 周一~周五 − 交易所独有休市日 − 政府节假日。

钉住交易所独有休市日表(chinese_calendar 判政府工作日、沪深却休市的 8 天)及其连带消费方:
regions 顺延、calendar_service 卖出成交日、monthly_earnings 应有净值日与缺口确认、official_sanity 间隔。
"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import chinese_calendar
import pytest

from core import monthly_earnings, trading_calendar
from core.trading_calendar import exchange_only_closure, is_trading_day
from core.valuation import official_sanity, regions
from web.services.calendar_service import find_workday_payload

# 2004-01-02 ~ 2026-12-31 与 exchange_calendars 4.13.2 XSHG 逐日比对得到的全部交易所独有休市日。
EXCHANGE_ONLY_GOLDEN = frozenset({
    date(2004, 1, 19), date(2004, 1, 20), date(2004, 1, 21),
    date(2005, 2, 7), date(2005, 2, 8),
    date(2006, 1, 26), date(2006, 1, 27),
    date(2024, 2, 9),
})


@pytest.mark.parametrize("day", sorted(EXCHANGE_ONLY_GOLDEN))
def test_exchange_only_closures_are_not_trading_days(day):
    assert day.weekday() < 5
    assert chinese_calendar.is_workday(day) is True  # 上游认作政府工作日,所以必须补表
    assert exchange_only_closure(day) is True
    assert is_trading_day(day) is False


def test_exchange_only_table_matches_golden():
    assert trading_calendar._EXCHANGE_ONLY_CLOSURES == EXCHANGE_ONLY_GOLDEN


def test_golden_list_is_the_only_gap_between_upstream_and_exchange_calendar():
    """2004~2026 内「上游判工作日的周一~周五,但 is_trading_day=False」恰好就是这 8 天。"""
    found = set()
    day = date(2004, 1, 1)
    while day <= date(2026, 12, 31):
        if day.weekday() < 5 and chinese_calendar.is_workday(day) and not is_trading_day(day):
            found.add(day)
        day += timedelta(days=1)
    assert found == EXCHANGE_ONLY_GOLDEN


@pytest.mark.parametrize("day", [
    date(2024, 2, 8), date(2024, 2, 19),   # 2024-02-09 两侧
    date(2005, 2, 4), date(2006, 1, 25),
])
def test_neighbours_stay_trading_days(day):
    assert exchange_only_closure(day) is False
    assert is_trading_day(day) is True


def test_weekend_and_makeup_weekend_are_closed():
    assert is_trading_day(date(2026, 2, 14)) is False  # 春节调休补班周六:政府工作日,交易所休市
    assert is_trading_day(date(2026, 6, 6)) is False


def test_datetime_input_is_accepted():
    assert is_trading_day(datetime(2024, 2, 9, 10, 30)) is False
    assert is_trading_day(datetime(2024, 2, 8, 10, 30)) is True


@pytest.mark.usefixtures("cn_calendar_coverage_2026")
def test_uncovered_year_still_raises_and_weekend_still_false():
    with pytest.raises(NotImplementedError):
        is_trading_day(date(2027, 1, 4))
    assert is_trading_day(date(2027, 1, 2)) is False  # 周末不必查上游


def test_2027_is_covered_by_the_pinned_upstream_release():
    """T34:chinese-calendar 1.12.1 起 2027 由上游覆盖,不靠覆盖层。"""
    coverage = trading_calendar.calendar_coverage()
    assert coverage["upstream_max"] >= 2027 and coverage["effective_max"] >= 2027
    assert 2027 not in coverage["overlay_years"] and coverage["overlay_invalid"] == []
    assert is_trading_day(date(2027, 1, 1)) is False       # 元旦(周五)
    assert is_trading_day(date(2027, 1, 4)) is True
    assert is_trading_day(date(2027, 2, 5)) is False       # 春节首日(周五)
    assert is_trading_day(date(2027, 2, 12)) is False
    assert is_trading_day(date(2027, 2, 14)) is False      # 春节调休补班的周日:政府工作日,交易所休市
    assert is_trading_day(date(2027, 2, 15)) is True
    assert is_trading_day(date(2027, 10, 7)) is False and is_trading_day(date(2027, 10, 8)) is True


def test_year_end_and_spring_festival_sessions_map_into_2027():
    """跨年与 2027 春节的净值日映射不再因为缺日历而失败。"""
    from core.valuation import nav_alignment

    assert regions.same_or_next_china_workday_yyyymmdd("20261231") == "20261231"
    assert regions.next_china_workday_yyyymmdd("20261231") == "20270104"
    assert regions.same_or_next_china_workday_yyyymmdd("20270101") == "20270104"
    for session in ("20270205", "20270208", "20270212"):
        assert nav_alignment.us_session_nav_date(session, nav_alignment.NAV_DAY_MODE_US_SAME) == "20270215"
    assert nav_alignment.us_session_nav_date("20270204", nav_alignment.NAV_DAY_MODE_US_NEXT) == "20270215"


# ---- 连带消费方 ----

def test_regions_next_china_workday_skips_exchange_only_closure():
    assert regions.next_china_workday_yyyymmdd("20240208") == "20240219"
    assert regions.same_or_next_china_workday_yyyymmdd("20240209") == "20240219"


def test_calendar_service_find_workday_skips_exchange_only_closure():
    after_close = find_workday_payload("2024-02-08", 1)
    assert after_close["date"] == "2024-02-19"
    assert after_close["fallback"] is False
    same_day = find_workday_payload("2024-02-09", 0)
    assert same_day["date"] == "2024-02-19"
    assert same_day["fallback"] is False


def test_monthly_earnings_expected_nav_days_exclude_exchange_only_closure():
    days = monthly_earnings._expected_nav_days(date(2024, 2, 5), date(2024, 2, 23))
    assert date(2024, 2, 9) not in days
    assert date(2024, 2, 8) in days and date(2024, 2, 19) in days


def test_monthly_earnings_gap_over_exchange_only_closure_is_confirmed():
    """非美股基金 02-08 官净后到 02-16 都是已确认休市日,可承接上一笔官净。"""
    fund = SimpleNamespace(us_nav_day_mode=None)
    assert monthly_earnings._gap_is_confirmed_closure(fund, date(2024, 2, 8), date(2024, 2, 16)) is True
    # 02-19 开市:缺口跨到开市日就不是已确认休市
    assert monthly_earnings._gap_is_confirmed_closure(fund, date(2024, 2, 8), date(2024, 2, 19)) is False


def test_official_sanity_gap_trading_days_skips_exchange_only_closure():
    assert official_sanity.gap_trading_days("20240208", "20240219") == 1
