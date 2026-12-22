"""赎回费率表:天天基金 `FundRateInfo` 的 `sh` 阶梯解析(纯函数，不触网、不依赖 web)。

上游每档形如 `{"money": "", "time": "7天 ≤ 持有期限 < 365天", "source": "", "rate": "0.50%"}`。只认结构化的
「[N单位 (≤|<)] 持有期限 [(<|≤|≥|>) M单位]」,单位 天 / 日 / 年(1 年按 365 天;「1年 / 2年」写法见 270023、001052,
F10 同样写 1 年 / 2 年);月、自由文本(货币基金「本基金不收取赎回费用。」等)一律判失败 —— 解析不了就不用，
由卖出路径回落通用档并提示，不猜。阶梯须从 0 天起连续、末档开放、每档费率 ∈ [0, 5%]。

上游响应**不带 FCODE**,无法像申购原费率那样按代码核对响应身份，只做本模块的确定性结构自检;请求不存在的代码
同样返回 `ErrCode=0`,但 `sh` 与 `SHZT` 都为 null —— 按取不到处理。场内 ETF(`SHZT=场内交易` 且 `sh` 为空)
标为 `exchange_traded`:场内卖出不收赎回费。

卖出计费(F10 原文「赎回份额会按照先进先出算持有时间和对应赎回费用」):`replay_fifo_lots` 把份额事件流重放成
当前持仓的批次，`resolve_redeem_fee` 按先进先出取出本次卖出的批次、逐批按持有天数查本基金费率表，锁定按份额加权
的费率。事件流与对平分类由调用方(web.fund_ops)从现有份额时间线取，本模块不自造口径。

持有天数 = 卖出成交日 − 批次**份额确认日**(自然日)。确认日 = 批次成交日(非交易日顺延到下一个 A 股交易日)之后
第 N 个 A 股交易日(T+N),N 取同一响应的申购确认天数 `SSBCFMDATA`(取证:A 股基金 1、QDII 2、FOF 3),取不到按
T+1。依据：270023 招募说明书「从基金确认日算起持有时间」;按成交日算会把持有期多算 1～N 个交易日(跨周末更多),
在 7 天等档位边界上少扣赎回费。成交日早于确认日的批次按持有 0 天计。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from core.money import SHARES_REL_EPSILON, default_redeem_fee_rate
from core.purchase_fee import parse_percent_rate

DAYS_PER_YEAR = 365
EXCHANGE_TRADED_STATUS = "场内交易"
# 申购确认天数(T+N):取不到 SSBCFMDATA 时按 A 股基金常见的 T+1;上游值超出 [0, 10] 视为取不到。
DEFAULT_CONFIRM_DAYS = 1
_MAX_CONFIRM_DAYS = 10
# 顺延找交易日的自然日上限(日历异常时不死循环;最长的 A 股长假 + 周末远小于此值)。
_TRADING_DAY_SEARCH_LIMIT = 40
_CONFIRM_DAYS_RE = re.compile(r"[0-9]{1,2}")

_UNIT_DAYS = {"天": 1, "日": 1, "年": DAYS_PER_YEAR}
# 去掉全部空白后匹配。左侧「N单位 ≤|<」给下界；右侧「< / ≤ M单位」给上界、「≥ / > M单位」给下界(此时不得再有左侧)。
_TIER_RE = re.compile(
    r"^(?:(?P<lo>\d{1,5})(?P<lo_unit>[天日年])(?P<lo_op>[≤<]))?"
    r"持有期限"
    r"(?:(?P<op>[<≤≥>])(?P<n>\d{1,5})(?P<n_unit>[天日年]))?$"
)


@dataclass(frozen=True)
class RedeemTier:
    """一档赎回费:持有天数 ∈ [lo_days, hi_days)(hi_days 为 None 即末档开放)。"""

    lo_days: int
    hi_days: int | None
    rate: Decimal


@dataclass(frozen=True)
class RedeemSchedule:
    """一只基金的赎回费率表。`exchange_traded` 为 True 时 `tiers` 为空(场内交易，不收赎回费)。
    `confirm_days`:申购确认 T+N(`SSBCFMDATA`),None = 未取到(计费时按 `DEFAULT_CONFIRM_DAYS`)。"""

    tiers: tuple[RedeemTier, ...]
    exchange_traded: bool = False
    confirm_days: int | None = None


def _parse_bounds(text) -> tuple[int, int | None] | None:
    """「7天 ≤ 持有期限 < 365天」→ (7, 365);「持有期限 ≥ 730天」→ (730, None);解析不了 → None。"""
    if not isinstance(text, str):
        return None
    m = _TIER_RE.match(re.sub(r"\s+", "", text))
    if m is None:
        return None
    lo, hi = 0, None
    if m.group("lo") is not None:
        lo = int(m.group("lo")) * _UNIT_DAYS[m.group("lo_unit")]
        if m.group("lo_op") == "<":
            lo += 1
    op = m.group("op")
    if op is not None:
        n = int(m.group("n")) * _UNIT_DAYS[m.group("n_unit")]
        if op in ("<", "≤"):
            hi = n if op == "<" else n + 1
        else:
            if m.group("lo") is not None:
                return None      # 「N ≤ 持有期限 ≥ M」自相矛盾
            lo = n if op == "≥" else n + 1
    elif m.group("lo") is None:
        return None              # 只有「持有期限」三个字
    if hi is not None and hi <= lo:
        return None
    return lo, hi


def parse_redeem_tiers(sh_rows) -> tuple[RedeemTier, ...] | None:
    """`sh` 数组 → 按天数升序的阶梯;任何一档解析不了、按金额分档、有缺口 / 重叠、末档不开放或费率越界 → None。"""
    if not isinstance(sh_rows, Sequence) or isinstance(sh_rows, (str, bytes)) or not sh_rows:
        return None
    tiers = []
    for row in sh_rows:
        if not isinstance(row, Mapping):
            return None
        if row.get("money") not in (None, ""):
            return None          # 按金额分档的赎回费不建模
        bounds = _parse_bounds(row.get("time"))
        rate = parse_percent_rate(row.get("rate"))   # 「x.xx%」→ 小数，越过 5% / 非法 → None
        if bounds is None or rate is None:
            return None
        tiers.append(RedeemTier(bounds[0], bounds[1], rate))
    tiers.sort(key=lambda t: t.lo_days)
    if tiers[0].lo_days != 0 or tiers[-1].hi_days is not None:
        return None
    for prev, nxt in zip(tiers, tiers[1:]):
        if prev.hi_days != nxt.lo_days:
            return None          # 缺口、重叠，或开放档不在末尾
    return tuple(tiers)


def parse_confirm_days(value) -> int | None:
    """`SSBCFMDATA`(上游为字符串 '1' / '2' / '3',场内 ETF 为空串)→ T+N 的 N;非 0～10 的整数一律 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, str) and _CONFIRM_DAYS_RE.fullmatch(value.strip()):
        n = int(value.strip())
    else:
        return None
    return n if 0 <= n <= _MAX_CONFIRM_DAYS else None


