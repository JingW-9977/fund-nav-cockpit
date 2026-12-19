"""A 股交易日历 service(v1.6.36)。

SellModal「下单时段(15:00 前 / 后)」radio 切换时,前端调本 service 算 sell_date:
- 15:00 前 → sell_date = today (含 from_date 找下一个工作日,delta=0)
- 15:00 后 → sell_date = next workday after today (跳过 from_date,delta=1)

交易日口径委托 core.trading_calendar.is_trading_day(单一真源):
- A 股【交易所】交易日 = 周一~周五 − 交易所独有休市日 − 政府节假日(chinese_calendar)。
  ★ 调休补班的周六/周日是政府工作日(is_workday=True),但**交易所休市**(沪深不开市),
    故须排除 weekday>=5 —— 不能直接用 chinese_calendar.find_workday(它认补班周末为工作日,
    会把不可能成交的补班周六当卖出日,codex v1.6.53 P1 修正)。
  ★ 交易所独有休市日(政府工作日但沪深休市,如 2024-02-09)由 core.trading_calendar 补表。
- 覆盖范围 = 已安装 chinese-calendar 版本 + core/cn_calendar_overlay 覆盖层(上游未发版时的
  Plan B);跨年维护见 docs/DEPLOY.md §9.1
- 上游与覆盖层都未覆盖的年份降级 weekend-only(只跳周末不跳节假日),response 标 fallback=true 提示前端
"""
from datetime import date, timedelta
import logging

from fastapi import HTTPException

from core.trading_calendar import is_trading_day


logger = logging.getLogger(__name__)


def _fallback_find_workday(from_date: date, delta: int) -> date:
    """中国交易日历(上游 + 覆盖层)未覆盖年份时的降级算法:只跳周末(Sat/Sun),不识别节假日。

    语义对齐 chinese_calendar.find_workday:
    - delta=0:含 from_date 找下一个工作日(from_date 本身若是工作日则返回)
    - delta=N(N>0):跳过 from_date 后第 N 个工作日
    - delta=N(N<0):from_date 之前第 |N| 个工作日

    跨周末正确(weekend → next Mon);跨节假日**不准确**(日历未覆盖才走此路径,前端通过
    fallback=true 提示用户手动调日期)。
    """
    cur = from_date
    if delta == 0:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        return cur
    step = 1 if delta > 0 else -1
    remaining = abs(delta)
    while remaining > 0:
        cur += timedelta(days=step)
        while cur.weekday() >= 5:
            cur += timedelta(days=step)
        remaining -= 1
    return cur


def _is_exchange_session(d: date) -> bool:
    """d 是否 A 股【交易所】交易日。

    v1.8.11 起委托 core.trading_calendar.is_trading_day 单一真源(= 周一~周五 − 交易所独有
    休市日 − 政府节假日;调休补班周末排除,codex v1.6.53 P1)。上游 chinese_calendar 与覆盖层
    都不覆盖 d.year 时抛 NotImplementedError,由调用方捕获走 fallback。
    """
    return is_trading_day(d)


def _find_exchange_session(from_date: date, delta: int) -> date:
    """从 from_date 偏移 delta 找第 N 个交易所交易日(语义对齐 chinese_calendar.find_workday,
    但用交易所口径 = 排除调休补班周末)。

    - delta=0:含 from_date 找(from 本身是交易日则返回自身,否则前进到下一个)
    - delta>0:跳过 from_date 后第 delta 个
    - delta<0:from_date 之前第 |delta| 个
    可能抛 NotImplementedError(_is_exchange_session → is_workday 超界)。
    """
    cur = from_date
    if delta == 0:
        while not _is_exchange_session(cur):
            cur += timedelta(days=1)
        return cur
    step = 1 if delta > 0 else -1
    remaining = abs(delta)
    while remaining > 0:
        cur += timedelta(days=step)
        while not _is_exchange_session(cur):
            cur += timedelta(days=step)
        remaining -= 1
    return cur


def find_workday_payload(from_date_str: str, delta: int = 0, *, mutual: bool = False) -> dict:
    """返回 from_date 偏移 delta 天后的第 1 个 A 股【交易所】交易日(排除调休补班周末)。

    参数:
        from_date_str: YYYY-MM-DD 起始日
        delta: 偏移天数,语义对齐 chinese_calendar.find_workday(交易所口径)
            - 0:含 from_date 找(SellModal「15:00 前」走此值)
            - 1:跳过 from_date 找下一个(SellModal「15:00 后」走此值)
            - -1:from_date 之前最近一个交易日(暂未启用,留作扩展)

    返回:
        {"from": YYYY-MM-DD, "delta": int, "date": YYYY-MM-DD, "fallback": bool}
        fallback=True 表示中国交易日历(上游 + 覆盖层)不覆盖,走 weekend-only 算法,
        前端应显示「节假日数据未覆盖,周末仅跨 1 天」灰字提示。

    异常:
        HTTPException 400:from 日期格式非法。
    """
    try:
        from_date = date.fromisoformat(from_date_str)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"from 日期格式应为 YYYY-MM-DD: {e}",
        ) from e

    if mutual:
        from core.mutual_trades import dealing_day
        try:
            target = dealing_day(from_date, delta)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail="无法核实该日期对应的互认交易日") from exc
        return {"from": from_date_str, "delta": delta, "date": target.isoformat(), "fallback": False}

    fallback = False
    try:
        result_date = _find_exchange_session(from_date, delta)
    except NotImplementedError as e:
        logger.warning(
            "中国交易日历(上游 + 覆盖层)不覆盖 %d,降级 weekend-only 算法(from=%s, delta=%d): %s。"
            "升级 chinese_calendar 或录入覆盖层可恢复节假日感知(docs/DEPLOY.md §9.1)。",
            from_date.year,
            from_date_str,
            delta,
            e,
        )
        result_date = _fallback_find_workday(from_date, delta)
        fallback = True

    return {
        "from": from_date_str,
        "delta": delta,
        "date": result_date.isoformat(),
        "fallback": fallback,
    }
