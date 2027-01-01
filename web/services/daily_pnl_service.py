"""当日收益派生(v1.6.10 P1 从 web/fund_ops.py 迁来)。

迁移理由:fund_ops.py 724 行,_compute_position_daily_pnl(135 行)+
_aggregate_summary_daily_pnl(72 行)+ _classify_pnl_confidence(25 行)
是组合最核心的正确性点(v1.5.0 codex review P1/P2 + v1.6.0 三态 status +
v1.6.8 P0-2 locked_intraday 都在这两个函数里),但混在 fund_ops 一千行
工具函数里,改任一笔很难看清完整 daily pnl 派生路径。

抽出独立 module 后:
- 对外 payload 字段严格不变(下方两个函数 return 结构跟原 v1.6.8 一致)
- web.fund_ops._build_positions_from_cache 通过 import 调用,无行为变更
- tests/test_api_routes.py(TestDailyPnlV15 / TestDashboardContractV14 /
  TestEstimatedLockedV168 等)切 import path 即可,断言不动

下一步可选(本批不做):本 module 内函数命名去 underscore(_compute_*) →
正常 public API(compute_*),但这会让 test 也要改命名,trade-off 不划算。
"""

import decimal
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from core.money import is_dirty_zero, strict_decimal
from core.hk_mutual import daily_excluded
from core.mutual_identity import actual_of, is_mutual
from core.safe_num import safe_finite, strict_finite
# v1.10.21 T42:本模块所有「金额 / 比率 Decimal → float」出口一律走 safe_finite ——
# Decimal 算术不溢出(1e310 份额是合法有限值),但 float(Decimal) 会静默成 inf,再到
# DecimalJSONResponse(allow_nan=False)炸成 500。非有限 → None(缺值留空,不按 0)。
from core.timeutil import BJT, parse_ymd
from core.valuation import (
    champion_model, display_evidence, holding_basket, nav_alignment, official_sanity,
    overnight_identity, regions, session_schedule,
)
from core.valuation import overseas_sessions as osx
from core.valuation import shadow as valuation_shadow
from core.valuation.constants import _DISPLAY_POLICY_VERSION, _DISPLAY_STATUS_RECORDED
from web.decimal_utils import D
from web.fund_sanitizer import container_entries, history_rows, legacy_pending_sell_row, pending_sell_rows, rows_of
from web.services.valuation_semantics import derive_data_status, is_lifecycle_source

_D_ZERO = Decimal("0")
_D_HUNDRED = Decimal("100")


def _holding_runtime_source_allowed(
    cache_entry,
    state,
    code=None,
):
    """Gate persisted holding output with the same contract used by monitor replay."""
    return valuation_shadow.holding_runtime_state_allowed(cache_entry, state, code)


# 展示行标记:所属市场今天开市、指数行情却停在更早的日期。只在本次投影内使用，不进页面数据。
_QUOTE_STALE = "_quote_stale"


def _no_estimate(row) -> bool:
    """v1.15.2「不估」:引擎行带了这个标记(展示开关设成不估、官方净值还没公布),下游就不从盘中快照、
    待配对槽里取模型值——今日预估、海外估值列、卖出补差、披露预览都只回显官方。"""
    return isinstance(row, dict) and row.get("no_estimate") is True


def _mutual_unverified_day(code, act, target):
    """官净单价已到但含息涨跌仍待核。仅拦截对应净值日，后续日期仍可独立估值。"""
    if not target or not is_mutual(code) or not isinstance(act, dict):
        return False
    facts = act.get("mutual_days")
    fact = facts.get(target) if isinstance(facts, dict) else None
    if isinstance(fact, dict) and fact.get("state") != "verified":
        return True
    return act.get("date") == target and bool(act.get("rate_pending") or strict_decimal(act.get("rate")) is None)


def _usable_intraday_snapshot(cache_entry, code=None):
    """Return a snapshot only while its source remains a valid runtime output."""
    snapshot = cache_entry.get("intraday_pnl_snapshot") if isinstance(cache_entry, dict) else None
    if not isinstance(snapshot, dict):
        return None
    if not _holding_runtime_source_allowed(
        cache_entry,
        snapshot,
        code,
    ):
        return None
    return snapshot


def _quote_moment(value):
    """报价时刻(北京时间，到分或到秒)→ datetime;空的、读不懂的为 None。行情只给日期时引擎就只写日期，按当天零点算:
    证明得了是哪天的行情，证明不了是不是收盘价。"""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except (TypeError, ValueError):
            continue
    return None


def _valid_hk_quote(value, today_ymd, through, *, require_close) -> bool:
    """快照与冻结回放共用同一报价校验。through 为投影的北京时间 HHMMSS，旧调用也可只给到分。"""
    moment = _quote_moment(value)
    if moment is None or moment.strftime("%Y%m%d") != today_ymd:
        return False
    clock = moment.strftime("%H%M%S")
    if through is not None and clock > through.ljust(6, "0"):
        return False
    return not require_close or clock[:4] >= session_schedule.session_close_hhmm("hk", today_ymd)[:4]


def _today_snapshot(cache_entry, row, code, today_ymd, now):
    """展示可用的当日快照(「不估」的行恒 None)。

    快照按写入日记 date，盘前写下的一份装的可能还是上一交易日的行情。港股锚在开市日、引擎这轮又给不出当天估值时，
    要快照自己的报价时刻能证明是今天的行情才用:没写时刻、读不懂、不是今天、比现在还晚的都不用;指数行情明确停在更早
    日期的(`without_stale_quote` 打的标)，只认今天收盘之后的报价。`now` 是本次投影的北京时间，None(旧调用)时只是不核
    「比现在还晚」。"""
    if _no_estimate(row):
        return None
    snapshot = _usable_intraday_snapshot(cache_entry, code)
    row = row if isinstance(row, dict) else {}
    stale = row.get(_QUOTE_STALE)
    if snapshot is None or (row.get("is_today_real") and not stale) or not hk_open_day(row, today_ymd, cache_entry):
        return snapshot
    through = None if now is None else (now.astimezone(BJT) if now.tzinfo else now).strftime("%H%M%S")
    return snapshot if _valid_hk_quote(snapshot.get("est_time"), today_ymd, through, require_close=stale) else None


def _official_echo_rate(value):
    """v1.10.13:官方 echo 行可用的「当日涨幅」—— 有限数才算数,否则 None。

    相对旧闸 `isinstance(rate, (int, float))` **只收紧不放宽**:
    - 显式排 `bool`(`isinstance(True, int)` 为真,旧闸会凭空造出「官方 +1.00%」),
      与 `core.money` 金额域 / `optional_finite_float` 展示域两处的既有口径一致;
    - 再过 `safe_finite` 排掉 NaN / ±inf / 超大 JSON 整数(它们进 payload 会被
      `json.dumps(allow_nan=False)` 打成 500);
    - **不**换成 `optional_finite_float`:那个会放行 `"0.5"` 这类字符串,是放宽,
      本批只做收紧。

    独立 Review 提示 2 后:判据本体收口到 `core.safe_num.strict_finite`(同批的盘后失真
    守门 raw 读取漏排 bool,就是因为这条判据被各写一遍)。本函数保留为语义命名的薄壳。
    """
    return strict_finite(value)


def _overnight_anchor(row=None, cache_entry=None):
    """隔夜身份判据的结构证据(B 批,方案 §4.5):cache `strategy.anchor` 优先(cache 真源),其次
    monitor result row 的 `anchor_code`(每轮从同一 strategy 写入);都拿不到返回 None,
    `overnight_identity.classify` 即只剩显式配置 + 名称白名单两档证据(无配置时与旧行为逐位相同)。"""
    strategy = cache_entry.get("strategy") if isinstance(cache_entry, dict) else None
    anchor = strategy.get("anchor") if isinstance(strategy, dict) else None
    if not isinstance(anchor, str) or not anchor:
        anchor = row.get("anchor_code") if isinstance(row, dict) else None
    return anchor if isinstance(anchor, str) and anchor else None


def _is_overnight(name, row=None, cache_entry=None, code=None):
    """本模块隔夜市场判定的单一入口(B 批 §4.3 三档,`overnight_identity`):真 us 锚 / 显式美股
    净值适用日配置(代理锚基金)不因展示名称删掉关键字而失效;其余按名称白名单;身份不可证实
    (海外锚 + 纯境内名)的展示层按现状回落白天市场 —— 不扩大产品展示范围,只在学习链保守阻止。"""
    code = code or (row.get("code") if isinstance(row, dict) else None)
    return overnight_identity.is_overnight_target(name, _overnight_anchor(row, cache_entry), code)


def _official_lag_overdue(act, today_ymd, *, code=None) -> bool:
    """v1.9.19 慢披露闸(单一真源):act.date 的下一 A 股交易日仍早于今日 → 官净落后 ≥2 交易日(FOF T+2 类)。

    复用 next_china_workday_yyyymmdd(节假日感知,未覆盖年份降级 weekend-only);日期串非法时 helper
    原样返回,比较结果安全落 False。`_should_echo_yesterday` 与均值估算资格共用。
    """
    if not (isinstance(act, dict) and isinstance(act.get("date"), str) and isinstance(today_ymd, str)):
        return False
    act_ymd = act["date"].replace("-", "")
    if is_mutual(code):
        from core.valuation.mutual_sessions import preceding_joint
        previous = preceding_joint(today_ymd)
        return previous is None or act_ymd != previous.strftime("%Y%m%d")
    return bool(len(act_ymd) == 8 and regions.next_china_workday_yyyymmdd(act_ymd) < today_ymd)


def _day_mean_estimate_rate(row, today_ymd, act, *, name=None, cache_entry=None, code=None):
    '债基「均值」今日估算率。'
    if not isinstance(row, dict) or row.get("est_source") != "均值" or row.get("est_rate_raw_fallback"):
        return None
    if not isinstance(today_ymd, str) or len(today_ymd) != 8 or _digits8(row.get("effective_date")) != today_ymd:
        return None
    if regions.same_or_next_china_workday_yyyymmdd(today_ymd) != today_ymd:
        return None
    if (_official_lag_overdue(act, today_ymd, code=code or row.get("code"))
            or _is_overnight(name or row.get("name"), row, cache_entry, code=code)):
        return None
    rate = strict_finite(row.get("est_rate"))
    return D(rate) if rate is not None else None


def _should_echo_yesterday(act, row, snapshot_is_today, today_dash, name=None, anchor=None, code=None):
    'v1.6.60:echo(当日收益显示 actual.date 那天已确认 PnL)的**单一真源**判定。'
    if not (isinstance(act, dict) and isinstance(act.get("date"), str) and act["date"] < today_dash):
        return False
    row = row or {}
    is_overnight = overnight_identity.is_overnight_target(
        name or row.get("name"), anchor if anchor is not None else _overnight_anchor(row),
        code or row.get("code"),
    )
    today_ymd = today_dash.replace("-", "") if isinstance(today_dash, str) else today_dash
    # v1.12.36:债基「均值」今日估算也算今日估值,白天市场不再回显上一确认日。
    has_today_live = bool(
        snapshot_is_today or row.get("is_today_real")
        or _day_mean_estimate_rate(row, today_ymd, act, name=name, code=code) is not None
    )
    # v1.9.19 慢披露闸:act.date 下一 A 股交易日仍早于今日 → 官净慢 ≥2 交易日(FOF T+2 类)。
    lag_overdue = _official_lag_overdue(act, today_ymd, code=code or row.get("code"))
    return is_overnight or lag_overdue or not has_today_live


def _overseas_next_confirm_estimate(cache_entry, row, today_ymd, name=None, code=None,
                                    closed_session=None):
    'v1.6.60 → v1.8.17:海外隔夜基金 echo 行的「未确认日估值」选槽。'
    cache_entry = cache_entry or {}
    row = row or {}
    runtime_code = code or row.get("code")
    # v1.6.61:只隔夜市场(美股/欧洲/全球)走未确认日 pending —— 白天市场(港/日本/A)
    # 当天出净值、有今日实时,不该回看 pending(交上层 has_today_live 显示今日)。
    if not _is_overnight(name or row.get("name"), row, cache_entry, code=runtime_code):
        return None
    act = actual_of(cache_entry, runtime_code) or {}
    act_date = act.get("date")
    if not isinstance(act_date, str):
        return None
    act_ymd = act_date.replace("-", "")
    if len(act_ymd) != 8:
        return None
    pending = cache_entry.get("pending_estimates") or {}

    def _slot_result(day_ymd):
        slot = pending.get(day_ymd)
        if not isinstance(slot, dict) or slot.get("rate") is None:
            return None
        model_shadow = slot.get("model_shadow")
        model_snapshot = (
            model_shadow.get(holding_basket.MODEL_NAME)
            if isinstance(model_shadow, dict) else None
        )
        fingerprint = (
            model_snapshot.get("basket_fingerprint")
            if isinstance(model_snapshot, dict) else ""
        )
        runtime_state = {
            **slot,
            "est_source": slot.get("source"),
            "formula_version": (
                slot.get("raw_formula_version")
                or (
                    model_snapshot.get("formula_version")
                    if isinstance(model_snapshot, dict) else ""
                )
            ),
            "basket_fingerprint": (
                slot.get("raw_basket_fingerprint") or fingerprint
            ),
        }
        if not _holding_runtime_source_allowed(
            cache_entry,
            runtime_state,
            runtime_code,
        ):
            return None
        # v1.9.26:slot 来自 cache 的 pending_estimates(可手改),原先超大整数在 float() 崩。
        # 顺带把 slot["rate"] 改成 .get() —— 旧写法缺键时抛的是 KeyError,而 except 只捕
        # (TypeError, ValueError),同样会逃逸;正常路径行为不变。
        # v1.9.27:优先消费**成对**的展示口径(display_rate + display_source)。槽位的
        # rate/source 是 raw 训练口径(v1.9.3 拆双轨时本消费方漏改),fit β 生效后直接读它
        # 会回显「raw 数值 + 校准标签」。两者必须同时存在才算完整 display 对;缺任一
        # (老槽 / 休市摘章 / 未盖章轮次)整体回退 raw 对,不混搭。
        disp_rate = safe_finite(slot.get("display_rate"))
        disp_source = slot.get("display_source")
        if disp_rate is not None and disp_source:
            rate, source = disp_rate, disp_source
        else:
            rate, source = safe_finite(slot.get("rate")), slot.get("source")
        if rate is None:
            return None
        day_dash = f"{day_ymd[:4]}-{day_ymd[4:6]}-{day_ymd[6:8]}"
        return rate, day_dash, source

    # v1.8.17 主选:最近已收盘 US session → mode-aware 净值日(未确认才展示)。
    # 周末边界:next-day 模式周六看到的目标是下周一净值日(周五夜盘落账周一),标注即周一 ——
    # 净值日语义连续,允许"未来日期"标注(那场 session 已收盘、值已冻结)。
    session = closed_session or nav_alignment.last_closed_us_session()
    mode = nav_alignment.us_nav_day_mode(runtime_code)
    target = nav_alignment.us_session_nav_date(session, mode)
    target_valid = isinstance(target, str) and len(target) == 8
    if target_valid and target > act_ymd:
        got = _slot_result(target)
        if got is not None:
            return got
    # 回退(v1.6.60 原逻辑):next_confirm 已是今日/未来 → 不滞后(HK / 仅 1 日 lag),
    # echo 上一确认即可;槽缺失(dev 机当日没跑 monitor 等)→ 返 None 优雅回退 echo。
    next_confirm = regions.next_china_workday_yyyymmdd(act_ymd)
    if not (isinstance(today_ymd, str) and next_confirm < today_ymd):
        return None
    # codex round-2 P2-1 回退闸:next_confirm 晚于「最近已收盘 session」净值日(target)时,
    # 那一日的 session 还在途(北京跨零点 00:00~04:00 窗口:today 已 +1、美股未收)——
    # 「本函数不选中在途 session」对回退路径同样成立,压回 echo 已确认;美股收盘(04:00)后
    # target 自然滚到该日,主选接管。≤ target 的回退(假日洞/引擎缺跑的补位)照旧。
    # (估值列的在途展示走 `_overseas_selection` / `_overseas_display_estimate` 另一条路径,不放宽本闸。)
    # §7(v1.10.22):代理锚零点后翻页**不改本闸** —— `_overseas_selection` 已把目标滚到在途场
    # 映射的净值日并以该日历日作 closed_session 传入,主选直接命中;即便主选槽缺失,
    # next_confirm ≤ 滚后 target 恒成立(target > act 且为 A 股交易日),本闸自然放行。
    if target_valid and next_confirm > target:
        return None
    return _slot_result(next_confirm)


# v1.10.14 估值列在途分支的固定来源标签。裸值「拟合·盘中」+「(海外)」后缀 —— 后缀约定
# 与 frontend/src/format.ts::srcShort 一致(它先剥 `(海外)` 再查裸值映射表)。
_INFLIGHT_EST_SOURCE = "拟合·盘中(海外)"


def _inflight_slot_updated_hhmm(slot):
    """从 pending 槽的 updated_at("YYYY-MM-DD HH:MM",v1.10.14 monitor 写)取「截至 HH:MM」。

    老槽 / 手改 cache 无此键或格式不对 → 返回 ""(文案退化为不带时间),绝不猜时间:
    槽里没有别的时间戳,而 row 的 est_time 在北京 21:30~24:00 被隔夜 carry 冻结回今晨快照,
    拿它当「截至」会给出一个比实际早好几小时的假时刻。
    """
    raw = slot.get("updated_at") if isinstance(slot, dict) else None
    if not isinstance(raw, str):
        return ""
    tail = raw.strip()[-5:]
    if len(tail) == 5 and tail[2] == ":" and tail[:2].isdigit() and tail[3:].isdigit():
        return tail
    return ""


_COMPOUND_EST_SOURCE = "拟合·累计(海外)"
_COMPOUND_INFLIGHT_EST_SOURCE = "拟合·累计·盘中(海外)"
# v1.10.23 假期 FX 保底分层 L3 的参考态标签(设计稿 §7)。独立展示状态,不伪装成普通收盘估值:
# 值来自「仅指数变动 + FX 因子 1.0」的占位假设,confidence 恒 low。前端 format.ts 同步映射。
_REFERENCE_EST_SOURCE = "拟合·参考(海外)"
_COMPOUND_REFERENCE_EST_SOURCE = "拟合·累计·参考(海外)"

