"""官净流写权模式的持久待办(阶段 C 写权批次 W3 / W5 / W7)。

只在写权模式(`FC_OFFICIAL_STREAM=1`)使用,与影子文件 `official_stream_shadow.json` 分开:影子的
`settle_restored` / `pair_slots` / 旧预测 / 镜像水位一律不导入这里。

设计要点:

- **唯一写者与围栏**:文件里登记写者代次 `writer.gen`。写权进程启动时 `claim()` 把代次加一。所有正式写入
  (官方净值缓存、入账账本、资金表、误差表与证据账本)都放在 `fenced(gen)` 里做:持待办文件的跨进程锁,先核对
  代次仍是自己的、没被标停,再做业务提交,最后把步骤回执写回待办。`claim()` / `release()` 取同一把锁,所以接管
  不可能插进「核对代次」与「业务提交」之间;旧代在新代登记之后的任何提交都会被拒。锁序:待办锁 → 缓存锁 /
  入账账本锁 / 账户锁;锁内不出网。
- **按基金的事件序号**:每只基金一个单调递增的 `seq`,事件 id 为 `代码|seq`。同一变化重复投递复用尚未完成的同一
  事件(幂等);真实发生的新一轮更正(哪怕值与更早某次相同)得到新序号。`codes[代码].head` 指向最新事件,较早的
  未完成事件一律作废(被取代),不会在恢复时把旧值写回。
- **最后可信官净**:`codes[代码].trusted` 记最近一次已核实写入的官方事实,缓存里的官净即使缺失也有日期守卫依据。
- **读不出来不覆盖**:文件存在但读不出、版本不认识或内部结构不合法时抛 `JournalUnreadable`,原件保留,调用方停写
  并报警。拟写入的数据无法编码或校验失败时另报 `JournalWriteInvalid`。空启动(文件不存在)从空表开始。
- **结算重试**:逐账户、逐订单记下一次重试的墙钟时刻和次数,恢复时按墙钟重建,不沿用上一进程的单调时钟。
- **结算刷新**:没有可续做事件的资金变更按基金合并账户，通知发出后才撤销，重启只补通知。
- **停机缺口**:停机期间没看到的只记缺口,不补造。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from core import config, mutual_identity
from core.timeutil import BJT, parse_ymd

logger = logging.getLogger(__name__)

SCHEMA = 2
FILE_NAME = "official_stream_write.json"

# 整个账户读不出(还不知道有哪些基金)时的补扫登记 `{账户: 重试项}`；`since` 是连续失败的起点,重启后接着算。
ACCOUNT_RESCAN = "account_rescan"

STEPS = ("actual", "ledger", "settle", "pair", "notify")
STEP_DONE = "done"
STEP_SKIPPED = "skipped"
STEP_FINISHED = (STEP_DONE, STEP_SKIPPED)

# 已完成的事件保留多久(天);每只基金的最新事件与未完成的事件一直保留。
TASK_RETENTION_DAYS = 10
GAPS_MAX = 200

# 精确净值暂缺的结算重试梯度(上位方案 §4.4):1 / 2 / 5 / 15 / 30 分钟,之后每 60 分钟到当日结束;
# 北京时间 00:00 与该基金新的官净事件都把梯度从头起。
SETTLE_LADDER_SECONDS = (60.0, 120.0, 300.0, 900.0, 1800.0)
SETTLE_HOURLY_SECONDS = 3600.0


class JournalDataError(RuntimeError):
    """待办数据异常，保留原文件并停止写入。"""


class JournalWriteInvalid(JournalDataError):
    """本次拟写入的数据不符合待办格式。"""


class JournalUnreadable(JournalDataError):
    """待办文件存在但读不出来或结构不合法:保留原件,停止相关写入并报警。"""


class StaleWriter(RuntimeError):
    """本进程的写者代次已被新一代取代(或已标停),不得再提交。"""


def journal_path() -> Path:
    return Path(config.DATA_DIR) / FILE_NAME


def _empty() -> dict:
    return {"schema": SCHEMA, "version": 0, "writer": None, "codes": {}, "tasks": {}, "settle": {}, "gaps": []}


def _canon(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def facts_sig(value) -> str:
    """规范化事实的稳定摘要;None 也有固定摘要。"""
    return hashlib.sha1(_canon(value).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


VOLATILE_KEYS = frozenset({mutual_identity.MUTUAL_ASOF_KEY})
_DATE_KEYS = frozenset({"date", "base_date"})


def _number(value):
    if isinstance(value, bool) or value is None:
        return value
    try:
        number = Decimal(str(value).strip())
    except Exception:  # noqa: BLE001
        return value
    if not number.is_finite():
        return str(value)
    return format(number.normalize(), "f") if number != 0 else "0"


def _canon_value(value, key=None):
    if isinstance(value, Mapping):
        return {str(k): _canon_value(v, str(k)) for k, v in value.items() if str(k) not in VOLATILE_KEYS}
    if isinstance(value, (list, tuple)):
        return [_canon_value(v) for v in value]
    if key in _DATE_KEYS and isinstance(value, str):
        return _ymd(value) or value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        try:
            Decimal(stripped)
        except Exception:  # noqa: BLE001
            return value
        return _number(stripped)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return _number(value)
    return value


def canon(act) -> dict | None:
    """官方事实的比较口径:整份官净(含累计净值、分红判据、前日涨幅、历史窗口、互认逐日证据等全部业务字段),
    只去掉每次取数都会变的时刻;日期规范成 YYYY-MM-DD,数值按值比较,同一份官净换个写法不算变化。"""
    if not isinstance(act, Mapping):
        return None
    return _canon_value(act)


def _ymd(value) -> str:
    parsed = parse_ymd(value)
    return parsed.strftime("%Y-%m-%d") if parsed is not None else ""


def _strict_json(value, *, sort_keys):
    """指纹与落盘共用严格编码。诊断只报类型，不拼入原始数据或异常正文。"""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, separators=(",", ":"), allow_nan=False)
        return text, hashlib.sha256(text.encode("utf-8")).digest()
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        hint = {TypeError: "请检查未转换的 Decimal 等类型", ValueError: "请检查 NaN、Infinity 等非法值"}
        reason = hint.get(type(exc), "请检查数据格式和嵌套深度")
        raise JournalWriteInvalid(f"待写数据无法编码为严格 JSON（{type(exc).__name__}），{reason}") from exc


def _fingerprint(value):
    """按完整 JSON 内容比较，保留字段类型、取数时刻等。不能用排除了时间戳的业务摘要代替。"""
    return _strict_json(value, sort_keys=True)[1]


def _metadata(data):
    return _fingerprint({k: v for k, v in data.items() if k not in ("tasks", "codes")})


def _valid_fact(act, day=None):
    if not isinstance(act, dict) or not _ymd(act.get("date")):
        return False
    if day is not None and _ymd(act["date"]) != day:
        return False
    try:
        nav = Decimal(str(act.get("nav")))
        return nav.is_finite() and nav > 0
    except InvalidOperation:
        return False


def task_id(code: str, seq: int) -> str:
    return f"{code}|{seq}"


def settle_item_id(owner: str, code: str, order: str) -> str:
    return f"{owner}|{code}|{order}"


def beijing_day(wall: float) -> str:
    return datetime.fromtimestamp(wall, BJT).strftime("%Y-%m-%d")


def _next_midnight(wall: float) -> float:
    now = datetime.fromtimestamp(wall, BJT)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


# ── 结构校验 ────────────────────────────────────────────────────────
def _num(value, *, optional=False) -> bool:
    if value is None:
        return optional
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _int(value, *, minimum=0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _str(value, *, optional=False) -> bool:
    if value is None:
        return optional
    return isinstance(value, str) and bool(value)


def _day(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _fail(message: str):
    raise JournalUnreadable(f"待办文件结构不合法: {message}")


def _validate_task(tid, task, digest) -> None:
    if not isinstance(task, dict):
        _fail(f"事件 {tid!r} 不是对象")
    code, seq = task.get("code"), task.get("seq")
    if not _str(code) or not _int(seq, minimum=1) or tid != task_id(code, seq):
        _fail(f"事件 {tid!r} 的代码 / 序号不合法")
    if not _day(task.get("nav_date")):
        _fail(f"事件 {tid!r} 的净值日不合法")
    if not isinstance(task.get("act"), dict) or not (task.get("prior") is None or isinstance(task.get("prior"), dict)):
        _fail(f"事件 {tid!r} 的官方事实不合法")
    if not _valid_fact(task["act"], task["nav_date"]) or "prior" not in task:
        _fail(f"事件 {tid!r} 的净值或日期不符")
    for field in ("act", "prior"):
        if task.get(field + "_sig") != digest(task[field]):
            _fail(f"事件 {tid!r} 的 {field} 与登记摘要不符")
    if not _num(task.get("eligible_at")) or not _day(task.get("eligible_day")):
        _fail(f"事件 {tid!r} 的首次可入账时刻不合法")
    if beijing_day(task["eligible_at"]) != task["eligible_day"]:
        _fail(f"事件 {tid!r} 的入账日与首次时刻不符")
    for field in ("funds_changed", "settling"):
        names = task.get(field, [])
        if not isinstance(names, list) or not all(_str(a) for a in names):
            _fail(f"事件 {tid!r} 的结算账户不合法")
    accounts = task.get("accounts")
    if not isinstance(accounts, list) or not all(_str(a) for a in accounts):
        _fail(f"事件 {tid!r} 的账户列表不合法")
    steps = task.get("steps")
    if not isinstance(steps, dict) or set(steps) != set(STEPS):
        _fail(f"事件 {tid!r} 的步骤不全")
    if not all(v is None or v in STEP_FINISHED for v in steps.values()):
        _fail(f"事件 {tid!r} 的步骤状态不认识")
    # 仅允许 done 前缀，其余整段待做或整段作废。不能跳过入账直接结算。
    tail = [steps[key] for key in STEPS]
    while tail and tail[0] == STEP_DONE:
        tail.pop(0)
    if len(set(tail)) > 1 or (STEP_SKIPPED in tail and not (task.get("extra") or {}).get("superseded_reason")):
        _fail(f"事件 {tid!r} 的回执顺序错误")
    if task.get("repair") and steps["actual"] != STEP_DONE:
        _fail(f"事件 {tid!r} 的补核缺少官净回执")
    if not _int(task.get("created_gen"), minimum=1) or not _num(task.get("updated_at")):
        _fail(f"事件 {tid!r} 的写者 / 时刻不合法")
    if not _int(task.get("attempts")) or not _str(task.get("last_error"), optional=True):
        _fail(f"事件 {tid!r} 的重试记录不合法")
    if not _num(task.get("failed_since"), optional=True):
        _fail(f"事件 {tid!r} 的首次失败时刻不合法")
    if task.get("repair") not in (None, True, False):
        _fail(f"事件 {tid!r} 的补核标记不合法")


def _validate_item(key, item) -> None:
    if not isinstance(item, dict):
        _fail(f"结算项 {key!r} 不是对象")
    for field in ("owner", "code", "order", "trade_day"):
        if not _str(item.get(field)):
            _fail(f"结算项 {key!r} 缺少 {field}")
    if key != settle_item_id(item["owner"], item["code"], item["order"]):
        _fail(f"结算项 {key!r} 的键与内容不符")
    _validate_retry(key, item)


def _validate_retry(key, item) -> None:
    """重试登记共用的字段(逐笔 / 逐基金的结算项,以及整个账户的补扫项)。"""
    for field in ("attempts", "ladder_attempts"):
        if not _int(item.get(field, 0)):
            _fail(f"结算项 {key!r} 的 {field} 不合法")
    for field in ("next_at", "last_try_at", "done_at", "since"):
        if not _num(item.get(field), optional=True):
            _fail(f"结算项 {key!r} 的 {field} 不合法")
    if not (item.get("ladder_day") is None or _day(item.get("ladder_day"))):
        _fail(f"结算项 {key!r} 的梯度日期不合法")
    for field in ("reset_sig", "last_error", "reason", "fault"):
        if not _str(item.get(field), optional=True):
            _fail(f"结算项 {key!r} 的 {field} 不合法")
    _validate_faults(key, item)
    codes = item.get("codes", {})                # 只有账户补扫项会带:没能登记下来的失败记录 {基金: {订单: 记录}}
    if not isinstance(codes, dict) or not all(_str(code) and isinstance(orders, dict) for code, orders in codes.items()):
        _fail(f"结算项 {key!r} 的失败记录不合法")
    for order, record in ((order, record) for orders in codes.values() for order, record in orders.items()):
        if not _str(order) or not isinstance(record, dict) or not _str(record.get("trade_day")):
            _fail(f"结算项 {key!r} 的失败记录不合法")
        _validate_faults(key, record)


def _validate_faults(key, item) -> None:
    """还没恢复的故障 `{原因: 首次时刻}`,以及其中哪几种是试过成交之后出的。"""
    faults, attempted = item.get("faults", {}), item.get("attempted", [])
    if not isinstance(faults, dict) or not all(_str(k) and _num(v) for k, v in faults.items()):
        _fail(f"结算项 {key!r} 的故障起点不合法")
    if not isinstance(attempted, list) or not all(_str(fault) for fault in attempted):
        _fail(f"结算项 {key!r} 的成交故障不合法")
    if "order_data_only" in item and (item["order_data_only"] is not True
                                      or "order_error" not in faults or "order_error" in attempted):
        _fail(f"结算项 {key!r} 的订单资料故障来源不合法")


def validate(data) -> dict:
    _read_checks(data)
    return data


def _read_checks(data) -> dict:
    """对已落盘的内容做全量校验，无法重新编码的旧数据按文件不可读处理。"""
    try:
        return _check_records(data, {})
    except JournalWriteInvalid as exc:
        raise JournalUnreadable("待办文件含不符合严格 JSON 的字段") from exc


def _check_records(data, previous) -> dict:
    """仅在同一轮已校验的文件基础上复用未变记录。跨记录约束和元数据每次写入都核。"""
    checked = {}
    try:
        _validate(data, previous, checked)
        checked[None] = _metadata(data)
        return checked
    except (ValueError, TypeError, OverflowError, OSError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise JournalUnreadable("待办文件内部字段损坏") from exc


def _validate(data, previous, checked) -> None:
    """完整校验待办结构;不合法抛 `JournalUnreadable`(调用方保留原件、停写并报警)。"""
    # 一份官净常同时是前一条的目标值、当前前态和可信水位。只在本次全检期间去重。
    facts = {}

    def digest(fact):
        key = _canon(fact)
        if key not in facts:
            facts[key] = facts_sig(canon(fact))
        return facts[key]

    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise JournalUnreadable("待办文件版本不认识")
    if not _int(data.get("version")):
        _fail("版本号")
    writer = data.get("writer")
    if "writer" not in data or (writer is None and data != _empty()):
        _fail("写者登记丢失")
    if writer is not None:
        if not isinstance(writer, dict) or not _int(writer.get("gen"), minimum=1) or not _int(writer.get("pid")):
            _fail("写者登记")
        if ("stopped_at" not in writer or not _num(writer.get("started_at"))
                or not _num(writer.get("stopped_at"), optional=True)):
            _fail("写者时刻")
    for key, kind in (("codes", dict), ("tasks", dict), ("settle", dict), ("gaps", list)):
        if not isinstance(data.get(key), kind):
            _fail(f"缺少 {key}")
    for tid, task in data["tasks"].items():
        key = ("tasks", tid)
        checked[key] = _fingerprint(task)
        if previous.get(key) != checked[key]:
            _validate_task(tid, task, digest)
        if not writer or task["created_gen"] > writer["gen"]:
            _fail(f"事件 {tid!r} 的写者代次超前")
    for code, entry in data["codes"].items():
        if not isinstance(entry, dict) or not _int(entry.get("seq")):
            _fail(f"基金 {code!r} 的序号")
        head = entry.get("head")
        if (entry["seq"] > 0) != (head is not None) or (head is not None and not _str(head)):
            _fail(f"基金 {code!r} 的最新事件缺失或不合法")
        if head is not None and (head not in data["tasks"] or data["tasks"][head]["code"] != code):
            _fail(f"基金 {code!r} 的最新事件不存在")
        if head is not None and data["tasks"][head]["seq"] != entry["seq"]:
            _fail(f"基金 {code!r} 的最新事件序号不符")
        trusted = entry.get("trusted")
        if ("trusted" not in entry or "trusted_at" not in entry
                or (trusted is None) != (entry.get("trusted_at") is None)
                or (trusted is None and "trusted_sig" in entry)):
            _fail(f"基金 {code!r} 的可信水位不完整")
        key = ("codes", code)
        checked[key] = _fingerprint(entry)
        if trusted is not None and previous.get(key) != checked[key]:
            if not _valid_fact(trusted) or ("trusted_sig" in entry and
                    entry["trusted_sig"] != digest(trusted)):
                _fail(f"基金 {code!r} 的可信官净不符")
        if not _num(entry.get("trusted_at"), optional=True):
            _fail(f"基金 {code!r} 的可信官净时刻")
    for tid, task in data["tasks"].items():
        entry = data["codes"].get(task["code"])
        if entry is None or task["seq"] > entry["seq"]:
            _fail(f"事件 {tid!r} 的序号超出该基金登记")
    for key, item in data["settle"].items():
        _validate_item(key, item)
    rescans = data.get(ACCOUNT_RESCAN, {})  # 旧待办无此键
    if not isinstance(rescans, dict):
        _fail("账户补扫表")
    for owner, item in rescans.items():
        if not _str(owner) or not isinstance(item, dict) or not _num(item.get("since")):
            _fail(f"账户 {owner!r} 的补扫登记不合法")
        _validate_retry(owner, item)
    notices = data.get("settle_notify", {})  # 旧待办无此键
    if not isinstance(notices, dict):
        _fail("结算通知表")
    for code, owners in notices.items():
        if not _str(code) or not isinstance(owners, list) or not owners or not all(_str(o) for o in owners):
            _fail("结算通知账户")
    if not all(isinstance(gap, dict) for gap in data["gaps"]):
        _fail("缺口记录")
    if not _num(data.get("pruned_at"), optional=True):
        _fail("清理时刻")
    if not _int(data.get("settle_tries", 0)):
        _fail("结算次数")


def finished(task: Mapping) -> bool:
    return all(task["steps"].get(step) in STEP_FINISHED for step in STEPS)


def head_task(data: Mapping, code: str) -> dict | None:
    entry = data.get("codes", {}).get(code)
    if not entry or not entry.get("head"):
        return None
    task = data["tasks"].get(entry["head"])
    return None if task is None else dict(task, id=entry["head"])


def open_tasks(data: Mapping, code: str | None = None) -> list[dict]:
    out = []
    for tid, record in data.get("tasks", {}).items():
        if code is not None and record.get("code") != code:
            continue
        if finished(record):
            continue
        out.append(dict(record, id=tid))
    out.sort(key=lambda r: (r["code"], r["seq"]))
    return out


def add_gap(data: dict, gap: Mapping) -> None:
    gaps = data.setdefault("gaps", [])
    gaps.append(json.loads(_canon(dict(gap))))
    del gaps[:-GAPS_MAX]


class Journal:
    """持久待办。全部读改写都在 `config.state_file_lock(path)`(线程 + 跨进程)内完成。"""

    def __init__(self, path_fn: Callable[[], Path] = journal_path, *, save=None):
        self._path_fn = path_fn
        self._save = save or self._save_compact
        # 只留最后一个完整版本的摘要，不缓存可变业务对象。锁内每次仍读文件并核对所有字节。
        self._verified = None
        self._checks = {}

    @staticmethod
    def _save_compact(path, data):
        text, fingerprint = _strict_json(data, sort_keys=False)
        with config.atomic_text_writer(path, mode=0o600) as handle:
            handle.write(text)
        return fingerprint

    def path(self) -> Path:
        return Path(self._path_fn())

    def lock(self):
        """待办的事务锁(同线程可重入)。写者在同一把锁里判断停写状态与读写待办,两者之间插不进别的线程。"""
        return config.state_file_lock(self.path())

    def _read_locked(self) -> dict:
        path = self.path()
        try:
            body = path.read_bytes()
            raw = json.loads(body.decode("utf-8"))
        except FileNotFoundError:
            # exists() 也可能因 stat 失败返回 False。只有真正缺文件才从空代次启动。
            self._verified, self._checks = None, {}
            return _empty()
        except (OSError, ValueError, RecursionError) as exc:
            raise JournalUnreadable(f"待办文件读不出来: {exc}") from exc
        if isinstance(raw, dict) and raw.get("writer") is None:
            _fail("已有文件缺少写者代次")
        fingerprint = hashlib.sha256(body).digest()
        if fingerprint != self._verified:
            # 冷启动、其它进程接管、外部替换或原地篡改（即使版本号不变）必须全量复核。
            checks = _read_checks(raw)
            self._verified, self._checks = fingerprint, checks
        return raw

    def read(self) -> dict:
        with self.lock():
            return self._read_locked()

    def _write_locked(self, data: dict) -> None:
        try:
            checks = _check_records(data, self._checks)
        except JournalUnreadable as exc:
            # 盘上版本已核过；这里失败的是本次改动，不应引导运维去修复原文件。
            raise JournalWriteInvalid("待写数据未通过待办结构校验") from exc
        if checks == self._checks:
            return
        data["version"] += 1
        checks[None] = _metadata(data)
        # 原子替换成功后才发布新校验结果。注入的保存器没返回文件摘要时下次强制全检。
        fingerprint = self._save(self.path(), data)
        self._verified, self._checks = fingerprint, checks

    def claim(self, *, pid: int, now: float) -> int:
        """启动写权:代次加一并登记本进程。读不出来时抛 `JournalUnreadable`,不覆盖原件。"""
        lock = self.lock()
        with lock:
            lock.require_process_lock()
            data = self._read_locked()
            previous = data.get("writer") or {}
            gen = int(previous.get("gen", 0)) + 1
            if previous and previous.get("stopped_at") is None:
                # 上一代没有正常收尾(崩溃或被强杀):只记一条缺口,未完成的待办原样留给新一代续做。
                add_gap(data, {"kind": "writer_unclean_exit", "gen": previous.get("gen"),
                               "pid": previous.get("pid"), "started_at": previous.get("started_at"),
                               "noticed_at": now})
            data["writer"] = {"gen": gen, "pid": int(pid), "started_at": now, "stopped_at": None}
            self._write_locked(data)
            return gen

    def release(self, gen: int, *, now: float) -> bool:
        """正常停机:代次仍是自己的才标停。返回是否标停。标停之后本代的任何围栏提交都会被拒。"""
        with self.lock():
            data = self._read_locked()
            writer = data.get("writer") or {}
            if writer.get("gen") != gen or writer.get("stopped_at") is not None:
                return False
            writer["stopped_at"] = now
            self._write_locked(data)
            return True

    @contextmanager
    def fenced(self, gen: int):
        """围栏临界区:持待办锁核对代次 → 交出可改的待办数据(业务提交在块内做)→ 内容有变才原子写回。

        块内抛异常则待办不写回(业务提交若已做,由调用方的续做按盘上事实核实后补回执)。"""
        lock = self.lock()
        with lock:
            lock.require_process_lock()
            data = self._read_locked()
            writer = data.get("writer") or {}
            if writer.get("gen") != gen or writer.get("stopped_at") is not None:
                raise StaleWriter(f"写者代次 {gen} 已失效(当前 {writer.get('gen')})")
            yield data
            self._write_locked(data)

    def transact(self, gen: int, fn: Callable[[dict], object]):
        """`fenced` 的函数式写法:`fn(data)` 原地修改,返回其结果。"""
        with self.fenced(gen) as data:
            return fn(data)

    def note_gap(self, gen: int, gap: Mapping) -> None:
        self.transact(gen, lambda data: add_gap(data, gap))

    def prune(self, gen: int, *, now: float) -> int:
        return self.transact(gen, lambda data: prune_records(data, now))


def prune_records(data: dict, now: float) -> int:
    """清理已完成且超过保留期的事件与结算项;每只基金的最新事件与未完成的一律保留。"""
    cutoff = now - TASK_RETENTION_DAYS * 86400.0
    heads = {entry.get("head") for entry in data["codes"].values()}
    tasks = data["tasks"]
    drop = [tid for tid, r in tasks.items()
            if tid not in heads and finished(r) and r.get("updated_at", now) < cutoff]
    for tid in drop:
        tasks.pop(tid, None)
    settle = data["settle"]
    stale = [k for k, item in settle.items()
             if item.get("done_at") is not None and item["done_at"] < cutoff]
    for key in stale:
        settle.pop(key, None)
    data["pruned_at"] = now
    return len(drop) + len(stale)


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
        "ladder_day": day, "ladder_attempts": attempts,
        "reset_sig": code_event_sig if code_event_sig is not None else item.get("reset_sig"),
        "attempts": int(item.get("attempts", 0)) + 1, "last_error": str(error)[:200],
        "last_try_at": now, "next_at": settle_retry_at(attempts, now),
    })
    item.pop("done_at", None)
    item["done_at"] = None
    return item


def deep_copy(data):
    return copy.deepcopy(data)
