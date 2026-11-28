"""v1.6.16(deep-audit)补缺口:monitor_service 的 fund_list_key 指纹归一 + single-flight 缓存。

此前 monitor_service 无任何专属测试。核心不变量:
- fund_list_key 用 str(D(.., PLACES_*)) 量化:Decimal("100") 与 Decimal("100.00")(旧 funds.json
  经 _decimalize 保留任意小数位 / 新写入走 quantize,两路径并存)必须归一为同一指纹 → 命中缓存。
  否则改持仓字段后 5s(monitor_result TTL)内读旧值(record_daily_snapshot 拿旧 shares 算今日点)。
- 持仓值真变(份额 100→200)→ 指纹失配 → 重抓。
- record_daily_snapshot 只在真正刷新(miss)后调用一次,缓存命中不重复记。
run_monitor 走真实网络,故 patch 掉;指纹归一是纯函数逻辑,完全可隔离单测。
"""
from decimal import Decimal

import pytest

from web import cache_state
from web.services import monitor_service as ms
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份;
#    原先 monkeypatch / patch 模块级 `load_funds` 的写法改成打在 STORE 上。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


@pytest.fixture(autouse=True)
def _reset_monitor_cache():
    # v1.9.0:MONITOR_RESULT_CACHE 改为 {scope: slot},清空 = 全 scope 失效
    cache_state.MONITOR_RESULT_CACHE.clear()
    yield
    cache_state.MONITOR_RESULT_CACHE.clear()


def _patch_engine(monkeypatch, counters):
    def fake_run(fund_list, store=None):
        counters["run"] += 1
        return [], {}, [], {}  # (results, market_times, settled_msgs, summary)

    monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
    monkeypatch.setattr(ms, "record_daily_snapshot",
                        lambda d, store=None: counters.__setitem__("snap", counters["snap"] + 1))


def test_fingerprint_normalizes_decimal_representation(monkeypatch):
    c = {"run": 0, "snap": 0}
    _patch_engine(monkeypatch, c)
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("100"), "cost": Decimal("1")}])
    ms.get_monitor_result(store=STORE)
    assert c["run"] == 1
    # 同值不同写法:Decimal("100.00") / Decimal("1.0000") —— 必须命中缓存(指纹经 quantize 归一)
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("100.00"), "cost": Decimal("1.0000")}])
    out = ms.get_monitor_result(store=STORE)
    assert c["run"] == 1          # 未重抓
    assert out["cached"] is True


def test_fingerprint_miss_on_value_change(monkeypatch):
    c = {"run": 0, "snap": 0}
    _patch_engine(monkeypatch, c)
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("100"), "cost": Decimal("1")}])
    ms.get_monitor_result(store=STORE)
    assert c["run"] == 1
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("200"), "cost": Decimal("1")}])
    ms.get_monitor_result(store=STORE)
    assert c["run"] == 2          # 份额真变 → 指纹失配 → 重抓


def test_server_elapsed_ms_is_service_time_not_cache_age(monkeypatch):
    """v1.9.44 口径修正:命中缓存时 `server_elapsed_ms` = **本次服务耗时**,不是缓存年龄。

    旧实现返回 `now - slot["ts"]`,槽越旧数字越大(TTL 5s 内可到 ~5000ms),而前端刷新按钮
    与摘要栏把它当「服务端 Xms」展示 —— 读起来像「越走缓存越慢」,与事实相反。
    这里把槽的时间戳往回拨 4 秒(仍在 TTL 内)制造「老缓存」,断言返回值仍是毫秒级。
    """
    c = {"run": 0, "snap": 0}
    _patch_engine(monkeypatch, c)
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("100"), "cost": Decimal("1")}])
    ms.get_monitor_result(store=STORE)
    assert c["run"] == 1
    with cache_state.MONITOR_CACHE_LOCK:
        slot = cache_state.monitor_result_slot(STORE.username)   # T57:scope = 用户名
        slot["ts"] = slot["ts"] - 4.0          # 4 秒前刷新的槽,TTL(5s)内仍命中
    out = ms.get_monitor_result(store=STORE)
    assert c["run"] == 1                       # 仍是命中,没重抓
    assert out["cached"] is True
    assert isinstance(out["server_elapsed_ms"], float)   # 类型契约:恒 float,消费方直接求和
    assert out["server_elapsed_ms"] < 1000     # 旧口径这里会是 ~4000
    assert out["server_elapsed_ms"] >= 0


