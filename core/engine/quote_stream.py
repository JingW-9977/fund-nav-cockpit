"""盘中行情热流:固定 5s 节拍的**原始行情快照**发布器(v1.9.45)。

## 它解决什么

在此之前,行情抓取是**请求驱动**的:`/api/dashboard` 未命中 5s 结果缓存时,由那条
HTTP 请求在 `CACHE_LOCK` 内同步去抓 prices / FX / 黄金(当时还有盘中估值 GSZ,v1.16.0 已删),首屏尾延迟里最大的一块
(实测 `monitor_fetch_data` ~1.93s + `monitor_fx` ~0.82s)就是这段网络等待。同时,
没人访问时上游一次都不抓 —— 盘中节拍完全取决于有没有人开着页面。

本模块把**原始行情抓取**从请求路径里整体挪到后台:

- 固定 5.000s 节拍(`time.monotonic()` 网格,不用 `sleep(5)` 累积漂移);
  v1.10.12 起 cn/hk/us/jp 全部休市时降为 60s 派发一轮(网格照走,多数网格点计
  `idle_skipped`),任一市场开盘即刻恢复 5s —— 见 `IDLE_PERIOD_SECONDS` / `session_active`;
- 一轮抓取覆盖**全部 owner store 的并集**(基金代码 + 锚 qt),不按用户重复出网;
- 抓完先在本地把整份快照构造好,再用一把**只保护引用交换**的小锁原子替换,
  发布区间没有任何 IO、更不持 `CACHE_LOCK` / `MONITOR_CACHE_LOCK` / `store.lock`;
- 请求侧只做**查表 + 投影拷贝**,热命中时一次 prices 网络都不发。

## 节拍是怎么真被守住的(v1.9.45 review 后重做)

初版把 plan(要读 `CACHE_LOCK`)、prices、黄金、FX 全串在**调度线程**里做,于是
「每 5s 发起一次」只是句愿望:一拍做完 12s,下一拍就自然落到 15s 后,而且这种跳过
**一次都不会被计数**(旧 `_run` 重算网格点后 `wait` 恒 > 0,`skipped` 永远是 0)。

现在职责被切开,调度线程**只做非阻塞派发 + 计数**:

| 线程 | 干什么 | 会不会拖慢节拍 |
|---|---|---|
| `fc-quote-stream`(调度) | 睡到网格点 → 计 `attempts` → 派发 → 记 `skipped`/`overruns` | 不会:全程无 IO、无业务锁 |
| `fc-quote-round`(轮次,≤2 条) | 取计划 → 并发抓两腿 → 发布 | 不会:超时由 deadline 兜,轮次之间**有界重叠** |
| `fc-quote-side`(旁路,2 条) | 种子刷新(要 `CACHE_LOCK`)、FX / 黄金预热 | 不会:各自**单飞**,慢了只让本次让路 |
| `fc-quote-price`(4 条) | prices 的 HTTP | 不会:专用 0-retry session,不进 `GLOBAL_FETCH_POOL` |

语义写死五条(可观察计数见 `stats()`):

1. **每个网格点都真发起一次 attempt**。上一轮还没跑完时允许**有界重叠**
   (`MAX_INFLIGHT_ROUNDS` 轮);连重叠额度都满了才算 `skipped`,**如实计数**。
2. **单轮硬 deadline `ROUND_DEADLINE_SECONDS` < 节拍**。到点收手:已在途任务不再等待
   (各自带 socket timeout),本轮**不再提交**新任务。
3. **跨轮准入有硬顶**(`PRICE_MAX_SUBMITTED`)。deadline 只让
   **本轮**收手,管不住跨轮 —— `ThreadPoolExecutor` 的工作队列是无界 `SimpleQueue`,
   被放弃的任务仍在池里跑或排着,下一拍照常再提一批,上游卡死时
   `submitted = running + queued` 会随轮数线性增长(取消排队中的 future 也没用:
   `cancel()` 不把它从队列里物理移除)。所以两条腿各有一份**跨轮共享的非阻塞额度**,
   额度在 future 真完成 / 被取消时才归还;拿不到就当场如实上报本轮 incomplete,
   **绝不在 worker 里等信号量、绝不排队**。
4. **第一拍就真抓**。`start()` 先同步准备一次 owner 种子(纯本地读、零行情网络),
   进入 running 后的第一个网格点就有完整计划;种子构建失败则退回「至少
   `MARKET_PROBES`」的引导计划并在下一拍重试,绝不把 `dispatched` 当成「已抓」。
5. **不补积压**。落后于网格就直接跳到下一个未来网格点,错过的整拍计入 `overruns`。

## 「代」:stop 之后旧任务必须整体失效

`stop()` 只保证调度线程退出,**保证不了**卡在慢上游的轮次 / 旁路任务立刻结束。所以
一次 `start()` = 一「代」(`_StreamGeneration`),Event、池、in-flight、单飞标记、
准入额度、计数全部按代持有,发布位也带代身份校验。旧代解冻后只能改自己
那一份:不发布、不推进 `seq`、不动新代计数 / 单飞标记、不重建已关的池,
in-flight 也只在自己那本账上减(新代恒从 0 起,不可能被减成负数)。

☠ **代身份的「检查」与「写入」必须同锁**(review 修复轮 P1-A / P1-B)。只在函数入口
检查一次是不够的:旧代通过检查后被调度出去,`stop()` + `start()` 期间新代先写,旧代
再回来提交,写的就是新一代的位置。所以关代(`_StreamGeneration.mark_closed`)、代切换
(`start()` 里的 `_generation = gen`)、发布提交(`_commit_publish`)与种子提交
(`_commit_seed`)**共享同一把 `_lifecycle_lock`** —— 四件事在这把锁上排成全序,
「先通过检查、后越过切代写入」这条交错被锁本身排除,不靠时序运气。锁区内只有标志位、
frozenset 与引用赋值:构造快照、读盘建种子、关池、`join()` 一律在锁外。

## 它明确**不**做什么

- **不做估值**。估值、误差配对、pending 结算、官净 NAV、落盘、账本 flush 仍然只在
  `run_monitor` 里发生,一个都没有被搬进 5s 循环(见 `core/engine/monitor.py`)。
- **不碰用户数据**。快照里只有按公开 code / qt_code 索引的市场行情 —— 这本来就是
  全局共享的(重叠持仓天然去重),不含份额、成本、金额或任何 per-user 状态。
  ☠ 但**必须按 scope 投影**:`acquire_partial()` 只返回本次请求点名的那些 code,绝不把别的
  owner 的行情行漏给调用方 —— 多出来的一条 `date=20990101` 就足以改变 monitor 的
  `max_price_date`,从而改变这一 scope 的估值(P1-3)。
- **不伪造新鲜度**。关键 prices 腿空 / 异常时:不发布、`seq` 不前进、`age_ms` 继续增长,
  并**立刻**如实置 `degraded`;绝不刷新时间戳把旧数据包装成刚抓的。

## 覆盖判据 = 「请求过什么」,不是「回来了什么」

`covered_qt` 记的是本轮**真发起并收到响应**的行情代码集合,不是上游真返回数据的集合。
这一条是语义等价的关键:`get_prices` 本来就会在上游缺数据时少返回若干条,估值链对
「某 code 没有行情」早有既定处理。若按「返回了什么」判覆盖,上游一缺就永远判未覆盖 →
每个请求都退回 inline 真抓,反而把问题放大。所以:**缺条目 = 上游没有,与 inline 路径逐字同义**;
只有「这个 code 本轮压根没被请求 / 没等到响应」才算未覆盖。
`covered_codes` 是这一拍计划里的基金代码(v1.16.0 起盘中估值 GSZ 的取数链已删除,它不再对应任何请求,
只表示「这份快照的计划包含这只基金」,首页状态机据此判断快照是否覆盖本账户的全部基金)。

## 单 worker 假设

与 `CACHE_LOCK` / `READ_CACHE` 同一假设:常规部署单 worker。多 worker 时每个 worker
各跑一条热流,上游请求量按 worker 数翻倍 —— 部署侧已有 `--allow-multi-worker` 门槛。

## 回滚

`FC_REFRESH_STREAM=0`(进程启动时读一次)= 完全不起线程,读路径恒走 inline,行为与
v1.9.44 逐字相同。节拍 `PERIOD_SECONDS` **不接受 env 放宽**,只有代码级常量。
"""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from core.config import (
    MARKET_PROBES,
    cache_read_scope,
    is_valid_anchor,
    load_cache_readonly,
)
from core import cache_schema
from core.data import FETCHER, is_simple_fund_code
from core.engine.fx_rates import warm_fx_rates
from core.engine.gold import warm_gold_prices
from core.valuation.constants import _ANCHOR_CURRENCY

