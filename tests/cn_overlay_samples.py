"""合成的中国日历覆盖层样本(只供测试,不是真实国务院安排)。

用来验证 core/cn_calendar_overlay 机制本身,以及「次年覆盖层填数后既有测试不必再改」:
tests/conftest.py 在环境变量 FC_TEST_CN_OVERLAY_SYNTHETIC=1 时于收集前调用
``install_synthetic_next_year_overlay``。年份总取上游覆盖年份的次年,上游升级后依然连续合法。
"""
from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

SYNTHETIC_SOURCE = "https://www.gov.cn/zhengce/synthetic-test-only.htm"


def synthetic_off_days(year: int) -> list[date]:
    """合成放假日:元旦、2 月 8~12 日、5 月 3~5 日、10 月 1~7 日(周末照列,与 holiday-cn 同)。"""
    days = [date(year, 1, 1)]
    days += [date(year, 2, d) for d in range(8, 13)]
    days += [date(year, 5, d) for d in range(3, 6)]
    days += [date(year, 10, d) for d in range(1, 8)]
    return days


def synthetic_makeup_day(year: int) -> date:
    """合成调休补班日:2 月 20 日起的第一个周六(政府工作日,交易所仍休市)。"""
    day = date(year, 2, 20)
    while day.weekday() != 5:
        day += timedelta(days=1)
    return day


def synthetic_overlay_entry(year: int) -> dict:
    """结构合法的单年覆盖层条目。"""
    days = {day.isoformat(): True for day in synthetic_off_days(year)}
    days[synthetic_makeup_day(year).isoformat()] = False
    return {
        "source": SYNTHETIC_SOURCE,
        "published": f"{year - 1}-11-04",
        "complete": True,
        "days": days,
    }


def install_synthetic_next_year_overlay() -> int:
    """把合成条目装进上游覆盖年份的次年(替换整个 OVERLAY_YEARS),返回该年份。"""
    from core import cn_calendar_overlay, trading_calendar

    year = trading_calendar.calendar_coverage()["upstream_max"] + 1
    cn_calendar_overlay.OVERLAY_YEARS = {year: synthetic_overlay_entry(year)}
    return year


def committed_overlay_years() -> dict:
    """从源码文件重新加载 core/cn_calendar_overlay.py 的 OVERLAY_YEARS(不受进程内注入 / monkeypatch 影响)。

    与「真实子进程探测」的结果对照时用:子进程只看得到仓库里的源码数据。
    """
    path = Path(__file__).resolve().parents[1] / "core" / "cn_calendar_overlay.py"
    spec = importlib.util.spec_from_file_location("_committed_cn_calendar_overlay", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OVERLAY_YEARS
