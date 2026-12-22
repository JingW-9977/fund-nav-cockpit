import hashlib
import json
import logging
import uuid
import time
from decimal import Decimal

from fastapi import HTTPException

from core import anchor_overrides, hk_mutual, mutual_benchmark, mutual_trades
from core import config as _core_config
from core import cost_order, dca_plan, dca_records, funds_schema, purchase_fee, redeem_fee, user_cache_guard
from core.user_store import require_store
from core.config import FUNDS_STATUS_OK, is_valid_anchor
from core import disclosure_timing
from core.data import FETCHER, GLOBAL_FETCH_POOL
from core.engine.anchor_resolver import get_resolved_anchor, peek_resolved_anchor
from core.pending_projection import BUY_ORIGIN_DCA_PREDICTION, buy_origin, pending_stage_meta
from core.money import stored_decimal, strict_decimal, usable_decimal
from core.safe_num import safe_finite
from core.timeutil import now_bjt, parse_ymd, ymd_sort_key_desc
from web.cache_state import WRITE_INVALIDATION_KEYS, invalidate_read_cache
from web.decimal_utils import D, PLACES_COST, PLACES_MONEY, PLACES_SHARES
from web.observability import record_stage, stage_elapsed_ms
from web.dashboard_identity import is_pure_watch_row
from web.fund_sanitizer import (
    addressable_rows, canonical_code, container_entries,
    display_name_or_code, history_rows, merge_back_dropped, rows_of,
)
from web.fund_ops import CASH_DIVIDEND_DATE_FIELD, CASH_DIVIDEND_FIELD, RecordedCashDividend, _enqueue_pending_buy, _set_total_cost, buy_fund, get_fund_index, get_fund_or_404, invalidate_intraday_pnl_snapshot, lookup_fund_name, normalize_fund, recorded_cash_dividend, require_non_negative, require_writable_containers, resolve_market_group, sell_fund, validate_fund_code
from web.services import write_requests
from web.services.snapshot_service import _iter_pending_buys, _iter_pending_sells, invalidate_today_snapshot

logger = logging.getLogger(__name__)


FUNDS_EVENT_RECEIPT_SECONDS = 2.0


# ── v1.9.0 多用户 → v1.10.18 T57:store 必传,legacy 全局 funds.json 分支已收口 ──
def _funds_lock(store):
    return require_store(store).lock


def _load(store):
    """读「当前全部持仓」;持仓表处于损坏态(结构坏 / 解码失败)一律 409。

    ★ R10-P1#1 **同类扫描**收口:codex 点的是「诊断读取会覆写损坏文件」,同一个洞在
    用户写路径上还开着 —— loader 把损坏态退化成 `[]`,create 拿它当"当前全部持仓"
    append 后整份 save,损坏文件被覆写成「只剩这一笔」,原有(读不出来的)持仓全丢
    (探针坐实:create 返回 ok、文件被覆写)。fund_service 的每条 CRUD 都以本函数
    返回值参与后续 save,损坏态必须在读这一步拒绝;update/delete 在空表上本会 404,
    409 的语义更准 ——「不是没有这只基金,是文件坏了」。
    """
    fl, status = require_store(store).load_funds_with_status()
    if status != FUNDS_STATUS_OK:
        raise HTTPException(
            status_code=409,
            detail=(f"持仓表处于损坏态({status}),已阻止本次写入以免覆盖丢失;"
                    "需在服务器上检查 funds.json,"
                    "同目录 .bak / .bak.1 是恢复用的备份"),
        )
    return fl


def _save(store, fl):
    try:
        require_store(store).save_funds(fl)
    except (_core_config.QuarantineViolationError,
            _core_config.FundsMigrationRequiredError,
            _core_config.FundsSchemaIncompleteError) as e:
        # T11 §3.4 b:整表写入丢弃 / 改动了隔离行 —— 写入链 bug,拒存并让调用方看见原因
        raise HTTPException(status_code=409, detail=str(e)) from e


def _scope(store):
    return require_store(store).username


def _normalize_code(code):
    """所有 path code 入口统一调用：strip + 6 位数字校验。
    非法代码统一返回 400，而不是走到 get_fund_or_404 后变成 404。"""
    code = (code or "").strip()
    validate_fund_code(code)
    return code


def get_fund_detail(code, store):
    code = _normalize_code(code)
    fund_list = _load(store)
    _, item = get_fund_or_404(fund_list, code)
    fund = normalize_fund(item, store=store)
    # v1.8.12 #11:market_group(手动覆盖,normalize spread 自带,缺失=自动)之外,
    # 单独透出按名派生值 —— FundMetaModal 的「自动(当前:X)」选项标签用,前端无派生函数。
    # v1.16.0:与列表、收益曲线、市场快照同一个入口(带官方市场证据),不再只按名称。
    fund["market_group_auto"] = resolve_market_group(item.get("name"), None, code)
    if hk_mutual.is_mutual(code):
        try:
            fund["mutual_benchmark"] = mutual_benchmark.read(code)
        except (ValueError, OSError, RecursionError):
            fund["mutual_benchmark"] = None
    return {"fund": fund}


def _manual_retry_ids(store, item):
    """在资金锁内绑定账户、文件版本、归档下标和原单，同日同金额也能逐笔处理。"""
    from web.services.api_service import funds_revision_of

    failed = rows_of(item, "failed_pending_buys")
    if not failed:
        return {}
    revision = funds_revision_of(store)
    if not revision or revision == "missing":
        return {}
    result = {}
    for index, entry in enumerate(failed):
        if entry.get("src") is not None or "original_type" in entry or "raw" in entry:
            continue
        if hk_mutual.is_mutual(item["code"]) and (
                not mutual_trades.valid_terms(entry) or mutual_trades.MISSING_NAV_DATE in entry):
            continue
        day = parse_ymd(entry.get("buy_date"))
        if day is None or day > now_bjt().date() or stored_decimal(entry.get("buy_amount"), "amount")[0] is None:
            continue
        fee = entry.get("fee_rate")
        if fee is not None and stored_decimal(fee, "fee_rate")[0] is None:
            continue
        raw = json.dumps([store.username, item["code"], revision, index, entry], sort_keys=True, default=str)
        result[id(entry)] = hashlib.sha256(raw.encode()).hexdigest()
    return result


def retry_failed_buy_entry(code, payload, store):
    """只把原单移回在途。金额、成交日和费率不可由请求改写，份额仍等官方净值结算。"""
    code = _normalize_code(code)
    mutual_key = _mutual_identity(code) if hk_mutual.is_mutual(code) else None
    with _funds_lock(store):
        funds = _load(store)
        _, item = get_fund_or_404(funds, code)
        require_writable_containers(item, "history", "pending_buys", "failed_pending_buys")
        if sum(canonical_code(row) == code for row in funds) != 1 or cost_order.review_invalid(item):
            raise HTTPException(status_code=409, detail="持仓记录不完整，先核对持仓")
        ids = _manual_retry_ids(store, item)
        failed = rows_of(item, "failed_pending_buys")
        entry = next((row for row in failed if ids.get(id(row)) == payload.retry_id), None)
        if entry is None or (mutual_key and entry.get("mutual_hk") != mutual_key):
            raise HTTPException(status_code=409, detail="失败记录已变化或无法重试，刷新后重新核对")
        new_entry = {**entry, "last_error": None, "retry_count": 0}
        try:
            funds_schema.checked(funds_schema.PendingBuy, new_entry, what="重试申购")
        except funds_schema.SchemaWriteError as exc:
            raise HTTPException(status_code=409, detail="申购记录不完整，无法重试") from exc
        # _load 在锁内读出独立的 FundList。保留整表与行的身份，保存时才能校验隔离行、
        # 按原槽位还原本行及其他基金的异常金额。仅替换两条队列，保留其中未选条目。
        before = _funds_event_before_token(store)
        item["failed_pending_buys"] = [row for row in item["failed_pending_buys"] if row is not entry]
        item["pending_buys"] = [*item.get("pending_buys", []), new_entry]
        _save(store, funds)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        invalidate_today_snapshot(scope=_scope(store))
        ticket = _register_funds_event(store, (code,), before)
    _submit_funds_event(ticket)
    _await_funds_event(ticket)
    return {"ok": True, "date": entry["buy_date"], "message": "已放回待结算队列，等待官方净值核对"}


_MUTUAL_QUEUES = (
    ("failed_pending_buys", "pending_buys", "buy_date"),
    ("failed_pending", "pending_sells", "sell_date"),
)


def _mutual_order_rows(item):
    """复用资金容器判据，旧单值赎回只能核对持仓后移除。"""
    for failed, pending, field in _MUTUAL_QUEUES:
        for queue in (pending, failed):
            for index, entry in enumerate(rows_of(item, queue)):
                yield queue, pending, field, index, entry
    legacy = funds_schema.legacy_pending_sell_row(item)
    if legacy is not None:
        yield funds_schema.FIELD_LEGACY_PENDING_SELL, "pending_sells", "sell_date", 0, legacy


