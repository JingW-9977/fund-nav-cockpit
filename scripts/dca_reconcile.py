#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'定投自动对账:只记账外部定投,不执行真实扣款 / 下单 / 提醒。'
import argparse
import bisect
import copy
import logging
import sys
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path

# scripts/ 不在默认 sys.path,跑 `python scripts/dca_reconcile.py` 时 project root 不自动加,
# 先把它插进 sys.path[0] 才能 from core/web import(其余 scripts/*.py 同模式)。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import anchor_overrides, config, cost_order, dca_plan, dca_records, hk_mutual, purchase_fee, quant_cache_store  # noqa: E402
from core import mutual_trades  # noqa: E402
from core.config import DEFAULT_BUY_FEE_RATE  # noqa: E402
from core.migrate_multi_user import ensure_multi_user_layout  # noqa: E402
from core.user_store import iter_user_stores  # noqa: E402
from core.data import FETCHER  # noqa: E402
from core.fund_sanitizer import (  # noqa: E402
    FIELD_HISTORY,
    addressable_codes,
    addressable_rows,
    canonical_code,
    container_entries,
    display_name_or_code,
    history_rows,
)
from core.timeutil import parse_ymd, today_bjt  # noqa: E402
from core.money import stored_decimal, subscription_shares  # noqa: E402
from core.pending_projection import BUY_ORIGIN_DCA_PREDICTION  # noqa: E402
from web.decimal_utils import D  # noqa: E402
from core.funds_schema import SchemaWriteError  # noqa: E402
from web.fund_ops import _enqueue_pending_buy, append_history, buy_fund  # noqa: E402
from core.trading_calendar import is_trading_day  # noqa: E402
from core.valuation import overnight_identity, product_names  # noqa: E402

# 防御性统一 UTF-8 输出(最初为 Win11 GBK 终端而加):UTF-8 环境下为 no-op,非 UTF-8 locale 下防中文输出报错。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

logger = logging.getLogger("dca_reconcile")


class _FundRollback(Exception):
    """逐只隔离:这只基金本轮放弃,行恢复原样(原因已记)。"""

_FEE = D(str(DEFAULT_BUY_FEE_RATE))
_D_ZERO = D("0")
# 境内首跑锚定:回看窗口(天),只为找到"最新净值日"作为 forward-only 起点,不回填。
_ANCHOR_LOOKBACK_DAYS = 15


def _has_buy_history(item) -> bool:
    """history 里是否已有 buy 条目(决定 _collect_buy_dates 走 history 还是 created 兜底)。

    v1.9.23 R5 codex 第三轮:`item.get("history", [])` 裸迭代挡不住磁盘上的任意 JSON 类型 ——
    history 是 dict 时迭代出的是 **key 字符串**(`h.get` → AttributeError)、是 int 时直接
    TypeError。改走真源 `history_rows`(只认 list 容器里的 dict 条目,恒返回 list、永不抛)。
    容器非法的行由 `_process_user` 的 fail-closed 闸提前跳过(见那里的注释),本函数
    对这类行返回 False 只是防御纵深,不会因此误判「无买入 history」去注入期初买入。
    """
    return any(h.get("type") == "buy" for h in history_rows(item))


def _usable_fund_name(item):
    """返回可用于市场推断的原始基金名；非字符串 / 空白返回 None。"""
    name = item.get("name")
    return name if isinstance(name, str) and name.strip() else None


def _is_overnight_fund(item, anchor=None) -> bool:
    """海外隔夜市场判据(DCA 专用**安全版**)—— 计划层与执行层两处分流的**唯一**判据。

    `regions.is_overnight_market` 是估值热路径原语,入参恒是净化过的 str,故对脏 name
    不设防;而 DCA 直接消费磁盘原值(`addressable_rows` 明确**保留** REASON_BAD_NAME 行,
    「缺 name 只是展示问题,不该阻断写入链」),两者一接就出事(codex round-4 P1,实测):
      · `name=123` → `"纳" in 123` 抛 **TypeError**。这个判据原先落在 `_process_user` 的
        行级 try **之外**,异常一路冒到 `main`,**整个用户**其余基金的定投镜像全停;
      · `name={"全球": "脏值"}` → `in` 落到 **key 匹配** → 误判隔夜市场 → 实测直接生成
        07-28/07-29 两笔 pending,`invalid=None`,无人告警。

    脏 name 在**已有游标**时回落境内口径。两条口径不对称,默认值必须挑安全的那条:海外是
    **预判**(入队即必然结算,那天没扣款就凭空造一笔买入),境内是**事后确认**
    (最坏只延迟、绝不预判)。拿不准的名字不配拿到"预判"这份信任。
    但**首跑不能套用境内的滞后官净锚点**:若它实际是 QDII,今天启用却锚到两天前,
    下一轮会把启用前的日期补成买入,破坏 forward-only。故无游标 + 脏 name 由
    `compute_planned` 直接锚到今天,既不预判、也不回填。
    本函数**恒不抛**,故放在行级 try 内外都安全。脏 name 本身由读取链的限频告警
    (REASON_BAD_NAME)报,不在这里二次告警。有效锚与逐只美股净值日配置由
    overnight_identity 统一判定；真 us 锚和显式配置优先于已核境内产品例外。
    """
    name = _usable_fund_name(item)
    code = canonical_code(item)
    # v1.15.3(11-10 审查 P2):展示名可用时,身份按权威产品名判(用户改名不切换预判 / 事后镜像)。
    return bool(name and overnight_identity.classify(
        product_names.identity_name(code, name), anchor, code) == overnight_identity.OVERNIGHT)


def _effective_anchors(items):
    """读取本轮 DCA 基金有效锚；覆盖优先，文件缺失可回退、损坏则拒绝记账。

    funds 行不再存 strategy。量化缓存 v6 的分片原件按代码读取，不调用会写锁文件的
    业务缓存 loader；覆盖表沿用 monitor 的校验和规范身份语义(读取时取得跨进程锁，
    首次可能创建 .lock 文件，不修改覆盖真源)。文件缺失可按身份判据回退；损坏则
    整个用户本轮拒绝记账，防止隐藏真实 US 锚后制造错误买入。
    """
    raw_codes = addressable_codes(items)
    # quant cache 沿用磁盘原 code 作 key；规范身份补查只用于兼容已归一的槽。
    codes = tuple(dict.fromkeys(
        [*raw_codes, *(canonical_code(item) for item in items)]))
    try:
        cache = quant_cache_store.read_cache_at(
            config.CACHE_FILE, codes, active_cache_file=config.CACHE_FILE)
    except FileNotFoundError:
        cache = {}
    except RuntimeError as exc:
        raise RuntimeError("定投锚缓存读取失败(可能并发变化或新旧布局冲突)，本轮不记账、不推进游标") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError("定投锚缓存不可读或损坏，本轮不记账、不推进游标") from exc
    try:
        # 状态检查与读取处于同一可重入锁，不能在两次独立读之间隐藏坏真源。
        with anchor_overrides._overrides_lock():
            override_status = anchor_overrides.overrides_status()
            if override_status not in ("ok", "missing"):
                raise RuntimeError(f"定投手动锚真源状态异常({override_status})")
            overrides = anchor_overrides.load_overrides()
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError("定投手动锚不可安全读取，本轮不记账、不推进游标") from exc
    anchors = {}
    for item in items:
        code = item.get("code")
        canonical = canonical_code(item)
        entry = cache.get(code)
        if entry is None:
            entry = cache.get(canonical)
        strategy = entry.get("strategy") if isinstance(entry, dict) else None
        anchor = strategy.get("anchor") if isinstance(strategy, dict) else None
        override = overrides.get(canonical)
        if anchor_overrides.is_explicit_override(override) and config.is_valid_anchor(
            override.get("anchor")
        ):
            anchor = override["anchor"]
        anchors[code] = anchor if config.is_valid_anchor(anchor) else None
    return anchors


