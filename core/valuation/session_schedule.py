'Small, explicit exchange calendars: published early closes and full-day closures.。'
from __future__ import annotations

from datetime import date


_REGULAR_CLOSE_HHMM = {
    "cn": "1500",
    "hk": "1600",
    "us": "1600",
}

# HKEX securities-market holiday circulars (half-day trading days are listed on page 2):
#   2026: CT/075/25 (dated 2025-06-02)
#     https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2025/ce_SEHK_CT_075_2025.pdf
#   2027: CT/077/26 (dated 2026-06-01)
#     https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2026/ce_SEHK_CT_077_2026.pdf
# Both PDFs re-read 2026-10-18 (fetched 2026-10-17); the same circulars back _HK_FULL_CLOSE below.
_HK_EARLY_CLOSE_HHMM = {
    "20260216": "1200",  # Lunar New Year's Eve
    "20261224": "1200",  # Christmas Eve
    "20261231": "1200",  # New Year's Eve
    "20270205": "1200",  # Lunar New Year's Eve
    "20271224": "1200",  # Christmas Eve
    "20271231": "1200",  # New Year's Eve
}

# NYSE Holidays & Trading Hours (all times America/New_York):
# https://www.nyse.com/trade/hours-calendars (2028 added 2026-10-12 from the same page)
_US_EARLY_CLOSE_HHMM = {
    "20261127": "1300",  # day after Thanksgiving
    "20261224": "1300",  # Christmas Eve
    "20271126": "1300",  # day after Thanksgiving
    "20280703": "1300",  # day before Independence Day
    "20281124": "1300",  # day after Thanksgiving
}

_EARLY_CLOSE_HHMM = {
    "hk": _HK_EARLY_CLOSE_HHMM,
    "us": _US_EARLY_CLOSE_HHMM,
}


_US_FULL_CLOSE = {
    2024: frozenset({
        "20240101",  # New Year's Day
        "20240115",  # Martin Luther King, Jr. Day
        "20240219",  # Washington's Birthday
        "20240329",  # Good Friday
        "20240527",  # Memorial Day
        "20240619",  # Juneteenth National Independence Day
        "20240704",  # Independence Day
        "20240902",  # Labor Day
        "20241128",  # Thanksgiving Day
        "20241225",  # Christmas Day
    }),
    2025: frozenset({
        "20250101",  # New Year's Day
        "20250109",  # National Day of Mourning (President Carter)
        "20250120",  # Martin Luther King, Jr. Day
        "20250217",  # Washington's Birthday
        "20250418",  # Good Friday
        "20250526",  # Memorial Day
        "20250619",  # Juneteenth National Independence Day
        "20250704",  # Independence Day
        "20250901",  # Labor Day
        "20251127",  # Thanksgiving Day
        "20251225",  # Christmas Day
    }),
    2026: frozenset({
        "20260101",  # New Year's Day
        "20260119",  # Martin Luther King, Jr. Day
        "20260216",  # Washington's Birthday
        "20260403",  # Good Friday
        "20260525",  # Memorial Day
        "20260619",  # Juneteenth National Independence Day
        "20260703",  # Independence Day (observed)
        "20260907",  # Labor Day
        "20261126",  # Thanksgiving Day
        "20261225",  # Christmas Day
    }),
    2027: frozenset({
        "20270101",  # New Year's Day
        "20270118",  # Martin Luther King, Jr. Day
        "20270215",  # Washington's Birthday
        "20270326",  # Good Friday
        "20270531",  # Memorial Day
        "20270618",  # Juneteenth National Independence Day (observed)
        "20270705",  # Independence Day (observed)
        "20270906",  # Labor Day
        "20271125",  # Thanksgiving Day
        "20271224",  # Christmas Day (observed)
    }),
    2028: frozenset({
        "20280117",  # Martin Luther King, Jr. Day
        "20280221",  # Washington's Birthday
        "20280414",  # Good Friday
        "20280529",  # Memorial Day
        "20280619",  # Juneteenth National Independence Day
        "20280704",  # Independence Day
        "20280904",  # Labor Day
        "20281123",  # Thanksgiving Day
        "20281225",  # Christmas Day
    }),
}

