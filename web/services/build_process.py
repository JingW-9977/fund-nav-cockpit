"""大范围首页构建进程隔离的执行协议(默认关闭；方案见 docs/ARCHITECTURE.md)。

主进程用 `forkserver` 起一个可在空闲时回收的 builder 子进程，经一条 multiprocessing Pipe 双向通信：

- 主进程 → builder:请求 `{"t": "req", "e": 代次, "rid": 请求编号, "kind", "payload"}`,builder 回 `res`;
- builder → 主进程：同步调用 `call`(主进程回 `reply`)与单向通知 `note`,另每 5 s 发心跳 `hb`。

每条消息带进程代次(epoch);主进程只接收当前代次、且仍在登记表中的请求编号的结果，其余丢弃并计数。
主进程侧每代连接各有一条发送线程：调用方只把序列化好的消息入队，不在管道上阻塞，请求期限覆盖排队与发送；
对端不读管道时由回收路径 shutdown 套接字解除阻塞。
请求有期限：超时或 15 s 无心跳即判卡死，先 SIGTERM、5 s 后 SIGKILL 回收，作废代次，按 5 / 15 / 30 s
退避重启；进程退出时一次唤醒该代次下全部等待者。
Linux 上空闲满 15 分钟且常驻内存至少 256 MiB 的 builder 正常退出，下次请求直接拉起。本模块只管协议与生命周期，业务处理器由
`web.services.build_jobs` 在两端分别注册。`FC_BUILD_PROCESS=1` 才启动；未启动时一切照旧在主进程执行。
"""
import itertools
import logging
import multiprocessing
import os
import pickle
import queue
import socket
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger(__name__)

ENABLED_ENV = "FC_BUILD_PROCESS"
MIN_FUNDS_ENV = "FC_BUILD_PROCESS_MIN_FUNDS"
ROLE_ENV = "FC_BUILD_PROCESS_ROLE"
DEFAULT_MIN_FUNDS = 200
READY_TIMEOUT_SECONDS = 60.0
HEARTBEAT_SECONDS = 5.0
HEARTBEAT_STALE_SECONDS = 15.0
TERMINATE_GRACE_SECONDS = 5.0
RESTART_BACKOFF_SECONDS = (5.0, 15.0, 30.0)
IDLE_RECLAIM_SECONDS = 15 * 60
IDLE_RECLAIM_RSS_KIB = 256 * 1024
IDLE_CHECK_SECONDS = 30
CALL_WORKERS = 4
BUILDER_WORKERS = 3


class BuildProcessError(RuntimeError):
    """builder 协议层失败的基类：调用方按「本次构建 / monitor 失败」处理，不回落主进程自跑。"""


class BuildProcessUnavailable(BuildProcessError):
    """builder 未启动、已退出或处于重启退避中。"""


class BuildProcessTimeout(BuildProcessError):
    """请求或调用超过期限(调用方此时已回收 builder)。"""


class BuildProcessBusy(BuildProcessError):
    """同类在途请求已达容量上限，不排队。"""


class RemoteError(BuildProcessError):
    """对端抛出、本端无对应类型的异常；保留原类型名与项目内抛出位置。"""

    def __init__(self, remote_type, message, site=None):
        super().__init__(f"{remote_type}: {message}")
        self.remote_type = remote_type
        self.remote_message = message
        self.site = site


class CallSendFailed(BuildProcessError):
    """同步调用未能送达对端(管道已断)。"""


class CallTimeout(BuildProcessError):
    """同步调用已送出，期限内未收到回执(对端可能已执行)。"""


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "0") == "1"


def is_builder() -> bool:
    return os.environ.get(ROLE_ENV) == "builder"


def min_funds() -> int:
    try:
        return max(1, int(os.environ.get(MIN_FUNDS_ENV, DEFAULT_MIN_FUNDS)))
    except ValueError:
        return DEFAULT_MIN_FUNDS


