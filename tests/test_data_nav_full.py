"""v1.6.16(deep-audit)回归:get_nav_full 单页失败不缓存 + 三级缓存合并为原子单元组。

旧行为:fetch_page 任何异常/响应被门控都静默返 [],连 TotalCount 明示应有数据的空页也
被当成功，残缺 NAV 序列照常写缓存并存活 300s,消费方(calc_returns/snapshot)
无从察觉。
且 records/ts/max_pages 三独立缓存非原子写,并发下可命中 "records 小值 + pages 大戳" 的
不一致组合。本测试钉住:有页失败则不缓存(返回已取部分),全成功才原子写单元组。
"""
import json

import pytest

from core.data import FETCHER


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = json.dumps(payload).encode("utf-8")  # _safe_lsjz_json 先按 content 长度门控
        self.text = json.dumps(payload, ensure_ascii=False)
        self.headers = {"Content-Length": str(len(self.content))}  # _safe_lsjz_json 读 Content-Length

    def json(self):
        return self._payload


def _page_records(prefix, n=20):
    return [{"FSRQ": f"{prefix}-{i:02d}", "DWJZ": "1.0000", "JZZZL": "0.1"} for i in range(1, n + 1)]


def _clear(code):
    try:
        del FETCHER._nav_full_cache[code]
    except KeyError:
        pass


class TestGetNavFullPartial:
    def test_page_failure_returns_partial_and_not_cached(self, monkeypatch):
        code = "T00001"
        _clear(code)

        def fake_get(url, params=None, **kw):
            page = (params or {}).get("pageIndex", 1)
            if page == 1:
                return _FakeResp({"TotalCount": 60, "Data": {"LSJZList": _page_records("2024-01")}})
            if page == 2:
                return _FakeResp({"Data": {"LSJZList": _page_records("2024-02")}})
            raise RuntimeError("模拟 page 3 抓取失败")  # fetch_page 捕获 → 返回 None → page_failed

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        out = FETCHER.get_nav_full(code, max_pages=250)
        # 取到 page1+page2 共 40 条(page3 失败丢弃)
        assert len(out) == 40
        # 关键:残缺序列**不进缓存**,下次调用会重试(而非 300s 内一直返残缺)
        assert FETCHER._nav_full_cache.get(code) is None

    def test_page_failure_returns_empty_when_consumer_requires_complete_series(self, monkeypatch):
        code = "T00004"
        _clear(code)

        def fake_get(url, params=None, **kw):
            page = (params or {}).get("pageIndex", 1)
            if page == 1:
                return _FakeResp({"TotalCount": 40, "Data": {"LSJZList": _page_records("2024-01")}})
            raise RuntimeError("模拟 page 2 抓取失败")

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        out = FETCHER.get_nav_full(code, max_pages=250, require_complete=True)
        assert out == []
        assert FETCHER._nav_full_cache.get(code) is None

    def test_unexpected_empty_page_is_incomplete_in_strict_mode(self, monkeypatch):
        code = "T00005"
        _clear(code)

        def fake_get(url, params=None, **kw):
            page = (params or {}).get("pageIndex", 1)
            if page == 1:
                return _FakeResp({"TotalCount": 40, "Data": {"LSJZList": _page_records("2024-01")}})
            return _FakeResp({"TotalCount": 40, "Data": {"LSJZList": []}})

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True) == []
        assert FETCHER._nav_full_cache.get(code) is None

    def test_nonzero_total_with_empty_first_page_is_not_cached(self, monkeypatch):
        code = "T00006"
        _clear(code)

        monkeypatch.setattr(
            FETCHER.session,
            "get",
            lambda *args, **kwargs: _FakeResp({"TotalCount": 20, "Data": {"LSJZList": []}}),
        )
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True) == []
        assert FETCHER._nav_full_cache.get(code) is None

    def test_repeated_page_is_incomplete_even_when_raw_count_matches(self, monkeypatch):
        code = "T00007"
        _clear(code)
        repeated = _page_records("2024-01")

        monkeypatch.setattr(
            FETCHER.session,
            "get",
            lambda *args, **kwargs: _FakeResp({
                "TotalCount": 40,
                "Data": {"LSJZList": repeated},
            }),
        )
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True) == []
        assert FETCHER._nav_full_cache.get(code) is None

    def test_all_pages_ok_cached_as_atomic_tuple(self, monkeypatch):
        code = "T00002"
        _clear(code)

        def fake_get(url, params=None, **kw):
            page = (params or {}).get("pageIndex", 1)
            if page == 1:
                return _FakeResp({"TotalCount": 40, "Data": {"LSJZList": _page_records("2024-01")}})
            return _FakeResp({"Data": {"LSJZList": _page_records("2024-02")}})

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        out = FETCHER.get_nav_full(code, max_pages=250)
        assert len(out) == 40
        # 完整 → 原子写入单元组 (records, ts, max_pages)
        cached = FETCHER._nav_full_cache.get(code)
        assert cached is not None
        records, ts, pages = cached  # 解包必须成功(三元组结构)
        assert len(records) == 40
        assert pages == 250
        assert isinstance(ts, float)

    def test_cache_hit_requires_pages_ge_request(self, monkeypatch):
        # 命中守门:缓存的 max_pages < 当前请求时不命中(防小页缓存喂大页请求返缺数据)
        code = "T00003"
        _clear(code)
        # 预置一个 max_pages=5 的小缓存
        import time
        FETCHER._nav_full_cache[code] = (_page_records("2024-01", 5), time.time(), 5)

        calls = {"n": 0}

        def fake_get(url, params=None, **kw):
            calls["n"] += 1
            page = (params or {}).get("pageIndex", 1)
            if page == 1:
                return _FakeResp({"TotalCount": 20, "Data": {"LSJZList": _page_records("2024-03")}})
            return _FakeResp({"Data": {"LSJZList": []}})

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        # 请求 max_pages=250 > 缓存的 5 → 不命中,重新抓
        out = FETCHER.get_nav_full(code, max_pages=250)
        assert calls["n"] >= 1  # 确实重新发起了请求(没吃旧的小缓存)
        assert len(out) == 20

    def test_narrow_request_reuses_fresh_wide_cache_without_downgrade(self, monkeypatch):
        """收益日历缩到 47 页时，TTL 内既有 250 页缓存必须直接复用且保持宽度。"""
        import time

        code = "T00008"
        _clear(code)
        records = _page_records("2024-01")
        FETCHER._nav_full_cache[code] = (records, time.time(), 250)
        calls = {"n": 0}

        def unexpected_get(*args, **kwargs):
            calls["n"] += 1
            raise AssertionError("fresh 250-page cache should satisfy a 47-page request")

        monkeypatch.setattr(FETCHER.session, "get", unexpected_get)
        try:
            out = FETCHER.get_nav_full(code, max_pages=47)
            cached = FETCHER._nav_full_cache.get(code)
            assert out is records
            assert calls["n"] == 0
            assert cached is not None and cached[0] is records and cached[2] == 250
        finally:
            _clear(code)

    def test_uncached_narrow_refresh_bypasses_and_preserves_fresh_wide_cache(self, monkeypatch):
        """收益增量必须真出网，也不能把既有新鲜深缓存降成两页。"""
        import time

        code = "T00009"
        _clear(code)
        wide_records = _page_records("2023-01")
        fresh_ts = time.time()
        FETCHER._nav_full_cache[code] = (wide_records, fresh_ts, 250)
        calls = []

        def fake_get(_url, params=None, **_kwargs):
            page = (params or {}).get("pageIndex", 1)
            calls.append(page)
            prefix = "2024-01" if page == 1 else "2024-02"
            return _FakeResp({"TotalCount": 40, "Data": {"LSJZList": _page_records(prefix)}})

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        try:
            out = FETCHER.get_nav_full(
                code, max_pages=2, require_complete=True,
                cache_result=False, skip_cache_read=True,
            )
            cached = FETCHER._nav_full_cache.get(code)
            assert len(out) == 40
            assert sorted(calls) == [1, 2]
            assert cached == (wide_records, fresh_ts, 250)
        finally:
            _clear(code)