# The three tables below list weekday full-day closures only (weekends are always closed and
# are left out even when the source lists them).  A year is either complete or absent: an absent
# year makes is_session_day() return None.  Used by the live market
# status (``monitor.market_times_from``) and by audit / shadow code; never by valuation or learning.
# For 2026, weekdays up to 2026-10-16 were also checked against the days HSI / Nikkei 225 / KOSPI
# actually traded (Yahoo Finance daily bars, fetched 2026-10-18): no difference in any table.
#
# HKEX securities-market full-day closures, verbatim from the holiday circulars cited above
# _HK_EARLY_CLOSE_HHMM (CT/075/25 for 2026, CT/077/26 for 2027; PDFs fetched 2026-10-17, re-read
# 2026-10-18), cross-checked weekday by weekday against the HKSAR Government general holidays
# feed https://www.1823.gov.hk/common/ical/en.json (fetched 2026-10-18; holidays falling on a
# Saturday such as 2026-04-04 / 2026-12-26 are not exchange weekday closures).  Since
# 2024-09-23 HKEX Severe Weather Trading keeps the securities market on the pre-determined
# calendar regardless of typhoon / black-rainstorm signals
# (https://www.hkex.com.hk/Services/Trading-hours-and-Severe-Weather-Arrangements/Severe-Weather-Arrangements/Overview?sc_lang=en,
# fetched 2026-10-17), so weather no longer adds unscheduled closures.  Half-days stay sessions.
_HK_FULL_CLOSE = {
    2026: frozenset({
        "20260101",  # The first day of January
        "20260217",  # Lunar New Year's Day
        "20260218",  # The second day of Lunar New Year
        "20260219",  # The third day of Lunar New Year
        "20260403",  # Good Friday
        "20260406",  # The day following Ching Ming Festival
        "20260407",  # The day following Easter Monday
        "20260501",  # Labour Day
        "20260525",  # The day following the Birthday of the Buddha
        "20260619",  # Tuen Ng Festival
        "20260701",  # HKSAR Establishment Day
        "20261001",  # National Day
        "20261019",  # The day following Chung Yeung Festival
        "20261225",  # Christmas Day
    }),
    2027: frozenset({
        "20270101",  # The first day of January
        "20270208",  # The third day of Lunar New Year
        "20270209",  # The fourth day of Lunar New Year
        "20270326",  # Good Friday
        "20270329",  # Easter Monday
        "20270405",  # Ching Ming Festival
        "20270513",  # The Birthday of the Buddha
        "20270609",  # Tuen Ng Festival
        "20270701",  # HKSAR Establishment Day
        "20270916",  # The day following the Chinese Mid-Autumn Festival
        "20271001",  # National Day
        "20271008",  # Chung Yeung Festival
        "20271227",  # The first weekday after Christmas Day
    }),
}

# JPX (TSE cash equities) market holidays, verbatim from
# https://www.jpx.co.jp/english/corporate/about-jpx/calendar/index.html (page "Update: Feb. 06,
# 2026", fetched 2026-10-18; it lists 2026 and 2027).  Includes the exchange-only year-end /
# year-start closures (Dec 31, Jan 2-3).  JPX has no half-day cash sessions.  Second source:
# exchange_calendars XTKS (PyPI 4.13.2 and GitHub master exchange_calendar_xtks.py, 2026-10-18)
# gives the identical weekday closures for both years.
_JP_FULL_CLOSE = {
    2026: frozenset({
        "20260101",  # New Year's Day
        "20260102",  # Market Holiday (year-start)
        "20260112",  # Coming of Age Day
        "20260211",  # National Foundation Day
        "20260223",  # Emperor's Birthday
        "20260320",  # Vernal Equinox
        "20260429",  # Showa Day
        "20260504",  # Greenery Day
        "20260505",  # Children's Day
        "20260506",  # Constitution Memorial Day (May 3) observed
        "20260720",  # Marine Day
        "20260811",  # Mountain Day
        "20260921",  # Respect for the Aged Day
        "20260922",  # Holiday (Act on National Holidays, Art. 3 para. 3)
        "20260923",  # Autumnal Equinox
        "20261012",  # Sports Day
        "20261103",  # Culture Day
        "20261123",  # Labor Thanksgiving Day
        "20261231",  # Market Holiday (year-end)
    }),
    2027: frozenset({
        "20270101",  # New Year's Day
        "20270111",  # Coming of Age Day
        "20270211",  # National Foundation Day
        "20270223",  # Emperor's Birthday
        "20270322",  # Vernal Equinox (Mar. 21) observed
        "20270429",  # Showa Day
        "20270503",  # Constitution Memorial Day
        "20270504",  # Greenery Day
        "20270505",  # Children's Day
        "20270719",  # Marine Day
        "20270811",  # Mountain Day
        "20270920",  # Respect for the Aged Day
        "20270923",  # Autumnal Equinox
        "20271011",  # Sports Day
        "20271103",  # Culture Day
        "20271123",  # Labor Thanksgiving Day
        "20271231",  # Market Holiday (year-end)
    }),
}