def _order_digest(*values):
    raw = json.dumps(values, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _mutual_actions(store, item):
    """锁内生成单笔操作凭证。回单草稿标识没有写权限，同内容的两笔仍各有自己的提交凭证。"""
    from web.services.api_service import funds_revision_of

    code = item["code"]
    if not hk_mutual.is_mutual(code):
        return {}
    revision = funds_revision_of(store)
    if not revision or revision == "missing":
        return {}
    today = now_bjt().date()
    current = mutual_trades.holding_basis(item)
    result = {}
    for queue, pending, field, index, entry in _mutual_order_rows(item):
        sale = field == "sell_date"
        date = parse_ymd(entry.get(field))
        dca = not sale and dca_records.is_dca_pending_row(entry)
        if (not date or "original_type" in entry or "raw" in entry
                or (entry.get("src") is not None and not dca)):
            continue
        ref = _order_digest(store.username, code, queue, entry)
        actions = {}
        # 完整历史尚未覆盖的原单也能按回单核对，不依赖缺日归档才开放。
        missing = date.isoformat() == entry.get(mutual_trades.MISSING_NAV_DATE)
        bounds = mutual_trades.correction_range(entry, field, today)
        if (bounds and queue != "pending_sell" and (queue == pending or missing) and mutual_trades.valid_terms(entry)
                and not mutual_trades.needs_debit_check(entry)):
            actions.update(correction_ref=ref, correction_id=_order_digest("correct", ref, revision, index),
                           correction_min_date=bounds[0], correction_max_date=bounds[1])
        if not dca:
            mode = "remove"
            if sale:
                if not current:
                    actions["void_blocked_reason"] = "当前持仓依据不完整，先在调整持仓里核对份额、总成本和分红"
                    result[id(entry)] = actions
                    continue
                if mutual_trades.restorable_sale(item, entry, current):
                    mode = "restore"
                else:
                    mode = "confirm_holding"
                    actions["void_holding"] = {key: current.get(key) for key in (
                        "shares", "total_cost", "cash_dividend", "cash_dividend_date")}
            actions.update(void_mode=mode, void_id=_order_digest(mode, ref, revision, index, current))
        result[id(entry)] = actions
    return result


def _mutual_order(store, funds, code, payload, *, void=False):
    _, item = get_fund_or_404(funds, code)
    if sum(canonical_code(row) == code for row in funds) != 1 or cost_order.review_invalid(item):
        raise HTTPException(status_code=409, detail="持仓记录不完整，先核对持仓")
    require_writable_containers(item, "history", "pending_buys", "pending_sells", "failed_pending_buys", "failed_pending")
    actions = _mutual_actions(store, item)
    for queue, pending, field, _, entry in _mutual_order_rows(item):
        op = actions.get(id(entry), {})
        if void:
            if op.get("void_id") != payload.void_id or op.get("void_mode") != payload.mode:
                continue
        else:
            if op.get("correction_id") != payload.correction_id:
                continue
            if (field == "sell_date") != (payload.redeem_fee_rate is not None):
                raise HTTPException(status_code=400, detail="卖出需确认渠道实际赎回费率，买入不填赎回费率")
            if not op["correction_min_date"] <= payload.date <= op["correction_max_date"]:
                raise HTTPException(status_code=400, detail="更正日期限最初原定成交日前后 14 天内，且不晚于今天")
            created = parse_ymd(item.get("created"))
            if ((not created and item.get("created") is not None)
                    or (created and created.isoformat() > payload.date)):
                raise HTTPException(status_code=409, detail="更正日早于建仓日或建仓日不明，先核对持仓")
            if field == "buy_date" and cost_order.crosses_cost(item, payload.date):
                raise HTTPException(status_code=409, detail="更正申购日期早于已分摊成本的卖出，先核对持仓")
        return item, queue, pending, field, entry
    raise HTTPException(status_code=409, detail="待核记录已变化，刷新交易记录后重新核对")


def void_mutual_pending_entry(code, payload, store):
    """按渠道未成交回单撤销手工在途。扣减以后持仓变过时，只接受核对现有账面后的撤单。"""
    code = _normalize_code(code)
    with _funds_lock(store):
        funds = _load(store)
        item, queue, _, field, entry = _mutual_order(store, funds, code, payload, void=True)
        before = _funds_event_before_token(store)
        if payload.mode == "restore":
            original = mutual_trades.restorable_sale(item, entry, mutual_trades.holding_basis(item))
            if original is None:
                raise HTTPException(status_code=409, detail="持仓已变化，先重新核对再撤单")
            # 恢复扣减前的原值，避免清仓、微量尾数或均摊分红再次量化导致差额。
            for key in ("shares", "cost", "total_cost"):
                item[key] = Decimal(original[key])
            if "cash_dividend" in original:
                item[CASH_DIVIDEND_FIELD] = Decimal(original["cash_dividend"])
                item[CASH_DIVIDEND_DATE_FIELD] = original["cash_dividend_date"]
            else:
                item.pop(CASH_DIVIDEND_FIELD, None)
                item.pop(CASH_DIVIDEND_DATE_FIELD, None)
        if queue == funds_schema.FIELD_LEGACY_PENDING_SELL:
            item.pop(queue)
        else:
            item[queue] = [row for row in item[queue] if row is not entry]
        if payload.mode == "confirm_holding":
            mutual_trades.holdings_reviewed(item)
        _save(store, funds)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        invalidate_today_snapshot(scope=_scope(store))
        ticket = _register_funds_event(store, (code,), before)
    try:
        if payload.mode == "restore":
            invalidate_intraday_pnl_snapshot(code, store=store)
    finally:
        _submit_funds_event(ticket)
    _await_funds_event(ticket)
    message = ("已撤销未成交卖出，份额、成本及已收分红已恢复" if payload.mode == "restore"
               else "已移除未成交记录，当前持仓保持不变")
    return {"ok": True, "date": entry[field], "type": "buy" if field == "buy_date" else "sell",
            "mode": payload.mode, "message": message}


def _correct_mutual_order(item, field, entry, payload, today):
    """仅更正原单。已扣的份额、分摊成本和实收分红保持不动。"""
    day = payload.date
    original = parse_ymd(entry[field]).isoformat()
    corrected = {**entry, field: day, "last_error": None, "retry_count": 0}
    corrected.pop(mutual_trades.MISSING_NAV_DATE, None)
    corrected.setdefault("mutual_original_date", original)
    sale = field == "sell_date"
    if sale:
        # 扣成本顺序来自原单。不能把已扣的赎回改到当时尚未买入的日期。
        if not cost_order.sequence(entry):
            raise HTTPException(status_code=409, detail="缺少原单成本扣减顺序，先核对持仓")
        for buy in history_rows(item):
            if buy.get("type") != "buy":
                continue
            bought = parse_ymd(buy.get("date"))
            if not bought:
                raise HTTPException(status_code=409, detail="买入日期不完整，先核对持仓")
            if cost_order.sequence(buy) < cost_order.sequence(entry):
                if bought.isoformat() > day:
                    raise HTTPException(status_code=409, detail="更正日早于计入这笔成本的买入，先核对成交日")
            elif bought.isoformat() < day:
                cost_order.note_review(item, "late", [bought.isoformat()])
        corrected.pop("mutual_fee_schedule", None)
        corrected.update(fee_rate=payload.redeem_fee_rate, fee_basis=redeem_fee.BASIS_EXPLICIT)
    elif dca_records.is_dca_pending_row(entry):
        excluded, ok = dca_records.excluded_days(item)
        scheduled = dca_records.scheduled_day(item, entry, "buy_date")
        if not ok or not scheduled or scheduled in excluded or len(dca_records._matches(item, scheduled)) != 1:
            raise HTTPException(status_code=409, detail="原定扣款日已有重复或撤销记录，先核对扣款")
        # 旧排期仍占位，防止定投任务重启补记。更正本身重新确认本次扣款。
        corrected[dca_records.CHECKED_KEY] = today
    try:
        funds_schema.checked(funds_schema.PendingSell if sale else funds_schema.PendingBuy,
                             corrected, what="更正互认成交日")
    except funds_schema.SchemaWriteError as exc:
        raise HTTPException(status_code=409, detail="原单记录不完整，无法更正成交日") from exc
    return corrected


def correct_mutual_pending_entry(code, payload, store):
    """查验同份额同日官净，在用户锁内重新核对原单，随后只放回一笔在途。"""
    from core.valuation.regions import is_mutual_dealing_day

    code = _normalize_code(code)
    day = parse_ymd(payload.date)
    today = now_bjt().date()
    if not hk_mutual.is_mutual(code) or not day or day > today or is_mutual_dealing_day(day) is not True:
        raise HTTPException(status_code=400, detail="填写已过的内地与香港共同交易日")
    with _funds_lock(store):
        _mutual_order(store, _load(store), code, payload)
    key = _mutual_identity(code)
    exact = FETCHER.get_settle_nav(code, payload.date)
    if not exact or exact[0] != payload.date or stored_decimal(exact[1], "nav")[0] is None:
        raise HTTPException(status_code=409, detail="该份额在更正日的官方净值尚未核实，原单保留待核")
    with _funds_lock(store):
        funds = _load(store)
        item, source, pending, field, entry = _mutual_order(store, funds, code, payload)
        before = _funds_event_before_token(store)
        corrected = _correct_mutual_order(item, field, entry, payload, today.isoformat())
        if entry.get("mutual_hk") != key or not mutual_trades.can_settle(code, corrected):
            raise HTTPException(status_code=409, detail="互认份额或原单依据不符，暂不能恢复结算")
        if source == pending:
            item[source] = [corrected if row is entry else row for row in item[source]]
        else:
            item[source] = [row for row in item[source] if row is not entry]
            item[pending] = [*item.get(pending, []), corrected]
        _save(store, funds)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        invalidate_today_snapshot(scope=_scope(store))
        ticket = _register_funds_event(store, (code,), before)
    _submit_funds_event(ticket)
    _await_funds_event(ticket)
    return {"ok": True, "date": payload.date, "original_date": entry[field],
            "message": "已按回单核对成交日，原单等待同日官方净值结算"}


def get_fund_history_payload(code, store):
    # v1.9.44 第二批:单基金交易历史的投影段(读 funds + pending/failed 队列归并 + 日期字符串化)。
    # 用显式起止而非 with,是为了不给这段既有逻辑做整体缩进改写(与 dashboard_aggregate 同法);
    # 早退的 400/404 不计阶段 —— 那条路径没有投影可言。
    started = time.perf_counter()
    code = _normalize_code(code)
    with _funds_lock(store):
        fund_list = _load(store)
        _, item = get_fund_or_404(fund_list, code)
        retry_ids = _manual_retry_ids(store, item)
        mutual_actions = _mutual_actions(store, item)
    # v1.9.23 codex R5-P1:history 为显式 null / 非 list 时 list() 会抛 → 交易历史抽屉 500
    affected = cost_order.affected_sale_ids(item)
    history = [{**row, "cost_review_pending": True} if id(row) in affected else row
               for row in history_rows(item)]
    # v1.6.63:复用 snapshot_service._iter_pending_sells 的权威迭代口径 —— 含 isinstance(dict)
    #   防御(挡跨版本写入的非 dict / pending_sells 非 list 脏数据导致历史抽屉 500)、legacy
    #   单值 pending_sell、以及 failed_pending(结算重试超限归档、份额已扣但永不进 history 的
    #   卖出)。原实现直接遍历 pending_sells 并 ps.get(),脏数据会 AttributeError 打挂,且漏
    #   展示 legacy / failed_pending 那几笔已扣份额的卖出。failed_pending 这里同样标 pending=True
    #   (前端渲染「⏳ 待结算赎回」)—— 它确实是已扣份额、尚未成功落账的卖出,展示比漏掉好。
    #   failed 来源在下面归为独立 failed 阶段，普通队列则区分等待净值 / 等待重试。
    # ★ v1.9.23 codex R7 自审(扫描器盲区,`item` 来自 get_fund_or_404 的 tuple 解包,
    #   溯源看不见):这两条手写的 `isinstance(..., list)` + `or []` + `isinstance(entry, dict)`
    #   三段守门,语义与 `rows_of` **逐字相同**(容器非 list → 空;只留 dict 条目;
    #   返回的是**原件引用**,所以 id() 比对照常成立)。行为零变化,少一份手抄判据。
    failed_sell_ids = {id(entry) for entry in rows_of(item, "failed_pending")}
    failed_buy_ids = {id(entry) for entry in rows_of(item, "failed_pending_buys")}

    # v1.9.44 第三批:阶段文案与 order_date 推断收口到 `core.pending_projection`
    # (`pending_stage_meta`),阶段口径只有这一份真源。本地这层薄壳只为保留调用点形状,
    # 行为逐字不变。
    today = now_bjt().date()     # v1.14.3:等净值超过 PENDING_OVERDUE_DAYS 天的在途条目提示「等得比平常久」

    def pending_meta(entry, target_date, *, failed=False):
        meta = pending_stage_meta(entry, target_date, failed=failed, today=today)
        if hk_mutual.is_mutual(code):
            if not mutual_trades.valid_terms(entry):
                meta.update(stage_label="旧记录待核", mutual_legacy=True,
                            next_action="保留原记录，缺少份额或费率依据，暂不自动结算")
            elif mutual_trades.needs_debit_check(entry):
                meta.update(stage_label="等待核对扣款", next_action="按渠道回单核对日期、费率与扣款，未扣款可撤销")
            elif failed and mutual_trades.MISSING_NAV_DATE in entry:
                meta.update(stage_label="成交日缺少官方净值", next_action="按渠道回单核对实际成交日，系统不会自动顺延")

            elif not failed and meta.get("stage") == "waiting_nav":
                meta.update(next_action="按指定互认成交日官方净值结算，不借用其他日期")
            meta.update(mutual_actions.get(id(entry), {}))
            if mutual_trades.valid_terms(entry):
                meta["fee_rate"] = entry["fee_rate"]
                original = parse_ymd(entry.get("mutual_original_date"))
                if original:
                    meta["mutual_original_date"] = original.isoformat()
        return meta

    for ps in _iter_pending_sells(item):
        sell_date = ps.get("sell_date", "")
        reference_amount = None
        sell_shares = ps.get("sell_shares")
        old_cost = ps.get("old_cost")
        if sell_shares not in (None, "") and old_cost not in (None, ""):
            try:
                reference_amount = (D(sell_shares) * D(old_cost)).quantize(PLACES_MONEY)
            except (TypeError, ValueError, ArithmeticError):
                pass
        history.append({
            "type": "sell",
            "date": sell_date,
            "shares": ps.get("sell_shares", 0),
            "nav": None,
            "pnl": None,
            "pending": True,
            "reference_amount": reference_amount,
            **({"cost_review_pending": True} if id(ps) in affected else {}),
            **pending_meta(ps, sell_date, failed=id(ps) in failed_sell_ids),
        })
    # v1.8.5:待结算买入(pending_buys + 归档 failed_pending_buys)同样注入交易记录 —— 录入后
    #   到 monitor 结算前,这笔申购在 history 里不可见(buy 入队不动 shares/cost、也没 history 行)。
    #   shares/nav 此刻未知(等官净结算才算出)→ None;amount 透出供前端展示「⏳ 待结算买入 ¥X」。
    for pb in _iter_pending_buys(item):
        buy_date = pb.get("buy_date", "")
        history.append({
            "type": "buy",
            "date": buy_date,
            "shares": None,
            "nav": None,
            "pnl": None,
            "pending": True,
            "amount": pb.get("buy_amount"),
            "origin": buy_origin(pb),
            **({"retry_id": retry_ids[id(pb)]} if id(pb) in retry_ids else {}),
            # v1.15.3:定投预判的在途也可核对 / 撤销
            **({"dca_status": dca_records.dca_status(pb)} if dca_records.dca_status(pb) else {}),
            **pending_meta(pb, buy_date, failed=id(pb) in failed_buy_ids),
        })
    # R19-P1#3 → R20-P1#3:历史抽屉按日历倒序。★ 不能 `key=ymd_sort_key, reverse=True`
    # —— reverse 翻的是整个序列,设计成「沉底」的非法日期会被一起翻到最前。
    # 降序语义编进键本身(合法新→旧,非法仍在最后)。
    history.sort(key=lambda h: ymd_sort_key_desc(h.get("date")))
    # ★ R21-P1#5 → R22-P1#3:前端契约这些字段都是 string/null,fmtDate 的返回值直接
    # 当 React child —— dict/list 原样透出会 "Objects are not valid as a React child"
    # 打挂整个详情抽屉。R21 只转了 date;pending_meta 会把原始 target_date 塞进
    # order_date / expected_trade_date,一并投影。非 str 投影成 repr(用户看得见坏值,
    # 方便订正);写时复制,绝不 mutate 内存视图里的共享行(load_funds 有 2s 缓存)。
    # v1.14.3:已结算行的 `applied_date`(原定成交日)同样是前端当文字渲染的日期字段。它不在磁盘形状定义里、
    # 按未知键原样保留,恢复了含坏值的备份后可能是任意 JSON 值,一并投影(None = 没有顺延,合法)。
    def _strfy_dateish(h):
        fixed = None
        for k in ("date", "order_date", "expected_trade_date", "applied_date"):
            if k not in h:
                continue
            v = h[k]
            if isinstance(v, str) or (v is None and k != "date"):
                continue      # 派生字段 None 合法(前端按缺省渲染);date 保持 "" 语义
            fixed = fixed or dict(h)
            fixed[k] = "" if v is None else repr(v)
        return fixed if fixed is not None else h

    history = [_strfy_dateish(mutual_trades.public_order(h)) for h in history]
    # v1.15.3(11-10 审查 P2):定投自动记下的已结算流水标核对状态(写时复制,不 mutate 共享行)
    history = [({**h, "dca_status": dca_records.dca_status(h)}
                if not h.get("pending") and dca_records.dca_status(h) else h) for h in history]
    # ★ v1.9.23 codex R11-P1#1:缺 name 行已可寻址(R8),这里裸读 item["name"] 就是
    # 「能定位、一读就 500」—— 展示域统一走 display_name_or_code 兜底成 code。
    record_stage("fund_trade_history_build", stage_elapsed_ms(started))
    return {"code": item["code"], "name": display_name_or_code(item), "history": history}


def search_funds_payload(keyword: str, limit: int = 10, offset: int = 0):
    """关键字搜基金。借鉴 x2rr/funds 用法,见 core/data.search_funds 注释。
    长度限制 32(防上游 414 / 接口异常),limit 强制 [1, 20]。"""
    from core.data import FETCHER
    kw = (keyword or "").strip()[:32]
    n = max(1, min(int(limit or 10), 20))
    if not kw:
        return {"keyword": "", "results": []}
    if hk_mutual.catalog_query(kw):
        items, total = hk_mutual.search_page(FETCHER.mutual_session, kw, n, max(0, offset))
        return {"keyword": kw, "results": items, "total": total}
    return {"keyword": kw, "results": FETCHER.search_funds(kw, limit=n)}


def get_fund_holdings_payload(code: str):
    """前十大持仓股票披露。code 必须先过 _normalize_code,挡 SSRF 拼接面。

    v1.8.14:改走 get_fund_holdings_fresh —— 披露仍 24h 缓存,但个股 change_pct/quote_date
    按 15min TTL 重合并;此前抽屉盘中显示的是 24h 缓存里冻结的首见行情(与 codex P2 修
    model_shadow 同根,一并收口)。TTL 未到时纯内存合并,路由延迟无感。"""
    from core.data import FETCHER
    code = _normalize_code(code)
    return {"code": code, **FETCHER.get_fund_holdings_fresh(code)}


# 走势图兼容数值映射自然月/年；0 = 全部历史。挡任意 days 触发超大抓取。
_ALLOWED_NAV_DAYS = {30, 90, 180, 365, 1095, 0}


def get_nav_chart_payload(
    code: str, days: int = 90, official_date: str | None = None,
    official_nav: str | None = None, official_ljjz: str | None = None,
):
    """基金复权收益 + F10 对口中证全收益指数；比较严格使用共同起止日。

    基准身份只接受 anchor_resolve_cache 中 ``anchor_source=f10`` 的跟踪标的；keyword、
    manual 与复合业绩基准主腿均不足以证明“基金实际跟踪该指数”，因此隐藏基准。中证源失败
    同样只保留基金线，不回退到沪深300或价格指数。
    """
    from core.data import FETCHER
    code = _normalize_code(code)
    if days not in _ALLOWED_NAV_DAYS:
        days = 90
    if official_date:
        data = FETCHER.get_nav_chart_data(
            code, days=days, expected_date=official_date,
            expected_nav=official_nav, expected_ljjz=official_ljjz,
        )
    else:
        data = FETCHER.get_nav_chart_data(code, days=days)
    # 互认走势可包含多个独立基数的片段。任何一段的末值都不能代表整个所选区间。
    if data.get("nav_only") or (hk_mutual.is_mutual(code) and not data.get("period_complete")):
        return {"code": code, **data, "summary": None, "benchmark": None}
    nav_list = list(data.get("nav_list") or [])
    benchmark = None

    mutual = hk_mutual.is_mutual(code)
    resolved = None if mutual else peek_resolved_anchor(code)
    price_reference = False
    if len(nav_list) >= 2 and (mutual or (resolved and resolved.get("anchor_source") == "f10")):
        if mutual:
            from core.mutual_history import reference_history
            # 手动登记仅能用于行情参照，绝不把价格指数标成基金的正式全收益基准。
            try:
                registered, index = mutual_benchmark.resolve(code, FETCHER)
            except (ValueError, OSError, RecursionError):
                logger.warning("互认基准记录不可用 %s", code)
                registered, index = True, None
            price_reference = not registered
            if price_reference:
                index = reference_history(FETCHER.mutual_session, code, nav_list[0]["date"], nav_list[-1]["date"])
            elif index and index["effective_from"] > nav_list[0]["date"]:
                index = None
        else:
            index = FETCHER.resolve_csi_total_return_index(resolved.get("anchor"))
        if index is not None:
            start = max(nav_list[0]["date"], index.get("effective_from", ""))
            history = index if price_reference else FETCHER.get_csi_index_history(
                index["code"], start, nav_list[-1]["date"],
            )
            raw_points = history.get("points") or []
            raw_points = sorted(
                (
                    point for point in raw_points
                    if isinstance(point, dict) and isinstance(point.get("date"), str)
                    and start <= point["date"] <= nav_list[-1]["date"]
                ),
                key=lambda point: point["date"],
            )
            fund_dates = {point["date"] for point in nav_list}
            index_dates = {point["date"] for point in raw_points}
            common_dates = sorted(fund_dates & index_dates)
            # 互认的价格参照和正式基准均不可反向裁剪基金历史。端点缺失或日期重复时不比较。
            covers_fund = nav_list[0]["date"] in index_dates and nav_list[-1]["date"] in index_dates
            if len(common_dates) >= 2 and (not mutual or (covers_fund and len(index_dates) == len(raw_points))):
                start_date, end_date = common_dates[0], common_dates[-1]
                common_range_complete = (
                    start_date == nav_list[0]["date"] and end_date == nav_list[-1]["date"]
                )
                candidate_nav = [
                    dict(point) for point in nav_list
                    if start_date <= point["date"] <= end_date
                ]
                aligned_index = [
                    point for point in raw_points if start_date <= point["date"] <= end_date
                ]
                try:
                    fund_start_return = Decimal(str(candidate_nav[0].get("return_pct")))
                    fund_start_factor = Decimal("1") + fund_start_return / Decimal("100")
                    if not fund_start_return.is_finite() or fund_start_factor <= 0:
                        raise ArithmeticError("基金共同起点收益越界")
                    for point in candidate_nav:
                        current = Decimal(str(point.get("return_pct")))
                        current_factor = Decimal("1") + current / Decimal("100")
                        rebased = (
                            current_factor / fund_start_factor - Decimal("1")
                        ) * Decimal("100")
                        rebased_float = safe_finite(rebased)
                        if not current.is_finite() or current_factor <= 0 or rebased_float is None:
                            raise ArithmeticError("基金复权收益越界")
                        point["return_pct"] = round(rebased_float, 6)
                    candidate_nav[0]["daily_return_pct"] = None

                    index_base = Decimal(str(aligned_index[0].get("close")))
                    if not index_base.is_finite() or index_base <= 0:
                        raise ArithmeticError("指数共同起点收盘值越界")
                    bench_points = []
                    for point in aligned_index:
                        close = Decimal(str(point.get("close")))
                        relative = (close / index_base - Decimal("1")) * Decimal("100")
                        relative_float = safe_finite(relative)
                        if not close.is_finite() or close <= 0 or relative_float is None:
                            raise ArithmeticError("指数收益越界")
                        bench_points.append({
                            **point, "return_pct": round(relative_float, 6),
                        })
                    excess = (
                        Decimal(str(candidate_nav[-1]["return_pct"]))
                        - Decimal(str(bench_points[-1]["return_pct"]))
                    )
                    if safe_finite(excess) is None:
                        raise ArithmeticError("超额收益越界")
                except (ArithmeticError, TypeError, ValueError):
                    logger.warning("基金业绩基准数值异常(%s %s~%s),本次隐藏基准", code, start_date, end_date)
                else:
                    nav_list = candidate_nav
                    data["period_complete"] = bool(
                        data.get("period_complete", True) and common_range_complete
                    )
                    official_name = history.get("name")
                    benchmark = {
                        "code": index["code"],
                        "name": official_name if isinstance(official_name, str) and official_name else index["name"],
                        "total_return": not price_reference,
                        **({"kind": "price_reference"} if price_reference else {}),
                        **({"effective_from": index["effective_from"]} if mutual and not price_reference else {}),
                        "points": bench_points,
                    }

    if nav_list:
        start_date, end_date = nav_list[0]["date"], nav_list[-1]["date"]
        data["nav_list"] = nav_list
        data["date_range"] = f"{start_date} ~ {end_date}"
        data["count"] = len(nav_list)
        fund_return = nav_list[-1]["return_pct"]
        benchmark_return = benchmark["points"][-1]["return_pct"] if benchmark else None
        summary = {
            "start_date": start_date,
            "end_date": end_date,
            "fund_return_pct": round(fund_return, 6),
            "benchmark_return_pct": round(benchmark_return, 6) if benchmark_return is not None else None,
            "excess_return_pp": round(fund_return - benchmark_return, 6) if benchmark_return is not None and not price_reference else None,
            **({"reference_difference_pp": round(fund_return - benchmark_return, 6)}
               if price_reference and benchmark_return is not None else {}),
            "total_return": True,
            "period_complete": bool(data.get("period_complete", True)),
        }
    else:
        summary = None
    return {"code": code, **data, "summary": summary, "benchmark": benchmark}


def _mutual_anchor_fields(code, anchor, fx_hedge) -> dict:
    """互认份额登记参照指数时附带的对冲方式。普通基金返回空，境内参照与均值标记两地共同交易日。

    参照指数是外币口径（美股、港股指数）时，对冲份额不叠加汇率、非对冲份额叠加，
    两者每天的估值相差一整段汇率变动。目录名称没有写明、请求里也没说明时拒绝登记，
    不替管理员猜。
    """
    from core.valuation.constants import _ANCHOR_CURRENCY

    if not hk_mutual.is_mutual(code):
        return {}
    from core.config import is_domestic_qt
    from core.valuation.mutual_sessions import JOINT, MEAN

    if is_domestic_qt(anchor) or anchor == MEAN:
        if fx_hedge is not None:
            raise HTTPException(status_code=400, detail="人民币参照和均值不叠加汇率，无需选择对冲方式")
        return {"mutual_alignment": JOINT}
    if anchor not in _ANCHOR_CURRENCY:
        raise HTTPException(status_code=400, detail="香港互认基金参照代码不可用")
    if fx_hedge is not None:
        return {"fx_hedge": fx_hedge}
    if (hk_mutual.local_profile(code) or {}).get("hedge") not in ("hedged", "unhedged"):
        raise HTTPException(
            status_code=400,
            detail="这只份额的名称没有写明是否人民币对冲，请同时说明对冲方式（对冲份额估值不叠加汇率）",
        )
    return {}


def _valid_anchor(anchor):
    """手动锚合法性:A 股 domestic 六位码(sh/sz/bj)或已登记的海外锚(IDX_TO_QT 值)。
    与 monitor._is_valid_anchor 同口径 —— v1.9.25 起两者都调 `config.is_valid_anchor`,
    不再各写一份(此前这里是独立正则 + `match`,`"sh000300\n"` 能从 HTTP 写入口混进
    anchor_overrides.json,再一路流到 strategy;`set()` 版遇不可哈希脏值还会抛)。
    挡用户填错的非法锚(立即 400 而非静默保持现状)。"""
    return is_valid_anchor(anchor)


def _soft_write_token(store):
    """自选 / 元信息写入前的首页标记(source token + 盘上金额依据身份)；必须在资金锁内、
    写盘前取(见 page_refresh.soft_write_token)。"""
    from web.services import page_refresh   # 延迟导入：页面刷新模块依赖 monitor 链,避免循环
    return page_refresh.soft_write_token(store)


def _keep_pages_after_soft_write(store, before):
    """不改资金事实的写入：资金锁内、失效之后保留本账户已发布首页，旧金额不清空。"""
    if before is None:
        return
    from web.services import page_refresh
    try:
        page_refresh.keep_published_after_soft_write(store, before)
    except Exception:  # noqa: BLE001 — 只是体验优化，失败即退回原有硬失效(202)
        logger.warning("保留首页旧快照失败,按硬失效处理", exc_info=True)


def _funds_event_before_token(store):
    """v1.13.x 阶段 B:硬资金写入登记首页资金事件用的写前 source token;必须在资金锁内、写盘前取。

    首页状态机未开启 / 未运行时返回 None(不取 token、不登记,写路由逐字走今天的路径);读取异常同样返回 None,
    绝不让资金写入失败。"""
    try:
        from web.services import dashboard_state, page_refresh   # 延迟导入:两者依赖 monitor 链,避免循环
        if not (dashboard_state.enabled() and dashboard_state.MANAGER.is_running()):
            return None
        return page_refresh.source_token(store)
    except Exception:  # noqa: BLE001 — 只是体验优化,失败即退回今天的硬失效(202)
        logger.warning("首页资金事件写前标记失败,按硬失效处理", exc_info=True)
        return None


def _register_funds_event(store, codes, before_token):
    """v1.13.x 阶段 B:资金锁内、`_save` 与两个读缓存失效之后登记首页资金事件(只登记,不计算、不等待)。

    资金行在此**写后从盘上重读**(`load_funds_with_status`,完整周期 `load_funds_table` 用的同一个 loader):派生基底
    与周期拿到同一口径的行(脏金额 / 隔离行分类一致),不用调用方内存里改过的 `fund_list`(其 Decimal 与挂在列表对象上
    的登记表未必与 JSON 往返后的分类一致);重读状态非 ok → 不登记。`codes` = 该写路径随后会清
    `intraday_pnl_snapshot` 的代码(不变量 #11:状态机在派生基底的缓存副本里按它同义清快照)。写后 token / 资金版本
    在此现取。`before_token` 为 None(状态机未开启 / 写前标记失败)或登记失败 → 返回 None,写路由走今天的路径;
    锁序:资金锁 → 账户发布锁(与软写入保留同序)。"""
    if before_token is None:
        return None
    try:
        from web.services import dashboard_state, page_refresh
        from web.services.api_service import funds_revision_of   # 延迟导入:api_service 依赖 monitor 链
        rows, status = require_store(store).load_funds_with_status()
        if status != FUNDS_STATUS_OK:
            logger.warning("首页资金事件登记跳过:写后资金表状态 %s,按硬失效处理", status)
            return None
        after_token = page_refresh.source_token(store)
        after_revision = funds_revision_of(store)
        return dashboard_state.MANAGER.register_funds_write(
            store, rows, codes, after_token, after_revision, before_token=before_token,
        )
    except Exception:  # noqa: BLE001 — 只是体验优化,失败即退回今天的硬失效(202),绝不让资金写入失败
        logger.warning("首页资金事件登记失败,按硬失效处理", exc_info=True)
        return None


def _submit_funds_event(ticket):
    """v1.13.x 阶段 B:释放资金锁之后唤醒状态机处理已登记的资金事件。写路由放在 `finally` 里调:写入已落盘,
    之后 `normalize_fund` / `invalidate_intraday_pnl_snapshot` 抛异常也照常提交(不让事件滞留到下一次唤醒)。
    `ticket` 为 None(未登记)时什么都不做。"""
    if ticket is None:
        return
    try:
        ticket.submit()
    except Exception:  # noqa: BLE001 — 只是唤醒标记,异常不影响已成功的写入
        logger.warning("首页资金事件提交异常,按硬失效处理", exc_info=True)


def _await_funds_event(ticket):
    """v1.13.x 阶段 B:`_submit_funds_event` 之后(正常路径)等发布回执。

    最多等 `FUNDS_EVENT_RECEIPT_SECONDS`;结果只进请求阶段 `funds_event_wait` 与一行日志(不记账户 / 代码 / 金额),
    不改变响应体与状态码。`ticket` 为 None(未登记)时什么都不做。"""
    if ticket is None:
        return
    started = time.perf_counter()
    try:
        outcome = ticket.wait(FUNDS_EVENT_RECEIPT_SECONDS)
    except Exception:  # noqa: BLE001 — 回执只是体验优化,异常不影响已成功的写入
        logger.warning("首页资金事件回执异常,按硬失效处理", exc_info=True)
        outcome = "error"
    elapsed = stage_elapsed_ms(started)
    record_stage("funds_event_wait", elapsed)
    logger.info("funds_event receipt outcome=%s ms=%.1f", outcome, elapsed)


def _resolve_anchor_async(code, name, store=None):
    'v1.7.3:加基金后台单只解析对口 anchor(带外触网 + 落盘 anchor_resolve_cache)。'
    try:
        get_resolved_anchor(code, name)
    except Exception:
        logger.warning("加基金 %s 后台 anchor 解析失败(回落关键字,不影响添加)", code, exc_info=True)
        return
    if store is None:
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS)
        invalidate_today_snapshot()
        return
    with _funds_lock(store):
        before = _soft_write_token(store)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS)
        invalidate_today_snapshot()
        _keep_pages_after_soft_write(store, before)