class TestGetNavRangeChecked:
    """v1.15.3(Review R1):区间净值返回「是否取全」,定投对账据此区分「没有净值」与「没取到」。"""

    def test_complete_when_total_reached(self, monkeypatch):
        rows = [{"FSRQ": "2026-11-12", "DWJZ": "1.1000"}, {"FSRQ": "2026-11-11", "DWJZ": "1.0000"}]
        monkeypatch.setattr(FETCHER.session, "get",
                            lambda url, params=None, **kw: _FakeResp({"TotalCount": 2, "Data": {"LSJZList": rows}}))
        records, complete = FETCHER.get_nav_range_checked("T00009", "2026-11-11", "2026-11-12")
        assert complete and [r["date"] for r in records] == ["2026-11-11", "2026-11-12"]
        assert FETCHER.get_nav_range("T00009", "2026-11-11", "2026-11-12") == records

    def test_zero_total_is_complete_empty(self, monkeypatch):
        monkeypatch.setattr(FETCHER.session, "get",
                            lambda url, params=None, **kw: _FakeResp({"TotalCount": 0, "Data": {"LSJZList": []}}))
        assert FETCHER.get_nav_range_checked("T00009", "2026-11-14", "2026-11-15") == ([], True)

    def test_network_error_or_bad_body_is_incomplete(self, monkeypatch):
        def boom(url, params=None, **kw):
            raise ConnectionError("模拟连接失败")
        monkeypatch.setattr(FETCHER.session, "get", boom)
        assert FETCHER.get_nav_range_checked("T00009", "2026-11-11", "2026-11-12") == ([], False)
        monkeypatch.setattr(FETCHER.session, "get", lambda url, params=None, **kw: _FakeResp({"Data": None}))
        assert FETCHER.get_nav_range_checked("T00009", "2026-11-11", "2026-11-12") == ([], False)

    def test_missing_rows_is_incomplete(self, monkeypatch):
        rows = [{"FSRQ": "2026-11-12", "DWJZ": "1.1000"}]
        pages = {"n": 0}

        def fake(url, params=None, **kw):
            pages["n"] += 1
            if pages["n"] == 1:
                return _FakeResp({"TotalCount": 3, "Data": {"LSJZList": rows}})
            raise RuntimeError("第二页失败")
        monkeypatch.setattr(FETCHER.session, "get", fake)
        records, complete = FETCHER.get_nav_range_checked("T00009", "2026-11-10", "2026-11-12")
        assert not complete and len(records) == 1