# 场次不缺、但有记录对不上时的说明(`completeness_reason` 见 overseas_sessions.derive_target_accumulation)。
_PARTIAL_REASON_TEXT = {
    "unexpected_session": "记录里有不属于这个净值日的场次",
    "mapping_mismatch": "有场次记录对应的净值日与现行规则不符",
    "mode_mismatch": "有场次记录的净值日口径与当前设置不同",
}
# 不能复利累计的原因(`compound_block` 冒号前的种类)
_COMPOUND_BLOCK_TEXT = {
    "source_incompatible": "来源不可复利",
    "formula_mismatch": "各场估值算法版本不一致",
    "anchor_mismatch": "各场跟踪锚不一致",
    "index_rate_missing": "缺少指数涨跌幅",
    "arithmetic_error": "累计计算异常",
}


def _compound_block_text(block):
    """`compound_block` 内部代号 → 中文；来源不可复利的附上场次日期，未登记的给通用说法。"""
    kind, _, detail = str(block or "").partition(":")
    text = _COMPOUND_BLOCK_TEXT.get(kind, "场次记录异常")
    if kind == "source_incompatible" and detail:
        text += f"({'、'.join(_today_dash(day) for day in detail.split(','))})"
    return text


@dataclass
class OverseasEstimate:
    """一只海外基金在某用途(估值列 / 当日收益)下的展示派生结果。

    `rate` 是展示涨幅(单场 = 既有槽读取值,一字不改;多场 = Decimal 复利后 4 位);
    `complete` 为 False 时 `rate` 只能作「已记录部分」明细,`amount()` 恒 None、
    `estimated_nav` 恒 None —— 不完整片段不进主金额 / 头条合计,也不按 0 凑完整。
    """
    target: str                      # YYYYMMDD
    rate: float | None
    source: str
    kind: str                        # single | compound | legacy
    state: str                       # select_display_target.state
    includes_inflight: bool
    updated_hhmm: str
    confidence: str
    reason: str
    complete: bool
    acc: object = None               # osx.TargetAccumulation | None
    base: object = None              # osx.BaseChain | None
    growth: Decimal | None = None
    estimated_nav: Decimal | None = None
    detail: dict | None = None
    # v1.10.23:该展示值是否是「缺汇率」的参考态(§7)。头条 tooltip「含参考 K 只」用。
    reference: bool = False

    @property
    def target_dash(self):
        return _today_dash(self.target)

    @property
    def amount_available(self) -> bool:
        return bool(self.complete and self.base is not None and self.base.available
                    and self.growth is not None)

    def amount(self, shares, market_val=None):
        """预估金额 = 份额 × 起点净值 × (growth − 1)。

        起点 = 最近官净(official)且调用方给了 `market_val`(= 份额 × 最新官净)时,单场直接
        用既有 `market_val × rate / 100`(逐位不变),多场用 `market_val × (growth − 1)`;
        起点由前序未确认日串接推算(estimated_chain)时用 `份额 × 起点净值`。"""
        if not self.amount_available:
            return None
        try:
            if self.base.base_kind == osx.BASE_OFFICIAL and market_val is not None:
                principal = D(market_val)
            else:
                principal = D(shares) * D(self.base.base_nav)
            if self.kind == osx.VALUE_COMPOUND:
                return principal * (self.growth - Decimal("1"))
            return principal * D(self.rate) / _D_HUNDRED
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            return None


def _overseas_selection(cache_entry, row, today_ymd, *, name, code, closed_session,
                        inflight_session, purpose):
    '选「展示哪个净值日、累计到哪一场」,并校验在途场确有本场记录(否则不开新场)。'
    cache_entry = cache_entry or {}
    row = row or {}
    if not _is_overnight(name or row.get("name"), row, cache_entry, code=code):
        return None, None, False, ""
    act = actual_of(cache_entry, code) or {}
    act_ymd = _digits8(act.get("date")) if isinstance(act.get("date"), str) else ""
    if not act_ymd:
        return None, None, False, ""
    mode = nav_alignment.us_nav_day_mode(code or row.get("code"))
    closed = closed_session or nav_alignment.last_closed_us_session()
    session_aware = osx.entry_is_session_aware(cache_entry)
    if session_aware:
        inflight = inflight_session if not row.get("market_closed_today") else None
    else:
        inflight = inflight_session
    sel = osx.select_display_target(
        mode=mode, act_ymd=act_ymd, closed_session=closed, inflight_session=inflight,
        today_bjt_ymd=today_ymd, purpose=purpose, session_aware=session_aware,
    )
    if sel is not None and sel.include_inflight:
        pending = cache_entry.get("pending_estimates") or {}
        rec = osx.session_records(pending.get(sel.target)).get(sel.inflight_session)
        if not (isinstance(rec, dict) and rec.get("phase") == osx.PHASE_INFLIGHT):
            # 钟点到了但只有上一场行情(在途场未记录)→ 不开新场,回落已收盘选择
            sel = osx.select_display_target(
                mode=mode, act_ymd=act_ymd, closed_session=closed, inflight_session=None,
                today_bjt_ymd=today_ymd, purpose=purpose, session_aware=session_aware,
            )
    return sel, mode, session_aware, act_ymd


def _legacy_closed_estimate(cache_entry, row, today_ymd, *, name, code, closed_session):
    """既有单槽读取(display 对优先、回退 raw、含 v1.6.60 next_confirm 回退)→ (rate, target8, source)。"""
    legacy = _overseas_next_confirm_estimate(
        cache_entry, row, today_ymd, name, code=code, closed_session=closed_session,
    )
    if legacy is None:
        return None
    rate, day_dash, src = legacy
    target = _digits8(day_dash)
    if not target:
        return None
    return rate, target, (src or "拟合(海外)")


def _closed_us_champion(slot, candidate, acc):
    """只认收盘单场已盖章的人民币预测，原拟合的汇率状态仍由场次记录留给学习闸。"""
    if (candidate is None or acc.multi_session or acc.includes_inflight or len(acc.used) != 1
            or not champion_model.current_takeover(slot, _DISPLAY_POLICY_VERSION)):
        return False
    model = slot["display_model"]
    return (
        model["lab"] == "us"
        and slot.get("display_status") == _DISPLAY_STATUS_RECORDED
        and regions.is_real_us_anchor(slot.get("display_anchor"))
        and slot["display_anchor"] == acc.used[0].get("anchor")
        and candidate[0] == strict_finite(slot.get("display_rate"))
        and candidate[1] == slot.get("display_source") == champion_model.source_for_model(model, slot.get("source"))
    )


def _overseas_display_estimate(cache_entry, row, today_ymd, *, name=None, code=None,
                               closed_session=None, inflight_session=None, purpose):
    '海外隔夜基金「未确认净值日」的统一展示派生(估值列与当日收益共用,只差 purpose)。'
    cache_entry = cache_entry or {}
    row = row or {}
    if _no_estimate(row):
        return None                                   # v1.15.2「不估」:不拿待配对槽里的模型值,调用方回落官方回显
    fund_name = name or row.get("name")
    runtime_code = code or row.get("code")
    sel, mode, session_aware, act_ymd = _overseas_selection(
        cache_entry, row, today_ymd, name=fund_name, code=runtime_code,
        closed_session=closed_session, inflight_session=inflight_session, purpose=purpose,
    )
    if sel is None or not sel.target > act_ymd:
        return None
    pending = cache_entry.get("pending_estimates") or {}

    # R3 P1:假期 FX 保底分层的**读侧**开关在这里读一次,随后透传给所有纯函数
    # (overseas_sessions 保持零 env 依赖的契约,不 import shadow —— 会成环)。
    # 关闭时 L2/L3 场在派生里按「缺最终行情」拒收 → 主值留空、不出参考态,
    # 展示回到 v1.10.22 的留空口径(已写入的保底样本仍由槽级 learning_block 挡住学习)。
    fallback_enabled = valuation_shadow.fx_fallback_enabled()

    def _acc_for(target8, cutoff, include_inflight, inflight):
        return osx.derive_target_accumulation(
            pending.get(target8), target=target8, mode=mode, cutoff_session=cutoff,
            include_inflight=include_inflight, inflight_session=inflight,
            session_aware=session_aware, fallback_enabled=fallback_enabled, entry=cache_entry,
        )

    # —— 1. 选定最终目标并取「候选值」(尚未裁决完整性) ——
    target = sel.target
    acc = _acc_for(sel.target, sel.cutoff_session, sel.include_inflight, sel.inflight_session)
    slot = pending.get(sel.target)
    candidate = None          # (rate, source, kind, updated_hhmm)
    if sel.include_inflight:
        raw = safe_finite(slot.get("rate")) if isinstance(slot, dict) else None
        if raw is not None:
            candidate = (raw, _INFLIGHT_EST_SOURCE, osx.VALUE_SINGLE, _inflight_slot_updated_hhmm(slot))
    if candidate is None and not (session_aware and acc.multi_session):
        legacy = _legacy_closed_estimate(
            cache_entry, row, today_ymd, name=fund_name, code=runtime_code,
            closed_session=sel.cutoff_session if not sel.include_inflight else closed_session,
        )
        if legacy is not None:
            rate, legacy_target, src = legacy
            candidate = (rate, src, osx.VALUE_SINGLE, "")
            if legacy_target != target:
                # v1.6.60 next_confirm 回退命中了另一个净值日:完整性按该日重新裁决(P1-2c)
                target = legacy_target
                slot = pending.get(target)
                acc = _acc_for(target, osx._FAR_FUTURE_SESSION, False, None)
            # R5 P1:legacy 路径读的是槽**顶层** rate / display 对,完全绕过场次派生 ——
            # 该槽(或回退命中的那个槽)带保底出身时,这个 candidate 本身就是被开关拒掉
            # 的那个值,连「已记录部分」都不许当。源头掐掉,后面所有出口自然全空。
            if getattr(acc, "fallback_rejected", False):
                candidate = None
    multi = session_aware and acc.multi_session
    if multi and candidate is not None and candidate[2] == osx.VALUE_SINGLE and not sel.include_inflight:
        candidate = None      # 回退命中的是多场目标:不能拿旧槽单场值当完整累计
    if multi and candidate is None and acc.legacy_slot and not getattr(acc, "fallback_rejected", False):
        # 升级前写入的单场槽落在多场目标上:值可作明细,但只能标「完整性待确认」
        # (R5 P1:带保底出身的槽已在派生层摘掉 legacy 豁免,这里再守一道)
        legacy = _legacy_closed_estimate(
            cache_entry, row, today_ymd, name=fund_name, code=runtime_code,
            closed_session=closed_session,
        )
        if legacy is not None and legacy[1] == target:
            candidate = (legacy[0], legacy[2], osx.VALUE_LEGACY, "")
        elif isinstance(slot, dict) and safe_finite(slot.get("rate")) is not None:
            candidate = (safe_finite(slot.get("rate")), str(slot.get("source") or "拟合(海外)"),
                         osx.VALUE_LEGACY, "")

    # —— 2. 完整性裁决(真外盘 us 锚基金统一按最终目标的场次记录) ——
    n = acc.session_count
    inflight_note = ",其中 1 场盘中" if acc.includes_inflight else ""
    hhmm = acc.as_of[-5:] if isinstance(acc.as_of, str) and len(acc.as_of) >= 5 else ""
    if getattr(acc, "fallback_rejected", False):
        # R6 P1:拒收优先于 session_aware / legacy 两条豁免 —— 代理锚路径(基金改锚后
        # 读历史 L2/L3 槽)与日历未覆盖路径此前都会绕过关闭开关照常出值。
        # 专门的拒收文案:不再借用「缺 N 场」(那个 N 是拼出来的,早返回时根本没数过场次)。
        complete = False
        incomplete_reason = f"{_today_dash(target)} 保底估值已关闭,该日不展示"
    elif acc.completeness_reason == osx.REASON_FX_SESSION_MISMATCH:
        # 旧版可能已把次日汇率写到槽顶层，不能再把该值当作已记录部分。
        candidate = None
        complete = False
        incomplete_reason = f"{_today_dash(target)} 汇率报价与场次不符，估值待确认"
    elif not session_aware:
        complete = candidate is not None
        incomplete_reason = ""
    elif acc.legacy_slot and not multi:
        complete = candidate is not None      # 升级窗口兼容:无场次证据的单场旧槽沿用既有值
        incomplete_reason = ""
    else:
        complete = acc.available
        if acc.compound_block:
            incomplete_reason = f"{_today_dash(target)} 累计不可用:{_compound_block_text(acc.compound_block)}"
        elif acc.completeness == osx.PARTIAL and not acc.missing and acc.completeness_reason in _PARTIAL_REASON_TEXT:
            # 不缺场、但有记录对不上:照实说原因，不借用「缺少 N 场」(此时 N 数出来是 0 或被拒的记录数)
            incomplete_reason = (f"{_today_dash(target)} {'累计' if multi else ''}估值不完整:"
                                 f"{_PARTIAL_REASON_TEXT[acc.completeness_reason]}(已记录 {n} 场{inflight_note})")
        elif acc.completeness == osx.PARTIAL:
            missing_n = len(acc.missing) or len(acc.issues)
            stale = {sd for sd, why in acc.issues if why == "final_quote_missing"}
            what = ("上一场只有盘中样本,缺" if (stale and all(m in stale for m in acc.missing))
                    else "缺少")
            incomplete_reason = (f"{_today_dash(target)} {'累计' if multi else ''}估值不完整:{what} "
                                 f"{missing_n} 场(已记录 {n} 场{inflight_note})")
        elif acc.completeness == osx.UNKNOWN:
            if acc.legacy_slot:
                why = "升级前单场记录,应有多场"
            elif acc.completeness_reason == "invalid_session_records":
                why = "场次记录损坏或版本不兼容"
            elif acc.completeness_reason == "calendar_uncovered:CN":
                why = "中国交易日历未覆盖,净值日归属待确认"
            else:
                why = "交易所日历未覆盖"
            incomplete_reason = f"{_today_dash(target)} 场次完整性待确认({why};已记录 {n} 场{inflight_note})"
        elif candidate is None:
            incomplete_reason = f"{_today_dash(target)} 累计估值缺失(无已记录场)"
        else:
            incomplete_reason = ""

    # —— v1.10.23 参考态判定(设计稿 §7)——
    # `acc.reference` 覆盖多场与「有场次记录的单场」;单场走 legacy 既有槽读取(无 acc.used)
    # 时再回头看该场记录的 fx_mode,两条路径都不漏。任一为真 → 独立展示状态,
    # 不伪装成普通收盘估值:标签换 `拟合·参考` 族、confidence 恒 low。
    # R3 P1:开关关闭时 `is_reference` 恒 False、L2 的 lag 文案也不出 —— 那一档展示整体退场。
    # R6 P3 契约勘误:拒收信号是 **`acc.fallback_rejected` + `completeness_reason`**,
    # `acc.issues` **不承担**这个信号(拒收在进入场次循环之前整体早返回,issues 此时恒空);
    # incomplete_reason 走上面那条专门文案,不再借用「缺 N 场」。
    champion_shown = (complete and session_aware and not sel.include_inflight
                      and _closed_us_champion(slot, candidate, acc))
    show_fit_fx = fallback_enabled and not champion_shown
    is_reference = bool(show_fit_fx and getattr(acc, "reference", False))
    _rec = None
    if show_fit_fx and not is_reference and session_aware:
        _rec = osx.session_records(pending.get(target) or {}).get(sel.cutoff_session)
        is_reference = isinstance(_rec, dict) and not osx.record_fx_known(_rec)
    fx_recovered = bool(show_fit_fx and getattr(acc, "fx_recovered", False))
    fx_unknown_n = len(getattr(acc, "fx_unknown_sessions", ()) or ())
    # L2 单场:来源标签不变、confidence 保持 medium,只在 reason 追加「汇率取收盘前 N 分钟报价」。
    close_recovery_lag = None
    if not is_reference and isinstance(_rec, dict) and osx.record_fx_mode(_rec) == osx.FX_MODE_CLOSE_RECOVERY:
        close_recovery_lag = safe_finite(_rec.get("fx_lag_seconds"))

    # —— 3. 主值 / 明细值 ——
    partial_rate = None
    # R4 P1:开关关闭而该目标带保底出身时,**被拒的那个值一分钱都不许透出** ——
    # 否则单场分支的 `partial_rate, rate = rate, None` 会把 `_legacy_closed_estimate`
    # 从槽顶层 rate / display 读到的 L2/L3 值当「已记录部分」送到前端
    # (`accumulation.ts` 渲染成「已记录部分 +x%(仅供参考,不进主估值)」),
    # 当日收益明细同样带出 —— 等于开关关了、数还在页面上。
    # R5 P1:判据改读 `acc.fallback_rejected`(派生层按**槽的出身**裁定),不再从
    # `acc.issues` 反推 —— issues 会被更早的 mapping/mode mismatch 短路,也覆盖不到
    # 「无 sessions 但槽级带 fx_mode / learning_block」的 legacy 槽。
    # 其它不完整原因(缺场 / 映射漂移)的 partial_rate 语义仍不变。
    fallback_rejected = bool(getattr(acc, "fallback_rejected", False))
    # R6 P1:拒收也算「明确不可用」—— 否则代理锚路径(session_aware=False)下
    # explicit_unavailable 恒 False,单场分支会 `return None` 回落官方 echo。
    # 回落本身不泄露保底值,但那样就说不出「保底已关闭」这个原因;
    # 显式列入后走下面的空 candidate 形状,reason 才能带出拒收文案。
    explicit_unavailable = (not complete) and (
        fallback_rejected
        or (session_aware and (slot is not None
                               or acc.completeness_reason == "calendar_uncovered:CN"))
    )
    if multi:
        # v1.10.23 Review R1 P1-2:**参考态优先于在途态**。此前 `includes_inflight` 会抢走
        # 标签,于是「已收盘场缺 FX + 当前又有在途场」这一最常见的假期形态被标成普通
        # 「拟合·累计·盘中(海外)」,「缺汇率、按汇率不变假设」整句被藏掉 —— 用户看不出
        # 这个数是占位假设算的。在途信息改为在 reason 里追加(见下方 confidence / reason 段)。
        source = (_COMPOUND_REFERENCE_EST_SOURCE if is_reference
                  else _COMPOUND_INFLIGHT_EST_SOURCE if acc.includes_inflight
                  else _COMPOUND_EST_SOURCE)
        kind = osx.VALUE_COMPOUND
        updated_hhmm = hhmm if acc.includes_inflight else ""
        rate = safe_finite(acc.rate) if (complete and acc.rate is not None) else None
        if not complete and not fallback_rejected:
            # R4 P1:`fallback_rejected` 时三条兜底全部封口 —— acc.rate 在拒收后本就为 None,
            # 但 candidate 仍可能从旧槽顶层读到被拒的 L2/L3 值,acc.used 也可能残留,
            # 故整块一起挡,不逐条补。
            if acc.rate is not None:
                partial_rate = safe_finite(acc.rate)
            elif candidate is not None:
                partial_rate = candidate[0]
            elif acc.session_count == 1:
                # 唯一一场来源不可复利:值只作明细,主值留空
                partial_rate = safe_finite(acc.used[0].get("raw_rate"))
        if not complete and candidate is not None and candidate[2] == osx.VALUE_LEGACY:
            # legacy 旧槽的标签仍照常贴(它只影响 source/kind,不透出数值);
            # 数值是否透出由上面的 partial_rate 块单独裁决。
            source, kind = candidate[1], osx.VALUE_LEGACY
        if rate is None and acc.session_count == 0 and candidate is None and not explicit_unavailable:
            return None            # 该目标一场都没记录、也没旧槽值:交调用方回落官方 echo
    else:
        if candidate is None:
            if not explicit_unavailable:
                return None
            candidate = (None, _COMPOUND_EST_SOURCE, osx.VALUE_SINGLE, "")
        rate, source, kind, updated_hhmm = candidate
        if complete and session_aware and show_fit_fx and acc.reference and acc.available:
            # 已记录单场的参考值由纯指数及整段 FX 补算派生，不能沿用槽顶层原始值。
            rate = safe_finite(acc.rate)
        if is_reference:
            # 单场参考:独立标签,不复用「拟合(海外)」这个普通收盘估值的壳。
            # R1 P1-2:**单场在途 + 参考**的组合同样走这里(不再排除 `_INFLIGHT_EST_SOURCE`)——
            # 在途只是「这一场还没收」,与「这一场没有汇率」是两件事,后者必须显式说出来。
            source = _REFERENCE_EST_SOURCE
        if not complete:
            # R4 P1:`fallback_rejected` 时这个 rate 正是被闸拒掉的 L2/L3 值
            # (candidate 来自 `_legacy_closed_estimate` 读槽顶层 rate/display),
            # 不能降级成「已记录部分」继续展示 —— 两个都置 None。
            # 保底关闭时，收盘后仍停在盘中的槽不能作为收盘日的已记录值展示。
            intraday_only = not fallback_enabled and any(why == "final_quote_missing" for _, why in acc.issues)
            partial_rate, rate = (None if fallback_rejected or intraday_only else rate), None
    if complete:
        confidence = "low" if (sel.include_inflight and acc.includes_inflight) or kind == osx.VALUE_SINGLE and updated_hhmm else "medium"
        if is_reference:


            scope = f"含 {n} 场,其中 {fx_unknown_n} 场缺 FX" if multi else f"缺 FX {fx_unknown_n or 1} 场"
            if acc.includes_inflight:
                scope += ",其中 1 场盘中"
                if hhmm:
                    scope += f",截至 {hhmm}"
            reason = (f"{_today_dash(target)} 参考估值(缺汇率,按汇率不变假设;{scope})")
            if fx_recovered:
                reason += ";汇率按假期前后报价整段补算"
            confidence = "low"
        elif multi:
            reason = f"{_today_dash(target)} 累计估值(含 {n} 场{inflight_note}"
            reason += f",截至 {hhmm})" if (acc.includes_inflight and hhmm) else ",官方净值未出)"
            confidence = "low" if acc.includes_inflight else "medium"
        elif sel.include_inflight and updated_hhmm is not None and source == _INFLIGHT_EST_SOURCE:
            reason = (f"{_today_dash(target)} 盘中估值(美股在途,截至 {updated_hhmm})"
                      if updated_hhmm else f"{_today_dash(target)} 盘中估值(美股在途)")
            confidence = "low"
        else:
            reason = f"{_today_dash(target)} 估值(官方净值未出)"
            confidence = "medium"
            if close_recovery_lag is not None:
                # L2:来源与 confidence 都不变(medium),只把「这笔汇率有多旧」说清楚。
                reason += f";汇率取收盘前 {int(close_recovery_lag // 60)} 分钟报价"
    else:
        confidence = "low"
        reason = incomplete_reason

    # —— 4. 起点净值 / 估算净值 / 明细 ——
    base = osx.derive_base_chain(
        cache_entry, target=target, mode=mode, act_ymd=act_ymd,
        act_nav=(actual_of(cache_entry, runtime_code) or {}).get("nav"), session_aware=session_aware,
        fallback_enabled=fallback_enabled,
    )
    growth = None
    if rate is not None:
        growth = acc.growth if (kind == osx.VALUE_COMPOUND and acc.growth is not None) \
            else Decimal("1") + D(rate) / _D_HUNDRED
    est = OverseasEstimate(
        reference=bool(is_reference),
        target=target, rate=rate, source=source, kind=kind, state=sel.state,
        # R1 P1-2:参考态会把 source 从 `_INFLIGHT_EST_SOURCE` 换成参考标签,所以这里不能
        # 只靠 source 判在途 —— 另认 `updated_hhmm`(只有在途候选才带它),否则参考 + 在途的
        # 单场组合会把 includes_inflight 误判成 False,头条「含在途 K 只」少记一只。
        includes_inflight=bool(sel.include_inflight and (
            acc.includes_inflight or source == _INFLIGHT_EST_SOURCE
            or (is_reference and kind == osx.VALUE_SINGLE and bool(updated_hhmm)))),
        updated_hhmm=updated_hhmm or "", confidence=confidence, reason=reason, complete=complete,
        acc=acc, base=base, growth=growth,
    )
    if est.amount_available:
        est.estimated_nav = osx.estimated_nav(base.base_nav, growth)
    if base.base_kind == osx.BASE_ESTIMATED_CHAIN and rate is not None and complete:
        est.reason += f";起点净值由 {_today_dash(base.official_nav_date)} 官净串接 {len(base.chain)} 个未确认日推算"
    elif base.base_kind == osx.BASE_UNAVAILABLE and rate is not None and complete:
        est.reason += f";起点净值链缺失({base.reason}),金额与估算净值暂缺"
    if session_aware:
        est.detail = osx.accumulation_detail(
            acc, base, estimated_nav_value=est.estimated_nav, amount_available=est.amount_available,
            partial_rate=partial_rate,
        )
        if champion_shown:
            # 保留场次与起点链，明细只解释实际展示的算法，不给已折成人民币的预测重复标注 FX。
            est.detail.update(reference=False, fx_unknown_sessions=[], fx_modes={}, fx_recovered=False,
                              fx_growth=None, formula_versions=[slot["display_model"]["formula_version"]])
        est.detail["state"] = sel.state
        est.detail["complete"] = bool(complete)
    return est