def test_snapshot_recorded_on_refresh_not_on_hit(monkeypatch):
    c = {"run": 0, "snap": 0}
    _patch_engine(monkeypatch, c)
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("100"), "cost": Decimal("1")}])
    ms.get_monitor_result(store=STORE)       # miss → 记一次快照
    assert c["snap"] == 1
    ms.get_monitor_result(store=STORE)       # hit → 不再记
    assert c["snap"] == 1


# ── v1.10.12:后台收益构建可接受更旧的 monitor 结果(不排队等 refresh 锁)────────

def _seed_slot(monkeypatch, age_seconds, counters):
    """槽里放一份 age_seconds 秒前的结果,指纹 / 代次都匹配 —— 只剩年龄一个变量。"""
    import time as _time
    _patch_engine(monkeypatch, counters)
    fund_list = [{"code": "X", "shares": Decimal("100"), "cost": Decimal("1")}]
    monkeypatch.setattr(STORE, "load_funds", lambda: fund_list)
    with cache_state.MONITOR_CACHE_LOCK:
        slot = cache_state.monitor_result_slot(STORE.username)   # T57:scope = 用户名
        slot["data"] = {"results": [], "market_times": {}, "settled_msgs": [], "summary": {},
                        "server_elapsed_ms": 0.0, "fund_list": fund_list, "cached": False,
                        "quote_snapshot": None}
        slot["ts"] = _time.time() - age_seconds
        slot["fund_list_snapshot"] = ms._fund_list_key(fund_list)
        slot["generation"] = cache_state.cache_generation("monitor_result", STORE.username)


def test_accept_monitor_age_serves_30s_old_slot_without_running_monitor(monkeypatch):
    c = {"run": 0, "snap": 0}
    _seed_slot(monkeypatch, 30, c)
    with ms.accept_monitor_age(60):
        assert ms.accepted_monitor_age() == 60.0
        data = ms.get_monitor_result(store=STORE)
    assert c["run"] == 0 and data["cached"] is True
    assert ms.accepted_monitor_age() is None            # 退出即恢复


def test_default_ttl_still_five_seconds_outside_the_context(monkeypatch):
    c = {"run": 0, "snap": 0}
    _seed_slot(monkeypatch, 30, c)
    ms.get_monitor_result(store=STORE)
    assert c["run"] == 1


def test_accept_monitor_age_never_tightens_and_still_checks_fingerprint(monkeypatch):
    c = {"run": 0, "snap": 0}
    _seed_slot(monkeypatch, 3, c)
    with ms.accept_monitor_age(1):                       # 比 5s 更紧 → 仍按 5s
        ms.get_monitor_result(store=STORE)
    assert c["run"] == 0
    # 持仓变了:年龄再宽也不命中
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "X", "shares": Decimal("200"), "cost": Decimal("1")}])
    with ms.accept_monitor_age(600):
        ms.get_monitor_result(store=STORE)
    assert c["run"] == 1


def test_positions_result_honours_accepted_age(monkeypatch):
    c = {"run": 0, "snap": 0}
    _seed_slot(monkeypatch, 30, c)
    monkeypatch.setattr(ms, "build_positions_payload", lambda data, store=None: {"ok": True})
    with ms.accept_monitor_age(60):
        assert ms.get_positions_result(store=STORE) == {"ok": True}
    assert c["run"] == 0
    assert ms.get_positions_result(store=STORE) == {"ok": True}
    assert c["run"] == 1
