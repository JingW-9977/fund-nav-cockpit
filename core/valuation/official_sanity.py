'官方涨幅合理性(D 批,v1.10.17。'
from __future__ import annotations

from collections.abc import Mapping
from datetime import date as _date, timedelta

from decimal import Decimal, DecimalException

from core.money import strict_decimal
from core.mutual_identity import OFFICIAL_DIVIDEND_KEY
from core.safe_num import safe_finite
from core.valuation import official_window

T_ABS_PP = 30.0
K_P90 = 4.0
B1_FLOOR_PP = 3.0
MIN_WINDOW_FOR_P90 = 8
EPS_NAV_PP = 0.02
EPS_EVENT = 1e-6
# v1.12.59:actual 上的官方净值事件标记(最新记录 FHFCZ / FHFCBZ 判出的 bool),有则 B2 直接采用
NAV_EVENT_KEY = "nav_event"
T_PAIR_PP = 5.0
EPS_PAIR_PP = 0.05
MAX_GAP_RELAX = 10

RULE_NONFINITE = "A1_nonfinite"
RULE_NAV_INCONSISTENT = "A2_nav_inconsistent"
RULE_OUTLIER = "B1_outlier"
RULE_ADJACENT_SWAP = "B4_adjacent_swap"


PROVABLY_INVALID = frozenset({RULE_NONFINITE, RULE_NAV_INCONSISTENT})


