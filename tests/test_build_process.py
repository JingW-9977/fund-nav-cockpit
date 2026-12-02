"""进程隔离执行协议(web/services/build_process.py)。

builder 跑在同进程线程替身里(覆写 `_start_process`):真实 socketpair 管道、真实 BuilderServer;
「进程退出」= 关掉子端 socket(shutdown 同时唤醒两端的阻塞读)。真实 forkserver 子进程见
test_build_process_real.py。
"""
import multiprocessing
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from web.services import build_process as bp


class _FakeProc:
    """线程版 builder「进程」:入口返回或被 terminate / kill 即视为退出。"""

    def __init__(self, entry, conn, epoch, settings):
        self._conn = conn
        self._alive = True
        self.pid = 0
        self._thread = threading.Thread(target=self._run, args=(entry, conn, epoch, settings), daemon=True)

    def start(self):
        self._thread.start()

    def _run(self, entry, conn, epoch, settings):
        try:
            entry(conn, epoch, settings)
        except Exception:  # noqa: BLE001 — 真进程会带着异常退出；这里只模拟退出
            pass
        finally:
            self._die()
            conn.close()

    def _die(self):
        self._alive = False
        bp._shutdown(self._conn)

    def is_alive(self):
        return self._alive

    def vanish(self):
        """进程已死但管道尚未报 EOF(接收线程还没登记退出)。"""
        self._alive = False

    def join(self, timeout=None):
        if self._alive:
            self._thread.join(timeout)

    terminate = kill = _die


