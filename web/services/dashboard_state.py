"""首页「永不重建」增量状态机(v1.13.0 阶段 A:`QuoteEvent` + `BaseReplaced`;方案 docs/DASHBOARD_STORAGE.md)。

每账户一台 `AccountState`:**基底 `Base`** = 最近一次完整周期发布的首页输出及其全部估值输入(`_cycle_inputs`:
fund_list / 计算视图 / 行情 / 债基均值 / FX / 轮上下文)与基底捕获的入账账本视图;热流每发布一份新快照
(`quote_stream.subscribe`),工作线程在**基底副本**上只换行情 / FX / 黄金重算(`estimate_rows` → `project_valuation` /
`project_positions`(消费同一份副本)/ `get_watchlist_payload` → `assemble_dashboard`),经发布校验(4.7:基底代次 +
三分量各自单调 + 时钟桶 + 事实版本)与共享证据闸(`evidence_gate`)后替换页面可见值(`PageRefresh.publish_overlay`),
**不触网、不写任何文件**(留样字段只在副本上推进后随副本丢弃;展示证据除外)。

**统一发布协议**(Review R1 / R2 P1):每账户一把发布锁 `AccountState.lock`,**所有**换 / 建 / 淘汰首页条目的路径
(`read()` 硬失效与容量淘汰、`keep_after_soft_write` 软写入、`restore_dashboard`、`publish_dashboard` 预建,经
`page_refresh._state_publish_lock` / `key_lock` / `drop_base`)、基底发布(`publish_base`,由 `_build` 调用)与覆盖发布
(`overlay`)都在它里面;顺序固定为「先确定最终候选 → 锁内预检条目仍可发布 → 只记该候选的展示证据 → 换可见值 / 换基底」:
被丢弃的候选(复合值落选、校验不过、条目已换)不会触发账本与观察者;基底被证据闸拒绝 → 整份不记不发布,交回 `_build`
按既有失效规则(StaleBuild)重建。计算在锁外,锁内只剩证据 IO 与换值。

完整周期的触发条件、节拍与全部写入在阶段 A **一律不改**:覆盖只换 `_Entry.value`,`_Entry.completed` 仍由完整周期推进,
10 s 重建照旧排队;新基底发布时若热流快照已新于基底行情且在交易时段,先在预算内(`OVERLAY_COMPOSITE_BUDGET_SECONDS`)
叠加一次行情覆盖再可见(复合发布;算完才知超预算只计数;失败 → 基底单独可见,事实优先、时刻如实)。开关
`FC_DASHBOARD_STATE=1` 才启用(默认关:逐位回到今天的路径);admin 等走 builder 的大账户留阶段 E。官净流(C)、
re-sync(D)尚未接入:官净变化仍由完整周期 + 页面身份守门处理。

**资金事件(v1.13.x 阶段 B,`FundsEvent`)**:写路由在资金锁内、`_save` 与两个读缓存失效之后 `register_funds_write`
(只登记:深拷贝写后资金行、换首页条目为「等资金事件」态 —— `PageRefresh.mark_funds_write`),释放锁后
`FundsTicket.submit()` 唤醒工作线程、`wait()` 等回执。工作线程每次唤醒**先**处理全部待处理资金事件、再做行情覆盖:
在基底之上建 gen+1 的**派生基底**(写后资金视图 + 基底缓存副本,副本内按写路由同义清掉受影响基金的
`intraday_pnl_snapshot`,不变量 #11),用热流快照(覆盖本账户时)或基底自带行情算整页 → 锁内复核 → 证据闸 →
`PageRefresh.publish_funds_event`,成功才换基底。任何跳过 / 失败都不发布:条目保持等待态 → 读取 202 → 完整周期重建
(今天的硬失效路径)。处理全程不取资金锁 / `CACHE_LOCK`,写入集合仍只有展示证据。
"""
import copy
import logging
import os
import queue
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field, replace

from core import disclosure_timing, funds_schema, nav_confirm_log, timeutil
from core.engine import quote_stream
from core.engine.fx_rates import peek_fx_rates
from core.engine.gold import peek_gold_prices
from core.engine.monitor import EstimateInputs, LiveMonitorEngine
from core.valuation import evidence_gate, market_facts
from web import cache_only, fund_ops
from web.services import api_service, page_refresh

logger = logging.getLogger(__name__)


OVERLAY_COMPOSITE_BUDGET_SECONDS = 1.0
# 基底超过页面最大年龄就不再覆盖(没人看了 / 周期停了),等下一次完整周期换基底。
BASE_MAX_AGE_SECONDS = page_refresh.MAX_AGE_SECONDS
SUMMARY_LOG_INTERVAL_SECONDS = 300.0
_MARKETS = ("cn", "hk", "us", "jp")
_EVIDENCE_REJECTED = "evidence_gate_rejected"


def enabled() -> bool:
    """`FC_DASHBOARD_STATE=1` 才启用;其余值(含缺省)= 关闭,首页逐位走今天的路径。"""
    return os.environ.get("FC_DASHBOARD_STATE", "0") == "1"


def clock_bucket(market_times) -> tuple:
    """时钟桶 = 北京日期 + 四市场状态 + 是否交易日;桶变了(开 / 收盘跨界)覆盖不接受,等完整周期。"""
    mt = market_times if isinstance(market_times, dict) else {}
    return (
        str(mt.get("as_of") or "")[:10],
        tuple((m, (mt.get(m) or {}).get("status")) for m in _MARKETS),
        mt.get("is_trading_day"),
    )


@dataclass(frozen=True)
class VersionVector:
    base_gen: int
    quotes_seq: int
    fx_as_of: float
    gold_as_of: float
    clock_bucket: tuple
    facts_version: tuple

    @property
    def market_version(self):
        return self.quotes_seq, self.fx_as_of, self.gold_as_of


