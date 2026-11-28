"""web/cache_state.py 的 READ_CACHE_TTL / WRITE_INVALIDATION_KEYS 契约测试。

背景(V1 任务 1b):monitor_service.py 里两处曾用 `READ_CACHE_TTL.get("monitor_result", 30)`
兜底 —— 若 "monitor_result" 键被误删,会静默把 TTL 变成 30s(真值 5s)而不报错。已改成
下标访问 `READ_CACHE_TTL["monitor_result"]`,让配置键缺失直接 KeyError 暴露。

本文件锁**两层**:
  1. 字典真值本身(键存在 + 值 = 5);
  2. ★ **调用点**行为(v1.9.23 P2#6):只锁字典值防不住「有人把调用方改回 `.get(key, 30)`」——
     那样字典照样合法、测试照样绿,静默兜底却回来了。所以直接抠掉键跑真实调用路径,
     断言它**抛 KeyError**(fail-fast),而不是拿到某个默认 TTL 继续跑。

两条 TTL 读取路径的契约**故意不同**,别混:
  - `monitor_service`(本文件锁的)= **fail-fast**:TTL 是「结果缓存能复用多久」,键没了
    就是配置坏了,静默用 30s 会让首页拿到 6 倍陈旧的估值,必须炸出来。
  - `cache_state.get_cached_read` = **fail-safe**:`.get(kind, 0)` 的默认 0 表示「不缓存」,
    每次重建,方向是牺牲性能保正确,不会喂陈旧数据。见 `TestGetCachedReadIsFailSafe`。
"""
import pytest

from core import config
from core.user_store import UserStore
from web import cache_state
from web.cache_state import READ_CACHE_TTL, WRITE_INVALIDATION_KEYS
from web.services import monitor_service as ms


class TestReadCacheTTLContract:
    def test_monitor_and_monitor_result_keys_present(self):
        # 键缺失会让下标访问(monitor_service.py 的 fail-fast 改法)直接 KeyError,
        # 此测试提前在 CI 里暴露漏删,而不是等生产请求炸掉。
        assert "monitor" in READ_CACHE_TTL
        assert "monitor_result" in READ_CACHE_TTL

    def test_monitor_and_monitor_result_ttl_is_5_seconds(self):
        # 真值 = 5s(不是常被错记成的 30s;30s 是 funds/positions 的 TTL)。
        assert READ_CACHE_TTL["monitor"] == 5
        assert READ_CACHE_TTL["monitor_result"] == 5

    def test_write_invalidation_keys_cover_all_read_cache_ttl_keys(self):
        # 防新增读缓存 kind 时漏加进写失效名单,导致该 kind 的缓存在写操作后不会被清
        # (前端看到"操作没生效"的旧数据)。
        assert set(READ_CACHE_TTL.keys()) <= set(WRITE_INVALIDATION_KEYS)


@pytest.fixture
def store(monkeypatch, tmp_path):
    """DATA_DIR 隔离到 tmp + 一只干净基金;进程内读缓存前后各清一次,绝不碰真实 data/。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    s = UserStore("ttluser")
    s.ensure_dirs()
    with s.lock:
        s.save_funds([{"code": "005827", "name": "基金 A", "shares": "100",
                       "cost": "1.0", "total_cost": "100"}])
    yield s
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()


class TestMonitorServiceTTLLookupIsFailFast:
    """★ P2#6:锁**调用点**语义 —— 键缺失必须抛,不许静默拿默认值继续跑。

    抠键用 `monkeypatch.delitem`:`monitor_service` 是 `from web.cache_state import
    READ_CACHE_TTL`(绑的是同一个 dict 对象),改这个 dict 两侧同时可见,不需要重载模块。

    这三条用例只要有人把下标改回 `.get("monitor_result", 30)` 就会红:那时函数不再抛,
    `pytest.raises` 直接失败。
    """

    def test_read_cached_raises_when_key_missing(self, store, monkeypatch):
        monkeypatch.delitem(READ_CACHE_TTL, "monitor_result")
        with pytest.raises(KeyError, match="monitor_result"):
            ms._read_cached("ttluser", ())

    def test_get_monitor_result_raises_when_key_missing(self, store, monkeypatch):
        """真实入口(首页 /api/dashboard 的源头):TTL 查表在任何网络抓取**之前**,
        所以这条用例不会真去抓行情 —— 抛在 `_read_cached` 里。"""
        monkeypatch.delitem(READ_CACHE_TTL, "monitor_result")
        with pytest.raises(KeyError, match="monitor_result"):
            ms.get_monitor_result(store=store)

    def test_get_positions_result_raises_when_key_missing(self, store, monkeypatch):
        """第二个调用点(monitor_service.py 里共两处下标),同样必须 fail-fast。"""
        monkeypatch.delitem(READ_CACHE_TTL, "monitor_result")
        with pytest.raises(KeyError, match="monitor_result"):
            ms.get_positions_result(store=store)

    def test_read_cached_returns_none_without_raising_when_key_present(self, store):
        """负对照:键在时同一条路径**不抛**、缓存空则返回 None ——
        证明上面三条的 KeyError 来自被抠掉的键,不是这条路径本身就炸。"""
        assert ms._read_cached("ttluser", ()) is None


class TestGetCachedReadIsFailSafe:
    """对照契约:`get_cached_read` 的 `.get(kind, 0)` 不是同一个 bug。

    默认 0 = TTL 为 0 = **永不复用缓存**,每次重建。方向与 monitor_service 相反但同样安全:
    一个「宁可炸也不喂陈旧数据」,一个「宁可慢也不喂陈旧数据」。这条锁死默认值语义,
    防有人把 0 改成非零"默认 TTL" —— 那才会让未登记的 kind 静默吃到陈旧缓存。
    """

    def test_unknown_kind_never_serves_cached_data(self):
        calls = []

        def builder():
            calls.append(1)
            return {"n": len(calls)}

        try:
            first = cache_state.get_cached_read("__no_such_kind__", builder, scope="u1")
            second = cache_state.get_cached_read("__no_such_kind__", builder, scope="u1")
        finally:
            cache_state.READ_CACHE.pop(
                cache_state.scoped_key("u1", "__no_such_kind__"), None)
        assert first == {"n": 1} and second == {"n": 2}
        assert len(calls) == 2, "未登记 kind 必须每次重建(TTL 默认 0),不得静默复用缓存"
