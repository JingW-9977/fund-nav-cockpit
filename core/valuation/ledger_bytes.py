"""账本已核验字节的进程内有界缓存；不共享解析后的业务对象。"""
from collections import OrderedDict
import os
from threading import RLock

MAX_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 4096
_guard = RLock()
_entries = OrderedDict()
_size = 0


def clear():
    """清空字节与大小计数；不改变缓存上限。"""
    global _size
    with _guard:
        _entries.clear()
        _size = 0


def discard(key):
    """失效或失败后剔除本路径及摘要对应的旧字节。"""
    global _size
    with _guard:
        old = _entries.pop(key, None)
        if old is not None:
            _size -= len(old[1])


def get(key, stamp):
    """调用方每次核对完整文件身份；缓存不提供 TTL 兜底。"""
    with _guard:
        value = _entries.get(key)
        if value is not None and value[0] == stamp:
            _entries.move_to_end(key)
            return value[1]
        discard(key)
        return None


def put(key, stamp, payload):
    """仅放入同次打开核验过的不可变字节，双上限淘汰。"""
    global _size
    with _guard:
        discard(key)
        if MAX_ENTRIES <= 0 or len(payload) > MAX_BYTES:
            return
        while _entries and (len(_entries) >= MAX_ENTRIES or _size + len(payload) > MAX_BYTES):
            _old_key, old = _entries.popitem(last=False)
            _size -= len(old[1])
        _entries[key] = (stamp, payload)
        _size += len(payload)


def _after_fork():
    """子进程重新建锁并丢弃继承的字节，避免继承其他线程持有的锁。"""
    global _guard, _size
    _guard = RLock()
    _entries.clear()
    _size = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
