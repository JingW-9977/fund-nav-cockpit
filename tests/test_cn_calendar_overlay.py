"""core/cn_calendar_overlay 中国日历覆盖层(Plan B)机制 + 真实数据守护。

机制:只在上游 chinese_calendar 抛 NotImplementedError 的年份查覆盖层;条目须合法(gov.cn 来源、
complete、days 非空且在该年内)且与上游覆盖年份逐年连续,否则照抛(fail-closed)并在
calendar_coverage()['overlay_invalid'] 报原因。上游覆盖某年后以上游为准。
机制用例用合成条目(tests/cn_overlay_samples),年份总取「上游覆盖年份的次年」,上游升级后依然成立。
真实数据守护:OVERLAY_YEARS 的每一年都须与入库的 holiday-cn 夹具逐日相等;已被上游覆盖的年份须与上游
逐日一致(不一致 → 核对 gov.cn 后删除覆盖层条目)。
"""
import copy
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import chinese_calendar
import pytest

from core import cn_calendar_overlay, trading_calendar
from core.trading_calendar import calendar_coverage, government_workday, is_trading_day
from scripts.calendar_audit import load_holiday_cn
from tests.cn_overlay_samples import (
    SYNTHETIC_SOURCE,
    committed_overlay_years,
    synthetic_makeup_day,
    synthetic_off_days,
    synthetic_overlay_entry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOLIDAY_CN_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "holiday_cn"
UPSTREAM_MAX = trading_calendar._upstream_max_year()
NEXT_YEAR = UPSTREAM_MAX + 1
# 仓库源码里的真实覆盖层(不受注入 / monkeypatch 影响),真实数据守护用例只看它。
COMMITTED = committed_overlay_years()


def _first_weekday(year, month, day, *, skip=()):
    current = date(year, month, day)
    while current.weekday() >= 5 or current in skip:
        current += timedelta(days=1)
    return current


@pytest.fixture
def overlay(monkeypatch):
    """替换整个 OVERLAY_YEARS;返回 setter。"""
    def set_overlay(value):
        monkeypatch.setattr(cn_calendar_overlay, "OVERLAY_YEARS", value)
    set_overlay({})
    return set_overlay


# ---- 机制 ----

class TestEmptyOverlay:
    def test_next_year_still_uncovered(self, overlay):
        with pytest.raises(NotImplementedError):
            is_trading_day(_first_weekday(NEXT_YEAR, 6, 1))
        assert is_trading_day(_saturday(NEXT_YEAR)) is False   # 周末不必查上游 / 覆盖层

    def test_coverage_is_upstream_only(self, overlay):
        assert calendar_coverage() == {
            "upstream_max": UPSTREAM_MAX,
            "effective_max": UPSTREAM_MAX,
            "overlay_years": [],
            "overlay_invalid": [],
            "overlay_superseded": [],
        }


def _saturday(year):
    day = date(year, 1, 1)
    while day.weekday() != 5:
        day += timedelta(days=1)
    return day


class TestValidOverlay:
    def test_next_year_answers_from_overlay(self, overlay):
        overlay({NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR)})
        off_days = synthetic_off_days(NEXT_YEAR)
        for day in off_days:
            assert is_trading_day(day) is False
            assert government_workday(day) is False
        regular = _first_weekday(NEXT_YEAR, 6, 1, skip=set(off_days))
        assert is_trading_day(regular) is True
        makeup = synthetic_makeup_day(NEXT_YEAR)
        assert government_workday(makeup) is True       # 调休补班:政府工作日
        assert is_trading_day(makeup) is False          # 交易所仍休市
        assert is_trading_day(_saturday(NEXT_YEAR)) is False

    def test_coverage_reports_overlay(self, overlay):
        overlay({NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR)})
        coverage = calendar_coverage()
        assert coverage["upstream_max"] == UPSTREAM_MAX
        assert coverage["effective_max"] == NEXT_YEAR
        assert coverage["overlay_years"] == [NEXT_YEAR]
        assert coverage["overlay_invalid"] == []

    def test_two_contiguous_years(self, overlay):
        overlay({
            NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR),
            NEXT_YEAR + 1: synthetic_overlay_entry(NEXT_YEAR + 1),
        })
        assert calendar_coverage()["effective_max"] == NEXT_YEAR + 1
        later_off = synthetic_off_days(NEXT_YEAR + 1)
        assert is_trading_day(_first_weekday(NEXT_YEAR + 1, 10, 1)) is False
        assert is_trading_day(_first_weekday(NEXT_YEAR + 1, 6, 1, skip=set(later_off))) is True

    def test_years_beyond_overlay_still_raise(self, overlay):
        overlay({NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR)})
        with pytest.raises(NotImplementedError):
            is_trading_day(_first_weekday(NEXT_YEAR + 1, 6, 1))

    def test_exchange_only_closure_precedes_overlay(self, overlay, monkeypatch):
        overlay({NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR)})
        regular = _first_weekday(NEXT_YEAR, 6, 1, skip=set(synthetic_off_days(NEXT_YEAR)))
        monkeypatch.setattr(trading_calendar, "_EXCHANGE_ONLY_CLOSURES", frozenset({regular}))
        assert is_trading_day(regular) is False

    def test_upstream_wins_for_covered_year(self, overlay):
        """覆盖层条目年份已被上游覆盖 → 不生效(superseded),判定只看上游。"""
        entry = synthetic_overlay_entry(UPSTREAM_MAX)
        overlay({UPSTREAM_MAX: entry})
        coverage = calendar_coverage()
        assert coverage["overlay_superseded"] == [UPSTREAM_MAX]
        assert coverage["overlay_years"] == []
        assert coverage["effective_max"] == UPSTREAM_MAX
        for key in entry["days"]:
            day = date.fromisoformat(key)
            assert government_workday(day) == chinese_calendar.is_workday(day)


