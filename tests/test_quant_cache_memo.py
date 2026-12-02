"""缓存分片读盘副本(`quant_cache_store._memo`)只留最近 `_MEMO_TTL` 秒内读过的。

此前副本只在 2 秒内复用，过期后却一直留到进程结束：读过哪个分片就留一份，整表读一次就是整份缓存常驻。
这里钉住：过期副本在下一次读盘时从最旧的一头清掉、重读的排到末尾;TTL 内复用不重复解析且返回独立副本;
文件变了或被作废时照旧重读。
"""
import json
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
