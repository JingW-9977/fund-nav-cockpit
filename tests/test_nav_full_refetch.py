"""v1.10.16 T37:get_nav_full 页号映射 + 坏页有界顺序重抓一次(收益日历「真实份额校准」冷开降级根因)。

并行抓取时，数据源可能把某一页的内容返回给另一页。
日期唯一性守门判残缺 → 严格调用方整份作废。修法只做候选 ①:定位失败页 / 重复日期涉及页,
顺序重抓一次再重核;不叠加整只重试或降并发。守门本身不变。
"""
import json

import pytest

from core import data as core_data
from core.data import FETCHER, DataFetcher, _nav_full_bad_pages


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = json.dumps(payload).encode("utf-8")
        self.text = json.dumps(payload, ensure_ascii=False)
        self.headers = {"Content-Length": str(len(self.content))}

    def json(self):
        return self._payload


def _page(prefix, n=20):
    return [{"FSRQ": f"{prefix}-{i:02d}", "DWJZ": "1.0000", "JZZZL": "0.1"} for i in range(1, n + 1)]


def _clear(code):
    try:
        del FETCHER._nav_full_cache[code]
    except KeyError:
        pass


class _Upstream:
    """按 (页号, 第几次请求该页) 决定返回:模拟「首次错页 / 失败,重抓即对」。"""

    def __init__(self, total_count, pages, first_try_overrides=None, always=None):
        self.total_count = total_count
        self.pages = pages                          # {page: records}
        self.first_try = first_try_overrides or {}  # {page: records | Exception}(仅首次)
        self.always = always or {}                  # {page: records | Exception}(每次)
        self.calls = []                             # 请求顺序(页号)

    def get(self, url, params=None, **kw):
        page = int((params or {}).get("pageIndex", 1))
        n_before = self.calls.count(page)
        self.calls.append(page)
        if page in self.always:
            out = self.always[page]
        elif n_before == 0 and page in self.first_try:
            out = self.first_try[page]
        else:
            out = self.pages[page]
        if isinstance(out, Exception):
            raise out
        payload = {"Data": {"LSJZList": out}}
        if page == 1:
            payload["TotalCount"] = self.total_count
        return _FakeResp(payload)


def _three_pages():
    return {1: _page("2024-03"), 2: _page("2024-02"), 3: _page("2024-01", 5)}   # TotalCount 45


class TestBadPagesHelper:
    def test_complete_is_empty(self):
        assert _nav_full_bad_pages(_three_pages(), 45, 3) == set()

    def test_failed_and_short_pages(self):
        pages = _three_pages()
        pages[2] = None
        pages[3] = _page("2024-01", 4)          # 末页应 5 条
        assert _nav_full_bad_pages(pages, 45, 3) == {2, 3}

    def test_truncated_by_max_pages_last_page_is_full(self):
        # TotalCount 45 但 max_pages=2 → total_pages=2,末页仍是整页 20 条
        pages = {1: _page("2024-03"), 2: _page("2024-02")}
        assert _nav_full_bad_pages(pages, 45, 2) == set()

    def test_duplicate_dates_mark_both_pages(self):
        pages = _three_pages()
        pages[3] = _page("2024-02", 5)          # 与 page 2 重复 5 个日期
        assert _nav_full_bad_pages(pages, 45, 3) == {2, 3}

    def test_invalid_date_marks_page_only(self):
        pages = _three_pages()
        pages[2][0]["FSRQ"] = "2024/02/01"
        assert _nav_full_bad_pages(pages, 45, 3) == {2}
        pages[2][0]["FSRQ"] = 20240201
        assert _nav_full_bad_pages(pages, 45, 3) == {2}


