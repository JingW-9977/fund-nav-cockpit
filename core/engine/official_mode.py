"""官净流模式开关(阶段 C 写权批次 W1)。

`FC_OFFICIAL_STREAM`:`0` / 缺省 = 关;`shadow` = 只读影子;`1` = 写权(官净流负责官方净值、入账账本、到期结算与
误差配对,完整周期让出这三步)。其它值按关闭并 WARNING 一次。

模式在进程启动时由环境变量决定、运行中不变(切换只随受控重启)。主服务与构建子进程继承同一环境,所以两边对
「谁是写者」的判断一致:写权模式下完整周期(无论跑在主进程还是构建子进程)都不做这三步;官净流只在主进程运行。
本模块只依赖标准库,供 `core.engine.monitor` 与 `core.engine.official_stream` 共用,避免循环导入。
"""
from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

MODE_ENV = "FC_OFFICIAL_STREAM"
BUILD_ROLE_ENV = "FC_BUILD_PROCESS_ROLE"
MODE_OFF = "0"
MODE_SHADOW = "shadow"
MODE_WRITE = "1"

_warn_lock = threading.Lock()
_unknown_warned = False


def mode() -> str:
    """当前生效模式:`"0"`(关)、`"shadow"` 或 `"1"`(写权)。未知值按关闭并 WARNING 一次。"""
    global _unknown_warned
    raw = os.environ.get(MODE_ENV, MODE_OFF)
    if raw in (MODE_SHADOW, MODE_WRITE):
        return raw
    if raw not in (MODE_OFF, ""):
        with _warn_lock:
            if not _unknown_warned:
                _unknown_warned = True
                logger.warning("FC_OFFICIAL_STREAM=%r 未识别,按关闭处理(影子用 shadow,写权用 1)", raw[:32])
    return MODE_OFF


def write_mode() -> bool:
    """写权模式:完整周期让出官净入账、到期结算与误差配对(W4)。"""
    return mode() == MODE_WRITE


def is_builder() -> bool:
    """与 `web.services.build_process.is_builder()` 同判据(core 侧自带,避免 core → web 反向依赖)。"""
    return os.environ.get(BUILD_ROLE_ENV) == "builder"
