"""交易所全休 / 半日表：不变式、is_session_day 语义，以及与 exchange_calendars 的离线交叉核验。

下方 `_X*` 字面量是 exchange_calendars 的派生结果，冻结在测试里，测试不联网、项目也不引入该依赖。
生成：2026-10-18，临时 venv 中的 exchange_calendars 4.13.2（PyPI）：

    cal = exchange_calendars.get_calendar(CODE, start=..., end=...)
    closed = [d for d in pandas.bdate_range(f"{y}-01-01", f"{y}-12-31") if d not in set(cal.sessions)]
    early = {d: cal.session_close(d).tz_convert(cal.tz).strftime("%H%M") for d in cal.early_closes}

XKRX 另用 GitHub master 的 xkrx_holidays.py（commit 7062399f48，2026-06-05，比 PyPI 4.13.2 新）。
XTKS / XHKG 的 GitHub master 与 4.13.2 结果相同。
"""
from datetime import date, timedelta

import pytest

from core.valuation import session_schedule as ss


_XNYS_FULL_CLOSE = {
    2024: frozenset({
        "20240101", "20240115", "20240219", "20240329", "20240527",
        "20240619", "20240704", "20240902", "20241128", "20241225",
    }),
    2025: frozenset({
        "20250101", "20250109", "20250120", "20250217", "20250418",
        "20250526", "20250619", "20250704", "20250901", "20251127",
        "20251225",
    }),
    2026: frozenset({
        "20260101", "20260119", "20260216", "20260403", "20260525",
        "20260619", "20260703", "20260907", "20261126", "20261225",
    }),
    2027: frozenset({
        "20270101", "20270118", "20270215", "20270326", "20270531",
        "20270618", "20270705", "20270906", "20271125", "20271224",
    }),
    2028: frozenset({
        "20280117", "20280221", "20280414", "20280529", "20280619",
        "20280704", "20280904", "20281123", "20281225",
    }),
}
# 只取 2026–2028：_US_EARLY_CLOSE_HHMM 从 2026 起维护。2024/2025 的半日盘（XNYS 给出 0703 /
# 感恩节次日 / 1224）有意不补 —— 那两年的全休表只为收益日历确认历史缺口而保留，
# session_close_hhmm 只服务实时 / 0B 采集，行为保持不变。
_XNYS_EARLY_CLOSE_2026_2028 = {
    "20261127": "1300", "20261224": "1300", "20271126": "1300", "20280703": "1300", "20281124": "1300",
}
_XHKG_FULL_CLOSE = {
    2026: frozenset({
        "20260101", "20260217", "20260218", "20260219", "20260403",
        "20260406", "20260407", "20260501", "20260525", "20260619",
        "20260701", "20261001", "20261019", "20261225",
    }),
    2027: frozenset({
        "20270101", "20270208", "20270209", "20270326", "20270329",
        "20270405", "20270513", "20270609", "20270701", "20270916",
        "20271001", "20271008", "20271227",
    }),
}
_XHKG_EARLY_CLOSE = {
    "20260216": "1200", "20261224": "1200", "20261231": "1200",
    "20270205": "1200", "20271224": "1200", "20271231": "1200",
}
_XTKS_FULL_CLOSE = {
    2026: frozenset({
        "20260101", "20260102", "20260112", "20260211", "20260223",
        "20260320", "20260429", "20260504", "20260505", "20260506",
        "20260720", "20260811", "20260921", "20260922", "20260923",
        "20261012", "20261103", "20261123", "20261231",
    }),
    2027: frozenset({
        "20270101", "20270111", "20270211", "20270223", "20270322",
        "20270429", "20270503", "20270504", "20270505", "20270719",
        "20270811", "20270920", "20270923", "20271011", "20271103",
        "20271123", "20271231",
    }),
}
_XKRX_MASTER_FULL_CLOSE = {
    2026: frozenset({
        "20260101", "20260216", "20260217", "20260218", "20260302",
        "20260501", "20260505", "20260525", "20260603", "20260817",
        "20260924", "20260925", "20261005", "20261009", "20261225",
        "20261231",
    }),
    2027: frozenset({
        "20270101", "20270208", "20270209", "20270301", "20270503",
        "20270505", "20270513", "20270816", "20270914", "20270915",
        "20270916", "20271004", "20271011", "20271227", "20271231",
    }),
}
# KRX 官方表比 XKRX 多出的只有制宪节（2026 起恢复为公休日；2027-07-17 逢周六，补休 07-19）。
_KRX_ONLY_CONSTITUTION_DAY = {2026: {"20260717"}, 2027: {"20270719"}}