def _resident_kib(pid: int) -> int | None:
    """读取构建进程当前的常驻内存；没有 Linux 进程读数时保留进程。"""
    try:
        with (Path("/proc") / str(pid) / "status").open(encoding="ascii", errors="replace") as source:
            for line in source:
                if line.startswith("VmRSS:"):
                    fields = line.split()
                    if len(fields) == 3 and fields[1].isdigit() and fields[2] == "kB":
                        return int(fields[1])
                    break
    except OSError:
        pass
    return None


def describe_exception(exc: BaseException) -> dict:
    """跨进程传递的异常描述：类型全名、消息与项目内最近抛出位置(不含参数值)。"""
    site = None
    root = Path(__file__).resolve().parents[2]
    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        try:
            path = Path(frame.filename).resolve()
        except OSError:
            continue
        if root in path.parents:
            site = f"{path.relative_to(root).as_posix()}:{frame.lineno}"
            break
    return {"type": f"{type(exc).__module__}.{type(exc).__qualname__}", "message": str(exc), "site": site}


_EXCEPTION_TYPES = {}


def register_exception(cls) -> None:
    """登记可原样重建的异常类型(只接受单个消息参数的构造)。"""
    _EXCEPTION_TYPES[f"{cls.__module__}.{cls.__qualname__}"] = cls


def rebuild_exception(info: dict) -> BaseException:
    """按类型重建对端异常；对端在项目内的抛出位置挂在 `remote_site`(失败日志据此输出 `remote_at`)。"""
    exc = _rebuild(info)
    exc.remote_site = info.get("site")
    return exc


def _rebuild(info: dict) -> BaseException:
    cls = _EXCEPTION_TYPES.get(info.get("type"))
    if cls is not None:
        try:
            return cls(info.get("message", ""))
        except Exception:  # noqa: BLE001 — 构造签名不符时退回通用远端异常
            pass
    if info.get("type") in ("builtins.RuntimeError", "builtins.ValueError", "builtins.OSError", "builtins.TypeError"):
        return {"builtins.RuntimeError": RuntimeError, "builtins.ValueError": ValueError,
                "builtins.OSError": OSError, "builtins.TypeError": TypeError}[info["type"]](info.get("message", ""))
    return RemoteError(info.get("type", "?"), info.get("message", ""), info.get("site"))


for _cls in (BuildProcessError, BuildProcessUnavailable, BuildProcessTimeout, BuildProcessBusy):
    register_exception(_cls)


class _Pending:
    __slots__ = ("epoch", "kind", "event", "value", "error", "context")

    def __init__(self, epoch, kind, context=None):
        self.epoch = epoch
        self.kind = kind
        self.event = threading.Event()
        self.value = None
        self.error = None
        self.context = context


