"""v1.12.53:首页回显链路的请求内计时 —— 身份核对、金额依据、整次读取与 JSON 渲染。

只验证观测落点与「不改业务结果」:阶段名静态、记忆命中计数为 0、异常路径照记、渲染字节不变。
不触网、不写真实 data/(缓存与资金文件全在 tmp_path)。
"""
import json
import time
from types import SimpleNamespace

import pytest

from core import config, nav_confirm_log, quant_cache_store as qstore
from web import dashboard_identity
from web.decimal_utils import DecimalJSONResponse
from web.observability import RequestObservation, bind_observation, unbind_observation
from web.services import page_refresh as service
from web.services.page_refresh import BuiltPage, PageRefresh


def _entry(nav):
    return {"actual": {"nav": nav, "date": "2026-10-23"}, "actual_ts": time.time(),
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "pending_estimates": {}}


@pytest.fixture
def account(tmp_path, monkeypatch):
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    qstore._memo.clear()
    dashboard_identity.clear_memos()
    config.save_cache({"000001": _entry(1.0), "000002": _entry(2.0)})
    root = tmp_path / "carol"
    root.mkdir()
    store = SimpleNamespace(username="carol", root=root, funds_file=root / "funds.json",
                            user_cache_file=root / "user_cache.json")
    nav = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", nav)
    config.save_json_file(store.funds_file, {"funds": [{"code": "000001"}, {"code": "000002"}]})
    config.save_json_file(store.user_cache_file, {"funds": {}})
    config.save_json_file(nav, {"funds": {}})
    yield store
    dashboard_identity.clear_memos()


def _observed(fn):
    obs = RequestObservation("req-timing")
    token = bind_observation(obs)
    try:
        result = fn()
    finally:
        unbind_observation(token)
    stages = {name: count for name, _ms, count in obs.stages_snapshot()}
    return result, stages, dict(obs.metrics_snapshot()), obs


def test_money_basis_records_time_cpu_and_read_counts(account):
    codes = ("000001", "000002")
    dashboard_identity.clear_memos()          # 夹具写分片时已登记事实；这里量按正文重读的计数
    digest, stages, metrics, obs = _observed(lambda: dashboard_identity.money_basis(account, codes))
    assert stages["identity_money"] == 1 and stages["identity_money_cpu"] == 1
    assert metrics == {"identity_entries_read": 2, "identity_money_rounds": 1}
    assert obs.dropped == 0

    again, _stages, hit_metrics, _obs = _observed(lambda: dashboard_identity.money_basis(account, codes))
    assert again == digest
    assert hit_metrics == {"identity_entries_read": 0, "identity_money_rounds": 0}


def test_money_basis_timing_does_not_change_digest_without_observation(account):
    codes = ("000001", "000002")
    observed, _stages, _metrics, _obs = _observed(lambda: dashboard_identity.money_basis(account, codes))
    dashboard_identity.clear_memos()
    assert dashboard_identity.money_basis(account, codes) == observed


def test_money_basis_failure_still_records_timing(account, monkeypatch):
    def broken(_store, _codes, stats):
        stats["rounds"] = 3
        raise dashboard_identity.MoneyBasisChanged("首页金额依据读取期间发生变化")

    monkeypatch.setattr(dashboard_identity, "_money_basis", broken)
    obs = RequestObservation("req-failure")
    token = bind_observation(obs)
    try:
        with pytest.raises(dashboard_identity.MoneyBasisChanged):
            dashboard_identity.money_basis(account, ("000001",))
    finally:
        unbind_observation(token)
    assert {name for name, _ms, _n in obs.stages_snapshot()} == {"identity_money", "identity_money_cpu"}
    assert dict(obs.metrics_snapshot())["identity_money_rounds"] == 3


@pytest.fixture
def pages():
    manager = PageRefresh()
    manager.start()
    yield manager
    manager.stop()


def _wait_published(pages, key, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with pages._lock:
            entry = pages._entries.get(key)
            if entry is not None and entry.value is not None and key not in pages._running:
                return
        time.sleep(0.01)
    raise AssertionError("后台构建未在时限内发布")


def test_read_records_identity_check_once_pending_and_twice_when_serving(pages):
    key = ("dashboard", ("carol", "/tmp/carol"), ("nonadmin",))
    identity = {"day": "2026-10-26", "account": "carol", "funds": [1]}

    def read():
        return pages.read(key, lambda: "token", lambda: BuiltPage({"valuation": {}}),
                          persistent_token_reader=lambda: dict(identity))

    pending, stages, _metrics, _obs = _observed(read)
    assert pending.status_code == 202
    assert stages["page_identity"] == 1
    _wait_published(pages, key)
    served, stages, _metrics, _obs = _observed(read)
    assert served["refresh"]["state"] == "fresh"
    assert stages["page_identity"] == 2


def test_page_response_records_whole_read_even_when_pending(pages, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "PAGES", pages)
    store = SimpleNamespace(username="dave", root=tmp_path, funds_file=tmp_path / "funds.json")
    response, stages, _metrics, _obs = _observed(
        lambda: service.page_response("returns_bootstrap", store, lambda: BuiltPage({"ok": True})))
    assert response.status_code == 202
    assert stages["page_read"] == 1


def test_render_records_stage_and_keeps_bytes():
    content = {"name": "沪深300", "rate": 0.12, "items": [1, 2]}
    expected = json.dumps(content, ensure_ascii=False, allow_nan=False, indent=None,
                          separators=(",", ":")).encode("utf-8")
    response, stages, _metrics, _obs = _observed(lambda: DecimalJSONResponse(content))
    assert response.body == expected
    assert stages["response_render"] == 1
    assert DecimalJSONResponse(content).body == expected  # 无请求观测时照常渲染
