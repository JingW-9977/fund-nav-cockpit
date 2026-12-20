"""官净流写权模式的写后通知(W6;core → web 单向注入)。

官净流在一条官净事件的业务写入核实之后、**不持任何锁**时调 `publish()`;web 启动时 `subscribe()` 注册回调,
据此主动重建受影响账户的首页。回调必须很快返回(只登记、不做重活),异常被吞掉并计数,不影响官净流。
通知只是加快页面更新:页面读取路径本身按文件身份发现变化并重建,通知丢失、回调失败或服务刚重启都不会让旧结果
盖住新净值。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

KINDS = frozenset({"actual", "ledger", "settle", "pair"})


@dataclass(frozen=True)
class OfficialWritten:
    """一次已核实落盘的官净写入。

    - `owners`:受影响的账户(持有或自选这些基金的账户目录名)。
    - `codes`:涉及的基金代码。
    - `kinds`:本次实际写了哪些对象(`KINDS` 的子集)。
    - `funds_changed`:本次结算实际写了 funds.json 的账户(页面按硬变化处理)。
    - `nav_dates`:基金代码 → 官方净值日(YYYY-MM-DD)。
    - `at`:写入核实完成的墙钟时刻。
    """
    owners: frozenset
    codes: frozenset
    kinds: frozenset
    funds_changed: frozenset = frozenset()
    nav_dates: Mapping = field(default_factory=dict)
    at: float = 0.0


_lock = threading.Lock()
_subscribers: list[Callable[[OfficialWritten], None]] = []
_counters = {"published": 0, "callback_errors": 0}


def subscribe(callback: Callable[[OfficialWritten], None]) -> None:
    with _lock:
        if callback not in _subscribers:
            _subscribers.append(callback)


def unsubscribe(callback: Callable[[OfficialWritten], None]) -> None:
    with _lock:
        if callback in _subscribers:
            _subscribers.remove(callback)


def publish(event: OfficialWritten) -> None:
    """在锁外逐个调用订阅者;单个回调失败只计数和记日志。"""
    with _lock:
        callbacks = list(_subscribers)
        _counters["published"] += 1
    for callback in callbacks:
        try:
            callback(event)
        except Exception as exc:  # noqa: BLE001 — 通知只加快页面更新,失败不影响写入
            with _lock:
                _counters["callback_errors"] += 1
            logger.warning("官净写后通知回调失败: %s", exc)


def stats() -> dict:
    with _lock:
        return dict(_counters, subscribers=len(_subscribers))
