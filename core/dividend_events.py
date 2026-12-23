'持有收益分红修正用的官方分红 / 份额折算事件。'
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext

from core.money import strict_decimal
from core.timeutil import ymd_dash

CACHE_FIELD = "div_events"
KIND_CASH = "cash"
KIND_CONVERSION = "conversion"
_KINDS = (KIND_CASH, KIND_CONVERSION)
_ZERO = Decimal("0")
_CONVERSION_MARKER = Decimal("106")


@dataclass(frozen=True)
class DividendEvents:
    start: str          # 记录覆盖的最早净值日
    end: str            # 记录覆盖的最新净值日
    full: bool          # 是否已取到全部历史(此时任何起算日都被覆盖)
    events: tuple       # ((date, kind, Decimal), ...),按日期升序

    def covers(self, start_date: str) -> bool:
        """起算日之后的事件是否都在记录里(``start`` 当天的事件按规则本就不计入)。"""
        return self.full or self.start <= start_date

    def to_cache(self) -> dict:
        return {
            "from": self.start, "to": self.end, "full": self.full,
            "events": [[day, kind, format(value, "f")] for day, kind, value in self.events],
        }


def _is_day(value) -> bool:
    return isinstance(value, str) and ymd_dash(value) == value


def _marker(value) -> Decimal | None:
    """份额折算标记:空 → 0;合法值只认 0 / 106,其余(含坏值)返回 None。"""
    if value in (None, "", "--"):
        return _ZERO
    if isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite() or parsed not in (_ZERO, _CONVERSION_MARKER):
        return None
    return parsed


def parse_records(records: Sequence, *, full: bool) -> DividendEvents | None:
    """lsjz 原始记录 → :class:`DividendEvents`;任一记录日期 / 标记 / 数值不合法即返回 None。"""
    if not records:
        return None
    days = set()
    events = []
    for record in records:
        if not isinstance(record, Mapping):
            return None
        day = record.get("FSRQ")
        if not _is_day(day) or day in days:
            return None
        days.add(day)
        marker = _marker(record.get("FHFCBZ"))
        if marker is None:
            return None
        value_raw = record.get("FHFCZ")
        if marker == _CONVERSION_MARKER:
            ratio = strict_decimal(value_raw)
            if ratio is None or ratio <= 0:
                return None
            events.append((day, KIND_CONVERSION, ratio))
            continue
        if value_raw in (None, "", "--"):
            continue
        cash = strict_decimal(value_raw)
        if cash is None or cash < 0:
            return None
        if cash > 0:
            events.append((day, KIND_CASH, cash))
    events.sort(key=lambda event: event[0])
    return DividendEvents(min(days), max(days), bool(full), tuple(events))


def record_has_event(record) -> bool | None:
    """单条 lsjz 记录当天有无现金分红 / 份额折算(v1.12.59,B2 净值事件判定);日期 / 标记 / 数值
    不合法返回 None,由调用方回退旧判据。"""
    parsed = parse_records([record], full=False)
    return None if parsed is None else bool(parsed.events)


def from_cache(raw) -> DividendEvents | None:
    """读缓存形态;结构或任一字段不合法按缺失(None)处理。"""
    if not isinstance(raw, Mapping):
        return None
    start, end, full = raw.get("from"), raw.get("to"), raw.get("full")
    if not isinstance(full, bool) or not (_is_day(start) and _is_day(end) and start <= end):
        return None
    rows = raw.get("events")
    if not isinstance(rows, list):
        return None
    events = []
    for row in rows:
        if not (isinstance(row, list) and len(row) == 3):
            return None
        day, kind, value_raw = row
        if not (_is_day(day) and start <= day <= end) or kind not in _KINDS or not isinstance(value_raw, str):
            return None
        value = strict_decimal(value_raw)
        if value is None or value <= 0:
            return None
        events.append((day, kind, value))
    days = [event[0] for event in events]
    if days != sorted(days) or len(set(days)) != len(days):
        return None
    return DividendEvents(start, end, full, tuple(events))


def merge(old: DividendEvents, new: DividendEvents) -> DividendEvents | None:
    """把较新的记录窗口接到旧记录后面。两段不相接(中间可能漏事件)或新段没有更新时返回 None。"""
    if new.start > old.end or new.end < old.end:
        return None
    if new.full or new.start <= old.start:
        return new
    kept = tuple(event for event in old.events if event[0] < new.start)
    return DividendEvents(old.start, new.end, old.full, kept + new.events)


def per_share_dividend(lots: Sequence, events: DividendEvents, *, end_date: str | None):
    """按批次份额加权的持有期每份现金分红 → (Decimal, 持有期内是否有份额折算)。

    ``lots`` 为 ``[(起算日, 份额 Decimal)]``;除息日晚于起算日且不晚于 ``end_date``(当前官净日,
    None 不设上限)才计入。份额 ≤ 0 的批次不参与加权;没有可加权份额时返回 (0, False)。"""
    per_share, _, conversion = position_dividend(lots, events, end_date=end_date, shares_held=_ZERO)
    return per_share, conversion


def position_dividend(
    lots: Sequence, events: DividendEvents, *, end_date: str | None, shares_held: Decimal,
) -> tuple[Decimal, Decimal, bool]:
    """同一批事件给出每份分红和当前持仓对应的未舍入现金合计，保留原折算判据。"""
    with localcontext() as ctx:
        ctx.prec = 80
        weighted = _ZERO
        total = _ZERO
        conversion = False
        for start, shares in lots:
            if shares <= 0:
                continue
            cash = _ZERO
            for day, kind, value in events.events:
                if day <= start or (end_date is not None and day > end_date):
                    continue
                if kind == KIND_CONVERSION:
                    conversion = True
                else:
                    cash += value
            weighted += cash * shares
            total += shares
        if total <= 0:
            return _ZERO, _ZERO, False
        # 部分历史缺失时批次份额可能与持仓不同。先乘后除，避免循环小数乘回时越过半分。
        cash_total = weighted * shares_held / total
    return weighted / total, cash_total, conversion