def _occupied_dates(item):
    '该基金**已被占用**的定投日期集合(YYYY-MM-DD):history 里任何 type=buy + 在途队列。'
    taken = set()
    containers_ok = True

    def _add(value):
        d = parse_ymd(value)
        if d is not None:
            taken.add(d.isoformat())

    for key in (FIELD_HISTORY, "pending_buys", "failed_pending_buys"):
        entries, ok = container_entries(item, key)
        if not ok:
            containers_ok = False
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            if key == FIELD_HISTORY and e.get("type") != "buy":
                continue
            field = "date" if key == FIELD_HISTORY else "buy_date"
            if (hk_mutual.is_mutual(item.get("code")) and "mutual_original_date" in e
                    and (dca_records.is_dca_history_row(e) if key == FIELD_HISTORY else dca_records.is_dca_pending_row(e))):
                # 只占原排期，另一笔同日成交的定投仍要逐笔核对扣款。
                target = dca_records.scheduled_day(item, e, field)
                if target is None:
                    containers_ok = False
                else:
                    taken.add(target)
            else:
                _add(e.get(field))
    # v1.15.3(Review R1 P0):网页上「撤销这笔」撤掉的日子同样占位 —— 游标可能还没越过它(同只基金另一笔
    # 入队失败时游标保留),不占位的话下一轮会把那天实际没扣款的定投重新补回来。字段读不懂同样 fail-closed。
    voided, voided_ok = dca_records.excluded_days(item)
    taken |= voided
    if not voided_ok:
        containers_ok = False
    return taken, containers_ok


def normalized_cursor(item, today_str=None):
    """`dca_last` 游标归一化 → (iso_str | None, invalid_reason | None)。

    磁盘上的游标可能是 `YYYYMMDD`(遗留)或带空白 —— health 明确认可这两种形态、不告警,
    所以它们会**静默**留在数据里。而本模块此前直接拿原串比较:

      · `"20260727"`:`date.fromisoformat` 在 3.11+ 接受紧凑格式故不报错,但随后的
        `x > last` 是**字符串**比较 —— `"2026-07-28" < "20260727"`(`-` 码位小于 `0`),
        新日期全被过滤 → pending 恒空、游标不动、health 无告警 = **定投静默停摆**;
      · `" 2026-07-27 "`:`fromisoformat` 直接抛 ValueError → 整只被跳过。

    两者都是 `parse_ymd` docstring 里点名的字典序陷阱。故在计划/比较/落盘前统一归一到
    isoformat(顺带把 legacy 游标升级成规范格式);**不可解析且非空**则返回 invalid ——
    与金额/频率非法同档:不锚定、不推进、不生成、报警,绝不静默。
    """
    raw = item.get("dca_last")
    if raw is None:
        return None, None          # 字段缺失 = 首跑,交由上层锚定
    # ★ 空白串**不是**「缺失」(codex round-3 P2):health 明确把它判非法并告警,cron 若当成
    # 无游标去锚定今天,两边契约就分叉了 —— 一边报错、一边默默把游标推到今天。统一判非法。
    if isinstance(raw, str) and not raw.strip():
        return None, f"定投游标 dca_last 为空白串({raw!r})"
    d = parse_ymd(raw)
    if d is None:
        return None, f"定投游标 dca_last 无法解析({raw!r})"
    iso = d.isoformat()
    # ★ 未来游标必须拒绝:`fire` 只取 > last 的日期,游标停在 2099 会让计划**恒空**、
    # 游标永不推进、health 也不报 —— 定投静默停到 2099 年(codex 实测)。
    if today_str and iso > today_str:
        return None, f"定投游标 dca_last 在未来({raw!r} > {today_str})"
    return iso, None


def _first_trading_on_or_after(d_str: str, until_str: str, max_lookahead: int = 14, unknown_years=None):
    """计划日 → 首个 >= 它的 A 股交易日(顺延);越过 until 或窗口内无交易日返 None。

    v1.15.3:顺延途中碰到交易日历没覆盖的年份,不再只按周末猜(平日休市会被误当扣款日入在途),
    直接返回 None —— 这一期先不预判,游标停在它前一天,日历补上后下轮照常补记;
    碰到的年份记进 `unknown_years`(调用方据此报警、返回非零)。

    与境内 `_first_nav_on_or_after`(在净值日序列上顺延)语义对齐 —— 海外没有可用的净值
    序列(官net滞后正是本模式存在的理由),改在交易日历上顺延。
    ★ 不做顺延的话 weekly/monthly 会**整期丢失**:codex 实测 weekly 配周五遇 2026-05-01
    劳动节直接跳过那一期(境内会顺延到 05-06),配周六则**永远不执行**。
    max_lookahead 覆盖最长春节休市(约 9 天)仍有余量。
    """
    try:
        d = date.fromisoformat(d_str)
        u = date.fromisoformat(until_str)
    except (TypeError, ValueError):
        return None
    for _ in range(max_lookahead + 1):
        if d > u:
            return None
        status = _trading_day_status(d)
        if status is None:
            if unknown_years is not None:
                unknown_years.add(d.year)
            return None
        if status:
            return d.isoformat()
        d += timedelta(days=1)
    return None


def _trading_day_status(d: date):
    """A 股交易日 → True / False;中国交易日历(上游 + 覆盖层)未覆盖该年时返回 None(不知道)。

    v1.15.3:原先未覆盖的年份降级成「只排除周末」,平日休市(如 2028 年国庆)会被当成扣款日写进在途、
    官净公布后照样结算成一笔并不存在的买入。现在不知道就是不知道,由调用方停下这一期。"""
    try:
        return bool(is_trading_day(d))
    except NotImplementedError:
        return None


def _known_closed_span(start: str, end: str) -> bool:
    """[start, end) 每一天都确定不是 A 股交易日 → True;有交易日或日历没覆盖 → False。

    境内基金只在 A 股交易日出净值,这段全是休市日就不可能漏掉净值(给连续性守门用,见 compute_planned)。"""
    try:
        d = date.fromisoformat(start)
        e = date.fromisoformat(end)
    except (TypeError, ValueError):
        return False
    if d >= e or (e - d).days > 31:
        return False
    while d < e:
        if _trading_day_status(d) is not False:
            return False
        d += timedelta(days=1)
    return True


def _ideal_dates(freq: str, day, after: str, until: str) -> list:
    """生成 (after, until] 内的"计划执行日"(日历日,YYYY-MM-DD 升序),不管当天是否交易。

    daily 每天;weekly 命中 isoweekday==day;monthly 命中 day-of-month==day。
    休市顺延由上层处理(境内 _first_nav_on_or_after 在净值日序列上顺延,
    海外 _first_trading_on_or_after 在 A 股交易日历上顺延),这里只产计划日。
    """
    a = date.fromisoformat(after)
    u = date.fromisoformat(until)
    out = []
    d = a + timedelta(days=1)
    while d <= u:
        if freq == "daily":
            out.append(d.isoformat())
        elif freq == "weekly":
            if day and d.isoweekday() == int(day):
                out.append(d.isoformat())
        elif freq == "monthly":
            if day and d.day == int(day):
                out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _first_nav_on_or_after(d: str, nav_dates: list):
    """nav_dates 升序;返回 >= d 的第一个净值日(顺延),无则 None。"""
    i = bisect.bisect_left(nav_dates, d)
    return nav_dates[i] if i < len(nav_dates) else None