def test_cache_follows_overlay_replacement(overlay):
    """热路径按对象身份缓存覆盖层状态:整体替换 OVERLAY_YEARS 后立即生效 / 失效。"""
    day = _first_weekday(NEXT_YEAR, 6, 1, skip=set(synthetic_off_days(NEXT_YEAR)))
    overlay({NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR)})
    assert is_trading_day(day) is True
    overlay({})
    with pytest.raises(NotImplementedError):
        is_trading_day(day)
    overlay({NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR)})
    assert is_trading_day(day) is True


def _mutated(**changes):
    entry = synthetic_overlay_entry(NEXT_YEAR)
    for key, value in changes.items():
        if value is _DROP:
            entry.pop(key)
        else:
            entry[key] = value
    return entry


_DROP = object()


class TestInvalidOverlayFailsClosed:
    @pytest.mark.parametrize("entry,reason", [
        (_mutated(complete=False), "complete"),
        (_mutated(complete=_DROP), "complete"),
        (_mutated(source="https://example.com/notice.htm"), "source"),
        (_mutated(source="http://www.gov.cn/zhengce/notice.htm"), "source"),
        (_mutated(source="https://www.gov.cn.example.com/notice.htm"), "source"),
        (_mutated(source=_DROP), "source"),
        (_mutated(published="2026/11/04"), "published"),
        (_mutated(published=f"{NEXT_YEAR - 3}-11-04"), "published"),
        (_mutated(days={}), "days"),
        (_mutated(days=[]), "days"),
        (_mutated(days={f"{NEXT_YEAR + 1}-01-01": True}), "不在该年内"),
        (_mutated(days={f"{NEXT_YEAR}-01-01": 1}), "isOffDay"),
        (_mutated(days={f"{NEXT_YEAR}0101": True}), "日期键"),
        (_mutated(days={f"{NEXT_YEAR}-02-30": True}), "日期键"),
        (_mutated(days={f"{NEXT_YEAR}-02-20": False}), "isOffDay=True"),
        ("not-a-dict", "dict"),
    ])
    def test_invalid_entry_is_not_coverage(self, overlay, entry, reason):
        overlay({NEXT_YEAR: entry})
        with pytest.raises(NotImplementedError):
            is_trading_day(_first_weekday(NEXT_YEAR, 6, 1))
        coverage = calendar_coverage()
        assert coverage["effective_max"] == UPSTREAM_MAX
        assert coverage["overlay_years"] == []
        assert any(reason in item for item in coverage["overlay_invalid"]), coverage["overlay_invalid"]

    def test_string_year_key_is_invalid(self, overlay):
        overlay({str(NEXT_YEAR): synthetic_overlay_entry(NEXT_YEAR)})
        coverage = calendar_coverage()
        assert coverage["overlay_years"] == []
        assert any("须为 int" in item for item in coverage["overlay_invalid"])

    def test_non_contiguous_year_is_invalid(self, overlay):
        """只有 NEXT_YEAR+1 没有 NEXT_YEAR:断档,不生效且报不连续。"""
        overlay({NEXT_YEAR + 1: synthetic_overlay_entry(NEXT_YEAR + 1)})
        coverage = calendar_coverage()
        assert coverage["overlay_years"] == []
        assert any("不连续" in item for item in coverage["overlay_invalid"])
        with pytest.raises(NotImplementedError):
            is_trading_day(_first_weekday(NEXT_YEAR + 1, 6, 1))

    def test_invalid_year_breaks_following_years(self, overlay):
        overlay({
            NEXT_YEAR: _mutated(complete=False),
            NEXT_YEAR + 1: synthetic_overlay_entry(NEXT_YEAR + 1),
        })
        coverage = calendar_coverage()
        assert coverage["overlay_years"] == []
        assert any("complete" in item for item in coverage["overlay_invalid"])
        assert any(item.startswith(f"{NEXT_YEAR + 1}:") and "不连续" in item
                   for item in coverage["overlay_invalid"])

    def test_valid_year_survives_later_invalid_year(self, overlay):
        overlay({
            NEXT_YEAR: synthetic_overlay_entry(NEXT_YEAR),
            NEXT_YEAR + 1: _mutated(complete=False),
        })
        coverage = calendar_coverage()
        assert coverage["overlay_years"] == [NEXT_YEAR]
        assert coverage["overlay_invalid"]

    def test_non_dict_overlay_is_invalid(self, overlay):
        overlay([NEXT_YEAR])
        coverage = calendar_coverage()
        assert coverage["overlay_years"] == []
        assert coverage["overlay_invalid"] == ["OVERLAY_YEARS 须为 dict"]