class _ThreadClient(bp.BuildProcessClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.procs = []

    def _start_process(self, entry, epoch, settings):
        parent_conn, child_conn = multiprocessing.Pipe()
        proc = _FakeProc(entry, child_conn, epoch, settings)
        self.procs.append(proc)
        proc.start()
        return proc, parent_conn


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _entry(handlers, *, crash_epochs=(), before_ready=None):
    def entry(conn, epoch, settings):
        if epoch in crash_epochs:
            return                                   # 就绪前退出
        if before_ready is not None:
            before_ready()
        server = bp.BuilderServer(conn, epoch)
        for kind, handler in handlers.items():
            server.register_request(kind, lambda rid, payload, h=handler: h(server, rid, payload))
        server.run()
    return entry


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def gate():
    event = threading.Event()
    yield event
    event.set()                                       # 放行卡住的处理器，线程池不拖住进程退出


@pytest.fixture
def make_client():
    clients = []

    def make(handlers, *, clock=None, **entry_kwargs):
        client = _ThreadClient(entry=_entry(handlers, **entry_kwargs), settings_provider=dict,
                               clock=clock or time.monotonic)
        clients.append(client)
        client.start()
        return client

    yield make
    for client in clients:
        client.stop()


def _echo(_server, rid, payload):
    return {"rid": rid, "payload": payload}


def _slow(gate, entered=None):
    def handler(_server, _rid, _payload):
        if entered is not None:
            entered.append(1)                        # 请求已送达 builder 并开始处理
        gate.wait(30)
        return "late"
    return handler


class _Registered(RuntimeError):
    pass


class _Unregistered(Exception):
    pass


class _TwoArgs(RuntimeError):
    def __init__(self, a, b):
        super().__init__(f"{a}{b}")


# ── 请求、调用与通知 ───────────────────────────────────────────────────────────

def test_request_roundtrip_carries_rid_and_payload(make_client):
    client = make_client({"echo": _echo})
    first = client.request("echo", {"x": 1}, deadline=5)
    second = client.request("echo", [2], deadline=5)
    assert first["payload"] == {"x": 1} and second["payload"] == [2]
    assert first["rid"] != second["rid"]
    assert client._pending == {} and client._in_flight["echo"] == 0


def test_remote_exceptions_are_rebuilt(make_client, monkeypatch):
    monkeypatch.setitem(bp._EXCEPTION_TYPES, f"{__name__}._Registered", _Registered)

    def raises(exc):
        def handler(_server, _rid, _payload):
            raise exc
        return handler

    client = make_client({
        "value": raises(ValueError("坏值")),
        "registered": raises(_Registered("已登记")),
        "unregistered": raises(_Unregistered("未登记")),
        "two_args": raises(_TwoArgs("a", "b")),
    })
    with pytest.raises(ValueError, match="坏值"):
        client.request("value", None, deadline=5)
    with pytest.raises(_Registered, match="已登记"):
        client.request("registered", None, deadline=5)
    with pytest.raises(bp.RemoteError) as info:
        client.request("unregistered", None, deadline=5)
    assert info.value.remote_type == f"{__name__}._Unregistered"
    assert info.value.remote_message == "未登记"
    assert info.value.site.startswith("tests/test_build_process.py:")
    with pytest.raises(_Registered) as registered:
        client.request("registered", None, deadline=5)
    assert registered.value.remote_site.startswith("tests/test_build_process.py:")   # 对端抛出位置随异常回来
    with pytest.raises(bp.RemoteError):
        client.request("two_args", None, deadline=5)
    with pytest.raises(bp.BuildProcessError, match="未知请求"):
        client.request("missing", None, deadline=5)


def test_rebuild_registered_with_incompatible_ctor_falls_back(monkeypatch):
    monkeypatch.setitem(bp._EXCEPTION_TYPES, f"{__name__}._TwoArgs", _TwoArgs)
    rebuilt = bp.rebuild_exception(bp.describe_exception(_TwoArgs("a", "b")))
    assert isinstance(rebuilt, bp.RemoteError) and rebuilt.remote_message == "ab"
    assert isinstance(bp.rebuild_exception({"type": "builtins.OSError", "message": "io"}), OSError)
    assert isinstance(bp.rebuild_exception({}), bp.RemoteError)


def test_builder_calls_parent_with_request_context_and_notes_arrive_first(make_client):
    seen = []

    def handler(server, rid, _payload):
        value = server.call("double", rid, 21, deadline=5)
        server.note("seen", value[1])
        return value

    client = make_client({"work": handler})
    client.register_call("double", lambda rid, n: (client.pending_context(rid), n * 2))
    client.register_note("seen", seen.append)
    value = client.request("work", None, deadline=5, context={"tag": "A"})
    assert value == ({"tag": "A"}, 42)
    assert seen == [42]                              # 同一管道按序：通知先于结果处理


def test_parent_call_errors_travel_back_through_builder(make_client):
    def handler(server, rid, payload):
        return server.call(payload, rid, deadline=5)

    client = make_client({"work": handler})

    def refuse(_rid):
        raise ValueError("主进程拒绝")

    client.register_call("refuse", refuse)
    with pytest.raises(ValueError, match="主进程拒绝"):
        client.request("work", "refuse", deadline=5)
    with pytest.raises(bp.BuildProcessError, match="未知调用"):
        client.request("work", "nobody", deadline=5)


def test_builder_call_timeout_and_send_failure():
    mine, peer = multiprocessing.Pipe()
    server = bp.BuilderServer(mine, 7)
    with pytest.raises(bp.CallTimeout):
        server.call("own_write", 3, 1, deadline=0.05)
    sent = peer.recv()
    assert (sent["t"], sent["e"], sent["rid"], sent["name"], sent["args"]) == ("call", 7, 3, "own_write", (1,))
    peer.close()
    with pytest.raises(bp.CallSendFailed):
        server.call("own_write", 3, 1, deadline=0.05)
    assert server._calls == {}
    mine.close()


# ── 期限、容量与退出 ───────────────────────────────────────────────────────────

def test_deadline_kills_builder_and_restarts_after_backoff(make_client, gate):
    clock = _Clock()
    client = make_client({"slow": _slow(gate), "echo": _echo}, clock=clock)
    with pytest.raises(bp.BuildProcessTimeout):
        client.request("slow", None, deadline=0.2)
    assert client.counters["killed"] == 1
    assert not client.procs[0].is_alive()
    assert client._pending == {} and client._in_flight["slow"] == 0
    gate.set()                                       # 旧代次的结果写到已关闭的管道，只能丢弃
    with pytest.raises(bp.BuildProcessUnavailable, match="退避"):
        client.request("echo", None, deadline=5)
    clock.now += bp.RESTART_BACKOFF_SECONDS[0]
    assert client.request("echo", 1, deadline=5)["payload"] == 1
    assert client._epoch == 2 and client.counters["restarts"] == 1
    assert client._failures == 0 and client._dead_at is None


def test_results_for_unknown_or_other_epoch_are_dropped():
    client = bp.BuildProcessClient()
    pending = bp._Pending(2, "page")
    client._pending[5] = pending
    client._deliver({"t": "res", "e": 1, "rid": 5, "ok": True, "value": "old"})
    client._deliver({"t": "res", "e": 2, "rid": 6, "ok": True, "value": "nobody"})
    assert client.counters["late_messages"] == 2
    assert not pending.event.is_set()


def test_parent_reply_for_replaced_epoch_is_not_sent():
    client = bp.BuildProcessClient()
    client.register_call("x", lambda _rid: 1)
    old, current = queue.SimpleQueue(), queue.SimpleQueue()
    client._epoch, client._outbox = 2, current
    client._serve_call(old, 1, {"t": "call", "e": 1, "cid": 1, "rid": None, "name": "x", "args": ()})
    assert old.empty() and current.empty() and client.counters["late_messages"] == 1


def test_unpicklable_replies_fail_only_that_call(make_client):
    def unpicklable(_server, _rid, _payload):
        return lambda: 0

    def ask_parent(server, rid, _payload):
        return server.call("bad", rid, deadline=5)

    client = make_client({"unpicklable": unpicklable, "ask_parent": ask_parent, "echo": _echo})
    client.register_call("bad", lambda _rid: (lambda: 0))
    with pytest.raises(bp.BuildProcessError):
        client.request("unpicklable", None, deadline=5)          # builder 回执序列化失败：只这一个请求失败
    with pytest.raises(bp.BuildProcessError):
        client.request("ask_parent", None, deadline=5)           # 主进程回执序列化失败：回传失败回执
    assert client.request("echo", 1, deadline=5)["payload"] == 1
    assert client.counters["killed"] == 0 and client.procs[0].is_alive()


def _deaf_entry(gate):
    """就绪后不再读管道的 builder(卡死)。"""
    def entry(conn, epoch, settings):
        conn.send({"t": "ready", "e": epoch, "pid": 0})
        gate.wait(30)
    return entry


def test_blocked_pipe_does_not_defeat_request_deadline(gate):
    client = _ThreadClient(entry=_deaf_entry(gate), settings_provider=dict)
    client.start()
    try:
        started = time.monotonic()
        with pytest.raises(bp.BuildProcessTimeout):
            client.request("big", b"x" * (8 << 20), deadline=0.5)   # 远超套接字缓冲，发送必然阻塞
        assert time.monotonic() - started < 5
        assert client.counters["killed"] == 1 and not client.procs[0].is_alive()
    finally:
        client.stop()


def test_stop_is_not_blocked_by_a_stuck_send(gate, monkeypatch):
    monkeypatch.setattr(bp, "TERMINATE_GRACE_SECONDS", 0.5)
    client = _ThreadClient(entry=_deaf_entry(gate), settings_provider=dict)
    client.start()
    errors = []

    def call():
        try:
            client.request("big", b"x" * (8 << 20), deadline=30)
        except bp.BuildProcessError as exc:
            errors.append(exc)

    worker = threading.Thread(target=call)
    worker.start()
    assert _wait(lambda: len(client._pending) == 1)
    time.sleep(0.2)                                  # 发送线程已卡在写管道上
    started = time.monotonic()
    client.stop()
    worker.join(5)
    assert time.monotonic() - started < 4
    assert len(errors) == 1 and isinstance(errors[0], bp.BuildProcessUnavailable)
    assert not client.procs[0].is_alive()


def test_capacity_limit_rejects_without_queueing(make_client, gate):
    client = make_client({"slow": _slow(gate), "echo": _echo})
    client.set_limit("slow", 1)
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("v", client.request("slow", None, deadline=10)))
    worker.start()
    assert _wait(lambda: client._in_flight.get("slow") == 1)
    with pytest.raises(bp.BuildProcessBusy):
        client.request("slow", None, deadline=10)
    assert client.counters["busy"] == 1
    assert client.request("echo", 1, deadline=5)["payload"] == 1     # 其他种类不受影响
    gate.set()
    worker.join(5)
    assert out["v"] == "late" and client._in_flight["slow"] == 0