_FULL_CLOSE_TABLES = {
    "us": ss._US_FULL_CLOSE,
    "hk": ss._HK_FULL_CLOSE,
    "jp": ss._JP_FULL_CLOSE,
    "kr": ss._KR_FULL_CLOSE,
}
_EARLY_CLOSE_TABLES = {
    "us": ss._US_EARLY_CLOSE_HHMM,
    "hk": ss._HK_EARLY_CLOSE_HHMM,
}
# 每年工作日全休天数的合理区间（超出多半是录入错误：漏行、重复年、把周末也抄进来）。
_PLAUSIBLE_WEEKDAY_CLOSURES = {"us": (9, 11), "hk": (12, 15), "jp": (14, 21), "kr": (12, 19)}


def _parse(ymd):
    return date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))


@pytest.mark.parametrize("family", sorted(_FULL_CLOSE_TABLES))
def test_full_closures_are_weekdays_of_their_own_year(family):
    table = _FULL_CLOSE_TABLES[family]
    assert table, family
    for year, days in table.items():
        assert isinstance(days, frozenset), (family, year)
        for ymd in days:
            assert len(ymd) == 8 and ymd.isdigit(), (family, ymd)
            day = _parse(ymd)
            assert day.year == year, (family, year, ymd)
            assert day.weekday() < 5, (family, ymd)


@pytest.mark.parametrize("family", sorted(_FULL_CLOSE_TABLES))
def test_full_close_counts_per_year_are_plausible(family):
    low, high = _PLAUSIBLE_WEEKDAY_CLOSURES[family]
    for year, days in _FULL_CLOSE_TABLES[family].items():
        assert low <= len(days) <= high, (family, year, len(days))


@pytest.mark.parametrize("family", sorted(_EARLY_CLOSE_TABLES))
def test_half_days_are_sessions_never_full_closures(family):
    full = _FULL_CLOSE_TABLES[family]
    for ymd, hhmm in _EARLY_CLOSE_TABLES[family].items():
        day = _parse(ymd)
        assert day.weekday() < 5, (family, ymd)
        assert hhmm < ss._REGULAR_CLOSE_HHMM[family], (family, ymd, hhmm)
        assert day.year in full, (family, ymd)
        assert ymd not in full[day.year], (family, ymd)
        assert ss.is_session_day(family, ymd) is True, (family, ymd)


def test_half_day_years_match_full_close_years():
    hk_early_years = {int(ymd[:4]) for ymd in ss._HK_EARLY_CLOSE_HHMM}
    assert hk_early_years == set(ss._HK_FULL_CLOSE)
    # NYSE 全休表多留 2024/2025 历史年（收益日历用），半日表从 2026 起：两表在 2026 之后逐年一致。
    us_early_years = {int(ymd[:4]) for ymd in ss._US_EARLY_CLOSE_HHMM}
    assert us_early_years == {year for year in ss._US_FULL_CLOSE if year >= min(us_early_years)}
    # 日韩没有半日市表；全休表年份必须成对覆盖（同一批来源，同一维护节奏）。
    assert set(ss._JP_FULL_CLOSE) == set(ss._KR_FULL_CLOSE) == set(ss._HK_FULL_CLOSE) == {2026, 2027}


def test_xnys_2024_2028_matches_us_tables():
    assert {year: set(days) for year, days in ss._US_FULL_CLOSE.items()} == {
        year: set(days) for year, days in _XNYS_FULL_CLOSE.items()
    }
    assert ss._US_EARLY_CLOSE_HHMM == _XNYS_EARLY_CLOSE_2026_2028


