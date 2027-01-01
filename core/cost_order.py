"""成本分摊顺序。按持仓锁内成本实际变化编号，晚写的赎回流水继承提交时的编号。"""
from __future__ import annotations

import hashlib
import json

from core.funds_schema import container_entries, history_rows, pending_sell_rows, rows_of
from core.timeutil import parse_ymd


def _sales(item):
    return pending_sell_rows(item) + rows_of(item, "failed_pending")


def sequence(row):
    value = row.get("cost_seq")
    return value if type(value) is int and value > 0 else 0


def next_sequence(item):
    """仅在增加或扣除成本时分配。在途申购尚未入账，不参与；旧流水不补号。"""
    return max((sequence(row) for row in history_rows(item) + _sales(item)), default=0) + 1


def sale_day(row):
    """已结算赎回顺延后仍以最初扣减日定位；未结算记录使用申请的成交日。"""
    return parse_ymd(row.get("sell_date") or row.get("applied_date") or row.get("date"))


def _all_sales(item):
    return [row for row in history_rows(item) if row.get("type") == "sell"] + _sales(item)


def can_backfill_dca(item):
    """定投例外只适用于日期清楚的交易，损坏的卖出资料不能当作一般入账延迟。"""
    if review_invalid(item):
        return False
    for field in ("history", "pending_sells", "failed_pending"):
        entries, ok = container_entries(item, field)
        if not ok or any(not isinstance(row, dict) for row in entries):
            return False
    if item.get("pending_sell") is not None and not isinstance(item["pending_sell"], dict):
        return False
    return all(sale_day(row) is not None for row in _all_sales(item))


def crosses_cost(item, day, *, selling=False):
    """只检查已经改变成本的反向交易；同日按实际顺序，不拿分红排序来重排成本。

    赎回顺延时，成本在原申请时已经分摊。在途、失败赎回也已扣减。
    不用已结算流水的列表下标推断分摊先后。
    """
    target = parse_ymd(day)
    if target is None:
        return True
    if not selling:
        return any(day is None or day > target for day in map(sale_day, _all_sales(item)))
    for row in history_rows(item):
        if row.get("type") == "buy":
            other = parse_ymd(row.get("date"))
            if other is None or other > target:
                return True
    return False


def affected_sale_ids(item):
    """只标出买入实际加回之前已经扣了成本、且成交归属日晚于该买入的卖出。

    返回同一份持仓对象中的原件身份，不在旧交易上补写标记。后续新增卖出即使
    日期也较晚，分摊时已含这笔买入，不能仅凭成交日期把它标成冲突。
    """
    if not item.get("cost_review") or review_invalid(item):
        return set()
    late = set(map(parse_ymd, item["cost_review"].get("late", [])))
    buys = [(parse_ymd(row.get("date")), sequence(row)) for row in history_rows(item)
            if row.get("type") == "buy" and parse_ymd(row.get("date")) in late]
    withdrawn = set(map(parse_ymd, item["cost_review"].get("retracted", [])))
    affected = set()
    for sale in _all_sales(item):
        if parse_ymd(sale.get("date")) in withdrawn:
            affected.add(id(sale))
        sold = sale_day(sale)
        if sold and any(bought < sold and sequence(sale) < seq for bought, seq in buys):
            affected.add(id(sale))
    return affected


def finish_backfill(item, day, *, late):
    """一笔境内补记已成功，保留受影响的日期；不再让旧待补清单吞掉已入账的交易。"""
    if late:
        note_review(item, "late", [day])
    review = item.get("cost_review")
    if review and day in review.get("deferred", ()):
        review["deferred"] = [d for d in review["deferred"] if d != day]
        if not review["deferred"]:
            review.pop("deferred")
        if not any(review.values()):
            item.pop("cost_review")