# KRX (KOSPI / KOSDAQ) market closing days, verbatim from the KRX holiday pages
#   https://global.krx.co.kr/contents/GLB/05/0501/0501110000/GLB0501110000.jsp  (English)
#   https://open.krx.co.kr/contents/MKD/01/0110/01100305/MKD01100305.jsp        (Korean, 휴장일)
# fetched 2026-10-18 through each page's own year query (search_bas_yy=YEAR, gridTp=KRX); both
# pages return the same dates.  The year selector defaults to the current year, but the same
# query already returns 2027 (16 days).  Korea can designate temporary holidays at short notice
# (e.g. 2025-01-27), so re-check against KRX when its December notice for the next year is out
# and patch ad-hoc closures like the NYSE table.  The first trading day of a year and the CSAT
# day only shift trading hours; they stay sessions.  Second source: exchange_calendars XKRX
# (GitHub master xkrx_holidays.py, commit 7062399f48 of 2026-06-05) agrees except Constitution
# Day (restored as a public holiday from 2026: 20260717, observed 20270719), which XKRX does not
# model; PyPI 4.13.2 additionally lacks 20260603 and 20270503.  KRX prevails.
_KR_FULL_CLOSE = {
    2026: frozenset({
        "20260101",  # New Year's Day (신정)
        "20260216",  # Seollal (설날)
        "20260217",  # Seollal
        "20260218",  # Seollal
        "20260302",  # Independence Movement Day, substitute (삼일절 대체휴일)
        "20260501",  # Labor Day (근로자의날)
        "20260505",  # Children's Day
        "20260525",  # Buddha's Birthday, substitute (석가탄신일 대체휴일)
        "20260603",  # Temporary holiday: local elections (임시공휴일)
        "20260717",  # Constitution Day (제헌절)
        "20260817",  # Liberation Day, substitute (광복절 대체휴일)
        "20260924",  # Chuseok (추석)
        "20260925",  # Chuseok
        "20261005",  # National Foundation Day, substitute (개천절 대체휴일)
        "20261009",  # Hangeul Day (한글날)
        "20261225",  # Christmas Day
        "20261231",  # Year-end closing (연말휴장일)
    }),
    2027: frozenset({
        "20270101",  # New Year's Day (신정)
        "20270208",  # Seollal (설날)
        "20270209",  # Seollal, substitute (설날 대체휴일)
        "20270301",  # Independence Movement Day (삼일절)
        "20270503",  # Labor Day, substitute (노동절 대체휴일)
        "20270505",  # Children's Day
        "20270513",  # Buddha's Birthday
        "20270719",  # Constitution Day, substitute (제헌절 대체휴일)
        "20270816",  # Liberation Day, substitute (광복절 대체휴일)
        "20270914",  # Chuseok (추석)
        "20270915",  # Chuseok
        "20270916",  # Chuseok
        "20271004",  # National Foundation Day, substitute (개천절 대체휴일)
        "20271011",  # Hangeul Day, substitute (한글날 대체휴일)
        "20271227",  # Christmas Day, substitute (성탄절 대체휴일)
        "20271231",  # Year-end closing (연말휴장일)
    }),
}


