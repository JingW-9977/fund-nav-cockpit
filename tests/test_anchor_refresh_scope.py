"""跨账户自动锚刷新按 code 入队、限速和失败恢复回归。"""

from contextlib import nullcontext
from unittest.mock import patch

import pytest

from core.engine import monitor
from core.engine.monitor import LiveMonitorEngine


class FakePool:
    """手动推进任务，证明热路径不执行解析网络。"""

    def __init__(self):
        self.tasks = []
        self.fail_submit = False

    def submit(self, fn):
        if self.fail_submit:
            self.fail_submit = False
            raise RuntimeError("submit failed")
        self.tasks.append(fn)
        return object()

    def run_next(self):
        self.tasks.pop(0)()


def _rows(*codes):
    return [{"code": code, "name": f"基金{code}"} for code in codes]


def test_cross_account_unique_codes_and_cooldown(monkeypatch):
    """先跑账户不应吞掉后跑账户独有码；共享码只做一次。"""
    pool = FakePool()
    clock = [1000.0]
    calls = []
    monkeypatch.setattr(monitor, "GLOBAL_FETCH_POOL", pool)
    monkeypatch.setattr(monitor, "_anchor_refresh_process_lock", nullcontext)
    monkeypatch.setattr(monitor.time, "time", lambda: clock[0])
    monkeypatch.setattr(monitor, "refresh_holdings_anchors",
                        lambda rows, *, force: calls.append((rows, force)))
    engine = LiveMonitorEngine()

    engine._maybe_refresh_anchors(_rows("001111", "002222"))
    engine._maybe_refresh_anchors(_rows("002222", "003333"))
    assert calls == []
    assert len(pool.tasks) == 1
    pool.run_next()
    assert [rows[0]["code"] for rows, _ in calls] == ["001111", "002222", "003333"]
    assert all(force is False for _, force in calls)
    assert not pool.tasks

    engine._maybe_refresh_anchors(_rows("001111", "003333"))
    assert not pool.tasks
    clock[0] += monitor._ANCHOR_REFRESH_INTERVAL + 1
    engine._maybe_refresh_anchors(_rows("003333"))
    assert len(pool.tasks) == 1
    pool.run_next()
    assert [rows[0]["code"] for rows, _ in calls].count("003333") == 2


def test_new_account_joins_running_worker(monkeypatch):
    """后台解析期间追加的账户由同一 worker 继续处理。"""
    pool = FakePool()
    calls = []
    monkeypatch.setattr(monitor, "GLOBAL_FETCH_POOL", pool)
    monkeypatch.setattr(monitor, "_anchor_refresh_process_lock", nullcontext)
    engine = LiveMonitorEngine()

    def refresh(rows, *, force):
        code = rows[0]["code"]
        calls.append(code)
        assert force is False
        if code == "001111":
            engine._maybe_refresh_anchors(_rows("001111", "002222"))
            assert len(pool.tasks) == 0

    monkeypatch.setattr(monitor, "refresh_holdings_anchors", refresh)
    engine._maybe_refresh_anchors(_rows("001111"))
    pool.run_next()
    assert calls == ["001111", "002222"]
    assert not pool.tasks


def test_submit_failure_retains_queue_for_next_cycle(monkeypatch):
    """线程池拒绝提交时不消耗 code 冷却额度。"""
    pool = FakePool()
    pool.fail_submit = True
    calls = []
    monkeypatch.setattr(monitor, "GLOBAL_FETCH_POOL", pool)
    monkeypatch.setattr(monitor, "_anchor_refresh_process_lock", nullcontext)
    monkeypatch.setattr(monitor, "refresh_holdings_anchors",
                        lambda rows, *, force: calls.append(rows[0]["code"]))
    engine = LiveMonitorEngine()

    engine._maybe_refresh_anchors(_rows("001111"))
    assert not pool.tasks
    assert "001111" in engine._anchor_refresh_pending
    assert "001111" not in engine._anchor_refresh_recent
    engine._maybe_refresh_anchors(_rows("001111"))
    pool.run_next()
    assert calls == ["001111"]
    assert "001111" in engine._anchor_refresh_recent


