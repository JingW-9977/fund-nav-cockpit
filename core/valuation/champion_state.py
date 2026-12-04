"""冠军状态:每只基金现在的冠军是谁(v1.15.2,统一估值系统分支三;合同见 docs/VALUATION_BRANCH3.md)。

文件 ``data/valuation_champion/state.json`` 由进程外的每周冠军管理任务(``scripts/valuation_champion.py``)
单写、原子替换;主服务只读。本模块是读取与校验的唯一实现,写入方发布前也用同一份校验。

    {"schema": 1, "seq": 4, "updated_at": "2026-12-21T02:00:05Z", "as_of": "2026-12-18",
     "protocol_digest": "<评价协议摘要>",
     "funds": {"005962": {"lab": "cn", "champion": "lab_combo_core", "previous": "",
                          "since": "2026-12-21", "cooldown_until": "2027-01-19", "retired": {},
                          "tries": {}}}}

- ``champion``:候选名;空串表示冠军是现行算法(从没换过,或已回退)。
- ``previous``:上一任冠军(回退检验要比的对象);空串表示现行算法。
- ``since`` / ``cooldown_until``:最近一次切换的生效日、冷却期最后一天(没切换过为空串)。
- ``retired``:回退后被换下、暂不参评的候选 → 可以重新参评的日期。
- ``tries``:挑战者 → 历次参评的评价日(跨周重试预算用);空串那一项是「现行算法作为回退对象」的参评记录。

文件不存在 = 所有基金的冠军都是现行算法;读不懂 = 同样处理并记一条错误日志。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path
from threading import RLock

from core.config import DATA_DIR
from core.valuation import registry

logger = logging.getLogger(__name__)

STATE_DIR = Path(DATA_DIR) / "valuation_champion"
STATE_FILE = STATE_DIR / "state.json"
SCHEMA = 1
_MAX_BYTES = 8 * 1024 * 1024
_CODE_RE = re.compile(r"^\d{6}$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_TOP_KEYS = frozenset({"schema", "seq", "updated_at", "as_of", "protocol_digest", "funds"})
_FUND_KEYS = frozenset({"lab", "champion", "previous", "since", "cooldown_until", "retired", "tries"})

_LOCK = RLock()
_CACHE = {"key": None, "funds": {}, "loaded": False}
_READ_FAILURES: dict[Path, type[Exception]] = {}


class StateFormatError(ValueError):
    """冠军状态文件结构不对。"""


def _iso_day(value, *, allow_empty=False) -> bool:
    if value == "" and allow_empty:
        return True
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _fund(code, raw) -> dict:
    if not isinstance(code, str) or not _CODE_RE.match(code):
        raise StateFormatError(f"bad fund code: {code!r}")
    if not isinstance(raw, dict) or set(raw) != _FUND_KEYS:
        raise StateFormatError(f"{code}: keys do not match the schema")
    lab, champion = raw["lab"], raw["champion"]
    # 先核类型再查名单:名单是集合,列表、字典这类值拿去查会直接抛 TypeError(不是格式错误,调用方接不住)。
    if not isinstance(lab, str) or lab not in registry.LAB_NAMES:
        raise StateFormatError(f"{code}: unknown lab")
    if not isinstance(champion, str) or not isinstance(raw["previous"], str):
        raise StateFormatError(f"{code}: champion and previous must be strings")
    names = {item.name for item in registry.lab_candidates(lab)}
    if champion != "" and champion not in names:
        raise StateFormatError(f"{code}: champion is not a registered candidate")
    previous = raw["previous"]
    if previous != "" and (previous not in names or previous == champion):
        raise StateFormatError(f"{code}: bad previous champion")
    if not _iso_day(raw["since"], allow_empty=True) or not _iso_day(raw["cooldown_until"], allow_empty=True):
        raise StateFormatError(f"{code}: bad dates")
    if (champion != "") and raw["since"] == "":
        raise StateFormatError(f"{code}: a champion needs its switch date")
    retired, tries = raw["retired"], raw["tries"]
    if not isinstance(retired, dict) or not all(
            isinstance(name, str) and name in names and _iso_day(day) for name, day in retired.items()):
        raise StateFormatError(f"{code}: bad retired map")
    if not isinstance(tries, dict) or not all(
        isinstance(name, str) and (name == "" or name in names)
        and isinstance(days, list) and all(_iso_day(day) for day in days)
        for name, days in tries.items()
    ):
        raise StateFormatError(f"{code}: bad tries map")
    return raw


def parse(payload) -> dict:
    """整份文件的严格校验 → ``funds`` 映射;任何一处不对整份都不要。"""
    if not isinstance(payload, dict) or set(payload) != _TOP_KEYS:
        raise StateFormatError("top-level keys do not match the schema")
    if payload["schema"] != SCHEMA or isinstance(payload["schema"], bool):
        raise StateFormatError("unknown schema")
    seq = payload["seq"]
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise StateFormatError("bad seq")
    if not isinstance(payload["updated_at"], str) or not _iso_day(payload["as_of"], allow_empty=True):
        raise StateFormatError("bad timestamps")
    digest = payload["protocol_digest"]
    if not isinstance(digest, str) or not (digest == "" or _HEX_RE.match(digest)):
        raise StateFormatError("bad protocol digest")
    funds = payload["funds"]
    if not isinstance(funds, dict):
        raise StateFormatError("funds must be an object")
    return {code: _fund(code, raw) for code, raw in funds.items()}


def empty_payload() -> dict:
    return {"schema": SCHEMA, "seq": 0, "updated_at": "", "as_of": "", "protocol_digest": "", "funds": {}}


def read_payload(path: Path | None = None, *, missing_ok: bool = True) -> dict:
    """读出并校验;默认在文件不存在时返回空白状态。结构不对抛 ``StateFormatError``。"""
    target = Path(path) if path is not None else STATE_FILE
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        if not missing_ok:
            raise
        return empty_payload()
    if len(raw) > _MAX_BYTES:
        raise StateFormatError("state file is too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StateFormatError("state file is not valid JSON") from exc
    parse(payload)
    return payload


def _stamp(target: Path):
    try:
        stat = target.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def load(path: Path | None = None) -> dict:
    """主服务用的只读入口:``{代码: 状态}``。读不懂或读不了一律当作「都是现行算法」。"""
    target = Path(path) if path is not None else STATE_FILE
    with _LOCK:
        try:
            stamp = _stamp(target)
            key = (str(target), stamp)
            if _CACHE["loaded"] and _CACHE["key"] == key and target not in _READ_FAILURES:
                return _CACHE["funds"]
            try:
                funds = parse(read_payload(target, missing_ok=False)) if stamp is not None else {}
            except StateFormatError as exc:
                logger.error("冠军状态文件读不懂(%s)，本轮按现行算法", exc)
                funds = {}
        except Exception as exc:
            # 只记失败类型供连续报错去重；本轮的空结果不进内容缓存。
            if _READ_FAILURES.get(target) is not type(exc):
                _READ_FAILURES[target] = type(exc)
                problem = "读不出" if isinstance(exc, OSError) else "处理出错"
                logger.error("冠军状态文件%s(%s)，本轮按现行算法，下次重读", problem, type(exc).__name__)
            return {}
        _READ_FAILURES.pop(target, None)
        _CACHE.update(key=key, funds=funds, loaded=True)
        return funds


def display_champion(code, path: Path | None = None):
    """这只基金的冠军 → ``(实例, 候选名)``;冠军是现行算法(或没有状态)返回 None。"""
    fund = load(path).get(code)
    if not fund or not fund["champion"]:
        return None
    return fund["lab"], fund["champion"]


def reset_cache() -> None:
    with _LOCK:
        _READ_FAILURES.clear()
        _CACHE.update(key=None, funds={}, loaded=False)
