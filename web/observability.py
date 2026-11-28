"""服务端可观测性(第一批:不改业务计算与响应 JSON 结构)。

本模块只提供**观测设施**,不参与任何估值 / 金额 / 展示口径:

- 每个 HTTP 请求分配一个安全 request ID;入站 `X-Request-ID` 只有通过白名单校验才沿用,
  否则丢弃并自生成(绝不截断后复用),响应统一回写 `X-Request-ID`。
- 阶段耗时挂在 contextvar 里的 `RequestObservation` 上,出参走 `Server-Timing` 响应头。
  **`Server-Timing` 只承载真实耗时**;缓存年龄这类「不是本次处理时长」的数值走下面的
  数值元数据通道(`add_metric`),不占阶段槽、不进 `Server-Timing`。
- 每请求一条结构化日志:**只含**规范化 route(路由模板,不是原始 path)、method、status、
  总耗时、阶段耗时、数值元数据与 monitor cache 状态 —— 不含 query string、path 参数、
  用户名、Cookie、IP。
- route / cache_state / route×cache_state 三个维度的 p50/p95/p99 在进程内滚动统计:线程安全、
  有界(样本窗口 + series 数量双重上限)、节流输出。**不开放任何 metrics 接口**,只能看日志。

★ contextvar 跨线程传播(async middleware → sync route):
中间件是**纯 ASGI**(不是 `BaseHTTPMiddleware`),contextvar 在同一个 task 里 set;FastAPI 的
sync route 由 `anyio.to_thread.run_sync` 用 `copy_context()` 拷贝上下文后在工作线程里执行,
拷的是**引用**,所以 service 层 `record_stage()` 写进去的东西中间件看得见。反过来在工作线程里
`ContextVar.set()` **不会**回传给中间件 —— 因此所有状态一律挂在这个可变对象上,并由对象内的
锁保证多线程写入安全,不依赖 contextvar 的赋值回传。

失败姿态:观测代码永远不能打断请求。所有写入路径对非法输入静默丢弃(计入 `dropped`),
不抛异常。
"""
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger("fund_cockpit.obs")

# 入站 request ID 白名单:可打印 ASCII 子集 + 长度 8~64。挡三类输入 ——
# CRLF(响应头 / 日志行分割)、超长值(撑爆日志)、任意文本(把敏感串塞进日志)。
_INBOUND_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{8,64}")
# 阶段名必须是代码里写死的小写标识符;外部输入永远进不来,这条是防「把动态串当阶段名」。
# 数值元数据(`add_metric`)复用同一张白名单 —— 同样只允许代码里写死的标识符。
_STAGE_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
# 规范化 route 只接受路由模板形状(含 `/{full_path:path}` 这种参数占位)。
# ★ 静态挂载折叠出的 `/assets/*` / `/static/*` **不在**这张表里(`*` 不是合法字符)——
#   它们由下面的 `_STATIC_ROUTE_LABELS` 白名单单独放行,见 `is_safe_route`。
_ROUTE_RE = re.compile(r"[A-Za-z0-9/_.:{}-]{1,128}")
_METHOD_RE = re.compile(r"[A-Z]{1,16}")

