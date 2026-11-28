"""T11 第④组(v1.12.23):api / monitor / error_history 三个服务的读取入口改吃 `FundTable.views`。

此前 `api_service._funds_view` / `monitor_service._load_fund_list` / `error_history_service` 各自
`sanitize_fund_list(store.load_funds(), ...)`,缓存作用域再用 `addressable_codes` 逐行复判取码;现在读取视图经
`funds_schema.read_views` 出自加载边界的一次分类，取码改 `funds_schema.view_codes`。这里钉住：视图与退役判据
逐位相同、缓存作用域的 code 只来自视图、服务不再导入 / 调用旧判据。
"""
import logging

import pytest

from core import config, fund_sanitizer
from tests.store_helpers import FakeStore
from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from web import cache_state
from web.services import api_service, error_history_service, monitor_service

_SERVICES = (api_service, monitor_service, error_history_service, monitor_mod)
_RETIRED = ("sanitize_fund_list", "addressable_rows", "addressable_codes")
_VIEW_CODES = ("110011", "005827", " 161725 ")


def _row(code, name="基金", **extra):
    return {"code": code, "name": name, "shares": "100", "cost": "1.5000", "total_cost": "150.00",
            "created": "2026-01-05", **extra}


def _raw():
    return [
        _row("005827"),
        {"code": "110011", "shares": "200", "cost": "1.0000", "total_cost": "200.00", "created": "2026-01-05"},
        _row(" 161725 "),
        "not-a-row",
        {"code": ["000001"], "name": "坏码"},
        {"code": "   ", "name": "空码"},
        {"name": "缺码"},
    ]


class _Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def _fresh_state():
    fund_sanitizer.reset_warn_state()
    cache_state.MONITOR_RESULT_CACHE.clear()
    yield
    fund_sanitizer.reset_warn_state()
    cache_state.MONITOR_RESULT_CACHE.clear()


@pytest.fixture
def no_row_predicates(monkeypatch):
    """服务不得再调用退役判据：源模块、web 薄壳，以及各服务模块里 `from ... import` 留下的本地绑定都打桩。"""
    def boom(*_args, **_kwargs):
        raise AssertionError("读取链不应再逐行跑 sanitize_fund_list / addressable_*")

    from web import fund_sanitizer as web_sanitizer
    for mod in (fund_sanitizer, web_sanitizer, *_SERVICES):
        for name in _RETIRED:
            monkeypatch.setattr(mod, name, boom, raising=False)


def _scope_spy(seen, result=None):
    def spy(*_args, **_kwargs):
        seen.append(config.current_cache_read_scope())
        if result is None:
            raise _Stop
        return result
    return spy


class TestLoaders:
    @pytest.mark.parametrize("read", [
        lambda store: api_service._funds_view(store, "valuation"),
        lambda store: api_service._funds_view(store, "dashboard"),
        lambda store: monitor_service._load_fund_list(store),
    ], ids=["api_valuation", "api_dashboard", "monitor"])
    def test_view_matches_retired_sanitize(self, read, no_row_predicates):
        rows = _raw()
        out = read(FakeStore(funds=rows))
        assert out == fund_sanitizer.project_fund_list(rows)
        assert out[0] is rows[0]

    def test_monitor_dirty_rows_warn_with_monitor_consumer(self, caplog):
        with caplog.at_level(logging.WARNING):
            monitor_service._load_fund_list(FakeStore(funds=_raw()))
        msgs = [r.getMessage() for r in caplog.records if r.name == "core.fund_sanitizer"]
        assert len(msgs) == 1 and "consumer=monitor" in msgs[0]


class TestCacheScopeFromViews:
    def test_monitor_result_scopes_cache_to_view_codes(self, monkeypatch, no_row_predicates):
        seen = []
        monkeypatch.setattr(monitor_service.monitor_engine, "run_monitor",
                            lambda fund_list, store=None: ([], {}, [], {}))
        monkeypatch.setattr(monitor_service, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(monitor_service, "_record_monitor_cache_size", _scope_spy(seen, result=True))
        monitor_service.get_monitor_result(store=FakeStore(funds=_raw()))
        assert seen == [tuple(sorted(_VIEW_CODES))]

    def test_valuation_scopes_cache_to_monitor_view_codes(self, monkeypatch, no_row_predicates):
        seen = []
        monkeypatch.setattr(api_service, "_cache_view", _scope_spy(seen))
        views = fund_sanitizer.project_fund_list(_raw())
        with pytest.raises(_Stop):
            api_service.get_valuation_payload(FakeStore(funds=_raw()), _monitor_data={"fund_list": views})
        assert seen == [tuple(sorted(_VIEW_CODES))]

    def test_watchlist_scopes_cache_to_view_codes(self, monkeypatch, no_row_predicates):
        seen = []
        monkeypatch.setattr(api_service, "_cache_view", _scope_spy(seen))
        with pytest.raises(_Stop):
            api_service.get_watchlist_payload(FakeStore(funds=_raw()))
        assert seen == [tuple(sorted(_VIEW_CODES))]

    def test_error_history_scopes_cache_to_view_codes(self, monkeypatch, no_row_predicates):
        seen = []
        monkeypatch.setattr(error_history_service, "load_cache_readonly", _scope_spy(seen, result={}))
        payload = error_history_service.build_error_history_payload(FakeStore(funds=_raw()))
        assert seen == [tuple(sorted(_VIEW_CODES))]
        assert payload["scope"] == "account"


class TestMonitorEngineScope:
    """TODO T11 第④组另列的引擎两处取码：`_reload_conflicted_view` 与 `_run_monitor` 的缓存载入。"""

    def test_reload_without_fund_list_scopes_to_view_codes(self, monkeypatch, no_row_predicates):
        seen = []
        monkeypatch.setattr(monitor_mod, "load_cache", _scope_spy(seen, result={}))
        store = FakeStore(funds=_raw())
        LiveMonitorEngine()._reload_conflicted_view(store)
        assert seen == [tuple(sorted(_VIEW_CODES))]

    def test_reload_with_fund_list_scopes_to_given_views(self, monkeypatch, no_row_predicates):
        seen = []
        monkeypatch.setattr(monitor_mod, "load_cache", _scope_spy(seen, result={}))
        views = fund_sanitizer.project_fund_list(_raw())[:1]
        LiveMonitorEngine()._reload_conflicted_view(FakeStore(funds=_raw()), views)
        assert seen == [("005827",)]


def test_services_no_longer_import_retired_predicates():
    for module in _SERVICES:
        for name in _RETIRED:
            assert not hasattr(module, name), f"{module.__name__} 仍导入退役判据 {name}"