def _plan_overnight_pending(item, segments, last, today_str, taken) -> dict:
    '海外隔夜市场(QDII)定投:按 **A 股交易日历预判扣款日**,当天入在途队列。'
    if not last:
        # forward-only 首跑:只锚定,不回填历史
        return {"anchor_only": True, "planned": [], "pending": [], "new_last": today_str,
                "need_opening": False, "gap": False, "prev_done": None}
    unknown_years = set()
    fires, prev_done, hold_before = _segment_fires(
        segments, last, today_str,
        lambda d, hi: _first_trading_on_or_after(d, hi, unknown_years=unknown_years))
    pending = [{"date": d, "amount": amount} for d, amount in fires if d not in taken]
    # 游标推到本轮已考察的最后一个交易日(即便因幂等未入队也推进,否则下轮重复计算);旧计划段整段考察完时
    # 至少推到该段的 until,否则删掉这段之后,现行计划会把 until 及之前的计划日重新算进来。还有计划日没等到
    # 执行日时游标停在它前一天(见 _held_back)。
    new_last = max(x for x in (fires[-1][0] if fires else None, prev_done, last) if x)
    new_last, prev_done = _held_back(new_last, prev_done, hold_before, last)
    need_opening = (bool(pending) and not _has_buy_history(item)
                    and D(item.get("shares")) > 0 and bool(item.get("created")))
    return {"anchor_only": False, "planned": [], "pending": pending,
            "new_last": new_last, "need_opening": need_opening, "gap": False, "prev_done": prev_done,
            "calendar_missing": sorted(unknown_years)}


def _mutual_legacy(item):
    """仅对新签明费率且已核过人民币身份的互认计划启用自动记账。"""
    return hk_mutual.is_mutual(canonical_code(item)) and bool(item.get("dca")) and not mutual_trades.valid_terms(item["dca"])


def _plan_mutual(item, segments, last, today, taken):
    """扣款日由两地交易日历算出，仅入待核队列；按渠道核对后才能影响份额与成本。"""
    if not last:
        return {"anchor_only": True, "planned": [], "pending": [], "new_last": today, "need_opening": False,
                "gap": False, "prev_done": None}

    def shift(day, _until):
        return mutual_trades.dealing_day(date.fromisoformat(day), 0).isoformat()

    fires, prev_done, hold = _segment_fires(segments, last, today, shift)
    limit, prev_done = _held_back(today, prev_done, hold, last)
    pending = []
    # 只能按生效段取费率和身份。旧版本未授权的计划段不补造扣款。
    terms = [*(item.get("dca_prev") or []), item.get("dca")]
    for day, amount in fires:
        if day in taken:
            continue
        segment = next(i for i, (_, until) in enumerate(segments) if until is None or day <= until)
        plan = terms[segment]
        if not mutual_trades.valid_terms(plan):
            raise ValueError("旧计划缺少互认费率或份额身份，需核对")
        pending.append({"date": day, "amount": amount, "fee_rate": D(plan["fee_rate"]),
                        "mutual_hk": plan["mutual_hk"]})
    return {"anchor_only": False, "planned": [], "pending": pending, "new_last": limit,
            "need_opening": bool(pending and not _has_buy_history(item) and D(item.get("shares")) > 0
                                 and item.get("created")), "gap": False, "prev_done": prev_done}


def _segment_fires(segments, last, upper, shift):
    """逐段算出要执行的 [(执行日, 金额)](按执行日升序、同一天只留一笔)→ (fires, prev_done, hold_before)。

    `segments` = `_prev_segments` 给出的旧计划段 + 末尾的现行计划(until=None);`upper` = 本轮能考察到的最后一天(境内 = 最新净值日,
    海外 = 今天);`shift(计划日, 段末)` 给出顺延后的执行日,到段末为止还没有则 None。
    每段考察 (上一段末, 本段末] 内的计划日,执行日落在本段内才算本段的,金额取本段的计划。
    ★ 计划日在本段内、顺延后的执行日却越过了本段末(周六定投、周六改计划、执行日是周一):那一期由后一段承接,
      **前提是后一段的排期(频率 + 执行日)与本段相同**(只改了金额)——按后一段的金额记;排期也改了或计划已清除时不承接,
      宁可漏补(可见、可补)也不造一笔可能没发生的买入。
    `prev_done` = 整段考察完的最后一个旧计划段的 until。`hold_before` = 还没等到执行日的计划日里最早的一天(海外:
    今天及之前还没有交易日);调用方不得把游标推过它的前一天,否则这一期再也不会被考察。"""
    fires = {}
    lo = last
    prev_done = None
    carry, carry_schedule = [], None
    for plan, until in segments:
        hi = upper if until is None or until > upper else until
        unfired = []
        if plan is not None:
            amount, freq, day = plan
            ideal = _ideal_dates(freq, day, after=lo, until=hi) if lo < hi else []
            if carry and carry_schedule == (freq, day):
                ideal = sorted(set(carry) | set(ideal))
            for d in ideal:
                x = shift(d, hi)
                if x is not None and lo < x <= hi:
                    fires.setdefault(x, amount)
                elif x is None or x > hi:
                    unfired.append(d)
            carry, carry_schedule = unfired, (freq, day)
        else:
            carry, carry_schedule = [], None
        if until is None or until > upper:
            break
        prev_done = until
        lo = max(lo, until)
    return sorted(fires.items()), prev_done, (min(carry) if carry else None)


def _deferred_dates(item, result):
    """仅海外扣款预判仍需在入队前核对。境内已披露净值的定投逐笔补记。"""
    due = sorted({row["date"] for row in result.get("pending") or []})
    if due and (cost_order.review_invalid(item) or item.get("cost_review", {}).get("deferred")
                or cost_order.crosses_cost(item, due[0])):
        return due
    return []


def _held_back(new_last, prev_done, hold_before, last):
    """还有计划日没等到执行日时,游标停在其中最早一天的前一天(不早于原游标),旧计划段也只删到游标为止。"""
    if hold_before is None:
        return new_last, prev_done
    cap = (date.fromisoformat(hold_before) - timedelta(days=1)).isoformat()
    if new_last > cap:
        new_last = max(last, cap)
    if prev_done is not None and prev_done > new_last:
        prev_done = new_last
    return new_last, prev_done


# 现行计划与 `dca_prev` 里的旧计划共用一份校验;写入侧(fund_service._apply_dca_change)也用它判断旧计划要不要留给
# 对账脚本补完 —— 两边判据不一致时,写入侧放行的旧计划会在这里被判非法,这一行的定投就此停摆。
_valid_plan = dca_plan.validate