def test_builder_exit_wakes_every_waiter(make_client, gate):
    entered = []
    client = make_client({"slow": _slow(gate, entered)})
    errors = []

    def call():
        try:
            client.request("slow", None, deadline=30)
        except bp.BuildProcessUnavailable as exc:
            errors.append(str(exc))

    workers = [threading.Thread(target=call) for _ in range(2)]
    for worker in workers:
        worker.start()
    assert _wait(lambda: len(entered) == 2)          # 两个请求都已送达，不只是登记
    started = time.monotonic()
    client.procs[0].terminate()                      # 模拟崩溃：不经主进程回收
    for worker in workers:
        worker.join(5)
    assert len(errors) == 2 and all("exited" in e for e in errors)
    assert time.monotonic() - started < 3
    assert client.counters["killed"] == 0 and client._failures == 1


def test_restart_backoff_ladder_and_early_exit_fails_fast(make_client, monkeypatch):
    monkeypatch.setattr(bp, "READY_TIMEOUT_SECONDS", 30.0)
    clock = _Clock()
    client = make_client({"echo": _echo}, clock=clock, crash_epochs={2, 3})
    assert client.request("echo", 1, deadline=5)["payload"] == 1
    client.procs[0].terminate()
    assert _wait(lambda: client._conn is None)
    for delay, epoch in zip(bp.RESTART_BACKOFF_SECONDS, (2, 3, 4)):
        with pytest.raises(bp.BuildProcessUnavailable, match="退避"):
            client.request("echo", 1, deadline=5)
        clock.now += delay - 0.5
        with pytest.raises(bp.BuildProcessUnavailable, match="退避"):
            client.request("echo", 1, deadline=5)
        clock.now += 0.5
        started = time.monotonic()
        if epoch < 4:
            with pytest.raises(bp.BuildProcessUnavailable, match="就绪前已退出"):
                client.request("echo", 1, deadline=5)
            assert time.monotonic() - started < 5      # 不白等 30 s 就绪期限
        else:
            assert client.request("echo", 2, deadline=5)["payload"] == 2
        assert client._epoch == epoch
    assert client._failures == 0