def parse_redeem_schedule(datas) -> RedeemSchedule | None:
    """`FundRateInfo` 响应的 `Datas` → RedeemSchedule;取不到(不存在的代码、自由文本、结构不符)→ None。"""
    if not isinstance(datas, Mapping):
        return None
    sh, status = datas.get("sh"), datas.get("SHZT")
    if sh is None and status is None:
        return None              # 不存在的代码:ErrCode=0 但 sh / SHZT 全为 null
    if sh is None or (isinstance(sh, list) and not sh):
        if status == EXCHANGE_TRADED_STATUS:
            return RedeemSchedule((), exchange_traded=True)
        return None
    tiers = parse_redeem_tiers(sh)
    if tiers is None:
        return None
    return RedeemSchedule(tiers, confirm_days=parse_confirm_days(datas.get("SSBCFMDATA")))


def rate_for_days(tiers: Sequence[RedeemTier], days: int) -> Decimal | None:
    """持有 `days` 天对应的费率;天数为负或阶梯不覆盖 → None。"""
    if days is None or days < 0:
        return None
    for tier in tiers:
        if days >= tier.lo_days and (tier.hi_days is None or days < tier.hi_days):
            return tier.rate
    return None


def _is_trading_day_safe(day: date) -> bool:
    """A 股交易日;中国交易日历(上游 + 覆盖层)未覆盖该年时降级为只排除周末(只用来估赎回费档位与份额确认日,
    不让计费失败;定投预判自 v1.15.3 起遇到没覆盖的年份改为停下,不再走这种降级)。"""
    from core import trading_calendar      # 延迟导入：解析函数不需要日历
    try:
        return trading_calendar.is_trading_day(day)
    except NotImplementedError:
        return day.weekday() < 5


