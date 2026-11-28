"""v1.8.16 净值适用日模式:choke point 映射 + per-fund 显式配置表 + 日历原语边界。"""
from core.valuation import nav_alignment, regions


class TestSameOrNextChinaWorkday:
    def test_trading_day_returns_itself(self):
        # 2026-07-03 周五,A 股交易日
        assert regions.same_or_next_china_workday_yyyymmdd("20260703") == "20260703"

    def test_weekend_rolls_to_monday(self):
        # 2026-07-04 周六 → 2026-07-06 周一
        assert regions.same_or_next_china_workday_yyyymmdd("20260704") == "20260706"

    def test_national_day_holiday_rolls_forward(self):
        # 2026-10-01 国庆(周四,法定休市):顺延语义 == next_china_workday(不钉死具体复市日)
        rolled = regions.same_or_next_china_workday_yyyymmdd("20261001")
        assert rolled == regions.next_china_workday_yyyymmdd("20261001")
        assert rolled != "20261001"

    def test_uncovered_year_degrades_to_weekday_rule(self):
        # 2040 年 calendar 库未覆盖(NotImplementedError)→ 只认周末
        assert regions.same_or_next_china_workday_yyyymmdd("20400106") == "20400106"  # 周五
        assert regions.same_or_next_china_workday_yyyymmdd("20400107") == "20400109"  # 周六→周一

    def test_invalid_input_passthrough(self):
        assert regions.same_or_next_china_workday_yyyymmdd("") == ""
        assert regions.same_or_next_china_workday_yyyymmdd("not-a-date") == "not-a-date"
        assert regions.same_or_next_china_workday_yyyymmdd(None) is None


class TestUsSessionNavDate:
    def test_same_day_mode_trading_day(self):
        # 美东 7-2(周四)session,7-2 是 A 股交易日 → 官净就落 7-2(实证口径)
        assert nav_alignment.us_session_nav_date(
            "20260702", nav_alignment.NAV_DAY_MODE_US_SAME) == "20260702"

    def test_same_day_mode_us_friday_session_rolls_over_weekend(self):
        # 美东周五 session 日历日 = 中国周五(交易日)→ 官净周五;周六输入才顺延
        assert nav_alignment.us_session_nav_date(
            "20260703", nav_alignment.NAV_DAY_MODE_US_SAME) == "20260703"
        assert nav_alignment.us_session_nav_date(
            "20260704", nav_alignment.NAV_DAY_MODE_US_SAME) == "20260706"

    def test_next_day_mode_keeps_v0567_semantics(self):
        # us_next_day 与 regions.next_china_workday_yyyymmdd 逐位一致(v0.5.67 现状)
        for d in ("20260702", "20260703", "20261001"):
            assert nav_alignment.us_session_nav_date(
                d, nav_alignment.NAV_DAY_MODE_US_NEXT) == regions.next_china_workday_yyyymmdd(d)

    def test_unknown_mode_falls_back_to_next(self):
        assert nav_alignment.us_session_nav_date("20260702", "garbage-mode") == \
            regions.next_china_workday_yyyymmdd("20260702")

    def test_invalid_date_passthrough(self):
        assert nav_alignment.us_session_nav_date("", nav_alignment.NAV_DAY_MODE_US_SAME) == ""


class TestFundModeTable:
    def test_verified_funds_are_same_day(self):


        for code in ("016452", "160213", "539001", "050025", "014002", "017730", "270023", "018229", "018966"):
            assert nav_alignment.us_nav_day_mode(code) == nav_alignment.NAV_DAY_MODE_US_SAME

    def test_unconfigured_fund_defaults_to_same(self):
        assert nav_alignment.us_nav_day_mode("999999") == nav_alignment.NAV_DAY_MODE_US_SAME
        assert nav_alignment.us_nav_day_mode(None) == nav_alignment.NAV_DAY_MODE_US_SAME

    def test_explicit_next_day_override_is_preserved(self, monkeypatch):
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999999", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })
        assert nav_alignment.us_nav_day_mode("999999") == nav_alignment.NAV_DAY_MODE_US_NEXT

    def test_mode_contract_binds_each_mode_to_its_change_time(self, monkeypatch):
        before = nav_alignment.us_nav_day_mode_contract_fingerprint()
        assert before == (
            "us_nav_day_mode_contract_v1:"
            "cdd292ec211f117b0052d47bbddfc41813ac9191e96ba5132b3e7db56f0ec6e3"
        )
        assert nav_alignment.latest_us_nav_day_mode_change_at() == "2026-09-28T00:00:00Z"

        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999999", {
            "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
            "changed_at": "2026-10-01T01:02:03Z",
        })

        assert nav_alignment.latest_us_nav_day_mode_change_at() == "2026-10-01T01:02:03Z"
        assert nav_alignment.us_nav_day_mode_contract_fingerprint() != before