def test_dead_builder_not_yet_reported_wakes_old_waiters(make_client, gate):
    entered = []
    client = make_client({"slow": _slow(gate, entered), "echo": _echo})
    errors = []

    def call():
        try:
            client.request("slow", None, deadline=30)
        except bp.BuildProcessUnavailable as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=call)
    worker.start()
    assert _wait(lambda: entered)
    client.procs[0].vanish()                         # 进程已死，管道 EOF 尚未到达
    with pytest.raises(bp.BuildProcessUnavailable, match="退避"):
        client.request("echo", None, deadline=5)
    worker.join(5)
    assert errors and "exited" in errors[0]          # 旧代次的等待者被唤醒，不白等到期限
    assert client._failures == 1 and client._epoch == 1


@pytest.mark.parametrize(("elapsed", "rss_kib", "expected"), [
    (bp.IDLE_RECLAIM_SECONDS - 1, bp.IDLE_RECLAIM_RSS_KIB, False),
    (bp.IDLE_RECLAIM_SECONDS, bp.IDLE_RECLAIM_RSS_KIB - 1, False),
    (bp.IDLE_RECLAIM_SECONDS, None, False),
    (bp.IDLE_RECLAIM_SECONDS, bp.IDLE_RECLAIM_RSS_KIB, True),
])
def test_idle_reclaim_limits(make_client, monkeypatch, elapsed, rss_kib, expected):
    clock = _Clock()
    monkeypatch.setattr(bp, "IDLE_CHECK_SECONDS", 3600)  # 此例直接触发巡检，精确核边界
    monkeypatch.setattr(bp, "_resident_kib", lambda _pid: rss_kib)
    client = make_client({"echo": _echo}, clock=clock)
    client.request("echo", None, deadline=5)
    clock.now += elapsed
    assert client._on_exit(client._epoch, "idle_memory") is expected
    assert client.procs[0].is_alive() is not expected
    assert client.counters["killed"] == 0 and client._failures == 0


