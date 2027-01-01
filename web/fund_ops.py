import copy
import logging
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from functools import cached_property
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from core import cache_schema, config, dividend_events, hk_mutual, mutual_identity, redeem_fee
from core import mutual_trades, user_cache_guard
from core.config import CACHE_LOCK, load_cache, save_cache
from core.user_store import extract_user_fields, overlay_user_cache, require_store
from core.data import FETCHER, GLOBAL_FETCH_POOL, NavHistoryPolicy
from core import cost_order, funds_schema
from core.funds_schema import FundViews
from core.fund_sanitizer import (
    container_entries,
    NAME_REPAIRED_FLAG,
    canonical_code,
    display_name_or_code,
    history_rows,
    legacy_pending_sell_row,
    matching_cache_keys,
    pending_sell_rows,
)
from core.money import (
    PLACES_COST, SHARES_REL_EPSILON, contract_decimal, default_redeem_fee_rate,
    holding_total_cost, is_dirty_zero, optional_finite_float, stored_decimal, strict_decimal,
)
from core.safe_num import safe_finite
from core.portfolio_returns import (
    PRECISION_UNAVAILABLE,
    REASON_OPENING_SHARES_INFERRED,
    REASON_TRANSACTIONS_UNRECONCILED,
    SHARES_DUST,
    SHARES_RECONCILE_TOLERANCE,
    build_share_timeline,
)
from core.pending_projection import (
    BUY_ORIGIN_DCA_PREDICTION,
    active_buy_entries,
    active_sell_entries,
    failed_buy_entries,
    failed_sell_entries,
    official_nav_of,
    project_buy_amount,
    project_sell_amount,
)
from core.tags import merged_tags
from core.timeutil import now_bjt, parse_ymd, today_bjt, ymd_dash, ymd_sort_key
from core.valuation import official_sanity
from core.valuation import evidence_ledger, market_facts
from core.valuation.regions import MARKET_GROUPS, classify_market_group
from web import dashboard_identity
from web.projection_facts import record_projection_read, reject_projection_proof
from web.decimal_utils import D, PLACES_MONEY, PLACES_PNL, PLACES_SHARES
# 共用 schemas 里的非法字符正则:外部 API 返回的名字也走一遍,防止控制字符/HTML 污染 funds.json 与审计日志
from web.schemas import _NAME_FORBIDDEN, holding_pnl_amount_text
from web.observability import record_stage, stage, stage_elapsed_ms

logger = logging.getLogger(__name__)

# R24-P1#2:容差与 core 契约同源(engine 结算/health 诊断同一把尺)
SHARES_EPSILON = SHARES_REL_EPSILON
_FUND_CODE_RE = re.compile(r'^\d{6}$')
_D_ZERO = Decimal("0")
_D_ONE = Decimal("1")
_D_HUNDRED = Decimal("100")
# 加权 LJJZ 缺失阈值：成功匹配的份额占比低于此值时,数据不可信,让上层回退成本法
# 30% 缺失 = 70% 匹配,继续加权会被剩余日期均值偏置(尤其分红基金)
_WEIGHTED_NAV_MIN_COVERAGE = Decimal("0.7")


def _set_total_cost(item, shares: Decimal, total_cost: Decimal) -> None:
    """写总成本真源并同步兼容单位成本投影。入参须已通过金额契约。"""
    total_q, why = contract_decimal(
        total_cost,
        "total_cost",
        preserve_nonzero=total_cost != _D_ZERO,
    )
    if total_q is None:
        raise HTTPException(status_code=400, detail=f"持仓总成本{why}")
    item["total_cost"] = total_q
    if shares <= 0:
        item["cost"] = _D_ZERO
        return
    # cost 只是 4 位兼容投影；极小但合法的总成本可能投影为 0，资金真源仍由
    # 8 位 total_cost 保留。不能因展示投影精度不足而拒绝后续交易。
    unit_q, why = contract_decimal(total_q / shares, "cost")
    if unit_q is None:
        raise HTTPException(status_code=400, detail=f"持仓单位成本{why}")
    item["cost"] = unit_q.quantize(PLACES_COST)

# ── v1.10.16 E 批:持有收益「数值 + 方法 + 回退原因」由同一执行分支一起产出 ──
# 方法(公开字段 pnl_method):
#   dividend_adjusted = 加权买入 LJJZ/DWJZ 显示持有期可能有分红,且官方分红记录确认有现金分红(v1.12.58),
#                       走分红修正公式;
#   cost_based        = 成本法 (nav − cost) / cost。正常适用(无实质分红,原因 None)与
#                       资料缺失回退(原因非 None)必须能区分 —— 前者不是故障;
#   recorded_dividend = 持仓填写了「已收现金分红」(v1.12.59):市值 + 已收现金分红 + 截至日之后按官方记录的
#                       现金分红 − 原始投入(总成本),收益率分母为原始投入;截至日后那段取不到记录 / 有份额
#                       折算时只计填写值，原因随行(dividend_records_missing / share_conversion / no_buy_records);
#   unavailable       = 无法计算,沿用历史返回约定 0.0(缺 nav / 成本非正 / 已收现金分红资料异常)。
# 回退原因(公开字段 pnl_fallback_reason,可空):只来自真实执行分支,不推测上游故障。
PNL_METHOD_DIVIDEND_ADJUSTED = "dividend_adjusted"
PNL_METHOD_COST_BASED = "cost_based"
PNL_METHOD_RECORDED_DIVIDEND = "recorded_dividend"
PNL_METHOD_UNAVAILABLE = "unavailable"
PNL_REASON_NO_BUY_RECORDS = "no_buy_records"                      # _collect_buy_dates 无可用买入记录
PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT = "buy_nav_coverage_insufficient"  # 取到买入净值的份额 < 70%
PNL_REASON_CURRENT_LJJZ_MISSING = "current_ljjz_missing"          # actual.ljjz 缺失
PNL_REASON_BUY_NAV_INVALID = "buy_nav_invalid"                    # 防御分支:加权 LJJZ 非正,正常不可达
PNL_REASON_DIVIDEND_RECORDS_MISSING = "dividend_records_missing"  # v1.12.58:疑似分红但官方分红记录未取到
PNL_REASON_SHARE_CONVERSION = "share_conversion"                  # v1.12.58:持有期内有份额折算,分红不可按份额加权
PNL_REASON_NAV_MISSING = "nav_missing"                            # unavailable:缺官方 nav
PNL_REASON_COST_INVALID = "cost_invalid"                          # unavailable:成本非正(零份额 / 脏成本)
PNL_REASON_CASH_DIVIDEND_INVALID = "cash_dividend_invalid"        # unavailable:已收现金分红字段坏或只填了一半

# ── v1.12.59:持仓「已收现金分红」(用户照渠道 App 填写)─────────────────────────────────
# 招商等渠道:持仓收益 = 市值 − 摊薄成本，收益率 = 持仓收益 ÷ 原始投入(摊薄成本 + 已收现金分红)。系统分不清
# 现金分红与红利再投资，期初批次也没有原始投入，照填摊薄成本会让分红按官方记录再加一次。填写后:
#   持有收益 = 市值 + cash_dividend + 截至 cash_dividend_date 之后按官方记录的现金分红 − total_cost(原始投入)
# 截至日当天及之前的分红以填写值为准，不再按记录推算。两字段同生共死；部分卖出按剩余份额比例缩减，清仓清除。
CASH_DIVIDEND_FIELD = "cash_dividend"
CASH_DIVIDEND_DATE_FIELD = "cash_dividend_date"


@dataclass(frozen=True)
class RecordedCashDividend:
    amount: Decimal     # 截至 as_of 已收现金分红合计(元)
    as_of: str          # YYYY-MM-DD


CASH_DIVIDEND_INVALID = object()   # 哨兵:字段坏 / 只有一半(查不到 ≠ 没有，不当未填写)


def recorded_cash_dividend(item):
    """→ None(未填写)/ :class:`RecordedCashDividend` / ``CASH_DIVIDEND_INVALID``。"""
    if not isinstance(item, dict):
        return None
    if CASH_DIVIDEND_FIELD not in item and CASH_DIVIDEND_DATE_FIELD not in item:
        return None
    amount, _why = stored_decimal(item.get(CASH_DIVIDEND_FIELD), "cash_dividend")
    raw_date = item.get(CASH_DIVIDEND_DATE_FIELD)
    as_of = ymd_dash(raw_date) if isinstance(raw_date, str) else None
    if amount is None or as_of is None:
        return CASH_DIVIDEND_INVALID
    return RecordedCashDividend(amount, as_of)


def _cash_dividend_fields(item, holding) -> dict:
    """行级透出(/api/funds 与 /api/portfolio 同源):合法填写给值，未填写 / 资料异常给 None。
    `cash_dividend_counted` = 本次持有收益实际计入的现金分红合计(填写值 + 截至日后官方记录),
    `cash_dividend_counted_date` = 这个合计覆盖到的日期(官方记录已核到当前官净日时为官净日，否则仍是填写
    的截至日);只在 recorded_dividend 时有值。"""
    recorded = recorded_cash_dividend(item)
    details = {"mutual_cash": holding.mutual_cash} if holding.mutual_cash is not None else {}
    # 仅供调整成本试算。弹窗不能从已舍入金额或浮点收益率反推分红。
    if holding.method in (PNL_METHOD_DIVIDEND_ADJUSTED, PNL_METHOD_RECORDED_DIVIDEND):
        details["holding_pnl_cash_adjustment"] = format(holding.cash_adjustment, "f")
    if isinstance(recorded, RecordedCashDividend):
        return {**details, CASH_DIVIDEND_FIELD: recorded.amount, CASH_DIVIDEND_DATE_FIELD: recorded.as_of,
                "cash_dividend_counted": holding.dividend_counted,
                "cash_dividend_counted_date": holding.dividend_counted_date}
    return {**details, CASH_DIVIDEND_FIELD: None, CASH_DIVIDEND_DATE_FIELD: None,
            "cash_dividend_counted": None, "cash_dividend_counted_date": None}


@dataclass(frozen=True)
class HoldingPnl:
    """持有收益率(%, float)+ 计算方法 + 回退原因。方法 / 原因只是把已经走过的分支说出来;
    分红金额口径见 `_calc_holding_pnl`(v1.12.58 起取官方分红记录)。"""

    rate: float
    method: str
    fallback_reason: str | None = None
    # recorded_dividend(v1.12.59)时计入持有收益的现金分红合计(元):填写值 + 截至日后按官方记录的部分。
    # 调整弹窗据此回填摊薄成本与分红，不把截至日后的分红在保存时重复计入。
    dividend_counted: Decimal | None = None
    # 上面合计覆盖到的日期:截至日后的官方记录已核到当前官净日时为官净日，否则为填写的截至日。弹窗自动合并
    # 时沿用它作新截至日 —— 用北京今天会把官净日之后才公布的分红排除在外(Review R2 P1)。
    dividend_counted_date: str | None = None
    mutual_cash: dict | None = None
    # 本次收益率分支实际采用的分红。保留未舍入金额，和调整弹窗的回填值分开。
    cash_adjustment: Decimal = _D_ZERO

    def amount(self, nav: Decimal | None, shares: Decimal, total_cost: Decimal) -> str | None:
        """按官方收益率 × 总成本 ÷ 100 约去共同分母，避免舍入单位成本和浮点收益率。"""
        if self.method == PNL_METHOD_UNAVAILABLE or nav is None or shares <= 0 or total_cost <= 0:
            return None
        with localcontext() as ctx:
            ctx.prec = 80
            return holding_pnl_amount_text(nav * shares + self.cash_adjustment - total_cost)


def _get_buy_ljjz(code, date_str, cache, fetched=None):
    """从 cache 读取指定日期的 LJJZ，需先经预取(锁外 _fetch_ljjz_network + 锁内 _apply_ljjz_to_cache)预热。

    `fetched` 是锁外刚抓到、尚未合并进 cache 的 {(code, dt): {ljjz, dwjz}}(只在算分红记录缺口时传)。"""
    if not date_str:
        return None, None
    ljjz_map = cache.get(code, {}).get("buy_ljjz_map", {})
    entry = ljjz_map.get(date_str)
    if entry:
        return entry.get("ljjz"), entry.get("dwjz")
    stored = cache.get(code, {}).get("buy_ljjz_info")
    if stored and stored.get("date") == date_str:
        return stored.get("ljjz"), stored.get("dwjz")
    entry = (fetched or {}).get((code, date_str))
    if entry:
        return entry.get("ljjz"), entry.get("dwjz")
    return None, None


@dataclass(frozen=True)
class ShareTimeline:
    """份额事件流反推结果(v1.10.17 E §7.1)。`collected` 是加权 LJJZ 的权重来源(最后清仓点之后的 buy,
    或 created 兜底的合成单笔);`post_clearance_seed` = 最后清仓点之后 cur − Σbuy + Σsell(无清仓时 = seed),
    显著 > 0 即「当前份额有一段不被任何买入流水解释」。

    `collected_div_starts`(v1.12.58)与 `collected` 逐条对齐,是各批次计入持有期分红的起算日:一般就是
    买入日;`src=opening` 的期初买入是把用户从渠道录入的份额 / 成本物化成一笔(见 scripts/dca_reconcile.py),
    渠道成本已反映录入前的分红(招商显示摊薄成本),起算日取其后第一条非期初事件(history 买卖或未落账卖出)
    的日期(期初在首次补投前注入)。
    `collected_remaining`(v1.14.2)与 `collected` 逐条对齐,是各批次经历次**部分卖出**后还剩的份额:
    每次部分卖出把当时已有的各批次按同一比例缩减(均摊口径,与总成本、已收现金分红在卖出时的缩减一致,
    卖出本身不改变每份分红与收益率)。分红修正按它加权 —— 此前按买入时的整批份额加权,卖出后再买入时
    早已卖掉的份额仍在摊分红,把新买份额的分红算多。流水不自洽时不缩减,与 `collected` 的保守处理一致。
    `event_marks` 与 `events` 逐条对齐,是各事件 (实际改动份额的日子, 先后编号)(`cost_order`):卖出按提交时扣份额的那天
    (`_deducted_day`);旧流水没有编号为 0,期初买入恒在当天最前、记 -1。只供展示的持有天数用，不进分红与计费。"""

    events: list
    buy_events: list
    cur: Decimal
    seed: Decimal
    collected: list
    synthetic: bool
    consistent: bool
    post_clearance_seed: Decimal
    collected_div_starts: list
    collected_remaining: list
    event_marks: list


def _deducted_day(row, fallback) -> str:
    """这笔卖出是哪天扣的份额:提交那天就扣了，之后顺延成交、或按回单更正成交日(互认份额)都不改变它。"""
    return str(parse_ymd(row.get("mutual_original_date")) or cost_order.sale_day(row) or fallback)


