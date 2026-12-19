"""互认持有收益的逐日分红依据。公告只作核对，不能代替实收现金。

主流程已经核实的旧日随同一代证据归档，供长期持有续接使用。它不会反向更新
官方涨跌、学习或入账。较新窗口能推翻旧日；不完整、跨份额、断档一律不续算。
"""
from __future__ import annotations

import time
from datetime import date, timedelta
from decimal import Decimal

from core import hk_mutual as hk
from core.money import strict_decimal
from core.mutual_identity import MUTUAL_DAYS_KEY, price_only
from core.valuation.regions import is_mutual_dealing_day

# 仅保留滚出实时核对窗口的旧日。更长的区间用已核实的月度历史；不因超限默认无分红。
_MAX_DAYS = 6000


def _past(snap, row):
    archive = snap.get("cash_archive")
    if not isinstance(archive, dict) or len(archive) > _MAX_DAYS:
        return {}
    return hk._checked_evidence({**snap, "days": archive}, row)


def archive_before(row, snap, secondary, known, days, prices, events):
    """调用者已持写锁，只有滚出窗口的核实记录可归档。撤回、冲突和缺口不能跨过。"""
    current = max((snap, secondary), key=hk._generation)
    past = _past(current, row)
    if not prices:
        return past
    # 暂缺近期证据时保留窗口以前的既有事实，不能因为可用日期不足而重置整段。
    cutoff = min(min(days, default=min(prices)), min(prices))
    merged = {**past, **known}
    payouts = dict(events or ())
    return {day: merged[day] for day in sorted(merged)[-_MAX_DAYS:] if day < cutoff
            and (events is None or Decimal(merged[day][3]) == Decimal(payouts.get(day, "0")))}


def _saved(code):
    """只读，使用与主流程相同的双文件提交顺序，不补写历史。"""
    profile = hk.local_profile(code)
    if not profile:
        return {}
    row = {"FCODE": code, "HKFCODE": profile["hk_code"]}
    try:
        main = hk._read_commit(hk._evidence_path(row), time.time())
        second = hk._read_commit(hk._secondary_path(row), time.time())
        known = hk._committed_days(row, main, second, time.time())
        if not known:
            return {}
        past = _past(max((main, second), key=hk._generation), row)
        first = min(known)
        merged = {**{d: value for d, value in past.items() if d < first}, **known}
        events = hk.dividends(None, row, refresh=False)
        if events is not None:
            # 滚出实时窗口后才补发的公告也能使旧的无分红证据失效，不能直接转为到账。
            paid = {ex: Decimal(amount) for _, ex, _, amount in events}
            merged = {day: fact for day, fact in merged.items()
                      if Decimal(fact[3]) == paid.get(day, Decimal(0))}
        return merged
    except hk._ERRORS:
        return {}


def announcement(code, ex_date, amount):
    """只显示与核实金额相符的公告日期。发放日期不证明账户已经收款。"""
    profile = hk.local_profile(code)
    if not profile:
        return None
    row = {"FCODE": code, "HKFCODE": profile["hk_code"]}
    for registered, day, issued, per_unit in hk.dividends(None, row, refresh=False) or ():
        if day == ex_date and Decimal(per_unit) == amount:
            return {"registered": registered or None, "issued": issued or None, "per_unit": per_unit}
    return None


def _consecutive(start: str, end: str) -> bool:
    previous, current = date.fromisoformat(start), date.fromisoformat(end)
    if not 0 < (current - previous).days < 40:
        return False
    while (previous := previous + timedelta(days=1)) < current:
        if is_mutual_dealing_day(previous) is not False:
            return False
    return True


def amounts_since(code, act, since):
    """从本轮官净沿前值逐笔回溯，返回 (since, 官净日] 的每份公告金额。只读本地。"""
    if not since or price_only(code, act) or not act.get(MUTUAL_DAYS_KEY):
        return None
    try:
        current = act["date"]
        if since > current or date.fromisoformat(since).isoformat() != since:
            return None
        facts = act[MUTUAL_DAYS_KEY]
        if not isinstance(facts, dict) or current not in facts:
            return None
        if strict_decimal(facts[current]["nav"]) != strict_decimal(act.get("nav")):
            return None
        if since == current:
            return {} if facts[current].get("state") == "verified" else None
        edge = min(facts)
        stored = _saved(code) if since < edge else {}
        values = {}
        nav = strict_decimal(act.get("nav"))
        while current > since:
            if nav is None or nav <= 0:
                return None
            if current > edge:
                fact = facts.get(current)
                if not isinstance(fact, dict) or fact.get("state") != "verified":
                    return None
                price, previous, base, amount = (fact[k] for k in ("nav", "base_date", "base_nav", "dividend"))
            elif current in stored:
                price, previous, base, amount = stored[current]
            else:
                # 已有历史的份额，允许用月度双源补足首个实时窗口以前的区间。
                from core import mutual_history
                old = mutual_history.verified_dividends(None, code, since, current, expected_nav=nav)
                if old is None:
                    return None
                return {**old, **values}
            cash = strict_decimal(amount)
            if (strict_decimal(price) != nav or cash is None or not 0 <= cash < 1000000
                    or not _consecutive(previous, current)):
                return None
            values[current] = cash
            current, nav = previous, strict_decimal(base)
        if (current != since or nav is None or nav <= 0
                or (current >= edge and (current not in facts or strict_decimal(facts[current]["nav"]) != nav))):
            return None
        return values
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, OSError):
        return None
