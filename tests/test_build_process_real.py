"""进程隔离：真实 forkserver 子进程(入口 tests/build_process_entries.py,数据根为测试临时目录)。

覆盖线程替身测不到的部分：跨进程 pickle 往返、代次覆盖与请求上下文送达、证据与自写盘回调在主进程执行、
业务异常类型过管道、崩溃 / 卡死回收与重启、被杀进程持有的跨进程锁随之释放。
"""
import fcntl
import os
import threading
import time
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from core import config
from core.engine.monitor import observe_funds_writes
from core.user_store import UserStore
from core.valuation import display_evidence, evidence_gate
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from core.valuation.display_evidence import record_display_batch
from tests import build_process_entries
from web import cache_only, cache_state
from web.services import build_jobs, build_process as bp, monitor_service as ms
from web.services.page_refresh import StaleBuild


class _Clock:
    """单调钟加可拨偏移：退避等待不必真睡。"""

    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.monotonic() + self.offset


def _store(suffix=""):
    store = UserStore(f"bp{uuid.uuid4().hex[:10]}{suffix}")
    store.ensure_dirs()
    store.save_funds([{"code": f"00000{i}", "name": f"F{i}", "shares": Decimal("100"), "cost": Decimal("1"),
                       "total_cost": Decimal("100")} for i in range(1, 4)])
    return store


def _lines(path):
    return path.read_text(encoding="utf-8").split() if path.exists() else []


@pytest.fixture
def real(tmp_path, monkeypatch):
    marks = tmp_path / "marks"
    marks.mkdir()
    clock = _Clock()
    client = bp.BuildProcessClient(
        entry=build_process_entries.entry, clock=clock,
        settings_provider=lambda: {**bp._default_settings(), "marks": str(marks)},
    )
    build_jobs.install_parent(client)
    monkeypatch.setattr(bp, "CLIENT", client)
    monkeypatch.setenv(bp.MIN_FUNDS_ENV, "1")
    monkeypatch.delenv(bp.ROLE_ENV, raising=False)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("大账户 monitor 不得在主进程执行")

    monkeypatch.setattr(ms.monitor_engine, "run_monitor", forbidden)
    evidence = []
    monkeypatch.setattr(display_evidence, "record_display_batch",
                        lambda rows, **kwargs: evidence.append((os.getpid(), rows, kwargs)))
    cache_state.MONITOR_RESULT_CACHE.clear()
    client.start()
    child_pid = client.request("pid", None, deadline=60)
    try:
        yield {"client": client, "clock": clock, "marks": marks, "evidence": evidence, "child_pid": child_pid}
    finally:
        client.stop()
        cache_state.MONITOR_RESULT_CACHE.clear()


def test_builder_engine_waits_for_complete_nav(real):
    records = [{"FSRQ": "2026-11-24", "DWJZ": "1.01", "JZZZL": ""},
               {"FSRQ": "2026-11-23", "DWJZ": "1.00", "JZZZL": "0.1"}]
    disk = {"date": "2026-11-23", "nav": Decimal("1.00"), "rate": 0.1}
    payload = {"cache": {"017481": {"actual": disk}}, "records": records, "now": 0}
    call = real["client"].request
    assert call("poll_nav", payload, deadline=10) == ("017481", disk, "disk_fallback")
    records[0]["JZZZL"] = "1.00"
    payload["now"] = 299
    assert call("poll_nav", payload, deadline=10) == ("017481", disk, "disk_fallback")
    payload["now"] = 300
    _, act, source = call("poll_nav", payload, deadline=10)
    assert (act["date"], act["rate"], source) == ("2026-11-24", 1.0, "network")