class BuildProcessClient:
    """主进程侧：生命周期、请求登记表、期限 / 心跳看门狗与对端调用分发。"""

    def __init__(self, *, settings_provider=None, entry=None, clock=time.monotonic):
        self._clock = clock
        self._settings_provider = settings_provider or _default_settings
        # 子进程入口(可 pickle 的模块级函数);默认 web.builder_entry.main,测试可换成自己的入口。
        self._entry = entry
        self._lock = threading.Lock()
        self._spawn_lock = threading.Lock()
        self._proc = None
        self._conn = None
        self._outbox = None
        self._epoch = 0
        self._pending = {}
        self._rids = itertools.count(1)
        self._last_seen = 0.0
        self._last_work = 0.0
        self._ready_epoch = 0
        self._dead_at = None
        self._failures = 0
        self._started = False
        self._stopping = threading.Event()
        self._calls = None
        self._watchdog = None
        self._call_handlers = {}
        self._note_handlers = {}
        self._limits = {}
        self._in_flight = {}
        self.counters = {"late_messages": 0, "restarts": 0, "killed": 0, "busy": 0, "idle_reclaims": 0}

    # ── 注册 ──────────────────────────────────────────────────────────────
    def register_call(self, name, handler) -> None:
        """builder 发来的同步调用 `name(rid, *args)` 由 handler 在主进程调用线程池执行。"""
        self._call_handlers[name] = handler

    def register_note(self, name, handler) -> None:
        self._note_handlers[name] = handler

    def set_limit(self, kind, limit) -> None:
        self._limits[kind] = limit

    # ── 生命周期 ──────────────────────────────────────────────────────────
    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> bool:
        if self._started:
            return True
        self._stopping.clear()
        self._calls = ThreadPoolExecutor(max_workers=CALL_WORKERS, thread_name_prefix="build-call")
        self._started = True
        self._watchdog = threading.Thread(target=self._watch, name="build-watchdog", daemon=True)
        self._watchdog.start()
        # 首次拉起放后台：服务启动不等 builder 导入完业务模块；期间到达的请求在 _spawn 锁上等同一次拉起。
        threading.Thread(target=self._initial_spawn, name="build-spawn", daemon=True).start()
        return True

    def _initial_spawn(self) -> None:
        try:
            self._spawn()
        except Exception:  # noqa: BLE001 — 首次拉起失败按退避重试，不阻断服务
            if not self._stopping.is_set():
                logger.exception("builder 首次启动失败，按退避重试")

    def stop(self) -> None:
        if not self._started:
            return
        self._stopping.set()
        self._started = False
        with self._lock:
            proc, outbox, epoch = self._proc, self._outbox, self._epoch
        if proc is not None:
            if outbox is not None:
                outbox.put(_dumps({"t": "stop", "e": epoch}))   # 只入队，不在管道上等
            proc.join(TERMINATE_GRACE_SECONDS)
            self._on_exit(epoch, "stopped")          # 仍未退出则 shutdown 连接并回收进程
        if self._calls is not None:
            self._calls.shutdown(wait=False, cancel_futures=True)
            self._calls = None

    def _spawn(self) -> None:
        with self._spawn_lock:
            with self._lock:
                if self._stopping.is_set() or self._proc is not None and self._proc.is_alive():
                    return
                unregistered = self._epoch if (self._proc is not None or self._conn is not None) else None
            if unregistered is not None:
                # 进程已死、接收线程尚未读到 EOF:先登记该代次退出(唤醒其等待者、计入退避)，本次按退避处理
                self._on_exit(unregistered, "exited")
                raise BuildProcessUnavailable("builder 已退出，重启退避中")
            with self._lock:
                if self._stopping.is_set():
                    return
                self._epoch += 1
                epoch = self._epoch
            try:
                entry = self._entry
                if entry is None:
                    from web import builder_entry
                    entry = builder_entry.main
                proc, parent_conn = self._start_process(entry, epoch, self._settings_provider())
            except Exception as exc:
                with self._lock:
                    self._dead_at = self._clock()
                    self._failures += 1
                raise BuildProcessUnavailable("builder 进程无法启动") from exc
            ready = threading.Event()
            outbox = queue.SimpleQueue()
            sender = threading.Thread(target=self._send_loop, args=(parent_conn, epoch, outbox),
                                      name=f"build-send-{epoch}", daemon=True)
            receiver = threading.Thread(target=self._receive, args=(parent_conn, epoch, ready, outbox, sender),
                                        name=f"build-recv-{epoch}", daemon=True)
            with self._lock:
                self._proc, self._conn, self._outbox = proc, parent_conn, outbox
                self._last_seen = self._clock()
            sender.start()
            receiver.start()
            if not ready.wait(READY_TIMEOUT_SECONDS):
                logger.error("builder 未在 %.0f s 内就绪(epoch=%d)", READY_TIMEOUT_SECONDS, epoch)
                self._kill(epoch, "ready_timeout")
                raise BuildProcessUnavailable("builder 启动超时")
            if self._stopping.is_set():
                self._on_exit(epoch, "stopped")      # 拉起途中已停服：不留无人使用的子进程
                raise BuildProcessUnavailable("builder 已停止")
            with self._lock:
                alive = epoch == self._epoch and self._conn is parent_conn
            if not alive:
                raise BuildProcessUnavailable("builder 就绪前已退出")
            if epoch > 1:
                self.counters["restarts"] += 1
            logger.info("builder 已就绪 epoch=%d pid=%s", epoch, proc.pid)

    def _start_process(self, entry, epoch, settings):
        """起一个 `forkserver` 子进程并返回 (进程, 主进程端连接)。"""
        ctx = multiprocessing.get_context("forkserver")
        parent_conn, child_conn = ctx.Pipe()
        proc = ctx.Process(target=entry, args=(child_conn, epoch, settings), name=f"fc-builder-{epoch}", daemon=True)
        proc.start()
        child_conn.close()
        return proc, parent_conn

    def _ensure_running(self) -> int:
        if not self._started or self._stopping.is_set():
            raise BuildProcessUnavailable("builder 未启用")
        with self._lock:
            if self._proc is not None and self._proc.is_alive():
                return self._epoch
            dead_at, failures = self._dead_at, self._failures
        if dead_at is not None:
            delay = RESTART_BACKOFF_SECONDS[min(max(failures, 1), len(RESTART_BACKOFF_SECONDS)) - 1]
            if self._clock() - dead_at < delay:
                raise BuildProcessUnavailable("builder 重启退避中")
        self._spawn()
        with self._lock:
            return self._epoch

    def _reap(self, proc) -> None:
        if proc.is_alive():
            proc.terminate()
            proc.join(TERMINATE_GRACE_SECONDS)
        if proc.is_alive():
            proc.kill()
            proc.join(TERMINATE_GRACE_SECONDS)

    def _kill(self, epoch, reason) -> None:
        if self._on_exit(epoch, reason, killed=True):
            logger.warning("已回收 builder epoch=%d reason=%s", epoch, reason)

    def _on_exit(self, epoch, reason, *, killed=False) -> bool:
        """登记本代次退出：摘下进程与连接、唤醒全部等待者、回收进程。管道 EOF 与主动回收只登记一次。

        主动回收的计数在锁内、唤醒等待者之前累加：调用方拿到「已退出」时计数已可见。"""
        with self._lock:
            if epoch != self._epoch or (self._proc is None and self._conn is None):
                return False
            proc, conn, outbox = self._proc, self._conn, self._outbox
            if reason == "idle_memory":
                # 从请求登记到收尾都算在途，包括等待拉起、尚未进入 _pending 的时段。
                # 与摘下进程同一把锁，新请求只能先占住旧进程或等下一代。
                idle_seconds = self._clock() - self._last_work
                if (self._stopping.is_set() or self._ready_epoch != epoch
                        or any(self._in_flight.values()) or idle_seconds < IDLE_RECLAIM_SECONDS
                        or not proc.is_alive()):
                    return False
                rss_kib = _resident_kib(proc.pid)
                if rss_kib is None or rss_kib < IDLE_RECLAIM_RSS_KIB:
                    return False
                self.counters["idle_reclaims"] += 1
            self._proc = None
            self._conn = None
            self._outbox = None
            if reason not in ("stopped", "idle_memory"):
                self._dead_at = self._clock()
                self._failures += 1
            if killed:
                self.counters["killed"] += 1
            waiting = [p for p in self._pending.values() if p.epoch == epoch]
        if reason == "idle_memory":
            outbox.put(_dumps({"t": "stop", "e": epoch}))
            proc.join(TERMINATE_GRACE_SECONDS)
        if conn is not None:
            _shutdown(conn)          # 唤醒阻塞的读写，不释放描述符：由接收线程退出时关闭(见 _receive)
        if outbox is not None:
            outbox.put(None)         # 发送线程收尾
        for pending in waiting:
            pending.error = BuildProcessUnavailable(f"builder 已退出({reason})")
            pending.event.set()
        if proc is not None and proc.is_alive():
            self._reap(proc)
        if reason == "idle_memory":
            logger.info("builder 空闲回收 epoch=%d pid=%s 空闲=%.0fs 回收前常驻=%.1f MiB",
                        epoch, proc.pid, idle_seconds, rss_kib / 1024)
        return True

    # ── 请求 ──────────────────────────────────────────────────────────────
    def request(self, kind, payload, *, deadline, context=None):
        """发起一次请求并等待结果；超时即回收 builder 并抛 BuildProcessTimeout。"""
        limit = self._limits.get(kind)
        with self._lock:
            if limit is not None and self._in_flight.get(kind, 0) >= limit:
                self.counters["busy"] += 1
                raise BuildProcessBusy(f"{kind} 在途请求已达上限 {limit}")
            self._in_flight[kind] = self._in_flight.get(kind, 0) + 1
        rid = None
        try:
            epoch = self._ensure_running()
            rid = next(self._rids)
            pending = _Pending(epoch, kind, context)
            data = _dumps({"t": "req", "e": epoch, "rid": rid, "kind": kind, "payload": payload})
            with self._lock:
                if epoch != self._epoch or self._outbox is None:
                    raise BuildProcessUnavailable("builder 已切换代次")
                self._pending[rid] = pending
                outbox = self._outbox
            outbox.put(data)         # 期限从这里起算，覆盖排队与实际发送
            if not pending.event.wait(deadline):
                self._kill(epoch, f"{kind}_deadline")
                raise BuildProcessTimeout(f"{kind} 超过期限 {deadline:.0f}s")
            if pending.error is not None:
                raise pending.error
            return pending.value
        finally:
            with self._lock:
                if rid is not None:
                    self._pending.pop(rid, None)
                self._in_flight[kind] = max(0, self._in_flight.get(kind, 1) - 1)
                self._last_work = self._clock()

    def pending_context(self, rid):
        with self._lock:
            pending = self._pending.get(rid)
            return None if pending is None else pending.context

    # ── 收发 ──────────────────────────────────────────────────────────────
    def _send_loop(self, conn, epoch, outbox) -> None:
        """本代次唯一的写者：按入队顺序发送；发送失败即登记退出(唤醒全部等待者)。"""
        while True:
            data = outbox.get()
            if data is None:
                return
            try:
                conn.send_bytes(data)
            except (OSError, ValueError):
                self._on_exit(epoch, "send_failed")
                return

    def _receive(self, conn, epoch, ready, outbox, sender) -> None:
        try:
            self._receive_loop(conn, epoch, ready, outbox)
        finally:
            ready.set()          # 就绪前退出也立即唤醒 _spawn,不白等就绪期限
            # 连接只在读写两条线程都结束后由这里关闭：读写到一半时别处关闭，描述符编号可能被下一代
            # 管道复用，读写串到新管道。走到这里时本代次已登记退出(shutdown + 发送线程收尾标记)。
            sender.join(TERMINATE_GRACE_SECONDS)
            try:
                conn.close()
            except OSError:
                pass

    def _receive_loop(self, conn, epoch, ready, outbox) -> None:
        while True:
            try:
                message = conn.recv()
            except (EOFError, OSError):
                # 停服发出 stop 后子进程正常退出，不计入故障与退避
                self._on_exit(epoch, "stopped" if self._stopping.is_set() else "exited")
                return
            except Exception:  # noqa: BLE001 — 反序列化失败视为协议损坏，回收进程
                logger.exception("builder 消息无法解析 epoch=%d", epoch)
                self._kill(epoch, "bad_message")
                return
            with self._lock:
                current = epoch == self._epoch
                if current:
                    self._last_seen = self._clock()
            if not current:
                self.counters["late_messages"] += 1
                continue
            kind = message.get("t")
            if kind == "ready":
                with self._lock:
                    self._ready_epoch = epoch
                    self._last_work = self._clock()
                ready.set()
            elif kind == "res":
                self._deliver(message)
            elif kind == "call":
                calls = self._calls
                if calls is not None:
                    calls.submit(self._serve_call, outbox, epoch, message)
            elif kind == "note":
                handler = self._note_handlers.get(message.get("name"))
                if handler is not None:
                    try:
                        handler(*message.get("args", ()))
                    except Exception:  # noqa: BLE001 — 通知失败只记日志
                        logger.warning("builder 通知处理失败 name=%s", message.get("name"), exc_info=True)

    def _deliver(self, message) -> None:
        with self._lock:
            pending = self._pending.get(message.get("rid"))
            if pending is None or pending.epoch != message.get("e"):
                self.counters["late_messages"] += 1
                return
        if message.get("ok"):
            pending.value = message.get("value")
            with self._lock:
                self._failures = 0          # 本代次已正常出结果，重启退避从头计
                self._dead_at = None
        else:
            pending.error = rebuild_exception(message.get("error") or {})
        pending.event.set()

    def _serve_call(self, outbox, epoch, message) -> None:
        handler = self._call_handlers.get(message.get("name"))
        try:
            if handler is None:
                raise BuildProcessError(f"未知调用 {message.get('name')}")
            reply = {"t": "reply", "e": epoch, "cid": message.get("cid"), "ok": True,
                     "value": handler(message.get("rid"), *message.get("args", ()))}
            data = _dumps(reply)
        except Exception as exc:  # noqa: BLE001 — 调用或回执序列化失败原样回传对端
            data = _dumps({"t": "reply", "e": epoch, "cid": message.get("cid"), "ok": False,
                                         "error": describe_exception(exc)})
        with self._lock:
            current = epoch == self._epoch and self._outbox is outbox
        if not current:
            self.counters["late_messages"] += 1
            return
        outbox.put(data)

    def _watch(self) -> None:
        next_idle_check = self._clock() + IDLE_CHECK_SECONDS
        while not self._stopping.wait(1.0):
            if self._watchdog is not threading.current_thread():
                return           # stop 后又 start:旧看门狗让位给新的一条
            with self._lock:
                epoch = self._epoch
                busy = any(p.epoch == epoch for p in self._pending.values())
                # 就绪前心跳线程尚未起，卡在导入由就绪期限负责
                stale = (self._proc is not None and self._ready_epoch == epoch
                         and self._clock() - self._last_seen > HEARTBEAT_STALE_SECONDS)
            if busy and stale:
                self._kill(epoch, "heartbeat_stale")
            elif self._clock() >= next_idle_check:
                next_idle_check = self._clock() + IDLE_CHECK_SECONDS
                # 回收期间新请求可登记，但要等旧进程退出才能拉起下一代；拉起中略过本次巡检。
                if self._spawn_lock.acquire(blocking=False):
                    try:
                        self._on_exit(epoch, "idle_memory")
                    finally:
                        self._spawn_lock.release()


