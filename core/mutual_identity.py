"""互认份额的代码分流与已核实单价读取，不依赖网络及存储配置。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from core.timeutil import today_bjt


def is_mutual(code) -> bool:
    """前缀只用来分流。是否人民币必须另查目录。"""
    return isinstance(code, str) and re.fullmatch(r"968[0-9]{3}", code.strip()) is not None


def verified_actual(code, actual):
    """互认份额只用新取数路径核验过身份的价格；旧缓存留存但不用于计算。"""
    if not is_mutual(code):
        return actual
    if not isinstance(actual, Mapping) or actual.get("nav_only") is not True:
        return None
    try:
        _day(actual.get("date"))
        _nav(actual.get("nav"))
    except ValueError:
        return None
    return actual


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("净值日格式错误")
    if not date(1990, 1, 1) <= date.fromisoformat(value) <= today_bjt():
        raise ValueError("净值日越界")
    return value


def _nav(value):
    raw = str(value)
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,10})?", raw) or Decimal(raw) <= 0:
        raise ValueError("单位净值无效")
    return raw


def actual_of(entry, code):
    """读取缓存单价。普通基金保持原口径，互认基金不接受未经核验的旧值。"""
    actual = entry.get("actual") if isinstance(entry, Mapping) else None
    return verified_actual(code, actual) if isinstance(actual, Mapping) else None
