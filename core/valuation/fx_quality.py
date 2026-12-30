"""汇率日变动的新鲜度契约；抓取层与计算层共用。"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from core.safe_num import safe_finite
from core.timeutil import BJT, parse_ymd
from core.valuation import session_schedule
from core.valuation.constants import _FX_CHANGE_PCT_CLAMP

_ET = ZoneInfo("America/New_York")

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


def us_session_close(session_date):
    """给有指数报价的场次取美东截止时刻。已知休市拒绝，表外年份不猜提前收盘。"""
    day = parse_ymd(session_date)
    if day is None or session_schedule.is_session_day("us", session_date) is False:
        return None
    hhmm = session_schedule.session_close_hhmm("us", session_date)
    return datetime(day.year, day.month, day.day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=_ET)


def us_final_quote(session_date, quote_time, *, now=None):
    """美股终值须由该证券本场的报价时刻证明，不能只凭采集时钟或其他证券收盘。"""
    close = us_session_close(session_date)
    stamp = str(quote_time or "")
    if close is None or len(stamp) not in (4, 6) or not stamp.isascii() or not stamp.isdigit():
        return False
    try:
        printed = close.replace(hour=int(stamp[:2]), minute=int(stamp[2:4]), second=int(stamp[4:] or 0))
        return close <= printed and printed.timestamp() <= (time.time() if now is None else now)
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def fx_change(info):
    """日涨跌的业务上限同时适用于实时、冻结和收盘回补。"""
    if not isinstance(info, dict) or isinstance(info.get("change_pct"), bool):
        return None
    pct = safe_finite(info.get("change_pct"))
    return pct if pct is not None and abs(pct) <= _FX_CHANGE_PCT_CLAMP else None


def fx_quote_matches_session(info, anchor, session_date):
    """汇率源报价落在锚的同一本地 session 日期，不能把周一汇率叠到周五指数。"""
    target = parse_ymd(session_date)
    timestamp = safe_finite(info.get("ts")) if isinstance(info, dict) else None
    if target is None or timestamp is None or timestamp <= 0:
        return False
    try:
        if str(anchor).startswith("us"):
            # 两个源均无可验证的业务日。即使美东尚未换日，收盘后也可能已经换昨收。
            close = us_session_close(session_date)
            return (close is not None and timestamp <= close.timestamp()
                    and datetime.fromtimestamp(timestamp, _ET).date() == target)
        return datetime.fromtimestamp(timestamp, BJT).date() == target
    except (ValueError, OverflowError, OSError):
        return False


def session_pair_is_valid(record, anchor, session_date, anchor_change_pct, *, now):
    """校验原配对本身。读旧缓存时也按源时间、采集时的新鲜度和指数涨幅重新核对。"""
    if not isinstance(record, dict) or record.get("session_date") != session_date:
        return False
    captured_at = safe_finite(record.get("captured_at"))
    anchor_rate = safe_finite(anchor_change_pct)
    if captured_at is None or anchor_rate is None or anchor_rate != safe_finite(record.get("anchor_change_pct")):
        return False
    quote = record.get("quote")
    return (fx_change(quote) is not None and fx_quote_is_current(quote, now=captured_at)
            and fx_quote_matches_session(quote, anchor, session_date)
            and -FX_FUTURE_TOLERANCE_SECONDS <= now - captured_at <= FX_SESSION_MAX_AGE_SECONDS)


def frozen_fx_quote_is_usable(record, anchor, session_date, anchor_change_pct, *, now=None):
    """仅延用已收盘且指数涨幅未变化的原场次汇率，不延长实时报价 TTL。"""
    clock = time.time() if now is None else now
    if not session_pair_is_valid(record, anchor, session_date, anchor_change_pct, now=clock):
        return False
    if anchor.startswith("us"):
        return clock >= us_session_close(session_date).timestamp()
    target = parse_ymd(session_date)
    try:
        local_now = datetime.fromtimestamp(clock, BJT)
        return target is not None and (
            local_now.date() > target or (local_now.date() == target and local_now.hour >= 16)
        )
    except (ValueError, OverflowError, OSError):
        return False