def test_idle_reclaim_protects_request_before_send_and_until_completion(make_client, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(bp, "IDLE_CHECK_SECONDS", 3600)
    monkeypatch.setattr(bp, "_resident_kib", lambda _pid: bp.IDLE_RECLAIM_RSS_KIB)
    def check_during_work(_server, rid, payload):
        if payload == 7:
            clock.now += bp.IDLE_RECLAIM_SECONDS
            assert rid in client._pending and not client._on_exit(client._epoch, "idle_memory")
        return payload

    client = make_client({"echo": check_during_work}, clock=clock)
    client.request("echo", None, deadline=5)
    epoch = client._epoch
    clock.now += bp.IDLE_RECLAIM_SECONDS
    ensure = client._ensure_running

    def check_before_send():
        assert not client._pending and client._in_flight["echo"] == 1
        assert not client._on_exit(epoch, "idle_memory")
        return ensure()

    monkeypatch.setattr(client, "_ensure_running", check_before_send)
    assert client.request("echo", 7, deadline=5) == 7
    assert not client._on_exit(epoch, "idle_memory")  # 最后一笔刚结束，空闲时长重新起算
    assert client.procs[0].is_alive() and client._epoch == epoch


def test_request_arriving_during_idle_reclaim_waits_for_new_process(make_client, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(bp, "IDLE_CHECK_SECONDS", 0)
    monkeypatch.setattr(bp, "_resident_kib", lambda _pid: bp.IDLE_RECLAIM_RSS_KIB)
    client = make_client({"echo": _echo}, clock=clock)
    client.request("echo", None, deadline=5)
    joining, release = threading.Event(), threading.Event()
    old = client.procs[0]
    join = old.join

    def delayed_join(timeout):
        joining.set()
        release.wait(10)
        join(timeout)

    monkeypatch.setattr(old, "join", delayed_join)
    clock.now += bp.IDLE_RECLAIM_SECONDS
    assert joining.wait(5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.request, "echo", 9, deadline=5)
        try:
            assert _wait(lambda: client._in_flight["echo"] == 1)
            assert len(client.procs) == 1 and not future.done()
        finally:
            release.set()
        assert future.result(timeout=5)["payload"] == 9
    assert len(client.procs) == 2 and not old.is_alive() and client.counters["idle_reclaims"] == 1


def test_heartbeat_not_judged_before_ready(gate, monkeypatch):
    clock = _Clock()
    client = _ThreadClient(entry=_entry({"echo": _echo}, before_ready=lambda: gate.wait(30)),
                           settings_provider=dict, clock=clock)
    client.start()
    try:
        assert _wait(lambda: client._proc is not None)
        out = {}
        worker = threading.Thread(target=lambda: out.setdefault("v", client.request("echo", 1, deadline=30)))
        worker.start()
        assert _wait(lambda: len(client._pending) == 1)
        clock.now += bp.HEARTBEAT_STALE_SECONDS * 4      # 导入很慢：远超心跳期限，但还没就绪
        time.sleep(1.2)
        assert client.counters["killed"] == 0 and client.procs[0].is_alive()
        gate.set()
        worker.join(5)
        assert out["v"]["payload"] == 1
    finally:
        client.stop()


def test_ready_timeout_kills_and_counts_failure(make_client, gate, monkeypatch):
    monkeypatch.setattr(bp, "READY_TIMEOUT_SECONDS", 0.2)
    client = _ThreadClient(entry=_entry({}, before_ready=lambda: gate.wait(30)), settings_provider=dict)
    client._started = True                           # 不经 start():同步观察这一次拉起
    try:
        with pytest.raises(bp.BuildProcessUnavailable, match="启动超时"):
            client._spawn()
        assert client.counters["killed"] == 1 and client._failures == 1
        assert not client.procs[0].is_alive()
    finally:
        client._started = False


def test_heartbeat_stale_kills_only_busy_builder(make_client, gate, monkeypatch):
    monkeypatch.setattr(bp, "HEARTBEAT_SECONDS", 3600.0)        # builder 不再发心跳
    clock = _Clock()
    entered = []
    client = make_client({"slow": _slow(gate, entered), "echo": _echo}, clock=clock)
    client.request("echo", None, deadline=5)
    clock.now += bp.HEARTBEAT_STALE_SECONDS + 1
    time.sleep(1.2)                                  # 看门狗至少巡检一次：空闲不回收
    assert client.procs[0].is_alive() and client.counters["killed"] == 0
    client.request("echo", None, deadline=5)         # 收到消息，最近活动刷新到当前时刻
    errors = []

    def call():
        try:
            client.request("slow", None, deadline=30)
        except bp.BuildProcessUnavailable as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=call)
    worker.start()
    assert _wait(lambda: entered)                     # 请求已送达后才让心跳过期
    clock.now += bp.HEARTBEAT_STALE_SECONDS + 1
    worker.join(5)
    assert errors and "heartbeat_stale" in errors[0]
    assert client.counters["killed"] == 1


def test_killed_counter_is_visible_when_waiters_wake(make_client, gate, monkeypatch):
    """回收计数先于唤醒等待者累加(10-29 CI 偶发 `killed == 0` 的回归)。在给等待者生成「已退出」
    错误的那一刻采样计数,不依赖回收进程耗时或调度先后:必须已是 1。"""
    monkeypatch.setattr(bp, "HEARTBEAT_SECONDS", 3600.0)
    clock = _Clock()
    entered = []
    client = make_client({"slow": _slow(gate, entered), "echo": _echo}, clock=clock)
    client.request("echo", None, deadline=5)
    at_wake = []

    class Sampled(bp.BuildProcessUnavailable):
        def __init__(self, *args):
            super().__init__(*args)
            if args and "已退出(heartbeat_stale)" in str(args[0]):
                at_wake.append(client.counters["killed"])
    monkeypatch.setattr(bp, "BuildProcessUnavailable", Sampled)
    errors = []

    def call():
        try:
            client.request("slow", None, deadline=30)
        except Sampled as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=call)
    worker.start()
    assert _wait(lambda: entered)
    clock.now += bp.HEARTBEAT_STALE_SECONDS + 1
    worker.join(5)
    assert errors and "heartbeat_stale" in errors[0]
    assert at_wake == [1]