def test_worker_exception_keeps_later_rows_and_failed_code_retryable(monkeypatch):
    """单码失败继续消费后续 code；下一轮重试失败码。"""
    pool = FakePool()
    clock = [1000.0]
    calls = []
    monkeypatch.setattr(monitor, "GLOBAL_FETCH_POOL", pool)
    monkeypatch.setattr(monitor, "_anchor_refresh_process_lock", nullcontext)
    monkeypatch.setattr(monitor.time, "time", lambda: clock[0])
    engine = LiveMonitorEngine()

    def refresh(rows, *, force):
        code = rows[0]["code"]
        calls.append(code)
        if code == "001111" and calls.count(code) == 1:
            raise RuntimeError("temporary failure")
        assert force is False

    monkeypatch.setattr(monitor, "refresh_holdings_anchors", refresh)
    engine._maybe_refresh_anchors(_rows("001111", "002222"))
    pool.run_next()
    assert calls == ["001111", "002222"]
    assert "001111" not in engine._anchor_refresh_recent
    assert "001111" in engine._anchor_refresh_failed
    assert "002222" in engine._anchor_refresh_recent
    engine._maybe_refresh_anchors(_rows("001111", "002222"))
    assert not pool.tasks, "失败码须短退避，不能每轮热重试"
    clock[0] += monitor._ANCHOR_REFRESH_FAILURE_BACKOFF + 1
    engine._maybe_refresh_anchors(_rows("001111", "002222"))
    pool.run_next()
    assert calls == ["001111", "002222", "001111"]


def test_off_switch_and_bounded_queue(monkeypatch):
    """关闭自动解析零提交；队列满额的 code 在下一轮仍可加入。"""
    pool = FakePool()
    calls = []
    monkeypatch.setattr(monitor, "GLOBAL_FETCH_POOL", pool)
    monkeypatch.setattr(monitor, "_anchor_refresh_process_lock", nullcontext)
    monkeypatch.setattr(monitor, "refresh_holdings_anchors",
                        lambda rows, *, force: calls.append(rows[0]["code"]))
    engine = LiveMonitorEngine()

    with patch.object(monitor, "_AUTO_ANCHOR_ENABLED", False):
        engine._maybe_refresh_anchors(_rows("001111"))
    assert not pool.tasks
    monkeypatch.setattr(monitor, "_ANCHOR_REFRESH_MAX_PENDING", 1)
    engine._maybe_refresh_anchors(_rows("001111", "002222"))
    assert list(engine._anchor_refresh_pending) == ["001111"]
    pool.run_next()
    engine._maybe_refresh_anchors(_rows("002222"))
    pool.run_next()
    assert calls == ["001111", "002222"]


@pytest.mark.parametrize("data_dir_as_str", [False, True])
def test_process_lock_uses_current_data_dir(tmp_path, monkeypatch, data_dir_as_str):
    """Path/str 注入均按调用时 DATA_DIR 解析，真 flock 只落临时目录。"""
    data_dir = str(tmp_path) if data_dir_as_str else tmp_path
    monkeypatch.setattr(monitor._core_config, "DATA_DIR", data_dir)
    lock = monitor._anchor_refresh_process_lock()
    assert lock._lock_path == tmp_path / ".anchor_refresh.lock"
    assert monitor._anchor_refresh_process_lock() is lock
    with lock:
        with monitor._anchor_refresh_process_lock():
            assert lock._lock_path.is_file()
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    monkeypatch.setattr(monitor._core_config, "DATA_DIR", other_dir)
    other_lock = monitor._anchor_refresh_process_lock()
    assert other_lock is not lock
    assert other_lock._lock_path == other_dir / ".anchor_refresh.lock"
    with other_lock:
        assert other_lock._lock_path.is_file()
    assert set(tmp_path.iterdir()) == {
        tmp_path / ".anchor_refresh.lock", other_dir,
    }
