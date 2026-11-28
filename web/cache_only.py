"""辅助快照投影的只读闸：任何缓存 miss 都中止，绝不触网或写盘。"""

from contextlib import contextmanager
from contextvars import ContextVar


_CACHE_ONLY = ContextVar("dashboard_cache_only", default=False)


class CacheOnlyMiss(RuntimeError):
    """辅助投影需要触网或补写缓存；调用方应静默放弃持久快照。"""


@contextmanager
def cache_only_reads():
    token = _CACHE_ONLY.set(True)
    try:
        yield
    finally:
        _CACHE_ONLY.reset(token)


def enabled() -> bool:
    return _CACHE_ONLY.get()
