"""互认份额的代码分流、份额类别与已核实官方记录读取，不依赖网络及存储配置。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from core.timeutil import today_bjt

# 新取数路径整理出的完整官方记录（含前值、含息涨幅和分红判据）带这个来源标记。
# 只有单价的记录仍用 nav_only；两者都没有的旧缓存一律不采信。
OFFICIAL_SOURCE_KEY = "official_source"
OFFICIAL_SOURCE = "hk_mutual"
# 完整官方记录整理出的内部键：逐日证据（窗口里每个净值日的事实与核实状态）与整理时间。
# 两者只供入账账本内部核对，公开 payload 剥离。
MUTUAL_DAYS_KEY = "mutual_days"
MUTUAL_ASOF_KEY = "mutual_asof"
# 最新一天已核实时的每份现金分红字符串（没有分红为 "0"），供单份日收益直接加回。
OFFICIAL_DIVIDEND_KEY = "dividend"

HEDGE_HEDGED = "hedged"
HEDGE_UNHEDGED = "unhedged"
PAYOUT_DISTRIBUTION = "distribution"
PAYOUT_ACCUMULATION = "accumulation"
UNKNOWN = "unknown"

_DISTRIBUTION_KEYS = ("分派", "派息", "红利", "月派", "dist")
_ACCUMULATION_KEYS = ("累算", "累积", "累计", "acc")


def is_mutual(code) -> bool:
    """前缀只用来分流。是否人民币必须另查目录。"""
    return isinstance(code, str) and re.fullmatch(r"968[0-9]{3}", code.strip()) is not None


def verified_actual(code, actual):
    """互认份额只用新取数路径核验过身份的价格；旧缓存留存但不用于计算。"""
    if not is_mutual(code):
        return actual
    if not isinstance(actual, Mapping):
        return None
    if actual.get("nav_only") is not True and actual.get(OFFICIAL_SOURCE_KEY) != OFFICIAL_SOURCE:
        return None
    try:
        _day(actual.get("date"))
        _nav(actual.get("nav"))
    except ValueError:
        return None
    return actual


def price_only(code, actual) -> bool:
    """互认份额此刻是否只有单价。普通基金恒为 False。

    缺记录、旧缓存和仅单价的记录都算只有单价：这时不能参与估值、今日收益和入账。
    """
    if not is_mutual(code):
        return False
    checked = verified_actual(code, actual)
    return (checked is None or checked.get("nav_only") is True
            or checked.get(OFFICIAL_SOURCE_KEY) != OFFICIAL_SOURCE)


def entry_price_only(entry, code) -> bool:
    """按缓存条目判断，条目缺失或结构损坏时互认份额按只有单价处理。"""
    actual = entry.get("actual") if isinstance(entry, Mapping) else None
    return price_only(code, actual)


def share_class(*names) -> dict:
    """从目录名称读份额类别。名称没写明的项目记 unknown，不按前缀或注册地推断。

    对冲方式决定估值时要不要叠加汇率，写错会让每天的预估系统性偏移，
    所以只认名称里的明确字样；同一基金另有「非对冲」份额不能反推本份额已对冲。
    """
    text = " ".join(name for name in names if isinstance(name, str))
    lowered = text.lower()
    if "非对冲" in text:
        hedge = HEDGE_UNHEDGED
    elif "对冲" in text:
        hedge = HEDGE_HEDGED
    else:
        hedge = UNKNOWN
    distributes = any(key in lowered for key in _DISTRIBUTION_KEYS)
    accumulates = any(key in lowered for key in _ACCUMULATION_KEYS)
    if distributes == accumulates:
        payout = UNKNOWN
    else:
        payout = PAYOUT_DISTRIBUTION if distributes else PAYOUT_ACCUMULATION
    return {"hedge": hedge, "payout": payout}


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("净值日格式错误")
    if not date(1990, 1, 1) <= date.fromisoformat(value) <= today_bjt():
        raise ValueError("净值日越界")
    return value


_NAV_NOISE = Decimal("0.000000001")


def _nav(value):
    raw = str(value)
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,20})?", raw) or Decimal(raw) <= 0:
        raise ValueError("单位净值无效")
    if len(raw.partition(".")[2]) > 10:
        # 上游偶尔把 0.9501 给成 0.95009999999999994 这类二进制浮点尾巴。只在它离六位小数的
        # 整值不到十亿分之一时还原，其余超长小数仍判无效，不替上游猜价格。
        exact = Decimal(raw)
        rounded = exact.quantize(Decimal("0.000001"))
        if rounded <= 0 or abs(exact - rounded) > _NAV_NOISE:
            raise ValueError("单位净值无效")
        return format(rounded.normalize(), "f")
    return raw


def actual_of(entry, code):
    """读取缓存单价。普通基金保持原口径，互认基金不接受未经核验的旧值。"""
    actual = entry.get("actual") if isinstance(entry, Mapping) else None
    return verified_actual(code, actual) if isinstance(actual, Mapping) else None
