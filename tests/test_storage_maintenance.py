"""账本维护的生命周期与重试回归；不访问真实运行数据。"""
from threading import Event

from core import config
from web.services import storage_maintenance as service


def test_short_lifespan_does_not_touch_storage(monkeypatch):
    monkeypatch.setattr(service, "PERIOD_SECONDS", 60)
    called = []
    monkeypatch.setattr(service.ledger_v3, "collect_garbage", lambda *a, **k: called.append(1))
    worker = service.LedgerMaintenance()
    assert worker.start() is True
    assert worker.start() is False
    worker.stop()
    assert called == []
    assert worker._thread is None


def test_worker_retries_failure_and_keeps_cursor(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "PERIOD_SECONDS", 0.005)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    reached = Event()
    cursors = []

    def collect(path, *, cursor, stop):
        assert path == tmp_path / "valuation_replay_ledger.json"
        cursors.append(cursor)
        if len(cursors) == 1:
            raise OSError("simulated failure")
        if len(cursors) >= 3:
            reached.set()
        return {"cursor": "next", "scanned": 1, "removed": 1,
                "backlog": 0, "skipped": 0, "failed": 0}

    monkeypatch.setattr(service.ledger_v3, "collect_garbage", collect)
    worker = service.LedgerMaintenance()
    worker.start()
    try:
        assert reached.wait(2)
    finally:
        worker.stop()
    assert cursors[:3] == ["", "", "next"]


def test_busy_stop_prevents_restarting_an_old_worker(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(service, "PERIOD_SECONDS", 0.005)
    monkeypatch.setattr(service, "STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    entered, release = Event(), Event()

    def collect(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return {"cursor": "", "scanned": 0, "removed": 0, "backlog": 0, "skipped": 0, "failed": 0}

    monkeypatch.setattr(service.ledger_v3, "collect_garbage", collect)
    worker = service.LedgerMaintenance()
    worker.start()
    try:
        assert entered.wait(2)
        worker.stop()
        assert "停止等待超时" in caplog.text
        assert worker.start() is False
    finally:
        release.set()
        worker.stop()
    assert worker._thread is None


def test_repeated_lock_skips_warn_at_a_limited_rate(tmp_path, monkeypatch, caplog):
    """锁连续占用可观察，正常无积压空轮不告警，跳过告警不逐轮刷屏。"""
    monkeypatch.setattr(service, "PERIOD_SECONDS", 0.001)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    reached, release = Event(), Event()
    rounds = []

    def collect(*args, **kwargs):
        rounds.append(1)
        if len(rounds) == 8:
            reached.set()
            assert release.wait(2)
        return {"cursor": "", "scanned": 0, "removed": 0,
                "backlog": 0, "skipped": 1, "failed": 0}

    monkeypatch.setattr(service.ledger_v3, "collect_garbage", collect)
    worker = service.LedgerMaintenance()
    worker.start()
    try:
        assert reached.wait(2)
        warnings = [record for record in caplog.records if "有锁跳过" in record.message]
        assert len(warnings) == 1 and "连续3轮" in warnings[0].message
    finally:
        release.set()
        worker.stop()
