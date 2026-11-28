'申购费率默认值。'
from decimal import Decimal, InvalidOperation

from core.config import DEFAULT_BUY_FEE_RATE

CMB_PURCHASE_DISCOUNT = Decimal("0.1")
BASIS_CMB_DISCOUNT = "cmb_discount"
BASIS_FALLBACK = "fallback"                  # 原费率取不到，回落全局默认
# 原费率合理上界：天天基金第一档原费率实际在 0～1.6% 左右，超界视为上游异常，不据此算默认值。
_MAX_SOURCE_RATE = Decimal("0.05")


def _plain(value: Decimal) -> Decimal:
    """去尾随零的定点小数(0.00120 → 0.0012,0E-5 → 0),落盘与回显都不出现科学计数法。"""
    normalized = value.normalize()
    if normalized == 0:
        return Decimal(0)
    return Decimal(format(normalized, "f"))


def parse_percent_rate(value):
    """天天基金费率文本 → 小数费率:"1.20%" → 0.012、"0.00%" → 0;缺失 / "--" / 非法 / 越界 → None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.endswith("%"):
        return None
    try:
        pct = Decimal(text[:-1].strip())
    except InvalidOperation:
        return None
    if not pct.is_finite():
        return None
    rate = pct / Decimal(100)
    if rate < 0 or rate > _MAX_SOURCE_RATE:
        return None
    return _plain(rate)


def cmb_fee_rate(source_rate: Decimal) -> Decimal:

    return _plain(source_rate * CMB_PURCHASE_DISCOUNT)


def fallback_fee_rate() -> Decimal:
    return _plain(Decimal(str(DEFAULT_BUY_FEE_RATE)))


def _info(source) -> dict:
    if source is None:
        return {"fee_rate": fallback_fee_rate(), "source_rate": None,
                "discount": CMB_PURCHASE_DISCOUNT, "basis": BASIS_FALLBACK}
    return {"fee_rate": cmb_fee_rate(source), "source_rate": source,
            "discount": CMB_PURCHASE_DISCOUNT, "basis": BASIS_CMB_DISCOUNT}


def default_buy_fee(code, *, fetcher=None) -> dict:
    """没填费率时的默认申购费率 → `{"fee_rate", "source_rate", "discount", "basis"}`(Decimal 或 None)。

    取原费率会出网(结果按基金代码进程内缓存);调用方须在资金锁外调用。取不到(网络 / 上游 / 解析)
    回落全局默认，绝不因此让买入失败。"""
    if fetcher is None:
        from core.data import FETCHER as fetcher
    try:
        source = fetcher.fetch_purchase_source_rate(code)
    except Exception:  # noqa: BLE001 — 默认值兜底，取费率失败不影响买入
        source = None
    return _info(source)


def peek_default_buy_fee(code, *, fetcher=None):
    '只查进程内缓存、不出网：缓存里有这只的原费率结论(含「取不到」的短缓存)时返回与 `default_buy_fee`。'
    if fetcher is None:
        from core.data import FETCHER as fetcher
    try:
        hit, source = fetcher.peek_purchase_source_rate(code)
    except Exception:  # noqa: BLE001 — 只用于来源标注，失败按未命中
        return None
    return _info(source) if hit else None


def _percent(value: Decimal) -> str:
    return f"{format(_plain(value * 100), 'f')}%"


def describe(info: dict) -> str:

    if info.get("basis") == BASIS_CMB_DISCOUNT and info.get("source_rate") is not None:
        return (f"{_percent(info['fee_rate'])}(招行一折：原费率 {_percent(info['source_rate'])} × "
                f"{format(info['discount'], 'f')})")
    return f"{_percent(info['fee_rate'])}(原费率未取到，按默认)"
