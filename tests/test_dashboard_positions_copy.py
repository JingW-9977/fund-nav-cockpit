"""首次首页只交接同账户、同次估值且未尝试写回的持仓工作副本。"""
from unittest.mock import Mock

import pytest

from core import config
from core.user_store import UserStore
from web import fund_ops
from web.projection_facts import capture_projection_facts


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    store = UserStore("alice")
    code = "000001"
    with store.lock:
        store.save_funds([{"code": code, "name": "测试", "shares": "1", "cost": "1",
                           "total_cost": "1", "created": "2026-01-05"}])
        store.save_user_cache({code: {"buy_ljjz_map": {"2026-01-05": {"dwjz": "1", "ljjz": "1"}}}})
    config.save_cache({code: {"public": 1}})
    data = {"fund_list": store.load_funds(), "_cache_view": config.load_cache_view([code])}
    monkeypatch.setattr(fund_ops, "_build_positions_from_cache", lambda cache, *_: cache)
    return store, data, code


@pytest.mark.parametrize("change", ["none", "private", "shared", "funds", "monitor", "account"])
def test_reuse_requires_stable_inputs(account, change):
    store, data, code = account
    with fund_ops.dashboard_positions_copy(), capture_projection_facts() as proof:
        first = fund_ops.build_positions_payload(data, store)
        if change == "private":
            with store.lock:
                store.save_user_cache({code: {"buy_ljjz_map": {"2026-01-05": {"dwjz": "2", "ljjz": "2"}}}})
        elif change == "shared":
            config.save_cache({code: {"public": 2}})
        elif change == "funds":
            data = dict(data, fund_list=list(data["fund_list"]))
        elif change == "monitor":
            data = dict(data, _cache_view=config.load_cache_view([code]))
        elif change == "account":
            # 同名账户的另一个对象，连文件身份和估值都相同，单独检验账户对象边界。
            store = UserStore(store.username)
        second = fund_ops.build_positions_payload(data, store)
    assert (first is second) == (change == "none")
    if change in {"private", "shared"}:
        assert not proof.current()
        assert second[code] != first[code]
    assert second is not data["_cache_view"]
    assert "buy_ljjz_map" not in first.baseline[code]


@pytest.mark.parametrize("attempt", ["write", "failed_write", "no_quote"])
def test_first_prefetch_cannot_hide_disk_state(account, monkeypatch, attempt):
    store, data, code = account
    with store.lock:
        store.save_user_cache({})
    responses = [{(code, "2026-01-05"): {"dwjz": "1.05", "ljjz": "1.05"}}] * 2
    fetch = Mock(side_effect=([{}] + responses[1:]) if attempt == "no_quote" else responses)
    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", lambda need: fetch() if need else {})
    with fund_ops.dashboard_positions_copy():
        with monkeypatch.context() as fault:
            if attempt == "failed_write":
                fault.setattr(UserStore, "save_user_cache", Mock(side_effect=OSError("模拟写入失败")))
            first = fund_ops.build_positions_payload(data, store)
        assert bool(store.load_user_cache()) == (attempt == "write")
        second = fund_ops.build_positions_payload(data, store)
    assert second is not first
    assert fetch.call_count == (1 if attempt == "write" else 2)
    assert store.load_user_cache()[code]["buy_ljjz_map"]["2026-01-05"]["ljjz"] == "1.05"
    assert "buy_ljjz_map" not in config.load_cache_view([code])[code]


def test_first_dashboard_shares_copy_from_history_with_portfolio(account, monkeypatch):
    from core.cache_view_capture import publish_cache_view
    from web import cache_state
    from web.services import api_service, monitor_service, snapshot_service

    store, data, code = account
    monkeypatch.delitem(cache_state.MONITOR_RESULT_CACHE, store.username, raising=False)
    monkeypatch.delitem(snapshot_service._LAST_SNAP_DATE, store.username, raising=False)
    seen = []

    def run(funds, store=None):
        publish_cache_view(data["_cache_view"])
        return [dict(funds[0], market_val="1", est_rate=0)], {}, [], {}

    def project(cache, funds, monitor):
        seen.append(cache)
        return {"positions": [{"code": code}], "total_rate": 0}

    monkeypatch.setattr(monitor_service.monitor_engine, "run_monitor", run)
    monkeypatch.setattr(fund_ops, "_build_positions_from_cache", project)
    page = api_service.get_dashboard_payload(store)
    assert page["portfolio"]["positions"] == [{"code": code}]
    assert len(seen) == 2 and seen[0] is seen[1]
    # 估值命中时只有 portfolio 一次，不能留存一份无消费者的工作副本。
    seen.clear()
    orig = api_service.get_watchlist_payload

    def watchlist(*args, **kwargs):
        assert fund_ops._PAGE_POSITIONS.get() is None
        return orig(*args, **kwargs)

    monkeypatch.setattr(api_service, "get_watchlist_payload", watchlist)
    api_service.get_dashboard_payload(store)
    assert len(seen) == 1
