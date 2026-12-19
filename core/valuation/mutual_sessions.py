"""互认白天参照的净值日、场次、预测与学习资格。纯计算，无全局写入。

休市错开时先把每场收盘涨幅（人民币口径）记在份额自身的量化缓存，随其版本比较后落盘。
双开日只在前序场次齐全时做复利累计，不拿多场结果训练单场参数。
"""
from __future__ import annotations

from datetime import date, timedelta
from math import prod

from core import trading_calendar
from core.safe_num import safe_finite
from core.valuation import regions, session_schedule

JOINT = "joint"
MEAN = "mutual_mean"
QUOTES_KEY = "mutual_day_closes"


def _day(value):
    if isinstance(value, str) and len(value) in (8, 10):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _open(day, market):
    if market == "hk":
        return session_schedule.is_hk_session_day(day.strftime("%Y%m%d"))
    try:
        return trading_calendar.is_trading_day(day)
    except NotImplementedError:
        return None


def preceding_joint(target, *, require_open=True):
    """上一共同开市日。只有回看已收盘估值时，查询日才可以是休市日。"""
    day = _day(target)
    if not day:
        return None
    joint = regions.is_mutual_dealing_day(day)
    if joint is None or (require_open and not joint):
        return None
    for _ in range(62):
        day -= timedelta(days=1)
        opened = regions.is_mutual_dealing_day(day)
        if opened is None:
            return None
        if opened:
            return day
    return None


def market_sessions(target, market):
    """本净值日涵盖的所有参照市场交易日。"""
    day = _day(target)
    prev = preceding_joint(target)
    if not prev or market not in ("cn", "hk"):
        return None
    days = []
    while prev < day:
        prev += timedelta(days=1)
        opened = _open(prev, market)
        if opened is None:
            return None
        if opened:
            days.append(prev.strftime("%Y%m%d"))
    return days


def learning_gate(target, market):
    if market == "mean":
        # 每个共同开市日只生成一笔含息均值，单边开市不是额外指数场次。
        return None if preceding_joint(target) else "session_calendar_unknown"
    if market == "us":
        from core.valuation import nav_alignment, overseas_sessions
        if preceding_joint(target) is None:
            return "session_calendar_unknown"
        return overseas_sessions.multi_session_gate(
            str(target).replace("-", ""), nav_alignment.NAV_DAY_MODE_MUTUAL_SAME,
        )
    sessions = market_sessions(target, market)
    if not sessions:
        return "session_calendar_unknown"
    return "multi_session_target" if len(sessions) != 1 else None


def latest_mean(actual):
    """取最新五个连续净值日的已核实含息涨跌，待核日不能跳过。"""
    from core.valuation.official_window import compact_ymd, daily_conclusions
    facts = daily_conclusions(actual)
    if not facts or len(facts) < 5 or max(facts) != compact_ymd(actual.get("date")):
        return None
    recent = sorted(facts)[-5:]
    for earlier, later in zip(recent, recent[1:]):
        if preceding_joint(later) != _day(earlier):
            return None
    rates = [safe_finite(facts[key].get("rate")) for key in recent]
    if None in rates:
        return None
    mean = safe_finite(sum(rates) / len(rates))
    return round(mean, 4) if mean is not None else None


def close_stamp(quote, market, raw, now):
    """同一场已收到的收盘时间。当前时钟、报价日期和交易所收市时间都要吻合。"""
    if not isinstance(quote, dict) or not _day(raw) or quote.get("date") != raw:
        return None
    close = session_schedule.session_close_hhmm("hk", raw) if market == "hk" else "1500"
    stamp = str(quote.get("time") or "")[:4]
    if (close and len(stamp) == 4 and stamp.isdigit() and close <= stamp <= "2359" and stamp[2:] < "60"
            and now.strftime("%Y%m%d%H%M") >= raw + stamp):
        return stamp
    return None


def daytime_rate(entry, strategy, quote, rate, fx, now):
    """只在共同开市日展示。错开的收盘场次写入原份额，缺场就留空。"""
    missing = (None, 0.0)
    if rate is None or not isinstance(quote, dict) or not isinstance(entry, dict):
        return missing
    anchor = strategy["anchor"]
    market = "hk" if regions.is_real_hk_anchor(anchor) else "cn"
    raw = quote.get("date")
    day = _day(raw)
    today = now.date()
    if not day or raw != day.strftime("%Y%m%d") or day > today or _open(day, market) is not True:
        return missing
    if rate <= -100 or rate - fx <= -100:
        return missing
    joint = regions.is_mutual_dealing_day(day)
    table = entry.get(QUOTES_KEY)
    table = table if isinstance(table, dict) else {}
    if joint is False:
        # 只保留最终收盘报价，不以开盘或中途观察补造缺场。半日盘按当日表。
        stamp = close_stamp(quote, market, raw, now)
        if stamp:
            previous = table.get(raw)
            if not isinstance(previous, dict) or str(previous.get("time", "")) <= stamp:
                clean = {k: v for k, v in table.items() if _day(k)}
                clean[raw] = {"anchor": anchor, "hedge": strategy.get("fx_hedged"), "time": stamp,
                              "rate": rate, "local": rate - fx}
                entry[QUOTES_KEY] = {key: clean[key] for key in sorted(clean)[-62:]}
        return missing
    if day != today:
        # 不把旧报价当实时重算。展示端单独回看已保存的上个共同开市日收盘估值。
        return missing
    sessions = market_sessions(raw, market)
    if not sessions or sessions[-1] != raw:
        return missing
    rates, local = [rate], [rate - fx]
    for date_key in sessions[:-1]:
        saved = table.get(date_key)
        if (not isinstance(saved, dict) or saved.get("anchor") != anchor
                or saved.get("hedge") is not strategy.get("fx_hedged")):
            return missing
        for dest, field in ((rates, "rate"), (local, "local")):
            value = safe_finite(saved.get(field))
            if value is None or value <= -100:
                return missing
            dest.append(value)
    if len(rates) == 1:
        return rate, fx
    total = safe_finite((prod(1 + v / 100 for v in rates) - 1) * 100)
    index = safe_finite((prod(1 + v / 100 for v in local) - 1) * 100)
    if total is None or index is None:
        return missing
    return round(total, 6), round(total - index, 6)