def _share_timeline(item, *, fifo_order=False):
    """一只基金的份额事件流真源(v1.10.17 E §7.1 抽出):`_collect_buy_dates`(加权 LJJZ 权重)与
    `_pnl_data_warning`(资料完整性诊断)共用,两者永远看同一份事件、同一个清仓点。
    返回 ShareTimeline;任一容器 / 条目脏 → None(查不到 ≠ 没有)。下面是原 _collect_buy_dates 的 docstring:

    收集一只基金「当前持仓对应」的买入日期（用于加权 LJJZ 计算）。

    优先取 history 中的 buy 条目；history 中无 buy 时回退到 `(created, shares)` 视为
    单笔买入——单条记录时权重不影响结果，加权 LJJZ 即等于 created 当天 LJJZ，
    可让导入持仓但没买卖流水的基金也能走分红修正而不掉到成本法。
    history 有 buy 但份额已被多次买卖洗过时，不再用 created 兜底，避免拿 shares
    （当前总份额）当权重算错加权值。

    v1.6.63：只保留「最后一次清仓之后」的 buy。清仓会把 cost 归零（sell_fund 即时清仓
    / _settle_pending_sells 结算清仓），加权 LJJZ 基线需同步重置——否则「清仓后重买」
    的分红型基金，分红增量基线不能继续包含已卖光的老仓，否则持有收益会被拉偏。
    反推份额时间线（沿用收益日历旧版反推口径，v1.12.12 起收益日历改用 core.portfolio_returns）：seed = 当前份额
    − Σbuy + Σsell 即建仓时刻份额，前推过程中任一 sell 后剩余 < SHARES_EPSILON 视为清仓
    点、清空已收集 buy。pending/failed/legacy 卖出（已扣份额、history 未落账）也纳入 sell
    事件（字段口径同 _compute_pending_market），否则「pending 卖光未结算 + 重买」窗口期会
    漏卖出。流水不自洽（反推 seed 显著为负，如分红再投/份额折算改份额却不记流水）时不裁剪、
    退回全部 buy（保守：至少不劣于裁剪前行为）。部分卖出（未清仓）不裁剪，与「成本价不变」的
    均价法语义一致。
    """
    # v1.9.23 codex R4-P1:history 非 list(int/dict/str/bool)时裸迭代会抛,
    # 而本 helper 在 build_funds_payload / build_positions_payload 链上 → /api/funds 500。
    # 扫描器只做函数内溯源,看不见「item 被传进 helper」,故这类盲区要人工收口。
    # ★ R21-P1#3 → R22-P1#2:任一相关流水**不可解释**即整体返回 [] 退成本法 ——
    # 加权 LJJZ 的覆盖率分母(`_weighted_buy_navs_details` 的 requested_shares)只统计
    # 收集到的事件,静默滤掉/跳过任何一笔都会拿子集冒充 100% 覆盖(实测虚增)。
    # R21 只拦了「日期有值但非法」;R22 补齐:容器损坏、条目非 dict(history_rows
    # 会静默过滤 = 假装这笔不存在)、未知 type、缺日期、份额脏/缺/非正,全部 []。
    # 判据与 daily_pnl 的 _reverse_inputs_broken 同哲学:查不到 ≠ 没有。
    entries, hist_ok = container_entries(item, "history")
    if not hist_ok:
        return None
    # Review R1 / R2 P2(v1.10.19):当前份额在 buy / 无 buy 分流**之前**统一严格解析 —— 缺键 / None /
    # DirtyDecimal / 解析不出 / bool / 负数都不是合法份额,任何一条路径都不得靠 D() 兜成 0 再被当「零份额」
    # 放行或拿去反推 seed(旧代码有 buy 事件时 `cur = D(shares)` 宽松取 0,buy/sell 对平即「自洽」)。
    # 加权 LJJZ 侧随之对这类行返回 [](退成本法 no_buy_records),与 R22「脏 → 查不到 ≠ 没有」同哲学。
    shares = item.get("shares")
    cur = None if is_dirty_zero(shares) else strict_decimal(shares)
    if cur is None or cur < 0:
        return None
    events = []
    marks = []                   # 与 events 逐条对齐:(实际改动份额的日子, 先后编号)
    opening_flags = []           # 与 events 逐条对齐:是否 src=opening 的期初买入
    for h in entries:
        if not isinstance(h, dict):
            return None
        htype = h.get("type")
        if htype not in ("buy", "sell"):
            return None
        nd = ymd_dash(h.get("date")) if h.get("date") else None
        if nd is None:
            return None
        sh = None if is_dirty_zero(h.get("shares")) else strict_decimal(h.get("shares"))
        if sh is None or sh <= 0:
            return None          # 脏 / 缺 / 非正份额:权重不可信
        events.append((nd, htype, sh))
        opening_flags.append(htype == "buy" and h.get("src") == "opening")
        marks.append((_deducted_day(h, nd) if htype == "sell" else nd, -1 if opening_flags[-1] else cost_order.sequence(h)))
    buy_events = [(d, sh) for (d, t, sh) in events if t == "buy"]
    if not buy_events:
        created = item.get("created")
        if created and ymd_dash(created) is None:
            return None          # created 有值但读不出:不编造「单笔建仓」基线
        created = ymd_dash(created)
        if cur > 0:
            if not created:
                return None      # 有份额、无 buy、无 created:不编造「单笔建仓」基线
            return ShareTimeline(events=[], buy_events=[], cur=cur, seed=_D_ZERO,
                                 collected=[(created, shares)], synthetic=True, consistent=True,
                                 post_clearance_seed=_D_ZERO, collected_div_starts=[created],
                                 collected_remaining=[cur], event_marks=[])
        # T74(v1.10.19):cur == 0 且没有 buy 事件(纯自选 / 申购在途未确认 / 只剩 sell 的已清仓行)——
        # 流水本身可解释,继续走下面的通用反推得到 cur=0、collected=[](加权 LJJZ 侧与此前返回 None 时的
        # `[]` 等价),让诊断侧能区分「无持仓可诊断」与「流水脏」,不再把清仓行报成 unknown。
    # 已扣份额但 history 未落账的 pending/failed/legacy 卖出也纳入 sell 事件（字段口径同
    # _compute_pending_market 与 snapshot_service._iter_pending_sells），否则「pending 卖光
    # 未结算 + 重买」窗口期反推会漏卖出、误判流水不自洽而放弃裁剪。
    # ★ v1.9.23 codex R8-P2:此前是手写 `item.get(fld)` + 两层 isinstance —— 行为与
    #   `rows_of` / `legacy_pending_sell_row` 等价,但**动态字段名**让 AST 扫描器与行为
    #   契约都抓不到「双真源仍在」。等价的手写判据不比不等价的安全:下次真源加一条边界
    #   (比如新的容器合法性口径),这里不会跟着变,分叉就是这么长出来的。
    for fld in ("pending_sells", "failed_pending"):
        p_entries, p_ok = container_entries(item, fld)
        if not p_ok:
            return None              # R22:容器损坏 = 未落账卖出不可知
        for pe in p_entries:
            if not isinstance(pe, dict):
                return None          # rows_of 会静默滤掉它 = 假装这笔卖出不存在
            sd = ymd_dash(pe.get("sell_date")) if pe.get("sell_date") else None
            if sd is None:
                return None          # R21/R22:缺失或读不出,清仓点裁剪不可靠
            ssh = None if is_dirty_zero(pe.get("sell_shares")) else strict_decimal(pe.get("sell_shares"))
            if ssh is None or ssh <= 0:
                return None
            events.append((sd, "sell", ssh))
            opening_flags.append(False)
            marks.append((_deducted_day(pe, sd), cost_order.sequence(pe)))
    legacy_raw = item.get("pending_sell")
    if legacy_raw is not None and not isinstance(legacy_raw, dict):
        return None
    legacy = legacy_pending_sell_row(item)
    if legacy is not None:
        sd = ymd_dash(legacy.get("sell_date")) if legacy.get("sell_date") else None
        if sd is None:
            return None
        ssh = None if is_dirty_zero(legacy.get("sell_shares")) else strict_decimal(legacy.get("sell_shares"))
        if ssh is None or ssh <= 0:
            return None
        events.append((sd, "sell", ssh))
        opening_flags.append(False)
        marks.append((_deducted_day(legacy, sd), cost_order.sequence(legacy)))
    # 分红起算日(与 events 对齐):期初买入取其后第一条非期初事件(history 买卖与未落账卖出)的日期,
    # 没有就用买入日本身。
    later_dates = sorted((d for (d, _t, _sh), opening in zip(events, opening_flags) if not opening),
                         key=ymd_sort_key)
    div_starts = []
    for (d, _t, _sh), opening in zip(events, opening_flags):
        later = next((x for x in later_dates if ymd_sort_key(x) >= ymd_sort_key(d)), None) if opening else None
        div_starts.append(later or d)
    buy_starts = [start for (_d, t, _sh), start in zip(events, div_starts) if t == "buy"]
    total_buy = sum((sh for (_d, t, sh) in events if t == "buy"), _D_ZERO)
    total_sell = sum((sh for (_d, t, sh) in events if t == "sell"), _D_ZERO)
    seed = cur - total_buy + total_sell
    if seed < -SHARES_EPSILON:
        # 流水不自洽（未记账份额变动）→ 保守不裁剪，退回全部 buy;诊断侧记 unknown(无法判缺口方向)
        return ShareTimeline(events=events, buy_events=buy_events, cur=cur, seed=seed,
                             collected=buy_events, synthetic=False, consistent=False,
                             post_clearance_seed=seed, collected_div_starts=buy_starts,
                             collected_remaining=[sh for (_d, sh) in buy_events], event_marks=marks)
    # R19-P1#3:按**日历**排序,不拿原值字典序 —— 混格式(`"2026-12-31"` vs
    # `"20260102"`)字典序与日历序相反,清仓点判定会踩着错误顺序走,裁出的期初
    # 买入基线整个错位;日期是 int 时原写法更直接 TypeError 打挂基金列表。
    # 分红以原持仓为基数：同日先认期初份额，再扣已落账和在途卖出，最后加入新买入。
    # 赎回费按实际流水顺序重放，同日保持原有顺序，包括不足时的回退。
    def event_order(i):
        day, kind, _shares = events[i]
        rank = 0 if fifo_order or opening_flags[i] else 1 if kind == "sell" else 2
        return ymd_sort_key(day), rank

    new_buy_days = {day for (day, kind, _shares), opening in zip(events, opening_flags)
                    if kind == "buy" and not opening}
    order = sorted(range(len(events)), key=event_order)
    events = [events[i] for i in order]
    div_starts = [div_starts[i] for i in order]
    marks = [marks[i] for i in order]
    run = seed if seed > _D_ZERO else _D_ZERO
    collected = []
    collected_starts = []
    remaining = []               # 与 collected 逐条对齐:各批次经历次部分卖出后还剩的份额
    # E §7.1:最后清仓点之后的 Σbuy / Σsell,用来反推「清仓点之后仍未记账的份额」
    buys_after, sells_after = _D_ZERO, _D_ZERO
    for (d, t, sh), start in zip(events, div_starts):
        if t == "buy":
            run += sh
            collected.append((d, sh))
            collected_starts.append(start)
            remaining.append(sh)
            buys_after += sh
        else:
            held = run
            run -= sh
            if not fifo_order and run < -SHARES_EPSILON and d in new_buy_days:
                # 原持仓不足以解释这笔赎回。按缺批次处理，不能把当日新买入补作旧持仓。
                return ShareTimeline(events=events, buy_events=buy_events, cur=cur, seed=seed,
                                     collected=[], synthetic=False, consistent=False,
                                     post_clearance_seed=seed, collected_div_starts=[], collected_remaining=[],
                                     event_marks=marks)
            sells_after += sh
            if run < SHARES_EPSILON:  # 清仓点：此前所有 buy 随清仓出清，基线重置
                run = _D_ZERO
                collected = []
                collected_starts = []
                remaining = []
                buys_after, sells_after = _D_ZERO, _D_ZERO
            elif held > _D_ZERO:
                # 部分卖出:卖出前已有的各批次按同一比例缩减(先乘后除,单批次时结果恰为剩余份额)
                remaining = [left * run / held for left in remaining]
    # 无清仓点时 = seed;有清仓点时 = 清仓后 cur − Σbuy_after + Σsell_after(理论应为 0)
    post_seed = cur - buys_after + sells_after
    return ShareTimeline(events=events, buy_events=buy_events, cur=cur, seed=seed,
                         collected=collected, synthetic=False, consistent=True,
                         post_clearance_seed=post_seed, collected_div_starts=collected_starts,
                         collected_remaining=remaining, event_marks=marks)


def _collect_buy_dates(item):
    """收集一只基金「当前持仓对应」的买入日期(用于加权 LJJZ 计算);语义见 `_share_timeline`。
    脏流水 → [](退成本法,覆盖率分母不拿子集冒充 100%)。"""
    tl = _share_timeline(item)
    return list(tl.collected) if tl is not None else []


def _dividend_lots(item, since=None):
    """分红修正的批次 [(分红起算日, 份额 Decimal)],与 `_collect_buy_dates` 同一批买入、逐条对齐;
    起算日规则见 `ShareTimeline.collected_div_starts`。份额取各批次经部分卖出后**还剩**的份额
    (`collected_remaining`,v1.14.2):分红只归属仍持有的份额。`since`(已收现金分红截至日,v1.12.59)把更早的
    起算日推到截至日:截至日及之前的分红以填写值为准。脏流水 → []。"""
    tl = _share_timeline(item)
    if tl is None:
        return []
    return [(max(start, since) if since else start, D(left))
            for start, left in zip(tl.collected_div_starts, tl.collected_remaining)]


PNL_WARNING_HISTORY_INCOMPLETE = "history_basis_incomplete"   # 买入流水未覆盖当前份额
PNL_WARNING_UNKNOWN = "unknown"                              # 流水不自洽 / 脏,无法判定


class _ShareFacts:
    """一行持仓的份额事件与时间线，一次页面投影内共用，免得资料诊断、持有天数、批次提示各重放一遍流水。"""

    def __init__(self, item):
        self._item = item

    @cached_property
    def events(self):
        return _share_timeline(self._item)

    @cached_property
    def timeline(self):
        return build_share_timeline(self._item)


def _pnl_data_warning(item, facts=None):
    """→ (pnl_data_warning, pnl_history_shares)。规则逐条对应 `_share_timeline` 的分支(设计稿 E.2):

    - 脏流水(timeline None;含有份额却无 buy 也无 created 兜底)→ unknown,份额 None(方法侧已是
      no_buy_records);
    - created 兜底的合成单笔 → null(按定义 100% 覆盖),份额 = 当前份额;
    - 反推 seed 显著为负(分红再投 / 份额折算未记流水,或多记 buy)→ unknown;
    - 份额恰为 0 且流水可解释(纯自选 / 申购在途未确认 / 已清仓,含只剩 sell 的清仓行)→ 两者 null:没有持仓就
      没有「买入流水要覆盖的份额」,无资料可诊断,不算「脏」(T74,v1.10.19;final_consistency P3-5 的
      「零份额且 history 干净为空」是它的子集);份额缺 / 脏 / 负不是零份额,无论有无 buy 事件都 unknown、份额
      None(Review R1 / R2 P2);
    - 最后清仓点之后 cur − Σbuy + Σsell > ε(含无清仓时的 seed > ε;部分卖出 / pending 卖出已计入
      sell 事件)→ history_basis_incomplete;
    - 否则 null。份额只给「所收集买入份额」(与分红修正 70% 覆盖率的分母同一个数),不算百分比。
    不阻断、不改任何金额。
    """
    tl = (facts or _ShareFacts(item)).events
    if tl is None:
        return PNL_WARNING_UNKNOWN, None
    history_shares = sum((D(sh) for _d, sh in tl.collected), _D_ZERO)
    if tl.synthetic:
        return None, history_shares
    if not tl.consistent:
        return PNL_WARNING_UNKNOWN, history_shares
    if tl.cur == _D_ZERO:
        # T74:零份额但流水说「还该持有」(seed 为负)已在上面判 unknown;走到这里的零份额行流水可解释,
        # 没有持仓可诊断 → 两者 null(清仓行此前落 unknown,详情页误显「买入流水与当前份额不自洽」)。
        # 份额缺 / 脏 / 负在 _share_timeline 入口即 None(→ unknown),这里的 cur 只可能 ≥ 0(R1 / R2 P2)。
        return None, None
    if tl.post_clearance_seed > SHARES_EPSILON:
        return PNL_WARNING_HISTORY_INCOMPLETE, history_shares
    return None, history_shares


def _redeem_fee_approx(item, facts=None) -> bool:
    """卖出弹窗的提前提示：不填费率时，批次资料是否只够近似计费。只读，不参与计费，也不拦卖出。

    判据与 `_resolve_redeem_fee` 取的是同一份批次。互认只认渠道费率，恒 False。"""
    if hk_mutual.is_mutual(item.get("code")) or D(item.get("shares")) <= 0:
        return False
    lots = _redeem_fifo_lots(item, facts)
    return lots is None or lots.quality != redeem_fee.LOTS_EXACT or lots.opening_inferred


def _holding_data_fields(item, facts=None) -> dict:
    """行级透出:{pnl_data_warning, pnl_history_shares, redeem_fee_approx}(/api/funds 与 /api/portfolio 同源)。"""
    facts = facts or _ShareFacts(item)
    warning, shares = _pnl_data_warning(item, facts)
    return {"pnl_data_warning": warning, "pnl_history_shares": shares, "redeem_fee_approx": _redeem_fee_approx(item, facts)}


# v1.6.16(deep-audit):LJJZ 预取过去整块在 CACHE_LOCK 内做并发阻塞 HTTP(单条最坏 ~16s),
# 慢上游会让 monitor 结算与所有 cache 读写长时间串行等锁。拆成"锁外算缺口+抓取"与"锁内合并",
# 网络 IO 全部移出锁。buy_ljjz_map 缺失的(code, dt)在锁外用快照算出并并发抓,锁内再用 fresh
# cache 合并(load→merge→save),既不在锁内做网络、也不丢 lost-update(apply 按 fresh 重判)。
def _iter_missing_buy_ljjz(fund_list, cache):
    """**只读**遍历所有基金所有买入日期,yield 尚未在 buy_ljjz_map 里的 (code, dt, stored)。

    stored = 该基金的 buy_ljjz_info(若其 date==dt 则可本地提升、无需网络)。不 mutate cache —
    _collect_ljjz_need(锁外算缺口)与 _apply_ljjz_to_cache(锁内合并)共用这段迭代,避免两处
    各写一遍 buy_dates × ljjz_map 判断而漂移。
    """
    for item in fund_list:
        code = item["code"]
        if hk_mutual.is_mutual(code):
            continue
        cc = cache.get(code, {})
        ljjz_map = cc.get("buy_ljjz_map", {})
        stored = cc.get("buy_ljjz_info")
        for dt, _ in _collect_buy_dates(item):
            if dt not in ljjz_map:
                yield code, dt, stored


def _collect_ljjz_need(fund_list, cache):
    """从 cache 快照算出需要**网络抓取**的 (code, dt) 去重列表;不抓网络、不 mutate cache。

    buy_ljjz_info 能本地提升的 dt 不计入(无需网络,留到锁内 apply 处理)。
    """
    need, seen = [], set()
    for code, dt, stored in _iter_missing_buy_ljjz(fund_list, cache):
        if stored and stored.get("date") == dt:
            continue  # buy_ljjz_info 可本地提升,无需网络
        key = (code, dt)
        if key not in seen:
            seen.add(key)
            need.append(key)
    return need


def _fetch_ljjz_network(need):
    """**锁外**并发抓取缺失的 LJJZ(走 GLOBAL_FETCH_POOL)。返回 {(code, dt): {'ljjz','dwjz'}}。

    get_ljjz_at_date 内部不再起子任务,没有外层/内层嵌套死锁顾虑,可共享全局池。
    """
    if not need:
        return {}
    from web import cache_only
    if cache_only.enabled():
        raise cache_only.CacheOnlyMiss("加权 LJJZ 本地缓存未命中")
    from concurrent.futures import as_completed

    def _fetch_one(code, dt):
        return code, dt, FETCHER.get_ljjz_at_date(code, dt)

    fetched = {}
    futures = [GLOBAL_FETCH_POOL.submit(_fetch_one, c, d) for c, d in need]
    for f in as_completed(futures):
        code, dt, result = f.result()
        if result:
            ljjz, dwjz = result
            fetched[(code, dt)] = {"ljjz": ljjz, "dwjz": dwjz}
    return fetched


def _apply_ljjz_to_cache(fund_list, cache, fetched):
    """**锁内**:在 fresh cache 上提升 buy_ljjz_info + 合并锁外抓取结果。返回是否有改动(决定是否 save)。

    按 fresh cache 重新判断 dt 是否仍缺失,避免覆盖别处刚写入的值(lost-update);fetched 里没有的
    dt 本轮不补,留待下次(等价于新加买入日期的既有"下一轮补齐"行为)。
    """
    changed = False
    # 先 list() 物化只读迭代(基于进入时的 cache 快照),再逐条写入 —— 避免边遍历边 mutate cache。
    for code, dt, stored in list(_iter_missing_buy_ljjz(fund_list, cache)):
        if stored and stored.get("date") == dt:
            entry = {"ljjz": stored["ljjz"], "dwjz": stored["dwjz"]}  # buy_ljjz_info 本地提升
        else:
            entry = fetched.get((code, dt))                          # 锁外抓取结果(缺则本轮不补)
        if entry:
            cache.setdefault(code, {}).setdefault("buy_ljjz_map", {})[dt] = entry
            changed = True
    return changed