def test_monitor_runs_once_in_child_for_concurrent_callers(real):
    store = _store()
    results = []
    callers = [threading.Thread(target=lambda: results.append(ms.get_monitor_result(store))) for _ in range(3)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(30)
    assert len(results) == 3
    assert _lines(real["marks"] / "monitor_runs") == [str(real["child_pid"])]
    assert {row["pid"] for result in results for row in result["results"]} == {real["child_pid"]}
    assert sorted(result["cached"] for result in results) == [False, True, True]
    with cache_state.MONITOR_CACHE_LOCK:
        slot = dict(cache_state.MONITOR_RESULT_CACHE[store.username])
    assert slot["generation"] == cache_state.cache_generation("monitor_result", store.username)


def test_monitor_with_settlement_in_child_is_accepted(real):
    store = _store("settle")
    first = ms.get_monitor_result(store)                     # builder 内本轮结算改写了 fund_list
    assert first["cached"] is False and first["fund_list"][0]["shares"] == Decimal("150")
    second = ms.get_monitor_result(store)
    assert second["cached"] is True                          # 镜像槽按运行前的资金指纹绑定
    assert _lines(real["marks"] / "monitor_runs") == [str(real["child_pid"])]


def test_slow_own_write_callback_makes_page_stale(real):
    store = _store()
    phases = []

    def slow_before():
        time.sleep(build_jobs.OWN_WRITE_DEADLINE_SECONDS + 0.5)   # 回执晚于 builder 的等待期限
        phases.append("before")

    with observe_funds_writes(lambda: phases.append("after"), before_write=slow_before):
        with pytest.raises(StaleBuild, match="未得到主进程确认"):
            build_jobs.page_build(store, viewer_role="admin")
    assert phases == ["before"]                              # 写后回调不再发出；请求结束后不再有回调


def test_page_build_runs_in_child_with_parent_side_effects(real):
    store = _store()
    phases = []
    cache_state.invalidate_read_cache("positions", scope=store.username)   # 主进程代次不为初值
    with ms.require_persisted_monitor(), ms.accept_monitor_age(7), observe_funds_writes(
            lambda: phases.append("after"), before_write=lambda: phases.append("before")):
        value = build_jobs.page_build(store, viewer_role="admin")
    assert value["pid"] == real["child_pid"] != os.getpid()
    assert value["require_persisted"] is True and value["max_age"] == 7.0 and value["cache_only"] is False
    assert tuple(value["generation"]) == cache_state.cache_generation("monitor_result", store.username)
    assert phases == ["before", "after"]                                     # 自写盘回调在主进程执行
    assert real["evidence"] == [(os.getpid(), [{"code": "X"}], {"scope": store.username})]

    with cache_only.cache_only_reads():
        assert build_jobs.page_build(store, viewer_role="admin")["cache_only"] is True
    with pytest.raises(StaleBuild, match="构建期间变化"):
        build_jobs.page_build(_store("stale"), viewer_role="admin")


def test_fallback_evidence_is_checked_by_the_parent_writer(real, tmp_path, monkeypatch):
    code = "990039"
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    assert config.save_cache({code: {"actual": {}}}) == set()
    view = config.load_cache_view((code,))
    check = evidence_gate.FallbackCheck.from_monitor({
        "_cache_view": view, "_cycle_inputs": {"cycle_state": {"champion_unreadable": [code]}},
    })
    payload = {"rows": [{"code": code}], "fallback": check}
    call = real["client"].request
    assert call("record_fallback", payload, deadline=10)["persisted"] is True
    assert len(real["evidence"]) == 1 and real["evidence"][0][0] == os.getpid()
    # 同一份底稿再次送来之前分片已变化；通过真实进程管道收到拒绝，主进程没有再写一次。
    view[code]["pending_estimates"] = {"20261030": {"rate": 0.85}}
    assert config.save_cache(view) == set()
    assert call("record_fallback", payload, deadline=10) == {"persisted": False, "reason": "evidence_gate_rejected"}
    assert len(real["evidence"]) == 1


def test_idle_reclaim_resumes_evidence_in_new_process(real, tmp_path, monkeypatch):
    """旧进程的预测已经落盘，新进程送到的官净仍能配回原样本。"""
    client = real["client"]
    monkeypatch.setattr(bp, "_resident_kib", lambda _pid: bp.IDLE_RECLAIM_RSS_KIB)
    monkeypatch.setattr(display_evidence, "record_display_batch", record_display_batch)
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    captured = datetime.fromisoformat("2026-01-12T16:00:00+08:00")
    monkeypatch.setattr(display_evidence, "now_bjt", lambda: captured)
    code, day = "990091", "2026-01-12"

    def record(source, rate, actual):
        row = {"code": code, "effective_date": day, "est_source": source, "est_rate": rate, "actual": actual}
        result = client.request("record_fallback", {"rows": [row], "fallback": None}, deadline=30)
        assert result["persisted"] is True

    record("拟合", 0.2, {"date": "2026-01-09", "rate": 0.0})
    assert path.is_file() and code in display_evidence.load_display_evidence()["pending"]
    old_proc = client._proc
    monkeypatch.setattr(bp, "IDLE_CHECK_SECONDS", 0)
    real["clock"].offset += bp.IDLE_RECLAIM_SECONDS + 1
    # 由真实看门狗回收；下一笔请求走常规入口，既不拨退避时钟也不重试请求。
    deadline = time.monotonic() + 15
    while client.counters["idle_reclaims"] == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert client.counters["idle_reclaims"] == 1
    record("官方", 0.1, {"date": day, "rate": 0.1, "base_nav": "2.0"})
    assert not old_proc.is_alive() and client._proc.pid != real["child_pid"]
    assert client.counters["killed"] == 0 and client._failures == 0
    history = display_evidence.display_histories(display_policy_version=_DISPLAY_POLICY_VERSION)[code]
    assert [(row["estimate"], row["official"]) for row in history] == [(0.2, 0.1)]


def test_hang_and_crash_are_recovered(real):
    client, marks = real["client"], real["marks"]
    lock_path = config.FUNDS_LOCK._lock_path
    # v1.13.8:子进程的资金锁路径来自 config.FUNDS_FILE(_default_settings),主进程核的是 config.FUNDS_LOCK;
    # 两者不同目录说明前面的用例改写了 config.FUNDS_FILE 没还原(曾由 TestPreflightScript 泄漏),直接点名,
    # 不要让它伪装成「子进程持锁对主进程不可见」。
    settings_funds_file = Path(bp._default_settings()["funds_file"])
    assert settings_funds_file.with_name(settings_funds_file.name + ".lock") == Path(lock_path), (
        f"config.FUNDS_FILE 与 FUNDS_LOCK 不同源:前面的用例改写了 config.FUNDS_FILE 未还原 "
        f"({settings_funds_file} vs {lock_path})"
    )

    # ① 子进程持有的资金锁对主进程可见：由主进程放行，不与请求期限赛跑(原先满负载下主进程试锁可能晚于
    #    4 s 期限，子进程已被回收、锁已释放，偶发「未挡住」)。
    released = {}

    def hold_until_released():
        released["pid"] = client.request("hold_lock_until_released", None, deadline=60)

    waiter = threading.Thread(target=hold_until_released)
    waiter.start()
    wait_until = time.monotonic() + 30
    while not _lines(marks / "lock_held_wait") and time.monotonic() < wait_until:
        time.sleep(0.02)
    assert _lines(marks / "lock_held_wait") == [str(real["child_pid"])]
    with open(lock_path, "a+b") as fh:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)       # 子进程正持有
    (marks / "release_lock").write_text("1", encoding="utf-8")
    waiter.join(30)
    assert released.get("pid") == real["child_pid"] and client.counters["killed"] == 0

    # ② 卡死：持锁后不返回，超过期限由主进程回收；回收后再核「回收前已持锁」与「锁随进程释放」。
    outcome = {}

    def hold():
        try:
            client.request("hold_lock", None, deadline=6.0)
        except bp.BuildProcessError as exc:
            outcome["error"] = exc

    holder = threading.Thread(target=hold)
    holder.start()
    holder.join(30)
    assert isinstance(outcome.get("error"), bp.BuildProcessTimeout)
    assert client.counters["killed"] == 1
    assert _lines(marks / "lock_held") == [str(real["child_pid"])]          # 被回收前子进程已拿到锁
    with open(lock_path, "a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)           # 回收后锁随进程释放
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    with pytest.raises(bp.BuildProcessUnavailable, match="退避"):
        client.request("pid", None, deadline=60)
    real["clock"].offset += bp.RESTART_BACKOFF_SECONDS[0]
    second_pid = client.request("pid", None, deadline=60)
    assert second_pid != real["child_pid"] and client.counters["restarts"] == 1

    with pytest.raises(bp.BuildProcessUnavailable, match="exited"):
        client.request("crash", None, deadline=30)
    assert client.counters["killed"] == 1                                  # 崩溃不是主进程回收
    real["clock"].offset += bp.RESTART_BACKOFF_SECONDS[0]
    third_pid = client.request("pid", None, deadline=60)
    assert third_pid not in (real["child_pid"], second_pid)
