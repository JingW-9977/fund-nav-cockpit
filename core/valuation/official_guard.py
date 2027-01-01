'官净日期单调守卫。'
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from core import cache_schema
from core.timeutil import parse_ymd

SOURCE_PROCESS_CACHE = "process_cache"
SOURCE_NETWORK = "network"
SOURCE_DISK_FALLBACK = "disk_fallback"


@dataclass(frozen=True)
class GuardDecision:
    accept: bool
    reason: str


def _finite_positive_nav(value) -> bool:
    if isinstance(value, bool):
        return False
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return number.is_finite() and number > 0


def basic_valid(actual, today: date) -> bool:
    """基础有效性:`date` 可解析且不晚于 `today`(北京日期),`nav` 为有限正数。不看 rate / 标签。"""
    if not isinstance(actual, Mapping):
        return False
    day = parse_ymd(actual.get("date"))
    if day is None or day > today:
        return False
    return _finite_positive_nav(actual.get("nav"))


def behind(actual, floor, today):
    """账本只提供日期下限，不从账本拼装缺失的官净字段。"""
    day = parse_ymd(actual.get("date")) if isinstance(actual, Mapping) else None
    minimum = parse_ymd(floor)
    return bool(day and minimum and day < minimum <= today)


def decide(current, candidate, *, from_network: bool, today: date) -> GuardDecision:
    """盘上 `current` 与候选 `candidate` → 是否允许写回。"""
    # 首次抓取、进程命中也要验证，不能等下一份正确净值来纠错。
    if not basic_valid(candidate, today):
        return GuardDecision(False, "invalid_candidate")
    if not isinstance(current, Mapping):
        return GuardDecision(True, "no_baseline")
    cand_day = parse_ymd(candidate["date"])
    cur_day = parse_ymd(current.get("date"))
    if cur_day is None:
        return GuardDecision(True, "baseline_date_unparseable")
    if (cand_day == cur_day and not from_network
            and not cache_schema.same_persisted(current, candidate)):
        # 同日没有上游修订序号。进程旧副本不能推翻已经提交的修订。
        return GuardDecision(False, "same_day_cache_conflict")
    if cand_day >= cur_day:
        return GuardDecision(True, "not_older")
    if from_network:
        if not basic_valid(current, today):
            return GuardDecision(True, "baseline_invalid_corrected")
        return GuardDecision(False, "network_older_than_disk")
    return GuardDecision(False, "process_cache_older_than_disk")