# ── v1.12.58:持有期官方分红记录(用户私有字段 div_events,见 core/dividend_events.py)──────────
# 只有累计净值差显示持有期可能有分红的基金才取记录(多数基金走不到这一步，不增请求);首次按最早
# 批次起算日深取，之后官净日前进时只补最近 2 页。取不到 / lsjz 尚未更新到当前官净日时，同一基金
# 进程内 10 分钟不再重取(只管频率，不影响结果)。整批 20 s、单只 8 s 限时：慢基金超自己的时限按失败退避，
# 不会每轮占满整批预算；因前面基金用掉整批预算而被截断或没轮到的不退避。网络在锁外，锁内按 fresh cache 合并。
_DIV_EVENTS_RETRY_SEC = 600
_DIV_EVENTS_INCREMENTAL_PAGES = 2
_DIV_EVENTS_MAX_PAGES = 250
_DIV_EVENTS_BUDGET_SEC = 20.0
_DIV_EVENTS_FUND_BUDGET_SEC = 8.0
_DIV_EVENTS_RETRY_AFTER: dict = {}
_DIV_EVENTS_RETRY_LOCK = threading.Lock()
# 用相对阈值(占加权 DWJZ 的比例),让低净值基金的真分红能被识别、
# 高净值基金的浮点噪声不会被误判为有分红。1e-4 ≈ 万分之一净值,远低于真实分红量级。
_DIVIDEND_GAP_REL_THRESHOLD = Decimal("0.0001")


def _reset_div_events_retry():
    """测试用:清进程内退避表。"""
    with _DIV_EVENTS_RETRY_LOCK:
        _DIV_EVENTS_RETRY_AFTER.clear()


def _gap_signals_dividend(nav, ljjz_now, weighted_buy_ljjz, weighted_buy_dwjz):
    """累计净值差(当前 − 加权买入)是否达到「可能有分红」的阈值。只作触发:份额折算过的基金
    累计净值口径不同，差值会随净值涨跌漂移，金额一律以官方分红记录为准。"""
    div_since_buy = (ljjz_now - nav) - (weighted_buy_ljjz - weighted_buy_dwjz)
    return div_since_buy >= weighted_buy_dwjz * _DIVIDEND_GAP_REL_THRESHOLD


def _needs_dividend_records(item, cache, fetched_ljjz=None):
    """持有中、官净与累计净值齐全，且累计净值差显示持有期可能有分红。

    填写了已收现金分红的(v1.12.59):当前官净日晚于截至日就要记录(核截至日之后有没有分红),不看
    累计净值差 —— 差值里多半是截至日前已填写的分红，不能说明截至日后的情况。"""
    if D(item.get("shares")) <= 0:
        return False
    act = hk_mutual.verified_actual(item["code"], cache_schema.entry_of(cache, item["code"]).get("actual"))
    if not isinstance(act, dict):
        return False
    recorded = recorded_cash_dividend(item)
    if recorded is CASH_DIVIDEND_INVALID:
        return False
    if recorded is not None:
        act_date = cache_schema.normalized_date(act.get("date"))
        return act_date is not None and act_date > recorded.as_of
    nav = strict_decimal(act.get("nav"))
    ljjz_now = strict_decimal(act.get("ljjz"))
    if nav is None or ljjz_now is None:
        return False
    weighted_ljjz, weighted_dwjz, _reason = _weighted_buy_navs_details(item, cache, fetched_ljjz)
    if weighted_ljjz is None or weighted_dwjz is None or weighted_ljjz <= 0:
        return False
    return _gap_signals_dividend(nav, ljjz_now, weighted_ljjz, weighted_dwjz)


def _div_events_pages(start, today):
    try:
        days = (today - date.fromisoformat(start)).days + 1
    except (TypeError, ValueError):
        return _DIV_EVENTS_MAX_PAGES
    # 自然日 ≥ 净值日,按自然日估页数只会多取，保证覆盖到起算日。
    return min(_DIV_EVENTS_MAX_PAGES, max(_DIV_EVENTS_INCREMENTAL_PAGES, -(-max(days, 1) // 20) + 2))


def _collect_div_events_need(fund_list: FundViews, cache, fetched_ljjz=None, *, now=None):
    """锁外算出需要抓取官方分红记录的基金:[(code, mode, 起算日, 已缓存末日, 当前官净日)]。

    fund_list 是加载边界校验过的读取视图(两个调用方:_build_funds_payload / _build_positions_payload),
    code 恒为可用 str。
    mode=deep:没有记录或记录没覆盖到最早批次起算日;mode=incremental:已覆盖起算日，但没到当前
    官净日。处于退避期的基金不列入(cache-only 投影据此判断是否会触网)。"""
    now = time.monotonic() if now is None else now
    need = []
    seen = set()
    for item in fund_list:
        code = item["code"]
        if hk_mutual.is_mutual(code) or code in seen or not _needs_dividend_records(item, cache, fetched_ljjz):
            continue
        seen.add(code)
        recorded = recorded_cash_dividend(item)
        lots = _dividend_lots(item, since=recorded.as_of if isinstance(recorded, RecordedCashDividend) else None)
        if not lots:
            continue
        start = min(day for day, _shares in lots)
        entry = cache_schema.entry_of(cache, code)
        cached = dividend_events.from_cache(entry.get(dividend_events.CACHE_FIELD))
        act_date = cache_schema.normalized_date((hk_mutual.verified_actual(code, entry.get("actual")) or {}).get("date"))
        if cached is None or not cached.covers(start):
            mode = "deep"
        elif act_date is not None and cached.end < act_date:
            mode = "incremental"
        else:
            continue
        with _DIV_EVENTS_RETRY_LOCK:
            if _DIV_EVENTS_RETRY_AFTER.get(code, 0) > now:
                continue
        need.append((code, mode, start, cached.end if cached is not None else None, act_date))
    return need


def _fetch_div_events_one(code, mode, start, cached_end, policy):
    """单只基金取官方记录 → (mode, DividendEvents) 或 None(取不到 / 不完整 / 字段坏 / 没覆盖)。"""
    if mode == "incremental":
        pages = _DIV_EVENTS_INCREMENTAL_PAGES
        records = FETCHER.get_nav_full(code, max_pages=pages, require_complete=True,
                                       cache_result=False, skip_cache_read=True, policy=policy)
        parsed = dividend_events.parse_records(records, full=len(records) < pages * 20) if records else None
        if parsed is not None and (parsed.full or parsed.start <= cached_end):
            return mode, parsed
        if parsed is None:
            return None
        mode = "deep"   # 最近两页与已缓存记录不相接(中间可能漏事件):改为深取
    pages = _div_events_pages(start, today_bjt())
    records = FETCHER.get_nav_full(code, max_pages=pages, require_complete=True, policy=policy)
    parsed = dividend_events.parse_records(records, full=len(records) < pages * 20) if records else None
    if parsed is None or not parsed.covers(start):
        return None
    return mode, parsed


def _fetch_div_events_network(need):
    """**锁外**抓取官方分红记录 → {code: (mode, DividendEvents)}。整批总预算 + 单只限时。"""
    if not need:
        return {}
    from web import cache_only
    if cache_only.enabled():
        raise cache_only.CacheOnlyMiss("分红记录本地缓存未完整")
    batch_deadline = time.monotonic() + _DIV_EVENTS_BUDGET_SEC
    fetched = {}
    for code, mode, start, cached_end, act_date in need:
        now = time.monotonic()
        if now >= batch_deadline:
            break       # 整批预算用完:余下基金下一轮再取，不算失败、不退避
        fund_deadline = min(batch_deadline, now + _DIV_EVENTS_FUND_BUDGET_SEC)
        policy = NavHistoryPolicy(deadline=fund_deadline)
        try:
            result = _fetch_div_events_one(code, mode, start, cached_end, policy)
        except Exception as exc:  # noqa: BLE001 —— 单只失败不影响其它基金与本轮构建
            logger.warning("持有期分红记录获取异常(%s): %s", code, type(exc).__name__)
            result = None
        if result is not None:
            fetched[code] = result
        elif fund_deadline >= batch_deadline and policy.exhausted():
            continue    # 前面基金用掉了整批预算才被截断，不是它自己慢 / 上游失败
        if result is None or (act_date is not None and result[1].end < act_date):
            # 取不到,或 lsjz 还没更新到当前官净日:同一基金一段时间内不再重取
            with _DIV_EVENTS_RETRY_LOCK:
                _DIV_EVENTS_RETRY_AFTER[code] = time.monotonic() + _DIV_EVENTS_RETRY_SEC
    return fetched


def _apply_div_events_to_cache(cache, fetched_events):
    """**锁内**:按 fresh cache 合并锁外取到的分红记录，返回是否有改动。

    增量结果只接到当前缓存后面(两段必须相接);深取结果整段替换，若当前缓存比它更新则把
    更新部分接回去(接不上就保留当前缓存)。接不上的本轮不写，留待下一轮按 fresh 状态重新判断。"""
    changed = False
    for code, (mode, parsed) in (fetched_events or {}).items():
        entry = cache.get(code)
        if not isinstance(entry, dict):
            continue
        current_raw = entry.get(dividend_events.CACHE_FIELD)
        fresh = dividend_events.from_cache(current_raw)
        if mode == "incremental":
            updated = dividend_events.merge(fresh, parsed) if fresh is not None else None
        elif fresh is not None and fresh.end > parsed.end:
            updated = dividend_events.merge(parsed, fresh)   # 接不上:保留更新的缓存，本轮不写
        else:
            updated = parsed
        if updated is None:
            continue
        stored = updated.to_cache()
        if stored != current_raw:
            entry[dividend_events.CACHE_FIELD] = stored
            changed = True
    return changed


# 只在一次首页构建的调用链内交接，退出时释放；估值槽和跨进程消息都不持有副本。
_PAGE_POSITIONS = ContextVar("page_positions_copy", default=None)


@contextmanager
def dashboard_positions_copy():
    token = _PAGE_POSITIONS.set(())
    try:
        yield
    finally:
        _PAGE_POSITIONS.reset(token)


def finish_positions_capture():
    """估值阶段未生成历史副本时，后续持仓汇总只算一次，用完即可释放。"""
    if _PAGE_POSITIONS.get() == ():
        _PAGE_POSITIONS.set(None)


def _take_positions_copy(store, funds, source):
    saved = _PAGE_POSITIONS.get()
    if not saved:
        return None
    _PAGE_POSITIONS.set(None)
    owner, previous_funds, previous_source, view = saved
    if owner is store and previous_funds is funds and previous_source is source:
        return view
    return None


# 视图上没有记下用户文件身份(没经过 `_overlaid_cache`)的哨兵：不能与「用户缓存文件不存在」的 None 混为一谈。
_NO_USER_CACHE_IDENTITY = object()


def _overlaid_cache(store, *, _view=None, _prepared=None):
    """v1.9.0:load_cache() deepcopy 视图 + 该用户私有三字段 overlay(T57:store 必传)。"""
    codes = config.current_cache_read_scope()
    before = dashboard_identity.cache_identity(codes) if codes is not None else None
    user_path = require_store(store).user_cache_file
    if (_prepared is not None and codes is not None and _prepared.user_cache_identity is not None
            and _prepared.scope_codes == codes
            and _prepared.user_cache_identity == dashboard_identity.file_identity(user_path)
            and before == tuple((code, _prepared.file_identities.get(code)) for code in codes)):
        # 校验的是完整分片身份（含墓碑）和用户文件身份；页面证明仍登记本次读取。
        record_projection_read("quant", before, lambda: dashboard_identity.cache_identity(codes))
        record_projection_read("user_cache", _prepared.user_cache_identity,
                               lambda: dashboard_identity.file_identity(user_path))
        return _prepared
    if _view is not None and config.view_is_current(_view):
        # baseline 必须保留全局盘上字段，不能把用户 overlay 当作待写的共享缓存基线。
        cache = copy.deepcopy(_view)
    else:
        cache = load_cache()
    user_before = dashboard_identity.file_identity(user_path)
    user_map = store.load_user_cache()
    user_after = dashboard_identity.file_identity(user_path)
    if codes is not None:
        user_map = {code: copy.deepcopy(value) for code, value in user_map.items() if code in codes}
        if before != dashboard_identity.cache_identity(codes):
            reject_projection_proof()
        record_projection_read("quant", before, lambda: dashboard_identity.cache_identity(codes))
    if user_before != user_after:
        reject_projection_proof()
    record_projection_read(
        "user_cache", user_before, lambda: dashboard_identity.file_identity(user_path),
    )
    overlay_user_cache(cache, user_map)
    if isinstance(cache, config.CacheSnapshot):
        cache.user_cache_identity = user_before
    return cache


def _prefetch_buy_ljjz_locked(fund_list, fetched, store, *, _view=None, fetched_events=None,
                              _remember_source=None):
    """组合锁内步骤:load(+overlay)→ 合并 fetched(及 v1.12.58 分红记录 fetched_events)→ 必要时落盘,
    返回合并后的 cache 视图。

    供 build_funds_payload / build_positions_payload 在 CACHE_LOCK 内复用。
    v1.9.0:buy_ljjz_map/info 是用户私有字段 —— 写 user_cache.json,
    全局 cache 文件不再承载(落盘前 extract 剥离,落完 overlay 回视图)。
    """
    # 锁内仍核验版本及用户文件身份；漂移时重新载入，不能盲复用锁外视图。没经过 `_overlaid_cache`
    # (没记下用户文件身份)的视图一律重新载入：哨兵不等于任何文件身份，包括文件不存在时的 None。
    if (_view is not None and config.view_is_current(_view)
            and getattr(_view, "user_cache_identity", _NO_USER_CACHE_IDENTITY)
            == dashboard_identity.file_identity(store.user_cache_file)):
        cache = _view
    else:
        cache = _overlaid_cache(store)
    ljjz_changed = _apply_ljjz_to_cache(fund_list, cache, fetched)
    events_changed = _apply_div_events_to_cache(cache, fetched_events)
    if ljjz_changed or events_changed:
        # 陈旧 writer 守门(v1.9.23 R4):本函数是 user_cache 的**第二条**整体覆盖 writer ——
        # fund_list / _overlaid_cache 的视图取自 _fetch_ljjz_network(锁外网络抓取)**之前**,
        # 窗口期内的删除 / 加减仓 invalidate 会被这次覆盖写回来。token 取自本轮实际使用的
        # fund_list(本函数不改它),落盘前在 store.lock 内与权威 funds 比对,不一致就放弃。
        token = user_cache_guard.capture_fund_state_token(
            fund_list, scope=store.username, writer=user_cache_guard.WRITER_PREFETCH)
        user_map = extract_user_fields(cache)
        save_cache(cache)  # 剥离后落盘(本分支通常全局无变化,merge 幂等)
        overlay_user_cache(cache, user_map)
        user_cache_guard.save_user_cache_guarded(
            store, user_map, token, writer=user_cache_guard.WRITER_PREFETCH)
    elif _remember_source is not None and cache is _view and isinstance(cache, config.CacheSnapshot):
        # 包括本地提升买入日净值在内，只要尝试过写回就不会走到这里。
        _PAGE_POSITIONS.set((store, fund_list, _remember_source, cache))
    return cache


def _weighted_buy_navs_details(item, cache, fetched=None):
    """加权平均买入 LJJZ / DWJZ(按每笔买入份额加权)+ 拿不到时的原因。

    返回 (weighted_ljjz, weighted_dwjz, reason):成功时 reason=None;失败时两个值为 None,
    reason ∈ {PNL_REASON_NO_BUY_RECORDS, PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT}。
    缺失保护(口径不变):若成功取到 LJJZ 的份额 < 总买入份额 × _WEIGHTED_NAV_MIN_COVERAGE,
    返回 None 让上层回退成本法,避免在子集上加权产生偏置。「一条都没取到」也是覆盖不足
    (0% < 70%),不另立原因 —— 分不清是从未预取还是本轮请求失败,不推测。
    ★ 覆盖率分母 requested_shares 是 `_collect_buy_dates` 收集到的买入份额,不是当前聚合
    shares:它只表达「所收集买入记录中成功取得净值的比例」,不是完整持仓覆盖率(§7.1)。
    """
    code = item["code"]
    buy_dates = _collect_buy_dates(item)
    if not buy_dates:
        return None, None, PNL_REASON_NO_BUY_RECORDS
    weighted_ljjz = _D_ZERO
    weighted_dwjz = _D_ZERO
    matched_shares = _D_ZERO
    requested_shares = _D_ZERO
    for dt, shares in buy_dates:
        sh = D(shares)
        if sh <= 0:
            continue
        requested_shares += sh
        ljjz_raw, dwjz_raw = _get_buy_ljjz(code, dt, cache, fetched)
        if ljjz_raw is None or dwjz_raw is None:
            continue
        ljjz = D(ljjz_raw)
        dwjz = D(dwjz_raw)
        if ljjz > 0 and dwjz > 0:
            weighted_ljjz += ljjz * sh
            weighted_dwjz += dwjz * sh
            matched_shares += sh
    if requested_shares <= 0:
        # _collect_buy_dates 已拒绝非正份额,这里只剩防御:没有一笔可计权的买入 = 无可用记录
        return None, None, PNL_REASON_NO_BUY_RECORDS
    if matched_shares <= 0 or matched_shares / requested_shares < _WEIGHTED_NAV_MIN_COVERAGE:
        return None, None, PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT
    return weighted_ljjz / matched_shares, weighted_dwjz / matched_shares, None


def _calc_holding_pnl(nav, cost, act, item, cache, weighted_navs=None):
    """持有收益率 + 方法 + 回退原因(:class:`HoldingPnl`)。成本法公式、70% 覆盖阈值与分红触发
    阈值沿用。

    分红触发:用加权 (LJJZ - DWJZ) gap,避免"first_buy 在分红后、
    后续加仓在分红前"导致 div_since_buy 看着很小而误回退成本法的问题。
    v1.12.58 起 gap 只作触发，每份分红金额取官方分红记录(用户私有 `div_events`,按批次份额加权，
    除息日晚于批次起算日才计入)。份额折算会改变累计净值与单位净值的差额；
    即使该差额增加，官方记录中没有现金分红时仍采用成本法。

    weighted_navs 可由调用方预算后传入(避免 build_*_payload 里 N 只基金重复算),
    形状固定为 `_weighted_buy_navs_details` 的三元组 (ljjz, dwjz, reason)。
    回退原因优先级:买入记录侧(无记录 / 覆盖不足)先于当前 LJJZ 缺失 —— 前者是账本
    结构问题,后者多为上游一次性缺数;两者同时缺时只报前者。
    """
    nav_d = D(nav) if nav is not None else None
    cost_d = D(cost)
    if nav_d is None:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_NAV_MISSING)
    if cost_d <= 0:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
    # v1.10.21 T42:成本极小(如 1e-300)时比值超 float 域 → 视同成本非法(不给 inf 进 payload)。
    cost_based_rate = safe_finite((nav_d - cost_d) / cost_d * _D_HUNDRED)
    if cost_based_rate is None:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
    recorded = recorded_cash_dividend(item)
    if recorded is CASH_DIVIDEND_INVALID:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_CASH_DIVIDEND_INVALID)
    if hk_mutual.is_mutual(item.get("code")):
        return _mutual_holding_pnl(nav_d, cost_d, act, item, recorded)
    if recorded is not None:
        return _recorded_dividend_pnl(nav_d, cost_d, act, item, cache, recorded)
    ljjz_now_raw = act.get("ljjz")
    ljjz_now = D(ljjz_now_raw) if ljjz_now_raw is not None else None
    if weighted_navs is None:
        weighted_navs = _weighted_buy_navs_details(item, cache)
    weighted_buy_ljjz, weighted_buy_dwjz, nav_reason = weighted_navs
    # _weighted_buy_navs_details 保证两个值同生共死(都 None 或都 Decimal),同时检查纯属让类型检查器满意
    if weighted_buy_ljjz is None or weighted_buy_dwjz is None:
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, nav_reason or PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT)
    if weighted_buy_ljjz <= 0:
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, PNL_REASON_BUY_NAV_INVALID)
    if ljjz_now is None:
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, PNL_REASON_CURRENT_LJJZ_MISSING)
    if not _gap_signals_dividend(nav_d, ljjz_now, weighted_buy_ljjz, weighted_buy_dwjz):
        # 无实质分红 = 成本法**正常适用**,不是回退,原因留空。
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, None)
    lots = _dividend_lots(item)
    entry = cache_schema.entry_of(cache, item.get("code"))
    records = dividend_events.from_cache(entry.get(dividend_events.CACHE_FIELD))
    if not lots or records is None or not records.covers(min(day for day, _shares in lots)):
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, PNL_REASON_DIVIDEND_RECORDS_MISSING)
    act_date = cache_schema.normalized_date(act.get("date"))
    if act_date is not None and records.end < act_date:
        # 记录只到 records.end:之后到当前官净日这段无从核对(份额折算基金的累计净值差不能证明有无事件),
        # 按缺记录处理；官净日前进时同一轮预取会先补最近两页，只在取数失败 / 退避期内出现。
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, PNL_REASON_DIVIDEND_RECORDS_MISSING)
    div_since_buy, cash_total, conversion = dividend_events.position_dividend(
        lots, records, end_date=act_date, shares_held=D(item.get("shares")),
    )
    if conversion:
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, PNL_REASON_SHARE_CONVERSION)
    if div_since_buy <= 0:
        return HoldingPnl(cost_based_rate, PNL_METHOD_COST_BASED, None)
    # 只计持有期间的现金分红；收益分母始终是实际成本。
    div_adjusted_rate = safe_finite((nav_d + div_since_buy - cost_d) / cost_d * _D_HUNDRED)
    if div_adjusted_rate is None:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
    return HoldingPnl(div_adjusted_rate, PNL_METHOD_DIVIDEND_ADJUSTED, cash_adjustment=cash_total)


