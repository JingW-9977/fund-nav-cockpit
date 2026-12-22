"""官净流接管在 web 侧的可见状态(P1-1 web 部分):启动结果 + /readyz 只读检查项。

写权模式(`FC_OFFICIAL_STREAM=1`)下完整周期让出官方净值入账、入账账本、到期结算与误差配对，只有官净流做这几步。
官净流起不来(持久待办读不出 / 损坏、登记唯一写者失败等)时，服务其余部分照常启动 —— 但这几步在本进程里**不会发生**,
直到修好后受控重启。这里记下启动结果、打一条明确的 ERROR,并给 /readyz 一个检查项，让部署校验与运维直接看到
「接管不可用」,不只埋在启动日志里。

- 不改 HTTP 语义:接管不可用记 `warning`(/readyz 整体 `degraded`,仍 200),与「funds.json 缺失」同级 —— 页面、交易
  记录与审计仍可服务，部署脚本(只认 200 / 非 200)与内存看门狗的判断不变。
- /readyz 红线(快、不读 JSON、不碰业务锁):检查项只读本模块的启动记录与官净流线程是否存活(不取官净流的锁);
  失败原因只在启动时取一次，且只留 `[a-z_]` 原因代码，不带路径或异常正文。
"""
from __future__ import annotations

import logging
import re
import threading
import time

from core.engine import official_mode, official_stream

logger = logging.getLogger(__name__)

_REASON_RE = re.compile(r"[a-z][a-z_]{0,47}")
_MODE_LABEL = {official_mode.MODE_OFF: "off", official_mode.MODE_SHADOW: "shadow", official_mode.MODE_WRITE: "write"}
# 写权模式下官净流不在时，本进程停掉的那几步(ERROR 日志与 /readyz 共用口径)。
WRITE_DUTIES = "official NAV, ledger entries, due settlements and error pairing"
# 结算或入账的失败项从第一次失败起、定时工作从上次完整做完起，超过这么久才报 warning；几分钟内自己恢复的只进日志。
SETTLE_BACKLOG_WARN_SECONDS = 1800.0

_LOCK = threading.Lock()
_STARTUP: dict | None = None


def _reason_code(stats) -> str | None:
    """从官净流诊断里取失败原因代码(如 `journal_unreadable` / `claim_failed`);取不到为 None。"""
    if not isinstance(stats, dict):
        return None
    candidates = [stats.get("unavailable")]
    writer = stats.get("writer")
    if isinstance(writer, dict):
        candidates.append(writer.get("unavailable"))
    for raw in candidates:
        if isinstance(raw, str):
            match = _REASON_RE.match(raw.strip())
            if match:
                return match.group(0)
    return None


def record_startup(started: bool) -> dict:
    """lifespan 在 `official_stream.start()` 之后调用一次:记下模式与结果。写权模式没起来 → ERROR,服务其余部分照常。"""
    global _STARTUP
    mode = official_mode.mode()
    record = {"mode": _MODE_LABEL.get(mode, "off"), "started": bool(started), "at": time.time(), "reason": None}
    if mode == official_mode.MODE_WRITE and not started:
        try:
            record["reason"] = _reason_code(official_stream.stats())
        except Exception:  # noqa: BLE001 — 诊断取不到只少一个原因代码
            logger.warning("官净流诊断读取失败,接管不可用的原因代码缺省", exc_info=True)
        logger.error(
            "官净流写权接管不可用(FC_OFFICIAL_STREAM=1,原因:%s):本进程不会更新官方净值、入账账本、到期结算与误差配对"
            "(写权模式下完整周期已让出这几步);其余服务照常启动。/readyz 的 official_stream 检查项会持续报 warning。"
            "按上方官净流日志修复后受控重启。",
            record["reason"] or "start_failed",
        )
    with _LOCK:
        _STARTUP = record
    return dict(record)


def reset() -> None:
    """关停时清掉启动记录(下次 lifespan 重新登记;测试隔离也用它)。"""
    global _STARTUP
    with _LOCK:
        _STARTUP = None


def _stream_running() -> bool:
    stream = getattr(official_stream, "STREAM", None)
    try:
        return bool(stream is not None and stream.is_running())
    except Exception:  # noqa: BLE001 — 探活不能让 /readyz 失败
        return False


