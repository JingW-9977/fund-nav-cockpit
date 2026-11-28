"""v1.6.36:A 股交易日历 service(web.services.calendar_service)+ route
(/api/calendar/find-workday)契约测试。

SellModal「15:00 前 / 后」radio 切换调用此服务算 sell_date。覆盖:
- service 层 happy path:工作日自身 / 跨周末 / 跨节假日(2026 五一)
- service 层 fallback:年份超出中国交易日历(上游 chinese_calendar + 覆盖层)的覆盖范围
  → weekend-only 降级,响应 fallback=true(未覆盖年按 calendar_coverage() 现算,覆盖层填数后不必改)
- service 层错误:from 格式非法 → HTTPException 400
- route 层:auth 守门 + alias='from' 解析 + Query 范围校验 + JSON shape
"""
import asyncio
from datetime import date, timedelta

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from core.trading_calendar import calendar_coverage, is_trading_day
from web.auth import verify_session
from web.routes.api_routes import router as api_router
from web.services.calendar_service import _fallback_find_workday, find_workday_payload


def _covered_max_year() -> int:
    """上游 + 生效覆盖层的最后一年(调用时现算,覆盖层填数 / 上游升级后自动顺延)。"""
    return calendar_coverage()["effective_max"]


def _uncovered_year() -> int:
    return _covered_max_year() + 1


def _last_exchange_session(year: int) -> date:
    current = date(year, 12, 31)
    while not is_trading_day(current):
        current -= timedelta(days=1)
    return current


class TestFindWorkdayService:
    """直接调 service(不走 HTTP)。"""

    def test_workday_self_delta_zero(self):
        # 2026-06-08 (Mon) 工作日 + delta=0 → 返回自身
        r = find_workday_payload("2026-06-08", 0)
        assert r["date"] == "2026-06-08"
        assert r["from"] == "2026-06-08"
        assert r["delta"] == 0
        assert r["fallback"] is False

    def test_workday_self_delta_one_next_day(self):
        # 2026-06-08 (Mon) + delta=1 → 跳过自身,下一个工作日 = 2026-06-09 (Tue)
        r = find_workday_payload("2026-06-08", 1)
        assert r["date"] == "2026-06-09"
        assert r["fallback"] is False

    def test_cross_weekend_fri_to_mon(self):
        # 2026-06-05 (Fri) + delta=1 → 跨周末到 2026-06-08 (Mon)
        r = find_workday_payload("2026-06-05", 1)
        assert r["date"] == "2026-06-08"
        assert r["fallback"] is False

    def test_sat_delta_zero_jumps_to_mon(self):
        # 2026-06-06 (Sat) + delta=0 → 含 from 找下一个工作日 = 2026-06-08 (Mon)
        r = find_workday_payload("2026-06-06", 0)
        assert r["date"] == "2026-06-08"

    def test_cross_labor_day(self):
        # 2026-04-30 (Thu) + delta=1 → 跨五一假到 2026-05-06 (Wed)
        r = find_workday_payload("2026-04-30", 1)
        assert r["date"] == "2026-05-06"
        assert r["fallback"] is False

    def test_fallback_year_out_of_range(self):
        # 中国交易日历(上游 + 覆盖层)覆盖上限的下一年 → 降级 + 标 fallback=true
        uncovered_year = _uncovered_year()
        from_date = date(uncovered_year, 6, 8)
        r = find_workday_payload(from_date.isoformat(), 1)
        assert r["fallback"] is True
        assert len(r["date"]) == 10  # YYYY-MM-DD
        assert r["date"].startswith(f"{uncovered_year}-")
        # 一定是工作日(Mon-Fri),降级算法至少跳周末
        result_d = date.fromisoformat(r["date"])
        assert result_d.weekday() < 5

    def test_invalid_from_format(self):
        with pytest.raises(HTTPException) as ei:
            find_workday_payload("not-a-date", 0)
        assert ei.value.status_code == 400
        assert "YYYY-MM-DD" in ei.value.detail

    def test_invalid_from_month(self):
        with pytest.raises(HTTPException) as ei:
            find_workday_payload("2026-13-99", 0)
        assert ei.value.status_code == 400

    def test_delta_negative(self):
        # delta=-1 找 from 之前最近工作日(暂未启用但 service 支持)
        # 2026-06-08 (Mon) - 1 → 上周五 2026-06-05
        r = find_workday_payload("2026-06-08", -1)
        assert r["date"] == "2026-06-05"

    def test_makeup_saturday_not_exchange_session(self):
        # codex v1.6.53 P1:2026-02-14 是春节调休补班周六 —— 政府工作日(is_workday=True)
        # 但沪深【交易所休市】。delta=0 不能返回这个周六(不可能成交),须进到下一个真交易日;
        # 其后紧接春节假,故落到 2026-02-24。钉死「补班周末不是交易日」。
        r = find_workday_payload("2026-02-14", 0)
        assert r["date"] == "2026-02-24"
        assert r["fallback"] is False

    def test_makeup_weekend_advances_to_next_session(self):
        # codex v1.6.53 P1:2026-09-20 是国庆调休补班周日,交易所休市 → delta=0 进到下一个
        # 交易日 2026-09-21(周一)。隔离测「补班周末被排除」本身(不含节假日块干扰)。
        r = find_workday_payload("2026-09-20", 0)
        assert r["date"] == "2026-09-21"
        assert r["fallback"] is False

    def test_cross_year_into_uncovered_fallback(self):
        # 覆盖上限年份的最后一个交易日可正常返回;再找下一交易日会跨入未覆盖年份并降级。
        last_session = _last_exchange_session(_covered_max_year())
        in_range = find_workday_payload(last_session.isoformat(), 0)
        assert in_range["date"] == last_session.isoformat()
        assert in_range["fallback"] is False
        crossed = find_workday_payload(last_session.isoformat(), 1)
        assert crossed["fallback"] is True
        assert date.fromisoformat(crossed["date"]).weekday() < 5  # 降级至少保证是工作日