def test_synthetic_sample_is_marked_synthetic():
    assert "synthetic" in SYNTHETIC_SOURCE


# ---- 真实数据守护(OVERLAY_YEARS 为空时这些用例逐年为空,填数后自动生效)----

def _workday_from_days(days, day):
    return trading_calendar.overlay_days_workday(days, day)


def _year_days(year):
    day = date(year, 1, 1)
    while day.year == year:
        yield day
        day += timedelta(days=1)


def test_real_overlay_is_structurally_valid(overlay):
    overlay(COMMITTED)
    assert calendar_coverage()["overlay_invalid"] == []


@pytest.mark.parametrize("year", sorted(y for y in COMMITTED if isinstance(y, int)))
def test_real_overlay_matches_committed_holiday_cn_fixture(year):
    """覆盖层 days 必须与本机下载入库的 holiday-cn 年度 JSON 逐日相等(防漏录假日)。"""
    fixture = HOLIDAY_CN_FIXTURES / f"{year}.json"
    assert fixture.is_file(), f"缺 {fixture.relative_to(REPO_ROOT)}:录入覆盖层时须同时入库 holiday-cn 年度 JSON"
    data = load_holiday_cn(fixture)
    entry = COMMITTED[year]
    assert data.year == year
    assert entry["days"] == data.days
    assert entry["source"] in data.papers