def readiness_check() -> dict:
    """/readyz 的 `official_stream` 检查项。关闭 → ok;影子没在跑 → warning(只少了影子对账);
    写权没接管(启动失败 / 未登记 / 线程已退出)→ warning,并写明哪些事不会发生。"""
    mode = official_mode.mode()
    label = _MODE_LABEL.get(mode, "off")
    if mode == official_mode.MODE_OFF or official_mode.is_builder():
        return {"status": "ok", "mode": label}
    with _LOCK:
        startup = dict(_STARTUP) if _STARTUP is not None else None
    running = _stream_running()
    check = {"mode": label, "running": running}
    if mode == official_mode.MODE_SHADOW:
        check["status"] = "ok" if running else "warning"
        if not running:
            check["reason"] = "shadow stream not running"
        return check
    if startup is None or startup.get("mode") != label:
        check.update(status="warning", takeover="unknown",
                     reason=f"write takeover not registered at startup; {WRITE_DUTIES} may not be updated")
    elif not startup.get("started"):
        check.update(status="warning", takeover="unavailable", cause=startup.get("reason") or "start_failed",
                     reason=f"write takeover unavailable; {WRITE_DUTIES} are NOT being updated")
    elif not running:
        check.update(status="warning", takeover="stopped",
                     reason=f"official stream thread is not running; {WRITE_DUTIES} are NOT being updated")
    else:
        state = _write_state()
        if state is not None and not state.get("available"):
            # 运行中停写(写者代次被取代、待办读不出等):线程还在,但正式写入已停。
            check.update(status="warning", takeover="halted",
                         cause=_reason_code({"unavailable": state.get("unavailable")}) or "halted",
                         reason=f"write takeover halted at runtime; {WRITE_DUTIES} are NOT being updated")
        else:
            check.update(status="ok", takeover="active")
            settle, tasks = _overdue(state, "settle_failed"), _overdue(state, "tasks_failed")
            if settle:
                check.update(status="warning", cause="settle_retry_backlog", settle_failed=settle,
                             reason="some due settlements keep failing; they are isolated and still being retried")
            if tasks:
                check.update(status="warning", cause="settle_retry_backlog" if settle else "write_task_backlog",
                             tasks_failed=tasks)
                check.setdefault("reason", "some official NAV entries keep failing; they are isolated and still being retried")
            if _overdue(state, "journal_save_failed"):
                check.update(status="warning", cause="journal_write_failing",
                             reason="the settlement journal cannot be written; official NAV entries and due settlements are NOT progressing")
            if _elapsed(state.get("round_done_at") if isinstance(state, dict) else None):
                # 做完的时刻停着不动:抛异常、等不到锁、线程没被调度都一样，不靠卡住的线程自己报告
                check.update(status="warning", cause="settle_schedule_stuck",
                             reason="the settlement schedule cannot complete a round; due settlements are NOT being processed")
    return check


def _overdue(state, key) -> int:
    """持续失败的项数(`settle_failed` 结算 / `tasks_failed` 官净入账事件 / `journal_save_failed` 待办写不进去)；最早一项
    失败未满 `SETTLE_BACKLOG_WARN_SECONDS` 或读不到时为 0。只出数目，不出账户与代码。"""
    backlog = state.get("backlog") if isinstance(state, dict) else None
    if not isinstance(backlog, dict) or not _elapsed(backlog.get(f"{key}_since")):
        return 0
    return int(backlog.get(key) or 0)


def _elapsed(since) -> bool:
    """从 `since` 起是否已满 `SETTLE_BACKLOG_WARN_SECONDS`;读不到时刻按没满算。"""
    return isinstance(since, (int, float)) and time.time() - since >= SETTLE_BACKLOG_WARN_SECONDS


def _write_state():
    """官净流写权的无锁读数(`OfficialStream.write_state`);读不到按未知处理,不让 /readyz 失败。"""
    stream = getattr(official_stream, "STREAM", None)
    try:
        return stream.write_state() if stream is not None and hasattr(stream, "write_state") else None
    except Exception:  # noqa: BLE001
        return None
