"""官净写后通知的 web 侧(W6):官净流核实落盘之后，尽快让受影响账户的首页反映新事实。

写权模式(`FC_OFFICIAL_STREAM=1`)下官净流只在主进程运行，每完成一次已核实的写入就在锁外调
`core.engine.official_events.publish(OfficialWritten)`。本模块订阅它:

- 回调在官净流线程里执行，只做两件轻活就返回，绝不阻塞官净流:
  ① 对 `funds_changed` 的账户立即做资金写路由同款的进程内失效(`WRITE_INVALIDATION_KEYS` 读缓存 +
     今日快照标记)。`/api/funds` 的 30 s 读缓存不认资金文件身份，不失效会在结算后继续回旧持仓;
  ② 把受影响账户登记进待刷新表(按账户合并)。
- 一条后台线程逐账户刷新:最后一条事件后静默 `DEBOUNCE_SECONDS` 再刷，事件连续不断时最迟
  `MAX_WAIT_SECONDS` 也刷一次;同一账户上次刷新结束后至少隔 `MIN_GAP_SECONDS`。刷新 = `/internal/refresh`
  对单个账户做的那段工作(monitor 结果 + 首页预建),由 `web.main` 注入(`ops_routes.refresh_owner`)。
  单线程串行 = 同一账户同一时刻只有一次刷新(单飞);刷新期间又来的事件在本次结束后再刷一次，
  保证最后一次刷新开始于最后一次写入之后。
- 旧结果盖不住新结果：首页只经 `PAGES.publish_dashboard` 发布，它在发布前核对来源 token(资金文件
  stat + 失效代次)与盘上身份(官净 / 入账账本),构建期间又有写入就放弃;页面正在构建时也不抢。核对与换值是一体的
  (P1-5):核对前取条目快照，账户发布锁内确认快照没变才换值，期间有别的发布(完整周期、另一次预建)就重新核对,
  已发布的较新页面不会被较旧结果覆盖，拒绝时原页面不动。
- 通知只是加快更新：页面读取路径本身按文件身份发现变化并重建。通知丢失、刷新失败、服务重启都不影响正确性。
- 刷新不持任何 core 锁;刷新异常只记日志与计数，不回传官净流。未启动(关闭 / 影子 / builder 子进程)时
  回调是空操作，线程也不起。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable

from core.engine import official_events, official_mode
from core.user_store import InvalidUsernameError, validate_username
from web.cache_state import WRITE_INVALIDATION_KEYS, invalidate_read_cache
from web.services.snapshot_service import invalidate_today_snapshot

logger = logging.getLogger(__name__)

# 晚间净值集中披露时事件接连不断,每次刷新都是一轮完整周期(大账户进构建子进程):同一账户最多约两分钟刷一次,
# 控制 2 核小机的 CPU 与内存占用(接管观察期按同一进程峰值看,见任务书第 7 节⑤)。页面读取本身仍会按文件身份重建。
DEBOUNCE_SECONDS = 10.0
MAX_WAIT_SECONDS = 60.0
MIN_GAP_SECONDS = 120.0
STOP_TIMEOUT_SECONDS = 5.0
THREAD_NAME = "fc-official-notify"


def invalidate_after_funds_write(owner: str) -> None:
    """资金写路由在写盘之后做的那两项进程内失效(`fund_service` 同款),按账户目录名限定范围。"""
    invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=owner)
    invalidate_today_snapshot(scope=owner)


def _names(value) -> set:
    """事件里的账户集合;单个字符串按一个账户处理，不可迭代按空。"""
    if value is None:
        return set()
    if isinstance(value, str):
        return {value}
    try:
        return set(value)
    except TypeError:
        return set()


class OfficialNotifier:
    """按账户合并写后通知、单线程逐账户刷新。`start(refresh)` 之前及 `stop()` 之后，回调一律忽略。"""

    def __init__(self, *, debounce=DEBOUNCE_SECONDS, max_wait=MAX_WAIT_SECONDS, min_gap=MIN_GAP_SECONDS,
                 clock=time.monotonic, invalidate: Callable[[str], None] | None = None):
        self._debounce = float(debounce)
        self._max_wait = float(max_wait)
        self._min_gap = float(min_gap)
        self._clock = clock
        # None = 调用时现取模块级 `invalidate_after_funds_write`(测试可整体替换)。
        self._invalidate = invalidate
        self._cond = threading.Condition(threading.Lock())
        self._pending: dict[str, list[float]] = {}      # 账户 → [首条事件时刻, 末条事件时刻]
        self._last_done: dict[str, float] = {}          # 账户 → 上次刷新结束时刻
        self._refresh: Callable[[str], object] | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._generation = 0
        self._active = False
        self._counts: Counter = Counter()

    # ── 生命周期 ──────────────────────────────────────────────────────
    def start(self, refresh: Callable[[str], object]) -> bool:
        """起刷新线程。已在跑，或上一代线程 join 超时仍未退出 → False(任意时刻最多一条)。"""
        if not callable(refresh):
            raise TypeError("refresh 必须可调用")
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._generation += 1
            gen = self._generation
            self._refresh = refresh
            self._running = True
            self._pending.clear()
            self._last_done.clear()
            thread = threading.Thread(target=self._run, args=(gen,), name=THREAD_NAME, daemon=True)
            self._thread = thread
            thread.start()
        return True

    def stop(self, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
        """先关代、丢弃未到期的待刷新账户，再 join。join 超时(正卡在一次 monitor 里)保留线程引用并拒绝重启;
        那次刷新收尾后线程发现代已失效即退出，不再取新账户。"""
        with self._cond:
            thread = self._thread
            self._running = False
            self._generation += 1
            if self._pending:
                self._counts["dropped_on_stop"] += len(self._pending)
                self._pending.clear()
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=timeout)
        if thread is not None and thread.is_alive():
            logger.warning("官净写后通知线程未在 %.1fs 内退出(daemon,本次刷新收尾后自行退出);保留线程引用,拒绝重启",
                           timeout)
            return
        with self._cond:
            if self._thread is thread:
                self._thread = None

    def is_running(self) -> bool:
        with self._cond:
            thread = self._thread
            return self._running and thread is not None and thread.is_alive()

    def stats(self) -> dict:
        with self._cond:
            out = dict(self._counts)
            out.update(running=self._running, pending=len(self._pending), active=self._active)
        return out

    # ── 回调(官净流线程)──────────────────────────────────────────────
    def on_event(self, event) -> None:
        """`official_events` 订阅回调：失效 + 登记，立即返回。不持官净流任何锁(发布方保证),也不做 IO。"""
        with self._cond:
            if not self._running:
                self._counts["ignored"] += 1
                return
            gen = self._generation
        changed_raw = _names(getattr(event, "funds_changed", None))
        owners: set = set()
        invalid = 0
        for name in _names(getattr(event, "owners", None)) | changed_raw:
            try:
                owners.add(validate_username(name))
            except InvalidUsernameError:
                invalid += 1
        changed = owners & changed_raw
        # ① 资金文件已被结算改写：先失效、后登记，刷新必然晚于失效(失效也会让在途的旧构建发布不了)。
        invalidated = failed = 0
        for owner in sorted(changed):
            try:
                (self._invalidate or invalidate_after_funds_write)(owner)
                invalidated += 1
            except Exception:  # noqa: BLE001 — 失效失败只计数;读路径仍按资金文件身份发现变化
                failed += 1
                logger.warning("官净写后读缓存失效失败(user=%s)", owner, exc_info=True)
        with self._cond:
            self._counts["invalid_owners"] += invalid
            self._counts["invalidations"] += invalidated
            self._counts["invalidation_errors"] += failed
            if not self._running or self._generation != gen:
                self._counts["ignored"] += 1
                return
            self._counts["events"] += 1
            now = self._clock()
            for owner in owners:
                slot = self._pending.get(owner)
                if slot is None:
                    self._pending[owner] = [now, now]
                else:
                    slot[1] = now
                    self._counts["coalesced"] += 1
            if owners:
                self._cond.notify_all()

    # ── 刷新线程 ──────────────────────────────────────────────────────
    def _live(self, gen: int) -> bool:
        return self._running and self._generation == gen

    def _next_due_locked(self, now: float):
        """返回 (到期账户, None) 或 (None, 最近一个到期还要等多久;无待刷新为 None)。多个到期时先刷首条事件最早的。"""
        best = best_first = wait = None
        for owner, (first, last) in self._pending.items():
            due = min(last + self._debounce, first + self._max_wait)
            done = self._last_done.get(owner)
            if done is not None:
                due = max(due, done + self._min_gap)
            if due <= now:
                if best is None or first < best_first:
                    best, best_first = owner, first
            else:
                wait = due - now if wait is None else min(wait, due - now)
        return (best, None) if best is not None else (None, wait)

    def _run(self, gen: int) -> None:
        while True:
            with self._cond:
                owner = None
                while owner is None:
                    if not self._live(gen):
                        return
                    owner, wait = self._next_due_locked(self._clock())
                    if owner is None:
                        self._cond.wait(wait)
                del self._pending[owner]
                self._active = True
                refresh = self._refresh
            try:
                self._refresh_one(refresh, owner)
            finally:
                with self._cond:
                    self._active = False
                    self._last_done[owner] = self._clock()

    def _refresh_one(self, refresh, owner: str) -> None:
        try:
            found = refresh(owner)
        except Exception:  # noqa: BLE001 — 单账户失败不拖垮线程，也不回传官净流;读路径兜底
            logger.warning("官净写后刷新失败(user=%s)", owner, exc_info=True)
            with self._cond:
                self._counts["refresh_errors"] += 1
            return
        with self._cond:
            self._counts["skipped_unknown" if found is False else "refreshes"] += 1


NOTIFIER = OfficialNotifier()


def enabled() -> bool:
    """只有写权模式的主进程会发布写后通知(官净流不在构建子进程运行)。"""
    return official_mode.write_mode() and not official_mode.is_builder()


def start(refresh: Callable[[str], object]) -> bool:
    """写权模式下起刷新线程并订阅写后通知;关闭 / 影子 / builder → False,什么都不做。
    须在 `official_stream.start()` 之前调用，官净流的第一条通知才不会落空。"""
    if not enabled():
        return False
    started = NOTIFIER.start(refresh)
    if started:
        official_events.subscribe(NOTIFIER.on_event)
    return started


def stop(timeout: float = STOP_TIMEOUT_SECONDS) -> None:
    """先退订再停线程。须在 `official_stream.stop()` 之后、首页状态机 / 页面后台 / 构建子进程停止之前调用。"""
    official_events.unsubscribe(NOTIFIER.on_event)
    NOTIFIER.stop(timeout)


def stats() -> dict:
    return NOTIFIER.stats()
