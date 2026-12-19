"""收益日历(月度收益)纯计算内核。

只消费已经加载好的份额时间线与官方复权净值事实，不触网、不读写文件，也不依赖
``web``。金额全程 :class:`~decimal.Decimal`；日收益在内核里按 0.01 元四舍五入，月、年
只累加量化后的日收益，固化前后同一天的金额与各级合计都不会因舍入顺序而变。

口径与收益走势(:mod:`core.portfolio_returns`)同源：

* 网格 = 持有期内各基金官方净值日 ∪ 应有净值日(A 股交易日；日历未覆盖的工作日也算)。
  所有基金都缺净值的交易日同样进网格，缺口不会被并进下一个有净值的日子、挪到别的月份。
  净值日 D 的收益属于上一网格日收盘所持份额(D 日买入不享 D 日收益，D 日卖出仍享)。
* 单基金区间收益 = 份额 × 区间起点官方单位净值 × (复权财富指数之比 − 1)。现金分红由
  复权指数计入，官方份额折算 / 红利再投由份额时间线吸收。
* 区间端点没有当日官净时，只有「端点与上一笔官净之间全部是已确认休市日」才承接上一笔
  官净：周末、A 股休市日，以及单一美股市场基金按净值适用日映射后对应美股场次全部休市
  (NYSE 休市表)的净值日。端点之后必须已有官净(否则是最新未公布)。其余缺口——最新
  未公布、抓取失败、正常净值日缺记录——一律未确认：不按 0 计，也不把缺口两侧的变化
  挪到后一天冒充当天收益。
* 每天给出状态：complete(全部持有基金已确认)/ partial(有历史缺口或抓取失败未确认)/
  pending(只差尚未公布的最新官净)。当日金额只累加已确认部分；月份、年度据此标完整性，
  一笔已确认金额都没有的月份 / 年度金额为 None。没有任何持仓的日子不出行。
* 份额依据未经流水核实的区间标近似：流水对不平、期初份额靠倒推的基金整段持有期都算；
  流水日期被顺延到下一官净日的基金，只标份额取决于这次顺延的区间。顺延按原记录日参与
  网格，并按原记录日核对两端官净：首笔买入恰逢缺净值日时，受影响区间照样出行、标缺失。
* ``frozen`` 里的日期按固化金额计入、不再重算；不在当前网格里的固化日(例如相关基金已
  删除)照样投影，历史金额不随持仓变动消失。
* ``unsettled_buys``(v1.14.2)给出各基金最早一笔**尚未结算**买入的买入日：这笔买入从买入日的
  下一个净值日起就该享有收益，份额却要等官净公布后才落账。买入日之后的净值日一律标 pending、
  不算完整——否则这些天会先被其它基金凑成「完整」而固化，买入落账后再也补不进去。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Mapping, Sequence

from core.mutual_identity import is_mutual
from core.portfolio_returns import (
    PRECISION_INFERRED,
    PRECISION_UNAVAILABLE,
    REASON_CASH_FLOW_DATE_ADJUSTED,
    REASON_OPENING_SHARES_INFERRED,
    REASON_TRANSACTIONS_UNRECONCILED,
    SHARES_DUST,
    ZERO,
    OfficialNavPoint,
    OfficialNavSeries,
    ShareTimeline,
)
from core.trading_calendar import is_trading_day
from core.valuation import nav_alignment, regions, session_schedule


ALGORITHM_VERSION = "monthly_official_earnings_v1"

DAY_COMPLETE = "complete"
DAY_PARTIAL = "partial"
DAY_PENDING = "pending"

PERIOD_COMPLETE = "complete"
PERIOD_PARTIAL = "partial"
PERIOD_IN_PROGRESS = "in_progress"

# 近似原因的展示顺序。
APPROXIMATE_REASONS = (
    REASON_TRANSACTIONS_UNRECONCILED,
    REASON_OPENING_SHARES_INFERRED,
    REASON_CASH_FLOW_DATE_ADJUSTED,
)

PNL_QUANTUM = Decimal("0.01")
_ZERO_MONEY = Decimal("0.00")

# 中国连休最长约 9 天；映射到同一净值日的美股场次不会早于这个窗口。
_SESSION_LOOKBACK_DAYS = 14
# 建仓日落在周末 / 长假时，往前找应有净值日作网格基线的窗口。
_BASELINE_LOOKBACK_DAYS = 15

_STATE_OFFICIAL = "official"
_STATE_CARRIED = "carried"
_STATE_PENDING = "pending"
_STATE_MISSING = "missing"


@dataclass(frozen=True)
class EarningsFund:
    """一只参与收益日历的基金。

    ``us_nav_day_mode``：单一美股市场基金填其净值适用日模式，用于核对 NYSE 休市；其他
    基金为 None(没有可确认的海外休市表，缺口一律未确认)。
    ``nav_stale``：本轮官净刷新失败、只能用缓存里的旧官净；最后一笔官净之后的日子按
    抓取失败未确认，而不是「尚未公布」。
    """

    code: str
    timeline: ShareTimeline
    nav: OfficialNavSeries
    us_nav_day_mode: str | None = None
    nav_stale: bool = False


def timeline_approximate_reasons(timeline: ShareTimeline) -> tuple[str, ...]:
    """整段持有期都只能近似的原因：流水对不平，或期初份额没有交易记录佐证。"""

    if timeline.precision != PRECISION_INFERRED:
        return ()
    reasons = []
    if timeline.reason == REASON_TRANSACTIONS_UNRECONCILED:
        reasons.append(REASON_TRANSACTIONS_UNRECONCILED)
    if timeline.opening_shares is not None and timeline.opening_shares > SHARES_DUST:
        reasons.append(REASON_OPENING_SHARES_INFERRED)
    return tuple(reasons)


def timeline_is_approximate(timeline: ShareTimeline) -> bool:
    """份额时间线的持有期是否只能近似(残差来源不明，或期初份额靠倒推)。"""

    return bool(timeline_approximate_reasons(timeline))


def _flow_date_adjusted_at(timeline: ShareTimeline, day: date) -> bool:
    """``day`` 收盘份额是否取决于某笔流水的日期顺延(记录日 ≤ day < 生效日)。"""

    return any(raw <= day < effective for raw, effective in timeline.adjusted_flows)


def quantize_pnl(value: Decimal) -> Decimal:
    """日收益统一按 0.01 元四舍五入；固化值与重算值走同一个量化。"""

    with localcontext() as ctx:
        ctx.prec = 60
        quantized = value.quantize(PNL_QUANTUM, rounding=ROUND_HALF_UP)
    return _ZERO_MONEY if quantized == 0 else quantized


def _cn_trading_day(day: date) -> bool | None:
    try:
        return is_trading_day(day)
    except (NotImplementedError, ValueError):
        return None  # 日历未覆盖：不把未知日期认作休市


def us_sessions_closed_for_nav_day(nav_day: date, mode: str) -> bool | None:
    """映射到 ``nav_day`` 这个净值日的美股场次是否全部休市。

    True = 全部休市(该日本就不该有新净值)；False = 至少一场开市；None = 休市表未覆盖、
    映射不出任何场次等无法判断的情形，调用方必须按未确认处理。
    """

    target = nav_day.strftime("%Y%m%d")
    found = False
    for offset in range(_SESSION_LOOKBACK_DAYS + 1):
        compact = (nav_day - timedelta(days=offset)).strftime("%Y%m%d")
        if nav_alignment.us_session_nav_date(compact, mode) != target:
            continue
        found = True
        session_open = session_schedule.is_us_session_day(compact)
        if session_open is None:
            return None
        if session_open:
            return False
    return True if found else None


def _gap_is_confirmed_closure(fund: EarningsFund, last_nav_day: date, target: date) -> bool:
    """(上一笔官净, target] 之间每一天都必须是该基金已确认的休市日。"""

    day = last_nav_day + timedelta(days=1)
    while day <= target:
        if day.weekday() < 5:
            cn_open = _cn_trading_day(day)
            if cn_open is None:
                return False
            if cn_open:
                if is_mutual(getattr(fund, "code", None)):
                    if regions.is_mutual_dealing_day(day) is not False:
                        return False
                elif fund.us_nav_day_mode is None:
                    return False
                elif us_sessions_closed_for_nav_day(day, fund.us_nav_day_mode) is not True:
                    return False
        day += timedelta(days=1)
    return True


def _confirmed_point(fund: EarningsFund, day: date) -> tuple[OfficialNavPoint | None, str]:
    nav = fund.nav
    exact = nav.exact(day)
    if exact is not None:
        return exact, _STATE_OFFICIAL
    last_day = nav.last_day
    if last_day is None:
        return None, _STATE_MISSING
    if day > last_day:
        # 后面还没有官净：只能是未公布；刷新失败时如实标抓取失败，不冒充「未公布」。
        return None, _STATE_MISSING if fund.nav_stale else _STATE_PENDING
    prior = nav.at_or_before(day)
    if prior is None:
        return None, _STATE_MISSING
    if _gap_is_confirmed_closure(fund, prior.day, day):
        return prior, _STATE_CARRIED
    return None, _STATE_MISSING


def _interval_pnl(shares: Decimal, start: OfficialNavPoint, end: OfficialNavPoint) -> Decimal | None:
    if start.wealth <= 0 or start.nav <= 0 or start.segment != end.segment:
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            value = shares * start.nav * (end.wealth / start.wealth - 1)
    except (ArithmeticError, InvalidOperation):
        return None
    return value if value.is_finite() else None


def _expected_nav_days(start: date, end: date) -> set[date]:
    """[start, end] 内应有官净的日子：A 股交易日，以及日历未覆盖、无法确认休市的工作日。"""

    days: set[date] = set()
    day = start
    while day <= end:
        if day.weekday() < 5 and _cn_trading_day(day) is not False:
            days.add(day)
        day += timedelta(days=1)
    return days


def _grid(funds: Sequence[EarningsFund], end_day: date, unsettled: Mapping[str, date]) -> list[date]:
    holding_days = [
        step_day
        for fund in funds
        for step_day, shares in fund.timeline.steps
        if shares > SHARES_DUST
    ]
    # 被顺延的流水按原记录日参与网格：首笔买入记在缺净值日、被顺延到下一官净日时，
    # 受顺延影响的区间同样要出行，不能因网格从生效日才开始而被跳过。
    holding_days.extend(raw for fund in funds for raw, _effective in fund.timeline.adjusted_flows)
    # 仅有在途申购时也需要买入日作基线。未知日期哨兵只阻止固化，不能拿来生成两千年日历。
    holding_days.extend(day for day in unsettled.values() if date.min < day < end_day)
    if not holding_days:
        return []
    holding_start = min(holding_days)
    nav_days = {
        point.day
        for fund in funds
        for point in fund.nav.points
        if point.day <= end_day
    }
    baseline_start = date.fromordinal(max(1, holding_start.toordinal() - _BASELINE_LOOKBACK_DAYS))
    expected = _expected_nav_days(baseline_start, end_day)
    candidates = sorted(nav_days | expected)
    if not candidates:
        return []
    before = [day for day in candidates if day <= holding_start]
    baseline = before[-1] if before else candidates[0]
    return [day for day in candidates if day >= baseline]


def _month_key(day: date) -> str:
    return day.isoformat()[:7]


def _month_last_day(month: str) -> date:
    year, mon = int(month[:4]), int(month[5:7])
    first_next = date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
    return first_next - timedelta(days=1)


def _frozen_row(day: date, amount: Decimal) -> dict:
    return {
        "date": day,
        "pnl": amount,
        "status": DAY_COMPLETE,
        "confirmed": True,
        "missing_codes": [],
        "pending_codes": [],
        "approximate_codes": [],
        "frozen": True,
    }


def build_monthly_earnings(
    funds: Sequence[EarningsFund],
    *,
    end_day: date,
    frozen: Mapping[date, Decimal] | None = None,
    unsettled_buys: Mapping[str, date] | None = None,
) -> dict:
    """按官方净值日逐日计算组合收益，并汇总成带完整性标记的月度 / 年度结果。

    返回值仍含 Decimal 与 ``date``；日收益已量化到 0.01 元，序列化交给服务层。
    """

    # 互认份额的未核实日和未结算申购同样挡住固化，原来已固化的日子照旧投影。
    frozen_days = {
        day: quantize_pnl(amount)
        for day, amount in (frozen or {}).items()
        if day <= end_day
    }
    usable = [fund for fund in funds if fund.timeline.precision != PRECISION_UNAVAILABLE]
    by_code = {fund.code: fund for fund in usable}
    unknown_codes = sorted({
        fund.code for fund in funds if fund.timeline.precision == PRECISION_UNAVAILABLE
    })
    nav_unavailable = sorted({fund.code for fund in usable if not fund.nav.points})
    whole_period = {fund.code: timeline_approximate_reasons(fund.timeline) for fund in usable}
    approximate_seen: dict[str, set[str]] = {}

    grid = _grid(usable, end_day, unsettled_buys or {})
    rows: dict[date, dict] = {}
    for previous_day, current_day in zip(grid, grid[1:]):
        if current_day in frozen_days:
            continue  # 固化日统一在下面投影
        total = ZERO
        held = bool(unknown_codes)
        confirmed = False
        missing: set[str] = set(unknown_codes)
        pending: set[str] = set()
        approximate: set[str] = set()
        for fund in usable:
            shares = fund.timeline.shares_at(previous_day)
            # 顺延与否会改变这一区间的起点份额(包括顺延后恰好 0 份)：无论哪种都标近似，
            # 两端官净照常核对——按原记录日持有时缺的官净如实标缺失 / 待公布。
            adjusted = _flow_date_adjusted_at(fund.timeline, previous_day)
            if shares <= SHARES_DUST and not adjusted:
                continue
            held = True
            reasons = set(whole_period[fund.code]) if shares > SHARES_DUST else set()
            if adjusted:
                reasons.add(REASON_CASH_FLOW_DATE_ADJUSTED)
            if reasons:
                approximate.add(fund.code)
                approximate_seen.setdefault(fund.code, set()).update(reasons)
            start, start_state = _confirmed_point(fund, previous_day)
            end, end_state = _confirmed_point(fund, current_day)
            states = {start_state, end_state}
            if _STATE_MISSING in states:
                missing.add(fund.code)
                continue
            if _STATE_PENDING in states or start is None or end is None:
                pending.add(fund.code)
                continue
            if shares <= SHARES_DUST:
                confirmed = True  # 顺延后此区间不持有：两端官净齐全，按 0 计并标近似
                continue
            value = _interval_pnl(shares, start, end)
            if value is None:
                missing.add(fund.code)
                continue
            total += value
            confirmed = True
        for code, since in (unsettled_buys or {}).items():
            # 买入日当天不享收益；其后的净值日都缺这笔买入的份额，在它落账前不能算完整。
            if current_day > since:
                held = True
                pending.add(code)
        if not held:
            continue  # 没有任何持仓(含清仓后仍留在列表的基金)：不出行，也不固化 0 元日
        status = DAY_PARTIAL if missing else DAY_PENDING if pending else DAY_COMPLETE
        rows[current_day] = {
            "date": current_day,
            "pnl": quantize_pnl(total),
            "status": status,
            "confirmed": confirmed,
            "missing_codes": sorted(missing),
            "pending_codes": sorted(pending),
            "approximate_codes": sorted(approximate),
            "frozen": False,
        }
    for day, amount in frozen_days.items():
        rows[day] = _frozen_row(day, amount)

    days = [rows[day] for day in sorted(rows)]
    months = _aggregate_months(days, end_day)
    years = _aggregate_years(months, end_day)
    complete_days = [day["date"] for day in days if day["status"] == DAY_COMPLETE]
    starts = grid[:1] + ([min(frozen_days)] if frozen_days else [])
    return {
        "algorithm_version": ALGORITHM_VERSION,
        "start": min(starts) if starts else None,
        "end_day": end_day,
        "confirmed_through": max(complete_days) if complete_days else None,
        "days": days,
        "months": months,
        "years": years,
        "approximate_funds": [
            _approximate_fund(by_code[code].timeline, code, reasons)
            for code, reasons in sorted(approximate_seen.items())
        ],
        "unavailable_codes": sorted(set(unknown_codes) | set(nav_unavailable)),
    }


def _approximate_fund(timeline: ShareTimeline, code: str, reasons: set[str]) -> dict:
    return {
        "code": code,
        "reasons": [reason for reason in APPROXIMATE_REASONS if reason in reasons],
        # 对不平时已记流水与当前份额的差额(未计入收益)；期初推断时放在建仓日的份额(已计入)。
        "residual_shares": (
            timeline.residual_shares if REASON_TRANSACTIONS_UNRECONCILED in reasons else None
        ),
        "opening_shares": (
            timeline.opening_shares if REASON_OPENING_SHARES_INFERRED in reasons else None
        ),
    }


def _sum_confirmed(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    return sum(present, _ZERO_MONEY) if present else None


def _aggregate_months(days: Sequence[Mapping], end_day: date) -> list[dict]:
    by_month: dict[str, list[Mapping]] = {}
    for day in days:
        by_month.setdefault(_month_key(day["date"]), []).append(day)
    months = []
    for month in sorted(by_month):
        rows = by_month[month]
        missing_dates = [row["date"] for row in rows if row["status"] == DAY_PARTIAL]
        pending_dates = [row["date"] for row in rows if row["status"] == DAY_PENDING]
        approximate_codes = sorted({code for row in rows for code in row["approximate_codes"]})
        confirmed_through = None
        for row in rows:
            if row["status"] != DAY_COMPLETE:
                break
            confirmed_through = row["date"]
        month_open = _month_last_day(month) >= end_day
        if missing_dates:
            status = PERIOD_PARTIAL
        elif pending_dates or month_open:
            # 尚未结束的月份即使已到最新官净日也只是「截至某日」；已结束月份留有未公布
            # 尾巴只会出现在刷新延迟期间，同样按进行中展示截至日期。
            status = PERIOD_IN_PROGRESS
        else:
            status = PERIOD_COMPLETE
        months.append({
            "month": month,
            # 一笔已确认金额都没有(例如只有待公布的日子)时为 None，不显示成 0 元收益。
            "pnl": _sum_confirmed([row["pnl"] if row["confirmed"] else None for row in rows]),
            "status": status,
            "approximate": bool(approximate_codes),
            "approximate_codes": approximate_codes,
            "missing_dates": missing_dates,
            "missing_codes": sorted({code for row in rows for code in row["missing_codes"]}),
            "pending_dates": pending_dates,
            "confirmed_through": confirmed_through,
            "day_count": len(rows),
        })
    return months


def _aggregate_years(months: Sequence[Mapping], end_day: date) -> list[dict]:
    by_year: dict[str, list[Mapping]] = {}
    for month in months:
        by_year.setdefault(month["month"][:4], []).append(month)
    years = []
    for year in sorted(by_year):
        rows = by_year[year]
        statuses = {row["status"] for row in rows}
        if PERIOD_PARTIAL in statuses:
            status = PERIOD_PARTIAL
        elif PERIOD_IN_PROGRESS in statuses or date(int(year), 12, 31) >= end_day:
            status = PERIOD_IN_PROGRESS
        else:
            status = PERIOD_COMPLETE
        years.append({
            "year": year,
            "pnl": _sum_confirmed([row["pnl"] for row in rows]),
            "status": status,
            "approximate": any(row["approximate"] for row in rows),
            "partial_months": [row["month"] for row in rows if row["status"] == PERIOD_PARTIAL],
        })
    return years
