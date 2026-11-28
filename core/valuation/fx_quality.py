"""汇率日变动的新鲜度契约；抓取层与计算层共用。"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from core.safe_num import safe_finite
from core.timeutil import BJT, parse_ymd

FX_MAX_AGE_SECONDS = 15 * 60
FX_FUTURE_TOLERANCE_SECONDS = 60
FX_SESSION_MAX_AGE_SECONDS = 7 * 86400


def fx_quote_is_current(info, *, now=None):
    """没有可靠源时间或跨过最大年龄的日涨幅不参与估值。"""
    if not isinstance(info, dict):
        return False
    timestamp = safe_finite(info.get("ts"))
    if timestamp is None or timestamp <= 0:
        return False
    age = (time.time() if now is None else now) - timestamp
    return -FX_FUTURE_TOLERANCE_SECONDS <= age <= FX_MAX_AGE_SECONDS


def fx_quote_matches_session(info, anchor, session_date):
    """汇率源报价落在锚的同一本地 session 日期，不能把周一汇率叠到周五指数。"""
    target = parse_ymd(session_date)
    timestamp = safe_finite(info.get("ts")) if isinstance(info, dict) else None
    if target is None or timestamp is None or timestamp <= 0:
        return False
    try:
        zone = ZoneInfo("America/New_York") if str(anchor).startswith("us") else BJT
        return datetime.fromtimestamp(timestamp, zone).date() == target
    except (ValueError, OverflowError, OSError):
        return False


def frozen_fx_quote_is_usable(record, anchor, session_date, anchor_change_pct, *, now=None):
    """仅延用已收盘且指数涨幅未变化的原场次汇率，不延长实时报价 TTL。"""
    if not isinstance(record, dict) or record.get("session_date") != session_date:
        return False
    captured_at = safe_finite(record.get("captured_at"))
    anchor_rate = safe_finite(anchor_change_pct)
    if captured_at is None or anchor_rate is None or anchor_rate != safe_finite(record.get("anchor_change_pct")):
        return False
    quote = record.get("quote")
    if not fx_quote_is_current(quote, now=captured_at) or not fx_quote_matches_session(quote, anchor, session_date):
        return False
    clock = time.time() if now is None else now
    if not -FX_FUTURE_TOLERANCE_SECONDS <= clock - captured_at <= FX_SESSION_MAX_AGE_SECONDS:
        return False
    target = parse_ymd(session_date)
    try:
        zone = ZoneInfo("America/New_York") if anchor.startswith("us") else BJT
        local_now = datetime.fromtimestamp(clock, zone)
        return target is not None and (
            local_now.date() > target or (local_now.date() == target and local_now.hour >= 16)
        )
    except (ValueError, OverflowError, OSError):
        return False