def _mutual_holding_pnl(nav, cost, act, item, recorded):
    """官方含息涨跌与持有收益分开。核实无派息才延续实收本金，遇到新派息等账户核对。"""
    from core.mutual_cash import amounts_since, announcement

    code = item["code"]
    shares = strict_decimal(item.get("shares"))
    actual = hk_mutual.verified_actual(code, act)
    if not actual or not shares or shares <= 0 or strict_decimal(actual.get("nav")) != nav:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_DIVIDEND_RECORDS_MISSING)
    day = actual["date"]
    timeline = _share_timeline(item)
    lots = _dividend_lots(item) if timeline and timeline.consistent else []
    # 期初份额无法分批时，不估整段应派；显式确认过的实收仍可按核对日续接。
    lots = [(start, left) for start, left in lots if left > 0]
    if abs(sum((left for _, left in lots), _D_ZERO) - shares) > SHARES_EPSILON:
        lots = []
    first = min((start for start, _ in lots), default=None)
    since = recorded.as_of if recorded else first
    cash = recorded.amount if recorded else _D_ZERO
    # 只有两处事实都已核实的分红才列出参考金额，税费差额永远不填入实收。
    values = amounts_since(code, actual, first) if first else None
    details = {"checked_through": recorded.as_of if recorded else None, "nav_date": day,
               "gross": None, "difference": None, "last_ex_date": None, "status": "missing"}
    if values is not None:
        gross = sum((amount * left for when, amount in values.items() if amount > 0
                     for start, left in lots if start < when), _D_ZERO)
        details["gross"] = gross
        details["last_ex_date"] = max((k for k, v in values.items() if v > 0), default=None)
    ex = details["last_ex_date"]
    if ex:
        details["announcement"] = announcement(code, ex, values[ex])
    if recorded and since == day:
        details["status"] = "confirmed"
    else:
        if since == first:
            period = values
        elif since and first and first < since and values is not None and since in values:
            period = {d: v for d, v in values.items() if d > since}
        else:
            period = amounts_since(code, actual, since)
        if period is None or any(period.values()):
            if period is not None:
                details["status"] = "receipt_pending"
                when = max(d for d, v in period.items() if v > 0)
                details["last_ex_date"] = when
                if ex != when:
                    details["announcement"] = announcement(code, when, period[when])
            return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_DIVIDEND_RECORDS_MISSING,
                              mutual_cash=details)
        details["status"] = "verified_no_payout"
    details["checked_through"] = day
    if recorded and details["gross"] is not None:
        details["difference"] = cash - details["gross"]
    rate = safe_finite((nav + cash / shares - cost) / cost * _D_HUNDRED)
    if rate is None:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
    if recorded is None:
        return HoldingPnl(rate, PNL_METHOD_COST_BASED, mutual_cash=details)
    return HoldingPnl(rate, PNL_METHOD_RECORDED_DIVIDEND, dividend_counted=cash,
                      dividend_counted_date=day, mutual_cash=details, cash_adjustment=cash)


def _recorded_dividend_pnl(nav_d, cost_d, act, item, cache, recorded):
    """填写了已收现金分红的持有收益率(v1.12.59):(市值 + 已收现金分红 + 截至日后官方记录分红 − 原始投入)
    ÷ 原始投入。按每份口径算(cost_d = 总成本 ÷ 份额),与 `pnl_rate × total_cost / 100` 的金额派生同源。

    截至日之后:当前官净日晚于截至日才看官方记录(除息日晚于截至日 / 批次买入日、不晚于当前官净日);
    取不到 / 没覆盖到当前官净日 / 有份额折算 / 流水无法拆批次时，这段不计入、原因随行，填写值照常计入。"""
    shares = strict_decimal(item.get("shares"))
    if shares is None or shares <= 0:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
    reason = None
    after = _D_ZERO
    after_total = _D_ZERO
    act_date = cache_schema.normalized_date(act.get("date"))
    if act_date is not None and act_date > recorded.as_of:
        lots = _dividend_lots(item, since=recorded.as_of)
        entry = cache_schema.entry_of(cache, item.get("code"))
        records = dividend_events.from_cache(entry.get(dividend_events.CACHE_FIELD))
        if not lots:
            reason = PNL_REASON_NO_BUY_RECORDS
        elif (records is None or not records.covers(min(day for day, _shares in lots))
              or records.end < act_date):
            reason = PNL_REASON_DIVIDEND_RECORDS_MISSING
        else:
            per_share, additional, conversion = dividend_events.position_dividend(
                lots, records, end_date=act_date, shares_held=shares,
            )
            if conversion:
                reason = PNL_REASON_SHARE_CONVERSION
            else:
                after = per_share
                after_total = additional
    rate = safe_finite((nav_d + recorded.amount / shares + after - cost_d) / cost_d * _D_HUNDRED)
    if rate is None:
        return HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
    counted, _why = contract_decimal(recorded.amount + after * shares, "cash_dividend")
    with localcontext() as ctx:
        ctx.prec = 80
        cash_total = recorded.amount + after_total
    through = act_date if act_date is not None and act_date > recorded.as_of and reason is None else recorded.as_of
    return HoldingPnl(rate, PNL_METHOD_RECORDED_DIVIDEND, reason, dividend_counted=counted,
                      dividend_counted_date=through, cash_adjustment=cash_total)


def get_fund_index(fund_list, code):
    '在**原列表**里定位 code 所在下标(找不到返回 None)。'
    for idx, item in enumerate(fund_list or []):
        ident = canonical_code(item)
        # `ident is not None` 这一半不能省:`canonical_code` 对脏行返回 None,而查询 code
        # 也可能是 None(路由层之外的调用方 / 老代码),`None == None` 会把**第一条脏行**
        # 当成命中并返回它的下标 —— 下游 `fund_list.pop(idx)` 就删错行了。
        # (`tests/test_dirty_funds_crud_dca.py::test_dirty_rows_are_never_matched` 当场抓到。)
        if ident is not None and ident == code:
            return idx
    return None


def get_fund_or_404(fund_list, code):
    idx = get_fund_index(fund_list, code)
    if idx is None:
        raise HTTPException(status_code=404, detail="未找到该基金")
    return idx, fund_list[idx]


def validate_fund_code(code):
    if not _FUND_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="基金代码格式不正确，必须为6位数字")


def require_non_negative(value, field_name):
    if D(value) < 0:
        raise HTTPException(status_code=400, detail=f"{field_name} 不能小于 0")


def require_positive(value, field_name):
    if D(value) <= 0:
        raise HTTPException(status_code=400, detail=f"{field_name} 必须大于 0")


def require_usable_holding(item, *fields):
    """交易写链的现有持仓金额守门(v1.9.23 codex R22-P1#1 → R23-P1#1)。

    buy/sell 用宽松 `D()` 读现有 shares/cost —— 磁盘"坏值"经业务 loader 是
    DirtyDecimal(0),在脏基数上加权出的新 shares/cost 会**覆写掉原始证据**
    (R14 保真只保护"写入者没碰的槽位",这里恰恰是写入者算完覆写)。

    ★ R23 补两道:R22 只拦「解析不出」——
    - **负数**同样是脏基数(shares=-5 被 DCA 补录成 91.69、cost=-1 卖出落出
      虚假 +20 盈亏,codex 真链实测):usable_decimal 带 lo=0;
    - **跨字段缺失**:shares > 0 而 cost 缺失,买入会把成本从"未知"永久改写成
      加权出的假值(实测 0.0909)——「持仓非零但成本缺失」本身就是
      error 态,交易必须先修再做。
    只有 **None/缺键** 算缺失(watchlist 行原语义 = 0);"" 走契约判「无法解析」
    (R25-P2#3 → R26-P2#2,与 health 同口径)。"""
    # R24-P1#2 → R26-P1#1:持仓基数走 stored_decimal(校验不量化 —— 守门不该把
    # 0.001 份折叠成 0;上界仍与契约同表)。
    from core.money import stored_decimal
    _KIND = {"shares": "holding_shares", "cost": "cost"}
    vals: dict = {}
    for f in fields:
        raw = item.get(f)
        # R25-P2#3 同类:"" 不再当缺失 —— health 对 "" 报错,CRUD 当 watchlist 放行
        # 就是两张嘴。只有 None/缺键才是 watchlist 语义。
        if raw is None:
            vals[f] = None
            continue
        d, why = stored_decimal(raw, _KIND.get(f, "cost"))   # R26:守门只校验不归一化
        if d is None:
            raise HTTPException(
                status_code=409,
                detail=(f"持仓字段 {f} 金额数据异常({raw!r},{why}),"
                        "已阻止交易写入 —— 请先修复 funds.json"))
        vals[f] = d
    if "shares" in fields and "cost" in fields:
        if vals.get("shares") is not None and vals["shares"] > 0 and vals.get("cost") is None:
            raise HTTPException(
                status_code=409,
                detail="持仓非零但 cost 缺失,已阻止交易写入(加权会把成本改写成假值)"
                       " —— 请先修复 funds.json")


def lookup_fund_name(code):
    """按 6 位基金代码取基金名(新建持仓没填名称时用);取不到返回 ""。

    v1.13.6:fundgz 2026-07 下线后改走天天基金 fundsuggest,复用 `FETCHER.search_funds`,只认
    `code` 精确相等的那条。fundsuggest 只覆盖场外可申购基金,场内 ETF / 封闭式代码取不到名称,
    调用方走「无法自动获取基金名称，请手动填写」分支。
    """
    # 自校验入口:防御纵深,不依赖调用方都先过 _normalize_code/validate_fund_code;
    # 严格挡住非 6 位数字,防止未来调用方遗漏导致把任意输入送进上游查询
    code_str = (code or "").strip()
    if not _FUND_CODE_RE.match(code_str):
        return ""
    try:
        # search_funds 自带响应大小上限(256KB)与异常兜底,失败返回 []
        for item in FETCHER.search_funds(code_str, limit=5):
            if not isinstance(item, dict) or item.get("code") != code_str:
                continue
            name = item.get("name") or ""
            # 上游若被劫持/字段污染,过滤掉控制字符/HTML 标签;不通过则当作"没拿到",
            # 让 create_fund_entry 走"无法自动获取,请手动填"分支而非把脏数据写入 funds.json
            if not isinstance(name, str) or _NAME_FORBIDDEN.search(name):
                logger.warning("外部 API 返回的基金名 %r 含非法字符,丢弃", name)
                return ""
            return name
    except Exception:  # noqa: BLE001 — 取名失败只回落手填
        return ""
    return ""


def _resolve_first_buy_date(item):
    """返回最早买入日期字符串 (created 优先,其次 history 中最早 buy)。无则 None。
    不依赖当前份额,清仓也能查持仓起始日。只用于赎回费兜底定档,以及流水读不出时的展示兜底;页面展示的
    持有天数按本轮持仓算,见 `_holding_period`,两者不能互相替换(取值顺序一变，兜底费率就跟着变)。"""
    # R20-P1#3:归一成 dash 再取最早 —— 裸 min 在混格式时选错(字典序 "2026-12-31"
    # < "20260102"),int 日期直接 TypeError。created 解析不出按缺失处理走 history。
    first_date = ymd_dash(item.get("created"))
    if not first_date:
        buy_dates = [d for h in history_rows(item)
                     if h.get("type") == "buy" and h.get("date")
                     and (d := ymd_dash(h.get("date")))]
        first_date = min(buy_dates) if buy_dates else None
    return first_date


HOLDING_RECORDS_UNREADABLE = "records_unreadable"
ROUNDING_RESIDUE_INFERRED = "rounding_residue_inferred"
SAME_DAY_ORDER_UNKNOWN = "same_day_order_unknown"


@dataclass(frozen=True)
class HoldingPeriod:
    """页面展示的本轮持有期。只供展示，不进计费、分红和收益，也不回写 `created`。

    `approx` 为真表示份额与流水没能可靠还原(期初靠倒推、流水对不平、按舍入差额推断清仓、分不清同一天的买卖先后、读不出)，`reason` 说明是哪一种。"""

    days: int | None = None
    start_date: str | None = None
    approx: bool = False
    reason: str | None = None


class _RoundReplay:
    """按份额实际变动逐笔走一遍，记住本轮持仓从哪天开始。

    有份额就算开始持有，卖空即清仓。流水与实际份额可能差一点(逐笔舍入、手工改过份额)，`gap` 是还没得到解释的差额:此后的流水
    比实际多出多少(为负是少了多少)。卖出后还剩一点，差额盖得住它才当成舍入残留、按清仓处理，这部分差额随之了结;精确对平时
    差额为 0，剩 0.01 份也是真的还持有。`slack` 是全部流水的逐笔舍入上限，`reason` 是本轮起算日的近似原因。"""

    def __init__(self, gap, slack):
        self.gap, self.slack = gap, slack
        self.start: date | None = None
        self.reason: str | None = None
        self.held = self.peak = _D_ZERO
        self.count = 0
        self._inferred: str | None = None         # 上一次清仓是靠推断的:哪一种推断

    def spent(self, left, count, peak) -> bool | None:
        """卖出后剩下的 `left` 份算不算卖空。差额盖得住时，还要在逐笔舍入上限(0.01 份 × 本轮笔数)与本轮最高份额的
        千分之一(至少 0.01 份)以内，免得把几百笔小额定投后真实留下的两三份当成舍入残留;盖得住却超过的说不准，返回 None。"""
        if left <= SHARES_DUST:
            return True
        limit = min(SHARES_RECONCILE_TOLERANCE * count, max(SHARES_RECONCILE_TOLERANCE, peak / Decimal(1000)))
        return False if left > self.gap else True if left <= limit else None

    def open(self, day, shares, reason) -> None:
        self.start, self.reason, self.held, self.peak, self.count = day, reason, shares, shares, 1

    def move(self, day, change) -> None:
        if self.start is None and change > 0:
            self.open(day, change, self._inferred)
            return
        self.held += change
        self.count += 1
        self.peak = max(self.peak, self.held)
        spent = self.spent(self.held, self.count, self.peak) if change < 0 else False
        if spent is None:
            self.reason = ROUNDING_RESIDUE_INFERRED
        elif spent:
            left, self.held, self.start = self.held, _D_ZERO, None
            self.gap -= left
            # 卖出远超流水推出的份额:流水没记全。没有正好卖到零、或实际份额比流水多出一点却说不清是哪一轮的:靠舍入推断
            self._inferred = (SAME_DAY_ORDER_UNKNOWN if left < -self.slack
                              else ROUNDING_RESIDUE_INFERRED if abs(left) > SHARES_DUST or self.gap < -SHARES_DUST else None)

    def trade_day(self, day, flows) -> None:
        """一天的买卖 [(先后编号, 份额变动)]。期初份额恒在最前;每一笔都有编号就按实际先后，先加仓再卖出一部分，从头到尾
        都持有。没有编号时先算买入:结论与先后无关就是对的;有关(原来持有的可能先卖空了)时说不准，卖出不超过原来持有的，按
        「先卖后买」(与分红批次同一约定)推断为清仓，超过的只能是先买过，按一直持有算。"""
        flows = sorted(flows, key=lambda flow: (flow[0] >= 0, flow[1] < 0))
        moves = [change for seq, change in flows if seq < 0]
        rest = [(seq, change) for seq, change in flows if seq >= 0]
        seqs = {seq for seq, _change in rest}
        doubt = None
        if 0 not in seqs and len(seqs) == len(rest):
            rest.sort()
        elif self.start is not None:
            sold = self.held + sum(moves) + sum(change for _seq, change in rest if change < 0)
            bought = sum((change for _seq, change in rest if change > 0), _D_ZERO)
            count = self.count + len(flows)
            first = self.spent(sold, count, self.peak)         # 全部卖出排在最前面时剩不剩:这样都没卖空，别的排法更不会
            if bought and first is not False and not self.spent(sold + bought, count, self.peak + bought):
                doubt = SAME_DAY_ORDER_UNKNOWN if first else ROUNDING_RESIDUE_INFERRED
                if first and sold >= -self.slack:
                    rest.reverse()
        for change in [*moves, *(change for _seq, change in rest)]:
            self.move(day, change)
        if doubt:
            self.reason = doubt


