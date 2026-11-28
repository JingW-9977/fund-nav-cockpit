"""把一轮完整周期的**全部估值输入**交给读侧(v1.13.0 首页「永不重建」阶段 A),与 `core.cache_view_capture` 同款接缝。

状态机要在「同一基底」上只换行情重算,就必须拿到周期当时用的 fund_list / 计算视图 / 行情 / 债基均值 /
FX / 轮上下文(篮子 / 影子视图、已知官净日期、所需 qt)等;`run_monitor` 的返回元组被几十处测试按四元组打桩,
不能加元素,所以沿用 ContextVar sink:web 侧 `with capture_cycle_inputs() as captured: engine.run_monitor(...)`,
core 侧 `_run_monitor` 在已提交的那条路径上 `publish_cycle_inputs({...})`。无 sink(cron / 脚本 / 单测直调)时零行为。
"""
from contextlib import contextmanager
from contextvars import ContextVar

_SINK = ContextVar("fc_cycle_inputs", default=None)


@contextmanager
def capture_cycle_inputs():
    """每轮独立容器;其他线程的账户轮次不会串入。结果在 `captured["inputs"]`(未发布时缺键)。"""
    result = {}
    token = _SINK.set(result)
    try:
        yield result
    finally:
        _SINK.reset(token)


def publish_cycle_inputs(inputs: dict) -> None:
    """只在周期**已提交**(估值缓存落盘成功)时发布;消费方复用前须自行深拷贝可变视图。"""
    sink = _SINK.get()
    if sink is not None:
        sink["inputs"] = inputs