def _adapt_disclosure_async(code, name):
    """v1.16.0:加基金后台拉一次官方最新净值和正式基金类型,当场定更新档位(当天 / T+1 / T+2,
    见 core/disclosure_timing.py)。只写 data/disclosure_lag.json,不改资金事实;失败只记日志,不影响添加。"""
    try:
        disclosure_timing.adapt_new_fund(code, name, FETCHER)
    except Exception:  # noqa: BLE001 — 旁路失败不影响加基金
        logger.warning("加基金 %s 后台定更新档位失败(稍后由定时刷新补定,不影响添加)", code, exc_info=True)


def _mutual_name(code):
    """手填名称也须核对币种，防止外币单价以人民币入账。仅在资金锁外使用。"""
    rows = hk_mutual.catalog(FETCHER.mutual_session)
    if not rows:
        raise HTTPException(status_code=503, detail="香港互认基金目录暂不可用，稍后重试")
    match = hk_mutual.search_item(rows.get(code))
    if not match:
        raise HTTPException(status_code=400, detail="当前仅支持已核实的香港互认基金人民币份额")
    return match["name"]


def _mutual_identity(code):
    """锁外核实当前代码对应的香港人民币份额；持仓、在途、定投只保存核验过的编号。"""
    row = hk_mutual.catalog(FETCHER.mutual_session).get(code)
    if not hk_mutual.search_item(row):
        raise HTTPException(status_code=400, detail="当前无法核实这只互认基金的人民币份额")
    return row["HKFCODE"]