class TestRefetch:
    def test_misrouted_page_refetched_once_and_cached(self, monkeypatch):
        # 首次 page 3 返回了 page 2 的内容(上游错页)→ 日期重复 {2,3} → 顺序重抓两页 → 完整并缓存
        code = "T37001"
        _clear(code)
        up = _Upstream(45, _three_pages(), first_try_overrides={3: _page("2024-02")})
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        out = FETCHER.get_nav_full(code, max_pages=250, require_complete=True)
        assert len(out) == 45 and len({r["FSRQ"] for r in out}) == 45
        assert FETCHER._nav_full_cache.get(code) is not None
        # 并发阶段:1 次探针 + page2 + page3;重抓阶段:page2、page3 各 1 次且顺序递增
        assert up.calls[:3] == [1, 2, 3] or sorted(up.calls[:3]) == [1, 2, 3]
        assert up.calls[3:] == [2, 3]

    def test_failed_page_refetched_once(self, monkeypatch):
        code = "T37002"
        _clear(code)
        up = _Upstream(45, _three_pages(), first_try_overrides={2: RuntimeError("timeout")})
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        out = FETCHER.get_nav_full(code, max_pages=250, require_complete=True)
        assert len(out) == 45
        assert up.calls.count(2) == 2 and up.calls.count(3) == 1

    def test_still_bad_after_refetch_keeps_degradation(self, monkeypatch):
        # 重抓仍错 → 严格返空、宽松返部分,都不缓存;每坏页只重抓一次(不无限重试)
        code = "T37003"
        _clear(code)
        up = _Upstream(45, _three_pages(), always={2: RuntimeError("down")})
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True) == []
        assert up.calls.count(2) == 2
        assert FETCHER._nav_full_cache.get(code) is None
        _clear(code)
        up.calls.clear()
        out = FETCHER.get_nav_full(code, max_pages=250)
        assert len(out) == 25 and up.calls.count(2) == 2
        assert FETCHER._nav_full_cache.get(code) is None

    def test_too_many_bad_pages_skips_refetch(self, monkeypatch):
        # 坏页数超过上限 = 系统性故障,不补抓:每页只请求一次,维持既有降级
        code = "T37004"
        _clear(code)
        n = core_data._NAV_FULL_REFETCH_MAX_PAGES + 2
        pages = {p: _page(f"2024-{p:02d}") for p in range(1, n + 1)}
        total = n * 20
        up = _Upstream(total, pages, always={p: RuntimeError("down") for p in range(2, n + 1)})
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True) == []
        assert all(up.calls.count(p) == 1 for p in range(1, n + 1))

    def test_refetch_can_be_disabled_per_call_and_per_fetcher(self, monkeypatch):
        code = "T37005"
        up = _Upstream(45, _three_pages(), first_try_overrides={2: RuntimeError("timeout")})
        _clear(code)
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True, refetch_pages=False) == []
        assert up.calls.count(2) == 1
        # fetcher 级开关(影子采样脚本的有界 fetcher 关闭重抓,预算按真实 HTTP 次数硬计)
        fetcher = DataFetcher()
        fetcher.nav_refetch_pages = False
        up2 = _Upstream(45, _three_pages(), first_try_overrides={2: RuntimeError("timeout")})
        monkeypatch.setattr(fetcher.session, "get", up2.get)
        assert fetcher.get_nav_full(code, max_pages=250, require_complete=True) == []
        assert up2.calls.count(2) == 1

    def test_bounded_shadow_fetcher_disables_refetch(self):
        from scripts.replay_factor_pool import bounded_shadow_nav_fetcher
        with bounded_shadow_nav_fetcher() as fetcher:
            assert fetcher.nav_refetch_pages is False
        assert DataFetcher().nav_refetch_pages is True

    def test_clean_fetch_makes_no_extra_requests(self, monkeypatch):
        code = "T37006"
        _clear(code)
        up = _Upstream(45, _three_pages())
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        out = FETCHER.get_nav_full(code, max_pages=250, require_complete=True)
        assert len(out) == 45
        assert sorted(up.calls) == [1, 2, 3]
        assert [r["FSRQ"] for r in out] == sorted((r["FSRQ"] for r in out), reverse=True)

    @pytest.mark.parametrize("strict", [True, False])
    def test_probe_page_one_misrouted_is_refetched(self, monkeypatch, strict):
        # 探针页(page 1)本身被上游错成 page 2 内容:重复日期涉及 {1, 2} → 两页都重抓
        code = f"T37007{int(strict)}"
        _clear(code)
        up = _Upstream(45, _three_pages(), first_try_overrides={1: _page("2024-02")})
        monkeypatch.setattr(FETCHER.session, "get", up.get)
        out = FETCHER.get_nav_full(code, max_pages=250, require_complete=strict)
        assert len(out) == 45 and len({r["FSRQ"] for r in out}) == 45
        assert up.calls.count(1) == 2 and up.calls.count(2) == 2