def _mutual_close_echo(entry, row, today_ymd, code):
    """白天互认跨日只回看上一共同开市日的已展示值，不重算、不回填今日收益。"""
    from core.valuation import mutual_sessions

    if (_no_estimate(row) or row.get("is_today_real") or row.get("est_source") != "官方"
            or daily_excluded(entry, code)):
        return None
    previous = mutual_sessions.preceding_joint(today_ymd, require_open=False)
    act = actual_of(entry, code)
    if not previous or not act or previous.isoformat() <= act["date"]:
        return None
    day = previous.strftime("%Y%m%d")
    pending = entry.get("pending_estimates")
    slot = pending.get(day) if isinstance(pending, dict) else None
    if (not isinstance(slot, dict) or slot.get("nav_date") != day
            or slot.get("display_status") != _DISPLAY_STATUS_RECORDED):
        return None
    anchor = entry["strategy"]["anchor"]
    if row.get("anchor_code") not in (None, "", anchor):
        return None
    if anchor == mutual_sessions.MEAN:
        if slot.get("source") != "均值":
            return None
    else:
        market = "hk" if regions.is_real_hk_anchor(anchor) else "cn"
        if slot.get(f"{market}_close") != {"anchor": anchor, "session_date": day}:
            return None
    source = slot.get("display_source")
    rate = strict_finite(slot.get("display_rate"))
    raw = strict_finite(slot.get("rate"))
    if not isinstance(source, str) or not source or source == "官方" or rate is None or raw is None or rate <= -100:
        return None
    # 中间还有未披露的净值日时，单日涨幅仍可展示，不能拿更早的单价推算估值净值。
    base_day = mutual_sessions.preceding_joint(day)
    nav = None
    if base_day and base_day.isoformat() == act["date"]:
        nav = D(act["nav"]) * (Decimal(1) + D(rate) / _D_HUNDRED)
    return {
        "est_rate": rate, "est_rate_raw": raw, "est_nav": nav, "est_source": source,
        "est_time": previous.isoformat(), "effective_date": previous.isoformat(),
        "confidence": "medium", "confidence_reason": "上一共同开市日估值，官方净值待披露",
        "market_closed_today": None, "est_rate_raw_fallback": False,
    }


# 这一行今天没有可用的模型估值时，跟着它一起作废的衍生字段(区间、偏移、校准、候选、汇率调整)。
_NO_MODEL_TODAY = {
    "is_today_real": False,
    "est_rate_low": None, "est_rate_high": None,
    "est_rate_band": None, "est_rate_band_source": None, "est_rate_band_n": None,
    "error_offset": None,
    # v1.9.27 codex review:β 元数据同属「今日模型估值」衍生物。api_service 是**先投影
    # 再 update**,不清就会出现「官方/昨日 echo 的数值 + 今日 β」,历史 pending 还可能配
    # 上另一日的 β。与上面 band/offset/candidates 同批清掉。
    "fit_amp_beta": None, "fit_amp_mae": None, "fit_amp_n": None,
    "candidates": None, "fx_adjustment_pp": 0.0, "fx_pair": None,
}


def echo_valuation_override(cache_entry, row, today_ymd, code=None, closed_session=None,
                            inflight_session=None, payload_now=None):
    'v1.6.60:海外 echo 行的估值块覆盖,让「估值涨跌」列(valuation payload 的 est_rate)。'
    row = row or {}
    if row.get("nav_reference_status"):
        return None
    cache_entry = cache_entry or {}
    name = row.get("name")
    # codex P2-1 + v1.6.61:估值列错位只发生在**隔夜市场**(美股/全球 今日盘前估值 vs 滞后官方)。
    # A 股 + 白天市场(港/日本)周末 echo(_should_echo_yesterday 无今日实时也返 True)不该被这里
    # 覆盖成「官方 echo + 清 band」—— 它们估值列本就该显示今日实时。显式隔夜闸。
    daytime = None
    if not _is_overnight(name, row, cache_entry, code=code):
        runtime_code = code or row.get("code")
        if not is_mutual(runtime_code):
            return None
        daytime = _mutual_close_echo(cache_entry, row, today_ymd, runtime_code)
        if not daytime:
            return None
    else:
        act = actual_of(cache_entry, code or row.get("code"))
        snapshot = _today_snapshot(cache_entry, row, code or row.get("code"), today_ymd, payload_now)
        snapshot_is_today = isinstance(snapshot, dict) and snapshot.get("date") == today_ymd
        today_dash = _today_dash(today_ymd)
        if not _should_echo_yesterday(act, row, snapshot_is_today, today_dash, name=name,
                                      anchor=_overnight_anchor(row, cache_entry), code=code):
            return None
    # codex P2-2:覆盖 est_rate/source 后,原 monitor row 的「今日模型估值」衍生元数据(候选
    # 快照 / FX 调整)若残留,detail 抽屉会用今日 candidates/FX 解释一个昨日官方或 06-16 估值
    # 的数值 → 自相矛盾。一并清掉(band/offset 上面已清)。
    base = dict(_NO_MODEL_TODAY)
    if daytime:
        return {**base, **daytime}
    # 未确认净值日的统一展示派生(方案 §5,estimate 为 None = 目标已确认 / 无可展示值):
    # - 常规单场:数值与 v1.10.14 逐字相同(在途取槽 raw、已收盘取 display 对 / raw);
    # - 多场(中国长假):Decimal 复利累计,标「拟合·累计(·盘中)(海外)」,不完整只给已记录部分;
    # - est_nav 改为「起点净值 × 累计因子」(起点链完整才给,否则 None);est_accumulation 带明细。
    estimate = _overseas_display_estimate(
        cache_entry, row, today_ymd, name=name, code=code,
        closed_session=closed_session, inflight_session=inflight_session,
        purpose=osx.PURPOSE_VALUATION,
    )
    if estimate is not None:
        day_dash = estimate.target_dash
        return {
            **base, "est_rate": estimate.rate, "est_rate_raw": estimate.rate,
            "est_nav": estimate.estimated_nav,
            "est_source": estimate.source,
            # 日期契约与既有 pending 分支一致:est_time / effective_date 都是**净值日**,
            # 不是「现在几点」—— 前端 quotePresentation 拿 effective_date 当估值日期显示。
            "est_time": day_dash, "effective_date": day_dash,
            "confidence": estimate.confidence, "confidence_reason": estimate.reason,
            "est_accumulation": estimate.detail,
        }
    # 否则:echo 最后确认日(HK / 1 日 lag),估值块切已确认官方
    act = act or {}
    official_rate = _official_echo_rate(act.get("rate"))
    if official_rate is not None:
        official_rate = official_sanity.display_rate(act)
    if official_rate is None:
        # ★ v1.10.13 W3:官方涨幅不可用时**绝不**回落 row.est_rate —— 那是**今日模型**
        # 估值,挂在下面那组「est_source=官方 / confidence=high / 昨日官方 echo(同源)」
        # 标签下,就是让模型数值冒充已确认官方值(等级最高的口径错位)。
        #
        # 可达性(已核实,不是理论):`_should_echo_yesterday` 只要求 `act["date"]` 是 str
        # 且早于今日,**不要求 rate 是数**;`_cache_actual` 落盘时也只校验 Mapping、不校验
        # 字段。正常链路 `monitor.get_actual_nav` 写的是 `float(JZZZL)`,所以缺 rate 只来自
        # 旧版 / 手改 cache —— 但那正是本批 B 类要守的入口。另:`isinstance(True, int)` 为真,
        # 旧闸会把 `True` 变成「官方 +1.00%」。
        #
        # 选 (b) 保 echo 形状、只置空涨幅(而非 (a) return None 让整行回落模型标签):
        # 本函数与 `_compute_position_daily_pnl` 的 echo 分支是镜像,后者此时仍按
        # `shares×(act.nav − act.base_nav)` 输出 **act.date 那天**的官方已确认收益
        # (它不读 row.est_rate,天然不会挂错标签)。若这里 return None,估值列会跳回
        # 「今日模型估值」,而当日收益列仍是昨日官方 echo —— 正是 v1.6.60 建立本函数
        # 要消除的「估值=今日 / 当日收益=昨日」日期错位。保 echo 形状则日期、官方净值、
        # 已清掉的今日模型衍生元数据全部保持官方 echo 语义,只是涨幅这一格如实留空。
        #
        # confidence 降到 low,与 `classify_confidence` 判定 #3(官方但非今日真发布 → low)
        # 同一把尺子;「官方」是 lifecycle source,`derive_model_confidence` 本就把它剥成
        # None,不会被误读成「模型很差」。
        return {
            **base, "est_rate": None, "est_rate_raw": None,
            "est_nav": act.get("nav"), "est_source": "官方", "est_time": act.get("date"),
            "effective_date": act.get("date"),
            "confidence": "low", "confidence_reason": "官方净值涨幅缺失,当日涨幅暂缺",
        }
    return {
        **base, "est_rate": official_rate, "est_rate_raw": official_rate,
        "est_nav": act.get("nav"), "est_source": "官方", "est_time": act.get("date"),
        "effective_date": act.get("date"),
        "confidence": "low" if _no_estimate(row) else "high",
        "confidence_reason": ("已设为不估值,只显示最近一次官方净值"
                              if _no_estimate(row) else "昨日官方 echo(同源)"),
    }


def _classify_pnl_confidence(row, snapshot_is_today, est_pnl, name=None):
    """v1.5.0:返回 (confidence, reason)。est_pnl 缺失时 confidence=None。

    分档:
    - None:无 est_pnl → reason = "今日无实时估值" / "缺少估值净值"
    - "low":row.confidence='low'(v1.9.6 P2-3 拆义:anomaly 是跨日波动提示,不再降收益质量)
    - "medium":QDII Alpha 风险 / 样本不足(error_history_n < 5)
    - "high":default(有效盘中估值)
    """
    if est_pnl is None:
        # v1.6.21:海外 anchor 市场整日休市 → 当日收益已归零(非数据缺失),给明确措辞而非"无实时估值"。
        mkt_closed = row.get("market_closed_today")
        if mkt_closed:
            return None, f"{mkt_closed}今日休市,当日收益不计入"
        if row.get(_QUOTE_STALE):
            return None, "港股今天开市,指数行情未更新,暂无当日估值"
        if not snapshot_is_today and not row.get("is_today_real"):
            return None, "今日无实时估值"
        return None, "缺少估值净值"
    if row.get("confidence") == "low":
        return "low", row.get("confidence_reason") or "估值置信度低"
    # v1.9.27:fit 幅度校准生效时,MAE 判据换**校准口径**残差 —— raw fit_mae 度量的是未校准
    # 模型,拿它判一个已按 β 缩幅的展示值会长期误报。替代有双门槛:来源确为「拟合·校准」
    # **且** fit_amp_mae 非 None(即 fit_amp_n 已达门槛);任一不满足就保守沿用 raw。
    # ★ est_rate_band 那半不动 —— band 本就已是校准口径(fit_amp_resid),无需换源。
    _amp_mae = row.get("fit_amp_mae")
    _mae_for_risk = (
        _amp_mae
        if (str(row.get("est_source") or "").startswith("拟合·校准") and _amp_mae is not None)
        else row.get("fit_mae")
    )
    # v1.12.17 #13:只对主动管理型跨境基金判(US 区域同属跨境;指数基金不套主动风险)。
    if regions.index_approximation_risk(
        row.get("region"), name or row.get("name"), row.get("est_source"), row.get("anchor_code"),
    ) and (
        (_mae_for_risk or 0) > 0.5
        or (row.get("est_rate_band") or 0) > 0.8
    ):
        # 香港互认份额不是 QDII：同一档风险，文案按它实际的估值方式说。
        if row.get("region") == regions.MUTUAL_REGION:
            return "medium", "指数近似估值风险(白天估值仅供参考)"
        return "medium", "QDII Alpha 风险(白天估值仅供参考)"
    if (row.get("error_history_n") or 0) < 5:
        return "medium", "估值样本不足(<5 条 offset 未激活)"
    return "high", "有效盘中估值"