# 单请求最多记 _MAX_STAGES 个不同阶段(同名累加不占新槽),防 Server-Timing 头无界增长。
#
# 存储细分使用固定名称，同名按基金累加；日志容量与响应头容量分别限制。
# AST 回归同时扫描阶段位置参数与 cpu_name，禁止动态名字、验证容量。
_MAX_STAGES = 128
# 响应头最多展示 72 个阶段，优先保留非存储细分阶段；完整细分保留在日志中。
_MAX_SERVER_TIMING_STAGES = 72
# 单请求最多记 _MAX_METRICS 个不同数值元数据(同名取 max,不占新槽),防日志行无界增长。
_MAX_METRICS = 8
# 分位数样本窗口(每 series 保留最近 N 条)与 series 数量上限 —— 两条都是硬上限,
# 超出即丢弃并计数,绝不让观测数据把进程内存吃掉。
_SAMPLE_WINDOW = 512
# _MAX_SERIES 按真实基数留余量,不是拍脑袋:route 维 = 应用路由模板数(实测 46,2026-10 清理
# 孤儿端点后)+ `/assets/*` + `/static/*` + `unmatched` ≈ 49;cache_state 维恒 3;route×cache_state 维只对**碰过
# monitor** 的路由产生(dashboard / valuation / portfolio / positions 导出 /
# internal 刷新等,十余条),≤ 3 × 该子集。三维合计的现实上界在 90 上下,192 留了一倍余量,
# 同时仍是硬顶:超出即整条丢弃并计数(`dropped_series`)。
# 内存上界 = 192 × 512 个 float ≈ 9.8 万样本(约 3MB 量级),可接受。
_MAX_SERIES = 192

_STATIC_ROUTE_PREFIXES = ("/assets/", "/static/")
# 静态挂载的折叠标签是**闭集**(两个字面量),不是「以 /assets/ 开头就放行」——
# 后者等于把原始文件名放进日志。写成 frozenset 是为了让 `is_safe_route` 与
# `finish_observation` 的日志分级共用同一份判据。
_STATIC_ROUTE_LABELS = frozenset(prefix + "*" for prefix in _STATIC_ROUTE_PREFIXES)
_UNMATCHED_ROUTE = "unmatched"

# monitor 缓存三态 —— 按**终局**判定,不是按「出现过什么」:
#   跑过 run_monitor            → miss  (这条请求自己付了抓行情的钱)
#   等锁期间被别人刷好          → waited(自己没抓,但排过队)
#   快速路径直接命中            → hit
#   只有 monitor_cache_miss 兜底 → miss  (未命中却没跑到 run_monitor,例如中途异常)
# 顺序即优先级,命中第一条即返回。
_CACHE_STATE_STAGES = (
    ("monitor_run", "miss"),
    ("monitor_cache_waited", "waited"),
    ("monitor_cache_hit", "hit"),
    ("monitor_cache_miss", "miss"),
)
CACHE_STATE_NONE = "none"


def _summary_interval_from_env(default: float = 300.0) -> float:
    raw = os.environ.get("FC_OBS_SUMMARY_INTERVAL_S")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# 分位数摘要日志的最小间隔(秒)。模块属性而非常量引用:测试直接改它即可。
_SUMMARY_INTERVAL_S = _summary_interval_from_env()