def accept_reason(displayed, candidate: VersionVector, *, current_gen: int, facts_version, bucket):
    """发布校验(方案 4.7):返回拒绝原因,None = 接受。

    基底代次更高 → 事实优先直接接受;相同 → `quotes_seq` / `fx_as_of` / `gold_as_of` 三分量**分别**不倒退才接受;
    更低 → 拒绝。另要求事实版本与时钟桶与状态机当前一致。三分量全等 = 没有新东西,按 `no_change` 不发布。
    """
    if candidate.base_gen != current_gen or (displayed is not None and candidate.base_gen < displayed.base_gen):
        return "stale_base"
    if candidate.facts_version != facts_version:
        return "facts_version"
    if candidate.clock_bucket != bucket:
        return "clock_bucket"
    if displayed is None or candidate.base_gen > displayed.base_gen:
        return None
    if candidate.quotes_seq < displayed.quotes_seq:
        return "quotes_seq_regress"
    if candidate.fx_as_of < displayed.fx_as_of:
        return "fx_regress"
    if candidate.gold_as_of < displayed.gold_as_of:
        return "gold_regress"
    if (candidate.quotes_seq, candidate.fx_as_of, candidate.gold_as_of) == (
            displayed.quotes_seq, displayed.fx_as_of, displayed.gold_as_of):
        return "no_change"
    return None


class OverlaySkipped(RuntimeError):
    """本拍不出覆盖值(快照未覆盖本账户 / aux 缺失等),等下一拍或完整周期;不是错误。"""


class LabLedgerUnreadable(OverlaySkipped):
    """本拍无法核实的基金，退回完整周期底稿前仍要逐只复核。"""

    def __init__(self, codes):
        super().__init__("lab_ledger_unreadable")
        self.codes = frozenset(codes)


@dataclass
class Base:
    key: tuple
    store: object
    gen: int
    value: page_refresh.BuiltPage
    inputs: dict
    cache_view: object
    funds: object
    funds_revision: object
    nav_log_view: object
    quotes_seq: int
    vector: VersionVector
    created_at: float
    # v1.13.x 阶段 B:基底自带行情的发布身份(= 基底页面的 quote_meta);资金事件改用基底行情时据此如实标 `valuation.snapshot`。
    quote_meta: dict | None = None
    disclosure_profiles: dict | None = None


@dataclass
class Candidate:
    payload: dict
    vector: VersionVector
    evidence: dict
    quote_meta: dict
    # v1.16.0:这份候选的「A股 / 海外」分组实际用的官方市场证据来源(= 基底页面的来源,见 compute)。
    evidence_source: list | None = None


class AccountState:
    def __init__(self, key):
        self.key = key
        # 可重入:预建路径在 key_lock 内再调 drop_base。
        self.lock = threading.RLock()
        self.base: Base | None = None
        self.displayed: VersionVector | None = None
        self.gen = 0
        # 阶段 B(Review first_full P1):自上一份**完整周期**基底以来,资金写入登记过的「需清 intraday 快照」代码。
        # 每个资金事件建派生基底时对 本事件 codes ∪ 本集合 全部清快照 —— 被取代 / 被跳过的前次事件的代码不丢
        # (不变量 #9 / #11)。只在完整周期基底提交(`publish_base`)与放弃基底(`drop_base`)时清空;资金事件发布后
        # 不清(派生基底副本里已清,再清是空操作),留着覆盖「前次跳过、后次再登记」。账户发布锁保护。
        self.pending_invalidations: set[str] = set()


def _facts_version(seed, gen) -> tuple:
    view = seed.get("cache")
    identities = getattr(view, "file_identities", None)
    stamps = tuple(sorted((str(code), repr(identity)) for code, identity in identities.items())) \
        if isinstance(identities, dict) else ()
    return (gen, seed.get("funds_revision"), stamps)


# ── 资金事件(阶段 B)─────────────────────────────────────────────────────────
FUNDS_PUBLISHED = "published"
# 未提交事件的回执超时(Review first_full / 第 2 轮 P2):只有写路由明确 `submit()`(已释放资金锁、锁外清理已做完)的事件
# 才会被处理。登记超过这么久仍未 submit 的事件(写线程异常没走到 submit,或仍未完成)从表里弹出、**不计算不发布**,
# 回执答 `skipped:unsubmitted`;条目保持等待态 → 读取 202 → 完整周期重建。超时不能证明写线程已退出或清理已完成。
FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS = 30.0
_OUTCOME_LOCK = threading.Lock()


def _merge_codes(*groups) -> tuple:
    """按出现顺序去重合并多组代码。"""
    return tuple(dict.fromkeys(code for group in groups for code in (group or ())))


class _FundsOutcome:
    """单个首页条目上一次资金写入的结果(一次性)。被取代的旧事件把它链到新事件上,由新事件的结果一并回答。"""

    __slots__ = ("_done", "result")

    def __init__(self):
        self._done = threading.Event()
        self.result = None

    def resolve(self, result: str) -> None:
        with _OUTCOME_LOCK:
            if self._done.is_set():
                return
            self.result = result
            self._done.set()

    def wait(self, timeout: float) -> bool:
        return self._done.wait(timeout)