_official_per_share_delta = official_sanity.official_per_share_delta


def _locked_snapshot_base_nav(snapshot, act, today_dash, fallback_nav, snap_rate):
    """还原冻结估值率对应的本金净值，避免官净推进后改写快照口径。"""
    snapshot_est_nav = strict_decimal(snapshot.get("est_nav"))
    if snap_rate is not None:
        growth = Decimal("1") + snap_rate / _D_HUNDRED
        if snapshot_est_nav is not None and snapshot_est_nav > 0 and growth > 0:
            return snapshot_est_nav / growth
    if isinstance(act, dict) and act.get("date") == today_dash:
        candidate_base = strict_decimal(act.get("base_nav"))
        if candidate_base is not None and candidate_base > 0:
            return candidate_base
    return fallback_nav


def _day_snapshot_kind(row, today_ymd, payload_now, cache_entry):
    """白天市场「当日快照」路径的预览态:所属市场收盘前 ``live``,收盘后 ``locked``(v1.12.34)。

    monitor 在交易时段每轮都按 is_today_real 重写 intraday_pnl_snapshot,收盘前快照值仍随行情
    变化。快照只有在所属市场收盘后才标为锁定。
    收盘判断复用展示证据同一口径
    (``display_evidence.row_market_closed``:A 股 15:00、港股锚 16:00 各加落定缓冲,早收盘按
    公布表)。只决定标签,金额仍取快照。主行与卖出补差两处共用本函数、同一只 payload 钟,
    否则部分卖出按 preview_kind 匹配补差时会错配漏计。``payload_now`` 缺省(旧调用)或判不出
    (美股锚 / 无时区时钟)时保持原 ``locked``。引擎行里没有锚、缓存登记的是港股指数时，按港股判收盘。
    """
    if payload_now is None:
        return "locked"
    if hk_open_day(row, today_ymd, cache_entry):
        row = {**(row or {}), "anchor_code": row_anchor(row, cache_entry)}
    closed = display_evidence.row_market_closed(row, today_ymd, payload_now)
    return "live" if closed is False else "locked"


def _compute_position_daily_pnl(code, cache, row, today_ymd, shares, nav, market_val, total_cost,
                                name=None, closed_session=None, inflight_session=None, item=None,
                                payload_now=None):
    'v1.5.0:为单只持仓算 11 个 daily pnl 字段。'
    cache_entry = cache.get(code) or {}
    act = actual_of(cache_entry, code)
    reference = (row or {}).get("nav_reference_status")
    if reference:
        act = row.get("actual")
    if reference or daily_excluded(cache_entry, code):
        # 参考价、只有单价或参照指数未核实：不使用任何旧估值或卖出快照。
        return {
            "estimated_daily_pnl_status": "not_applicable", "official_daily_pnl_status": "not_applicable",
            "data_status": "not_applicable", "official_nav_date": (act or {}).get("date"),
            "estimated_daily_pnl": None, "estimated_daily_pnl_pct": None,
            "estimated_daily_pnl_source": None, "estimated_daily_pnl_time": None,
            "estimated_daily_pnl_locked_at": None, "official_daily_pnl": None,
            "official_daily_pnl_pct": None, "official_daily_pnl_date": None,
            "daily_pnl_error": None, "daily_pnl_error_pct": None, "pnl_est_confidence": None,
            "pnl_est_reason": None, "pnl_model_confidence": None, "pnl_model_confidence_reason": None,
            "market_closed_today": None, "preview_daily_pnl": None, "preview_nav_date": None,
        }
    snapshot = _today_snapshot(cache_entry, row, code, today_ymd, payload_now)
    snapshot_is_today = isinstance(snapshot, dict) and snapshot.get("date") == today_ymd
    row = row or {}
    # v1.6.58:today_dash 提前算(原 line 131),echo_official 短路需要在 snapshot 分支前
    # 比较 act.date < today_dash。
    today_dash = (
        f"{today_ymd[:4]}-{today_ymd[4:6]}-{today_ymd[6:8]}"
        if isinstance(today_ymd, str) and len(today_ymd) == 8 else today_ymd
    )
    pending_today = _mutual_unverified_day(code, act, today_dash)
    if pending_today:
        # 旧快照以除息前的净值为本金。单价已到后不重用，也不把缺口当休市零收益。
        row = {**row, "market_closed_today": None}
        snapshot_is_today = False
    echo_official_match = _should_echo_yesterday(
        act, row, snapshot_is_today, today_dash, name=name, anchor=_overnight_anchor(row, cache_entry), code=code,
    )
    official_shares = shares
    estimated_shares = shares
    official_uses_asof = False
    estimated_uses_asof = False
    estimated_asof_date = None
    estimated_today_asof_resolved = False
    if item is not None and isinstance(act, dict) and parse_ymd(act.get("date")) is not None:
        asof_shares = _shares_asof_nav_date(item, act.get("date"))
        if asof_shares is None:
            official_shares = None
        else:
            official_shares = asof_shares
            official_uses_asof = True
    if item is not None and parse_ymd(today_dash) is not None:
        asof_today = _shares_asof_nav_date(item, today_dash)
        if asof_today is not None:
            estimated_shares = asof_today
            estimated_today_asof_resolved = True

    est_pnl = None
    est_pnl_source = None
    est_pnl_time = None
    # v1.6.8 P0-2:三态 status + locked_at,显式产品化盘中预估锁定
    # echo_official:  v1.6.58 新增,昨日官方 echo 同源(优先级高于 snapshot,避免日期错位)
    # locked_intraday:走 snapshot 路径,即 monitor 在 is_today_real==True 时已 frozen 的盘中估值
    #                  → 官方净值公布后这个值仍生效,DataHealth chip "预估锁定 N/Y" 计数依据;
    #                  v1.12.34 起仅所属市场收盘后才输出,收盘前改标 live_row(见下方 _day_snapshot_kind)
    # live_row:        snapshot 还没写或未命中今日,但 row.is_today_real 为真 → 当前 cycle 实时估值;
    #                  v1.12.34 起也含收盘前的 snapshot 路径(快照每轮重写,值仍会变)
    # mean_estimate:   v1.12.36 债基「均值」今日估算(无实时行情;见 _day_mean_estimate_rate)
    # missing:         以上路径均算不出(无 snapshot + row 非 today_real / 算崩 / 估值缺)
    est_status = "missing"
    est_locked_at = None
    # 海外累计派生(方案 §3~§5):明细 / 缺失原因透给前端,None = 非隔夜或未走估值分支。
    preview_note = None
    preview_accumulation = None
    estimate_confidence = ("medium", "")
    mean_rate = _day_mean_estimate_rate(row, today_ymd, act, name=name, cache_entry=cache_entry, code=code)
    if pending_today:
        preview_note = "官方净值已公布，含息涨跌待核实，暂不计算当日收益"
    elif echo_official_match:
        estimate = _overseas_display_estimate(
            cache.get(code), row, today_ymd, name=name, code=code,
            closed_session=closed_session, inflight_session=inflight_session,
            purpose=osx.PURPOSE_PNL,
        )
        if estimate is not None:
            # 金额 = 份额 × 起点净值 × 累计涨幅:起点 = 最近官净(常规日,与原
            # market_val × rate / 100 逐位一致)或前序未确认日串接推算(estimated_chain);
            # 累计不完整 / 起点链缺失 → 金额留空计缺失,不按 0、不套最新官净冒充。
            preview_accumulation = estimate.detail
            estimate_confidence = (estimate.confidence, estimate.reason)
            estimate_shares = shares
            if item is not None and parse_ymd(estimate.target_dash) is not None:
                asof_estimate = _shares_asof_nav_date(item, estimate.target_dash)
                if asof_estimate is not None:
                    estimate_shares = asof_estimate
                    estimated_uses_asof = True
                    estimated_asof_date = estimate.target_dash
            estimate_market_val = (
                estimate_shares * nav if estimated_uses_asof else market_val
            )
            amount = estimate.amount(estimate_shares, estimate_market_val)
            if amount is not None:
                est_pnl = amount
                est_pnl_source = estimate.source
                est_pnl_time = estimate.target_dash
                est_status = "echo_estimate"
                est_locked_at = estimate.target_dash
                if estimate.base is not None and estimate.base.base_kind == osx.BASE_ESTIMATED_CHAIN:
                    preview_note = estimate.reason
            else:
                preview_note = estimate.reason
        else:
            # v1.6.58:est_rate 字段=act.rate(昨日 echo)→ daily_pnl 同源,优先级高于 snapshot
            # (snapshot 是今日盘前估值,跟昨日 echo 错位)。act.base_nav 缺则退到 market_val*rate/100。
            try:
                official_delta = _official_per_share_delta(act)
                if official_delta is not None and official_shares is not None:
                    est_pnl = official_shares * official_delta
                elif act.get("rate") is not None and official_shares is not None:
                    est_pnl = (
                        market_val * D(act.get("rate") or 0) / _D_HUNDRED
                        if item is None
                        else official_shares * nav * D(act.get("rate") or 0) / _D_HUNDRED
                    )
                # 已按那个净值日的适用份额算(含其后卖出的部分)，卖出补差层据此不再加一遍。
                estimated_uses_asof, estimated_asof_date = official_uses_asof, act.get("date")
                # v1.6.59(codex round-1 P2):echo 分支数值来自 actual NAV(昨日已确认),source 必须
                # 标识为 "官方",**不能**透出 row.est_source。v1.6.58 时 echo 条件保证 est_source=="官方"
                # 才命中,row.est_source 复用安全;v1.6.59 简化条件后 echo 也覆盖 row.est_source=
                # "拟合(海外)"/"实时"/"混合"/"均值" 等模型路径 —— 若复用 row.est_source 会让 UI"估值
                # 来源"列显示"拟合(海外)"但数值实为 actual echo,误导用户认为是模型估值。
                est_pnl_source = "官方"
                # v1.6.58:est_pnl_time 用 act.date(昨日 YYYY-MM-DD),不用 row.est_time
                # (那是今日 monitor cycle 时戳)。两者错位会让 UI"估值时间"列又显示今日 04:00,
                # 跟昨日 PnL 数值脱节(等于绕回原 bug 的另一面)。统一用 act.date,前端看到的就是
                # 收益与估值时间均对应同一官方净值日。
                est_pnl_time = act.get("date") or None
                if est_pnl is not None:
                    est_status = "echo_official"
                    est_locked_at = act.get("date")
            except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
                est_pnl = None
    elif row.get("market_closed_today"):


        pass
    elif snapshot_is_today:
        # 今日 snapshot 可用 → frozen 值(官方转换后仍生效)
        try:
            stored_pnl = strict_decimal(snapshot.get("daily_est_pnl"))
            if stored_pnl is not None:
                est_pnl = stored_pnl
                if item is not None:
                    # monitor 的冻结金额基数 = 当前 shares + 当日已卖份额；它已经内含
                    # `_today_sell_pnl_adj`，不能再按 current shares 比例放大。若同日买入
                    # 或下一交易日卖单令目标日份额与该基数不同，按快照 rate 对目标份额
                    # 重算；相同则原样保留 stored（也保留成交净值带来的精确 adjustment）。
                    monitor_basis = shares
                    for history_row in history_rows(item):
                        if (history_row.get("type") == "sell"
                                and history_row.get("date") == today_dash):
                            sold = strict_decimal(history_row.get("shares"))
                            sell_nav = strict_decimal(history_row.get("nav"))
                            if sold is not None and sold > 0 and sell_nav is not None and sell_nav > 0:
                                monitor_basis += sold
                    for pending_sell in pending_sell_rows(item):
                        if pending_sell.get("sell_date") == today_dash:
                            sold = strict_decimal(pending_sell.get("sell_shares"))
                            if sold is not None and sold > 0:
                                monitor_basis += sold
                    if estimated_today_asof_resolved and estimated_shares != monitor_basis:
                        snap_rate = strict_decimal(snapshot.get("est_rate"))
                        if snap_rate is None:
                            est_pnl = None
                        else:
                            snapshot_base_nav = _locked_snapshot_base_nav(
                                snapshot, act, today_dash, nav, snap_rate,
                            )
                            est_pnl = (estimated_shares * snapshot_base_nav * snap_rate
                                       / _D_HUNDRED)
                    if estimated_today_asof_resolved:
                        estimated_uses_asof = True
                        estimated_asof_date = today_dash
            else:
                # 备份恢复可以只保留冻结行情。用估值时的本金净值和恢复后的目标日份额重算。
                rate = strict_decimal(snapshot.get("est_rate"))
                base_nav = nav
                if snapshot.get("recalculate_amount") is True:
                    base_nav = _locked_snapshot_base_nav(snapshot, act, today_dash, nav, rate)
                est_nav_snap = strict_decimal(snapshot.get("est_nav"))
                if est_nav_snap is not None and est_nav_snap > 0:
                    est_pnl = estimated_shares * (est_nav_snap - base_nav)
                elif rate is not None:
                    est_pnl = estimated_shares * base_nav * rate / _D_HUNDRED
                estimated_uses_asof = estimated_today_asof_resolved
                if estimated_uses_asof:
                    estimated_asof_date = today_dash
            est_pnl_source = snapshot.get("est_source") or None
            est_pnl_time = snapshot.get("est_time") or None
            if est_pnl is not None:
                est_status = "locked_intraday"
                est_locked_at = est_pnl_time  # = snapshot["est_time"](原始估值数据时戳)
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            est_pnl = None
    elif row.get("is_today_real") and (
        not is_mutual(code) or (strict_decimal(row.get("est_nav")) or _D_ZERO) > 0
        or strict_decimal(row.get("est_rate")) is not None
    ):
        # 兜底:snapshot 还没写时(本次 monitor cycle 还在跑)用 row 当前值
        try:
            est_nav_row = D(row.get("est_nav") or 0)
            if est_nav_row > 0:
                est_pnl = estimated_shares * (est_nav_row - nav)
            else:
                rate = D(row.get("est_rate") or 0)
                est_pnl = estimated_shares * nav * rate / _D_HUNDRED
            estimated_uses_asof = estimated_today_asof_resolved
            if estimated_uses_asof:
                estimated_asof_date = today_dash
            est_pnl_source = row.get("est_source") or None
            est_pnl_time = row.get("est_time") or None
            if est_pnl is not None:
                est_status = "live_row"
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            est_pnl = None
    elif mean_rate is not None:
        # v1.12.36:债基「均值」今日估算 —— 与卖出补差 / sell drift 同用 _day_mean_estimate_rate 的
        # 同一估值率(份额 × 最近官净 × 均值涨幅);份额口径同 live_row(今日适用份额)。
        try:
            est_pnl = estimated_shares * nav * mean_rate / _D_HUNDRED
            estimated_uses_asof = estimated_today_asof_resolved
            if estimated_uses_asof:
                estimated_asof_date = today_dash
            est_pnl_source = "均值"
            # 均值没有行情时刻;用所属净值日(北京今日)标注,不编造时分。
            est_pnl_time = today_dash
            est_status = "mean_estimate"
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            est_pnl = None

    # v1.5.0 codex review P1 fix:必须 actual.date == today 才能算 official_daily_pnl。
    # 否则 act 还是 T-1 数据(act.nav=T-1 NAV / act.base_nav=T-2 NAV / act.rate=T-1 涨跌),
    # 旧实现会把"昨日实际涨跌"展示成"今日确认收益",并制造跟"今日盘中预估"的虚假 error。
    # today_dash 已在函数顶部算好(v1.6.58 echo_official 短路提前了);act 同上。
    official_pnl = None
    official_pnl_date = None
    # v1.6.0:三态 status 字段(confirmed_today / stale / missing) + official_nav_date
    # (即使 stale 也透出,前端能在 DetailDrawer 显示"最近官方净值: YYYY-MM-DD",
    # 让用户知道"为什么没有今日确认收益"而不是空白)。
    official_status = "missing"
    official_nav_date = None
    if isinstance(act, dict) and act:
        act_date = act.get("date") or None
        if act_date:
            official_nav_date = act_date  # 不管今日/昨日,都暴露给前端
        if act_date == today_dash and not pending_today:
            try:
                official_delta = _official_per_share_delta(act)
                if official_delta is not None and official_shares is not None:
                    official_pnl = official_shares * official_delta
                    official_pnl_date = act_date
                    official_status = "confirmed_today"
                elif act.get("rate") is not None and official_shares is not None:
                    rate = D(act.get("rate") or 0)
                    official_pnl = (
                        market_val * rate / _D_HUNDRED
                        if item is None
                        else official_shares * nav * rate / _D_HUNDRED
                    )
                    official_pnl_date = act_date
                    official_status = "confirmed_today"
            except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
                official_pnl = None
                official_status = "missing"  # 算崩了,既不是 today 也不算 stale,回退 missing
        elif act_date and act_date != today_dash:
            # act 存在但日期早于今日 —— stale,常见于 QDII 海外基金天然滞后
            official_status = "stale"

    pnl_error = None
    if est_pnl is not None and official_pnl is not None:
        pnl_error = est_pnl - official_pnl

    def _pct(v):
        if v is None or total_cost <= 0:
            return None
        try:
            return safe_finite(v / total_cost * _D_HUNDRED)
        except (decimal.InvalidOperation, ArithmeticError):
            return None

    confidence, reason = _classify_pnl_confidence(row, snapshot_is_today, est_pnl, name=name)
    # v1.12.36:均值估算不是盘中模型估值,_classify_pnl_confidence 的默认档会落成「有效盘中估值」;
    # 显式给 medium + 来源说明(模型可信度同口径,与估值行「债券近期均值兜底」一致)。
    if est_status == "mean_estimate":
        confidence, reason = "medium", "债券近期均值估算(无实时行情)"
    # ★ v1.9.40 UI-SEMANTICS:先把**未被 echo 改写**的模型判断存下来。下面两条 echo 分支
    # 改的是「这个数字是怎么来的」(数据生命周期),不该顺手改写「模型准不准」——
    # echo_official 会把一只近窗实测很差的基金强拉到 high,前端徽标据此就看不见真实质量了。
    # 旧字段 pnl_est_confidence / pnl_est_reason 语义一字不动,消费方按需迁移。
    # est_source 为空 / 为「官方」时展示值是 stale fallback 或已发布官净,模型质量不适用
    # (N/A,不是「低」)—— 与 /api/valuation 的 model_confidence 同一把尺子。
    pnl_model_confidence, pnl_model_confidence_reason = (
        (None, None) if is_lifecycle_source(row.get("est_source")) else (confidence, reason)
    )
    # v1.6.58:echo_official 路径走"昨日官方"已确认,confidence 强制 high + 明确 reason,
    # 避免 _classify_pnl_confidence fallback 出"有效盘中估值"误导用户(实际是昨日 echo)。
    if est_status == "echo_official":
        confidence = "high"
        reason = "昨日官方 echo(同源)"
    # v1.6.60:echo_estimate 是「下一待确认 NAV 日」的留存估值(官方未出),非已确认 → medium,
    # reason 标明是估值、官方未落账,避免用户当成已确认收益。
    elif est_status == "echo_estimate":
        # 累计版:置信度与原因来自统一派生(单场「T 估值(官方净值未出)」逐字不变;多场 /
        # 零点后含在途 / 起点链推算各有明确措辞)。
        confidence, reason = estimate_confidence
    elif est_status == "missing" and preview_note:
        # 累计不完整 / 起点链缺失:金额留空但把原因说清,不落「今日无实时估值」泛化措辞
        reason = preview_note

    # v1.9.15:先从 snapshot 中拆出「当前持仓浮动」，避免把 monitor 已内嵌的卖出
    # adjustment 带进来。_aggregate_preview_daily_pnl 随后会按同源公式把卖出部分精确补回
    # 该基金行；这样基金行、市场卡和组合只消费一份完整日收益。
    # locked 路径用同快照的 est_rate 重算当前 shares；其余路径本就只按当前 shares 计算。
    # 无法从快照拆出时宁缺勿重复计数。
    preview_est_pnl = est_pnl
    if est_status == "locked_intraday":
        preview_est_pnl = None
        try:
            if isinstance(snapshot, dict) and snapshot.get("est_rate") is not None:
                snap_rate = D(snapshot.get("est_rate"))
                snapshot_base_nav = _locked_snapshot_base_nav(
                    snapshot, act, today_dash, nav, snap_rate,
                )
                preview_est_pnl = estimated_shares * snapshot_base_nav * snap_rate / _D_HUNDRED
            elif isinstance(snapshot, dict) and snapshot.get("est_nav") not in (None, ""):
                snapshot_base_nav = _locked_snapshot_base_nav(
                    snapshot, act, today_dash, nav, None,
                )
                preview_est_pnl = estimated_shares * (
                    D(snapshot.get("est_nav")) - snapshot_base_nav
                )
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            preview_est_pnl = None
    # v1.12.34:快照路径在所属市场收盘前仍随行情变化,标 live_row(盘中实时)而非锁定;金额与上面的
    # 预览重算照旧取快照,只改状态标签,locked_at 随之留空。卖出补差同用 _day_snapshot_kind。
    if est_status == "locked_intraday" and _day_snapshot_kind(row, today_ymd, payload_now, cache_entry) == "live":
        est_status = "live_row"
        est_locked_at = None

    result = {
        "estimated_daily_pnl": safe_finite(est_pnl) if est_pnl is not None else None,
        "estimated_daily_pnl_pct": _pct(est_pnl),
        "estimated_daily_pnl_source": est_pnl_source,
        "estimated_daily_pnl_time": est_pnl_time,
        # v1.6.8 P0-2:estimated_daily_pnl_status / _locked_at,显式产品化盘中锁定
        "estimated_daily_pnl_status": est_status,
        "estimated_daily_pnl_locked_at": est_locked_at,
        "official_daily_pnl": safe_finite(official_pnl) if official_pnl is not None else None,
        "official_daily_pnl_pct": _pct(official_pnl),
        "official_daily_pnl_date": official_pnl_date,
        # v1.6.0:三态 status + 即使 stale 也透出的 nav 日期(给前端"为什么没有今日确认"的解释)
        "official_daily_pnl_status": official_status,
        "official_nav_date": official_nav_date,
        "daily_pnl_error": safe_finite(pnl_error) if pnl_error is not None else None,
        "daily_pnl_error_pct": _pct(pnl_error),
        "pnl_est_confidence": confidence,
        "pnl_est_reason": reason,
        # v1.9.40 UI-SEMANTICS:模型质量(echo 覆盖前)与数据披露状态两维分开,见
        # web/services/valuation_semantics.py。前端徽标真源消费这两个,不再从
        # pnl_est_confidence 反推「官净没出 = 模型差」。
        "pnl_model_confidence": pnl_model_confidence,
        "pnl_model_confidence_reason": pnl_model_confidence_reason,
        "data_status": derive_data_status(est_status, official_status,
                                          row.get("market_closed_today")),
        # v1.6.21:海外 anchor 市场整日休市标('美股'/'港股'),透到 position;前端 displayDailyPnl 据此
        # 出"X休市"chip,让归零的当日收益有解释、不被误读成数据缺失。非休市为 None。
        "market_closed_today": row.get("market_closed_today"),
        # 海外累计派生明细(仅真外盘 us 锚基金;其它为 None)与「为何缺失 / 起点如何推算」说明。
        "preview_accumulation": preview_accumulation,
        "preview_note": preview_note,
        # 仅供同请求内的部分卖出补差层去重，返回前会被移除。
        "_official_pnl_asof": official_uses_asof,
        "_estimated_pnl_asof": estimated_uses_asof,
        "_estimated_pnl_asof_date": estimated_asof_date,
    }
    result.update(_derive_position_preview_fields(
        code=code,
        name=name or row.get("name"),
        today_ymd=today_ymd,
        closed_session=closed_session,
        inflight_session=inflight_session,
        cache_entry=cache_entry,
        estimated_pnl=preview_est_pnl,
        estimated_status=est_status,
        estimated_time=est_pnl_time,
        official_pnl=official_pnl,
        official_status=official_status,
        official_date=official_pnl_date,
        official_nav_date=official_nav_date,
        market_closed_today=row.get("market_closed_today"),
    ))
    return result