def _parse_session_date(session_date):
    """``(YYYYMMDD, date)`` for a parsable date (separators ignored), else ``None``."""
    compact = "".join(ch for ch in str(session_date or "") if ch.isdigit())[:8]
    if len(compact) != 8:
        return None
    try:
        day = date(int(compact[:4]), int(compact[4:6]), int(compact[6:8]))
    except ValueError:
        return None
    return compact, day


# 交易所常规连续交易时段(当地时间，左闭右开)。提前收盘日只截短收盘，不另设时段。
_REGULAR_SESSIONS = {
    "cn": (("0930", "1130"), ("1300", "1500")),
    "hk": (("0930", "1200"), ("1300", "1600")),
    "us": (("0930", "1600"),),
    "jp": (("0900", "1130"), ("1230", "1530")),   # 2024-11-05 起收盘延长到 15:30
}


def day_sessions(family: str, session_date: str) -> tuple:
    """当日交易时段 ``((开始, 结束), ...)``，按公布的提前收盘截短。不判断当日是否开市(见 `is_session_day`)。"""
    family_key = str(family or "").strip().lower()
    sessions = _REGULAR_SESSIONS.get(family_key, ())
    parsed = _parse_session_date(session_date)
    early = _EARLY_CLOSE_HHMM.get(family_key, {}).get(parsed[0]) if parsed else None
    if not early:
        return sessions
    return tuple((start, min(end, early)) for start, end in sessions if start < early)


def _session_day_from_table(full_close, session_date):
    parsed = _parse_session_date(session_date)
    if parsed is None:
        return None
    compact, day = parsed
    if day.weekday() >= 5:
        return False
    closures = full_close.get(day.year)
    if closures is None:
        return None
    return compact not in closures


def is_us_session_day(session_date: str):
    """Whether NYSE held a regular session on ``YYYYMMDD``.

    Returns ``True`` / ``False`` for weekdays inside a covered year, ``False`` for
    weekends, and ``None`` when the date is invalid or its year is not covered by
    ``_US_FULL_CLOSE`` (callers must treat ``None`` as "cannot tell", never as open).
    """
    return _session_day_from_table(_US_FULL_CLOSE, session_date)


def _full_close_table(family_key: str):
    # Looked up at call time so tests can monkeypatch the module-level tables.
    return {"hk": _HK_FULL_CLOSE, "jp": _JP_FULL_CLOSE, "kr": _KR_FULL_CLOSE}.get(family_key)


def is_session_day(family: str, session_date: str):
    """Whether exchange ``family`` (``us`` / ``hk`` / ``jp`` / ``kr``) held a session on ``YYYYMMDD``.

    ``us`` delegates to :func:`is_us_session_day`.  Published half-days are sessions
    (``True``); weekends are ``False``.  ``None`` means "cannot tell": an invalid
    date, an unknown family, or a year the exchange table does not cover.  Callers
    must never treat ``None`` as open.
    """
    family_key = str(family or "").strip().lower()
    if family_key == "us":
        return is_us_session_day(session_date)
    full_close = _full_close_table(family_key)
    if full_close is None:
        return None
    return _session_day_from_table(full_close, session_date)


def is_hk_session_day(session_date: str):
    """HKEX shorthand for ``is_session_day("hk", session_date)``."""
    return is_session_day("hk", session_date)


def session_close_hhmm(family: str, session_date: str) -> str:
    """Return the published close for ``family``/``YYYYMMDD``.

    Invalid or uncovered dates use the regular close.  That conservative
    fallback is intentional: the 0B collector may record a few hours late, but
    never gains evidence by assuming an unverified early close.
    """
    family_key = str(family or "").strip().lower()
    regular = _REGULAR_CLOSE_HHMM.get(family_key, "")
    if not regular:
        return ""
    compact = "".join(ch for ch in str(session_date or "") if ch.isdigit())[:8]
    if len(compact) != 8:
        return regular
    return _EARLY_CLOSE_HHMM.get(family_key, {}).get(compact, regular)