def _mutual_trade(code, payload, fee_rate, submitted, store):
    """成交日、费率按渠道回单明确填写。即时买卖另对照同日官方单价。"""
    if not hk_mutual.is_mutual(code):
        return None
    from core.valuation.regions import is_mutual_dealing_day
    from web.services.calendar_service import find_workday_payload

    day = parse_ymd(payload.date)
    if not day or (fee_rate is None and getattr(payload, "mutual_fee_schedule", None) is None):
        raise HTTPException(status_code=400, detail="互认基金按渠道回单填写成交日期及费率，免手续费填 0")
    calendar = is_mutual_dealing_day(day)
    # 历史回填时日历可能没覆盖，只有即时填写且能核对到同日官方净值时才接受。
    if calendar is False or (calendar is None and payload.nav is None):
        raise HTTPException(status_code=400, detail="当天不是已核实的内地与香港共同交易日")
    if day > submitted.date():
        mode = payload.cutoff_mode
        deltas = (0, 1) if not mode else ((0,) if mode == "before15" else (1,))
        if payload.nav is not None or not any(
            find_workday_payload(str(submitted.date()), d, mutual=True)["date"] == payload.date for d in deltas
        ):
            raise HTTPException(status_code=400, detail="未来成交日只可填本次渠道时段对应的互认交易日")
    get_fund_or_404(_load(store), code)  # 无此基金时不发起目录或历史请求
    key = _mutual_identity(code)
    if payload.nav is not None:
        exact = FETCHER.get_settle_nav(code, payload.date)
        if not exact or exact[0] != payload.date:
            raise HTTPException(status_code=409, detail="成交日官方净值尚未核实，可先记在途")
        if exact[1] != payload.nav:
            raise HTTPException(status_code=409, detail="成交净值与该份额当日官方净值不符")
        if (hk_mutual.local_profile(code) or {}).get("hk_code") != key:
            raise HTTPException(status_code=409, detail="互认份额身份已变化，重新核对后再记录")
    return key


def create_fund_entry(payload, store):
    from core.timeutil import today_bjt
    # v1.12.26(Review R1 P2 同类):缺省建仓日按请求进入时的日期，不受下面查基金名等出网耗时跨零点影响
    today = str(today_bjt())
    code = (payload.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="基金代码不能为空")
    validate_fund_code(code)
    require_non_negative(payload.shares, "持有份额")
    require_non_negative(payload.cost, "持仓成本价")
    payload_total_cost = getattr(payload, "total_cost", None)
    if payload_total_cost is not None:
        require_non_negative(payload_total_cost, "持仓总成本")
    # v1.6.16(deep-audit):锁外预检已存在 → 提前拒,省掉对重复基金做无谓的 name 网络查询。
    if get_fund_index(_load(store), code) is not None:
        raise HTTPException(status_code=400, detail=f"基金 {code} 已存在")
    # lookup_fund_name 是出站 HTTP(fundsuggest timeout=5 + 共享 SESSION 的 Retry,最坏更久),必须在
    # FUNDS_LOCK **之前**完成:旧实现把它放进跨进程写锁内,上游慢时会堵住 cron 定投对账、
    # monitor 结算、其他用户的买卖/改名等所有 funds.json 写操作(deep-audit race)。
    name = (_mutual_name(code) if hk_mutual.is_mutual(code)
            else (payload.name or "").strip() or lookup_fund_name(code))
    if not name:
        raise HTTPException(status_code=400, detail="无法自动获取基金名称，请手动填写")
    # 统一走 quantize，与 fund_ops 里买卖逻辑的精度常量保持一致
    shares = D(payload.shares, PLACES_SHARES)
    total_cost = (D(payload_total_cost) if payload_total_cost is not None
                  else shares * D(payload.cost, PLACES_COST))
    if shares == 0 and total_cost != 0:
        raise HTTPException(status_code=400, detail="零份额的持仓总成本必须为 0")
    if shares > 0 and total_cost <= 0:
        raise HTTPException(status_code=400, detail="非零份额的持仓总成本必须大于 0")
    item = {"code": code, "name": name, "shares": shares,
            "created": payload.created or today}
    _set_total_cost(item, shares, total_cost)
    funds_schema.checked(funds_schema.FundRow, item, what="新持仓行")   # T11 §3.4 c:磁盘形状只有一份定义
    with _funds_lock(store):
        fund_list = _load(store)
        # 权威检查:防止锁外预检与入锁之间另一写者刚加了同 code(TOCTOU)
        if get_fund_index(fund_list, code) is not None:
            raise HTTPException(status_code=400, detail=f"基金 {code} 已存在")
        # 零份额 = 加自选，不改资金事实：已发布首页保留旧金额并标后台更新(加持仓照旧硬失效)。
        watch_only = is_pure_watch_row(item)
        soft_before = _soft_write_token(store) if watch_only else None
        # v1.12.16 D01:新基金插到最前，默认排序下(列表顺序即 funds.json 顺序)重新登录 / 换设备
        # 后仍排第一，与前端本会话「新加入置顶」一致；其余行(含隔离行)相对顺序不变。隔离行与
        # 脏金额槽位都按对象身份登记，不依赖下标，插入不影响落盘保真。
        fund_list.insert(0, item)
        _save(store, fund_list)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        invalidate_today_snapshot(scope=_scope(store))
        if watch_only:
            _keep_pages_after_soft_write(store, soft_before)
        else:
            from web.services.page_refresh import retire_after_hard_write
            retire_after_hard_write(store)
    # v1.7.3:加基金后台单只解析对口 anchor(锁外 fire-and-forget,不阻塞响应);解析落盘后
    # 二次失效缓存让新 anchor 立即生效(否则要等 monitor 按 code 入队刷新)。单只不碰限流铁律。
    if not hk_mutual.is_mutual(code):
        GLOBAL_FETCH_POOL.submit(_resolve_anchor_async, code, name, store)
        GLOBAL_FETCH_POOL.submit(_adapt_disclosure_async, code, name)
    return {"ok": True, "fund": normalize_fund(item, store=store), "message": f"已添加 {name}"}


def _earliest_buy_date_or_409(item):
    """改建仓日期的业务约束基准:history 里最早一笔 buy 的日期(规范化成 YYYY-MM-DD)。
    没有买入流水 → None(约束不适用)。**任何一条 buy 的日期读不出来 → 409**。

    ★ v1.9.23 codex R8-P1#2:R7 只守住了「history 是不是 list」,没守条目。实测
    `history=[{"type":"buy","date":20260101}]`:

        TypeError: '>' not supported between instances of 'str' and 'int'   → 接口 500

    而且是在 name/shares/cost 三处内存 mutation **之后**抛(同一请求里别处还会读到这个
    半改状态的 item),又是 R5-P1#2 那个非原子写。次一等的坑是格式混用:`"2026-01-06"`
    与 `"20260101"` 直接字符串比是字典序,`'-' < '0'` 让前者判成更早 —— 不抛异常但结论
    是错的,约束形同虚设。所以这里**解析成 date 再比**,解析不出就拒。

    为什么拒而不是跳过这条:约束是「不得晚于最早买入日」,少看一条 buy 就可能放行一个
    本该拒绝的日期 —— 校验链上的 fail-open 等于没校验。

    ★ v1.9.23 codex R9-P1#1:这里**必须**读 `container_entries` 的原始条目,不能走
    `history_rows` —— 后者会**静默过滤掉非 dict 条目**,于是 `history=[7]` 直接变成
    「没有买入流水」→ earliest=None → 约束放行(实测:建仓日被改成任意晚的日期)。
    与 `daily_pnl_service._reverse_inputs_broken` 同一个教训:收口收到了容器外壳,
    条目那一层又漏了一遍。
    """
    entries, ok = container_entries(item, "history")
    if not ok:      # 调用方已用 require_writable_containers 拦过,这里是最后一道
        raise HTTPException(
            status_code=409,
            detail=(f"基金 {canonical_code(item) or '?'} 的 history 字段结构损坏,"
                    f"无法校验「建仓日期不得晚于最早买入日」"),
        )
    earliest = None
    for h in entries:
        if not isinstance(h, dict):
            raise HTTPException(
                status_code=409,
                detail=(f"基金 {canonical_code(item) or '?'} 的交易流水里有一条不是记录"
                        f"({type(h).__name__}),无法确定最早买入日;"
                        f"需在服务器上检查 funds.json 中这只基金的交易流水"),
            )
        if h.get("type") != "buy":
            continue
        raw = h.get("date")
        if raw is None or raw == "":
            # 缺日期的 buy 行同样让「最早买入日」不可知,不能当没看见
            raise HTTPException(
                status_code=409,
                detail=(f"基金 {canonical_code(item) or '?'} 的交易流水里有一笔买入没有日期,"
                        f"无法校验「建仓日期不得晚于最早买入日」;"
                        f"需在服务器上检查 funds.json 中这只基金的交易流水"),
            )
        d = parse_ymd(raw)
        if d is None:
            raise HTTPException(
                status_code=409,
                detail=(f"基金 {canonical_code(item) or '?'} 的交易流水里有一笔买入日期无法解析"
                        f"({type(raw).__name__}),无法校验「建仓日期不得晚于最早买入日」;"
                        f"需在服务器上检查 funds.json 中这只基金的交易流水"),
            )
        if earliest is None or d < earliest:
            earliest = d
    return earliest.isoformat() if earliest is not None else None


_HOLDING_CHANGED_DETAIL = "持仓已在别处变化(买卖、定投落账或另一设备的修改),请关闭后重新打开再调整"


