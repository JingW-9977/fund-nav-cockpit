"""0B session-close classification, including published half-days."""
from datetime import datetime
from zoneinfo import ZoneInfo

from core.engine.monitor import LiveMonitorEngine
from core.valuation import evidence_ledger, session_schedule


def test_published_early_close_table_is_explicit_and_unknown_dates_stay_conservative():
    assert session_schedule.session_close_hhmm("hk", "2026-12-24") == "1200"
    assert session_schedule.session_close_hhmm("us", "2026-11-27") == "1300"
    assert session_schedule.session_close_hhmm("US", "2027-11-26") == "1300"
    assert session_schedule.session_close_hhmm("hk", "2028-12-24") == "1600"
    assert session_schedule.session_close_hhmm("us", "bad") == "1600"


def test_nyse_2028_published_calendar():
    """2026-10-12 自 nyse.com 补入 2028:元旦逢周六不补休，7-3 / 11-24 13:00 提前收盘。"""
    for day in ("20280117", "20280221", "20280414", "20280529", "20280619",
                "20280704", "20280904", "20281123", "20281225"):
        assert session_schedule.is_us_session_day(day) is False, day
    assert session_schedule.is_us_session_day("20271231") is True    # 元旦逢周六，前一个周五照常开市
    assert session_schedule.is_us_session_day("20280103") is True
    assert session_schedule.session_close_hhmm("us", "2028-07-03") == "1300"
    assert session_schedule.session_close_hhmm("us", "2028-11-24") == "1300"
    assert session_schedule.session_close_hhmm("us", "2028-12-22") == "1600"   # 平安夜逢周日，无提前收盘
    assert session_schedule.is_us_session_day("20290102") is None    # 2029 未覆盖


def test_hk_half_day_becomes_closed_at_published_noon_boundary():
    before = datetime(2026, 12, 24, 11, 59, tzinfo=ZoneInfo("Asia/Hong_Kong"))
    closed = before.replace(hour=12, minute=0)

    assert LiveMonitorEngine._replay_capture_phase(
        "HK", "20261224", {"hk"}, now=before,
    ) == evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
    assert LiveMonitorEngine._replay_capture_phase(
        "HK", "20261224", {"hk"}, now=closed,
    ) == evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED


def test_us_half_day_becomes_closed_at_published_1300_boundary():
    before = datetime(2026, 11, 27, 12, 59, tzinfo=ZoneInfo("America/New_York"))
    closed = before.replace(hour=13, minute=0)

    assert LiveMonitorEngine._replay_capture_phase(
        "016452", "20261127", {"us"}, now=before,
    ) == evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
    assert LiveMonitorEngine._replay_capture_phase(
        "016452", "20261127", {"us"}, now=closed,
    ) == evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED


def test_normal_us_day_keeps_regular_1600_close():
    afternoon = datetime(2026, 11, 30, 13, 0, tzinfo=ZoneInfo("America/New_York"))
    closed = afternoon.replace(hour=16)

    assert LiveMonitorEngine._replay_capture_phase(
        "016452", "20261130", {"us"}, now=afternoon,
    ) == evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
    assert LiveMonitorEngine._replay_capture_phase(
        "016452", "20261130", {"us"}, now=closed,
    ) == evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