def test_stop_during_initial_spawn_leaves_no_builder(caplog):
    entered, release = threading.Event(), threading.Event()

    class _Gated(_ThreadClient):
        def _start_process(self, entry, epoch, settings):
            entered.set()
            release.wait(5)                          # 停服发生在进程对象创建之前
            return super()._start_process(entry, epoch, settings)

    client = _Gated(entry=_entry({"echo": _echo}), settings_provider=dict)
    client.start()
    assert entered.wait(5)
    client.stop()
    with caplog.at_level("ERROR", logger=bp.__name__):
        release.set()
        assert _wait(lambda: client.procs and not client.procs[0].is_alive())
    assert client._proc is None and client._conn is None
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_stop_ends_builder_and_rejects_new_requests(make_client):
    client = make_client({"echo": _echo})
    client.request("echo", None, deadline=5)
    client.stop()
    assert not client.started and not client.procs[0].is_alive()
    assert client._failures == 0 and client._dead_at is None      # 停服退出不计故障
    with pytest.raises(bp.BuildProcessUnavailable, match="未启用"):
        client.request("echo", None, deadline=5)


# ── 开关与入口 ─────────────────────────────────────────────────────────────────

def test_switches(monkeypatch):
    monkeypatch.delenv(bp.ENABLED_ENV, raising=False)
    assert not bp.enabled() and not bp.start()
    monkeypatch.setenv(bp.ENABLED_ENV, "1")
    monkeypatch.setenv(bp.ROLE_ENV, "builder")
    assert bp.enabled() and bp.is_builder() and not bp.start()   # builder 自己不再起 builder
    for raw, expected in (("abc", bp.DEFAULT_MIN_FUNDS), ("0", 1), ("50", 50)):
        monkeypatch.setenv(bp.MIN_FUNDS_ENV, raw)
        assert bp.min_funds() == expected


def test_entry_module_role_matches_protocol():
    from web import builder_entry
    assert builder_entry.ROLE_ENV == bp.ROLE_ENV