def may_reverse(item, history, settled, day):
    """只允许撤销最后一次成本增加。旧流水无可靠顺序时保留日期保护，额外拒绝倒序。"""
    seq = min(map(sequence, settled))
    checked = item.get("cost_checked_seq")
    if "cost_review" in item or (checked is not None and (type(checked) is not int or seq <= checked)):
        return False
    pending = _sales(item)
    if any(not sequence(row) or sequence(row) >= seq for row in pending):
        return False
    target_seen = False
    for row in history:
        if any(row is buy for buy in settled):
            target_seen = True
            continue
        prior = sequence(row)
        if seq and prior:
            if prior >= seq:
                return False
        elif target_seen or parse_ymd(row.get("date")).isoformat() >= day:
            # 遗留数据只有先后存疑时拒绝，不用流水顺序放行同日撤销。
            return False
    return True


def pending_retractions(item, withdrawn):
    """按实际成交日找流水，忽略期初与申请日。核对只认该次撤回和当时这组交易。"""
    if not withdrawn or review_invalid(item):
        return {}
    trades = {}
    for row in history_rows(item):
        if row.get("type") not in ("buy", "sell") or row.get("src") == "opening":
            continue
        day = parse_ymd(row.get("date"))
        if day and day.isoformat() in withdrawn:
            trades.setdefault(day.isoformat(), []).append(
                [str(row.get(k)) for k in ("type", "date", "nav", "shares", "cost_seq")])
    result = {}
    for day, rows in trades.items():
        raw = json.dumps([day, withdrawn[day], rows]).encode()
        key = hashlib.sha256(raw).hexdigest()
        if item.get("nav_checked", {}).get(day) != key and item.get("nav_review", {}).get(day) != key:
            result[day] = key
    return result


def note_retractions(item, withdrawn):
    """与持仓一起落盘，重启、重复扫描和账本裁剪都不自动解除。"""
    pending = pending_retractions(item, withdrawn)
    if not pending:
        return False
    note_review(item, "retracted", pending)
    item.setdefault("nav_review", {}).update(pending)
    return True


def retraction_open(item):
    review = item.get("cost_review")
    return isinstance(review, dict) and bool(review.get("retracted"))


def review_invalid(item):
    """字段缺失表示无需核对。显式空值、非列表、未知键及无有效日期的记录都不能覆盖。"""
    if not isinstance(item, dict):
        return True
    for field in ("nav_checked", "nav_review"):
        if field in item and (not isinstance(item[field], dict) or any(
                not parse_ymd(day) or not isinstance(key, str) or len(key) != 64
                for day, key in item[field].items())):
            return True
    if "cost_review" not in item:
        return "nav_review" in item
    review = item["cost_review"]
    if not isinstance(review, dict) or set(review) - {"deferred", "late", "retracted"}:
        return True
    for days in review.values():
        if not isinstance(days, list) or any(not parse_ymd(day) for day in days):
            return True
    return not any(review.values()) or set(review.get("retracted", [])) != set(item.get("nav_review", {}))


def note_review(item, kind, days):
    """记录待核对的日期。只保存事实，不在重新扫描时自动抹除提示。"""
    if review_invalid(item):
        raise ValueError("成本核对记录异常")
    review = item.setdefault("cost_review", {})
    review[kind] = sorted(set(review.get(kind, ())).union(days))


def review_status(item):
    """给持仓页和调整弹窗的同一份日期清单。校验值防止用旧弹窗确认新问题。"""
    if "cost_review" not in item or review_invalid(item):
        return None
    review = item["cost_review"]
    result = {kind: review.get(kind, []) for kind in ("deferred", "late")}
    basis = [item.get("code"), result, next_sequence(item)]
    if review.get("retracted"):
        result["retracted"] = review["retracted"]
        basis.append(item["nav_review"])
    raw = json.dumps(basis, sort_keys=True).encode()
    return {**result, "revision": hashlib.sha256(raw).hexdigest()}


def confirm_review(item):
    """用户已显式核对列出的日期和当前持仓。只占用这些日期，不替用户造流水或跳过游标。"""
    if review_invalid(item):
        raise ValueError("成本核对记录异常")
    dates = item["cost_review"].get("deferred", [])
    if dates:
        item["dca_accounted"] = sorted(set(item.get("dca_accounted", ())).union(dates))
    if "nav_review" in item:
        item.setdefault("nav_checked", {}).update(item.pop("nav_review"))
    item["cost_checked_seq"] = next_sequence(item) - 1
    item.pop("cost_review")
