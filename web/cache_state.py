import time
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

_CACHE_LOCK = Lock()
# 跨模块共享的 MONITOR_RESULT_CACHE 锁:monitor_service 写、invalidate 写、读 getter 都必须持此锁,
# 避免两把不同锁保护同一 dict 时形成读写竞争(读到 fund_list_snapshot/data 半新半旧)
MONITOR_CACHE_LOCK = Lock()
_BUILDER_LOCKS = {}
_BUILDER_META_LOCK = Lock()

# v1.9.0 多用户:三个进程内读缓存全部按用户隔离 ——
#   READ_CACHE 键 = f"{scope}:{kind}"(scope = 用户名;TTL 仍按 kind 查表)
#   MONITOR_RESULT_CACHE = {scope: {"data", "ts", "fund_list_snapshot"}}
#   builder 单飞锁按 scoped key 注册
# DEFAULT_SCOPE:无用户上下文的系统级缓存槽(v1.10.18 T57 后业务链 store 必传,不再有 legacy 调用方落到这里)。
DEFAULT_SCOPE = "_global"

READ_CACHE = {}
READ_CACHE_TTL = {"funds": 30, "positions": 30, "monitor": 5, "monitor_result": 5}
MONITOR_RESULT_CACHE = {}
_INVALIDATION_VERSIONS = {}


# 进程隔离(web/services/build_jobs.py):builder 子进程在执行主进程请求时，以请求携带的主进程失效代次
# 回答 cache_generation —— 本进程的计数从不随主进程的写入失效。monitor 槽运行前取代次、运行后带着它写槽，
# 命中比对代次，因此每个槽绑定「触发这次运行的请求代次」，旧代次任务回填的槽新请求命不中。主进程从不设置。
_PARENT_GENERATIONS: ContextVar = ContextVar("fc_parent_generations", default=None)


@contextmanager
def parent_generations(mapping):
    """`{scoped_key(scope, kind): 代次元组}`;区间内 cache_generation 对这些键返回给定代次。"""
    token = _PARENT_GENERATIONS.set(dict(mapping or {}))
    try:
        yield
    finally:
        _PARENT_GENERATIONS.reset(token)


def cache_generation(kind, scope=None):
    """读结果绑定失效代次，防止在途旧构建覆盖刚发生的写操作。"""
    override = _PARENT_GENERATIONS.get()
    if override is not None:
        value = override.get(scoped_key(scope, kind))
        if value is not None:
            return tuple(value)
    with _CACHE_LOCK:
        return tuple(_INVALIDATION_VERSIONS.get(key, 0) for key in (
            "*", f"*:{kind}", scoped_key(scope, kind),
        ))

# v0.5.53:写失效 key 集中定义,新增写路径只需 invalidate_read_cache(*WRITE_INVALIDATION_KEYS),
# 避免漏清某个读缓存导致前端"操作没生效"(旧数据)。曾经只清 funds/positions/monitor*。
WRITE_INVALIDATION_KEYS = ("funds", "positions", "monitor", "monitor_result")


def scoped_key(scope, kind):
    return f"{scope or DEFAULT_SCOPE}:{kind}"


def monitor_result_slot(scope):
    """取该用户的 monitor 结果槽(不存在则建)。调用方必须持 MONITOR_CACHE_LOCK。"""
    return MONITOR_RESULT_CACHE.setdefault(
        scope or DEFAULT_SCOPE, {"data": None, "ts": 0, "fund_list_snapshot": None}
    )


def invalidate_read_cache(*kinds, scope=None):
    """清读缓存。scope=None = **全部用户**(系统级变更:锚覆盖 / 迁移 / legacy 调用方,
    过度失效安全侧);scope=用户名 = 只清该用户。"""
    with _CACHE_LOCK:
        version_keys = (["*"] if not kinds else
                        [f"*:{k}" if scope is None else scoped_key(scope, k) for k in kinds])
        for key in version_keys:
            _INVALIDATION_VERSIONS[key] = _INVALIDATION_VERSIONS.get(key, 0) + 1
        # positions 的失效同样代表监控结果需要重建。
        if kinds and ({"positions", "monitor"} & set(kinds)) and "monitor_result" not in kinds:
            key = "*:monitor_result" if scope is None else scoped_key(scope, "monitor_result")
            _INVALIDATION_VERSIONS[key] = _INVALIDATION_VERSIONS.get(key, 0) + 1
        if not kinds:
            READ_CACHE.clear()
        elif scope is None:
            suffixes = tuple(f":{k}" for k in kinds)
            for key in [k for k in READ_CACHE if k.endswith(suffixes)]:
                READ_CACHE.pop(key, None)
        else:
            for kind in kinds:
                READ_CACHE.pop(scoped_key(scope, kind), None)
    # v0.5.53 hotfix 语义保留:monitor/monitor_result/positions 任一命中都要清实时监控缓存。
    if not kinds or "monitor" in kinds or "monitor_result" in kinds or "positions" in kinds:
        with MONITOR_CACHE_LOCK:
            if scope is None:
                MONITOR_RESULT_CACHE.clear()
            else:
                MONITOR_RESULT_CACHE.pop(scope, None)


def _get_builder_lock(key):
    with _BUILDER_META_LOCK:
        if key not in _BUILDER_LOCKS:
            _BUILDER_LOCKS[key] = Lock()
        return _BUILDER_LOCKS[key]


def get_cached_read(kind, builder, scope=None):
    """按 (scope, kind) 读 TTL 缓存,miss 时单飞(per-key builder 锁)重建。

    TTL 按 kind 查 READ_CACHE_TTL;scope 缺省 DEFAULT_SCOPE(系统级槽)。"""
    key = scoped_key(scope, kind)
    now = time.time()
    with _CACHE_LOCK:
        cached = READ_CACHE.get(key)
        ttl = READ_CACHE_TTL.get(kind, 0)
        if cached and now - cached["ts"] < ttl:
            return cached["data"]
    builder_lock = _get_builder_lock(key)
    with builder_lock:
        with _CACHE_LOCK:
            cached = READ_CACHE.get(key)
            ttl = READ_CACHE_TTL.get(kind, 0)
            if cached and now - cached["ts"] < ttl:
                return cached["data"]
        generation = cache_generation(kind, scope)
        data = builder()
        with _CACHE_LOCK:
            current = tuple(_INVALIDATION_VERSIONS.get(k, 0) for k in (
                "*", f"*:{kind}", key,
            ))
            if current == generation:
                READ_CACHE[key] = {"ts": time.time(), "data": data}
        return data