def _num(value):
    """Decimal / int / float / 数字串 → 有限 float;None / bool / 空串 / 非有限 → None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return safe_finite(value)


def _ymd_to_date(ymd: str):
    try:
        return _date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))
    except (TypeError, ValueError):
        return None


def gap_trading_days(base_ymd: str, latest_ymd: str) -> int:
    """(base, latest] 之间的 A 股交易日数;算不出 / 非正 → 1(不放宽)。"""
    start, end = _ymd_to_date(base_ymd), _ymd_to_date(latest_ymd)
    if start is None or end is None or end <= start:
        return 1
    try:
        from core.trading_calendar import is_trading_day
    except Exception:  # noqa: BLE001 —— 日历不可用时不放宽
        return 1
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        try:
            if is_trading_day(cur):
                days += 1
        except NotImplementedError:
            return 1
        cur += timedelta(days=1)
        if (cur - start).days > 400:
            break
    return max(1, days)


def percentile(values, q: float):
    """最近邻百分位(样本升序,q∈[0,1]);空 → None。"""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    idx = min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))
    return vals[idx]


def nav_event(act) -> bool | None:
    """B2:该 actual 最新日是否发生净值事件(分红 / 拆分)。

    v1.12.59 起优先用官方记录的分红 / 折算标记(`NAV_EVENT_KEY`,monitor 取官净时写入);旧缓存没有标记时
    才看累计净值差 —— 份额折算过的基金累计净值 ≈ a × 单位净值 + b(a ≠ 1),差值随涨跌漂移、几乎每天
    超阈值，会让 A2 涨幅自洽核对被跳过。旧判据四个字段齐全才判;缺 → None。"""
    if not isinstance(act, Mapping):
        return None
    marker = act.get(NAV_EVENT_KEY)
    if isinstance(marker, bool):
        return marker
    nav, base_nav = _num(act.get("nav")), _num(act.get("base_nav"))
    ljjz, prev_ljjz = _num(act.get("ljjz")), _num(act.get("prev_ljjz"))
    if None in (nav, base_nav, ljjz, prev_ljjz):
        return None
    return abs((ljjz - prev_ljjz) - (nav - base_nav)) > EPS_EVENT


def pnl_rate_basis(act) -> str:
    """保存金额计算依据。明确没有分红/折算时，一律按净值差算，异常涨幅只留作证据。

    与 A2 共用净值事件判定。旧入账事件缺少依据，沿用原来的差额阈值，
    不拿今天的证据重新解释旧金额。涨幅缺失与能否使用涨幅分开判断。
    """
    if "rate_basis" in act:
        return act["rate_basis"]
    event = nav_event(act)
    if event is None:
        return "unknown"
    return "event" if event else "nav"


def official_per_share_delta(act, *, nav_override=None):
    """官方单份日收益。卖出成交价替代单位净值时，仍只加回官净实际除掉的分配。"""
    if not isinstance(act, Mapping):
        return None
    nav = strict_decimal(act.get("nav"))
    base = strict_decimal(act.get("base_nav"))
    price = nav if nav_override is None else strict_decimal(nav_override)
    if nav is None or base is None or price is None or min(nav, base, price) <= 0:
        return None
    if OFFICIAL_DIVIDEND_KEY in act:
        # 互认份额的记录直接带两处来源核实过的每份现金分红：按金额加回，不从涨幅反推。
        # 反推要过 0.05 个百分点的门槛，小额分红会被当成没有，补记时还可能对不上前值。
        cash = strict_decimal(act.get(OFFICIAL_DIVIDEND_KEY))
        if cash is None or cash < 0:
            return None
        try:
            return price - base + cash
        except DecimalException:
            return None
    rate = strict_decimal(act.get("rate"))
    try:
        delta = nav - base
        if rate is not None and pnl_rate_basis(act) != "nav" and abs(delta / base * 100 - rate) > Decimal("0.05"):
            return price - nav + base * rate / 100
        return price - base
    except DecimalException:
        return None


def b1_threshold(act, nav_date: str, window=None) -> float:
    'B1 阈值:min(T_abs, max(k×P90, 下限)),窗口不足只用 T_abs。'
    window = official_window.window_from_actual(act) if window is None else window
    others = [abs(v) for d, v in window.items() if v is not None and d != nav_date]
    thr = T_ABS_PP
    if len(others) >= MIN_WINDOW_FOR_P90:
        p90 = percentile(others, 0.9)
        if p90 is not None:
            thr = min(T_ABS_PP, max(K_P90 * p90, B1_FLOOR_PP))
    latest = official_window.compact_ymd(act.get("date")) if isinstance(act, Mapping) else ""
    base = official_window.compact_ymd(act.get("base_date")) if isinstance(act, Mapping) else ""
    # 路径 C(nav_date > latest)不进这里:基准日不可证,不放宽(见 docstring)。
    if nav_date and nav_date == latest and base:
        gap = gap_trading_days(base, latest)
        if gap > 1:
            thr *= min(gap, MAX_GAP_RELAX)
    return thr


def same_day_baseline(act, day: str) -> bool:
    return bool(day and isinstance(act, Mapping)
                and official_window.compact_ymd(act.get("date")) == day
                and official_window.compact_ymd(act.get("base_date")) == day)


def display_rate(act) -> float | None:
    """官方回显只排除可证伪的涨幅，统计异常仍按原口径展示。"""
    if not isinstance(act, Mapping):
        return None
    latest = official_window.compact_ymd(act.get("date"))
    rate = _num(act.get("rate"))
    return None if check_label(act, latest, rate) in PROVABLY_INVALID else rate


def check_label(act, nav_date: str, rate) -> str | None:
    """`rate` 作为 `nav_date` 的学习标签是否可用;不可用返回规则名,可用返回 None。"""
    r = _num(rate)
    if r is None:
        return RULE_NONFINITE
    if not isinstance(act, Mapping):
        return None
    window = official_window.window_from_actual(act)
    latest = official_window.compact_ymd(act.get("date"))
    # A2:只对最新日(nav / base_nav 都是它的),且不是净值事件日
    if nav_date and nav_date == latest:
        if same_day_baseline(act, nav_date):
            return RULE_NAV_INCONSISTENT
        event = nav_event(act)
        nav, base_nav = _num(act.get("nav")), _num(act.get("base_nav"))
        if event is False and nav is not None and base_nav is not None and base_nav > 0:
            implied = (nav / base_nav - 1.0) * 100.0
            # ε 下限 0.02pp;单位净值只有 4 位小数,低净值基金的比值舍入误差可超过它,按精度放宽:
            # 涨幅两位小数 ±0.005pp + 两个 NAV 各 ±0.00005 → 约 100×0.0001/base_nav pp
            eps = max(EPS_NAV_PP, 0.005 + 100.0 * 0.0001 / base_nav)
            if abs(r - implied) > eps:
                return RULE_NAV_INCONSISTENT
    # B1(含 B3 放宽)
    if abs(r) > b1_threshold(act, nav_date, window):
        return RULE_OUTLIER
    # B4:与相邻(前一 / 后一)有效日反号等幅
    if abs(r) > T_PAIR_PP and nav_date in window:
        days = sorted(window)
        pos = days.index(nav_date)
        for neighbour in (days[pos - 1] if pos > 0 else None, days[pos + 1] if pos + 1 < len(days) else None):
            if neighbour is None:
                continue
            other = window.get(neighbour)
            if other is not None and abs(r + other) < EPS_PAIR_PP:
                return RULE_ADJACENT_SWAP
    return None
