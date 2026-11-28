"""记录页面实际读取的资源身份，避免给旧内容贴上新文件版本。"""

from contextlib import contextmanager
from contextvars import ContextVar

_CURRENT = ContextVar("dashboard_projection_facts", default=None)


class ProjectionFacts:
    """同一构建读到两个版本，或收尾发现漂移，都不签发持久化证明。"""

    def __init__(self):
        self.reads = {}
        self.valid = True

    def record(self, key, identity, reader):
        previous = self.reads.get(key)
        if previous is not None and previous[0] != identity:
            self.valid = False
        self.reads[key] = (identity, reader)

    def current(self):
        return self.valid and all(reader() == identity for identity, reader in self.reads.values())


@contextmanager
def capture_projection_facts():
    """证明只存内存，不向响应泄露文件路径或账户数据。"""
    facts = ProjectionFacts()
    token = _CURRENT.set(facts)
    try:
        yield facts
    finally:
        _CURRENT.reset(token)


def record_projection_read(key, identity, reader):
    """普通 API 路径没有观察者，保持零行为变化。"""
    facts = _CURRENT.get()
    if facts is not None:
        facts.record(key, identity, reader)


def reject_projection_proof():
    """取数发生竞争时仍可完成响应，只放弃直接持久化。"""
    facts = _CURRENT.get()
    if facts is not None:
        facts.valid = False