class TestFallbackAlgorithm:
    """_fallback_find_workday(中国交易日历未覆盖时唯一防线)。"""

    def test_fallback_delta_zero_on_workday_returns_self(self):
        # delta=0 + from 已是工作日 → 返回 from 自身
        # 用 2030 (库一定不覆盖) — 选明确不是周末的日期
        # 2030-06-03 (Mon) — 验算 weekday
        d = date(2030, 6, 3)
        assert d.weekday() == 0  # Mon
        r = _fallback_find_workday(d, 0)
        assert r == d

    def test_fallback_delta_one_skips_self(self):
        # delta=1 + from=Mon → 下一个工作日 = Tue(不含 from)
        d = date(2030, 6, 3)  # Mon
        r = _fallback_find_workday(d, 1)
        assert r == date(2030, 6, 4)  # Tue

    def test_fallback_cross_weekend(self):
        # Fri + delta=1 → 跨周末到 Mon
        d = date(2030, 6, 7)  # Fri
        assert d.weekday() == 4
        r = _fallback_find_workday(d, 1)
        assert r.weekday() == 0  # Mon
        assert (r - d).days == 3

    def test_fallback_sat_delta_zero(self):
        # delta=0 + Sat → 跳到 Mon
        d = date(2030, 6, 8)  # Sat
        assert d.weekday() == 5
        r = _fallback_find_workday(d, 0)
        assert r.weekday() == 0  # Mon

    def test_fallback_delta_negative(self):
        # delta=-1 + Mon → 上一个工作日 = 前一周 Fri
        d = date(2030, 6, 3)  # Mon
        r = _fallback_find_workday(d, -1)
        assert r == date(2030, 5, 31)  # Fri (5月 31 是 Fri 假设)
        assert r.weekday() == 4


class TestFindWorkdayRoute:
    """真实 FastAPI route — auth 守门 + alias='from' + Query 校验 + JSON shape。"""

    @classmethod
    def setup_class(cls):
        # 挂真实 api_router 到隔离 app:保留 endpoint / Query / auth dependency,
        # 避免全局 SPA/static middleware 影响这个纯 API contract test。
        async def test_user():
            return "test-user"

        cls.app = FastAPI()
        cls.app.include_router(api_router)
        cls.app.dependency_overrides[verify_session] = test_user

    @classmethod
    def teardown_class(cls):
        cls.app.dependency_overrides.pop(verify_session, None)

    @classmethod
    async def _aget(cls, path: str):
        transport = httpx.ASGITransport(app=cls.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get(path)

    @classmethod
    def get(cls, path: str):
        return asyncio.run(cls._aget(path))

    def test_route_happy_path(self):
        r = self.get("/api/calendar/find-workday?from=2026-06-05&delta=1")
        assert r.status_code == 200
        body = r.json()
        assert body["from"] == "2026-06-05"
        assert body["delta"] == 1
        assert body["date"] == "2026-06-08"
        assert body["fallback"] is False

    def test_route_default_delta_zero(self):
        # delta 不传 → Query 默认 0
        r = self.get("/api/calendar/find-workday?from=2026-06-08")
        assert r.status_code == 200
        body = r.json()
        assert body["delta"] == 0
        assert body["date"] == "2026-06-08"

    def test_route_invalid_date_400(self):
        r = self.get("/api/calendar/find-workday?from=not-a-date")
        assert r.status_code == 400
        assert "YYYY-MM-DD" in r.json()["detail"]

    def test_route_missing_from_422(self):
        # Query(..., required) 缺失 → 422 (FastAPI 自动校验)
        r = self.get("/api/calendar/find-workday")
        assert r.status_code == 422

    def test_route_delta_out_of_range_422(self):
        # delta le=365,500 超界 → 422
        r = self.get("/api/calendar/find-workday?from=2026-06-08&delta=500")
        assert r.status_code == 422

    def test_route_fallback_year(self):
        r = self.get(
            f"/api/calendar/find-workday?from={_uncovered_year()}-06-08&delta=1"
        )
        assert r.status_code == 200
        body = r.json()
        assert body["fallback"] is True


class TestFindWorkdayAuth:
    """未登录访问 route 的 401 守门 —— TestFindWorkdayRoute 用 dependency_override 绕过了 auth,
    这里【不】override,挂真实 verify_session,无 fctoken cookie 应被 401 拦下。"""

    @classmethod
    def setup_class(cls):
        cls.app = FastAPI()
        cls.app.include_router(api_router)
        # 注意:不设 dependency_overrides[verify_session] —— 走真实鉴权

    @classmethod
    async def _aget(cls, path: str):
        transport = httpx.ASGITransport(app=cls.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get(path)

    def test_route_unauthenticated_401(self):
        # 无 fctoken cookie / Authorization → verify_session raise 401「未登录」
        r = asyncio.run(self._aget("/api/calendar/find-workday?from=2026-06-08&delta=0"))
        assert r.status_code == 401