def _same_wire_number(stored, expected) -> bool:
    """盘上的值与请求里的依据是否同一个数。在 float 域比较:持仓行的金额经 JSON 数字下发,客户端拿到的
    是 `float(盘上值)` 的最短写法,原样送回后与 `float(盘上值)` 逐位相等;按 Decimal 精确比会把 8 位小数的
    大额总成本误判成「变了」。"""
    return stored is not None and float(stored) == float(expected)


def _require_expected_holding(item, expected):
    """调整持仓的写入前提(v1.14.2):请求折算所依据的持仓与盘上一致才允许写,否则 409、不做任何修改。

    调整弹窗把「份额 + 成本价」「金额 + 收益」折算成总成本时要用当前的份额、总成本和已收现金分红。依据
    过期(首页重建期间别处的买卖 / 定投落账,或另一设备改过)时,写入会把新持仓盖回按旧依据算出的值、
    漏加已收分红。只比对请求带上的键。"""
    from core.money import holding_total_cost

    if "shares" in expected:
        shares, _why = stored_decimal(item.get("shares"), "holding_shares")
        if expected["shares"] == 0:
            # v1.15.5:「录入持仓」带的依据是「没有持仓」(份额 0)。页面上显示为没有持仓的行,盘上可能是 0 份、没有份额
            # 字段,也可能是读不出的脏值(业务侧按 0 份处理,录入正是它的修复入口)—— 三种都算一致;盘上有可用的
            # 正份额(编辑期间别处建了持仓)才拒绝。
            same = shares is None or shares <= 0
        else:
            same = _same_wire_number(shares, expected["shares"])     # 依据是具体份额:读不出的脏值永远不匹配
        if not same:
            raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)
    if "total_cost" in expected:
        total_cost, _why = holding_total_cost(item)
        if expected["total_cost"] is None:
            # v1.15.5(Review P1):依据里的总成本读不出 —— 有份额、成本缺失或异常,用户正在弹窗里补正。盘上仍然没有可用的
            # 正总成本才算一致;别处已经补上(另一设备刚保存了成本)就拒绝,不拿这里敲的值覆盖它。
            same = total_cost is None or total_cost <= 0
        else:
            same = _same_wire_number(total_cost, expected["total_cost"])
        if not same:
            raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)
    if "cash_dividend" in expected or "cash_dividend_date" in expected:
        # 与持仓行下发的口径一致(`fund_ops._cash_dividend_fields`):合法填写给 (金额, 规范化的截至日),未填写 /
        # 资料异常都是 (None, None)。直接拿盘上原值比,备份恢复进来的 `20261028` 这类写法会每次保存都 409。
        recorded = recorded_cash_dividend(item)
        amount, as_of = ((recorded.amount, recorded.as_of)
                         if isinstance(recorded, RecordedCashDividend) else (None, None))
        if "cash_dividend" in expected:
            want = expected["cash_dividend"]
            same = (want is None) if amount is None else (want is not None and _same_wire_number(amount, want))
            if not same:
                raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)
        if "cash_dividend_date" in expected and expected["cash_dividend_date"] != as_of:
            raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)


def _same_dca_basis(actual, expected):
    """有效计划按记账口径核对。旧异常计划只归一金额的 JSON 表示，不放宽其他差异。"""
    if expected is None:
        return False
    if not expected:
        return actual is None or actual == {}
    if not isinstance(actual, dict):
        return False
    if any(actual.get(k) != expected.get(k) for k in ("fee_rate", "mutual_hk")):
        return False
    key = _dca_plan_key(expected)
    if key is not None:
        return _dca_plan_key(actual) == key
    if _dca_plan_key(actual) is not None:
        return False

    def original(plan):
        amount = strict_decimal(plan.get("amount"))
        return {**plan, "amount": amount} if amount is not None else plan

    return original(actual) == original(expected)


def _write_mutual_benchmark(code, payload, store):
    if not hk_mutual.is_mutual(code) or payload.model_fields_set != {"mutual_benchmark"}:
        raise HTTPException(status_code=400, detail="互认业绩基准只能按份额单独提交")
    change = payload.mutual_benchmark
    get_fund_or_404(_load(store), code)
    hk_code = _mutual_identity(code)
    if change.total_code:
        index = FETCHER.resolve_csi_total_return_index(change.price_anchor)
        if not index or change.total_code != index["code"]:
            raise HTTPException(status_code=400, detail="未核实到这组中证人民币全收益指数对应关系")
    with _funds_lock(store):
        get_fund_or_404(_load(store), code)
        if (hk_mutual.local_profile(code) or {}).get("hk_code") != hk_code:
            raise HTTPException(status_code=409, detail="互认份额已变化，请重新核对")
        try:
            saved = mutual_benchmark.save(
                code, hk_code, price_anchor=change.price_anchor, total_code=change.total_code,
                effective_from=change.effective_from, expected=change.expected,
            )
        except mutual_benchmark.BenchmarkChanged as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (OSError, ValueError, RecursionError) as exc:
            raise HTTPException(status_code=503, detail="互认业绩基准存储异常，请核对原件") from exc
    return {"ok": True, "mutual_benchmark": saved}


def update_fund_entry(code, payload, allow_anchor=False, *, store):
    """allow_anchor:手动锚是系统级设置(全局 anchor_overrides,影响所有用户的估值口径),
    仅 admin 角色可改 —— 路由层按 session 角色算好传入,默认 False 拒绝(漏传 = 安全侧)。"""
    # 权限先于读取或修改持仓；混合请求被拒绝时，普通字段也不能留下半修改。
    if getattr(payload, "mutual_benchmark", None) is not None:
        if not allow_anchor:
            raise HTTPException(status_code=403, detail="互认业绩基准仅管理员可登记")
        return _write_mutual_benchmark(_normalize_code(code), payload, store)
    if (payload.anchor is not None or getattr(payload, "anchor_family", None) is not None) and not allow_anchor:
        raise HTTPException(status_code=403, detail="手动锚为系统级设置,仅 admin 账号可修改")
    code = _normalize_code(code)
    new_dca = payload.dca
    family = getattr(payload, "anchor_family", None)
    if family is not None and (not hk_mutual.is_mutual(code) or not (payload.anchor or "").strip()):
        raise HTTPException(status_code=400, detail="互认模型类别需与该份额参照一起登记")
    if hk_mutual.is_mutual(code):
        if payload.dca:
            if "fee_rate" not in payload.dca:
                raise HTTPException(status_code=400, detail="互认定投需填写渠道申购费率，免手续费填 0")
            new_dca = {**payload.dca, "mutual_hk": _mutual_identity(code)}
        if payload.shares is not None and payload.shares > 0:
            _mutual_name(code)
    with _funds_lock(store):
        fund_list = _load(store)
        _, item = get_fund_or_404(fund_list, code)
        clearing_shares = payload.shares is not None and D(payload.shares, PLACES_SHARES) == 0
        # 损坏的清单无法生成有效版本。先说明原因，避免刷新后仍把它当作并发冲突。
        if clearing_shares and cost_order.review_invalid(item):
            raise HTTPException(status_code=409, detail="成本核对记录异常，持仓未清空。请先修复核对记录。")
        if payload.expected is not None:
            _require_expected_holding(item, payload.expected)   # 任何 mutation 之前
        expected_dca = getattr(payload, "expected_dca", None)
        if payload.dca is not None and not _same_dca_basis(item.get("dca"), expected_dca):
            raise HTTPException(status_code=409, detail="定投计划已变化或缺少原计划，刷新页面后重新核对")
        revision = getattr(payload, "cost_review_revision", None)
        if revision is not None:
            status = cost_order.review_status(item)
            if not status or status["revision"] != revision or "shares" not in (payload.expected or {}):
                raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)
            if payload.expected["shares"] != 0 and "total_cost" not in payload.expected:
                raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)
            if payload.shares is None:
                # 仅核对时不允许把「读不出」当成已确认零持仓。
                actual, _why = stored_decimal(item.get("shares", 0), "holding_shares")
                if actual is None or actual < 0 or (actual > 0 and payload.expected.get("total_cost") is None):
                    raise HTTPException(status_code=409, detail="持仓数据不完整，请先核实并填写份额与成本")
        # ★ v1.9.23 codex R7-P2:改建仓日期是**唯一**要读 history 才能校验的写操作
        # (created ≤ 最早买入日)。R6 把取值换成 `history_rows` 后不再 500,但 history
        # 为显式 null / 非 list 时它返回空列表 → `earliest_buy=None` → 业务约束被当成
        # 「没有买入流水」直接放行,用户可以把建仓日改到任意晚于真实首买的日期,
        # 赎回费兜底定档与期初份额的批次日期从此按更短天数算。**fail-open 比 500 更坏**:
        # 500 会被发现,静默放行不会。改成与其余写路径同一道守门(fail-closed 409)。
        #
        # 位置必须在**第一处 mutation 之前**:下面 name/shares/cost 先改、到 created 才抛,
        # 就是 R5-P1#2 那个「内存 item 半改状态 + 接口 500」的非原子写。
        earliest_buy = None
        if payload.created is not None:
            require_writable_containers(item, "history")
            earliest_buy = _earliest_buy_date_or_409(item)
        # v1.12.59:已收现金分红只挂在有份额的持仓上(按保存后的份额判)。同在 mutation 之前校验。
        if payload.cash_dividend:
            target_shares = (D(payload.shares, PLACES_SHARES) if payload.shares is not None
                             else stored_decimal(item.get("shares"), "holding_shares")[0])
            if target_shares is None or target_shares <= 0:
                raise HTTPException(status_code=400, detail="持仓份额为 0 或不可用,不能填写已收现金分红")
        if clearing_shares:
            required = {"shares", "total_cost", "cash_dividend", "cash_dividend_date"}
            if not required.issubset(payload.expected or {}):
                raise HTTPException(status_code=409, detail="缺少清空前的持仓依据，刷新页面后重新核对")
            if revision is None and "cost_review" in item:
                raise HTTPException(status_code=409, detail=_HOLDING_CHANGED_DETAIL)
        if payload.name is not None:
            # R11-P1#1:空串语义 = 保持不变。旧写法 `strip() or item["name"]` 在缺 name 行上
            # 走到兜底分支就 KeyError(500 且此时尚未保存,但同请求其它字段的修改一并丢失);
            # 改成「非空才赋值」,行为等价且缺 name 行保持缺失、不被悄悄编造。
            stripped_name = payload.name.strip()
            if stripped_name:
                item["name"] = stripped_name
        if payload.shares is not None or payload.cost is not None or payload.total_cost is not None:
            from core.money import holding_total_cost

            if payload.shares is not None:
                new_shares = D(payload.shares, PLACES_SHARES)
                current_shares = None
            else:
                current_shares, shares_why = stored_decimal(
                    item.get("shares"), "holding_shares",
                )
                if current_shares is None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"当前持仓份额{shares_why},已阻止修改成本",
                    )
                new_shares = current_shares
            require_non_negative(new_shares, "持有份额")
            if payload.total_cost is not None:
                require_non_negative(payload.total_cost, "持仓总成本")
                new_total_cost = D(payload.total_cost)
            elif payload.cost is not None:
                require_non_negative(payload.cost, "持仓成本价")
                new_total_cost = new_shares * D(payload.cost, PLACES_COST)
            elif payload.shares is not None and new_shares == 0:
                # 显式清零也是脏 shares 的修复入口；不能要求先从坏旧值派生总成本。
                new_total_cost = Decimal("0")
            else:
                old_total_cost, why = holding_total_cost(item)
                if old_total_cost is None:
                    raise HTTPException(status_code=409, detail=f"当前持仓总成本{why}")
                # 兼容旧客户端只改 shares：沿用原单位成本，避免历史 API 行为突变。
                if current_shares is None:
                    current_shares, shares_why = stored_decimal(
                        item.get("shares"), "holding_shares",
                    )
                    if current_shares is None:
                        raise HTTPException(
                            status_code=409,
                            detail=f"当前持仓份额{shares_why},已阻止修改份额",
                        )
                old_unit = old_total_cost / current_shares if current_shares > 0 else D(item.get("cost"))
                new_total_cost = new_shares * old_unit
            if new_shares == 0 and new_total_cost != 0:
                raise HTTPException(status_code=400, detail="零份额的持仓总成本必须为 0")
            if new_shares > 0 and new_total_cost <= 0:
                raise HTTPException(status_code=400, detail="非零份额的持仓总成本必须大于 0")
            preserved_unit_cost = item.get("cost")
            if payload.shares is not None:
                item["shares"] = new_shares
            _set_total_cost(item, new_shares, new_total_cost)
            if (new_shares == 0 and payload.shares is not None
                    and payload.cost is None and payload.total_cost is None):
                item["cost"] = preserved_unit_cost
        if payload.cash_dividend:
            item[CASH_DIVIDEND_FIELD] = payload.cash_dividend["amount"]
            item[CASH_DIVIDEND_DATE_FIELD] = payload.cash_dividend["date"]
        elif payload.cash_dividend is not None or clearing_shares:
            # {} = 清除；清空持仓(份额归零)时已收分红随原持仓一并清掉，不带进以后重新买入的持仓
            item.pop(CASH_DIVIDEND_FIELD, None)
            item.pop(CASH_DIVIDEND_DATE_FIELD, None)
        if payload.created is not None:
            # created 必须 ≤ 最早 buy 日期。页面展示的持有天数按本轮首次买入算(`_holding_period`)，只有没有买入
            # 流水或份额靠倒推时才用 created。卖出赎回费按先进先出批次计费后,created 只决定「不被买入流水解释的期初份额」那一批的日期
            # (锚点 = min(created, 首笔流水)),以及批次对不上时整笔按首笔买入日兜底的定档。
            # schema 层只校验"非未来 + 非太古",这里补业务一致性。
            # earliest_buy 已在**任何 mutation 之前**算好(见函数开头),坏条目那时就 409 了。
            if earliest_buy and payload.created > earliest_buy:
                raise HTTPException(status_code=400, detail=f"建仓日期不能晚于最早买入记录 {earliest_buy}")
            item["created"] = payload.created
        # 阶段5 元信息:标签 / 分组 / 定投。空值即清除,避免 funds.json 残留死字段。
        if payload.user_tags is not None:
            if payload.user_tags:
                item["user_tags"] = payload.user_tags
            else:
                item.pop("user_tags", None)
        if payload.group is not None:
            if payload.group:
                item["group"] = payload.group
            else:
                item.pop("group", None)
        # v1.8.12 #11:市场归属手动覆盖(schema 已校验 ∈ 三桶);'' = 恢复按名自动派生。
        if payload.market_group is not None:
            if payload.market_group:
                item["market_group"] = payload.market_group
            else:
                item.pop("market_group", None)
        if payload.dca is not None:
            if new_dca and "fee_rate" in new_dca and not hk_mutual.is_mutual(code):
                raise HTTPException(status_code=400, detail="普通定投使用基金申购费率")
            _apply_dca_change(item, new_dca, now_bjt().date().isoformat())
        # v1.7.4:手动锚覆盖(高级纠正入口)。非空=显式覆盖(优先级高于自动,_init_strategies 保证、
        # 永不被自动刷新盖掉);空串=恢复自动适配(清手动锚 + 锁内 fire-and-forget 单只重解析,
        # submit 立即返回不占 FUNDS_LOCK)。
        # v1.9.0:真源从 funds.json item.strategy 挪到全局 anchor_overrides(系统级估值口径,
        # 全体用户共享,防 per-user 异锚互写 cache.strategy 混采误差表),且仅 admin 可改。
        if payload.anchor is not None:
            _a = payload.anchor.strip()
            try:
                if _a:
                    from core.valuation.mutual_sessions import MEAN
                    if not _valid_anchor(_a) and not (hk_mutual.is_mutual(code) and _a == MEAN):
                        raise HTTPException(status_code=400, detail=f"锚 {_a} 非法(需 A股 sh/sz/bj 六位代码 或已登记的海外锚)")
                    if family and (family == "fixed_income") != (_a == MEAN):
                        raise HTTPException(status_code=400, detail="固收候选配合均值使用，指数参照可选跟踪或组合")
                    options = _mutual_anchor_fields(code, _a, payload.anchor_fx_hedge)
                    if family:
                        options["family"] = family
                    registration = {"anchor": _a, **options}
                    if hk_mutual.is_mutual(code) and "anchor_family" not in payload.model_fields_set:
                        compatible = ("fixed_income",) if _a == MEAN else ("tracking", "combination")
                        anchor_overrides.set_override(code, registration, preserve_families=compatible)
                    else:
                        anchor_overrides.set_override(code, registration)
                elif hk_mutual.is_mutual(code):
                    # 互认份额没有自动来源可恢复：撤销登记后只显示官方净值，不触发名称或 F10 解析。
                    anchor_overrides.set_override(code, {
                        "anchor": "__restore_auto__", "restore_auto": True,
                        "request_token": uuid.uuid4().hex,
                    })
                else:
                    # 持久化自动模式，避免仅凭“没有 override + cache 来源 manual”猜测用户意图，
                    # 也避免 monitor 的 cache CAS 提交失败时丢失恢复请求。后续解析可持续升级。
                    anchor_overrides.set_override(code, {
                        "anchor": "__restore_auto__", "restore_auto": True,
                        "request_token": uuid.uuid4().hex,
                    })
                    # R11-P1#1:裸读 name 在缺 name 行上 KeyError —— 且发生在 clear_override
                    # **已落盘之后、_save 之前**,是非原子半改状态。缺名传空串:resolver 签名
                    # 默认 name=""(F10 按 code 查不受影响),绝不能拿 code 冒充名字去推锚
                    # (core/fund_sanitizer.NAME_REPAIRED_FLAG 同一条设计约束)。
                    GLOBAL_FETCH_POOL.submit(_resolve_anchor_async, code, item.get("name", ""))
            except anchor_overrides.AnchorOverridesStorageError as exc:
                # 绝对路径只进服务端日志；API/audit 返回可操作但不泄露实例路径的文案。
                logger.error("手动锚存储不可用，已拒绝本次更新", exc_info=True)
                raise HTTPException(
                    status_code=503,
                    detail="手动锚存储暂不可用，请先检查并恢复备份后重试",
                ) from exc
            # 存量残留:单用户时代 strategy 写在 funds item 上,顺手清掉(迁移脚本已批量剥,
            # 这里兜漏网);monitor 已不读该字段。
            item.pop("strategy", None)
        if revision is not None:
            cost_order.confirm_review(item)
        # 只改名称 / 标签 / 分组 / 市场归属 / 定投计划不动资金事实：保留已发布首页。
        # 份额、成本、建仓日、手动锚任一出现都照旧硬失效。
        metadata_only = all(value is None for value in (
            payload.shares, payload.cost, payload.total_cost, payload.created, payload.anchor,
            payload.cash_dividend, revision,
        ))
        if hk_mutual.is_mutual(code) and any(v is not None for v in (
                payload.shares, payload.cost, payload.total_cost, payload.created, payload.cash_dividend, revision)):
            mutual_trades.holdings_reviewed(item)
        soft_before = _soft_write_token(store) if metadata_only else None
        # v1.13.x 阶段 B:份额 / 成本 / 建仓日 / 已收分红是硬资金写入,登记首页资金事件;手动锚(全用户失效)不登记。
        funds_before = (_funds_event_before_token(store)
                        if not metadata_only and payload.anchor is None else None)
        _save(store, fund_list)
        if payload.anchor is not None:
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS)
            invalidate_today_snapshot()
        else:
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
            invalidate_today_snapshot(scope=_scope(store))
            _keep_pages_after_soft_write(store, soft_before)
        # v1.6.17:仅当份额/成本变动(设持仓)才需清盘中预估收益快照;改组/标签/定投不影响今日收益。
        position_changed = any(v is not None for v in (
            payload.shares, payload.cost, payload.total_cost, payload.cash_dividend,
        ))
        # 受影响代码与下面锁外 invalidate_intraday_pnl_snapshot 同义:只改建仓日时为空
        funds_ticket = _register_funds_event(store, (code,) if position_changed else (), funds_before)
    # 锁序铁律:run_monitor 固定 CACHE_LOCK → funds/user 锁。normalize_fund 未传 cache
    # 时会 load_cache(),故必须在 funds/user 锁外执行,避免并发刷新形成 AB-BA 死锁。
    # item 来自本次 _load 的独立内存快照,出锁后不会被其他请求原地修改。
    try:
        resp = {"ok": True, "fund": normalize_fund(item, store=store), "message": "已更新基金信息"}
        if position_changed:
            invalidate_intraday_pnl_snapshot(code, store=store)
    finally:
        _submit_funds_event(funds_ticket)     # 写入已落盘:之后抛异常也照常提交资金事件
    _await_funds_event(funds_ticket)
    return resp