class BuilderServer:
    """builder 子进程侧：请求分发、对主进程的同步调用 / 单向通知与心跳。"""

    def __init__(self, conn, epoch):
        self._conn = conn
        self._epoch = epoch
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        self._calls = {}
        self._cids = itertools.count(1)
        self._handlers = {}
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=BUILDER_WORKERS, thread_name_prefix="builder")

    def register_request(self, kind, handler) -> None:
        """handler(rid, payload) -> value;抛出的异常原样回传主进程。"""
        self._handlers[kind] = handler

    def _send(self, message) -> None:
        self._send_bytes(_dumps(message))

    def _send_bytes(self, data) -> None:
        with self._send_lock:
            self._conn.send_bytes(data)

    def call(self, name, rid, *args, deadline):
        """同步调用主进程 `name`;未送达抛 CallSendFailed,超时抛 CallTimeout,对端异常原样重建。"""
        cid = next(self._cids)
        slot = {"event": threading.Event(), "message": None}
        with self._lock:
            self._calls[cid] = slot
        try:
            try:
                self._send({"t": "call", "e": self._epoch, "cid": cid, "rid": rid, "name": name, "args": args})
            except (OSError, EOFError, ValueError) as exc:
                raise CallSendFailed(f"{name} 未送达主进程") from exc
            if not slot["event"].wait(deadline):
                raise CallTimeout(f"{name} 超过期限 {deadline:.1f}s")
            reply = slot["message"]
            if not reply.get("ok"):
                raise rebuild_exception(reply.get("error") or {})
            return reply.get("value")
        finally:
            with self._lock:
                self._calls.pop(cid, None)

    def note(self, name, *args) -> None:
        try:
            self._send({"t": "note", "e": self._epoch, "name": name, "args": args})
        except Exception:  # noqa: BLE001 — 单向通知丢失不影响构建
            logger.debug("builder 通知未送达 name=%s", name)

    def _beat(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                self._send({"t": "hb", "e": self._epoch})
            except Exception:  # noqa: BLE001 — 主进程已断开
                self._stop.set()

    def _serve(self, message) -> None:
        rid = message.get("rid")
        handler = self._handlers.get(message.get("kind"))
        try:
            if handler is None:
                raise BuildProcessError(f"未知请求 {message.get('kind')}")
            reply = {"t": "res", "e": self._epoch, "rid": rid, "ok": True, "value": handler(rid, message.get("payload"))}
            data = _dumps(reply, monitor_reply=message.get("kind") == "monitor")
        except BaseException as exc:  # noqa: BLE001 — 请求或回执序列化失败原样回传，只影响这一个请求
            data = _dumps({"t": "res", "e": self._epoch, "rid": rid, "ok": False,
                                         "error": describe_exception(exc)})
        try:
            self._send_bytes(data)
        except Exception:  # noqa: BLE001 — 主进程已断开，结果丢弃
            self._stop.set()

    def run(self) -> None:
        threading.Thread(target=self._beat, name="builder-heartbeat", daemon=True).start()
        self._send({"t": "ready", "e": self._epoch, "pid": os.getpid()})
        while not self._stop.is_set():
            try:
                message = self._conn.recv()
            except (EOFError, OSError):
                break
            kind = message.get("t")
            if kind == "req":
                self._pool.submit(self._serve, message)
            elif kind == "reply":
                with self._lock:
                    slot = self._calls.get(message.get("cid"))
                if slot is not None:
                    slot["message"] = message
                    slot["event"].set()
            elif kind == "stop":
                break
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)