def _today_dash(today_ymd):
    """v1.6.57:8 位 YYYYMMDD 标准化为 YYYY-MM-DD(history/pending date 字段用 dash 串)。"""
    return (
        f"{today_ymd[:4]}-{today_ymd[4:6]}-{today_ymd[6:8]}"
        if isinstance(today_ymd, str) and len(today_ymd) == 8 else today_ymd
    )


def _preview_target_nav_date(code, name, today_ymd, closed_session=None, inflight_session=None,
                             cache_entry=None):
    'v1.9.15:一只基金本轮组合预览所对应的目标净值日。'
    today_dash = _today_dash(today_ymd)
    if not _is_overnight(name, None, cache_entry, code=code):
        if regions.same_or_next_china_workday_yyyymmdd(today_ymd) != today_ymd:
            return None
        return today_dash
    sel, _mode, _aware, _act = _overseas_selection(
        cache_entry, None, today_ymd, name=name, code=code,
        closed_session=closed_session, inflight_session=inflight_session,
        purpose=osx.PURPOSE_PNL,
    )
    if sel is not None:
        return _today_dash(sel.target)
    session = closed_session or nav_alignment.last_closed_us_session()
    target = nav_alignment.us_session_nav_date(
        session,
        nav_alignment.us_nav_day_mode(code),
    )
    return _today_dash(target) if isinstance(target, str) and len(target) == 8 else today_dash


def row_anchor(row, cache_entry):
    """这一行跟的指数:看引擎行;行里没有(这轮没算到这只、或算出错被隔离)就看缓存里登记的。"""
    anchor = row.get("anchor_code") if isinstance(row, dict) else None
    return anchor or _overnight_anchor(None, cache_entry)


def hk_open_day(row, today_ymd, cache_entry=None) -> bool:
    """这一行跟的是真港股指数(见 `row_anchor`)，且日历证实今天港股开市。"""
    return bool(regions.is_real_hk_anchor(row_anchor(row, cache_entry)) and session_schedule.is_session_day("hk", today_ymd))


# 与引擎同一个缓冲:开盘后到这个时刻，指数行情还停在更早的日期才算断行情。
_HK_QUOTE_GRACE_HHMM = "1000"


def _round_quote_stale(anchor, today_ymd, market_times) -> bool:
    """同一轮行情里这只港股指数是否明确停在更早的日期。整个没取到不算:说不清停在哪天，由快照自己的报价时刻证明。"""
    slot = market_times.get("hk") if isinstance(market_times, dict) else None
    if not isinstance(slot, dict):
        return False
    quoted = _digits8((slot.get("quote_dates") or {}).get(anchor))
    return bool(quoted and quoted < today_ymd) or (anchor == "hkHSI" and slot.get("quote_stale") is True)


def without_stale_quote(row, today_ymd, hhmm, cache_entry=None, market_times=None):
    """港股开市日行情断档的行，按缺失展示:去掉归零或过期的估值，不冒充已知的 0 或当天的实时值，也不许下游拿当天的
    旧快照顶上(`_today_snapshot`)。两种情形:引擎按「恒指行情停在上一交易日」把整行记成休市;或这只基金自己跟的指数
    停在更早的日期(恒指可能正常，互认份额则没有休市标记)。引擎已回显官方涨跌幅的行只打标，官方数值照旧。
    估值出错被隔离的行、引擎这轮没给出的基金(传空行)自己不带报价日期，按缓存登记的锚看同一轮的行情日;晚间引擎把当天
    冻结的估值原样放出来时，行上写着今天，指数若已停住，同样只认收盘后的报价。
    `today_ymd` / `hhmm` 是本次投影的北京日期与时间(可带秒)。只改展示用的行，不回写引擎结果;日历没覆盖时沿用引擎判定。"""
    if not hk_open_day(row, today_ymd, cache_entry):
        return row
    quoted = _digits8(row.get("est_time"))
    stale = hhmm >= _HK_QUOTE_GRACE_HHMM and (
        (quoted and quoted < today_ymd) or _round_quote_stale(row_anchor(row, cache_entry), today_ymd, market_times)
    )
    if not row.get("market_closed_today"):
        if not stale:
            return row
        # 回放的「今日真实」标志本身不能证明是收盘价。即使这行能用，独立保存的收益快照也要单独核时刻。
        if not row.get("is_today_real") or _valid_hk_quote(row.get("est_time"), today_ymd, hhmm, require_close=True):
            return {**row, _QUOTE_STALE: True}
    return {**row, **_NO_MODEL_TODAY, "market_closed_today": None, _QUOTE_STALE: True,
            "est_rate": None, "est_rate_raw": None, "est_nav": None}


def target_sessions_closed(cache_entry, code, target) -> bool:
    """已核定的单一美股市场基金(真外盘美股锚)，目标净值日对应的全部场次是否由交易日历证实休市。

    多市场基金、代理锚、未核定基金恒 False:它们不能只凭美股休市归零。只读日历与配置，结果只用于展示，
    不写待配槽、快照、展示证据，也不改引擎行的休市标记。"""
    mode = nav_alignment.single_us_market_mode(code)
    return bool(mode is not None and target and osx.entry_is_session_aware(cache_entry)
                and osx.all_sessions_confirmed_closed(_digits8(target), mode))


def _preview_target_closed(cache_entry, code, name, target, market_closed_today) -> bool:
    """本轮预览目标日是否休市。隔夜基金看目标净值日对应的场次，不看「美东今天」——后者在北京时间 13:00
    (夏令时 12:00)翻日，同一个目标日会从休市变成缺失；白天市场的目标就是北京今天，沿用引擎判定。"""
    if _is_overnight(name, None, cache_entry, code=code):
        return target_sessions_closed(cache_entry, code, target)
    return bool(market_closed_today)


def _derive_position_preview_fields(*, code, name, today_ymd, closed_session,
                                    estimated_pnl, estimated_status, estimated_time,
                                    official_pnl, official_status, official_date,
                                    official_nav_date, market_closed_today,
                                    inflight_session=None, cache_entry=None):
    """v1.9.15:把旧 daily-pnl 多状态收敛为前端可直读的预览契约。

    official 只有在官方净值日与本轮目标净值日一致时才替换估值。
    隔夜 same-day 基金的匹配官方值在旧字段中以 echo_official 承载，这里
    仅对「official_nav_date == target」的行重分类为 official；更早的回显仍排除。
    """
    target = _preview_target_nav_date(code, name, today_ymd, closed_session,
                                      inflight_session=inflight_session, cache_entry=cache_entry)
    if _mutual_unverified_day(code, actual_of(cache_entry, code), target):
        return {"preview_daily_pnl": None, "preview_kind": "missing", "preview_nav_date": target}
    if target is None:
        return {
            "preview_daily_pnl": _D_ZERO,
            "preview_kind": "closed",
            "preview_nav_date": None,
        }
    value = None
    kind = "missing"
    nav_date = target

    if (
        official_pnl is not None
        and official_status == "confirmed_today"
        and official_date == target
    ):
        value = official_pnl
        kind = "official"
        nav_date = official_date
    elif estimated_pnl is not None and estimated_status == "live_row":
        value = estimated_pnl
        kind = "live"
    elif estimated_pnl is not None and estimated_status == "locked_intraday":
        value = estimated_pnl
        kind = "locked"
    elif estimated_pnl is not None and estimated_status == "mean_estimate":
        # v1.12.36:债基均值今日估算单列一档,不冒充盘中实时 / 锁定。
        value = estimated_pnl
        kind = "estimate"
    elif estimated_pnl is not None and estimated_status == "echo_estimate":
        value = estimated_pnl
        kind = "pending"
        est_digits = _digits8(estimated_time)
        nav_date = _today_dash(est_digits) if est_digits else target
    elif (
        estimated_pnl is not None
        and estimated_status == "echo_official"
        and official_nav_date == target
    ):
        value = estimated_pnl
        kind = "official"
        nav_date = target
    elif _preview_target_closed(cache_entry, code, name, target, market_closed_today):
        value = _D_ZERO
        kind = "closed"

    return {
        # 保留 Decimal 到 HTTP 序列化边界；正式收益曲线会复用该内部 payload 聚合金额，
        # 不应先降成 float 再转回 Decimal。FastAPI 对外仍编码为 JSON number。
        "preview_daily_pnl": value,
        "preview_kind": kind,
        "preview_nav_date": nav_date,
    }


def _resolve_today_estimate(cache_entry, row, today_ymd, code=None, closed_session=None,
                            name=None, inflight_session=None):
    """海外行的展示口径估值(与 `_compute_position_daily_pnl` 主行同一选择:同目标、同截止、同起点)。

    Review P1-4:卖出补差若仍取已收盘场,零点后主行已切在途时会把上一场收益混进同一行。
    展示侧补差必须与主行同源;正式结算(pending sell 官净结算)不走这里。
    返回 OverseasEstimate(含不可用状态)或 None;金额消费者须检查 amount_available,
    显式不可用不得回落 snapshot / live。"""
    estimate = _overseas_display_estimate(
        cache_entry, row, today_ymd, name=name or (row or {}).get("name"), code=code,
        closed_session=closed_session, inflight_session=inflight_session, purpose=osx.PURPOSE_PNL,
    )
    return estimate


def _estimate_principal_nav(estimate, fallback_nav):
    """卖出补差的本金净值:起点由前序未确认日推算(estimated_chain)时用链上起点,
    与主行同一基准;起点是最新官净时沿用既有 sell_nav / act.nav 语义。"""
    base = estimate.base if estimate is not None else None
    if base is not None and base.base_kind == osx.BASE_ESTIMATED_CHAIN and base.base_nav is not None:
        return D(base.base_nav)
    return fallback_nav


def _resolve_today_est_rate(cache_entry, row, today_ymd, code=None, closed_session=None,
                            name=None, inflight_session=None, payload_now=None):
    """v1.6.57:抽出 _compute_today_realized_sell_drift 的 inner 子函数到模块级,
    供 _build_cleared_today_virtual_position 复用。

    优先级:
    - row.market_closed_today → (0, True) 海外整日休市当日收益归零(高优先级)
    - 海外未确认日估值可用(v1.8.17 主选最近已收盘 session 净值日,回退 next_confirm)→ 取
    - cache 今日 intraday_pnl_snapshot.est_rate 存在 → 取
    - row.is_today_real + row.est_rate → 取
    - v1.12.36:白天市场债基「均值」今日估算(`_day_mean_estimate_rate`,与主行同一估值率)→ 取
    - 都没 → (None, False),caller 用 official drift 兜底

    返回 (est_rate Decimal | None, has_rate bool)。
    """


    if _mutual_unverified_day(code, actual_of(cache_entry, code), _today_dash(today_ymd)):
        return None, False
    if row.get("market_closed_today"):
        return _D_ZERO, True
    # codex P2-3(v1.6.60):海外 echo_estimate 行,主行 held shares 用未确认日 pending 估值;
    # sell drift / 虚拟行的 sold shares 若仍走下面 snapshot(今日)→ summary 混日
    # (held=估值日 / sold=今日)。这里优先用同一估值率,保持同源。
    # 累计版(Review P1-4):与主行**同一选择**(含零点后在途、同截止、多场同一份复利率);
    # 起点链本金由 `_estimate_principal_nav` 对齐。正式结算不经此路径。
    estimate = _resolve_today_estimate(
        cache_entry, row, today_ymd, code=code, closed_session=closed_session,
        name=name or row.get("name"), inflight_session=inflight_session,
    )
    if estimate is not None:
        if not estimate.amount_available:
            return None, False
        try:
            return D(estimate.rate), True
        except (TypeError, decimal.InvalidOperation):
            pass
    # 目标净值日整日休市：当日快照可能是美东翻日后用上一场旧行情写的，不能再乘一遍今日卖出份额。
    target = _preview_target_nav_date(code, name or row.get("name"), today_ymd, closed_session,
                                      inflight_session=inflight_session, cache_entry=cache_entry)
    if target_sessions_closed(cache_entry, code, target):
        return _D_ZERO, True
    snapshot = _today_snapshot(cache_entry, row, code, today_ymd, payload_now)
    if isinstance(snapshot, dict) and snapshot.get("date") == today_ymd and snapshot.get("est_rate") is not None:
        try:
            return D(snapshot.get("est_rate") or 0), True
        except (TypeError, decimal.InvalidOperation):
            pass
    if row.get("is_today_real") and row.get("est_rate") is not None:
        try:
            return D(row.get("est_rate") or 0), True
        except (TypeError, decimal.InvalidOperation):
            pass
    act = actual_of(cache_entry, code)
    mean_rate = _day_mean_estimate_rate(row, today_ymd, act, name=name, cache_entry=cache_entry, code=code)
    if mean_rate is not None:
        return mean_rate, True
    return None, False