def share_confirm_day(trade_day: date, confirm_days: int, *,
                      is_trading_day: Callable[[date], bool] | None = None) -> date:
    """批次份额确认日：成交日(非交易日顺延到下一个 A 股交易日 T)之后第 `confirm_days` 个 A 股交易日(T+N)。

    顺延与计数各最多看 `_TRADING_DAY_SEARCH_LIMIT` 个自然日，日历异常时取已走到的日期，不让计费失败。"""
    check = is_trading_day or _is_trading_day_safe
    day = trade_day
    for _ in range(_TRADING_DAY_SEARCH_LIMIT):
        if check(day):
            break
        day += timedelta(days=1)
    remaining = max(0, confirm_days)
    for _ in range(_TRADING_DAY_SEARCH_LIMIT):
        if remaining <= 0:
            break
        day += timedelta(days=1)
        if check(day):
            remaining -= 1
    return day


def fetch_schedule(code, *, fetcher=None) -> RedeemSchedule | None:
    """取一只基金的赎回费率表(可能出网，结果按代码进程内缓存);任何异常按取不到处理，不让卖出因此失败。
    调用方须在资金锁外调用。"""
    if fetcher is None:
        from core.data import FETCHER as fetcher
    try:
        return fetcher.fetch_redeem_schedule(code)
    except Exception:  # noqa: BLE001 — 取不到费率表只影响计费依据，卖出照常
        return None


# ── 先进先出(FIFO)批次与卖出计费 ────────────────────────────────────────────

_ZERO = Decimal(0)
# 锁定的加权费率按 1e-8 ROUND_HALF_UP 量化(去尾随零)后落盘;回款与盈亏都用量化后的值算，日后按 history 可重放。
FEE_RATE_PLACES = Decimal("0.00000001")

BASIS_EXPLICIT = "explicit"                    # 请求体显式给出赎回费率
BASIS_CHANNEL_SCHEDULE_FIFO = "channel_schedule_fifo"  # 按用户提供的渠道阶梯与确认周期
BASIS_FUND_SCHEDULE_FIFO = "fund_schedule_fifo"  # 本基金费率表 + 先进先出批次
BASIS_APPROX_LARGE = "approx_large"            # 同上，但流水比当前份额多出超过逐笔舍入，批次按比例缩放
BASIS_GENERIC_FIFO = "generic_fifo"            # 取不到本基金费率表，批次逐批按通用档
BASIS_GENERIC_FIRST_BUY = "generic_first_buy"  # 批次对不上(流水脏 / 有卖出或份额找不到对应批次),整笔按首笔买入日 + 通用档
BASIS_EXCHANGE_TRADED = "exchange_traded"      # 场内交易份额，不收赎回费
FEE_BASES = frozenset({BASIS_EXPLICIT, BASIS_FUND_SCHEDULE_FIFO, BASIS_CHANNEL_SCHEDULE_FIFO, BASIS_APPROX_LARGE, BASIS_GENERIC_FIFO,
                       BASIS_GENERIC_FIRST_BUY, BASIS_EXCHANGE_TRADED})

LOT_OPENING = "opening"    # 不被买入流水解释的期初份额，放在锚点日(min(建仓日, 首笔流水))
LOT_BUY = "buy"
LOTS_EXACT = "exact"                # 批次与当前份额的差不超过逐笔舍入
LOTS_APPROX_LARGE = "approx_large"  # 流水多于当前份额且超过逐笔舍入，已按比例缩放

_OPENING_INFERRED_NOTE = "买入流水少于当前份额，差额按期初持仓倒推，赎回费为近似估算"
_NOTES = {
    BASIS_APPROX_LARGE: "买入流水合计多于当前份额，批次已按比例缩放，赎回费为近似估算",
    BASIS_GENERIC_FIFO: "未取到本基金赎回费率表，按通用费率档估算",
    BASIS_GENERIC_FIRST_BUY: "买入流水无法与当前份额逐批对应，按首笔买入日与通用费率档计算，赎回费为近似估算",
    BASIS_EXCHANGE_TRADED: "场内交易份额不收赎回费，按 0 计",
}


