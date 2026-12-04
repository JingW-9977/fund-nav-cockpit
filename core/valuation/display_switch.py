"""按基金代码的展示开关(v1.15.2,统一估值系统分支三;合同见 docs/VALUATION_BRANCH3.md 第 3.3 节)。

哪些基金的页面估值改由候选记账台的候选给出,由这一个文件决定。参数与开关都按基金代码存一份,
各账户共用——同一个代码在不同账户用不同展示会触发现有的冲突处理,所以开关没有「按账户」这一层。

文件 ``data/valuation_display_switch.json``::

    {"schema": 1, "seq": 3, "updated_at": "2026-12-16T01:02:03Z",
     "codes": {"005962": {"mode": "champion", "segment": 1, "since": "2026-12-16", "note": ""},
               "161725": {"mode": "pin", "segment": 2, "since": "2026-12-17", "lab": "cn",
                          "candidate": "lab_combo_core", "note": ""}}}

- ``mode``:``champion`` 跟随冠军管理定出的冠军;``pin`` 手动锁定某个候选;``none`` 不估——官方净值没公布时
  页面只回显最近一次官方净值、不出模型估值(给清盘中、已终止这类基金用);``off`` 回到现行算法。
  关掉之后条目留着,``segment`` 才能接着往上数。
- ``segment``:这只基金第几次改开关,只增不减。展示身份按它分段(第三批),所以关掉再打开、
  或换了锁定的候选,统计都从新的一段算起。
- ``since``:这次改动的生效日(北京时间的日期),只用于追溯,不参与判定。

**主服务只读。** 按文件的时间戳、大小缓存;文件不存在 = 全部关闭;读不懂(不是 JSON、结构不对、
出现不认识的值)= 全部关闭并记一条错误日志——宁可回到现行算法,也不按猜的开关展示。
写入只走 ``scripts/valuation_display_switch.py``(单写者、原子替换、0600)。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from threading import RLock

from core.config import DATA_DIR, save_json_file, state_file_lock
from core.valuation import registry

logger = logging.getLogger(__name__)

SWITCH_FILE = Path(DATA_DIR) / "valuation_display_switch.json"
SCHEMA = 1
MODE_CHAMPION = "champion"
MODE_PIN = "pin"
MODE_NONE = "none"
MODE_OFF = "off"
MODES = (MODE_CHAMPION, MODE_PIN, MODE_NONE, MODE_OFF)
NOTE_MAX = 200
_MAX_BYTES = 2 * 1024 * 1024
_CODE_RE = re.compile(r"^\d{6}$")
_TOP_KEYS = frozenset({"schema", "seq", "updated_at", "codes"})
_ENTRY_KEYS = frozenset({"mode", "segment", "since", "note", "lab", "candidate"})

_LOCK = RLock()
_CACHE = {"stamp": None, "entries": {}, "loaded": False}
_READ_FAILURES: dict[Path, type[Exception]] = {}


@dataclass(frozen=True)
class SwitchEntry:
    code: str
    mode: str
    segment: int
    since: str
    lab: str = ""
    candidate: str = ""
    note: str = ""

    @property
    def active(self) -> bool:
        """这只基金的展示现在是否交给记账台候选。"""
        return self.mode in (MODE_CHAMPION, MODE_PIN)

    @property
    def no_estimate(self) -> bool:
        """这只基金现在是否设成了「不估」。"""
        return self.mode == MODE_NONE

    @property
    def engaged(self) -> bool:
        """开关是否在起作用(交给候选,或不估);关掉的条目只为接着数 ``segment`` 留着。"""
        return self.mode != MODE_OFF


class SwitchFormatError(ValueError):
    """开关文件结构不对。主服务按全部关闭处理;写入方拒绝在它上面继续改。"""


class SwitchInputError(ValueError):
    """要改成的内容不合法(模式、候选、备注)。文件本身没有问题。"""


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _iso_day(value) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _entry(code, raw) -> SwitchEntry:
    if not isinstance(code, str) or not _CODE_RE.match(code):
        raise SwitchFormatError(f"bad fund code: {code!r}")
    if not isinstance(raw, dict) or not set(raw) <= _ENTRY_KEYS:
        raise SwitchFormatError(f"{code}: unknown or malformed entry")
    mode, segment, since = raw.get("mode"), raw.get("segment"), raw.get("since")
    note = raw.get("note", "")
    lab, candidate = raw.get("lab", ""), raw.get("candidate", "")
    if mode not in MODES:
        raise SwitchFormatError(f"{code}: unknown mode {mode!r}")
    if not _is_int(segment) or segment < 1:
        raise SwitchFormatError(f"{code}: bad segment")
    if not _iso_day(since):
        raise SwitchFormatError(f"{code}: bad since")
    if not isinstance(note, str) or len(note) > NOTE_MAX:
        raise SwitchFormatError(f"{code}: bad note")
    if mode == MODE_PIN:
        if lab not in registry.LAB_NAMES or not isinstance(candidate, str) \
                or registry.lab_candidate(lab, candidate) is None:
            raise SwitchFormatError(f"{code}: pinned candidate is not registered")
    elif lab or candidate:
        raise SwitchFormatError(f"{code}: lab / candidate only belong to pin mode")
    return SwitchEntry(code, mode, segment, since, lab, candidate, note)


def parse(payload) -> dict[str, SwitchEntry]:
    """整份文件的严格校验 → ``{代码: SwitchEntry}``;任何一处不对整份都不要。"""
    if not isinstance(payload, dict) or set(payload) != _TOP_KEYS:
        raise SwitchFormatError("top-level keys do not match the schema")
    if payload["schema"] != SCHEMA or isinstance(payload["schema"], bool):
        raise SwitchFormatError("unknown schema")
    if not _is_int(payload["seq"]) or payload["seq"] < 0:
        raise SwitchFormatError("bad seq")
    if not isinstance(payload["updated_at"], str):
        raise SwitchFormatError("bad updated_at")
    codes = payload["codes"]
    if not isinstance(codes, dict):
        raise SwitchFormatError("codes must be an object")
    return {code: _entry(code, raw) for code, raw in codes.items()}


def empty_payload() -> dict:
    return {"schema": SCHEMA, "seq": 0, "updated_at": "", "codes": {}}


def read_payload(path: Path | None = None, *, missing_ok: bool = True) -> dict:
    """读出文件原文并校验;默认在文件不存在时返回空白文件。结构不对抛 ``SwitchFormatError``。"""
    target = Path(path) if path is not None else SWITCH_FILE
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        if not missing_ok:
            raise
        return empty_payload()
    if len(raw) > _MAX_BYTES:
        raise SwitchFormatError("switch file is too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SwitchFormatError("switch file is not valid JSON") from exc
    parse(payload)
    return payload


def _stamp(target: Path):
    try:
        stat = target.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def load(path: Path | None = None) -> dict[str, SwitchEntry]:
    """主服务用的只读入口:``{代码: SwitchEntry}``。读不懂或读不了一律按全部关闭。"""
    target = Path(path) if path is not None else SWITCH_FILE
    with _LOCK:
        try:
            stamp = _stamp(target)
            key = (str(target), stamp)
            if _CACHE["loaded"] and _CACHE["stamp"] == key and target not in _READ_FAILURES:
                return _CACHE["entries"]
            try:
                entries = parse(read_payload(target, missing_ok=False)) if stamp is not None else {}
            except SwitchFormatError as exc:
                logger.error("展示开关文件读不懂(%s)，本轮按全部关闭", exc)
                entries = {}
        except Exception as exc:
            # 只记失败类型供连续报错去重；本轮的空结果不进内容缓存。
            if _READ_FAILURES.get(target) is not type(exc):
                _READ_FAILURES[target] = type(exc)
                problem = "读不出" if isinstance(exc, OSError) else "处理出错"
                logger.error("展示开关文件%s(%s)，本轮按全部关闭，下次重读", problem, type(exc).__name__)
            return {}
        _READ_FAILURES.pop(target, None)
        _CACHE.update(stamp=key, entries=entries, loaded=True)
        return entries


def entry_for(code, path: Path | None = None) -> SwitchEntry | None:
    return load(path).get(code)


def active_for(code, path: Path | None = None) -> SwitchEntry | None:
    """这只基金打开着的开关;没有条目或已关掉返回 None。"""
    entry = entry_for(code, path)
    return entry if entry is not None and entry.active else None


def active_entries(path: Path | None = None) -> dict[str, SwitchEntry]:
    return {code: entry for code, entry in load(path).items() if entry.active}


def engaged_entries(path: Path | None = None) -> dict[str, SwitchEntry]:
    """在起作用的开关:交给候选的,加上设成「不估」的。主估值函数每轮读这一份。"""
    return {code: entry for code, entry in load(path).items() if entry.engaged}


def reset_cache() -> None:
    with _LOCK:
        _READ_FAILURES.clear()
        _CACHE.update(stamp=None, entries={}, loaded=False)


def with_change(payload: dict, code: str, *, mode: str, since: str, updated_at: str,
                lab: str = "", candidate: str = "", note: str = "") -> dict:
    """在一份合法文件上改一只基金的开关 → 新文件内容(不动传入的那份)。

    模式、锁定的候选都没变时原样返回(不白白开新的一段);否则 ``segment`` 加一、``seq`` 加一。
    """
    parse(payload)
    current = payload["codes"].get(code)
    raw = {"mode": mode, "segment": 1, "since": since, "note": note}
    if mode == MODE_PIN:
        raw.update(lab=lab, candidate=candidate)
    elif lab or candidate:
        raise SwitchInputError(f"{code}: lab / candidate only belong to pin mode")
    if current is not None:
        same = (current["mode"] == mode and current.get("lab", "") == (lab if mode == MODE_PIN else "")
                and current.get("candidate", "") == (candidate if mode == MODE_PIN else ""))
        if same:
            return payload
        raw["segment"] = current["segment"] + 1
    elif mode == MODE_OFF:
        return payload                      # 从没开过的基金关一次,没有可分的段
    try:
        _entry(code, raw)
    except SwitchFormatError as exc:
        raise SwitchInputError(str(exc)) from exc
    updated = {"schema": SCHEMA, "seq": payload["seq"] + 1, "updated_at": updated_at,
               "codes": {**payload["codes"], code: raw}}
    parse(updated)
    return updated


def write_payload(payload: dict, path: Path | None = None) -> None:
    """原子写入(0600)。只给 ``scripts/valuation_display_switch.py`` 用。"""
    parse(payload)
    target = Path(path) if path is not None else SWITCH_FILE
    with state_file_lock(target):
        save_json_file(target, payload, mode=0o600)
    reset_cache()


def change(code: str, *, mode: str, since: str, updated_at: str, lab: str = "", candidate: str = "",
           note: str = "", execute: bool = False, path: Path | None = None):
    """改一只基金的开关 → ``(旧条目 | None, 新条目 | None, 是否有变化)``,条目是文件里的原样字典。

    ``execute=False`` 只算不写,也不建锁文件;``execute=True`` 时读、改、写在同一把文件锁里完成。
    文件现状读不懂时抛 ``SwitchFormatError``,不在坏文件上继续改;要改成的内容不合法抛 ``SwitchInputError``。
    """
    target = Path(path) if path is not None else SWITCH_FILE

    def _plan():
        payload = read_payload(target)
        updated = with_change(payload, code, mode=mode, since=since, updated_at=updated_at,
                              lab=lab, candidate=candidate, note=note)
        return payload, updated

    if not execute:
        payload, updated = _plan()
        return payload["codes"].get(code), updated["codes"].get(code), updated is not payload
    with state_file_lock(target):
        payload, updated = _plan()
        changed = updated is not payload
        if changed:
            save_json_file(target, updated, mode=0o600)
            reset_cache()
    return payload["codes"].get(code), updated["codes"].get(code), changed