def _current_round_start(item, facts):
    """→ (本轮持仓起算日 YYYY-MM-DD | None, 近似原因 | None)。

    不另造流水算法：期初锚点、隐含的期初份额与「近似」的判定取 `build_share_timeline`(收益日历、赎回批次同一判定)，
    买卖事件取 `_share_timeline`(分红、加权 LJJZ 同一份，含已扣份额的待结算卖出)，按实际改动份额的日子与先后逐笔走
    (`_RoundReplay`)：清仓后再买入从当天开始新一轮，部分卖出不改起算日。在途买入不是持仓，不参与。"""
    events = facts.events
    if events is None:
        return _resolve_first_buy_date(item), HOLDING_RECORDS_UNREADABLE
    if events.synthetic:                  # 只有导入持仓、没有买入流水：沿用建仓日
        return events.collected[0][0], None
    timeline = facts.timeline
    if timeline.precision == PRECISION_UNAVAILABLE or not timeline.steps:
        return _resolve_first_buy_date(item), HOLDING_RECORDS_UNREADABLE
    flows: dict[date, list] = {}
    for (_day, kind, shares), (day, seq) in zip(events.events, events.event_marks):
        flows.setdefault(date.fromisoformat(day), []).append((seq, shares if kind == "buy" else -shares))
    opening = timeline.opening_shares or _D_ZERO
    replay = _RoundReplay(gap=opening - events.seed, slack=SHARES_RECONCILE_TOLERANCE * len(events.events))
    if opening:
        replay.open(min([timeline.steps[0][0], *flows]), opening, REASON_OPENING_SHARES_INFERRED)
    for day in sorted(flows):
        replay.trade_day(day, flows[day])
    if replay.start is None:              # 按流水早已清仓、或从来没有份额，分不出轮次
        return _resolve_first_buy_date(item), HOLDING_RECORDS_UNREADABLE
    if timeline.reason == REASON_TRANSACTIONS_UNRECONCILED:
        return replay.start.isoformat(), REASON_TRANSACTIONS_UNRECONCILED
    return replay.start.isoformat(), replay.reason


def _holding_period(item, facts=None) -> HoldingPeriod:
    """本轮持有天数：北京时间自然日差，买入当天为 0 天；当前没有份额时不给天数。"""
    if D(item.get("shares")) <= 0:
        return HoldingPeriod()
    start, reason = _current_round_start(item, facts or _ShareFacts(item))
    days = (today_bjt() - date.fromisoformat(start)).days if start else None
    if days is None or days < 0:          # 没有起算日，或起算日在未来：资料有误，不显示天数
        return HoldingPeriod(approx=True, reason=reason or HOLDING_RECORDS_UNREADABLE)
    return HoldingPeriod(days, start, reason is not None, reason)


def _holding_days_until(item, end_date_str):
    """从最早买入到 end_date 的持仓天数(用于赎回费档判断)。返回 int 或 None。
    与展示用的 `_holding_period` 区别:① 不要求当前还有持仓 ② end_date 可指定为卖出日,
    保证'卖出时锁定费率'语义,settlement 推迟也不会让费档跳档。"""
    first_date = _resolve_first_buy_date(item)
    if not first_date or not end_date_str:
        return None
    try:
        return (date.fromisoformat(end_date_str) - date.fromisoformat(first_date)).days
    except (ValueError, TypeError):
        return None


def resolve_market_group(name, override=None, code=None, *, evidence=None):
    """市场桶解析:用户手动覆盖优先,非法/缺失回退按名派生(v1.8.12 #11)。

    v1.16.0:给了基金代码且正式资料里有官方证据(`core/valuation/market_facts.py`)时,用与证据账本同一份
    市场归属合同裁决 —— 名称含「恒生」却跟踪 A 股指数的回到 A股,正式类型是 QDII 而名称没有海外字样的进海外。
    没有正式资料的基金照旧按名派生。

    override 来自 funds.json 用户字段 `market_group`(update_fund_entry 写入,''/缺失 = 自动)。
    冷门海外基金名不含关键字会被 classify_market_group 误判 A股 —— 类比 v1.7.4 手动锚,
    给用户一个改口。合法值仅 MARKET_GROUPS 三桶,脏值(手编 funds.json)静默回退派生,
    不让展示层出现未知桶名(前端 MARKET_ORDER 白名单会让未知桶从卡/视图消失)。
    消费方:api_service(valuation/watchlist 投影)、snapshot_service(by_market 分桶/回填)、
    portfolio_returns_service(收益曲线分桶)、fund_service(详情「自动」选项的当前值)。**所有调用点都必须传 code**
    —— 漏传的地方会退回只按名称,同一页面里列表与曲线就会统计不同的基金(tests/test_market_facts.py 里有一条调用点扫描钉住)。

    ``evidence``:调用方事先取好的一整份官方证据(``market_facts.table()``)。一段计算里既分组又要把分组结果
    记进身份时传它,保证全程用同一份;不传就现查。
    """
    mg = (override or "").strip() if isinstance(override, str) else ""
    if mg in MARKET_GROUPS:
        return mg
    if hk_mutual.is_mutual(code):
        return "海外"
    if not isinstance(code, str) or not code:
        official = None
    elif evidence is not None:
        official = evidence.get(code)
    else:
        official = market_facts.lookup(code)
    if official is None:
        return classify_market_group(name or "")
    family = evidence_ledger.target_market_contract(
        fund_labels=(name,) if isinstance(name, str) and name else (), official=official)["session_family"]
    return "海外" if family in ("us", "hk", "qdii") else "A股"


def _official_display_rate(act):

    if not isinstance(act, dict):
        return None
    rate = optional_finite_float(act.get("rate"))
    if rate is None:
        return None
    return official_sanity.display_rate(act)


def _mutual_row_fields(code, cache) -> dict:
    """互认份额的行级标记（普通基金不带）。

    ``nav_only`` 为真表示此刻只有单价，没有可展示的官方涨跌幅；``daily_ready`` 为真表示
    参与今日预估与入账汇总。前端按它们分流，不再凭代码前缀一律跳过；缺键的旧快照按不参与处理。
    ``official_pending`` 说明最新净值日的官方涨跌幅为什么还空着：``dividend`` 两处来源在分红上对不上，
    ``coverage`` 核对材料还没取全（窗口边界同样归这里）；涨幅已核实或只有单价时为 None。
    页面据此区分「分红待核」「证据不足」与「参照指数待核」，不必自己解析 actual。
    """
    if not hk_mutual.is_mutual(code):
        return {}
    entry = cache_schema.entry_of(cache, code)
    return {"nav_only": mutual_identity.entry_price_only(entry, code),
            "daily_ready": not hk_mutual.daily_excluded(entry, code),
            "official_pending": _mutual_official_pending(code, entry)}


def _mutual_official_pending(code, entry):
    if mutual_identity.entry_price_only(entry, code):
        return None
    actual = mutual_identity.verified_actual(code, entry.get("actual"))
    if not isinstance(actual, dict) or optional_finite_float(actual.get("rate")) is not None:
        return None
    pending = actual.get("rate_pending")
    if pending == "dividend":
        return "dividend"
    # coverage、boundary 都是「净值已出、证据还没取全」；涨幅缺失却没写原因的也按证据不足说明，
    # 不让页面只剩一道横线。
    return "coverage"


def normalize_fund(item, cache=None, weighted_navs=None, store=None):
    # v1.9.0:未传 cache 时按 store 取 overlay 视图(分红修正的 buy_ljjz 是用户私有字段);
    # T57:此时 store 必传(_overlaid_cache 守门),传了 cache 则不需要 store。判据是
    # `cache is None` 而非 falsy —— 显式传入的空 cache 应被尊重,不能悄悄换成读盘视图。
    if cache is None:
        # 本函数只按这只基金的代码取缓存:只读它自己的分片,不整读全站缓存(写链与详情每次只投影一只)。
        with config.cache_read_scope((item["code"],)):
            cache = _overlaid_cache(store)
    code = item["code"]
    act = hk_mutual.verified_actual(code, cache_schema.entry_of(cache, code).get("actual")) or {}
    shares = D(item.get("shares"))
    nav_raw = act.get("nav")
    nav = D(nav_raw) if nav_raw is not None else None
    market_val = shares * nav if nav is not None else _D_ZERO
    total_cost, _total_why = holding_total_cost(item)
    if total_cost is None:
        total_cost = _D_ZERO
    effective_cost = total_cost / shares if shares > 0 and total_cost > 0 else _D_ZERO
    facts = _ShareFacts(item)
    period = _holding_period(item, facts)
    holding = _calc_holding_pnl(nav, effective_cost, act, item, cache, weighted_navs)
    pnl_rate = holding.rate
    # 展示域口径:缺 actual.rate(新基金 / 抓取失败 / 老缓存)必须透出 None,前端才会渲染
    # 占位「—」;旧写法兜底 0.0 会把「没数据」伪装成「今日 0.00%」,与真实平盘不可区分。
    est_rate = _official_display_rate(act)
    # R27-P2#1:同 build_positions_payload —— entry 已守门但 strategy 本身仍可能非 dict,
    # 会一路传到 core.tags.classify_fund 的 `strategy.get("algo_id")` 抛 AttributeError。
    strat = cache_schema.strategy_of(cache, item["code"])
    tags = merged_tags(item, strategy=strat)
    out = {**item, "nav": nav, "market_val": market_val, "total_cost": total_cost, "pnl_rate": pnl_rate, "pnl_method": holding.method, "pnl_fallback_reason": holding.fallback_reason, **_cash_dividend_fields(item, holding), "est_rate": est_rate, "history_count": len(history_rows(item)), **_row_pending_fields(item), **_holding_data_fields(item, facts), "first_buy": period.start_date, "holding_days": period.days, "holding_days_approx": period.approx, "tags": tags}
    # ★ v1.9.23 codex R11-P1#1:写链(update/detail 的 service 路径)传进来的是**原始** item,
    # 不经 sanitizer 投影 —— 缺 name / 空白 name 行 `{**item}` 展开后响应就缺必填 name,
    # 前端 FundInfo 契约(name: string)当场破。展示域统一 display_name_or_code 兜底成 code;
    # 合法行返回的就是原 name,零行为变化。只修展示投影,不回写磁盘。
    out["name"] = display_name_or_code(item)
    out["holding_pnl_amount"] = holding.amount(nav, shares, total_cost)
    out.update(_mutual_row_fields(code, cache))
    if hk_mutual.is_mutual(code):
        mutual_trades.project_orders(out)
    # `{**item}` 会把 sanitizer 的**内存投影内部标记**(缺 name 兜底行,见
    # core/fund_sanitizer.NAME_REPAIRED_FLAG)一并透出到 /api/funds。它只服务于引擎侧
    # 「这个 name 不是真名、别拿去推锚」的判断,不是对外契约,出门前剥掉。
    out.pop(NAME_REPAIRED_FLAG, None)
    return out


def build_funds_payload(fund_list, store):
    """持仓列表投影只读本账户基金的缓存分片，作用域退出即恢复(与 `build_positions_payload` 同口径)。

    不限定时每次请求要把全站缓存分片整读两遍(锁外一遍、锁内一遍),既慢又在进程里留下大块临时内存;
    投影与预取只按本账户基金的代码取缓存，限定后结果不变。"""
    codes = tuple(sorted(funds_schema.view_codes(fund_list)))
    with config.cache_read_scope(codes):
        return _build_funds_payload(fund_list, store)


def _build_funds_payload(fund_list, store):
    # v1.6.16(deep-audit):网络抓取(LJJZ 预取)移到 CACHE_LOCK **外**,避免慢上游(单条最坏 ~16s)
    # 长时间独占缓存锁、阻塞 monitor 结算与所有 cache 读写。锁内只做 load→merge→save。
    # v1.9.0:缺口计算也要在 overlay 视图上做,否则用户已有的 buy_ljjz_map 会被误判缺失、每次重抓。
    overlaid = _overlaid_cache(store)
    from web import cache_only
    if cache_only.enabled():
        if next(_iter_missing_buy_ljjz(fund_list, overlaid), None) is not None:
            raise cache_only.CacheOnlyMiss("加权 LJJZ 本地缓存未完整")
        if _collect_div_events_need(fund_list, overlaid):
            raise cache_only.CacheOnlyMiss("分红记录本地缓存未完整")
        cache = overlaid
    else:
        fetched = _fetch_ljjz_network(_collect_ljjz_need(fund_list, overlaid))
        fetched_events = _fetch_div_events_network(_collect_div_events_need(fund_list, overlaid, fetched))
        started = time.perf_counter()
        with CACHE_LOCK:
            record_stage("funds_cache_lock_wait", stage_elapsed_ms(started))
            with stage("funds_cache_lock_hold"):
                # 锁外视图仍是最新(版本与用户文件身份都没变)时锁内直接复用，不再读第二遍;漂移时锁内重读。
                cache = _prefetch_buy_ljjz_locked(fund_list, fetched, store=store, _view=overlaid,
                                                  fetched_events=fetched_events)
    # load_cache 返回独立 CacheSnapshot；锁外只读本轮快照，不共享可变全局对象。
    with stage("funds_project"):
        # 顶层一次性预算加权 LJJZ/DWJZ,normalize_fund 直接读字典,
        # 避免每只基金在 _calc_holding_pnl 里重复遍历 buy_dates × cache.
        nav_index = {item["code"]: _weighted_buy_navs_details(item, cache) for item in fund_list}
        return {"funds": [normalize_fund(item, cache, nav_index.get(item["code"])) for item in fund_list]}


def require_writable_containers(item, *fields):
    """★ v1.9.23 codex R5-P1:任何**金额 / 份额 mutation 之前**的写链预检。

    公开写接口(买 / 卖 / 入队)此前是「先改 shares/cost、最后 append_history 才抛」——
    实测 history 为显式 null 时,即时买入会把 shares 100 → 110、cost 也改完,然后
    `item.setdefault("history", []).append(...)` 拿到 None 再 `None.append` 抛。
    service 层因异常没走到保存,磁盘暂时没坏,但**内存 item 已是半改状态**、
    公开接口 500,而这个 item 在同一请求里还会被别处读到。属非原子写。

    所以在动任何字段之前先验容器:非 list(含显式 null)一律拒绝并点名字段,
    不在写路径上「猜用户本意」修容器。
    409 而不是 400:请求本身没错,是磁盘上这只基金的数据结构坏了。
    """
    for field in fields:
        _, ok = container_entries(item, field)
        if not ok:
            raise HTTPException(
                status_code=409,
                # ★ codex R7-P2:文案必须指向**真实存在**的入口。v1.12.62 删除 /api/health/data 后
                # 没有页面 / 接口入口,文案直接点名基金与字段,并指向服务器上的 funds.json 与备份。
                detail=(f"基金 {item.get('code') or '?'} 的 {field} 字段结构损坏"
                        f"({type(item.get(field)).__name__}),已阻止本次写入以免数据不一致;"
                        f"需在服务器上检查 funds.json 中这只基金,同目录 funds.json.bak / .bak.1 为备份"),
            )


def append_history(item, row):
    """容器预检由调用方在 mutation 前做(require_writable_containers);这里是最后一道。

    v1.9.23 codex R6:判据必须走 container_entries —— 上一版用 `item.get("history")`
    再判 `is not None`,把**显式 null** 当成了「字段缺失」直接建新 list,而显式 null
    正是 R4 那个「每轮重复加仓」的载体,不该被悄悄修好。
    """
    hist, ok = container_entries(item, "history")
    if not ok:
        raise HTTPException(
            status_code=409,
            detail=f"history 字段结构损坏({type(item.get('history')).__name__}),已阻止写入")
    # T11 §3.4 c:新条目过一遍磁盘 schema(只自检不改值);不符合 = 写入者构造错了,fail-closed
    hist.append(funds_schema.checked(funds_schema.HistoryRow, row, what="history 条目"))
    item["history"] = hist


def _require_checked_nav(item, day=None):
    """持仓待核对时只允许核对/调整，不能继续按存疑成本增加或扣减份额。"""
    from core import nav_confirm_log
    if cost_order.retraction_open(item):
        raise HTTPException(status_code=409, detail="成交净值已撤回，请先核对持仓")
    withdrawn = nav_confirm_log.settlement_index().get(item.get("code"), (None, {}))[1]
    if cost_order.pending_retractions(item, withdrawn) or (day and str(parse_ymd(day)) in withdrawn):
        raise HTTPException(status_code=409, detail="该日净值已撤回，请核对成交日和持仓")