@dataclass(frozen=True)
class Lot:
    day: date
    shares: Decimal
    origin: str


@dataclass(frozen=True)
class FifoLots:
    """当前持仓的批次(最老在前，份额合计已等于当前份额)。`residual` = 当前份额 − 流水推出的批次合计
    (缩放前;负数 = 流水多于持仓)。`opening_inferred` = 仍有倒推出来的期初批次(买入流水少于当前份额)，只供提示。"""

    lots: tuple[Lot, ...]
    quality: str
    residual: Decimal
    opening_inferred: bool = False


@dataclass(frozen=True)
class FeePart:
    """一段被卖出的批次：`days` = 成交日 − `confirm_day`(份额确认日，不小于 0)。"""

    lot_day: date
    shares: Decimal
    days: int
    rate: Decimal
    confirm_day: date | None = None


@dataclass(frozen=True)
class RedeemFee:
    fee_rate: Decimal
    basis: str
    parts: tuple[FeePart, ...] = ()
    lot_quality: str | None = None
    opening_inferred: bool = False


def _plain(value: Decimal) -> Decimal:
    normalized = value.normalize()
    return Decimal(0) if normalized == 0 else Decimal(format(normalized, "f"))


def single_lot(day: date, current: Decimal) -> FifoLots:
    """没有买入流水的持仓:全部份额来自锚点日的期初批次(其后的卖出只减少它，不改日期)。"""
    return FifoLots((Lot(day, current, LOT_OPENING),), LOTS_EXACT, _ZERO)


def replay_fifo_lots(events: Sequence[tuple[date, str, Decimal]], *, current: Decimal, tolerance: Decimal,
                     opening_shares: Decimal = _ZERO, anchor: date | None = None) -> FifoLots | None:
    """按给定顺序重放份额事件(`(日期, "buy"|"sell", 份额)`,已排序),先进先出得到当前持仓的批次。

    - `opening_shares > 0` 时先在 `anchor` 放一个期初批次;
    - 卖出依次消耗最老批次；某笔卖出找不到批次的部分超过 `tolerance`(逐笔舍入上限)→ None;
    - 卖出后剩余合计 < SHARES_REL_EPSILON 视为清仓点、清空批次(与份额时间线的清仓判据同一阈值);
    - 重放结束的批次合计与当前份额之差：当前份额多出超过 `tolerance`(有一段份额不被任何批次解释)→ None;
      批次多出超过 `tolerance` → 等比缩放、标 approx_large;否则等比缩放、标 exact。
    """
    if current <= 0:
        return None
    lots: list[list] = []
    if opening_shares > 0:
        if anchor is None:
            return None
        lots.append([anchor, opening_shares, LOT_OPENING])
    for day, kind, shares in events:
        if kind == "buy":
            lots.append([day, shares, LOT_BUY])
            continue
        remaining = shares
        while remaining > 0 and lots:
            take = min(lots[0][1], remaining)
            lots[0][1] -= take
            remaining -= take
            if lots[0][1] <= 0:
                lots.pop(0)
        if remaining > tolerance:
            return None
        if sum((lot[1] for lot in lots), _ZERO) < SHARES_REL_EPSILON:
            lots = []
    total = sum((lot[1] for lot in lots), _ZERO)
    if total <= 0:
        return None
    residual = current - total
    if residual > tolerance:
        return None
    quality = LOTS_APPROX_LARGE if -residual > tolerance else LOTS_EXACT
    factor = current / total
    return FifoLots(tuple(Lot(day, shares * factor, origin) for day, shares, origin in lots), quality, residual,
                    opening_inferred=any(origin == LOT_OPENING for _day, _shares, origin in lots))


