"""P1-1(web 部分):官净流写权接管不可用时明确报告 —— 启动 ERROR + /readyz 检查项(HTTP 语义不变)。

全部用虚构数据，不出网、不读写真实 data/。
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core.engine import official_mode, official_stream
from web.main import app
from web.services import official_status

client = TestClient(app)


@pytest.fixture(autouse=True)
def _clean_startup(monkeypatch):
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    official_status.reset()
    yield
    official_status.reset()


def _running(monkeypatch, value: bool):
    monkeypatch.setattr(official_stream, "STREAM", SimpleNamespace(is_running=lambda: value))


def _ready_layout(tmp_path: Path):
    spa_index = tmp_path / "frontend" / "dist" / "index.html"
    spa_index.parent.mkdir(parents=True)
    spa_index.write_text("<!doctype html><div id=root></div>", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "funds.json").write_text("not-real-json-on-purpose", encoding="utf-8")
    return spa_index, data_dir


def test_off_mode_is_ok_and_records_nothing_loud(monkeypatch, caplog):
    monkeypatch.setenv(official_mode.MODE_ENV, "0")
    with caplog.at_level(logging.ERROR):
        assert official_status.record_startup(False)["mode"] == "off"
    assert not caplog.records
    assert official_status.readiness_check() == {"status": "ok", "mode": "off"}


def test_write_mode_start_failure_logs_error_and_reports_reason_code_only(monkeypatch, caplog):
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.setattr(official_stream, "stats", lambda: {
        "running": False, "writer": {"unavailable": "claim_failed: OSError /fictional/secret/path"}})
    _running(monkeypatch, False)
    with caplog.at_level(logging.ERROR, logger=official_status.__name__):
        record = official_status.record_startup(False)
    assert record["started"] is False and record["reason"] == "claim_failed"
    message = caplog.records[-1].getMessage()
    assert caplog.records[-1].levelno == logging.ERROR
    assert "官净流写权接管不可用" in message and "不会更新官方净值、入账账本、到期结算与误差配对" in message
    assert "其余服务照常启动" in message and "/fictional" not in message
    check = official_status.readiness_check()
    assert check["status"] == "warning" and check["takeover"] == "unavailable" and check["cause"] == "claim_failed"
    assert "NOT being updated" in check["reason"] and "/fictional" not in str(check)


def test_write_mode_start_failure_without_diagnostics_still_reports(monkeypatch, caplog):
    monkeypatch.setenv(official_mode.MODE_ENV, "1")

    def broken():
        raise RuntimeError("诊断读不出")

    monkeypatch.setattr(official_stream, "stats", broken)
    _running(monkeypatch, False)
    with caplog.at_level(logging.ERROR, logger=official_status.__name__):
        assert official_status.record_startup(False)["reason"] is None
    assert any("start_failed" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)
    assert official_status.readiness_check()["cause"] == "start_failed"


@pytest.mark.parametrize(("started", "running", "status", "takeover"), [
    (True, True, "ok", "active"),
    (True, False, "warning", "stopped"),          # 起来过但线程已退出:同样不再更新
])
def test_write_mode_running_state(monkeypatch, started, running, status, takeover):
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    _running(monkeypatch, running)
    official_status.record_startup(started)
    check = official_status.readiness_check()
    assert (check["status"], check["takeover"], check["running"]) == (status, takeover, running)


def test_write_mode_without_startup_record_is_not_reported_as_ok(monkeypatch):
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    _running(monkeypatch, True)
    check = official_status.readiness_check()
    assert check["status"] == "warning" and check["takeover"] == "unknown"


@pytest.mark.parametrize(("running", "status"), [(True, "ok"), (False, "warning")])
def test_shadow_mode_reports_whether_stream_runs(monkeypatch, running, status):
    monkeypatch.setenv(official_mode.MODE_ENV, "shadow")
    _running(monkeypatch, running)
    official_status.record_startup(running)
    check = official_status.readiness_check()
    assert check["status"] == status and check["mode"] == "shadow"


def test_readyz_degraded_but_200_when_write_takeover_unavailable(monkeypatch, tmp_path):
    """HTTP 语义不变:接管不可用只把整体标成 degraded,仍回 200(部署脚本与看门狗只认 200 / 非 200)。"""
    spa_index, data_dir = _ready_layout(tmp_path)
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.setattr(official_stream, "stats", lambda: {"running": False, "unavailable": "journal_unreadable: x"})
    _running(monkeypatch, False)
    official_status.record_startup(False)
    with patch("web.routes.page_routes.SPA_INDEX", spa_index), patch("core.config.DATA_DIR", data_dir):
        r = client.get("/readyz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded"
    assert body["checks"]["official_stream"]["status"] == "warning"
    assert body["checks"]["official_stream"]["cause"] == "journal_unreadable"
    assert body["checks"]["spa"]["status"] == "ok" and body["checks"]["data_writable"]["status"] == "ok"


def test_readyz_ok_when_write_takeover_active_and_critical_still_503(monkeypatch, tmp_path):
    spa_index, data_dir = _ready_layout(tmp_path)
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    _running(monkeypatch, True)
    official_status.record_startup(True)
    with patch("web.routes.page_routes.SPA_INDEX", spa_index), patch("core.config.DATA_DIR", data_dir):
        r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.json()["checks"]["official_stream"] == {"mode": "write", "running": True, "status": "ok",
                                                     "takeover": "active"}
    missing = tmp_path / "frontend" / "dist" / "__not_built__" / "index.html"
    official_status.reset()                                     # 接管不可知 + SPA 缺失:仍按 critical 503
    with patch("web.routes.page_routes.SPA_INDEX", missing), patch("core.config.DATA_DIR", data_dir):
        r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["status"] == "fail"


def test_readyz_official_check_error_never_500(monkeypatch, tmp_path):
    spa_index, data_dir = _ready_layout(tmp_path)

    def boom():
        raise RuntimeError("检查项自身出错")

    monkeypatch.setattr(official_status, "readiness_check", boom)
    with patch("web.routes.page_routes.SPA_INDEX", spa_index), patch("core.config.DATA_DIR", data_dir):
        r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert r.json()["checks"]["official_stream"]["reason"] == "check error: RuntimeError"


@pytest.mark.parametrize("cause", ["stale_writer", "journal_write_invalid", "journal_unreadable"])
def test_write_mode_runtime_halt_is_reported(monkeypatch, cause):
    """线程还在跑但已停写，只返回原因码。"""
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.setattr(official_stream, "STREAM", SimpleNamespace(
        is_running=lambda: True,
        write_state=lambda: {"available": False, "unavailable": f"{cause}: 仅供日志查看的内容"}))
    official_status.record_startup(True)
    check = official_status.readiness_check()
    assert (check["status"], check["takeover"], check["cause"]) == ("warning", "halted", cause)
    assert "仅供日志查看" not in str(check)


def test_stream_write_state_and_failure_reason_are_lock_free(monkeypatch, tmp_path):
    """真实官净流:写权启动失败后 stats 带原因码;write_state 不取锁。"""
    from core import config
    from core.engine import official_write_journal as owj
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    (tmp_path / owj.FILE_NAME).write_text("{broken", encoding="utf-8")
    stream = official_stream.OfficialStream()
    assert stream.start() is False
    assert stream.write_state() == {"available": False, "unavailable": stream._writer_failure}
    assert stream.stats()["unavailable"].startswith("journal_unreadable")
    with stream._lock:                          # 持着官净流的锁也能读,说明不取锁
        assert stream.write_state()["available"] is False


@pytest.mark.parametrize("age,failed,status", [(1799, 2, "ok"), (1801, 2, "warning"), (1801, 0, "ok"), (None, 2, "ok")])
def test_long_settle_backlog_is_visible_but_takeover_stays_active(monkeypatch, age, failed, status):
    """结算失败项长时间没恢复才报 warning;接管仍算在岗，只出数目。"""
    import time
    backlog = {"settle_failed": failed, "settle_waiting": 5}
    if age is not None:
        backlog["settle_failed_since"] = time.time() - age
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.setattr(official_stream, "STREAM", SimpleNamespace(
        is_running=lambda: True, write_state=lambda: {"available": True, "unavailable": None, "backlog": backlog}))
    official_status.record_startup(True)
    check = official_status.readiness_check()
    assert (check["status"], check["takeover"]) == (status, "active")
    if status == "warning":
        assert (check["cause"], check["settle_failed"]) == ("settle_retry_backlog", failed)
    else:
        assert "cause" not in check and "settle_failed" not in check


@pytest.mark.parametrize("settle_age,tasks_age,cause,keys", [
    (60, 1801, "write_task_backlog", {"tasks_failed"}),
    (1801, 1801, "settle_retry_backlog", {"settle_failed", "tasks_failed"}),
    (1801, None, "settle_retry_backlog", {"settle_failed"}),
    (60, 60, None, set()),
])
def test_stuck_official_entries_are_visible_too(monkeypatch, settle_age, tasks_age, cause, keys):
    import time
    backlog = {"settle_failed": 1, "settle_failed_since": time.time() - settle_age, "open_tasks": 3}
    if tasks_age is not None:
        backlog |= {"tasks_failed": 2, "tasks_failed_since": time.time() - tasks_age}
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.setattr(official_stream, "STREAM", SimpleNamespace(
        is_running=lambda: True, write_state=lambda: {"available": True, "unavailable": None, "backlog": backlog}))
    official_status.record_startup(True)
    check = official_status.readiness_check()
    assert (check["status"], check.get("cause"), check["takeover"]) == ("warning" if cause else "ok", cause, "active")
    assert {"settle_failed", "tasks_failed"} & set(check) == keys and ("reason" in check) is bool(cause)


def test_stream_exposes_writer_backlog_without_locks():
    stream = official_stream.OfficialStream()
    stream._writer = SimpleNamespace(_gen=3, _unavailable=None, _backlog={"settle_failed": 1})
    with stream._lock:
        assert stream.write_state() == {"available": True, "unavailable": None, "backlog": {"settle_failed": 1},
                                        "round_done_at": None}
        stream._writer._round_done_at = 5.0
        assert stream.write_state()["round_done_at"] == 5.0


@pytest.mark.parametrize("age,status", [(0, "ok"), (1799, "ok"), (1801, "warning"), (None, "ok")])
def test_schedule_without_a_finished_round_is_visible(monkeypatch, age, status):
    """定时工作上次做完的时刻停着不动:不管是卡住、抛异常还是没被调度，过半小时都报 warning。"""
    import time
    state = {"available": True, "unavailable": None, "backlog": {}, "round_done_at": None if age is None else time.time() - age}
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.setattr(official_stream, "STREAM", SimpleNamespace(is_running=lambda: True, write_state=lambda: state))
    official_status.record_startup(True)
    check = official_status.readiness_check()
    assert (check["status"], check.get("cause")) == (status, "settle_schedule_stuck" if status == "warning" else None)