def buy_fund(item, shares, nav, fee_rate=None, buy_date=None, src=None, *, scheduled_dca=False):
    """买入并加权更新 shares/cost,追加 history 一笔。

    src:买入来源标记(如 "dca" = 定投对账脚本自动生成),非空时写入 history 条目的 "src" 字段,
    供前端区分/将来撤销;默认 None 不写该键 —— 手工买入路径行为零变化。
    """
    from core.config import DEFAULT_BUY_FEE_RATE
    # R24-P1#2:入参过 core 契约(量化 + 界 + 量化后非零)—— schema 已同步接契约,
    # 这里是纵深(DCA 等非 API 调用方也走本函数)。history 记的即量化后值,账实一致。
    shares, why = contract_decimal(shares, "shares")
    if shares is None:
        raise HTTPException(status_code=400, detail=f"买入份额{why}")
    check_nav = stored_decimal if hk_mutual.is_mutual(item.get("code")) else contract_decimal
    nav, why = check_nav(nav, "nav")
    if nav is None:
        raise HTTPException(status_code=400, detail=f"买入净值{why}")
    fee_rate = D(DEFAULT_BUY_FEE_RATE) if fee_rate is None else D(fee_rate)
    if fee_rate < 0 or fee_rate > 1:
        raise HTTPException(status_code=400, detail="申购费率必须在 [0, 1] 区间")
    cost_nav = nav * (_D_ONE + fee_rate)
    require_writable_containers(item, "history")   # ← 任何 mutation 之前
    require_usable_holding(item, "shares", "cost")  # R22:脏基数拒绝加权覆写
    buy_date = buy_date or str(today_bjt())
    # 专用入口只给境内定投补记。手工补录、仅带来源名的调用都不能绕过日期校验。
    _require_checked_nav(item, buy_date)
    late = cost_order.crosses_cost(item, buy_date)
    if scheduled_dca and (src != "dca" or not ymd_dash(buy_date) or not cost_order.can_backfill_dca(item)):
        raise HTTPException(status_code=409, detail="定投日期或卖出成本记录不完整，无法自动补记")
    if late and not scheduled_dca:
        raise HTTPException(status_code=409, detail="这笔买入早于已分摊成本的卖出，无法按现有成本补录，请核对持仓")
    old_shares = D(item.get("shares"))
    old_total_cost, total_why = holding_total_cost(item)
    if old_total_cost is None:
        raise HTTPException(status_code=409, detail=f"当前持仓总成本{total_why},已阻止买入")
    new_shares = old_shares + shares
    new_total_cost = old_total_cost + shares * cost_nav
    new_cost = new_total_cost / new_shares
    # ★ R25-P1#2:派生结果也要在 mutation 前守界 —— 输入各自合法不代表
    # 和/加权仍在界内(合法旧仓 1e15 再买 0.01 越上限;空仓按 nav=1e9、
    # fee_rate=1 买入 → 成本 2e9)。shares 含旧存量尾数,只校验不量化；
    # cost 是新加权均价,按写入契约量化。
    # 新持仓份额包含原有存量精度；只做存量域校验、不再量化，否则合法 legacy
    # 尾数会在任何一次买入时被静默舍掉(0.001 + 0.01 → 0.01)。
    new_shares_valid, why = stored_decimal(new_shares, "holding_shares")
    if new_shares_valid is None:
        raise HTTPException(status_code=400,
                            detail=f"买入后持仓份额{why}({new_shares}),已拒绝")
    # 单位成本是 4 位兼容投影；总成本才是 8 位资金真源。极小均价允许投影为 0。
    new_cost_q, why = contract_decimal(new_cost, "cost")
    if new_cost_q is None:
        raise HTTPException(status_code=400,
                            detail=f"买入后成本{why}({new_cost}),已拒绝")
    new_total_cost_q, why = contract_decimal(
        new_total_cost, "total_cost", preserve_nonzero=True,
    )
    if new_total_cost_q is None:
        raise HTTPException(status_code=400,
                            detail=f"买入后总成本{why}({new_total_cost}),已拒绝")
    item["shares"] = new_shares_valid
    item["total_cost"] = new_total_cost_q
    item["cost"] = new_cost_q
    entry = {"type": "buy", "date": buy_date, "shares": shares, "nav": nav, "fee_rate": fee_rate,
             "cost_seq": cost_order.next_sequence(item)}
    if hk_mutual.is_mutual(item.get("code")):
        entry["amount"] = new_total_cost_q - old_total_cost
    if src is not None:
        entry["src"] = src
    append_history(item, entry)
    if scheduled_dca:
        cost_order.finish_backfill(item, buy_date, late=late)
    return item


def _enqueue_pending_buy(item, amount, fee_rate, buy_date, *, src=None,
                         cutoff_mode=None, submitted_at=None):  # noqa: D401
    """v1.8.5:申购下单当天还没出净值 → 入 pending_buys 队列,等官净公布由 monitor 自动算份额落账。

    对称 sell 的 pending_sells,但有一处必然不对称:**不动 shares/cost** —— 买入此刻还没份额可加
    (sell 是立扣已持有份额,buy 没有对偶物可扣)。结算时 monitor._settle_pending_buys 复用
    _resolve_settle_nav 三档选 buy_date 当日官净，份额走 core.money.subscription_shares(申购费 HALF_UP 到分、
    份额 HALF_UP 到 0.01),再按 buy_fund 同口径加权 cost(成本 = 扣款总额 amount,含申购费)。

    fee_rate 入队时刻锁定(payload 显式 or DEFAULT_BUY_FEE_RATE),与卖出在 sell_fund 锁定赎回费率
    一致 —— settlement 推迟也不跳档。amount 是含申购费的扣款总额(与券商 App 输入口径一致)。
    """
    from core.config import DEFAULT_BUY_FEE_RATE
    amount, why = contract_decimal(amount, "amount")   # R24:量化后非零 + ≤1e9,入队即拒
    if amount is None:
        raise HTTPException(status_code=400, detail=f"申购金额{why}")
    require_usable_holding(item, "shares", "cost")  # R22:结算时要在这对基数上加权,入队即拒
    fee_rate = D(DEFAULT_BUY_FEE_RATE) if fee_rate is None else D(fee_rate)
    if fee_rate < 0 or fee_rate > 1:
        raise HTTPException(status_code=400, detail="申购费率必须在 [0, 1] 区间")
    entry = {
        "buy_amount": amount.quantize(PLACES_MONEY),
        "fee_rate": fee_rate,
        "buy_date": buy_date or str(today_bjt()),
        # 业务日期(buy_date)是目标净值日；submitted_at 单独记录真实录入时刻，
        # 供 UI 区分“何时下单”和“按哪天净值结算”。v1.12.26:调用方可传入出网前锁定的提交时刻，
        # 与 15:00 截止判定同一时刻(Review R1 P2)。
        "submitted_at": (submitted_at or now_bjt()).isoformat(timespec="seconds"),
        "retry_count": 0,
        "last_error": None,
        "cutoff_mode": cutoff_mode,
    }
    if src is not None:
        if src != BUY_ORIGIN_DCA_PREDICTION:
            raise ValueError(f"未知待结算买入来源:{src!r}")
        entry["src"] = src
    # ★ codex R6:守门要覆盖**结算侧下游会写的全部容器**,不只是本次要写的那个。
    #   _settle_pending_buys 结算成功要写 history、失败要归档进 failed_pending_buys;
    #   任一坏掉都会让结算拿到 ([], False) → 队列进得去、永远出不来(静默不结算)。
    #   实测漏检 history / failed_pending_buys 时请求被接受但结算恒 ([], False)。
    require_writable_containers(item, "pending_buys", "history", "failed_pending_buys")
    _require_checked_nav(item)
    if cost_order.crosses_cost(item, entry["buy_date"]):
        raise HTTPException(status_code=409, detail="申购日期早于已分摊成本的卖出，无法按现有成本补录，请核对持仓")
    funds_schema.checked(funds_schema.PendingBuy, entry, what="pending_buys 条目")   # T11 §3.4 c
    queue, _ = container_entries(item, "pending_buys")
    queue.append(entry)
    item["pending_buys"] = queue
    return entry


def resolve_sell_shares(item, payload):
    old_shares = D(item.get("shares"))
    require_positive(old_shares, "当前持仓份额")
    if payload.all:
        return old_shares, True
    if payload.percent is not None:
        percent = D(payload.percent)
        require_positive(percent, "卖出比例")
        if percent > _D_HUNDRED:
            raise HTTPException(status_code=400, detail="卖出比例须在 0~100 之间")
        if percent == _D_HUNDRED:
            return old_shares, True  # 与 all 完全一致，保留旧持仓的精细尾数。
        sell_shares = (old_shares * percent / _D_HUNDRED).quantize(PLACES_SHARES)
        # R24-P1#2:比例算出的份额量化后为 0(如 0.01 份卖 25%)→ 拒绝 —— 此前
        # 返回成功却生成 sell_shares=0.00 的 pending,当前份额一动不动(账实分叉)。
        if sell_shares <= 0:
            raise HTTPException(status_code=400, detail="卖出份额量化后为 0,持仓过小无法按此比例卖出")
        return sell_shares, False
    if payload.shares is None:
        raise HTTPException(status_code=400, detail="请提供卖出份额、比例或清仓标记")
    sell_shares = D(payload.shares)
    require_positive(sell_shares, "卖出份额")
    return sell_shares, abs(sell_shares - old_shares) < SHARES_EPSILON


def _resolve_redeem_fee_rate(item, payload, sell_date_str):
    """整笔按首笔买入日定档的**兜底**费率:payload 显式给则用,否则按 `_holding_days_until`(created 优先)
    的持有天数走通用档表 `default_redeem_fee_rate`。只在先进先出批次对不上时由 `_resolve_redeem_fee` 调用
    (依据 generic_first_buy)。"""
    explicit = getattr(payload, 'redeem_fee_rate', None)
    if explicit is not None:
        return D(explicit)
    days = _holding_days_until(item, sell_date_str)
    if days is None:
        # 数据畸形:created 字段缺失 / 日期非法 / 卖出日期非法,导致无法识别持仓天数。
        # default_redeem_fee_rate(None) 兜底为 0(保守不扣费),pnl 会偏高且无任何提示,
        # 容易让用户误信"长期持有免赎回费"。打 warning 让畸形可见,行为不变。
        logger.warning("赎回费率兜底为 0:基金 %s 持仓起始日缺失/非法 (created=%r, sell_date=%r)",
                       item.get("code"), item.get("created"), sell_date_str)
    return default_redeem_fee_rate(days)


_FIFO_TIMELINE_REASONS = frozenset({None, REASON_OPENING_SHARES_INFERRED, REASON_TRANSACTIONS_UNRECONCILED})


def _redeem_fifo_lots(item, facts=None):
    """卖出计费用的先进先出批次(当前持仓，最老在前);流水脏 / 对不上 → None(调用方回退首笔买入定档)。

    不另造口径：事件、排序与清仓点直接取 `_share_timeline`(与 pnl_data_warning、加权 LJJZ 同一份事件流，
    同日按写入顺序);对平分类与容差取 `core.portfolio_returns.build_share_timeline`(与收益日历 / 收益走势同一
    判定):隐含期初份额(opening_shares)在锚点日 min(created, 首笔流水) 补一个 opening 批次;流水多于现有份额时
    批次等比缩放，超过逐笔舍入(SHARES_RECONCILE_TOLERANCE × 流水笔数)标 approx_large;仍有卖出或份额找不到
    批次 → None。卖出路径不加载官方净值事实，build_share_timeline 不带份额折算 / 红利再投乘数(取到乘数的分类
    一律不认，回退首笔买入定档)。没有买入流水的持仓 = 锚点日的单一期初批次。
    """
    tl = _share_timeline(item, fifo_order=True)
    if tl is None or tl.cur <= 0:
        return None
    timeline = (facts or _ShareFacts(item)).timeline
    if (timeline.precision == PRECISION_UNAVAILABLE or timeline.reason not in _FIFO_TIMELINE_REASONS
            or not timeline.steps):
        return None
    anchor = timeline.steps[0][0]
    if tl.synthetic:
        return redeem_fee.single_lot(anchor, tl.cur)
    # 流水自洽时 events 已按此键稳定排序；不自洽(seed 为负)时 _share_timeline 提前返回未排序的 events,
    # 这里补上同一个稳定排序。
    events = [(date.fromisoformat(d), kind, sh)
              for d, kind, sh in sorted(tl.events, key=lambda e: ymd_sort_key(e[0]))]
    tolerance = SHARES_RECONCILE_TOLERANCE * max(1, len(events))
    return redeem_fee.replay_fifo_lots(
        events, current=tl.cur, tolerance=tolerance,
        opening_shares=timeline.opening_shares or _D_ZERO, anchor=anchor,
    )


def _resolve_redeem_fee(item, payload, sell_date_str, sell_shares, schedule):
    """卖出时锁定赎回费率与依据(`core.redeem_fee.RedeemFee`)。显式 `redeem_fee_rate` 原样采用；场内交易按 0;
    否则按本基金费率表(`schedule`,None = 取不到 → 逐批通用档)与先进先出批次加权；批次对不上时整笔按首笔
    买入日 + 通用档。锁定值存进 history / pending 条目，结算推迟也不跳档。"""
    explicit = getattr(payload, "redeem_fee_rate", None)
    lots = None
    if explicit is None and not (schedule is not None and schedule.exchange_traded):
        lots = _redeem_fifo_lots(item)
    try:
        sell_day = date.fromisoformat(str(sell_date_str))
    except (TypeError, ValueError):
        sell_day = None
    if hk_mutual.is_mutual(item.get("code")) and explicit is None:
        from core.valuation.regions import is_mutual_dealing_day

        def confirmed_session(day):
            value = is_mutual_dealing_day(day)
            if value is None:
                raise HTTPException(status_code=409, detail="两地日历未覆盖买入确认日，可改填渠道综合费率")
            return value

        def reject_fallback():
            raise HTTPException(status_code=409, detail="互认赎回批次无法核对，可改填渠道综合费率")

        # 费率表和确认日来自本次渠道输入。批次不全、日历未知时不回退到境内默认阶梯。
        if not schedule or not schedule.tiers or schedule.confirm_days is None:
            raise HTTPException(status_code=400, detail="互认基金赎回需填写综合费率或渠道阶梯")
        if not lots or lots.quality != redeem_fee.LOTS_EXACT:
            reject_fallback()
        result = redeem_fee.resolve_redeem_fee(
            explicit=None, schedule=schedule, lots=lots, sell_shares=sell_shares, sell_date=sell_day,
            first_buy_rate=reject_fallback, is_trading_day=confirmed_session,
        )
        if any(part.confirm_day is None or part.confirm_day > sell_day for part in result.parts):
            raise HTTPException(status_code=409, detail="赎回日早于这批份额的确认日，请核对确认周期")
        return replace(result, basis=redeem_fee.BASIS_CHANNEL_SCHEDULE_FIFO)
    return redeem_fee.resolve_redeem_fee(
        explicit=None if explicit is None else D(explicit),
        schedule=schedule, lots=lots, sell_shares=sell_shares, sell_date=sell_day,
        first_buy_rate=lambda: _resolve_redeem_fee_rate(item, payload, sell_date_str),
    )


def _validate_sell_date(payload, sell_date_str, today=None, *, mutual=False):
    """复核卖出成交日的未来语义。

    即时(nav 非空)只能落今天或过去；pending(nav 为空)允许未来，但未来只能是
    服务端交易日历从今天按 cutoff_mode 算出的目标。未带 cutoff_mode 的旧客户端
    兼容今天/下一交易日两个目标，仍不接受任意未来日期。`today` 为服务层出网前锁定的提交日期，缺省取当前日期。
    """
    try:
        sell_date = date.fromisoformat(str(sell_date_str))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="成交日期格式应为 YYYY-MM-DD") from exc
    today = today_bjt() if today is None else today
    if sell_date <= today:
        return
    if getattr(payload, "nav", None) is not None:
        raise HTTPException(status_code=400, detail="即时卖出日期不能晚于今天；未来成交日请留空净值，按待结算处理")

    # 延迟导入：web.services 包的 __init__ 会导入 fund_service，而 fund_service
    # 又导入本模块；放在运行时避免模块初始化环。
    from web.services.calendar_service import find_workday_payload

    mode = getattr(payload, "cutoff_mode", None)
    deltas = [0, 1] if mode is None else ([0] if mode == "before15" else [1])
    targets = {
        (find_workday_payload(str(today), delta, mutual=True) if mutual else find_workday_payload(str(today), delta))["date"]
        for delta in deltas
    }
    if str(sell_date) not in targets:
        mode_hint = "当前下单时段" if mode else "今天或下一交易日"
        raise HTTPException(status_code=400, detail=f"待结算成交日须为{mode_hint}按交易日历计算的目标日期")