logger = logging.getLogger(__name__)


PERIOD_SECONDS = 5.0


IDLE_PERIOD_SECONDS = 60.0
# 单轮硬 deadline,**必须严格小于节拍** —— 它是「每 5s 真发起一次」的保证机制本身:
# 一轮最多占 4s,剩下 1s 让在途任务收尾,下一个网格点照常有额度可派发。
ROUND_DEADLINE_SECONDS = 4.0
# 短周期(单测)时按比例缩 deadline,否则 0.02s 的节拍配 4s 的 deadline 毫无意义。
DEADLINE_FRACTION = 0.8
# 有界重叠:同一时刻最多这么多轮在跑。上一轮偶发超时不至于让下一个网格点空过,
# 但额度是硬的 —— 满了就 `skipped` 计数,绝不无限并发把上游打爆。
MAX_INFLIGHT_ROUNDS = 2
# prices 的专用抓取池工位数(**不共享 `GLOBAL_FETCH_POOL`**,那里跑 NAV 官净分页会 head-of-line)。
PRICE_WORKERS = 4
# ── 跨轮准入硬上限(review 修复轮 P1-2)────────────────────────────────────
# ☠ `ThreadPoolExecutor` 的工作队列是**无界** `SimpleQueue`:单轮 deadline 只让本轮
#    收手,被放弃的任务仍在池里跑或排着,下一拍照常再提一批 —— 上游永久卡住时
#    `submitted = running + queued` 随轮数线性增长。取消排队中的 future 也救不了:
#    `cancel()` 只标记状态,不把它从队列里物理移除。
# 这个数是**跨轮共享**的硬顶(每代一份,见 `_StreamGeneration`):池里未完成的任务数恒 ≤ 上限,
# 拿不到额度的那一轮如实上报 incomplete,绝不排队等待。
# 取 2× 工位数:健康时留一格排队吸收抖动,又刚好覆盖单轮最坏提交量(`MAX_PLAN_QT / 50` = 8 批)。
PRICE_MAX_SUBMITTED = 2 * PRICE_WORKERS
# 快照超过这个年龄即标 stale(3 拍)。stale 只是**如实标注**,不触发请求侧回落真抓 ——
# 上游挂掉时回落只会变成每请求一次的刷新风暴,而热流已经在按节拍重试了。
SNAPSHOT_STALE_AGE_MS = 3 * PERIOD_SECONDS * 1000.0
# 需求登记的保留窗口:某个 code / qt 连续这么久没被任何请求要过就退出计划,
# 防删基金后计划无限膨胀。
DEMAND_TTL_SECONDS = 900.0
# 种子计划(遍历 owner store)的刷新间隔。种子只负责「没人访问时也持续覆盖」,
# 精确集合由需求登记保证,所以不需要每拍重算。
SEED_REFRESH_SECONDS = 60.0
# 运行时 FX 需求登记的保留窗口。注意这只是**补充来源**:静默实例的 FX 需求由种子
# 直接从 owner 持仓推导(见 `fx_needed`),不再依赖「先有人开过 dashboard」。
FX_NEED_TTL_SECONDS = 600.0
# 计划规模硬顶:超出即截断并**如实计数**,绝不让计划无界增长把上游打爆。
MAX_PLAN_QT = 400
# 基金代码计划需覆盖全实例 owner 的持仓与自选。该上限只控制计划规模(基金代码不对应请求)。
MAX_PLAN_CODES = 512
# 上游单腿失败后的最小重试间隔由节拍本身提供(5s);这里只约束「整轮都失败」时的
# 日志频率,避免刷屏。
FAILURE_LOG_INTERVAL_SECONDS = 300.0
# 运行摘要日志间隔:热流没有任何 HTTP 接口(与 web/observability 同一条「不开放 metrics
# 接口」约束),`skipped` / `failures` / 计划规模只能从日志读 —— 没有它,「观察 skipped
# 是否长期非零」就是一句无法执行的话。
SUMMARY_LOG_INTERVAL_SECONDS = 300.0


def stream_enabled() -> bool:
    """`FC_REFRESH_STREAM=0` = 代码级回滚闸(完全不起线程)。其余值一律视为启用。"""
    return os.environ.get("FC_REFRESH_STREAM", "1") != "0"


def idle_throttle_enabled() -> bool:
    """`FC_STREAM_IDLE_THROTTLE=0` = 关掉休市降频(回到无条件 5s 全速)。每拍读一次 env,
    与 `stream_enabled` 同款回滚闸,不用重启改代码。"""
    return os.environ.get("FC_STREAM_IDLE_THROTTLE", "1") != "0"


# ── 交易时段判定(纯钟点 + 本地工作日,零 IO)────────────────────────────────
# 窗口比正式交易时段各留 5~15 分钟余量:A 股 09:15 集合竞价起、港股 16:10 收市竞价止,
# 美股 09:30–16:00 ET、日股 09:00–15:30 JST(2024-11 起延长)。午休不拆(行情虽不动,
# 但 1.5h 的省流不值得多一条边界)。不含节假日日历:与 `_next_session_start_ts` 同一
# 口径,假日误判成「交易中」只是多抓,方向安全。EU 等市场没有 qt 锚(见
# `_ANCHOR_CURRENCY` 只有 us*/hk*),不进窗口表。
_SESSION_WINDOWS = (
    ("Asia/Shanghai", (9, 15), (16, 15)),      # cn 09:15 → hk 16:15(两市同一时区,并成一段)
    ("America/New_York", (9, 25), (16, 5)),    # us(DST 由 ZoneInfo 处理)
    ("Asia/Tokyo", (8, 55), (15, 35)),          # jp
)


def session_active(now=None) -> bool:
    """任一市场(cn/hk/us/jp)当前处于交易时段窗口内 → True。`now` 为 aware datetime。"""
    from zoneinfo import ZoneInfo
    if now is None:
        now = datetime.now(timezone.utc)
    for zone, start, end in _SESSION_WINDOWS:
        local = now.astimezone(ZoneInfo(zone))
        if local.weekday() >= 5:
            continue
        hm = (local.hour, local.minute)
        if start <= hm < end:
            return True
    return False


class _Counters:
    """热流的全部可观察量。只有整数 / 浮点计数,**不含任何基金代码、行情值或用户信息**。

    语义分三类,别再混:
      - `attempts` / `dispatched` / `skipped` / `overruns` —— **网格点**口径(尝试);
      - `published` / `failures` —— **轮次**口径(结果);
      - `consecutive_failures` —— 连续失败,成功即归零(`failures` 是生命周期累计)。
    """

    _KEYS = (
        "attempts", "dispatched", "skipped", "idle_skipped", "overruns", "empty_plan",
        "published", "failures", "consecutive_failures", "seed_failures",
        "plan_dropped_qt", "plan_dropped_codes", "last_cycle_ms", "max_cycle_ms",
    )

    __slots__ = ("_lock", "_v")

    def __init__(self):
        self._lock = threading.Lock()
        self._v = {k: 0 for k in self._KEYS}

    def add(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._v[key] += n

    def set(self, key: str, value) -> None:
        with self._lock:
            self._v[key] = value

    def bump_max(self, key: str, value) -> None:
        with self._lock:
            if value > self._v[key]:
                self._v[key] = value

    def get(self, key: str):
        with self._lock:
            return self._v[key]

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._v)


class _Admission:
    """跨轮共享的**非阻塞**准入额度:`limit` = 某条腿在池里未完成任务数的硬上限。

    与 `threading.Semaphore` 的关键差别是**语义上禁止等待** —— 只有 `try_acquire()`,
    没有阻塞版。热流拿不到额度时必须当场如实上报本轮 incomplete,而不是把等待搬进
    worker 线程(那和排在无界队列里一样堵)。
    额度在 future **真完成或被取消**时归还,不是本轮结束时归还:被 deadline 放弃的
    任务还占着工位/队列,额度必须跟着任务走。
    """

    __slots__ = ("_limit", "_lock", "_used")

    def __init__(self, limit: int):
        self._limit = limit
        self._lock = threading.Lock()
        self._used = 0

    def try_acquire(self) -> bool:
        with self._lock:
            if self._used >= self._limit:
                return False
            self._used += 1
            return True

    def release(self) -> None:
        with self._lock:
            if self._used > 0:
                self._used -= 1

    def in_use(self) -> int:
        with self._lock:
            return self._used

    @property
    def limit(self) -> int:
        return self._limit