class TestLastClosedUsSession:
    """v1.8.17:最近已收盘美股 session(纯钟点+周末,now_et 注入;假日不判——槽缺失交消费方回退)。"""

    @staticmethod
    def _et(y, m, d, hh, mm):
        from datetime import datetime
        return datetime(y, m, d, hh, mm)  # naive 即可:helper 只读 .date()/.strftime,不比较 tz

    def test_weekday_after_close_is_same_day(self):
        # 美东周一 2026-07-06 20:00(16:00 已收盘)→ 0706
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 6, 20, 0)) == "20260706"

    def test_weekday_in_session_excludes_inflight(self):
        # 美东周二 12:00 盘中(在途 session 绝不选中)→ 回退周一
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 7, 12, 0)) == "20260706"

    def test_weekday_premarket_falls_back_one_day(self):
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 7, 8, 0)) == "20260706"

    def test_monday_premarket_falls_back_to_friday(self):
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 6, 9, 0)) == "20260703"

    def test_weekend_falls_back_to_friday(self):
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 4, 10, 0)) == "20260703"  # 周六
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 5, 22, 0)) == "20260703"  # 周日

    def test_close_boundary_1600(self):
        # >= 16:00 才算当天已收盘;15:59 仍属在途
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 7, 16, 0)) == "20260707"
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 7, 15, 59)) == "20260706"

    def test_prod_20260707_beijing_morning_scenario(self):

        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 6, 22, 10)) == "20260706"


class TestUsSessionInProgressV11014:
    """v1.10.14:在途美股 session helper(估值列在途展示专用)+ 半日盘收盘时刻收口。

    ★ 它**只**被 web.services.daily_pnl_service.echo_valuation_override 的估值列在途分支
      消费;当日收益 / 组合预览 / 误差配对仍只认 last_closed_us_session。
    """

    @staticmethod
    def _et(y, m, d, hh, mm):
        from datetime import datetime
        return datetime(y, m, d, hh, mm)  # naive 即可:helper 只读 .date()/.strftime

    # ---- 常规交易日 ----
    def test_regular_day_in_session(self):
        # 2026-07-07 周二,美东 09:30 / 12:00 / 15:59 都在途
        for hh, mm in ((9, 30), (12, 0), (15, 59)):
            assert nav_alignment.us_session_in_progress(self._et(2026, 7, 7, hh, mm)) == "20260707"

    def test_regular_day_premarket_and_after_close_return_none(self):
        assert nav_alignment.us_session_in_progress(self._et(2026, 7, 7, 9, 29)) is None
        assert nav_alignment.us_session_in_progress(self._et(2026, 7, 7, 16, 0)) is None
        assert nav_alignment.us_session_in_progress(self._et(2026, 7, 7, 20, 0)) is None

    def test_weekend_never_in_session(self):
        # 周六 / 周日:海外基金周六 04:00 后按现行为看上一场收盘估值,无在途
        assert nav_alignment.us_session_in_progress(self._et(2026, 7, 4, 12, 0)) is None
        assert nav_alignment.us_session_in_progress(self._et(2026, 7, 5, 12, 0)) is None

    def test_mutually_exclusive_with_last_closed(self):
        """同一只钟下两者严格互斥:在途那天绝不会同时被判为「最近已收盘」。"""
        for hh, mm in ((9, 29), (9, 30), (12, 0), (15, 59), (16, 0), (23, 0)):
            now = self._et(2026, 7, 7, hh, mm)
            inflight = nav_alignment.us_session_in_progress(now)
            closed = nav_alignment.last_closed_us_session(now)
            assert inflight is None or inflight != closed
            if hh >= 16:
                assert inflight is None and closed == "20260707"

    # ---- 半日盘(NYSE 公布 13:00 提前收盘)----
    def test_half_day_closes_at_1300(self):
        """2026-11-27 感恩节次日 13:00 收盘:13:00 起算已收盘,12:59 仍在途。

        修前 last_closed_us_session 硬编 "1600" —— 13:00~16:00 这三小时既不算已收盘
        (返 11-26)也没有在途概念,该 session 的估值凭空延后三小时。
        """
        assert nav_alignment.us_session_in_progress(self._et(2026, 11, 27, 12, 59)) == "20261127"
        assert nav_alignment.us_session_in_progress(self._et(2026, 11, 27, 13, 0)) is None
        assert nav_alignment.last_closed_us_session(self._et(2026, 11, 27, 13, 0)) == "20261127"
        assert nav_alignment.last_closed_us_session(self._et(2026, 11, 27, 12, 59)) == "20261126"

    def test_half_day_table_is_the_single_source(self):
        """收盘时刻确实来自 session_schedule(未覆盖日期保守回 1600),不是本模块另抄一份。"""
        from core.valuation import session_schedule
        assert session_schedule.session_close_hhmm("us", "20261127") == "1300"
        assert session_schedule.session_close_hhmm("us", "20260707") == "1600"
        # 未覆盖年份保守按常规收盘:15:59 仍在途,16:00 才算收
        assert nav_alignment.us_session_in_progress(self._et(2029, 11, 23, 15, 59)) == "20291123"
        assert nav_alignment.us_session_in_progress(self._et(2029, 11, 23, 16, 0)) is None

    def test_regular_days_are_byte_for_byte_unchanged(self):
        """收盘时刻改走表以后,常规日 last_closed_us_session 的既有断言逐字不变。"""
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 7, 16, 0)) == "20260707"
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 7, 15, 59)) == "20260706"
        assert nav_alignment.last_closed_us_session(self._et(2026, 7, 6, 9, 0)) == "20260703"
