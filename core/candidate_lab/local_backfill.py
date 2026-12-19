"""海外记账台本币长历史的每实例、每日补取额度。普通近期重算不走这个队列。"""
from __future__ import annotations

from datetime import date, timedelta

from core.candidate_lab import contract, models

NO_GROWTH_LIMIT = 3


def usable_days(history, code):
    """只统计有实际读数的本币日期，空格和非法数字都不是新增样本。"""
    return {day for day, value in (history.get("local:" + code) or {}).items()
            if not isinstance(value, bool) and models.finite(value) is not None and _day(day)}


def _day(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def valid(state):
    if (not isinstance(state, dict) or type(state.get("schema")) is not int
            or state["schema"] != 1 or not _day(state.get("day"))):
        return False
    used, retry = state.get("used"), state.get("retry")
    if (not isinstance(used, list) or not all(isinstance(code, str) and code for code in used)
            or len(set(used)) != len(used) or not isinstance(retry, dict)):
        return False
    stopped = state.get("stopped")
    if not isinstance(stopped, dict) or set(stopped) & set(retry):
        return False
    return (all(isinstance(code, str) and code and isinstance(row, dict)
                and type(row.get("failures")) is int and 0 < row["failures"] < NO_GROWTH_LIMIT
                and _day(row.get("after")) for code, row in retry.items())
            and all(isinstance(code, str) and code and isinstance(days, list)
                    and all(_day(day) for day in days) for code, days in stopped.items()))


def forget(state, codes):
    """补齐、旧历史有进展或主动回填后移除失败记录，当晚用过的额度保留。"""
    for code in codes:
        state["retry"].pop(code, None)
        state["stopped"].pop(code, None)


def _history_extended(before, days):
    """从无到有、补到更早日期或填上原区间的缺口。只追加最新行情不能证明旧历史可取。"""
    if not before:
        return bool(days)
    added = days.difference(before)
    return bool(added) and min(added) < max(before)


def reserve(previous, waiting, today: date, limit: int):
    """先预占再请求。请求中断等同未补足，同一天不重复占用，回拨时保留较新的额度。"""
    stamp = today.isoformat()
    if previous and previous["day"] > stamp:
        return [], previous
    retry = dict(previous["retry"]) if previous else {}
    stopped = dict(previous["stopped"]) if previous else {}
    for code, dates in waiting.items():
        if code in stopped and _history_extended(stopped[code], dates):
            del stopped[code]
    used = list(previous["used"]) if previous and previous["day"] == stamp else []
    ready = [code for code in set(waiting) - set(used) - set(stopped)
             if code not in retry or retry[code]["after"] <= stamp]
    # 从未尝试的优先，其次最早到期的。已达标的由调用方清理，失败不再每晚占用额度。
    ready.sort(key=lambda code: (retry.get(code, {}).get("after", ""), code))
    selected = ready[:max(0, limit - len(used))]
    for code in selected:
        failures = retry.get(code, {}).get("failures", 0) + 1
        if failures >= NO_GROWTH_LIMIT:
            stopped[code] = sorted(waiting[code])
            retry.pop(code, None)
        else:
            retry[code] = {"failures": failures, "after": (today + timedelta(days=failures)).isoformat()}
    return selected, {"schema": 1, "day": stamp, "used": used + selected, "retry": retry, "stopped": stopped}


def settle(state, history, waiting, selected):
    """正常累积达标或长回填确实补到历史时清掉连续失败计数。"""
    progressed = []
    for code in set(state["retry"]) | set(state["stopped"]):
        days = usable_days(history, code)
        if len(days) >= contract.TRAIN_MIN_ROWS or (code in selected and _history_extended(waiting[code], days)):
            progressed.append(code)
    forget(state, progressed)
    return progressed