_DCA_PLAN_KEYS = ("amount", "freq", "day", "fee_rate", "mutual_hk")


def _dca_plan_key(plan):
    """定投计划的可比形态 (金额, 频率, 执行日);不合法返回 None。判据与对账脚本同一份(core.dca_plan.validate):
    这里放行、那边判非法的旧计划(如 weekly 的 day=8)一旦记进 dca_prev,那一行的定投就此停摆。"""
    key, _why = dca_plan.validate(plan)
    return key


def _apply_dca_change(item, new_plan, today):
    """保存 / 清除定投计划。`new_plan` 为已校验的计划,空 dict = 清除;`today` 为请求当天(北京时间)。

    v1.14.3:**改动当天及之前的扣款仍按改动前的计划记,新计划从次日起生效。** 对账脚本(scripts/dca_reconcile.py)
    每天凌晨才把前一天的扣款补记进来;此前改金额 / 频率后,还没补记的旧日期会按新计划算,清除计划则连游标一起删、
    那几笔再也不会生成。现在游标之后到今天这段还没对账时,把改动前的状态记进 `dca_prev`:
        {"amount", "freq"[, "day"], "until": 今天}   旧计划记到今天为止
        {"until": 今天}                               这段时间没有计划(清除之后又重新启用)
    游标保留,对账脚本按日期所属的那一段取计划,补完一段删一段;都补完且没有现行计划时再删游标。同一天改多次只记
    第一次(当天开始时生效的那份)。内容没变的保存什么都不动。
    游标不存在 / 读不出 / 已经到今天 = 没有待补的部分,按原行为处理:新启用或清除时删游标(重新启用走首跑锚定、
    不回填),改已有计划保留游标。`dca_last` / `dca_prev` 的生命周期都绑在这里和对账脚本上。"""
    had_plan = bool(item.get("dca"))
    old_plan = item.get("dca") if isinstance(item.get("dca"), dict) else None
    old_key = _dca_plan_key(old_plan) if old_plan else None
    if old_key is not None and new_plan and _same_dca_basis(old_plan, new_plan):
        return
    mutual = hk_mutual.is_mutual(item.get("code"))
    if mutual and had_plan and not mutual_trades.valid_terms(old_plan):
        # 老计划没有记账依据，关闭或重新启用都不可追补其历史扣款。
        old_key = None
        if not new_plan:
            item.pop("dca", None)
            return
    cursor = parse_ymd(item.get("dca_last"))
    raw_prev = item.get("dca_prev")
    prev = [seg for seg in raw_prev if isinstance(seg, dict)] if isinstance(raw_prev, list) else []
    if cursor is not None and cursor.isoformat() < today and (old_key is not None or prev):
        if not prev or prev[-1].get("until") != today:
            segment = {key: old_plan[key] for key in _DCA_PLAN_KEYS if key in old_plan} if old_key is not None else {}
            segment["until"] = today
            prev.append(segment)
        item["dca_prev"] = prev
    else:
        item.pop("dca_prev", None)
        if not had_plan or not new_plan:
            item.pop("dca_last", None)
    if new_plan:
        if mutual and old_key is None and not item.get("dca_prev"):
            item["dca_last"] = today
        item["dca"] = new_plan
    else:
        item.pop("dca", None)


def _purge_user_cache(store, codes):
    """删完基金后清该用户 user_cache 里对应的私有字段(buy_ljjz_map / buy_ljjz_info / div_events /
    intraday_pnl_snapshot)。**调用方须已持有该用户锁,且已先落盘权威 funds.json**。

    顺序不可反(funds 先、user_cache 后):funds.json 是权威,这个顺序下失败的残留只是无害
    孤儿 entry;反过来先清 user_cache 再删 funds 失败,用户仍持有该基金却被抹掉盘中预估
    快照,是用户可感知的功能退化。

    两文件无法跨文件原子提交,故 user_cache 清理失败**不**回滚、也**不**向上报「删除失败」——
    funds 已删,让用户重试只会拿到 404。失败时由 core.user_cache_guard 记限频 warning
    (不含原始用户数据)+ 计数,孤儿 entry 由下次守门写入时剪掉。
    (不可类比 monitor._try_settle_pending 的「撤销内存合并」:那个先例只持久化一个文件。)
    """
    if not codes:
        return
    user_cache_guard.purge_user_cache_entries(require_store(store), codes)


def delete_fund_entry(code, store):
    code = _normalize_code(code)
    with _funds_lock(store):
        fund_list = _load(store)
        idx, item = get_fund_or_404(fund_list, code)
        # 删纯自选行不动资金事实：保留已发布首页(删持仓 / 有流水的行照旧硬失效)。
        pure_watch = is_pure_watch_row(item)
        soft_before = _soft_write_token(store) if pure_watch else None
        # v1.13.x 阶段 B:删持仓 / 有流水的行是硬资金写入,登记首页资金事件
        funds_before = None if pure_watch else _funds_event_before_token(store)
        fund_list.pop(idx)
        _save(store, fund_list)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        invalidate_today_snapshot(scope=_scope(store))
        # 权威 funds 已落盘,再清 user_cache(同一把用户锁内,顺序见 _purge_user_cache)
        _purge_user_cache(store, [code])
        _keep_pages_after_soft_write(store, soft_before)
        funds_ticket = _register_funds_event(store, (code,), funds_before)
    _submit_funds_event(funds_ticket)
    _await_funds_event(funds_ticket)
    # R11-P1#1:这里曾裸读 item['name'] —— pop→save→清 cache 都已完成才 KeyError,
    # 磁盘上基金已删、用户却收到 500,重试只会 404(最坏形态:成功被报成失败)。
    return {"ok": True, "message": f"已删除 {display_name_or_code(item)}"}


def _dca_record_write(code, day, store, action, *, purge_user_cache=False):
    """定投记录核对 / 撤销的共用写路径(持用户锁读改写,硬资金写入登记首页资金事件)。"""
    code = _normalize_code(code)
    with _funds_lock(store):
        fund_list = _load(store)
        _idx, item = get_fund_or_404(fund_list, code)
        if hk_mutual.is_mutual(code):
            matches = dca_records._matches(item, day)
            if len(matches) != 1 or not mutual_trades.valid_terms(matches[0][1]):
                raise HTTPException(status_code=409, detail="未找到唯一且有互认份额依据的定投记录")
            if not purge_user_cache and day > now_bjt().date().isoformat():
                raise HTTPException(status_code=409, detail="未来定投无法标记为已扣款")
        funds_before = _funds_event_before_token(store)
        try:
            result = action(item, day)
        except dca_records.DcaRecordError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        _save(store, fund_list)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        invalidate_today_snapshot(scope=_scope(store))
        if purge_user_cache:
            # 份额 / 流水变了:买入批次派生的私有缓存一并作废(同删除基金,权威 funds 已落盘)
            _purge_user_cache(store, [code])
        funds_ticket = _register_funds_event(store, (code,), funds_before)
    _submit_funds_event(funds_ticket)
    _await_funds_event(funds_ticket)
    return item, result