def sell_fund(item, payload, *, schedule=None, submitted=None):
    """卖出(即时 / 待结算)。`schedule`:服务层在资金锁外取好的本基金赎回费率表(None = 未取或取不到，逐批按
    通用档);`submitted`:服务层出网前锁定的提交时刻，默认成交日、未来日校验的「今天」与 submitted_at 都按它算
    (缺省取当前时刻)。返回 `{"pending", "pnl", "fee"}`,`fee` 为锁定的 `core.redeem_fee.RedeemFee`。"""
    # v1.9.23 codex R5-P1:两条出路都会写容器(即时卖 → history;挂单 → pending_sells),
    # 预检放最前面,确保「改 shares 之前」就失败,不留半改状态。
    # ★ codex R6:守门必须覆盖**结算侧下游会写的全部容器**,不只是本次要写的那个。
    #   实测漏检 failed_pending 时:pending sell 请求被接受、shares 100→90、
    #   接口返回成功,但 monitor 结算拿到 ([], False) → **永远不结算**。
    #   份额已扣 + 永不落账 = 比 500 严重得多的静默不一致。
    require_writable_containers(item, "history", "pending_sells", "failed_pending")
    require_usable_holding(item, "shares", "cost")  # R22:脏基数拒绝扣减/清仓
    old_shares = D(item.get("shares"))
    old_cost = D(item.get("cost"))
    old_total_cost, total_why = holding_total_cost(item)
    if old_total_cost is None:
        raise HTTPException(status_code=409, detail=f"当前持仓总成本{total_why},已阻止卖出")
    sell_shares, is_clear = resolve_sell_shares(item, payload)
    if sell_shares > old_shares + SHARES_EPSILON:
        raise HTTPException(status_code=400, detail="卖出份额超过当前持仓")
    remain_shares = old_shares - sell_shares
    cleared_now = is_clear or abs(remain_shares) < SHARES_EPSILON
    allocated_raw = old_total_cost if cleared_now else (
        old_total_cost * sell_shares / old_shares
    )
    allocated_cost, allocated_why = contract_decimal(allocated_raw, "total_cost")
    if allocated_cost is None:
        raise HTTPException(status_code=400, detail=f"卖出分摊成本{allocated_why}")
    remaining_total_cost = _D_ZERO if cleared_now else old_total_cost - allocated_cost
    remaining_value = _D_ZERO
    if not cleared_now:
        # remainder 同样含存量尾数；量化会把真实余仓 0.001 写成 0.00。
        remaining_value, why = stored_decimal(remain_shares, "holding_shares")
        if remaining_value is None:
            raise HTTPException(status_code=400, detail=f"卖出后持仓份额{why}({remain_shares}),已拒绝")
    remaining_dividend = _remaining_cash_dividend(item, old_shares, remaining_value, cleared_now)
    allocated_cash = {}
    if hk_mutual.is_mutual(item.get("code")):
        recorded = recorded_cash_dividend(item)
        if isinstance(recorded, RecordedCashDividend):
            allocated_cash = {"allocated_dividend": recorded.amount - (remaining_dividend or _D_ZERO),
                              "allocated_dividend_date": recorded.as_of}
    # v1.6.51:原 v1.6.35 三层「全清必填 nav」守门已拆除 —— 全清 + 留空净值现入 pending_sells
    # (is_clear=True)等净值公布后由 monitor 自动结算,与部分卖出同路径。根因(结算无条件抹
    # cost 误伤后续加仓)已在 core/engine/monitor.py _settle_pending_sells 治本:仅当结算时
    # 当前 shares≈0 才抹 cost。cleared_now 仍用于下方即时清仓分支与 pending_entry 的 is_clear。
    today = submitted.date() if submitted is not None else today_bjt()
    sell_date = (payload.date or str(today)) if hasattr(payload, 'date') else str(today)
    _validate_sell_date(payload, sell_date, today=today, mutual=hk_mutual.is_mutual(item.get("code")))
    _require_checked_nav(item, sell_date if payload.nav is not None else None)
    if cost_order.crosses_cost(item, sell_date, selling=True):
        raise HTTPException(status_code=409, detail="这笔卖出早于已计入成本的买入，无法按当前均价补录，请核对持仓")
    cost_seq = cost_order.next_sequence(item)
    # 先进先出批次按卖出前的持仓重放，必须在任何 mutation 之前算
    fee = _resolve_redeem_fee(item, payload, sell_date, sell_shares, schedule)
    fee_rate = fee.fee_rate
    if payload.nav is not None:
        nav = D(payload.nav)
        require_positive(nav, "卖出净值")
        sell_amount = sell_shares * nav * (_D_ONE - fee_rate)
        pnl = (sell_amount - allocated_cost).quantize(PLACES_PNL)
        item["shares"] = remaining_value
        _set_total_cost(item, remaining_value, remaining_total_cost)
        _apply_remaining_cash_dividend(item, remaining_dividend)
        # v1.6.16(deep-audit HIGH):即时卖出**不再丢弃**未结算的 pending_sells。它们是已扣份额、
        # 待 T+1 结算的真实卖出,唯一的结算/PnL/history 落账发生在 _settle_pending_sells;旧代码
        # 在这里无条件 pop,会让这部分已实现盈亏永久丢失、history 永不写入(不可逆账目失真)。
        # 本笔即时卖出只动"当前持有份额"(old_shares 已扣除前序 pending),与队列里的 pending 卖出
        # 相互独立、各自结算;"卖光持有 + pending 非空"本就是 pending 全卖路径产生的既有正常状态。
        # 顺手把 legacy 单数 pending_sell 归并进 pending_sells(与下方 pending 路径口径一致),不丢数据。
        legacy_pending = item.pop("pending_sell", None)
        if legacy_pending:
            item.setdefault("pending_sells", []).insert(0, legacy_pending)
        append_history(item, {"type": "sell", "cost_seq": cost_seq, "date": sell_date, "shares": sell_shares, "nav": nav, "pnl": pnl,
                              "fee_rate": fee_rate, "fee_basis": fee.basis,
                              **allocated_cash,
                              **({"allocated_cost": allocated_cost} if hk_mutual.is_mutual(item.get("code")) else {})})
        return {"pending": False, "pnl": pnl, "fee": fee}
    # pending sell:把卖出时的 fee_rate / fee_basis 存进 entry,_settle_pending_sells 直接读用并把依据带进 history。
    # old_shares 仅作创建时刻快照(诊断用),settlement 不读;多次 pending 时各 entry 的
    # old_shares 自然反映各自创建时刻可用份额(已扣除前序 pending 的份额)。
    pending_entry = {
        "cost_seq": cost_seq,
        "sell_shares": sell_shares,
        "old_shares": old_shares,
        "old_cost": old_cost,
        "allocated_cost": allocated_cost,
        **allocated_cash,
        "sell_date": sell_date,
        "submitted_at": (submitted or now_bjt()).isoformat(timespec="seconds"),
        "is_clear": cleared_now,
        "fee_rate": fee_rate,
        "fee_basis": fee.basis,
        "cutoff_mode": getattr(payload, "cutoff_mode", None),
    }
    funds_schema.checked(funds_schema.PendingSell, pending_entry, what="pending_sells 条目")   # T11 §3.4 c
    pending_list, _ = container_entries(item, "pending_sells")   # 已由上游预检保证 ok
    if item.get("pending_sell"):
        pending_list.append(item.pop("pending_sell"))
    pending_list.append(pending_entry)
    item["pending_sells"] = pending_list
    item.pop("pending_sell", None)
    item["shares"] = remaining_value
    _set_total_cost(item, remaining_value, remaining_total_cost)
    _apply_remaining_cash_dividend(item, remaining_dividend)
    return {"pending": True, "pnl": None, "fee": fee}


_KEEP_CASH_DIVIDEND = object()


def _remaining_cash_dividend(item, old_shares, remaining_shares, cleared):
    """卖出后的已收现金分红(v1.12.59,任何 mutation 之前算):未填写 → 保持;清仓 → None(清除);
    部分卖出按剩余份额比例缩减(与总成本同为均摊口径，卖出前后收益率不变)。资料异常 → 409。"""
    recorded = recorded_cash_dividend(item)
    if recorded is None:
        return _KEEP_CASH_DIVIDEND
    if cleared:
        return None
    if recorded is CASH_DIVIDEND_INVALID:
        raise HTTPException(status_code=409,
                            detail="当前持仓的已收现金分红资料异常,已阻止卖出;请先在「调整」里重新填写")
    scaled, why = contract_decimal(recorded.amount * remaining_shares / old_shares, "cash_dividend")
    if scaled is None:
        raise HTTPException(status_code=400, detail=f"卖出后已收现金分红{why},已拒绝")
    return scaled


def _apply_remaining_cash_dividend(item, remaining):
    if remaining is _KEEP_CASH_DIVIDEND:
        return
    if remaining is None:
        item.pop(CASH_DIVIDEND_FIELD, None)
        item.pop(CASH_DIVIDEND_DATE_FIELD, None)
        return
    item[CASH_DIVIDEND_FIELD] = remaining


def invalidate_intraday_pnl_snapshot(code, store):
    """v1.6.17:持仓变动(买/卖/设仓)后清掉该基金的盘中预估收益冻结快照 intraday_pnl_snapshot。

    该快照冻结的是「变动前份额」下当日预估收益的**绝对值**(monitor 在 is_today_real==True 时写;
    daily_pnl_service 读到今日 snapshot 时直接当 est_pnl 用,不按当前份额重算)。它只在
    is_today_real==True 的 monitor run 才被覆盖 —— 官方净值公布后(is_today_real=False)做部分
    卖出 / 加仓,旧快照会让 /api/portfolio 继续按变动前份额展示「今日预估收益」(一个你已不再持有
    那么多份的金额)。清掉后该基金当天回落到 daily_pnl_service 的 live_row(本 cycle 实时,若
    is_today_real)或 missing(无估值)分支,诚实反映当前持仓。

    CACHE_LOCK 是 RLock,load_cache/save_cache 的「with CACHE_LOCK: load→mutate→save」事务模式
    可重入嵌套;**调用方须在 FUNDS_LOCK 之外调用**,避免 FUNDS_LOCK→CACHE_LOCK 嵌套(锁序风险)。
    无 snapshot 时不写盘(省一次 merge IO)。

    ★ v1.9.23 codex R9-P1#4:按 `matching_cache_keys` 找 slot,不是 `map.get(code)`。
    `code` 来自路由层 `_normalize_code`(已 strip),而 cache 的 key 是 `item["code"]`
    **原样值** —— 盘上写着 `" 005827 "` 的行,R8 之后 CRUD 能改到了,快照却清不掉:
    /api/portfolio 继续按变动前份额展示今日预估收益。规范化只做一半比不做更难查。
    """
    # v1.9.0:该快照已是用户私有字段(user_cache.json),按用户清;不碰全局 cache
    # (T57:store 必传,全局 cache 的 legacy 清理分支已收口)
    store = require_store(store)
    with store.lock:
        user_map = store.load_user_cache()
        dirty = False
        for key in matching_cache_keys(user_map, code):
            slot = user_map.get(key)
            if isinstance(slot, dict) and "intraday_pnl_snapshot" in slot:
                slot.pop("intraday_pnl_snapshot", None)
                if not slot:
                    user_map.pop(key, None)
                dirty = True
        if dirty:
            store.save_user_cache(user_map)


def _compute_pending_market(fund_list, cache):
    """v1.6.39:估算所有 fund 的 pending_sells 赎回中市值总额(汇总性副指标)。

    用途:配 build_positions_payload 返回的 pending_market 字段,前端 FundsSummaryBar
    显示「+ 赎回中市值 ¥XXX(N 笔)」副标签,补 v1.6.37 sell 立扣 shares 后用户跟养基宝/
    招商证券 APP 对账时"少了一块"的体感缺口。

    算法:对每个 fund 的 pending_sells 队列(兼容老字段 pending_sell 单值),
    sell_shares × 当前 actual NAV;缺 NAV 时退 old_cost(保守不计未实现 PnL,避免
    空缓存场景下整体 pending_market=0 漏报)。返回 Decimal,前端用 fmtMoney 格式化。

    ★ v1.9.44 第三批:队列归属与逐笔算式收口到 `core.pending_projection`
    (`active_sell_entries` / `official_nav_of` / `project_sell_amount`),不再各写一份。
    原语顺带把两处历史 500 面收成 fail-closed(`actual` 非 dict、乘法溢出),
    正常数据的数值逐字不变。
    """
    total = _D_ZERO
    for item in fund_list:
        entries = active_sell_entries(item)
        if not entries:
            continue
        nav_d = official_nav_of(cache, item.get("code"))
        for entry, _source_field in entries:
            _shares, amount, _basis, _invalid = project_sell_amount(entry, nav_d)
            if amount is not None:
                total += amount
    return total


def _compute_pending_count(fund_list) -> int:
    """v1.6.39-C2:统计所有 fund 的 pending 队列**实际条目数**。

    口径必须跟 _compute_pending_market 一致(逐条目累加 sell_shares × nav),
    界面笔数也按条目统计，同一只基金可以有多笔待确认的赎回。

    兼容 legacy pending_sell 单值(v0.5.x 时代曾用,与 pending_sells 并存时合计)。

    v1.6.39-C3 codex P2 fold:legacy pending_sell 也要 isinstance(dict) 检查,
    与 _compute_pending_market 一致(market 在循环里 isinstance 跳过非 dict,
    这里只 truthy 检查会让坏 legacy 值多计 1 但 market 不计 → count > 实际金额来源)。
    """
    # v1.9.23:与 _compute_pending_market 收口到同一原语(pending_sell_rows 已含
    # legacy 单值 + 条目 isinstance 过滤 + 容器非 list 时返回空),口径必然一致。
    # v1.9.44 第三批:原语搬到 `core.pending_projection.active_sell_entries`(集合与
    # `pending_sell_rows` 逐条等价,只多带一个来源字段名),与明细接口同源。
    return sum(len(active_sell_entries(item)) for item in fund_list)


def _debited_buys(item):
    """互认定投尚未核对的计划保留在交易明细，不能把计划金额当已扣款计入在途。"""
    entries = active_buy_entries(item)
    if not entries or not hk_mutual.is_mutual(item.get("code")):
        return entries, 0
    debited = [pair for pair in entries if not mutual_trades.needs_debit_check(pair[0])]
    return debited, len(entries) - len(debited)


def _compute_pending_buy_market(fund_list):
    """v1.8.5:申购在途总额 = Σ pending_buys.buy_amount(含申购费的扣款总额)。

    对称 _compute_pending_market(赎回中市值),但买入侧直接累加扣款金额 —— 份额此刻未知
    (要等官净结算才算出),没有 NAV 可乘,扣款总额就是「钱已离开账户、在途申购」的真实口径。
    遍历 fund_list 全集(非 positions)——pending buy 落在 0 份额自选基金上时 positions 会跳过该行,
    但这块在途资金仍要在汇总条体现,故从 fund_list 直读。返回 Decimal。
    """
    total = _D_ZERO
    for item in fund_list:
        # v1.9.23:容器非 list 时裸迭代会抛(dict → 迭代出 key 字符串;int → TypeError)
        # v1.9.44 第三批:逐笔算式收口到 `core.pending_projection.project_buy_amount`。
        for entry, _source_field in _debited_buys(item)[0]:
            amount, _basis, _invalid = project_buy_amount(entry)
            if amount is not None:
                total += amount
    return total


def _compute_failed_pending(fund_list, cache) -> dict:
    """v1.15.3(11-10 审查 P2):自动结算失败、等人工处理的在途单列汇总(不进正常在途)。

    卖出(`failed_pending`)份额已扣,金额口径同赎回中市值(sell_shares × 官净,缺官净退 old_cost);
    买入(`failed_pending_buys`)钱已扣,金额 = 扣款总额。金额算不出的条目只计笔数(与正常在途同口径)。"""
    count = 0
    total = _D_ZERO
    for item in fund_list:
        sells = failed_sell_entries(item)
        buys = failed_buy_entries(item)
        if not sells and not buys:
            continue
        count += len(sells) + len(buys)
        nav_d = official_nav_of(cache, item.get("code")) if sells else None
        for entry, _source_field in sells:
            _shares, amount, _basis, _invalid = project_sell_amount(entry, nav_d)
            if amount is not None:
                total += amount
        for entry, _source_field in buys:
            amount, _basis, _invalid = project_buy_amount(entry)
            if amount is not None:
                total += amount
    return {"failed_pending_count": count, "failed_pending_market": total}


def _compute_pending_buy_count(fund_list) -> int:
    """v1.8.5:申购在途笔数(口径同 _compute_pending_buy_market,逐条目计)。"""
    # v1.9.23:与 _compute_pending_buy_market 同一原语,口径必然一致。
    return sum(len(_debited_buys(item)[0]) for item in fund_list)


def _row_pending_fields(item) -> dict:
    """v1.10.17(T52):单只基金行的在途字段,/api/funds 与 /api/portfolio positions 同源。

    - ``pending``:待结算赎回 **或** 待结算申购任一非空(此前只看赎回,pending_buys 入队的
      基金在行上看不出在途;零份额自选基金尤其如此 —— 汇总条有「申购在途 ¥X」却找不到是哪只)。
    - ``pending_sell_count`` / ``pending_buy_count``:逐条目计,口径 = 汇总 pending_count /
      pending_buy_count(含 legacy 单值卖出);
    - ``pending_buy_amount``:该基金 Σ 扣款金额(Decimal,口径 = 汇总 pending_buy_market),
      金额不可解析的条目只计笔数不计金额,与汇总一致。
    不造零份额虚拟持仓行:零份额基金仍以 /api/funds 行(自选)可见,前端按这些字段挂「申购在途」。
    """
    sell_rows = pending_sell_rows(item)
    buy_entries, unchecked = _debited_buys(item)
    amount = _D_ZERO
    for entry, _source_field in buy_entries:
        parsed, _basis, _invalid = project_buy_amount(entry)
        if parsed is not None:
            amount += parsed
    return {
        "pending": bool(sell_rows) or bool(buy_entries),
        "pending_sell_count": len(sell_rows),
        "pending_buy_count": len(buy_entries),
        **({"mutual_unchecked_count": unchecked} if unchecked else {}),
        "pending_buy_amount": amount,
        # v1.15.3(Review R1):结算失败、等人工处理的在途笔数(不进 pending,删除基金确认框要写明)
        "failed_pending_count": len(failed_sell_entries(item)) + len(failed_buy_entries(item)),
    }


def build_positions_payload(monitor_data, store):
    """一次持仓投影仅复制相关 entry，作用域自动恢复不影响其他账户。

    `monitor_data["fund_list"]` 是加载边界校验过的读取视图(`FundTable.views`,过渡期为逐位相同的
    `sanitize_fund_list` 结果):code 直接取自视图,不再逐行跑行级判据(v1.12.20 T11 第②组)。"""
    codes = tuple(sorted(funds_schema.view_codes(monitor_data.get("fund_list", []))))
    with config.cache_read_scope(codes):
        return _build_positions_payload(monitor_data, store)


def project_positions(monitor_data, store, *, cache=None, nav_log_view=None):
    """零网络持仓投影(v1.13.0 首页永不重建 阶段 A)。

    与 `build_positions_payload` 同一实现,只是在 `cache_only` 闸内运行:买入日 LJJZ / 分红记录任一本地
    缺失即抛 `cache_only.CacheOnlyMiss`,由调用方放弃本次覆盖、等下一次完整周期把 aux 抓齐后基底刷新自愈。
    不触网、不取 CACHE_LOCK、不写 user_cache。
    `cache`(Review R1-P1):状态机传入的**已含用户私有字段与本拍留样**(intraday 快照)的缓存副本 —— 直接投影,
    不再从盘上叠加 user_cache(那会把本拍刷新的今日预估盖回旧快照),估值行、持仓行、汇总消费同一份缓存;
    `nav_log_view`:基底捕获的入账账本视图,与估值行同一事实版本。两者缺省时与 cache-only 路径逐字相同。
    """
    from web import cache_only
    data = dict(monitor_data)
    if cache is not None:
        data["_cache_ready"] = cache
    if nav_log_view is not None:
        data["_nav_log_view"] = nav_log_view
    with cache_only.cache_only_reads():
        return build_positions_payload(data, store)


def _build_positions_payload(monitor_data, store):
    # 同 build_funds_payload：LJJZ / 分红记录网络预取和纯投影在锁外，锁内只 load→merge→save。
    fund_list = monitor_data.get("fund_list", [])
    from web import cache_only
    # v1.13.0 阶段 A:状态机已给出就绪副本(含用户私有字段与本拍留样)时直接用它,不再叠加盘上 user_cache。
    ready = monitor_data.get("_cache_ready") if cache_only.enabled() else None
    source = monitor_data.get("_cache_view")
    prepared = _take_positions_copy(store, fund_list, source)
    overlaid = ready if ready is not None else _overlaid_cache(store, _view=source, _prepared=prepared)
    if cache_only.enabled():
        if next(_iter_missing_buy_ljjz(fund_list, overlaid), None) is not None:
            raise cache_only.CacheOnlyMiss("加权 LJJZ 本地缓存未完整")
        if _collect_div_events_need(fund_list, overlaid):
            raise cache_only.CacheOnlyMiss("分红记录本地缓存未完整")
        cache = overlaid
    else:
        nav_need = _collect_ljjz_need(fund_list, overlaid)
        fetched = _fetch_ljjz_network(nav_need)
        div_need = _collect_div_events_need(fund_list, overlaid, fetched)
        fetched_events = _fetch_div_events_network(div_need)
        # 取数有缺口时，即使上游此次返回空，也让下一次按原流程重读和重试。
        remember = source if _PAGE_POSITIONS.get() == () and not nav_need and not div_need else None
        started = time.perf_counter()
        with CACHE_LOCK:
            record_stage("positions_cache_lock_wait", stage_elapsed_ms(started))
            with stage("positions_cache_lock_hold"):
                cache = _prefetch_buy_ljjz_locked(fund_list, fetched, store=store, _view=overlaid,
                                                  fetched_events=fetched_events, _remember_source=remember)
    with stage("positions_project"):
        return _build_positions_from_cache(cache, fund_list, monitor_data)