class _StreamGeneration:
    """一「代」热流的全部可变运行态:Event、池、in-flight、单飞标记、准入额度、
    计数、日志节流位。

    ☠ 为什么必须整代打包(review 修复轮 P1-1):初版只给调度线程的 Event 分了代,
    轮次 / 旁路 / 池 / 发布位 / 计数 / 游标全是流对象上的**共享**字段。于是
    「`stop()` 已让 scheduler 退出但旧 round 还卡在慢上游」那一刻 `start()` 一开新代,
    旧 round 解冻后会穿越回来:发布覆盖新一代的快照、推进 `seq`、把共享 in-flight 减成
    负数、清掉新一代的单飞标记、甚至在 `closing` 之后把池重建出来。
    现在旧代只会改**自己这一份**:`closed` 已置真 → 不发布、不重建池;计数 / 游标 /
    单飞标记都在自己身上;新一代的 in-flight 恒从 0 起,不可能被别人减成负数。
    """

    __slots__ = ("index", "stop_event", "counters", "closed", "pools",
                 "idle_ticks", "round_inflight", "seed_inflight", "warm_inflight",
                 "price_admission",
                 "last_failure_log", "last_summary_log", "last_truncate_log",
                 "_pool_lock", "_round_lock", "_side_lock")

    def __init__(self, index: int):
        self.index = index
        self.stop_event = threading.Event()
        self.counters = _Counters()
        self.closed = False
        self.pools: dict[str, ThreadPoolExecutor] = {}
        # 休市降频的网格点游标:只在调度线程里读写,无需加锁;任一市场开盘即归零。
        self.idle_ticks = 0
        self.round_inflight = 0
        self.seed_inflight = False
        self.warm_inflight = False
        self.price_admission = _Admission(PRICE_MAX_SUBMITTED)
        self.last_failure_log = 0.0
        self.last_summary_log = 0.0
        self.last_truncate_log = 0.0
        self._pool_lock = threading.Lock()
        self._round_lock = threading.Lock()
        self._side_lock = threading.Lock()

    # ── 池(惰性创建;本代关掉之后**绝不**再造)───────────────────────────
    def pool(self, key: str, workers: int, name: str) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self.closed:
                # 与「池已 shutdown」同一种失败:调用方本就都接住 RuntimeError。
                raise RuntimeError("行情热流该代已关闭,不再创建池")
            pool = self.pools.get(key)
            if pool is None:
                pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
                self.pools[key] = pool
            return pool

    # ── 有界重叠 / 旁路单飞(全部只动自己这一代)────────────────────────
    def acquire_round(self) -> bool:
        with self._round_lock:
            if self.closed or self.round_inflight >= MAX_INFLIGHT_ROUNDS:
                return False
            self.round_inflight += 1
            return True

    def release_round(self) -> None:
        with self._round_lock:
            if self.round_inflight > 0:
                self.round_inflight -= 1

    def acquire_side(self, flag: str) -> bool:
        with self._side_lock:
            if self.closed or getattr(self, flag):
                return False
            setattr(self, flag, True)
            return True

    def release_side(self, flag: str) -> None:
        with self._side_lock:
            setattr(self, flag, False)

    def mark_closed(self) -> None:
        """关代的**线性化点**:只置 `closed` + Event,不碰池、不做任何可能变慢的事。

        `stop()` 在 `_lifecycle_lock` 内调它,于是「关代」「代切换」「发布 commit」
        「种子 commit」四件事在**同一把锁**上排成全序 —— 一个已经通过前置检查、随后被
        调度出去的旧代任务,回来提交时必然看到 `closed=True`(或 `self._generation`
        已经换人),一律被拒(P1-A / P1-B)。
        `closed` **先于**拿 `_pool_lock` 置真:与 `pool()` 交错时,要么 `pool()` 先建好
        并被随后的 `shutdown_pools()` 一并关掉,要么它看到 `closed` 直接拒绝 ——
        两条路都不会留下孤儿池。
        """
        self.closed = True
        self.stop_event.set()

    def shutdown_pools(self) -> None:
        """关掉本代已建的池(幂等)。**必须在 `_lifecycle_lock` 之外**做:
        `cancel_futures=True` 要把无界队列整条排干,不该占着那把全局线性化锁。"""
        with self._pool_lock:
            pools = list(self.pools.values())
            self.pools.clear()
        for pool in pools:
            # wait=False:在途 HTTP 各自带 socket timeout,会自然收敛;排队中的
            # 任务直接取消,绝不让停机被慢上游拖住。
            pool.shutdown(wait=False, cancel_futures=True)

    def close(self) -> None:
        """幂等关代 = 线性化点 + 关池。`stop()` 走拆开的两步(锁内只做前者)。"""
        self.mark_closed()
        self.shutdown_pools()


class QuoteSnapshot:
    """一轮抓取的**不可变**原始行情快照。发布后任何字段都不再改写。

    `prices` 是抓取结果本身;请求侧通过 `view()` 拿**按 scope 投影后**的两级拷贝,
    永远不共享可变对象、也永远看不到别的 scope 的行(见 `view()` 的说明)。
    """

    __slots__ = ("prices", "covered_qt", "covered_codes", "seq",
                 "published_wall", "published_monotonic",
                 "cycle_ms", "degraded", "source", "period_ms")

    def __init__(self, *, prices, covered_qt, covered_codes, seq,
                 published_wall, published_monotonic,
                 cycle_ms, degraded, source, period_ms=None):
        # 发布这份快照时的**有效节拍**(ms):盘中 5000、休市降频 60000。`describe` 据此算
        # stale 阈值(3 拍)—— 休市时 60s 一拍是设计如此,不能按 15s 把每份快照都标 stale。
        self.period_ms = period_ms
        self.prices = prices
        self.covered_qt = covered_qt
        self.covered_codes = covered_codes
        self.seq = seq
        self.published_wall = published_wall
        self.published_monotonic = published_monotonic
        self.cycle_ms = cycle_ms
        self.degraded = degraded
        self.source = source

    def covers(self, qt_codes, fund_codes) -> bool:
        return self.covered_qt.issuperset(qt_codes) and self.covered_codes.issuperset(fund_codes)

    def age_ms(self, now_monotonic=None) -> float:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return max(0.0, (now - self.published_monotonic) * 1000.0)

    def view(self, qt_codes):
        """返回**只含本次请求点名那些行情代码**的 `prices` 两级拷贝。

        两层保护缺一不可:
        - **投影**:快照是全实例共享的并集,inline 路径只会拿到自己请求的那些行。多给
          一行就不是「等价换通道」了 —— monitor 的 `max_price_date` 取的是 prices 里
          全部 date 的最大值,别的 owner 一条未来日期的行情就能改掉本 scope 的估值。
        - **逐行拷贝**:一旦有任何消费方就地改行(哪怕是将来新加的代码),就会跨用户
          串数据。全量拷贝对几十条 qt 是微秒级,用这点开销换掉一整类
          并发污染,值。
        """
        wanted_qt = set(qt_codes or ())
        return {k: dict(v) for k, v in self.prices.items() if k in wanted_qt}

    def meta(self, degraded=None) -> dict:
        """随 monitor 结果一起缓存的**发布身份**(不含 age —— age 必须在读时现算)。

        ★ `source` 描述的是**本次响应的取数通道**,恒为 `"stream"` —— 本方法只在
        `acquire_partial()` 命中时被调用,那一刻这条请求确实是从已发布快照读的、一个网络请求
        都没发。快照**自己**怎么来的(热流那一拍 vs 冷启动那次 inline 垫底)记在
        `self.source` 里,只作诊断,不进响应 —— 对读者而言「这条响应有没有同步出网」
        才是要回答的问题。

        `degraded` 允许调用方覆盖:发布之后热流可能已经连续抓失败了,那时这份快照
        **当下**就是降级态,不能还按发布那一刻的旧结论报 healthy。
        """
        return {
            "seq": self.seq,
            "source": "stream",
            "degraded": bool(self.degraded if degraded is None else degraded),
            "published_wall": self.published_wall,
            "published_monotonic": self.published_monotonic,
            "period_ms": self.period_ms,
        }