def _compute_item_preview_sell_pnl(item, cache_entry, row, today_ymd, closed_session=None,
                                   inflight_session=None, payload_now=None, cleared=False):
    """v1.9.15:按组合预览的目标净值日计算单只基金当日卖出 adjustment。

    旧 ``_resolve_today_est_rate`` 服务「sell_date 今日」的历史 actual 口径，会在海外
    目标日已经确认后继续尝试今日 snapshot；这对组合预览不安全 —— 北京凌晨的新一盘
    仍在途，不能从卖出支路混入。这里独立按 target 选源：同目标日官方 > 持仓行同一份 pending
    (目标日，或更早且仍未公布的一天) > 非隔夜市场的当日 locked/live；休市为已知 0，其余 missing。

    返回 ``(amount, has_value, source_kind, nav_date)``。金额始终是 Decimal；kind 只在
    本模块内用于校验部分卖出与持仓行选源一致，cleared 虚拟行对外仍固定为 ``cleared``。
    当日快照的 locked/live 与持仓行同走 ``_day_snapshot_kind``(须传同一只 payload_now)。

    选中的净值日早于今天时，那天的收益与今天的成交无关：本金一律用净值链，不用今天的成交净值。``cleared``(清仓行，
    没有对应的持仓行)还要按那一天的适用份额整笔重算，与持仓行、部分卖出后的行同一口径，不能拿今天卖出的份额代替。
    """
    cache_entry = cache_entry if isinstance(cache_entry, dict) else {}
    row = row if isinstance(row, dict) else {}
    code = item.get("code")
    name = item.get("name") or row.get("name")
    today_dash = _today_dash(today_ymd)
    target = _preview_target_nav_date(code, name, today_ymd, closed_session,
                                      inflight_session=inflight_session, cache_entry=cache_entry)
    act = actual_of(cache_entry, code) or {}
    if _mutual_unverified_day(code, act, target):
        return _D_ZERO, False, "missing", target

    source_kind = "missing"
    source_date = target
    rate = None
    official_exact = False
    principal_estimate = None

    # 目标净值日整日休市时卖出调整按 0(同目标日官净已出则以官净为准)；是否休市与持仓行同一判据，按目标净值日
    # 判断。隔夜基金先看持仓行选中的那份估值：更早一天的收益还没公布时，两者都沿用那一天，不能一个有数、一个为 0。
    overnight = _is_overnight(name, row, cache_entry, code=code)
    if target is None:
        source_kind = "closed"
        source_date = None
    elif act.get("date") == target:
        source_kind = "official"
        source_date = target
        try:
            official_exact = _official_per_share_delta(act) is not None
            if not official_exact and act.get("rate") is not None:
                rate = D(act.get("rate"))
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            source_kind = "missing"
    elif not overnight and _preview_target_closed(cache_entry, code, name, target, row.get("market_closed_today")):
        source_kind = "closed"
    else:
        # 卖出支路与主行**同一选择**(同目标、同截止、同起点;Review P1-4):零点后主预览含在途
        # 时卖出补差也含在途;多场目标用同一份复利率;起点链本金同主行。
        pending = _resolve_today_estimate(
            cache_entry, row, today_ymd, code=code, closed_session=closed_session,
            name=name, inflight_session=inflight_session,
        )
        if (pending is not None and pending.amount_available
                and (pending.target_dash == target or (overnight and pending.target_dash < target))):
            try:
                rate = D(pending.rate)
                source_kind = "pending"
                source_date = pending.target_dash
                principal_estimate = pending
            except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
                rate = None
        elif overnight:
            if _preview_target_closed(cache_entry, code, name, target, row.get("market_closed_today")):
                source_kind = "closed"
        else:
            snapshot = _today_snapshot(cache_entry, row, code, today_ymd, payload_now)
            if (
                isinstance(snapshot, dict)
                and snapshot.get("date") == today_ymd
                and snapshot.get("est_rate") is not None
            ):
                try:
                    rate = D(snapshot.get("est_rate"))
                    source_kind = _day_snapshot_kind(row, today_ymd, payload_now, cache_entry)
                except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
                    rate = None
            elif row.get("is_today_real") and row.get("est_rate") is not None:
                try:
                    rate = D(row.get("est_rate"))
                    source_kind = "live"
                except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
                    rate = None
            elif (mean_rate := _day_mean_estimate_rate(
                row, today_ymd, act, name=name, cache_entry=cache_entry, code=code,
            )) is not None:
                # v1.12.36:与主行 mean_estimate 同一估值率、同一预览档。
                rate = mean_rate
                source_kind = "estimate"

    if source_kind == "missing":
        return _D_ZERO, False, source_kind, source_date
    if source_kind == "closed":
        return _D_ZERO, True, source_kind, source_date
    if not official_exact and rate is None:
        return _D_ZERO, False, "missing", source_date

    earlier = source_date < today_dash
    try:
        latest_nav = D(act.get("nav") or 0)
    except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
        latest_nav = _D_ZERO
    if earlier and cleared:
        held = _shares_asof_nav_date(item, source_date)
        if held is None:
            return _D_ZERO, False, "missing", source_date      # 那天有多少份说不清，不猜
        if held == 0:
            return _D_ZERO, True, source_kind, source_date
        if official_exact:
            amount = held * _official_per_share_delta(act)
        elif principal_estimate is not None:
            amount = principal_estimate.amount(held, held * latest_nav)
        else:
            amount = held * latest_nav * rate / _D_HUNDRED
        if amount is None:
            return _D_ZERO, False, "missing", source_date
        return amount, True, source_kind, source_date

    total = _D_ZERO
    any_value = False
    earning = _earning_sales(item, today_dash) if cleared else (lambda shares: shares)
    for history_row in history_rows(item):
        if history_row.get("type") != "sell" or history_row.get("date") != today_dash:
            continue
        try:
            sold_shares = D(history_row.get("shares") or 0)
            sell_nav = D(history_row.get("nav") or 0)
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            continue
        if sold_shares <= 0 or sell_nav <= 0:
            continue
        if earlier:
            sell_nav = latest_nav
        sold_shares = earning(sold_shares)
        total += (
            sold_shares * _official_per_share_delta(act, nav_override=sell_nav)
            if official_exact
            else sold_shares * _estimate_principal_nav(principal_estimate, sell_nav) * rate / _D_HUNDRED
        )
        any_value = True

    for pending_sell in pending_sell_rows(item):
        if pending_sell.get("sell_date") != today_dash:
            continue
        try:
            sold_shares = D(pending_sell.get("sell_shares") or 0)
        except (TypeError, ValueError, decimal.InvalidOperation, ArithmeticError):
            continue
        if sold_shares <= 0:
            continue
        # pending sell 没有成交 NAV，以最近 official NAV 作本金；缺 NAV 时宁缺勿造。
        if latest_nav <= 0:
            continue
        sold_shares = earning(sold_shares)
        total += (
            sold_shares * _official_per_share_delta(act)
            if official_exact
            else sold_shares * _estimate_principal_nav(principal_estimate, latest_nav) * rate / _D_HUNDRED
        )
        any_value = True

    return total, any_value, source_kind, source_date


def _earning_sales(item, today_dash):
    """清仓行当天卖出的份额里，有多少参与当天收益:当天买入的份额当天没有收益，按今天的适用份额封顶(先卖的先计)。

    返回逐笔扣减的函数。没有当天买入时封顶恰好等于全部卖出，结果不变;流水说不清时不封顶。"""
    left = [_shares_asof_nav_date(item, today_dash)]

    def take(shares):
        if left[0] is None:
            return shares
        taken = min(shares, left[0])
        left[0] -= taken
        return taken

    return take


def _build_cleared_today_virtual_position(item, cache, row_map, today_ymd, closed_session=None,
                                          inflight_session=None, payload_now=None):
    'v1.6.57:今日有 sell 且**完全清仓**(shares<=0)→ 在 positions 加虚拟行。'
    today_dash = _today_dash(today_ymd)
    code = item.get("code")
    name = item.get("name")
    # v1.9.23 codex R5-P1:零份额基金的虚拟持仓行 —— 容器非 list 时裸迭代会打挂
    # /api/portfolio,连带 /api/dashboard(当时还有依赖 portfolio 的 /api/health/data)。
    # 两个变量下面 :899 / :916 还要用,所以是收口取值、不是删掉。
    history = history_rows(item)
    pending = pending_sell_rows(item)
    has_today_sell = (
        any(h.get("type") == "sell" and h.get("date") == today_dash for h in history)
        or any(p.get("sell_date") == today_dash for p in pending)
    )
    cache_entry = (cache.get(code) or {}) if cache else {}
    if not has_today_sell or daily_excluded(cache_entry, code):
        return None

    row = (row_map or {}).get(code) or {}
    act = actual_of(cache_entry, code)
    pending_today = _mutual_unverified_day(code, act, today_dash)
    if pending_today:
        row = {**row, "market_closed_today": None, "is_today_real": False}
    est_rate, has_est_rate = _resolve_today_est_rate(
        cache_entry, row, today_ymd, code=code, closed_session=closed_session,
        name=name, inflight_session=inflight_session, payload_now=payload_now,
    )
    row_estimate = _resolve_today_estimate(
        cache_entry, row, today_ymd, code=code, closed_session=closed_session,
        name=name, inflight_session=inflight_session,
    ) if has_est_rate else None

    today_nav = _D_ZERO
    try:
        if isinstance(act, dict):
            today_nav = D(act.get("nav") or 0)
    except (TypeError, decimal.InvalidOperation):
        today_nav = _D_ZERO
    official_ready = (
        not pending_today and isinstance(act, dict) and act.get("date") == today_dash
        and _official_per_share_delta(act) is not None
    )

    est_drift = _D_ZERO
    off_drift = _D_ZERO
    earning = _earning_sales(item, today_dash)
    # 即时 sell 与 pending sell 都只在今日官方 NAV 已确认时贡献 official；未确认时保持
    # None，而非误报 0.0（数据缺失与零贡献必须区分）。
    has_official = False
    for h in history:
        if h.get("type") != "sell" or h.get("date") != today_dash:
            continue
        try:
            ss = D(h.get("shares") or 0)
            sn = D(h.get("nav") or 0)
        except (TypeError, decimal.InvalidOperation):
            continue
        if ss <= 0 or sn <= 0:
            continue
        ss = earning(ss)
        if has_est_rate:
            est_drift += ss * _estimate_principal_nav(row_estimate, sn) * est_rate / _D_HUNDRED
        elif official_ready:
            est_drift += ss * _official_per_share_delta(act, nav_override=sn)
        if official_ready:
            off_drift += ss * _official_per_share_delta(act, nav_override=sn)
            has_official = True
    for ps in pending:
        if not isinstance(ps, dict) or ps.get("sell_date") != today_dash:
            continue
        try:
            ss = D(ps.get("sell_shares") or 0)
        except (TypeError, decimal.InvalidOperation):
            continue
        if ss <= 0 or today_nav <= 0:
            continue
        ss = earning(ss)
        if has_est_rate:
            est_drift += ss * _estimate_principal_nav(row_estimate, today_nav) * est_rate / _D_HUNDRED
        elif official_ready:
            est_drift += ss * _official_per_share_delta(act)
        if official_ready:
            off_drift += ss * _official_per_share_delta(act)
            has_official = True

    # v1.9.15:虚拟行只承载清仓当天的收益，不属于当前持仓。官方值仍
    # 要过「净值日 == 本轮目标日」闸；否则用与持仓预览同源的估值率。
    # preview_kind 固定为 cleared，避免前端把已卖行算进任一市场卡；底层是 pending/locked/live/closed
    # 由 preview_source 透出，收益走势凭它分清「确定休市的 0」与「开市但刚好没涨跌」。
    preview_pnl, preview_any, preview_source, preview_nav_date = (
        _compute_item_preview_sell_pnl(
            item, cache_entry, row, today_ymd, closed_session=closed_session,
            inflight_session=inflight_session, payload_now=payload_now, cleared=True,
        )
    )
    est_day = (row_estimate.target_dash if row_estimate is not None and not row.get("market_closed_today")
               else today_dash if has_est_rate or has_official else None)
    if preview_nav_date is not None and preview_nav_date < today_dash and preview_source != "closed":
        # 收益属于更早的净值日:「当日预估」旧字段不再用今天卖出的份额另算一个数。待公布的回显那一天的预估，与持仓行
        # 一致;官净已出或算不出的留空，由预览字段说明计入了哪一天、多少。
        has_est_rate = preview_source == "pending" and preview_any
        est_drift = preview_pnl if has_est_rate else _D_ZERO
        est_day = preview_nav_date if has_est_rate else today_dash if has_official else None
        if has_est_rate:
            est_rate = _resolve_today_estimate(
                cache_entry, row, today_ymd, code=code, closed_session=closed_session,
                name=name, inflight_session=inflight_session,
            ).rate

    # v1.12.14:不再因「无任何可显示数据」丢弃虚拟行(原 has_data 闸)。无估值率、官方未确认、
    # 无 preview 时下面的金额字段自然为 None,由前端显示「—」。
    return {
        "code": code, "name": name,
        "shares": _D_ZERO, "cost": _D_ZERO,
        "nav": today_nav, "market_val": _D_ZERO, "total_cost": _D_ZERO,
        "pnl_rate": 0.0, "est_rate": safe_finite(est_rate) if has_est_rate else None,
        "holding_days": None,
        "is_today_real": bool(row.get("is_today_real")),
        "pending": bool(pending),
        "tags": [],
        # v1.6.57:虚拟行标识,前端识别后挂「今日已卖」chip + 区别样式
        "cleared_today": True,
        "estimated_daily_pnl": safe_finite(est_drift) if (has_est_rate or est_drift != 0) else None,
        "estimated_daily_pnl_pct": None,  # total_cost=0,百分比无意义
        "estimated_daily_pnl_source": "今日已卖",
        "estimated_daily_pnl_time": est_day,
        "estimated_daily_pnl_status": "cleared_today",  # 三态外的特殊态,前端识别
        "estimated_daily_pnl_locked_at": None,
        "official_daily_pnl": safe_finite(off_drift) if has_official else None,
        "official_daily_pnl_pct": None,
        "official_daily_pnl_date": act.get("date") if (isinstance(act, dict) and has_official) else None,
        "official_daily_pnl_status": "confirmed_today" if has_official else "missing",
        "official_nav_date": act.get("date") if isinstance(act, dict) else None,
        "daily_pnl_error": None,
        "daily_pnl_error_pct": None,
        "pnl_est_confidence": None,
        "pnl_est_reason": "今日已清仓 — sell 当日浮动",
        # v1.9.40:虚拟行没有模型判断(不属于当前持仓),数据状态固定 cleared_today
        "pnl_model_confidence": None,
        "pnl_model_confidence_reason": None,
        "data_status": derive_data_status("cleared_today", None, row.get("market_closed_today")),
        "market_closed_today": row.get("market_closed_today"),
        "preview_daily_pnl": preview_pnl if preview_any else None,
        "preview_kind": "cleared",
        "preview_source": preview_source,
        "preview_nav_date": preview_nav_date,
    }


