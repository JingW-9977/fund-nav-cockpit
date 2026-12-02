"""缓存分片读盘副本(`quant_cache_store._memo`)只留最近 `_MEMO_TTL` 秒内读过的。

此前副本只在 2 秒内复用，过期后却一直留到进程结束：读过哪个分片就留一份，整表读一次就是整份缓存常驻。
这里钉住：过期副本在下一次读盘时从最旧的一头清掉、重读的排到末尾;TTL 内复用不重复解析且返回独立副本;
文件变了或被作废时照旧重读;读盘期间文件被改写或删除时，慢读线程不把旧版放进表、不顶掉别的线程放进去的新版;
多线程同时读写后表里只剩磁盘当前版本。
"""
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from core import quant_cache_store as qstore


class _Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now


class _CountingJson:
    """只给 json.load 计数，其余属性照常转给标准库。"""

    def __init__(self):
        self.loads = 0

    def __getattr__(self, name):
        return getattr(json, name)

    def load(self, handle):
        self.loads += 1
        return json.load(handle)


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(qstore, "time", SimpleNamespace(monotonic=fake.monotonic, time=time.time,
                                                        perf_counter=time.perf_counter))
    qstore._memo.clear()
    yield fake
    qstore._memo.clear()


def _files(tmp_path, *names):
    paths = []
    for name in names:
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({"name": name}), encoding="utf-8")
        paths.append(path)
    return paths


def test_expired_copies_are_dropped_oldest_first(tmp_path, clock):
    a, b, c = _files(tmp_path, "a", "b", "c")
    assert qstore.read_json(a) == {"name": "a"}
    clock.now += 1.0
    qstore.read_json(b)
    assert list(qstore._memo) == [str(a), str(b)]
    clock.now += 1.5                      # a 已 2.5 秒，过期;b 1.5 秒
    qstore.read_json(c)
    assert list(qstore._memo) == [str(b), str(c)]
    clock.now += 0.6                      # b 2.1 秒，过期;a 重读后排到末尾
    qstore.read_json(a)
    assert list(qstore._memo) == [str(c), str(a)]


def test_full_scan_copies_do_not_outlive_ttl(tmp_path, clock):
    paths = _files(tmp_path, *(f"f{i}" for i in range(50)))
    for path in paths:
        qstore.read_json(path)
    assert len(qstore._memo) == 50
    clock.now += qstore._MEMO_TTL
    [later] = _files(tmp_path, "later")
    qstore.read_json(later)
    assert list(qstore._memo) == [str(later)]


def test_hit_within_ttl_skips_parse_and_returns_independent_copy(tmp_path, clock, monkeypatch):
    counting = _CountingJson()
    monkeypatch.setattr(qstore, "json", counting)
    [a] = _files(tmp_path, "a")
    first = qstore.read_json(a)
    clock.now += 1.9
    second = qstore.read_json(a)
    assert counting.loads == 1
    first["name"] = "changed"
    assert second == {"name": "a"}
    assert qstore.read_json(a) == {"name": "a"}
    assert counting.loads == 1
    clock.now += 0.2                      # 距存入 2.1 秒，过期后重新解析
    assert qstore.read_json(a) == {"name": "a"}
    assert counting.loads == 2


def test_changed_or_invalidated_file_is_reread(tmp_path, clock, monkeypatch):
    counting = _CountingJson()
    monkeypatch.setattr(qstore, "json", counting)
    [a] = _files(tmp_path, "a")
    qstore.read_json(a)
    a.write_text(json.dumps({"name": "a2", "pad": "x"}), encoding="utf-8")
    assert qstore.read_json(a) == {"name": "a2", "pad": "x"}
    assert counting.loads == 2
    qstore.invalidate(a)
    assert str(a) not in qstore._memo
    qstore.read_json(a)
    assert counting.loads == 3
    a.unlink()
    assert qstore.read_json(a) is None
    assert str(a) not in qstore._memo


class _InterleavingJson(_CountingJson):
    """第一次解析完、还没放进副本表时执行 `between`,模拟慢线程停在进锁之前、别的线程插进来。"""

    def __init__(self, between):
        super().__init__()
        self._between = between

    def load(self, handle):
        value = super().load(handle)
        between, self._between = self._between, None
        if between is not None:
            between()
        return value


def test_slow_reader_does_not_replace_newer_copy(tmp_path, clock, monkeypatch):
    [a] = _files(tmp_path, "a")

    def rewrite_then_other_thread_reads():
        a.write_text(json.dumps({"name": "a2", "pad": "x"}), encoding="utf-8")
        qstore.invalidate(a)
        assert qstore.read_json(a) == {"name": "a2", "pad": "x"}

    hooked = _InterleavingJson(rewrite_then_other_thread_reads)
    monkeypatch.setattr(qstore, "json", hooked)
    assert qstore.read_json(a) == {"name": "a"}      # 慢线程返回它读盘那一刻的内容
    assert hooked.loads == 2
    assert qstore.read_json(a) == {"name": "a2", "pad": "x"}
    assert hooked.loads == 2                         # 新版副本还在表里，没有被慢线程顶掉


def test_slow_reader_does_not_put_back_deleted_file(tmp_path, clock, monkeypatch):
    [a] = _files(tmp_path, "a")

    def delete_and_invalidate():
        a.unlink()
        qstore.invalidate(a)

    monkeypatch.setattr(qstore, "json", _InterleavingJson(delete_and_invalidate))
    assert qstore.read_json(a) == {"name": "a"}
    assert str(a) not in qstore._memo
    assert qstore.read_json(a) is None


def test_concurrent_reads_and_rewrites_leave_only_current_copies(tmp_path):
    qstore._memo.clear()
    paths = _files(tmp_path, *(f"c{i}" for i in range(8)))
    versions = {str(path): [{"name": path.stem}] for path in paths}
    stop = threading.Event()
    errors = []

    def writer():
        n = 0
        while not stop.is_set():
            path = paths[n % len(paths)]
            n += 1
            value = {"name": path.stem, "n": n}
            versions[str(path)].append(value)        # 先登记再落盘：读者读到的一定在登记里
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(value), encoding="utf-8")
            os.replace(tmp, path)                    # 与正式写盘一样整文件替换
            qstore.invalidate(path)

    def reader():
        try:
            while not stop.is_set():
                for path in paths:
                    got = qstore.read_json(path)
                    if got not in versions[str(path)]:
                        errors.append((str(path), got))
        except Exception as exc:  # noqa: BLE001 —— 线程里的异常带回主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer)]
    for thread in threads:
        thread.start()
    time.sleep(0.5)
    stop.set()
    for thread in threads:
        thread.join(10)
    assert not errors
    # 写者停下后：表里每条副本都是磁盘当前版本(慢读线程没把旧版放回去),且按存入时刻从旧到新排
    for key, (stamp, _stored_at, value) in qstore._memo.items():
        assert stamp == qstore.identity(key)
        assert value == versions[key][-1]
    stored = [entry[1] for entry in qstore._memo.values()]
    assert stored == sorted(stored)
    for path in paths:
        assert qstore.read_json(path) == versions[str(path)][-1]
    qstore._memo.clear()