@pytest.mark.parametrize("year", sorted(y for y in COMMITTED if isinstance(y, int) and y <= UPSTREAM_MAX))
def test_real_overlay_agrees_with_upstream_once_upstream_covers_it(year):
    days = COMMITTED[year]["days"]
    diffs = [d.isoformat() for d in _year_days(year)
             if _workday_from_days(days, d) != chinese_calendar.is_workday(d)]
    assert not diffs, (
        f"上游已覆盖 {year},与覆盖层不一致:{diffs[:10]} —— 核对 gov.cn 国务院通知后删除覆盖层条目"
    )


def test_consistency_check_on_committed_2026_fixture():
    """用入库的 holiday-cn 2026 夹具验证比对口径本身:与上游 2026 逐日一致,改一天即能发现。"""
    data = load_holiday_cn(HOLIDAY_CN_FIXTURES / "2026.json")
    assert data.year == 2026 and len(data.days) == 39
    assert all(_workday_from_days(data.days, d) == chinese_calendar.is_workday(d) for d in _year_days(2026))
    broken = dict(data.days)
    broken.pop("2026-10-07")                   # 漏录一天国庆假
    diffs = [d for d in _year_days(2026) if _workday_from_days(broken, d) != chinese_calendar.is_workday(d)]
    assert diffs == [date(2026, 10, 7)]


# ---- 覆盖层填数后既有测试仍全绿 ----

# 依赖「中国日历覆盖到哪年」的测试文件:未覆盖年按 calendar_coverage() 现算,或经
# cn_calendar_coverage_2026 / overseas_calendar_coverage_2026 夹具同时清空覆盖层。
_COVERAGE_SENSITIVE_FILES = (
    "tests/test_calendar_service.py",
    "tests/test_nav_cache_policy.py",
    "tests/test_refresh_calendar.py",
    "tests/test_trading_calendar.py",
    "tests/test_backfill_overnight_joint.py",
    "tests/test_engine_strategy_override.py",
    "tests/test_hk_multi_session_gate.py",
    "tests/test_ieo_anchor.py",
    "tests/test_overnight_identity.py",
    "tests/test_overseas_cumulative_preview.py",
    "tests/test_overseas_learning_gate.py",
    "tests/test_overseas_sessions.py",
    "tests/test_prune_multi_session_samples.py",
    "tests/test_xop_anchor.py",
)


def test_injection_marker():
    """子进程注入时自检:合成覆盖层确已生效(否则下面的子进程用例证明不了任何事)。"""
    if os.environ.get("FC_TEST_CN_OVERLAY_SYNTHETIC") != "1":
        pytest.skip("仅在注入合成覆盖层的子进程里检查")
    coverage = calendar_coverage()
    assert coverage["overlay_years"] == [coverage["upstream_max"] + 1]
    assert cn_calendar_overlay.OVERLAY_YEARS[coverage["upstream_max"] + 1]["source"] == SYNTHETIC_SOURCE


def test_coverage_sensitive_files_pass_with_next_year_overlay_injected():
    """注入一份合法的次年覆盖层后,这些文件全绿 —— 将来真实填数不必再改测试。"""
    missing = [rel for rel in _COVERAGE_SENSITIVE_FILES if not (REPO_ROOT / rel).is_file()]
    assert not missing
    env = dict(os.environ, FC_TEST_CN_OVERLAY_SYNTHETIC="1")
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_XDIST_WORKER_COUNT", None)
    env.pop("PYTEST_ADDOPTS", None)
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-x", "-rs", "-p", "no:cacheprovider",
            *_COVERAGE_SENSITIVE_FILES,
            "tests/test_cn_calendar_overlay.py::test_injection_marker",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    output = proc.stdout + proc.stderr
    tail = "\n".join(output.strip().splitlines()[-30:])
    assert proc.returncode == 0, tail
    assert "仅在注入合成覆盖层的子进程里检查" not in output, tail   # marker 用例必须真跑过


def test_overlay_entry_copy_is_independent():
    """合成样本每次新建,用例之间互不污染。"""
    first = synthetic_overlay_entry(NEXT_YEAR)
    second = copy.deepcopy(first)
    first["days"].clear()
    assert synthetic_overlay_entry(NEXT_YEAR) == second