def _compute_today_realized_sell_drift(fund_list, cache, today_ymd, row_map=None, with_presence=False,
                                       closed_session=None, inflight_session=None, payload_now=None):
    """v1.6.56:今日已发起 sell 的「当日浮动 PnL」反补 summary。

    v1.6.57:**完全清仓**的 fund 由 _build_cleared_today_virtual_position 在 positions 列表
    生成虚拟行(estimated_daily_pnl=drift),summary 主循环自动累加。本函数 skip 完全清仓
    fund 避免双计,仅服务**部分卖出**场景:
    - cur_shares > 0 AND snapshot_has_adj:主行 stored_pnl 已含 adj,summary 不补(round-5)
    - cur_shares > 0 AND NOT snapshot_has_adj:主行走 est_nav 回退不含 adj → summary 补 est drift
    - cur_shares > 0 → official_pnl(主路径)= shares × (act_nav − base_nav),不含已卖份额 →
      summary 始终补 off drift(部分卖路径)
    - cur_shares <= 0:虚拟行接管,本函数 skip

    口径与 core.engine.monitor.LiveMonitorEngine._today_sell_pnl_adj 对齐:
    - estimated:卖出份额 × 卖出/最新 NAV × 今日估值率
    - official:只在 act.date == today 时,即时 sell 用 sell_nav - base_nav

    默认返回 (est_drift, official_drift),两者都是 Decimal。with_presence=True 时额外返回
    (est_any, official_any),用于保留"有效贡献恰好为 0"的场景。
    """
    today_dash = _today_dash(today_ymd)
    est_drift = _D_ZERO
    off_drift = _D_ZERO
    est_any = False
    off_any = False

    for item in (fund_list or []):
        try:
            cur_shares = D(item.get("shares") or 0)
        except (TypeError, decimal.InvalidOperation):
            cur_shares = _D_ZERO
        # v1.6.57:完全清仓由 _build_cleared_today_virtual_position 在 positions 加虚拟行,
        # summary 主循环已经累加;本函数 skip 避免双计
        if cur_shares <= 0:
            continue
        code = item.get("code")
        cache_entry = (cache.get(code) or {}) if cache else {}
        if daily_excluded(cache_entry, code):
            continue
        row = (row_map or {}).get(code) or {}
        if row.get("nav_reference_status"):
            continue  # 部分卖出补差也不能用参考价或旧盘中快照。
        act = actual_of(cache_entry, code)
        if _mutual_unverified_day(code, act, today_dash):
            continue
        est_rate, has_est_rate = _resolve_today_est_rate(
            cache_entry, row, today_ymd, code=code, closed_session=closed_session,
            name=item.get("name"), inflight_session=inflight_session, payload_now=payload_now,
        )
        row_estimate = _resolve_today_estimate(
            cache_entry, row, today_ymd, code=code, closed_session=closed_session,
            name=item.get("name"), inflight_session=inflight_session,
        ) if has_est_rate else None
        official_ready = (
            isinstance(act, dict) and act.get("date") == today_dash
            and _official_per_share_delta(act) is not None
        )
        today_nav = _D_ZERO
        try:
            if isinstance(act, dict):
                today_nav = D(act.get("nav") or 0)
        except (TypeError, decimal.InvalidOperation):
            today_nav = _D_ZERO
            official_ready = False
        # codex round-5 P2(v1.6.56)+ v1.6.57:此处 cur_shares > 0 已确认。
        #   snapshot 走 stored_pnl(含 adj) → 主行已含 sell adj,summary 不能再加 est drift,
        #   否则部分卖出场景双计(剩余 400 + 卖 600,400 行的 stored_pnl 已经 = 400 行贡献
        #   + 600 sell adj;再加 drift = 双计 adj)。snapshot 不命中或 daily_est_pnl 字段缺
        #   失走 est_nav 回退路径(不含 adj),也要补。official 路径不读 snapshot 含 adj 的
        #   值,只读 act.nav/base_nav × 当前 shares 算 → 仍要补 off drift。
        snapshot = _today_snapshot(cache_entry, row, code, today_ymd, payload_now)
        snapshot_has_adj = (
            isinstance(snapshot, dict)
            and snapshot.get("date") == today_ymd
            and snapshot.get("daily_est_pnl") is not None
        )
        # v1.6.58(codex round-1 P2-2)+ v1.6.59/60:partial-sell + echo 行漏算 sell drift 修补。
        # 当主行走 echo 路径(_compute_position_daily_pnl 用 shares*(act.nav-act.base_nav)
        # 算剩余 shares 的 drift,**不含**今日 sold shares 的 drift)时,snapshot.daily_est_pnl 仍
        # 留在 cache,旧逻辑 skip_est_drift=True 让 summary 也不补 sell drift → 两边都漏。
        # echo 检测条件与 _compute_position_daily_pnl 顶层 echo_official_match 同步(单一真源
        # _should_echo_yesterday):v1.6.60 起区分海外恒 echo / A 股无今日实时才 echo。
        # snapshot_is_today 与主行同口径(snapshot.date == today_ymd)。
        snapshot_is_today = (
            isinstance(snapshot, dict) and snapshot.get("date") == today_ymd
        )
        echo_in_row = _should_echo_yesterday(act, row, snapshot_is_today, today_dash, name=item.get("name"),
                                             anchor=_overnight_anchor(row, cache_entry), code=code)
        # echo 路径主行未含 sell adj → summary 必须补;其它路径(snapshot/live_row)主行已含 adj → 仍 skip。
        skip_est_drift = snapshot_has_adj and not echo_in_row
        # v1.9.23:history 为 dict 时裸迭代拿到 key 字符串 → h.get() AttributeError
        for h in history_rows(item):
            if h.get("type") != "sell" or h.get("date") != today_dash:
                continue
            try:
                ss = D(h.get("shares") or 0)
                sn = D(h.get("nav") or 0)
            except (TypeError, decimal.InvalidOperation):
                continue
            if ss <= 0 or sn <= 0:
                continue
            if not skip_est_drift:
                if has_est_rate:
                    est_drift += ss * _estimate_principal_nav(row_estimate, sn) * est_rate / _D_HUNDRED
                    est_any = True
                elif official_ready:
                    # 兼容无 monitor row 的老调用:没有估值率时,用已确认 official drift 作为保守 fallback。
                    est_drift += ss * _official_per_share_delta(act, nav_override=sn)
                    est_any = True
            if official_ready:
                off_drift += ss * _official_per_share_delta(act, nav_override=sn)
                off_any = True
        for ps in pending_sell_rows(item):
            if ps.get("sell_date") != today_dash:
                continue
            try:
                ss = D(ps.get("sell_shares") or 0)
            except (TypeError, decimal.InvalidOperation):
                continue
            if ss <= 0 or today_nav <= 0:
                continue


            if official_ready:
                off_drift += ss * _official_per_share_delta(act)
                off_any = True
            if skip_est_drift:
                continue
            if has_est_rate:
                est_drift += ss * _estimate_principal_nav(row_estimate, today_nav) * est_rate / _D_HUNDRED
                est_any = True
            elif official_ready:
                est_drift += ss * _official_per_share_delta(act)
                est_any = True
    if with_presence:
        return est_drift, off_drift, est_any, off_any
    return est_drift, off_drift


def _aggregate_summary_daily_pnl(positions, total_cost_agg, fund_list=None, cache=None, today_ymd=None,
                                 row_map=None, closed_session=None, partial_sell_adjusted=False,
                                 inflight_session=None, payload_now=None):
    """v1.5.0:组合 summary 的 6 个 daily pnl 字段汇总。

    estimated_daily_pnl / official_daily_pnl 三个金额各自累加非 None 贡献;
    某只持仓缺估值时不参与对应字段(分子缺,分母 total_cost 不变 → 小计 % 反映"已知部分"产出)。

    v1.5.0 codex review P2 fix:daily_pnl_error 用 per-position daily_pnl_error 求和而非
    `est_total - official_total`。
    旧实现 bug:若某持仓 A 有 est 无 official(act.date 还是昨天),另一只 B 有 official 无 est
    (今日新加 / 抓数失败),est_total 含 A 的 est、official_total 含 B 的 official,
    `est_total - official_total` 没有对应的"可比持仓子集"——把不可比的差当作误差汇报会误导。
    per-position error 求和后,A/B 都因为 daily_pnl_error 自身=None 而被自动跳过 ——
    error_total 只反映"est+official 都齐了"的持仓真实差额,语义干净。

    _pct 字段分母统一用 total_cost_agg(全部持仓成本),与 position-level 同口径。

    v1.6.56:可选 fund_list/cache/today_ymd —— 给齐则先在一份持仓副本中补齐「今日已 sell
    部分的当日浮动 PnL」，再按普通行求和。调用方已显式准备过时传
    partial_sell_adjusted=True，避免二次补值。payload_now 须与生成持仓行时同一只钟。
    """
    if (
        not partial_sell_adjusted
        and fund_list is not None
        and cache is not None
        and today_ymd
    ):
        positions = _with_partial_sell_adjustments(
            positions, fund_list, cache, today_ymd, row_map=row_map,
            closed_session=closed_session, inflight_session=inflight_session,
            payload_now=payload_now,
        )

    est_total = _D_ZERO
    est_any = False
    official_total = _D_ZERO
    official_any = False
    error_total = _D_ZERO
    error_any = False
    # v1.8.7:组合头条用的完整当日收益口径:逐持仓 official 优先,否则 estimated。
    # 任一当前持仓两端都缺时不给部分和(返回 None),避免把不完整小计误当全组合收益。
    actual_total = _D_ZERO
    actual_any = False
    actual_complete = True
    if fund_list is not None:
        held_count = 0
        for item in fund_list or []:
            try:
                if D(item.get("shares") or 0) > 0:
                    held_count += 1
            except (TypeError, decimal.InvalidOperation, ValueError):
                continue
        real_position_count = sum(1 for p in positions if not p.get("cleared_today"))
        if real_position_count != held_count:
            actual_complete = False
    # v1.6.0:覆盖率三档(互斥)+ matched(可比子集)。SummaryBar 一行"N 确认 / N 预估 / N 缺失"。
    # 三档互斥定义:有 official → official_count(优先级最高);否则有 est → estimated_count;
    # 都没 → missing_count。三者之和等于参与今日计算的持仓数，不含仅单价份额。
    official_count = 0
    estimated_count = 0
    missing_count = 0
    error_matched_count = 0
    summary_day = parse_ymd(today_ymd)
    for p in positions:
        has_off = p.get("official_daily_pnl") is not None
        has_est = p.get("estimated_daily_pnl") is not None
        # 回显行和清仓行可采用另一净值日的估值，保留单行展示，仅同日金额参加合计。
        if p.get("estimated_daily_pnl_status") in {"echo_official", "echo_estimate", "cleared_today"}:
            has_est = has_est and summary_day is not None and parse_ymd(p.get("estimated_daily_pnl_time")) == summary_day
        # v1.6.57:cleared_today 虚拟行金额累加进 summary 总数(对账要对得上),但**不入** coverage
        # 三档计数 —— "今日确认/今日预估/今日缺失"语义是**当前持仓**的覆盖情况,已清仓不是持仓。
        is_cleared_virtual = bool(p.get("cleared_today"))
        if not is_cleared_virtual:
            if has_off:
                official_count += 1
            elif has_est:
                estimated_count += 1
            else:
                missing_count += 1
        # est/official 累加各自(不互斥);虚拟行也参与累加,与 SummaryBar 今日收益总数语义一致
        if has_off:
            official_total += D(p["official_daily_pnl"])
            official_any = True
        if has_est:
            est_total += D(p["estimated_daily_pnl"])
            est_any = True
        if has_off:
            actual_total += D(p["official_daily_pnl"])
            actual_any = True
        elif has_est:
            actual_total += D(p["estimated_daily_pnl"])
            actual_any = True
        elif p.get("market_closed_today"):
            # 当天确认为休市，缺同日金额时按零计；持仓行仍可单独展示以前净值日的收益。
            actual_total += _D_ZERO
            actual_any = True
        else:
            actual_complete = False
        # P2 fix:error 用 per-position 求和(只汇总两者都齐的可比持仓;虚拟行 error=None 自然跳过)
        v = p.get("daily_pnl_error")
        if has_off and has_est and v is not None:
            error_total += D(v)
            error_any = True
            error_matched_count += 1

    def _pct(v):
        if v is None or total_cost_agg <= 0:
            return None
        try:
            return safe_finite(v / total_cost_agg * _D_HUNDRED)
        except (decimal.InvalidOperation, ArithmeticError):
            return None

    return {
        "estimated_daily_pnl": safe_finite(est_total) if est_any else None,
        "estimated_daily_pnl_pct": _pct(est_total) if est_any else None,
        "official_daily_pnl": safe_finite(official_total) if official_any else None,
        "official_daily_pnl_pct": _pct(official_total) if official_any else None,
        "actual_daily_pnl": safe_finite(actual_total) if actual_any and actual_complete else None,
        "actual_daily_pnl_pct": _pct(actual_total) if actual_any and actual_complete else None,
        "daily_pnl_error": safe_finite(error_total) if error_any else None,
        "daily_pnl_error_pct": _pct(error_total) if error_any else None,
        # v1.6.0:覆盖率 4 计数,SummaryBar 直读不再前端派生
        "daily_pnl_official_count": official_count,
        "daily_pnl_estimated_count": estimated_count,
        "daily_pnl_missing_count": missing_count,
        "daily_pnl_error_matched_count": error_matched_count,
    }


def _compute_preview_partial_sell_pnl(positions, fund_list, cache, today_ymd, row_map=None,
                                      closed_session=None, with_breakdown=False,
                                      inflight_session=None, payload_now=None):
    """v1.9.15:仅计算「仍有持仓」基金的当日卖出 adjustment。

    完全清仓已由 cleared_today 虚拟行承载；本函数只处理部分卖出。行级
    preview 已是当前 shares 的纯持仓贡献；卖出部分按同一目标净值日独立
    重算一次。选源与行级 preview_kind 一致：official 优先官方 drift，
    live/locked/estimate/pending 用估值 drift，closed/missing 不伪造贡献。
    payload_now 须与生成持仓行时同一只钟，live/locked 才与行级一致。

    breakdown 同时携带 legacy estimated/official 各自的 adjustment。两者复用
    _compute_today_realized_sell_drift 的单基金结果，保证行级数字与 summary 使用完全
    相同的估值率、snapshot 去重和官方 NAV 差分口径。
    """
    by_code = {
        p.get("code"): p
        for p in positions or []
        if p.get("code") and not p.get("cleared_today")
    }
    total = _D_ZERO
    any_value = False
    breakdown = {}
    today_dash = _today_dash(today_ymd)

    for item in fund_list or []:
        try:
            if D(item.get("shares") or 0) <= 0:
                continue
        except (TypeError, ValueError, decimal.InvalidOperation):
            continue
        if daily_excluded((cache or {}).get(item.get("code")), item.get("code")):
            continue
        position = by_code.get(item.get("code"))
        if not position:
            continue
        has_today_sell = (
            any(
                isinstance(h, dict)
                and h.get("type") == "sell"
                and h.get("date") == today_dash
                for h in history_rows(item)
            )
            or any(
                s.get("sell_date") == today_dash
                for s in pending_sell_rows(item)
            )
        )
        if not has_today_sell:
            continue

        code = item.get("code")
        cache_entry = (cache or {}).get(code) or {}
        row = (row_map or {}).get(code) or {}
        detail = {}
        kind = position.get("preview_kind")
        if kind in {"official", "live", "locked", "estimate", "pending"}:
            value, value_any, source_kind, _source_date = _compute_item_preview_sell_pnl(
                item, cache_entry, row, today_ymd,
                closed_session=closed_session, inflight_session=inflight_session,
                payload_now=payload_now,
            )
            if value_any and source_kind == kind:
                total += value
                any_value = True
                detail.update({
                    "amount": value,
                    "kind": source_kind,
                    "nav_date": _source_date,
                    "sell_date": today_dash,
                })

        # legacy 两列按自己的日期/来源公式补值，不受 preview 目标净值日选源是否匹配影响。
        # 这样极端隔夜日期下 official/estimated 行与 summary 仍使用同一份完整日收益。
        est_adj, off_adj, est_any, off_any = _compute_today_realized_sell_drift(
            [item], {code: cache_entry}, today_ymd, row_map={code: row},
            with_presence=True, closed_session=closed_session, inflight_session=inflight_session,
            payload_now=payload_now,
        )
        if est_any:
            detail["estimated_amount"] = est_adj
            detail["sell_date"] = today_dash
        if off_any:
            detail["official_amount"] = off_adj
        # 平盘的零 adjustment 不改变任何字段，也不应触发行类型转换。
        if any(
            strict_decimal(detail.get(key)) not in (None, _D_ZERO)
            for key in ("amount", "estimated_amount", "official_amount")
        ):
            breakdown[code] = detail

    if with_breakdown:
        return total, any_value, breakdown
    return total, any_value


def _aggregate_preview_daily_pnl(positions, total_cost_agg, fund_list=None, cache=None,
                                 today_ymd=None, row_map=None, closed_session=None,
                                 partial_sell_adjusted=False, inflight_session=None,
                                 payload_now=None):
    """v1.9.15:组合估值预览单一真源。

    恒等式:
      preview_daily_pnl = preview_holding_pnl + preview_sell_pnl
                        = Σ 市场/分组卡行级 preview + 完全清仓虚拟行。
    部分卖出的当日收益先补回对应持仓行，再进入 holding，确保基金行、市场卡、
    组合汇总和收益曲线只消费同一份金额。cleared_today 仅进 sell，当前持仓才进
    holding 和七态计数(v1.12.36 加 estimate)。休市是已知 0 且单列 closed_count；只有本应有数但取不到的
    才进 missing_count。

    首页只把本聚合作为「今日预估」使用。持有收益始终由
    total_market(act.nav) - total_cost 计算，只随官方净值记账更新；估值不再
    派生或输出任何「估值后持有收益」调整字段。payload_now 须与生成持仓行时同一只钟。
    """
    if (
        not partial_sell_adjusted
        and fund_list is not None
        and cache is not None
        and today_ymd
    ):
        positions = _with_partial_sell_adjustments(
            positions, fund_list, cache, today_ymd, row_map=row_map,
            closed_session=closed_session, inflight_session=inflight_session,
            payload_now=payload_now,
        )

    counts = {
        "official": 0,
        "live": 0,
        "locked": 0,
        "estimate": 0,
        "pending": 0,
        "closed": 0,
        "missing": 0,
    }
    holding_total = _D_ZERO
    holding_any = False
    sell_total = _D_ZERO
    sell_any = False
    real_position_count = 0
    # 海外累计版:pending 行里「含在途场」的只数(北京零点后在途 session 已计入主预估),
    # 头条覆盖文案「含在途 K 只」用;它不是正式入账数量。
    inflight_count = 0
    # v1.10.23:pending 行里「缺汇率参考态」的只数(头条 tooltip「含参考 K 只」用,
    # 与「含在途 K 只」同位置)。同样不是正式入账数量。
    reference_count = 0

    for position in positions or []:
        value = position.get("preview_daily_pnl")
        if position.get("cleared_today"):
            if value is not None:
                sell_total += D(value)
                sell_any = True
            continue

        real_position_count += 1
        kind = position.get("preview_kind")
        if kind not in counts:
            kind = "missing"
        counts[kind] += 1
        if value is not None:
            holding_total += D(value)
            holding_any = True
        acc_detail = position.get("preview_accumulation")
        if kind == "pending" and isinstance(acc_detail, dict):
            if acc_detail.get("includes_inflight"):
                inflight_count += 1
            if acc_detail.get("reference"):
                reference_count += 1

    # fund 因 actual/cache 缺失而没有 position 行时也必须计 missing，不能让
    # 「行消失」反而把组合预览伪装成全覆盖。
    held_count = 0
    for item in fund_list or []:
        try:
            if D(item.get("shares") or 0) > 0:
                held_count += 1
        except (TypeError, ValueError, decimal.InvalidOperation):
            continue
    counts["missing"] += max(0, held_count - real_position_count)

    total_any = holding_any or sell_any
    total = holding_total + sell_total

    def _pct(value):
        if value is None or total_cost_agg <= 0:
            return None
        try:
            return safe_finite(value / total_cost_agg * _D_HUNDRED)
        except (decimal.InvalidOperation, ArithmeticError):
            return None

    return {
        "preview_holding_pnl": safe_finite(holding_total) if holding_any else None,
        "preview_sell_pnl": safe_finite(sell_total) if sell_any else 0.0,
        "preview_daily_pnl": safe_finite(total) if total_any else None,
        "preview_daily_pnl_pct": _pct(total) if total_any else None,
        "preview_official_count": counts["official"],
        "preview_live_count": counts["live"],
        "preview_locked_count": counts["locked"],
        "preview_estimate_count": counts["estimate"],
        "preview_pending_count": counts["pending"],
        "preview_closed_count": counts["closed"],
        "preview_missing_count": counts["missing"],
        "preview_inflight_count": inflight_count,
        "preview_reference_count": reference_count,
    }