def _prev_segments(item):
    """`dca_prev`(v1.14.3)→ ([(计划三元组 | None, until)], None) 或 (None, 原因)。

    每段是改动前的状态,适用到 `until`(含)为止,按先后排列;只有 `until` 的段 = 这段时间没有计划。
    任何一处读不出都按非法处理(不锚定 / 不推进 / 不生成 / 报警),与现行计划非法同档。"""
    raw = item.get("dca_prev")
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, "旧定投计划 dca_prev 不是列表"
    out = []
    last_until = None
    for seg in raw:
        if not isinstance(seg, dict):
            return None, "旧定投计划 dca_prev 的条目不是对象"
        until_d = parse_ymd(seg.get("until"))
        if until_d is None:
            return None, f"旧定投计划的截止日无法解析({seg.get('until')!r})"
        until = until_d.isoformat()
        if last_until is not None and until <= last_until:
            return None, "旧定投计划的截止日没有按先后排列"
        last_until = until
        plan = None
        if any(key in seg for key in ("amount", "freq", "day")):
            plan, why = _valid_plan(seg)
            if plan is None:
                return None, f"旧计划的{why}"
        out.append((plan, until))
    return out, None


def _fee_text(fees, code) -> str:
    """v1.12.26:定投费率与来源说明(Review R1 P3:来源可追溯);没取过的按旧默认说明。"""
    info = fees.get(code)
    return purchase_fee.describe(info) if info else f"{_FEE}(默认)"


def compute_planned(item, nav_records, fee_rate=_FEE, today_str=None, anchor=None) -> dict:
    """纯函数:算某基金本次应补的定投买入。不做 IO、不改 item。

    nav_records: 升序 [{"date":"YYYY-MM-DD","dwjz":Decimal}],来自 get_nav_range(查询窗 ≤ 今天)。
    anchor: 本轮只读有效锚；调用方不提供时由身份判据按现有代码/名称证据判断。
    返回 {anchor_only, planned:[{date,dwjz,shares,amount}], pending:[{date,amount}], new_last, need_opening}。
    v1.14.3 另带 `prev_done`(本轮整段考察完的最后一个旧计划段的 until,执行链据此删掉这些段)与
    `drop_prev`(残留的旧计划段作废,执行链清掉)。item 没有现行计划、只有旧计划段时照常计算。
    planned = 直接落账的买入(境内);pending = 入在途队列的扣款(海外 QDII,v1.9.28)。两者互斥。
      - anchor_only: 首跑只锚定游标不生成。
      - new_last: 推进后的游标(境内=最新净值日,海外=本轮考察到的最后一个 A 股交易日);
        算不出则保持原 last。恒为 isoformat。
      - need_opening: 应用前是否需先注入期初买入(保护成本口径)。
    """
    effective_today = today_str or str(today_bjt())
    dca = item.get("dca") or {}
    # ★ codex round-4 P1:容器 fail-closed 必须**先于所有早退** —— 原先只挡在两条计划
    # 路径上,而首跑那句 `if not last: return anchor_only` 抢在它前面(实测容器写成
    # {"2026-05-21": {...}} 时,QDII 与境内首跑都照样 anchor_only=True 并推进游标、
    # invalid=None),「容器非法一律不推进」的契约名存实亡。这里统一守门:
    # 不锚定 / 不推进 / 不生成 / 报警,与金额、频率、游标非法同档。
    taken, containers_ok = _occupied_dates(item)
    if not containers_ok:
        return {"anchor_only": False, "planned": [], "pending": [],
                "new_last": item.get("dca_last"), "need_opening": False, "gap": False,
                "invalid": "history / 在途队列 / dca_voided 容器不是列表(磁盘脏数据),fail-closed 跳过"}
    last, cursor_bad = normalized_cursor(item, effective_today)
    if cursor_bad:
        return {"anchor_only": False, "planned": [], "pending": [], "new_last": item.get("dca_last"),
                "need_opening": False, "gap": False, "invalid": cursor_bad}

    def _invalid(why):
        # 计划不可算:不锚定 / 不推进 / 不生成 / 报警(金额、频率、执行日、旧计划段同档)
        return {"anchor_only": False, "planned": [], "pending": [], "new_last": last, "need_opening": False,
                "gap": False, "invalid": why}

    if _mutual_legacy(item):
        return _invalid("互认旧定投缺少人民币份额和渠道费率依据，保留计划与进度")
    if cost_order.review_invalid(item):
        return _invalid("成本核对记录异常，保留原记录和定投进度")
    if cost_order.retraction_open(item):
        return _invalid("成交净值已撤回，核对持仓前保留定投进度")
    prev, prev_bad = _prev_segments(item)
    if prev_bad:
        return _invalid(prev_bad)
    # 现行计划:有就必须合法;没有(已清除)而仍有旧计划段待补时照常往下走。两样都没有按原口径报金额非法。
    current = None
    if dca or not prev:
        current, why = _valid_plan(dca)
        if current is None:
            return _invalid(why)
    if not last and prev:
        # 没有游标就没有「游标之后还没补记」的旧计划段(写入侧只在有游标时才记):残留的段作废,
        # 只剩旧计划段时这一行已无事可做,由执行链清掉。
        if current is None:
            return {"anchor_only": False, "planned": [], "pending": [], "new_last": None, "need_opening": False,
                    "gap": False, "prev_done": None, "drop_prev": True}
        prev = []
    segments = prev + [(current, None)]
    stale_prev = bool(item.get("dca_prev")) and not prev      # 首跑时残留的旧计划段,随锚定一并清掉
    # ★ codex round-5 P1:市场未知的首跑必须锚到**今天**,不能按境内最新官净锚定。
    # 反例已在两轮真实执行链坐实:name=123 的真实 QDII 于 07-29 启用、官净只到
    # 07-27,旧逻辑先锚 07-27,07-30 随官净落到 07-28 就直接补出一笔启用前买入。
    # 锚今天保留 round-4 的安全方向:不授予海外预判,同时守住 forward-only。
    if not last and _usable_fund_name(item) is None:
        return {"anchor_only": True, "planned": [], "pending": [],
                "new_last": effective_today, "need_opening": False, "gap": False,
                "prev_done": None, "drop_prev": stale_prev}


    if hk_mutual.is_mutual(canonical_code(item)):
        try:
            result = _plan_mutual(item, segments, last, effective_today, taken)
        except (ValueError, OverflowError) as exc:
            return _invalid(str(exc))
        result["drop_prev"] = stale_prev
        return result
    if _is_overnight_fund(item, anchor):
        result = _plan_overnight_pending(item, segments, last, effective_today, taken)
        result["drop_prev"] = stale_prev
        return result
    if not nav_records:
        return {"anchor_only": False, "planned": [], "pending": [], "new_last": last, "need_opening": False,
                "gap": False, "prev_done": None}
    nav_dates = [r["date"] for r in nav_records]
    nav_by_date = {r["date"]: r["dwjz"] for r in nav_records}
    latest_nav = nav_dates[-1]
    if not last:
        # forward-only 首跑:锚定到最新净值日(海外锚到今天),不回填历史
        return {"anchor_only": True, "planned": [], "pending": [], "new_last": latest_nav, "need_opening": False,
                "gap": False, "prev_done": None, "drop_prev": stale_prev}
    # 连续性守门(codex P2):start=last 抓取应把游标当天净值带回作最早记录;若最早记录仍 > last,
    # 说明窗口没覆盖到游标(翻页中途失败 / backlog 超 max_pages 等抓取不全),此时**绝不推进游标也不
    # 生成**,跳过本轮等下次抓全 —— 避免静默漏掉 (last, 最早记录) 之间的到期定投。
    # v1.15.3:游标本身落在休市日(如每月 1 号定投碰上周日时游标停在周六;市场未知首跑锚在周末),
    # 最早记录必然晚于游标 —— 游标到最早记录之间全是确定的休市日时不可能漏掉净值,照常往下算,
    # 否则会被这道守门永远挡住、定投静默停摆。日历没覆盖或中间有交易日仍按抓取不全处理。
    if nav_dates[0] > last and not _known_closed_span(last, nav_dates[0]):
        return {"anchor_only": False, "planned": [], "pending": [], "new_last": last, "need_opening": False,
                "gap": True, "prev_done": None}
    # 逐段取计划(v1.14.3,见 _segment_fires):每段只考察 (上一段末, 本段末] 内的净值日;没有旧计划段时就是
    # (游标, 最新净值日] 一段。顺延 = 该计划日起最早的净值日。
    # v1.9.28 幂等:history 已有 buy / 在途已占位的日期一律跳过(taken 见 _occupied_dates,
    # 已在函数开头连同容器 fail-closed 一起算过)。
    fires, prev_done, hold_before = _segment_fires(
        segments, last, latest_nav, lambda d, _hi: _first_nav_on_or_after(d, nav_dates))
    planned = []
    for d, amount in fires:
        if d in taken:
            continue
        dwjz = nav_by_date[d]
        if dwjz <= 0:
            continue
        _fee, _net, shares = subscription_shares(
            amount, fee_rate, dwjz, truncate=canonical_code(item) in config.SHARE_TRUNCATE_CODES)
        if shares <= 0:
            continue
        planned.append({"date": d, "dwjz": dwjz, "shares": shares, "amount": amount})
    new_last, prev_done = _held_back(latest_nav, prev_done, hold_before, last)
    if new_last not in nav_by_date:
        # v1.15.3:被 _held_back 压回的游标可能落在休市日(计划日是周日 → 游标停在周六);境内游标只停在净值日,
        # 退到不晚于它的最近一个净值日(这段里没有别的净值日,不会重复记账),不早于原游标。
        i = bisect.bisect_right(nav_dates, new_last) - 1
        if i >= 0 and nav_dates[i] >= last:
            new_last = nav_dates[i]
            if prev_done is not None and prev_done > new_last:
                prev_done = new_last
    need_opening = bool(planned) and not _has_buy_history(item) and D(item.get("shares")) > 0 and bool(item.get("created"))
    return {"anchor_only": False, "planned": planned, "pending": [], "new_last": new_last, "need_opening": need_opening,
            "gap": False, "prev_done": prev_done}


