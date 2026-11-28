"""core 侧阶段计时的**可选 sink**(v1.9.44 第二批)。

为什么要有这个模块:`core/engine/monitor.py` 的主链才是首屏尾延迟的真正去处
(抓行情 / FX / 黄金 / 结算 / 全基金估值 / 落盘),但**依赖方向单向 `web → core`**,
core 绝不能 import `web.observability`。于是把「记一个阶段耗时」抽象成一个
`(name, duration_ms)` 回调,由 web 侧在请求范围内绑进来:

    # web/services/monitor_service.py
    with stage_timing.stage_sink(record_stage):
        engine.run_monitor(fund_list, store=store)

    # core/engine/monitor.py
    with stage_timing.stage("monitor_fx"):
        fx_rates = fetch_fx_rates()

三条不变量:

1. **无 sink 时零业务影响** —— cron / 脚本 / 单测直调 `run_monitor` 时
   `_stage_sink` 为 None,`record_stage` 立刻返回 False,不记录、不抛、不改任何返回值。
2. **sink 自身异常一律吞掉** —— 观测绝不能打断估值。回调抛什么都只让本次记录失败
   (返回 False),`stage()` 的 `finally` 也因此不会向外冒泡。
3. **阶段名由 core 侧代码写死** —— 本模块不做校验(校验在 web 侧的白名单),
   但调用方必须传字面量常量;禁止用基金代码等动态串拼阶段名,否则 web 侧
   `_STAGE_NAME_RE` 会把它们整批丢弃,还会把有界的槽位吃光。

线程语义与 `web/observability.py` 同款:sink 挂在 ContextVar 上,由**调用 run_monitor
的那个线程**绑定并在同一线程内消费。`_fetch_all_data` 的线程池 worker 拿不到这个
ContextVar —— 这是**有意的**:池内 worker 的耗时应该由提交方那一段等待时间体现
(`monitor_fetch_data`),而不是每个 worker 各记一条(那会变成 per-code 动态阶段)。
"""
import time
from contextlib import contextmanager
from contextvars import ContextVar

# 值是 `(name: str, duration_ms: float) -> None` 的可调用对象;None = 本 context 不观测。
_stage_sink: ContextVar = ContextVar("fc_core_stage_sink", default=None)


def bind_stage_sink(sink):
    """把阶段 sink 绑到当前 context;返回 token 供 `unbind_stage_sink` 还原。

    非 callable(含 None)一律绑成 None —— 宁可不观测,也不在热路径上抛 TypeError。
    """
    return _stage_sink.set(sink if callable(sink) else None)


def unbind_stage_sink(token) -> None:
    try:
        _stage_sink.reset(token)
    except ValueError:
        # 跨 context reset(纯防御:正常路径恒在同一 context set/reset)
        _stage_sink.set(None)


@contextmanager
def stage_sink(sink):
    """`with stage_sink(record_stage): engine.run_monitor(...)` —— 绑定作用域内的 sink。"""
    token = bind_stage_sink(sink)
    try:
        yield
    finally:
        unbind_stage_sink(token)


def current_stage_sink():
    return _stage_sink.get()


def record_stage(name, duration_ms) -> bool:
    """记一个阶段耗时;返回「这条阶段真的被记下了吗」。

    四个分支,**sink 的显式 False 会原样传播**:
    - 无 sink(cron / 脚本 / 单测直调)→ False;
    - sink 抛异常 → False(异常吞在这里,观测绝不能打断估值);
    - sink 显式返回 False → False;
    - 其余正常返回(含 None / True)→ True。

    第三条是有意的:web 侧 `record_stage` 在「没有当前 HTTP 请求」或「阶段名非法 /
    耗时非有限 / 槽位已满」时正是返回 False —— 那条阶段确实没被记下,所以这里必须跟着
    返回 False;若改成返回 True,调用方与测试就会读到一个假的「记上了」。
    返回值只作诊断用,不影响任何估值分支。
    """
    sink = _stage_sink.get()
    if sink is None:
        return False
    try:
        outcome = sink(name, duration_ms)
    except Exception:      # noqa: BLE001 — 观测绝不能打断估值主链
        return False
    return outcome is not False


@contextmanager
def stage(name, *, cpu_name=None):
    """`with stage_timing.stage("monitor_fx"):` —— 退出时把墙钟耗时交给 sink。

    异常路径也记(`finally`),这样「抓 FX 抛异常之前卡了多久」不会消失。
    可选 cpu_name 同样须为字面量；记录当前线程 CPU 耗时，与墙钟区间不可相加。
    """
    if _stage_sink.get() is None:
        yield
        return
    started = time.perf_counter()
    # 线程 CPU 时间不包含其他请求/行情线程，避免把进程 CPU 总量误归到本阶段。
    cpu_started = time.thread_time() if cpu_name is not None else None
    try:
        yield
    finally:
        wall_ms = (time.perf_counter() - started) * 1000
        cpu_ms = (time.thread_time() - cpu_started) * 1000 if cpu_started is not None else None
        # 两个时钟先取齐，避免把 sink 自身的记录开销计入当前阶段 CPU。
        record_stage(name, wall_ms)
        if cpu_ms is not None:
            record_stage(cpu_name, cpu_ms)