def _apply_partial_sell_adjustments_to_positions(positions, sell_by_code):
    """在汇总前把部分卖出 adjustment 同步回基金行。

    preview 保持 Decimal；legacy estimated/official 继续保持既有 float 契约。breakdown
    中两套 legacy adjustment 已复用 summary 的单基金算法，因此 snapshot 已包含 adjustment
    时 estimated_amount 会缺席，官方与估值来源不同时也不会拿同一个数互相覆盖。
    """
    if not isinstance(sell_by_code, dict):
        return

    def _add(position, key, adjustment, *, keep_decimal=False):
        current = strict_decimal(position.get(key))
        if current is None:
            return False
        updated = current + adjustment
        position[key] = updated if keep_decimal else safe_finite(updated)
        return True

    def _pct(value, total_cost):
        parsed = strict_decimal(value)
        cost = strict_decimal(total_cost)
        if parsed is None or cost is None or cost <= 0:
            return None
        try:
            return safe_finite(parsed / cost * _D_HUNDRED)
        except (decimal.InvalidOperation, ArithmeticError):
            return None

    def _estimate_already_includes_sell(detail, asof_date):
        """按份额逆推规则，卖出日不早于目标日时目标份额已包含该笔卖出。"""
        sell_date = parse_ymd(detail.get("sell_date"))
        target_date = parse_ymd(asof_date)
        return sell_date is not None and target_date is not None and sell_date >= target_date

    for position in positions or []:
        if not isinstance(position, dict) or position.get("cleared_today"):
            continue
        official_already_asof = bool(position.pop("_official_pnl_asof", False))
        estimated_already_asof = bool(position.pop("_estimated_pnl_asof", False))
        estimated_asof_date = position.pop("_estimated_pnl_asof_date", None)
        detail = sell_by_code.get(position.get("code"))
        if not isinstance(detail, dict):
            continue
        preview_adjustment = strict_decimal(detail.get("amount"))
        if (preview_adjustment is not None
                and not (
                    (official_already_asof and detail.get("kind") == "official")
                    or (estimated_already_asof
                        and detail.get("kind") in {"live", "locked", "estimate", "pending"}
                        and _estimate_already_includes_sell(detail, estimated_asof_date))
                )):
            _add(position, "preview_daily_pnl", preview_adjustment, keep_decimal=True)
        estimated_adjustment = strict_decimal(detail.get("estimated_amount"))
        official_adjustment = strict_decimal(detail.get("official_amount"))
        legacy_changed = False
        if (estimated_adjustment is not None
                and not (estimated_already_asof
                         and _estimate_already_includes_sell(detail, estimated_asof_date))):
            legacy_changed = _add(
                position, "estimated_daily_pnl", estimated_adjustment,
            ) or legacy_changed
        if official_adjustment is not None and not official_already_asof:
            legacy_changed = _add(
                position, "official_daily_pnl", official_adjustment,
            ) or legacy_changed
        if not legacy_changed:
            continue

        total_cost = position.get("total_cost")
        position["official_daily_pnl_pct"] = _pct(
            position.get("official_daily_pnl"), total_cost,
        )
        position["estimated_daily_pnl_pct"] = _pct(
            position.get("estimated_daily_pnl"), total_cost,
        )
        est = strict_decimal(position.get("estimated_daily_pnl"))
        official = strict_decimal(position.get("official_daily_pnl"))
        if est is not None and official is not None:
            error = est - official
            position["daily_pnl_error"] = safe_finite(error)
            position["daily_pnl_error_pct"] = _pct(error, total_cost)
        else:
            position["daily_pnl_error"] = None
            position["daily_pnl_error_pct"] = None


def _with_partial_sell_adjustments(positions, fund_list, cache, today_ymd, row_map=None,
                                   closed_session=None, inflight_session=None, payload_now=None):
    """返回补齐部分卖出当日收益的持仓副本，不改写调用方传入列表或行。

    payload_now 须与生成持仓行时同一只钟(当日快照 live/locked 按它判，见 _day_snapshot_kind)。
    """
    adjusted = [dict(position) if isinstance(position, dict) else position
                for position in (positions or [])]
    _partial_total, _partial_any, breakdown = _compute_preview_partial_sell_pnl(
        adjusted, fund_list, cache, today_ymd, row_map=row_map,
        closed_session=closed_session, with_breakdown=True, inflight_session=inflight_session,
        payload_now=payload_now,
    )
    _apply_partial_sell_adjustments_to_positions(adjusted, breakdown)
    return adjusted


def _digits8(s):
    """任意日期串 → YYYYMMDD 8 位数字(比较用);非法返 ''。"""
    if not isinstance(s, str):
        return ""
    d = "".join(ch for ch in s if ch.isdigit())[:8]
    return d if len(d) == 8 else ""


def _reverse_inputs_broken(item) -> bool:
    '份额**逆推**所依赖的容器有没有坏 —— 坏 = 逆推结果不可信,不是「没有交易」。'
    if not isinstance(item, dict):
        return True
    # 行级当前份额:缺失 = watchlist 兼容按 0;显式脏值 / 负数 = 逆推基数不可信。
    # ★ v1.9.23 codex R19-P1#1:业务 loader 先洗过一道,盘上 shares="坏值" 到这里
    # 已是 Decimal("0") —— strict_decimal 眼里完全合法,守门整个失效(实测 False,
    # 叠一笔 pending sell 后错误入账)。洗数产出的 0 现在是 DirtyDecimal,先问它。
    raw_shares = item.get("shares")
    if is_dirty_zero(raw_shares):
        return True
    if raw_shares not in (None, ""):
        cur = strict_decimal(raw_shares)
        if cur is None or cur < 0:
            return True
    # 有后续买入时同样需要建仓日来区分导入份额与更早的真实流水。
    # 旧记录未提供日期仍兼容，显式非法日期不能算作已覆盖。
    raw_created = item.get("created")
    if raw_created not in (None, "") and parse_ymd(raw_created) is None:
        return True
    for field in ("history", "pending_sells", "failed_pending"):
        entries, ok = container_entries(item, field)
        if not ok:
            return True
        for entry in entries:
            if not isinstance(entry, dict):
                return True            # rows_of 会把它过滤掉 → 变成「没有这笔交易」
            if field == "history":
                if entry.get("type") not in ("buy", "sell"):
                    return True        # R10:未知/缺失 type = 对份额的影响不可知
                if not _reverse_fields_readable(entry, "date", "shares"):
                    return True
            elif not _reverse_fields_readable(entry, "sell_date", "sell_shares"):
                return True
    legacy = item.get("pending_sell")
    if legacy is None:
        return False
    # legacy 是「一个 dict」而不是队列:非 None 又不是 dict = 一笔读不出来的卖出
    if not isinstance(legacy, dict):
        return True
    return not _reverse_fields_readable(legacy, "sell_date", "sell_shares")


def _reverse_fields_readable(entry, date_key, shares_key) -> bool:
    '逆推要用的两个字段都解析得出吗。解析不出 = 这笔交易的份额归属不可知。'
    if parse_ymd(entry.get(date_key)) is None:
        return False
    shares = strict_decimal(entry.get(shares_key))
    return shares is not None and shares > 0


def _pending_sell_rows_for_reverse(item):
    """「已扣份额但 history 未落账」的全部卖出条目:`pending_sells` + `failed_pending`
    + legacy 单值 `pending_sell`。份额**逆推**链专用。

    为什么不用 `fund_sanitizer.pending_sell_rows`:那一份的口径是
    `pending_sells` + legacy(= `_compute_pending_market` 的在途金额口径),**不含**
    `failed_pending`。而逆推问的是「份额已经从 shares 里扣掉了没有」—— 归档进
    failed_pending 的那几笔份额同样扣过、同样没落 history,漏加回就会让净值日适用
    份额偏小。两个口径都对,只是回答的不是同一个问题,所以不合并成一份
    (`pending_sell_rows` 的 docstring ⚠ 段已写明第三方口径要自行组合)。

    ★ codex R7-P1:此处此前是 `item.get(fld)` + `isinstance(..., list)` 手写三段,
    是第 N 份近似判据;`rows_of` / `legacy_pending_sell_row` 是同语义的真源。
    """
    rows = rows_of(item, "pending_sells") + rows_of(item, "failed_pending")
    legacy = legacy_pending_sell_row(item)
    if legacy is not None:
        rows.append(legacy)
    return rows


def _shares_asof_nav_date(item, nav_date):
    '事件净值日适用份额。'
    if _reverse_inputs_broken(item):
        return None
    # ★ v1.9.23 codex R10-P1#3:行级份额不再拿 `D(... or 0)` —— `D()` 对坏值兜 0 不抛,
    # 原来的 try/except 是**死代码**,`shares="坏值"` 会以 0 为基数逆推、被 pending 加回
    # 正份额后照常入账(探针实测记出 3.0)。守门(R10 起含行级 shares)已保证:缺失 = 0
    # (watchlist 原语义),有值则严格解析得出且非负。这里的 None 分支守门后不可达,
    # 防御性保留 —— 守门口径将来若漂移,宁可判不可计算也不当 0。
    raw_shares = item.get("shares")
    if is_dirty_zero(raw_shares):
        return None                     # R19:洗数兜出来的 0,不是真的 0 份
    cur = _D_ZERO if raw_shares in (None, "") else strict_decimal(raw_shares)
    if cur is None:
        return None
    nd = _digits8(nav_date)
    if not nd:
        # R10:事件的 nav_date 读不出来 = 这笔收益的时间归属不可知 → 不可计算
        # (调用方跳过该事件),不再拿当前份额记账 —— 旧行为 `return cur` 等于
        # 「日期坏了就当没买卖过」,与 R8 修掉的那类 fail-open 同构。
        return None
    # 直接录入的期初份额只从建仓次日起生效，后续加仓不能改变这条边界。
    # 即使 created 晚于真实流水，仍按净值日前的实际买卖计算已有份额。
    created = parse_ymd(item.get("created"))
    before_opening = created is not None and nd <= created.strftime("%Y%m%d")
    adj = _D_ZERO if before_opening else cur
    # ★ codex R7-P1:这里此前仍是 `item.get("history") or []` 裸迭代 → R10 起守门已
    # 验到条目字段(type ∈ buy/sell、日期过 parse_ymd、份额严格 > 0),下面的
    # strict_decimal 返 None / 未知 type 均属守门口径漂移 —— 按不可计算处理,不当 0。
    for h in history_rows(item):
        if h.get("type") not in ("buy", "sell"):
            return None
        hd = _digits8(h.get("date"))
        if not hd or (hd < nd) != before_opening:
            continue
        sh = strict_decimal(h.get("shares"))
        if sh is None:
            return None
        change = sh if h["type"] == "buy" else -sh
        adj += change if before_opening else -change
    for p in _pending_sell_rows_for_reverse(item):
        sd = _digits8(p.get("sell_date"))
        if sd and (sd < nd) == before_opening:
            ssh = strict_decimal(p.get("sell_shares"))
            if ssh is None:
                return None
            adj += -ssh if before_opening else ssh
    if before_opening:
        return max(_D_ZERO, adj)
    return adj if adj >= _D_ZERO else cur


def _gap_blocks_bridge_event(item, gap_from, nav_date):
    """桥接事件该不该**跳过**。True = 跳过(宁可少记,等官方后续对账)。

    codex round-6 P2-b:桥接事件覆盖 (gap_from, nav_date] 多个日历日,把整段 Δ 套到
    单日适用份额上;缺口内若发生过买卖(history 或 pending 卖出),份额归属没有可靠解。

    ★ v1.9.23 codex R8-P1#1 改名 + 改语义(原 `_has_trades_in_gap`):**「查不到交易」
    与「确定没有交易」是两回事**。容器损坏时前一版返回 False = 判定「缺口内无交易」→
    桥接事件照记,反而比数据干净时(有买入 → 正确跳过)记得更多。函数现在回答的是
    调用方真正要问的那个问题「这段缺口能不能可靠归属份额」,不确定即 True。

    R7 那轮把裸迭代换成 `history_rows` 只解决了「不 500」,fail-open 反而被测试锁死了 ——
    收口不能只看「不抛异常」,还得看降级方向对不对。
    """
    if _reverse_inputs_broken(item):
        return True             # 读不出流水 = 无法排除缺口内有交易
    gf, nd = _digits8(gap_from), _digits8(nav_date)
    if not gf or not nd:
        # R10:窗口端点读不出来 = 缺口范围不可知 → 同样「无法排除缺口内有交易」。
        # 旧行为 return False 等于「日期坏了就当缺口里没交易」,方向反了。
        # (nav_date 一侧调用方已用 parse_ymd 前置守门,此分支实际只有 gap_from 会走到。)
        return True
    for h in history_rows(item):
        if h.get("type") in ("buy", "sell"):
            hd = _digits8(h.get("date"))
            if hd and gf < hd <= nd:
                return True
    for p in _pending_sell_rows_for_reverse(item):
        sd = _digits8(p.get("sell_date"))
        if sd and gf < sd <= nd:
            return True
    return False


def _booked_event_delta(event):
    """入账事件的单份 Δ;不可信返回 None。

    v1.12.44 修订 / 冲销事件(带 `replaces` = 当初入账的那一笔):Δ = 修订后完整一笔 − 当初那一笔,
    两笔都走 `_official_per_share_delta`(含除息日复权修正);纯冲销(不带新一笔)Δ = −当初那一笔。
    两笔同一净值日、由调用方乘同一份额,与当初入账的份额口径一致。"""
    replaces = event.get("replaces")
    if replaces is None:
        return _official_per_share_delta(event)
    if not isinstance(replaces, dict):
        return None
    old = _official_per_share_delta(replaces)
    if old is None:
        return None
    if event.get("nav") is None and event.get("base_nav") is None:
        return -old
    new = _official_per_share_delta(event)
    return None if new is None else new - old


def compute_booked_daily_pnl(fund_list, log, today_iso):
    'v1.9.12:「入账口径」当日收益。'
    held_codes = set()
    candidate_items = {}
    for item in fund_list or []:
        # 不参与今日汇总的互认份额由调用方先行剔除（不算「应入账未入账」）。
        try:
            shares = D(item.get("shares") or 0)
        except (TypeError, decimal.InvalidOperation, ValueError):
            continue
        code = item.get("code")
        if not code:
            continue
        candidate_items[code] = item
        if shares > 0:
            held_codes.add(code)
    funds_log = (log or {}).get("funds") or {}
    if not isinstance(funds_log, dict):
        funds_log = {}

    def _fund_events(code):
        ent = funds_log.get(code)
        events = ent.get("events") if isinstance(ent, dict) else None
        if not isinstance(events, list):
            return []
        out = []
        for e in events:
            if not isinstance(e, dict):
                continue
            bd = e.get("booked_date")
            # R10:booked_date 也过真日历校验(parse_ymd 非 str / 非法日期一律 None);
            # len==10 钉死 dash ISO 形态,`bd <= today_iso` 的字典序比较才有意义。
            if not (isinstance(bd, str) and len(bd) == 10
                    and parse_ymd(bd) is not None and bd <= today_iso):
                continue
            out.append(e)
        return out


    eligible = {}  # code -> [(booked_date, nav_date, eff_shares, delta)]
    for code, item in candidate_items.items():
        rows = []
        for e in _fund_events(code):
            # ★ v1.9.23 codex R10-P1#3:nav / base_nav / rate 此前拿 `D()` 转 —— 它对
            # 坏值「兜 0 不抛」,外层 try/except 永远不触发:`nav="坏值"` 变 0 记出
            # `-base_nav` 的巨额假亏损(探针实测 -150),`rate="坏值"` 变 0 触发分红
            # 修正分支、把真实净值差覆盖成 0(探针实测 +10 → 0)。全部改严格解析:
            # 解析不出 = 事件不可信,跳过该事件(宁可少记等下轮披露,不记假账)。
            # 净值必须 > 0(基金净值恒正,0/负只能是坏数据)。
            if "replaces" not in e:
                nav_d = strict_decimal(e.get("nav"))
                base_d = strict_decimal(e.get("base_nav"))
                if nav_d is None or base_d is None or nav_d <= 0 or base_d <= 0:
                    continue
            if parse_ymd(e.get("nav_date")) is None:
                continue  # 净值日读不出来 = 份额归属定不了,整个事件跳过
            try:
                delta = _booked_event_delta(e)
                if delta is None:
                    continue
            except decimal.DecimalException:
                continue  # 病态指数(如 1e±999999)的算术溢出:事件不可信,跳过
            # codex round-6 P2-b:缺口内有交易的桥接事件,整段 Δ 无法可靠归属份额 → 跳过
            gap_from = e.get("gap_from")
            if gap_from and _gap_blocks_bridge_event(item, gap_from, e.get("nav_date")):
                continue
            # codex round-1 P1:份额按事件净值日适用值逆推,晚披露期间买卖不错记单位
            eff = _shares_asof_nav_date(item, e.get("nav_date"))
            # ★ v1.9.23 codex R8-P1#1:None = 逆推不可计算(流水容器损坏)。宁可这只基金
            # 这一轮不入账(计进 booked_missing_count,面板显示「待披露」),也不拿一个
            # 已知不可信的份额乘 Δnav 记出一笔假账 —— 入账口径的数是要跟银行对的。
            if eff is None or (code not in held_codes and eff <= 0):
                continue
            rows.append((e["booked_date"], e.get("nav_date"), eff, delta))
        if rows:
            eligible[code] = rows
    booked_date = None
    for rows in eligible.values():
        for bd, _nd, _eff, _delta in rows:
            if booked_date is None or bd > booked_date:
                booked_date = bd
    if booked_date is None:
        return {"booked_date": None, "per_code": {}, "booked_count": 0,
                "booked_missing_count": len(held_codes)}
    per_code = {}
    for code, rows in eligible.items():
        amount = _D_ZERO
        nav_dates = []
        hit = False
        for bd, nd, eff, delta in rows:
            if bd != booked_date:
                continue
            amount += eff * delta
            if isinstance(nd, str):
                nav_dates.append(nd)
            hit = True
        if hit:
            # v1.12.44:修订事件与原事件可同净值日,列表去重(金额照常逐事件累加)。
            per_code[code] = {"amount": amount, "nav_dates": sorted(set(nav_dates))}
    return {
        "booked_date": booked_date,
        "per_code": per_code,
        "booked_count": len(per_code),
        "booked_missing_count": max(0, len(held_codes - set(per_code)))
    }