def check_dca_record_entry(code, payload, store):
    """v1.15.3(11-10 审查 P2):把某天定投自动记下的记录标为「已与券商核对」。"""
    today = now_bjt().date().isoformat()
    item, count = _dca_record_write(code, payload.date, store,
                                    lambda it, day: dca_records.mark_checked(it, day, today))
    return {"ok": True, "checked": count, "message": f"已标记 {display_name_or_code(item)} {payload.date} 的定投记录为已核对"}


def void_dca_record_entry(code, payload, store):
    """v1.15.3(11-10 审查 P2):那天实际没扣款时撤销定投自动记下的记录(规则见 core/dca_records.py)。"""
    today = now_bjt().date().isoformat()
    item, result = _dca_record_write(code, payload.date, store,
                                     lambda it, day: dca_records.void(it, day, today), purge_user_cache=True)
    if result["kind"] == "pending":
        message = f"已撤销 {display_name_or_code(item)} {payload.date} 的定投预判在途,这笔不会再结算"
    else:
        message = (f"已撤销 {display_name_or_code(item)} {payload.date} 的定投买入:份额减回 {result['shares']} 份、"
                   f"成本减回约 {result['cost'].quantize(Decimal('0.01'))} 元")
    return {"ok": True, "kind": result["kind"], "removed": result["removed"],
            "shares": result["shares"], "cost": result["cost"], "message": message}


# v1.6.8 P1-5:批量删除/批量更新元信息(partial 报告 + 失败不影响其它条)。
# v1.6.9 P0-2:从"逐条调单基金 entry"重构为"单次 load/save/invalidate"。
#
# 旧版本(v1.6.8)循环调 delete_fund_entry / update_fund_entry,每条独立 lock +
# save_funds + invalidate_read_cache,40+ 持仓时 N 次 IO + N 次缓存失效,半途
# 失败状态复杂(已成功的写入若被外部 reader 抢读会看到不一致中间态)。
#
# 新版本在一次 FUNDS_LOCK 内 load_funds() 一次,内存批量 mutate,最后 save_funds()
# + invalidate_read_cache() + invalidate_today_snapshot() 各一次。per-code 失败仍
# 隔离不破整批:校验失败 / code 不存在 → 标记 failed,其余成功条照常落盘。
#
# 不做"原子全量回滚":用户语义是"挨个删/改",失败的能保留已成功部分,前端
# toast「成功 N,失败 M」+ 保留失败 code 选中即可。
def _require_batch_revision(store, expected_revision):
    """持有账户写锁时核对整批依据，避免确认后其他窗口已把基金移出当前分组。"""
    from web.services.api_service import funds_revision_of

    if not expected_revision or funds_revision_of(store) != expected_revision:
        raise HTTPException(status_code=409, detail="基金记录已变化或缺少版本，刷新页面后重新选择")


def batch_delete_funds_entry(codes, store, *, expected_revision=None):
    succeeded: list[str] = []
    failed: list[dict] = []
    funds_ticket = None
    with _funds_lock(store):
        _require_batch_revision(store, expected_revision)
        fund_list = _load(store)
        # 收集待删除的 idx,但**不立即 pop**(pop 会让后续 idx 漂移)。
        # 同 code 重复传入第二次会走"未找到"路径(跳过已 mark 的 idx),
        # 与旧版本"第二次调 delete 报 404"语义一致。
        marked_idx: set[int] = set()
        # 归一化后的待删 code(succeeded 存的是用户原样传入值,清 user_cache 必须用归一化 code)
        removed_codes: list[str] = []
        for c in codes:
            try:
                c_norm = _normalize_code(c)
                # v1.9.23:enumerate 保**原下标**(下面靠 marked_idx 定位删除,套
                # addressable_rows 的子列表会下标左移删错行),只在比较前跳过脏行。
                # 原先 f["code"] 硬下标落在 per-code try 内 → 每个 code 都进 except,
                # 批量删除全量 failed、message 误报「全部失败」(不 500,更隐蔽)。
                # ★ v1.9.23 codex R8-P1#4:身份比较走 `canonical_code`,与 `get_fund_index`
                # 同一口径。原来 `f["code"] == c_norm` 里入参侧已被 `_normalize_code` strip、
                # 盘上那侧没 strip → `" 005827 "` 这一行**批量删除也删不掉**(报 404),
                # 与单只删除口径不一致。
                pos = next(
                    (i for i, f in enumerate(fund_list)
                     if i not in marked_idx and canonical_code(f) == c_norm),
                    None,
                )
                if pos is None:
                    raise HTTPException(status_code=404, detail=f"未找到基金 {c_norm}")
                marked_idx.add(pos)
                removed_codes.append(c_norm)
                succeeded.append(c)
            except HTTPException as e:
                failed.append({"code": c, "error": str(e.detail) if e.detail is not None else f"HTTP {e.status_code}"})
            except Exception as e:
                failed.append({"code": c, "error": f"{type(e).__name__}: {e}"})
        if marked_idx:
            # 全是纯自选行才算软写入；夹带任一持仓 / 流水行照旧硬失效。
            soft_before = (_soft_write_token(store)
                           if all(is_pure_watch_row(fund_list[idx]) for idx in marked_idx) else None)
            # v1.13.x 阶段 B:夹带持仓 / 流水行即硬资金写入,登记首页资金事件;受影响代码 = 被删的非纯自选行
            held_codes = tuple(canonical_code(fund_list[idx]) for idx in sorted(marked_idx)
                               if not is_pure_watch_row(fund_list[idx]))
            funds_before = _funds_event_before_token(store) if held_codes else None
            # 按 idx 降序 pop,避免小 idx pop 后大 idx 漂移失效
            for idx in sorted(marked_idx, reverse=True):
                fund_list.pop(idx)
            _save(store, fund_list)
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
            invalidate_today_snapshot(scope=_scope(store))
            # 单删同款:权威 funds 已落盘,再清 user_cache(同锁内,失败只留无害孤儿)
            _purge_user_cache(store, removed_codes)
            _keep_pages_after_soft_write(store, soft_before)
            funds_ticket = _register_funds_event(store, held_codes, funds_before)
    _submit_funds_event(funds_ticket)
    _await_funds_event(funds_ticket)
    total = len(codes)
    sn = len(succeeded)
    fn = len(failed)
    if fn == 0:
        message = f"已删除 {sn} 只基金"
    elif sn == 0:
        message = f"批量删除全部失败({fn} 只)"
    else:
        message = f"已删除 {sn} 只,失败 {fn} 只"
    return {
        "ok": fn == 0,
        "succeeded": succeeded,
        "failed": failed,
        "total": total,
        "succeeded_count": sn,
        "failed_count": fn,
        "message": message,
    }


def batch_update_funds_entry(codes, *, group=None, store, expected_revision=None):
    """目前只支持批量改 group(批量移动分组场景)。group=None 表示不改;
    group='' 表示移出分组(对齐单条 update_fund_entry 行为)。

    v1.6.9 P0-2:单次 load/save/invalidate。group 已在 BatchUpdatePayload 层
    strip + 非法字符校验,这里直接 in-place mutate item['group'],不再走
    FundUpdatePayload 单条循环路径。重复 code 第二次走"重复跳过"路径(error
    入 failed),与 batch_delete 重复 code 处理对齐。"""
    succeeded: list[str] = []
    failed: list[dict] = []
    with _funds_lock(store):
        _require_batch_revision(store, expected_revision)
        fund_list = _load(store)
        seen: set[str] = set()
        mutated = False
        for c in codes:
            try:
                c_norm = _normalize_code(c)
                if c_norm in seen:
                    raise HTTPException(status_code=400, detail=f"重复基金代码 {c_norm}")
                seen.add(c_norm)
                _, item = get_fund_or_404(fund_list, c_norm)
                if group is not None:
                    if group:
                        item["group"] = group
                    else:
                        item.pop("group", None)
                    mutated = True
                succeeded.append(c)
            except HTTPException as e:
                failed.append({"code": c, "error": str(e.detail) if e.detail is not None else f"HTTP {e.status_code}"})
            except Exception as e:
                failed.append({"code": c, "error": f"{type(e).__name__}: {e}"})
        if mutated and succeeded:
            # 批量只改分组，不动资金事实：保留已发布首页。
            soft_before = _soft_write_token(store)
            _save(store, fund_list)
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
            invalidate_today_snapshot(scope=_scope(store))
            _keep_pages_after_soft_write(store, soft_before)
    total = len(codes)
    sn = len(succeeded)
    fn = len(failed)
    if fn == 0:
        message = f"已更新 {sn} 只基金"
    elif sn == 0:
        message = f"批量更新全部失败({fn} 只)"
    else:
        message = f"已更新 {sn} 只,失败 {fn} 只"
    return {
        "ok": fn == 0,
        "succeeded": succeeded,
        "failed": failed,
        "total": total,
        "succeeded_count": sn,
        "failed_count": fn,
        "message": message,
    }


def reorder_funds(codes, store):
    """按给定 code 顺序重排 funds.json;未列出的基金保持原相对序接在末尾(防丢)。

    v1.9.23:原先 {f["code"]: f for f in fund_list} 对脏行会 TypeError(非 dict)/
    KeyError(缺 code)/ unhashable(code 为 list) → 整个重排 500。
    ☠ 但这里是全库**唯一**「整表替换写盘」的路径,只把遍历源换成 addressable_rows
    会让被排除的脏行**从磁盘消失** —— 那是「绝不静默删脏行」红线。所以排序只在
    可寻址行上做,落盘前用 merge_back_dropped 把脏行按原相对位置补回。
    """
    with _funds_lock(store):
        fund_list = _load(store)
        rows = addressable_rows(fund_list)


        seen_codes, dedup = set(), []
        for c in codes or []:
            if c not in seen_codes:
                seen_codes.add(c)
                dedup.append(c)
        rank = {c: i for i, c in enumerate(dedup)}
        tail = len(rank)
        # sorted 是稳定排序:同 rank(含全部未列出的行)保持原相对序
        # ★ R9-P2:rank 的 key 来自 schema 规范化后的 codes(已 strip),这里也必须用
        # 规范身份取 —— 原来 `f["code"]` 拿原样值,盘上 `" 005827 "` 的行永远 rank 不中,
        # 拖拽重排对它无效(与 get_fund_index / 批量删除同一条身份口径)。
        ordered = sorted(rows, key=lambda f: rank.get(canonical_code(f), tail))
        # 脏行不参与排序,但必须原样留在盘上(按原相对位置补回)
        # R14-P1#1:merge_back 产生新 list,把脏金额槽位登记表带过去 —— 否则重排这条
        # 整表写路径退化成洗数落盘(fund_sanitizer 只 import 标准库,登记表由调用方携带)。
        new_list = _core_config.carry_dirty_money_slots(
            fund_list, merge_back_dropped(fund_list, ordered))
        # 只改顺序，不动资金事实：保留已发布首页。
        soft_before = _soft_write_token(store)
        _save(store, new_list)
        invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
        _keep_pages_after_soft_write(store, soft_before)
    return {"ok": True, "count": len(new_list)}


def _fee_rate_text(value) -> str:
    """费率 → 定点字符串(响应与审计用，避免 JSON 浮点)。入参已过写入链校验，这里只统一形态。"""
    return format(Decimal(str(value)), "f")


def get_buy_fee_payload(code, store):
    '买入弹窗的默认申购费率。'
    code = _normalize_code(code)
    _, item = get_fund_or_404(_load(store), code)
    if hk_mutual.is_mutual(code):
        # 仅供用户核对。跨渠道、跨份额不套用境内折扣或历史默认费率。
        key = (hk_mutual.local_profile(code) or {}).get("hk_code")
        previous = next((r["fee_rate"] for r in reversed(history_rows(item))
                         if key and r.get("mutual_hk") == key and r.get("type") == "buy"
                         and mutual_trades.valid_terms(r)), None)
        return {"code": code, "fee_rate": _fee_rate_text(previous) if previous is not None else None,
                "source_rate": None, "discount": None, "basis": "previous_trade" if previous is not None else "channel"}
    info = purchase_fee.default_buy_fee(code)
    return {
        "code": code,
        "fee_rate": _fee_rate_text(info["fee_rate"]),
        "source_rate": _fee_rate_text(info["source_rate"]) if info["source_rate"] is not None else None,
        "discount": _fee_rate_text(info["discount"]),
        "basis": info["basis"],
    }


def _fee_basis_for_explicit(code, fee_rate) -> str:
    '显式费率的来源标注。'
    info = purchase_fee.peek_default_buy_fee(code)
    if info is not None and info["fee_rate"] == Decimal(str(fee_rate)):
        return info["basis"]
    return "explicit"


_TXN_CONTAINERS = ("history", "pending_buys", "pending_sells", "failed_pending", "failed_pending_buys")


