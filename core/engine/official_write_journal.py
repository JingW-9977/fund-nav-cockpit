"""官净流写权模式的持久待办(阶段 C 写权批次 W3 / W5 / W7)。

只在写权模式(`FC_OFFICIAL_STREAM=1`)使用,与影子文件 `official_stream_shadow.json` 分开:影子的
`settle_restored` / `pair_slots` / 旧预测 / 镜像水位一律不导入这里。

设计要点:

- **唯一写者**:文件里登记写者代次 `writer.gen`。写权进程启动时 `claim()` 把代次加一;之后每次提交都在跨进程
  文件锁内核对代次仍是自己的、且没被标停,否则抛 `StaleWriter`,旧代不能覆盖新代。
- **先记后做**:一条官净事件先原子记下首次可入账时刻、官方事实、改写前的盘上事实和待做步骤,再逐步执行;
  每步完成后单独提交。重启后只补没完成的步骤。日志里的完成位不能代替业务文件,调用方续做前仍按盘上事实核对。
- **读不出来不覆盖**:文件存在但读不出(损坏、版本不认识)时抛 `JournalUnreadable`,原件保留,调用方停写并报警。
  空启动(文件不存在)从空表开始,不会清掉任何已有记录。
- **结算重试**:按账户、基金、订单身份逐项记下一次重试的墙钟时刻和次数,恢复时按墙钟重建,不沿用上一进程的单调时钟。
- **停机缺口**:停机期间没看到的只记缺口,不补造。
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from core import config
from core.timeutil import BJT

logger = logging.getLogger(__name__)

SCHEMA = 1
FILE_NAME = "official_stream_write.json"

STEPS = ("actual", "ledger", "settle", "pair", "notify")
STEP_DONE = "done"
STEP_SKIPPED = "skipped"
STEP_FINISHED = (STEP_DONE, STEP_SKIPPED)

# 已完成的事件保留多久(天);未完成的一直保留,直到完成或被同一基金更新的事件取代后再按此期限清理。
TASK_RETENTION_DAYS = 10
GAPS_MAX = 200

# 精确净值暂缺的结算重试梯度(上位方案 §4.4):1 / 2 / 5 / 15 / 30 分钟,之后每 60 分钟到当日结束;
# 北京时间 00:00 与该基金新的官净事件都把梯度从头起。
SETTLE_LADDER_SECONDS = (60.0, 120.0, 300.0, 900.0, 1800.0)
SETTLE_HOURLY_SECONDS = 3600.0


class JournalUnreadable(RuntimeError):
    """待办文件存在但读不出来:保留原件,停止相关写入并报警。"""


class StaleWriter(RuntimeError):
    """本进程的写者代次已被新一代取代(或已标停),不得再提交。"""


def journal_path() -> Path:
    return Path(config.DATA_DIR) / FILE_NAME


def _empty() -> dict:
    return {"schema": SCHEMA, "version": 0, "writer": None, "tasks": {}, "settle": {}, "gaps": []}


def _canon(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def facts_sig(value) -> str:
    """官方事实(或改写前盘上事实)的稳定摘要;None 也有固定摘要。"""
    return hashlib.sha1(_canon(value).encode("utf-8")).hexdigest()[:16]


def task_id(code: str, nav_date: str, act_sig: str, prior_sig: str) -> str:
    """同一基金、同一净值日、同一官方值、同一改写前态 = 同一事件;同日更正或改回原值因改写前态不同而是新事件。"""
    return f"{code}|{nav_date}|{act_sig}|{prior_sig}"


def settle_item_id(owner: str, code: str, pid: str) -> str:
    return f"{owner}|{code}|{pid}"


def beijing_day(wall: float) -> str:
    return datetime.fromtimestamp(wall, BJT).strftime("%Y-%m-%d")


def _next_midnight(wall: float) -> float:
    now = datetime.fromtimestamp(wall, BJT)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


def _validate(data) -> dict:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise JournalUnreadable("待办文件版本不认识")
    for key, kind in (("tasks", dict), ("settle", dict), ("gaps", list)):
        if not isinstance(data.get(key), kind):
            raise JournalUnreadable(f"待办文件缺少 {key}")
    if not isinstance(data.get("version"), int) or isinstance(data.get("version"), bool):
        raise JournalUnreadable("待办文件版本号无效")
    writer = data.get("writer")
    if writer is not None and (not isinstance(writer, dict) or not isinstance(writer.get("gen"), int)):
        raise JournalUnreadable("待办文件写者登记无效")
    return data


class Journal:
    """持久待办。全部读改写都在 `config.state_file_lock(path)`(线程 + 跨进程)内完成。"""

    def __init__(self, path_fn: Callable[[], Path] = journal_path, *, save=None):
        self._path_fn = path_fn
        self._save = save or (lambda path, data: config.save_json_file(path, data, mode=0o600))

    def path(self) -> Path:
        return Path(self._path_fn())

    def _lock(self):
        return config.state_file_lock(self.path())

    def _read_locked(self) -> dict:
        path = self.path()
        if not path.exists():
            return _empty()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise JournalUnreadable(f"待办文件读不出来: {exc}") from exc
        return _validate(raw)

    def read(self) -> dict:
        with self._lock():
            return self._read_locked()

    def _write_locked(self, data: dict) -> None:
        data["version"] = int(data.get("version", 0)) + 1
        self._save(self.path(), data)

    def claim(self, *, pid: int, now: float) -> int:
        """启动写权:代次加一并登记本进程。读不出来时抛 `JournalUnreadable`,不覆盖原件。"""
        with self._lock():
            lock = self._lock()
            lock.require_process_lock()
            data = self._read_locked()
            previous = data.get("writer") or {}
            gen = int(previous.get("gen", 0)) + 1
            if previous and previous.get("stopped_at") is None:
                # 上一代没有正常收尾(崩溃或被强杀):只记一条缺口,未完成的待办原样留给新一代续做。
                self._add_gap(data, {"kind": "writer_unclean_exit", "gen": previous.get("gen"),
                                     "pid": previous.get("pid"), "started_at": previous.get("started_at"),
                                     "noticed_at": now})
            data["writer"] = {"gen": gen, "pid": int(pid), "started_at": now, "stopped_at": None}
            self._write_locked(data)
            return gen

    def release(self, gen: int, *, now: float) -> bool:
        """正常停机:代次仍是自己的才标停。返回是否标停。"""
        with self._lock():
            data = self._read_locked()
            writer = data.get("writer") or {}
            if writer.get("gen") != gen or writer.get("stopped_at") is not None:
                return False
            writer["stopped_at"] = now
            self._write_locked(data)
            return True

    def transact(self, gen: int, fn: Callable[[dict], object]):
        """在锁内重读 → 核写者代次 → `fn(data)` 原地修改 → 提交。`fn` 抛异常则不提交。"""
        with self._lock():
            self._lock().require_process_lock()
            data = self._read_locked()
            writer = data.get("writer") or {}
            if writer.get("gen") != gen or writer.get("stopped_at") is not None:
                raise StaleWriter(f"写者代次 {gen} 已失效(当前 {writer.get('gen')})")
            result = fn(data)
            self._write_locked(data)
            return result

    # ── 事件 ────────────────────────────────────────────────────────
    @staticmethod
    def _add_gap(data: dict, gap: dict) -> None:
        gaps = data.setdefault("gaps", [])
        gaps.append(gap)
        del gaps[:-GAPS_MAX]

    def note_gap(self, gen: int, gap: Mapping) -> None:
        self.transact(gen, lambda data: self._add_gap(data, dict(gap)))

    def open_task(self, gen: int, *, code: str, nav_date: str, act: Mapping, prior: Mapping | None,
                  eligible_at: float, accounts=(), shard=None) -> dict:
        """原子登记一条官净事件(幂等:同一事件已登记则原样返回,首次可入账时刻不被后来的重试改写)。"""
        act_sig, prior_sig = facts_sig(dict(act)), facts_sig(dict(prior) if prior is not None else None)
        tid = task_id(code, nav_date, act_sig, prior_sig)

        def apply(data):
            tasks = data["tasks"]
            existing = tasks.get(tid)
            if existing is not None:
                return dict(existing, id=tid)
            record = {
                "code": code, "nav_date": nav_date, "act": json.loads(_canon(dict(act))),
                "prior": json.loads(_canon(dict(prior))) if prior is not None else None,
                "act_sig": act_sig, "prior_sig": prior_sig,
                "eligible_at": eligible_at, "eligible_day": beijing_day(eligible_at),
                "accounts": sorted(set(accounts)), "shard": shard,
                "steps": {step: None for step in STEPS},
                "created_gen": gen, "updated_at": eligible_at, "attempts": 0, "last_error": None,
            }
            tasks[tid] = record
            return dict(record, id=tid)

        return self.transact(gen, apply)

    def mark_step(self, gen: int, tid: str, step: str, status: str = STEP_DONE, *, now: float,
                  error: str | None = None, extra: Mapping | None = None) -> dict | None:
        if step not in STEPS:
            raise ValueError(f"未知步骤 {step}")

        def apply(data):
            record = data["tasks"].get(tid)
            if record is None:
                return None
            if status in STEP_FINISHED or status is None:
                record["steps"][step] = status
            record["updated_at"] = now
            if error is not None:
                record["attempts"] = int(record.get("attempts", 0)) + 1
                record["last_error"] = str(error)[:200]
            if extra:
                record.setdefault("extra", {}).update(json.loads(_canon(dict(extra))))
            return dict(record, id=tid)

        return self.transact(gen, apply)

    @staticmethod
    def open_tasks(data: Mapping, code: str | None = None) -> list[dict]:
        out = []
        for tid, record in data.get("tasks", {}).items():
            if code is not None and record.get("code") != code:
                continue
            if all(record["steps"].get(step) in STEP_FINISHED for step in STEPS):
                continue
            out.append(dict(record, id=tid))
        out.sort(key=lambda r: (r["code"], r["nav_date"], r["eligible_at"]))
        return out

    def prune(self, gen: int, *, now: float) -> int:
        """清理已完成且超过保留期的事件;未完成的不动。"""
        cutoff = now - TASK_RETENTION_DAYS * 86400.0

        def apply(data):
            tasks = data["tasks"]
            drop = [tid for tid, r in tasks.items()
                    if all(r["steps"].get(s) in STEP_FINISHED for s in STEPS) and r.get("updated_at", now) < cutoff]
            for tid in drop:
                tasks.pop(tid, None)
            settle = data["settle"]
            stale = [k for k, item in settle.items() if item.get("done_at") is not None
                     and item["done_at"] < cutoff]
            for key in stale:
                settle.pop(key, None)
            return len(drop) + len(stale)

        return self.transact(gen, apply)


# ── 结算重试梯度(纯函数)──────────────────────────────────────────────
def settle_retry_at(attempts: int, failed_at: float) -> float:
    """第 `attempts` 次失败(从 1 计)之后的下一次重试墙钟时刻;当日内有效,跨午夜由调用方重起梯度。"""
    if attempts <= 0:
        return failed_at
    if attempts <= len(SETTLE_LADDER_SECONDS):
        delay = SETTLE_LADDER_SECONDS[attempts - 1]
    else:
        delay = SETTLE_HOURLY_SECONDS
    return min(failed_at + delay, _next_midnight(failed_at))


def settle_item_due(item: Mapping, now: float, *, code_event_sig: str | None = None) -> bool:
    """该结算项此刻是否该再试:到了下一次时刻;或跨过北京零点(当日梯度结束,零点重起);或该基金出现新官净事件。"""
    if item.get("done_at") is not None:
        return False
    if code_event_sig is not None and item.get("reset_sig") != code_event_sig:
        return True
    if item.get("ladder_day") and item["ladder_day"] != beijing_day(now):
        return True
    next_at = item.get("next_at")
    return next_at is None or now >= next_at


def settle_item_failed(item: dict, now: float, *, code_event_sig: str | None, error: str) -> dict:
    """记一次「精确净值暂缺 / 暂不可结算」:跨午夜或新官净事件时梯度从头起。"""
    day = beijing_day(now)
    reset = item.get("ladder_day") != day or (code_event_sig is not None and item.get("reset_sig") != code_event_sig)
    attempts = 1 if reset else int(item.get("ladder_attempts", 0)) + 1
    item.update({
        "ladder_day": day, "ladder_attempts": attempts, "reset_sig": code_event_sig,
        "attempts": int(item.get("attempts", 0)) + 1, "last_error": str(error)[:200],
        "last_try_at": now, "next_at": settle_retry_at(attempts, now),
    })
    return item
