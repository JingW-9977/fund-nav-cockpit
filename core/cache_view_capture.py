"""把本轮已提交计算视图交给读侧，保持 core 不依赖 web。"""

from contextlib import contextmanager
from contextvars import ContextVar

_SINK = ContextVar("committed_cache_view", default=None)


@contextmanager
def capture_cache_view():
    """每轮独立容器，其他线程的账户轮次不会串入。"""
    result = {}
    token = _SINK.set(result)
    try:
        yield result
    finally:
        _SINK.reset(token)


def publish_cache_view(view):
    """只发布已提交视图；消费方复用前仍验证版本并复制。"""
    sink = _SINK.get()
    if sink is not None:
        sink["view"] = view