class FundsTicket:
    """资金写入的发布回执(给写路由):资金锁内 `register_funds_write` 拿到;释放资金锁(及 `invalidate_intraday_pnl_snapshot`)
    之后 `submit()` 唤醒状态机,再 `wait(timeout)`。等待不持任何锁;超时不影响状态机继续处理。"""

    def __init__(self, manager, outcomes, events=()):
        self._manager = manager
        self._outcomes = tuple(outcomes)
        self._events = tuple(events)

    def submit(self) -> None:
        """处理屏障:把**本回执登记的**事件标为可处理再放唤醒标记。登记后到 submit 之前,任何唤醒都不处理它们;
        被更新的登记取代时,新事件是否可处理以新事件自己的 submit 为准(本回执照旧链到新事件)。"""
        self._manager._mark_ready(self._events)
        self._manager._queue.put("funds")

    def wait(self, timeout: float) -> str:
        """该账户全部首页条目都发布 → `"published"`;任一跳过 → `"skipped:<原因>"`(第一个);超时 → `"timeout"`。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        results = []
        for outcome in self._outcomes:
            if not outcome.wait(max(0.0, deadline - time.monotonic())):
                return "timeout"
            results.append(outcome.result)
        return next((result for result in results if result != FUNDS_PUBLISHED), FUNDS_PUBLISHED)


@dataclass
class FundsEvent:
    """登记时定格的资金事件:写后资金行(深拷贝,状态机只读)、受影响代码、写后 token / 资金版本、登记时的基底。
    只有被取代时 `outcomes` / `registered_at` 会并入更早事件的(叶子锁内)。"""
    key: tuple
    base: Base
    rows: list
    codes: tuple
    after_token: tuple
    after_revision: object
    registered_at: float
    outcomes: list = field(default_factory=list)
    # Review first_full P2:写路由 submit 之后才可处理;`registered_clock`(状态机时钟)供未提交事件的回执超时计时。
    registered_clock: float = 0.0
    ready: bool = False


class _BaseQuotes:
    """基底自带行情(完整周期那一份 `prices`,行情时刻 = 基底的)按 `compute` 用到的 `QuoteSnapshot` 最小接口包装。

    资金事件在热流快照不可用 / 不覆盖本账户 / 旧于基底时用它(D2):事实优先,可见行情允许相对已显示值回退,
    `valuation.snapshot` 如实标基底那一份。原样交出基底的整份行情(两级拷贝,不按 needed_qt 投影)—— 与完整周期
    消费的是同一份;派生基底不新增基金(`codes_added` 已拦),覆盖判定恒真。"""

    def __init__(self, base):
        self._prices = base.inputs.get("prices") or {}
        self._meta = base.quote_meta
        self.seq = int(base.quotes_seq)

    def covers(self, qt_codes, fund_codes) -> bool:
        return True

    def view(self, qt_codes):
        return {k: dict(v) if isinstance(v, dict) else v for k, v in self._prices.items()}

    def meta(self, degraded=None):
        return dict(self._meta) if isinstance(self._meta, dict) else None


class DashboardStateManager:
    """进程级单例(单 worker 假设,与 CACHE_LOCK / READ_CACHE 同款)。"""

    def __init__(self, *, engine=None, clock=time.monotonic):
        self._engine = engine
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[tuple, AccountState] = {}
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._latest_snapshot = None
        # 阶段 B:待处理资金事件,每个首页 key 至多一条(新事件取代旧事件、旧回执链到新事件);叶子锁 self._lock 保护。
        # 独立于行情通道:队列里的 "funds" 只是唤醒标记,合并循环丢弃它不会丢事件。
        self._pending_funds: dict[tuple, FundsEvent] = {}
        self._counters: dict[str, int] = {}
        self._last_summary = 0.0
        self.last_overlay_ms = 0.0
        self.last_funds_event_ms = 0.0

    # ── 生命周期 ──────────────────────────────────────────────────────────
    def start(self) -> bool:
        if not enabled():
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="dashboard-state", daemon=True)
            self._thread.start()
        quote_stream.subscribe(self.on_quote_published)
        logger.info("首页状态机已启动(FC_DASHBOARD_STATE=1,复合预算 %.1fs)", OVERLAY_COMPOSITE_BUDGET_SECONDS)
        return True

    def stop(self, timeout: float = 5.0) -> None:
        quote_stream.unsubscribe(self.on_quote_published)
        self._stop.set()
        self._queue.put(None)
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        with self._lock:
            self._thread = None
            self._states.clear()
            self._latest_snapshot = None
            pending, self._pending_funds = list(self._pending_funds.values()), {}
        for event in pending:                  # 停服:等回执的写路由立即得到答复,条目保持等待态(202 → 重建)
            for outcome in event.outcomes:
                outcome.resolve("skipped:stopped")

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def engine(self) -> LiveMonitorEngine:
        if self._engine is not None:
            return self._engine
        from web.services import monitor_service
        return monitor_service.monitor_engine

    def _count(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + n

    def stats(self) -> dict:
        with self._lock:
            return {
                "running": self.is_running(), "accounts": len(self._states),
                "bases": sum(1 for s in self._states.values() if s.base is not None),
                "last_overlay_ms": round(self.last_overlay_ms, 1),
                # 阶段 B:登记 → 发布墙钟(含排队,只记发布成功的那次);各 skip 原因按 funds_skipped_<原因> 计数。
                "last_funds_event_ms": round(self.last_funds_event_ms, 1),
                "funds_pending": len(self._pending_funds),
                "funds_events": 0, "funds_published": 0, "funds_superseded": 0, "funds_errors": 0,
                **dict(self._counters),
            }

    def _state(self, key) -> AccountState:
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = self._states[key] = AccountState(key)
            return state

    def key_lock(self, key):
        """该账户的发布锁(可重入),给 `page_refresh.publish_dashboard` 等非状态机路径换条目时用。"""
        return self._state(key).lock

    def drop_base(self, key) -> None:
        """条目被非状态机路径(预建)换掉:放弃基底,覆盖停到下一次完整周期。"""
        state = self._state(key)
        with state.lock:
            if state.base is not None:
                self._count("bases_dropped")
            state.base = None
            state.displayed = None
            state.pending_invalidations.clear()

    # ── 事件入口 ──────────────────────────────────────────────────────────
    def on_quote_published(self, snapshot) -> None:
        """热流回调:只登记最新快照并唤醒 worker(O(1),不计算)。连续多拍合并成一次处理。"""
        with self._lock:
            self._latest_snapshot = snapshot
        self._count("quote_events")
        self._queue.put("quote")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=1.0)
            except queue.Empty:
                self._drain_funds_guarded()       # 空闲时也扫一次:未提交事件过了回执超时在这里答复(不处理)
                self._maybe_log_summary()
                continue
            if item is None or self._stop.is_set():
                break
            # 合并排队中的唤醒(行情只按最新快照算一次)。资金事件存在 _pending_funds,"funds" 标记被合并不丢事件。
            try:
                while True:
                    extra = self._queue.get_nowait()
                    if extra is None:
                        return
            except queue.Empty:
                pass
            # 阶段 B:资金事件先于行情覆盖(写路由在等回执);逐账户覆盖之间也先清一次,不让回执排在整轮覆盖后面。
            self._drain_funds_guarded()
            with self._lock:
                snapshot = self._latest_snapshot
                states = list(self._states.values())
            if snapshot is None:
                self._maybe_log_summary()
                continue
            for state in states:
                if self._stop.is_set():
                    break
                self._drain_funds_guarded()
                try:
                    self.overlay(state, snapshot)
                except Exception:  # noqa: BLE001 — 单账户一拍异常不得杀掉状态机
                    self._count("errors")
                    logger.exception("首页状态机覆盖异常(账户 %s),本拍跳过", state.key[1][0] if state.key else "?")
            self._maybe_log_summary()

    def _drain_funds_guarded(self) -> None:
        try:
            self.drain_funds_events()
        except Exception:  # noqa: BLE001 — 资金事件处理异常不得杀掉状态机(单事件异常已在 process_funds_event 内计数)
            self._count("funds_errors")
            logger.exception("首页状态机资金事件队列异常,本轮跳过")

    def _maybe_log_summary(self) -> None:
        now = self._clock()
        if now - self._last_summary >= SUMMARY_LOG_INTERVAL_SECONDS:
            self._last_summary = now
            logger.info("dashboard.state %s", self.stats())

    # ── 证据 ──────────────────────────────────────────────────────────────
    @staticmethod
    def _record_evidence(evidence, payload) -> dict:
        """只为**最终候选**记展示证据(经共享证据闸),把状态回填进该候选的 payload;返回状态。"""
        valuation = payload.get("valuation") if isinstance(payload, dict) else None
        rows = evidence.get("capture_rows") if isinstance(evidence, dict) else None
        if not rows:
            status = {"persisted": True, "reason": None}
        else:
            status = api_service.record_valuation_evidence(
                rows, evidence.get("incomparable_dates") or {},
                scope=evidence.get("scope") or "", identities=evidence.get("identities"),
            )
        if isinstance(valuation, dict) and status.get("reason") != _EVIDENCE_REJECTED:
            valuation["display_evidence_status"] = status
        return status

    # ── 基底 ──────────────────────────────────────────────────────────────
    def _make_base(self, key, state, seed, value, monitor_data) -> Base:
        inputs = monitor_data["_cycle_inputs"]
        gen = state.gen + 1
        facts_version = _facts_version(seed, gen)
        seq, fx, gold = page_refresh.market_version(monitor_data.get("quote_snapshot"), inputs)
        market_times = monitor_data.get("market_times")
        vector = VersionVector(
            base_gen=gen, quotes_seq=seq, fx_as_of=fx, gold_as_of=gold, clock_bucket=clock_bucket(market_times),
            facts_version=facts_version,
        )
        codes = tuple(sorted(funds_schema.view_codes(inputs["fund_list"])))
        timing_snapshot = monitor_data.get("_disclosure_profiles")
        if disclosure_timing.mode() == "auto" and timing_snapshot is None:
            timing_snapshot = disclosure_timing.capture_profiles(codes, timeutil.now_bjt().date())
        return Base(
            key=key, store=seed["store"], gen=gen, value=value, inputs=inputs, cache_view=seed.get("cache"),
            funds=seed.get("funds"), funds_revision=seed.get("funds_revision"),
            nav_log_view=nav_confirm_log.load_log_view(codes), quotes_seq=seq, vector=vector,
            created_at=self._clock(),
            quote_meta=dict(value.quote_meta) if isinstance(value.quote_meta, dict) else None,
            disclosure_profiles=copy.deepcopy(timing_snapshot),
        )

    def _compose(self, base: Base):
        """行情更新时尝试重算。记账台不可读时通知发布方核对底稿,其余跳过原因沿用完整周期结果。"""
        snapshot = quote_stream.STREAM.current()
        if snapshot is None or int(snapshot.seq) <= base.quotes_seq or not quote_stream.session_active():
            return None
        started = time.perf_counter()
        candidate = None
        try:
            candidate = self.compute(base, snapshot)
            reason = accept_reason(None, candidate.vector, current_gen=base.gen,
                                   facts_version=base.vector.facts_version, bucket=base.vector.clock_bucket)
            if reason is not None:
                self._count(f"composite_rejected_{reason}")
                candidate = None
        except OverlaySkipped as exc:
            self._count(f"composite_skipped_{exc}")
            if isinstance(exc, LabLedgerUnreadable):
                raise
        except Exception:  # noqa: BLE001 — 复合失败 → 基底单独可见
            self._count("composite_errors")
            logger.exception("首页状态机复合发布异常,基底单独可见")
        if time.perf_counter() - started > OVERLAY_COMPOSITE_BUDGET_SECONDS:
            self._count("composite_over_budget")
        return candidate

    def publish_base(self, key, value: page_refresh.BuiltPage, precheck, commit) -> str:
        """完整周期结果的统一发布入口(由 `page_refresh._build` 在身份守门之后调用)。

        锁外:① 建基底(seed 无 `_cycle_inputs` 时不建,只按今天的路径记证据 / 发布)、② 算复合候选(≤ 预算)。
        账户发布锁内(所有换条目路径都在同一把锁下,见 `page_refresh._state_publish_lock`):③ `precheck()`
        —— 本次构建是否仍可发布(条目未被硬失效 / 软写入 / 预建 / 淘汰换掉,代次未变),否 → `"discarded"`,
        **不记任何证据**;④ **只记最终候选**(复合值或基底)的展示证据 —— 复合值被闸拒绝退回基底再记一次,
        回到底稿时，先核实完整周期或行情重算中读不到记账台的基金，缓存或展示记录已被更新就拒绝。
        底稿复核未过或其展示证据被拒 → `"rejected"`，不调 `commit`；⑤ `commit(可见值)` 成功才换基底。
        """
        state = self._state(key)
        seed = value.seed if isinstance(getattr(value, "seed", None), dict) else {}
        monitor_data = seed.get("monitor_data")
        base = composite = None
        fallback = evidence_gate.FallbackCheck.from_monitor(monitor_data)
        try:
            if isinstance(monitor_data, dict) and isinstance(monitor_data.get("_cycle_inputs"), dict):
                base = self._make_base(key, state, seed, value, monitor_data)
                composite = self._compose(base)
        except LabLedgerUnreadable as exc:
            fallback = evidence_gate.FallbackCheck.from_monitor(monitor_data, exc.codes)
        except disclosure_timing.ProfileSnapshotChanged:
            self._count("base_skipped_disclosure_changed")
            logger.warning("首页分类快照读取期间换版，当前完整页面照常发布，下一周期重建基底")
            base = composite = None
        except Exception:  # noqa: BLE001 — 状态机旁路绝不拖垮首页发布
            logger.exception("首页状态机基底准备异常,基底单独可见")
            self._count("publish_base_errors")
            base = composite = None
        pages = page_refresh.PAGES
        with state.lock, ExitStack() as guards:
            # Review R3 P1:记证据 → 换值期间钉住条目,别的 key(含非首页请求)发起的容量淘汰跳过它。
            pages.pin(key)
            try:
                if not precheck():
                    self._count("base_discarded_precheck")
                    return "discarded"
                try:
                    if composite is not None:
                        status = self._record_evidence(composite.evidence, composite.payload)
                        if status.get("reason") == _EVIDENCE_REJECTED:
                            self._count("composite_rejected_evidence")
                            composite = None
                    if composite is None:
                        if fallback is not None and not guards.enter_context(
                                evidence_gate.guard_base_fallback(fallback, seed.get("evidence"))):
                            self._count("base_rejected_stale_fallback")
                            return "rejected"
                        status = self._record_evidence(seed.get("evidence"), value.payload)
                        if status.get("reason") == _EVIDENCE_REJECTED:
                            self._count("base_rejected_evidence")
                            return "rejected"
                except Exception:  # noqa: BLE001 — 同上:证据记录异常不拖垮发布
                    logger.exception("首页状态机发布时记录展示证据异常")
                    self._count("publish_base_errors")
                    if fallback is not None:
                        return "rejected"
                    composite = None
                if composite is not None:
                    display = page_refresh.BuiltPage(composite.payload, composite.quote_meta,
                                                     strong_token=value.strong_token, facts=None,
                                                     evidence_source=composite.evidence_source)
                    display.vector = composite.vector
                    display.market_version = composite.vector.market_version
                    self._count("composite_published")
                else:
                    display = value
                    if base is not None:
                        display.market_version = base.vector.market_version
                if not commit(display):
                    # 预检与提交之间只有停服(代次 / 池)能变:证据已记但值未换,只计数可见。
                    self._count("publish_commit_failed")
                    return "discarded"
                if base is not None:
                    state.gen = base.gen
                    state.base = base
                    state.displayed = composite.vector if composite is not None else base.vector
                    # 完整周期基底读的是盘上 user_cache(写路由已按同义清过快照),此前登记的待清代码到此为止。
                    state.pending_invalidations.clear()
                    self._count("bases_replaced")
                return "published"
            finally:
                pages.unpin(key)

    # ── 覆盖 ──────────────────────────────────────────────────────────────
    def compute(self, base: Base, snapshot, now=None) -> Candidate:
        """纯计算:基底副本 + 新快照(+ 只读 FX / 黄金缓存)→ 整份首页候选。零网络、零写盘。

        估值行、持仓行、汇总消费**同一份**缓存副本(`cache_copy`,含用户私有字段与本拍留样)与基底账本视图,
        不再从盘上叠加 user_cache(Review R1 P1)。
        """
        inputs = base.inputs
        fund_list = inputs["fund_list"]
        codes = sorted(funds_schema.view_codes(fund_list))      # 读取视图取码,不逐行硬读(T11 门禁)
        if disclosure_timing.mode() == "auto":
            captured = base.disclosure_profiles
            if captured is None or captured["identity"] != disclosure_timing.file_identities(codes):
                raise OverlaySkipped("disclosure_changed")
        # v1.16.0:候选在基底副本上整页重算,「A股 / 海外」分组也跟着重算。它必须与基底用同一份官方市场证据 ——
        # 页面条目的盘上身份记的是基底那份证据的来源。此刻的证据来源与基底不同(资料更新了、没了,或读不出来
        # 而只能按名称分)→ 本拍不出候选,等完整周期重建;算的过程中证据换过版同理(见本函数末尾)。
        base_source = getattr(base.value, "evidence_source", None)
        market_evidence = market_facts.snapshot()
        if base_source is not None and page_refresh._evidence_source(market_evidence) != base_source:
            raise OverlaySkipped("market_evidence_changed")
        needed_qt = list((inputs.get("cycle_state") or {}).get("needed_qt") or [])
        if not snapshot.covers(needed_qt, codes):
            raise OverlaySkipped("snapshot_partial")
        now = now or timeutil.now_bjt()
        prices = snapshot.view(needed_qt)
        fx_rates, fx_as_of = peek_fx_rates() if inputs.get("fx_needed") else ({}, 0.0)
        gold, gold_as_of = peek_gold_prices()
        price_dates = [p.get("date", "") for p in prices.values() if isinstance(p, dict) and p.get("date")]
        max_price_date = max(price_dates) if price_dates else ""
        cache_copy = copy.deepcopy(inputs["cache"])
        engine = self.engine()
        with timeutil.clock_override(now):
            with engine.cycle_scope(inputs.get("cycle_state")):
                rows = engine.estimate_rows(EstimateInputs(
                    fund_list=fund_list, cache=cache_copy, prices=prices,
                    bond_avg=inputs.get("bond_avg") or {}, max_price_date=max_price_date,
                    is_overseas_keys=inputs.get("is_overseas_keys") or set(), fx_rates=fx_rates, now_bjt=now,
                ))
                failures = list(engine._cycle_estimate_failures)
                if engine._cycle_champion_unreadable:
                    # 副本中的冻结预测可能落后于盘上记录；把本拍的名单带出估值上下文，供底稿发布时复核。
                    raise LabLedgerUnreadable(engine._cycle_champion_unreadable)
            summary = engine.summarize_rows(rows, failures)
            market_times = LiveMonitorEngine.market_times_from(prices, gold, now=now)
            quote_meta = snapshot.meta()
            monitor_like = {
                "results": rows, "market_times": market_times, "settled_msgs": inputs.get("settled_msgs"),
                "summary": summary, "server_elapsed_ms": None, "fund_list": fund_list, "cached": True,
                "quote_snapshot": quote_meta, "_cache_view": base.cache_view,
                "_disclosure_profiles": base.disclosure_profiles,
            }
            funds, capture_rows, incomparable = api_service.project_valuation(monitor_like, cache_copy, base.funds)
            valuation = {
                "funds": funds, "market_times": market_times, "cached": True, "server_elapsed_ms": None,
                "snapshot": quote_stream.describe(quote_meta),
                "display_evidence_status": {"persisted": None, "reason": "deferred"},
            }
            try:
                positions = fund_ops.project_positions(
                    monitor_like, base.store, cache=cache_copy, nav_log_view=base.nav_log_view,
                )
            except cache_only.CacheOnlyMiss as exc:
                raise OverlaySkipped("aux_missing") from exc
            portfolio = api_service.portfolio_from_positions(positions)
            watchlist = api_service.get_watchlist_payload(
                base.store, _snapshot=api_service._ReadSnapshot(monitor_like, base.funds, cache_copy),
            )
            payload = api_service.assemble_dashboard(valuation, portfolio, watchlist, funds_revision=base.funds_revision)
        vector = VersionVector(
            base_gen=base.gen, quotes_seq=int(snapshot.seq), fx_as_of=float(fx_as_of), gold_as_of=float(gold_as_of),
            clock_bucket=clock_bucket(market_times), facts_version=base.vector.facts_version,
        )
        if disclosure_timing.mode() == "auto":
            captured = base.disclosure_profiles
            if (captured is None
                    or captured["identity"] != disclosure_timing.file_identities(funds_schema.view_codes(fund_list))):
                raise OverlaySkipped("disclosure_changed")
        if market_facts.generation() != market_evidence.generation:
            raise OverlaySkipped("market_evidence_changed")
        evidence = {
            "capture_rows": capture_rows, "incomparable_dates": incomparable,
            "identities": evidence_gate.identities_for(base.cache_view, codes),
            "scope": getattr(base.store, "username", "") or "",
        }
        return Candidate(payload=payload, vector=vector, evidence=evidence, quote_meta=quote_meta,
                         evidence_source=base_source)

    def _entry_still_on_base(self, state: AccountState, base: Base) -> bool:
        """锁内复核:基底未被换、条目仍以它为基底;否则基底作废(不算、不记)。"""
        if state.base is not base:
            self._count("skipped_base_replaced")
            return False
        status = page_refresh.PAGES.base_state(base.key, base.value)
        if status == page_refresh.BASE_AWAITING_FUNDS:
            # 阶段 B:资金写入已登记、资金事件尚未发布 —— 旧基底上的行情覆盖是写前资金,不算不记;基底留给资金事件。
            self._count("skipped_funds_pending")
            return False
        if status != page_refresh.BASE_ON:
            # 条目已被别的路径换掉(硬失效 / 软写入 / 预建 / 恢复 / 淘汰):基底作废。
            self._count("skipped_entry_replaced")
            state.base = None
            state.displayed = None
            return False
        return True

    def overlay(self, state: AccountState, snapshot) -> bool:
        """一拍覆盖:锁内取基底并预检 → **锁外**计算 → 锁内复核(基底 / 条目未换)→ 发布校验 → 证据闸 → 换可见值。

        所有换条目路径(`read()` 硬失效、软写入、预建、恢复、`_build` 发布)都在同一把账户发布锁下(Review R2 P1),
        容量淘汰(可由别的 key 发起)则靠锁内 `pin` 跳过本条目(Review R3 P1),所以锁内「复核 → 记证据 → 换值」之间不会有任何
        替换或淘汰插进来;`publish_overlay` 到这里只会因停服失败(计数)。计算放在锁外,页面读取 / 写路由等锁的时间只剩
        证据 IO 与换值。返回是否发布。
        """
        with state.lock:
            base = state.base
            if base is None:
                return False
            if self._clock() - base.created_at > BASE_MAX_AGE_SECONDS:
                self._count("skipped_base_stale")
                return False
            if not self._entry_still_on_base(state, base):
                return False
            displayed = state.displayed
            if displayed is not None and int(snapshot.seq) <= displayed.quotes_seq:
                fx_now, gold_now = peek_fx_rates()[1], peek_gold_prices()[1]
                if fx_now <= displayed.fx_as_of and gold_now <= displayed.gold_as_of:
                    self._count("skipped_no_change")
                    return False
        started = time.perf_counter()
        try:
            candidate = self.compute(base, snapshot)
        except OverlaySkipped as exc:
            self._count(f"skipped_{exc}")
            return False
        self.last_overlay_ms = (time.perf_counter() - started) * 1000
        pages = page_refresh.PAGES
        with state.lock:
            pages.pin(base.key)                       # Review R3 P1:记证据 → 换值期间不被任何 key 的容量淘汰碰到
            try:
                if not self._entry_still_on_base(state, base):
                    return False
                reason = accept_reason(state.displayed, candidate.vector, current_gen=state.gen,
                                       facts_version=base.vector.facts_version, bucket=base.vector.clock_bucket)
                if reason is not None:
                    self._count(f"publish_rejected_{reason}")
                    return False
                if self._record_evidence(candidate.evidence, candidate.payload).get("reason") == _EVIDENCE_REJECTED:
                    self._count("evidence_rejected")
                    return False
                value = page_refresh.BuiltPage(candidate.payload, candidate.quote_meta,
                                               strong_token=base.value.strong_token, facts=None,
                                               evidence_source=candidate.evidence_source)
                value.market_version = candidate.vector.market_version
                if not pages.publish_overlay(base.key, base.value, value):
                    self._count("publish_commit_failed")
                    return False
                state.displayed = candidate.vector
                self._count("overlays_published")
                return True
            finally:
                pages.unpin(base.key)

    # ── 资金事件(阶段 B)──────────────────────────────────────────────────
    def register_funds_write(self, store, rows, codes, after_token, after_revision, *, before_token=None):
        """写路由在**资金锁内**、`_save` 与两个读缓存失效之后调用:只登记,不计算、不等待。

        对该账户每个首页 key:状态机有未过期基底、且条目仍以它为基底(`PageRefresh.mark_funds_write` 成立 —— 换成
        「等资金事件」的新条目)才登记一条 `FundsEvent`(写后资金行在此深拷贝,状态机线程只用副本);没有基底(builder
        账户 / 基底已丢 / 过期)或条目已不在基底上的 key 不换条目、不登记(今天的路径:下一次读取因 token 变化换条目 → 202)。
        同 key 已有待处理事件时新事件取代它,旧回执链到新事件。`before_token`(可选):写前同一把锁内取的 source token,
        给了就要求条目 token 恰为它(中间夹了未登记写入就不登记)。

        返回 `FundsTicket`;开关关闭 / 状态机未运行 / 一个 key 都没登记 / 任何异常 → None(写路由零改动走今天的路径)。
        锁序:资金锁 → 账户发布锁 → `PageRefresh._lock`(与软写入保留同序);叶子锁 `self._lock` 只在最内层短暂持有。
        """
        if not enabled() or not self.is_running():
            return None
        try:
            return self._register_funds_write(store, rows, codes, after_token, after_revision, before_token)
        except Exception:  # noqa: BLE001 — 登记只是体验优化:任何异常都回落今天的路径,绝不让资金写入失败
            self._count("funds_errors")
            logger.exception("首页状态机资金事件登记异常,回落完整周期")
            return None

    def _register_funds_write(self, store, rows, codes, after_token, after_revision, before_token):
        if not isinstance(rows, list):
            return None
        owner = (getattr(store, "username", None), str(getattr(store, "root", "legacy")))
        with self._lock:
            keys = [key for key in self._states
                    if isinstance(key, tuple) and len(key) > 1 and key[0] == "dashboard" and key[1] == owner]
        if not keys:
            return None
        frozen_rows = copy.deepcopy(list(rows))
        if isinstance(codes, str):                 # 单个代码也按一只处理,不逐字符迭代
            codes = (codes,)
        affected = tuple(code for code in (codes or ()) if isinstance(code, str) and code)
        registered_at = time.perf_counter()
        registered_clock = self._clock()
        pages = page_refresh.PAGES
        outcomes = []
        events = []
        for key in keys:
            state = self._state(key)
            with state.lock:
                # 先并入待清代码(不论本次是否登记成功):被取代 / 被跳过的事件之后,下一个资金事件仍会清它们。
                state.pending_invalidations.update(affected)
                base = state.base
                if base is None:
                    self._count("funds_skipped_no_base")
                    continue
                if self._clock() - base.created_at > BASE_MAX_AGE_SECONDS:
                    self._count("funds_skipped_base_stale")
                    continue
                if not pages.mark_funds_write(key, after_token, base.value, before_token=before_token):
                    # 条目已不在基底上 / 跨北京日 / 写前 token 不符 / 停服:不换条目,今天的路径
                    self._count("funds_skipped_not_marked")
                    continue
                outcome = _FundsOutcome()
                event = FundsEvent(
                    key=key, base=base, rows=frozen_rows, codes=affected, after_token=after_token,
                    after_revision=after_revision, registered_at=registered_at, outcomes=[outcome],
                    registered_clock=registered_clock,
                )
                self._enqueue_funds(event)
                outcomes.append(outcome)
                events.append(event)
        return FundsTicket(self, outcomes, events) if outcomes else None

    def _enqueue_funds(self, event: FundsEvent) -> None:
        with self._lock:
            older = self._pending_funds.get(event.key)
            if older is not None:
                event.outcomes = older.outcomes + event.outcomes
                if older.base is event.base:
                    # 双保险:同一基底上的取代,待清代码随回执一起并入。跨基底(旧事件登记在已被完整周期换掉的基底上)
                    # 只链回执、不带代码 —— 它的写入已反映在新周期基底里,再清会误清新周期按写后份额生成的快照
                    # (Review 第 2 轮 P1)。
                    event.codes = _merge_codes(older.codes, event.codes)
                event.registered_at = min(older.registered_at, event.registered_at)
            self._pending_funds[event.key] = event
        self._count("funds_events")
        if older is not None:
            self._count("funds_superseded")

    def _mark_ready(self, events) -> None:
        with self._lock:
            for event in events:
                event.ready = True

    def _take_ready_funds(self):
        """叶子锁内取一条已 submit 的事件;没有 → None。"""
        with self._lock:
            for key, event in self._pending_funds.items():
                if event.ready:
                    return self._pending_funds.pop(key)
        return None

    def _expire_unsubmitted_funds(self) -> int:
        """登记超过 `FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS` 仍未 submit 的事件:弹出、不计算不发布,回执
        `skipped:unsubmitted`(条目保持等待态 → 202 → 完整周期重建)。其待清代码仍留在账户集合里。返回答复条数。"""
        now = self._clock()
        with self._lock:
            expired = [key for key, event in self._pending_funds.items()
                       if not event.ready and now - event.registered_clock >= FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS]
            events = [self._pending_funds.pop(key) for key in expired]
        for event in events:
            for item in event.outcomes:
                item.resolve("skipped:unsubmitted")
            self._count("funds_skipped_unsubmitted")
            elapsed_ms = (time.perf_counter() - event.registered_at) * 1000
            # 隐私口径同 process_funds_event:不记账户名 / 金额。
            logger.info("dashboard.funds_event codes=%d outcome=skipped:unsubmitted ms=%.1f", len(event.codes), elapsed_ms)
        return len(events)

    def drain_funds_events(self) -> int:
        """处理全部**已 submit** 的资金事件;未 submit 的留在表里,超过回执超时的只答复不处理。
        工作线程每次唤醒(及空闲时)先调,测试可直接调(不经线程)。返回处理条数(不含超时答复)。"""
        self._expire_unsubmitted_funds()
        processed = 0
        while True:
            event = self._take_ready_funds()
            if event is None:
                return processed
            self.process_funds_event(event)
            processed += 1

    def process_funds_event(self, event: FundsEvent) -> str:
        """处理一条资金事件并回答它链上的全部回执;返回 `"published"` / `"skipped:<原因>"` / `"superseded"`。

        任何跳过 / 失败都**不发布**:条目保持 `mark_funds_write` 留下的等待态 → 读取 202 → 完整周期重建(今天的硬失效
        路径,不做成本法回退)。异常计 `funds_errors`、回执 `skipped:error`,不外抛(不拖垮工作线程)。条目已被同 key 的
        更新登记换掉、且那条更新事件尚待处理时,本事件的回执链到它(`superseded`),由它的结果回答。
        """
        try:
            outcome = self._apply_funds_event(event)
        except Exception:  # noqa: BLE001 — 单个资金事件异常不得杀掉状态机;条目保持等待态 → 202 → 完整周期
            self._count("funds_errors")
            logger.exception("首页状态机资金事件处理异常,回落完整周期")
            outcome = "skipped:error"
        if outcome == "skipped:entry_replaced" and self._chain_to_newer(event):
            outcome = "superseded"
        else:
            for item in event.outcomes:
                item.resolve(outcome)
        elapsed_ms = (time.perf_counter() - event.registered_at) * 1000
        if outcome == FUNDS_PUBLISHED:
            self._count("funds_published")
            self.last_funds_event_ms = elapsed_ms
        elif outcome == "superseded":
            self._count("funds_superseded")
        elif outcome != "skipped:error":
            self._count("funds_" + outcome.replace(":", "_", 1))
        # 隐私口径:不记账户名 / 金额,只记基金数、结果与耗时。
        logger.info("dashboard.funds_event codes=%d outcome=%s ms=%.1f", len(event.codes), outcome, elapsed_ms)
        return outcome

    def _chain_to_newer(self, event: FundsEvent) -> bool:
        with self._lock:
            newer = self._pending_funds.get(event.key)
            if newer is None or newer is event:
                return False
            newer.outcomes = event.outcomes + newer.outcomes
            if newer.base is event.base:                 # 同 _enqueue_funds:跨基底只链回执、不带代码
                newer.codes = _merge_codes(event.codes, newer.codes)
            newer.registered_at = min(newer.registered_at, event.registered_at)
            return True

    def _funds_precheck(self, state: AccountState, base: Base, event: FundsEvent):
        """账户发布锁内:基底未被换、未过期、条目 token 仍是本次写后 token 且仍以基底为底;否则返回跳过原因。"""
        if state.base is not base:
            return "skipped:stale_base"
        if self._clock() - base.created_at > BASE_MAX_AGE_SECONDS:
            return "skipped:base_stale"
        status = page_refresh.PAGES.base_state(base.key, base.value, token=event.after_token)
        if status == page_refresh.BASE_REPLACED:
            # 条目已被别的路径换掉(硬失效 / 软写入 / 预建 / 恢复 / 淘汰):基底作废,同覆盖。
            state.base = None
            state.displayed = None
            return "skipped:entry_replaced"
        if status == page_refresh.BASE_SUPERSEDED:
            return "skipped:entry_replaced"            # 同 key 又登记了更新的资金写入(基底保留给它)
        return None

    def _apply_funds_event(self, event: FundsEvent) -> str:
        """锁内预检 → **锁外**建派生基底并算整页 → 锁内复核 → 发布校验 → 证据闸 → 换可见值与基底。
        全程不取资金锁 / `CACHE_LOCK`(不变量 #7);写入只有展示证据(经证据闸)。"""
        key, base = event.key, event.base
        state = self._state(key)
        pages = page_refresh.PAGES
        with state.lock:
            reason = self._funds_precheck(state, base, event)
            if reason is not None:
                return reason
            invalidations = tuple(sorted(state.pending_invalidations))
        try:
            derived = self._derive_base(base, event, invalidations)
            candidate = self.compute(derived, self._funds_quotes(derived))
        except OverlaySkipped as exc:
            return f"skipped:{exc}"
        with state.lock:
            pages.pin(key)                        # 同覆盖:记证据 → 换值期间不被任何 key 的容量淘汰碰到
            try:
                reason = self._funds_precheck(state, base, event)
                if reason is not None:
                    return reason
                # 派生基底代次更高 → 事实优先直接接受;时钟桶以候选自身为准(跨开 / 收盘边界也接受,D3)。
                reason = accept_reason(state.displayed, candidate.vector, current_gen=derived.gen,
                                       facts_version=derived.vector.facts_version, bucket=candidate.vector.clock_bucket)
                if reason is not None:
                    return f"skipped:{reason}"
                if self._record_evidence(candidate.evidence, candidate.payload).get("reason") == _EVIDENCE_REJECTED:
                    return "skipped:evidence_rejected"
                value = page_refresh.BuiltPage(candidate.payload, candidate.quote_meta,
                                               strong_token=base.value.strong_token, facts=None,
                                               evidence_source=candidate.evidence_source)
                value.market_version = candidate.vector.market_version
                if not pages.publish_funds_event(key, event.after_token, base.value, value):
                    return "skipped:publish_failed"     # 预检与提交之间只有停服能变
                derived.value = value
                state.gen = derived.gen
                state.base = derived
                state.displayed = candidate.vector
                return FUNDS_PUBLISHED
            finally:
                pages.unpin(key)

    def _derive_base(self, base: Base, event: FundsEvent, extra_codes=()) -> Base:
        """派生基底(D3):gen+1;估值输入浅拷贝,只换资金视图(写后资金行 → monitor / dashboard 两个读取视图,与周期同口径)
        与缓存副本(深拷贝后对受影响代码按 `matching_cache_keys` 清 `intraday_pnl_snapshot`,与写路由
        `invalidate_intraday_pnl_snapshot` 同义 —— 周期只在 `is_today_real` 时覆盖该快照,官净公布后不会自愈);清的代码 =
        本事件 codes ∪ `extra_codes`(账户自上一份完整周期基底以来登记过的全部待清代码,见 `AccountState.pending_invalidations`)。
        `facts_version` = (gen+1, 写后资金版本, 原分片身份);入账账本视图、行情、`created_at`(不续命)沿用基底。
        写后资金出现基底没有的基金 → 本次不做(`codes_added`:行情 / 缓存 / 证据身份都不覆盖它)。"""
        table = funds_schema.validate_rows(event.rows)
        scope = getattr(base.store, "username", None)
        fund_list = funds_schema.read_views(table, consumer="monitor", scope=scope)
        funds = funds_schema.read_views(table, consumer="dashboard", scope=scope)
        if not funds_schema.view_codes(fund_list) <= funds_schema.view_codes(base.inputs["fund_list"]):
            raise OverlaySkipped("codes_added")
        cache = copy.deepcopy(base.inputs["cache"])
        for code in _merge_codes(event.codes, extra_codes):
            for cache_key in funds_schema.matching_cache_keys(cache, code):
                slot = cache.get(cache_key)
                if isinstance(slot, dict):
                    slot.pop("intraday_pnl_snapshot", None)
        inputs = dict(base.inputs)
        inputs["fund_list"] = fund_list
        inputs["cache"] = cache
        gen = base.gen + 1
        facts_version = (gen, event.after_revision, base.vector.facts_version[2])
        timing_snapshot = base.disclosure_profiles
        if timing_snapshot is not None:
            remaining = funds_schema.view_codes(fund_list)
            timing_snapshot = {
                "identity": tuple((code, identity) for code, identity in timing_snapshot["identity"] if code in remaining),
                "profiles": {code: profile for code, profile in timing_snapshot["profiles"].items() if code in remaining},
            }
        return Base(
            key=base.key, store=base.store, gen=gen, value=base.value, inputs=inputs, cache_view=base.cache_view,
            funds=funds, funds_revision=event.after_revision, nav_log_view=base.nav_log_view,
            quotes_seq=base.quotes_seq, vector=replace(base.vector, base_gen=gen, facts_version=facts_version),
            created_at=base.created_at, quote_meta=base.quote_meta,
            disclosure_profiles=timing_snapshot,
        )

    def _funds_quotes(self, base: Base):
        """D2:热流当前快照覆盖本账户且不旧于基底行情 → 用它;否则用基底自带行情(`_BaseQuotes`)。"""
        codes = sorted(funds_schema.view_codes(base.inputs["fund_list"]))
        needed_qt = list((base.inputs.get("cycle_state") or {}).get("needed_qt") or [])
        snapshot = quote_stream.STREAM.current()
        if snapshot is not None and int(snapshot.seq) >= base.quotes_seq and snapshot.covers(needed_qt, codes):
            self._count("funds_quotes_stream")
            return snapshot
        self._count("funds_quotes_base")
        return _BaseQuotes(base)


MANAGER = DashboardStateManager()


def start() -> bool:
    return MANAGER.start()


def stop() -> None:
    MANAGER.stop()