class TestGetNavRangeCheckedStrictRows:
    """Review R2:有行被跳过(净值读不出 / 日期重复)或 TotalCount 读不出都算没取全。"""

    def _patch(self, monkeypatch, payload):
        monkeypatch.setattr(FETCHER.session, "get", lambda url, params=None, **kw: _FakeResp(payload))

    def test_bad_row_makes_it_incomplete(self, monkeypatch):
        rows = [{"FSRQ": "2026-11-12", "DWJZ": "1.1"}, {"FSRQ": "2026-11-11", "DWJZ": "bad"},
                {"FSRQ": "2026-11-10", "DWJZ": "1.0"}]
        self._patch(monkeypatch, {"TotalCount": 3, "Data": {"LSJZList": rows}})
        records, complete = FETCHER.get_nav_range_checked("T00010", "2026-11-10", "2026-11-12")
        assert not complete and [r["date"] for r in records] == ["2026-11-10", "2026-11-12"]

    def test_duplicate_date_or_bad_total_is_incomplete(self, monkeypatch):
        rows = [{"FSRQ": "2026-11-12", "DWJZ": "1.1"}, {"FSRQ": "2026-11-12", "DWJZ": "1.1"}]
        self._patch(monkeypatch, {"TotalCount": 2, "Data": {"LSJZList": rows}})
        assert FETCHER.get_nav_range_checked("T00010", "2026-11-12", "2026-11-12")[1] is False
        self._patch(monkeypatch, {"TotalCount": "2.5", "Data": {"LSJZList": rows[:1]}})
        assert FETCHER.get_nav_range_checked("T00010", "2026-11-12", "2026-11-12")[1] is False



class TestGetNavRangeCheckedStrictDates:
    """Review R3:日期必须是规范 YYYY-MM-DD 真实日期;TotalCount 只认 ASCII 数字,解析不抛。"""

    def _patch(self, monkeypatch, payload):
        monkeypatch.setattr(FETCHER.session, "get", lambda url, params=None, **kw: _FakeResp(payload))

    @pytest.mark.parametrize("bad", [" 2026-11-12", "not-a-date", "2026-02-30", "20261112"])
    def test_bad_date_is_incomplete(self, monkeypatch, bad):
        rows = [{"FSRQ": "2026-11-13", "DWJZ": "1.2"}, {"FSRQ": bad, "DWJZ": "1.1"}, {"FSRQ": "2026-11-11", "DWJZ": "1.0"}]
        self._patch(monkeypatch, {"TotalCount": 3, "Data": {"LSJZList": rows}})
        assert FETCHER.get_nav_range_checked("T00011", "2026-11-11", "2026-11-13")[1] is False

    def test_unicode_digit_total_does_not_raise(self, monkeypatch):
        self._patch(monkeypatch, {"TotalCount": "²", "Data": {"LSJZList": [{"FSRQ": "2026-11-13", "DWJZ": "1.2"}]}})
        assert FETCHER.get_nav_range_checked("T00011", "2026-11-13", "2026-11-13")[1] is False
        assert FETCHER.get_nav_range("T00011", "2026-11-13", "2026-11-13") == [
            {"date": "2026-11-13", "dwjz": __import__("decimal").Decimal("1.2")}]



class TestGetNavRangeCheckedMalformed:
    """Review R4:畸形响应(超长 TotalCount、数字日期、非对象行)一律返回没取全,不抛。"""

    def _patch(self, monkeypatch, payload):
        monkeypatch.setattr(FETCHER.session, "get", lambda url, params=None, **kw: _FakeResp(payload))

    @pytest.mark.parametrize("rows, total", [
        ([{"FSRQ": "2026-11-13", "DWJZ": "1.2"}], "1" * 4301),
        ([{"FSRQ": "2026-11-13", "DWJZ": "1.2"}, {"FSRQ": 20261112, "DWJZ": "1.1"}], 2),
        ([{"FSRQ": "2026-11-13", "DWJZ": "1.2"}, "不是对象", None], 3),
    ])
    def test_malformed_is_incomplete_without_raising(self, monkeypatch, rows, total):
        self._patch(monkeypatch, {"TotalCount": total, "Data": {"LSJZList": rows}})
        records, complete = FETCHER.get_nav_range_checked("T00012", "2026-11-12", "2026-11-13")
        assert complete is False and [r["date"] for r in records] == ["2026-11-13"]
        assert FETCHER.get_nav_range("T00012", "2026-11-12", "2026-11-13") == records