def _drop_prev_segments(item, done_until, *, drop_all: bool = False) -> bool:
    """删掉已补完的旧计划段(until ≤ done_until;`drop_all` 时全部删)→ 是否改了 item。
    旧计划段删空且没有现行计划时,定投在这一行就结束了,游标一并删(与写入侧清除计划的口径一致)。"""
    raw = item.get("dca_prev")
    if raw is None:
        return False
    if drop_all or not isinstance(raw, list):
        kept = []
    elif done_until is None:
        return False
    else:
        kept = [seg for seg in raw
                if not (isinstance(seg, dict) and (parse_ymd(seg.get("until")) is not None)
                        and parse_ymd(seg.get("until")).isoformat() <= done_until)]
        if len(kept) == len(raw):
            return False
    if kept:
        item["dca_prev"] = kept
    else:
        item.pop("dca_prev", None)
        if not item.get("dca"):
            item.pop("dca_last", None)
    return True


class NavFetchIncomplete(RuntimeError):
    """净值区间没取全(请求失败 / 响应读不懂 / 条数不足),不能当成「这段没有净值」。"""


def _fetch_nav_records(code: str, last, today_str: str) -> list:
    """取对账窗内净值。有游标 → [last, 今天];首跑 → [今天-回看, 今天] 仅为锚定。

    v1.15.3(Review R1):真实抓取会把网络异常吞成「返回已取到的部分」,空列表分不清「没有净值」与「没取到」;
    有 `get_nav_range_checked` 时用它,没取全抛 NavFetchIncomplete,由调用方记为取净值失败、返回非零。"""
    if last:
        start = last
    else:
        start = (date.fromisoformat(today_str) - timedelta(days=_ANCHOR_LOOKBACK_DAYS)).isoformat()
    checked = getattr(FETCHER, "get_nav_range_checked", None)
    if checked is None:
        return FETCHER.get_nav_range(code, start, today_str)
    records, complete = checked(code, start, today_str)
    if not complete:
        raise NavFetchIncomplete(f"{code} 净值区间 {start}~{today_str} 没取全")
    return records


def _inject_opening(item):
    """把现有仓位物化成一笔期初买入(date=created, shares=现份额, nav=现成本),src=opening。

    仅在"无买入 history 且有持仓"时调用:等价于 _collect_buy_dates 现行 created 兜底的显式化,
    保证后续追加 DCA 后 history 买入份额之和 == 聚合份额,不打乱分红修正成本。不动聚合(已含期初)。
    """
    append_history(item, {
        "type": "buy", "date": item["created"],
        "shares": D(item["shares"]), "nav": D(item["cost"]),
        "fee_rate": _D_ZERO, "src": "opening",
    })


def _money(amount, dwjz, shares) -> str:
    return f"{shares} 份 @ {dwjz}(≈{amount} 元)"


def main() -> int:
    parser = argparse.ArgumentParser(description="定投自动对账:交易日补生成定投买入(镜像券商已扣款)")
    parser.add_argument("--execute", action="store_true", help="真写 funds.json(默认 dry-run 只出报告)")
    parser.add_argument("--code", help="只处理指定基金代码(默认全部设了定投的)")
    parser.add_argument("--user", help="只处理指定用户(默认遍历 data/users/ 全部用户)")
    parser.add_argument("--log-level", default="INFO", help="日志级别(默认 INFO)")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # v1.9.0 多用户:cron 单入口遍历全部用户 —— 不活跃用户的定投镜像不能停。
    # 入口先跑一次布局迁移(幂等;web 未启动过的冷环境也能自愈到新布局)。
    ensure_multi_user_layout()
    stores = iter_user_stores()
    if args.user:
        stores = [s for s in stores if s.username == args.user]
        if not stores:
            print(f"未找到用户 {args.user}(data/users/ 下无该目录)。")
            return 1
    if not stores:
        print("data/users/ 下没有任何用户,无事可做。")
        return 0
    rc = 0
    for store in stores:
        print(f"\n===== 用户 {store.username} =====")
        try:
            rc = max(rc, _process_user(store, args))
        except Exception:
            # v1.9.23 R5 codex 第三轮:cron 单入口遍历全部用户,一个用户的意外失败
            # (脏 funds.json / 上游异常 / 落盘失败)绝不能让**后续用户**的定投镜像一起停摆
            # ——「不活跃用户的定投镜像不能停」正是多用户单入口的初衷。
            # 隔离不等于静默:异常栈进日志、错误行进 stdout(cron 会邮件回来)、rc 置 1。
            # 该用户本轮的写入要么已在 store.lock 内整体落盘、要么整体没落(异常从 with 抛出
            # 时不会走到 save_funds),不存在跨用户的半写状态。
            logger.exception("用户 %s 定投对账失败,跳过该用户", store.username)
            print(f"[错误] 用户 {store.username} 定投对账失败(详见日志),已跳过;其余用户继续。")
            rc = max(rc, 1)
    return rc


