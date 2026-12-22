"""资金流调整后的组合官方收益曲线纯计算内核。

本模块只消费已经加载好的持仓流水与官方复权净值事实，不触网、不读写文件，也不
依赖 ``web``。金额、份额、净值、收益率计算全程使用 :class:`~decimal.Decimal`；
HTTP 层只负责把最终结果量化成 JSON number。

口径：

* 净值日 D 的收益属于 D-1 收盘持有份额；D 日买入不享 D 日收益，D 日卖出仍享。
* 待结算买入不进入份额时间线；已经立扣份额的 pending/failed 卖出进入时间线。
* 单基金区间收益金额 = 区间起点官方市值 × 官方复权因子收益率。
* 组合日收益率 = 已覆盖基金收益金额之和 / 完整预期 exposure 之和；低覆盖点显式降质。
* 低覆盖点对外留空；只在 exposure 仍完整可知时保留内部影子链，后续官净补齐后
  才能追平累计值，前端不会跨空点连线。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from typing import Iterable, Mapping, Sequence

from core.mutual_identity import is_mutual
from core.fund_sanitizer import (
    FIELD_FAILED_PENDING,
    FIELD_HISTORY,
    FIELD_LEGACY_PENDING_SELL,
    FIELD_PENDING_SELLS,
    container_entries,
)
from core.money import is_dirty_zero, stored_decimal, strict_decimal
from core.timeutil import parse_ymd


FORMULA_VERSION = "portfolio_twr_official_v1"

SCOPE_ALL = "all"
SCOPE_A_SHARE = "a_share"
SCOPE_OVERSEAS = "overseas"
VALID_SCOPES = frozenset({SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS})

QUALITY_BASELINE = "baseline"
QUALITY_OFFICIAL = "official"
QUALITY_PARTIAL = "partial"
QUALITY_UNAVAILABLE = "unavailable"
QUALITY_NO_EXPOSURE = "no_exposure"

PRECISION_EXACT = "exact"
PRECISION_INFERRED = "inferred"
PRECISION_UNAVAILABLE = "unavailable"

EVENT_BUY = "buy"
EVENT_SELL = "sell"
EVENT_CASH_DIVIDEND = "cash_dividend"
EVENT_SHARE_CONVERSION = "share_conversion"

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
SHARES_DUST = Decimal("0.000001")
# 份额按 0.01 量化落账，单笔记录与实际确认份额最多差 0.01 份。正负残差都不超过
# 「0.01 × 份额变动笔数」时可归因于逐笔舍入(正向至少要有一笔流水，没有流水的存量
# 不是舍入)；前推过程中的合法小额存量仍按 SHARES_DUST 保真。超出舍入上限的残差来源
# 不明，不按百分比放宽。
SHARES_RECONCILE_TOLERANCE = Decimal("0.01")
# 流水与当前份额对不平(且红利再投/份额折算也解释不了)时的时间线原因：只保留可验证
# 流水，残差记在 residual_shares，相关区间按近似处理。
REASON_TRANSACTIONS_UNRECONCILED = "transactions_do_not_reconcile"
# 当前份额多于流水净额：多出的份额放在建仓日作期初持仓(opening_shares)，它没有交易
# 记录佐证——可能是建仓时带入的存量，也可能是漏记买入或手改份额。
REASON_OPENING_SHARES_INFERRED = "opening_shares_inferred"
# 流水日期不是该基金官净日，按下一官净日生效(adjusted_flows 记原日与生效日)。
REASON_CASH_FLOW_DATE_ADJUSTED = "cash_flow_date_adjusted"


@dataclass(frozen=True)
class OfficialNavPoint:
    """单只基金一个官方复权净值事实。``wealth`` 是任意基准的复权财富指数。"""

    day: date
    nav: Decimal
    wealth: Decimal
    event: str | None = None
    cash_dividend: Decimal = ZERO
    share_multiplier: Decimal | None = None
    # 互认份额每遇一笔未核实的日收益就重置复权起点，不跨段计算比值。
    segment: int = 0


@dataclass(frozen=True)
class OfficialNavSeries:
    """按日期升序、日期唯一的官方净值序列。"""

    points: tuple[OfficialNavPoint, ...]
    ordinals: tuple[int, ...]

    @property
    def first_day(self) -> date | None:
        return self.points[0].day if self.points else None

    @property
    def last_day(self) -> date | None:
        return self.points[-1].day if self.points else None

    def at_or_before(self, target: date) -> OfficialNavPoint | None:
        idx = bisect_right(self.ordinals, target.toordinal()) - 1
        return self.points[idx] if idx >= 0 else None

    def exact(self, target: date) -> OfficialNavPoint | None:
        idx = bisect_right(self.ordinals, target.toordinal()) - 1
        if idx < 0:
            return None
        point = self.points[idx]
        return point if point.day == target else None

    def at_or_after(self, target: date) -> OfficialNavPoint | None:
        idx = bisect_left(self.ordinals, target.toordinal())
        return self.points[idx] if idx < len(self.points) else None


@dataclass(frozen=True)
class ShareTimeline:
    """某基金每个份额变更日结束后的持有份额台阶。"""

    steps: tuple[tuple[date, Decimal], ...]
    precision: str
    reason: str | None
    events: tuple[tuple[date, str], ...]
    current_shares: Decimal
    step_ordinals: tuple[int, ...] = ()
    # 仅流水对不平时有值：当前份额 − 按流水前推的期末份额(负数 = 流水多记或漏记减少)。
    residual_shares: Decimal | None = None
    # 当前份额多于流水净额时放在锚点日的期初份额(超出逐笔舍入才有值)。
    opening_shares: Decimal | None = None
    # 被顺延到下一官净日的流水：(记录日, 生效日)。
    adjusted_flows: tuple[tuple[date, date], ...] = ()

    def shares_at(self, target: date) -> Decimal:
        ordinals = self.step_ordinals
        if len(ordinals) != len(self.steps):
            # 兼容直接构造 ShareTimeline 的调用；生产构建器都会预生成索引。
            ordinals = tuple(step_day.toordinal() for step_day, _shares in self.steps)
        idx = bisect_right(ordinals, target.toordinal()) - 1
        return self.steps[idx][1] if idx >= 0 else ZERO


@dataclass(frozen=True)
class FundReturnState:
    code: str
    market_scope: str
    timeline: ShareTimeline
    nav: OfficialNavSeries
    fallback_nav: Decimal | None = None


def nav_series_from_total_return_rows(rows: Sequence[Mapping]) -> OfficialNavSeries:
    """把 ``DataFetcher._build_total_return_series`` 结果收紧成 Decimal 事实。

    组合收益内核只接受数据层提供的内部 ``_nav_decimal`` 与 ``wealth``，不会把
    对外展示 float 再转回 Decimal。普通坏行会被丢弃；但分红/折算事件元数据不完整时
    整条序列判为不可用，避免跳过公司行动后继续拼出一条看似连续的伪收益曲线。
    """

    by_day: dict[date, OfficialNavPoint] = {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        parsed_day = parse_ymd(row.get("date"))
        nav = strict_decimal(row.get("_nav_decimal"))
        wealth = strict_decimal(row.get("wealth"))
        if parsed_day is None or nav is None or wealth is None or nav <= 0 or wealth <= 0:
            continue
        event = row.get("_event")
        if event not in (None, EVENT_CASH_DIVIDEND, EVENT_SHARE_CONVERSION):
            return OfficialNavSeries((), ())
        cash_dividend = strict_decimal(row.get("_cash_dividend")) or ZERO
        share_multiplier = strict_decimal(row.get("_share_multiplier"))
        if cash_dividend < 0:
            return OfficialNavSeries((), ())
        if event == EVENT_CASH_DIVIDEND and cash_dividend <= 0:
            return OfficialNavSeries((), ())
        if event == EVENT_SHARE_CONVERSION:
            if share_multiplier is None or share_multiplier <= 0:
                return OfficialNavSeries((), ())
        else:
            share_multiplier = None
        by_day[parsed_day] = OfficialNavPoint(
            parsed_day,
            nav,
            wealth,
            event,
            cash_dividend,
            share_multiplier,
            row.get("_segment", 0),
        )
    points = tuple(by_day[d] for d in sorted(by_day))
    return OfficialNavSeries(points, tuple(p.day.toordinal() for p in points))


def _positive_transaction_shares(value) -> Decimal | None:
    shares, _why = stored_decimal(value, "shares")
    return shares if shares is not None and shares > 0 else None


def _fallback_timeline(
    *,
    current: Decimal,
    anchor: date | None,
    reason: str,
    events: Iterable[tuple[date, str]] = (),
    unavailable: bool = False,
) -> ShareTimeline:
    if unavailable or anchor is None:
        return ShareTimeline((), PRECISION_UNAVAILABLE, reason, tuple(sorted(events)), current)
    return ShareTimeline(
        ((anchor, current),),
        PRECISION_INFERRED,
        reason,
        tuple(sorted(events)),
        current,
        (anchor.toordinal(),),
    )


def _corporate_multipliers(
    nav: OfficialNavSeries,
    anchor: date,
    *,
    reinvest_cash_dividends: bool,
) -> dict[date, Decimal]:
    """返回会改变持有份额的官方公司行动倍率。"""

    multipliers: dict[date, Decimal] = {}
    for point in nav.points:
        if point.day < anchor:
            continue
        multiplier = point.share_multiplier
        if (
            multiplier is None
            and reinvest_cash_dividends
            and point.event == EVENT_CASH_DIVIDEND
            and point.cash_dividend > 0
        ):
            multiplier = ONE + point.cash_dividend / point.nav
        if multiplier is not None and multiplier > 0 and multiplier != ONE:
            multipliers[point.day] = multipliers.get(point.day, ONE) * multiplier
    return multipliers


def _reconstruct_timeline(
    *,
    current: Decimal,
    anchor: date,
    transactions_by_day: Mapping[date, Decimal],
    multipliers_by_day: Mapping[date, Decimal],
    tolerance: Decimal = SHARES_RECONCILE_TOLERANCE,
    opening_tolerance: Decimal = ZERO,
) -> tuple[list[tuple[date, Decimal]], Decimal] | None:
    """在给定公司行动假设下反推期初份额，再前推生成台阶。

    ``tolerance`` 是可归因于逐笔舍入的负向残差上限；超出即判对不平，由调用方另行处理。
    ``opening_tolerance`` 是可归因于逐笔舍入的正向期初残差上限，不超过即按 0 份起算。
    """

    action_days = sorted(set(transactions_by_day) | set(multipliers_by_day))
    run = current
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            for action_day in reversed(action_days):
                run -= transactions_by_day.get(action_day, ZERO)
                multiplier = multipliers_by_day.get(action_day, ONE)
                if multiplier <= 0:
                    return None
                run /= multiplier
                if run < -tolerance:
                    return None
            seed = ZERO if run < 0 or run <= max(SHARES_DUST, opening_tolerance) else run

            steps: list[tuple[date, Decimal]] = [(anchor, seed)]
            run = seed
            for action_day in action_days:
                run *= multipliers_by_day.get(action_day, ONE)
                run += transactions_by_day.get(action_day, ZERO)
                if run < -tolerance:
                    return None
                if run < 0 or abs(run) <= SHARES_DUST:
                    run = ZERO
                if steps[-1][0] == action_day:
                    steps[-1] = (action_day, run)
                else:
                    steps.append((action_day, run))
    except (ArithmeticError, InvalidOperation):
        return None
    return steps, seed


def _ledger_only_timeline(
    *,
    anchor: date,
    transactions_by_day: Mapping[date, Decimal],
    multipliers_by_day: Mapping[date, Decimal],
) -> tuple[list[tuple[date, Decimal]], Decimal] | None:
    """流水对不平时只保留可验证事实：从 0 份起按已记流水与官方折算前推。

    不把残差塞进建仓日或任何一天；中途卖超(漏记买入)截到 0 份。返回 (台阶, 期末份额)。
    """

    action_days = sorted(set(transactions_by_day) | set(multipliers_by_day))
    steps: list[tuple[date, Decimal]] = [(anchor, ZERO)]
    run = ZERO
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            for action_day in action_days:
                run *= multipliers_by_day.get(action_day, ONE)
                run += transactions_by_day.get(action_day, ZERO)
                if run < 0 or abs(run) <= SHARES_DUST:
                    run = ZERO
                if steps[-1][0] == action_day:
                    steps[-1] = (action_day, run)
                else:
                    steps.append((action_day, run))
    except (ArithmeticError, InvalidOperation):
        return None
    return steps, run


def build_share_timeline(
    fund: Mapping,
    nav: OfficialNavSeries | None = None,
) -> ShareTimeline:
    """从当前份额、已结算流水与立扣卖出反推历史份额。

    ``exact`` 只授予从 0 份起、所有变更都有合法流水且最终与当前份额对平(正负残差都
    不超过逐笔舍入上限)的基金。超出舍入的正隐含期初份额属于 ``inferred``，数值记在
    ``opening_shares``；流水读不出属于 ``unavailable``；数值可读但舍入、份额折算、红利
    再投都解释不了残差时，只按已记流水前推并标 ``inferred`` +
    ``transactions_do_not_reconcile``，残差记在 ``residual_shares``，不再退成「从建仓日
    起恒定当前份额」。被顺延到下一官净日的流水记在 ``adjusted_flows``。
    """

    official_nav = nav or OfficialNavSeries((), ())

    def effective_flow_day(raw_day: date) -> tuple[date, bool]:
        """历史非净值日流水归到下一官方净值日，保留近期未披露 fail-closed。

        只调整已经被当前完整 NAV 窗口前后夹住的日期。早于窗口首点的老流水仍保留
        原日（它只决定窗口期初份额）；晚于最后官净的近期流水没有下一事实可依，
        继续由收益内核判为 ``cash_flow_nav_missing``。
        """

        if official_nav.exact(raw_day) is not None:
            return raw_day, False
        if (
            official_nav.first_day is None
            or official_nav.last_day is None
            or raw_day < official_nav.first_day
            or raw_day > official_nav.last_day
        ):
            return raw_day, False
        following = official_nav.at_or_after(raw_day)
        if following is None or following.day == raw_day:
            return raw_day, False
        return following.day, True

    raw_current = fund.get("shares")
    if is_dirty_zero(raw_current):
        return _fallback_timeline(
            current=ZERO,
            anchor=None,
            reason="current_shares_unreadable",
            unavailable=True,
        )
    if raw_current in (None, ""):
        current = ZERO
    else:
        current, _why = stored_decimal(raw_current, "holding_shares")
        if current is None:
            return _fallback_timeline(
                current=ZERO,
                anchor=None,
                reason="current_shares_unreadable",
                unavailable=True,
            )

    created = parse_ymd(fund.get("created"))
    transactions: list[tuple[date, str, Decimal]] = []
    visible_events: list[tuple[date, str]] = []
    adjusted_flows: list[tuple[date, date]] = []

    history, history_ok = container_entries(fund, FIELD_HISTORY)
    if not history_ok:
        return _fallback_timeline(
            current=current,
            anchor=created,
            reason="history_container_invalid",
            unavailable=True,
        )
    for entry in history:
        if not isinstance(entry, Mapping) or entry.get("type") not in (EVENT_BUY, EVENT_SELL):
            return _fallback_timeline(
                current=current,
                anchor=created,
                reason="history_entry_invalid",
                unavailable=True,
            )
        txn_day = parse_ymd(entry.get("date"))
        shares = _positive_transaction_shares(entry.get("shares"))
        if txn_day is None or shares is None:
            return _fallback_timeline(
                current=current,
                anchor=created,
                reason="history_entry_invalid",
                unavailable=True,
            )
        kind = entry["type"]
        effective_day, adjusted = effective_flow_day(txn_day)
        if adjusted:
            adjusted_flows.append((txn_day, effective_day))
        txn_day = effective_day
        transactions.append((txn_day, kind, shares))
        visible_events.append((txn_day, kind))

    for field in (FIELD_PENDING_SELLS, FIELD_FAILED_PENDING):
        pending, ok = container_entries(fund, field)
        if not ok:
            return _fallback_timeline(
                current=current,
                anchor=created,
                reason=f"{field}_container_invalid",
                unavailable=True,
            )
        for entry in pending:
            if not isinstance(entry, Mapping):
                return _fallback_timeline(
                    current=current,
                    anchor=created,
                    reason=f"{field}_entry_invalid",
                    unavailable=True,
                )
            txn_day = parse_ymd(entry.get("sell_date"))
            shares = _positive_transaction_shares(entry.get("sell_shares"))
            if txn_day is None or shares is None:
                return _fallback_timeline(
                    current=current,
                    anchor=created,
                    reason=f"{field}_entry_invalid",
                    unavailable=True,
                )
            effective_day, adjusted = effective_flow_day(txn_day)
            if adjusted:
                adjusted_flows.append((txn_day, effective_day))
            txn_day = effective_day
            transactions.append((txn_day, EVENT_SELL, shares))
            visible_events.append((txn_day, EVENT_SELL))

    if FIELD_LEGACY_PENDING_SELL in fund and fund.get(FIELD_LEGACY_PENDING_SELL) is not None:
        legacy = fund.get(FIELD_LEGACY_PENDING_SELL)
        if not isinstance(legacy, Mapping):
            return _fallback_timeline(
                current=current,
                anchor=created,
                reason="pending_sell_entry_invalid",
                unavailable=True,
            )
        txn_day = parse_ymd(legacy.get("sell_date"))
        shares = _positive_transaction_shares(legacy.get("sell_shares"))
        if txn_day is None or shares is None:
            return _fallback_timeline(
                current=current,
                anchor=created,
                reason="pending_sell_entry_invalid",
                unavailable=True,
            )
        effective_day, adjusted = effective_flow_day(txn_day)
        if adjusted:
            adjusted_flows.append((txn_day, effective_day))
        txn_day = effective_day
        transactions.append((txn_day, EVENT_SELL, shares))
        visible_events.append((txn_day, EVENT_SELL))

    first_txn_day = min((row[0] for row in transactions), default=None)
    anchor = min(d for d in (created, first_txn_day) if d is not None) \
        if created is not None or first_txn_day is not None else None
    if anchor is None:
        if current <= SHARES_DUST and not transactions:
            return ShareTimeline((), PRECISION_EXACT, None, (), ZERO, ())
        return _fallback_timeline(
            current=current,
            anchor=None,
            reason="missing_timeline_anchor",
            events=visible_events,
            unavailable=True,
        )

    # 同日买卖按净变化合并。共同净值成交的基金交易，同日先后不影响下一收益区间份额；
    # 逐笔顺序反而可能制造“先卖后买”的瞬时负份额假异常。
    by_day: dict[date, Decimal] = {}
    for txn_day, kind, shares in transactions:
        delta = shares if kind == EVENT_BUY else -shares
        by_day[txn_day] = by_day.get(txn_day, ZERO) + delta

    # 逐笔舍入上限按原始流水笔数计(同日合并前)：每笔落账份额最多差 0.01 份。正向期初残差
    # 只有流水才可能带来舍入，没有流水的存量不能按舍入抹掉。
    rounding_tolerance = SHARES_RECONCILE_TOLERANCE * max(1, len(transactions))
    opening_tolerance = SHARES_RECONCILE_TOLERANCE * len(transactions)
    cash_multipliers = _corporate_multipliers(
        official_nav,
        anchor,
        reinvest_cash_dividends=False,
    )
    cash_candidate = _reconstruct_timeline(
        current=current,
        anchor=anchor,
        transactions_by_day=by_day,
        multipliers_by_day=cash_multipliers,
        tolerance=rounding_tolerance,
        opening_tolerance=opening_tolerance,
    )
    reinvest_multipliers = _corporate_multipliers(
        official_nav,
        anchor,
        reinvest_cash_dividends=True,
    )
    reinvest_candidate = None
    # 互认账面没有红利转份额的确认记录，不能用份额残差猜成再投资。
    if reinvest_multipliers != cash_multipliers and not is_mutual(fund.get("code")):
        reinvest_candidate = _reconstruct_timeline(
            current=current,
            anchor=anchor,
            transactions_by_day=by_day,
            multipliers_by_day=reinvest_multipliers,
            tolerance=rounding_tolerance,
            opening_tolerance=opening_tolerance,
        )

    candidate = cash_candidate
    used_reinvestment = False
    cash_seed = cash_candidate[1] if cash_candidate is not None else None
    reinvest_seed = reinvest_candidate[1] if reinvest_candidate is not None else None
    if (
        reinvest_candidate is not None
        and reinvest_seed == ZERO
        and cash_seed != ZERO
    ):
        candidate = reinvest_candidate
        used_reinvestment = True
    elif candidate is None and reinvest_candidate is not None:
        candidate = reinvest_candidate
        used_reinvestment = True

    if candidate is None:
        # 舍入、官方份额折算、红利再投都解释不了残差(漏记交易、手改份额等来源不明)：
        # 不再退成「从建仓日起恒定当前份额」—— 那会抹掉分批买入历史；只按已记流水前推，
        # 残差单独记录，整段持有区间由消费方标为近似，不作为精确收益固化。
        ledger = _ledger_only_timeline(
            anchor=anchor,
            transactions_by_day=by_day,
            multipliers_by_day=cash_multipliers,
        )
        if ledger is None:
            return _fallback_timeline(
                current=current,
                anchor=anchor,
                reason=REASON_TRANSACTIONS_UNRECONCILED,
                events=visible_events,
                unavailable=True,
            )
        ledger_steps, ledger_end = ledger
        return ShareTimeline(
            tuple(ledger_steps),
            PRECISION_INFERRED,
            REASON_TRANSACTIONS_UNRECONCILED,
            tuple(sorted(visible_events)),
            current,
            tuple(step_day.toordinal() for step_day, _shares in ledger_steps),
            residual_shares=current - ledger_end,
            adjusted_flows=tuple(adjusted_flows),
        )
    steps, seed = candidate
    if adjusted_flows:
        precision = PRECISION_INFERRED
        reason = REASON_CASH_FLOW_DATE_ADJUSTED
    elif used_reinvestment:
        precision = PRECISION_INFERRED
        reason = "dividend_reinvestment_inferred"
    elif seed == ZERO:
        precision = PRECISION_EXACT
        reason = None
    else:
        precision = PRECISION_INFERRED
        reason = REASON_OPENING_SHARES_INFERRED
    return ShareTimeline(
        tuple(steps),
        precision,
        reason,
        tuple(sorted(visible_events)),
        current,
        tuple(step_day.toordinal() for step_day, _shares in steps),
        # reason 只放一个主因；期初推断与日期顺延可能同时存在，各自单独记录。
        opening_shares=seed if seed > ZERO else None,
        adjusted_flows=tuple(adjusted_flows),
    )


def _scope_matches(fund_scope: str, requested_scope: str) -> bool:
    return requested_scope == SCOPE_ALL or fund_scope == requested_scope


def _events_on(
    states: Sequence[FundReturnState],
    target: date,
    interval_start: date | None = None,
) -> list[str]:
    events = set()
    for state in states:
        events.update(kind for event_day, kind in state.timeline.events if event_day == target)
        point = state.nav.exact(target)
        # 公司行动只有在该收益区间实际持有时才属于组合事件。D 日新买不享 D 日收益，
        # 所以不能仅看 D 日收盘份额；D 日清仓仍用 interval_start 份额享受并显示事件。
        if (
            point is not None
            and point.event
            and interval_start is not None
            and state.timeline.shares_at(interval_start) > SHARES_DUST
        ):
            events.add(point.event)
    order = (EVENT_BUY, EVENT_SELL, EVENT_CASH_DIVIDEND, EVENT_SHARE_CONVERSION)
    return [kind for kind in order if kind in events]


def _date_grid(states: Sequence[FundReturnState], end_day: date) -> list[date]:
    days = set()
    for state in states:
        days.update(point.day for point in state.nav.points if point.day <= end_day)
        days.update(event_day for event_day, _kind in state.timeline.events if event_day <= end_day)
    return sorted(days)


def _window_grid(all_days: Sequence[date], requested_start: date | None) -> list[date]:
    if not all_days:
        return []
    if requested_start is None:
        return list(all_days)
    before = [day for day in all_days if day < requested_start]
    baseline = before[-1] if before else all_days[0]
    return [baseline, *(day for day in all_days if day >= requested_start and day != baseline)]


def _point_precision(precisions: set[str]) -> str:
    if PRECISION_UNAVAILABLE in precisions:
        return PRECISION_UNAVAILABLE
    if PRECISION_INFERRED in precisions:
        return PRECISION_INFERRED
    return PRECISION_EXACT


def _safe_ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator <= 0:
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            value = numerator / denominator
    except (ArithmeticError, InvalidOperation):
        return None
    return value if value.is_finite() else None


def _closing_exposure(states: Sequence[FundReturnState], target: date) -> Decimal | None:
    """目标日收盘后的官方有效本金，供下一收益区间（含今日预估）作分母。"""

    total = ZERO
    for state in states:
        timeline = state.timeline
        if timeline.precision == PRECISION_UNAVAILABLE:
            # 即使当前已经清仓，也无法证明 target 当日没有历史 exposure。
            return None
        shares = timeline.shares_at(target)
        if shares <= SHARES_DUST:
            continue
        nav_point = state.nav.at_or_before(target)
        # fallback 只代表“整段历史 NAV 抓取失败”时 positions 仍保有的最近官净，
        # 不能拿今天的值回填一个正常序列首点之前的历史 exposure。
        if nav_point is not None:
            nav = nav_point.nav
        elif not state.nav.points:
            nav = state.fallback_nav
        else:
            nav = None
        if nav is None:
            return None
        exposure = shares * nav
        if not exposure.is_finite() or exposure <= 0:
            return None
        total += exposure
    return total


def build_portfolio_return_series(
    funds: Sequence[Mapping],
    nav_by_code: Mapping[str, OfficialNavSeries],
    scope_by_code: Mapping[str, str],
    *,
    requested_scope: str = SCOPE_ALL,
    requested_start: date | None = None,
    end_day: date,
    calendar_days: Sequence[date] | None = None,
    timeline_by_code: Mapping[str, ShareTimeline] | None = None,
    fallback_nav_by_code: Mapping[str, Decimal] | None = None,
    official_threshold_pct: Decimal = Decimal("95"),
    partial_threshold_pct: Decimal = Decimal("80"),
) -> dict:
    """生成一个市场范围的 TWR/收益金额序列，返回仍含 Decimal 的内部 payload。

    ``calendar_days`` 用于组合/A股/海外对账：三个范围传入同一份全组合日期网格，才能
    保证每日收益金额可按日期相加，而不是各自按本市场净值日错位绘图。
    """

    if requested_scope not in VALID_SCOPES:
        raise ValueError(f"unsupported scope: {requested_scope}")
    if not (ZERO <= partial_threshold_pct <= official_threshold_pct <= HUNDRED):
        raise ValueError("invalid coverage thresholds")

    states: list[FundReturnState] = []
    degraded: dict[str, str] = {}
    for fund in funds or ():
        if not isinstance(fund, Mapping):
            continue
        code = fund.get("code")
        if not isinstance(code, str) or not code:
            continue
        fund_scope = scope_by_code.get(code, SCOPE_OVERSEAS if is_mutual(code) else SCOPE_A_SHARE)
        if not _scope_matches(fund_scope, requested_scope):
            continue
        nav = nav_by_code.get(code, OfficialNavSeries((), ()))
        timeline = (
            timeline_by_code.get(code)
            if timeline_by_code is not None
            else None
        ) or build_share_timeline(fund, nav)
        fallback_nav = strict_decimal((fallback_nav_by_code or {}).get(code))
        if fallback_nav is not None and fallback_nav <= 0:
            fallback_nav = None
        # 纯自选(当前 0 且无历史份额事件)不属于收益组合；但损坏的时间线必须留下来
        # 触发 unavailable，不能把“已清仓但历史读不出”静默当成从未持有。
        if (
            timeline.precision != PRECISION_UNAVAILABLE
            and timeline.current_shares <= SHARES_DUST
            and not timeline.events
            and not timeline.steps
        ):
            continue
        states.append(FundReturnState(code, fund_scope, timeline, nav, fallback_nav))
        if timeline.precision != PRECISION_EXACT:
            degraded[code] = timeline.reason or timeline.precision
        if not nav.points and timeline.precision != PRECISION_UNAVAILABLE:
            # 流水读不出时整段无法计算，保留那个原因；官净取不到另有 nav_unavailable_codes 名单。
            degraded[code] = (
                "nav_history_unavailable_fallback_exposure"
                if fallback_nav is not None
                else "nav_history_unavailable"
            )

    # 统一日期网格只用于让有历史持仓的市场桶按日对账；一个市场完全没有任何收益状态时，
    # 不能借另一个市场的日历伪造一条 0% / 0 元平线。
    if not states:
        return {
            "formula_version": FORMULA_VERSION,
            "scope": requested_scope,
            "period_start": None,
            "period_complete": False,
            "official_as_of": None,
            "summary": {
                "period_return": None,
                "period_pnl": None,
                "precision": PRECISION_EXACT,
            },
            "points": [],
            "preview_covered_through_by_code": {},
            "mutual_gap_dates": [],
            "mutual_gap_codes": [],
            "degraded_codes": [],
            "degraded_reasons": {},
        }

    if calendar_days is None:
        all_days = _date_grid(states, end_day)
    else:
        all_days = sorted({day for day in calendar_days if day <= end_day})
    grid = _window_grid(all_days, requested_start)
    if not grid:
        precision_inputs = {state.timeline.precision for state in states}
        precision_inputs.update(
            PRECISION_INFERRED if state.fallback_nav is not None else PRECISION_UNAVAILABLE
            for state in states
            if not state.nav.points
        )
        return {
            "formula_version": FORMULA_VERSION,
            "scope": requested_scope,
            "period_start": None,
            "period_complete": False,
            "official_as_of": None,
            "summary": {
                "period_return": None,
                "period_pnl": None,
                "precision": _point_precision(precision_inputs),
            },
            "points": [],
            "preview_covered_through_by_code": {},
            "mutual_gap_dates": [],
            "mutual_gap_codes": [],
            "degraded_codes": sorted(degraded),
            "degraded_reasons": degraded,
        }

    baseline_day = grid[0]
    # 资金流发生在当前窗口内、但该基金当天没有官方净值时，无法把跨日净值涨跌安全地
    # 切成流入/流出前后两段。这个不确定性会持续污染后续区间，直到下一次请求拿到该日
    # 官净后从头重算；不能只把资金流当天留空、下一天又恢复成“官方”。窗口起点之前的
    # 资金流不影响起点后的 TWR（起点份额已经可由流水反推），故不在这里误伤。
    unsafe_flow_from: dict[str, date] = {}
    for state in states:
        # 整段 NAV 均不可用时，本基金本来就只凭 fallback 进入 coverage 分母且不贡献
        # PnL；份额流水仍足以调整各区间本金，无需再用“缺同日 NAV”把全组合判死。
        # 若 fallback 也缺失，主循环会在 exposure 分支显式置 unknown_exposure。
        if not state.nav.points:
            continue
        missing_flow_days = [
            event_day
            for event_day, _kind in state.timeline.events
            if event_day >= baseline_day and state.nav.exact(event_day) is None
        ]
        if missing_flow_days:
            unsafe_flow_from[state.code] = min(missing_flow_days)
            degraded[state.code] = "cash_flow_nav_missing"

    covered_through_by_code: dict[str, date] = {}
    preview_covered_through_by_code: dict[str, str] = {}
    points: list[dict] = [{
        "date": baseline_day.isoformat(),
        "interval_start": None,
        "daily_return": None,
        "cumulative_return": ZERO,
        "daily_pnl": None,
        "cumulative_pnl": ZERO,
        "actual_exposure": ZERO,
        "covered_exposure": ZERO,
        "closing_exposure": _closing_exposure(states, baseline_day),
        "coverage_pct": HUNDRED,
        "quality": QUALITY_BASELINE,
        "precision": PRECISION_EXACT,
        "events": _events_on(states, baseline_day),
    }]

    mutual_gap_dates: list[str] = []
    mutual_gap_days_by_code: dict[str, list[str]] = {}
    cumulative_factor = ONE
    cumulative_pnl = ZERO
    chain_valid = True
    official_as_of = None
    official_period_return = None
    official_period_pnl = None

    for previous_day, current_day in zip(grid, grid[1:]):
        expected_exposure = ZERO
        covered_exposure = ZERO
        covered_pnl = ZERO
        covered_codes: set[str] = set()
        precision_set: set[str] = set()
        unknown_exposure = False
        mutual_gap = False
        shadow_daily_return = None

        for state in states:
            timeline = state.timeline
            if timeline.precision == PRECISION_UNAVAILABLE:
                # 当前为 0 也不能证明历史区间没有 exposure（可能是已清仓坏流水）。
                unknown_exposure = True
                precision_set.add(PRECISION_UNAVAILABLE)
                continue
            unsafe_day = unsafe_flow_from.get(state.code)
            if unsafe_day is not None and unsafe_day <= current_day:
                unknown_exposure = True
                precision_set.add(PRECISION_UNAVAILABLE)
                continue
            current_nav = state.nav.exact(current_day)
            shares = timeline.shares_at(previous_day)
            if shares <= SHARES_DUST:
                continue
            previous_nav = state.nav.at_or_before(previous_day)
            if previous_nav is None:
                # 单只历史 NAV 整段抓取失败时，若 positions 仍有最近官方单位净值，
                # 用它估算该基金在 coverage 分母中的仓位；收益贡献仍保持缺失。
                # 这让 95/80 门槛真正按仓位生效，同时通过 precision/degraded 明示近似。
                if not state.nav.points and state.fallback_nav is not None:
                    exposure = shares * state.fallback_nav
                    precision_set.add(PRECISION_INFERRED)
                else:
                    unknown_exposure = True
                    precision_set.add(PRECISION_UNAVAILABLE)
                    continue
            else:
                exposure = shares * previous_nav.nav
            if not exposure.is_finite() or exposure <= 0:
                unknown_exposure = True
                precision_set.add(PRECISION_UNAVAILABLE)
                continue
            expected_exposure += exposure
            precision_set.add(timeline.precision)

            # 必须有 current_day 的精确官方 NAV；内部缺日与尾部未披露一律不当成 0 收益。
            if current_nav is None or previous_nav is None:
                continue
            if current_nav.segment != previous_nav.segment:
                # 先前已发现的流水缺口可能使后续所有日期无法计算，保留这个原因。
                # 含息缺口单独列出，允许同一只基金同时有两种问题。
                degraded.setdefault(state.code, "mutual_return_unverified")
                mutual_gap_days_by_code.setdefault(state.code, []).append(current_day.isoformat())
                # 期初市值已进入完整分母。跨段不计该只贡献，也不按单位净值涨跌代替含息收益。
                # 后段只计段内可核实的区间，缺口留在覆盖率和累计收益提示里。
                mutual_gap = True
                continue
            factor = _safe_ratio(current_nav.wealth, previous_nav.wealth)
            if factor is None or factor <= 0:
                continue
            fund_return = factor - ONE
            pnl = exposure * fund_return
            if not pnl.is_finite():
                continue
            covered_exposure += exposure
            covered_pnl += pnl
            covered_codes.add(state.code)

        if mutual_gap:
            mutual_gap_dates.append(current_day.isoformat())
        if expected_exposure <= 0 and not unknown_exposure:
            coverage_pct = HUNDRED
            quality = QUALITY_NO_EXPOSURE
            daily_return = ZERO
            daily_pnl = ZERO
            shadow_daily_return = ZERO
        else:
            coverage_ratio = _safe_ratio(covered_exposure, expected_exposure)
            coverage_pct = coverage_ratio * HUNDRED if coverage_ratio is not None else ZERO
            if unknown_exposure:
                quality = QUALITY_UNAVAILABLE
            elif coverage_pct >= official_threshold_pct and not mutual_gap:
                quality = QUALITY_OFFICIAL
            elif coverage_pct >= partial_threshold_pct:
                quality = QUALITY_PARTIAL
            else:
                quality = QUALITY_UNAVAILABLE
            # 分母始终是完整预期本金。覆盖不足的基金只暂时缺 PnL，不把已覆盖子集
            # 重新归一成“仿佛占组合 100%”；这样缺失 NAV 后续补齐时累计链可自然追平。
            shadow_ratio = None if unknown_exposure else _safe_ratio(
                covered_pnl,
                expected_exposure,
            )
            shadow_daily_return = (
                shadow_ratio * HUNDRED if shadow_ratio is not None else None
            )
            if quality == QUALITY_UNAVAILABLE or shadow_daily_return is None:
                daily_return = None
                daily_pnl = None
            else:
                daily_return = shadow_daily_return
                daily_pnl = covered_pnl

        point_precision = _point_precision(precision_set)
        if shadow_daily_return is None:
            chain_valid = False
            cumulative_return = None
            cumulative_pnl_out = None
        elif chain_valid:
            factor = ONE + shadow_daily_return / HUNDRED
            if factor <= 0:
                chain_valid = False
                cumulative_return = None
                cumulative_pnl_out = None
            else:
                cumulative_factor *= factor
                cumulative_pnl += covered_pnl
                for code in covered_codes:
                    covered_through_by_code[code] = current_day
                if quality == QUALITY_UNAVAILABLE:
                    # 低于产品覆盖门槛的当日必须留空；内部只保留 stale valuation
                    # 链，等后续 NAV 补齐后再恢复可见累计值。
                    cumulative_return = None
                    cumulative_pnl_out = None
                else:
                    cumulative_return = (cumulative_factor - ONE) * HUNDRED
                    cumulative_pnl_out = cumulative_pnl
        else:
            cumulative_return = None
            cumulative_pnl_out = None

        point = {
            "date": current_day.isoformat(),
            "interval_start": previous_day.isoformat(),
            "daily_return": daily_return,
            "cumulative_return": cumulative_return,
            "daily_pnl": daily_pnl,
            "cumulative_pnl": cumulative_pnl_out,
            # actual_exposure 是 daily_return 的完整有效本金分母；covered_exposure
            # 只表示其中已有 current_day 官方净值、实际贡献 daily_pnl 的部分。
            "actual_exposure": expected_exposure,
            "covered_exposure": covered_exposure,
            "closing_exposure": _closing_exposure(states, current_day),
            "coverage_pct": coverage_pct,
            "quality": quality,
            "precision": point_precision,
            "events": _events_on(states, current_day, previous_day),
        }
        points.append(point)
        if cumulative_return is not None and cumulative_pnl_out is not None:
            # 服务层只会从最后一个可见累计点延伸 preview，因此结果级保留这一份
            # 快照即可；避免每个点复制全基金映射形成 O(点数×基金数) 缓存占用。
            preview_covered_through_by_code = {
                code: covered_day.isoformat()
                for code, covered_day in sorted(covered_through_by_code.items())
            }
        if quality in (QUALITY_OFFICIAL, QUALITY_NO_EXPOSURE) and cumulative_return is not None:
            official_as_of = current_day.isoformat()
            official_period_return = cumulative_return
            official_period_pnl = cumulative_pnl_out

    overall_precision = _point_precision({
        *(state.timeline.precision for state in states),
        *(PRECISION_UNAVAILABLE for _code in unsafe_flow_from),
        *(
            PRECISION_INFERRED if state.fallback_nav is not None else PRECISION_UNAVAILABLE
            for state in states
            if not state.nav.points
        ),
    })
    return {
        "formula_version": FORMULA_VERSION,
        "scope": requested_scope,
        "period_start": baseline_day.isoformat(),
        "period_complete": requested_start is None or baseline_day <= requested_start,
        "mutual_gap_dates": mutual_gap_dates,
        "mutual_gap_codes": sorted(mutual_gap_days_by_code),
        # 仅用于按基金、净值日排除历史含息证据已经否定的旧估算，HTTP 不投影本字段。
        "mutual_gap_days_by_code": mutual_gap_days_by_code,
        "official_as_of": official_as_of,
        "summary": {
            "period_return": official_period_return,
            "period_pnl": official_period_pnl,
            "precision": overall_precision,
        },
        "points": points,
        # 只供 preview 按基金官净日去重，HTTP 投影必须丢弃。
        "preview_covered_through_by_code": preview_covered_through_by_code,
        # 起点当天有官净的基金：起点收益不属于本区间。起点只是买卖日期、没有官净时不在此列。HTTP 不投影。
        "baseline_nav_codes": sorted(state.code for state in states if state.nav.exact(baseline_day) is not None),
        "degraded_codes": sorted(degraded),
        "degraded_reasons": degraded,
    }