def _recorded_count(item) -> int:
    """这只基金已记下的交易笔数:流水 + 在途 + 结算失败归档(含旧版单笔在途卖出 `pending_sell`),在途的定投预判除外。

    旧请求只能用笔数倒退识别部分回滚。互认手工单可撤销，不能用数量证明具体订单仍在。
    在途的定投预判不算:它是系统预判的,扣款日当天没有净值时会被撤掉(monitor._settle_pending_buys),算进来
    这个数就不是只增不减了;它结算进流水时才计入。"""
    total = sum(len(item[name]) for name in _TXN_CONTAINERS if isinstance(item.get(name), list))
    predicted = sum(1 for entry in rows_of(item, "pending_buys") if buy_origin(entry) == BUY_ORIGIN_DCA_PREDICTION)
    return total - predicted + (1 if isinstance(item.get("pending_sell"), dict) else 0)


def _require_still_recorded(item, replay):
    """互认写请求逐笔核对，原单可能已经结算、更正、归档或撤销。"""
    expected = replay.pop("recorded_count", None)
    identity = mutual_trades.order_identity(replay)
    replay.pop(mutual_trades.ORDER_ID, None)
    if identity:
        orders = [*history_rows(item), *(row for *_, row in _mutual_order_rows(item))]
        if sum(row.get(mutual_trades.ORDER_ID) == identity[mutual_trades.ORDER_ID] for row in orders) != 1:
            raise HTTPException(status_code=409, detail=write_requests.DETAIL_UNCERTAIN)
        return
    if hk_mutual.is_mutual(item.get("code")) and replay.get("pending") is True:
        # 升级前的互认在途没有逐笔身份，不能用同一天同金额的新单代为确认。
        raise HTTPException(status_code=409, detail=write_requests.DETAIL_UNCERTAIN)
    if isinstance(expected, int) and not isinstance(expected, bool) and _recorded_count(item) < expected:
        raise HTTPException(status_code=409, detail=write_requests.DETAIL_UNCERTAIN)


def _replay_response(item, replay, store):
    """同一标识的重试:这笔已经记过,不再写入、不登记资金事件;整行按当前持仓重新投影。须在资金锁外调用
    (normalize_fund 会间接获取 CACHE_LOCK)。"""
    return {"ok": True, "fund": normalize_fund(item, store=store), **replay,
            "message": write_requests.MESSAGE_REPLAYED, "replayed": True}


def _early_replay(request, store, code):
    """出网取费率之前先查一次记录(v1.14.3):已记过的直接返回,不白跑网络;记录要求去核对的在这里就 409。
    没带标识不取锁。这只是提前返回,写入前锁内那次查询仍是权威(等锁期间同一标识的另一个请求可能刚写完)。"""
    if request.key is None:
        return None
    with _funds_lock(store):
        replay = request.replayed()
        if replay is None:
            return None
        _, item = get_fund_or_404(_load(store), code)
        _require_still_recorded(item, replay)
    return _replay_response(item, replay, store)


def buy_fund_entry(code, payload, store, request_key=None, request_retry=False):
    """买入。`request_key`(v1.14.3,请求头 `Idempotency-Key`)非空时按标识去重:同一笔重试不再写入,
    返回体带 `replayed: True`(顺序与各状态的处理见 web/services/write_requests.py)。`request_retry`
    (请求头 `Idempotency-Retry: 1`)= 客户端标明这个标识此前已经发过、结果未知。"""
    code = _normalize_code(code)
    if hk_mutual.is_mutual(code):
        payload = payload.for_fund(code)
    request = write_requests.WriteRequest(store, request_key, action="buy", code=code, payload=payload,
                                          retry=request_retry)
    # v1.12.26 Review R1 P2:提交时刻在任何出网之前锁定 —— 待结算的 15:00 截止判定与 submitted_at、即时买入的
    #   缺省日期都按它算，取费率等网络耗时跨过 15:00 / 零点也不改成交日。
    submitted = now_bjt()
    early = _early_replay(request, store, code)
    if early is not None:
        return early


    fee_rate = payload.fee_rate
    mutual_key = _mutual_trade(code, payload, fee_rate, submitted, store)
    if mutual_key:
        fee_basis = "explicit"
    elif fee_rate is None:
        get_fund_or_404(_load(store), code)     # 列表里没有这只就不出网取费率(锁内仍会再核)
        fee_info = purchase_fee.default_buy_fee(code)
        fee_rate, fee_basis = fee_info["fee_rate"], fee_info["basis"]
    else:
        fee_basis = _fee_basis_for_explicit(code, fee_rate)
    with _funds_lock(store):
        replay = request.replayed()
        fund_list = _load(store)
        _, item = get_fund_or_404(fund_list, code)
        if replay is not None:
            _require_still_recorded(item, replay)
        else:
            identity = {mutual_trades.ORDER_ID: uuid.uuid4().hex} if mutual_key and request.key else {}
            # v1.8.5:双模式分流 —— payload.amount 非空走 pending(入队等官净自动结算,不动 shares/cost);
            #   否则即时买入(BuyPayload.check_buy_mode 已保证此时 shares+nav 都齐)。
            if payload.amount is not None:
                if mutual_key:
                    buy_date, cutoff_mode = payload.date, payload.cutoff_mode
                else:
                    buy_date, cutoff_mode = _resolve_pending_buy_date(payload, submitted)
                entry = _enqueue_pending_buy(
                    item, payload.amount, fee_rate, buy_date,
                    cutoff_mode=cutoff_mode, submitted_at=submitted,
                )
                if mutual_key:
                    entry.update(mutual_hk=mutual_key, **identity)
                pending = True
            else:
                buy_fund(item, payload.shares, payload.nav, fee_rate=fee_rate,
                         buy_date=payload.date or submitted.date().isoformat())
                if mutual_key:
                    item["history"][-1].update(mutual_hk=mutual_key, **identity)
                pending = False
            # v1.13.x 阶段 B:买入(金额模式 / 即时)是硬资金写入,登记首页资金事件
            funds_before = _funds_event_before_token(store)
            request.claim()
            _save(store, fund_list)
            request.finish({**identity, "pending": pending, "fee_rate": _fee_rate_text(fee_rate), "fee_basis": fee_basis,
                            "recorded_count": _recorded_count(item)})
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
            invalidate_today_snapshot(scope=_scope(store))
            funds_ticket = _register_funds_event(store, (code,), funds_before)
    if replay is not None:
        return _replay_response(item, replay, store)
    try:
        # normalize_fund 会间接获取 CACHE_LOCK,必须在 funds/user 锁外执行(锁序见 update)。
        resp = {"ok": True, "fund": normalize_fund(item, store=store), "pending": pending,
                "message": "已记录待结算买入" if pending else "加仓成功",
                "fee_rate": _fee_rate_text(fee_rate), "fee_basis": fee_basis}
        # v1.6.17:持仓变动 → 清盘中预估收益冻结快照(锁外调用,避免 FUNDS_LOCK→CACHE_LOCK 嵌套)
        invalidate_intraday_pnl_snapshot(code, store=store)
    finally:
        _submit_funds_event(funds_ticket)     # 写入已落盘:之后抛异常也照常提交资金事件
    _await_funds_event(funds_ticket)
    return resp


def _resolve_pending_buy_date(payload, submitted=None):
    """推导待结算申购适用的官方净值日；显式回填日期保持原样。`submitted` 为调用方在出网前锁定的提交时刻
    (v1.12.26 Review R1 P2),缺省取当前时刻。"""
    submitted = now_bjt() if submitted is None else submitted
    if payload.date:
        _validate_pending_buy_date(payload, submitted)
        return payload.date, payload.cutoff_mode

    from web.services.calendar_service import find_workday_payload

    mode = (
        "before15" if (submitted.hour, submitted.minute, submitted.second) < (15, 0, 0)
        else "after15"
    )
    delta = 0 if mode == "before15" else 1
    target = find_workday_payload(submitted.date().isoformat(), delta)["date"]
    return target, mode


def _validate_pending_buy_date(payload, submitted):
    """复核待结算买入成交日的未来语义(v1.14.2,与卖出 `fund_ops._validate_sell_date` 同口径)。

    今天或过去的日期原样接受(回填)。未来日期只能是服务端交易日历从提交日按 cutoff_mode 算出的目标:
    `before15` 为提交日起首个交易日,`after15` 为下一交易日;未带 cutoff_mode 的客户端两个目标都接受,
    仍不接受任意未来日期。`submitted` 为调用方在出网前锁定的提交时刻。
    """
    buy_date = parse_ymd(payload.date)
    if buy_date is None:
        raise HTTPException(status_code=400, detail="成交日期格式应为 YYYY-MM-DD")
    today = submitted.date()
    if buy_date <= today:
        return

    from web.services.calendar_service import find_workday_payload

    mode = payload.cutoff_mode
    deltas = (0, 1) if mode is None else ((0,) if mode == "before15" else (1,))
    targets = {find_workday_payload(today.isoformat(), delta)["date"] for delta in deltas}
    if buy_date.isoformat() not in targets:
        mode_hint = "当前下单时段" if mode else "今天或下一交易日"
        raise HTTPException(status_code=400, detail=f"待结算成交日须为{mode_hint}按交易日历计算的目标日期")


def _sell_redeem_schedule(code, payload, store):
    """没填赎回费率时取本基金赎回费率表(可能出网，须在资金锁外);显式费率、列表里没有这只(404,不出网)或
    当前无持仓时不取。取不到返回 None(卖出逐批按通用档估算，不因此失败)。"""
    if getattr(payload, "redeem_fee_rate", None) is not None:
        return None
    channel = getattr(payload, "mutual_fee_schedule", None)
    if channel is not None:
        if not hk_mutual.is_mutual(code):
            raise HTTPException(status_code=400, detail="互认费率表只适用于互认基金")
        steps = channel.tiers
        tiers = tuple(redeem_fee.RedeemTier(
            tier.start_days, steps[i+1].start_days if i+1 < len(steps) else None, tier.rate,
        ) for i, tier in enumerate(steps))
        return redeem_fee.RedeemSchedule(tiers, confirm_days=channel.confirm_days)
    _, item = get_fund_or_404(_load(store), code)     # 锁内仍会再核
    if usable_decimal(item.get("shares"), positive=True) is None:
        return None
    return redeem_fee.fetch_schedule(code)


def sell_fund_entry(code, payload, store, request_key=None, request_retry=False):
    """卖出。返回体额外带 `fee_lots`(审计用的先进先出批次明细，路由写审计后从响应里移除，不入 funds.json)。
    `request_key` / `request_retry`(v1.14.3)同买入;重试的返回体带 `replayed: True`、不带 `fee_lots`。"""
    code = _normalize_code(code)
    if hk_mutual.is_mutual(code):
        payload = payload.for_fund(code)
    request = write_requests.WriteRequest(store, request_key, action="sell", code=code, payload=payload,
                                          retry=request_retry)
    # 提交时刻在任何出网之前锁定(同买入 v1.12.26 Review R1 P2):默认成交日、未来日校验的「今天」与 submitted_at
    #   都按它算，取赎回费率表的网络耗时跨过零点也不改成交日。
    submitted = now_bjt()
    early = _early_replay(request, store, code)
    if early is not None:
        return early
    mutual_key = _mutual_trade(code, payload, getattr(payload, "redeem_fee_rate", None), submitted, store)
    schedule = _sell_redeem_schedule(code, payload, store)
    with _funds_lock(store):
        replay = request.replayed()
        fund_list = _load(store)
        _, item = get_fund_or_404(fund_list, code)
        if replay is not None:
            _require_still_recorded(item, replay)
        else:
            identity = {mutual_trades.ORDER_ID: uuid.uuid4().hex} if mutual_key and request.key else {}
            sale_basis = mutual_trades.holding_basis(item) if mutual_key and payload.nav is None else None
            result = sell_fund(item, payload, schedule=schedule, submitted=submitted)
            if mutual_key:
                entry = item["pending_sells" if result["pending"] else "history"][-1]
                entry.update(mutual_hk=mutual_key, **identity)
                if result["pending"]:
                    mutual_trades.remember_sale(item, entry, sale_basis)
                if schedule is not None:
                    entry["mutual_fee_schedule"] = payload.mutual_fee_schedule.model_dump(mode="json")
            fee = result["fee"]
            # v1.13.x 阶段 B:卖出是硬资金写入,登记首页资金事件
            funds_before = _funds_event_before_token(store)
            request.claim()
            _save(store, fund_list)
            request.finish({**identity, "pending": result["pending"], "pnl": result["pnl"],
                            "fee_rate": _fee_rate_text(fee.fee_rate), "fee_basis": fee.basis,
                            "fee_note": redeem_fee.fee_note(fee), "recorded_count": _recorded_count(item)})
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=_scope(store))
            invalidate_today_snapshot(scope=_scope(store))
            funds_ticket = _register_funds_event(store, (code,), funds_before)
    if replay is not None:
        return _replay_response(item, replay, store)
    try:
        fee = result["fee"]
        # normalize_fund 会间接获取 CACHE_LOCK,必须在 funds/user 锁外执行(锁序见 update)。
        resp = {"ok": True, "fund": normalize_fund(item, store=store), "pending": result["pending"],
                "pnl": result["pnl"], "message": "已记录待结算卖出" if result["pending"] else "减仓成功",
                "fee_rate": _fee_rate_text(fee.fee_rate), "fee_basis": fee.basis,
                "fee_note": redeem_fee.fee_note(fee), "fee_lots": redeem_fee.audit_parts(fee)}
        # v1.6.17:持仓变动 → 清盘中预估收益冻结快照(锁外调用,避免 FUNDS_LOCK→CACHE_LOCK 嵌套)
        invalidate_intraday_pnl_snapshot(code, store=store)
    finally:
        _submit_funds_event(funds_ticket)     # 写入已落盘:之后抛异常也照常提交资金事件
    _await_funds_event(funds_ticket)
    return resp