def _fifo_fee(lots: FifoLots, *, sell_shares: Decimal, sell_date: date,
              schedule: RedeemSchedule | None,
              is_trading_day: Callable[[date], bool] | None = None) -> RedeemFee | None:
    remaining = sell_shares
    taken: list[list] = []
    for lot in lots.lots:
        if remaining <= 0:
            break
        take = min(lot.shares, remaining)
        taken.append([lot.day, take])
        remaining -= take
    if remaining > 0:
        if not taken or remaining > SHARES_REL_EPSILON:
            return None
        taken[-1][1] += remaining      # 卖出份额与当前份额的容差内尾差记在最后一批
    tiers = schedule.tiers if schedule is not None else None
    confirm_days = (schedule.confirm_days if schedule is not None and schedule.confirm_days is not None
                    else DEFAULT_CONFIRM_DAYS)
    parts = []
    for day, shares in taken:
        if day > sell_date:
            return None                # 批次晚于成交日(补录过去日期的卖出且其后已有买入)
        confirm_day = share_confirm_day(day, confirm_days, is_trading_day=is_trading_day)
        days = max(0, (sell_date - confirm_day).days)    # 份额确认前卖出 → 按持有 0 天
        rate = rate_for_days(tiers, days) if tiers else default_redeem_fee_rate(days)
        if rate is None:
            return None
        parts.append(FeePart(day, shares, days, rate, confirm_day))
    weighted = sum((p.shares * p.rate for p in parts), _ZERO) / sell_shares
    fee_rate = _plain(weighted.quantize(FEE_RATE_PLACES, rounding=ROUND_HALF_UP))
    if tiers is None:
        basis = BASIS_GENERIC_FIFO
    elif lots.quality == LOTS_APPROX_LARGE:
        basis = BASIS_APPROX_LARGE
    else:
        basis = BASIS_FUND_SCHEDULE_FIFO
    return RedeemFee(fee_rate, basis, tuple(parts), lots.quality, lots.opening_inferred)


def resolve_redeem_fee(*, explicit: Decimal | None, schedule: RedeemSchedule | None, lots: FifoLots | None,
                       sell_shares: Decimal, sell_date: date | None,
                       first_buy_rate: Callable[[], Decimal],
                       is_trading_day: Callable[[date], bool] | None = None) -> RedeemFee:
    """卖出时锁定的赎回费率与依据。优先级：显式 > 场内交易(0)> 本基金费率表 / 通用档 + FIFO 批次 >
    整笔按首笔买入日 + 通用档(`first_buy_rate()`,批次对不上时才调用)。批次持有天数从份额确认日(T+N)起算;
    `is_trading_day` 只供测试注入，缺省用 A 股交易日历。"""
    if explicit is not None:
        return RedeemFee(explicit, BASIS_EXPLICIT)
    if schedule is not None and schedule.exchange_traded:
        return RedeemFee(_ZERO, BASIS_EXCHANGE_TRADED)
    if lots is not None and sell_date is not None and sell_shares > 0:
        fee = _fifo_fee(lots, sell_shares=sell_shares, sell_date=sell_date, schedule=schedule,
                        is_trading_day=is_trading_day)
        if fee is not None:
            return fee
    return RedeemFee(first_buy_rate(), BASIS_GENERIC_FIRST_BUY)


def fee_note(fee: RedeemFee) -> str | None:
    """非精确依据的一句话说明(接口返回、弹窗显示);显式填写、或本基金费率表 + 流水能逐笔对上的批次时为 None。只陈述，不命令。"""
    note = _NOTES.get(fee.basis)
    if fee.basis == BASIS_GENERIC_FIFO and fee.lot_quality == LOTS_APPROX_LARGE:
        note = f"{note}；{_NOTES[BASIS_APPROX_LARGE]}"
    # 渠道阶梯(互认)的费率与确认周期由用户按渠道填写，不附本地流水的说明。
    if fee.opening_inferred and fee.basis != BASIS_CHANNEL_SCHEDULE_FIFO:
        note = f"{note}；{_OPENING_INFERRED_NOTE}" if note else _OPENING_INFERRED_NOTE
    return note


def audit_parts(fee: RedeemFee, *, limit: int = 100) -> list[list]:
    """审计用批次明细 `[[批次日, 份额, 持有天数, 费率, 份额确认日], ...]`(定点字符串，份额保留 4 位;
    最多 `limit` 条;持有天数自份额确认日起算)。"""
    return [[p.lot_day.isoformat(), format(p.shares.quantize(Decimal("0.0001")), "f"), p.days,
             format(p.rate, "f"), p.confirm_day.isoformat() if p.confirm_day is not None else ""]
            for p in fee.parts[:limit]]