def _iso(wall_ts) -> str | None:
    try:
        return datetime.fromtimestamp(float(wall_ts), tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def describe(meta) -> dict | None:
    """把 `QuoteSnapshot.meta()` 渲染成响应里的 `valuation.snapshot`(读时现算 age)。

    `as_of` 是发布那一刻的墙钟(本地时区 ISO-8601);`age_ms` 用单调钟算,不受系统
    改时影响。`meta=None`(热流未启用 / 本轮走 inline 且未发布)→ 返回 None,
    调用方据此整块省略,老客户端零影响。
    """
    if not isinstance(meta, dict):
        return None
    published_monotonic = meta.get("published_monotonic")
    try:
        age_ms = max(0.0, (time.monotonic() - float(published_monotonic)) * 1000.0)
    except (TypeError, ValueError):
        return None
    # stale 阈值 = 3 × 发布时的有效节拍:盘中 15s;休市降频那拍发布的快照按 180s 算。
    # 缺 period_ms(inline 身份 / 旧缓存)→ 沿用盘中阈值,不放宽。
    stale_after_ms = SNAPSHOT_STALE_AGE_MS
    try:
        period_ms = float(meta.get("period_ms"))
        if period_ms > 0:
            stale_after_ms = 3 * period_ms
    except (TypeError, ValueError):
        pass
    result = {
        "as_of": _iso(meta.get("published_wall")),
        "age_ms": round(age_ms, 1),
        "seq": meta.get("seq"),
        "source": meta.get("source"),
        "stale": age_ms > stale_after_ms,
        "degraded": bool(meta.get("degraded")),
    }
    return result


# ── 本轮使用记录(与 core/stage_timing 同款 ContextVar 接缝)────────────────
# `_fetch_all_data` 在 core 侧记录「这一轮用了哪份快照」,`web/services/monitor_service`
# 在 `run_monitor` 调用范围外把它取走塞进 monitor 结果缓存。用 ContextVar 而不是引擎
# 属性:多用户下两条 run_monitor 可能交错,引擎属性会互相覆盖。
_usage_holder: ContextVar = ContextVar("fc_quote_stream_usage", default=None)


class _Usage:
    __slots__ = ("meta",)

    def __init__(self):
        self.meta = None


@contextmanager
def capture_usage():
    """`with quote_stream.capture_usage() as usage: run_monitor(...)` —— 取回本轮快照身份。"""
    holder = _Usage()
    token = _usage_holder.set(holder)
    try:
        yield holder
    finally:
        try:
            _usage_holder.reset(token)
        except ValueError:                      # 纯防御:跨 context reset
            _usage_holder.set(None)


def note_usage(meta) -> None:
    holder = _usage_holder.get()
    if holder is not None:
        holder.meta = meta


def inline_meta(degraded: bool = False) -> dict:
    """本轮走 inline 真抓时的发布身份 —— `as_of` 就是**这一刻**,因为行情确实是刚抓的。

    与热流快照同一 shape,只是 `seq` 为 None(inline 不占热流序号)、`source="inline"`。
    """
    return {
        "seq": None,
        "source": "inline",
        "degraded": bool(degraded),
        "published_wall": time.time(),
        "published_monotonic": time.monotonic(),
    }


def mixed_meta(snapshot_meta: dict, degraded: bool = False) -> dict:
    """部分复用热流、部分同步补抓的保守身份。

    时间与序号沿用较旧的热流快照，不能用补抓完成时刻把复用行一起洗成 fresh。
    """
    return {
        **snapshot_meta,
        "source": "mixed",
        "degraded": bool(snapshot_meta.get("degraded")) or bool(degraded),
    }


# v1.13.0 阶段 A:快照发布后的订阅回调(进程级,不随代重开)。回调只能做入队这类 O(1) 非阻塞动作,
# 异常被吞并计数,绝不影响发布本身;在锁区**之外**调用(`_publish` 提交成功后)。
_SUBSCRIBERS: list = []
_SUBSCRIBERS_LOCK = threading.Lock()
_SUBSCRIBER_ERRORS = 0


def subscribe(callback) -> None:
    """注册「快照已发布」回调 `callback(snapshot: QuoteSnapshot)`;重复注册只记一次。"""
    if not callable(callback):
        raise TypeError("subscriber must be callable")
    with _SUBSCRIBERS_LOCK:
        if callback not in _SUBSCRIBERS:
            _SUBSCRIBERS.append(callback)


def unsubscribe(callback) -> None:
    with _SUBSCRIBERS_LOCK:
        if callback in _SUBSCRIBERS:
            _SUBSCRIBERS.remove(callback)


def _notify_subscribers(snapshot) -> None:
    global _SUBSCRIBER_ERRORS
    with _SUBSCRIBERS_LOCK:
        callbacks = list(_SUBSCRIBERS)
    for callback in callbacks:
        try:
            callback(snapshot)
        except Exception as exc:  # noqa: BLE001 — 订阅方异常不得影响热流发布
            _SUBSCRIBER_ERRORS += 1
            logger.warning("行情热流订阅回调异常(%s),已忽略", type(exc).__name__)


class QuoteStream:
    """固定节拍的行情热流。`start()` / `stop()` 幂等,线程 daemon,pytest 不留线程。"""

    def __init__(self, period_seconds: float = PERIOD_SECONDS, *,
                 round_deadline: float = None,
                 session_probe=None, idle_period_seconds: float = IDLE_PERIOD_SECONDS):
        self._period = period_seconds
        # 休市降频:`session_probe()` 返回 False 时每 `_idle_every` 个网格点才派发一轮。
        # None = 不降频(单测直调 `_on_grid_point` 的既有用例不受墙钟时刻影响);
        # 进程级单例 `STREAM` 注入真实的 `session_active`。
        self._session_probe = session_probe
        self._idle_period = max(idle_period_seconds, period_seconds)
        self._idle_every = max(1, int(round(self._idle_period / period_seconds)))
        # deadline 必须严格小于节拍,否则「有界重叠」会退化成排队。
        self._round_deadline = (
            min(ROUND_DEADLINE_SECONDS, period_seconds * DEADLINE_FRACTION)
            if round_deadline is None else round_deadline
        )
        # ── 锁序(全局唯一,任何路径都不得反向)──────────────────────────
        #   `_lifecycle_lock` → `_publish_lock`
        #   `_lifecycle_lock` → 代自己的 `_pool_lock` / `_round_lock` / `_side_lock`
        # `_plan_lock` 与上面两条互不嵌套(读快照恒在拿 `_plan_lock` 之前完成)。
        # 反向嵌套一次都没有,所以不存在环 —— 详见 `_commit_publish` 的线性化说明。
        # ☠ 唯一要守死的一条:`stop()` 的 `thread.join()` **绝不能**在 `_lifecycle_lock`
        #   里做 —— 被 join 的调度线程正要拿这把锁去提交发布,那就是死锁。
        self._publish_lock = threading.Lock()   # 只保护引用交换,区间内无 IO
        self._plan_lock = threading.Lock()      # 只保护需求登记表,区间内无 IO
        self._snapshot: QuoteSnapshot | None = None
        self._seq = 0
        # ── 生命周期:线程与「代」──────────────────────────────────────
        # ☠ `_thread` 只有在旧线程**确认死亡**后才清空;每代一个 `_StreamGeneration`
        #    (独立 Event / 池 / in-flight / 单飞标记 / 准入额度 / 计数 / 游标)——
        #    否则 `stop()` 超时(线程卡在慢上游)后 `start()` 会再起一条,两条 cadence
        #    同时跑、共用一份状态,谁也停不掉谁、旧的还会改新的账(P2-1 / P1-1)。
        #    构造时就有第 0 代:单测直调 `_tick()` / `_on_grid_point()` 不必先 `start()`。
        self._thread: threading.Thread | None = None
        self._generation = _StreamGeneration(0)
        self._lifecycle_lock = threading.Lock()
        # 线程 → 所属代的绑定。调度线程与各池 worker 各自绑一次,于是 `_tick` /
        # `_publish` / 计数这些**零参**方法(单测大量直调与打桩)不用改签名就能拿到
        # 正确的代身份;没绑定的线程(web 请求线程、单测主线程)取当前代。
        self._local = threading.local()
        # 需求登记:{code_or_qt: 最近一次被请求的 monotonic 时刻}
        self._demand_qt: dict[str, float] = {}
        self._demand_codes: dict[str, float] = {}
        self._fx_needed_ts: float | None = None
        # 种子计划(遍历 owner store 得来)
        self._seed_qt: frozenset[str] = frozenset()
        self._seed_codes: frozenset[str] = frozenset()
        self._seed_fx_needed = False
        self._seed_ts = 0.0

    # ── 代身份 ────────────────────────────────────────────────────────
    def _current_gen(self) -> _StreamGeneration:
        """本线程所属的代。没绑定过(web 请求线程 / 单测主线程)→ 当前代。"""
        return getattr(self._local, "gen", None) or self._generation

    def _bind_gen(self, gen: _StreamGeneration):
        prev = getattr(self._local, "gen", None)
        self._local.gen = gen
        return prev

    # ── 生命周期 ──────────────────────────────────────────────────────
    def start(self) -> bool:
        '起后台线程。已在跑 / 未启用 → 返回 False(幂等,重复调用无副作用)。'
        if not stream_enabled():
            return False
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = None
            gen = _StreamGeneration(self._generation.index + 1)
            self._generation = gen
        # 锁外做:它是本地文件读,不该把并发的 `stop()` 一起按住。
        self._prime_seed(gen)
        with self._lifecycle_lock:
            if self._generation is gen and not gen.closed:
                thread = threading.Thread(target=self._run, args=(gen,),
                                          name="fc-quote-stream", daemon=True)
                self._thread = thread
                thread.start()
                return True
        # 备种期间被 stop() 抢先关掉,或被另一条并发 start() 顶替:本代永不投产。
        # 幂等补一次关代,免得留下一个「没人会再 stop」的孤儿代(它可能已建过池)。
        gen.close()
        return False

    def _prime_seed(self, gen: _StreamGeneration) -> None:
        """启动阶段同步准备一次种子计划 —— **纯本地读(owner store + cache),零行情网络**。

        失败不静默、也不假装抓过:退回「至少 `MARKET_PROBES`」的引导计划(第一拍照样
        真发起大盘探针抓取),计一笔 `seed_failures`,并**不推进** `_seed_ts` —— 第一个
        网格点会立刻在旁路线程上重试,成功即恢复完整计划。

        构建(读盘)在锁外,写回走 `_commit_seed`:guard 与 commit 在同一把
        `_lifecycle_lock` 里完成,本代若已被 stop / 被新一代顶替,这一份就整个丢掉。
        """
        try:
            plan = self._build_seed()
            ts = time.monotonic()
        except Exception as e:                       # noqa: BLE001 — 启动绝不能被种子拖挂
            gen.counters.add("seed_failures")
            logger.warning("行情热流启动种子构建失败,先按大盘探针引导计划开工,"
                           "下一拍重试: %s", e)
            plan = (frozenset(MARKET_PROBES.values()), frozenset(), False)
            ts = 0.0                                 # 不推进新鲜度 → 第一拍立刻重试
        self._commit_seed(gen, plan, ts=ts)

    def _commit_seed(self, gen: _StreamGeneration, plan, *, ts: float) -> bool:
        """种子计划的**线性化点**:代身份 guard 与共享 seed 写入在同一把锁里完成。

        ☠ 为什么必须同锁(P1-B):`_seed_qt` / `_seed_codes` / `_seed_fx_needed` /
        `_seed_ts` 是**跨代共享**的派生计划。旧写法是「先 `if gen is self._generation`
        再赋值」两步 —— 旧代通过 if 之后被调度出去,`stop()` + `start()` 的 `_prime_seed`
        写进 NEW,旧代回来再把 OLD 盖回去,并且照样推进 `_seed_ts`,于是这份**过期计划
        被当成新鲜的**,要等 `SEED_REFRESH_SECONDS`(60s)才会被纠正。
        现在 guard 与 commit 同在 `_lifecycle_lock` 内,与 `mark_closed()` / 代切换
        排成全序:旧代要么整段发生在切代之前(此时它就是现任,写入合法),要么看到
        自己已不是现任 —— 绝不可能「先通过检查、后越过切代写入」。

        `plan=None` = 刷新失败沿用旧计划,只推进 `_seed_ts`(避免每拍重试)。
        区间内只有 frozenset / float 赋值,无网络、无文件 IO;读侧(`_plan` / `fx_needed`)
        不取这把锁,拿到的恒是某一次 commit 的完整 frozenset,不会读到半份集合。
        """
        with self._lifecycle_lock:
            if gen is not self._generation or gen.closed:
                return False
            if plan is not None:
                self._seed_qt, self._seed_codes, self._seed_fx_needed = plan
            self._seed_ts = ts
            return True

    def stop(self, timeout: float = 5.0) -> None:
        """停线程并 join(幂等)。

        ★ **先关代再 join**:关代 = 置位 Event + 拒绝再建池 + 关掉已建的池。这样即使
        join 超时,旧代也已经整体失效 —— 它的在途任务继续收尾时不发布、不推进 `seq`、
        不碰新一代的计数 / 游标 / 单飞标记,也不可能把池重建出来。
        ★ **关代那一步在 `_lifecycle_lock` 内**(`mark_closed`):它必须与代切换、发布
        commit、种子 commit 排在同一把锁上,否则「读到本代 → 锁外才置 closed」之间就有
        一个窗口,让已通过前置检查的旧代任务钻过去提交(P1-A / P1-B 的根因)。
        关池留在锁外:`cancel_futures` 要排干无界队列,不该占着全局线性化锁;
        `thread.join()` 更加不能在锁内 —— 被 join 的线程正要拿这把锁提交,那是死锁。
        join 超时 = 旧线程卡在慢上游:**保留线程引用**(`start()` 继续拒绝)并只记日志,
        daemon 线程不会拖住进程退出;它自己那代的 Event 已置位,下一次循环检查即退出。
        """
        with self._lifecycle_lock:
            thread = self._thread
            gen = self._generation
            gen.mark_closed()                        # 线性化点:锁内置 closed + Event
        gen.shutdown_pools()                         # 锁外:排干队列 / 关池
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():
                logger.warning(
                    "行情热流线程未在 %.1fs 内退出(daemon,进程退出不受影响);"
                    "保留该代线程引用,拒绝重启直到它确认退出", timeout)
                return
        with self._lifecycle_lock:
            if self._thread is thread:
                self._thread = None

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    # ── 节拍 ──────────────────────────────────────────────────────────
    @staticmethod
    def next_tick_index(origin: float, now: float, period: float) -> int:
        """严格大于 `now` 的最小网格点序号。

        节拍锚在**固定起点** `origin` 上(`origin + k*period`),不是 `sleep(period)`
        累加 —— 后者会把每拍的处理耗时算进周期,几分钟就漂出秒级。调度线程落后于网格时
        本函数直接跳到下一个未来网格点(**不补积压**),被跳过的整拍由调用方计入 `overruns`。
        """
        return int((now - origin) // period) + 1

    def _run(self, gen: _StreamGeneration) -> None:
        """调度线程主体:**只**睡到网格点、计数、派发。任何一步都不做 IO、不拿业务锁。

        进来先把本线程绑到自己那一代:此后 `_on_grid_point` / `_tick` / 计数拿到的
        都是这一代的状态,`stop()` 之后一律失效(见 `_StreamGeneration`)。
        """
        self._bind_gen(gen)
        stop_event = gen.stop_event
        origin = time.monotonic()
        index = 1
        while not stop_event.is_set():
            target = origin + index * self._period
            wait_for = target - time.monotonic()
            if wait_for > 0 and stop_event.wait(wait_for):
                break
            if stop_event.is_set():
                break
            try:
                self._on_grid_point()
            except Exception:                    # noqa: BLE001 — 热流绝不能自杀
                logger.exception("行情热流调度本拍异常,不影响下一拍")
            nxt = self.next_tick_index(origin, time.monotonic(), self._period)
            # 调度线程自己迟到(GIL / 调度抖动)而整个错过的网格点:如实计,不补跑。
            missed = nxt - index - 1
            if missed > 0:
                gen.counters.add("overruns", missed)
            index = nxt

    def _on_grid_point(self) -> None:
        """一个网格点上该发生的全部事情 —— 每一件都是**非阻塞**的。"""
        gen = self._current_gen()
        if gen.closed:
            return                               # 本代已停:不计尝试、不派发
        gen.counters.add("attempts")
        self._submit_seed_refresh(gen)
        self._submit_warm(gen)
        if not self._round_due(gen):
            # 全市场休市:本网格点不出网、不占池。与 `skipped`(额度满)严格分账。
            gen.counters.add("idle_skipped")
        elif self._dispatch_round(gen):
            gen.counters.add("dispatched")
        else:
            # 有界重叠额度满 = 上游确实慢到吃不下这一拍。**如实计数**,不假装跑过。
            gen.counters.add("skipped")
        self._maybe_log_summary(gen)

    def _in_session(self) -> bool:
        """当前是否按盘中节拍跑。探针缺失 / 降频闸关闭 / 探针抛异常 → 一律按盘中(多抓不少抓)。"""
        if self._session_probe is None or not idle_throttle_enabled():
            return True
        try:
            return bool(self._session_probe())
        except Exception:                        # noqa: BLE001 — 判定失败不能让热流停摆
            return True

    def _round_due(self, gen: _StreamGeneration) -> bool:
        """休市降频的网格点闸:盘中恒 True;休市时第 1、1+N、1+2N… 个网格点为 True。

        只在调度线程调用(`idle_ticks` 无锁)。开盘那一拍立即归零,不等当前 60s 窗口走完。
        """
        if self._in_session():
            gen.idle_ticks = 0
            return True
        due = gen.idle_ticks % self._idle_every == 0
        gen.idle_ticks += 1
        return due

    def _effective_period_ms(self) -> float:
        return (self._period if self._in_session() else self._idle_period) * 1000.0

    def _dispatch_round(self, gen: _StreamGeneration) -> bool:
        if not gen.acquire_round():              # 额度满 / 本代已关
            return False
        try:
            gen.pool("round", MAX_INFLIGHT_ROUNDS, "fc-quote-round").submit(self._round_worker, gen)
        except RuntimeError:                     # 池已 shutdown / 本代已关
            gen.release_round()
            return False
        return True

    def _round_worker(self, gen: _StreamGeneration) -> None:
        prev = self._bind_gen(gen)
        try:
            self._tick()
        except Exception:                        # noqa: BLE001 — 单轮异常不得杀掉热流
            logger.exception("行情热流本拍异常,保留旧快照继续下一拍")
        finally:
            self._local.gen = prev
            gen.release_round()                  # 只减自己这一代,减不到负数

    def _tick(self) -> None:
        """一轮:取计划(纯本地读)→ 分批并发抓 prices(硬 deadline)→ 发布 / 如实记失败。"""
        gen = self._current_gen()
        if gen.closed:
            return
        started = time.monotonic()
        qt_codes, fund_codes = self._plan()
        if not qt_codes and not fund_codes:
            gen.counters.add("empty_plan")
            return
        try:
            res = FETCHER.fetch_quotes_snapshot(
                qt_codes,
                executor=gen.pool("price", PRICE_WORKERS, "fc-quote-price"),
                deadline=started + self._round_deadline,
                # 跨轮硬顶:deadline 只让本轮收手,额度才管得住「被放弃的任务跨轮堆积」。
                price_admission=gen.price_admission,
            )
        except Exception as e:                   # noqa: BLE001 — 上游异常按整轮失败处理
            logger.debug("行情热流本轮抓取异常: %s", e)
            self._note_failure("抓取异常")
            return
        cycle_ms = (time.monotonic() - started) * 1000.0
        gen.counters.set("last_cycle_ms", round(cycle_ms, 1))
        gen.counters.bump_max("max_cycle_ms", round(cycle_ms, 1))
        prices = res["prices"]
        if qt_codes and not prices:
            # ☠ prices 一条都没回来 = 本轮没有可信行情。**不发布**:旧快照原样保留、
            #    seq 不前进、age 继续增长,`degraded` 由 `_degraded_now` 立刻置真。
            self._note_failure("prices 空")
            return
        if self._publish(
            prices=prices,
            qt_codes=res["covered_qt"],
            fund_codes=fund_codes,
            cycle_ms=cycle_ms,
            degraded=not res["prices_complete"],
            source="stream",
        ) is None:
            # 本代已被 stop / 新一代取代:静默收尾,既不发布也不往任何一本账上记数。
            return
        self._note_success()

    # ── 旁路(全部单飞,慢了只让本次让路,绝不拖节拍)────────────────────
    # 三条都按代走:单飞标记在 `gen` 上,旧代 worker 的 finally 只清自己那份,
    # 既不会把新一代的标记清成「空闲」而放两条进去,也不会把过期结果写回新计划。
    def _submit_side(self, gen: _StreamGeneration, fn) -> bool:
        if gen.closed:
            return False
        try:
            gen.pool("side", 2, "fc-quote-side").submit(fn)
            return True
        except RuntimeError:
            return False

    def _submit_seed_refresh(self, gen: _StreamGeneration) -> None:
        now = time.monotonic()
        if self._seed_ts and now - self._seed_ts < SEED_REFRESH_SECONDS:
            return
        if not gen.acquire_side("seed_inflight"):
            return
        if not self._submit_side(gen, lambda: self._seed_worker(gen)):
            gen.release_side("seed_inflight")

    def _seed_worker(self, gen: _StreamGeneration) -> None:
        """种子刷新:唯一会碰 `CACHE_LOCK` 的一段,所以**必须**在旁路线程里跑。

        `run_monitor` 整段持有 `CACHE_LOCK`,把它放在调度线程或轮次线程里就等于让
        一次估值把整条节拍按住(初版正是如此)。失败沿用上一版,并照常推进 `_seed_ts`,
        避免每拍重试(**启动那一次**除外,见 `_prime_seed`:它失败时不推进,下一拍就重试)。
        计划是跨代共享的纯派生数据,但**过期那一代的结果不得回写** —— 否则 stop / start
        之后新一代会突然被上一代的旧计划顶掉。

        ☠ 构建(会短暂拿 `CACHE_LOCK`、读盘)必须在锁外;代身份 guard 与写回则必须
        **原子**,所以整个写回收敛到 `_commit_seed` 一处(P1-B)。这里绝不许再出现
        「先 if 代身份、后赋值」的两步写法 —— 那正是旧代穿越回来盖新计划的入口。
        """
        prev = self._bind_gen(gen)
        try:
            try:
                plan = self._build_seed()
            except Exception as e:               # noqa: BLE001 — 种子失败沿用旧值
                gen.counters.add("seed_failures")
                logger.debug("行情热流种子计划刷新失败,沿用上一版: %s", e)
                plan = None                      # 只推进新鲜度,不动计划
            self._commit_seed(gen, plan, ts=time.monotonic())
        finally:
            self._local.gen = prev
            gen.release_side("seed_inflight")

    def _submit_warm(self, gen: _StreamGeneration) -> None:
        if not gen.acquire_side("warm_inflight"):
            return
        if not self._submit_side(gen, lambda: self._warm_worker(gen)):
            gen.release_side("warm_inflight")

    def _warm_worker(self, gen: _StreamGeneration) -> None:
        prev = self._bind_gen(gen)
        try:
            self._warm_derived()
        finally:
            self._local.gen = prev
            gen.release_side("warm_inflight")

    def _warm_derived(self) -> None:
        """FX / 黄金:两者本就有 60s TTL 内存缓存,热流只负责**提前**跨过 TTL 边界,
        让请求侧永远命中缓存、一次都不用自己出网。上游频次不变(仍约 1 次/分钟),
        两个 `warm_*` 自带单飞与失败负缓存,不会与请求侧重复出网。"""
        try:
            warm_gold_prices()
        except Exception as e:                   # noqa: BLE001
            logger.debug("行情热流黄金预热异常: %s", e)
        if self.fx_needed():
            try:
                warm_fx_rates()
            except Exception as e:               # noqa: BLE001
                logger.debug("行情热流 FX 预热异常: %s", e)

    def fx_needed(self) -> bool:
        """这台实例要不要预热 FX。两条来源,**种子那条是持久的**:

        ① **owner 种子**:遍历 owner store 时识别海外主锚、海外影子，以及已开启的
           持仓穿透白名单的潜在 FX 需求。启动后一条请求都没有也成立。初版只认 ② ,于是「静默 10 分钟的
           QDII 户」永远等不到 FX 预热,第一条 dashboard 仍要自己付 4 路汇率的网络钱。
        ② **运行时登记**:`note_fx_needed` 复用 monitor 侧本轮算好的完整判据，补充
           两次种子刷新之间的需求，带 `FX_NEED_TTL_SECONDS` TTL。
        """
        if self._seed_fx_needed:
            return True
        ts = self._fx_needed_ts
        return ts is not None and (time.monotonic() - ts) < FX_NEED_TTL_SECONDS

    # ── 诊断 ──────────────────────────────────────────────────────────
    def _maybe_log_summary(self, gen: _StreamGeneration) -> None:
        """节流一行运行摘要 —— 只有计数与规模,不含任何基金代码 / 行情值 / 用户信息。"""
        now = time.monotonic()
        if gen.last_summary_log and now - gen.last_summary_log < SUMMARY_LOG_INTERVAL_SECONDS:
            return
        gen.last_summary_log = now
        logger.info("行情热流摘要 %s", self.stats())

    def _note_failure(self, reason: str) -> None:
        gen = self._current_gen()
        gen.counters.add("failures")
        gen.counters.add("consecutive_failures")
        now = time.monotonic()
        if now - gen.last_failure_log >= FAILURE_LOG_INTERVAL_SECONDS or gen.last_failure_log == 0.0:
            logger.warning("行情热流本轮未取到可信行情(%s;连续 %s 次 / 累计 %s 次),沿用旧快照",
                           reason, gen.counters.get("consecutive_failures"),
                           gen.counters.get("failures"))
            gen.last_failure_log = now

    def _note_success(self) -> None:
        gen = self._current_gen()
        gen.counters.add("published")
        gen.counters.set("consecutive_failures", 0)

    def _degraded_now(self, snapshot: QuoteSnapshot) -> bool:
        """**当下**是不是降级态 = 这份快照发布时降级过,或它发布之后又抓失败了。

        后半句是关键:抓失败时我们有意不发布(不伪造新鲜度),那这份快照的
        `degraded` 字段就永远停在发布那一刻的旧结论上 —— 必须由这里补上。
        """
        return (bool(snapshot.degraded)
                or self._generation.counters.get("consecutive_failures") > 0)

    # ── 计划 ──────────────────────────────────────────────────────────
    def _plan(self):
        """本拍要抓的 `(qt_codes, fund_codes)` = **活跃需求优先**,种子填余量。

        种子让「没人访问时也持续覆盖全部 owner store」成立;需求登记保证集合与
        `run_monitor` 真正要的那一份**精确一致**(锚、影子候选、展示指数都在里面)。

        ☠ 顺序不能反:初版取 `种子 ∪ 需求` 后统一按字典序截断,种子一旦顶满上限,
        新登记的需求就永远排不进计划 → 那只基金**永远**走 inline(P2-2)。
        纯本地读,零 IO —— `CACHE_LOCK` 只在旁路的种子线程里碰。
        """
        now = time.monotonic()
        with self._plan_lock:
            self._expire(self._demand_qt, now)
            self._expire(self._demand_codes, now)
            demand_qt = set(self._demand_qt)
            demand_codes = set(self._demand_codes)
        gen = self._current_gen()
        qt, dropped_qt = self._merge_bounded(demand_qt, self._seed_qt, MAX_PLAN_QT)
        codes, dropped_codes = self._merge_bounded(demand_codes, self._seed_codes, MAX_PLAN_CODES)
        gen.counters.set("plan_dropped_qt", dropped_qt)
        gen.counters.set("plan_dropped_codes", dropped_codes)
        if dropped_qt or dropped_codes:
            self._log_truncation(gen, dropped_qt, dropped_codes)
        return qt, codes

    def _log_truncation(self, gen: _StreamGeneration, dropped_qt: int, dropped_codes: int) -> None:
        now = time.monotonic()
        if now - gen.last_truncate_log < FAILURE_LOG_INTERVAL_SECONDS and gen.last_truncate_log:
            return
        gen.last_truncate_log = now
        logger.warning("行情热流计划超出上限,本拍丢弃 qt %s 个 / 基金代码 %s 个"
                       "(活跃需求优先保留,被丢的是种子尾部)", dropped_qt, dropped_codes)

    @staticmethod
    def _expire(registry: dict, now: float) -> None:
        for key in [k for k, ts in registry.items() if now - ts > DEMAND_TTL_SECONDS]:
            registry.pop(key, None)

    @staticmethod
    def _merge_bounded(demand: set, seed, limit: int):
        """`(计划集合, 被丢弃个数)`;**需求优先**,余量按字典序取种子(确定性)。"""
        if len(demand) >= limit:
            return frozenset(sorted(demand)[:limit]), len(demand) - limit
        extra = sorted(set(seed) - demand)
        room = limit - len(demand)
        return frozenset(demand | set(extra[:room])), max(0, len(extra) - room)

    @staticmethod
    def _build_seed():
        """遍历全部 owner store 取 `(锚 qt 集合, 基金代码集合, 要不要 FX)`。

        纯读、零网络;只在旁路线程里跑(它要短暂拿 `CACHE_LOCK`)。
        - funds 走 `load_funds_raw_with_status`(不 Decimal 化 / 不迁移 / **绝不写盘**),
          背景线程不该有任何把盘上数据改写的可能;
        - 代码过 `is_simple_fund_code`、锚过 `is_valid_anchor` —— 两个都是全库既有真源。
          盘上 `funds.json` / cache 是可手改 JSON,脏值会被直接拼进第三方 URL;
        - FX 覆盖主锚、海外影子与已开启的持仓穿透白名单；策略缺失仍保守预热。
        """
        from core.user_store import iter_user_stores
        # 运行期延迟导入，复用监控端的展示集合和纯读影子选择；不创建引擎或运行估值。
        from core.engine.monitor import LiveMonitorEngine, _HOLDING_SHADOW_WHITELIST
        from core.valuation import shadow as shadow_helper

        codes: set[str] = set()
        owner_funds = []
        for store in iter_user_stores():
            rows, _status = store.load_funds_raw_with_status()
            owner_codes = set()
            for row in rows or []:
                if isinstance(row, dict) and is_simple_fund_code(row.get("code")):
                    codes.add(row["code"])
                    owner_codes.add(row.get("code"))
            if owner_codes:
                owner_funds.append([{"code": code} for code in sorted(owner_codes)])
        qt: set[str] = set(MARKET_PROBES.values())
        fx_needed = False
        if codes:
            qt.update(LiveMonitorEngine._DISPLAY_QT)


            with cache_read_scope(tuple(sorted(codes))):
                cache = load_cache_readonly()
            _switches, _choices, display_qt = LiveMonitorEngine.display_quote_plan(codes, cache)
            qt.update(display_qt)
            for code in codes:
                strat = cache_schema.entry_of(cache, code).get("strategy")
                if not isinstance(strat, dict):
                    # 与 _portfolio_needs_fx 同款保守判据:strategy 未初始化时可能是海外基金。
                    fx_needed = True
                    continue
                if strat.get("algo_id") == "BOND":
                    continue
                anchor = strat.get("anchor")
                if is_valid_anchor(anchor):
                    qt.add(anchor)
                    if anchor in _ANCHOR_CURRENCY:
                        fx_needed = True
            # 需求登记 15 分钟后会过期；种子须覆盖首页影子报价，且预算仍按用户独立计算。
            for funds in owner_funds:
                shadows = LiveMonitorEngine._collect_shadow_candidates(funds, cache)
                for candidates in shadows.values():
                    for anchor in candidates:
                        if is_valid_anchor(anchor):
                            qt.add(anchor)
                            if anchor in _ANCHOR_CURRENCY:
                                fx_needed = True
            # 篮子尚未拉到时也先保温汇率；不在种子线程抓篮子或运行持仓估值。
            if shadow_helper.model_shadow_enabled() and codes & _HOLDING_SHADOW_WHITELIST:
                fx_needed = True
        return frozenset(qt), frozenset(codes), fx_needed

    # ── 请求侧接缝 ────────────────────────────────────────────────────
    def register_demand(self, qt_codes, fund_codes) -> None:
        now = time.monotonic()
        with self._plan_lock:
            for qt in qt_codes or ():
                if is_valid_anchor(qt):
                    self._demand_qt[qt] = now
            for code in fund_codes or ():
                if isinstance(code, str) and code:
                    self._demand_codes[code] = now

    def note_fx_needed(self, needed: bool) -> None:
        """沿用 monitor 侧既有的 FX 需求判据,不在本模块另抄一份(补充种子判据)。"""
        if needed:
            self._fx_needed_ts = time.monotonic()

    def current(self) -> QuoteSnapshot | None:
        with self._publish_lock:
            return self._snapshot

    def acquire_partial(self, qt_codes, fund_codes):
        """请求侧取数:登记需求 + 返回 ``(当前快照的 scope 投影, 发布身份, 未覆盖的行情代码)``;
        热流没在跑或尚无快照时返回 ``None``(调用方逐字走 inline 真抓路径)。

        ``covered_qt`` 表示上游批次已完成尝试，不等于一定有返回行。缺失集合必须据此
        计算，避免上游空返回在每个 monitor 请求里被重复补抓。``fund_codes`` 只用来登记需求。

        ☠ **必须以「线程在跑」为前提**:否则热流关停后,冷启动那一份 inline 快照会被
        无限期当成有效行情供下去 —— 那正是「把旧计算包装成 fresh」。
        """
        if not self.is_running():
            return None
        self.register_demand(qt_codes, fund_codes)
        snapshot = self.current()
        if snapshot is None:
            return None
        wanted_qt = frozenset(qt for qt in qt_codes or () if is_valid_anchor(qt))
        return (
            snapshot.view(wanted_qt),
            snapshot.meta(degraded=self._degraded_now(snapshot)),
            wanted_qt - snapshot.covered_qt,
        )

    def note_inline_round(self, prices, qt_codes, fund_codes) -> None:
        """本轮走了 inline 真抓时的**如实记账**:垫冷启动快照 + 登记身份。

        ☠ 关键 prices 腿空(上游不可达 / `get_prices` 把 `RequestException` 吞成 {})时:
        **既不垫快照、也不报 healthy**。初版两条都错了 —— 空结果被发布成 seq=1 的正常
        快照,身份还是 `degraded=false`,等于用一份没有行情的快照冒充「刚抓过」(P1-2)。
        """
        degraded = bool(qt_codes) and not prices
        if not degraded:
            self.publish_inline(prices, qt_codes, fund_codes)
        note_usage(inline_meta(degraded=degraded))

    def publish_inline(self, prices, qt_codes, fund_codes):
        """把一次 inline 真抓的结果也发布出去(**仅在热流在跑、且还没有任何快照时**)。

        用途只有冷启动:第一条请求自己抓完顺手把热流的第一份快照垫上,不用干等一拍。
        已有快照时**绝不覆盖** —— inline 的覆盖集合可能比热流计划小,覆盖过去反而会
        让后续请求判未覆盖、退回真抓。关键腿为空时同样不垫(见 `note_inline_round`)。
        """
        if not self.is_running():
            return None
        if qt_codes and not prices:
            return None
        with self._publish_lock:
            if self._snapshot is not None:
                return None
        return self._publish(
            prices=prices or {},
            qt_codes=qt_codes,
            fund_codes=fund_codes,
            cycle_ms=0.0,
            degraded=False,
            source="inline",
            only_if_empty=True,
        )

    def _publish(self, *, prices, qt_codes, fund_codes, cycle_ms, degraded, source,
                 only_if_empty=False):
        """先在锁外把整份快照构造好,再由 `_commit_publish` 在极短锁区内原子替换引用。

        ☠ **发布位有代身份**:上一代的轮次即使在 `stop()` 之后才收尾,也一律拒发
        (返回 None)—— 否则它会拿一份早已过时的行情盖掉新一代刚发布的快照,还顺手把
        `seq` 往前推一格,读侧看到的是「更新的序号 + 更旧的数据」(P1-1)。
        这里这次检查只是**便宜的早退**(拒掉的路径连快照都不用构造);**权威判定在
        `_commit_publish` 的锁区内**,构造快照这段耗时里发生的 stop / start 由它兜住。
        """
        gen = self._current_gen()
        if gen.closed or gen is not self._generation:
            return None
        payload = {
            # 逐行拷贝在锁外做:几十条 qt 的两级 dict 复制,不该进锁区。
            "prices": {k: dict(v) for k, v in prices.items() if isinstance(v, dict)},
            "covered_qt": frozenset(qt_codes),
            "covered_codes": frozenset(fund_codes),
            "published_wall": time.time(),
            "published_monotonic": time.monotonic(),
            "cycle_ms": cycle_ms,
            "degraded": degraded,
            "source": source,
            "period_ms": self._effective_period_ms(),
        }
        snapshot = self._commit_publish(gen, payload, only_if_empty=only_if_empty)
        if snapshot is not None:
            _notify_subscribers(snapshot)
        return snapshot

    def _commit_publish(self, gen: _StreamGeneration, payload: dict, *, only_if_empty=False):
        """发布的**线性化点**:代身份判定与「盖 seq + 换引用」在同一把锁下不可分割。

        ☠ 为什么不能只在 `_publish_lock` 里补一次检查(P1-A):`stop()` / `start()` 不碰
        那把锁,所以「检查代身份」与「代被换掉」之间照样能插进一次 stop + start ——
        旧代拿着 `gen is self._generation` 的**过期真值**进锁区提交,结果就是
        `{final_price: old, seq: 2, generation: 2}`:更新的序号配更旧的数据。
        真正管用的是让**关代(`mark_closed`)、代切换(`start` 里的 `_generation = gen`)
        与本方法**共享 `_lifecycle_lock`,于是三者在这把锁上有全序:

          - 若本次提交排在切代/关代**之前** → 它当时确实是现任,发布合法;
          - 若排在**之后** → 锁内看到 `gen.closed` 或 `gen is not self._generation`,
            当场拒发,`seq` 一格都不动。

        「先通过检查、后越过切代提交」这条交错被锁本身排除,不再依赖时序运气。
        锁序恒为 `_lifecycle_lock` → `_publish_lock`(全库唯一嵌套方向,无环);读侧
        `current()` 只取 `_publish_lock`,不会被生命周期操作挡住。区间内只有 `seq`
        自增 + 一次对象构造 + 一次引用赋值,无网络、无文件 IO。
        """
        with self._lifecycle_lock:
            if gen.closed or gen is not self._generation:
                return None
            with self._publish_lock:
                if only_if_empty and self._snapshot is not None:
                    return None
                self._seq += 1
                snapshot = QuoteSnapshot(seq=self._seq, **payload)
                self._snapshot = snapshot
                return snapshot

    def stats(self) -> dict:
        """全部可观察量。**只有计数**,没有代码 / 行情值 / 用户信息 —— 直接进日志。

        怎么读:
          `attempts` = 走到的网格点数;应 ≈ 运行秒数 / 5(差额就是 `overruns`)。
          `attempts == dispatched + skipped + idle_skipped`;`skipped` 长期非零 = 上游慢到
          吃不下节拍;`idle_skipped` 只在 `session_active=False`(全市场休市降频)期间增长。
          `published` = 真发布的快照数;`failures` 是**本代**累计,
          `consecutive_failures` 成功即归零(两者语义不同,别再混用)。
          `price_submitted` = 池里**还没跑完**的任务数
          (running + queued),长期贴着 `price_limit` = 上游卡死、本代已在按硬顶拒新提交。
          `generation` = 第几代(`stop()` + `start()` 各推进一格);计数随代重开,
          不跨代累加 —— 重启后的 `attempts` 该重新对应「本代运行秒数 / 5」。
        """
        snapshot = self.current()
        gen = self._generation
        with self._plan_lock:
            plan_qt = len(set(self._demand_qt) | set(self._seed_qt))
            plan_codes = len(set(self._demand_codes) | set(self._seed_codes))
        return {
            "running": self.is_running(),
            "generation": gen.index,
            # 休市降频当下是否生效(True = 盘中全速)。`idle_skipped` 只在 False 期间增长。
            "session_active": self._in_session(),
            **gen.counters.snapshot(),
            "inflight": gen.round_inflight,
            "price_submitted": gen.price_admission.in_use(),
            "price_limit": gen.price_admission.limit,
            "seq": snapshot.seq if snapshot else 0,
            # 并集,不是两边相加 —— 需求登记与种子高度重叠,相加会把计划规模报大一倍。
            "plan_qt": plan_qt,
            "plan_codes": plan_codes,
        }


# 进程级单例(与 CACHE_LOCK / READ_CACHE 同一「单 worker」假设)。只有它接真实交易时段探针。
STREAM = QuoteStream(session_probe=session_active)


def start() -> bool:
    return STREAM.start()


def stop(timeout: float = 5.0) -> None:
    STREAM.stop(timeout=timeout)


def acquire_partial(qt_codes, fund_codes):
    return STREAM.acquire_partial(qt_codes, fund_codes)


def note_inline_round(prices, qt_codes, fund_codes) -> None:
    STREAM.note_inline_round(prices, qt_codes, fund_codes)


def note_fx_needed(needed: bool) -> None:
    STREAM.note_fx_needed(needed)