def _finite_ms(value):
    """把耗时归一成有限 float;非数值 / NaN / inf 一律返回 None(丢弃该样本)。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out


def new_request_id() -> str:
    """自生成 request ID:16 位十六进制(64 bit),无业务含义、不可反推用户。"""
    return secrets.token_hex(8)


def sanitize_request_id(value) -> str | None:
    """入站 `X-Request-ID` 的白名单校验;不合规返回 None(调用方应改用自生成 ID)。"""
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return None
    if not isinstance(value, str):
        return None
    # 不做 strip:白名单里本就没有空白字符,「先剪掉再放行」等于给 `abc12345\n` 这类
    # 输入开后门 —— 一律整串校验,不合规就换自生成 ID。
    if not _INBOUND_REQUEST_ID_RE.fullmatch(value):
        return None
    return value


def sanitize_method(value) -> str:
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return "OTHER"
    if isinstance(value, str) and _METHOD_RE.fullmatch(value):
        return value
    return "OTHER"


class RequestObservation:
    """单个请求的观测状态:request ID + 阶段耗时累加器 + 数值元数据。

    多线程可见性:实例在 async 中间件里创建,sync route 通过拷贝的 context 拿到**同一个**
    对象,故所有写入走内部锁。读取(`stages_snapshot` / `server_timing`)也在锁内取快照。

    **阶段(stage)与数值元数据(metric)是两条互不混用的通道**:
    - stage = 本次请求真实花掉的墙钟耗时,同名累加,进 `Server-Timing`;
    - metric = 与本次处理时长无关的有界数值(如缓存年龄),同名取 **max**,只进结构化日志。
    """

    __slots__ = ("request_id", "method", "_lock", "_stages", "_order",
                 "_metrics", "_metrics_order", "_dropped")

    def __init__(self, request_id: str, method: str = "OTHER"):
        self.request_id = request_id
        self.method = method
        self._lock = threading.Lock()
        self._stages: dict[str, list] = {}   # name -> [total_ms, count]
        self._order: list[str] = []
        self._metrics: dict[str, float] = {}   # name -> max value
        self._metrics_order: list[str] = []
        self._dropped = 0

    def add_stage(self, name, duration_ms) -> bool:
        """累加一个阶段耗时;非法阶段名 / 非有限耗时 / 超出上限一律丢弃并计数。"""
        if not isinstance(name, str) or not _STAGE_NAME_RE.fullmatch(name):
            with self._lock:
                self._dropped += 1
            return False
        value = _finite_ms(duration_ms)
        if value is None or value < 0:
            with self._lock:
                self._dropped += 1
            return False
        with self._lock:
            slot = self._stages.get(name)
            if slot is None:
                if len(self._stages) >= _MAX_STAGES:
                    self._dropped += 1
                    return False
                slot = [0.0, 0]
                self._stages[name] = slot
                self._order.append(name)
            slot[0] += value
            slot[1] += 1
            return True

    def merge_stage(self, name, total_ms, count) -> bool:
        """并入另一进程(进程隔离 builder)记下的同名阶段：累计耗时与次数原样相加，校验同 add_stage。"""
        if not isinstance(name, str) or not _STAGE_NAME_RE.fullmatch(name):
            with self._lock:
                self._dropped += 1
            return False
        value = _finite_ms(total_ms)
        if value is None or value < 0 or not isinstance(count, int) or isinstance(count, bool) or count < 1:
            with self._lock:
                self._dropped += 1
            return False
        with self._lock:
            slot = self._stages.get(name)
            if slot is None:
                if len(self._stages) >= _MAX_STAGES:
                    self._dropped += 1
                    return False
                slot = [0.0, 0]
                self._stages[name] = slot
                self._order.append(name)
            slot[0] += value
            slot[1] += count
            return True

    def add_metric(self, name, value) -> bool:
        """记一个数值元数据(**不是耗时**,不进 `Server-Timing`)。

        口径:**同一请求内多次写同名 metric 取 max**。`/api/dashboard` 一次请求会两次读
        monitor 缓存(valuation 段 + positions 段),两次的 `monitor_cache_age_ms` 不同;
        取 max = 本次响应所依据数据的**最大陈旧度**,是排障时真正想知道的那个数
        (取 latest 会被最后一次读掩盖掉更旧的那次)。求和/求平均在这里都没有物理意义,
        因为缓存年龄不可加。

        非法名 / 非有限值 / 负值 / 超出 `_MAX_METRICS` 槽位一律丢弃并计入 `dropped`。
        """
        if not isinstance(name, str) or not _STAGE_NAME_RE.fullmatch(name):
            with self._lock:
                self._dropped += 1
            return False
        numeric = _finite_ms(value)
        if numeric is None or numeric < 0:
            with self._lock:
                self._dropped += 1
            return False
        with self._lock:
            if name not in self._metrics:
                if len(self._metrics) >= _MAX_METRICS:
                    self._dropped += 1
                    return False
                self._metrics[name] = numeric
                self._metrics_order.append(name)
            else:
                self._metrics[name] = max(self._metrics[name], numeric)
            return True

    def stages_snapshot(self) -> list[tuple[str, float, int]]:
        with self._lock:
            return [(name, self._stages[name][0], self._stages[name][1]) for name in self._order]

    def metrics_snapshot(self) -> list[tuple[str, float]]:
        with self._lock:
            return [(name, self._metrics[name]) for name in self._metrics_order]

    @property
    def dropped(self) -> int:
        """**两条通道合计**的丢弃数(stage + metric),不是只数阶段。

        结构化日志里对应字段名为 `dropped_observations`;两条通道共用一个计数器是有意的 ——
        它只是「本次请求有观测数据没记上」的健康信号,不需要按通道拆分。
        """
        with self._lock:
            return self._dropped

    def cache_state(self) -> str:
        """本请求的 monitor 缓存终局:miss / waited / hit / none(压根没走 monitor)。

        判定顺序见 `_CACHE_STATE_STAGES` —— 跑过 `monitor_run` 恒判 miss(自己付了抓行情的钱),
        其次才是 waited / hit;只有兜底态才用 `monitor_cache_miss`。
        """
        with self._lock:
            present = set(self._stages)
        for stage_name, state in _CACHE_STATE_STAGES:
            if stage_name in present:
                return state
        return CACHE_STATE_NONE

    def server_timing(self, total_ms) -> str:
        """生成 `Server-Timing` 头值；非存储细分阶段优先，组内按首次出现顺序，total 最后。

        ★ 只出 stage —— `Server-Timing` 的 `dur` 语义是「服务端这一段花了多久」,把缓存年龄
        之类的非耗时数值塞进来会被浏览器 DevTools 当耗时画进瀑布图,读者会误以为服务器
        在那儿卡了几秒。这类数值走 `metrics_snapshot()` 只进日志。
        """
        stages = self.stages_snapshot()
        # 子阶段先退出、先入列，不能让大量存储细分挤掉 monitor_run 等外层诊断。
        primary = [item for item in stages if not item[0].startswith(("qcache_", "ledger_v3_"))]
        storage = [item for item in stages if item[0].startswith(("qcache_", "ledger_v3_"))]
        parts = [f"{name};dur={round(total, 1)}"
                 for name, total, _n in (primary + storage)[:_MAX_SERVER_TIMING_STAGES]]
        value = _finite_ms(total_ms)
        if value is not None and value >= 0:
            parts.append(f"total;dur={round(value, 1)}")
        return ", ".join(parts)


_current_observation: ContextVar = ContextVar("fc_request_observation", default=None)


def start_observation(method=None, inbound_request_id=None) -> RequestObservation:
    request_id = sanitize_request_id(inbound_request_id) or new_request_id()
    return RequestObservation(request_id=request_id, method=sanitize_method(method))


def bind_observation(obs: RequestObservation):
    return _current_observation.set(obs)


def unbind_observation(token) -> None:
    try:
        _current_observation.reset(token)
    except ValueError:
        # 不同 context 里 reset(纯防御:中间件恒在同一 task 里 set/reset)
        _current_observation.set(None)


def current_observation():
    return _current_observation.get()


def record_stage(name, duration_ms) -> bool:
    """记一个阶段耗时。没有当前请求(cron / 脚本 / 测试直调)时静默 no-op。"""
    obs = _current_observation.get()
    if obs is None:
        return False
    return obs.add_stage(name, duration_ms)


def merge_remote(snapshot) -> None:
    """把另一进程(进程隔离 builder)回传的 `{"stages": [(名, 累计 ms, 次数)], "metrics": [(名, 值)]}`
    并入当前请求 / 构建的观测；名称仍逐个过 `_STAGE_NAME_RE` 与槽位上限。没有当前观测时 no-op。"""
    obs = _current_observation.get()
    if obs is None or not isinstance(snapshot, dict):
        return
    for name, total, count in snapshot.get("stages", ()):
        obs.merge_stage(name, total, count)
    for name, value in snapshot.get("metrics", ()):
        obs.add_metric(name, value)


def record_metric(name, value) -> bool:
    """记一个数值元数据(非耗时,同名取 max)。没有当前请求时静默 no-op。"""
    obs = _current_observation.get()
    if obs is None:
        return False
    return obs.add_metric(name, value)


@contextmanager
def stage(name):
    """`with stage("monitor_run"):` —— 退出时把墙钟耗时累加进当前请求(异常路径也记)。"""
    started = time.perf_counter()
    try:
        yield
    finally:
        record_stage(name, (time.perf_counter() - started) * 1000)


def elapsed_ms(started: float) -> float:
    """`time.perf_counter()` 起点 → 毫秒(1 位小数,恒为 float,非负)。

    ★ 只给**响应 JSON 字段**用(`server_elapsed_ms` 的既有 1 位小数契约)。
    阶段耗时一律走 `stage_elapsed_ms` —— 见下面那条注释。
    """
    return round(max(0.0, (time.perf_counter() - started) * 1000), 1)


def stage_elapsed_ms(started: float) -> float:
    """`time.perf_counter()` 起点 → 毫秒,**不取整**(阶段耗时专用,恒为有限非负 float)。

    ★ 阶段耗时绝不能先按 0.1ms 取整再交给 `record_stage`:
      1. 取整会**双向**破坏「外层阶段 ≥ 它包住的任一内层阶段」这条真实不变量 ——
         外层向下舍(0.04ms → 0.0)、内层向上舍(0.06ms → 0.1),两边一凑,外层就可能
         小于内层,读日志的人会以为计时串了段;
      2. 同名累加的阶段(如 `monitor_estimate`;v1.12.62 前还有分四次记的 `valuation_todo`)每次都取整,亚 0.05ms 的分片
         恒变 0.0,累加出来等于白记。
    出参侧才 round:`server_timing()` 与结构化日志各自 `round(..., 1)`,而 `round` 单调,
    所以原始值保住的序关系在出参后依然成立。
    """
    return max(0.0, (time.perf_counter() - started) * 1000)


def is_safe_route(value) -> bool:
    """route 标签白名单:路由模板形状,或静态挂载的两个折叠标签。

    ★ 这是 route 的**唯一判据**,`normalize_route`(生产侧)与 `finish_observation`
    (消费侧)共用它 —— 两边各写一套的下场是:`normalize_route` 折叠出的 `/assets/*`
    过不了消费侧的 `_ROUTE_RE`(`*` 不在字符集里),静态请求被二次降成 `unmatched`,
    连带日志分级从 DEBUG 变回 INFO(v1.9.44 第三批 review 实测)。
    仍然安全有界:静态侧只认两个**字面量**标签,不接受任何原始 path / query。
    """
    if not isinstance(value, str):
        return False
    return value in _STATIC_ROUTE_LABELS or bool(_ROUTE_RE.fullmatch(value))


def normalize_route(scope) -> str:
    """把请求归一成**有界基数**的 route 标签。

    优先取 FastAPI 路由模板(`scope["route"].path`,如 `/api/dashboard`、`/{full_path:path}`)——
    路由在中间件 `await self.app(...)` 期间由 router `scope.update(child_scope)` 写回同一个
    scope dict,故响应阶段读得到。静态挂载(StaticFiles)没有 route 对象,按前缀折叠成
    `/assets/*` / `/static/*`;都不命中则 `unmatched`。**任何情况下都不回显原始 path/query。**
    """
    if not isinstance(scope, dict):
        return _UNMATCHED_ROUTE
    path = getattr(scope.get("route"), "path", None)
    if isinstance(path, str) and _ROUTE_RE.fullmatch(path):
        return path
    raw = scope.get("path")
    if isinstance(raw, str):
        for prefix in _STATIC_ROUTE_PREFIXES:
            if raw.startswith(prefix):
                return prefix + "*"
    return _UNMATCHED_ROUTE


def _percentile(sorted_values: list[float], q: float) -> float:
    """最近秩(nearest-rank)分位数:q=0.5/0.95/0.99,样本已升序。"""
    n = len(sorted_values)
    idx = min(n - 1, max(0, math.ceil(q * n) - 1))
    return sorted_values[idx]


class LatencyRegistry:
    """线程安全 + 有界的滚动延迟统计(每 series 一个定长窗口)。

    有界体现在两层:单 series 最多 `window` 条样本(超出丢最旧),series 总数最多
    `max_series`(超出的新 key 整个丢弃并计数)—— 即便 route 规范化哪天失效,内存也封顶。
    """

    def __init__(self, window: int = _SAMPLE_WINDOW, max_series: int = _MAX_SERIES):
        self._window = window
        self._max_series = max_series
        self._lock = threading.Lock()
        self._series: dict[str, list[float]] = {}
        self._cursor: dict[str, int] = {}
        self._dropped = 0

    def observe(self, key, duration_ms) -> bool:
        if not isinstance(key, str) or not key:
            return False
        value = _finite_ms(duration_ms)
        if value is None or value < 0:
            return False
        with self._lock:
            samples = self._series.get(key)
            if samples is None:
                if len(self._series) >= self._max_series:
                    self._dropped += 1
                    return False
                samples = []
                self._series[key] = samples
                self._cursor[key] = 0
            if len(samples) < self._window:
                samples.append(value)
            else:
                # 定长环形覆盖:不用 deque 是为了 percentiles 直接切片拷贝、逻辑一眼可读。
                pos = self._cursor[key] % self._window
                samples[pos] = value
                self._cursor[key] = (pos + 1) % self._window
            return True

    def percentiles(self, key) -> dict | None:
        with self._lock:
            samples = self._series.get(key)
            values = sorted(samples) if samples else None
        if not values:
            return None
        return {
            "n": len(values),
            "p50": round(_percentile(values, 0.50), 1),
            "p95": round(_percentile(values, 0.95), 1),
            "p99": round(_percentile(values, 0.99), 1),
        }

    def snapshot(self) -> dict:
        with self._lock:
            keys = list(self._series)
        out = {}
        for key in keys:
            stats = self.percentiles(key)
            if stats is not None:
                out[key] = stats
        return out

    @property
    def dropped_series(self) -> int:
        with self._lock:
            return self._dropped

    def reset(self) -> None:
        with self._lock:
            self._series.clear()
            self._cursor.clear()
            self._dropped = 0


latency_registry = LatencyRegistry()

_summary_lock = threading.Lock()
_summary_last_emit = time.monotonic()


def maybe_log_latency_summary(now=None) -> bool:
    """节流输出分位数摘要;距上次不足 `_SUMMARY_INTERVAL_S` 秒即跳过。

    ★ **先判节流、再取快照**(codex round-1 P2)。`snapshot()` 要把每条 series 的整窗
    (最多 `_SAMPLE_WINDOW` 条)排序一遍,本函数挂在**每个请求**的收尾路径上 —— 老实现
    先 snapshot 再判节流,等于把这份排序开销加到了每一个请求头上(实测填满 32×512 样本后
    1000 次节流调用约 351ms,即 ~0.35ms/请求,还会随 `_MAX_SERIES` 提高而放大)。
    现在节流窗口内直接返回,一次排序都不做。

    ★ **并发到期只算一次**:窗口的抢占(`_summary_last_emit = stamp`)在锁内完成,
    同一到期时刻的其它线程会看到已经推进的水位而落回节流分支 —— 既不会重复计算快照,
    也不会重复输出日志。快照本身在锁外算,不把排序压在 `_summary_lock` 里阻塞其它请求。

    「没有样本时不消耗本轮窗口」的旧语义保留:抢到窗口后若发现快照为空,把水位**原样
    归还**(仅当期间没有别的线程再次推进过),下一次调用照样有机会输出。
    """
    global _summary_last_emit
    stamp = time.monotonic() if now is None else now
    with _summary_lock:
        if stamp - _summary_last_emit < _SUMMARY_INTERVAL_S:
            return False
        previous_emit = _summary_last_emit
        _summary_last_emit = stamp          # 抢占窗口:并发到期时只有第一个调用继续往下算
    snapshot = latency_registry.snapshot()
    if not snapshot:
        with _summary_lock:
            if _summary_last_emit == stamp:
                _summary_last_emit = previous_emit
        return False
    payload = {"series": snapshot}
    dropped = latency_registry.dropped_series
    if dropped:
        payload["dropped_series"] = dropped
    logger.info("obs.latency %s", json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return True


def finish_observation(obs: RequestObservation, route: str, status, duration_ms) -> str:
    """请求收尾:落分位数样本 + 一条结构化日志 + 节流摘要。返回本次 cache_state。

    日志字段是**白名单**:request_id / method / route / status / duration_ms / cache_state /
    stages / metrics(+ 丢弃计数)。原始 path、query、path 参数、用户名、Cookie、IP 一律不
    进来 —— 要按用户排障请对照审计日志,那边才是有意保留原始信息的地方。

    分位数落三个维度:`route:<模板>`(端点整体)、`cache_state:<态>`(缓存三态整体)、
    `route_cache:<模板>|<态>`(联合)。前两维各自被对方摊平 —— 只看 `route:/api/dashboard`
    不知道 hit / waited / miss 各自的 p95,只看 `cache_state:hit` 又混进了所有端点。
    联合维直接回答「dashboard 在 miss 时 p95 多少」,这正是第三批要不要动缓存行为的判据。
    key 里只有**路由模板**(`normalize_route` 已挡掉原始 path / query / path 参数值)。
    """
    cache_state = obs.cache_state()
    total = _finite_ms(duration_ms)
    total = round(max(0.0, total), 1) if total is not None else 0.0
    safe_route = route if is_safe_route(route) else _UNMATCHED_ROUTE
    try:
        safe_status = int(status)
    except (TypeError, ValueError):
        safe_status = 0
    latency_registry.observe(f"route:{safe_route}", total)
    if cache_state != CACHE_STATE_NONE:
        # 没走 monitor 的请求(静态资源 / 登录页)不进 cache_state 序列,免得把三态稀释成噪声;
        # 同理也不进联合序列 —— 联合 key 只对真正碰过 monitor 的路由产生,基数才有界。
        latency_registry.observe(f"cache_state:{cache_state}", total)
        latency_registry.observe(f"route_cache:{safe_route}|{cache_state}", total)
    payload = {
        "request_id": obs.request_id,
        "method": obs.method,
        "route": safe_route,
        "status": safe_status,
        "duration_ms": total,
        "cache_state": cache_state,
        "stages": {name: round(value, 1) for name, value, _n in obs.stages_snapshot()},
    }
    metrics = obs.metrics_snapshot()
    if metrics:
        # 数值元数据(如 monitor_cache_age_ms):同名多次写取 max,不是耗时,不进 Server-Timing。
        payload["metrics"] = {name: round(value, 1) for name, value in metrics}
    repeated = {name: n for name, _v, n in obs.stages_snapshot() if n > 1}
    if repeated:
        payload["stage_calls"] = repeated
    if obs.dropped:
        # 名字必须是通用的:`_dropped` 同时累计 stage 与 metric 两条通道的丢弃
        # (非法名 / 非有限值 / 负值 / 超槽位),写成 `dropped_stages` 会让排障者
        # 以为只有阶段被丢,把 metric 侧的丢弃误读成 0。
        payload["dropped_observations"] = obs.dropped
    # 静态资源一次冷开就是十几条,压到 DEBUG;业务请求留 INFO。
    # 判据是那两个折叠标签本身(闭集),不是前缀 —— 前缀写法会把将来可能出现的
    # `/static/{x}` 之类真实业务路由模板一起压掉。
    level = logging.DEBUG if safe_route in _STATIC_ROUTE_LABELS else logging.INFO
    logger.log(level, "obs.request %s", json.dumps(payload, ensure_ascii=False, sort_keys=True))
    maybe_log_latency_summary()
    return cache_state


def reset_observability_state() -> None:
    """测试钩子:清空分位数样本与节流窗口(生产不调用)。"""
    global _summary_last_emit
    latency_registry.reset()
    with _summary_lock:
        _summary_last_emit = time.monotonic()