def _build_positions_from_cache(cache, fund_list, monitor_data):
    # v1.6.15:延迟 import 断循环依赖 —— daily_pnl_service 在 web.services 包内,顶层 import 它会触发包
    # __init__ → fund_service → 回头 import fund_ops,令"先 import fund_ops"的入口(scripts/dca_reconcile.py)
    # 撞 partially-initialized circular import。挪到运行时:此刻 services 包已由正常入口加载完,无环。
    from core import nav_confirm_log
    from core.valuation import nav_alignment
    from web.services.daily_pnl_service import (
        _aggregate_preview_daily_pnl,
        _aggregate_summary_daily_pnl,
        _build_cleared_today_virtual_position,
        _compute_position_daily_pnl,
        _with_partial_sell_adjustments,
        compute_booked_daily_pnl, echo_valuation_override, hk_open_day, without_stale_quote,
    )
    results = monitor_data.get("results", [])
    # v1.9.15:整个 portfolio payload 只取一次时钟。同一个 aware datetime 同时
    # 决定北京业务日、最近已收盘美股 session 和 preview_as_of，避免
    # 请求恰跨北京零点/美东 16:00 时行与汇总各用一只钟。
    payload_now_bjt = now_bjt()
    _payload_now_et = payload_now_bjt.astimezone(ZoneInfo("America/New_York"))
    closed_us_session = nav_alignment.last_closed_us_session(_payload_now_et)
    # 海外累计版:在途 session 与已收盘 session 取自同一只钟(两者互斥),一起穿透到行 /
    # 汇总 / 卖出支路;北京零点后当日收益含在途、晚间只到已收盘的切换在 daily_pnl_service 内判。
    inflight_us_session = nav_alignment.us_session_in_progress(_payload_now_et)


    # v0.5.47: 透出 is_today_real,持仓 tab 对 stale 行(官方/均值 fallback)做与 monitor 一致的剔除 —
    # 否则 sc-pos 卡(读 state.totalEstRate, real-only)跟 positions 表 summary 行(本地算 all-held)
    # 数字对不上。默认 True 是为了老缓存兜底(results 里没有该基金),正常情况后端总会显式给出。
    # v1.5.0:row_map per code 给 _compute_position_daily_pnl 用(同 results 列表,索引化省 O(n²))
    today_ymd, now_hhmmss = payload_now_bjt.strftime("%Y%m%d"), payload_now_bjt.strftime("%H%M%S")
    market_times = monitor_data.get("market_times")
    row_map = {r.get("code"): without_stale_quote(r, today_ymd, now_hhmmss, cache.get(r.get("code")), market_times)
               for r in results if r.get("code")}
    real_map = {code: r.get("is_today_real", True) for code, r in row_map.items()}
    est_rate_map = {
        code: (None if r.get("official_rate_unusable") else r.get("est_rate")) for code, r in row_map.items()
    }
    for code in funds_schema.view_codes(fund_list) - row_map.keys():
        # 引擎这轮没给出这只:只带上「指数断行情」的判断，旧快照才不会顶成实时
        if unlisted := without_stale_quote({}, today_ymd, now_hhmmss, cache.get(code), market_times):
            row_map[code] = unlisted
    # 顶层一次性预算加权 LJJZ/DWJZ,与 build_funds_payload 同口径
    nav_index = {item["code"]: _weighted_buy_navs_details(item, cache) for item in fund_list}
    positions = []
    for item in fund_list:
        shares = D(item.get("shares"))
        cost_price = D(item.get("cost"))
        if shares <= 0:


            virtual = _build_cleared_today_virtual_position(item, cache, row_map, today_ymd,
                                                            closed_session=closed_us_session,
                                                            inflight_session=inflight_us_session,
                                                            payload_now=payload_now_bjt)
            if virtual is not None:
                # final_consistency P3-4(v1.10.17):行级在途四字段与 §3.1 / 主路径同一 helper ——
                # 虚拟行 builder 里的 `pending` 仍是旧「只看赎回」口径,且缺三个计数(builder 在
                # daily_pnl_service,反向 import 本模块会成环,故在调用点摊入)。
                virtual["holding_pnl_amount"] = None
                virtual.update(_row_pending_fields(item))
                virtual.update(_mutual_row_fields(item.get("code"), cache))
                positions.append(virtual)
            continue
        code = item["code"]
        # 参考价与估值行同源，不能从计算缓存里换回撤回价。无价时仍保留持仓和份额。
        monitor_row = row_map.get(code, {})
        reference = monitor_row.get("nav_reference_status")
        source_entry = monitor_row if reference else cache_schema.entry_of(cache, code)
        act = hk_mutual.verified_actual(code, source_entry.get("actual"))
        if not act and not reference:
            continue
        nav = D(act["nav"]) if act else None
        market_val = shares * nav if nav is not None else None
        total_cost, _total_why = holding_total_cost(item)
        if total_cost is None:
            total_cost = _D_ZERO
        effective_cost = total_cost / shares if total_cost > 0 else _D_ZERO
        holding = _calc_holding_pnl(
            None if reference == "withdrawn" else nav, effective_cost, act, item, cache, nav_index.get(item["code"]),
        )
        pnl_rate = holding.rate
        # 展示域口径同 normalize_fund:monitor 没给 est_rate 时回退 actual.rate,两者都缺
        # 就透 None(前端渲染「—」),不再兜底 0.0 冒充平盘。act.get 的默认值也必须是 None,
        # 否则「缺 rate」又被 0 顶回去。
        rate_fallback = _official_display_rate(act)
        est_rate_val = est_rate_map.get(item["code"], rate_fallback)
        if reference:
            est_rate_val = None
        elif hk_mutual.is_mutual(code):
            # 持仓导出和估值列使用同一场次与截止时刻，休市占位不能盖住最新估算。
            if hk_mutual.daily_excluded(cache.get(code), code):
                est_rate_val = rate_fallback
                real_map[code] = False
            elif code in row_map:
                echo = echo_valuation_override(cache.get(code), row_map[code], today_ymd, code=code,
                                               closed_session=closed_us_session,
                                               inflight_session=inflight_us_session, payload_now=payload_now_bjt)
                if echo and (not row_map[code].get("official_rate_unusable") or echo.get("est_source") != "官方"):
                    est_rate_val = echo.get("est_rate")
                    real_map[code] = False
        est_rate = optional_finite_float(est_rate_val)
        # R27-P2#1:entry 已守门但 strategy 本身仍可能非 dict → 一路传到
        # core.tags.classify_fund 的 `strategy.get("algo_id")` 抛 AttributeError。
        # strategy_of 返回空 dict,而 classify_fund 里 `if strategy and ...` 对
        # {} 与 None 同为假,标签结果逐字不变。
        strat = cache_schema.strategy_of(cache, item["code"])
        tags = merged_tags(item, strategy=strat)
        facts = _ShareFacts(item)
        period = _holding_period(item, facts)
        pos = {"code": item["code"], "name": item["name"], "shares": shares, "cost": cost_price, "nav": nav, "market_val": market_val, "total_cost": total_cost, "pnl_rate": pnl_rate, "pnl_method": holding.method, "pnl_fallback_reason": holding.fallback_reason, **_cash_dividend_fields(item, holding), "est_rate": est_rate, "holding_days": period.days, "holding_days_approx": period.approx, "is_today_real": real_map.get(item["code"], not hk_open_day(None, today_ymd, cache.get(code) or {})), **_row_pending_fields(item), **_holding_data_fields(item, facts), "tags": tags}
        # v1.5.0:加 11 个 daily pnl 字段(estimated/official/error + meta + confidence/reason)
        pos["holding_pnl_amount"] = holding.amount(nav, shares, total_cost)
        pos.update(_mutual_row_fields(code, cache))
        pos.update(_compute_position_daily_pnl(
            item["code"], cache, row_map.get(item["code"]), today_ymd,
            shares, nav, market_val, total_cost, name=item["name"],
            closed_session=closed_us_session, inflight_session=inflight_us_session,
            item=item, payload_now=payload_now_bjt,
        ))
        positions.append(pos)
    # 无价行仍展示份额和单只成本；组合市值和成本合计只覆盖同一批已计价持仓。
    priced = [item for item in positions if item["market_val"] is not None]
    total_market = sum((item["market_val"] for item in priced), _D_ZERO)
    total_cost_agg = sum((item["total_cost"] for item in priced), _D_ZERO)
    # v1.6.39:pending 赎回中市值估算 — v1.6.37 sell 立扣 shares 后,pending_sells 这块不再
    # 进 total_market,但用户从养基宝/招商证券 APP 对账时仍能看到那部分(基金公司
    # T+2 才正式扣减,前端口径未改)。这里加一个**汇总性副指标**让 cockpit UI 能展示
    # 完整账户视图(主市值 + 赎回中市值 = 账户总额),不改 total_market 主口径(继续按
    # "当前承受市场风险的钱"算)。算法:sell_shares × 当前 actual NAV;缺 NAV 时用
    # old_cost 兜底(保守不计未实现 PnL,避免空缓存场景下整体漏报)。
    pending_market = _compute_pending_market(fund_list, cache)
    # v1.6.39-C2 codex P2 fold:pending_count 算 pending_sells 队列**实际条目数**
    # (一只基金可能有多笔 pending,_compute_pending_market 已按条目逐笔累加 sell_shares×nav,
    # count 也要对齐,否则前端「N 笔」对不上金额来源)。兼容 legacy 单值 pending_sell。
    pending_count = _compute_pending_count(fund_list)
    # v1.8.5:申购在途(对称赎回中市值)—— pending_buys 入队不动 shares/cost,这块在途资金
    # 不在 total_market 里,但用户从券商 App 看「钱已扣、份额未确认」仍要可见。逐笔累加扣款总额。
    pending_buy_market = _compute_pending_buy_market(fund_list)
    pending_buy_count = _compute_pending_buy_count(fund_list)
    failed_pending = _compute_failed_pending(fund_list, cache)
    for item in positions:
        # weight_pct 是派生展示字段，保持 float
        if item["market_val"] is None:
            item["weight_pct"] = None
        else:
            item["weight_pct"] = (safe_finite(item["market_val"] / total_market * _D_HUNDRED) or 0.0) if total_market > 0 else 0.0


    # unavailable 的 0 是旧客户端兼容值。收益分子分母只用同一批可算的持仓，
    # 不能改组合总成本。今日预估分母另排除仅单价持仓。
    confirmed = [p for p in positions if not p.get("cleared_today")
                 and p.get("pnl_method") != PNL_METHOD_UNAVAILABLE
                 and p.get("pnl_rate") is not None and p["total_cost"] > 0]
    holding_pnl_cost = sum((p["total_cost"] for p in confirmed), _D_ZERO)
    # 显示金额逐只舍入后再合计。收益率继续按原来的未舍入收益率加权。
    with localcontext() as ctx:
        ctx.prec = 80
        holding_pnl_amount = holding_pnl_amount_text(
            sum((Decimal(p["holding_pnl_amount"]) for p in confirmed), _D_ZERO)
        ) if confirmed else None
    weighted = sum((D(p["pnl_rate"]) * p["total_cost"] for p in confirmed), _D_ZERO)
    total_rate = safe_finite(weighted / holding_pnl_cost) if holding_pnl_cost > 0 else None
    # 在任何汇总前显式生成补齐部分卖出当日收益的持仓副本。两个聚合器随后只读同一批行，
    # 避免调用顺序决定是否双计，也让行、市场卡、legacy summary 与 preview summary 对平。
    # v1.12.34:payload_now 同一只钟穿透,当日快照 live/locked 在行与卖出补差两处一致。
    # 只有单价或参照指数未核实的互认份额不参与今日收益、入账和它们的成本分母；其余照常参与。
    excluded_codes = {
        f.get("code") for f in fund_list
        if hk_mutual.daily_excluded(cache_schema.entry_of(cache, f.get("code")), f.get("code"))
    }
    daily_funds = [f for f in fund_list if f.get("code") not in excluded_codes]
    positions = _with_partial_sell_adjustments(
        positions, daily_funds, cache, today_ymd, row_map=row_map,
        closed_session=closed_us_session, inflight_session=inflight_us_session,
        payload_now=payload_now_bjt,
    )
    # v1.5.0:组合 summary 加 6 个 daily pnl 字段(estimated/official/error + 3 个 _pct);
    # 非 None 贡献求和(部分持仓缺估值时仍给出"已知部分"的小计,前端能识别 partial 状态)。
    # v1.6.56:fund_list 仍用于校验当前持仓覆盖完整性；卖出浮动已在上方逐行补齐。
    daily_positions = [p for p in positions if p.get("code") not in excluded_codes]
    # 无价行仍计入缺失只数，收益率分母只取已计价且参与今日收益的持仓。
    daily_cost = sum((p["total_cost"] for p in daily_positions if p["market_val"] is not None), _D_ZERO)
    pnl_summary = _aggregate_summary_daily_pnl(
        daily_positions, daily_cost,
        fund_list=daily_funds, cache=cache, today_ymd=today_ymd, row_map=row_map,
        closed_session=closed_us_session, partial_sell_adjusted=True,
        inflight_session=inflight_us_session, payload_now=payload_now_bjt,
    )
    preview_summary = _aggregate_preview_daily_pnl(
        daily_positions, daily_cost,
        fund_list=daily_funds, cache=cache, today_ymd=today_ymd, row_map=row_map,
        closed_session=closed_us_session, partial_sell_adjusted=True,
        inflight_session=inflight_us_session, payload_now=payload_now_bjt,
    )


    today_dash = payload_now_bjt.strftime("%Y-%m-%d")
    nav_log = monitor_data.get("_nav_log_view")
    if nav_log is None:
        nav_path = nav_confirm_log.log_file_path()
        nav_before = dashboard_identity.file_identity(nav_path)
        nav_log = nav_confirm_log.load_log_view(tuple(sorted(funds_schema.view_codes(fund_list))))
        if nav_before != dashboard_identity.file_identity(nav_path):
            reject_projection_proof()
        record_projection_read("nav", nav_before, lambda: dashboard_identity.file_identity(nav_path))
    booked = compute_booked_daily_pnl(daily_funds, nav_log, today_dash)
    booked_total = sum((v["amount"] for v in booked["per_code"].values()), _D_ZERO)
    # 自动更新节奏只增加一份入账日预览；不改原行情预览、估值留样或官方收益。
    from core import disclosure_timing
    booking_preview = None
    if disclosure_timing.mode() == "auto":
        from web import cache_only
        from web.services.disclosure_preview_service import build_preview
        codes = tuple(sorted(funds_schema.view_codes(fund_list)))
        timing_snapshot = monitor_data.get("_disclosure_profiles") if cache_only.enabled() else None
        if timing_snapshot is None:
            # 稳定化投影可能来自监控槽的浅拷贝；分类文件可只读补齐，无网络或写盘。
            identity = disclosure_timing.file_identities(codes)
            profiles = disclosure_timing.read_profiles(codes, payload_now_bjt.date())
            if disclosure_timing.file_identities(codes) != identity:
                reject_projection_proof()
            timing_snapshot = {"identity": identity, "profiles": profiles}
            monitor_data["_disclosure_profiles"] = timing_snapshot
        record_projection_read(
            "disclosure_timing", timing_snapshot["identity"],
            lambda: disclosure_timing.file_identities(codes),
        )
        booking_preview = build_preview(
            daily_funds, daily_positions, cache, row_map, booked, nav_log,
            timing_snapshot["profiles"], payload_now_bjt, closed_us_session, daily_cost,
        )
    # codex round-7 P2:冷启动(booked_date=None)时**不给行挂 booked 字段** —— 前端
    # computeStat/compact 用「字段是否存在」判 booked 模式,挂了 null 会把卡片切到
    # booked 显示 `--`,而不是像头条一样回落旧口径。有入账日才挂,冷启动全链回落。
    if booked["booked_date"]:
        for item in daily_positions:
            b = booked["per_code"].get(item["code"])
            item["booked_daily_pnl"] = safe_finite(b["amount"]) if b else None
            item["booked_nav_dates"] = b["nav_dates"] if b else None
    # codex round-5 P2:披露前已清仓(非当日)的入账没有 position 行，逐行无法解释
    # booked 总额里的这块差额 → 单独透出 booked_cleared_pnl。v1.9.15 起它作为
    # 带 booked_date 的副位说明，不把已不在组合里的钱硬塞进某张市场卡。
    position_codes = {p["code"] for p in positions}
    booked_cleared = sum((v["amount"] for c, v in booked["per_code"].items()
                          if c not in position_codes), _D_ZERO)
    return {
        "positions": positions, "total_market": total_market,
        "total_cost": total_cost_agg, "total_rate": total_rate, "daily_cost": daily_cost,
        "holding_pnl_cost": holding_pnl_cost, "holding_pnl_count": len(confirmed),
        "holding_pnl_amount": holding_pnl_amount,
        # v1.6.39:pending 赎回中市值 + 笔数,前端 FundsSummaryBar 副标签用。
        "pending_market": pending_market, "pending_count": pending_count,
        # v1.8.5:申购在途总额 + 笔数(对称赎回中市值),前端 FundsSummaryBar 副标签用。
        "pending_buy_market": pending_buy_market, "pending_buy_count": pending_buy_count,
        # v1.15.3:自动结算失败、等人工处理的在途(单列,不混进上面两组正常在途)。
        **failed_pending,
        **pnl_summary,
        **preview_summary,
        "preview_as_of": payload_now_bjt.isoformat(timespec="seconds"),
        "booked_daily_pnl": safe_finite(booked_total) if booked["booked_date"] else None,
        "booked_daily_pnl_pct": (safe_finite(booked_total / daily_cost * _D_HUNDRED)
                                 if booked["booked_date"] and daily_cost > 0 else None),
        **({"booking_preview": booking_preview} if booking_preview is not None else {}),
        "booked_date": booked["booked_date"],
        "booked_count": booked["booked_count"],
        "booked_missing_count": booked["booked_missing_count"],
        "booked_cleared_pnl": (safe_finite(booked_cleared)
                               if booked["booked_date"] and booked_cleared != 0 else None),
    }
