"""按更新节奏生成入账日预览；原行情估值、持有收益和影子账本保持独立。"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

from core import disclosure_timing as timing
from core.money import strict_decimal
from core.hk_mutual import daily_excluded
from core.mutual_identity import actual_of, is_mutual
from core.fund_sanitizer import addressable_rows
from core.valuation import champion_model, nav_alignment, overseas_sessions as osx
from core.valuation.constants import _DISPLAY_POLICY_VERSION, _DISPLAY_STATUS_RECORDED
from web.services.daily_pnl_service import (
    _holding_runtime_source_allowed,
    _is_overnight,
    _mutual_unverified_day,
    _no_estimate,
    _overseas_display_estimate,
    _shares_asof_nav_date,
    hk_open_day,
    row_anchor,
    target_sessions_closed,
)

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
HUNDRED = Decimal("100")


def _stored_rate(entry, code, target):
    """只用目标日原有展示章，不把 raw 训练值或今日估值冒充历史展示。"""
    slot = (entry.get("pending_estimates") or {}).get(target.replace("-", ""))
    if not isinstance(slot, dict) or slot.get("nav_date") != target.replace("-", ""):
        return None
    # v1.15.2:展示身份是全局版本,或与槽里来源证据对得上的记账台候选身份(这只基金被候选接管展示的日子)。
    if (slot.get("display_status") != _DISPLAY_STATUS_RECORDED
            or not champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)
            or not slot.get("display_source")):
        return None
    state = {**slot, "est_source": slot.get("display_source")}
    if not _holding_runtime_source_allowed(entry, state, code):
        return None
    return strict_decimal(slot.get("display_rate"))


def _quoted_at_close(entry, row, target) -> bool:
    """目标日的待配槽是不是用这只指数当天的收盘报价算的。"""
    day = target.replace("-", "")
    slot = (entry.get("pending_estimates") or {}).get(day)
    return isinstance(slot, dict) and slot.get("hk_close") == {"anchor": row_anchor(row, entry), "session_date": day}


def _estimate(item, position, entry, row, target, now, closed_session):
    """金额按目标净值日份额重算；缺基准或完整场次时留空。"""
    if _no_estimate(row):
        return None            # v1.15.2「不估」:这只基金不出估值,待入账部分留空(不拿以前留下的展示章估)
    shares = _shares_asof_nav_date(item, target)
    if shares is None:
        return None
    if shares == 0:
        return ZERO
    if (position and position.get("preview_nav_date") == target
            and position.get("preview_kind") in {"live", "locked", "estimate", "pending", "cleared"}):
        return strict_decimal(position.get("preview_daily_pnl"))
    if (target == now.date().isoformat() and not row.get("is_today_real")
            and hk_open_day(row, now.strftime("%Y%m%d"), entry) and not _quoted_at_close(entry, row, target)):
        return None            # 港股开市却没有当天行情:可信的锁定值已由上面的持仓行给出，不拿盘前留下的展示章估
    code = item["code"]
    if _is_overnight(item.get("name"), row, entry, code):
        mode = nav_alignment.us_nav_day_mode(code)
        candidates = osx.session_candidates(target.replace("-", ""), mode)
        possible = [r["date"] for r in candidates or [] if r["status"] != osx.CANDIDATE_HOLIDAY]
        if not possible or max(possible) > closed_session:
            return None
        estimate = _overseas_display_estimate(
            entry, row, now.strftime("%Y%m%d"), name=item.get("name"), code=code,
            closed_session=max(possible), inflight_session=None, purpose=osx.PURPOSE_PNL,
        )
        if estimate is None or estimate.target_dash != target:
            return None
        return estimate.amount(shares)
    act = actual_of(entry, code) or {}
    act_day = date.fromisoformat(act["date"])
    target_date = date.fromisoformat(target)
    if act_day >= target_date:
        return None
    base = strict_decimal(act.get("nav"))
    if base is None or base <= 0:
        return None
    # 连续未披露日需要完整的前序展示链；不能直接拿过早官净当昨日净值。
    cursor = timing.next_trading_day(act_day, mutual=is_mutual(code))
    for _ in range(30):
        rate = _stored_rate(entry, code, cursor.isoformat())
        if rate is None or rate <= -HUNDRED:
            return None
        if cursor == target_date:
            return shares * base * rate / HUNDRED
        base *= Decimal("1") + rate / HUNDRED
        cursor = timing.next_trading_day(cursor, mutual=is_mutual(code))
        if cursor > target_date:
            return None
    return None


def build_preview(fund_list, positions, cache, row_map, booked, nav_log, profiles, now, closed_session, total_cost):
    """已入账事实加预计今日披露的未确认部分；同一净值日不重复计算。"""
    today = now.date().isoformat()
    booked_today = booked["per_code"] if booked.get("booked_date") == today else {}
    pos_map = {p["code"]: p for p in positions}
    logs = (nav_log or {}).get("funds") or {}
    total = ZERO
    any_value = False
    missing = 0
    learning = 0
    counts = dict.fromkeys(("official", "live", "locked", "estimate", "pending", "closed", "missing"), 0)
    for item in addressable_rows(fund_list):
        code = item["code"]
        if daily_excluded(cache.get(code), code):
            continue
        position = pos_map.get(code)
        fact = booked_today.get(code)
        official_amount = fact["amount"] if fact else ZERO
        dates = list(fact["nav_dates"]) if fact else []
        policy = profiles.get(code) or {"lag": None, "status": "learning", "sample_count": 0}
        target = None
        pending_amount = None
        complete = False
        reason = None
        known = False
        relevant = position is not None or fact is not None
        try:
            if policy.get("status") == "identified" and policy.get("lag") is not None:
                target = (timing.target_day(now.date(), policy["lag"], mutual=True) if is_mutual(code)
                          else timing.target_day(now.date(), policy["lag"]))
                if target is not None:
                    shares = _shares_asof_nav_date(item, target)
                    relevant = relevant or (shares is not None and shares > 0)
                    events = (logs.get(code) or {}).get("events") or []
                    known = any(e.get("nav_date") == target and e.get("booked_date", "") <= today
                                and "replaces" not in e and not e.get("gap_from") for e in events)
                    act = actual_of(cache.get(code), code) or {}
                    known = known or act.get("date") == target
                    waiting = _mutual_unverified_day(code, act, target)
                    if waiting and target not in dates and shares != 0:
                        # 净值单价先到、分红仍待核，不能判成已入账的零收益。
                        reason = "official_pending"
                    elif known:
                        # 事实已确认：本日入账取上面的真实事件，过去已入账不重复计一次。
                        pending_amount, complete = ZERO, True
                        if not fact:
                            reason = "already_booked"
                    elif shares == 0:
                        pending_amount, complete = ZERO, True
                        reason = "no_target_shares"
                    elif target_sessions_closed(cache.get(code) or {}, code, target):
                        # 按入账日自己的目标净值日判断，与净值日预览互不借用
                        pending_amount, complete = ZERO, True
                        reason = "market_closed"
                    else:
                        pending_amount = _estimate(item, position, cache.get(code) or {},
                                                   row_map.get(code) or {}, target, now, closed_session)
                        complete = pending_amount is not None
                        if complete and target not in dates:
                            dates.append(target)
                        reason = None if complete else "target_estimate_missing"
                else:
                    # 非交易日没有普通到期目标；实际周末披露事件仍照常计入。
                    pending_amount, complete = ZERO, True
            else:
                reason = policy.get("status", "learning")
        except NotImplementedError:
            timing.warn_calendar_unavailable(now.year)
            reason = "calendar_unavailable"
        except (ArithmeticError, ValueError, TypeError, KeyError):
            reason = "target_unavailable"
        if not relevant:
            continue
        value = official_amount + (pending_amount or ZERO) if fact or pending_amount is not None else None
        if complete and target is not None and not known and reason not in {"no_target_shares", "market_closed"}:
            kind = "pending"
            if position and position.get("preview_nav_date") == target:
                source_kind = position.get("preview_kind")
                if source_kind in {"live", "locked", "estimate"}:
                    kind = source_kind
        else:
            kind = "official" if fact else "closed" if complete else "missing"
        if not complete:
            missing += 1
        if policy.get("status") != "identified":
            learning += 1
        counts[kind if complete else "missing"] += 1
        if value is not None:
            total += value
            any_value = True
        view = {"amount": value, "nav_dates": sorted(set(dates)), "target_nav_date": target,
                "kind": kind, "complete": complete, "reason": reason, "policy": policy, "date": today}
        if position is not None:
            position["booking_preview"] = view
    cost = strict_decimal(total_cost)
    return {"amount": total if any_value else None,
            "pct": total / cost * HUNDRED if any_value and cost is not None and cost > 0 else None,
            "date": today, "as_of": now.isoformat(timespec="seconds"), "missing_count": missing,
            "learning_count": learning, "counts": counts, "complete": missing == 0}