def _dumps(message, *, monitor_reply=False) -> bytes:
    """消息序列化为与 `Connection.recv` 兼容的字节(标准 pickle;消息不含连接、套接字等需特殊归约的对象)。
    在调用方线程完成，序列化失败不会写出半条消息。"""
    if monitor_reply:
        from web.services.monitor_wire import dumps_monitor_reply
        return dumps_monitor_reply(message)
    return pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)


def _shutdown(conn) -> None:
    """关闭连接底层 socket 的读写两端：阻塞中的读立即得到 EOF,在途写失败；描述符仍由持有者关闭。"""
    try:
        sock = socket.socket(fileno=conn.fileno())
    except (OSError, ValueError):
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        sock.detach()


def _default_settings() -> dict:
    """子进程按主进程当前的数据根重建路径(测试会把 DATA_DIR 指到临时目录)。"""
    from core import config
    return {"data_dir": str(config.DATA_DIR), "cache_file": str(config.CACHE_FILE),
            "funds_file": str(config.FUNDS_FILE)}


CLIENT = BuildProcessClient()


def start() -> bool:
    if not enabled() or is_builder():
        return False
    from web.services import build_jobs
    build_jobs.install_parent(CLIENT)
    return CLIENT.start()


def stop() -> None:
    CLIENT.stop()