def test_xhkg_2026_2027_matches_hk_tables():
    assert {year: set(days) for year, days in ss._HK_FULL_CLOSE.items()} == {
        year: set(days) for year, days in _XHKG_FULL_CLOSE.items()
    }
    assert ss._HK_EARLY_CLOSE_HHMM == _XHKG_EARLY_CLOSE


def test_xtks_2026_2027_matches_jpx_table():
    assert {year: set(days) for year, days in ss._JP_FULL_CLOSE.items()} == {
        year: set(days) for year, days in _XTKS_FULL_CLOSE.items()
    }


def test_xkrx_master_differs_from_krx_table_only_by_constitution_day():
    assert set(ss._KR_FULL_CLOSE) == set(_XKRX_MASTER_FULL_CLOSE)
    for year, days in ss._KR_FULL_CLOSE.items():
        assert set(days) - _XKRX_MASTER_FULL_CLOSE[year] == _KRX_ONLY_CONSTITUTION_DAY[year], year
        assert _XKRX_MASTER_FULL_CLOSE[year] - set(days) == set(), year


def test_is_session_day_hk_semantics():
    assert ss.is_session_day("hk", "20261019") is False     # 重阳节翌日，港股休、A 股开
    assert ss.is_session_day("HK", "2026-10-19") is False
    assert ss.is_session_day("hk", "20261020") is True
    assert ss.is_session_day("hk", "20261224") is True      # 半日市照样算开市
    assert ss.is_session_day("hk", "20260216") is True
    assert ss.is_session_day("hk", "20261017") is False     # 周六
    assert ss.is_session_day("hk", "20270927") is True
    assert ss.is_session_day("hk", "20280103") is None      # 2028 未覆盖
    assert ss.is_session_day("hk", "20280101") is False     # 未覆盖年份的周末仍是 False
    assert ss.is_session_day("hk", "bad") is None
    assert ss.is_session_day("hk", "20261332") is None
    for ymd in ("20261019", "20261224", "20261017", "20280103", "bad"):
        assert ss.is_hk_session_day(ymd) is ss.is_session_day("hk", ymd), ymd


def test_is_session_day_jp_kr_holidays():
    for ymd in ("20261103", "20261123", "20260922", "20261231", "20270104"):
        expected = ymd == "20270104"                         # 2027-01-04 周一为新年首个交易日
        assert ss.is_session_day("jp", ymd) is expected, ymd
    for ymd in ("20260603", "20260717", "20261009", "20261231", "20270719"):
        assert ss.is_session_day("kr", ymd) is False, ymd
    assert ss.is_session_day("kr", "20261020") is True
    assert ss.is_session_day("jp", "20261020") is True
    assert ss.is_session_day("jp", "20280104") is None
    assert ss.is_session_day("kr", "20280104") is None


def test_is_session_day_unknown_family_is_none():
    for family in ("cn", "", None, "xx"):
        assert ss.is_session_day(family, "20261020") is None, family


def test_is_session_day_us_delegates_to_is_us_session_day():
    day = date(2023, 12, 25)
    while day <= date(2029, 1, 10):
        ymd = day.strftime("%Y%m%d")
        assert ss.is_session_day("us", ymd) is ss.is_us_session_day(ymd), ymd
        day += timedelta(days=1)
    assert ss.is_session_day("US", "20261126") is False
    assert ss.is_session_day("us", "20261127") is True      # NYSE 半日盘
    assert ss.is_session_day("us", "20290102") is None


def test_tables_are_read_at_call_time(monkeypatch):
    """conftest 夹具靠 monkeypatch 模块级表来固定覆盖范围，委托链不能缓存旧表。"""
    monkeypatch.setattr(ss, "_US_FULL_CLOSE", {
        year: days for year, days in ss._US_FULL_CLOSE.items() if year <= 2027
    })
    monkeypatch.setattr(ss, "_HK_FULL_CLOSE", {2026: ss._HK_FULL_CLOSE[2026]})
    assert ss.is_us_session_day("20280103") is None
    assert ss.is_session_day("us", "20280103") is None
    assert ss.is_hk_session_day("20270104") is None
    assert ss.is_hk_session_day("20261019") is False