class TestHistoryPolicy:
    """v1.12.12:历史官净专用 Session / 超时 / 总预算；不传 policy 时行为不变。"""

    def test_policy_uses_its_session_and_timeouts(self, monkeypatch):
        code = "HP0001"
        _clear(code)
        up = _Upstream(45, _three_pages())
        timeouts = []

        class _Session:
            def get(self, url, params=None, **kwargs):
                timeouts.append(kwargs.get("timeout"))
                return up.get(url, params=params)

        def shared_get(*_args, **_kwargs):
            raise AssertionError("历史官净不应走共享 SESSION")

        monkeypatch.setattr(FETCHER.session, "get", shared_get)
        policy = core_data.NavHistoryPolicy(session=_Session())
        out = FETCHER.get_nav_full(code, max_pages=250, require_complete=True, policy=policy)
        assert len(out) == 45
        assert timeouts and all(t == (core_data.NAV_HISTORY_CONNECT_TIMEOUT, core_data.NAV_HISTORY_READ_TIMEOUT)
                                for t in timeouts)

    def test_exhausted_budget_sends_no_request_and_caches_nothing(self, monkeypatch):
        code = "HP0002"
        _clear(code)
        up = _Upstream(45, _three_pages())
        policy = core_data.NavHistoryPolicy(session=up, deadline=0.0)
        assert policy.exhausted() and policy.request_timeout() is None
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True, policy=policy) == []
        assert up.calls == []
        assert FETCHER._nav_full_cache.get(code) is None

    def test_budget_running_out_mid_fetch_fails_remaining_pages(self, monkeypatch):
        code = "HP0003"
        _clear(code)
        state = {"now": 100.0}
        monkeypatch.setattr(core_data.time, "monotonic", lambda: state["now"])
        up = _Upstream(45, _three_pages())

        class _Session:
            def get(self, url, params=None, **kwargs):
                response = up.get(url, params=params)
                state["now"] = 200.0            # 首包回来后预算即耗尽
                return response

        policy = core_data.NavHistoryPolicy(session=_Session(), deadline=150.0)
        assert FETCHER.get_nav_full(code, max_pages=250, require_complete=True, policy=policy) == []
        assert up.calls == [1]                  # 预算外不再发分页请求，也不顺序重抓
        assert FETCHER._nav_full_cache.get(code) is None

    def test_dedicated_session_has_no_hidden_retries(self):
        # urllib3 自动重试会按 Retry-After 休眠、在截止时间之外再发请求；重试改由 policy 显式执行。
        adapter = core_data.NAV_HISTORY_SESSION.get_adapter("https://api.fund.eastmoney.com/")
        assert adapter.max_retries.total == 0

    def test_policy_retries_once_inside_budget_and_ignores_retry_after(self, monkeypatch):
        state = {"now": 100.0}
        sleeps = []
        monkeypatch.setattr(core_data.time, "monotonic", lambda: state["now"])
        monkeypatch.setattr(core_data.time, "sleep", lambda seconds: sleeps.append(seconds))

        class _Busy:
            status_code = 503
            headers = {"Retry-After": "120"}
            closed = False

            def close(self):
                self.closed = True

        responses = [_Busy(), _Busy()]
        calls = []

        class _Session:
            def get(self, url, **kwargs):
                calls.append(kwargs["timeout"])
                return responses[len(calls) - 1]

        policy = core_data.NavHistoryPolicy(session=_Session(), deadline=160.0)
        last = policy.get("https://example.invalid/lsjz", params={})
        assert last is responses[1] and responses[0].closed
        assert sleeps == [core_data.NAV_HISTORY_RETRY_BACKOFF]      # 只等自己的短退避，不等 120 秒
        assert len(calls) == 1 + core_data.NAV_HISTORY_RETRIES

    def test_policy_retries_connection_errors_then_raises(self, monkeypatch):
        import requests

        monkeypatch.setattr(core_data.time, "sleep", lambda _seconds: None)
        calls = []

        class _Session:
            def get(self, url, **kwargs):
                calls.append(url)
                raise requests.exceptions.ConnectTimeout("slow")

        with pytest.raises(requests.exceptions.ConnectTimeout):
            core_data.NavHistoryPolicy(session=_Session()).get("https://example.invalid/lsjz")
        assert len(calls) == 1 + core_data.NAV_HISTORY_RETRIES

    def test_policy_skips_retry_when_backoff_would_overrun_budget(self, monkeypatch):
        import requests

        state = {"now": 100.0}
        monkeypatch.setattr(core_data.time, "monotonic", lambda: state["now"])
        monkeypatch.setattr(core_data.time, "sleep", lambda _seconds: pytest.fail("预算不够时不应等待"))
        calls = []

        class _Session:
            def get(self, url, **kwargs):
                calls.append(kwargs["timeout"])
                state["now"] = 159.9                    # 首个请求耗到只剩 0.1 秒
                raise requests.exceptions.ReadTimeout("slow")

        policy = core_data.NavHistoryPolicy(session=_Session(), deadline=160.0)
        with pytest.raises(requests.exceptions.ReadTimeout):
            policy.get("https://example.invalid/lsjz")
        assert len(calls) == 1

    def test_policy_never_requests_after_deadline(self):
        class _Session:
            def get(self, url, **kwargs):
                raise AssertionError("预算用完后不应再发请求")

        with pytest.raises(core_data.NavHistoryBudgetExhausted):
            core_data.NavHistoryPolicy(session=_Session(), deadline=0.0).get("https://example.invalid/lsjz")


@pytest.mark.parametrize("bad", [20240301, None, "2024-02-31", "2999-01-01"])
def test_invalid_dates_never_reach_sort_or_cache(monkeypatch, bad):
    pages = _three_pages()
    pages[1][0]["FSRQ"] = bad
    monkeypatch.setattr(FETCHER, "session", _Upstream(45, pages))
    for strict in (False, True):
        rows = FETCHER.get_nav_full("990881", require_complete=strict)
        assert len(rows) == (0 if strict else 44)
        assert FETCHER._nav_full_cache.get("990881") is None
