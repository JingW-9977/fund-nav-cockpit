"""A 股交易日判定(v1.8.11 起 core 层单一真源)。

A 股【交易所】交易日 = 周一~周五 − 交易所独有休市日 − 政府节假日,按以下顺序判:

1. 周末一律休市:调休补班的周六/周日 ``is_workday=True`` 但交易所休市(与
   web/services/calendar_service 同口径,该模块委托到这里;codex v1.6.53 P1 教训:不能直接用
   ``chinese_calendar.find_workday``)。
2. ``_EXCHANGE_ONLY_CLOSURES``:政府工作日但沪深交易所休市的日子(春节前额外休市),
   chinese_calendar 不收录,本模块逐日补表;必须先于上游判断,否则补表无效。
3. 政府工作日:``chinese_calendar.is_workday``(保持模块属性调用 —— tests/conftest 的覆盖夹具
   monkeypatch 这个属性)。上游超出覆盖年份抛 NotImplementedError 时,只有该年在
   ``core/cn_calendar_overlay.OVERLAY_YEARS`` 中合法且与上游覆盖年份逐年连续才查覆盖层;
   否则照抛 NotImplementedError(fail-closed)。上游覆盖的年份一律以上游为准。

本模块不吞 NotImplementedError,由调用方自行降级(regions.next_china_workday_yyyymmdd 降级
weekend-only,calendar_service 降级 _fallback_find_workday 并标 fallback=true)。
``calendar_coverage()`` 报告上游 / 覆盖层 / 有效覆盖年限,verify_all 步骤 0 与
scripts/refresh_calendar.py 在子进程里调用它做覆盖探测;年度核验见 scripts/calendar_audit.py。
热路径只做内存查表,不联网。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import urlsplit

import chinese_calendar

from core import cn_calendar_overlay

# 政府工作日(chinese_calendar.is_workday=True)但沪深交易所休市的周一~周五。上游只收录政府节假日,
# 不含交易所在春节前另行安排的休市日。2004-01-02 ~ 2026-12-31 与 exchange_calendars 4.13.2 XSHG
# 逐日程序化比对(2026-10-17):XSHG 休市而上游判工作日的恰好是下面 8 天,反向(上游判休、XSHG 开市)
# 0 天。以后年度出现新的交易所独有休市日,由 scripts/calendar_audit.py --cn <年>(SZSE 月表)发现后补入。
_EXCHANGE_ONLY_CLOSURES = frozenset({
    # 2004 春节前:仅 exchange_calendars XSHG 单一来源(SZSE monthList 不提供 2004 年数据,返回空)。
    date(2004, 1, 19),
    date(2004, 1, 20),
    date(2004, 1, 21),
    # 2005 春节前:SZSE monthList month=2005-2 jybz="0"(2026-10-17 取)+ XSHG。
    date(2005, 2, 7),
    date(2005, 2, 8),
    # 2006 春节前:SZSE monthList month=2006-1 jybz="0"(2026-10-17 取)+ XSHG。
    date(2006, 1, 26),
    date(2006, 1, 27),

    date(2024, 2, 9),
})

_OVERLAY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OVERLAY_SOURCE_HOSTS = frozenset({"www.gov.cn", "gov.cn"})


def _as_date(d) -> date:
    return d.date() if isinstance(d, datetime) else d


def exchange_only_closure(d: date) -> bool:
    """d 是否交易所独有休市日(政府工作日但沪深休市)。"""
    return _as_date(d) in _EXCHANGE_ONLY_CLOSURES


# 热路径缓存(12 月起次年日期会反复走「上游抛 NotImplementedError → 查覆盖层」):按对象身份缓存,
# 上游数据表或 OVERLAY_YEARS 被整体替换(升级 / 测试 monkeypatch)即重算。OVERLAY_YEARS 只能整体替换,
# 不要原地增删条目。
_UPSTREAM_MAX_CACHE: tuple | None = None
_OVERLAY_STATE_CACHE: tuple | None = None


def _upstream_max_year() -> int:
    """已装 chinese_calendar 数据覆盖的最后一年(与上游 _validate_date 同口径)。"""
    global _UPSTREAM_MAX_CACHE
    holidays = chinese_calendar.constants.holidays
    cached = _UPSTREAM_MAX_CACHE
    if cached is not None and cached[0] is holidays:
        return cached[1]
    upstream_max = max(day.year for day in holidays)
    _UPSTREAM_MAX_CACHE = (holidays, upstream_max)
    return upstream_max


def _parse_iso_day(value) -> date | None:
    if not isinstance(value, str) or not _OVERLAY_DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _overlay_entry_problems(year, entry) -> list[str]:
    """单年覆盖层条目的结构问题;空列表 = 合法。"""
    if isinstance(year, bool) or not isinstance(year, int):
        return [f"年份键 {year!r} 须为 int"]
    if not isinstance(entry, dict):
        return [f"{year}: 条目须为 dict"]
    problems = []
    source = entry.get("source")
    host = urlsplit(source).hostname if isinstance(source, str) else None
    if not (isinstance(source, str) and source.startswith("https://") and host in _OVERLAY_SOURCE_HOSTS):
        problems.append(f"{year}: source 须为 https://www.gov.cn/ 国务院办公厅通知原文 URL")
    published = _parse_iso_day(entry.get("published"))
    if published is None or published.year not in (year - 1, year):
        problems.append(f"{year}: published 须为 {year - 1} 或 {year} 年内的 YYYY-MM-DD 通知落款日")
    if entry.get("complete") is not True:
        problems.append(f"{year}: complete 须为 True(整年逐日录入完毕)")
    days = entry.get("days")
    if not isinstance(days, dict) or not days:
        problems.append(f"{year}: days 须为非空 dict(日期 -> isOffDay)")
        return problems
    off_days = 0
    for key, is_off in days.items():
        day = _parse_iso_day(key)
        if day is None:
            problems.append(f"{year}: 日期键 {key!r} 须为合法 YYYY-MM-DD")
            continue
        if day.year != year:
            problems.append(f"{year}: {key} 不在该年内")
        if not isinstance(is_off, bool):
            problems.append(f"{year}: {key} 的 isOffDay 须为 bool")
        elif is_off:
            off_days += 1
    if not off_days:
        problems.append(f"{year}: days 中没有任何 isOffDay=True 的放假日")
    return problems


def _overlay_state(upstream_max: int):
    """返回 (生效年份 -> days 表, 不合法原因列表, 已被上游覆盖的合法年份)。

    只有与上游覆盖年份逐年连续(upstream_max+1, +2, ...)的合法条目才生效;断档之后的合法条目
    记为不合法(不连续),与结构问题一起报告。
    """
    overlay = cn_calendar_overlay.OVERLAY_YEARS
    if not isinstance(overlay, dict):
        return {}, ["OVERLAY_YEARS 须为 dict"], []
    invalid: list[str] = []
    valid: dict[int, dict] = {}
    for year, entry in overlay.items():
        problems = _overlay_entry_problems(year, entry)
        if problems:
            invalid.extend(problems)
        else:
            valid[year] = entry
    effective: dict[int, dict] = {}
    year = upstream_max + 1
    while year in valid:
        effective[year] = valid[year]["days"]
        year += 1
    for orphan in sorted(y for y in valid if y > upstream_max and y not in effective):
        invalid.append(
            f"{orphan}: 与上游覆盖年份不连续(上游覆盖到 {upstream_max},覆盖层须从 "
            f"{upstream_max + 1} 起逐年连续)"
        )
    superseded = sorted(y for y in valid if y <= upstream_max)
    return effective, invalid, superseded


def _cached_overlay_state(upstream_max: int):
    global _OVERLAY_STATE_CACHE
    overlay = cn_calendar_overlay.OVERLAY_YEARS
    cached = _OVERLAY_STATE_CACHE
    if cached is not None and cached[0] is overlay and cached[1] == upstream_max:
        return cached[2]
    state = _overlay_state(upstream_max)
    _OVERLAY_STATE_CACHE = (overlay, upstream_max, state)
    return state


def _overlay_days(year: int) -> dict | None:
    """year 在覆盖层生效时返回其 days 表(日期 -> isOffDay),否则 None(调用方按未覆盖处理)。"""
    effective, _invalid, _superseded = _cached_overlay_state(_upstream_max_year())
    return effective.get(year)


def overlay_days_workday(days: dict, d: date) -> bool:
    """按 holiday-cn 口径的 days 表判政府工作日:列为放假 → False,列为补班 → True,未列出 → 周一~周五。"""
    day = _as_date(d)
    is_off = days.get(day.isoformat())
    if is_off is None:
        return day.weekday() < 5
    return not is_off


def calendar_coverage() -> dict:
    """中国交易日历覆盖年限:上游、覆盖层与合计有效覆盖。

    ``upstream_max``      已装 chinese_calendar 覆盖的最后一年;
    ``effective_max``     上游 + 生效覆盖层的最后一年(覆盖门禁看这个);
    ``overlay_years``     生效的覆盖层年份(升序);
    ``overlay_invalid``   覆盖层不合法 / 不连续的原因(非空即门禁 FAIL,运行时 fail-closed);
    ``overlay_superseded`` 已被上游覆盖、核对一致后应删除的覆盖层年份。
    """
    upstream_max = _upstream_max_year()
    effective, invalid, superseded = _overlay_state(upstream_max)
    overlay_years = sorted(effective)
    return {
        "upstream_max": upstream_max,
        "effective_max": overlay_years[-1] if overlay_years else upstream_max,
        "overlay_years": overlay_years,
        "overlay_invalid": invalid,
        "overlay_superseded": superseded,
    }


def government_workday(d: date) -> bool:
    """d 是否政府工作日(含调休补班周末;不含交易所口径)。

    上游覆盖的年份只看上游;上游抛 NotImplementedError 时查生效覆盖层,都未覆盖照抛。
    交易日判定请用 :func:`is_trading_day`;本函数供其内部与年度核验 / 一致性测试使用。
    """
    try:
        return chinese_calendar.is_workday(d)
    except NotImplementedError:
        days = _overlay_days(_as_date(d).year)
        if days is None:
            raise
        return overlay_days_workday(days, d)


def is_trading_day(d: date) -> bool:
    """d 是否 A 股【交易所】交易日。

    上游与覆盖层都未覆盖 d 所在年份时抛 NotImplementedError(周末仍直接返回 False)。
    """
    if d.weekday() >= 5:
        return False
    if exchange_only_closure(d):
        return False
    return government_workday(d)