def _process_user(store, args) -> int:
    today_str = today_bjt().strftime("%Y-%m-%d")
    # 第一阶段:锁外算 plan(含网络抓净值,不持锁避免阻塞 web)
    fund_list = store.load_funds()
    # v1.14.3:计划已清除但还有旧计划段(dca_prev)没补完的行也要处理
    dca_items = [item for item in addressable_rows(fund_list)
                 if (item.get("dca") or item.get("dca_prev")) and (not args.code or canonical_code(item) == args.code)]
    unsupported = [canonical_code(item) for item in dca_items if _mutual_legacy(item)]
    dca_items = [item for item in dca_items if not _mutual_legacy(item)]
    anchors = _effective_anchors(dca_items) if dca_items else {}
    plans = {}   # code -> (item_snapshot_for_report, nav_records, report_result)

    fees = {}    # code -> purchase_fee.default_buy_fee 结果(费率 + 来源，报告与日志可追溯)
    skipped_dirty = []   # [(code, 原因)] 因脏数据被 fail-closed 跳过的,报告里如实列出
    # v1.15.3:本轮没做完的基金 → 原因。只要有一只没做完,本用户返回非零(cron 日志里看得到),
    # 不再出现「取净值失败 / 计划无效 / 抓取不全」都静默返回 0 的情况。
    failed = {}

    def _fail(code, why):
        failed.setdefault(code, why)


    for item in dca_items:
        code = item["code"]   # addressable_rows 后置契约:恒为非空 str
        anchor = anchors.get(code)
        # fail-closed:history 容器不是 list 时,任何买入都落不了账 ——
        # `append_history` 的 `item.setdefault("history", []).append(...)` 在 int / dict / str 上
        # 直接抛。此时跳过这只、原样保留该字段,绝不猜用户本意去覆盖它;报告里如实列出。
        if not container_entries(item, FIELD_HISTORY)[1]:
            skipped_dirty.append((code, "history 字段不是列表(磁盘脏数据)"))
            _fail(code, "交易记录不是列表")
            continue
        # ★ codex round-3 P2:海外在途路径**根本不用净值**(只锁金额,份额结算时才算),
        # 却被这道网络门挡着 —— 上游抛错就整只跳过,本版要消除的那 2 天延迟又回来了。
        # 隔夜分支直接给空 nav_records,不走 NAV 请求。
        # ★ codex round-4 P1:分类判据换成 `_is_overnight_fund`(与 compute_planned 同一把)
        # 并整体收进行级 try —— 原先裸调 `regions.is_overnight_market(item.get("name"))`
        # 落在 try **之外**,`name=123` 抛的 TypeError 会一路冒到 main,把**整个用户**
        # 后续基金的定投镜像全停(实测)。现在判据恒不抛,try 是纵深防御。
        try:
            # 市场未知首跑也不需要 NAV:其安全锚点固定为今天。若仍先走境内网络门,
            # 上游故障会让这道 forward-only 修复无法落盘,无谓地继续悬空。
            unknown_market_first_run = (
                item.get("dca_last") is None and _usable_fund_name(item) is None)
            if hk_mutual.is_mutual(code) or _is_overnight_fund(item, anchor) or unknown_market_first_run:
                nav_records = []
            else:
                # 抓取窗口同样走归一化游标 —— legacy/带空白串会让 start 口径不可预期。
                nav_records = _fetch_nav_records(
                    code, normalized_cursor(item, today_str)[0], today_str)
        except Exception as e:
            logger.warning("基金 %s 取净值失败,跳过本轮: %s", code, e)
            _fail(code, "取净值失败")
            continue
        if not hk_mutual.is_mutual(code):
            fees[code] = purchase_fee.default_buy_fee(code)
        try:
            result = compute_planned(item, nav_records, fee_rate=D(str(fees[code]["fee_rate"])) if code in fees else _FEE,
                                     today_str=today_str, anchor=anchor)
        except Exception as e:
            # 计划字段本身畸形(dca 不是 dict / amount 不可解析 / shares 非数值…)只该废掉
            # 这一只,不该打挂整个用户的对账 —— 行级 sanitizer 判据管不到这些标量字段。
            logger.warning("基金 %s 定投计划无法计算,跳过本轮: %s", code, e)
            skipped_dirty.append((code, f"定投计划无法计算({type(e).__name__})"))
            _fail(code, "定投计划无法计算")
            continue
        plans[code] = (item, nav_records, result)

    # 报告(dry-run / execute 都打)
    print("=" * 70)
    print(f"定投对账 {'EXECUTE' if args.execute else 'DRY-RUN'} · 截至 {today_str}")
    print("=" * 70)
    # 脏数据跳过必须**可见**:静默跳过 = 用户某天发现定投没记上却查不到原因。
    for code in unsupported:
        print(f"[{code}] 互认旧定投缺少人民币份额或渠道费率依据，已跳过，保留计划与进度。")
    for bad_code, why in skipped_dirty:
        print(f"[{bad_code}] ⚠ {why} —— 跳过本轮(不生成 / 不推进游标;修好该行后下次自动补上)")
    for code, why in failed.items():
        if why == "取净值失败":
            print(f"[{code}] ⚠ 取净值失败 —— 跳过本轮(不生成 / 不推进游标;下次自动补上)")
    if not plans:
        if unsupported and not failed:
            return 0
        print("没有设了定投的基金(或 --code 未命中)。" if not failed else "本轮没有可处理的定投基金。")
        return 1 if failed else 0
    total_buys = 0
    total_pending = 0
    for code, (item, _nav, result) in plans.items():
        # 展示名走真源兜底:name 缺失 / 全空白 / 非字符串时回落 code,不在报告里糊一串空白
        name = display_name_or_code(item)
        if cost_order.review_invalid(item):
            logger.warning("%s 成本核对记录异常，仅跳过这只基金", code)
            _fail(code, "成本核对记录异常")
            continue
        if result.get("invalid"):
            print(f"[{code} {name}] ⚠ 定投计划无效:{result['invalid']} —— 跳过(请在「定投计划」补全后再跑)")
            _fail(code, "定投计划无效")
            continue
        if result.get("gap"):
            print(f"[{code} {name}] ⚠ 净值窗口未覆盖到游标 {item.get('dca_last')}(抓取不全),跳过本轮 —— 不推进/不生成,下次抓全再补")
            _fail(code, "净值抓取不全")
            continue
        if result.get("calendar_missing"):
            years = "、".join(str(y) for y in result["calendar_missing"])
            print(f"[{code} {name}] ⚠ 交易日历没覆盖 {years} 年,这几天先不预判扣款(游标停在前一天),"
                  "日历补上后下轮照常补记")
            _fail(code, f"交易日历没覆盖 {years} 年")
        if _deferred_dates(item, result):
            logger.warning("%s 定投补记与已经扣减的卖出成本冲突，等待持仓核对", code)
            if not args.execute:
                _fail(code, "定投成本待核对")
            continue
        if result["anchor_only"]:
            print(f"[{code} {name}] 首次锚定 dca_last={result['new_last']}(forward-only,不回填)")
            continue
        planned = result["planned"]
        pending = result.get("pending") or []
        if not planned and not pending:
            print(f"[{code} {name}] 无新到期交易日(游标 {item.get('dca_last')} → {result['new_last']})")
            continue
        if planned and not cost_order.can_backfill_dca(item):
            _fail(code, "卖出成本记录不完整")
            logger.warning("%s 卖出成本记录不完整，暂缓定投补记", code)
            continue
        if planned and cost_order.crosses_cost(item, planned[0]["date"]):
            logger.info("%s 境内定投将照常补记，受影响的卖出收益和剩余持仓成本待核对", code)
        opening_note = "(并注入期初买入)" if result["need_opening"] else ""
        status = product_names.purchase_status(code)
        if status and "暂停" in status:
            # v1.15.3(11-10 审查 P2):公布净值证明不了申购成功。资料可能滞后,只提醒核对、照常记账,
            # 没扣款的在交易记录里「撤销这笔」。
            print(f"[{code} {name}] ⚠ 正式资料显示申购状态为「{status}」—— 下面几笔请与券商核对,"
                  "没扣款的在该基金交易记录里撤销")
        if planned:
            print(f"[{code} {name}] 待补 {len(planned)} 笔{opening_note} · 申购费率 {_fee_text(fees, code)}:")
            for b in planned:
                # 金额按这一期所属的计划(v1.14.3:改动当天及之前的按旧计划)
                print(f"    {b['date']}  {_money(b['amount'], b['dwjz'], b['shares'])}")
            total_buys += len(planned)
        if pending and hk_mutual.is_mutual(code):
            print(f"[{code} {name}] 互认定投待核对 {len(pending)} 笔{opening_note}，扣款核对后按当日官净结算")
            for b in pending:
                print(f"    {b['date']}  {b['amount']} 元，锁定费率 {b['fee_rate']}")
            total_pending += len(pending)
        elif pending:
            # v1.9.28:海外 QDII 走在途 —— 此刻只锁金额,份额待官净公布由 monitor 折算。
            print(f"[{code} {name}] 待入在途 {len(pending)} 笔{opening_note}(QDII,按 buy_date 当日官净结算)"
                  f" · 申购费率 {_fee_text(fees, code)}:")
            for b in pending:
                print(f"    {b['date']}  ≈{b['amount']} 元(在途,份额待官净)")
            total_pending += len(pending)
    print("-" * 70)
    print(f"合计待补买入:{total_buys} 笔;待入在途:{total_pending} 笔")

    if not args.execute:
        print("[模式] DRY-RUN(默认):未改任何数据。确认无误后加 --execute 真写。")
        return 1 if failed else 0

    # 第二阶段:持锁内重读 → 锁内重算 plan → 应用 → 原子保存(与 web buy/sell 同 FUNDS_LOCK 串行)
    # P2(codex 三轮):plan 在锁外算(含网络),其间用户可能在 web 改定投金额/频率/执行日。
    # 锁内不沿用锁外 result,而是用 fresh item + 锁外抓的 nav_records(纯函数,无网络)重算,
    # 保证按用户最新定投配置落库,绝不写 stale 金额/排期。nav_records 复用安全:净值不回溯改写,
    # 且 forward-only 游标会让下次补上锁后新发布的净值。
    applied_total = 0
    pending_total = 0
    had_enqueue_failure = False
    skipped_identity_drift = []
    # 与 monitor/换锚脚本同序冻结 quant cache，再拿用户资金锁与全局 override 锁。
    # 锁内无网络；两份锚真源从复核直到资金落盘都不能变。
    with ExitStack() as stack:
        stack.enter_context(config.CACHE_LOCK)
        stack.enter_context(config.state_file_lock(config.CACHE_FILE))
        stack.enter_context(store.lock)
        stack.enter_context(anchor_overrides._overrides_lock())
        fresh = store.load_funds()
        # 判据同第一阶段:`addressable_rows` 只用来**定位**(原件引用),落盘对象仍是
        # `fresh` 这份**完整原列表**(含脏行)—— 绝不能把过滤后的列表存回磁盘(红线 5)。
        # 旧写法 `{it["code"]: it for it in fresh}` 在 code 是 list 时还会 unhashable TypeError。
        by_code = {it["code"]: it for it in addressable_rows(fresh)}
        fresh_items = [by_code[code] for code in plans if code in by_code]
        fresh_anchors = _effective_anchors(fresh_items)
        changed = False
        for code, (_snap, nav_records, _report_result) in plans.items():
            item = by_code.get(code)
            if not item or not (item.get("dca") or item.get("dca_prev")):
                continue
            old_anchor, fresh_anchor = anchors.get(code), fresh_anchors.get(code)
            old_overnight = _is_overnight_fund(_snap, old_anchor)
            fresh_overnight = _is_overnight_fund(item, fresh_anchor)
            if old_anchor != fresh_anchor or old_overnight != fresh_overnight:
                # 锁外 NAV 窗口属于旧市场；同锚改名也可能令精确日间例外失效。
                logger.warning("%s 定投锚或市场身份在计划后变化(锚 %s → %s,隔夜 %s → %s),跳过本轮",
                               code, old_anchor, fresh_anchor, old_overnight, fresh_overnight)
                skipped_identity_drift.append(code)
                continue
            # 锁外那次检查基于旧快照,锁内按 fresh 重判(窗口期内 web 可能改过这行)
            if not container_entries(item, FIELD_HISTORY)[1]:
                logger.warning("%s history 字段不是列表(磁盘脏数据),跳过本轮补录", code)
                _fail(code, "交易记录不是列表")
                continue
            fee_rate = D(str(fees[code]["fee_rate"])) if code in fees else _FEE
            try:
                result = compute_planned(item, nav_records, fee_rate=fee_rate, today_str=today_str,
                                         anchor=fresh_anchors.get(code))   # 锁内按 fresh 配置重算
            except Exception as e:
                # 纯函数,抛出时 item 未被改动 —— 跳过这只不会留下半改状态
                logger.warning("%s 定投计划无法计算,跳过本轮: %s", code, e)
                _fail(code, "定投计划无法计算")
                continue
            if result.get("invalid") or result.get("gap"):
                _fail(code, "定投计划无效" if result.get("invalid") else "净值抓取不全")
                continue   # 无效计划 / 抓取不全:不锚定、不推进、不生成
            # ★ R22-P1#1 → R23-P1#1:现有持仓基数守门 —— buy_fund 会在 shares/cost 上
            # 加权覆写,脏基数会算出假持仓并销毁磁盘原值。R23 补:负数同属脏基数
            # (shares=-5 实测被补录成 91.69 并推进游标),shares>0 而 cost 缺失也拒
            # (加权会把成本改写成假值)。跳过该基金且**不推进游标**。
            base_vals = {}
            base_dirty = False
            for f in ("shares", "cost"):
                raw = item.get(f)
                if raw is None:      # R25-P2#3:"" 不再当缺失(与 health/CRUD 同口径)
                    base_vals[f] = None
                    continue
                # R24-P1#2 → R26-P1#1:存量校验不量化(与 CRUD/结算同一张表)
                d, _why = stored_decimal(raw, "holding_shares" if f == "shares" else "cost")
                if d is None:
                    base_dirty = True
                    break
                base_vals[f] = d
            if not base_dirty and base_vals.get("shares") is not None \
                    and base_vals["shares"] > 0 and base_vals.get("cost") is None:
                base_dirty = True
            # v1.10.18 T11(final_consistency P2-2):shares>0 而 cost==0 同属不可用基数 —— 期初买入
            # 要把「现成本」写成 nav,nav=0 违反磁盘契约(need_pos),checked() 会拒;此前会落一笔 nav=0
            # 的假期初。与「cost 缺失」同处置:跳过该只、不推进游标,修好成本后自动补回。
            if not base_dirty and base_vals.get("shares") is not None \
                    and base_vals["shares"] > 0 and base_vals.get("cost") is not None \
                    and base_vals["cost"] == 0 and not _has_buy_history(item):
                base_dirty = True
            if base_dirty:
                logger.warning("%s 持仓金额脏数据(shares=%r cost=%r),跳过本轮补录且不推进游标",
                               code, item.get("shares"), item.get("cost"))
                _fail(code, "持仓份额或成本不可用")
                continue
            # v1.15.3:逐只隔离 —— 这只基金在下面任何一步抛异常(期初、买入、在途、游标),都把这一行恢复成
            # 改动前的样子、记失败、接着处理下一只;不再让一只基金的异常让整个用户本轮都不落盘,也不留半改的行。
            snapshot = copy.deepcopy(item)
            counters_before = (applied_total, pending_total, changed, had_enqueue_failure)
            try:


                deferred = _deferred_dates(item, result)
                if deferred:
                    cost_order.note_review(item, "deferred", deferred)
                    changed = changed or item != snapshot
                    _fail(code, "定投成本待核对")
                    continue
                cur_last, _cursor_bad = normalized_cursor(item, today_str)
                if result["anchor_only"]:
                    if not cur_last:
                        item["dca_last"] = result["new_last"]
                        changed = True
                        logger.info("%s 锚定 dca_last=%s", code, result["new_last"])
                        if _drop_prev_segments(item, None, drop_all=bool(result.get("drop_prev"))):
                            logger.info("%s 首跑锚定,残留的旧定投计划段作废", code)
                    continue
                if result.get("drop_prev") and not item.get("dca") and not cur_last:
                    # 计划已清除、没有游标:没有待补的旧计划段,这一行的定投字段清干净
                    if _drop_prev_segments(item, None, drop_all=True):
                        changed = True
                    continue
                # planned 已按 fresh 游标算(compute_planned 内 last<d<=latest),均 > cur_last。
                planned = result["planned"]
                pending = result.get("pending") or []
                enqueue_failed = False
                if planned or pending:
                    # 期初保护按 fresh item 判定(其间可能被 web 改过)。在途路径同样需要:结算时
                    # monitor 走 buy_fund 加权,若届时仍无 buy history 而有持仓,成本口径会被打乱。
                    if not _has_buy_history(item) and D(item.get("shares")) > 0 and item.get("created"):
                        # 期初行经 funds_schema.checked(created 不可解析 / nav 越界)→ SchemaWriteError:
                        # 只隔离该只(不推进游标),不让一只坏行停掉该用户整轮记账(final_consistency P2-2)。
                        try:
                            _inject_opening(item)
                        except SchemaWriteError as e:
                            logger.warning("%s 期初买入不符合磁盘 schema(%s),跳过本轮补录且不推进游标", code, e)
                            _fail(code, "期初买入不符合格式")
                            raise _FundRollback() from e
                        logger.info("%s 注入期初买入 date=%s shares=%s", code, item["created"], item["shares"])
                    for b in planned:
                        buy_fund(item, shares=b["shares"], nav=b["dwjz"], fee_rate=fee_rate,
                                 buy_date=b["date"], src="dca", scheduled_dca=True)
                        logger.info("%s 定投买入 %s %s 申购费率 %s", code, b["date"], b["shares"],
                                    _fee_text(fees, code))
                        applied_total += 1
                    for b in pending:
                        # v1.9.28:海外 QDII 入在途队列,不动 shares/cost —— 份额由 monitor 在
                        # 官净公布后按 buy_date 当日净值折算(与手工申购在途完全同链路)。
                        # _enqueue_pending_buy 是 web 层函数,校验失败抛 HTTPException;
                        # 单只失败不该打挂整轮,记 error 后跳过(与上面取净值失败同处理)。
                        try:
                            locked_rate = b.get("fee_rate", fee_rate)
                            entry = _enqueue_pending_buy(item, amount=b["amount"], fee_rate=locked_rate,
                                                         buy_date=b["date"], src=BUY_ORIGIN_DCA_PREDICTION)
                            if hk_mutual.is_mutual(code):
                                entry["mutual_hk"] = b["mutual_hk"]
                        except Exception as e:
                            logger.error("%s 定投在途入队失败 %s: %s", code, b["date"], e)
                            # ★ codex review P1:失败必须**保留游标** —— 否则队列没进去、
                            # 游标却已越过这些日期,后续再也不会补,静默永久漏账(实测
                            # pending_buys 容器非法时两笔全被拒,dca_last 仍从 07-27 推到 07-29)。
                            enqueue_failed = True
                            had_enqueue_failure = True
                            continue
                        logger.info("%s 定投在途入队 %s ≈%s 元 申购费率 %s", code, b["date"], b["amount"],
                                    locked_rate if hk_mutual.is_mutual(code) else _fee_text(fees, code))
                        # 入队本身就是要落盘的状态变更,不能只靠游标推进来置 changed。
                        changed = True
                        pending_total += 1
                # 推进游标(境内=最新净值日 / 海外=最后一个已考察交易日):即便本轮无买入也推进,
                # 保持窗口紧凑;new_last 必 >= cur_last(latest_nav 单调),故不回退游标。
                # new_last 真值守门:无净值(new_last 可能为 None)时不写,避免把游标抹成 None。
                # ★ codex review P1:有任何一笔在途入队失败就**不推进游标**,下轮重试;
                # 已成功入队的那些下轮会被 _occupied_dates 幂等跳过,不会重复。
                if enqueue_failed:
                    logger.warning("%s 有在途入队失败,本轮保留游标 dca_last=%s 待下轮重试",
                                   code, cur_last)
                elif result["new_last"] and (not cur_last or result["new_last"] > cur_last):
                    item["dca_last"] = result["new_last"]
                    changed = True
                # v1.14.3:整段补完的旧计划段删掉(游标已推过它们的 until);都补完且没有现行计划时连游标一起删。
                if not enqueue_failed and _drop_prev_segments(item, result.get("prev_done")):
                    changed = True
                    logger.info("%s 旧定投计划已补记到 %s", code, result.get("prev_done"))
            except Exception as e:  # noqa: BLE001 —— 逐只隔离,原因进日志与报告
                item.clear()
                item.update(snapshot)
                applied_total, pending_total, changed, had_enqueue_failure = counters_before
                if not isinstance(e, _FundRollback):
                    logger.exception("%s 定投落账失败,这只基金本轮已恢复原样", code)
                    _fail(code, f"落账失败({type(e).__name__})")
                continue
        if changed:
            store.save_funds(fresh)
    if skipped_identity_drift:
        print(f"[警告] 基金锚或市场身份在计划后变化，跳过 {', '.join(skipped_identity_drift)}；"
              "未为这些基金记账或推进游标，下轮按新市场重新取数。")
    if failed:
        print(f"[警告] 本轮有 {len(failed)} 只基金没做完(不生成 / 不推进游标,下轮重试):"
              + ";".join(f"{c} {why}" for c, why in failed.items()))
    if had_enqueue_failure:
        print(
            f"[警告] 已写入 {applied_total} 笔定投买入、{pending_total} 笔在途申购到 "
            f"{store.username}/funds.json；另有在途入队失败，游标已保留待下轮重试。")
        # 非零只表达本轮未全部完成；main 会继续处理其余用户并聚合返回码，不会中断整轮。
        return 1
    print(f"[完成] 已写入 {applied_total} 笔定投买入、{pending_total} 笔在途申购到 {store.username}/funds.json。")
    return 1 if (skipped_identity_drift or failed) else 0


if __name__ == "__main__":
    sys.exit(main())
