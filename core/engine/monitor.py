"""实时监控引擎：拉行情 / 估值 / 结算待结算卖出。

估值优先级：官方 > 拟合（锚指数涨跌，真外盘锚叠汇率）> 债券均值 > 官方兜底；
持仓穿透在逐基金资格闸内挑战现役拟合。
v1.16.0：天天基金盘中估值（GSZ）2026-07 下线后再无数据，依赖它的「实时 / 混合 / 实时(降级)」三档、
混合权重、硬降级、盘后失真守门与基础候选间的误差驱动择源随之删除。
"""
import copy
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import os
import re
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Lock, RLock
from time import monotonic


from core import config as _core_config
from core.cache_view_capture import publish_cache_view
from core.config import (
    CACHE_LOCK,
    INDICES_ETF,
    INDICES_GLOBAL,
    MARKET_PROBES,
    is_valid_anchor,
    load_cache,
    save_cache,
)
from core import anchor_catalog, hk_mutual, mutual_identity
from core import anchor_overrides
from core import cache_schema
from core import fund_sanitizer
from core import funds_schema
from core.funds_schema import FundViews
from core import nav_confirm_log
from core import redeem_fee
from core import stage_timing
from core import user_cache_guard
from core import trading_calendar
from core.user_store import extract_user_fields, overlay_user_cache, require_store
from core.data import (
    FETCHER,
    FUND_CODE_CACHE_SIZE,
    GLOBAL_FETCH_POOL,
    HOLDING_V2_IDENTITY_OVERRIDES,
    LRUCache,
)
from core.engine.anchor_resolver import (
    peek_all_resolved,
    peek_all_shadow_candidates,
    peek_resolved_anchor,
    refresh_holdings_anchors,
)
from core.engine import fx_rates as fx_rates_mod
from core.engine import gold as gold_mod
from core.engine import cycle_inputs as _cycle_inputs
from core.engine import official_fetch
from core.engine import official_mode
from core.engine import quote_stream
from core.money import (
    D, PLACES_PNL, SHARES_REL_EPSILON,
    contract_decimal, holding_total_cost, same_persisted, shares_close_leq,
    stored_decimal, subscription_shares, usable_decimal,
)
from core.pending_projection import BUY_ORIGIN_DCA_PREDICTION, buy_origin
from core import cost_order, dca_records, mutual_trades
from core.safe_num import finite_mean, safe_finite, strict_finite
# now_bjt 取别名:本模块多处函数内已有同名**局部变量**(_anchor_traded_today /
# _is_overnight_carry_window / _compute_market_times 的钟快照),直接同名导入会被遮蔽。
from core.timeutil import clock_override as _clock_override
from core.timeutil import now_bjt as _now_bjt
from core.timeutil import parse_ymd, today_bjt
from core.valuation import anchor_adapt
from core.valuation import product_names
from core.valuation import anchor_iopv
from core.valuation import candidates, fx_quality, mutual_sessions
from core.valuation import convertible_mix
from core.valuation import domestic_candidates
from core.valuation import ensemble
from core.valuation import evaluation
from core.valuation import evidence_ledger
from core.valuation import holding_basket
from core.valuation import holding_candidate
from core.valuation import nav_alignment
from core.valuation import official_sanity
from core.valuation import official_guard, official_window
from core.valuation import overnight_identity
from core.valuation import overseas_sessions
from core.valuation import qdii_candidates
from core.valuation import champion_display, display_switch
from core.valuation import regions
from core.valuation import session_schedule
from core.valuation import registry
from core.valuation import shadow as shadow_helper
from core.valuation.promotion import _is_mirror
from core.valuation.constants import (
    _ANCHOR_CURRENCY,
    _CANDIDATE_ERROR_MIN_SAMPLES,
    _CANDIDATE_FORMULA_VERSIONS,
    _DISPLAY_BAND_FIELDS,
    _DISPLAY_POLICY_GRANDFATHER_VERSION,
    _DISPLAY_POLICY_VERSION,
    _DISPLAY_STATUS_MARKET_CLOSED,
    _DISPLAY_STATUS_RECORDED,
    _DISPLAY_STATUS_UNATTRIBUTED,
    _FX_CHANGE_PCT_CLAMP,
    _PENDING_ESTIMATES_MAX,
)
from core.valuation.constants import _SHADOW_ERRORS_FORMULA_VERSION

# 以下常量已迁出且本模块不再内部使用(逻辑随 evaluation.py 迁走),仅为兼容历史
# `from core.engine.monitor import _BAND_MAX_PP` 等用法(含测试)以 re-export 别名转出。
from core.valuation.constants import _BAND_MAX_PP as _BAND_MAX_PP  # noqa: F401
from core.valuation.constants import _BAND_MIN_PP as _BAND_MIN_PP  # noqa: F401
from core.valuation.constants import _BAND_MIN_SAMPLES as _BAND_MIN_SAMPLES  # noqa: F401
from core.valuation.constants import _BAND_RECENT_N as _BAND_RECENT_N  # noqa: F401
from core.valuation.constants import _ERROR_HISTORY_MAX as _ERROR_HISTORY_MAX  # noqa: F401
from core.valuation.constants import _ERROR_OFFSET_CLAMP as _ERROR_OFFSET_CLAMP  # noqa: F401
from core.valuation.constants import _ERROR_OFFSET_MIN_SAMPLES as _ERROR_OFFSET_MIN_SAMPLES  # noqa: F401
from core.valuation.models import Candidate, ValuationResult

logger = logging.getLogger(__name__)


_FUNDS_WRITE_LISTENER: ContextVar = ContextVar("fc_funds_write_listener", default=None)
# v1.13.0 阶段 A:`get_actual_nav` 把本次返回值的来源(进程缓存 / 网络 / 磁盘回退)记在调用线程的上下文里,
# `_fetch_nav_worker` 紧接着读走交给官净日期守卫;被测试 monkeypatch 掉的 get_actual_nav 不设置 → None(来源不明,按最保守的进程缓存规则)。
_NAV_SOURCE: ContextVar = ContextVar("fc_nav_source", default=None)
# v1.13.0 阶段 A(Review P2):`_compute_market_times` 抓到的那份黄金行情的缓存时刻,同线程内由 `_run_monitor` 读走
# 交给状态机(版本必须对应实际消费的数据,不能在周期尾部再 peek 一次)。被测试打桩的 `_compute_market_times` 不设置 → 0.0。
_GOLD_AS_OF: ContextVar = ContextVar("fc_gold_as_of", default=0.0)


def _bjt_now_aware():
    """统一时钟的 BJT aware 形态(测试可能把 `_now_bjt` 打桩成 naive 值,这里补时区),给原先各自 `datetime.now(...)` 的回退用。"""
    now = _now_bjt()
    return now if now.tzinfo is not None else now.replace(tzinfo=timezone(timedelta(hours=8)))


def _us_now_aware():
    from zoneinfo import ZoneInfo
    return _bjt_now_aware().astimezone(ZoneInfo("America/New_York"))


class observe_funds_writes:
    """`with observe_funds_writes(on_written, before_write=...): run_monitor(...)`。

    两个阶段都在**持有 funds 锁**时被调用(锁内不可能再插进别的写者):
      - `before_write()`:即将 `save_funds` 之前 —— 监听者可核对「此刻的资金事实是否仍是
        构建起点那份」(review P1:外部失效 / 外部改盘若发生在自写盘之前,豁免不成立);
      - `on_written()`:`save_funds` 成功之后 —— 监听者 stat 到的就是自己刚写的这一版。
    回调里只能做零 IO 的轻量动作(stat 一次文件、读代次),绝不能再拿 funds 锁 / CACHE_LOCK。
    回调抛异常不影响结算(已写盘的事实不会被撤销)。
    """

    def __init__(self, on_written, before_write=None):
        self._listener = (before_write, on_written)
        self._token = None

    def __enter__(self):
        self._token = _FUNDS_WRITE_LISTENER.set(self._listener)
        return self

    def __exit__(self, *exc):
        try:
            _FUNDS_WRITE_LISTENER.reset(self._token)
        except ValueError:                       # 纯防御:跨 context reset
            _FUNDS_WRITE_LISTENER.set(None)
        return False


def _notify_funds_listener(index: int) -> None:
    listener = _FUNDS_WRITE_LISTENER.get()
    if listener is None or listener[index] is None:
        return
    try:
        listener[index]()
    except Exception:                            # noqa: BLE001 — 监听者出错不影响结算
        logger.debug("funds 写盘监听者异常(phase=%s)", index, exc_info=True)


def note_funds_writing() -> None:
    """结算链即将写盘(仍在 funds 锁内)的通知点;无人监听时零开销。"""
    _notify_funds_listener(0)


def note_funds_written() -> None:
    """结算链写盘成功后的通知点;无人监听时零开销。"""
    _notify_funds_listener(1)


_EVIDENCE_LEDGER_LAST_WARN_TS = 0.0
_EVIDENCE_PRODUCER_LAST_WARN_TS = 0.0
_EVIDENCE_LEDGER_WARN_INTERVAL = 15 * 60

# ── 「旧 anchor 派生累积」字段集(单一真源,v1.9.25)────────────────────────────
# 换锚 / 脏 strategy 重解时必须整体失效的字段。**清表**(`_clear_anchor_derived`)与
# **「是否残留」判定**(冷启动前的矛盾状态检查)两处都从这里取,防两份名单各自漂。
# `model_shadow_errors` 不在内 —— 它是模型影子,与 anchor 无关,故意保留。
_ANCHOR_DERIVED_FIELDS = (
    cache_schema.ERROR_HISTORY, cache_schema.CANDIDATE_ERRORS,
    cache_schema.SHADOW_ERRORS, cache_schema.ERROR_OFFSET,
    cache_schema.PENDING_ESTIMATES, cache_schema.INTRADAY_PNL_SNAPSHOT,
)
# 无 CacheField 注册、只能直接 pop 的旧 anchor 派生字段:
#  - intraday_carry:当日海外估值冻结快照,estimate_one 傍晚 replay,不清则换 anchor 当天「像没换」(codex P2 轮1)
# v1.12.7 起不再迁移旧单槽 last_est,残留键原样忽略(既不迁回 pending_estimates,也不参与此处判据)。
#  - label_voided:互认份额因官方标签被推翻而暂时移出误差表的样本，换锚后不能再放回新锚的表(普通基金不会有这个键)
_ANCHOR_DERIVED_UNREGISTERED = ("intraday_carry", evaluation.LABEL_VOIDED_KEY, mutual_sessions.QUOTES_KEY)
# 「有没有旧锚估值累积」的**触发判据**:只认上面两组(误差表 / pending / 当日快照)。
# ★ 故意**不含 actual / deviation**:`actual` 是官方已公布净值 —— 锚无关的事实,一条
# 「只有 actual、还没 strategy」的 entry 是完全正常的状态(净值先抓到、策略还没推出来)。
# 把它当成「残留」去清,该基金当轮就没 row、金额被悄悄少算(tests/test_fund_sanitizer.py
# ::test_repaired_name_fund_still_counts_in_totals 正是锁这条,v1.9.25 我一度踩中被它打回)。
# 真触发时仍调 `_clear_anchor_derived` 走完整失效范围(actual/deviation 由 STRATEGY 级联带走),
# 因为那种 entry 已确有污染历史,净值下一次抓取会补回。
_ANCHOR_DERIVED_ESTIMATE_KEYS = frozenset(
    [f.name for f in _ANCHOR_DERIVED_FIELDS] + list(_ANCHOR_DERIVED_UNREGISTERED))

_D_ZERO = Decimal("0")
# v1.10.21 T56:估值异常被隔离的降级行来源标签(前端 srcShort 对未知键原样显示)。
_EST_SOURCE_ISOLATED = "估值异常"
_D_ONE = Decimal("1")
_D_HUNDRED = Decimal("100")
# 镜像 web/fund_ops.SHARES_EPSILON(core 不反向依赖 web,单向依赖红线;故本地定义同值)。
# 用于 _settle_pending_sells:全清结算抹 cost 前判定「当前是否仍无持仓」。
# R24-P1#2:容差与 core 契约同源(schema/CRUD/health/结算同一把尺)
_SHARES_EPSILON = SHARES_REL_EPSILON


def _stored(v, kind, what):
    """存量金额的抛异常包装(校验不量化,原精度参与计算 —— R26-P1#1)。"""
    q, why = stored_decimal(v, kind)
    if q is None:
        raise ValueError(f"{what} {why}: {v!r}")
    return q


def _cache_actual(cache, code):
    """从派生 cache 取结构合法的 official actual；损坏值按缺失降级。"""
    if not isinstance(cache, Mapping):
        return None
    entry = cache.get(code)
    if not isinstance(entry, Mapping):
        return None
    actual = hk_mutual.verified_actual(code, entry.get("actual"))
    return actual if isinstance(actual, Mapping) else None


# 互认份额官方记录里逐日事实的内部键(约定第 2 节)，数据源层定义常量后改为直接引用。
_MUTUAL_DAYS_KEY = mutual_identity.MUTUAL_DAYS_KEY


@contextmanager
def _current_nav_codes(cache, codes):
    """出网结束再核本轮读取的分片身份，锁持有到入账或持仓保存结束。

    估值缓存末尾的版本校验无法撤销已经写出的流水。只跳过并发变动的基金，
    保留其在途队列，下一轮用新视图重新取价。普通字典只用于离线计算。
    """
    if not isinstance(cache, _core_config.CacheSnapshot):
        yield set(codes)
        return
    with _core_config.state_file_lock(_core_config.CACHE_FILE):
        stamps = _core_config.cache_entry_file_identities(codes)
        yield {code for code, stamp in stamps if cache.file_identities.get(code) == stamp}


def _contract(v, kind, what, *, preserve_nonzero=False):
    """结算链的契约解析:core.money.contract_decimal 的抛异常包装 —— None 一律
    抛 ValueError 进外层 except 走 retry → failed_pending 归档(不可逆落账前拦死)。

    preserve_nonzero 见 core.money.contract_decimal(R27-P2#2:非零成本被量化
    抹成 0 时拒绝落账,与 CRUD 买入同口径)。"""
    q, why = contract_decimal(v, kind, preserve_nonzero=preserve_nonzero)
    if q is None:
        raise ValueError(f"{what} {why}: {v!r}")
    return q

# v1.3.0:est_source(strip "(海外)" 后)→ 候选 method 的映射。
# 命中表 = 该候选 selected=True;不命中(官方/均值)= 无 winner,所有 selected=False。
_SOURCE_TO_METHOD = {
    "拟合": "fit",
    "持仓穿透": "holding_top10",
    # v1.9.14:幅度校准中选(rate×β)的 source 变体,候选表 selected 标记同映射。
    "持仓穿透·校准": "holding_top10",
    # v1.9.27:fit 幅度校准。本表是 **dict 精确匹配**(非 startswith),不补则「拟合·校准」
    # 中选日候选表全无 selected 标记;quality.py 的 _source_to_method 用 startswith("拟合")
    # 已天然覆盖,无需改。
    "拟合·校准": "fit",
}


def _no_strategy_fallback():
    """cache 里没有 strategy 时,`estimate_one` 本轮用的**临时**策略(每次返回新 dict)。

    v1.9.23 R5 codex P1#2 起 `_init_strategies` 会对「name 是 sanitizer 兜底值」的行
    **故意不写** strategy(假名推出的宽基锚会污染全局共享 cache),于是热路径必须能在
    无策略下继续出估值 —— 只降级、绝不把这只基金从 results 里丢掉(丢掉 = 悄悄少算钱)。

    三个字段值都不是随手填的:
      - `anchor=""`:必须**显式给空串**。`core.valuation.candidates._anchor_day_context`
        对缺 anchor 键的 strategy 默认 `sh000300` —— 那正是本次要避免的「假名推出的宽基锚」,
        会让这轮的 fit 候选误差样本落进全局共享的 candidate_errors。空串取不到报价 →
        p_date 空 → fit 不合格 → 本轮没有模型估值,回显最近一次官方涨幅(与名称无关,跨用户口径一致)。
      - `algo_id="BASIC"`:不是 BOND(没有债券均值兜底可用),走通用指数路径再由空 anchor 挡掉。
      - `anchor_source="default"`:`anchor_adapt` 派生成 `unresolved`(前端「未识别·临时锚」),
        与实情一致;用 `none` 会显示成「无需指数适配」,那是债/货的语义,会误导。
    本 dict 只活在单次 estimate_one 调用栈里,不写 entry、不落盘。
    """
    return {"algo_id": "BASIC", "anchor": "", "desc": "名称待补全", "anchor_source": "default"}


# v0.5.53:pending_sells 单条结算异常时(数据坏 / nav 解析失败)无限重试会
# 每 5s 触发一次 ERROR 日志,且永远占着 pending_sells 队列。超过此阈值后
# 将该条目转移到 failed_pending(同 fund 内),停止重试,等待人工介入。
PENDING_SELL_MAX_RETRY = 10
# v1.8.5:pending 买入结算重试上限(对齐 sell)。超过后条目移到 failed_pending_buys、停止重试、
# 打 CRITICAL,等人工介入。常见触发:buy_amount/fee_rate 跨版本写坏、settle_nav 解析失败。
PENDING_BUY_MAX_RETRY = 10

# 估值调参(_ERROR_*/_BAND_*/_PENDING_ESTIMATES_MAX/_ANCHOR_CURRENCY/_FX_CHANGE_PCT_CLAMP)
# 已迁至 core/valuation/constants.py,本模块顶部 import 回来(保留历史
# `from core.engine.monitor import _BAND_MAX_PP` 等用法);参数真源是 core/valuation/constants.py。

# v1.8.14 M3-2:持仓穿透观测白名单 —— 四只都继续攒独立、带公式版本的前向证据。
_HOLDING_SHADOW_WHITELIST = frozenset({"014002", "017730", "018229", "270023"})


_HOLDING_CANDIDATE_MIN_SAMPLES = holding_basket.RUNTIME_CANDIDATE_MIN_SAMPLES
_HOLDING_CANDIDATE_MIN_GAIN_PP = 0.1
# v1.9.43:017730 amp 在 20 条严格 forward 样本后改走独立 canary：直接挑战 fit，
# 不再依赖 raw holding 先中选。代码名单不等于启用；逐基金开关与 bias 例外均默认关闭。
_HOLDING_AMP_RUNTIME_CODES = holding_basket.AMP_RUNTIME_CANDIDATE_CODES
_HOLDING_TERMINAL_KEY = "terminal_selection"
_HOLDING_AMP_PROVENANCE_FIELDS = (
    "raw_candidate",
    "raw_formula_version",
    "raw_basket_fingerprint",
    "display_candidate",
    "display_formula_version",
    "display_beta",
    "display_bias_exception_used",
)
# v1.12.43:三指数 canary 展示槽的来源证据(公式版本 + 权重 + 训练末日),与 display_rate 成对盖章 / 摘章。
_CONVERTIBLE_DISPLAY_MODEL_KEY = "display_model"
# v1.12.23 D17:估值槽里由收尾展示盖章 / 休市摘章维护的键 —— 判断本轮重建的槽与旧槽是否同一份估值
# 内容时不计(重建时它们还是默认值，收尾才补齐)。
_SLOT_STAMP_KEYS = frozenset({
    "updated_at", "display_rate", "display_source", "display_policy_version", "display_status",
    "fit_amp_beta", *_HOLDING_AMP_PROVENANCE_FIELDS, *_DISPLAY_BAND_FIELDS,
    _CONVERTIBLE_DISPLAY_MODEL_KEY,
    "display_anchor", *champion_display.BASE_SLOT_KEYS,
})


def _slot_content_unchanged(prev_slot, new_slot):
    """本轮重建的估值槽与旧槽(不计盖章键)是否落盘同值;旧槽缺合法 updated_at 时按变化处理。"""
    if not isinstance(prev_slot, dict) or not isinstance(new_slot, dict):
        return False
    if not isinstance(prev_slot.get("updated_at"), str):
        return False
    return same_persisted(
        {k: v for k, v in prev_slot.items() if k not in _SLOT_STAMP_KEYS},
        {k: v for k, v in new_slot.items() if k not in _SLOT_STAMP_KEYS},
    )


_FIT_AMP_CODES = frozenset({"160422", "011608", "160119", "009860"})
_HOLDING_CANDIDATE_FULL_CONFIDENCE_SAMPLES = 8
_HOLDING_CANDIDATE_QUOTE_MAX_AGE = 20 * 60
# v1.12.6:港股真外盘锚 A 股连休后首个净值日的可信度说明(判据见 hk_multi_session_gate)。
# 此判据有意不读港股全日休市表；市场状态和估值场次选择仍用该表。
# 港股同休的日子也会命中,所以措辞只说「可能」。
_HK_MULTI_SESSION_REASON = "A股休市期间港股可能另有交易日，官方净值可能含多场累计；本估值只含最新一场"
# 前十持仓拉取失败冷却(秒):get_fund_holdings 失败返回空且**不缓存空值**,不冷却会在上游
# 故障期按 monitor 周期(~5s)× 白名单只数重试风暴(M3-3 网络预算的引擎侧半边)。
_HOLDING_FETCH_FAIL_COOLDOWN = 15 * 60
# 提交节流(秒):行情 TTL 15min,篮子行 60s 内重取只是命中内存缓存做无谓合并;
# 每 code 至多每分钟一个后台任务,省 fetch 池槽位(codex P2 非阻塞化的配套)。
_HOLDING_SUBMIT_INTERVAL = 60
# pending.model_shadow 只带 M2 配对(record_model_shadow_errors)+ 读数需要的字段;
# sleeves / missing 明细 / diagnostics 留在 model_shadow_diag,不膨胀 pending 槽。
_HOLDING_PENDING_FIELDS = (
    "rate", "formula_version", "basket_nav_date", "basket_fingerprint",
    "quote_coverage_ratio", "fresh_quote_coverage_ratio", "quote_refresh_oldest_ts",
    "nav_covered_pct", "disclosed_nav_pct", "us_final",
)
# 2026-10 holding_top10_v2 影子:raw 的配对字段 + 评估分桶字段(休市零收益 / FX 中性市场)。
_HOLDING_V2_PENDING_FIELDS = _HOLDING_PENDING_FIELDS + (
    "target_nav_date", "holiday_zero_markets", "fx_neutral_markets",
)
# 2026-10:pending.model_shadow 按 model 合并(_merge_model_shadow_out);本轮无新快照时可沿用
# 旧槽同名快照的 model。不在名单里的旧键随槽重写洗掉。anchor_iopv 另受 FC_IOPV_SHADOW 门控
# (见 _model_shadow_carry_models),且收盘截面一次写定(sticky)。
_MODEL_SHADOW_CARRY_MODELS = frozenset({holding_basket.MODEL_NAME, holding_basket.V2_MODEL_NAME})
_MODEL_SHADOW_STICKY_MODELS = frozenset({anchor_iopv.MODEL_NAME})


def _model_shadow_carry_models():
    """本轮可沿用旧槽快照的 model 集合(开关关闭的模型不沿用 → 关停即熄火)。"""
    if shadow_helper.iopv_shadow_enabled():
        return _MODEL_SHADOW_CARRY_MODELS | {anchor_iopv.MODEL_NAME}
    return _MODEL_SHADOW_CARRY_MODELS
# codex round-3 P2:持仓穿透抓取**专用单工位小池** —— 篮子任务不进
# GLOBAL_FETCH_POOL:共享池是 FIFO,FC_FETCH_WORKERS 最低可到 1,
# 冷启动 4 只白名单的慢披露请求会排在 NAV/prices 主任务前占工位;即便调后提交顺序,
# 跨周期在途任务仍会占住下一轮主刷新的 worker。独立池断根:旁路慢 = 旁路自己排队
# (last-good 行沿用,滞后无损口径),主刷新永远满工位。
_HOLDING_FETCH_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="holding-shadow")


# 2026-10 holding_top10_v2 影子专用单工位池(Review R1 P2-1):v2 与 raw 分开提交、分开收割 —— raw 任务
# 逐字保持「只取 raw 行」(_submit_holding_fetches / _collect_holding_results 与接 v2 前相同),v2 的日韩报价
# 请求慢 / 异常只让 v2 自己排队,不拖 raw 结果交付,也不占 raw 池的工位拖后续基金。
_HOLDING_V2_FETCH_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="holding-shadow-v2")


def _fetch_holding_v2_rows(raw_stocks):
    """v2 后台任务(在 _HOLDING_V2_FETCH_POOL 里跑):在 raw 本轮行的拷贝上只补日韩覆盖身份报价。

    raw 已合并的行情原样沿用、不重取;命中覆盖表的行最多一次无重试、有界超时的请求
    (``core.data.HOLDING_V2_QUOTE_TIMEOUT``),没有命中行时零网络 —— 任务耗时上界即一次请求超时。"""
    return FETCHER.holding_rows_with_identity_overrides(raw_stocks, HOLDING_V2_IDENTITY_OVERRIDES)


def _holding_snapshot_quotes_are_fresh(snap):
    """Whether a holding snapshot is based on a recent successful quote re-merge."""
    if not isinstance(snap, dict):
        return False
    coverage = safe_finite(snap.get("fresh_quote_coverage_ratio"))
    oldest_refresh = safe_finite(snap.get("quote_refresh_oldest_ts"))
    if coverage is None or oldest_refresh is None:
        return False
    quote_age = time.time() - oldest_refresh
    return (
        coverage >= holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
        and -60 <= quote_age <= _HOLDING_CANDIDATE_QUOTE_MAX_AGE
    )


def _holding_snapshot_has_estimate(snap):
    'v1.12.8:holding 快照是否带估值 —— `rate` 或 `mixed_nowcast_rate` 原值至少一个非 None。'
    return isinstance(snap, dict) and (
        snap.get("rate") is not None or snap.get("mixed_nowcast_rate") is not None
    )


def _merge_model_shadow_out(prev_model_shadow, fresh, *, carry_models, sticky_models=frozenset()):
    """按 model 合并本槽 ``pending.model_shadow``(2026-10:raw holding / 影子变体共用)。

    - ``fresh``:本轮合格、应入槽的新快照 ``{model: snapshot}``;
    - ``carry_models``:本轮没有新快照时可沿用旧槽同名快照的 model(「瞬时失败保留」)。开关关闭的
      model 不放进来 → 槽重写即洗掉该键(「关停即熄火」);旧槽里不在其中的键一律不沿用;
    - ``sticky_models``:旧槽已有快照时**不被本轮新值覆盖**的 model(收盘截面一次写定)。

    只有 raw holding 在场时与旧的整键语义逐字等价:合格 → ``{raw: 新快照}``;不合格且旧槽有 →
    沿用旧槽 raw;都没有 → ``None``(调用方省略 model_shadow 键)。按旧槽键序遍历,结果确定。
    """
    prev = prev_model_shadow if isinstance(prev_model_shadow, dict) else {}
    out = {}
    for model, snap in prev.items():
        if model in carry_models and isinstance(snap, dict) and snap:
            out[model] = snap
    for model, snap in (fresh or {}).items():
        if model in sticky_models and model in out:
            continue
        out[model] = snap
    return out or None


def _us_inflight_shadows(prev, shadows, prices, fx_rates):
    """逐个记录美股影子指数的盘中状态。沿用旧值保留状态，同一候选取得终值才清除。"""
    prior = prev.get("us_inflight_shadows") if isinstance(prev, dict) else None
    pending = {key for key in prior if isinstance(key, str)} if isinstance(prior, list) else set()
    if prior is None and isinstance(prev, dict) and isinstance(prev.get("shadow"), dict):
        # 升级前无逐项标记。主场仍在盘中时，同一槽内留下的美股指数也未收盘。
        if any(rec.get("phase") == overseas_sessions.PHASE_INFLIGHT
               for rec in overseas_sessions.session_records(prev).values()):
            pending.update(qt for qt in prev["shadow"] if regions.is_real_us_anchor(qt))
    for qt in shadows:
        if regions.is_real_us_anchor(qt):
            quote = prices.get(qt) or {}
            pending.discard(qt)
            if not fx_quality.us_final_quote(quote.get("date"), quote.get("time"), now=fx_rates.get("_fx_now")):
                pending.add(qt)
    return sorted(pending)


def _holding_runtime_state_allowed(entry, state, code=None):
    """Whether a persisted holding snapshot/carry matches current runtime state."""
    return shadow_helper.holding_runtime_state_allowed(entry, state, code)


def _holding_main_selection_enabled(code):

    if not (
        shadow_helper.model_shadow_enabled()
        and shadow_helper.holding_candidate_enabled()
    ):
        return False
    return bool(
        code in holding_basket.RUNTIME_CANDIDATE_CODES
        or (
            code in _HOLDING_AMP_RUNTIME_CODES
            and shadow_helper.holding_amp_canary_enabled(code)
        )
    )


# T41(v1.10.17):回放分支会直接下标这些键(缺一个就 KeyError),其中三个数值键进 round() /
# D(),effective_date 当 set 元素 / dict 键。intraday_carry 随 cache 落盘、可手改,坏形状必须在
# 回放前挡住 —— 否则一只基金的脏 carry 打断整轮估值。
_CARRY_REPLAY_REQUIRED_KEYS = (
    "est_rate", "est_rate_raw", "error_offset", "est_source", "display_source", "effective_date",
    "band", "band_src", "band_n", "est_rate_low", "est_rate_high",
    "fx_pp", "fx_pair", "confidence", "confidence_reason", "anomaly",
)


# Review R3 P1:碰得到 carry 的 raw 训练标签只有模型路径这五族(× 可选「(海外)」后缀;官方 / 均值
# is_today_real=False 不进 carry)。est_source 不在词表 / display_source 不与之成对 → 整份不回放。
_CARRY_RAW_SOURCES = frozenset(
    f"{base}{suffix}"
    for base in shadow_helper.RAW_SOURCE_BASES
    for suffix in ("", "(海外)")
)


def _carry_source_identity_ok(est_source, display_source):
    """(est_source, display_source) 是否是写入侧能产出的组合(Review R3 P1)。

    R2 只守了类型(非空 str),但「corrupt」/「拟合校准(海外)」(漏「·」)这类串照样过 `startswith("拟合·校准")`
    门禁 —— 数值仍是校准值、标签却成了脏串。词表 + 成对映射(`shadow.source_pair_ok`)后,未知串与交叉组合
    (拟合 raw 配持仓穿透·校准、后缀不齐)一律不可回放,走本轮实时路径。
    """
    return est_source in _CARRY_RAW_SOURCES and shadow_helper.source_pair_ok(est_source, display_source)


def _carry_replay_shape_ok(carry):
    """隔夜 carry 能否安全回放:键齐、est_rate / est_rate_raw / error_offset 是有限数、
    effective_date / est_source / display_source / confidence 是非空 str。不合格 → 调用方丢弃该 carry
    走本轮实时路径。

    守两类字段:「会崩 / 会把非有限值带进 payload」的,以及**来源身份**(est_source / display_source)——
    display_source 是校准 kill-switch(FC_FIT_AMP / holding amp canary)在回放侧的唯一判据,脏值既不能
    证明是 raw 也不能证明是 calibrated,只能整份不回放(Review R2 P1:`str(dict)` 无「·校准」前缀曾绕过
    开关,把校准值配上原始标签回放;R3 P1:类型合法的未知串同样绕过,故再加 raw 词表 + 成对映射)。
    band / fx_pair / anomaly 等纯透传字段在回放块逐字段净化。
    """
    if not isinstance(carry, dict):
        return False
    if any(key not in carry for key in _CARRY_REPLAY_REQUIRED_KEYS):
        return False
    if any(strict_finite(carry[key]) is None for key in ("est_rate", "est_rate_raw", "error_offset")):
        return False
    # 可选串标签(est_time / fx_pair / band_src / confidence_reason)与可选数值(fit_amp_*、band 组)
    # 不在这里判死 —— 回放块逐字段净化(Review P1-2),脏一个字段不丢整份 carry。
    # display_source 例外:它是来源身份,写入侧恒为非空 str(= est_source 或「…·校准」标签),缺 / 空 /
    # 非 str 一律不可回放(Review R2 P1);类型合法还要语义成对(Review R3 P1,见 _carry_source_identity_ok)。
    if not all(
        isinstance(carry[key], str) and bool(carry[key])
        for key in ("effective_date", "est_source", "display_source", "confidence")
    ):
        return False
    return _carry_source_identity_ok(carry["est_source"], carry["display_source"])


# 已退役的基础候选(gsz / hybrid):只用来认旧版本留在盘上的状态,不恢复任何计算。
_RETIRED_SLOT_METHODS = frozenset(registry.retired_methods())
# 旧版本的「基础候选」全集 = 现役 + 已退役;同日槽的降级覆盖守门按它认旧槽里的候选(见 _estimate_fund)。
_SLOT_GUARD_METHODS = frozenset(registry.base_methods()) | _RETIRED_SLOT_METHODS


def _carry_candidates_clean(raw):
    """Review P1-2(v1.10.17):carry.candidates 逐条按 Candidate 契约净化。

    非 list → [];元素非 dict / 缺 method / method 非空串不满足 / rate 既非 None 又非有限数 → 丢该条;
    error_recent / win_rate_recent → safe_finite(不可用即 None);selected → bool;旧 carry 里的 weight 键略过;
    sample_n → 非负 int 否则 0。只影响候选明细,不影响 carry 主值,也不打断整轮估值。
    v1.16.0:旧版本写下的 carry 里可能还列着已退役的候选(gsz / hybrid,多为 rate=None 的占位),回放时丢掉 ——
    接口不再给出退役候选;盘上的 carry 本身不改写。
    """
    if not isinstance(raw, list):
        return []
    out = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        method = c.get("method")
        if not isinstance(method, str) or not method.strip():
            continue
        if method in _RETIRED_SLOT_METHODS:
            continue
        rate = c.get("rate")
        if rate is not None:
            rate = strict_finite(rate)
            if rate is None:
                continue
        sample_n = c.get("sample_n", 0)
        if not isinstance(sample_n, int) or isinstance(sample_n, bool) or sample_n < 0:
            sample_n = 0
        out.append(Candidate(
            method=method, rate=rate,
            error_recent=safe_finite(c.get("error_recent")) if c.get("error_recent") is not None else None,
            selected=bool(c.get("selected", False)),
            win_rate_recent=safe_finite(c.get("win_rate_recent")) if c.get("win_rate_recent") is not None else None,
            sample_n=sample_n,
        ))
    return out


def _carry_display_policy_allowed(carry):
    """Allow current carry, plus a zero-offset v1 carry for rollout-day continuity.

    v2 changes the offset activation rule, so a prior carry with a non-zero offset must
    not cross the policy boundary.  A zero-offset carry preserves the already frozen
    closed-session value and therefore keeps the existing UI date attribution intact.
    Holding/amp sources are still checked independently by their current runtime gates.
    """
    if not isinstance(carry, dict):
        return False
    version = carry.get("display_policy_version")
    if version == _DISPLAY_POLICY_VERSION:
        return True
    if version not in (None, _DISPLAY_POLICY_GRANDFATHER_VERSION):
        return False
    offset = safe_finite(carry.get("error_offset"))
    return offset == 0.0

# 指数行情缓存：保留最后一次有效数据，休市时也能显示
_IDX_PRICE_CACHE: dict = {}

# v1.7.0 自动锚:A 股 domestic 指数/ETF 码(get_prices 直接可抓);自动解析的对口锚走这条,
# 不必预先登记进 IDX_TO_QT。overseas us/hk 逻辑码不匹配此式,仍走 IDX_TO_QT 成员校验。
# 自动锚带外刷新总开关(默认开;离线/排查时 FC_AUTO_ANCHOR=0 关掉后台 F10+smartbox 解析,
# 热路径仍只读已有解析缓存,行为回落关键字兜底,绝不退化)。
_AUTO_ANCHOR_ENABLED = os.environ.get("FC_AUTO_ANCHOR", "1") != "0"
_ANCHOR_REFRESH_INTERVAL = 6 * 3600  # 每码成功提交后的节流；跨账户共享 code 只排一次。
_ANCHOR_REFRESH_MAX_PENDING = 4096
_ANCHOR_REFRESH_MAX_RECENT = 8192
_ANCHOR_REFRESH_FAILURE_BACKOFF = 5 * 60
# v1.12.43:三指数 canary 权重后台重算节流 —— 同码两次尝试(成功或失败)至少间隔 15 分钟;
# 只有官净前进、条目权重没训练到最新官净时才会触发(一晚通常一次,3 条日 K + 7 页官净)。
_CONVERTIBLE_REFRESH_COOLDOWN = 15 * 60
_ANCHOR_REFRESH_LOCKS_GUARD = Lock()
_ANCHOR_REFRESH_LOCKS: dict[str, _core_config._InterProcessRLock] = {}


def _anchor_refresh_process_lock():
    """按当前 DATA_DIR 取同一把可重入锁，跨线程/进程串行触网。"""
    lock_path = (Path(_core_config.DATA_DIR) / ".anchor_refresh.lock").resolve()
    key = str(lock_path)
    with _ANCHOR_REFRESH_LOCKS_GUARD:
        lock = _ANCHOR_REFRESH_LOCKS.get(key)
        if lock is None:
            lock = _core_config._InterProcessRLock(lock_path, strict=True)
            _ANCHOR_REFRESH_LOCKS[key] = lock
        return lock

# v1.8.0 影子锚锦标赛总开关 = shadow_helper.shadow_enabled()(共享 helper,读写两侧同源)。
# 影子=对每只基金的候选锚(同次 smartbox 响应顺手收)算 would-be fit 涨幅,搭主配对累积 shadow_errors,
# **零新增 F10/smartbox 调用**——候选锚 qt 只多塞进已批量的 get_prices 报价池(set.add,连接池复用)。
# 每轮影子候选锚总 qt 预算上限:防报价池膨胀(20-22 只 × K≤3 ≈ 60,留余量按 code 序截断)。
_SHADOW_QT_BUDGET = 48


@dataclass(frozen=True)
class EstimateInputs:
    """`LiveMonitorEngine.estimate_rows` 的全部显式输入(v1.13.0 首页永不重建 阶段 A)。

    与 `_run_monitor` 组装给 `_estimate_cycle_results` 的七个位置参数一一对应;`now_bjt` 为 None 时用实时钟
    (完整周期如此,行为逐字同今),给 aware datetime 时整段估值共用这一瞬间(状态机覆盖路径用)。
    `cache` 是会被就地推进的计算视图(pending 槽 / 误差表 / intraday 快照等「留样」),调用方决定它是
    要提交的周期视图还是用完即弃的副本。
    """
    fund_list: object
    cache: dict
    prices: dict
    bond_avg: dict
    max_price_date: str
    is_overseas_keys: set
    fx_rates: dict
    now_bjt: datetime | None = None


# 轮上下文里「每轮从零累加」的键(`cycle_scope` 另开一轮时必须重置,不能带着别人的半截观测):
# observations / diagnostics 是证据旁路缓冲,estimate_failures 是本轮隔离失败名单。
_CYCLE_ACCUMULATOR_FACTORIES = {
    "observations": list,
    "diagnostics": lambda: {"attempted": 0, "accepted": 0, "discarded": 0, "discard_reasons": {}},
    "estimate_failures": list,
    "fx_recovery_meta": dict,
    "frozen_batches": lambda: None,
    "champion_now": lambda: None,
    "champion_unreadable": list,
}


def _cycle_attribute(name, factory=dict):
    """保留现有字段接口，把单次计算状态放进独立上下文。"""
    def get(engine):
        state = engine._cycle_context.get()
        if state is None:
            state = {}
            engine._cycle_context.set(state)
        if name not in state:
            state[name] = factory()
        return state[name]

    def set_value(engine, value):
        get(engine)
        engine._cycle_context.get()[name] = value

    return property(get, set_value)


class _NavPoll:
    """同一引擎内，同只基金的并发请求共用抓取结果和重抓时刻。"""

    def __init__(self):
        self.lock = Lock()
        self.deadline_m: float | None = None
        self.retry_m: float | None = None


# 待结算买卖在等目标日的净值(当前净值日 < 买卖日)是正常等待，每轮刷新都会走到。同一笔等待(方向、基金、买卖日、
# 当前净值日)只在第一次出现时记一条普通信息，不再每轮记一条警告把真警报淹掉;净值日前进后照常再记一条。
# 键集合有上限，满了清空重来，不随进程运行时间一直增长;清空后每笔仍在等待的，下次检查到时会再记一条。
_SETTLE_WAIT_LOGGED: set[tuple] = set()
_SETTLE_WAIT_LOGGED_LIMIT = 4096
_SETTLE_WAIT_LOCK = Lock()


_OPEN_QUOTE_GRACE_HHMM = "1000"     # 开盘后早段行情可能还没刷到今天，过了这个当地时刻才把旧日期当信号


def _exchange_open_day(family, day):
    """交易所当地日期 `day` 是否开市。None = 日历没有覆盖，调用方按钟点与行情日期降级，不当作休市。"""
    if family == "cn":
        try:
            return trading_calendar.is_trading_day(day)
        except NotImplementedError:
            return None
    return session_schedule.is_session_day(family, day.strftime("%Y%m%d"))


def _market_session_status(family, local_now, quote_today):
    """(状态, 行情是否陈旧)。`quote_today`:指数最新行情日是否为当地今天，没有行情为 None。

    日历明确休市时优先于行情日期与开盘缓冲；日历明确开市时，行情仍停在以前只说明行情陈旧，不改判休市。
    只有日历没覆盖的年份才沿用旧判据：过了开盘缓冲行情仍不是今天，按休市处理。"""
    day, hhmm = local_now.date(), local_now.strftime("%H%M")
    open_day = _exchange_open_day(family, day)
    if day.weekday() >= 5 or open_day is False:
        return "已休市", False
    outdated = quote_today is False and hhmm >= _OPEN_QUOTE_GRACE_HHMM
    if open_day is None and outdated:
        return "已休市", False
    sessions = session_schedule.day_sessions(family, day.strftime("%Y%m%d"))
    if any(start <= hhmm < end for start, end in sessions):
        return "交易中", outdated
    if sessions[0][0] <= hhmm < sessions[-1][1]:
        return "午休", False
    return "已休市", False


def settle_wait_reason(today: str, trade_day: str, nav_day: str) -> str | None:
    """按北京日期和已知官净日判断是否尚未到结算窗，日期均为 YYYYMMDD。"""
    if today <= trade_day:
        return "trade_day"
    if nav_day and (nav_day < trade_day or nav_day > today):
        return "nav_day"
    return None


def _log_settle_wait(side, code, disp, nav_date, trade_date, *, reason="nav_day"):
    key = (side, code, trade_date, nav_date, reason)
    with _SETTLE_WAIT_LOCK:
        if key in _SETTLE_WAIT_LOGGED:
            return
        if len(_SETTLE_WAIT_LOGGED) >= _SETTLE_WAIT_LOGGED_LIMIT:
            _SETTLE_WAIT_LOGGED.clear()
        _SETTLE_WAIT_LOGGED.add(key)
    if reason != "nav_day":
        why = "成交日缺少官方净值，转人工核对" if reason == "gap" else "精确净值暂未核实，保留待重试"
        logger.info("%s结算暂缓 %s，成交日 %s，最新净值日 %s，%s",
                    "买入" if side == "buy" else "卖出", disp, trade_date, nav_date, why)
    elif side == "buy":
        logger.info("买入结算跳过: %s nav_date(%s) < buy_date(%s), 等待最新净值", disp, nav_date, trade_date)
    else:
        logger.info("结算跳过: %s nav_date(%s) < sell_date(%s), 等待最新净值", disp, nav_date, trade_date)


def _archive_mutual_gap(side, code, disp, act, trade_day, entry, exact_navs):
    """仅把与最新官方净值吻合的完整历史缺日转人工。任何断数、时差或价格冲突仍等待。"""
    digits = trade_day.replace("-", "")
    nav_day = str(act["date"]).replace("-", "")
    if not hk_mutual.is_mutual(code):
        logger.warning("%s结算暂缓: %s nav_date(%s) 越过 %s_date(%s) 多日且精确净值未取到,保留待重试",
                       "买入" if side == "buy" else "", disp, nav_day, side, digits)
        return False
    evidence = (exact_navs or {}).get((code, digits))
    missing = isinstance(evidence, mutual_trades.MissingNav) and evidence.matches(code, act, trade_day)
    _log_settle_wait(side, code, disp, nav_day, digits, reason="gap" if missing else "unverified")
    if missing:
        entry[mutual_trades.MISSING_NAV_DATE] = trade_day
        entry["last_error"] = mutual_trades.MISSING_NAV_ERROR
    return missing


def apply_official(entry: dict, current, act, *, source, today, now: float, floor=None):
    """官净候选过日期单调守卫,放行则写进 `entry` 的 `actual`(周期与写权官净流共用;W2)。

    `current` 是盘上现有官净(互认份额取核实视图)。只改内存里的 `entry`,落盘由调用方经缓存版本核对提交。
    返回 `official_guard.decide` 的结果。"""
    # 缺涨幅时网络历史窗口允许借同一份盘上最新涨幅，保留刚补全的历史标签。
    merged_disk = (source == official_guard.SOURCE_DISK_FALLBACK
                   and isinstance(act, Mapping) and official_fetch.same_nav_with_rate(current, act)
                   and current.get("rate") == act.get("rate"))
    decision = official_guard.decide(
        current, act, from_network=source == official_guard.SOURCE_NETWORK or merged_disk, today=today,
    )
    if decision.accept and official_guard.behind(act, floor, today):
        return official_guard.GuardDecision(False, "older_than_ledger")
    if decision.accept:
        cache_schema.put_ttl_value(entry, cache_schema.ACTUAL, act, now)
    return decision


SETTLE_OK = "ok"
SETTLE_TABLE_UNAVAILABLE = "table_unavailable"
SETTLE_SAVE_FAILED = "save_failed"

# 结算时每笔在途走到了哪一步(`settle_codes(trace=)` 按 `id(条目)` 记录)。整行没处理的条目不在表里。
ORDER_WAITING = "waiting"       # 还没到能成交的时候:日期、净值或条款
ORDER_HELD = "held"             # 价格已到，要等同一只基金的另一笔在途先定下落点
ORDER_BLOCKED = "blocked"       # 资料损坏，说不准该不该成交:原样保留，不计重试
ORDER_FAILED = "failed"         # 试着成交时出错，已计一次重试
ORDER_ARCHIVED = "archived"     # 转入失败归档，等人工处理
ORDER_CLOSED = "closed"         # 已成交，或这笔定投预判不该记、已撤掉


@dataclass(frozen=True)
class SettleOutcome:
    """`LiveMonitorEngine.settle_codes` 的结果。`writable` 是锁内读出的可写原件(周期据此同步内存视图)。"""
    status: str
    messages: list
    dirty: bool
    saved: bool
    deferred: frozenset
    writable: list


def needs_nav_review(row, index):
    return bool(cost_order.pending_retractions(row, index.get(row.get("code"), (None, {}))[1]))


def settlement_inputs(rows, cache, exact, index, trace=None):
    """只更新锁内持仓原件或影子副本。已结算流水不重写；撤回日不能再作精确取价。"""
    allowed, dirty = [], False
    for item in rows:
        code = item["code"]
        floor, withdrawn = index.get(code, (None, {}))
        if cost_order.note_retractions(item, withdrawn):
            dirty = True
        act = _cache_actual(cache, code)
        if (cost_order.retraction_open(item) or official_guard.behind(act, floor, today_bjt())
                or (act and withdrawn and any(str(parse_ymd(act.get(k))) in withdrawn for k in ("date", "base_date")))):
            if trace is not None:
                for field in ("pending_buys", "pending_sells"):
                    for order in fund_sanitizer.container_entries(item, field)[0]:
                        trace[id(order)] = ORDER_HELD
                if item.get("pending_sell"):
                    trace[id(item["pending_sell"])] = ORDER_HELD
            continue
        allowed.append(item)
    if exact:
        safe = {}
        for (code, day), value in exact.items():
            landing = value[0] if isinstance(value, tuple) and len(value) == 2 else day
            if str(parse_ymd(landing)) not in index.get(code, (None, {}))[1]:
                safe[(code, day)] = value
        exact = safe
    return allowed, exact, dirty


class LiveMonitorEngine:
    _cycle_nav_index = _cycle_attribute("nav_index", lambda: None)
    _cycle_reference_nav = _cycle_attribute("reference_nav")
    _cycle_holding_map = _cycle_attribute("holding")
    # 2026-10 holding_top10_v2 影子的篮子视图(raw 行 + 日韩覆盖身份报价,独立池产出;raw 仍只读
    # _cycle_holding_map)。
    _cycle_holding_v2_map = _cycle_attribute("holding_v2")
    _cycle_shadow_map = _cycle_attribute("shadow")
    _cycle_known_official_dates = _cycle_attribute("official_dates")
    _cycle_replay_observations = _cycle_attribute("observations", lambda: None)
    _cycle_replay_producer_diagnostics = _cycle_attribute("diagnostics", lambda: None)
    # v1.10.21 T56:本轮被隔离的估值失败基金代码(按遍历顺序;CAS 重试进入下一轮前重置)。
    _cycle_estimate_failures = _cycle_attribute("estimate_failures", list)
    # v1.13.0 阶段 A:本轮实际请求的行情代码(含市场探针 / 展示 qt / 各锚 / 影子候选),状态机按它向热流快照取视图。
    _cycle_needed_qt = _cycle_attribute("needed_qt", list)
    # v1.10.23:本轮 L2 收盘回补命中的 FX 元数据 {(code, session_date): close_recovery_fx() 结果},
    # 供 _record_overseas_session 写 §5.3 的 fx_ts / fx_lag_seconds / fx_source(不重算一遍判定)。
    _cycle_fx_recovery_meta = _cycle_attribute("fx_recovery_meta", dict)
    # v1.15.2:本轮在起作用的展示开关({代码: SwitchEntry})与各基金选定的记账台候选({代码: Choice | None})。
    # 取行情前定一次,整轮都用它:并发的另一轮、状态机覆盖层(拿 cycle_state_snapshot 当 seed 重算)各有各的,
    # 估值途中不重读开关文件与冠军状态。None = 这一轮还没定(单独调 estimate_one 时现读)。
    _cycle_display_switch = _cycle_attribute("display_switch", lambda: None)
    _cycle_display_choices = _cycle_attribute("display_choices", lambda: None)
    # 这一遍估值看到的记账台:备忘表(最近一批采样、参数快照各读一次,champion_display.display_value 的 batches)
    # 与这一遍开始的时刻(display_value 的 now)。主估值循环每一遍开头各换一份、结束时摘掉:一遍里各只基金按同一个
    # 时刻判断换没换成冻结的预测、看到的是同一份记录——估值途中钟走过了收盘采样窗口结束的时刻、或者记录有了
    # 追加,这一遍照旧,下一遍才整遍换过去。None = 不在主估值循环里(单独调 estimate_one),每只基金现读、
    # 各取各的钟。写缓存冲突后的重算、状态机覆盖层各是新的一遍,各取各的。
    _cycle_frozen_batches = _cycle_attribute("frozen_batches", lambda: None)
    _cycle_champion_now = _cycle_attribute("champion_now", lambda: None)
    # 这一遍估值里「读不到记账台的记录」的基金代码(champion_display.ledger_unreadable):它们的展示值要么沿用了
    # 槽里的章、要么沿用了现行算法,只在权威缓存上作数。完整周期读的是盘上的缓存,照常提交;首页状态机是在基底的
    # 副本上重算的,见到名单非空就整拍不出候选(dashboard_state.compute)——旧副本里的章不能当成新证据发出去。
    _cycle_champion_unreadable = _cycle_attribute("champion_unreadable", list)

    def __init__(self):
        self._cycle_context = ContextVar("monitor_cycle", default=None)
        self._background_lock = RLock()


        self._nav_cache = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        self._nav_cache_ts = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        self._nav_polls = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        self._rate_first_seen = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        # A 批:官净窗口「不可配对日期」warning 只在集合变化时打一次(code → 上次已报的日期元组),
        # 否则白天官净未出时 5min STALE TTL 会让同一条上游冲突每轮刷屏。规模 = 基金数,有界。
        self._nav_window_unusable_logged = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        # v1.13.0 阶段 A:官净日期守卫拒绝写回的 WARNING 按 code 去重(同一 (候选日, 盘上日, 原因) 只报一次)。
        self._official_guard_logged = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        # 全局单例服务跨账户复用：按 code 去重和节流，后台只保留一个串行 drain。
        self._anchor_refresh_pending = {}
        self._anchor_refresh_inflight = set()
        self._anchor_refresh_recent = {}
        self._anchor_refresh_failed = {}
        self._anchor_refresh_running = False
        # v1.12.43 三指数 canary:后台算好的最新权重记录(code → record,随后各账户轮次并入条目落盘)、
        # 在途任务与上次尝试时刻(节流)。全部受 _background_lock 保护。
        self._convertible_latest = {}
        self._convertible_inflight = set()
        self._convertible_attempted = {}
        # 最近一次判定的生效状态(code → "active" / 未生效原因),只用于状态变化时打一条 INFO。
        self._convertible_state = {}
        # v1.15.2:各基金「记账台候选展示」最近一次的生效状态(只用于状态变化时打一条 INFO)。
        # 本轮的展示开关与选定的候选在轮上下文里(_cycle_display_switch / _cycle_display_choices)。
        self._champion_state = {}
        # v1.8.14 M3:持仓穿透旁路状态(全部引擎实例级,见 _submit_holding_fetches 一节)——
        # _cycle_holding_map:本轮估值可用的篮子视图 {code: 前十持仓行}(last-good 快照);
        # _holding_rows:最近一次成功收割的行(在途/失败周期沿用,数据本身 24h/15min 缓存节奏);
        # _holding_futures:在途后台任务(非阻塞收割,codex P2:旁路绝不拖 dashboard 主取数);
        # _holding_last_submit / _holding_fetch_fail_ts:提交节流 + 失败冷却戳。
        self._cycle_holding_map = {}
        self._holding_rows = {}
        # holding_top10_v2 影子(独立池,见 _collect_holding_v2_rows):last-good 行、在途任务、
        # 以及在途 / 上次 v2 任务所基于的 raw 行对象(raw 换了新行才再提交 v2)。
        self._holding_rows_v2 = {}
        self._holding_v2_futures = {}
        self._holding_v2_basis = {}
        self._holding_futures = {}
        self._holding_last_submit = {}
        self._holding_fetch_fail_ts = {}

    # ⚠️ 关键字兜底规则表已迁到 **core/anchor_catalog.py**(v1.9.23 R3-A2 单一真源):
    # 原先这里的 _OVERSEAS_KEYWORD_MAP + _strategy_for_* 字面量与一份校验脚本手抄名单靠人手
    # 同步,实测已漂。现在规则只在 catalog 一处声明。
    # 契约不变(codex v1.6.50 P1 折叠):catalog 是「名称关键字 → anchor」的**冷启动默认**,
    # _init_strategies 只在 cache 无 strategy 时用一次。**改 catalog 不会迁移 cache 已有
    # strategy 的现有基金** —— _init_strategies 对无显式 anchor 的基金故意不回写 cache
    # (防启发式改版回头抖动历史)。现有基金换锚走全局 anchor_overrides 显式 anchor:
    # _init_strategies 检测到显式 anchor≠cache 即覆盖 + 清 4 张误差表
    # (error_history/candidate_errors/error_offset/pending_estimates)forward 重攒。

    # anchor → 展示文案。键是 qt_code,**外加 BOND 的 "NONE" 哨兵**(v1.9.24 round-4:该表只做
    # 文案查询、不用于枚举行情锚,故哨兵登记在此即可,无需另立一张表)。供 funds.json 显式
    # anchor 覆盖时反推 desc —— cache.strategy 的 desc 是硬 key(estimate_one 末尾
    # strat["desc"]),写入必带,故用户只填 anchor 时按此补全。
    _ANCHOR_DESC = {
        "hkHSTECH": "恒生科技跟踪", "hkHSI": "港股跟踪", "hkHSCEI": "恒生国企跟踪", "hkHSF": "恒生金融跟踪",
        "usIXIC": "纳指跟踪", "usNDX": "纳指100跟踪",
        "usINX": "标普跟踪", "usDJI": "道指跟踪",
        "usXOP": "标普油气上游ETF代理", "usIEO": "道琼斯石油开发与生产ETF代理",
        "usIBB": "纳斯达克生物科技ETF代理", "usXBI": "标普生物科技ETF代理",
        "usVGK": "欧洲股票ETF代理", "usKWEB": "中国海外互联网ETF代理",
        "usEWG": "德国股票ETF代理", "usEWQ": "法国股票ETF代理",
        "usRSPH": "标普500医疗保健等权重ETF代理", "usIXJ": "标普全球医疗保健ETF代理",
        "usXLY": "标普500可选消费ETF代理", "usEWU": "MSCI英国ETF代理", "usEEM": "MSCI新兴市场ETF代理",
        "usRWR": "道琼斯美国REIT ETF代理", "usREET": "富时全球REITs ETF代理",
        "usINDA": "MSCI印度ETF代理", "usGLD": "SPDR黄金ETF代理",
        "usDBO": "Invesco原油ETF代理", "usUSL": "12个月原油ETF代理", "usIXC": "标普全球能源ETF代理",
        "sz159691": "工银港股红利ETF跟踪", "sz159506": "富国港股通创新药医疗ETF跟踪", "sh000016": "上证50拟合",
        "sz159697": "鹏华国证石油天然气ETF跟踪",
        "sh516570": "易方达中证石化产业ETF跟踪",
        "sh562060": "华宝标普中国A股红利机会ETF跟踪",
        "sh513630": "标普港股低波红利ETF代理",
        "sh513100": "纳指100ETF跟踪", "sh513500": "标普500ETF跟踪", "sh513050": "中概互联跟踪", "sh513180": "恒生科技ETF跟踪",
        "sh513000": "日经ETF跟踪", "sh513880": "日经225ETF跟踪",
        "sz159501": "纳指100ETF跟踪",  # v1.6.33:原误标 eGCHIP,实为嘉实纳指
        "sh513120": "港股创新药ETF跟踪", "sz159792": "港股通互联网ETF跟踪",
        "sh513070": "港股通消费ETF跟踪", "sh513800": "日本东证ETF跟踪", "sh501025": "港股银行LOF跟踪",
        "sh000300": "沪深300拟合", "sz399006": "创业板跟踪", "sh000905": "中小盘跟踪", "sh000688": "科创板跟踪",
        "sh000852": "中证1000跟踪",  # v1.15.3:关键字规则拆出中证1000
        "sh518880": "黄金跟踪", "sz399933": "医药跟踪", "sz399932": "消费跟踪",
        "sz399970": "互联网跟踪", "sz399283": "机器人跟踪",


        "sz159796": "电池跟踪",
        # sh562500 是中证机器人指数的 ETF,与上面 sz399283「机器人跟踪」分属两个标的,勿混。
        "sh562500": "机器人ETF跟踪", "sz159819": "人工智能跟踪",
        # v1.9.22 脏/死锚配对口 CN ETF(017192 / 000950 / 008086 / 021894 / 024973 / 562930):
        "sz159157": "工业有色跟踪", "sh512070": "证券保险跟踪", "sh515050": "5G通信跟踪",


        "sz159558": "半导体材料设备跟踪", "sz159560": "芯片产业跟踪", "sh562930": "软件跟踪",
        # 2026-07-27 转债换锚(163816 / 470058,经详情页改锚 UI 手动切):
        "sh000832": "中证转债跟踪",
        # 2026-09-30 换锚：按管理人产品名称区分指数，恒生 A 股电网设备不属于港股。
        "sh513060": "恒生医疗保健ETF跟踪", "sz159557": "恒生医疗保健ETF跟踪",
        "sh513310": "中韩半导体ETF跟踪",  # 2026-10-10 019455 联接目标(kr-semi-019455 计划)
        "sh513040": "中证港股通互联网ETF跟踪", "sh513230": "中证港股通消费主题ETF跟踪",
        "sh513530": "中证港股通高股息投资ETF跟踪", "sh513200": "中证港股通医药卫生综合ETF跟踪",
        "sz159570": "国证港股通创新药ETF跟踪", "sh513750": "中证港股通非银行金融主题ETF跟踪",
        "sh513920": "恒生港股通中国央企红利ETF跟踪", "sh513910": "中证港股通央企红利ETF跟踪",
        "sz159320": "恒生A股电网设备ETF跟踪",
        # 已核对目标 ETF / 指数的本土能源产品，供缺描述的同锚策略自愈。
        "sz159309": "中证油气资源ETF跟踪", "sz159981": "能源化工期货ETF跟踪",
        "sz159637": "东财新能源车ETF跟踪", "sz399976": "中证新能源汽车指数跟踪",
        "sz159806": "国泰新能源汽车ETF跟踪", "sz159755": "国证新能源车电池ETF跟踪",
        "sz159276": "汇添富自由现金流ETF跟踪", "sz980092": "国证自由现金流指数跟踪",
        # 2026-10-13 默认锚联接第一批(default-linked-batch1)目标 ETF:文案取 F10 跟踪标的(去「指数」)+「ETF跟踪」。
        "sh512040": "中证国信价值ETF跟踪", "sh512200": "中证全指房地产ETF跟踪",
        "sh512220": "中证科技传媒通信150ETF跟踪", "sh512290": "中证生物医药ETF跟踪",
        "sh512480": "中证全指半导体产品与设备ETF跟踪", "sh512720": "中证计算机主题ETF跟踪",
        "sh512950": "中证央企结构调整ETF跟踪", "sh515060": "中证全指房地产ETF跟踪",
        "sh515120": "中证创新药产业ETF跟踪", "sh515210": "中证钢铁ETF跟踪",
        "sh515230": "中证全指软件ETF跟踪", "sh515260": "中证电子50ETF跟踪",
        "sh515300": "沪深300红利低波动ETF跟踪", "sh515600": "中证央企创新驱动ETF跟踪",
        "sh515680": "中证央企创新驱动ETF跟踪", "sh515790": "中证光伏产业ETF跟踪",
        "sh515880": "中证全指通信设备ETF跟踪", "sh515980": "中证人工智能产业ETF跟踪",
        "sh516010": "中证动漫游戏ETF跟踪", "sh516100": "中证金融科技主题ETF跟踪",
        "sh516110": "中证800汽车与零部件ETF跟踪", "sh516150": "中证稀土产业ETF跟踪",
        "sh516380": "中证智能电动汽车ETF跟踪", "sh516510": "中证云计算与大数据主题ETF跟踪",
        "sh516550": "中证大农业ETF跟踪", "sh516670": "中证畜牧养殖ETF跟踪",
        "sh516780": "中证稀土产业ETF跟踪", "sh516860": "中证金融科技主题ETF跟踪",
        "sh516970": "中证基建工程ETF跟踪", "sh560080": "中证中药ETF跟踪",
        "sh560300": "中证电信主题ETF跟踪", "sh560620": "中证全指公用事业ETF跟踪",
        "sh560690": "中证电信主题ETF跟踪", "sh560880": "中证全指家用电器ETF跟踪",
        "sh561170": "中证绿色电力ETF跟踪", "sh561330": "中证有色金属矿业主题ETF跟踪",
        "sh561380": "恒生A股电网设备ETF跟踪", "sh561470": "中证畜牧养殖产业ETF跟踪",
        "sh561560": "中证全指电力公用事业ETF跟踪", "sh561700": "中证全指电力公用事业ETF跟踪",
        "sh562590": "中证半导体材料设备主题ETF跟踪", "sh562800": "中证稀有金属主题ETF跟踪",
        "sh563010": "中证电信主题ETF跟踪", "sh563020": "中证红利低波动ETF跟踪",
        "sz159046": "国证绿色电力ETF跟踪", "sz159123": "中证光伏产业ETF跟踪",
        "sz159156": "国证新能源车电池ETF跟踪", "sz159206": "国证商用卫星通信产业ETF跟踪",
        "sz159231": "国证通用航空产业ETF跟踪", "sz159267": "国证航天航空行业ETF跟踪",
        "sz159301": "中证全指公用事业ETF跟踪", "sz159326": "中证电网设备主题ETF跟踪",
        "sz159378": "国证通用航空产业ETF跟踪", "sz159516": "中证半导体材料设备主题ETF跟踪",
        "sz159586": "中证全指计算机ETF跟踪", "sz159611": "中证全指电力公用事业ETF跟踪",
        "sz159619": "中证基建ETF跟踪", "sz159625": "国证绿色电力ETF跟踪",
        "sz159638": "中证智选航空航天科技ETF跟踪", "sz159647": "中证中药ETF跟踪",
        "sz159662": "国证交通运输行业ETF跟踪", "sz159663": "中证机床ETF跟踪",
        "sz159667": "中证机床ETF跟踪", "sz159671": "中证稀有金属主题ETF跟踪",
        "sz159736": "中证食品饮料ETF跟踪", "sz159770": "中证机器人ETF跟踪",
        "sz159797": "中证全指医疗器械ETF跟踪", "sz159813": "国证半导体芯片ETF跟踪",
        "sz159851": "中证金融科技主题ETF跟踪", "sz159852": "中证软件服务ETF跟踪",
        "sz159859": "国证生物医药ETF跟踪", "sz159861": "中证环保产业50ETF跟踪",
        "sz159865": "中证畜牧养殖ETF跟踪", "sz159869": "中证动漫游戏ETF跟踪",
        "sz159883": "中证全指医疗器械ETF跟踪", "sz159898": "中证全指医疗器械ETF跟踪",
        "sz159928": "中证主要消费ETF跟踪", "sz159933": "沪深300金融地产ETF跟踪",
        "sz159936": "中证全指可选消费ETF跟踪", "sz159939": "中证全指信息技术ETF跟踪",
        "sz159940": "中证全指金融地产ETF跟踪", "sz159980": "上期有色金属ETF跟踪",
        "sz159985": "大商所豆粕期货价格ETF跟踪", "sz159992": "中证创新药产业ETF跟踪",
        "sz159994": "中证5G通信主题ETF跟踪", "sz159996": "中证全指家用电器ETF跟踪",
        "sz159997": "中证电子ETF跟踪", "sz159998": "中证计算机主题ETF跟踪",
        # v1.13.6 北交所指数锚(腾讯 qt 实名「北证50」):北证50成份指数基金的同指数锚。
        "bj899050": "北证50拟合",
        # v1.9.24 round-4 P3:"NONE" 不是 qt_code,是 BOND 固收的**合法哨兵**(该策略无行情
        # 锚)。登记在此让 `_desc_for_anchor` / `_safe_desc` 都给出真文案 ——「固收类」取自
        # `anchor_catalog.py:84` 的 BOND 规则,同一措辞。作用面是**兜底正确性**:债基
        # strategy 的 desc 脏/缺失时,`_ensure_valid_desc` 回落到「固收类」而非「NONE 拟合」
        # (后者对债基是错的展示串)。正常冷启动本就由 catalog 直接给「固收类」,不经这里。
        "NONE": "固收类",
    }

    def get_basic_strategy(self, code, name):
        """名称关键字兜底策略。规则(含顺序)+ 最终默认策略均来自 core/anchor_catalog.py;
        catalog 的 CATALOG 按 固收→海外→商品→国内行业 四组首尾相接,
        与历史上逐组 checker 的遍历顺序逐字等价。"""
        return anchor_catalog.basic_strategy(name)

    @staticmethod
    def _keyword_fallback_allowed(item):
        """该行的 `name` 能不能拿去做关键字锚推断(v1.9.23 R5 codex P1#2)。

        `core.fund_sanitizer` 对缺 name 的行兜底成 `name = code` 并打 `NAME_REPAIRED_FLAG`。
        那个假名匹配不到任何关键字规则,只会掉进 `anchor_catalog.default_strategy()`
        (BASIC / sh000300 / default);而 `quant_engine_cache.json` 是**实例级、按 code 存**的
        全局共享文件 —— 一旦写进去,`_init_strategies` 的「只升级不降级」会让它长期驻留,
        用户 A 的缺名脏数据就把用户 B 同 code 的锚钉死在宽基兜底上。故此处一律不推。
        标记只由投影产生,普通行恒 True(稳态零行为变化)。
        """
        return not fund_sanitizer.is_name_repaired(item)

    @staticmethod
    def _has_explicit_anchor(override):
        """该基金是否有显式手动锚(v1.9.0 起真源 = 全局 anchor_overrides 表,
        取代单用户时代的 funds.json item.strategy;否则走自动解析/名称关键字)。"""
        return anchor_overrides.is_explicit_override(override)

    @staticmethod
    def _is_valid_anchor(anchor):
        """anchor 合法判定。两条:
        ① 在 IDX_TO_QT 行情池内(覆盖 overseas us/hk 逻辑码 + 既有登记的 A 股锚);
        ② 或为 A 股 domestic 指数/ETF 码 `^(sh|sz|bj)\\d{6}$` —— get_prices 能直接抓,
           v1.7.0 自动解析的对口锚走这条,不必逐个预登记进 IDX_TO_QT。
        实时读,容忍运行时 reload。

        v1.9.24 round-6:**先做 isinstance** —— anchor 与 desc 同属可达脏输入
        (`anchor_overrides.load_overrides` 只判 `entry.get("anchor")` truthy,不校验类型),
        而 `re.match(123)` 抛 TypeError。原写法 `anchor or ""` 只挡 None/空串,注入
        `{"anchor": 123}` 实测能拖垮整轮 `_init_strategies`。非字符串一律判非法 ——
        显式分支据此 log warning + 保持现状,与「解析 miss 只升级不降级」一致。
        """
        if not isinstance(anchor, str):
            return False
        return is_valid_anchor(anchor)

    def _desc_for_anchor(self, anchor):
        return self._ANCHOR_DESC.get(anchor, f"{anchor} 拟合")

    def _resolve_strategy(self, code, item, override=None, allow_keyword=True,
                          resolved_table=None):
        """冷启动用,优先级:显式手动锚(全局 anchor_overrides)→ 自动解析缓存(F10 跟踪标的)
        → 名称关键字兜底。显式/解析 anchor 一律 INDEX 拟合,desc 缺省按 anchor 反推。
        解析缓存为纯本地读(零网络),miss/离线时静默回落关键字,行为不退化。返回完整策略
        (algo_id/anchor/desc + anchor_source/tracking provenance,v1.7.3 起 provenance 随
        strategy 入 cache 供适配契约上浮;R5-#3 东证迁移以此整体替换)。override =
        anchor_overrides 表中该基金的 entry(调用方传入,避免每只基金重读全局表)。

        allow_keyword=False(v1.9.23 R5 codex P1#2):`item["name"]` 是 sanitizer 的兜底值
        (= code,见 `core.fund_sanitizer.is_name_repaired`)时,最后那条**按名称**的关键字
        兜底不可信 —— 假名匹配不到任何关键字,只会产出 `BASIC / sh000300 / default`,而它会被
        写进**全局共享**的 quant_engine_cache.json 并因「只升级不降级」长期驻留,污染别的用户
        同 code 的择源。此时返回 **None**,交调用方决定(现为:本轮不写 strategy)。
        前两条(显式手动锚 / F10 解析缓存)与 name 无关,照常返回。"""
        if self._has_explicit_anchor(override):
            anchor = override["anchor"]
            if self._is_valid_anchor(anchor):
                return {
                    "algo_id": "INDEX",
                    "anchor": anchor,
                    "desc": self._pick_desc(override.get("desc"), anchor),
                    "anchor_source": "manual",
                }
            logger.warning("基金 %s 显式 anchor=%s 不在行情池,回退自动解析/名称检测", code, anchor)
        resolved = self._peek_resolved_for(code, item, resolved_table)
        if resolved and self._is_valid_anchor(resolved["anchor"]):
            return {
                "algo_id": "INDEX",
                "anchor": resolved["anchor"],
                "desc": self._pick_desc(resolved.get("desc"), resolved["anchor"]),
                "anchor_source": resolved.get("anchor_source") or "f10",
                "tracking": resolved.get("tracking"),
            }
        if not allow_keyword:
            return None
        return self.get_basic_strategy(code, item["name"])

    @staticmethod
    def _peek_resolved_for(code, item, resolved_table=None):
        """anchor 解析缓存:按原样 code 取,miss 再按规范身份取。

        ★ v1.9.23 codex R10-P2#2:解析缓存的写方有两路 —— 后台批刷拿 `item["code"]`
        **原样值**当 key,加基金/清手动锚后的异步单只重解析拿 API **规范化后**的 code。
        磁盘行带空白时两个身份域错开:清锚触发的重解析结果落在规范 key 下,monitor
        拿原样 code 永远 peek 不到,「恢复自动适配」静默不生效。读侧双取,零迁移
        (与 user_cache 的 matching_cache_keys 同一课,cache 写 key 保持原样不动)。
        """
        lookup = resolved_table.get if resolved_table is not None else peek_resolved_anchor
        resolved = lookup(code)
        if resolved is not None:
            return resolved
        ident = fund_sanitizer.canonical_code(item)
        if ident is not None and ident != code:
            return lookup(ident)
        return None

    # 净值发布节奏：A 股交易日 D 的官净最早在 D 日 15:00 收盘后才可能出现(多数 18:00~23:00,
    # QDII / FOF 常滞后 1~2 个交易日)。TTL 按缓存里的净值日(date 字段)定:
    #   - 已是「此刻可能公布的最新净值日」(最近一个已过 15:00 的 A 股交易日)→ 长 TTL,不再重抓。
    #     v1.12.17 #18 起不只认「今天」:白天手里是上一交易日净值、周末 / 节假日手里是节前最后一个
    #     交易日净值时也同样算已出;长 TTL 到期仍重抓一次,兜官方更正。
    #   - 更早 → 短 TTL(新净值随时可能到)。QDII 等滞后披露的基金因此仍按短 TTL 等。
    _NAV_CACHE_TTL_STALE = 300       # 5min，等待新净值
    _NAV_CACHE_TTL_FRESH = 24 * 3600  # 24h，已是此刻可能公布的最新净值
    _NAV_PUBLISH_HOUR = 15            # A 股收盘;当日官净不可能早于此刻出现

    @staticmethod
    def _is_cn_trading_day(day):
        """A 股交易日;日历库未覆盖该年份时只跳周末(把节假日当交易日,只会多抓、不会少抓)。"""
        try:
            return trading_calendar.is_trading_day(day)
        except NotImplementedError:
            return day.weekday() < 5

    @classmethod
    def _latest_publishable_nav_date(cls, now):
        '此刻可能已公布的最新官方净值日(`date`):最近一个已过 15:00 收盘的 A 股交易日。'
        today = now.date()
        day = today
        if now.hour < cls._NAV_PUBLISH_HOUR:
            day -= timedelta(days=1)
        for _ in range(60):  # 法定连休最长约 9 天,上限纯防御
            if cls._is_cn_trading_day(day):
                break
            day -= timedelta(days=1)
        else:
            return today  # 防御:找不到交易日时只认今天(等同旧口径,只会多抓)
        for year in (today.year - 1, today.year):
            for period_end in (date(year, 6, 30), date(year, 12, 31)):
                if day < period_end <= today and not cls._is_cn_trading_day(period_end):
                    day = period_end
        return day

    def _nav_cache_ttl(self, nav_date):
        """缓存官净的有效期:净值日落在 [此刻可能公布的最新净值日, 今天] 内为长 TTL,否则短 TTL。
        晚于今天的异常日期不算已出,照常按短 TTL 重抓。"""
        now = _now_bjt()
        parsed = parse_ymd(nav_date)
        if parsed is not None and self._latest_publishable_nav_date(now) <= parsed <= now.date():
            return self._NAV_CACHE_TTL_FRESH
        return self._NAV_CACHE_TTL_STALE

    def _official_ttl(self, act):
        """手里这份官净多久后重取。互认份额只有单价、最新一天或窗口里更早的净值日涨幅待核实时按短周期，
        周期取数与官净流影子共用。

        更早的日子也算：分红证据常晚几天才齐，最新一天已核实不代表窗口里都核实了。按长周期等的话，
        主流程和影子各睡各的一整天，同一笔补记会落在不同的入账日，影子对账就会报对不上。"""
        ttl = self._nav_cache_ttl(act.get("date"))
        mutual = act.get("nav_only") is True or (
            act.get(mutual_identity.OFFICIAL_SOURCE_KEY) == mutual_identity.OFFICIAL_SOURCE)
        if mutual and (official_window._rate(act.get("rate")) is None or official_fetch.days_pending(act)):
            ttl = min(ttl, self._NAV_CACHE_TTL_STALE)
        return ttl

    def _rate_pending_deadline(self, code, act, now_m):
        # 互认份额缺涨幅是分红判据还没核实，不是上游稍后补发：净值照常展示，不进等待期。
        # 已核实结论在副源暂缺时的沿用由数据源层逐日落盘负责（主流程与影子同一规则），这里不再整份沿用旧记录。
        if hk_mutual.is_mutual(code) or not official_fetch.is_rate_pending(act):
            return None
        # 以基金和净值日记首见，重抓失败、偶尔返回前一日或已超时都不重置它。
        key = (code, act["date"])
        first_m = self._rate_first_seen.get(key)
        if first_m is None:
            self._rate_first_seen[key] = first_m = now_m
        return first_m + official_fetch.RATE_PENDING_GRACE_SECONDS

    def get_actual_nav(self, code, cache=None):
        with self._background_lock:
            poll = self._nav_polls.get(code)
            if poll is None:
                self._nav_polls[code] = poll = _NavPoll()
        with poll.lock:
            return self._poll_actual_nav(code, cache, poll)

    @staticmethod
    def _disk_nav_fallback(code, cache):
        cached_val = _cache_actual(cache, code)
        if not official_guard.basic_valid(cached_val, today_bjt()):
            return None
        _NAV_SOURCE.set(official_guard.SOURCE_DISK_FALLBACK)
        return cached_val

    def _poll_actual_nav(self, code, cache, poll):
        short_retry = poll.retry_m is not None
        if short_retry and monotonic() < poll.retry_m:
            return self._disk_nav_fallback(code, cache)
        now = time.time()
        cached = self._nav_cache.get(code)
        # LRUCache.get 返回 Optional，default 不参与类型推断；显式 or 0 让下游类型确定
        cached_ts = self._nav_cache_ts.get(code, 0) or 0
        if cached and poll.retry_m is None and official_guard.basic_valid(cached, today_bjt()):
            age = now - cached_ts
            if age < self._official_ttl(cached):
                disk = _cache_actual(cache, code)
                if not (official_fetch.is_rate_pending(cached) and official_fetch.same_nav_with_rate(disk, cached)):
                    _NAV_SOURCE.set(official_guard.SOURCE_PROCESS_CACHE)
                    return cached
                if official_fetch.covers_published_history(cached, disk):
                    _NAV_SOURCE.set(official_guard.SOURCE_DISK_FALLBACK)
                    return {**cached, "rate": disk["rate"]}
                # 盘上另有历史涨幅，或两份历史值冲突：先用盘上整份，缩短到五分钟后实抓核对。
                if age < official_fetch.RATE_PENDING_RETRY_SECONDS:
                    return self._disk_nav_fallback(code, cache)
                short_retry = True
        try:
            records = FETCHER.get_nav_raw(code, page_size=3)
            # v1.13.9 C1:records → actual 的整理逐字搬到 core.engine.official_fetch(周期与官净流共用);
            # 不足 2 条返回 None,与旧 `if len(records) >= 2` 一样落到下面的磁盘回退。
            result, win_diag = official_fetch.parse_official_records(
                records, today=today_bjt(), mutual=hk_mutual.is_mutual(code),
            )
            if result is None and win_diag.get("invalid_dates"):
                # 与原短周期一致，只缓存重试时刻，不复用错误的价格与日期。
                poll.retry_m = monotonic() + self._NAV_CACHE_TTL_STALE
                logger.warning("官净日期无效或顺序异常(%s)，保留可信旧值", code)
                return self._disk_nav_fallback(code, cache)
            if result is None and win_diag.get("unusable"):
                unusable = tuple(win_diag["unusable"])
                if self._nav_window_unusable_logged.get(code) != unusable:
                    self._nav_window_unusable_logged[code] = unusable
                    logger.warning("官净窗口存在不可配对日期(%s): %s", code, list(unusable))
            if result is not None:
                now_m = monotonic()
                poll.deadline_m = self._rate_pending_deadline(code, result, now_m)
                source = official_guard.SOURCE_NETWORK
                network_result = result
                if poll.deadline_m is not None:
                    if now_m < poll.deadline_m:
                        poll.retry_m = official_fetch.rate_retry_at(poll.deadline_m, now_m)
                        return self._disk_nav_fallback(code, cache)
                    # 只沿用同笔净值的涨幅；其它日期的涨幅及冲突标记取本次响应。
                    disk = _cache_actual(cache, code)
                    if official_fetch.same_nav_with_rate(disk, result):
                        result = {**result, "rate": disk["rate"]}
                        source = official_guard.SOURCE_DISK_FALLBACK
                    elif official_fetch.same_nav_with_rate(cached, result):
                        result = {**result, "rate": cached["rate"]}
                        source = official_guard.SOURCE_PROCESS_CACHE
                poll.deadline_m = poll.retry_m = None
                unusable = tuple(win_diag["unusable"])
                if unusable:
                    # 同日冲突 / 涨幅不可用的日期只记「已知」、不配对。只输出日期,不带上游原始行;
                    # 同一 code 同一集合只报一次,集合变化(新冲突日 / 修复后再出现)再报。
                    if self._nav_window_unusable_logged.get(code) != unusable:
                        self._nav_window_unusable_logged[code] = unusable
                        logger.warning("官净窗口存在不可配对日期(%s): %s", code, list(unusable))
                elif self._nav_window_unusable_logged.get(code) is not None:
                    self._nav_window_unusable_logged[code] = None
                # 磁盘提供的涨幅仍以各轮盘面为准，不把它变成本引擎独立抓到的证据。
                self._nav_cache[code] = network_result if source == official_guard.SOURCE_DISK_FALLBACK else result
                self._nav_cache_ts[code] = now
                _NAV_SOURCE.set(source)
                return result
        except Exception as e:
            logger.warning("净值接口异常(%s): %s", code, e)
        if short_retry:
            poll.retry_m = official_fetch.rate_retry_at(poll.deadline_m, monotonic())
        return self._disk_nav_fallback(code, cache)

    def _fetch_nav_worker(self, code, cache=None):
        """池内 worker:返回 `(code, act, source)`;source 见 `core.valuation.official_guard.SOURCE_*`(来源不明为 None)。"""
        token = _NAV_SOURCE.set(None)
        try:
            act = self.get_actual_nav(code, cache=cache)
            return code, act, _NAV_SOURCE.get()
        finally:
            _NAV_SOURCE.reset(token)

    @staticmethod
    def _reference_price(code, index, today, *quotes):
        """只给持仓展示选价。优先未撤回的记录，同类取最新一日，互认份额仍须核验身份。"""
        _, withdrawn = index.get(code, (None, {}))

        def priority(act):
            day = parse_ymd(act["date"])
            return day.isoformat() not in withdrawn, day

        valid = (hk_mutual.verified_actual(code, act) for act in quotes)
        return max((act for act in valid if official_guard.basic_valid(act, today)), key=priority, default=None)

    def _apply_official_candidate(self, cache, code, act, source, today, latest_acts, *, index=None) -> bool:
        '官净候选写回前的日期单调守卫。'
        entry = cache.get(code, {})
        current = _cache_actual(cache, code)
        if index is None:
            index = nav_confirm_log.settlement_index()
        floor = index.get(code, (None, {}))[0]
        # 清过 TTL 的计算视图不能作日期下限。原件参与守卫；拒绝时不续期，
        # 参考价仅在本轮单独保留供展示，不放回计算缓存。
        if current is None and isinstance(cache, _core_config.CacheSnapshot) and code in cache.versions:
            raw = _cache_actual(_core_config.load_cache_raw_view((code,)), code)
            if official_guard.basic_valid(raw, today):
                current = raw
        decision = apply_official(entry, current, act, source=source, today=today, now=time.time(), floor=floor)
        if decision.accept:
            cache[code] = entry
            self._cycle_reference_nav.pop(code, None)
            latest_acts[code] = act
            return True
        key = (
            cache_schema.normalized_date(act.get("date")) if isinstance(act, Mapping) else None,
            cache_schema.normalized_date(current.get("date")) if isinstance(current, Mapping) else None,
            decision.reason,
        )
        if self._official_guard_logged.get(code) != key:
            self._official_guard_logged[code] = key
            logger.warning(
                "官净日期守卫拒绝写回 %s:候选 %s(来源 %s)与盘上 %s 冲突,保留盘上值(%s)",
                code, key[0], source or "unknown", key[1], decision.reason,
            )
        if source == official_guard.SOURCE_PROCESS_CACHE or source is None:
            self._nav_cache.discard(code)
            self._nav_cache_ts.discard(code)
        kept = _cache_actual(cache, code)
        if official_guard.basic_valid(kept, today) and not official_guard.behind(kept, floor, today):
            latest_acts[code] = kept
        elif display := self._reference_price(code, index, today, current, act):
            self._cycle_reference_nav[code] = display
        return False

    @staticmethod
    def _resolve_settle_nav(act, nav_date, sell_date, code, exact_navs):
        """选 pending 买卖的结算净值 → (净值, 净值日 YYYYMMDD) 或 None(T+1 应按 sell_date 当日公布净值结算)。

        - nav_date == sell_date:act["nav"](sell_date 当日净值)
        - base_date == sell_date:act["base_nav"](nav_date 是 sell_date 紧邻下一发布日,base_nav 即 sell_date 净值)
        - 多日 gap:用锁外预取的结算取价(exact_navs,见 `_prefetch_settle_navs`)
        - 取不到:返回 None,调用方保留 pending 下轮重试(绝不退回错误的 base_nav)

        v1.14.3:返回值带上净值所属的日期。前两档与 gap 取到当天净值时,净值日 == sell_date;gap 取价确认
        sell_date 当天没有净值时,净值日是其后最早的净值日(> sell_date),由调用方顺延到那一天成交(定投预判见 `_settle_pending_buys`),
        **不得**把这份净值记在 sell_date 名下。exact_navs 的值为 `(净值日, dwjz)`;裸净值(调用方保证
        是 sell_date 当天的)按当天处理。
        """
        if hk_mutual.is_mutual(code):
            # 互认在途只用精确对应日的同份额历史净值。主流程、影子共用，不按下一日顺延。
            if not hk_mutual.verified_actual(code, act):
                return None
            exact = (exact_navs or {}).get((code, sell_date))
            if not isinstance(exact, tuple) or len(exact) != 2 or exact[0] != sell_date:
                return None
            nav = _stored(exact[1], "nav", "互认成交净值")
            if nav_date == sell_date and D(act.get("nav")) != nav:
                return None
            base = parse_ymd(act.get("base_date"))
            if base and base.strftime("%Y%m%d") == sell_date and D(act.get("base_nav")) != nav:
                return None
            return nav, sell_date
        if nav_date == sell_date:
            return D(act["nav"]), sell_date
        # R26-P1#3:base_date 同走真日历,解析不出按"无匹配"(继续走 exact_navs/None)
        base_date_p = parse_ymd(act.get("base_date"))
        base_date = base_date_p.strftime("%Y%m%d") if base_date_p is not None else ""
        if base_date and base_date == sell_date:
            return D(act["base_nav"]), sell_date
        if exact_navs:
            v = exact_navs.get((code, sell_date))
            if isinstance(v, tuple):
                nav_day, nav = v
                if (isinstance(nav_day, str) and len(nav_day) == 8 and parse_ymd(nav_day) is not None
                        and sell_date <= nav_day <= nav_date):
                    return D(nav), nav_day
            elif v is not None:
                return D(v), sell_date
        return None

    @staticmethod
    def _settle_navs_needed(fund_list, cache):
        """`_prefetch_settle_navs` 的纯判断部分(v1.13.9 抽出,行为不变,官净流影子干跑复用):扫出「可结算 +
        多日 gap」需要精确取价的 `{(code, sd_digits): 'YYYY-MM-DD'}`,不抓网络。判据见 `_prefetch_settle_navs`。"""
        today_settle = re.sub(r"\D", "", str(today_bjt()))[:8]
        # 先扫出 gap 情形需要精确取价的 (code, sd_digits, sd_dash) 去重列表(纯判断、不抓网络)
        need = {}  # (code, sd) -> 规范 YYYY-MM-DD,去重
        for item in fund_list:
            if cost_order.review_invalid(item):
                continue
            # v1.9.23 R5 codex R3:pending 容器在磁盘上可以是任意 JSON 类型(行级 sanitizer
            #   只管到 dict + code/name,管不到子容器)。旧写法 `item.get("pending_sells") or [...]`
            #   在容器为 int 时直接 TypeError,把整轮预取(继而整轮结算)打挂。
            #   改走 fail-closed 原语:容器非 list → 视作「没有可预取的队列」,该基金本轮不结算、
            #   字段原样保留(v1.12.62 前运维侧经 /api/health/data 看容器扫描)。
            pend, ok_sells = fund_sanitizer.container_entries(
                item, fund_sanitizer.FIELD_PENDING_SELLS)
            if not ok_sells:
                pend = []
            if not pend:
                # legacy 单值取「pending_sells 为空时才承接」口径,避免同一笔卖出被双计。
                # ⚠ 这里**不能**用 `pending_sell_rows`(它是「两者合计」的另一种口径,
                #   见 core.fund_sanitizer.pending_sell_rows 的 ⚠ 段)。
                legacy = fund_sanitizer.legacy_pending_sell_row(item)
                if legacy is not None:
                    pend = [legacy]
            # v1.8.5:pending_buys 同样可能多日 gap,buy_date 作结算日一并预取(同 sell 的去重逻辑;
            #   buy/sell 同日同基金会归并到同一 (code, sd) key,只取一次精确净值)。
            pend_buys, ok_buys = fund_sanitizer.container_entries(
                item, fund_sanitizer.FIELD_PENDING_BUYS)
            if not ok_buys:
                pend_buys = []
            if not pend and not pend_buys:
                continue
            code = item.get("code")
            act = _cache_actual(cache, code)
            if not act:
                continue
            # R26-P1#3:预取链与结算同源 parse_ymd —— 此前先抽数字发网络请求,
            # 结算侧再拒,等于拿猜出来的日期打上游。
            _nd = parse_ymd(act.get("date"))
            if _nd is None:
                continue
            nav_date = _nd.strftime("%Y%m%d")
            _bd = parse_ymd(act.get("base_date"))
            base_date = _bd.strftime("%Y%m%d") if _bd is not None else ""
            # (entries, date_key) 两条队列共用同一排除判断 —— 排除:结算窗未到 / 净值未追上或同日 /
            # 紧邻下一发布日,这些都不需精确取价。
            for entries, date_key in ((pend, "sell_date"), (pend_buys, "buy_date")):
                for pe in entries:
                    if not isinstance(pe, dict):
                        continue
                    sd_raw = pe.get(date_key)
                    if not sd_raw:
                        continue
                    _sd = parse_ymd(sd_raw)
                    if _sd is None:
                        continue          # R26:非法 pending 日期不预取(结算侧同判拒)
                    sd = _sd.strftime("%Y%m%d")
                    if settle_wait_reason(today_settle, sd, nav_date):
                        continue
                    if not mutual_trades.can_settle(code, pe):
                        continue
                    if not hk_mutual.is_mutual(code) and sd in (nav_date, base_date):
                        continue
                    # get_ljjz_at_date 的 30 天 fallback 明确按 %Y-%m-%d 解析；
                    # legacy YYYYMMDD / 带空白日期虽通过 parse_ymd，原样下传会让
                    # fallback 永远取不到。边界内统一传规范 dash 日期。
                    need.setdefault((code, sd), _sd.strftime("%Y-%m-%d"))
        return need

    def _prefetch_settle_navs(self, fund_list, cache):
        """**锁外**预取多日 gap 情形的精确 sell_date 净值,避免在 FUNDS_LOCK 内做网络 IO。

        仅对"可结算 + 多日 gap"的 pending 预取:今日已过结算窗(today>sell_date)、净值已追上
        (nav_date>sell_date)、且既非同日(nav_date!=sell_date)又非紧邻下一发布日
        (base_date!=sell_date)。同日/紧邻用 act 现成净值,无需网络。
        返回 {(code, sell_date_digits): (净值日 YYYYMMDD, Decimal(dwjz))};取不到的不入表(结算时保留重试)。
        互认缺日只返回 MissingNav 证据，核实后转人工，不把下一天的单价用于成交。
        v1.14.3:取价改走 `FETCHER.get_settle_nav` —— 只认 sell_date 当天的净值;官方数据确认当天没有净值时
        给出其后最早的净值日(净值日 > sell_date),由结算函数处置。此前借用 `get_ljjz_at_date`,当天没有净值
        时拿到之后某天的净值却仍按 sell_date 入账。
        """
        need = self._settle_navs_needed(fund_list, cache)
        if not need:
            return {}
        # v1.6.16 review(Efficiency):gap 取价改并发(长停机补结算可能多笔同时 gap,串行会累加
        # 8~16s/笔)。走 GLOBAL_FETCH_POOL,与 _fetch_all_data 同口径;本函数在 run_monitor 服务线程
        # (非池 worker)运行、get_ljjz_at_date 内部不再起子任务,无嵌套死锁。预取失败不致命(保留重试)。
        def _fetch_one(code, sd, settle_date):
            try:
                if hk_mutual.is_mutual(code):
                    return (code, sd), FETCHER.get_settle_nav(code, settle_date, report_mutual_gap=True)
                return (code, sd), FETCHER.get_settle_nav(code, settle_date)  # (净值日 'YYYY-MM-DD', dwjz) or None
            except Exception as e:  # noqa: BLE001
                logger.warning("结算预取精确净值失败 %s %s: %s", code, settle_date, e)
                return (code, sd), None

        out = {}
        futures = [
            GLOBAL_FETCH_POOL.submit(_fetch_one, c, sd, settle_date)
            for (c, sd), settle_date in need.items()
        ]
        for f in as_completed(futures):
            key, res = f.result()
            if isinstance(res, mutual_trades.MissingNav):
                out[key] = res
            elif res:
                out[key] = (str(res[0]).replace("-", ""), res[1])
        return out

    def _settle_pending_sells(self, fund_list, cache, exact_navs=None, *, skip_ids=(), trace=None):
        """处理 pending_sells 队列（兼容旧 pending_sell 单值），写回 history 并删除已结算条目。

        exact_navs: 锁外预取的 {(code, sell_date_digits): (净值日, Decimal(dwjz))},供"多日 gap"情形
            (nav_date 既不等于也非紧邻 sell_date 的下一发布日)按 sell_date 精确取价结算;
            缺省 None 时 gap 情形不结算、保留 pending 下轮重试(绝不按错误的 base_nav 落账)。
        v1.14.3:官方数据确认 sell_date 当天没有净值(这只基金的非估值日)时,按基金规则顺延到其后最早的净值日
            成交 —— history 的 `date` 记实际净值日,另记 `applied_date`(原定成交日);赎回费率仍是下单时锁定的那份。

        per-item 异常隔离：单只基金数据坏掉（如 sell_shares 非数字、nav 解析失败）时，
        把整个条目保留在 pending_sells 中并打 ERROR 日志，不影响其他基金的结算。

        返回 (settled_msgs, dirty):
            settled_msgs: 给前端展示的"已结算"提示行
            dirty: 是否有任何需持久化的 mutate(retry_count 递增 / failed_pending 归档 /
                   旧 pending_sell 单值字段迁移到 list)。调用方 _try_settle_pending 据此
                   判断是否要 save_funds(否则即使 settled_msgs 为空,retry_count 也只活在
                   内存里,下次 load_funds 重读后丢失,PENDING_SELL_MAX_RETRY 永远到不了)。
        """
        settled_msgs = []
        dirty = False
        steps = {} if trace is None else trace
        today_settle = re.sub(r"\D", "", str(today_bjt()))[:8]
        for item in fund_list:
            if cost_order.review_invalid(item):
                continue
            # ☠ v1.9.23 R5 codex R3(本轮唯一**数据损坏**风险,不只是 500):
            #   pending 容器在磁盘上可以是任意 JSON 类型。旧写法 `item.get("pending_sells", [])`
            #   在容器是 **dict** 时,`for ps in pending_list` 迭代出的是 **key 字符串** →
            #   逐个落进下面「条目非 dict」分支被归档进 failed_pending → 循环结束 remaining 为空
            #   → `item.pop("pending_sells")` **删掉整个字段**:用户真实的待结算卖出一轮就没了,
            #   而且写盘落地、不可逆。容器是 int 时则 `for` 直接 TypeError(在 try **之外**)
            #   打挂整轮结算。
            #   处置口径 = **fail-closed**:容器非 list 就跳过这只基金的结算、**原样保留该字段**、
            #   **不归档其内容**,绝不猜用户本意;写路径对同一基金 409 并点名字段
            #   (v1.12.62 前运维侧还经 /api/health/data 看容器扫描)。
            pending_list, ok = fund_sanitizer.container_entries(
                item, fund_sanitizer.FIELD_PENDING_SELLS)
            if not ok:
                continue
            # legacy 单值仍按原口径判 truthy(**不**换 legacy_pending_sell_row):非 dict 的
            # legacy 值迁进队列后会被下面「条目非 dict」分支带 original_type/raw 归档,那是
            # v0.5.54 起既定的**可见**处置;只认 dict 会让它永远静默留在盘上、没人看得见。
            # 旧互认在途没有身份和费率依据，既不转换为新格式也不消耗重试次数。
            legacy = None if hk_mutual.is_mutual(item.get("code")) else item.get("pending_sell")
            if not pending_list and not legacy:
                continue
            # 结算路径会向 failed_pending / history 追加。这两个容器非 list 时 `.append` 抛
            # AttributeError,而归档那次 append 在 try **之外** → 打挂整轮结算;更糟的是 buy 侧
            # 的 history 追加发生在 shares/cost 提交**之后**(见 _settle_pending_buys),抛异常
            # → retry 落盘 → 同一笔买入下轮重复结算、份额翻倍。故一并 fail-closed。
            failed, valid_failed = fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_FAILED_PENDING)
            if not valid_failed or not fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_HISTORY)[1]:
                continue
            if legacy:
                item.pop("pending_sell")
                pending_list.append(legacy)
                # container_entries 返回的是**新建外层 list**(元素仍是原件引用),迁移结果
                # 必须显式写回 item —— 否则下面 `act` 缺失早退时这次迁移就丢了(旧写法靠
                # setdefault 就地 mutate,行为需保持一致)。
                item["pending_sells"] = pending_list
                dirty = True
            if not pending_list:
                continue
            code = item["code"]
            # v1.9.23 codex R2:缺 name 的行**照常结算**,只把展示名兜底成 code。
            # 改动前的 name 硬读落在下面的 try 内,会被 except 吞成
            # retry_count+1 + last_error="KeyError: 'name'",本可正常结算的交易
            # 累计到 PENDING_*_MAX_RETRY 后被错误归档进 failed_pending ——
            # 比直接 500 更危险(静默的数据损坏)。
            # v1.9.23 codex R3 #2:`item.get("name") or code` 是**近似判据** —— 只挡 None 与
            # 空串,挡不住 name="   "(消息变一串空白)/ name=123 / name={...}(直接糊上字面量)。
            # 判据统一收口到 display_name_or_code(内部复用 classify_fund_row,不是第三套 if)。
            disp = fund_sanitizer.display_name_or_code(item)
            act = _cache_actual(cache, code)
            if not act:
                continue
            # ★ R26-P1#3:官方净值日期同样走真日历解析 —— 此前裸 re.sub 且在单条
            # pending 的 try 之外:act.date 是 int 时 TypeError 打崩整条结算链,
            # "2026x07x20" 被抽成合法日期完成买卖结算。解析不出 → 整只跳过,
            # pending 原样保留(不猜日期、不落账)。
            nav_date_p = parse_ymd(act.get("date"))
            if nav_date_p is None:
                logger.warning("结算跳过 %s: 官方净值日期无法解析: %r", disp, act.get("date"))
                continue
            nav_date = nav_date_p.strftime("%Y%m%d")
            remaining = []
            any_clear = False
            failed_before = len(failed)
            for ps in pending_list:
                if id(ps) in skip_ids or not mutual_trades.can_settle(code, ps):
                    remaining.append(ps)
                    steps[id(ps)] = ORDER_WAITING
                    continue
                # v0.5.54:非 dict 条目(磁盘脏数据 / 跨版本写错)在原版 except 分支里
                # ps["retry_count"] = ... 会再抛 TypeError,把整只基金的结算搞崩。
                # 这里前置归档,带 original_type / raw 信息便于在 funds.json 里定位。
                if not isinstance(ps, dict):
                    failed.append({
                        "original_type": type(ps).__name__,
                        "raw": repr(ps)[:200],
                        "last_error": "pending_sells 条目非 dict,无法解析",
                    })
                    dirty = True
                    steps[id(ps)] = ORDER_ARCHIVED
                    logger.critical("结算异常 %s: pending_sells 含非 dict 条目 type=%s raw=%r",
                                    disp, type(ps).__name__, ps)
                    continue
                try:
                    # ★ R25-P1#4:日期走真日历解析(与 health 的 parse_ymd 同源)——
                    # 此前 re.sub 抽数字,"2026x07x20" 被 health 判非法、engine 却剥成
                    # 20260720 照常结算,history 永久写入非法原串。解析不出 → retry。
                    sell_date_p = parse_ymd(ps.get("sell_date"))
                    if sell_date_p is None:
                        raise ValueError(f"sell_date 无法解析: {ps.get('sell_date')!r}")
                    sell_date = sell_date_p.strftime("%Y%m%d")
                    sell_date_dash = sell_date_p.strftime("%Y-%m-%d")
                    wait = settle_wait_reason(today_settle, sell_date, nav_date)
                    if wait:
                        if wait == "nav_day":
                            _log_settle_wait("sell", code, disp, nav_date, sell_date)
                        remaining.append(ps)
                        steps[id(ps)] = ORDER_WAITING
                        continue
                    # v1.6.16(deep-audit):同日→act.nav;紧邻下一发布日(base_date==sell_date)→
                    # act.base_nav;多日 gap→锁外预取的精确 sell_date 净值;取不到→None 保留重试。
                    # 旧实现一律取 base_nav,gap≥2 个发布日时 base_nav 是 (nav_date-1) 的净值而非
                    # sell_date 净值,会把错误价格永久写进 history/PnL。
                    resolved = self._resolve_settle_nav(act, nav_date, sell_date, code, exact_navs)
                    if resolved is None:
                        if _archive_mutual_gap("sell", code, disp, act, sell_date_dash, ps, exact_navs):
                            failed.append(ps)
                            dirty = True
                            steps[id(ps)] = ORDER_ARCHIVED
                        else:
                            remaining.append(ps)
                            steps[id(ps)] = ORDER_WAITING
                        continue
                    sell_nav, nav_day = resolved
                    # v1.14.3:sell_date 当天没有净值 → 顺延到其后最早的净值日成交,净值与日期配套入账
                    trade_date_dash = (sell_date_dash if nav_day == sell_date
                                       else f"{nav_day[:4]}-{nav_day[4:6]}-{nav_day[6:]}")


                    if not hk_mutual.is_mutual(code):  # 互认精确官净在 _resolve_settle_nav 已严格核验并保留原精度
                        sell_nav = _contract(sell_nav, "nav", "结算净值")
                    # (v0.5.54 严格解析 → R22 业务域 → R24 收编 core 契约)
                    # ★ R24-P1#2:金额全部走 core 单一契约(_contract)—— 上下界/量化
                    # 非零与 schema、CRUD、health 同一张表(sell_shares=1e16 越过
                    # schema 1e15 此前照常结算出 pnl=1e16,health 还全绿)。
                    # R26-P1#1:存量金额走 _stored(校验不量化,原精度参与计算)——
                    # 拿量化值算与 CRUD 即时路径分叉(cost=0.00001 两口径 PnL 差 1e10),
                    # sell_shares=0.001 的合法全卖也被"量化后为 0"永远归档。
                    sell_shares_d = _stored(ps["sell_shares"], "shares", "sell_shares")
                    old_cost_d = _stored(ps["old_cost"], "cost", "old_cost")
                    # ★ R23-P1#2:份额关系不变量 —— sell_fund 立扣时必有
                    # sell_shares ≤ 卖前持仓(old_shares),违反 = 条目被手改/损坏。
                    # 容差走 core.SHARES_REL_EPSILON(与 health 同一把尺,R24)。
                    # R25-P2#3:"" 不再当缺失 —— health 对 "" 报「无法解析」而 engine
                    # 此前照常结算,两张嘴。只有 None/缺键才算「远古条目无此字段」。
                    raw_old_sh = ps.get("old_shares")
                    if raw_old_sh is not None:
                        old_sh_d = _stored(raw_old_sh, "holding_shares", "old_shares")
                        if not shares_close_leq(sell_shares_d, old_sh_d):
                            raise ValueError(
                                f"sell_shares({sell_shares_d}) 超过卖前持仓 old_shares({old_sh_d})")
                    # fee_rate 在 sell_fund 阶段已按本基金费率表 + 先进先出批次锁定并存入 pending entry;
                    # 旧 entry 没有此字段/为 None 时退回 0(向后兼容)。依据 fee_basis 原样带进 history
                    # (只认 core.redeem_fee.FEE_BASES 内的值;旧 entry 没有 / 值不认识就不写)。
                    fr_raw = ps.get("fee_rate")
                    fee_rate = _D_ZERO if fr_raw is None else _stored(fr_raw, "fee_rate", "fee_rate")
                    sell_amount = sell_shares_d * sell_nav * (_D_ONE - fee_rate)
                    allocated_raw = ps.get("allocated_cost")
                    allocated_cost = (
                        sell_shares_d * old_cost_d
                        if allocated_raw is None
                        else _stored(allocated_raw, "total_cost", "allocated_cost")
                    )
                    pnl = (sell_amount - allocated_cost).quantize(PLACES_PNL)
                    # ★ R25-P2#1:is_clear 控制**不可逆抹 cost**,必须严格 bool ——
                    # truthiness 下 "false" 字符串为真,照样触发抹 cost。非 bool → retry。
                    is_clear_raw = ps.get("is_clear", False)
                    if not isinstance(is_clear_raw, bool):
                        raise ValueError(f"is_clear 非布尔: {is_clear_raw!r}")
                    # R25-P1#4:history 写**规范 dash 日期**(解析已过真日历),不再透传原串。
                    # v1.12.19(T11 第①组):落账条目先过磁盘 schema 自检;不合格抛 SchemaWriteError
                    # (ValueError 子类)进下面的 retry / 归档,且必须早于 any_clear、消息与落账。
                    history_row = {"type": "sell", "date": trade_date_dash, "shares": sell_shares_d,
                                   "nav": sell_nav, "pnl": pnl, "fee_rate": fee_rate}
                    if hk_mutual.is_mutual(code):
                        history_row.update(mutual_hk=ps["mutual_hk"], allocated_cost=allocated_cost,
                                           **mutual_trades.order_identity(ps))
                        if parse_ymd(ps.get("mutual_original_date")):
                            history_row["mutual_original_date"] = ps["mutual_original_date"]
                        if "mutual_fee_schedule" in ps:
                            history_row["mutual_fee_schedule"] = ps["mutual_fee_schedule"]
                        if "allocated_dividend" in ps:
                            history_row.update(allocated_dividend=_stored(ps["allocated_dividend"], "cash_dividend", "已分摊分红"),
                                               allocated_dividend_date=ps.get("allocated_dividend_date"))
                    if cost_order.sequence(ps):
                        history_row["cost_seq"] = ps["cost_seq"]
                    if trade_date_dash != sell_date_dash:
                        history_row["applied_date"] = sell_date_dash
                    fee_basis = ps.get("fee_basis")
                    if isinstance(fee_basis, str) and fee_basis in redeem_fee.FEE_BASES:
                        history_row["fee_basis"] = fee_basis
                    history_entry = funds_schema.checked(
                        funds_schema.HistoryRow, history_row, what="卖出结算 history",
                    )
                    # 所有计算与自检都走完了再提交：mutate 前没有抛异常点
                    if is_clear_raw:
                        any_clear = True
                    pnl_c = "red" if pnl >= 0 else "green"
                    settled_msgs.append(f"  [green]✓[/green] {disp} 减仓已结算: 净值 {float(sell_nav):.4f}  [{pnl_c}]盈亏 {float(pnl):+,.2f}[/{pnl_c}]"
                                        + ("" if trade_date_dash == sell_date_dash
                                           else f"  (原定 {sell_date_dash} 无净值,顺延到 {trade_date_dash})"))
                    item.setdefault("history", []).append(history_entry)
                    dirty = True
                    steps[id(ps)] = ORDER_CLOSED
                except Exception as e:
                    # v0.5.53:加 retry_count 上限,>= PENDING_SELL_MAX_RETRY 时把条目
                    # 移到 failed_pending 并打 CRITICAL,避免每 5s 一次 ERROR 永不退出。
                    # 触发原因常见:旧字段缺失(sell_shares / old_cost)、nav 解析失败、
                    # 跨版本数据迁移漏字段。归档后人工修复 funds.json 再手动恢复。
                    # v0.5.53 hotfix:任何 retry_count 递增 / failed_pending 归档都标 dirty,
                    # 让 _try_settle_pending 即使 settled_msgs 为空也调 save_funds —
                    # 否则 retry_count 不写盘,下次 load_funds 重读后归零,MAX_RETRY 永远不触发。
                    # v0.5.54:retry_count 容错读取 — 磁盘可能写入 None / "bad" / float,
                    # int(None) / int("bad") 会再抛 TypeError/ValueError,把整轮结算搞崩。
                    try:
                        prev_retry = int(ps.get("retry_count") or 0)
                    except (TypeError, ValueError):
                        prev_retry = 0
                    ps["retry_count"] = prev_retry + 1
                    ps["last_error"] = f"{type(e).__name__}: {e}"
                    dirty = True
                    steps[id(ps)] = ORDER_ARCHIVED if ps["retry_count"] >= PENDING_SELL_MAX_RETRY else ORDER_FAILED
                    if ps["retry_count"] >= PENDING_SELL_MAX_RETRY:
                        failed.append(ps)
                        logger.critical("结算重试 %d 次仍失败,归档 failed_pending: %s ps=%s err=%s", ps["retry_count"], disp, ps, e)
                    else:
                        logger.error("结算异常 %s (retry %d/%d): %s", disp, ps["retry_count"], PENDING_SELL_MAX_RETRY, e)
                        remaining.append(ps)
            # v1.6.51 治本:全清结算抹 cost,**仅当结算后当前 shares 仍 ≈ 0**(期间没被重新加仓)。
            # cost 是「当前持仓」每份均价:shares≈0 → 无持仓,抹 cost 正确;shares>0 → 期间已加仓,
            # cost 是 buy_fund 写的新仓均价,绝不能抹(否则虚假 100% 浮盈、不可逆账目失真)。
            # 这正是 v1.6.35 当初用三层守门拦死「全清 + 留空净值」的根因——现已治本,守门同批拆除。
            # R22-P1#1 → R24-P1#1:抹 cost 是**不可逆**动作,只允许发生在「明确、
            # 干净、非负且 ≈0」的 shares 上 —— R22 只挡了 Dirty:缺失被当 0、负数
            # (-5 < 0.001)也满足判据,codex 真链实测两种都把 cost=1.4 抹成 0。
            # usable_decimal(lo=0):缺失 / Dirty / 解析不出 / 负数 → None → 保留原值。
            raw_sh_after = item.get("shares")
            sh_after = None if raw_sh_after in (None, "") else usable_decimal(raw_sh_after, lo=0)
            if any_clear and sh_after is not None and sh_after < _SHARES_EPSILON:
                item["cost"] = _D_ZERO
                item["total_cost"] = _D_ZERO
            if len(failed) > failed_before:
                item["failed_pending"] = failed
            if remaining:
                item["pending_sells"] = remaining
            else:
                item.pop("pending_sells", None)
        return settled_msgs, dirty

    def _buy_landing_days(self, pending_list, act, nav_date, code, exact_navs, today_settle):
        """在途申购各自会落在哪一天 → {id(条目): (落点 YYYYMMDD 或 None, 是否顺延, 条目写着的 buy_date YYYYMMDD)}。只算不改。

        与结算循环同一套判定:还没到结算窗 / 净值没追上的按自己的 buy_date 算(不顺延,它落不到更早的日子);已经在
        结算窗里、这一轮却取不到价(或取价出错)的落点记 None —— 还不知道它会落在哪天;buy_date 读不出的不在表里。
        `_buy_day_taken` 据此判断「那天有没有别的申购」。只看别的条目**写着**哪天是不够的:手工申购的 buy_date
        同样可能休市、顺延到同一个净值日 —— 它排在定投预判后面时预判已经记了一笔,排在前面时预判被撤掉,结果随队列先后而变;
        取不到价的也不能当作「落在它写着的那天」:预判这一轮先记了,那一笔下一轮取到价落在同一天,两笔都落账。"""
        landing = {}
        for pb in pending_list:
            if not isinstance(pb, dict):
                continue
            day_p = parse_ymd(pb.get("buy_date"))
            if day_p is None:
                continue
            day = day_p.strftime("%Y%m%d")
            landed = day
            if not settle_wait_reason(today_settle, day, nav_date):
                try:
                    resolved = self._resolve_settle_nav(act, nav_date, day, code, exact_navs)
                except Exception:  # noqa: BLE001 — 这里只做预判,出错按落点未知算;结算循环里照常走重试
                    resolved = None
                landed = resolved[1] if resolved is not None else None
            landing[id(pb)] = (landed, landed is not None and landed != day, day)
        return landing

    @staticmethod
    def _buy_day_taken(item, pending_list, entry, day, landing):
        """顺延净值日已被占用或已人工撤销返回 True；资料不全返回 None。"""
        excluded, valid = dca_records.excluded_days(item)
        if not valid:
            return None
        if f"{day[:4]}-{day[4:6]}-{day[6:]}" in excluded:
            return True
        for row in fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_HISTORY)[0]:
            if isinstance(row, dict) and row.get("type") == "buy":
                row_day = parse_ymd(row.get("date"))
                if row_day is not None and row_day.strftime("%Y%m%d") == day:
                    return True
        for other in fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_FAILED_PENDING_BUYS)[0]:
            if isinstance(other, dict):
                other_day = parse_ymd(other.get("buy_date"))
                if other_day is not None and other_day.strftime("%Y%m%d") == day:
                    return True

        def rank(index, pb):
            pb_day = parse_ymd(pb.get("buy_date"))
            return (pb_day.strftime("%Y%m%d") if pb_day is not None else "", str(pb.get("submitted_at") or ""),
                    D(pb.get("buy_amount")), str(pb.get("buy_amount")), index)

        mine = next((rank(i, pb) for i, pb in enumerate(pending_list) if pb is entry), None)
        own = landing.get(id(entry))
        own_day = own[2] if own is not None else day
        undecided = False
        for index, other in enumerate(pending_list):
            if other is entry or not isinstance(other, dict):
                continue
            info = landing.get(id(other))
            if info is None:
                continue
            landed, deferred, named = info
            is_prediction = buy_origin(other) == BUY_ORIGIN_DCA_PREDICTION
            if landed is None:
                if named > day:
                    continue
                if named < own_day:
                    # 写着更早日子的定投预判就算也顺延到这天,也排在 entry 前面、不占用;别的申购说不准
                    undecided = undecided or not is_prediction
                    continue
                landed, deferred = day, named != day
            if landed != day:
                continue
            if deferred and is_prediction:
                # 同样是顺延到这天的定投预判:只留排在最后面的一笔
                if mine is None or rank(index, other) > mine:
                    return True
                continue
            return True
        return None if undecided else False

    def _settle_pending_buys(self, fund_list, cache, exact_navs=None, dropped=None, *, skip_ids=(), trace=None):
        'v1.8.5:处理 pending_buys 队列,官净公布后算份额、加权落账 cost、写 history,删除已结算条目。'
        settled_msgs = []
        dirty = False
        steps = {} if trace is None else trace
        today_settle = re.sub(r"\D", "", str(today_bjt()))[:8]
        for item in fund_list:
            if cost_order.review_invalid(item):
                continue
            # ☠ 同 _settle_pending_sells 的 fail-closed 口径(见那里的长注释):容器非 list
            #   一律跳过该基金结算、原样保留字段、不归档其内容。
            #   买入侧的数据损坏面更大 —— history 追加在 shares/cost 提交**之后**,
            #   history 容器非 list 时 append 抛异常 → except 里 retry_count+1 且 dirty=True
            #   → 带着已加过的 shares/cost 落盘 → 下轮同一笔买入**再结算一次**,份额翻倍。
            pending_list, ok = fund_sanitizer.container_entries(
                item, fund_sanitizer.FIELD_PENDING_BUYS)
            if not ok or not pending_list:
                continue
            if not (fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_FAILED_PENDING_BUYS)[1]
                    and fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_HISTORY)[1]):
                continue
            code = item["code"]
            # v1.9.23 codex R2:缺 name 的行**照常结算**,只把展示名兜底成 code。
            # 改动前的 name 硬读落在下面的 try 内,会被 except 吞成
            # retry_count+1 + last_error="KeyError: 'name'",本可正常结算的交易
            # 累计到 PENDING_*_MAX_RETRY 后被错误归档进 failed_pending ——
            # 比直接 500 更危险(静默的数据损坏)。
            # v1.9.23 codex R3 #2:判据收口到 display_name_or_code(挡住 "   " / 数字 / dict,
            # 旧的 `or code` 挡不住),与 sell 侧同源。
            disp = fund_sanitizer.display_name_or_code(item)
            act = _cache_actual(cache, code)
            if not act:
                continue
            # ★ R26-P1#3:官方净值日期同样走真日历解析 —— 此前裸 re.sub 且在单条
            # pending 的 try 之外:act.date 是 int 时 TypeError 打崩整条结算链,
            # "2026x07x20" 被抽成合法日期完成买卖结算。解析不出 → 整只跳过,
            # pending 原样保留(不猜日期、不落账)。
            nav_date_p = parse_ymd(act.get("date"))
            if nav_date_p is None:
                logger.warning("结算跳过 %s: 官方净值日期无法解析: %r", disp, act.get("date"))
                continue
            nav_date = nav_date_p.strftime("%Y%m%d")
            remaining = []
            # v1.14.3:本轮要归档进 failed_pending_buys 的条目先收在这里,循环结束后一次写入(容器合法性已在上面校验)
            archived = []
            # 各条在途申购会落在哪一天(顺延之后):定投预判遇休市时用它判断「那天有没有别的申购」,不随队列先后而变
            excluded, exclusions_valid = dca_records.excluded_days(item)
            landing = self._buy_landing_days(pending_list, act, nav_date, code, exact_navs, today_settle)
            for pb in pending_list:
                if id(pb) in skip_ids or not mutual_trades.can_settle(code, pb):
                    remaining.append(pb)
                    steps[id(pb)] = (ORDER_WAITING if exclusions_valid or not dca_records.is_dca_pending_row(pb)
                                     else ORDER_BLOCKED)
                    continue
                if not isinstance(pb, dict):
                    archived.append({
                        "original_type": type(pb).__name__,
                        "raw": repr(pb)[:200],
                        "last_error": "pending_buys 条目非 dict,无法解析",
                    })
                    dirty = True
                    steps[id(pb)] = ORDER_ARCHIVED
                    logger.critical("买入结算异常 %s: pending_buys 含非 dict 条目 type=%s raw=%r",
                                    disp, type(pb).__name__, pb)
                    continue
                try:
                    # R25-P1#4:真日历解析(同 sell 侧),"2026x07x20" 不再被抽成合法日期
                    buy_date_p = parse_ymd(pb.get("buy_date"))
                    if buy_date_p is None:
                        raise ValueError(f"buy_date 无法解析: {pb.get('buy_date')!r}")
                    buy_date = buy_date_p.strftime("%Y%m%d")
                    buy_date_dash = buy_date_p.strftime("%Y-%m-%d")
                    if dca_records.is_dca_pending_row(pb):
                        scheduled_day = dca_records.scheduled_day(item, pb, "buy_date")
                        if not exclusions_valid or scheduled_day is None:
                            # 撤销证据损坏不能猜测成功或失败，不消耗重试次数。
                            remaining.append(pb)
                            steps[id(pb)] = ORDER_BLOCKED
                            continue
                        if scheduled_day in excluded:
                            dirty = True
                            steps[id(pb)] = ORDER_CLOSED
                            if dropped is not None:
                                dropped.append(pb)
                            continue
                    wait = settle_wait_reason(today_settle, buy_date, nav_date)
                    if wait:
                        if wait == "nav_day":
                            _log_settle_wait("buy", code, disp, nav_date, buy_date)
                        remaining.append(pb)
                        steps[id(pb)] = ORDER_WAITING
                        continue
                    resolved = self._resolve_settle_nav(act, nav_date, buy_date, code, exact_navs)
                    if resolved is None:
                        if _archive_mutual_gap("buy", code, disp, act, buy_date_dash, pb, exact_navs):
                            archived.append(pb)
                            dirty = True
                            steps[id(pb)] = ORDER_ARCHIVED
                        else:
                            remaining.append(pb)
                            steps[id(pb)] = ORDER_WAITING
                        continue
                    settle_nav, nav_day = resolved
                    trade_date_dash = buy_date_dash
                    if nav_day != buy_date:
                        # v1.14.3:buy_date 当天没有净值,其后最早的净值日是 nav_day
                        trade_date_dash = f"{nav_day[:4]}-{nav_day[4:6]}-{nav_day[6:]}"
                        taken = (self._buy_day_taken(item, pending_list, pb, nav_day, landing)
                                 if buy_origin(pb) == BUY_ORIGIN_DCA_PREDICTION else False)
                        if taken is None:
                            # 更早的在途申购这一轮取不到价,可能也落在这天:等它有了着落再定,这一轮不记也不撤、不计失败
                            logger.info("定投预判 %s 的扣款日 %s 没有净值,顺延日 %s 是否已有买入还说不准,保留待下轮",
                                        disp, buy_date_dash, trade_date_dash)
                            remaining.append(pb)
                            steps[id(pb)] = ORDER_HELD
                            continue
                        if taken:
                            # 定投预判日休市:顺延到的净值日已有买入(日定投当天自己的那笔),这一笔不记
                            dirty = True
                            steps[id(pb)] = ORDER_CLOSED
                            if dropped is not None:
                                dropped.append(pb)
                            logger.info("定投预判 %s 的扣款日 %s 没有净值,顺延日 %s 已有买入或已人工处理,这一笔不记",
                                        disp, buy_date_dash, trade_date_dash)
                            continue
                    # buy_amount / fee_rate 严格解析,失败抛异常进 except 走重试归档(不被 D() 静默兜底成 0)
                    # R22-P1#1:费率补 [0,1] 域(与 sell 结算同批;宽松 D() 会让
                    # fee_rate=-0.5 的买入"成功"结算出虚增份额)。
                    # R24-P1#2:全部走 core 单一契约(与 sell 侧同批收编)
                    fr_raw = pb.get("fee_rate")
                    fee_rate = _D_ZERO if fr_raw is None else _stored(fr_raw, "fee_rate", "fee_rate")
                    buy_amount = _stored(pb["buy_amount"], "amount", "buy_amount")
                    # R25-P1#1:结算价走完整 nav 契约(同 sell 侧;nav=0.00001 此前
                    # 量化成 0.0000 落 history 且份额虚增 1000 万)。用量化后值计算。
                    if not hk_mutual.is_mutual(code):
                        settle_nav = _contract(settle_nav, "nav", "结算净值")


                    _fee, _net, buy_shares = subscription_shares(
                        buy_amount, fee_rate, settle_nav,
                        truncate=str(code).strip() in _core_config.SHARE_TRUNCATE_CODES,
                    )
                    if buy_shares <= 0:
                        raise ValueError(f"结算份额量化后为 0(buy_amount={buy_amount} settle_nav={settle_nav}),金额过小或净值畸大")
                    # ★ R22-P1#1:现有持仓基数走严格解析 —— 宽松 D() 把 DirtyDecimal(0)
                    # /"坏值"当 0 份,叠加这笔买入后 shares/cost 被覆写成"看似合法"的
                    # 新值,磁盘上的原始证据(经 R14 保真本应保留)就此消失。脏基数
                    # 一律抛进 retry/归档,人工修复后这笔 pending 还能正确结算。
                    # R25-P2#3 同类:"" 不再当缺失(health 对 "" 报错而这里当 0,两张嘴)
                    raw_os, raw_oc = item.get("shares"), item.get("cost")
                    old_shares = _D_ZERO if raw_os is None \
                        else _stored(raw_os, "holding_shares", "现有 shares")
                    if raw_oc is not None:
                        _stored(raw_oc, "cost", "现有 cost")
                    # ★ R23-P1#1:持仓非零但 cost 缺失 —— 按 0 加权会把"未知成本"永久
                    # 改写成假值(与 CRUD 的 require_usable_holding 跨字段口径一致)。
                    if old_shares > 0 and raw_oc is None:
                        raise ValueError("持仓非零但成本缺失,拒绝按 0 加权结算")
                    old_total_cost, total_why = holding_total_cost(item)
                    if old_total_cost is None:
                        raise ValueError(f"现有总成本{total_why}")
                    new_shares = old_shares + buy_shares
                    new_total_cost = old_total_cost + buy_amount
                    new_cost = new_total_cost / new_shares
                    # ★ R25-P1#2:派生结果也要在 mutation 前守界 —— 输入各自合法
                    # 不代表和/加权仍在界内(1e15 + 0.01 越上限、nav=1e9×
                    # (1+fee_rate=1) 成本 2e9)。其中 shares 含旧存量尾数,只校验
                    # 不量化；cost 是新加权均价,按写入契约量化。
                    # 结算后份额 = 旧存量精度 + 本次已量化份额，不是纯新输入。
                    # 再走 contract_decimal 会把合法 legacy 尾数静默舍入掉。
                    new_shares_valid = _stored(new_shares, "holding_shares", "结算后持仓份额")
                    # cost 是 4 位兼容投影；极小均价可投影为 0，8 位 total_cost
                    # 才是后续交易与收益计算的资金真源。
                    new_cost_q = _contract(new_cost, "cost", "结算后成本")
                    new_total_cost_q = _contract(
                        new_total_cost, "total_cost", "结算后总成本", preserve_nonzero=True,
                    )
                    # R25-P1#4:history 写规范 dash 日期(不再透传原串)
                    history_src = buy_origin(pb) or "pending"
                    # v1.12.19(T11 第①组):history 条目的磁盘 schema 自检**前移到 shares/cost 提交之前**。
                    # 放在提交之后的话,自检失败会让这笔带着已加的份额走 retry,下轮再结算一次、份额翻倍;
                    # 现在不合格就整笔留在 pending 里重试 / 归档,持仓一个字都不动。
                    history_entry = funds_schema.checked(
                        funds_schema.HistoryRow,
                        {"type": "buy", "date": trade_date_dash, "shares": buy_shares,
                         "cost_seq": cost_order.next_sequence(item),
                         "nav": settle_nav, "fee_rate": fee_rate, "src": history_src,
                         **({"applied_date": buy_date_dash} if trade_date_dash != buy_date_dash else {}),
                         # v1.15.3(Review R1):定投预判结算时记下实际扣款总额(撤销时按它精确减回成本),
                         # 在途时已做的「核对无误」标记随之带进流水,不因结算丢失。
                         **({"amount": buy_amount} if history_src == BUY_ORIGIN_DCA_PREDICTION or hk_mutual.is_mutual(code) else {}),
                         **({"mutual_hk": pb["mutual_hk"], **mutual_trades.order_identity(pb)}
                            if hk_mutual.is_mutual(code) else {}),
                         **({"mutual_original_date": pb["mutual_original_date"]}
                            if hk_mutual.is_mutual(code) and parse_ymd(pb.get("mutual_original_date")) else {}),
                         **({dca_records.CHECKED_KEY: pb[dca_records.CHECKED_KEY]}
                            if isinstance(pb.get(dca_records.CHECKED_KEY), str) and pb[dca_records.CHECKED_KEY]
                            else {})},
                        what="买入结算 history",
                    )
                    # 所有计算与自检走完再提交:mutate 前无抛异常点(与 sell 结算同纪律)
                    # 入队时尚未生效。跨日卖出已扣过成本，仍确认真实份额，但提示核对分摊。
                    if cost_order.crosses_cost(item, trade_date_dash):
                        cost_order.note_review(item, "late", [trade_date_dash])
                    item["shares"] = new_shares_valid
                    item["cost"] = new_cost_q
                    item["total_cost"] = new_total_cost_q
                    settled_msgs.append(f"  [green]✓[/green] {disp} 加仓已结算: 净值 {float(settle_nav):.4f}  份额 [cyan]+{float(buy_shares):,.2f}[/cyan]"
                                        + ("" if trade_date_dash == buy_date_dash
                                           else f"  (原定 {buy_date_dash} 无净值,顺延到 {trade_date_dash})"))
                    item.setdefault("history", []).append(history_entry)
                    dirty = True
                    steps[id(pb)] = ORDER_CLOSED
                except Exception as e:
                    # 对齐 sell:retry_count 上限内重试,达 PENDING_BUY_MAX_RETRY 归档 failed_pending_buys。
                    # retry_count 容错读取(磁盘可能写 None/"bad"/float,int() 会再抛把整轮搞崩)。
                    try:
                        prev_retry = int(pb.get("retry_count") or 0)
                    except (TypeError, ValueError):
                        prev_retry = 0
                    pb["retry_count"] = prev_retry + 1
                    pb["last_error"] = f"{type(e).__name__}: {e}"
                    dirty = True
                    steps[id(pb)] = ORDER_ARCHIVED if pb["retry_count"] >= PENDING_BUY_MAX_RETRY else ORDER_FAILED
                    if pb["retry_count"] >= PENDING_BUY_MAX_RETRY:
                        archived.append(pb)
                        logger.critical("买入结算重试 %d 次仍失败,归档 failed_pending_buys: %s pb=%s err=%s", pb["retry_count"], disp, pb, e)
                    else:
                        logger.error("买入结算异常 %s (retry %d/%d): %s", disp, pb["retry_count"], PENDING_BUY_MAX_RETRY, e)
                        remaining.append(pb)
            if archived:
                item.setdefault("failed_pending_buys", []).extend(archived)
            if remaining:
                item["pending_buys"] = remaining
            else:
                item.pop("pending_buys", None)
        return settled_msgs, dirty

    @staticmethod
    def _next_session_start_ts(now=None):
        """最早的「下一交易时段开始」时刻(epoch 秒)—— cn/hk/us/jp 任一市场。

        v1.8.13:给前端盘后档做「开盘/午休恢复」精确对齐唤醒用。各市场跳过日历明确休市的日子，提前收盘日
        不产生下午场；日历没覆盖的年份仍按工作日给出，前端醒来发现休市后拿新的 ts 重新入睡。
        gold 无开闭语义不参与(与前端 anyMarketTrading 口径一致)。DST 由 ZoneInfo 自动处理。

        now:aware datetime(任意时区;None = 当前时刻)。调用方必须传入与市场状态判定
        **同一份时钟快照**(codex P2):状态与边界各自取 now 的话,两者之间的网络抓取
        (fetch_gold_prices 等)跨过开盘边界时,会发出「已休市 + 边界已跳到数小时后」的
        矛盾 payload,前端就错过这次对齐唤醒。
        """
        from zoneinfo import ZoneInfo
        if now is None:
            now = _bjt_now_aware().astimezone(timezone.utc)
        bjt = timezone(timedelta(hours=8))
        zones = (("cn", bjt), ("hk", bjt), ("us", ZoneInfo("America/New_York")), ("jp", ZoneInfo("Asia/Tokyo")))
        best = None
        for family, tz in zones:
            local = now.astimezone(tz)
            cand_ts = None
            for off in range(14):  # 覆盖春节 / 国庆连休加前后周末
                day = local + timedelta(days=off)
                if day.weekday() >= 5 or _exchange_open_day(family, day.date()) is False:
                    continue
                for start, _end in session_schedule.day_sessions(family, day.strftime("%Y%m%d")):
                    cand = day.replace(hour=int(start[:2]), minute=int(start[2:]), second=0, microsecond=0)
                    if cand > local:
                        cand_ts = cand.timestamp()
                        break
                if cand_ts is not None:
                    break
            if cand_ts is not None and (best is None or cand_ts < best):
                best = cand_ts
        return int(best) if best is not None else None

    @staticmethod
    def _compute_market_times(prices=None):
        """计算 A股 / 港股 / 美股 / 日股 当前交易状态，附带指数行情(含黄金网络抓取,60s TTL)。

        v1.13.0(首页永不重建 阶段 A):纯计算部分抽成 `market_times_from`;本方法只多做一件事 —— 抓黄金
        (本函数里唯一的网络往返,单独成阶段,嵌在 monitor_market_times 内)。
        """
        with stage_timing.stage("monitor_gold"):
            gold_prices, gold_as_of = gold_mod.fetch_gold_prices_versioned()
        _GOLD_AS_OF.set(float(gold_as_of or 0.0))
        return LiveMonitorEngine.market_times_from(prices, gold_prices)

    @staticmethod
    def market_times_from(prices=None, gold_prices=None, *, now=None):
        """纯计算(零网络):由行情快照 + 黄金行情 + 时钟算各市场状态、指数块与交易日判定。

        `now`:None = 各市场各取一次本地钟(与旧实现逐字相同,测试 patch `monitor.datetime` 仍生效);
        给 aware datetime 时三市场钟由同一瞬间换算(状态机注入时钟用)。
        `gold_prices`:`fetch_gold_prices()` / `gold.peek_gold_prices()[0]` 的结果;空 → 回退 `_IDX_PRICE_CACHE` 上一版。
        仍会把新到的指数 / 黄金行情写进模块级 `_IDX_PRICE_CACHE`(休市回显用的 last-good,与此前相同)。
        """
        from zoneinfo import ZoneInfo
        bjt = timezone(timedelta(hours=8))
        if now is None:
            now_bjt = datetime.now(bjt)
            now_us = datetime.now(ZoneInfo('America/New_York'))
            now_jp = datetime.now(ZoneInfo('Asia/Tokyo'))
        else:
            now_bjt = now.astimezone(bjt)
            now_us = now.astimezone(ZoneInfo('America/New_York'))
            now_jp = now.astimezone(ZoneInfo('Asia/Tokyo'))
        # 各市场指数最新行情日是否为当地今天；没有行情为 None。日股没有对应指数，只按日历与钟点。
        quotes = prices or {}
        today_bjt_ymd = now_bjt.strftime("%Y%m%d")
        cn_dates = [d for d in ((quotes.get(c) or {}).get("date")
                                for c in ("sh000001", "sz399001", "sz399006", "sh000688")) if d]
        hk_idx_date = (quotes.get("hkHSI") or {}).get("date")
        quote_today = {
            "cn": today_bjt_ymd in cn_dates if cn_dates else None,
            "hk": hk_idx_date == today_bjt_ymd if hk_idx_date else None,
            "us": LiveMonitorEngine._us_has_today_quote(prices, now_us=now_us),
            "jp": None,
        }
        market_times = {}
        for mkt, local_now in (("cn", now_bjt), ("hk", now_bjt), ("us", now_us), ("jp", now_jp)):
            status, quote_stale = _market_session_status(mkt, local_now, quote_today[mkt])
            text = "已休市" if status == "已休市" else f"{status} {local_now.strftime('%H:%M')}"
            market_times[mkt] = {"status": status, "text": text}
            if quote_stale:
                # 只标在行上，不进首页时钟桶：行情恢复与否不该让覆盖层被拒。
                market_times[mkt]["quote_stale"] = True
        # 港股各指数这一轮的行情日，没取到的不列:引擎没给出估值的基金，展示侧据此分清「停在更早的日期」与「取不到」。
        hk_dates = {code: quote["date"] for code, quote in quotes.items()
                    if regions.is_real_hk_anchor(code) and isinstance(quote, dict) and quote.get("date")}
        if hk_dates:
            market_times["hk"]["quote_dates"] = hk_dates

        # 附加指数行情（有新数据则更新缓存，休市时回退到缓存）
        p = prices or {}

        def _idx(qt_code, name):
            d = p.get(qt_code, {})
            if d.get("price") is not None:
                # V5.20: 透传 date(yyyymmdd),供 market_times 按最新行情日判定 A股是否交易日
                result = {"name": name, "price": d["price"], "change_pct": d.get("change_pct", 0.0), "date": d.get("date", "")}
                _IDX_PRICE_CACHE[qt_code] = result
                return result
            cached = _IDX_PRICE_CACHE.get(qt_code)
            return {"name": name, **{k: v for k, v in cached.items() if k != "name"}} if cached else None

        cn_idxs = [v for v in [
            _idx("sh000001", "上证指数"), _idx("sz399001", "深证成指"),
            _idx("sz399006", "创业板指"), _idx("sh000688", "科创50"),
        ] if v]
        if cn_idxs:
            market_times["cn"]["indices"] = cn_idxs

        hk_idx = _idx("hkHSI", "恒生指数")
        if hk_idx:
            market_times["hk"]["indices"] = [hk_idx]

        us_idxs = [v for v in [_idx("usIXIC", "纳斯达克"), _idx("usINX", "标普500")] if v]
        if us_idxs:
            market_times["us"]["indices"] = us_idxs

        # 黄金板块（黄金 ETF sh518880 + 伦敦金现货 hf_XAU）
        # v1.9.44 第二批:黄金是(原)本函数里唯一的网络往返;v1.13.0 起由调用方传入
        # (`_compute_market_times` 抓,状态机 `peek_gold_prices`),这里只消费。
        gold_prices = gold_prices or {}
        gold_idxs = []
        for qt_code in ("sh518880", "hf_XAU"):
            d = gold_prices.get(qt_code)
            if d and d.get("price") is not None:
                _IDX_PRICE_CACHE[qt_code] = d
                gold_idxs.append(d)
            else:
                cached = _IDX_PRICE_CACHE.get(qt_code)
                if cached:
                    gold_idxs.append(cached)
        if gold_idxs:
            market_times["gold"] = {"status": "实时", "text": "黄金行情", "indices": gold_idxs}

        # A 股交易日判断：以交易日历为准。日历没覆盖的年份退回行情判据：任一 A 股指数最新行情日等于北京今天；
        # 连行情都没有时，工作日且早于 9:30 宽松视为可能的交易日，避免开盘前误判。
        cn_open = _exchange_open_day("cn", now_bjt.date())
        if cn_open is None:
            cn_open = (quote_today["cn"] if quote_today["cn"] is not None
                       else now_bjt.weekday() < 5 and now_bjt.strftime("%H%M") < "0930")
        market_times["is_trading_day"] = cn_open

        # v1.8.13:下一交易时段开始时刻(epoch 秒)—— 前端盘后档用它一发对齐「开盘/午休恢复」,
        # 不再等最长 5 分钟的 idle tick 才发现开盘(标量键与 is_trading_day 同先例)。
        # ★ 传入函数开头的 now_bjt 时钟快照,与各市场 status 同源(codex P2:此处若另取新钟,
        # 中间的 fetch_gold_prices 网络耗时跨过开盘边界时,状态还是"已休市"、边界却已跳到
        # 数小时后,前端错过对齐唤醒)。
        market_times["next_trading_ts"] = LiveMonitorEngine._next_session_start_ts(now_bjt)
        # v1.12.22:状态所用时钟快照本身也透出(与各市场 status / next_trading_ts 同一份 now_bjt)。前端拿它与同一轮
        # monitor 的行情快照 `snapshot.as_of` 相减，判断「这批数据算出来时行情已多旧」，两个时间点同源，不混用页面发布时刻。
        market_times["as_of"] = now_bjt.isoformat(timespec="seconds")

        return market_times

    @staticmethod
    def _compute_bond_averages(bond_codes, cache):
        """对债券基金计算近 N 期平均涨幅，缓存到 cache[code]['bond_avg_rate']"""
        bond_avg = {}
        if not bond_codes:
            return bond_avg
        # 互认均值每轮从本次官净证据重算，避免二次取数或复用更正前的均值。
        for code in bond_codes:
            if hk_mutual.is_mutual(code):
                act = hk_mutual.verified_actual(code, cache.get(code, {}).get("actual"))
                value = mutual_sessions.latest_mean(act)
                if value is not None:
                    bond_avg[code] = value
        bond_codes = [code for code in bond_codes if not hk_mutual.is_mutual(code)]
        cached_codes = {code for code in bond_codes if cache.get(code, {}).get("bond_avg_rate") is not None}
        for code in cached_codes:
            # 推导式已按 `is not None` 过滤,这里直接下标取值 —— 旧写法的 `.get(..., 0.0)`
            # 默认值永远取不到(死兜底),留着会让读者误以为「均值可能是 0.0 兜底」。
            bond_avg[code] = cache[code]["bond_avg_rate"]
        need_fetch_codes = [code for code in bond_codes if code not in cached_codes]
        if not need_fetch_codes:
            return bond_avg

        def _calc(code):
            try:
                records = FETCHER.get_nav_raw(code, page_size=5)
                if records:
                    rates = [safe_finite(r["JZZZL"]) for r in records if r.get("JZZZL") not in (None, "", "--")]
                    rates = [x for x in rates if x is not None]
                    mean = finite_mean(rates)   # T42:裸均值 → finite_mean(单值有限不代表和有限)
                    if mean is not None:
                        return code, round(mean, 4)
            except Exception as e:
                logger.warning("债券均值计算异常(%s): %s", code, e)
            return code, None

        # 债券均值计算是 I/O,走 fetch 池
        futures = [GLOBAL_FETCH_POOL.submit(_calc, code) for code in need_fetch_codes]
        for future in as_completed(futures):
            code, avg = future.result()
            if avg is not None:
                bond_avg[code] = avg
                cache.setdefault(code, {})["bond_avg_rate"] = avg
                cache[code]["bond_avg_ts"] = time.time()
        return bond_avg

    def _init_strategies(self, fund_list: FundViews, cache):
        """确保每只基金有策略;全局 anchor_overrides 显式手动锚覆盖名称自动检测。

        - 冷启动(cache 无 strategy):写入解析结果(显式优先,无效回退自动检测),不清表(本无旧样本)。
        - 已有 strategy:仅当 overrides 表**显式**登记了 anchor、且**有效**、且与 cache 现值**不同**时才覆盖。
          覆盖 = 非等价变更:刷 strategy_ts + 级联清 actual/deviation + 显式清误差四表
          (error_history/candidate_errors/error_offset/pending_estimates 故意 depends_on=(),
          不会被 STRATEGY 级联带走,但旧 anchor 的 diff 样本会污染新 anchor 的 offset/M3/band)。
        - 无显式 anchor 的基金一律不动 cache.strategy:名称启发式只在冷启动用一次,日后改版不回头抖动。
        - v1.9.0:手动锚真源 = data/anchor_overrides.json(系统级,全体用户共享;per-user 锚
          会互写 cache.strategy 混采误差样本,故全局化)。每轮全表读一次,per-code 传下去。
        - v1.9.23 R5 codex P1#2:name 是 sanitizer 兜底值(= code)的行**不写关键字兜底策略** ——
          cache 全局共享,假名推出的 BASIC/sh000300/default 一旦落盘就会被「只升级不降级」钉死,
          让别的用户同 code 的择源长期错误。见 _keyword_fallback_allowed。
        """
        overrides = anchor_overrides.load_overrides()
        # 与 overrides 同样按轮读取一次。peek_all_resolved 复用 resolver 的完整脏数据守门，
        # 后续所有原始 / 规范 code 双取都只查本轮内存快照，避免每只基金重读解析整份缓存。
        resolved_table = peek_all_resolved()
        for item in fund_list:
            code = item["code"]
            if hk_mutual.is_mutual(code):
                # 互认身份不能推断投资市场：不按名称、注册地或 F10 设置指数，只认登记过的参照指数。
                self._init_mutual_strategy(code, item, cache, overrides)
                continue
            # R10-P2#2:overrides 表的 key 现恒为规范身份(load_overrides 归一),
            # 磁盘行 code 带空白时原样 get 必 miss → 按规范身份补一次。cache 的
            # key(下一行 setdefault)故意保持原样值,两个身份域各归各(R9-P1#4)。
            override = overrides.get(code)
            if override is None:
                _ident = fund_sanitizer.canonical_code(item)
                if _ident is not None and _ident != code:
                    override = overrides.get(_ident)
            entry = cache.get(code)
            if not isinstance(entry, dict):
                # quant_engine_cache 是可重建派生数据；非 dict 基金槽没有可解释字段，
                # 且会让本函数及后续 fetch 的 `.get` / 赋值整链崩溃。仅重建当前
                # 实际持仓 code 的坏槽，其他 cache 内容原样保留。
                if entry is not None:
                    logger.warning("基金 %s 的 cache 条目非 dict(%s),按空槽重建",
                                   code, type(entry).__name__)
                entry = {}
                cache[code] = entry
            existing = entry.get("strategy")
            restore_auto = anchor_overrides.is_restore_auto(override)
            restore_token = override.get("request_token") if restore_auto else None
            if existing is not None and not isinstance(existing, dict):
                # ★ R27-P2#1:entry 重建修的是**父级**,同一个 entry 里的 strategy
                # 坏掉照样打崩 —— 下面 `existing.get("anchor")` 有三处不在 isinstance
                # 守门内(显式 override 分支 2 处、F10 自动迁移分支 1 处),实测
                # `{"strategy": "junk"}` + 一条显式 override 即 AttributeError,
                # 本函数无异常隔离 → run_monitor 整轮 500。
                # 非 dict 的 strategy 没有任何可解释字段(anchor / algo_id / 来源全无),
                # 「只升级不降级」铁律对它不适用 —— 那条铁律护的是**解析 miss 时保留
                # 已有的好锚**,而这里根本没有好锚可保留。按缺失处理走冷启动重解析,
                # 顺手 pop 掉 ts 让下面的 `existing is None` 分支接手并落盘自愈。
                # ★ v1.9.25 codex round-10 P2:摘掉坏 strategy 之后**必须走统一失效链**。
                # 这条路和「只有 anchor 字段坏」是同一条污染链:旧 actual/deviation、四类误差表、
                # pending 与两个盘中快照全部原样留着,冷启动写入新锚后它们会被静默
                # 算给新锚(参与择源打分、offset 自校正、pending 官方配对)。
                # 上一轮我给「anchor 脏」补了清表却漏了紧挨着的这条 —— 典型的单点补丁没扫同类。
                logger.warning("基金 %s 的 cache.strategy 非 dict(%s),按缺失重解析并清旧累积",
                               code, type(existing).__name__)
                entry.pop("strategy", None)
                entry.pop("strategy_ts", None)
                self._clear_anchor_derived(entry)
                existing = None
            if existing is None:
                fresh = self._resolve_strategy(
                    code, item, None if restore_auto else override,
                    allow_keyword=self._keyword_fallback_allowed(item),
                    resolved_table=resolved_table)
                if fresh is None:
                    # 兜底名 + 无显式锚 + resolver miss → 本轮不写 strategy(全局 cache 保持干净)。
                    # 本轮该基金估值降级走 estimate_one 的 _no_strategy_fallback()(无模型估值,回显最近一次官方涨幅),
                    # 金额/份额照常进 results 与合计 —— 绝不因为没策略就把它从 results 里丢掉。
                    # 因为从未写入,name 修好后 existing 仍是 None → 下一轮正常推导,无需迁移逻辑。
                    continue
                # ★ v1.9.25 codex round-11 P2:「无 strategy 却带着旧锚估值累积」的矛盾状态。
                # `entry.get("strategy")` 把「缺键」与「显式 null」合并成 None,而上面的非 dict
                # 分支又把 None 排除在外 —— 两种形态都直落这里写新锚,却把误差四表、pending、
                # shadow_errors 与两类当日快照原样留着,随即被静默算给新锚。
                # ★★ 触发点必须卡在**真要写新策略这一刻**,不能一进冷启动分支就清:
                #   - 兜底名基金长期没有 strategy 却照常走 `_no_strategy_fallback`(回显官方涨幅)出行,
                #     那是正常稳态,提前清会让它轮轮饿死(test_repeated_rounds_never_starve_on_stable_dirt);
                #   - 判据也不含 actual —— 官方净值是锚无关事实,清了会让该基金当轮丢 row、金额少算
                #     (test_repaired_name_fund_still_counts_in_totals)。两条都是我本轮踩中后被打回的。
                if any(k in entry for k in _ANCHOR_DERIVED_ESTIMATE_KEYS):
                    logger.warning("基金 %s 无 strategy 却残留旧锚估值累积,写新策略前先清", code)
                    self._clear_anchor_derived(entry)
                entry["strategy"] = fresh
                if restore_token:
                    entry["auto_restore_token"] = restore_token
                entry["strategy_ts"] = time.time()
                if restore_token:
                    entry["_restore_auto_token"] = restore_token
                continue
            _existing_anchor = existing.get("anchor")
            if _existing_anchor is not None and not isinstance(_existing_anchor, str):
                # ★ v1.9.24 round-8 扫同类(与上面 R27-P2#1 非 dict strategy 同一课):
                # strategy 是 dict 但 **anchor 本身是脏类型**。quant_engine_cache 可手改,
                # 而 anchor 的下游有 9 处 `anchor in _ANCHOR_CURRENCY` 式**集合成员检查**
                # (regions.detect_overseas / candidates / 本文件多处)—— 不可哈希的脏值
                # (dict/list)在那里抛 `TypeError: unhashable type`,整轮 monitor 500;
                # 可哈希的脏值(int)不抛但会静默走错分支。round-6 我判过这几处「对非字符串
                # 安全」,那个结论只对可哈希类型成立,是错的。
                # 空串 "" 与缺键/None **不在此列**:前者是 `_no_name_strategy` 的正当产物、
                # 后者是既有 cache 里的合法形态,两者都不会崩,按现状放行。
                # 处置同 R27:脏 anchor 没有「好锚」可保留,「只升级不降级」铁律不适用,按缺失重解析。
                #
                # ★ v1.9.25 codex round-9 P2:初版**不清误差表**,理由写的是「脏锚期间攒不出
                # fit 样本」—— 该理由不成立。反例:条目先正常积累了整套样本,之后才被单独污染
                # `strategy.anchor`,那些样本一条不少地留着,会继续参与新锚的择源打分、offset
                # 自校正与 pending 官配对。这是**无法证明等价的 strategy 替换**,必须走与换锚
                # 同一套失效范围(`_clear_anchor_derived`,与锚无关的 model_shadow_errors 仍留)。
                logger.warning("基金 %s 的 cache.strategy.anchor 非字符串(%s),按缺失重解析",
                               code, type(_existing_anchor).__name__)
                fresh = self._resolve_strategy(
                    code, item, None if restore_auto else override,
                    allow_keyword=self._keyword_fallback_allowed(item),
                    resolved_table=resolved_table)
                if fresh is None:
                    # 解析不出替代策略(兜底名 + 无显式锚 + resolver miss):脏 strategy 仍须摘掉
                    # (留着会打崩下游成员检查),旧累积同样要清 —— 否则下一轮冷启动写入新
                    # strategy 时,这些样本会被静默算给新锚。
                    entry.pop("strategy", None)
                    entry.pop("strategy_ts", None)
                    self._clear_anchor_derived(entry)
                    logger.warning("基金 %s 脏锚重解未得替代策略,已摘除 strategy 并清旧累积", code)
                    continue
                self._override_anchor(
                    entry, code, _existing_anchor, fresh.get("anchor"), fresh.get("desc"),
                    "脏锚重解", fresh.get("anchor_source") or "keyword",
                    fresh.get("tracking"), full_strategy=fresh)
                continue


            _pre_backfill_source = (
                existing.get("anchor_source") if isinstance(existing, dict)
                and not existing.get("_anchor_source_inferred") else None
            )
            _pre_sanitize_desc = existing.get("desc") if isinstance(existing, dict) else None
            self._sanitize_existing_strategy(existing, code)
            # v1.7.3:存量 strategy 缺 anchor_source(升级前落盘)→ 就地补判,不动 anchor/不刷 ts/不清表
            if isinstance(existing, dict) and anchor_adapt.is_absent_anchor_source(
                    existing.get("anchor_source")):
                self._backfill_anchor_source(
                    entry, code, item, override, resolved_table=resolved_table)
            restore_pending = bool(
                restore_auto and restore_token
                and entry.get("auto_restore_token") != restore_token
            )
            if restore_pending:
                fresh = self._resolve_strategy(
                    code, item, None,
                    allow_keyword=self._keyword_fallback_allowed(item),
                    resolved_table=resolved_table)
                if fresh is None:
                    entry.pop("strategy", None)
                    entry.pop("strategy_ts", None)
                    self._clear_anchor_derived(entry)
                elif fresh.get("anchor") == existing.get("anchor"):
                    # 同锚只恢复自动来源，不清可继续比较的历史样本。
                    entry["strategy"] = fresh
                else:
                    self._override_anchor(
                        entry, code, existing.get("anchor"), fresh.get("anchor"),
                        fresh.get("desc") or self._desc_for_anchor(fresh.get("anchor")),
                        "恢复自动", fresh.get("anchor_source") or "keyword",
                        fresh.get("tracking"), full_strategy=fresh)
                entry["auto_restore_token"] = restore_token
                if restore_token:
                    entry["_restore_auto_token"] = restore_token
                continue
            if self._has_explicit_anchor(override) and not restore_auto:
                explicit = override["anchor"]
                if not self._is_valid_anchor(explicit):
                    logger.warning("基金 %s 显式 anchor=%s 不在行情池,保持现状 %s",
                                   code, explicit, existing.get("anchor"))
                    continue
                if explicit == existing.get("anchor"):
                    # codex round-2 P1:同 anchor 但来源还不是 manual → 升级为 manual
                    # (手动覆盖是唯一来源事实);anchor 没变故不刷 ts/不清误差表。
                    if existing.get("anchor_source") != "manual":
                        self._upgrade_provenance_to_manual(existing, code, override.get("desc"))
                    # v1.9.24:已是 manual 的存量走不到上面的分支,desc 若停在兜底形状
                    # (历次换锚漏登 _ANCHOR_DESC)在此自愈 —— 光补表对存量无效,
                    # 本分支 continue 掉了所有 desc 重算路径。
                    self._heal_anchor_desc(existing, code, override.get("desc"))
                    continue  # 幂等:anchor 一致,不刷 ts、不清表
                self._override_anchor(entry, code, existing.get("anchor"), explicit,
                                      override.get("desc") or self._desc_for_anchor(explicit), "显式", "manual")
                continue
            # v1.7.0:无显式 anchor → 尝试权威解析自动迁移。F10「跟踪标的」是基金固有属性、
            # 权威且稳定,**不是名称启发式**,故自动迁移不违反「防启发式改版抖动」本意。
            # 即便偶发解析错配,误差驱动择源会按共同窗滚动校正后 MAE 淘汰劣质 fit 候选,
            # 最坏回落其它候选/现状阶梯,不依赖名称启发式硬改最终来源。
            resolved = self._peek_resolved_for(code, item, resolved_table)
            if not (resolved and self._is_valid_anchor(resolved["anchor"])):
                # 已取证六只本土产品继续按原白名单迁移；三只原油旧错锚
                # 则隔离为空锚。精确四码换锚交受限脚本，普通部署不抢先改旧值。
                # 代码、原始来源、原始描述与可信产品名均须吻合；手动 / F10 /
                # 不明来源不参与，避免解析 miss 时让启发式覆盖权威策略。
                corrected_anchors = {
                    "023145": "sz159309", "008828": "sz159981",
                    "010806": "sz159637", "011513": "sz399976",
                    "009068": "sz159806", "013180": "sz159755",
                }
                # 三只外盘原油产品分别跟踪 WTI 期货、WTI/Brent 组合和美国油气股票；
                # 现有行情池没有同口径可核实指数。旧关键词错锚迁到空锚未核实态，
                # 不回退沪深300，也不借其它境内行业 ETF 冒充。
                unverified_oil_names = {
                    "003321": "易方达原油",
                    "004243": "广发道琼斯石油",
                    "006476": "南方原油",
                }
                candidate_name = fund_sanitizer.display_name_or_code(item)
                expected_anchor = corrected_anchors.get(code)
                is_unverified_oil = (
                    code in unverified_oil_names
                    and unverified_oil_names[code] in candidate_name
                )
                if ((expected_anchor is not None or is_unverified_oil)
                        and existing.get("anchor") == "sz159690"
                        and _pre_backfill_source == "keyword"
                        and _pre_sanitize_desc == "油气能源跟踪"
                        and self._keyword_fallback_allowed(item)):
                    fresh = self._resolve_strategy(
                        code, item, None, resolved_table=resolved_table)
                    is_verified_target = (
                        expected_anchor is not None and fresh is not None
                        and fresh.get("anchor") == expected_anchor
                        and fresh.get("anchor_source") == "keyword"
                    )
                    is_unverified_target = (
                        is_unverified_oil and fresh is not None
                        and fresh.get("anchor") == ""
                        and fresh.get("algo_id") == "BASIC"
                        and fresh.get("anchor_source") == "default"
                    )
                    if is_verified_target or is_unverified_target:
                        # 仅空锚路径保留已核实的官净事实；原有显式换锚
                        # 仍按 _override_anchor 契约全失效并在下一轮重抓官净。
                        # 清旧锚估值累积时回填原官净，避免行情抓取失败当轮漏行。
                        official = entry.get("actual") if is_unverified_target else None
                        official_ts = entry.get("actual_ts") if is_unverified_target else None
                        self._override_anchor(
                            entry, code, existing.get("anchor"), fresh["anchor"],
                            fresh["desc"], "油气误配迁移", fresh["anchor_source"],
                            full_strategy=fresh)
                        if isinstance(official, dict):
                            entry["actual"] = official
                            if official_ts is not None:
                                entry["actual_ts"] = official_ts
                        continue
                # 两只旧 usINX 石油产品：160416 跟全球石油股票指数，160723
                # 以 WTI 原油为基准；美股宽基都不对口。仅原始关键词签名完整、
                # 权威解析缺席时隔离为空锚，保留官净供持有收益继续使用。
                overseas_oil_signatures = {
                    "160416": ("华安标普全球石油指数", "标普跟踪"),
                    "160723": ("嘉实原油", "全球QDII(标普近似)"),
                }
                oil_signature = overseas_oil_signatures.get(code)
                if (oil_signature is not None
                        and oil_signature[0] in candidate_name
                        and existing.get("anchor") == "usINX"
                        and _pre_backfill_source == "keyword"
                        and _pre_sanitize_desc == oil_signature[1]
                        and self._keyword_fallback_allowed(item)):
                    fresh = self._resolve_strategy(
                        code, item, None, resolved_table=resolved_table)
                    if (fresh is not None and fresh.get("anchor") == ""
                            and fresh.get("algo_id") == "BASIC"
                            and fresh.get("anchor_source") == "default"):
                        official = entry.get("actual")
                        official_ts = entry.get("actual_ts")
                        self._override_anchor(
                            entry, code, "usINX", "", fresh["desc"],
                            "海外石油误配隔离", "default", full_strategy=fresh)
                        if isinstance(official, dict):
                            entry["actual"] = official
                            if official_ts is not None:
                                entry["actual_ts"] = official_ts
                        continue
                # codex R4-#2:裸「东证」误配一次性定向迁移 —— R3-#5 收紧关键词只在冷启动生效,
                # 已持久化的误配策略(东证融汇系:名称含「东证」但非日股,被旧表 keyword 配到
                # sh513880 日股锚)需在此回正:按现表重算完整冷启动策略 + _override_anchor 清
                # 误差表 forward 重攒(旧锚 diff 样本已污染)。签名严格限定:名称不含
                # 东证指数/日本/日经(真日股基金不碰)、anchor==sh513880、来源明确为 keyword。
                # codex R5-#1(红线):f10/f10_benchmark/manual 一律不迁 —— F10 权威解析出的
                # 日股锚在 resolver 本轮 miss 时必须保留现状(「解析 miss 只升级不降级」铁律,
                # 2026-06-18 reconcile 教训);无来源记录可能来自 v1.7.0 F10/手动路径,不自动猜。
                _nm = item.get("name") or ""
                # 迁移守门:① isinstance 与同函数其它解引用点对称(脏 cache 非 dict 不炸整轮);
                # ② 来源必须显式 keyword,空串/None 视为来源不明并保留;③ 豁免词加 ETF/联接 ——
                # 真 TOPIX 基金命名惯例
                # (XX东证指数/日本/ETF/联接),东证融汇系主动混合/债无此字样,进一步压缩误伤面;
                # ④ fresh 锚有效性与显式路径同款校验(NONE 为 BOND 固收合法哨兵放行 —— 固收名
                # 迁到 BOND/NONE 正是冷启动等价结果)。
                # ⑤ v1.9.23 R5 codex P1#2 复核:本分支也是**按 name** 决策(写共享 cache),
                #    但对 sanitizer 兜底名天然免疫 —— 兜底值是 6 位 code,`"东证" in _nm` 恒 False,
                #    进不来。故不另加 _keyword_fallback_allowed 守门(加了是恒真的死条件);
                #    将来若改动兜底值的产生规则,这条豁免须重新核。
                if (isinstance(existing, dict)
                        and "东证" in _nm
                        and not any(k in _nm for k in ("东证指数", "日本", "日经", "ETF", "联接"))
                        and existing.get("anchor") == "sh513880"
                        and _pre_backfill_source == "keyword"):
                    fresh = self._resolve_strategy(
                        code, item, None, resolved_table=resolved_table)
                    _fa = fresh.get("anchor")
                    if (_fa and _fa != existing.get("anchor")
                            and (self._is_valid_anchor(_fa) or _fa == "NONE")):
                        # codex R5-#3:full_strategy 整体替换(冷启动同款,BASIC/BOND 等 algo_id 回正)。
                        self._override_anchor(
                            entry, code, existing.get("anchor"), _fa,
                            fresh.get("desc") or self._desc_for_anchor(_fa),
                            "东证误配迁移", fresh.get("anchor_source") or "keyword",
                            full_strategy=fresh)
                continue  # 无解析结果 → 保持旧行为,绝不让名称启发式回头覆盖历史 cache
            # v1.7.4:resolved 可能是 f10(跟踪标的)或 f10_benchmark(业绩基准),按实际来源迁移/升级,
            # 不再硬编 f10(否则 benchmark 锚被写回 f10、adapt_status 错变 exact)。
            _rsrc = resolved.get("anchor_source") or "f10"
            if resolved["anchor"] != existing.get("anchor"):
                self._override_anchor(entry, code, existing.get("anchor"), resolved["anchor"],
                                      resolved.get("desc") or self._desc_for_anchor(resolved["anchor"]), "F10自动",
                                      _rsrc, resolved.get("tracking"))
            else:
                if existing.get("anchor_source") != _rsrc:
                    # codex P1:同 anchor 但 provenance 还卡在 keyword/default(冷启动先走兜底、后台 F10/
                    # benchmark 才解析出同一个锚)→ 升级 provenance 到解析来源,anchor 没变故不刷 ts、不清误差表。
                    self._upgrade_provenance_to_resolved(existing, code, resolved)
                # v1.9.24 扫同类:自动锚同样可能把 desc 停在兜底串。resolver 的 desc 优先
                # (有 tracking 时是真名「XX指数跟踪」);它无 tracking 时合成的 f"{anchor}跟踪"
                # 同属兜底形状,被守门②弃用并回落 _ANCHOR_DESC,两者都没有才 noop。
                # (codex round-1 P3:初版注释称「未登记锚即 noop」不成立 —— 那样会把
                #  f"{anchor} 拟合" churn 成 f"{anchor}跟踪",两个都在显 qt_code。已连同守门修正。)
                self._heal_anchor_desc(existing, code, resolved.get("desc"))

    def _mutual_strategy(self, code, override, existing):
        """互认份额的目标策略 → (strategy | None, decided)。

        ``decided=False`` 表示这一轮信息不全、下不了结论（目录还没加载，或名称没写明对冲方式而登记里
        也没写）：调用方保持现状，不能据此摘掉已有策略和它攒下的样本。
        参照指数是外币口径的真外盘指数时，对冲份额不叠加汇率、非对冲份额照常叠加，两者估值相差一整段
        汇率变动，所以对冲方式必须来自登记（``fx_hedge``）或目录名称里的明确字样。
        """
        if anchor_overrides.is_restore_auto(override):
            return None, True                     # 管理员撤掉了登记：互认份额没有自动来源可恢复
        if not self._has_explicit_anchor(override):
            return None, False                    # 没有登记（或登记表读不出）：保持现状
        anchor = override["anchor"]
        if override.get("mutual_alignment") == mutual_sessions.JOINT and "fx_hedge" not in override:
            if anchor == mutual_sessions.MEAN or _core_config.is_domestic_qt(anchor):
                return {
                    "anchor": anchor, "anchor_source": "manual", "mutual_alignment": mutual_sessions.JOINT,
                    "algo_id": "BOND" if anchor == mutual_sessions.MEAN else "INDEX",
                    "desc": "近五期已核实涨幅均值" if anchor == mutual_sessions.MEAN else self._pick_desc(None, anchor),
                }, True
        if not self._is_valid_anchor(anchor):
            logger.warning("互认基金 %s 登记的参照指数 %s 不在行情池,保持现状", code, anchor)
            return None, False
        if anchor not in _ANCHOR_CURRENCY:
            logger.warning("互认基金 %s 参照 %s 未证明对应互认交易日,保持现状", code, anchor)
            return None, False
        strategy = {"algo_id": "INDEX", "anchor": anchor,
                    "desc": self._pick_desc(override.get("desc"), anchor), "anchor_source": "manual"}
        hedge = override.get("fx_hedge")
        if hedge not in (mutual_identity.HEDGE_HEDGED, mutual_identity.HEDGE_UNHEDGED):
            hedge = (hk_mutual.local_profile(code) or {}).get("hedge")
        if hedge not in (mutual_identity.HEDGE_HEDGED, mutual_identity.HEDGE_UNHEDGED):
            if (isinstance(existing, dict) and existing.get("anchor") == anchor
                    and hk_mutual.strategy_ready({**existing, "anchor_source": "manual"})):
                return dict(existing), True       # 同一参照指数此前已核实过对冲方式
            if isinstance(existing, dict) and existing.get("anchor") not in (None, "", anchor):
                logger.warning("互认基金 %s 登记改为 %s 但对冲方式未说明,仍按原参照指数 %s 估值",
                               code, anchor, existing.get("anchor"))
            return None, False
        strategy["fx_hedged"] = hedge == mutual_identity.HEDGE_HEDGED
        return strategy, True

    def _init_mutual_strategy(self, code, item, cache, overrides):
        """互认份额的策略只来自全局登记表。换参照指数或改对冲方式都是非等价变更，旧样本一并清掉。"""
        override = overrides.get(code)
        if override is None:
            ident = fund_sanitizer.canonical_code(item)
            if ident is not None and ident != code:
                override = overrides.get(ident)
        entry = cache.get(code)
        if not isinstance(entry, dict):
            entry = {}
            cache[code] = entry
        existing = entry.get("strategy")
        target, decided = self._mutual_strategy(code, override, existing)
        if not decided:
            return
        if target and isinstance(override, dict):
            family = override.get("family")
            if family in (("fixed_income",) if target["algo_id"] == "BOND" else ("tracking", "combination")):
                target["mutual_family"] = family
            else:
                target.pop("mutual_family", None)
        if target is None:
            if existing is not None:
                # 官方净值与参照指数无关：清旧累积后原样放回，本轮照常出行。
                entry.pop("strategy", None)
                entry.pop("strategy_ts", None)
                with self._keep_official(entry):
                    self._clear_anchor_derived(entry)
                logger.info("互认基金 %s 的参照指数登记已撤销,已摘除策略并清旧误差累积", code)
            return
        if (isinstance(existing, dict) and existing.get("anchor") == target["anchor"]
                and existing.get("algo_id") == target["algo_id"]
                and existing.get("mutual_alignment") == target.get("mutual_alignment")
                and existing.get("fx_hedged") is target.get("fx_hedged")
                and hk_mutual.strategy_ready({**existing, "anchor_source": "manual"})):
            if existing.get("anchor_source") != "manual":
                existing["anchor_source"] = "manual"
            if "mutual_family" in target:
                existing["mutual_family"] = target["mutual_family"]
            else:
                existing.pop("mutual_family", None)
            self._heal_anchor_desc(existing, code, (override or {}).get("desc"))
            return
        if existing is None:
            if any(k in entry for k in _ANCHOR_DERIVED_ESTIMATE_KEYS):
                with self._keep_official(entry):
                    self._clear_anchor_derived(entry)
            entry["strategy"] = target
            entry["strategy_ts"] = time.time()
            return
        old_anchor = existing.get("anchor") if isinstance(existing, dict) else None
        # 换参照指数、改对冲方式只让与参照指数有关的累积失效；官方净值不随之清掉，
        # 否则下一次取数失败就连最近的官方净值都没得展示。
        with self._keep_official(entry):
            self._override_anchor(entry, code, old_anchor, target["anchor"], target["desc"],
                                  "互认参照", "manual", full_strategy=target)

    @staticmethod
    @contextmanager
    def _keep_official(entry):
        """互认份额清参照指数派生累积时原样放回官方净值（与撤销登记同一做法）。"""
        official, official_ts = entry.get("actual"), entry.get("actual_ts")
        try:
            yield
        finally:
            # 清理中途出错也要放回：官方净值与参照指数无关，不能因为换登记失败而丢。
            if isinstance(official, dict):
                entry["actual"] = official
                if official_ts is not None:
                    entry["actual_ts"] = official_ts

    def _override_anchor(self, entry, code, old_anchor, new_anchor, desc, kind, anchor_source, tracking=None,
                         full_strategy=None):
        """换 anchor = 非等价变更:覆盖 strategy + 清旧 anchor 全部累积(forward-only 重攒)。
        显式覆盖 / F10 自动迁移共用此路径,kind 仅用于日志区分来源;anchor_source/tracking
        进 strategy 供 v1.7.3 适配契约上浮(显式→manual、F10→f10+tracking)。
        codex R5-#3:full_strategy 非 None 时整体采用(东证误配迁移传冷启动重算的完整策略,
        BASIC 等 algo_id 一并回正,不再硬编 INDEX);显式/F10 路径不传,行为不变。"""
        if full_strategy is not None:
            strat = dict(full_strategy)
            # 预审加固:full_strategy 缺 anchor_source 时用位置参兜底 —— 否则下一轮 backfill
            # 重推断可能把自动迁移产物贴成 manual,对后续数据修复路径免疫(provenance=事实契约)。
            strat.setdefault("anchor_source", anchor_source)
        else:
            # desc 同过 _pick_desc:调用方虽已 `or` 兜底,但挡不住脏类型(见 _pick_desc)。
            strat = {"algo_id": "INDEX", "anchor": new_anchor,
                     "desc": self._pick_desc(desc, new_anchor), "anchor_source": anchor_source}
        if tracking:
            strat["tracking"] = tracking
        entry["strategy"] = strat
        entry["strategy_ts"] = time.time()
        self._clear_anchor_derived(entry)
        logger.info("anchor %s覆盖 %s: %s → %s,已清旧误差累积 + 当日快照(forward-only 重攒)",
                    kind, code, old_anchor, new_anchor)

    @staticmethod
    def _clear_anchor_derived(entry):
        """清「旧 anchor 派生累积」:误差六表 + actual/deviation 级联 + 无注册的当日快照(intraday_carry)。
        字段集见模块级 `_ANCHOR_DERIVED_*`(清表与「是否残留」两处判据同源)。

        换锚是非等价变更 —— 旧锚的 diff 样本会污染新锚的 offset / M3 择源 / band,必须
        forward-only 重攒。`model_shadow_errors` 与锚无关(模型影子),故意保留。

        v1.9.25:从 `_override_anchor` 抽出成**单一真源**,供「脏锚重解」那条路复用。
        codex round-9 P2 的根因正是那条路自己替换了 strategy 却没走这套失效范围 ——
        清表判据只要有第二份实现就必然漂,与本仓「同一判据只留一份」的既有口径一致。
        """
        cache_schema.invalidate_dependents(entry, cache_schema.STRATEGY)  # 清 actual/deviation
        for f in _ANCHOR_DERIVED_FIELDS:
            cache_schema.invalidate(entry, f)
        for k in _ANCHOR_DERIVED_UNREGISTERED:
            entry.pop(k, None)

    def _upgrade_provenance_to_resolved(self, strat, code, resolved):
        """codex P1 + v1.7.4:F10/benchmark 解析确认了与现值【相同】的 anchor → provenance 升级到
        解析来源(f10 / f10_benchmark),补 tracking/desc,anchor 未变故不刷 strategy_ts、不清误差表。
        显式 manual 由上游 _has_explicit_anchor 分支拦住,进不到这里。"""
        old_source = strat.get("anchor_source")
        new_source = resolved.get("anchor_source") or "f10"
        strat["anchor_source"] = new_source
        if resolved.get("tracking"):
            strat["tracking"] = resolved["tracking"]
        # v1.9.24 round-2 P2-1:原本无条件采用 resolved.desc —— 但 resolver 缺 tracking 时
        # 合成的是 f"{anchor}跟踪"(qt_code 兜底串),照收会把存量真文案覆盖掉,且本函数执行
        # 在 _heal_anchor_desc **之前**,坏值落盘后自愈救不回来。改走同一道候选守门。
        if self._usable_desc(resolved.get("desc"), strat.get("anchor")):
            strat["desc"] = resolved["desc"]
        logger.info("anchor provenance 升级 %s: %s(%s→%s),同锚不清误差累积",
                    code, strat.get("anchor"), old_source, new_source)

    def _upgrade_provenance_to_manual(self, strat, code, explicit_desc):
        """codex round-2 P1:用户显式写了与现值【相同】的 anchor → 升级 provenance 为 manual
        (手动覆盖是唯一来源事实),anchor 未变故不刷 strategy_ts、不清误差表。手写 desc 则采用、
        否则保留现有展示名;manual 下清掉 tracking(不再透出 F10 溯源)。"""
        old_source = strat.get("anchor_source")
        strat["anchor_source"] = "manual"
        strat.pop("tracking", None)
        # v1.9.24 round-2 P2-1:同 _upgrade_provenance_to_resolved —— 手写 desc 也要过候选
        # 守门(兜底形状 / 非字符串脏值不落盘),否则 manual 异源升级同样先写坏再自愈不及。
        if self._usable_desc(explicit_desc, strat.get("anchor")):
            strat["desc"] = explicit_desc
        logger.info("anchor 显式 provenance 升级 %s: %s(%s→manual),同锚不清误差累积",
                    code, strat.get("anchor"), old_source)

    @staticmethod
    def _is_bootstrap_desc(desc, anchor):
        '该 desc 是不是「把 qt_code 直显给用户」的兜底串。'
        return (
            isinstance(anchor, str) and bool(anchor)
            and isinstance(desc, str)
            and desc in {f"{anchor} 拟合", f"{anchor}跟踪", f"{anchor}跟踪(影子晋升)"}
        )

    @classmethod
    def _safe_desc(cls, anchor):
        '任何输入都能给出的**合法非空字符串** desc。'
        if isinstance(anchor, str):
            curated = cls._ANCHOR_DESC.get(anchor)
            if curated:
                return curated
            if cls._is_valid_anchor(anchor):
                return f"{anchor} 拟合"
        return "名称待补全"

    def _pick_desc(self, candidate, anchor):
        """生成 strategy 时的 desc 择取:候选可用则采用,否则回落 `_desc_for_anchor` 兜底串。

        v1.9.24 round-2 自审扫同类:`_resolve_strategy` 冷启动两处与 `_override_anchor`
        换锚原本是裸 `X.get("desc") or _desc_for_anchor(...)` —— `or` 只挡 falsy,脏类型
        (desc=123)会**原样落盘**并经 `estimate_one` 的 `desc=strat["desc"]` 透出到前端,
        且此后 `_is_bootstrap_desc` 不认(非 str)→ 自愈也修不掉,脏值永久驻留。
        与 P2-2 同根因(desc 无类型校验、是可达脏输入),故同一道守门覆盖到底。
        兜底形状的候选也在此回落 —— 表内有真文案时直接拿到位,不必等下一轮自愈。
        """
        return candidate if self._usable_desc(candidate, anchor) else self._desc_for_anchor(anchor)

    @classmethod
    def _usable_desc(cls, desc, anchor):
        """候选展示名可否落进 strategy.desc(v1.9.24 round-2 P2-1)。

        非空字符串 + 不是兜底形状。**三条 desc 写入路径统一走它** —— provenance 两条升级
        (`_upgrade_provenance_to_resolved` / `_to_manual`)与 `_heal_anchor_desc` 的候选择取。
        动机:provenance 升级先于自愈执行且原本无条件采用 resolver/override 的 desc,
        坏候选一旦落盘,后面的自愈已经来不及救(现值与候选双双是兜底形状 → noop),实测
        keyword→f10 异源升级会把真文案「我的真文案」直接换成「sh999999跟踪」。
        """
        return (isinstance(desc, str) and bool(desc.strip())
                and not cls._is_bootstrap_desc(desc, anchor))

    def _sanitize_existing_strategy(self, strat, code):
        """存量 strategy 的**字段正确性**统一净化口(v1.9.25 codex round-11 按类收口)。

        `quant_engine_cache.json` 是实例级共享文件、可手改,而 strategy 的字段直达 consumer:
          - `desc` → `estimate_one` 的硬下标 + `anchor_adapt` 的 `in` 运算(见 `_ensure_valid_desc`);
          - `tracking` → monitor 原样透出成 `ValuationResult.tracking_name`,前端
            `EstimateDecisionSection.tsx` 拿它当 React child 渲染,脏 dict 一开详情就崩。
            resolver 入口 round-8 已清洗,但手改 quant cache 能绕开 —— 故在**存量侧**再收一道;
          - `anchor_source` → 决定 `derive_adapt_status`(非法 truthy 串落 exact,挡住影子晋升)
            与 legacy backfill 是否接手;非空 dict 还能在 `promotion` 里抛 TypeError。
            **有值但非法 = 被改过 → 丢弃**,让它退回「缺字段」状态由 backfill 按事实重新推断,
            而不是留着一个假来历(不伪造权威)。

        三者都只补正确性,不动 anchor / 不刷 ts / 不清误差表 —— 与「同锚就地补判」同口径。
        放在 `_init_strategies` 所有分支**之前**:每条分支都可能 continue,只在个别分支修必漏。
        """
        self._ensure_valid_desc(strat, code)
        tracking = strat.get("tracking")
        if tracking is not None and not (isinstance(tracking, str) and tracking.strip()):
            strat.pop("tracking", None)
            logger.warning("strategy.tracking 无效已丢弃 %s: %s", code, type(tracking).__name__)
        source = strat.get("anchor_source")
        if not (anchor_adapt.is_absent_anchor_source(source)
                or anchor_adapt.is_valid_anchor_source(source)):
            # ★ 不是简单丢弃就完事:丢成「缺字段」会让 legacy backfill 接手,而它最后一档是
            # 「anchor 解释不了 → 保守 manual」—— 那是给**真·老条目**的待遇,篡改过的条目
            # 享受它就等于被补成最高权威(codex round-11:「有值但非法不能被补权威」)。
            # 故就地按事实反推:`infer_anchor_source` 只给 none/keyword/default,给不出
            # manual/f10;字段有值也就不会再触发 backfill,结果稳定不抖。
            strat.pop("anchor_source", None)
            derived = anchor_adapt.infer_anchor_source(strat)
            strat["anchor_source"] = derived
            # 反推值只供正常消费者近似展示，不作为定向迁移的来源证据。
            strat["_anchor_source_inferred"] = True
            logger.warning("strategy.anchor_source 非法已按事实反推 %s: %r(%s)→ %r",
                           code, source, type(source).__name__, derived)

    def _ensure_valid_desc(self, strat, code):
        """v1.9.24 round-3 P2:存量 strategy 的 desc **正确性**兜底,与展示升级分开。

        `_heal_anchor_desc` 只认「兜底形状」,对**缺失 / 空白 / 非字符串**的 desc 直接
        return —— 而这些值下游会崩(见 `_safe_desc`:estimate_one KeyError、
        anchor_adapt TypeError),实测两条都能拖垮整轮 monitor。cache 是实例级共享文件、
        `anchor_overrides` 又不校验 desc 类型,脏值可达且会一直驻留(非 str 连自愈都不认)。

        故对**所有**存量 dict strategy 无条件过一道,不依赖是否有 override/resolved 候选。
        只补正确性:合法非空字符串一律不动(含兜底形状 —— 那交给 `_heal_anchor_desc` 升级,
        它需要候选信息)。回落值取 `_safe_desc`,表内有真文案时直接到位,否则是兜底形状、
        后续仍可被自愈升级,两段天然衔接。纯改展示字段,不动 anchor / ts / 误差表。
        """
        desc = strat.get("desc")
        if isinstance(desc, str) and desc.strip():
            return
        safe = self._safe_desc(strat.get("anchor"))
        strat["desc"] = safe
        logger.warning("strategy.desc 无效已回落 %s: %r(%s)→ %r",
                       code, desc, type(desc).__name__, safe)

    def _heal_anchor_desc(self, strat, code, explicit_desc=None):
        """v1.9.24:同 anchor 存量 strategy 的**兜底 desc 自愈**。

        历次换锚(细分主题 ETF 联接轮 / v1.9.22 脏死锚轮 / 2026-07-27 转债轮)配 manual 锚
        时漏登 `_ANCHOR_DESC`,落盘的 desc 成了兜底串,详情页「跟踪锚」把 qt_code 直显给
        用户。**光补表救不了存量** —— `_init_strategies` 对「显式 anchor == 现值」直接
        continue,desc 永不重算,故须在此就地修补。

        纯改展示字段:不动 anchor / 不刷 strategy_ts / 不清误差表(与 `_backfill_anchor_source`
        同款「同锚就地补判」语义)。三道守门:
          ①**现值**是兜底形状(见 `_is_bootstrap_desc`,自带 anchor/desc 类型守门)才改 ——
            用户或上游手写的真文案一律不覆盖;
          ②**候选**过 `_usable_desc`:explicit_desc(override 手写 / resolver 解析名)非字符串
            或命中兜底形状即弃用,回落 `_ANCHOR_DESC`;两者都拿不到真文案 → noop,不编造;
          ③改完 desc 已非兜底形状,下轮天然幂等。
        """
        anchor = strat.get("anchor")
        if not self._is_bootstrap_desc(strat.get("desc"), anchor):
            return
        curated = explicit_desc if self._usable_desc(explicit_desc, anchor) else None
        curated = curated or self._ANCHOR_DESC.get(anchor)
        if not curated:
            return
        strat["desc"] = curated
        logger.info("anchor 展示文案自愈 %s: %s 兜底串 → %s", code, anchor, curated)

    def _backfill_anchor_source(self, entry, code, item, override=None,
                                resolved_table=None):
        """v1.7.3:给升级前落盘的存量 strategy 补 anchor_source(+tracking)。
        纯补字段:不动 anchor / 不刷 strategy_ts / 不清误差表(anchor 未变)。零网络
        (peek 纯读本地 + get_basic_strategy 纯计算)。判定与生成点同源:
        显式且一致→manual;F10 缓存一致→f10(+tracking);关键字生成一致→其 source;否则保守 manual。"""
        strat = entry.get("strategy")
        if not isinstance(strat, dict) or not anchor_adapt.is_absent_anchor_source(
                strat.get("anchor_source")):
            return
        anchor = strat.get("anchor")
        if self._has_explicit_anchor(override) and override["anchor"] == anchor:
            # codex round-3 P2:复用 manual 升级(同步采用手写 desc + 清 tracking),
            # 否则 backfill 只设 source、用户手写展示名改不动。
            self._upgrade_provenance_to_manual(strat, code, override.get("desc"))
            return
        resolved = self._peek_resolved_for(code, item, resolved_table)
        if resolved and resolved.get("anchor") == anchor:
            strat["anchor_source"] = "f10"
            if resolved.get("tracking"):
                strat["tracking"] = resolved["tracking"]
            return
        # v1.9.23 R5 codex P1#2:剩下这条判据要拿 name 反推,兜底名(= code)会把任何存量
        # 非 sh000300 策略误标成 manual 并写进全局共享 cache。缺名时整条 backfill 押后到
        # 下一轮(provenance 是纯补字段,晚补无损;错补则是跨用户可见的假事实)。
        if not self._keyword_fallback_allowed(item):
            return
        basic = self.get_basic_strategy(code, item["name"])
        strat["anchor_source"] = basic.get("anchor_source", "default") if basic.get("anchor") == anchor else "manual"

    def _maybe_refresh_anchors(self, fund_list):
        """跨账户按 code 入队，热路径只做本地去重；单个后台任务串行刷新。

        各账户需要独立计算尚未覆盖的基金。
        成功执行过的 code 才进入 6h 冷却；提交失败/执行异常可在下轮重试。
        resolver 自身仍以 force=False 判 30d hit / 1d miss TTL，真正触网后限速 5 秒。
        """
        if not _AUTO_ANCHOR_ENABLED:
            return
        now = time.time()
        with self._background_lock:
            # 过期戳即删；同时限幅，避免运行数月后只增不减。
            self._anchor_refresh_recent = {
                code: ts for code, ts in self._anchor_refresh_recent.items()
                if 0 <= now - ts < _ANCHOR_REFRESH_INTERVAL
            }
            self._anchor_refresh_failed = {
                code: ts for code, ts in self._anchor_refresh_failed.items()
                if 0 <= now - ts < _ANCHOR_REFRESH_FAILURE_BACKOFF
            }
            for item in fund_list:
                code = item.get("code")
                if not isinstance(code, str) or not code:
                    continue
                if hk_mutual.is_mutual(code):
                    continue
                if (code in self._anchor_refresh_recent
                        or code in self._anchor_refresh_failed
                        or code in self._anchor_refresh_inflight):
                    continue
                name = fund_sanitizer.display_name_or_code(item)
                if code in self._anchor_refresh_pending:
                    # 同码跨账户后来的可信名称可替换前一个兜底名。
                    if self._anchor_refresh_pending[code]["name"] == code and name != code:
                        self._anchor_refresh_pending[code] = {"code": code, "name": name}
                    continue
                if len(self._anchor_refresh_pending) >= _ANCHOR_REFRESH_MAX_PENDING:
                    logger.warning("anchor 后台待刷新队列已满，%s 留待下一轮", code)
                    continue
                self._anchor_refresh_pending[code] = {"code": code, "name": name}
            self._submit_anchor_refresh_locked()

    def _submit_anchor_refresh_locked(self):
        """调用方持 _background_lock；提交失败保留队列和重试资格。"""
        if not self._anchor_refresh_pending or self._anchor_refresh_running:
            return
        self._anchor_refresh_running = True
        try:
            GLOBAL_FETCH_POOL.submit(self._drain_anchor_refresh)
        except Exception as exc:
            self._anchor_refresh_running = False
            logger.warning("anchor 后台刷新提交失败: %s", exc)

    def _drain_anchor_refresh(self):
        """后台串行消费；新账户可在执行期间追加，异常不封死队列。"""
        try:
            while True:
                with self._background_lock:
                    if not self._anchor_refresh_pending:
                        return
                    code = next(iter(self._anchor_refresh_pending))
                    row = self._anchor_refresh_pending.pop(code)
                    self._anchor_refresh_inflight.add(code)
                try:
                    with _anchor_refresh_process_lock():
                        refresh_holdings_anchors([row], force=False)
                except Exception as exc:
                    # 失败不占 6h 额度，但短退避避免持续盘损坏或网络故障时热循环。
                    with self._background_lock:
                        self._anchor_refresh_failed[code] = time.time()
                        while len(self._anchor_refresh_failed) > _ANCHOR_REFRESH_MAX_RECENT:
                            self._anchor_refresh_failed.pop(next(iter(self._anchor_refresh_failed)))
                    logger.warning("anchor 后台刷新失败 %s: %s", code, exc)
                else:
                    with self._background_lock:
                        self._anchor_refresh_recent[code] = time.time()
                        while len(self._anchor_refresh_recent) > _ANCHOR_REFRESH_MAX_RECENT:
                            self._anchor_refresh_recent.pop(next(iter(self._anchor_refresh_recent)))
                finally:
                    with self._background_lock:
                        self._anchor_refresh_inflight.discard(code)
        except Exception:
            logger.exception("anchor 后台队列异常，下一轮重新提交")
        finally:
            with self._background_lock:
                self._anchor_refresh_running = False
                # 封口竞态：最后一次空队列判断之后仍可能有新账户入队。
                # 其来时看到 running=True 未提交，这里必须补一单。
                self._submit_anchor_refresh_locked()

    # —— v1.12.43:可转债三指数展示 canary 的权重(后台取数,热路径只读条目)——

    @staticmethod
    def _convertible_canary_code(code):
        """该基金是否在三指数 canary 名单内且逐基金开关已打开(两者都要,默认关)。"""
        return (
            isinstance(code, str)
            and code in convertible_mix.RUNTIME_CODES
            and shadow_helper.convertible_mix_canary_enabled(code)
        )

    def _sync_convertible_weights(self, fund_list, cache):
        """把后台算好的最新权重并入本轮条目(随本轮落盘),官净前进而权重没跟上时排队重算。

        只动 canary 已开基金的 ``convertible_mix`` 字段;后台记录只在比条目里的新(训练末日更晚)
        时覆盖,落盘冲突丢了也无妨 —— 下一轮照样从内存补上。触网全在后台任务里,本函数零网络。
        """
        codes = [item.get("code") for item in fund_list if self._convertible_canary_code(item.get("code"))]
        if not codes:
            return
        now = time.time()
        field = cache_schema.CONVERTIBLE_MIX.name
        with self._background_lock:
            for code in codes:
                entry = cache.get(code)
                if not isinstance(entry, dict):
                    continue
                latest = self._convertible_latest.get(code)
                current = entry.get(field)
                if convertible_mix.record_ok(latest) and (
                    not convertible_mix.record_ok(current)
                    or latest["history_end"] > current["history_end"]
                ):
                    entry[field] = copy.deepcopy(latest)
                    current = entry[field]
                act = hk_mutual.verified_actual(code, entry.get("actual"))
                act_day = cache_schema.normalized_date(act.get("date")) if isinstance(act, dict) else None
                if act_day is None or not convertible_mix.refresh_needed(current, act_day):
                    continue
                last = self._convertible_attempted.get(code)
                if code in self._convertible_inflight or (
                    last is not None and 0 <= now - last < _CONVERTIBLE_REFRESH_COOLDOWN
                ):
                    continue
                self._convertible_inflight.add(code)
                self._convertible_attempted[code] = now
                try:
                    GLOBAL_FETCH_POOL.submit(self._compute_convertible_weights, code)
                except Exception as exc:
                    self._convertible_inflight.discard(code)
                    logger.warning("三指数权重后台任务提交失败 %s: %s", code, exc)

    def _compute_convertible_weights(self, code):
        """后台:3 条指数日 K + 7 页官净 → 权重记录(公式与影子逐位相同);任一守门不过只记日志。"""
        try:
            closes = {
                key: convertible_mix.kline_closes(
                    FETCHER.get_qt_daily_kline(qt_code, count=convertible_mix.KLINE_COUNT), qt_code,
                )
                for key, qt_code in convertible_mix.LEGS.items()
            }
            records = FETCHER.get_nav_full(
                code, max_pages=convertible_mix.NAV_PAGES, require_complete=True,
                cache_result=False, skip_cache_read=True,
            )
            record, reason = convertible_mix.build_weights_record(
                records, closes, today=today_bjt(),
                computed_at=_now_bjt().isoformat(timespec="seconds"),
            )
            if record is None:
                logger.warning("三指数权重未更新 %s: %s", code, reason)
                return
            with self._background_lock:
                previous = self._convertible_latest.get(code)
                if not convertible_mix.record_ok(previous) or record["history_end"] >= previous["history_end"]:
                    self._convertible_latest[code] = record
            weights = record["weights"]
            logger.info(
                "三指数权重已更新 %s: 训练至 %s, 中证转债 %.3f / 沪深300 %.3f / 企债 %.3f",
                code, record["history_end"], weights["convertible"], weights["equity"], weights["bond"],
            )
        except Exception as exc:  # noqa: BLE001 — 后台旁路失败只让 canary 退回现行 fit
            logger.warning("三指数权重后台计算异常 %s: %s", code, exc)
        finally:
            with self._background_lock:
                self._convertible_inflight.discard(code)

    def _display_switch_entry(self, code):
        """这只基金在起作用的展示开关(交给候选,或不估);没有、已关掉都返回 None。"""
        switches = self._cycle_display_switch
        if switches is None:
            switches = display_switch.engaged_entries()
        return switches.get(code) if isinstance(code, str) else None

    def _champion_choice(self, code):
        """这只基金打开着展示开关时该用的记账台候选;没开、设成不估、定不出候选都返回 None(沿用现行算法)。"""
        entry = self._display_switch_entry(code)
        if entry is None or not entry.active:
            return None
        choices = self._cycle_display_choices
        if choices is not None and code in choices:
            return choices[code]
        return champion_display.choice_from_entry(code, entry)

    def _note_champion_state(self, code, reason, *, active=False):
        """记账台候选展示本轮是否生效;只在状态变化时记一条 INFO,便于打开开关后只读核。

        ``active`` 且带原因 = 缺腿降级到了跟踪型候选(展示的仍是记账台候选,只是不是开关定出的那一个),
        或者这一轮读不到记账台的记录、沿用槽里上一轮盖下的章(``champion_display.REASON_HELD``)。
        """
        state = reason or "active"
        with self._background_lock:
            if self._champion_state.get(code) == state:
                return
            self._champion_state[code] = state
        if not reason:
            logger.info("记账台候选展示生效 %s", code)
        elif active:
            logger.info("记账台候选展示降级 %s: %s", code, reason)
        else:
            logger.info("记账台候选展示未生效 %s: %s", code, reason)

    def _note_convertible_state(self, code, reason):
        """三指数 canary 本轮是否生效;只在状态变化时记一条 INFO(每轮都判,不刷屏),便于启用后只读核。"""
        state = reason or "active"
        with self._background_lock:
            if self._convertible_state.get(code) == state:
                return
            self._convertible_state[code] = state
        if reason:
            logger.info("三指数 canary 未生效 %s: %s", code, reason)
        else:
            logger.info("三指数 canary 生效 %s", code)

    # 市场卡片展示指数（始终拉取）
    _DISPLAY_QT = {"sh000001", "sz399001", "sz399006", "sh000688", "hkHSI", "usIXIC", "usINX"}

    @classmethod
    def display_quote_plan(cls, codes, cache):
        """完整估值与后台预热共用一次本地开关快照；港美冻结模型由 needed_codes 返回空集。"""
        switches = display_switch.engaged_entries()
        choices = {}
        needed = set()
        for code in codes.intersection(switches):
            entry = switches[code]
            if entry.active:
                choice = champion_display.choice_from_entry(code, entry)
                choices[code] = choice
                if choice is not None:
                    anchor = cache_schema.strategy_of(cache, code).get("anchor")
                    needed.update(qt for qt in champion_display.needed_codes(code, anchor, choice=choice)
                                  if is_valid_anchor(qt))
        if any(cls._convertible_canary_code(code) for code in codes.intersection(convertible_mix.RUNTIME_CODES)):
            needed.update(convertible_mix.LEGS.values())
        return switches, choices, needed

    def _collect_needed_qt_codes(self, fund_list: FundViews, cache):
        """根据持仓策略计算实际需要的行情代码，避免拉取无关指数。

        v1.8.0:额外把影子锚候选 qt 一并塞进报价池(零新增 F10/smartbox,只多塞 set.add 的报价 qt)。
        候选锚误差靠这批报价前向累积 shadow_errors,供「值得切到 X」做 MAE 实证。一次性算好预算内
        的影子映射 stash 到 cycle,estimate_one 复用(避免 per-fund 多次读 anchor_resolve 缓存)。
        """
        needed = set()
        for mk_code in MARKET_PROBES.values():
            needed.add(mk_code)
        needed.update(self._DISPLAY_QT)
        # v1.15.2:展示开关每轮读一次;打开着的基金补订它所选记账台候选要用的行情(锚 + 有权重的因子)。
        self._cycle_display_switch, self._cycle_display_choices, display_qt = self.display_quote_plan(
            funds_schema.view_codes(fund_list), cache)
        needed.update(display_qt)
        for item in fund_list:
            strat = cache_schema.strategy_of(cache, item["code"])
            if hk_mutual.is_mutual(item["code"]) and not hk_mutual.strategy_ready(strat):
                continue        # 没有合格登记参照指数的互认份额不订阅行情，也不落到默认宽基
            if strat.get("algo_id") != "BOND":
                anchor = strat.get("anchor", "sh000300")
                if _core_config.is_valid_anchor(anchor):
                    needed.add(anchor)
        self._cycle_shadow_map = self._collect_shadow_candidates(fund_list, cache)
        for cands in self._cycle_shadow_map.values():
            needed.update(cands)
        return list(needed)

    @staticmethod
    def _collect_shadow_candidates(fund_list, cache):
        '算本轮要前向累积的影子锚候选映射 `{code: [qt, ...]}`(纯读缓存 + curated 常量,零网络)。'
        if not shadow_helper.shadow_enabled():
            return {}
        try:
            applied = {}
            held = set()
            for item in fund_list:
                code = item.get("code")
                strat = cache_schema.strategy_of(cache, code)
                if code and strat.get("algo_id") != "BOND":
                    held.add(code)
                    if strat.get("anchor"):
                        applied[code] = strat["anchor"]
            all_cands = peek_all_shadow_candidates(applied=applied)
            out, budget = {}, 0
            for code in sorted(held):
                # F10 候选去镜像(同指数跨所别名零增益,不占 budget);再并 curated QDII 外盘候选
                # (去重 + 同过镜像闸,v1.9.1:切锚后 curated 条目 == 主锚时白攒冗余样本、白占 budget)。
                cur = applied.get(code)
                f10 = [q for q in (all_cands.get(code) or []) if not _is_mirror(cur, q)]
                cands = f10 + [q for q in qdii_candidates.curated_qdii_candidates(code)
                               if q not in f10 and not _is_mirror(cur, q)]
                # v1.13.6:再并 curated 境内候选,与前两类去重、同过镜像闸,随后同占下方预算。
                for q in domestic_candidates.curated_domestic_candidates(code):
                    if q not in cands and not _is_mirror(cur, q):
                        cands.append(q)
                if not cands:
                    continue
                room = _SHADOW_QT_BUDGET - budget
                if room <= 0:
                    break
                picked = cands[:room]
                out[code] = picked
                budget += len(picked)
            return out
        except Exception as e:  # noqa: BLE001 — 影子旁路绝不能让主估值挂
            logger.debug("影子锚候选收集失败,本轮跳过: %s", e)
            return {}

    # —— v1.8.14 M3-2/M3-3/M5:持仓穿透的后台篮子预备(网络失败只让 challenger 降级)——
    # codex round-1 P2 两条 fold:① 篮子行改走 get_fund_holdings_fresh(披露 24h 缓存 +
    # 行情按 15min TTL 重合并,不再消费 24h 缓存里冻结的首见行情);② 收割改**非阻塞**
    # (done() 才消费,在途留给下一轮,本轮沿用 last-good 行)—— 冷启动/上游慢时主取数
    # 零等待。这同时就是 M5 的正确形态:进程内缓存没法用 cron 进程预热,「预热」= monitor
    # 内后台任务持续保温,失败只降级为当日诊断缺失。
    def _submit_holding_fetches(self, fund_list):
        """给白名单 ∩ 本轮 fund_list 提交后台篮子任务(在途去重 + 每 code 60s 节流 + 失败冷却)。

        网络预算(M3-3)FETCHER 侧已封顶:披露 24h 缓存 + 报价 15min TTL + 单次 ≤70 报价;
        缓存全热时任务只是内存合并,微秒级完成。FC_MODEL_SHADOW=0 → 不提交。
        codex round-3 P2:任务投 _HOLDING_FETCH_POOL 专用小池(不占 GLOBAL_FETCH_POOL
        共享工位,见常量注释);提交点仍在 _fetch_all_data 开头 —— 两池并行,越早越鲜。"""
        with self._background_lock:
            if not shadow_helper.model_shadow_enabled():
                return
            now = time.time()
            for item in fund_list:
                code = item.get("code")
                if code not in _HOLDING_SHADOW_WHITELIST:
                    continue
                if code in self._holding_futures:                 # 在途去重:慢请求不叠加
                    continue
                if now - self._holding_last_submit.get(code, 0.0) < _HOLDING_SUBMIT_INTERVAL:
                    continue
                if now - self._holding_fetch_fail_ts.get(code, 0.0) < _HOLDING_FETCH_FAIL_COOLDOWN:
                    continue
                self._holding_last_submit[code] = now
                self._holding_futures[code] = _HOLDING_FETCH_POOL.submit(FETCHER.get_fund_holdings_fresh, code)

    def _collect_holding_results(self):
        """非阻塞收割:只消费 done() 的后台任务,在途留给下一轮(codex P2:旁路绝不拖主取数)。

        成功 → 更新 _holding_rows(last-good)并清失败冷却;空/异常 → 记冷却戳。
        返回本轮篮子视图(_holding_rows 快照):在途/失败周期沿用最近一次成功行 ——
        底层数据本就是 24h 披露 + 15min 报价节奏,滞后一两轮无损口径。"""
        with self._background_lock:
            # codex P3:运行时关停(FC_MODEL_SHADOW=0)即时生效 —— 只停提交不够,last-good 行
            # 会让 _cycle_holding_map 继续产快照/诊断/pending 携带。这里清在途 + last-good 并返空,
            # 下游(snapshot / FX 需求判定)随视图归空一并熄火,不用重启。
            if not shadow_helper.model_shadow_enabled():
                self._holding_futures.clear()
                self._holding_rows.clear()
                return {}
            now = time.time()
            for code, future in list(self._holding_futures.items()):
                if not future.done():
                    continue
                del self._holding_futures[code]
                try:
                    stocks = (future.result() or {}).get("stocks") or []
                except Exception as e:  # noqa: BLE001 — 只读旁路,任何异常按失败冷却处理
                    logger.debug("前十持仓拉取异常(%s): %s", code, e)
                    stocks = []
                if stocks:
                    self._holding_rows[code] = stocks
                    self._holding_fetch_fail_ts.pop(code, None)
                else:
                    self._holding_fetch_fail_ts[code] = now
            return dict(self._holding_rows)

    def _collect_holding_v2_rows(self):
        """holding_top10_v2 影子的篮子视图(last-good);关停即空。须在 _collect_holding_results 之后调用。

        Review R1 P2-1:v2 不与 raw 共用后台任务 —— ① 非阻塞收割 _HOLDING_V2_FETCH_POOL 里已完成的 v2 任务
        (异常只记 debug、沿用上一份 v2 行);② raw 收割到**新行对象**且该基金没有在途 v2 时,再以这份 raw 行
        为底提交 v2(只补日韩覆盖身份报价)。raw 的提交、收割与交付不等 v2;v2 在途期间不叠加提交,结果
        下一轮生效(报价新鲜度闸另把关)。"""
        with self._background_lock:
            if not shadow_helper.model_shadow_enabled():
                self._holding_v2_futures.clear()
                self._holding_v2_basis.clear()
                self._holding_rows_v2.clear()
                return {}
            for code, future in list(self._holding_v2_futures.items()):
                if not future.done():
                    continue
                del self._holding_v2_futures[code]
                try:
                    rows = future.result()
                except Exception as e:  # noqa: BLE001 — v2 影子旁路失败只让 v2 沿用上一份行
                    logger.debug("holding_top10_v2 篮子行获取失败(%s): %s", code, e)
                    continue
                if isinstance(rows, list) and rows:
                    self._holding_rows_v2[code] = rows
            for code, raw_rows in self._holding_rows.items():
                if code in self._holding_v2_futures or self._holding_v2_basis.get(code) is raw_rows:
                    continue
                self._holding_v2_basis[code] = raw_rows
                self._holding_v2_futures[code] = _HOLDING_V2_FETCH_POOL.submit(
                    _fetch_holding_v2_rows, list(raw_rows),
                )
            return dict(self._holding_rows_v2)

    def _fetch_all_data(self, fund_list: FundViews, cache):
        """两路并行拉取：净值 + 行情都走 GLOBAL_FETCH_POOL。返回 ``(prices, {})``。
        v1.8.14 M3/M5:开头提交持仓穿透后台任务(走 _HOLDING_FETCH_POOL 专用小池,
        不占主池工位 —— codex round-3 P2),末尾**非阻塞**收割(在途不等,详见上方注释)。

        v1.9.45 行情热流:prices 优先从后台 5s 热流的**已发布快照**取
        (`quote_stream.acquire_partial`)—— 命中时这一轮一个行情请求都不发,
        `monitor_price_wait` 这段网络等待整体消失。
        部分覆盖时只补抓 `covered_qt` 中真正缺失的行情代码；完全未命中时走原来的
        inline 真抓。两者都会登记本轮需求，供热流后续计划使用。
        NAV(官净)不在热流里 —— 它是冷任务,自有 5min/24h TTL,继续按原样并发预取。

        v1.16.0:盘中估值(GSZ)的取数链已删除(fundgz 2026-07 下线后提供者恒返回空),本函数只返回 prices。"""
        all_codes = [item["code"] for item in fund_list]
        needed_qt = self._collect_needed_qt_codes(fund_list, cache)
        self._cycle_needed_qt = list(needed_qt)
        self._submit_holding_fetches(fund_list)
        # 写权模式(W4):官方净值由官净流取数、写回并入账,周期不取官净、不写 `actual`。写权模式下官净不按有效期过期、
        # 不随换锚级联清除(`cache_schema.official_writer_owns_actual`),官净流停摆时基金也不会因官净被清而从结果里消失。
        if official_mode.write_mode():
            nav_futures = []
        else:
            nav_futures = [GLOBAL_FETCH_POOL.submit(self._fetch_nav_worker, item["code"], cache) for item in fund_list]
        stream_started = time.perf_counter()
        served = quote_stream.acquire_partial(needed_qt, all_codes)
        prices = None
        prices_future = None
        missing_qt = frozenset()

        if served is None:
            # 热命中/未命中各记一段(静态阶段名):排障时一眼看出这条请求到底自己出没出网。
            stage_timing.record_stage("quote_stream_miss", (time.perf_counter() - stream_started) * 1000)
            prices_future = GLOBAL_FETCH_POOL.submit(FETCHER.get_prices, needed_qt)
        else:
            prices, snapshot_meta, missing_qt = served
            if missing_qt:
                stage_timing.record_stage("quote_stream_partial",
                                          (time.perf_counter() - stream_started) * 1000)
                prices_future = GLOBAL_FETCH_POOL.submit(FETCHER.get_prices, sorted(missing_qt))
            else:
                stage_timing.record_stage("quote_stream_hit",
                                          (time.perf_counter() - stream_started) * 1000)
                quote_stream.note_usage(snapshot_meta)
        latest_acts = {}
        # v1.9.44 第二批:两路并发的**主线程残余等待**分开记 —— future 同时提交、
        # 底层任务真并发,但这两段量的是「主线程在这一行还得再等多久」,由主线程**依次**
        # 进入,实测区间自身顺序发生、彼此不重叠(nav 等完才开始等 prices;
        # 前一段等待期间后面的任务往往已经跑完,于是后一段常常接近 0)。
        # 两段都**嵌在 monitor_fetch_data 之内**,所以内层两段与外层那一段不可相加
        # (见 docs/API.md 的 Server-Timing 契约)。
        # 阶段名恒为字面量:池内 worker 各自的耗时不单独记(那会变成 per-code 动态名)。
        guard_today = today_bjt()
        index = nav_confirm_log.settlement_index()
        self._cycle_nav_index = index
        self._cycle_reference_nav = {}
        with stage_timing.stage("monitor_nav_wait"):
            for future in as_completed(nav_futures):
                # worker 返回 (code, act, source);测试里 monkeypatch 成二元组的旧写法 source 视为不明。
                code, act, *rest = future.result()
                if act:
                    # v1.13.0 阶段 A:写回前过官净日期单调守卫(方案 4.7);放行路径仍是 v1.12.23 D17 的 put_ttl_value。
                    self._apply_official_candidate(cache, code, act, rest[0] if rest else None, guard_today, latest_acts,
                                                   index=index)
                elif (isinstance(cache, _core_config.CacheSnapshot) and code in cache.versions
                      and _cache_actual(cache, code) is None):
                    # 上游没有返回候选，过期分片也只读一次，绝不回填有效期。
                    raw = _cache_actual(_core_config.load_cache_raw_view((code,)), code)
                    if display := self._reference_price(code, index, guard_today, raw):
                        self._cycle_reference_nav[code] = display

        if latest_acts:
            with _current_nav_codes(cache, latest_acts) as current:
                nav_confirm_log.observe_batch({k: v for k, v in latest_acts.items() if k in current})
        self._cycle_holding_map = self._collect_holding_results()
        self._cycle_holding_v2_map = self._collect_holding_v2_rows()
        if prices_future is not None:
            with stage_timing.stage("monitor_price_wait"):
                fetched_prices = prices_future.result()
            if served is None:
                prices = fetched_prices
            else:
                filtered_prices = {
                    code: dict(row)
                    for code, row in (fetched_prices or {}).items()
                    if code in missing_qt and isinstance(row, dict)
                }
                prices.update(filtered_prices)
        if served is None:
            # 冷启动垫底 + 身份登记一次做完:本轮身份恒为 inline(这条请求确实自己出网
            # 抓了行情,`as_of` 就是刚才那一刻;记成 stream 会让「热命中零网络」的证据失真),
            # 而**关键 prices 腿为空时既不垫快照、也不报 healthy** —— `get_prices` 会把
            # `RequestException` 吞成 {},拿这种空结果垫底等于凭空造一份「刚抓过」的假新鲜。
            quote_stream.note_inline_round(prices, needed_qt, all_codes)
        elif prices_future is not None:
            # 混合轮次沿用快照发布时间/序号；同步补抓不能把复用部分洗成 fresh。
            quote_stream.note_usage(quote_stream.mixed_meta(
                snapshot_meta, degraded=bool(missing_qt) and not filtered_prices,
            ))
        return prices

    def settle_codes(self, store, codes, cache, exact_navs, *, prior_orders=None, skip_orders=None,
                     trace=None) -> "SettleOutcome":
        """在缓存分片身份核对与持仓锁下,重读该账户资金表并结算 `codes` 的到期待结算卖出 + 买入(W2)。

        周期 `_try_settle_pending` 与写权官净流共用。锁序:缓存状态文件锁 → `store.lock`;锁内不出网
        (精确净值 `exact_navs` 由调用方在锁外按 `_settle_navs_needed` 取好)。只结算锁内刚读出的可写原件,
        撤掉或改过的订单不会因调用方手里的旧视图复活。`prior_orders`:互认份额在取价前读到的订单队列,
        锁内队列与之不同(期间被更正)的该只延后。保存失败不向调用方传播内存变更。
        `trace`(可选 dict):逐笔记下这次走到哪一步(`ORDER_*`)，中途抛异常、保存失败时已走过的也留着。

        返回 `SettleOutcome`:`status` 为 `SETTLE_OK` / `SETTLE_TABLE_UNAVAILABLE` / `SETTLE_SAVE_FAILED`;
        `deferred` 是本次因分片身份变化或互认队列变化延后的代码;`saved` 表示本次确实写了 funds.json。
        """
        prior_orders = prior_orders or {}

        def mutual_orders(row):
            return (fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS),
                    fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS))

        codes = set(codes)
        with _current_nav_codes(cache, codes) as current, store.lock:
            # v1.12.19(T11 第①组):锁内重读改走加载边界 FundTable,判据只此一次分类。
            # 损坏文件(非 ok)一律不进写入链:不结算、不写盘,与旧实现读到空表的结果相同,
            # 但不再依赖「空表恰好什么也不做」这一隐含前提。
            table = store.load_funds_table()
            if table.status != _core_config.FUNDS_STATUS_OK:
                return SettleOutcome(SETTLE_TABLE_UNAVAILABLE, [], False, False, frozenset(codes), [])
            fund_list_fresh = table.rows
            # writable 是 ok / repaired 行的**原件引用**(不能用 views:repaired 行是浅拷贝,
            # 在拷贝上结算写盘时会丢)。settle 只 mutate 元素、不改列表结构,变更直接反映到
            # fund_list_fresh;下面 save 的仍是完整原件,隔离行原位保留。
            writable = table.writable
            settleable_fresh = [
                row for row in writable if row["code"] in codes and row["code"] in current
                and (row["code"] not in prior_orders or prior_orders[row["code"]] == mutual_orders(row))
            ]
            # 账户里有这只、但本次因分片身份或互认队列变化没进结算的,报给调用方另行重试。
            deferred = frozenset((codes - {row["code"] for row in settleable_fresh})
                                 & {row.get("code") for row in writable})
            # 写权模式在锁内用刚重读的原件标出尚未到重试时间的订单。保留其队列位置与定投顺延依据。
            options = {"skip_ids": skip_orders(settleable_fresh)} if skip_orders else {}
            if trace is not None:
                options["trace"] = trace
            try:
                index = nav_confirm_log.settlement_index(strict=True)
            except nav_confirm_log.LogUnreadable:
                logger.error("净值账本无法复核，保留在途买卖")
                return SettleOutcome(SETTLE_OK, [], False, False, frozenset(codes), writable)
            settleable_fresh, exact_navs, flagged = settlement_inputs(settleable_fresh, cache, exact_navs, index, trace)
            settled_msgs, dirty = self._settle_pending_sells(settleable_fresh, cache, exact_navs, **options)
            # v1.8.5:同一 fresh 列表上接着结算 pending_buys(选价共用 exact_navs);msgs/dirty 合并。
            buy_msgs, buy_dirty = self._settle_pending_buys(settleable_fresh, cache, exact_navs, **options)
            settled_msgs = settled_msgs + buy_msgs
            dirty = dirty or buy_dirty or flagged
            # v0.5.53 hotfix:dirty 涵盖 retry_count / failed_pending / 旧字段迁移等
            # 不产生 settled_msgs 的 mutate。原版只在 settled_msgs 非空时 save,导致
            # retry_count 永远写不进磁盘 → PENDING_*_MAX_RETRY 永远到不了 → 归档失效。
            if settled_msgs or dirty:
                # 写前通知(仍在 funds 锁内):监听者据此核对写前身份,只豁免确由本次产生的改动。
                note_funds_writing()
                try:
                    store.save_funds(fund_list_fresh)
                except Exception as e:
                    logger.error("结算保存失败,撤销内存变更等待下次重试: %s", e)
                    return SettleOutcome(SETTLE_SAVE_FAILED, [], False, False, frozenset(), [])
                # 仍在 funds 锁内:监听者此刻 stat 到的 funds.json 就是刚写的这一版,
                # 中间不可能插进别的写者(外部写者同样要过这把 flock)。
                note_funds_written()
            return SettleOutcome(SETTLE_OK, settled_msgs, bool(dirty), bool(settled_msgs or dirty), deferred, writable)

    def _try_settle_pending(self, fund_list, cache, store):
        """在持仓锁下重新加载并结算待结算卖出 + 买入(v1.8.5)。

        原子性:save_funds 失败时不向调用方传播内存变更(返回空 settled_msgs 且不 merge),
        避免出现"用户看到结算成功但磁盘是旧状态"的撕裂。下次调用会从磁盘重新发现 pending
        并重试结算。
        v1.9.0 多用户:锁/读/写全走该用户数据目录(store.lock 与单用户时代的全局
        FUNDS_LOCK 同为 RLock+flock 语义);v1.10.18 T57 起 store 必传,无 legacy 分支。
        """
        # v1.9.23:结算属**写入链**,caller 传入的是磁盘原始视图,脏行会把整条结算链打挂。
        # 不能整体换成净化视图 —— 保存时必须原样写回脏行,守住「绝不静默删脏行」红线。
        # 故只在遍历/匹配处跳过脏行,save 仍用完整原件。
        # ★ codex R2:判据必须用 addressable_rows(与 sanitizer 同源),不能只 isinstance(dict)。
        #   下游 _settle_pending_sells/_buys 硬读 item["code"](在 try **之外**,缺 code 直接
        #   KeyError 打挂)、且 code 为 list/dict 时进 exact_navs 的 key 会 unhashable。
        #   缺 name 的行**必须继续结算**(只是展示名兜底),故不排除 REASON_BAD_NAME。
        # 写权模式(W4):到期结算归官净流(按到期时刻、新官净与启动补扫逐只调 `settle_codes`),周期不结算、
        # 不预取精确净值,也不做旧字段迁移。
        if official_mode.write_mode():
            return []
        settleable = fund_sanitizer.addressable_rows(fund_list)
        # v1.9.23 codex R3:这道早退闸也得跟结算体同口径 —— 旧写法对「容器非 list」判 truthy,
        # 于是每 5s 都进一次锁 + load_funds + 预取,再在结算体里被 fail-closed 全跳过(纯空转)。
        # 用原语后:容器非 list 视作「这只没有可结算队列」,全员如此就整轮不进锁;
        # 只要还有一只拿得出合法队列,该只照常结算(不会被另一只的脏容器牵连)。
        # legacy 单值这里仍判 truthy,与 _settle_pending_sells 的迁移判据严格对齐 ——
        # 非 dict 的 legacy 值要能进结算体走「迁移 → 条目非 dict → 带 original_type 归档」
        # 这条**可见**路径;若这里改判 dict-only,它会连门都进不了、永远静默留在盘上。
        has_pending = any(
            fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_PENDING_SELLS)[0]
            or item.get("pending_sell")
            or fund_sanitizer.container_entries(item, fund_sanitizer.FIELD_PENDING_BUYS)[0]
            for item in settleable
        )
        if not has_pending:
            index = nav_confirm_log.settlement_index()
            if not any(needs_nav_review(item, index) for item in settleable):
                return []
        # v1.6.16(deep-audit):多日 gap 的精确结算日净值在**锁外**预取,避免把网络 IO
        # 放进 FUNDS_LOCK(与 #4/#5 同口径)。用 caller 的 fund_list 预扫;若 fresh 里有新加的
        # pending 不在预取表内,该笔本轮保留、下轮再结算(与新加 pending 的既有行为一致)。
        # v1.8.5:_prefetch_settle_navs 已同时扫 pending_sells + pending_buys,buy/sell 共用此预取表。
        # 互认同日可按回单重新核对。锁外取价期间该笔如已更正，旧缺日证据和旧单价均不能套用。
        def mutual_orders(row):
            return (fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS),
                    fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS))

        prior_orders = {row["code"]: mutual_orders(row) for row in settleable if hk_mutual.is_mutual(row["code"])}
        exact_navs = self._prefetch_settle_navs(settleable, cache)
        store = require_store(store)
        codes = {row["code"] for row in settleable}
        outcome = self.settle_codes(store, codes, cache, exact_navs, prior_orders=prior_orders)
        if outcome.status != SETTLE_OK:
            return []
        settled_msgs, writable = outcome.messages, outcome.writable
        with store.lock:
            # 同步持仓沿用表的可写原件，冲突行只延后结算，不抹掉期间已提交的交易。
            for fresh in writable:
                # 缺 code 的行无法与内存 item 配对;显式跳过,避免 None == None 误匹配
                # 把一行的结算结果同步到另一行。
                fresh_code = fresh.get("code")
                if not fresh_code:
                    continue
                for item in settleable:
                    if item.get("code") == fresh_code:
                        if "pending_sell" not in fresh and "pending_sells" not in fresh:
                            item.pop("pending_sell", None)
                            item.pop("pending_sells", None)
                        elif "pending_sells" in fresh:
                            # 同步 retry_count 递增后的 pending_sells,内存 fund_list 跟磁盘一致,
                            # 避免下次 monitor 复用陈旧引用看到没递增的 retry_count
                            item["pending_sells"] = fresh["pending_sells"]
                            # v0.5.55 codex P2:_settle_pending_sells 已把 fresh 的 legacy
                            # pending_sell 迁移到 fresh.pending_sells,但 in-memory item
                            # 仍残留 pending_sell。下游 _build_pending_detail 同时读两者
                            # 会把同一笔 sell 双计("待结算 2"显示但实际只有 1 单)。
                            # 同步迁移结果时一并清掉 in-memory legacy 字段。
                            item.pop("pending_sell", None)
                        # v1.8.5:同步 pending_buys —— 已全结算则删字段,否则同步 retry_count 递增后的队列。
                        if "pending_buys" in fresh:
                            item["pending_buys"] = fresh["pending_buys"]
                        else:
                            item.pop("pending_buys", None)
                        # v1.8.5:买入结算会改 fresh 的 shares/cost(加权);同步回内存 item,避免
                        # 本 cycle 内 history(已同步含新买入行)与 shares/cost 不一致。fresh 是
                        # 锁内刚 load 的最新盘,恒 ≥ item 新,同步安全;sell 结算的 cost 抹零同理一并同步。
                        if "shares" in fresh:
                            item["shares"] = fresh["shares"]
                        if "cost" in fresh:
                            item["cost"] = fresh["cost"]
                        if "total_cost" in fresh:
                            item["total_cost"] = fresh["total_cost"]
                        for field in ("cost_review", "nav_review", "nav_checked"):
                            if field in fresh:
                                item[field] = fresh[field]
                            else:
                                item.pop(field, None)
                        if "history" in fresh:
                            item["history"] = fresh["history"]
                        if "failed_pending" in fresh:
                            # v0.5.53 hotfix:同步归档列表,内存路径与磁盘一致
                            # (下次重新 load_funds 也能从磁盘读到)
                            item["failed_pending"] = fresh["failed_pending"]
                        if "failed_pending_buys" in fresh:
                            item["failed_pending_buys"] = fresh["failed_pending_buys"]
                        break
        return settled_msgs

    @staticmethod
    def _overseas_qt_codes():
        """每次访问重新计算,避免类定义时冻结后 INDICES_GLOBAL/ETF 运行时 reload 不生效。

        必须从 IDX_TO_QT 取 qt_code,不能直接用 INDICES_GLOBAL.values():
        INDICES_GLOBAL 用 dotted 形式 (`us.IXIC`,k-line API 必需),IDX_TO_QT 用
        no-dot 形式 (`usIXIC`,实时 prices API 必需)。`_calc_fit_rate` 比对的
        idx_code 来自 IDX_TO_QT,如果这里返 dotted 形式会 NASDAQ/NASDAQ100/SP500/DJI 全部
        漏判 overseas,导致 QDII 当日 NAV 公布时本应贡献 fit_rate 反而被 skip。
        港股 (hkHSI 等) 两种 map 形式一致,不受影响。
        """
        return regions.overseas_qt_codes()

    @staticmethod
    def _portfolio_needs_fx(fund_list, cache):
        """判断本次 monitor 是否有任一基金 strategy 命中 _ANCHOR_CURRENCY。

        四路汇率主源并发抓取，缺失币种另走一次备用源。纯境内持仓可省去整轮等待。
        本函数扫一遍 strategies,只要有任一 anchor 的 idx_code 在 _ANCHOR_CURRENCY
        里就返 True,否则返 False 让调用方 skip FX。BOND 永远不需要 FX 调整(_calc_fx_adjustment
        BOND 分支直接返 (0.0, None)),所以本函数也跳过 BOND。

        INDEX(非 BOND):看 strat.anchor。
        无 strategy / 字段异常时默认 True(保守:宁可多抓也别漏 FX 调整)。
        """
        for item in fund_list:
            # R27-P2#1:`or {}` 挡不住**非 dict 且 truthy** 的 entry(盘上写着字符串时
            # `"junk".get` 直接 AttributeError)。entry_of 结构不合法即降级空 dict,
            # 随后仍由下面的 isinstance 守门走「无 strategy → 保守 True」原语义。
            entry = cache_schema.entry_of(cache, item.get("code"))
            strat = entry.get("strategy")
            if not isinstance(strat, dict):
                # strategy 未初始化 → 走保守:有可能后续是海外基金
                return True
            algo = strat.get("algo_id")
            if algo == "BOND":
                continue
            anchor = strat.get("anchor")
            if anchor and anchor in _ANCHOR_CURRENCY:
                return True
        return False

    def _shadow_needs_fx(self):
        """v1.8.6 step2:本轮影子候选(_cycle_shadow_map)里有外盘候选(命中 _ANCHOR_CURRENCY:
        usIXIC/usINX/...)时也要抓 FX —— 否则 _shadow_snapshot 的外盘 would-be rate 漏掉 FX 分量,
        A/B 实验数据被污染。

        关键:**不能依赖某只无关持仓的主锚偶然带 FX**(A/B 实验期 curated 基金主锚是 CN-ETF、
        不在 _ANCHOR_CURRENCY,_portfolio_needs_fx 扫主锚扫不到,必须本函数补这一刀)。
        v1.9.1 切锚后四只主锚已是 us*(_portfolio_needs_fx 本就会抓 FX)、curated 条目成镜像被
        滤 → 本函数当下多为 no-op,但原则保留给未来「curated 外盘候选 + 主锚非外盘」的组合。
        _cycle_shadow_map 在 _fetch_all_data 阶段已填充(早于 FX 门控);影子关闭 / 无外盘候选 →
        返 False,不引入无谓 FX 抓取。
        """
        for cands in getattr(self, "_cycle_shadow_map", {}).values():
            if any(qt in _ANCHOR_CURRENCY for qt in cands):
                return True
        return False

    def _holding_shadow_needs_fx(self):
        """v1.8.14 M3-1:本轮有持仓穿透篮子(_cycle_holding_map 非空)→ 需要 FX。

        白名单是多腿全球 QDII,篮子几乎必有 US/HK 腿(USDCNH/HKDCNH);按"篮子存在即拉"
        保守判定 —— 宁多拉一次 FX(fetch_fx_rates 四路一把带回 + 60s TTL),也不让外币腿
        因缺汇率全标 missing_fx、coverage 清零白攒一天。篮子为空 / 开关关 → False。"""
        return bool(getattr(self, "_cycle_holding_map", None))

    @staticmethod
    def _next_china_workday_yyyymmdd(date_str):
        """date_str (yyyymmdd) → 下一个非周末日期 (yyyymmdd)。

        v0.5.67:QDII pending key 修偏移用 —— 外盘 idx p_date 反映"美股 T 收盘",
        基金公司发对应 NAV 的"账面日期"是中国工作日 T+1(act.date 来自基金公司账面)。
        不感知中国节假日(国庆/春节):99% 场景外盘工作日 + 中国工作日 weekday +1 即对;
        节假日期间错位的孤儿 pending 槽位会被 _PENDING_ESTIMATES_MAX 兜底清理。
        项目里没有静态节假日日历,为此单独引入依赖性价比不高。
        """
        return regions.next_china_workday_yyyymmdd(date_str)

    def _fit_effective_date(self, strat, nav_date, prices, is_overseas=False,
                            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME):
        """纯拟合路径下 pending_estimates 应使用的 nav_date(代表交易日)。

        本方法是 `_fit_effective_pair` 的 thin wrapper,仅返回最终 effective。
        详细 docstring 见 `_fit_effective_pair`。
        """
        return candidates.fit_effective_date(strat, nav_date, prices, is_overseas,
                                             us_nav_day_mode=us_nav_day_mode)

    def _fit_effective_pair(self, strat, nav_date, prices, is_overseas=False,
                            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME):
        '返回 (final_effective, pre_shift_effective)。'
        return candidates.fit_effective_pair(strat, nav_date, prices, is_overseas,
                                             us_nav_day_mode=us_nav_day_mode)

    def _model_effective_pair(self, code, strat, nav_date, prices, max_price_date, is_overseas):
        """Return the pending key pair represented by the current model estimate.

        The first item is the final pending/effective date; the second is the
        pre-shift fit date used by legacy-slot migration and overseas session evidence.
        Holding selection computes this pair from its incumbent first and may only challenge
        when its basket date equals the final date, avoiding a source/date cycle.
        (v1.16.0:盘中估值 GSZ 已移除,日期只由 fit 的锚报价决定。)
        """
        fit_date, fit_date_pre_shift = self._fit_effective_pair(
            strat,
            nav_date,
            prices,
            is_overseas=is_overseas,
            us_nav_day_mode=nav_alignment.us_nav_day_mode(code),
        )
        return fit_date or max_price_date or today_bjt().strftime("%Y%m%d"), fit_date_pre_shift

    def _calc_fit_rate(self, strat, nav_date, prices):
        """计算拟合涨幅。海外指数用 nav_date > p.date 判断（QDII 净值落后 1 天）。"""
        return candidates.calc_fit_rate(strat, nav_date, prices)

    @staticmethod
    def _fx_pct_for_anchor(idx_code, fx_rates):
        """查 anchor 对应的 FX change_pct(pp 单位),返 (pct, pair) 或 (None, None)。

        - 非 _ANCHOR_CURRENCY 命中(CN-listed ETF / A 股指数)→ (None, None),不调整。
        - 命中但 fx_rates 缺该 pair / pct 非数字 / |pct| > _FX_CHANGE_PCT_CLAMP
          → (None, None),降级到"无 FX 调整"(等价于 v0.5.64 之前行为)。
        - 正常 → (change_pct, pair) 让调用方叠加。
        """
        return candidates.fx_pct_for_anchor(idx_code, fx_rates)

    def _calc_fx_adjustment(self, strat, nav_date, prices, fx_rates):
        """计算应叠加到 _calc_fit_rate 输出上的 FX 总 pp,返 (fx_adj_pp, fx_pair)。

        v0.5.64 P0-1:海外指数 change_pct 是外币口径,QDII 基金 NAV 是 CNY 口径,
        当日 FX 变动会让"指数 ±X%"与"基金 NAV ±X%"持续偏离。本函数与 _calc_fit_rate
        共用 anchor 拓扑,只回答"该叠多少 FX",由调用方在拟合分支显式相加。

        分支契约(与 _calc_fit_rate 同步):
        - INDEX 单 anchor:命中外盘 → 返该 pair pct;CN-listed ETF / A 股 → (0.0, None)。
        - BOND / 无可用指数 / fx_rates 缺数据 → (0.0, None)。

        fx_rates=None / 全空时整路 short-circuit 返 (0.0, None),保留 v0.5.64 之前行为。
        """
        return candidates.calc_fx_adjustment(strat, nav_date, prices, fx_rates)

    # 区域关键字常量(_OVERSEAS_NAME_KEYS/_HK_KEYS/_US_KEYS)已迁至 valuation/regions.py。

    @classmethod
    def _classify_region(cls, name):
        return regions.classify_region(name)

    @staticmethod
    def _anomaly_flag(est_rate, act, est_source, shares):
        return evaluation.anomaly_flag(est_rate, act, est_source, shares)

    @staticmethod
    def _market_status(total_est_rate_pct):
        return evaluation.market_status(total_est_rate_pct)

    @classmethod
    def compute_summary(cls, rows):
        """聚合 hero 数值 + 主导/拖累 + 市场状态。
        不变量：Σ row.daily_est_pnl ≡ summary.total_est_pnl（Decimal 精确相等）。
        rows 调用方需保证含 daily_est_pnl / market_val / region 字段。
        """
        total_est_pnl = _D_ZERO
        total_market_val = _D_ZERO
        domestic_pnl = _D_ZERO
        overseas_pnl = _D_ZERO
        for r in rows:
            pnl = r.get("daily_est_pnl") or _D_ZERO
            mv = r.get("market_val") or _D_ZERO
            total_est_pnl += pnl
            total_market_val += mv
            if r.get("region") == "A":
                domestic_pnl += pnl
            else:
                overseas_pnl += pnl
        if total_market_val > _D_ZERO:
            # v1.10.21 T42:Decimal 比值本身不溢出,但 float(Decimal("1e602")) 静默成 inf,
            # 到 DecimalJSONResponse(allow_nan=False)才炸成 500。非有限 → 与「market_val ≤ 0」
            # 同款兜 0.0 并告警(hero 比率是展示量,不进任何账;Decimal 总额原样保留)。
            total_est_rate = safe_finite(total_est_pnl / total_market_val * _D_HUNDRED)
            if total_est_rate is None:
                logger.warning("compute_summary:total_est_rate 非有限(pnl=%s / mv=%s),按 0.0 兜底",
                               total_est_pnl, total_market_val)
                total_est_rate = 0.0
        else:
            total_est_rate = 0.0
        # abs(domestic) >= abs(overseas) 隐含 overseas==0 才能在 domestic==0 时进此分支,
        # 此前的三元 `if domestic != 0 or overseas == 0 else "海外"` else 不可达,直接简化
        if abs(domestic_pnl) >= abs(overseas_pnl):
            dominant_factor = "A股"
            dominant_pnl = domestic_pnl
            lagging_pnl = overseas_pnl
        else:
            dominant_factor = "海外"
            dominant_pnl = overseas_pnl
            lagging_pnl = domestic_pnl
        return {
            "total_est_pnl": total_est_pnl,
            "total_est_rate": total_est_rate,
            "total_market_val": total_market_val,
            "market_status": cls._market_status(total_est_rate),
            "dominant_factor": dominant_factor,
            "dominant_pnl": dominant_pnl,
            "lagging_pnl": lagging_pnl,
            "domestic_pnl": domestic_pnl,
            "overseas_pnl": overseas_pnl,
        }

    @staticmethod
    def decorate_contribution(rows, total_est_pnl):
        """给每行加 contribution = pnl / total。total≈0 时统一 None（让前端决定降级显示）。"""
        if not total_est_pnl or total_est_pnl == _D_ZERO:
            for r in rows:
                r["contribution"] = None
            return
        for r in rows:
            pnl = r.get("daily_est_pnl") or _D_ZERO
            # v1.10.21 T42:比值超 float 域 → None(与 total 为 0 时同款「算不出贡献」)。
            r["contribution"] = safe_finite(pnl / total_est_pnl)

    def _detect_overseas(self, item, strat, is_overseas_keys):
        return regions.detect_overseas(item, strat, is_overseas_keys)

    @staticmethod
    def _us_has_today_quote(prices, now_us=None):
        """美股今天是不是交易日 —— 复用"指数最新行情日 == 今天 = 交易日"机制,不引入假日历。

        看纳指(usIXIC)/标普(usINX)在 prices 里的最新行情日是否 == 今天美东日历日:
        美股休市(周末 / Memorial Day 等联邦假日 / Good Friday)当天指数不产生新数据,最新
        行情日停在上一交易日 → 判 False。与 _compute_market_times 的 A股 is_trading_day 判定
        同源,自动覆盖所有假日 + 提前收盘日,无需维护硬编码日历。
        返回 True/False;prices 无美股指数数据(冷启动 / 抓取失败)→ None,交调用方降级。
        now_us 可注入(测试用),缺省取实时美东时间。
        """
        now_us = now_us or _us_now_aware()
        today_us_ymd = now_us.strftime("%Y%m%d")
        p = prices or {}
        known = [d for d in ((p.get(c) or {}).get("date") for c in ("usIXIC", "usINX")) if d]
        if not known:
            return None
        return any(d == today_us_ymd for d in known)

    @staticmethod
    def _anchor_traded_today(strat, prices, now_us=None, now_bjt=None):
        """本基金 anchor 市场今天「是否会有交易」—— 用于休市当日收益归零。
        返回 True(今天交易/已交易)/ False(今天整日休市)/ None(尚无法判定,调用方不归零)。

        只有真外盘 anchor(_ANCHOR_CURRENCY:us*/hk*)会因外盘节假日 stale → 需要这层判定;
        CN-listed ETF anchor(追欧洲/油/金/日的 sh513080/sz162411/sh518880/sh513880 等)走 A 股
        日历,这里恒 True,不会被美股休市误杀。

        ★ codex P1:不能把「盘前尚未开盘」当休市。正常交易日北京白天 = 美股盘前,指数最新行情日
          仍停在上一交易日(_us_has_today_quote=False),但那是合法 T+1 估值不能归零 —— 否则**每个**
          正常交易日北京白天都把美股 QDII 错误归零。无静态日历下盘前与整日休市无法区分,故只在
          「已过开盘缓冲时刻(美东 10:00 / 港股 北京 10:00)仍无今日行情」才确判整日休市(返 False);
          盘前(开盘缓冲前)返 None 不归零。开盘后行情一到 _has_today_quote 即 True。
        """
        anchor = (strat or {}).get("anchor", "sh000300")
        if anchor not in _ANCHOR_CURRENCY:
            return True
        if anchor.startswith("us"):
            quote = LiveMonitorEngine._us_has_today_quote(prices, now_us)
            if quote is not False:
                return quote  # True=已有今日行情 / None=无美股指数数据,均不归零
            # 指数停在上一交易日:区分「盘前」与「整日休市」。
            now_us = now_us or _us_now_aware()
            # 周末(美东 周六/日):整日无盘且无即将到来的盘 → 直接 False,不给盘前 grace(codex P2:
            # 否则周六/日 10:00 前 stale 周五行情会被当盘前 None,周末仍显示周五 PnL)。
            if now_us.weekday() >= 5:
                return False
            # 工作日:已过开盘缓冲(美东 10:00 = 开盘 9:30 + 缓冲,避开刚开盘行情未抓到的假阴)仍无今日
            # 行情 → 整日休市(节假日);盘前(缓冲前,北京白天)→ None 不归零(echo 是合法 T+1)。
            return False if now_us.strftime("%H%M") >= "1000" else None
        if anchor.startswith("hk"):
            today_bjt_ymd = (now_bjt.date() if now_bjt else today_bjt()).strftime("%Y%m%d")
            # 开市日有本指数的当日报价，恒指断档不能把这只基金的估值一起归零。
            # 真正休市、日历未覆盖或本指数没有当日报价时，保留原有休市及收盘样本保护。
            if (anchor != "hkHSI" and ((prices or {}).get(anchor) or {}).get("date") == today_bjt_ymd
                    and session_schedule.is_session_day("hk", today_bjt_ymd)):
                return True
            hk_d = ((prices or {}).get("hkHSI") or {}).get("date")
            if hk_d is None:
                return None
            if hk_d == today_bjt_ymd:
                return True
            # 港股按北京日界,开盘 9:30 北京。周末(北京 周六/日)→ 直接 False(同 US,codex P2);
            # 工作日已过 10:00 北京仍无今日行情 → 休市;盘前 → None。
            now_bjt = now_bjt or _bjt_now_aware()
            if now_bjt.weekday() >= 5:
                return False
            return False if now_bjt.strftime("%H%M") >= "1000" else None
        return True

    @staticmethod
    def _us_in_session(now_us=None):
        """与估值列共用美股场次时钟，含半日市；假日另由报价日期判断。"""
        return nav_alignment.us_session_in_progress(now_us or _us_now_aware()) is not None

    @staticmethod
    def _is_overnight_carry_window(us_is_trading, us_in_session, now_bjt=None):
        """海外隔夜冻结窗判定:美股今天交易 且 此刻在美股盘中 且 北京仍在零点前晚间段(hour>=12)。

        美股本地 09:30-16:00 = 北京 21:30/22:30 ~ 次日 04:00/05:00,跨北京零点。
        - 晚间段(北京 21:30~24:00,now_bjt.hour>=12 且美股盘中):这一盘要到次日凌晨才收,
          本质属于"明天"的当日收益 → 命中窗口,海外当日估值冻结回今晨快照(intraday_carry)。
        - 凌晨段(北京 00:00~04:00,hour<12):该盘当日即收 → 不命中,live 路径正常接管
          (即用户要的"当天收益固定在当天,0 点后再显示美股/海外")。
        us_is_trading 由 _us_has_today_quote 从美股指数最新行情日判定(排周末 + 假日);
        us_in_session 由 _us_in_session 判美东是否 09:30~16:00 盘中 —— 加它把窗口收紧到「美股
        实际开盘的晚间」,否则北京下午(美股盘前,hour 已>=12)会让海外基金从今晨快照 replay 一
        整个下午,显示估值/当日 PnL 变 stale(codex 六轮 P2)。任一为假/None → 不冻结、降级 live。
        now_bjt 可注入(测试用)。
        """
        now_bjt = now_bjt or _bjt_now_aware()
        return bool(us_is_trading) and bool(us_in_session) and now_bjt.hour >= 12

    @staticmethod
    def _resolve_official_rate(act, nav_date, is_overseas, max_price_date):
        """返回 (rate, source, published_date)。

        published_date 是该 official rate「真正代表的交易日」(8 位 yyyymmdd),命中时 == nav_date(== act.date);
        非官方分支返回 published_date == "" 让调用方早退。

        只有一条命中路径:**境内**基金的最新官净日已不早于行情日(今天的净值已经公布)。
        海外基金的官净不在这里判为「今日官方」—— 它们的展示走海外回显状态机,配对走 act 与官净窗口的补配。
        (v1.16.0 之前另有两条依赖盘中估值 GSZ 的路径:`nav_date > gsz_jzrq` 与 settled GSZ 当官方;
        fundgz 2026-07 下线后这两条再没有数据,随 GSZ 清理删除。)

        契约:把 act["rate"] 跟 nav_date 配对返回时隐含 act["date"] == nav_date。下面用 `act_date == nav_date`
        显式守门,违反时降级到非官方路径而非静默返回错配对。
        """
        # 显式提出 act_date 作为契约对照(隐含 act.date == nav_date);空 act.date fallback。
        act_date = re.sub(r"\D", "", act.get("date") or "")[:8] or nav_date
        if act_date == nav_date and not is_overseas and max_price_date and nav_date >= max_price_date:
            return act["rate"], "官方", nav_date
        return 0.0, "", ""

    # v1.10.23 假期 FX 保底分层的 fx_mode 编码(设计稿 §4)。独立于 `fx_pair=None`,不可混用。
    FX_MODE_FRESH = "fresh"
    FX_MODE_CLOSE_RECOVERY = "close_recovery"
    FX_MODE_NEUTRAL_REFERENCE = "neutral_reference"


    _FX_FALLBACK_MODES = (FX_MODE_CLOSE_RECOVERY, FX_MODE_NEUTRAL_REFERENCE)
    _FX_LEARNING_BLOCK = {
        FX_MODE_NEUTRAL_REFERENCE: "fx_neutral_reference",
    }

    @staticmethod
    def _slot_has_final_quote(slot, anchor, session_date):
        """只保护同一锚、同一场的收盘证据，净值日相同可能属于不同场。"""
        if anchor.startswith("hk"):
            return slot.get("hk_close") == {"anchor": anchor, "session_date": session_date}
        rec = overseas_sessions.session_records(slot).get(session_date)
        return (isinstance(rec, dict) and rec.get("anchor") == anchor
                and rec.get("phase") == overseas_sessions.PHASE_CLOSED
                and rec.get("final_quote") is True)

    @staticmethod
    def _hk_final_quote(anchor, prices, session_date):
        # 只看刷新时钟不足以证明拿到了收盘行情，提前收市也用交易所日历。
        quote = prices.get(anchor) if isinstance(prices, dict) else None
        return mutual_sessions.close_stamp(quote, "hk", session_date, _now_bjt()) is not None

    @classmethod
    def _session_closed_with_final_quote(cls, anchor, prices, session_date):
        """v1.10.23:该美股场是否「已收盘 **且** anchor 报价是收盘后最终打印」。

        与 `_record_overseas_session` 的 phase 判定同一判据(同读
        `session_schedule.session_close_hhmm` + `nav_alignment.last_closed_us_session`),
        L2/L3 只在此为真时才允许进入 —— 在途场缺 FX 与 v1.10.22 逐位相同(fit 为 None)。
        返回 (closed_and_final: bool, close_hhmm: str)。
        """
        close = fx_quality.us_session_close(session_date)
        if close is None:
            return False, ""
        close_hhmm = close.strftime("%H%M")
        quote = prices.get(anchor) if isinstance(prices, dict) else None
        quote_hhmm = str((quote or {}).get("time") or "")[:4]
        final_quote = len(quote_hhmm) == 4 and quote_hhmm.isdigit() and quote_hhmm >= close_hhmm
        if not final_quote:
            return False, close_hhmm
        now_et = cls._now_us_eastern_from_bjt()
        if nav_alignment.us_session_in_progress(now_et) == session_date:
            return False, close_hhmm
        return nav_alignment.last_closed_us_session(now_et) >= session_date, close_hhmm

    def _model_inputs(self, strat, prices, fx_rates, is_overseas, nav_date, *, code=None,
                      entry=None):
        """fit(+FX) 候选原料的**唯一真源**(v1.8.14)。

        返回 (fit_rate, fx_adj_raw, fx_pair, fx_mode)；真外盘 fit 需要合格 FX 并包含其贡献。
        `fx_mode`(v1.10.23)只在真外盘锚走了保底分层时非 None:
        `close_recovery`(L2,用收盘前 ≤7500 s 的那笔 FX)/ `neutral_reference`(L3,FX 因子 1.0)。
        L1 正常路径与非真外盘锚恒 None —— 调用方据此打学习闸与参考态标签。
        _resolve_estimated_rate 与 _candidate_snapshot 此前各写一遍(fit→FX 叠加),镜像单边改动会让
        候选误差相对主估值系统性错位且无告警 —— 抽成单一方法结构性杜绝。仍经 self._ leaf
        wrapper 取数,保 patch.object leaf mock 兼容。
        - fit_rate 为 None 时 fx_adj_raw 归零(FX 只叠在可用的 fit 上)。
        (v1.16.0:盘中估值 GSZ 这条原料已移除,只剩 fit。)
        """


        result = self._single_market_inputs(strat, prices, fx_rates, is_overseas, nav_date, code=code, entry=entry)
        anchor = strat.get("anchor")
        if (hk_mutual.is_mutual(code) and hk_mutual.strategy_ready(strat)
                and (regions.is_real_hk_anchor(anchor) or _core_config.is_domestic_qt(anchor))):
            rate, fx, pair, mode = result
            rate, fx = mutual_sessions.daytime_rate(entry, strat, prices.get(anchor), rate, fx, _now_bjt())
            if rate is None:
                return None, 0.0, None, None
            return rate, fx, pair, mode
        return result

    def _single_market_inputs(self, strat, prices, fx_rates, is_overseas, nav_date, *, code=None, entry=None):
        """单场原始估值。互认白天市场的跨假日合并在上层统一进行。"""
        fit_rate = self._calc_fit_rate(strat, nav_date, prices)
        if fit_rate is not None:
            fit_rate = safe_finite(fit_rate)
        if strat.get("fx_hedged") is True:
            # 人民币对冲份额：指数涨跌就是人民币口径的近似，不叠加汇率，也不因缺汇率拒发。
            # 对冲成本等残差留给误差校正去学，不在这里假设完全没有汇率影响。
            return fit_rate, 0.0, None, None
        fx_adj_raw, fx_pair = self._calc_fx_adjustment(strat, nav_date, prices, fx_rates)
        fx_mode = None
        _anchor = strat.get("anchor")
        # 多场已冻结的参考值即使收到合格的迟到收盘价也不能改成单场汇率。
        # 其余场次先读实时或冻结配对，缺失时再按同一收盘时刻尝试回补。
        frozen = (_anchor in _ANCHOR_CURRENCY
                  and self._l1_frozen(strat, _anchor, prices, nav_date, is_overseas, entry, code=code))
        if _anchor in _ANCHOR_CURRENCY and (fx_pair is None or frozen):
            # 真外盘价格是外币口径；缺少同 session 的新鲜汇率不能作为人民币候选入样。
            # v1.10.23 假期 FX 保底分层(设计稿 §4):该场**已收盘且报价是最终打印**时,
            # 在 L1 失败后依次尝试 L2(收盘前 ≤7500 s 的那笔 FX)与 L3(FX 因子 1.0 的参考值);
            # 两层都只对真外盘 us 锚生效,在途场 / 非最终报价仍与 v1.10.22 逐位相同(fit=None)。
            fx_mode = self._fx_fallback_mode_and_adj(
                strat, _anchor, prices, nav_date, is_overseas, entry, code=code,
                frozen=frozen, now=(fx_rates or {}).get("_fx_now"))
            if fx_mode is None:
                # v1.12.8:冻结时入口条件与 `_l1_frozen` 同源(`_fallback_session`),这里理论
                # 不可达;万一不可达也保留本轮 L1 值 —— 绝不因冻结把估值置空。
                if not frozen or fx_pair is None:
                    fit_rate = None
            elif fx_mode[0] == self.FX_MODE_CLOSE_RECOVERY:
                fx_adj_raw, fx_pair, fx_mode = fx_mode[1], fx_mode[2], self.FX_MODE_CLOSE_RECOVERY
            else:
                # L3:只保留指数变动,FX 因子 1.0(占位假设),不透出 fx_pair(没有实际叠加的 FX)。
                fx_adj_raw, fx_pair, fx_mode = 0.0, None, self.FX_MODE_NEUTRAL_REFERENCE
        if fit_rate is None:
            fx_adj_raw, fx_pair, fx_mode = 0.0, None, None
        elif fx_adj_raw:
            fit_rate = safe_finite(fit_rate + fx_adj_raw)   # T42:FX 叠加后再核一次(fx pct 也可能非有限)
            if fit_rate is None:
                fx_adj_raw, fx_pair, fx_mode = 0.0, None, None
        return fit_rate, fx_adj_raw, fx_pair, fx_mode

    def _fx_fallback_mode_and_adj(self, strat, anchor, prices, nav_date, is_overseas, entry,
                                  *, code=None, frozen=False, now=None):
        """v1.10.23 L2/L3 判定(设计稿 §4)。返回 None(不保底)/ (mode, fx_adj, fx_pair)。

        进入条件(全部满足):开关 `FC_FX_FALLBACK` 开、真外盘 us 锚、隔夜市场、该场
        **已收盘且 anchor 报价是最终打印**。满足后 L2 优先(`candidates.close_recovery_fx`
        命中即用那笔 FX 的 change_pct),否则 L3(FX 因子 1.0 的参考值)。
        判定顺序 L1 → L2 → L3 由调用方保证(本方法只在 L1 已失败、或 v1.12.8 冻结拒收 L1 时
        被调用);入口条件见 `_fallback_session`。
        """
        ctx = self._fallback_session(strat, anchor, prices, nav_date, is_overseas, code=code)
        if ctx is None:
            return None
        _target, session_date, close_hhmm = ctx
        if frozen:
            return self.FX_MODE_NEUTRAL_REFERENCE, 0.0, None
        rec = candidates.close_recovery_fx(entry, anchor, session_date, now=now, close_hhmm=close_hhmm)
        if rec is not None:
            self._cycle_fx_recovery_meta[(code, session_date)] = rec
            return self.FX_MODE_CLOSE_RECOVERY, rec["change_pct"], rec["pair"]
        return self.FX_MODE_NEUTRAL_REFERENCE, 0.0, None

    def _fallback_session(self, strat, anchor, prices, nav_date, is_overseas, *, code=None):
        """L2/L3 入口条件单一真源(v1.12.8 从 `_fx_fallback_mode_and_adj` 抽出,行为不变)。

        开关 `FC_FX_FALLBACK` 开、隔夜市场、真外盘 us 锚、合法场次日、该场**已收盘且 anchor
        报价是最终打印** → 返回 (target, session_date, close_hhmm);任一不满足 → None。
        target = 该场映射的净值日(pending 槽 key),session_date = anchor 报价日(pre-shift),
        与 `_record_overseas_session` 同一把尺。`_l1_frozen` 复用它,保证「冻结 ⇒ 保底可达」。
        """
        if not shadow_helper.fx_fallback_enabled():
            return None
        if not (is_overseas and overseas_sessions.is_real_us_anchor(anchor)):
            return None
        target, session_date = self._fit_effective_pair(
            strat, nav_date, prices, is_overseas=is_overseas,
            us_nav_day_mode=nav_alignment.us_nav_day_mode(code),
        )
        if not (isinstance(session_date, str) and len(session_date) == 8 and session_date.isdigit()):
            return None
        closed_final, close_hhmm = self._session_closed_with_final_quote(anchor, prices, session_date)
        if not closed_final:
            return None
        return target, session_date, close_hhmm

    def _l1_frozen(self, strat, anchor, prices, nav_date, is_overseas, entry, *, code=None):
        """v1.12.8:本轮是否须对该场拒收 L1 汇率、冻结在 L3(只读 entry,不改任何状态)。

        全部满足才为真:`_fallback_session` 非 None;该场所在目标槽里已有
        `record_is_frozen_reference` 的记录;目标是多场目标(`multi_session_gate` ==
        "multi_session_target",范围 B)。代理锚、hk 锚、开关关闭、在途 / 非最终报价、
        首次写入、单场目标(含冬令时平常日)一律 False。
        """
        ctx = self._fallback_session(strat, anchor, prices, nav_date, is_overseas, code=code)
        if ctx is None:
            return False
        target, session_date, _close_hhmm = ctx
        pending = entry.get("pending_estimates") if isinstance(entry, dict) else None
        slot = pending.get(target) if isinstance(pending, dict) else None
        if not overseas_sessions.record_is_frozen_reference(
                overseas_sessions.session_records(slot).get(session_date)):
            return False
        return (overseas_sessions.multi_session_gate(target, nav_alignment.us_nav_day_mode(code))
                == "multi_session_target")

    def _effective_deviation(self, code, cache):
        'fit_mae 有效真源。'
        entry = cache.get(code, {}) or {}
        return evaluation.effective_deviation(entry.get("deviation"), entry.get("candidate_errors"))

    def _resolve_estimated_rate(self, code, strat, cache, prices, bond_avg, is_overseas, nav_date, act, fx_rates=None):
        """估值优先级解算。返回 (est_rate, est_source, fx_adjustment_pp, fx_pair, fx_mode)。

        阶梯:拟合(锚指数涨跌,真外盘锚叠汇率)→ 债基均值 → 回显最近一次官方涨幅。
        `fx_mode`(v1.10.23)非 None 表示该 fit 走了假期 FX 保底分层(L2 `close_recovery` /
        L3 `neutral_reference`);仅当最终中选来源是拟合时才透出,均值 / 官方分支恒 None ——
        参考态标签与学习闸都以它为唯一判据。

        v0.5.64 P0-1:海外指数 anchor 命中 _ANCHOR_CURRENCY 时,在 fit_rate 上叠加 FX change_pct。
        缺合格汇率时真外盘 fit 暂不可用;所有模型均不可用时回显官方值。
        返回的 fx_adjustment_pp 是「最终计入 est_rate 的 FX 净 pp」,前端可直接读取展示。
        (v1.16.0:此前排在拟合前面的「实时 / 混合 / 实时(降级)」三档依赖盘中估值 GSZ,已随其移除。)
        """
        # 候选原料走 _model_inputs 单一真源(与 _candidate_snapshot 同源,v1.8.14)。
        fit_rate, fx_adj_raw, fx_pair, fx_mode = self._model_inputs(
            strat, prices, fx_rates, is_overseas, nav_date, code=code,
            entry=(cache or {}).get(code) if isinstance(cache, dict) else None)
        fx_adjustment_pp = 0.0
        # 债券均值兜底的**可用性**判定:_compute_bond_averages 抓取失败时该 code 根本不进
        # bond_avg 表。旧写法 `bond_avg.get(code, 0.0)` 把「没抓到」呈现成 est_rate=0.0 +
        # est_source="均值",前端渲染成「今日 0.00%(均值)」——与真实平盘不可区分。改成先取
        # 值、再把可用性写进分支条件:取不到就自然落到末尾官方分支(echo act.rate,口径诚实);
        # 合法的 0.0 仍走「均值」(0.0 is not None 为真),不误伤真平盘。
        bond_rate = bond_avg.get(code) if bond_avg else None
        if fit_rate is not None:
            est_rate, est_source = fit_rate, "拟合"
            if fx_adj_raw:
                fx_adjustment_pp = fx_adj_raw
        elif strat["algo_id"] == "BOND" and bond_rate is not None:
            est_rate, est_source = bond_rate, "均值"
        else:
            est_rate, est_source = act["rate"], "官方"
        # T42:阶梯出口再守一次 —— 均值 / 官方 rate 任一非有限都不能成为 est_rate。
        # 官方 rate 非有限属 D 批(act.rate 守门)的范围,这里只保证展示链不崩:退回 0.0 + 官方标签。
        if safe_finite(est_rate) is None:
            logger.warning("基金 %s 估值 %s 非有限(%r),按官方 0.0 兜底", code, est_source, est_rate)
            fallback_official = safe_finite(act.get("rate")) if isinstance(act, dict) else None
            est_rate, est_source = (fallback_official if fallback_official is not None else 0.0), "官方"
            fx_adjustment_pp, fx_pair, fx_mode = 0.0, None, None
        # v1.10.23:fx_mode 只在最终中选来源确实用到 fit 时才成立 —— 均值 / 官方分支里 fit 根本
        # 没进 est_rate,保底层不该给它们打参考态标签或学习闸。
        if est_source != "拟合":
            fx_mode = None
        if is_overseas and est_source not in ("官方", "均值"):
            est_source += "(海外)"
        # 未实际叠到 est_rate 上的 fx 分支不透出 fx_pair(避免前端误展示)。
        if fx_adjustment_pp == 0.0:
            fx_pair = None
        return est_rate, est_source, fx_adjustment_pp, fx_pair, fx_mode

    def _candidate_snapshot(self, strat, prices, fx_rates, is_overseas, nav_date, *,
                            code=None, entry=None):
        """候选快照:返回 (rates, fx_map)。

        rates  = {"fit": rate}(raw 涨幅 %,不可用为 None)。
        fx_map = {method: (fx_pp, fx_pair)} —— 每候选实际计入自身 rate 的 FX 净 pp(+pair)。

        估值时把候选 raw 涨幅快照进 pending,盘后随主配对逐候选入 candidate_errors。候选原料与
        _resolve_estimated_rate 共用 _model_inputs 单一真源,数值口径与 resolve 必然一致;
        本函数只出快照、不做 est_source 选择。
        (v1.16.0:gsz / hybrid 两个候选依赖盘中估值 GSZ,已随其移除,基础候选只剩 fit。)
        """
        # 候选原料走 _model_inputs 单一真源(与 _resolve_estimated_rate 同源,v1.8.14)。
        fit_rate, fx_adj_raw, fx_pair, _fx_mode = self._model_inputs(
            strat, prices, fx_rates, is_overseas, nav_date, code=code, entry=entry)
        rates = {"fit": fit_rate}
        fx_map = {"fit": (fx_adj_raw, fx_pair)}
        # v1.10.23:fit 候选自身的保底层(与中选来源无关)。§6 的 270023 规则要改记 fit 候选
        # 为场样本时,需要知道**那条候选**的 fx_mode / fx_pp / fx_pair,而不是中选源的。
        # 键名带前缀,不与基础候选名撞(消费方都按 method 名 .get)。
        fx_map["_fit_fx_mode"] = _fx_mode
        return rates, fx_map

    def _shadow_snapshot(self, code, nav_date, prices, fx_rates):
        """影子锚候选快照:返回 {qt: would-be fit 涨幅 %}(raw,不可用候选跳过)。

        对本轮该基金的影子候选锚(_cycle_shadow_map)逐个按 fit 拓扑算 would-be 涨幅 —— 与主估值
        **同口径**:`calc_fit_rate` + `calc_fx_adjustment`。
        - v1.8.0 domestic 候选(F10 近义指数):calc_fx_adjustment 返 0 → 无 FX,行为不变。
        - v1.8.6 step2 外盘候选(curated QDII,命中 _ANCHOR_CURRENCY:usIXIC/usINX):把 USD/CNY FX
          烤进 would-be rate,才能和 RMB 官净配对 —— 与主路径纯拟合海外
          `fit_rate = calc_fit_rate + fx_adj_raw`(_resolve_estimated_rate)逐位对齐,A/B 才公平。
        报价缺该 qt(预算外 / fetch 失败)或日期未对齐 → calc_fit_rate 返 None → 跳过。影子是只读旁路,
        任何异常吞掉返 {}(绝不影响主估值)。"""
        cands = getattr(self, "_cycle_shadow_map", {}).get(code)
        if not cands:
            return {}
        out = {}
        for qt in cands:
            try:
                cand_strat = {"algo_id": "INDEX", "anchor": qt}
                rate = candidates.calc_fit_rate(cand_strat, nav_date, prices)
                if rate is not None:
                    # 外盘候选叠 FX(与主路径同口径);域内候选 calc_fx_adjustment 返 0.0,rate 不变。
                    fx_adj, _fx_pair = candidates.calc_fx_adjustment(cand_strat, nav_date, prices, fx_rates)
                    if qt in _ANCHOR_CURRENCY and _fx_pair is None:
                        # 影子指数用自己的报价日和收盘时间，不能借主锚终值或 L3 参考。
                        quote = prices[qt]
                        saved = (candidates.confirmed_us_recovery(fx_rates, quote.get("date"), quote.get("time"))
                                 if regions.is_real_us_anchor(qt) else None)
                        rate = rate + saved["change_pct"] if saved else None
                    elif fx_adj:
                        rate = rate + fx_adj
            except Exception:  # noqa: BLE001 — 单候选锚算错不拖累其它候选 / 主估值
                rate = None
            if rate is not None:
                out[qt] = rate
        return out

    def _holding_top10_snapshot(self, code, fx_rates):
        """v1.8.14 M3-2:白名单基金的 holding_top10 影子快照(纯函数,零网络)。

        输入是 _fetch_all_data 预备的 _cycle_holding_map(前十持仓行,M1 已带 A/HK/US 的
        market/currency/change_pct/quote_date 字段);build_holding_top10_candidate 负责
        markz 保守公式、乘性 FX、coverage 守门、basket_nav_date 会计日(US 腿 +1 中国工作日,
        与 QDII fit pending key 同约定)。非白名单 / 本轮无篮子 / 异常 → {}，主路径保留 incumbent。"""
        rows = getattr(self, "_cycle_holding_map", {}).get(code)
        if not rows:
            return {}
        try:
            # v1.8.16:US 腿会计日按本基金净值适用日模式映射；v1.11.0 起默认 same。
            return holding_basket.build_holding_top10_candidate(
                rows, fx_rates=fx_rates,
                us_nav_day_mode=nav_alignment.us_nav_day_mode(code),
            )
        except Exception as e:  # noqa: BLE001 — challenger 失败只降级回 incumbent
            logger.debug("holding_top10 快照计算失败(%s): %s", code, e)
            return {}

    def _holding_v2_snapshot(self, code, fx_rates, target_nav_date):
        """2026-10 holding_top10_v2 影子快照(纯函数,零网络)。

        行来自 _cycle_holding_v2_map(raw 行 + 日韩覆盖身份报价,独立 v2 池产出),目标净值日 =
        本轮 pending 槽 key。无行 / 异常 → {}。只供诊断与 pending.model_shadow 的 v2 键,raw 的
        快照、主选择、terminal_selection、证据账本一律不读它。"""
        rows = getattr(self, "_cycle_holding_v2_map", {}).get(code)
        if not rows:
            return {}
        try:
            return holding_basket.build_holding_top10_v2_candidate(
                rows, target_nav_date=target_nav_date, fx_rates=fx_rates,
                us_nav_day_mode=nav_alignment.us_nav_day_mode(code),
            )
        except Exception as e:  # noqa: BLE001 — 影子失败只让本轮无 v2 诊断
            logger.debug("holding_top10_v2 快照计算失败(%s): %s", code, e)
            return {}

    @staticmethod
    def _record_holding_v2_diag(entry, snap):
        """holding_top10_v2 自己的诊断子键与 last_basket_fingerprint(不读 raw 的指纹)。

        披露篮子指纹变化时只清 v2 的样本表与各 pending 槽里的 v2 快照 —— raw 由
        _record_holding_shadow_diag 按它自己的指纹处理。v2 维护独立指纹,回滚期间旧代码只更新 raw
        诊断时,重新部署后 v2 仍能识别换仓;配对与评估另按「行指纹 == 当前 v2 指纹」过滤。"""
        model = holding_basket.V2_MODEL_NAME
        previous_diag = entry.get("model_shadow_diag")
        previous_model_diag = (
            previous_diag.get(model) if isinstance(previous_diag, dict) else None
        )
        previous_fingerprint = (
            str(
                previous_model_diag.get("last_basket_fingerprint")
                or previous_model_diag.get("basket_fingerprint")
                or ""
            ).strip()
            if isinstance(previous_model_diag, dict) else ""
        )
        fingerprint = str(snap.get("basket_fingerprint") or "").strip()
        if previous_fingerprint and fingerprint and previous_fingerprint != fingerprint:
            tables = entry.get("model_shadow_errors")
            if isinstance(tables, dict):
                tables.pop(model, None)
                if not tables:
                    entry.pop("model_shadow_errors", None)
            pending = entry.get("pending_estimates")
            if isinstance(pending, dict):
                for slot in pending.values():
                    model_shadow = slot.get("model_shadow") if isinstance(slot, dict) else None
                    if isinstance(model_shadow, dict):
                        model_shadow.pop(model, None)
                        if not model_shadow:
                            slot.pop("model_shadow", None)
            logger.info("holding_top10_v2 披露篮子变化:清理 v2 样本并重新积累")
        missing: dict = {}
        for m in snap.get("missing_quotes") or []:
            reason = (m or {}).get("reason") or "unknown"
            missing[reason] = missing.get(reason, 0) + 1
        merged_diag = dict(previous_diag) if isinstance(previous_diag, dict) else {}
        merged_diag[model] = {
            "date": today_bjt().strftime("%Y%m%d"),
            "eligible": bool(snap.get("eligible")),
            "formula_version": snap.get("formula_version") or "",
            "target_nav_date": snap.get("target_nav_date") or "",
            "basket_nav_date": snap.get("basket_nav_date") or "",
            "mixed_nowcast_rate": snap.get("mixed_nowcast_rate"),
            "accounting_nav_dates": list(snap.get("accounting_nav_dates") or []),
            "basket_fingerprint": fingerprint,
            "last_basket_fingerprint": fingerprint or previous_fingerprint,
            "quote_coverage_ratio": snap.get("quote_coverage_ratio"),
            "fresh_quote_coverage_ratio": snap.get("fresh_quote_coverage_ratio"),
            "quote_refresh_oldest_ts": snap.get("quote_refresh_oldest_ts"),
            "nav_covered_pct": snap.get("nav_covered_pct"),
            "disclosed_nav_pct": snap.get("disclosed_nav_pct"),
            "holiday_zero_markets": list(snap.get("holiday_zero_markets") or []),
            "fx_neutral_markets": list(snap.get("fx_neutral_markets") or []),
            "diagnostics": list(snap.get("diagnostics") or []),
            "missing": missing,
        }
        entry["model_shadow_diag"] = merged_diag

    @staticmethod
    def _anchor_iopv_capture(entry, strat, prices, target_date, is_overseas):
        """2026-10 anchor_iopv 影子:推进一轮 IOPV 状态机,返回本轮可入槽的收盘截面快照或 None。

        只在 FC_MODEL_SHADOW 与 FC_IOPV_SHADOW 同开、基金 is_overseas=False、主锚在策展白名单
        (`anchor_iopv.ANCHOR_WHITELIST`)时运行;零网络(锚报价已在本轮 prices 里)。状态(盘中
        ref_nav / 最近一次截面结果)存 `model_shadow_diag['anchor_iopv']`,只在变化时写回,
        不在每轮刷新时间戳。纯旁路:不影响候选、择源、展示、证据账本与 T20。
        """
        if (
            is_overseas
            or not shadow_helper.model_shadow_enabled()
            or not shadow_helper.iopv_shadow_enabled()
        ):
            return None
        anchor = strat.get("anchor") if isinstance(strat, dict) else None
        if anchor not in anchor_iopv.ANCHOR_WHITELIST:
            return None
        quote = prices.get(anchor) if isinstance(prices, dict) else None
        if not isinstance(quote, dict):
            return None
        now = _now_bjt()
        diag = entry.get("model_shadow_diag")
        prev_state = diag.get(anchor_iopv.MODEL_NAME) if isinstance(diag, dict) else None
        new_state, snap = anchor_iopv.capture_step(
            prev_state, anchor=anchor, quote=quote, target_date=target_date,
            now_date=now.strftime("%Y%m%d"), now_hhmm=now.strftime("%H%M"),
            captured_at=now.strftime("%Y-%m-%d %H:%M"),
        )
        if new_state != prev_state:
            merged = dict(diag) if isinstance(diag, dict) else {}
            merged[anchor_iopv.MODEL_NAME] = new_state
            entry["model_shadow_diag"] = merged
        return snap

    @staticmethod
    def _record_holding_shadow_diag(entry, snap):
        """Write diagnostics and invalidate holding evidence after a basket change.

        回答「今天为什么没攒到样本」:eligible / coverage / basket_nav_date / diagnostics +
        missing 按 reason 聚合计数(不存 top10 明细行,cache 不背)。与 model_shadow_errors
        (配对样本表)分离。现有无 fingerprint 的 v2 样本仅首次 grandfather；一旦已经记录
        过 fingerprint 且披露篮子发生变化，只清 holding 分支及其 pending/carry，不动基础候选。
        """
        model = snap.get("model") or holding_basket.MODEL_NAME
        previous_diag = entry.get("model_shadow_diag")
        previous_model_diag = (
            previous_diag.get(model) if isinstance(previous_diag, dict) else None
        )
        previous_fingerprint = (
            str(
                previous_model_diag.get("last_basket_fingerprint")
                or previous_model_diag.get("basket_fingerprint")
                or ""
            ).strip()
            if isinstance(previous_model_diag, dict) else ""
        )
        fingerprint = str(snap.get("basket_fingerprint") or "").strip()
        if previous_fingerprint and fingerprint and previous_fingerprint != fingerprint:
            tables = entry.get("model_shadow_errors")
            if isinstance(tables, dict):
                tables.pop(model, None)
                if not tables:
                    entry.pop("model_shadow_errors", None)
            pending = entry.get("pending_estimates")
            if isinstance(pending, dict):
                for slot in pending.values():
                    if not isinstance(slot, dict):
                        continue
                    model_shadow = slot.get("model_shadow")
                    if isinstance(model_shadow, dict):
                        model_shadow.pop(model, None)
                        if not model_shadow:
                            slot.pop("model_shadow", None)
            carry = entry.get("intraday_carry")
            if isinstance(carry, dict) and str(carry.get("est_source") or "").startswith("持仓穿透"):
                entry.pop("intraday_carry", None)
            logger.info("holding_top10 披露篮子变化:清理旧公式样本并重新积累")
        # intraday_pnl_snapshot 是用户私有字段，而 model_shadow_diag 是全局字段。不能只在
        # “首个用户发现 old→new”时清一次：后续用户 overlay 进来的旧快照也要逐次与当前篮子
        # 校验。carry 同样必须绑定当前公式/篮子；旧版本缺 metadata 或本轮空指纹都拒绝沿用。
        for field in ("intraday_pnl_snapshot", "intraday_carry"):
            state = entry.get(field)
            if isinstance(state, dict) and str(state.get("est_source") or "").startswith("持仓穿透"):
                state_fingerprint = str(state.get("basket_fingerprint") or "").strip()
                if (
                    not fingerprint
                    or state_fingerprint != fingerprint
                    or state.get("formula_version") != holding_basket.FORMULA_VERSION
                ):
                    entry.pop(field, None)
        missing: dict = {}
        for m in snap.get("missing_quotes") or []:
            reason = (m or {}).get("reason") or "unknown"
            missing[reason] = missing.get(reason, 0) + 1
        # 2026-10:按 model 合并写 —— 只替换本 model 子键,其它影子模型(v2 / anchor_iopv)的
        # 诊断子键保留;本子键内容与旧整键覆盖写逐字相同。
        merged_diag = dict(previous_diag) if isinstance(previous_diag, dict) else {}
        merged_diag[model] = {
            "date": today_bjt().strftime("%Y%m%d"),
            "eligible": bool(snap.get("eligible")),
            "formula_version": snap.get("formula_version") or "",
            "basket_nav_date": snap.get("basket_nav_date") or "",
            "mixed_nowcast_rate": snap.get("mixed_nowcast_rate"),
            "accounting_nav_dates": list(snap.get("accounting_nav_dates") or []),
            "basket_fingerprint": fingerprint,
            # 空 fingerprint 表示本轮披露行无法形成有效组成，不能抹掉上一份已知篮子；
            # 否则 A→空→B 会丢失 A，B 到来时无法识别换仓并清旧证据。
            "last_basket_fingerprint": fingerprint or previous_fingerprint,
            "quote_coverage_ratio": snap.get("quote_coverage_ratio"),
            "fresh_quote_coverage_ratio": snap.get("fresh_quote_coverage_ratio"),
            "quote_refresh_oldest_ts": snap.get("quote_refresh_oldest_ts"),
            "nav_covered_pct": snap.get("nav_covered_pct"),
            "disclosed_nav_pct": snap.get("disclosed_nav_pct"),
            "diagnostics": list(snap.get("diagnostics") or []),
            "missing": missing,
        }
        entry["model_shadow_diag"] = merged_diag

    @staticmethod
    def _selectable_holding_rate(code, snap, expected_date, fx_rates):
        """Return a finite live holding rate when every main-selection gate passes."""
        if (
            not _holding_main_selection_enabled(code)
            or not isinstance(snap, dict)
            or not snap.get("eligible")
            or snap.get("formula_version") != holding_basket.FORMULA_VERSION
            or snap.get("basket_nav_date") != expected_date
            or not str(snap.get("basket_fingerprint") or "").strip()
        ):
            return None
        rate = safe_finite(snap.get("rate"))
        coverage = safe_finite(snap.get("quote_coverage_ratio"))
        if rate is None or coverage is None:
            return None
        if (
            coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
            or not _holding_snapshot_quotes_are_fresh(snap)
        ):
            return None
        # coverage 允许部分持仓腿缺报价，但已经拿到本币行情的外币腿若缺 FX，不能仅因
        # 其未进入 sleeves 就绕过下面的汇率闸并成为主候选。观测旁路仍保留该快照积累诊断。
        missing_quotes = snap.get("missing_quotes")
        if isinstance(missing_quotes, list) and any(
            isinstance(row, dict) and row.get("reason") == "missing_fx"
            for row in missing_quotes
        ):
            return None
        if holding_basket.us_fx_issue(snap, fx_rates):
            return None
        # 美元已按实际采用的一笔校验幅度和场次，回补时实时币对可以缺席。
        hk = (snap.get("sleeves") or {}).get("HK")
        if isinstance(hk, dict) and hk.get("quote_count"):
            info = fx_rates.get("HKDCNH") if isinstance(fx_rates, dict) else None
            fx_change = safe_finite(info.get("change_pct")) if isinstance(info, dict) else None
            if fx_change is None or abs(fx_change) > _FX_CHANGE_PCT_CLAMP:
                return None
        return rate

    @staticmethod
    def _holding_session_families(snap):
        """Return market families represented by a holding snapshot."""
        sleeves = snap.get("sleeves") if isinstance(snap, dict) else None
        markets = set(sleeves) if isinstance(sleeves, dict) else set()
        return {
            {"CN": "cn", "HK": "hk", "US": "us"}.get(market, "unknown")
            for market in markets
        }

    def _terminal_holding_selection(
        self, code, target_date, source, snap, *, display_source="", amp_beta=None,
        bias_exception_used=False,
    ):
        """Build provenance for a valid, session-closed holding selection.

        This metadata belongs to the target NAV slot only.  It does not alter the UI's
        carry/effective-date rules; it prevents a later, lower-information monitor cycle
        from relabelling the already captured closing candidate as fit.
        """
        is_amp = str(display_source or "").startswith("持仓穿透·校准")
        code_allowed = (
            code in _HOLDING_AMP_RUNTIME_CODES
            and shadow_helper.holding_amp_canary_enabled(code)
            and (
                not bias_exception_used
                or shadow_helper.holding_amp_bias_exception_enabled(code)
            )
            if is_amp
            else code in _HOLDING_CANDIDATE_MIN_SAMPLES
        )
        amp_beta_f = safe_finite(amp_beta) if is_amp else None
        if (
            not code_allowed
            or not str(source or "").startswith("持仓穿透")
            or not isinstance(snap, dict)
            or snap.get("formula_version") != holding_basket.FORMULA_VERSION
            or snap.get("basket_nav_date") != target_date
            or (is_amp and amp_beta_f is None)
        ):
            return None
        fingerprint = str(snap.get("basket_fingerprint") or "").strip()
        if not fingerprint:
            return None
        phase = self._replay_capture_phase(
            code, target_date, self._holding_session_families(snap),
        )
        if phase != evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED:
            return None
        terminal = {
            "candidate": holding_basket.MODEL_NAME,
            "target_nav_date": target_date,
            "source": source,
            "capture_phase": phase,
            "formula_version": holding_basket.FORMULA_VERSION,
            "basket_fingerprint": fingerprint,
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if is_amp:
            terminal.update({
                "display_source": display_source,
                "display_candidate": holding_basket.AMP_MODEL_NAME,
                "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                "display_beta": round(amp_beta_f, 6),
                "display_bias_exception_used": bool(bias_exception_used),
            })
        return terminal

    @staticmethod
    def _terminal_holding_slot_allowed(entry, code, target_date, slot):
        """Whether a persisted target-day terminal holding slot may block downgrade."""
        if not isinstance(slot, dict):
            return False
        terminal = slot.get(_HOLDING_TERMINAL_KEY)
        if not isinstance(terminal, dict):
            return False
        if (
            terminal.get("candidate") != holding_basket.MODEL_NAME
            or terminal.get("target_nav_date") != target_date
            or terminal.get("capture_phase") != evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
        ):
            return False
        terminal_source = str(terminal.get("source") or "")
        if not terminal_source.startswith("持仓穿透"):
            return False
        state = {
            "est_source": terminal_source,
            "display_source": terminal.get("display_source") or slot.get("display_source"),
            "formula_version": terminal.get("formula_version"),
            "basket_fingerprint": terminal.get("basket_fingerprint"),
            "display_candidate": terminal.get("display_candidate"),
            "display_formula_version": terminal.get("display_formula_version"),
            "display_beta": terminal.get("display_beta"),
            "display_bias_exception_used": terminal.get(
                "display_bias_exception_used", False,
            ),
        }
        return _holding_runtime_state_allowed(entry, state, code)

    @staticmethod
    def _replay_session_family(anchor, algo_id=""):
        """Quote identity → market family used only to decide capture completion."""
        code = str(anchor or "").strip()
        if code.startswith("us"):
            return "us"
        if code.startswith("hk"):
            return "hk"
        # BOND/FOF may intentionally have no quote anchor.  They still settle on the CN
        # accounting calendar; labelling them unknown would overstate independent blocks
        # when the 0A report is combined with ordinary domestic funds.
        if str(algo_id or "").upper() in {"BOND", "FOF"}:
            return "cn"
        if code.startswith(("sh", "sz", "bj")):
            return "cn"
        return "unknown"

    @staticmethod
    def _replay_capture_phase(code, target_nav_date, families, *, now=None):
        """Classify a prediction as closed-session evidence or an in-flight experiment.

        This is an evidence label, not a runtime gate.  In particular quote wall-clock age
        is intentionally absent: the main replay phase is defined by market session and
        target accounting date.  A multi-market basket is closed only when every contributing
        family is closed for that target date.
        """
        target = re.sub(r"\D", "", str(target_nav_date or ""))[:8]
        if len(target) != 8:
            return evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
        family_set = {f for f in families if f in {"cn", "hk", "us"}}
        if not family_set:
            return evidence_ledger.CAPTURE_PHASE_IN_PROGRESS

        now_utc = now or _bjt_now_aware().astimezone(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_bjt = now_utc.astimezone(timezone(timedelta(hours=8)))
        bjt_today = now_bjt.strftime("%Y%m%d")
        if (
            "cn" in family_set
            and target == bjt_today
            and now_bjt.strftime("%H%M") < session_schedule.session_close_hhmm("cn", bjt_today)
        ):
            return evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
        if (
            "hk" in family_set
            and target == bjt_today
            and now_bjt.strftime("%H%M") < session_schedule.session_close_hhmm("hk", bjt_today)
        ):
            return evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
        if "us" in family_set:
            from zoneinfo import ZoneInfo

            now_us = now_utc.astimezone(ZoneInfo("America/New_York"))
            us_session_date = now_us.strftime("%Y%m%d")
            current_target = nav_alignment.us_session_nav_date(
                us_session_date, nav_alignment.us_nav_day_mode(code),
            )
            # Before the regular close the current session is not final, including pre-market.
            # Published half-days use their explicit 13:00 close; uncovered dates keep the
            # regular 16:00 fallback so stale calendars only delay evidence, never leak it.
            if (
                target == current_target
                and now_us.strftime("%H%M")
                < session_schedule.session_close_hhmm("us", us_session_date)
            ):
                return evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
        return evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED

    @staticmethod
    def _holding_replay_gate_reasons(code, snap, target_date, fx_rates):
        """Explain current holding eligibility without changing the existing numeric gate."""
        reasons = []
        if not shadow_helper.model_shadow_enabled():
            reasons.append("model_shadow_disabled")
        if not shadow_helper.holding_candidate_enabled():
            reasons.append("holding_candidate_disabled")
        if code not in _HOLDING_CANDIDATE_MIN_SAMPLES:
            reasons.append("not_runtime_candidate")
        if not isinstance(snap, dict) or not snap:
            return reasons + ["snapshot_missing"]
        if snap.get("formula_version") != holding_basket.FORMULA_VERSION:
            reasons.append("formula_version_mismatch")
        if not snap.get("eligible"):
            reasons.append("snapshot_ineligible")
        if snap.get("basket_nav_date") != target_date:
            reasons.append("session_or_nav_date_mismatch")
        if not str(snap.get("basket_fingerprint") or "").strip():
            reasons.append("basket_fingerprint_missing")
        coverage = safe_finite(snap.get("quote_coverage_ratio"))
        if coverage is None or coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO:
            reasons.append("coverage_below_threshold")
        fresh_coverage = safe_finite(snap.get("fresh_quote_coverage_ratio"))
        if (
            fresh_coverage is None
            or fresh_coverage < holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
        ):
            # Data completeness remains fail-closed in 0A.  Do not hide it inside the
            # wall-clock diagnostic that replay is deliberately allowed to relax.
            reasons.append("fresh_coverage_below_threshold")
        oldest_refresh = safe_finite(snap.get("quote_refresh_oldest_ts"))
        quote_age = time.time() - oldest_refresh if oldest_refresh is not None else None
        if (
            quote_age is None
            or not (-60 <= quote_age <= _HOLDING_CANDIDATE_QUOTE_MAX_AGE)
        ):
            # Diagnostic of the *current* rule only.  0A may replay session freshness separately.
            reasons.append("runtime_wall_clock_freshness_failed")
        missing_quotes = snap.get("missing_quotes")
        if isinstance(missing_quotes, list) and any(
            isinstance(row, dict) and row.get("reason") == "missing_fx"
            for row in missing_quotes
        ):
            reasons.append("missing_fx")
        us_issue = holding_basket.us_fx_issue(snap, fx_rates)
        if us_issue and us_issue not in reasons:
            reasons.append(us_issue)
        sleeves = snap.get("sleeves") if isinstance(snap.get("sleeves"), dict) else {}
        for market, pair in (("US", "USDCNH"), ("HK", "HKDCNH")):
            if market == "US" and not us_issue:
                continue  # 已核对实际折算证据，不能再用当前实时价否决回补。
            sleeve = sleeves.get(market)
            if not isinstance(sleeve, dict) or not sleeve.get("quote_count"):
                continue
            info = fx_rates.get(pair) if isinstance(fx_rates, dict) else None
            fx_change = safe_finite(info.get("change_pct")) if isinstance(info, dict) else None
            if fx_change is None:
                reasons.append(f"{pair.lower()}_missing")
            elif abs(fx_change) > _FX_CHANGE_PCT_CLAMP:
                reasons.append(f"{pair.lower()}_out_of_range")
        return reasons

    def _replay_producer_diagnostics(self):
        diagnostics = getattr(self, "_cycle_replay_producer_diagnostics", None)
        if not isinstance(diagnostics, dict):
            diagnostics = {
                "attempted": 0,
                "accepted": 0,
                "discarded": 0,
                "discard_reasons": {},
            }
            self._cycle_replay_producer_diagnostics = diagnostics
        return diagnostics

    @staticmethod
    def _replay_observation_attempt_count(candidate_rates, shadow_rates, model_shadow_snap):
        candidate_count = sum(
            1
            for method in registry.base_methods()
            if isinstance(candidate_rates, dict) and candidate_rates.get(method) is not None
        )
        shadow_count = len(shadow_rates) if isinstance(shadow_rates, dict) else 0
        # v1.12.8:两者同缺的 holding 快照与 None 基础候选一样不算尝试(整目标早退的计数同口径)。
        holding_count = int(_holding_snapshot_has_estimate(model_shadow_snap))
        return candidate_count + shadow_count + holding_count

    def _record_replay_observation_discard(self, reasons, *, count=1):
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            return
        diagnostics = self._replay_producer_diagnostics()
        diagnostics["attempted"] += count
        diagnostics["discarded"] += count
        reason_counts = diagnostics["discard_reasons"]
        bounded_reasons = {
            reason for reason in reasons
            if reason in evidence_ledger.PRODUCER_DISCARD_REASONS
        } or {"observation_rejected_unknown"}
        for reason in sorted(bounded_reasons):
            reason_counts[reason] = reason_counts.get(reason, 0) + count

    def _append_replay_observation(self, sink, *, code, **observation):
        row, reasons = evidence_ledger.make_observation_with_reasons(
            code=code,
            **observation,
        )
        if row is None:
            self._record_replay_observation_discard(reasons)
            return False
        diagnostics = self._replay_producer_diagnostics()
        diagnostics["attempted"] += 1
        diagnostics["accepted"] += 1
        sink.append((code, row))
        return True

    @staticmethod
    def _multi_session_gate_reasons(code, name, target_nav_date, anchor=None):
        """海外分场累计(方案 §6)学习链闸:目标净值日可能场次 ≥2 → `multi_session_target`;
        其中含 NYSE 休市表未覆盖年份的候选 → `session_calendar_unknown`;≤1 场(含未覆盖年份的
        单候选常规日)在中国映射已证实时照常学习。中国日历未知时全部隔夜市场基金(含代理锚)
        返回 `session_calendar_unknown`;非隔夜市场返回空。

        B 批:隔夜身份走 `overnight_identity.classify(name, anchor, code)` 三档 —— 真 us 锚 /
        显式美股净值适用日配置(017730 等代理锚基金)不因展示名称删掉关键字而漏出闸;欧洲 /
        全球 / 原油仍靠名称白名单(保护面不缩);海外锚 + 纯境内名 = 身份不可证实 → 保守阻止
        学习并透出 `overnight_identity_unverified`(§4.3);其余白天市场返回空。

        v1.12.6:白天市场里只有港股真外盘锚(`regions.is_real_hk_anchor`)另判 —— A 股连休
        期间港股照常开市,节后首个净值日官净含多场,而槽里只有最新一场;判据见
        `overseas_sessions.hk_multi_session_gate`。CN 上市港股 ETF 代理锚不受影响。"""
        # v1.15.3(11-10 审查 P2):学习闸管的是全体账户共享的误差样本,身份按权威产品名判,
        # 不跟着某个账户改过的展示名走(没有正式资料时退回展示名,与旧行为相同)。
        if hk_mutual.is_mutual(code):
            market = ("hk" if regions.is_real_hk_anchor(anchor) else
                      "mean" if anchor == mutual_sessions.MEAN else
                      "cn" if _core_config.is_domestic_qt(anchor) else None)
            if market:
                reason = mutual_sessions.learning_gate(target_nav_date, market)
                return (reason,) if reason else ()
        identity = overnight_identity.classify(product_names.identity_name(code, name), anchor, code)
        if identity == overnight_identity.DAYTIME:
            if regions.is_real_hk_anchor(anchor):
                reason = overseas_sessions.hk_multi_session_gate(target_nav_date)
                return (reason,) if reason else ()
            return ()
        if identity == overnight_identity.UNVERIFIED:
            return (overnight_identity.REASON_UNVERIFIED,)
        reason = overseas_sessions.multi_session_gate(
            target_nav_date, nav_alignment.us_nav_day_mode(code),
        )
        return (reason,) if reason else ()

    @staticmethod
    def _hk_multi_session_note(anchor, target_nav_date, *, code=None):
        """港股真外盘锚的目标净值日与学习闸同判据(A 股连休后首日)时返回可信度说明,否则 None。

        模型估值只含最新一场港股,官净含休市期间多场累计。
        (v1.16.0 之前「实时」来源例外不提示——盘中估值 GSZ 是否已含多场无从证实;该来源已随 GSZ 移除。)
        """
        # 互认按共同开市日复利，缺场时根本不会发拟合值。单场模型的说明和降级不适用。
        if hk_mutual.is_mutual(code) or not regions.is_real_hk_anchor(anchor):
            return None
        if overseas_sessions.hk_multi_session_gate(target_nav_date) != "multi_session_target":
            return None
        return _HK_MULTI_SESSION_REASON

    def _collect_replay_observations(
        self,
        *,
        code,
        entry,
        strat,
        name="",
        market_group="",
        target_date,
        candidate_rates,
        shadow_rates,
        model_shadow_snap,
        selected_method,
        holding_candidate_rate,
        prices,
        fx_rates,
        fx_mode=None,
    ):
        """Append zero-IO candidate observations to the current monitor-cycle buffer."""
        sink = getattr(self, "_cycle_replay_observations", None)
        if not isinstance(sink, list):
            return
        observation_attempts = self._replay_observation_attempt_count(
            candidate_rates, shadow_rates, model_shadow_snap,
        )
        compact_target = re.sub(r"\D", "", str(target_date or ""))[:8]
        if len(compact_target) != 8:
            self._record_replay_observation_discard(
                ("target_nav_date_invalid",), count=observation_attempts,
            )
            return
        known = getattr(self, "_cycle_known_official_dates", {})
        known_for_code = set(known.get(code, ())) if isinstance(known, dict) else set()
        # The NAV endpoint may reveal a new official after the cycle-start freeze but before
        # estimate_one reaches this collector.  Deferring its pairing by one flush is not
        # enough: the prediction itself was then captured with the outcome already in memory.
        # Re-check the current per-fund entry at capture time and reject that target outright.
        capture_known = evidence_ledger.known_official_dates({code: entry}).get(code, ())
        known_for_code.update(capture_known)
        target_dash = f"{compact_target[:4]}-{compact_target[4:6]}-{compact_target[6:8]}"
        if target_dash in known_for_code:
            # Prediction was not genuinely pre-outcome; never let it enter the sidecar.
            self._record_replay_observation_discard(
                ("official_already_known",), count=observation_attempts,
            )
            return

        anchor = strat.get("anchor") if isinstance(strat, dict) else ""
        fund_labels = [name] if isinstance(name, str) and name.strip() else []
        if market_group == "海外":
            fund_labels.append("QDII")
        target_market = evidence_ledger.target_market_contract_for(
            code,
            strategy=strat,
            fund_labels=fund_labels,
        )
        target_family = target_market["session_family"]
        base_quote_family = self._replay_session_family(
            anchor,
            strat.get("algo_id") if isinstance(strat, dict) else "",
        )
        base_phase = self._replay_capture_phase(code, compact_target, {base_quote_family})
        target_alignment_mode = evidence_ledger.alignment_mode_for(code, target_family)
        anchor_needs_fx = anchor in _ANCHOR_CURRENCY and strat.get("fx_hedged") is not True
        # 海外分场累计(方案 §6):多场 / 场次未知的目标净值日不作单场训练样本 —— 观测保留
        # 供诊断,但 eligible=False 并写明原因(与 evaluation 配对侧同一判据)。
        session_gate_reasons = tuple(
            self._multi_session_gate_reasons(code, name, compact_target, anchor=anchor),
        )

        def replay_fx_ok(qt, estimate, *, mode=None):
            # 美股单场回补仅在候选值、终值、所属净值日和实际留价一致时可作回放证据。
            if regions.is_real_us_anchor(qt):
                quote = prices.get(qt) or {}
                session = quote.get("date")
                if not session or mode == self.FX_MODE_NEUTRAL_REFERENCE:
                    return False
                if mode != self.FX_MODE_CLOSE_RECOVERY and candidates.fx_pct_for_anchor(
                    qt, fx_rates, session_date=session, anchor_change_pct=quote.get("change_pct"),
                )[1]:
                    return True
                if mode not in (None, self.FX_MODE_CLOSE_RECOVERY) or not shadow_helper.fx_fallback_enabled():
                    return False
                saved = candidates.confirmed_us_recovery(fx_rates, session, quote.get("time"))
                index = safe_finite(quote.get("change_pct"))
                value = safe_finite(estimate)
                return bool(saved and index is not None and value is not None
                            and candidates.quote_is_live(quote)
                            and nav_alignment.us_session_nav_date(session, nav_alignment.us_nav_day_mode(code)) == compact_target
                            and round(index + saved["change_pct"], 4) == round(value, 4))
            info = fx_rates.get(_ANCHOR_CURRENCY[qt]) if isinstance(fx_rates, dict) else None
            return fx_quality.fx_change(info) is not None

        # 合格 L2 与普通误差表一致，L3 只留诊断。
        fx_fallback_mode = fx_mode if fx_mode in (
            self.FX_MODE_CLOSE_RECOVERY, self.FX_MODE_NEUTRAL_REFERENCE) else ""
        for method in registry.base_methods():
            estimate = candidate_rates.get(method) if isinstance(candidate_rates, dict) else None
            if estimate is None:
                continue
            fx_ok = True
            fx_mode_reasons = ()
            if anchor_needs_fx:
                fx_ok = replay_fx_ok(anchor, estimate, mode=fx_mode)
                if fx_fallback_mode and not fx_ok:
                    fx_mode_reasons = (f"fx_mode:{fx_fallback_mode}",)
            self._append_replay_observation(
                sink,
                code=code,
                candidate=method,
                formula_version=_CANDIDATE_FORMULA_VERSIONS[method],
                candidate_identity=f"anchor:{anchor}" if anchor else "",
                alignment_mode=target_alignment_mode,
                basket_fingerprint="none",
                source_fingerprint=f"anchor:{anchor}:runtime_quote" if anchor else "",
                target_nav_date=compact_target,
                estimate=estimate,
                capture_phase=base_phase,
                session_family=target_family,
                eligible=(fx_ok and not session_gate_reasons and not fx_mode_reasons),
                gate_reasons=(
                    (() if fx_ok else ("fx_unavailable_or_out_of_range",))
                    + session_gate_reasons + fx_mode_reasons
                ),
                pipeline_health={"fx_ok": fx_ok, "session_aligned": True},
                selected=(selected_method == method),
                display_policy_version=_DISPLAY_POLICY_VERSION,
            )

        for qt, estimate in (shadow_rates.items() if isinstance(shadow_rates, dict) else ()):
            quote_family = self._replay_session_family(qt)
            aligned = True
            if quote_family == "us":
                session_date = str((prices.get(qt) or {}).get("date") or "")[:8]
                aligned = (
                    nav_alignment.us_session_nav_date(
                        session_date, nav_alignment.us_nav_day_mode(code),
                    ) == compact_target
                )
            fx_ok = qt not in _ANCHOR_CURRENCY or replay_fx_ok(qt, estimate)
            shadow_reasons = []
            if not aligned:
                shadow_reasons.append("session_or_nav_date_mismatch")
            if not fx_ok:
                # calc_fx_adjustment intentionally degrades to zero FX at runtime.  That is
                # not comparable RMB evidence, so the output-only replay ledger fails closed.
                shadow_reasons.append("fx_unavailable_or_out_of_range")
            shadow_reasons.extend(session_gate_reasons)
            self._append_replay_observation(
                sink,
                code=code,
                candidate=f"shadow:{qt}",
                formula_version=_SHADOW_ERRORS_FORMULA_VERSION,
                candidate_identity=f"anchor:{qt}",
                alignment_mode=target_alignment_mode,
                basket_fingerprint="none",
                source_fingerprint=f"anchor:{qt}:runtime_quote",
                target_nav_date=compact_target,
                estimate=estimate,
                capture_phase=self._replay_capture_phase(
                    code, compact_target, {quote_family},
                ),
                session_family=target_family,
                eligible=(aligned and fx_ok and not session_gate_reasons),
                gate_reasons=shadow_reasons,
                pipeline_health={"session_aligned": aligned, "fx_ok": fx_ok},
                selected=False,
                display_policy_version=_DISPLAY_POLICY_VERSION,
            )


        if _holding_snapshot_has_estimate(model_shadow_snap):
            sleeves = model_shadow_snap.get("sleeves")
            markets = set(sleeves) if isinstance(sleeves, dict) else set()
            families = {
                {"CN": "cn", "HK": "hk", "US": "us"}.get(market, "unknown")
                for market in markets
            }
            phase = self._replay_capture_phase(code, compact_target, families)
            # Mixed nowcast is retained as in-progress evidence.  It may pair with a later
            # official for the separate experiment, but 0A primary replay rejects this phase.
            holding_estimate = model_shadow_snap.get("rate")
            # v1.12.8:只在 rate **缺失**(None)时退回 mixed;rate 在但非有限是坏数,不能被
            # 一个有效的 mixed 掩盖 —— 照常送校验记 estimate_non_finite 硬拒绝。
            if holding_estimate is None:
                holding_estimate = model_shadow_snap.get("mixed_nowcast_rate")
                phase = evidence_ledger.CAPTURE_PHASE_IN_PROGRESS
            reasons = self._holding_replay_gate_reasons(
                code, model_shadow_snap, compact_target, fx_rates,
            )
            reasons = list(reasons) + list(session_gate_reasons)
            holding_fx_ok = not any(reason in {
                "missing_fx", "usdcnh_missing", "usdcnh_out_of_range", "usdcnh_session_mismatch",
                "hkdcnh_missing", "hkdcnh_out_of_range",
            } for reason in reasons)
            missing_counts = {}
            for item in model_shadow_snap.get("missing_quotes") or []:
                if not isinstance(item, dict):
                    continue
                reason = str(item.get("reason") or "unknown")[:60]
                missing_counts[reason] = missing_counts.get(reason, 0) + 1
            self._append_replay_observation(
                sink,
                code=code,
                candidate=holding_basket.MODEL_NAME,
                formula_version=holding_basket.FORMULA_VERSION,
                candidate_identity=(
                    f"basket:{model_shadow_snap.get('basket_fingerprint')}"
                    if model_shadow_snap.get("basket_fingerprint") else ""
                ),
                alignment_mode=evidence_ledger.holding_alignment_mode_for(code),
                basket_fingerprint=model_shadow_snap.get("basket_fingerprint"),
                source_fingerprint=(
                    f"holding_disclosure:{model_shadow_snap.get('basket_fingerprint')}"
                    if model_shadow_snap.get("basket_fingerprint") else ""
                ),
                target_nav_date=compact_target,
                estimate=holding_estimate,
                capture_phase=phase,
                session_family=target_family,
                eligible=(holding_candidate_rate is not None and holding_fx_ok and not session_gate_reasons),
                gate_reasons=reasons,
                pipeline_health={
                    "quote_coverage_ratio": model_shadow_snap.get("quote_coverage_ratio"),
                    "fresh_quote_coverage_ratio": model_shadow_snap.get("fresh_quote_coverage_ratio"),
                    "quote_age_seconds": evidence_ledger.quote_age_seconds(model_shadow_snap),
                    "nav_covered_pct": model_shadow_snap.get("nav_covered_pct"),
                    "disclosed_nav_pct": model_shadow_snap.get("disclosed_nav_pct"),
                    "basket_nav_date": model_shadow_snap.get("basket_nav_date"),
                    "basket_fingerprint": model_shadow_snap.get("basket_fingerprint"),
                    "accounting_nav_dates": model_shadow_snap.get("accounting_nav_dates"),
                    "diagnostics": model_shadow_snap.get("diagnostics"),
                    "missing_reasons": missing_counts,
                    "freshness_gate_passed": _holding_snapshot_quotes_are_fresh(model_shadow_snap),
                    "session_aligned": model_shadow_snap.get("basket_nav_date") == compact_target,
                    "fx_ok": holding_fx_ok,
                },
                selected=(selected_method == holding_basket.MODEL_NAME),
                display_policy_version=_DISPLAY_POLICY_VERSION,
            )

    @staticmethod
    def _recent_candidate_mae(errors):
        """某候选近窗口实测 MAE(pp),样本不足返回 None。委托 evaluation.recent_candidate_mae。"""
        return evaluation.recent_candidate_mae(errors)

    @staticmethod
    def _now_us_eastern_from_bjt():
        """本轮北京钟(`_now_bjt`,测试可注入 naive 值)换算成美东 aware datetime。"""
        from zoneinfo import ZoneInfo

        now = _now_bjt()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone(timedelta(hours=8)))
        return now.astimezone(ZoneInfo("America/New_York"))

    @classmethod
    def _record_overseas_session(cls, *, code, name, strat, is_overseas, prev_slot, new_slot,
                                 est_trading_date, session_date, est_rate_raw, est_source,
                                 candidate_versions, fx_adjustment_pp, fx_pair, prices,
                                 updated_at, fx_mode=None, fx_recovery_meta=None,
                                 candidate_rates=None, entry=None, engine=None):
        """海外按净值日分场记录(docs/LOGIC.md §十.11)。

        整槽替换前先把旧槽已有的场次记录搬到新槽(历史已收盘场冻结、当前场只更新自己;
        v1.12.8 起槽级 `fx_recovery` 一并搬运),再判断本轮是否构成一条真实场次:
        - 只有**隔夜市场 + 真外盘 us 锚**且调用方给出已对齐的美东 session 日时才记录
          (`fit_date_pre_shift` = anchor 报价日);CN 上市 ETF 代理锚不制造美股场次(§7);
        - 场次日按当前 per-fund 映射必须落到本槽 key,否则不写(不静默拼接错日记录);
        - phase:该场仍在途 → inflight;钟已过收盘 **且 anchor 报价时刻 ≥ 该场收盘时刻**(报价自己
          证明是收盘后的最终打印,实测 qt 美股指数收盘后停在 17:05 / 17:15 ET)→ closed;钟已过
          收盘但报价还是盘中时刻(monitor 停跑期间留下的旧盘中样本)→ 仍记 inflight,累计侧按
          「缺最终行情」处理,绝不凭「现在收盘了」把旧样本升级成最终值(Review P1-1);
          报价日晚于钟(不可能)→ 不写;
        - `compoundable` 只给 fit(单场增量);持仓穿透中选时仍记录场次但标不可复利。
        返回写入的 session_date,未写返回 None。
        """
        if isinstance(prev_slot, dict) and overseas_sessions.SESSIONS_KEY in prev_slot:
            for key in (overseas_sessions.SESSIONS_KEY, overseas_sessions.SESSIONS_VERSION_KEY,
                        overseas_sessions.SLOT_NAV_DAY_MODE_KEY,
                        overseas_sessions.SLOT_SESSION_FAMILY_KEY):
                if key in prev_slot:
                    new_slot[key] = prev_slot[key]


            if isinstance(prev_slot.get("fx_recovery"), dict):
                new_slot["fx_recovery"] = prev_slot["fx_recovery"]
        anchor = strat.get("anchor") if isinstance(strat, dict) else None
        # B 批:隔夜身份结构证据优先(真 us 锚改名后仍能记场次);真 us 锚合取不变,代理锚照旧不记。
        if not (is_overseas and regions.is_overnight_target(name, anchor, code)
                and overseas_sessions.is_real_us_anchor(anchor)):
            return None
        if not (isinstance(session_date, str) and len(session_date) == 8 and session_date.isdigit()):
            return None
        close = fx_quality.us_session_close(session_date)
        if close is None:
            return None
        mode = nav_alignment.us_nav_day_mode(code)
        if nav_alignment.us_session_nav_date(session_date, mode) != est_trading_date:
            return None
        raw = safe_finite(est_rate_raw)
        if raw is None:
            return None
        now_et = cls._now_us_eastern_from_bjt()
        quote = prices.get(anchor) if isinstance(prices, dict) else None
        quote_hhmm = str((quote or {}).get("time") or "")[:4]
        close_hhmm = close.strftime("%H%M")
        final_quote = len(quote_hhmm) == 4 and quote_hhmm.isdigit() and quote_hhmm >= close_hhmm
        if nav_alignment.us_session_in_progress(now_et) == session_date:
            phase = overseas_sessions.PHASE_INFLIGHT
        elif nav_alignment.last_closed_us_session(now_et) >= session_date:
            phase = overseas_sessions.PHASE_CLOSED if final_quote else overseas_sessions.PHASE_INFLIGHT
        else:
            return None
        method = _SOURCE_TO_METHOD.get(str(est_source or "").removesuffix("(海外)"), "")
        versions = candidate_versions if isinstance(candidate_versions, dict) else {}
        fx_pp = safe_finite(fx_adjustment_pp)
        fallback_on = shadow_helper.fx_fallback_enabled()
        # §6 270023 规则(v1.10.23):多场目标下,中选来源不可复利(holding_top10 等)而本轮
        # fit 候选存在 → 改记 **fit 候选**为该场样本。单场目标不变(既有行为一字不动):
        # 多场目标里记一条不可复利样本,整段累计会被 source_incompatible 判死、全假期留空;
        # fit 逐场增量恰恰是唯一能复利的口径,记它才能让这只基金也吃到保底分层。
        fit_rate_candidate = (candidate_rates or {}).get("fit") if isinstance(candidate_rates, dict) else None
        if (fallback_on and method not in overseas_sessions.COMPOUNDABLE_METHODS
                and safe_finite(fit_rate_candidate) is not None
                and overseas_sessions.multi_session_gate(est_trading_date, mode)
                == "multi_session_target"):
            raw = round(safe_finite(fit_rate_candidate), 4)
            method = "fit"
            est_source = "拟合(海外)"
            fx_pp = safe_finite((fx_recovery_meta or {}).get("fit_fx_pp"))
            fx_pair = (fx_recovery_meta or {}).get("fit_fx_pair")
            fx_mode = (fx_recovery_meta or {}).get("fit_fx_mode")
        record = {
            "session_date": session_date,
            "target_nav_date": est_trading_date,
            "nav_day_mode": mode,
            "raw_rate": round(raw, 4),
            "raw_source": str(est_source or ""),
            "raw_method": method,
            "formula_version": versions.get(method, ""),
            "anchor": anchor,
            "fx_pair": fx_pair,
            "fx_pp": round(fx_pp, 4) if fx_pp is not None else None,
            "quote_as_of": candidates.fit_anchor_quote_time(strat, prices) or "",
            "quote_hhmm": quote_hhmm,
            "final_quote": bool(final_quote),
            "phase": phase,
            "updated_at": updated_at,
            "compoundable": method in overseas_sessions.COMPOUNDABLE_METHODS,
        }
        if fallback_on:
            # §5.3 新增键(旧记录缺这些键按 fresh / fx_known=True grandfather,见
            # overseas_sessions.record_fx_mode / record_fx_known)。
            mode_value = fx_mode if fx_mode in (cls.FX_MODE_CLOSE_RECOVERY,
                                                cls.FX_MODE_NEUTRAL_REFERENCE) else cls.FX_MODE_FRESH
            rec_meta = (fx_recovery_meta or {}).get("record") if isinstance(fx_recovery_meta, dict) else None
            if mode_value == cls.FX_MODE_CLOSE_RECOVERY and method == holding_basket.MODEL_NAME:
                rec_meta = (fx_recovery_meta or {}).get("holding_fx")
            elif mode_value == cls.FX_MODE_FRESH and fx_pair and method == "fit":
                # 只记实际配对的证据。老缓存没有来源时留空，不拿实时源代填。
                pairs = (entry or {}).get("session_fx_quotes")
                bound = pairs.get(anchor) if isinstance(pairs, dict) else None
                rec_meta = bound.get("quote") if isinstance(bound, dict) else None
                if (not fx_quality.fx_quote_matches_session(rec_meta, anchor, session_date)
                        or fx_quality.fx_change(rec_meta) != fx_pp):
                    rec_meta = None
            elif mode_value != cls.FX_MODE_CLOSE_RECOVERY:
                rec_meta = None
            record.update({
                "fx_mode": mode_value,
                "fx_known": mode_value != cls.FX_MODE_NEUTRAL_REFERENCE,
                "fx_ts": (rec_meta or {}).get("ts"),
                "fx_lag_seconds": ((rec_meta or {}).get("lag_seconds")
                                   if mode_value == cls.FX_MODE_CLOSE_RECOVERY else None),
                "fx_source": str((rec_meta or {}).get("source") or ""),
                # index_rate = 纯指数变动(raw − 实际计入的 FX pp),4 位。L3 时 fx_pp=0 故
                # index_rate == raw_rate;§6 的整段 FX 补算按它复利,避免把逐日 FX 二次叠加。
                "index_rate": round(round(raw, 4) - round(fx_pp or 0.0, 4), 4),
                "learning_block": cls._FX_LEARNING_BLOCK.get(mode_value),
            })
            if mode_value == cls.FX_MODE_NEUTRAL_REFERENCE:
                # L3 参考场留下「当时最后一次见到的 FX 价位」,供节后整段补算取 level_before。
                # v1.12.8:该场已是冻结参考场(此时旧场次已搬入 new_slot)时沿用首次观测 —— 冻结后
                # 每轮仍重记 L3,而节后 last_fresh_fx 已是新报价;覆盖后 before 与 after 同为本轮
                # 那一笔、ts 不严格递增,_stamp_fx_recovery 永远盖不上补算对,整段汇率就此丢失。
                _prior = overseas_sessions.session_records(new_slot).get(session_date)
                if overseas_sessions.record_is_frozen_reference(_prior):
                    record["fx_level_before"] = safe_finite(_prior.get("fx_level_before"))
                    record["fx_level_before_ts"] = safe_finite(_prior.get("fx_level_before_ts"))
                else:
                    _lf = (entry.get(candidates.LAST_FRESH_FX_KEY) if isinstance(entry, dict) else None)
                    _pair = _ANCHOR_CURRENCY.get(anchor)
                    _rec = _lf.get(_pair) if isinstance(_lf, dict) else None
                    record["fx_level_before"] = (safe_finite(_rec.get("price"))
                                                 if isinstance(_rec, dict) else None)
                    record["fx_level_before_ts"] = (safe_finite(_rec.get("ts"))
                                                    if isinstance(_rec, dict) else None)
        if not overseas_sessions.upsert_session_record(new_slot, record):
            return None
        new_slot[overseas_sessions.SLOT_NAV_DAY_MODE_KEY] = mode
        new_slot[overseas_sessions.SLOT_SESSION_FAMILY_KEY] = overseas_sessions.SESSION_FAMILY_US
        return session_date

    @classmethod
    def _stamp_fx_recovery(cls, entry, slot, strat):
        'v1.10.23 §5.5:给带「FX 未知」参考场的目标槽写一对 FX 价位(before / after)。'
        if not shadow_helper.fx_fallback_enabled():
            return
        if not isinstance(slot, dict) or not isinstance(entry, dict):
            return
        if isinstance(slot.get("fx_recovery"), dict) and slot["fx_recovery"].get("level_after") is not None:
            return
        anchor = strat.get("anchor") if isinstance(strat, dict) else None
        pair = _ANCHOR_CURRENCY.get(anchor)
        if pair is None:
            return
        before_rec = None
        records = overseas_sessions.session_records(slot)
        for session_date in sorted(records):
            rec = records[session_date]
            if not overseas_sessions.record_fx_known(rec) and safe_finite(rec.get("fx_level_before")) is not None:
                before_rec = rec
                break
        if before_rec is None:
            return
        last_fresh = entry.get(candidates.LAST_FRESH_FX_KEY)
        after = last_fresh.get(pair) if isinstance(last_fresh, dict) else None
        level_after = safe_finite(after.get("price")) if isinstance(after, dict) else None
        ts_after = safe_finite(after.get("ts")) if isinstance(after, dict) else None
        level_before = safe_finite(before_rec.get("fx_level_before"))
        ts_before = safe_finite(before_rec.get("fx_level_before_ts"))
        if level_after is None or ts_after is None or level_before is None or level_before <= 0:
            return


        if ts_before is None or ts_after <= ts_before:
            return
        # 只有跨场目标能用后续价位整段补算。单场参考不能把收盘后的两笔价差
        # 当成本场汇率，价位仍留给后续场次。
        if (regions.is_real_us_anchor(anchor)
                and overseas_sessions.multi_session_gate(
                    before_rec.get("target_nav_date"), before_rec.get("nav_day_mode")) != "multi_session_target"
                and not fx_quality.fx_quote_matches_session(after, anchor, before_rec["session_date"])):
            return
        slot["fx_recovery"] = {
            "pair": pair,
            "level_before": level_before,
            "ts_before": ts_before,
            "level_after": level_after,
            "ts_after": ts_after,
        }

    # D 批告警节流:{code: {(nav_date, rule)}},同一 code 同一日期同一规则只报一次
    _official_reject_logged: dict = {}

    @classmethod
    def _official_label_gate(cls, act, code, nav_date, official_rate):
        """D 批:官方涨幅能否作 nav_date 的学习标签;不可用返回规则名并按 D.4 节流告警。"""
        rule = official_sanity.check_label(act, nav_date, official_rate)
        if rule is None:
            return None
        key = (nav_date, rule)
        seen = cls._official_reject_logged.setdefault(str(code), set())
        if key not in seen:
            seen.add(key)
            logger.warning("官方涨幅不作学习标签(%s %s):%s rate=%r", code, nav_date, rule,
                           safe_finite(official_rate))
        return rule

    @classmethod
    def pair_official(cls, entry, *, code, name, act) -> list:
        """官方净值到达后的误差配对(周期 `estimate_one` 与写权官净流共用;W2)。

        `act` 必须是盘上已过日期守卫的官净(互认份额取核实视图)。顺序与周期原样一致:清孤儿槽 → 互认改标签 →
        净值日当天配对 → 同一官净窗口内逐日补配;任何一步改了误差表都重算 offset。只改内存里的 `entry`,
        落盘由调用方经缓存版本核对提交。同日同值重复执行是空操作(槽已弹出、已入账日期不改写)。
        返回本次新配上的净值日(YYYYMMDD,升序)。

        当日配对与 path A 解耦(v0.5.66):act["rate"] 永远是 act["date"] 那天公布的官方涨幅,命中
        pending[act.date] 就配对,不依赖 `is_official_published`(服务在净值公布后才启动、或只在盘后开机时
        也不丢样本)。逐日补配(A 批,方案 §3.1.4-6):既有 pending ∩ 本次官净窗口的可信日期按升序补配;
        当日已处理的日期不重配,窗口里 None 的日期只算已知不配对,没有原始 pending 的日期什么都不造。
        """
        paired: list = []

        def refresh_offset():
            entry["error_offset"] = round(cls._compute_error_offset(
                evaluation.raw_history_for_current_formulas(entry.get("error_history"))), 4)

        evaluation.prune_orphaned_pending(entry, act)
        if hk_mutual.is_mutual(code) and cls._relabel_mutual_samples(entry, act, code, name):
            refresh_offset()
        act_pair_date = re.sub(r"\D", "", act.get("date") or "")[:8]
        # est_source 参数在 evaluation 层只是签名残留(history 的 source 取自弹出的那一槽)。
        if act_pair_date and cls._record_error_history(
                entry, act_pair_date, act.get("rate"), None, code=code, name=name, act=act):
            paired.append(act_pair_date)
            refresh_offset()
        backfill = official_window.pairable_rates(act)
        pending = entry.get("pending_estimates")
        if backfill and isinstance(pending, dict):
            for day in sorted(backfill):
                if day == act_pair_date or day not in pending:
                    continue
                if cls._record_error_history(entry, day, backfill[day], None, code=code, name=name, act=act):
                    paired.append(day)
                    refresh_offset()
        return sorted(paired)

    @classmethod
    def _record_error_history(cls, entry, nav_date, official_rate, est_source_at_pair,
                              code=None, name=None, act=None):
        """官方净值公布日按 nav_date 从 pending_estimates 取出对应槽位与 official 配对写入 error_history。

        调用契约:
        - 调用方需先用 is_official_published == True 守门;
        - entry['pending_estimates'] 形如 {'YYYYMMDD': {'rate': float, 'nav_date': 'YYYYMMDD', 'source': str}, ...},
          按 estimate 所代表的交易日(nav_date)索引,**多槽并存**(允许 T、T+1 估值同时挂着,
          各自等自己的 official 公布)。rate 是 *未应用 offset 的模型原始输出*。
        - 传入的 nav_date 是 _resolve_official_rate 返回的 published_date,
          即 official rate 所代表的交易日。

        配对条件:**pending_estimates 字典里有 nav_date 这把 key** 才写入。
        - 命中:取该槽估值与 official 写 history,pop 该槽,其余槽位保留等各自的 official。
        - 未命中(包括 nav_date 空、字典空):return False,不动任何已有槽位 ——
          其他 nav_date 的待结算 estimate 应继续等它们自己对应的 official 公布。
        - 容量限幅:由写入侧 _estimate_fund 在新增槽位时按 _PENDING_ESTIMATES_MAX 兜底,
          本函数不负责清理陈旧槽位。

        v0.5.64 codex P2(三轮):旧版用单槽 last_est,T+1 估值 overwrite T 估值,
        T 的 official 公布时(QDII 等延迟基金 T+N 才出)nav_date 不再匹配,样本永久丢失。
        新版按 nav_date 索引多槽,T 与 T+1 各占独立槽位,各等各的 official 配对。

        side effect(配对成功时):
        - 把 (date, est_raw, official, diff, source) 追加到 entry['error_history'],
          滚动保留最近 _ERROR_HISTORY_MAX 条;
        - pop entry['pending_estimates'][nav_date];清空后整 key 一并 pop;
        - 返回 True 让调用方触发 offset 重算。
        """
        if (official_window._rate(official_rate) is None and (hk_mutual.is_mutual(code) or (
                isinstance(act, Mapping)
                and act.get(mutual_identity.OFFICIAL_SOURCE_KEY) == mutual_identity.OFFICIAL_SOURCE))):
            # 互认份额这一天的净值已出、涨幅还在核实：只是暂时不能配，不是「结果已知且不可用」。
            # 不弹估值槽、不记拒收，等核实后的那次观测再配，样本不丢；周期与官净流影子共用这条。
            return False

        # codex round-3 P2:FC_MODEL_SHADOW=0 时,关停前写入的存量 pending 槽仍带着
        # model_shadow —— 配对入口(三分支唯一汇聚点)先剥掉该键再委托,存量样本不再落
        # model_shadow_errors;主配对(error_history / candidates)不受影响。
        # 同类扫描:FC_SHADOW_ANCHORS(影子锚)写入侧有门(_shadow_snapshot)而配对侧同样
        # 漏存量 —— pending['shadow'] 一并剥,兑现 shadow_enabled docstring「不再写 shadow_errors」
        # (v1.10.20 起写入侧有沿用分支但同样包在 shadow_enabled 闸内,关停后槽重写自然洗键;
        # 关停前写入的存量槽仍靠这里剥,配对侧剥键是唯一出口)。
        # 门放 monitor 侧而非 evaluation:shadow.py 顶部 import evaluation,反向 import
        # 开关 helper 会成环,且 evaluation 契约是零 env 依赖的纯函数。
        if official_sanity.same_day_baseline(act, nav_date):
            return False  # 旧快照可能把同日第二行当成前日，等干净的记录再配对。
        _pending = entry.get("pending_estimates")
        _matched = _pending.get(nav_date) if isinstance(_pending, dict) else None
        holding_inflight = False
        if isinstance(_matched, dict):
            models = _matched.get("model_shadow")
            if isinstance(models, dict):
                raw = models.get(holding_basket.MODEL_NAME)
                holding_inflight = (isinstance(raw, dict) and raw.get("us_final") is False
                                    and str(_matched.get("source") or "").startswith("持仓穿透"))
                _matched["model_shadow"] = {
                    k: v for k, v in models.items() if not isinstance(v, dict) or v.get("us_final") is not False
                }
            if not shadow_helper.model_shadow_enabled():
                _matched.pop("model_shadow", None)
            elif not shadow_helper.iopv_shadow_enabled():
                # 2026-10:FC_IOPV_SHADOW=0 只剥 anchor_iopv,持仓穿透影子照常配对。
                _ms = _matched.get("model_shadow")
                if isinstance(_ms, dict) and anchor_iopv.MODEL_NAME in _ms:
                    _ms.pop(anchor_iopv.MODEL_NAME, None)
                    if not _ms:
                        _matched.pop("model_shadow", None)
            if not shadow_helper.shadow_enabled():
                _matched.pop("shadow", None)
            # 主估值收盘并不证明每个影子也拿到了终值。沿用的盘中影子只供诊断。
            inflight = _matched.get("us_inflight_shadows")
            if isinstance(inflight, list) and isinstance(_matched.get("shadow"), dict):
                _matched["shadow"] = {k: v for k, v in _matched["shadow"].items() if k not in inflight}
        # 海外分场累计(方案 §6):目标净值日按映射应有多场 / 场次未知 → 整槽不进任何学习表
        # (error_history / candidate_errors / shadow_errors / model_shadow_errors 同一入口),
        # 只留诊断并按现有机制清槽。判据是真实应有场次,不是「缓存恰好只剩一条」。
        learning_block = None
        if code is not None:
            _strategy = entry.get("strategy") if isinstance(entry, Mapping) else None
            _anchor = _strategy.get("anchor") if isinstance(_strategy, Mapping) else None
            _gate = cls._multi_session_gate_reasons(code, name, nav_date, anchor=_anchor)
            if _gate:
                learning_block = _gate[0]
        # v1.10.23(设计稿 §5.4):中选估值来自假期 FX 保底 L3 的槽带 `learning_block`
        # (v1.12.9 起 L2 收盘回补不再阻断,槽只留 `fx_mode` 出身)。
        # 这里是四张误差表(error_history / candidate_errors / shadow_errors /
        # model_shadow_errors)的**唯一配对入口**,采纳槽值后随既有参数传下去,一条不写。
        # 多场目标闸优先(已非 None 时不覆盖):两者都只是「不学」,先到的原因更具体。
        if learning_block is None and isinstance(_matched, dict):
            # v1.12.9:槽级 / 记录级保底出身统一由 `slot_fx_learning_block` 判 —— L3 参考值与
            # 显式损坏的 FX 元数据阻断;L2 收盘回补(含 v1.12.9 前落盘的 `fx_close_recovery`
            # 旧标签)照常进学习。出身(`slot_has_fallback_provenance`)≠ 阻断。
            learning_block = overseas_sessions.slot_fx_learning_block(_matched)
            if learning_block is None and any(
                overseas_sessions.session_fx_conflicts(rec, entry)
                for rec in overseas_sessions.session_records(_matched).values()
            ):
                learning_block = overseas_sessions.REASON_FX_SESSION_MISMATCH
        if learning_block is None and isinstance(_matched, dict):
            # 缺少同场汇率时收盘轮可能不会重写盘中槽。迟到官净和重启后也按场次证据判定。
            if any(rec.get("phase") != overseas_sessions.PHASE_CLOSED or rec.get("final_quote") is not True
                   for rec in overseas_sessions.session_records(_matched).values()
                   if regions.is_real_us_anchor(rec.get("anchor"))):
                learning_block = "final_quote_missing"
            elif holding_inflight:
                learning_block = "final_quote_missing"
        if learning_block is None and code is not None:
            # 跨披露标签只能按目标基金已证实的美股 session 模式判断。真 US 锚和显式
            # per-fund mode 有此证据；港股、普通 A 股代理及仅名称命中的海外基金不套用。
            if regions.is_real_us_anchor(_anchor) or nav_alignment.has_explicit_us_nav_day_config(code):
                learning_block = official_window.learning_block_for_date(
                    act, nav_date, us_nav_day_mode=nav_alignment.us_nav_day_mode(code),
                )
        # D 批(v1.10.17):各配对入口 + 逐日补配都汇聚到这里 —— 官方涨幅先过合理性规则,
        # 不可作标签的日期四表一条不写、槽弹出、留诊断(见 official_sanity 模块 docstring)。
        label_reject = None
        if learning_block is None and isinstance(_matched, dict):
            label_reject = cls._official_label_gate(act, code, nav_date, official_rate)
        paired = evaluation.record_error_history(
            entry, nav_date, official_rate, est_source_at_pair, learning_block=learning_block,
            label_reject=label_reject,
        )
        # 无待配预测或多场等原因已拦下学习时，仍需保存最新日可证伪的涨幅。
        # 先按原口径记录缺槽 / 多场诊断，再独立写同日同值证据，供窗口滚动后训练排除。
        if ((learning_block is not None or not isinstance(_matched, dict))
                and isinstance(act, Mapping) and nav_date
                and official_window.compact_ymd(act.get("date")) == nav_date
                and official_sanity.check_label(act, nav_date, official_rate) == official_sanity.RULE_NAV_INCONSISTENT):
            evaluation.record_official_rate_rejected(
                entry, nav_date, official_rate, official_sanity.RULE_NAV_INCONSISTENT,
            )
        return paired

    @classmethod
    def _relabel_mutual_samples(cls, entry, act, code, name=None) -> bool:
        """互认份额：本次官方记录里已核实的含息涨幅与已配对样本的标签不同时，旧标签退出学习（见
        `evaluation.relabel_paired_days`）。分红证据存疑（``dividend``）的日子旧标签作废、留缺口；只是证据没取全
        （``coverage`` / ``boundary``）不动旧样本，与入账账本「未核实但净值前值没变不撤销」同一口径。"""
        if not hk_mutual.is_mutual(code) or not isinstance(act, Mapping):
            return False
        window = official_window.window_from_actual(act)
        facts = act.get(_MUTUAL_DAYS_KEY)
        facts = facts if isinstance(facts, Mapping) else {}
        latest = official_window.compact_ymd(act.get("date"))
        labels, voids = {}, {}
        for day, rate in window.items():
            fact = facts.get(f"{day[:4]}-{day[4:6]}-{day[6:]}")
            state = fact.get("state") if isinstance(fact, Mapping) else None
            if state is None and day == latest:
                state = act.get("rate_pending") or ("verified" if rate is not None else None)
            if rate is not None and state in (None, "verified"):
                rule = cls._official_label_gate(act, code, day, rate)
                if rule is None:
                    labels[day] = rate
                elif cls._paired_label(entry, day) not in (None, round(rate, 4)):
                    # 新涨幅不能作标签，旧标签又已被它推翻：只作废。标签没变的不在这里追溯改判。
                    voids[day] = rule
            elif rate is None and state == "dividend":
                voids[day] = "dividend_disputed"
        return evaluation.relabel_paired_days(entry, labels, voids)

    @staticmethod
    def _paired_label(entry, day):
        """error_history 里该净值日已配对的官方标签；没有返回 None。"""
        rows = entry.get("error_history")
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, Mapping) and official_window.compact_ymd(row.get("date")) == day:
                return safe_finite(row.get("official"))
        return None

    @staticmethod
    def _compute_error_offset(history):
        """从 error_history 算滚动偏移:近 N 条 diff 的均值,clamp 到 [-0.5, 0.5]。

        样本不足 _ERROR_OFFSET_MIN_SAMPLES 条时返回 0.0(信号不可靠,不修正)。
        history 元素 dict 若 diff 字段缺失 / 非数字,跳过不计入分母。
        """
        return evaluation.compute_error_offset(history)

    @staticmethod
    def _compute_estimate_band(error_history, fit_mae, applied_correction=0.0, robust=False):
        """v0.5.64 P1-4:估值不确定性 band 半宽(pp),返回 (band, source, n)。

        优先级:
        - 近 _BAND_RECENT_N=10 条 error_history.diff 的**校正后残差**(v1.9.3 #4:
          sqrt(std² + (mean − applied_correction)²),_BAND_MIN_SAMPLES=5 才采),
          source="error_history_resid" —— 反映"展示值 vs 真 official"的实测不确定性;
          raw std 不含未消除系统偏差,连续同号大 diff 时会假精确(std≈0 触下限)。
        - fit_mae 兜底,source="fit_mae",冷启动 / history 不足时退守拟合误差。
        - 两源都不可用 → (None, None, 0),前端不展示。

        限幅 [_BAND_MIN_PP=0.05, _BAND_MAX_PP=1.50]:下限避免数值上零 band 让用户误以为
        "完全确定",上限避免极端历史 outlier 把 band 撑得比主值大十倍失去展示价值。
        v1.9.13 #2:robust=True(FOF 类基金)时散度/中心换 MAD/median,抗单日尾部误差。
        """
        return evaluation.compute_estimate_band(error_history, fit_mae, applied_correction, robust=robust)

    # 置信度阈值(_CONFIDENCE_*)在 core/valuation/constants.py,由 valuation/evaluation.classify_confidence 内部消费。

    @staticmethod
    def _classify_confidence(
        est_source,
        dev,
        is_official_published=False,
        selected_residual_mae=None,
    ):
        """返回 (level, reason):high / medium / low + 中文一句解释。

        is_official_published:
          True 仅当 est_source == "官方" 是 _resolve_official_rate 真路径返回(净值今日已发布)。
          _resolve_estimated_rate 的最末兜底分支也会返回 est_source == "官方" 但实际是
          "无拟合 / 均值可用,只能 echo 昨日 act.rate" 的 stale fallback —
          API 消费者若把这种 fallback 当 high confidence,会被误导成"今日真有官方数字"。
          调用方需自行根据 _resolve_official_rate 的返回值传入此 flag(默认 False,向后兼容)。

        判定优先级(短路返回):
          1. est_source 缺失(纯兜底沿用昨日结算)→ low
          2. est_source == "官方" + is_official_published → high(净值已公布,与 fit_mae 无关)
          3. est_source == "官方" + not is_official_published → low(stale fallback,沿用昨日)
          4. 误差驱动中选源校正后 MAE >= 0.5pp → low(看实测残差)
          5. 纯"拟合"路径 + fit_mae >= 0.5pp → low
          6. est_source == "均值" → medium(债券均值兜底)
          7. 其余在线估值(拟合(误差小) / 持仓穿透) → medium
        (v1.16.0:原第 5 条「est_source 含 "(降级)" → medium」随硬降级路径删除。)
        (原 AI 校准 R² 两条规则随 v1.6.18 删校准后恒不触发,2026-10 连同 r2 入参一并删除。)

        v1.9.6 P2-3(codex 拆义):原 #1「anomaly → low」删除 —— anomaly 检测的是跨日
        行情变化量(今日估 vs 上一净值日官净),正常行情反转即命中,不是模型质量信号;
        降级为纯展示波动提示,不再参与 confidence / 风险计数 / 待办。

        注意 #2 / #3 必须在模型质量分支之前(官方已发布的展示值与模型质量无关,codex P2)。
        """
        return evaluation.classify_confidence(
            est_source,
            dev,
            is_official_published=is_official_published,
            selected_residual_mae=selected_residual_mae,
        )

    @staticmethod
    def _apply_cold_start_guard(confidence, reason, band, sample_n):
        """v1.7.5 #9 冷启动保护:盘后实测样本 < 5 时 confidence 降一档 + band 放宽 + reason 标
        「验证中」,返回 (confidence, reason, band)。仅真模型路径调用;adapt_status 须用降档前
        confidence_raw 派生(两层正交)。详见 evaluation.apply_cold_start_guard。"""
        return evaluation.apply_cold_start_guard(confidence, reason, band, sample_n)

    @staticmethod
    def _build_pending_detail(item, act):
        """生成 pending_sells 的人话详情,前端 hover/卡片展开使用。

        每条返回 {sell_date, sell_shares, waiting_nav_date, pending_days, reason, retry_count}。
        - waiting_nav_date:cache 里 act.date(最近一次拉到的净值日期),用于让用户判断
          系统当前看到的净值进度;真正"该结算的下一日"不在这里硬算交易日历(避免引入
          节假日表),只描述目前等什么。
        - reason:覆盖 4 种状态:今日刚卖待盘后 / 已挂等净值 / 结算异常重试 / 数据异常。
        - retry_count:0 时返回 None,前端只在异常时显示。

        和 _settle_pending_sells 共用 today_bjt + re.sub digits 提取规则保持口径一致。
        """
        # v1.9.23 codex R3 同类(扫描清单未列,自审补):`list(item.get("pending_sells") or [])`
        # 在容器为 int 时 TypeError → 整行估值挂掉;为 dict 时把 key 当条目展示。
        # 用 container_entries 而非 rows_of:**非 dict 条目要保留** —— 下面有专门的
        # 「条目数据异常」文案要显示给用户,rows_of 会把它们过滤掉,用户反而看不见坏数据。
        # 容器非 list → 空明细,与 _settle_pending_sells 的 fail-closed 跳过同口径。
        pending_list, _ok = fund_sanitizer.container_entries(
            item, fund_sanitizer.FIELD_PENDING_SELLS)
        # 防御:正常路径下 _settle_pending_sells 会把 legacy 迁移到 pending_sells 后清掉
        # 原字段;若 in-memory 同时残留两者(merge 路径漏修等异常状态),只取 pending_sells
        # 避免双计同一笔卖出。空 pending_sells + legacy 仍承接 legacy 兼容旧 schema。
        legacy = fund_sanitizer.legacy_pending_sell_row(item)
        if legacy is not None and not pending_list:
            pending_list.append(legacy)
        if not pending_list:
            return []
        today_d = today_bjt()
        today_compact = re.sub(r"\D", "", str(today_d))[:8]
        act_date_raw = (act or {}).get("date") if act else ""
        nav_compact = re.sub(r"\D", "", act_date_raw or "")[:8]
        nav_iso = None
        if len(nav_compact) == 8:
            nav_iso = f"{nav_compact[:4]}-{nav_compact[4:6]}-{nav_compact[6:8]}"
        out = []
        for ps in pending_list:
            if not isinstance(ps, dict):
                out.append({
                    "sell_date": None,
                    "sell_shares": None,
                    "waiting_nav_date": nav_iso,
                    "pending_days": None,
                    "reason": f"条目数据异常({type(ps).__name__}),已转入 failed_pending",
                    "retry_count": None,
                })
                continue
            sell_date = ps.get("sell_date")
            sell_compact = re.sub(r"\D", "", sell_date or "")[:8] if isinstance(sell_date, str) else ""
            try:
                retry = int(ps.get("retry_count") or 0)
            except (TypeError, ValueError):
                retry = 0
            last_err = ps.get("last_error")
            shares_f = safe_finite(ps.get("sell_shares"))
            pending_days = None
            if len(sell_compact) == 8:
                try:
                    sd = datetime.strptime(sell_compact, "%Y%m%d").date()
                    pending_days = (today_d - sd).days
                except ValueError:
                    pending_days = None
            if retry > 0 and last_err:
                reason = f"结算异常重试 {retry}/{PENDING_SELL_MAX_RETRY}:{last_err}"
            elif not sell_compact:
                reason = "卖出日缺失,无法判定结算"
            elif today_compact <= sell_compact:
                reason = "今日刚提交,等待盘后净值发布"
            elif nav_compact and nav_compact < sell_compact:
                reason = f"已挂单,等待 {sell_date} 净值发布(当前最新净值 {nav_iso or '未知'})"
            elif pending_days is not None and pending_days > 7:
                reason = f"已挂 {pending_days} 天未结算,可能净值缺失或数据异常"
            else:
                reason = f"等待下一轮 monitor 结算(最新净值日 {nav_iso or '未知'})"
            out.append({
                "sell_date": sell_date,
                "sell_shares": shares_f,
                "waiting_nav_date": nav_iso,
                "pending_days": pending_days,
                "reason": reason,
                "retry_count": retry if retry > 0 else None,
            })
        return out

    @staticmethod
    def _today_sell_pnl_adj(item, act, est_rate):
        """补偿当日卖出份额对日收益的贡献，使卖出不影响当天显示的收益数字。

        金额全程 Decimal；est_rate 是 float（百分比），参与 Decimal 运算时先转 Decimal。
        """
        today_str = str(today_bjt())
        delta = official_sanity.official_per_share_delta(act)
        nav_now = D(act["nav"])
        est_rate_d = D(est_rate)
        add_actual = _D_ZERO
        add_est = _D_ZERO
        # v1.9.23 codex R3 同类(扫描清单未列,自审补):裸迭代 `item.get("history", [])` 在
        # history 为 dict 时迭代出 key 字符串 → `h.get` AttributeError,为 int 时 TypeError,
        # 直接打挂当日卖出收益补偿。读取链走 history_rows / rows_of(只留 dict 条目、恒返回 list)。
        for h in fund_sanitizer.history_rows(item):
            if h.get("type") == "sell" and h.get("date") == today_str and h.get("nav") is not None and h.get("shares") is not None:
                sh = D(h["shares"])
                nv = D(h["nav"])
                sold_delta = official_sanity.official_per_share_delta(act, nav_override=nv)
                if sold_delta is not None:
                    add_actual += sh * sold_delta
                add_est += sh * nv * est_rate_d / _D_HUNDRED
        # v1.6.63 自审扫同类(同 get_fund_history_payload 的 problem4):pending_sells 可能
        # 混入非 dict 脏条目(跨版本写错,LOGIC.md 已承认、_settle_pending_sells 会前置归档
        # failed_pending);无守门 ps.get() 会 AttributeError 打挂当日卖出收益补偿。
        # v1.9.23 codex R3:原先的 `isinstance(ps, dict)` 只挡条目、挡不住**容器**类型,
        # 判据统一交给 rows_of(条目 + 容器两层一起挡,与全库同源)。
        for ps in fund_sanitizer.pending_sell_rows(item):
            if ps.get("sell_date") == today_str and ps.get("sell_shares") is not None:
                sh = D(ps["sell_shares"])
                if delta is not None:
                    add_actual += sh * delta
                add_est += sh * nav_now * est_rate_d / _D_HUNDRED
        return add_actual, add_est

    def estimate_one(self, code, name, cache, prices, bond_avg, max_price_date,
                     is_overseas_keys, has_position=False, fx_rates=None,
                     market_group=None):
        """对单只基金算"估值"维度,返回 ValuationResult 或 None(无 actual 净值时)。

        v1.0 估值内核单只入口:**不依赖持仓份额/成本** —— has_position(bool)仅用于 anomaly
        判定(空仓不标异常),持仓盈亏由 _estimate_fund 在外层叠加。
        v0.5.64 P0-1:fx_rates 由 run_monitor 一次性抓取后透传(60s TTL);None 时退化到无 FX 调整。
        """
        # 空记录不能覆盖盘上仍可供展示的过期原件。
        entry = cache.get(code, {})
        mutual = hk_mutual.is_mutual(code)
        act = _cache_actual(cache, code)
        index = self._cycle_nav_index
        if index is None:
            index = nav_confirm_log.settlement_index()
        today = today_bjt()
        if (not official_guard.basic_valid(act, today)
                or official_guard.behind(act, index.get(code, (None, {}))[0], today)):
            return None
        if mutual and mutual_identity.price_only(code, entry.get("actual")):
            # 只有单价（新份额只有一个净值日，或完整记录暂时取不到）：只展示官方净值。
            return ValuationResult(
                fund_code=code, name=name, effective_date=act["date"].replace("-", ""),
                est_rate=0.0, est_nav=None, est_source="官方", selected_method="仅展示官方净值",
                official_rate_unusable=True, no_estimate=True, is_today_real=False,
                region="MRF", desc="香港互认基金 · 人民币", adapt_status="not_applicable", actual=act,
            )
        # candidate_formula_version 是 active evidence 的失效轴：在任何择源/
        # fit_mae 消费前先清异版本；无版本存量保持 rollout 旧语义，不升级为当前证据。
        evaluation.ensure_candidate_formula_versions(entry)
        strat = entry.get("strategy")
        if not isinstance(strat, dict):
            # v1.9.23 R5 codex P1#2:_init_strategies 对「name 是 sanitizer 兜底值」的行
            # 故意不写 strategy(见那里的注释)。这条降级路径让该基金**照常出 row**
            # —— 份额/成本/市值/持有收益一分不少地进 results 与 compute_summary,
            # 只是本轮没有模型估值(无 anchor → calc_fit_rate 不合格),回显最近一次官方涨幅。
            # 绝不 return None:那会把它从 results 里丢掉 = 悄悄少算钱(R5 已被
            # tests/test_earnings_actual_shares.py 打回过一次的坑)。
            strat = _no_strategy_fallback()
        # 互认份额没有登记并核实过的参照指数时不出模型估值，只回显最近一次官方涨跌幅。
        # 资格与登记写入同一判据：旧缓存里境内指数、缺对冲方式的策略也按未核实处理（样本不删，等管理员改登记）。
        mutual_unanchored = mutual and not hk_mutual.strategy_ready(strat)
        if mutual_unanchored:
            strat = {**_no_strategy_fallback(), "desc": "香港互认基金 · 参照指数待核实"}
        # 两个运行时开关任一关闭，都让当前用户 overlay 进来的旧 holding 主输出即时失效；
        # 影子样本是否继续积累仍分别由 FC_MODEL_SHADOW / FC_HOLDING_CANDIDATE 的原语义控制。
        if not _holding_main_selection_enabled(code):
            self._drop_holding_runtime_state(entry)
        else:
            # 开关仍开不代表持久化状态仍合法：公式、篮子或 bias 例外撤回后，旧值也要
            # 在参与任何回放/冻结前失效。当前诊断缺失同样 fail-closed。
            for field in ("intraday_carry", "intraday_pnl_snapshot"):
                state = entry.get(field)
                if (
                    isinstance(state, dict)
                    and not _holding_runtime_state_allowed(entry, state, code)
                ):
                    entry.pop(field, None)
        fx_rates = candidates.bind_session_fx(
            entry, prices, fx_rates,
            anchors={strat.get("anchor"), *(self._cycle_shadow_map.get(code) or [])},
            now=self._cycle_champion_now.timestamp() if self._cycle_champion_now is not None else None,
        )
        # v1.10.23(设计稿 §5.2):每轮把本轮**新鲜**的 FX 留痕进 entry["last_fresh_fx"],
        # 供假期 L2 收盘回补与节后整段 FX 补算取用。与 session_fx_quotes 语义独立,
        # 只有逐基金的本轮副本能读取留价，不向全局行情或其他基金注入回补汇率。
        fx_rates.pop("_us_close_history", None)
        if shadow_helper.fx_fallback_enabled():
            candidates.bind_last_fresh_fx(
                entry, fx_rates,
                {strat.get("anchor"), *(self._cycle_shadow_map.get(code) or [])},
                holding_usd=bool(self._cycle_holding_map.get(code) or self._cycle_holding_v2_map.get(code)),
            )
            history = {key: entry[key] for key in (candidates.SESSION_FRESH_FX_KEY, candidates.LAST_FRESH_FX_KEY)
                       if isinstance(entry.get(key), dict)}
            if history:
                fx_rates["_us_close_history"] = history
                if "_fx_now" not in fx_rates:
                    clock = self._cycle_champion_now
                    fx_rates["_fx_now"] = clock.timestamp() if clock is not None else fx_quality.time.time()
        nav_date = re.sub(r"\D", "", act.get("date") or "")[:8]
        # effective_date = 本次估值"代表的交易日"。默认取最近官方 NAV 日(act.date),
        # 之后按三条路径分别重置(act.date 在多数路径下都是 stale 的昨日,不能直接透出):
        #   - 官方已发布(is_official_published)→ published_date(== act.date);
        #   - 非官方模型估值(拟合 / 持仓穿透,is_today_real=True)→ est_trading_date
        #     (拟合 effective date,与 pending_estimates 同 key);
        #   - 沿用昨日结算(_resolve_estimated_rate 末尾兜底的 官方 stale echo / 均值)→ 保持默认。
        # (codex P2 两轮:ValuationResult.effective_date 不能透出 stale 的 act.date)
        effective_date = nav_date
        # M2/M3:候选快照 rates + 每候选 fx 分量,仅模型估值路径填充(与 is_today_real 同条件),
        # 用于 pending 逐候选配对 / vr.candidates 详情 / M3 误差驱动选源。非模型路径保持空。
        candidate_rates: dict = {}
        candidate_fx: dict = {}
        # 主 pending.candidates 仍只含基础候选(v1.16.0 起只有 fit)；展示层可额外带一个通过当日资格闸的 holding。
        holding_candidate_rate = None
        holding_candidate_errors = []
        selected_effective_pair = None
        candidate_target_date = ""
        # v1.8.0:影子锚候选 would-be fit 涨幅快照 {qt: rate},仅模型路径填充,随主配对入 shadow_errors。
        shadow_rates: dict = {}
        # v1.8.14 M3:持仓穿透影子快照(build_holding_top10_candidate 全量 dict),仅模型路径
        # + 白名单基金填充;eligible 且会计日对齐才随 pending 携带,否则只落诊断。
        model_shadow_snap: dict = {}
        # M3 误差驱动:命中时 error_driven=True、driven_correction=winner 共同窗全体 bias
        # 经自适应 clamp 后的应用侧修正量,
        # 模型块据此自校正(取代全局 offset)。未命中保持回退路径。
        # round-9:driven_method + driven_dated_diffs 保留中选候选及 selector 实际
        # 共同日期证据窗,band / confidence 共用,不各自重猜近窗。
        error_driven = False
        driven_correction = 0.0
        driven_method = None
        driven_dated_diffs = ()
        driven_residual_mae = None
        driven_sample_n = 0
        # 海外分场记录:本轮写入的 session_date(None=本轮没写场次);carry_replayed 标记
        # 展示值来自隔夜 carry 回放(不是本轮 raw 产出),收尾不得给本轮场次盖 display 章。
        session_written = None
        carry_replayed = False
        # v1.9.30:holding β 与 fit β 统一为「raw 训练 / display 展示」双口径。
        # 这两个值只在 holding β 真生效时填充：pending.rate / history.diff
        # 始终用 raw，用户展示仍用 raw×β，数值行为不变。
        holding_amp_raw_rate = None
        holding_amp_display_rate = None
        holding_amp_display_source = None
        holding_amp_beta = None
        holding_amp_bias_exception_used = False
        holding_amp_provenance = {}

        is_overseas = self._detect_overseas({"name": name, "code": code}, strat, is_overseas_keys)
        if mutual and strat.get("mutual_alignment") == mutual_sessions.JOINT:
            is_overseas = False
            if strat.get("algo_id") == "BOND":
                today = today_bjt()
                max_price_date = today.strftime("%Y%m%d")
                if regions.is_mutual_dealing_day(today) is not True:
                    bond_avg = {}
        est_rate, est_source, published_date = self._resolve_official_rate(act, nav_date, is_overseas, max_price_date)


        official_pair_rate = est_rate
        official_rate_unusable = False
        if est_source == "官方":
            # 日期归属按 published_date(== act.date),与学习标签守门同一份判定。
            _gate_day = published_date or re.sub(r"\D", "", act.get("date") or "")[:8]
            # 只有「可证明非法」(A1 非有限 / A2 与单位净值不自洽)才动展示;B1 / B4 只隔离标签
            if official_sanity.check_label(act, _gate_day, est_rate) in official_sanity.PROVABLY_INVALID:
                official_rate_unusable = True
                est_rate = 0.0
        # is_official_published:仅 _resolve_official_rate 返回的"官方"是真今日已发布。
        # _resolve_estimated_rate 末尾兜底分支也会返回 est_source="官方" 但只是 echo 昨日 act.rate,
        # 这条 stale fallback 不该进 confidence='high'(P2 codex 修正)。
        is_official_published = est_source == "官方"
        # _resolve_official_rate 返"官方"分支不走估值,FX 不参与;只有 fallback 到
        # _resolve_estimated_rate 才需要 FX 调整。
        fx_adjustment_pp = 0.0
        fx_pair = None
        # v1.10.23:本轮 fit 是否走了假期 FX 保底分层(L2/L3);官方分支恒 None。
        est_fx_mode = None
        if est_source != "官方":
            est_rate, est_source, fx_adjustment_pp, fx_pair, est_fx_mode = self._resolve_estimated_rate(
                code, strat, cache, prices, bond_avg, is_overseas, nav_date, act, fx_rates=fx_rates
            )
            if est_source == "官方" and official_sanity.display_rate(act) is None:
                est_rate = 0.0
                # v1.15.3(11-10 审查 P2):模型全不可用、回显的官方涨幅本身也缺失 / 非有限时,阶梯出口占位 0.0;
                # 与官方路径同一空值语义 —— 打 official_rate_unusable,payload 透 None(显示「—」),不冒充平盘。
                official_rate_unusable = True
            # M2:模型估值路径(非"均值"兜底)算候选快照,随槽进入盘后配对。
            if est_source not in ("官方", "均值"):
                candidate_rates, candidate_fx = self._candidate_snapshot(
                    strat, prices, fx_rates, is_overseas, nav_date, code=code, entry=entry,
                )
                # 同口径算影子锚候选的 would-be fit(域内无 FX / 外盘 curated 候选叠 FX),随主配对累积证据。
                shadow_rates = self._shadow_snapshot(code, nav_date, prices, fx_rates)
                # v1.8.14 M3-2:持仓穿透影子快照(篮子行 _fetch_all_data 已备好,此处纯函数零网络)。
                model_shadow_snap = self._holding_top10_snapshot(code, fx_rates)
                if model_shadow_snap:
                    # 先写诊断/处理篮子变更失效，再读取历史作挑战，防换仓后的旧样本参与本轮。
                    self._record_holding_shadow_diag(entry, model_shadow_snap)
                # v1.16.0:基础候选只剩 fit(gsz / hybrid 随盘中估值 GSZ 移除),基础候选之间不再有误差驱动择源;
                # 误差驱动只用在下面「持仓穿透挑战现役 fit」这一处。
                # holding_top10 只挑战已经由现役逻辑确定的 incumbent。先按 incumbent 算 pending
                # 日期，当前篮子必须严格同日；holding 使用逐基金 6/7 条早期门槛 + 0.1pp raw MAE 改善，
                # 并且校正后 selector 也必须真正选中它。
                incumbent_method = _SOURCE_TO_METHOD.get(est_source.removesuffix("(海外)"), "")
                incumbent_rate = candidate_rates.get(incumbent_method)
                if registry.is_base(incumbent_method) and incumbent_rate is not None:
                    incumbent_pair = self._model_effective_pair(
                        code, strat, nav_date, prices, max_price_date, is_overseas,
                    )
                    holding_rate = self._selectable_holding_rate(
                        code, model_shadow_snap, incumbent_pair[0], fx_rates,
                    )
                    if holding_rate is not None:
                        holding_candidate_rate = holding_rate
                        model_tables = entry.get("model_shadow_errors")
                        if not isinstance(model_tables, dict):
                            model_tables = {}
                        base_tables = entry.get("candidate_errors")
                        if not isinstance(base_tables, dict):
                            base_tables = {}
                        raw_holding_errors = model_tables.get(holding_basket.MODEL_NAME)
                        challenge_tables = holding_candidate.selection_error_tables(
                            incumbent_method,
                            base_tables.get(incumbent_method),
                            raw_holding_errors,
                            basket_fingerprint=model_shadow_snap.get("basket_fingerprint") or "",
                        )
                        holding_candidate_errors = (
                            challenge_tables.get(holding_basket.MODEL_NAME) or []
                        )

                        # 018229/270023 保留原 raw holding 挑战，逐基金 6/7 条门槛不变。
                        if code in _HOLDING_CANDIDATE_MIN_SAMPLES:
                            min_samples = _HOLDING_CANDIDATE_MIN_SAMPLES[code]
                            if holding_candidate.has_raw_mae_gain(
                                challenge_tables,
                                incumbent_method,
                                min_samples=min_samples,
                                min_gain_pp=_HOLDING_CANDIDATE_MIN_GAIN_PP,
                            ):
                                challenger = ensemble.select_error_driven_details(
                                    {
                                        incumbent_method: incumbent_rate,
                                        holding_basket.MODEL_NAME: holding_rate,
                                    },
                                    challenge_tables,
                                    methods=(incumbent_method, holding_basket.MODEL_NAME),
                                    min_samples=min_samples,
                                )
                                if (
                                    challenger is not None
                                    and challenger.method == holding_basket.MODEL_NAME
                                ):
                                    est_rate = challenger.rate
                                    driven_correction = challenger.correction
                                    error_driven = True
                                    driven_method = holding_basket.MODEL_NAME
                                    driven_dated_diffs = challenger.dated_diffs
                                    driven_residual_mae = challenger.residual_mae
                                    driven_sample_n = len(challenger.dated_diffs)
                                    est_source = "持仓穿透(海外)"
                                    fx_adjustment_pp, fx_pair = 0.0, None
                                    selected_effective_pair = incumbent_pair

                        # v1.9.43:017730 amp 独立挑战 fit。它只在当前现役来源本身是 fit
                        # 时接管(证据只与 fit 比过)。raw
                        # holding 是否曾赢完全不参与；任一证据/当前报价闸失败都保持原 fit。
                        if (
                            code in _HOLDING_AMP_RUNTIME_CODES
                            and shadow_helper.holding_amp_canary_enabled(code)
                            and incumbent_method == "fit"
                        ):
                            amp_tables = holding_candidate.selection_error_tables(
                                "fit",
                                base_tables.get("fit"),
                                raw_holding_errors,
                                basket_fingerprint=(
                                    model_shadow_snap.get("basket_fingerprint") or ""
                                ),
                            )
                            holding_candidate_errors = (
                                amp_tables.get(holding_basket.MODEL_NAME) or []
                            )
                            amp_decision = holding_candidate.holding_amp_canary_decision(
                                base_tables.get("fit"),
                                raw_holding_errors,
                                basket_fingerprint=(
                                    model_shadow_snap.get("basket_fingerprint") or ""
                                ),
                                min_samples=(
                                    holding_basket.AMP_RUNTIME_CANDIDATE_MIN_SAMPLES[code]
                                ),
                                allow_bias_exception=(
                                    shadow_helper.holding_amp_bias_exception_enabled(code)
                                ),
                            )
                            amp_rate = (
                                safe_finite(holding_rate * amp_decision["beta"])
                                if amp_decision["eligible"] else None
                            )
                            if amp_decision["eligible"] and amp_rate is None:
                                amp_decision["eligible"] = False
                                amp_decision["reason"] = "current_rate_non_finite"
                            model_diag = (entry.get("model_shadow_diag") or {}).get(
                                holding_basket.MODEL_NAME,
                            )
                            if isinstance(model_diag, dict):
                                model_diag["amp_canary"] = {
                                    key: value
                                    for key, value in amp_decision.items()
                                    if key not in {"dates", "dated_diffs"}
                                }
                            if amp_decision["eligible"]:
                                holding_amp_beta = amp_decision["beta"]
                                holding_amp_bias_exception_used = amp_decision[
                                    "bias_exception_used"
                                ]
                                holding_amp_raw_rate = holding_rate
                                holding_amp_display_rate = amp_rate
                                holding_amp_display_source = "持仓穿透·校准(海外)"
                                holding_amp_provenance = {
                                    "raw_candidate": holding_basket.MODEL_NAME,
                                    "raw_formula_version": holding_basket.FORMULA_VERSION,
                                    "raw_basket_fingerprint": (
                                        model_shadow_snap.get("basket_fingerprint") or ""
                                    ),
                                    "display_candidate": holding_basket.AMP_MODEL_NAME,
                                    "display_formula_version": (
                                        holding_basket.AMP_FORMULA_VERSION
                                    ),
                                    "display_beta": round(holding_amp_beta, 6),
                                    "display_bias_exception_used": (
                                        holding_amp_bias_exception_used
                                    ),
                                }
                                est_rate = amp_rate
                                driven_correction = 0.0
                                error_driven = True
                                driven_method = holding_basket.MODEL_NAME
                                driven_dated_diffs = tuple(amp_decision["dated_diffs"])
                                driven_residual_mae = amp_decision["amp_mae"]
                                driven_sample_n = amp_decision["sample_n"]
                                est_source = "持仓穿透(海外)"
                                fx_adjustment_pp, fx_pair = 0.0, None
                                selected_effective_pair = incumbent_pair

        # 误差回测 + 滚动偏移(v0.5.64 起,v1.16.0 随 GSZ 移除收敛成现在的形状):
        # 1) 官方净值到达时,把 pending_estimates 里对应净值日的槽与官方涨幅配对存档,再基于新的
        #    error_history 重算 error_offset。配对有三个入口,互不重复:act.date 这一天(act-based)、
        #    官净窗口里其它已知日期(逐日补配)、今日真发布(is_official_published)。
        # 2) 非官方分支(模型估值)时,把「模型原始 est_rate」按它代表的交易日写入 pending_estimates,
        #    等该交易日的官方净值出来配对;同时把 error_offset 减到 est_rate 上后输出给用户。
        #    pending_estimates 是 dict-keyed-by-nav-date,允许 T、T+1 估值同时挂着、各等各的官方净值:
        #      - key 取 _model_effective_pair:参与拟合的锚报价日(真外盘锚按净值日规则映射);
        #        为空(BOND / 无可用指数)再退 max_price_date。跨市场错位场景(海外 anchor Friday +
        #        A 股 prices Monday)必须用 anchor 自己的日期,否则官方真公布时按 Friday 找、
        #        Monday 槽位配不上 → 样本丢失。
        #    **不是** act.date(「最近官方净值日」)—— 对 T-N 延迟基金,act.date 多日不动。
        #    rate 存 raw(未减 offset)是为了让 history.diff 反映纯模型偏差,offset 不会自我消化。
        #    容量上限 _PENDING_ESTIMATES_MAX 槽,超出时按字符串排序清掉最早 nav_date,
        #    防止永远没出 official 的孤儿槽位(基金清盘 / 数据源故障)让 dict 无界增长。
        # holding β 的展示值已在上面算好，但训练真源必须与 fit β
        # 同口径保留 raw candidate，避免乘性校准自我消化进 history.diff。
        _training_rate = (
            holding_amp_raw_rate
            if holding_amp_display_rate is not None
            else est_rate
        )
        _est_rate_f = safe_finite(_training_rate)
        est_rate_raw = _est_rate_f if _est_rate_f is not None else 0.0
        # 场次保存原始估值的分量。之后的幅度校准或记账台接管只改变展示。
        raw_fx_pp, raw_fx_pair = fx_adjustment_pp, fx_pair
        # ★ v1.10.13 独立 Review 提示 3:上面那个 `0.0` 是**兜底**,不是「今天涨 0%」。
        # row 级必须留成 float(`round(est_rate_raw, 4)` 进 ValuationResult 与 carry,
        # 下游还有 Decimal 金额链,改成 None 会炸一大片消费面),所以改为**显式标记**:
        # 本轮 raw 是不是编出来的。只有这个标记为 False 时,raw 才允许流向
        #   ① pending 槽的 `rate`(它会在官净落账时配对成 error_history 的训练样本)、
        #   ② intraday_pnl_snapshot 的 `est_rate_raw`。
        # 两处都是「假 raw 会被当真证据」的出口,与 record_error_history「diff 不可用就 pop
        # 槽位、不写 history」同一条宁缺勿错的纪律。
        # 模型分支的原料在 _model_inputs 已剔除非有限值;这里是最后一道防线(持仓穿透 / 均值等其它来源)。
        est_rate_raw_fallback = _est_rate_f is None
        # 只标本轮真正中选的算法。持仓折算已含汇率，绝不再把拟合的汇率贡献加一遍。
        holding_fx = (model_shadow_snap or {}).get("us_fx") or {}
        if est_source.removesuffix("(海外)") != "拟合":
            est_fx_mode = (self.FX_MODE_CLOSE_RECOVERY if est_source.startswith("持仓穿透")
                           and holding_fx.get("mode") == self.FX_MODE_CLOSE_RECOVERY else None)
        error_offset = 0.0
        # v1.9.27:训练口径与展示口径分离。est_source 恒为 **raw 训练口径**(写 pending 槽的
        # source、推导 effective_pair 日期);display_source 才是用户看到的标签,fit β 生效时
        # 才变成「拟合·校准」。两者混用会让 error_history 出现「diff 是 raw、source 写校准」
        # 的自相矛盾样本,海外 echo(daily_pnl_service 读槽位 rate+source)也会变成
        # 「raw 数值 + 校准标签」。
        display_source = est_source
        if holding_amp_display_source is not None:
            display_source = holding_amp_display_source
        fit_amp_beta = None
        fit_amp_mae = None
        fit_amp_n = 0
        # v1.12.43:三指数 canary 本轮生效时 = 盖进展示槽的来源证据(公式版本 + 权重 + 训练末日);
        # None = 未生效。与 fit_amp_beta 一样在官方 / 均值 / 休市路径都要读到,故在此初始化。
        convertible_display_model = None
        # v1.15.2:记账台候选本轮接管展示时 = 盖进展示槽的来源证据(实例、候选、公式版本、参数代次、开关段);
        # None = 未生效。同样在官方 / 休市路径都要读到。
        champion_display_model = None
        # 接管期间的展示身份(全局展示策略版本 + 候选 + 开关段),以及现行算法本轮本来要展示的 (值, 标签)。
        champion_display_identity = None
        champion_base_display = None
        # 接管前现行算法的持仓穿透校准上下文 (β, 来源证据):训练槽的终态章与来源证据按它写(只换展示值)。
        champion_base_holding = None
        # 证据账本用的展示标签:跟着现行算法自己的展示标签走,只在候选接管与「不估」这两处纯展示改写时不跟着改
        # (None = 一路没有被这两处改写,就是 display_source 本身)。账本的「是否中选」按它算(Review 第四、五轮)。
        ledger_display_source = None
        # v1.15.2「不估」:展示开关设成 none 的基金,官方净值没公布时页面只回显最近一次官方净值。
        _switch_entry = self._display_switch_entry(code)
        display_no_estimate = bool(_switch_entry is not None and _switch_entry.no_estimate) or mutual_unanchored
        no_estimate_applied = False
        # 必须在此初始化(而非只在模型分支内):官方 / 均值 / 休市归零路径都会读到它。
        fit_amp_dated_diffs = ()
        # v1.9.13 #1:同槽降级覆盖被拦截时置 True —— 收尾 display 盖章段同步跳过,
        # 保住白天全候选轮盖的展示值(否则本轮 fit-based 展示值会污染保留槽的 diff_display)。
        pending_slot_preserved = False
        closed_anchor = False
        keep_prior_display = False
        # 仅债基均值分支会改写；先给所有官方 / 模型路径一个显式默认值，避免收尾盖章
        # 依赖 `est_source == "均值"` 的短路求值才能安全读取。
        mean_on_closed_day = False
        # 官净窗口是清理旧槽的唯一证据：最新官净已经越过、且窗口明确缺少该日时，
        # 该基金实际跳过了这个净值日。转诊断后清槽；窗口外历史与未来槽保持不动。
        known_official_days = official_window.known_dates(act)
        act_pair_date = re.sub(r"\D", "", act.get("date") or "")[:8]
        # 官净到达后的误差配对(清孤儿槽 → 互认改标签 → 当日配对 → 窗口逐日补配)抽成 `pair_official`,
        # 写权模式下由官净流在官净写回后执行,周期不再配对(W2 / W4);开槽守门照旧用上面的已知官净日。
        if not official_mode.write_mode():
            self.pair_official(entry, code=code, name=name, act=act)
        if is_official_published:
            # 官方已发布:effective_date = published_date(该 official rate 真正代表的交易日)。
            # published_date 异常为空时兜底回 nav_date。
            effective_date = published_date or nav_date
            # 与上面当日配对同日同值(槽已弹出时为空操作);写权模式下配对归官净流。
            if not official_mode.write_mode():
                paired = self._record_error_history(
                    entry, published_date, official_pair_rate, est_source, code=code, name=name, act=act,
                )
                if paired:
                    entry["error_offset"] = round(self._compute_error_offset(evaluation.raw_history_for_current_formulas(entry.get("error_history"))), 4)
        else:
            # error_offset 只对真"今日模型估值"路径生效;沿用昨日结算(_resolve_estimated_rate
            # 末尾兜底走 est_source="官方"/"均值",即 echo act.rate)不被基于模型 bias 学出的
            # offset 拖偏 —— 否则会跟 confidence_reason "沿用昨日结算" 数值上矛盾,数据中断时
            # 显示假修正过的"今日估值"误导用户。(v0.5.64 codex P2 五轮)
            # 「均值」是债基弱模型，也应留下可度量样本；它不使用模型偏移，避免把历史
            # 指数候选的校正套到债基均值。只有「官方」回显不创建待配槽。
            if est_source != "官方":
                # ── v1.9.27 fit per-fund 幅度校准 ───────────────────────────────────
                # 只对现役来源是 raw「拟合」的基金生效(持仓穿透中选、均值都不校准)。
                _bare_source = est_source.removesuffix("(海外)")
                _amp_rate = None
                fit_amp_dated_diffs = ()
                if (
                    code in _FIT_AMP_CODES
                    and shadow_helper.fit_amp_enabled()
                    and _bare_source == "拟合"
                ):
                    _fit_tbl = (entry.get("candidate_errors") or {}).get("fit")
                    fit_amp_beta = evaluation.fit_amplitude_beta(_fit_tbl)
                    if fit_amp_beta is not None:
                        _amp_rate = safe_finite(est_rate_raw * fit_amp_beta)
                    if _amp_rate is None:
                        # β 不合格(样本不足 / 方向反 / ≥1 越界)或乘积不可用 → **模块 no-op**,
                        # 落回下面原分支(M3 保留 driven_correction、单 fit 回退保留全局
                        # offset),绝不手算统一的 raw−offset。
                        fit_amp_beta = None
                    else:
                        fit_amp_mae, fit_amp_n = evaluation.fit_amplitude_mae(_fit_tbl)
                        fit_amp_dated_diffs = tuple(
                            evaluation.fit_amplitude_forward_residuals(_fit_tbl))
                # ── v1.12.43 可转债三指数展示 canary ───────────────────────────────────
                # 只接管**境内 raw fit** 的展示(三指数证据只与 sh000832 单锚 fit 比过,不越级覆盖
                # 持仓穿透 / fit β)。训练口径不变:
                # est_rate_raw / pending.rate / 候选误差表仍是 fit,三指数只进 display_rate。
                # 权重或任一腿报价不合格 → None,落回下面原分支(现行 fit + 原 offset 规则)。
                _convertible_rate = None
                _convertible_record = None
                if self._convertible_canary_code(code):
                    if est_source != "拟合":
                        _convertible_reason = f"source_not_fit:{est_source}"
                    elif fit_amp_beta is not None or holding_amp_display_rate is not None:
                        _convertible_reason = "calibrated_display_active"
                    elif strat.get("anchor") != convertible_mix.LEGS["convertible"]:
                        _convertible_reason = "anchor_mismatch"
                    else:
                        _convertible_record = entry.get(cache_schema.CONVERTIBLE_MIX.name)
                        _convertible_rate, _convertible_reason = convertible_mix.live_rate(
                            _convertible_record, prices,
                            act_date=cache_schema.normalized_date(act.get("date")),
                            quote_is_live=candidates.quote_is_live,
                            is_trading_day=trading_calendar.is_trading_day,
                        )
                    self._note_convertible_state(code, _convertible_reason)
                # ── v1.15.2 记账台候选接管展示(展示开关打开的基金)──────────────────────
                # 只换展示值:est_rate_raw / pending.rate / 候选误差表仍是现行算法的,旧冠军的记录不断。
                # 接管的是「本轮本来要展示的模型值或均值」(候选有自己的行情活性与日期闸)。目标净值日必须与现行算法本轮的目标日相同;任何一环不满足 → None,
                # 落回下面原分支,原因只在状态变化时记一条 INFO。
                # 境内实例的候选用本轮行情现算(有权重的因子缺行情时降到跟踪型候选);港股、美股截面的候选
                # 取记账台收盘后冻结的那条预测——盘中还没采样、多场净值日没有预测,都沿用现行算法。
                # 境内实例过了目标净值日的收盘采样窗口同样取冻结的预测,不再现算(锚 ETF 行情行里的净值基期
                # 当晚会换成当天的,再现算就退化成接近 0);读不到记录的那一遍沿用槽里上一遍盖下的章。
                # 过没过窗口按这一遍开始的时刻算(_cycle_champion_now),一遍里各只基金是同一个答案。
                _champion_rate = None
                _champion_model = None
                _champion_pick = self._champion_choice(code)
                if _champion_pick is not None:
                    _champion_target = (selected_effective_pair or self._model_effective_pair(
                        code, strat, nav_date, prices, max_price_date, is_overseas,
                    ))[0]
                    _champion_slots = entry.get("pending_estimates")
                    _champion_rate, _champion_reason, _champion_model = champion_display.display_value(
                        code, _champion_pick, anchor=strat.get("anchor"), prices=prices,
                        target_compact=_champion_target, now=self._cycle_champion_now or _bjt_now_aware(),
                        quote_is_live=candidates.quote_is_live,
                        overseas_source=bool(is_overseas or est_source.endswith("(海外)")),
                        slot=(_champion_slots.get(_champion_target)
                              if isinstance(_champion_slots, dict) else None),
                        policy_version=_DISPLAY_POLICY_VERSION, batches=self._cycle_frozen_batches,
                        **({"mutual_strategy": {**strat, "started": str(entry.get("strategy_ts", ""))}}
                           if mutual else {}),
                    )
                    self._note_champion_state(code, _champion_reason, active=_champion_rate is not None)
                    if champion_display.ledger_unreadable(_champion_reason):
                        self._cycle_champion_unreadable.append(str(code))
                if est_source == "均值":
                    error_offset = 0.0
                    est_rate = est_rate_raw
                elif fit_amp_beta is not None:
                    # 校准生效:est = raw×β,**禁止再叠任何 additive correction**(driven_correction
                    # 与全局 offset 一律归零)—— 乘性与加性叠加既易双校正又无法单独归因。
                    error_offset = 0.0
                    est_rate = _amp_rate
                    display_source = f"拟合·校准{'(海外)' if est_source.endswith('(海外)') else ''}"
                    # FX 同乘 β:该字段的语义是「**最终计入估值**的汇率贡献」,整体缩幅后不同步
                    # 缩放,字段就不再等于它自称的东西(首批 6 只锚均为 A 股、恒为 0,这里是契约)。
                    _fx_amp = safe_finite(fx_adjustment_pp * fit_amp_beta)
                    if _fx_amp is not None:
                        fx_adjustment_pp = _fx_amp
                elif holding_amp_display_rate is not None:
                    # holding β 已在候选挑战段用同窗 forward 证据学得。
                    # 这里只恢复展示值，pending/history 仍消费 est_rate_raw；
                    # 与 fit β 一样禁止再叠加 additive correction。
                    error_offset = 0.0
                    est_rate = holding_amp_display_rate
                elif _convertible_rate is not None:
                    # 三指数是另一模型的直接输出,不叠加 fit 学出的 additive correction(winner bias /
                    # fallback offset 都是 fit 残差,套到三指数上等于用别的模型校它)。
                    error_offset = 0.0
                    est_rate = _convertible_rate
                    display_source = convertible_mix.DISPLAY_SOURCE
                    convertible_display_model = convertible_mix.display_model(_convertible_record)
                elif error_driven:
                    # M3 基础候选继续应用 winner 共同窗 bias。raw holding 是受控早期候选，
                    # 不能凭 6/7 条选择窗口顺带取得 additive correction 权限；它必须改走
                    # 与 fallback 相同的「当前基金 + 精确 source + 20 条 walk-forward」严格闸。
                    # 018229/270023 的门未过时保持 raw，避免选择收益与展示修正混成一个实验。
                    if driven_method == holding_basket.MODEL_NAME:
                        _holding_offset_decision = evaluation.select_fallback_error_offset(
                            entry.get("error_history"), est_source,
                        )
                        error_offset = _holding_offset_decision["offset"]
                        _holding_residuals = [
                            abs(diff - error_offset) for _date, diff in driven_dated_diffs
                        ]
                        driven_residual_mae = finite_mean(_holding_residuals)   # T42:空 / 溢出 → None
                    else:
                        error_offset = driven_correction
                    est_rate = est_rate_raw - error_offset
                else:
                    # v1.9.36:offset 不再因 cache 有一个均值就无条件应用。严格按当前 raw
                    # source 取历史，每个目标日只用更早样本回放 raw vs corrected；至少 20
                    # 个可评分日且价值/偏差/P90/前后窗全过闸才启用。entry.error_offset 继续
                    # 作为原始诊断保存，但不拥有直接改展示值的权限。
                    _offset_decision = evaluation.select_fallback_error_offset(
                        entry.get("error_history"), est_source,
                    )
                    error_offset = _offset_decision["offset"]
                    if error_offset:
                        est_rate = est_rate_raw - error_offset
                ledger_display_source = display_source
                if _champion_rate is not None:
                    # 上面的分支照常跑完 = 现行算法本轮本来要展示的值与标签,先留下(旧冠军照常记账,
                    # 回退才有公平依据),再换成候选的。候选是另一个模型的直接输出:不叠加现行算法学出来的
                    # 偏移,也不带它的幅度校准标记与三指数来源证据。境内候选没有汇率分量;海外候选的值
                    # 已经是人民币口径(记账时按中间价折过),不再单列汇率分量。
                    # 标签按实际展示的那个候选取:缺腿降级后它是跟踪型,不是开关定出的那一个。
                    champion_base_display = (est_rate, display_source)
                    # 持仓穿透的校准上下文属于现行算法:训练槽的终态章与来源证据仍按它写(Review 第二轮 P1-2);
                    # 下面清掉的只是展示用的那一份。
                    champion_base_holding = (holding_amp_beta, holding_amp_provenance)
                    error_offset = 0.0
                    est_rate = _champion_rate
                    display_source = champion_display.source_for_model(_champion_model, est_source)
                    champion_display_model = _champion_model
                    champion_display_identity = champion_display.display_identity(
                        _DISPLAY_POLICY_VERSION, _champion_model)
                    fit_amp_beta = None
                    fit_amp_mae = None
                    fit_amp_n = 0
                    fit_amp_dated_diffs = ()
                    holding_amp_beta = None
                    holding_amp_provenance = {}
                    convertible_display_model = None
                    fx_adjustment_pp, fx_pair = 0.0, None
                # holding 中选时沿用挑战前已经验证相同的 incumbent 日期；其他来源统一走
                # _model_effective_pair。避免新 source 字符串被误当纯 fit 再猜一次日期。
                effective_pair = selected_effective_pair or self._model_effective_pair(
                    code, strat, nav_date, prices, max_price_date, is_overseas,
                )
                est_trading_date, fit_date_pre_shift = effective_pair
                est_day = parse_ymd(est_trading_date)
                # 休市按市场当地日判断，待配对键却可能是上个交易日甚至顺延的净值日。
                # 在整槽替换前保住原始预测、展示身份和各场记录，不能把旧展示配到新的 raw。
                anchor = strat.get("anchor", "sh000300")
                closed_anchor = (
                    anchor in _ANCHOR_CURRENCY and self._anchor_traded_today(strat, prices) is False
                )
                if closed_anchor:
                    local_now = self._now_us_eastern_from_bjt() if anchor.startswith("us") else _now_bjt()
                    quote_day = parse_ymd(fit_date_pre_shift)
                    prior = entry.get("pending_estimates", {}).get(est_trading_date)
                    keep_prior_display = (
                        quote_day is not None and quote_day < local_now.date()
                        and isinstance(prior, dict) and prior.get("nav_date") == est_trading_date
                        and prior.get("display_status") == _DISPLAY_STATUS_RECORDED
                        and safe_finite(prior.get("display_rate")) is not None
                        and self._slot_has_final_quote(prior, anchor, fit_date_pre_shift)
                    )
                    if keep_prior_display:
                        # 不重写预测和展示，仍允许已有参考场补齐汇率证据。
                        self._stamp_fx_recovery(entry, prior, strat)
                try:
                    mean_on_closed_day = (
                        est_source == "均值"
                        and (est_day is None or not trading_calendar.is_trading_day(est_day))
                    )
                except NotImplementedError:
                    # 日期不可解析或覆盖外日历都无法证明开市，债基均值保守不开待配槽。
                    mean_on_closed_day = est_source == "均值"
                candidate_target_date = est_trading_date
                # est_trading_date 即本次估值真正代表的交易日 → 覆盖默认 effective_date
                # (官方未发布时 act.date 是 stale 昨日;settled 当日两者自然相等)。
                effective_date = est_trading_date
                if (
                    est_trading_date
                    and est_trading_date != act_pair_date
                    # A 批 §3.2「已知结果不能再开槽」:目标日已在 actual 证实的官净日集合里
                    # (多日窗口 / base_date,含涨幅不可用的 None 日)→ 结果已知,不开槽。
                    # 典型:服务停跑多日后启动,_model_effective_pair 算出的目标是历史日。
                    and est_trading_date not in known_official_days
                    # v1.10.13 提示 3:raw 是兜底 0.0 时**不开槽** —— 槽里的 `rate` 会在官净
                    # 落账时配对成 error_history / candidate_errors 的训练样本,写一个编出来的
                    # 0.0 等于凭空造一条「今天模型估 0%」的证据,还会拉偏 offset 与择源。
                    # 与 record_error_history「diff 不可用就 pop 槽位、不写 history」同纪律。
                    # 不开槽的下游都已宽容:下面的 display 盖章段本就 `if isinstance(_disp_slot, dict)`
                    # 才盖(缺槽即不盖,宁缺勿错),海外 echo 取槽失败自然回退上一确认。
                    and not est_rate_raw_fallback
                    and not mean_on_closed_day
                    and not keep_prior_display
                ):
                    # 守门(v0.5.66):act.date 这一天刚被 act-based 分支配对并 pop,不能再写 ——
                    # 否则下一轮同一把 key + 同一个官方涨幅会重配一次,error_history 进重复样本。
                    pending = entry.setdefault("pending_estimates", {})
                    # v0.5.67 codex P2 三轮/四轮:升级迁移 + 防误删 lag 期合法 slot。
                    # v0.5.66 旧版本对真外盘 QDII 把 pending key 写到 unshifted 美股 T,
                    # v0.5.67 改写到 next_china_workday(T+1)。升级窗口期 pending 里若残留
                    # v0.5.66 写下的 T 孤儿 slot,需在写新 T+1 时 pop,避免同一笔 NAV 被两个槽各配一次。
                    #
                    # 但仅靠 key 相等无法区分"v0.5.66 旧 unshifted slot"与"前一日 v0.5.67
                    # 写的合法 shifted slot,NAV lag/offline 未配对":两者 key 都是 T,内容相同。
                    # 反例(codex 四轮):pending[20260513] 既可能是 v0.5.66 写于 US 5-13 close,
                    # 也可能是 v0.5.67 在 US 5-12 close 时 shift +1 中国工作日写下的合法 slot。
                    # 区分手段:v0.5.67 写入时多带 `key_shifted` 字段标记 schema 版本,迁移 pop
                    # 守门改为"pre_shift slot 不带该字段才 pop"。v0.5.66 旧物三字段(无该字段)
                    # → 被 pop;v0.5.67 任何路径写的 slot → 带字段 → 保留。
                    # 稳态运行(v0.5.66 旧物被 NAV 公布消化或 _PENDING_ESTIMATES_MAX 兜底剔除后)
                    # 所有 slot 都带字段,本守门自然 noop。
                    # 只有 final 与 pre_shift 不同才触发旧槽迁移。
                    is_key_shifted = bool(fit_date_pre_shift) and fit_date_pre_shift != est_trading_date
                    if (
                        is_key_shifted
                        and fit_date_pre_shift in pending
                        and "key_shifted" not in pending[fit_date_pre_shift]
                    ):
                        pending.pop(fit_date_pre_shift, None)
                    # v1.8.14 M3-2 契约:eligible(coverage≥阈值且单一会计日)**且** basket_nav_date
                    # == 本槽 key 才随槽携带 model_shadow(盘后随主配对入 model_shadow_errors);
                    # 错配 / 不合格只留诊断(model_shadow_diag),绝不入 MAE。同槽已有快照而本轮
                    # 瞬时不合格(报价预算 / 接口抖动)→ 保留既有快照:最新合格值优先,瞬时失败不清空。
                    # codex round-3 P2:整块套 FC_MODEL_SHADOW 门 —— 关停时新快照不写、存量槽的
                    # model_shadow 也不再携带(槽重写即洗掉该键),「瞬时失败保留」让位「关停即熄火」;
                    # 存量槽等到配对的,由 _record_error_history 配对入口同门拦截,两头堵死。
                    prev_slot = pending.get(est_trading_date)
                    # 2026-10 anchor_iopv 影子:盘中记 ref_nav、收盘截面窗口内出快照(纯旁路,
                    # 不影响下面任何现行判定;诊断状态只在变化时写)。
                    anchor_iopv_snap = self._anchor_iopv_capture(
                        entry, strat, prices, est_trading_date, is_overseas,
                    )
                    # 2026-10 holding_top10_v2 影子:目标净值日 = 本槽 key,逐腿对照;只写自己的诊断
                    # 子键与 pending.model_shadow 的 v2 键,raw 快照 / 主选择 / terminal 不读它。
                    holding_v2_snap = {}
                    if shadow_helper.model_shadow_enabled():
                        holding_v2_snap = self._holding_v2_snapshot(code, fx_rates, est_trading_date)
                        if holding_v2_snap:
                            self._record_holding_v2_diag(entry, holding_v2_snap)
                    # 存量槽兼容(v1.9.13 #1「盘后降级覆盖守门」,v1.16.0 起只对旧版本留下的槽还会命中):
                    # 旧槽的候选里带着已退役的 gsz / hybrid 时,本轮只有 fit 就是「候选集合变小」。
                    # 三条件同时成立 → 不覆盖,保留信息更全的旧槽(收盘快照语义),与退役前逐字相同:
                    #  1) 境内(非 is_overseas):海外凌晨尾盘捕捉依赖同槽覆盖,不拦;
                    #  2) 本轮候选集合 ⊂ 旧槽候选集合(只认现役 + 已退役的基础候选名,其它键不参与);
                    #  3) 行情已定格:本轮每个候选的值与旧槽快照一致(round4 同精度)。盘中行情在动 → 照常覆盖。
                    # 新版本自己写的槽只有 fit,集合相等,永远不命中;这里只按名字认旧槽,不恢复退役候选的计算。
                    # 旧槽无 candidates 键 / 脏类型 → 按空集处理 → 照旧覆盖,脏槽自愈;脏候选值比较不过 → 覆盖。
                    _new_methods = frozenset(
                        k for k, v in candidate_rates.items() if v is not None
                    )
                    _prev_candidates = (
                        prev_slot.get("candidates") if isinstance(prev_slot, dict) else None
                    )
                    if not isinstance(_prev_candidates, dict):
                        _prev_candidates = {}
                    _prev_methods = frozenset(
                        k for k in _prev_candidates if k in _SLOT_GUARD_METHODS
                    )

                    def _same_snapped_rate(k):
                        prev_v = _prev_candidates.get(k)
                        # 只认真数值(不接受 "0.5");超大整数通得过 isinstance 而在 float() 崩,走 safe_finite。
                        if isinstance(prev_v, bool) or not isinstance(prev_v, (int, float)):
                            return False
                        prev_f = safe_finite(prev_v)
                        if prev_f is None:
                            return False
                        return abs(round(candidate_rates[k], 4) - prev_f) < 1e-9

                    _preserve_legacy_full_slot = (
                        not is_overseas
                        and bool(_new_methods)
                        and _new_methods < _prev_methods
                        and all(_same_snapped_rate(k) for k in _new_methods)
                    )
                    # v1.15.2:终态章是训练槽的事,按现行算法本来要展示的标签与 β 判,不认候选接管后的展示标签。
                    _current_terminal = self._terminal_holding_selection(
                        code, est_trading_date, est_source, model_shadow_snap,
                        display_source=(
                            champion_base_display[1] if champion_base_holding is not None else display_source
                        ),
                        amp_beta=(
                            champion_base_holding[0] if champion_base_holding is not None else holding_amp_beta
                        ),
                        bias_exception_used=holding_amp_bias_exception_used,
                    )
                    _preserve_terminal = (
                        self._terminal_holding_slot_allowed(
                            entry, code, est_trading_date, prev_slot,
                        )
                        and _current_terminal is None
                    )
                    # FX 保底轮只在「同一场已经有正常收盘证据」时保留旧槽。前一场 fresh
                    # 映射到同一净值日仍须让当前 fallback 场写入；同场只有 inflight 快照时也须
                    # 由收盘 fallback 替换并打学习闸，不能把盘中值留给后续配对学习。
                    _prev_same_session = (
                        overseas_sessions.session_records(prev_slot).get(fit_date_pre_shift)
                        if isinstance(prev_slot, dict) and fit_date_pre_shift else None
                    )
                    _preserve_learnable_from_fx_fallback = (
                        est_fx_mode in self._FX_FALLBACK_MODES
                        and isinstance(prev_slot, dict)
                        and not prev_slot.get("learning_block")
                        and not overseas_sessions.slot_has_fallback_provenance(prev_slot)
                        and isinstance(_prev_same_session, dict)
                        and _prev_same_session.get("phase") == overseas_sessions.PHASE_CLOSED
                        and _prev_same_session.get("final_quote") is True
                        and not overseas_sessions.session_fx_conflicts(_prev_same_session, entry)
                        and _prev_same_session.get("fx_mode", overseas_sessions.FX_MODE_FRESH)
                        == overseas_sessions.FX_MODE_FRESH
                    )
                    if (
                        _preserve_terminal
                        or _preserve_learnable_from_fx_fallback
                        or _preserve_legacy_full_slot
                    ):
                        pending_slot_preserved = True
                    else:
                        prev_model_shadow = (
                            prev_slot.get("model_shadow") if isinstance(prev_slot, dict) else None
                        )
                        model_shadow_out = None
                        if shadow_helper.model_shadow_enabled():
                            # 2026-10:按 model 合并(_merge_model_shadow_out)。raw 的入槽条件与沿用
                            # 语义逐字不变;其它影子模型各自合格才写、各自沿用,互不洗键。
                            fresh_model_shadow = {}
                            if (
                                model_shadow_snap.get("eligible")
                                and model_shadow_snap.get("basket_nav_date") == est_trading_date
                                and _holding_snapshot_quotes_are_fresh(model_shadow_snap)
                                and not holding_basket.us_fx_issue(model_shadow_snap, fx_rates)
                            ):
                                fresh_model_shadow[holding_basket.MODEL_NAME] = {
                                    k: model_shadow_snap.get(k) for k in _HOLDING_PENDING_FIELDS
                                }
                            if (
                                holding_v2_snap.get("eligible")
                                and holding_v2_snap.get("basket_nav_date") == est_trading_date
                                and str(holding_v2_snap.get("basket_fingerprint") or "").strip()
                                and _holding_snapshot_quotes_are_fresh(holding_v2_snap)
                                and not holding_basket.us_fx_issue(holding_v2_snap, fx_rates)
                            ):
                                fresh_model_shadow[holding_basket.V2_MODEL_NAME] = {
                                    k: holding_v2_snap.get(k) for k in _HOLDING_V2_PENDING_FIELDS
                                }
                            if anchor_iopv_snap:
                                fresh_model_shadow[anchor_iopv.MODEL_NAME] = {
                                    k: anchor_iopv_snap[k]
                                    for k in anchor_iopv.PENDING_FIELDS if k in anchor_iopv_snap
                                }
                            model_shadow_out = _merge_model_shadow_out(
                                prev_model_shadow, fresh_model_shadow,
                                carry_models=_model_shadow_carry_models(),
                                sticky_models=_MODEL_SHADOW_STICKY_MODELS,
                            )
                        if (
                            holding_basket.MODEL_NAME not in (model_shadow_out or {})
                            and model_shadow_snap
                        ):
                            logger.debug(
                                "holding_top10 未入槽 %s:eligible=%s basket_nav_date=%s 槽key=%s 诊断=%s",
                                code, model_shadow_snap.get("eligible"),
                                model_shadow_snap.get("basket_nav_date"), est_trading_date,
                                model_shadow_snap.get("diagnostics"),
                            )
                        # v1.8.16 影子写入闸:us* 真外盘影子候选按「session(候选报价 p_date,美东
                        # 日历日)→ 净值日」== 本槽 key 才随槽携带(nav_alignment choke point,对齐
                        # M3 的 basket_nav_date == 槽 key 契约)。拦两类错日样本:北京白天 us 报价还
                        # 是昨夜 session(归上一净值日,不归今槽);美股假日晚报价残留最近一场 stale
                        # session(2026-07-03 影子 diff −0.888 案)。域内候选 p_date 本就是 A 股交易
                        # 日不经此闸;hk 真外盘不在实证范围亦不经。影子样本宁缺勿错。
                        shadow_out = {}
                        if shadow_rates:
                            _shadow_mode = nav_alignment.us_nav_day_mode(code)
                            for _qt, _cand_rate in shadow_rates.items():
                                if _qt in _ANCHOR_CURRENCY and str(_qt).startswith("us"):
                                    _sess = str((prices.get(_qt) or {}).get("date") or "")[:8]
                                    if nav_alignment.us_session_nav_date(_sess, _shadow_mode) != est_trading_date:
                                        continue
                                shadow_out[_qt] = _cand_rate
                        us_inflight = _us_inflight_shadows(prev_slot, shadow_out, prices, fx_rates)
                        # v1.10.20 T77:同 key 旧槽里已入过的影子快照,本轮算不出**不再整键洗掉**。
                        # 上面三道门(_shadow_snapshot 的 FX 新鲜度闸 / 报价缺失 / v1.8.16 写入闸)都是
                        # 「本轮拿不到可信新值」,不是「旧值错了」—— 旧值写入时已过同一套门,且槽 key 相同
                        # = 同一净值日的合法快照。与下方 model_shadow「瞬时失败保留 prev」同策略,但按候选
                        # 逐 key 补(影子 dict 各候选独立;域内候选算得出、us 候选缺 FX 时整键不空,
                        # whole-or-prev 兜不到)。2026-09-04 起 017730(sh513100 代理锚,主 fit 不需 FX、槽
                        # 照常重写)的 usNDX 影子被 04:02 / 05:02 / 07:4x 等 FX 不新鲜轮次洗掉、白天切 carry
                        # 后旧槽不再重写补不回,配对时无 shadow → 样本停更。保留的是最后一次成功值,可能早于
                        # 收盘，故美股还须携带盘中标记，配对时逐项排除。
                        # 与 model_shadow 同款关停语义(Review R1 P3-1):FC_SHADOW_ANCHORS=0 时不沿用 ——
                        # 「瞬时失败保留」让位「关停即熄火」,槽重写自然洗键;存量槽由配对侧剥键兜底。
                        _prev_shadow = (
                            prev_slot.get("shadow")
                            if isinstance(prev_slot, dict) and shadow_helper.shadow_enabled() else None
                        )
                        if isinstance(_prev_shadow, dict):
                            for _qt, _prev_rate in _prev_shadow.items():
                                # 只认真数值(与 _same_snapped_rate 同守门:拒 bool / 串;超大整数交 safe_finite)。
                                if (_qt in shadow_out or not isinstance(_qt, str)
                                        or isinstance(_prev_rate, bool)
                                        or not isinstance(_prev_rate, (int, float))):
                                    continue
                                _prev_f = safe_finite(_prev_rate)
                                if _prev_f is not None:
                                    shadow_out[_qt] = _prev_f
                        # 同 nav_date 再估值就覆盖(同一交易日多次 monitor 取最新);
                        # 不同 nav_date 各占槽位,互不影响,等各自 official 公布。
                        # `key_shifted` 字段同时充当 schema 版本标记:存在即"v0.5.67+ 写入"。
                        # 持仓穿透可以独立中选。参考拟合只供场次和诊断使用，不生成可配对的候选样本。
                        learning_candidates = {
                            k: round(v, 4) for k, v in candidate_rates.items()
                            if v is not None and not (
                                k == "fit" and candidate_fx.get("_fit_fx_mode") == self.FX_MODE_NEUTRAL_REFERENCE
                            )
                        }
                        pending[est_trading_date] = {
                            "rate": est_rate_raw,
                            "nav_date": est_trading_date,
                            "source": est_source,
                            # v1.10.14:本槽最后一次写入的**北京**时刻("YYYY-MM-DD HH:MM")。
                            # 纯展示元数据 —— 估值列的美股在途分支据此给出「截至 HH:MM」
                            # (槽里没有别的时间戳,而 row 的 est_time 在 21:30~24:00 被隔夜
                            # carry 冻结回今晨快照、不能代表这一场在途盘)。
                            # 消费面已核:evaluation.record_error_history /
                            # record_candidate_errors / record_shadow_errors /
                            # record_model_shadow_errors 都是按白名单 .get() 取键后**另建**
                            # record dict,多一个键不进证据/配对契约;cache_schema 的
                            # PENDING_ESTIMATES 无字段级 schema,scripts/prune_orphan_cache
                            # 只 len(pending)。故只增不改其它键。
                            "updated_at": _now_bjt().strftime("%Y-%m-%d %H:%M"),
                            # v1.9.3 #6:最终展示值 display_rate **不在此处写** —— 此时休市归零 /
                            # 隔夜 carry 回放等后处理还没跑,rate − correction 不一定是用户看到的数
                            # (codex round-1 P1-2 探针:页面 0.5,槽存 9.9)。展示值在 estimate_one
                            # 收尾、全部后处理完成后按 effective_date 回写(见下方 display 盖章段)。
                            "key_shifted": is_key_shifted,
                            # v1.9.30 双版本轴:候选公式变更清 active evidence；展示策略变更
                            # 只分段 diff_display、不清 error_history。新槽默认「未获归因」，
                            # 收尾真实盖章或休市摘除会改成对应终态。
                            "candidate_versions": {
                                k: _CANDIDATE_FORMULA_VERSIONS[k]
                                for k, v in candidate_rates.items()
                                if k in _CANDIDATE_FORMULA_VERSIONS and v is not None
                            },
                            "display_policy_version": _DISPLAY_POLICY_VERSION,
                            "display_status": _DISPLAY_STATUS_UNATTRIBUTED,
                            # M2:候选 raw 涨幅快照,盘后随主配对(record_error_history)逐候选入
                            # candidate_errors。只存非 None 候选,缩小 cache;老槽无此键向后兼容。
                            "candidates": learning_candidates,
                            **({"us_inflight_shadows": us_inflight} if us_inflight and shadow_out else {}),
                            # v1.8.0:影子锚候选 would-be fit 快照,同槽随主配对入 shadow_errors。
                            # 空(无候选 / 关闭 / 全不可用 / v1.8.16 写入闸全拦,**且**同 key 旧槽无可沿用值,
                            # v1.10.20 T77)则省略键,老槽无此键向后兼容。
                            **({"shadow": {k: round(v, 4) for k, v in shadow_out.items()}} if shadow_out else {}),
                            # v1.8.14 M3:holding_top10 模型影子(只带 M2 配对消费面字段);
                            # 空则省略键,老槽无此键向后兼容。
                            **({"model_shadow": model_shadow_out} if model_shadow_out else {}),
                            # v1.9.43:amp 中选槽同时固化 raw 训练模型与 display 乘性模型。
                            # 数值仍由 rate(raw) / 收尾 display_rate(display)各自承载。
                            # v1.15.2:候选接管时仍写现行算法的那一份(训练槽不随展示换)。
                            **(champion_base_holding[1] if champion_base_holding is not None
                               else holding_amp_provenance),
                            # v1.9.36:只给已通过主选择且相关市场均收盘的 holding 候选盖终态章。
                            # 后续同 target 的 fit-only 轮次保留整槽，避免最终误差样本被降级来源
                            # 覆盖；UI carry / effective_date 仍走既有链路，汇总归属不变。
                            **({_HOLDING_TERMINAL_KEY: _current_terminal} if _current_terminal else {}),
                            # 回补记录来源但正常学习。中性参考另带 learning_block，四张误差表均不写。
                            **({"fx_mode": est_fx_mode,
                                **({"learning_block": self._FX_LEARNING_BLOCK[est_fx_mode]}
                                   if est_fx_mode in self._FX_LEARNING_BLOCK else {})}
                               if est_fx_mode in self._FX_FALLBACK_MODES else {}),
                        }
                        # v1.12.23 D17:境内槽本轮重建后，除收尾盖章维护的展示键外与旧槽同一份内容时沿用旧
                        # updated_at —— 收盘后估值定格，每分钟翻一次的时间戳会让值没变的分片整片重写。境内槽的
                        # updated_at 不进页面(「截至 HH:MM」只取海外在途槽),海外槽照旧逐轮刷新。
                        if not is_overseas and _slot_content_unchanged(prev_slot, pending[est_trading_date]):
                            pending[est_trading_date]["updated_at"] = prev_slot["updated_at"]
                        # 海外分场记录(方案 §3/§4):旧槽场次搬入新槽,本轮若是真外盘 us 锚的
                        # fit 路径则按美东 session 日幂等写一条;返回 session_date 供收尾
                        # display 盖章成对绑定(carry 回放轮不盖,见收尾段)。
                        # v1.10.23:场次记录要的 FX 诊断元数据 —— L2 命中时本轮已由
                        # _fx_fallback_mode_and_adj 存进 _cycle_fx_recovery_meta(不重算判定);
                        # fit 候选自身的层/FX 分量来自 candidate_fx(§6 的 270023 改记 fit 用)。
                        _fit_fx_pp, _fit_fx_pair = candidate_fx.get("fit", (0.0, None))
                        _fx_meta = {
                            "record": self._cycle_fx_recovery_meta.get((code, fit_date_pre_shift)),
                            "fit_fx_pp": _fit_fx_pp,
                            "fit_fx_pair": _fit_fx_pair,
                            "fit_fx_mode": candidate_fx.get("_fit_fx_mode"),
                            "holding_fx": holding_fx,
                        }
                        session_written = self._record_overseas_session(
                            code=code, name=name, strat=strat, is_overseas=is_overseas,
                            prev_slot=prev_slot, new_slot=pending[est_trading_date],
                            est_trading_date=est_trading_date, session_date=fit_date_pre_shift,
                            est_rate_raw=est_rate_raw, est_source=est_source,
                            candidate_versions=pending[est_trading_date].get("candidate_versions"),
                            fx_adjustment_pp=raw_fx_pp, fx_pair=raw_fx_pair, prices=prices,
                            updated_at=pending[est_trading_date]["updated_at"],
                            fx_mode=est_fx_mode, fx_recovery_meta=_fx_meta,
                            candidate_rates=candidate_rates, entry=entry,
                        )
                        # §5.5 槽级 FX 补算:该目标槽若已存在 fx_known=False 的参考场、且本轮
                        # 有新鲜 FX、且槽尚无 level_after → 记一对 (before, after) 价位,
                        # 供 derive_target_accumulation 做整段补算(不分配到任何一场)。
                        if mutual and (regions.is_real_hk_anchor(anchor) or _core_config.is_domestic_qt(anchor)):
                            market = "hk" if regions.is_real_hk_anchor(anchor) else "cn"
                            if mutual_sessions.close_stamp(prices.get(anchor), market, est_trading_date, _now_bjt()):
                                pending[est_trading_date][f"{market}_close"] = {
                                    "anchor": anchor, "session_date": est_trading_date,
                                }
                        elif isinstance(anchor, str) and anchor.startswith("hk") and self._hk_final_quote(anchor, prices, fit_date_pre_shift):
                            pending[est_trading_date]["hk_close"] = {
                                "anchor": anchor, "session_date": fit_date_pre_shift,
                            }
                        self._stamp_fx_recovery(entry, pending[est_trading_date], strat)
                        _prev_ms_models = (
                            prev_model_shadow if isinstance(prev_model_shadow, dict) else {}
                        )
                        if (
                            holding_basket.MODEL_NAME in (model_shadow_out or {})
                            and holding_basket.MODEL_NAME not in _prev_ms_models
                        ):
                            _ms = model_shadow_out.get(holding_basket.MODEL_NAME) or {}
                            logger.info(
                                "holding_top10 影子入槽 %s(%s):key=%s rate=%s coverage=%s basket_nav_date=%s",
                                code, name, est_trading_date, _ms.get("rate"),
                                _ms.get("quote_coverage_ratio"), _ms.get("basket_nav_date"),
                            )
                        # 容量限幅:超过 _PENDING_ESTIMATES_MAX 个 nav_date 时按
                        # "v0.5.66 旧物(无 key_shifted 字段)优先 → 同类最早 nav_date 优先"
                        # 剔除。v0.5.66 → v0.5.67 升级窗口期残留的孤儿 slot 永远等不到
                        # 配对(jzrq 已迁移到 T+1),应在容量裁剪时优先清掉;稳态(全是
                        # v0.5.67+ 写的 slot)时退化为按时间最早剔除,行为不变。
                        # "YYYYMMDD" 字符串排序 == 时间排序(每条都是 8 字符紧凑格式)。
                        # (v0.5.68 W2)
                        if len(pending) > _PENDING_ESTIMATES_MAX:
                            excess = len(pending) - _PENDING_ESTIMATES_MAX
                            legacy = sorted(
                                k for k, v in pending.items()
                                if not (isinstance(v, dict) and "key_shifted" in v)
                            )
                            modern = sorted(k for k in pending if k not in set(legacy))
                            for stale in (legacy + modern)[:excess]:
                                pending.pop(stale, None)

        # —— 估值维度(不含持仓)——
        # v1.9.3 #1:官方 rate 已烙进 act_nav 时不得再乘一次(实测双算:act.nav=1.10 当日净值 +
        # 官方涨幅 10% 输出 1.21,正确值 1.10)。来源是「官方」的两种形态都属此类:
        #   - 今日官净已公布(act 即当日 NAV,published_date == nav_date == act.date);
        #   - stale 官方 echo 兜底(_resolve_estimated_rate 末尾 est_rate=act.rate,该涨幅就是
        #     act.date 当天的,act_nav 已含)。
        # 模型/均值路径 act_nav 是昨日净值,乘法本就正确,不动。
        # (v1.16.0 之前还有第三种:盘中估值 GSZ 的已结算值比 act 新一天,要拿 act_nav 前滚;GSZ 移除后不存在。)
        # v1.15.2「不估」:官方净值没公布时,展示回到「回显最近一次官方净值」那一态(与估值失败时的末端兜底
        # 同形:标签「官方」、不是当日真估值、没有区间),不出模型估值。训练口径不动——est_source、待配对槽的
        # rate / source / candidates 与候选误差表上面已按现行算法写完;这里只换展示字段。官方净值已公布时
        # 本来展示的就是官方值,不需要处理。
        if display_no_estimate and not is_official_published:
            _echo = official_sanity.display_rate(act)
            official_rate_unusable = _echo is None
            no_estimate_applied = True
            ledger_display_source = display_source          # 改写之前现行算法自己的展示标签
            est_rate = _echo if _echo is not None else 0.0
            est_rate_raw = est_rate
            est_rate_raw_fallback = True
            error_offset = 0.0
            display_source = "官方"
            effective_date = nav_date
            fit_amp_beta = None
            fit_amp_mae = None
            fit_amp_n = 0
            fit_amp_dated_diffs = ()
            holding_amp_beta = None
            holding_amp_provenance = {}
            convertible_display_model = None
            champion_display_model = None
            champion_display_identity = None
            champion_base_display = None
            fx_adjustment_pp, fx_pair = 0.0, None
        act_nav = D(act["nav"])
        est_rate_d = D(est_rate)
        official_rate_in_act = no_estimate_applied or est_source == "官方"
        if official_rate_in_act:
            est_nav = act_nav
        else:
            est_nav = act_nav * (_D_ONE + est_rate_d / _D_HUNDRED)
        # 互认份额的名称说明不了投资市场，统一归互认桶；市场分组另由登记或用户设置决定。
        region = "MRF" if mutual else self._classify_region(name)
        # anomaly:空仓(has_position=False)不参与判定 —— 用 _D_ONE/_D_ZERO 当 shares 占位,
        # _anomaly_flag 只看其零/非零,与传真实份额等价。
        anomaly = self._anomaly_flag(
            est_rate, act, "官方" if no_estimate_applied else est_source,
            _D_ONE if has_position else _D_ZERO)
        # v0.5.47: is_today_real=False 表示官方/均值 fallback(echo 昨日 act.rate),前端降级展示。
        # v1.15.2:记账台候选接管了展示(含原本走均值的基金)时,展示的是当轮模型产出,按真估值处理。
        is_today_real = (
            est_source not in ("官方", "均值") or champion_display_model is not None
        ) and not no_estimate_applied


        market_closed_today = None
        # review HIGH:门只用精确信号 `_anchor in _ANCHOR_CURRENCY`,**不**叠名称启发式 is_overseas ——
        #   is_overseas 由 _OVERSEAS_NAME_KEYS(名称关键词)判,与 anchor 赋值用的 anchor_catalog.OVERSEAS_RULES 是
        #   两套不同关键词,会发散:名为「易方达美国500」「工银H股指数」的基金 anchor=usINX/hkHSI(∈
        #   _ANCHOR_CURRENCY)但 is_overseas=False(名称无「标普/港/恒生」等),旧门 `and is_overseas` 会让
        #   这类基金休市日漏归零 —— 正是 P0 的子集。anchor 才是精确信号,内层 `_anchor in _ANCHOR_CURRENCY`
        #   对 A 股 anchor(sh*/sz*)自然为 False,不会误杀。
        if is_today_real:
            _anchor = strat.get("anchor", "sh000300")
            if closed_anchor:
                is_today_real = False
                market_closed_today = "美股" if _anchor.startswith("us") else ("港股" if _anchor.startswith("hk") else "海外")
                # review 簇(用户选后端归零):休市 = 今日市场无交易,展示用估值一并归零 —— 否则
                #   est_rate/est_nav/est_rate_raw 仍是 stale 周五回声,FundCard/桌面表/移动列表/汇总涨跌家数/
                #   详情抽屉净值/原始估值 6 处照样把虚构涨幅当"估值"大字显示。est_nav=act_nav(无变动),
                #   fx 同归零。★ pending_estimates 已在本段**之前**按原始 fit 写入(盘后配对样本),此处归零
                #   只动展示字段,不影响 error_history T+1 配对;band 在下方按 is_today_real=False 自然置 None。
                est_rate = 0.0
                est_rate_raw = 0.0
                est_nav = act_nav
                fx_adjustment_pp = 0.0
                fx_pair = None
                # v1.9.27:展示已归零 = 没有校准任何东西,校准标签与 β/残差字段一并摘除,
                # 否则下面 confidence 会拿 fit_amp_mae 去判定一个恒 0 的展示值,详情页也会
                # 显示「走势模型(校准)· β=0.93」却配一个 0.00% 的估值。
                display_source = est_source
                ledger_display_source = est_source          # 休市归零没设开关时也会走:账本跟着
                fit_amp_beta = None
                fit_amp_mae = None
                fit_amp_n = 0
                fit_amp_dated_diffs = ()
                convertible_display_model = None
                champion_display_model = None
                champion_display_identity = None
                champion_base_display = None
                # v1.9.3 codex P1-2:休市定判后当日展示已归零,槽位展示值不可归因 —— 若同槽
                # 被今晨更早一轮(休市判定前的冷启动 grace 期)盖过 display_rate,摘除之,
                # 配对侧不产出展示误差(宁缺勿错)。收尾盖章段按 is_today_real=False 也不会重写。
                _closed_slot = entry.get("pending_estimates", {}).get(est_trading_date)
                if (isinstance(_closed_slot, dict) and not keep_prior_display
                        and est_trading_date not in known_official_days):
                    # v1.9.27 codex review:展示字段是**一组**,只摘 display_rate 会留下
                    # 「无展示值、却有校准标签和 β」的半组残骸,与成对盖章契约不一致。
                    for _k in (
                        "display_rate", "display_source", "fit_amp_beta",
                        *_HOLDING_AMP_PROVENANCE_FIELDS, *_DISPLAY_BAND_FIELDS,
                        _CONVERTIBLE_DISPLAY_MODEL_KEY, "display_anchor", *champion_display.BASE_SLOT_KEYS,
                    ):
                        _closed_slot.pop(_k, None)
                    _closed_slot["display_policy_version"] = _DISPLAY_POLICY_VERSION
                    _closed_slot["display_status"] = _DISPLAY_STATUS_MARKET_CLOSED
                    # 海外分场记录:与槽级摘章同步,本轮那一场的 display 也摘除(成对契约)。
                    if session_written:
                        _closed_rec = overseas_sessions.session_records(_closed_slot).get(session_written)
                        if isinstance(_closed_rec, dict):
                            for _k in ("display_rate", "display_source",
                                       "display_policy_version", "fit_amp_beta"):
                                _closed_rec.pop(_k, None)
        # v0.5.55:可信度三档。v1.9.3 #2:dev_info 走有效真源(实测 fit MAE 优先),
        # confidence 与 band 兜底口径一致。
        dev_info = self._effective_deviation(code, cache)
        # v1.12.43:三指数展示时,区间与可信度只看三指数自己实际展示过的日子(误差表 diff_display);
        # raw diff 是现行 fit 的误差,不描述三指数展示值。
        convertible_residual_rows = []
        convertible_residual_mae = None
        if convertible_display_model is not None:
            convertible_residual_rows = convertible_mix.display_residuals(
                entry.get("error_history"), policy_version=_DISPLAY_POLICY_VERSION,
            )
            convertible_residual_mae = convertible_mix.display_residual_mae(
                convertible_residual_rows,
                recent_n=_BAND_RECENT_N, min_samples=_CANDIDATE_ERROR_MIN_SAMPLES,
            )
        # v1.15.2:记账台候选展示时同理,只看它在这一段开关里实际展示过的日子。
        champion_residual_rows = []
        champion_residual_mae = None
        if champion_display_model is not None:
            champion_residual_rows = champion_display.display_residuals(
                entry.get("error_history"), policy_version=champion_display_identity,
                model=champion_display_model,
            )
            champion_residual_mae = champion_display.display_residual_mae(
                champion_residual_rows,
                recent_n=_BAND_RECENT_N, min_samples=_CANDIDATE_ERROR_MIN_SAMPLES,
            )
        # v1.9.6 P2-3:anomaly 不再传入 —— 拆义为纯展示波动提示,confidence 只由实测误差链驱动。
        confidence, confidence_reason = self._classify_confidence(
            # v1.9.27:判定看**展示口径** —— 「拟合·校准」要走校准残差那条链;
            # selected_residual_mae 同步换 fit_amp_mae(暖机期 n<8 时它是 None,
            # classify_confidence 据此保守沿用 raw fit_mae,门槛不放宽)。
            # v1.12.43:「拟合·三指数」同理换三指数展示残差(暖机期同样 None、沿用 raw fit_mae)。
            display_source,
            dev_info,
            is_official_published=is_official_published,
            selected_residual_mae=(
                champion_residual_mae if champion_display_model is not None
                else fit_amp_mae if fit_amp_beta is not None
                else convertible_residual_mae if convertible_display_model is not None
                else driven_residual_mae
            ),
        )
        if no_estimate_applied:
            confidence, confidence_reason = "low", (
                "尚未核实参照指数,只显示最近一次官方净值" if mutual_unanchored
                else "已设为不估值,只显示最近一次官方净值")
        if (
            driven_method == holding_basket.MODEL_NAME
            and driven_sample_n < _HOLDING_CANDIDATE_FULL_CONFIDENCE_SAMPLES
            and not no_estimate_applied
        ):
            confidence = "low"
            confidence_reason = (
                f"持仓穿透前向样本 {driven_sample_n}/"
                f"{_HOLDING_CANDIDATE_FULL_CONFIDENCE_SAMPLES}，提前试用"
            )
        # v0.5.64 P1-4 区间 band:仅真模型估值路径算;stale fallback("官方"/"均值")置 None。
        history_list = evaluation.raw_history_for_current_formulas(entry.get("error_history"))
        fit_mae_val = (dev_info or {}).get("fit_mae") if isinstance(dev_info, dict) else None
        # v1.9.13 #2:FOF 类基金(披露滞后、底层不可见)band 用 robust 统计(MAD/median,
        # 抗单日尾部误差),且当日估值幅度超近窗官方区间时降置信(见下方 guard)。
        is_fof = regions.is_fof_like(name)
        if is_today_real:
            # v1.9.3 #4:band 传入本次真正应用的修正量(误差驱动 correction / 全局 offset,
            # 未修正为 0.0)—— 残差口径 = 展示值的实际不确定性,含未修完的系统性偏差。
            # v1.9.6 P2-2 → round-9:误差驱动路径 band 使用 selector 返回的 winner **实际共同
            # 日期证据窗** —— 只按 method 回读 candidate_errors[winner] 仍会混入 winner 独有的
            # 更新日期,与 correction 的共同窗错位,区间可假窄/虚宽。
            # error_history 是「历次已选源」混合表(winner 随日切换),其 mean 减 winner 专属
            # correction 是口径错配:数值巧合抵消时 band 塌到下限假精确、反向错配则虚宽。
            # 回退阶梯路径不变:corr=全局 offset 本就从 error_history 学出,口径自洽。
            # winner 表样本严格 ≤ error_history(同配对机械子集);误差驱动资格窗 ≥8 个共同日期
            # (_CANDIDATE_ERROR_MIN_SAMPLES)⇒ winner 表 ≥8 > _BAND_MIN_SAMPLES=5,不足回退
            # 不发生,cold_start 后缀(error_history<5)在 driven 命中时也不可能出现。
            if champion_display_model is not None:
                # v1.15.2:记账台候选展示的区间只吃它自己的展示误差;不足最少样本数不给区间,
                # 不退回现行算法的误差表。候选不叠任何修正量,已应用修正量传 0.0。
                band_val, band_src, band_n = self._compute_estimate_band(
                    champion_residual_rows, None, 0.0, robust=is_fof)
                if band_src and band_src.startswith("error_history_resid"):
                    band_src = band_src.replace("error_history_resid", champion_display.BAND_SOURCE, 1)
            elif fit_amp_beta is not None:
                # v1.9.27:校准口径 band 只吃**校准残差**(与实时应用严格同门控的 forward
                # 序列),口径与展示值 raw×β 一致。★ 残差不足 _BAND_MIN_SAMPLES 时**不给
                # band**,绝不退回 error_history(raw 混合表,另一个模型)——所以 fit_mae
                # 兜底参数显式传 None,让 compute_estimate_band 自然返回 (None, None, 0)。
                # error_offset 此时恒为 0.0(校准生效即归零 additive correction),
                # 传入即「残差已是最终展示口径、未再修正」。
                band_val, band_src, band_n = self._compute_estimate_band(
                    [{"date": _d, "diff": _v} for _d, _v in fit_amp_dated_diffs],
                    None, error_offset, robust=is_fof)
                if band_src and band_src.startswith("error_history_resid"):
                    band_src = band_src.replace("error_history_resid", "fit_amp_resid", 1)
            elif convertible_display_model is not None:
                # v1.12.43:三指数展示的区间只吃它自己的展示误差;不足 _BAND_MIN_SAMPLES 条不给区间,
                # 不退回 raw 混合表(那是现行 fit 的误差)—— fit_mae 兜底显式传 None。三指数不叠
                # 任何 additive correction,已应用修正量传 0.0。
                band_val, band_src, band_n = self._compute_estimate_band(
                    convertible_residual_rows, None, 0.0, robust=is_fof)
                if band_src and band_src.startswith("error_history_resid"):
                    band_src = band_src.replace("error_history_resid", "convertible_mix_resid", 1)
            elif error_driven and driven_method:
                band_history = [
                    {"date": date_str, "diff": diff}
                    for date_str, diff in driven_dated_diffs
                ]
                band_val, band_src, band_n = self._compute_estimate_band(
                    band_history, fit_mae_val, error_offset, robust=is_fof)
                # robust 变体("error_history_resid_robust")保持后缀重命名(v1.9.13 #2)。
                if band_src and band_src.startswith("error_history_resid"):
                    band_src = band_src.replace(
                        "error_history_resid", "winner_errors_resid", 1)
            else:
                band_val, band_src, band_n = self._compute_estimate_band(
                    history_list, fit_mae_val, error_offset, robust=is_fof)
        else:
            band_val, band_src, band_n = None, None, 0
        # v1.7.5 #9 冷启动保护:盘后实测样本 < 5(= VERIFYING_SAMPLE_FLOOR / _BAND_MIN_SAMPLES 同阈)时,
        #   该估值还没被足够官方净值验证 → confidence 降一档 + band 放宽 + reason 标「验证中」,保证刚
        #   建仓/换锚基金不静默给高可信数字。仅真模型路径(is_today_real);官方/均值/休市 stale 不动。
        #   ★ confidence_raw 留给下方 adapt_status 派生 —— 降档后 confidence 只用于透出,若拿去派生会把
        #     verifying(样本没攒够)错翻成 low_confidence(实测质量差),违反两层正交。
        confidence_raw = confidence
        history_n_out = len(history_list) if isinstance(history_list, list) else 0
        if champion_display_model is not None:
            # v1.15.2:候选接管展示时,「验证够不够」看候选自己在这一段开关里展示过几天,不借现行算法的样本数。
            history_n_out = len(champion_residual_rows)
        if is_today_real:
            confidence, confidence_reason, band_val = self._apply_cold_start_guard(
                confidence, confidence_reason, band_val, history_n_out
            )
            # P3(codex v1.7.5)透明:band 被冷启动放宽时给 source 加 _cold_start 标,前端 label 中文化
            # 为「拟合误差·冷启动放宽」,避免详情抽屉「±0.6 · fit_mae」与拟合 MAE 行(0.4)数值脱节。
            # 条件与 guard 放宽同源(样本 < floor);样本<5 时 band_src 必为 fit_mae(std 需 ≥5)。
            if band_src and history_n_out < anchor_adapt.VERIFYING_SAMPLE_FLOOR:
                band_src = f"{band_src}_cold_start"
            # v1.9.13 #2:FOF 波动区间守门 —— 当日估值幅度超出该基金近窗官方净值最大波动
            # 时压到 low(代理指数失真信号,不给过度精确印象)。放在 confidence_raw 取值
            # 之后:FOF 波动不是锚适配质量问题,不得影响 adapt_status 派生(两层正交,与
            # cold_start 同理);与 anomaly 拆义(v1.9.6)不冲突 —— anomaly 是跨日行情
            # 变化量,本 guard 是同日幅度 vs 近窗官方幅度分布,量纲与语义见 evaluation。
            if is_fof:
                confidence, confidence_reason = evaluation.apply_volatility_range_guard(
                    confidence, confidence_reason, est_rate, history_list)
            # v1.12.6:港股真外盘锚 A 股连休后首日只压 low 并说明,数值不改;同样放在
            # confidence_raw 之后,不影响 adapt_status 派生。
            _hk_note = self._hk_multi_session_note(
                strat.get("anchor") if isinstance(strat, dict) else None, effective_date, code=code,
            )
            if _hk_note:
                confidence = "low"
                confidence_reason = _hk_note
        est_rate_low = round(est_rate - band_val, 4) if band_val is not None else None
        est_rate_high = round(est_rate + band_val, 4) if band_val is not None else None
        # M2:候选对比(method/rate/近窗口实测 MAE)。仅模型估值路径填充(candidate_rates 非空时);
        # error_recent 取 candidate_errors[method] 近窗口 raw MAE(样本不足为 None),仅供展示/诊断;
        # v1.9.6 起 M3 评分键是共同窗滚动前序校正后 MAE,两者不再是同一指标。
        # v1.3.1:同时算同日比较胜率 win_rate_recent + sample_n,与 error_recent 互补。
        ce_tables = entry.get("candidate_errors") or {}
        selection_tables = dict(ce_tables) if isinstance(ce_tables, dict) else {}
        if holding_candidate_rate is not None:
            selection_tables[holding_basket.MODEL_NAME] = holding_candidate_errors
        win_rates_map = evaluation.candidate_win_rates(selection_tables) if selection_tables else {}
        candidates_out = []
        for m in registry.base_methods():
            rate_m = candidate_rates.get(m)
            if rate_m is None:
                continue
            mae_m = self._recent_candidate_mae(ce_tables.get(m))
            wr_pair = win_rates_map.get(m)
            wr = round(wr_pair[0], 3) if wr_pair else None
            sn = wr_pair[1] if wr_pair else 0
            candidates_out.append(Candidate(
                method=m, rate=round(rate_m, 4),
                error_recent=round(mae_m, 4) if mae_m is not None else None,
                win_rate_recent=wr, sample_n=sn,
            ))
        if holding_candidate_rate is not None:
            holding_min_samples = _HOLDING_CANDIDATE_MIN_SAMPLES.get(
                code,
                holding_basket.AMP_RUNTIME_CANDIDATE_MIN_SAMPLES.get(code, 8),
            )
            holding_mae = evaluation.recent_candidate_mae(
                holding_candidate_errors,
                recent_n=max(10, holding_min_samples),
                min_samples=holding_min_samples,
            )
            wr_pair = win_rates_map.get(holding_basket.MODEL_NAME)
            candidates_out.append(Candidate(
                method=holding_basket.MODEL_NAME,
                rate=round(holding_candidate_rate, 4),
                error_recent=round(holding_mae, 4) if holding_mae is not None else None,
                win_rate_recent=round(wr_pair[0], 3) if wr_pair else None,
                sample_n=wr_pair[1] if wr_pair else 0,
            ))
        # v1.3.0:候选 winner 标记。est_source(strip "(海外)") 映射回 method;
        # "官方"/"均值" 时无 winner,全 selected=False。
        # v1.9.27:按**展示口径**映射 —— fit β 生效时 display_source 是「拟合·校准」,
        # _SOURCE_TO_METHOD 已补该键映射回 fit,候选表才有 selected 标记(与 v1.9.14
        # 「持仓穿透·校准」同处理)。est_source 此时仍是 raw「拟合」,两者都映射到 fit,
        # 用 display_source 是为了与用户看到的标签保持单一口径。
        bare_source = display_source.removesuffix("(海外)")
        selected_method = _SOURCE_TO_METHOD.get(bare_source, "")
        # v1.15.2:证据账本记的是现行算法**本轮**自己的选择:按 ledger_display_source(候选接管、「不估」改写之前
        # 现行算法自己的展示标签)算。必须在这里(隔夜回放之前)定下——回放会换成白天那一份,那是白天的选择
        # (Review 第四轮);「不估」把展示标签换成「官方」,也不能因此清掉中选标记(第五轮)。
        ledger_selected_method = (
            _SOURCE_TO_METHOD.get(str(ledger_display_source).removesuffix("(海外)"), "")
            if isinstance(ledger_display_source, str) else selected_method
        )
        if selected_method:
            for c in candidates_out:
                c.selected = (c.method == selected_method)

        # v1.15.2:记账台候选接管展示时,对外的候选明细里列出它并标为入选(现行候选照常列出、都不入选)。
        # 误差取它在这一段开关里自己的展示误差;胜率是现行候选之间的同日比较,它不参加。
        if champion_display_model is not None:
            _champion_shown = safe_finite(est_rate)
            candidates_out.append(Candidate(
                method=champion_display_model["candidate"],
                rate=round(_champion_shown, 4) if _champion_shown is not None else None,
                error_recent=(round(champion_residual_mae, 4)
                              if champion_residual_mae is not None else None),
                selected=True,
            ))

        # 真实估值时间戳:fit 锚的实时报价时刻(v1.6.62;anchor 收盘后报价冻结,不随 cycle 漂移);
        # 持仓穿透中选时为 None;海外隔夜冻结时改用今晨快照的时间戳。
        est_time_val = None
        if selected_method != holding_basket.MODEL_NAME:
            est_time_val = candidates.fit_anchor_quote_time(strat, prices) or None

        # —— 海外隔夜冻结(v1.1.1)——
        # 美股盘跨北京零点:北京晚间(21:30~24:00)开的新一盘要到次日凌晨 04:00 才收,本质属于
        # "明天"的当日收益。此窗口内把海外基金的当日估值冻结回"今晨那笔已收盘的盘"(intraday_carry
        # 快照),过零点后 live 路径自然接管新盘 —— 即"当天收益固定在当天,0 点后再显示美股/海外"。
        # 误差配对 / pending 在上方已用 live 值跑完(对新盘 official 仍是合法样本),这里只覆盖展示字段。
        # 冷启动等无今晨快照时降级为 live(不劣于改动前),避免后端合计与前端门控口径不一致。
        # 港股 / 日股盘在该窗口本已收盘(快照==live),冻结为 no-op;欧洲 / 原油 QDII 窗口口径偏 US,
        # 冻结回 21:29 快照不完全精确但仍优于显示新盘,属已知取舍。
        # v1.6.21(codex P2):已确判整日休市的基金(market_closed_today 非空,is_today_real 已 False)跳过
        # 整个隔夜 carry 块 —— 否则 HK 假日 + 美股盘中(北京晚间)时,US-session 驱动的 carry 会把 <10:00
        # grace 期写的今日 carry replay 回来、清掉 closed 标 + 复活 is_today_real,令休市 HK 又非零。
        if is_overseas and not market_closed_today and not no_estimate_applied:
            today_ymd = today_bjt().strftime("%Y%m%d")
            # 美股是否今天交易,看美股指数最新行情日(排假日,见 _us_has_today_quote);
            # 无数据返 None → 窗口判定按 False 降级 live。
            us_is_trading = self._us_has_today_quote(prices)
            us_in_session = self._us_in_session()
            if self._is_overnight_carry_window(us_is_trading, us_in_session):
                carry = entry.get("intraday_carry")
                # v1.9.27 codex review:carry 里的展示口径也必须受**当前**开关与白名单约束。
                # carry 跨重启保留,若无条件回放,`FC_FIT_AMP=0` + 重启后仍会把昨日冻结的
                # 「拟合·校准 + β」原样显示出来 —— kill-switch 形同虚设(实测:开关已关、
                # fit_amp_enabled() 为 False,结果仍是「拟合·校准(海外) β=0.9」)。
                # 校准 carry 不再可用时**整段不用它**(而非只清 β 字段 —— 那会留下
                # 「est_rate 是校准值、标签却是原始」的错配),自然回落本轮实时路径。
                if isinstance(carry, dict) and not _carry_replay_shape_ok(carry):
                    # T41(v1.10.17):缺键 / est_rate 系非有限数 / 日期或来源非 str 的 carry 不能回放,
                    # 也不能留在运行态(下一轮仍会撞上);丢弃后按本轮实时路径重算。
                    logger.warning("基金 %s intraday_carry 缺键或字段类型错,丢弃不回放", code)
                    entry.pop("intraday_carry", None)
                    carry = None
                # Review R2 P1:门禁与回放赋值共用同一份来源身份 —— 形状守门已保证它是非空 str,
                # 这里不再 str()/or 兜底(str(dict) 无「·校准」前缀曾让脏 carry 绕过 kill-switch)。
                carry_display_source = carry["display_source"] if isinstance(carry, dict) else ""
                _carry_champion_model = None
                if champion_display.is_champion_source(carry_display_source):
                    _carry_pick = self._champion_choice(code)
                    _carry_model = carry.get("display_model")
                    if (_carry_pick is not None
                            and strat.get("anchor") and carry.get("display_anchor") == strat["anchor"]
                            and champion_display.same_stream(
                                _carry_model, champion_display.display_model(_carry_pick, 0)
                            )):
                        _carry_champion_model = copy.deepcopy(_carry_model)
                carry_holding_allowed = _holding_runtime_state_allowed(entry, carry, code)
                if (
                    isinstance(carry, dict)
                    and not carry_holding_allowed
                ):
                    # 当前开关 / 公式 / 篮子 / bias 例外任一失效，或 fit raw 混入 amp
                    # display 时，旧 carry 不仅拒绝回放，也从运行态移除，避免以后复活。
                    entry.pop("intraday_carry", None)
                if (
                    isinstance(carry, dict)
                    and carry.get("date") == today_ymd
                    and _carry_display_policy_allowed(carry)
                    and carry_holding_allowed
                    and (
                        not carry_display_source.startswith("拟合·校准")
                        or (code in _FIT_AMP_CODES and shadow_helper.fit_amp_enabled())
                    )
                    and (
                        not carry_display_source.startswith("持仓穿透·校准")
                        or shadow_helper.holding_amp_canary_enabled(code)
                    )
                    # v1.12.43:三指数 canary 只在境内产出,carry(海外隔夜)本不会带它;仍按开关守门,
                    # 与两条校准标签同一 kill-switch 纪律。
                    and (
                        carry_display_source != convertible_mix.DISPLAY_SOURCE
                        or self._convertible_canary_code(code)
                    )
                    # v1.15.2:快照里是记账台候选的展示(美股截面的候选白天接管过)→ 开关还开着、
                    # 定出的还是同一段同一个候选才回放,否则整份不用、回落本轮实时路径。
                    and (
                        not champion_display.is_champion_source(carry_display_source)
                        or _carry_champion_model is not None
                    )
                ):
                    est_rate = carry["est_rate"]
                    est_rate_raw = carry["est_rate_raw"]
                    carry_replayed = True
                    # v1.10.13 提示 3:raw 的「是不是兜底」随 raw 一起回放 —— 否则冻结窗内
                    # 回放一份兜底 raw,标记却被重置成 False,假 raw 反而在第二天获得
                    # 「可信」身份流进快照。老 carry 无此键 → False(与写入侧一致:只在
                    # 兜底时才写),行为逐字不变。
                    est_rate_raw_fallback = bool(carry.get("est_rate_raw_fallback"))
                    error_offset = carry["error_offset"]
                    est_source = carry["est_source"]
                    # v1.9.27:展示口径与 fit_amp 三字段属**同一组快照** —— 只回放 est_rate
                    # 却不回放 β,详情页会出现「值是校准后的、标签和 β 却是本轮重算的」。
                    # display_source 与上面门禁用的是同一份(形状守门已校验);老 carry 无 fit_amp
                    # 三键:β/MAE 为 None、n=0(与「本轮没校准」表现一致)。
                    display_source = carry_display_source
                    # v1.15.2:候选接管的快照连同来源证据、展示身份与现行算法本来要展示的值一起回放,
                    # 收尾盖章才是成组的;不是候选展示的快照这三项清空。
                    champion_display_model = _carry_champion_model
                    champion_display_identity = (
                        champion_display.display_identity(_DISPLAY_POLICY_VERSION, _carry_champion_model)
                        if _carry_champion_model is not None else None
                    )
                    _carry_base_rate = safe_finite(carry.get("base_display_rate"))
                    _carry_base_source = carry.get("base_display_source")
                    champion_base_display = (
                        (_carry_base_rate, _carry_base_source)
                        if _carry_champion_model is not None and _carry_base_rate is not None
                        and not isinstance(carry.get("base_display_rate"), bool)
                        and isinstance(_carry_base_source, str) and _carry_base_source
                        else None
                    )
                    if str(display_source).startswith("持仓穿透·校准"):
                        holding_amp_beta = safe_finite(carry.get("display_beta"))
                        holding_amp_bias_exception_used = bool(
                            carry.get("display_bias_exception_used")
                        )
                        holding_amp_provenance = {
                            key: carry[key]
                            for key in _HOLDING_AMP_PROVENANCE_FIELDS
                            if key in carry
                        }
                    # Review P1-2:可选数值字段来自可手改 cache,dict / 非法串进 round() 会崩 → safe_finite
                    fit_amp_beta = safe_finite(carry.get("fit_amp_beta"))
                    fit_amp_mae = safe_finite(carry.get("fit_amp_mae"))
                    _carry_amp_n = carry.get("fit_amp_n")
                    fit_amp_n = (
                        _carry_amp_n
                        if isinstance(_carry_amp_n, int) and not isinstance(_carry_amp_n, bool)
                        and _carry_amp_n >= 0
                        else 0
                    )
                    _et = carry.get("est_time")
                    est_time_val = _et if isinstance(_et, str) else None
                    effective_date = carry["effective_date"]
                    # band 组整组取用(T51 契约 / Review R2 P2-1):band 非有限、band_src 非「非空 str」、
                    # band_n 非「非负 int」、low / high 非有限 —— 任一不可用整组 None,不出「有区间、无来源」
                    # 或「样本数被归零」的半套数据。写入侧合法形状只有 (None, None, 0) 与 (float, str, int≥0)。
                    band_val = safe_finite(carry["band"])
                    _band_src, _band_n = carry["band_src"], carry["band_n"]
                    band_src = _band_src if isinstance(_band_src, str) and _band_src else None
                    band_n = (
                        _band_n if isinstance(_band_n, int) and not isinstance(_band_n, bool) and _band_n >= 0
                        else None
                    )
                    est_rate_low = safe_finite(carry["est_rate_low"]) if band_val is not None else None
                    est_rate_high = safe_finite(carry["est_rate_high"]) if band_val is not None else None
                    if None in (band_val, band_src, band_n, est_rate_low, est_rate_high):
                        band_val, band_src, band_n, est_rate_low, est_rate_high = None, None, 0, None, None
                    fx_adjustment_pp = carry["fx_pp"]
                    fx_pair = carry["fx_pair"] if isinstance(carry["fx_pair"], str) else None
                    confidence = carry["confidence"]
                    confidence_reason = carry["confidence_reason"] if isinstance(carry["confidence_reason"], str) else ""
                    anomaly = bool(carry["anomaly"])
                    # v1.9.6 P2-5(codex):confidence_raw 一并回放 —— 收尾 adapt_status 按它派生,
                    # 不回放会用本轮被隐藏的 live 值,出「显示 medium/无异常、适配态却 low_confidence」
                    # 的矛盾组合。老 carry 无此键回退同快照 confidence(降档后值,至多保守一档,过渡一天)。
                    confidence_raw = carry.get("confidence_raw", carry["confidence"])
                    # round-9:样本成熟度也属于 confidence 快照。只回放 confidence_raw、却用
                    # 本轮已增长的 history 长度派生 adapt_status,会出现 reason 仍写 4/5、
                    # error_history_n 已 5、adapt_status 却 approximate/exact 的跨快照组合。
                    # 新 carry 回放同一份 n;老 carry 无键沿用当前值,保持升级兼容。
                    carry_history_n = carry.get("error_history_n")
                    if (
                        isinstance(carry_history_n, int)
                        and not isinstance(carry_history_n, bool)
                        and carry_history_n >= 0
                    ):
                        history_n_out = carry_history_n
                    # v1.3.0 字段(selected)+ v1.3.1 字段(win_rate_recent/sample_n)在老
                    # carry 里可能缺失;dataclass 默认值兜底,Candidate(**c) 仅传已知 key 不会炸。
                    # T56(v1.10.17):carry 来自可手改 cache —— 键缺失 / 不是 list / 元素不是 dict
                    # 一律按「无候选明细」回放,不让 KeyError / AttributeError 打断整只基金估值。
                    # Review P1-2:元素是 dict 还不够 —— {} / 缺 method / rate 非数进 Candidate(**c) 照样
                    # TypeError 打断整轮;逐条按契约净化,无效候选直接丢,不影响 carry 主值。
                    candidates_out = _carry_candidates_clean(carry.get("candidates"))
                    is_today_real = True


                    fx_adjustment_pp = safe_finite(fx_adjustment_pp) or 0.0
                    # market_closed_today 此处必为 None(外层 guard `and not market_closed_today` 已排除休市基金)。
                    # est_nav 用冻结后的 est_rate + 当前 act_nav 重算(act 盘中稳定,无需进缓存)。
                    est_nav = act_nav * (_D_ONE + D(est_rate) / _D_HUNDRED)
            elif is_today_real and not (us_is_trading and us_in_session):
                # 非冻结窗口 + 真模型估值 + 美股隔夜盘已收盘(非盘中)→ 把"今日这笔"快照存盘,
                # 供晚间冻结复用(随 cache 持久化,服务白天跑过即有今晨快照)。仅存 JSON 安全原始类型。
                # gate 排除凌晨段(北京 00:00~04:00,美股仍在交易):此刻是盘中途中值,存了会被傍晚
                # replay 冻结到 mid-session 报价(codex P2)。无美股数据(us_is_trading=None)估值
                # 本就降级,允许写不劣化。
                _carry_out_base = (
                    safe_finite(champion_base_display[0]) if champion_base_display else None
                )
                carry_out = {
                    "date": today_ymd,
                    "est_rate": est_rate,
                    "est_rate_raw": round(est_rate_raw, 4),
                    # v1.10.13 提示 3:**只在兜底时**写这把键,干净 carry 的 JSON 形状
                    # 逐字不变(回放侧用 `.get(...)`,缺键即 False)。
                    **({"est_rate_raw_fallback": True} if est_rate_raw_fallback else {}),
                    "error_offset": round(error_offset, 4),
                    "est_source": est_source,
                    # v1.9.27:raw 训练口径(est_source)与展示口径(display_source)分开存,
                    # 回放侧才能同时还原「配对用什么」和「用户看到什么」;fit_amp 三字段同组。
                    "display_source": display_source,
                    "display_policy_version": _DISPLAY_POLICY_VERSION,
                    # v1.15.2:候选接管展示的快照带上来源证据与现行算法本来要展示的值(只在接管时写,
                    # 其余快照的 JSON 形状不变)。展示身份回放时按来源证据重算,不存。
                    **({"display_model": copy.deepcopy(champion_display_model),
                        "display_anchor": strat.get("anchor")}
                       if champion_display_model is not None else {}),
                    **({"base_display_rate": round(_carry_out_base, 4),
                        "base_display_source": champion_base_display[1]}
                       if champion_display_model is not None and _carry_out_base is not None else {}),
                    "fit_amp_beta": fit_amp_beta,
                    "fit_amp_mae": fit_amp_mae,
                    "fit_amp_n": fit_amp_n,
                    # Review 第三轮 P1-2:候选接管时带现行算法的持仓校准证据(训练来源是持仓穿透时,回放守门要它)
                    **(champion_base_holding[1]
                       if champion_display_model is not None and champion_base_holding is not None
                       else holding_amp_provenance),
                    "est_time": est_time_val,
                    "effective_date": effective_date,
                    "band": band_val, "band_src": band_src, "band_n": band_n,
                    "est_rate_low": est_rate_low, "est_rate_high": est_rate_high,
                    "fx_pp": round(float(fx_adjustment_pp), 4), "fx_pair": fx_pair,
                    "confidence": confidence, "confidence_reason": confidence_reason,
                    # v1.9.6 P2-5:降档前 confidence_raw 随快照入 carry(回放侧派生 adapt_status 用)。
                    "confidence_raw": confidence_raw,
                    # round-9:与 confidence/reason/raw 同快照的成熟度,回放时同时驱动
                    # error_history_n 与 adapt_status,避免跨过 5 样本门槛后拼出矛盾状态。
                    "error_history_n": history_n_out,
                    "anomaly": anomaly,
                    "candidates": [
                        {
                            "method": c.method, "rate": c.rate,
                            "error_recent": c.error_recent,
                            "selected": c.selected,
                            "win_rate_recent": c.win_rate_recent, "sample_n": c.sample_n,
                        }
                        for c in candidates_out
                    ],
                }
                if str(est_source or "").startswith("持仓穿透"):
                    model_diag = (entry.get("model_shadow_diag") or {}).get(
                        holding_basket.MODEL_NAME,
                    )
                    fingerprint = (
                        str(model_diag.get("basket_fingerprint") or "").strip()
                        if isinstance(model_diag, dict) else ""
                    )
                    carry_out.update({
                        "formula_version": holding_basket.FORMULA_VERSION,
                        "basket_fingerprint": fingerprint,
                    })
                entry["intraday_carry"] = carry_out

        # v1.9.3 codex P1-2:展示值最终归因盖章 —— 修正 / 失真守门 / 休市归零 / 隔夜 carry
        # 回放等全部后处理跑完后,est_rate 才是用户真看到的数;按展示 effective_date 回写同键
        # 槽位 display_rate,配对侧只认它(不再用 rate − correction 重建,那在槽写入时点上
        # 无法预知后处理)。归因守门:真模型估值,或交易日里真实展示的债基均值;
        # effective_date 还须恰有同键槽位。均值继续保持 is_today_real=False 的收益/区间
        # 展示语义,但不能因此丢失已经展示的估值误差。carry 回放窗内 effective_date = 今晨快照
        # 代表日,回放值即当日实际展示值,盖同一槽语义一致;跨市场错位下本轮新写的另一键槽
        # 不被盖章,等 live 路径接管后的下一轮归因(宁缺勿错)。
        # 槽被保留的轮次(pending_slot_preserved:持仓穿透终态章 / 汇率保底轮 / 旧版本留下的全候选槽被
        # 「盘后降级覆盖守门」保住)同步跳过 —— 本轮 est_rate 不是保留槽那一份估值的展示值,盖上去会污染其
        # diff_display;保住保留槽原有的展示章,与它的 rate/source/candidates 同源。
        # (「盘后降级覆盖守门」v1.16.0 起只对旧版本留在盘上、带着 gsz / hybrid 候选的槽还会命中,见开槽处。)
        # A 批 review P2:展示日已在 actual 证实的官净日集合里(典型:窗口里该日涨幅冲突记 None,
        # 旧槽按现有容量策略保留待配)→ 结果已知,本轮展示值不得再盖到那个槽上 —— 否则上游修好
        # 后补配时,「知晓结果后」的展示值会被当成原始事前展示证据。保留原盖章(与开槽守门同源)。
        # v1.15.2:候选接管展示的轮次即使槽被保留也照常盖章——保留槽是为了不让「本轮现行算法的值」污染
        # 保留槽原有的展示章,而候选的值是它自己的直接输出,与此无关;不盖的话槽里留的还是上一章
        # (可能是另一个候选、另一段开关的),与页面上的值对不上。
        _champion_round = (
            champion_display_model is not None
            and champion_display_identity is not None
            and champion_display.is_champion_source(display_source)
        )
        if (
            (is_today_real or (est_source == "均值" and not mean_on_closed_day))
            and not no_estimate_applied
            and (not pending_slot_preserved or _champion_round)
            and effective_date not in known_official_days
        ):
            _disp_slot = entry.get("pending_estimates", {}).get(effective_date)
            if isinstance(_disp_slot, dict):
                # 保留槽的轮次,现行算法本轮的值不盖章:「现行算法本来要展示的值」沿用保留槽里
                # 原先留下的——上一章是候选的,取它当时留的那一份;上一章是现行算法的,就是那一章本身。
                _kept_base = (
                    champion_display.kept_base_display(_disp_slot, _DISPLAY_POLICY_VERSION)
                    if pending_slot_preserved else None
                )
                _terminal = _disp_slot.get(_HOLDING_TERMINAL_KEY)
                slot_source = str(_disp_slot.get("source") or "")
                display_source_is_holding = str(display_source or "").startswith("持仓穿透")
                # v1.15.2:终态章挡的是「降级来源的展示覆盖已收盘的持仓穿透展示」;候选接管时展示的是候选自己的
                # 直接输出,照常盖章,现行算法那一章作为「本来要展示的值」随章留下(Review 第二轮 P1-2)。
                _terminal_source_matches = (
                    not isinstance(_terminal, dict)
                    or display_source_is_holding
                    or _champion_round
                )
                source_pair_matches = (
                    not display_source_is_holding
                    or slot_source.startswith("持仓穿透")
                )
                # v1.9.26:不可用 → 不盖章(与原 except 的 pass 同语义,宁缺勿错)。
                _disp_f = safe_finite(est_rate)
                if _disp_f is not None and _terminal_source_matches and source_pair_matches:
                    _disp_slot["display_rate"] = round(_disp_f, 4)
                    # v1.9.27:展示口径**成对**盖章 —— 槽位 rate/source 是 raw 训练口径,
                    # 只写 display_rate 会让消费方(海外 echo)拼出「raw 数值 + 校准标签」或
                    # 反过来。display_source 恒写;β 只在本轮真校准时写,否则 pop 掉旧值,
                    # 防止 β 退出后槽里残留 stale 系数被当成「这天校准过」。
                    _disp_slot["display_source"] = display_source
                    # v1.15.2:候选接管展示的那些轮次盖这只基金这一段的展示身份,其余照旧盖全局版本。
                    _champion_stamped = (
                        champion_display_model is not None
                        and champion_display_identity is not None
                        and champion_display.is_champion_source(display_source)
                    )
                    _disp_slot["display_policy_version"] = (
                        champion_display_identity if _champion_stamped else _DISPLAY_POLICY_VERSION
                    )
                    _disp_slot.pop("display_anchor", None)
                    for _k in champion_display.BASE_SLOT_KEYS:
                        _disp_slot.pop(_k, None)
                    _disp_slot["display_status"] = _DISPLAY_STATUS_RECORDED
                    # 估值区间审计字段:与 display_rate 同一守门、同一轮整组盖章(取本轮最终的
                    # band / 下界 / 上界,含 carry 回放值);band 不可用(守门命中 / 均值 / 校准
                    # 残差不足等)整组 pop,不留上一轮残值。只审计,不参与任何展示或学习口径。
                    _band_group = evaluation.display_band_group(
                        band_val, est_rate_low, est_rate_high, band_src, band_n,
                    )
                    if _band_group is not None:
                        _disp_slot.update(_band_group)
                    else:
                        for _k in _DISPLAY_BAND_FIELDS:
                            _disp_slot.pop(_k, None)
                    if fit_amp_beta is not None:
                        _disp_slot["fit_amp_beta"] = round(fit_amp_beta, 4)
                    else:
                        _disp_slot.pop("fit_amp_beta", None)
                    # v1.12.43:三指数展示值的来源证据与 display_rate 成对盖;本轮不是三指数展示就摘掉,
                    # 防止开关关闭或权重失效后槽里残留旧证据,被配对当成「这天展示的是三指数」。
                    # v1.15.2:记账台候选接管展示时盖它的来源证据;同一个键,两者不会同时生效。
                    if _champion_stamped:
                        _disp_slot[_CONVERTIBLE_DISPLAY_MODEL_KEY] = copy.deepcopy(
                            champion_display_model
                        )
                        _disp_slot["display_anchor"] = strat.get("anchor")
                        _base_pair = _kept_base if pending_slot_preserved else champion_base_display
                        _base_rate = safe_finite(_base_pair[0]) if _base_pair else None
                        if _base_rate is not None:
                            _disp_slot["base_display_rate"] = round(_base_rate, 4)
                            _disp_slot["base_display_source"] = _base_pair[1]
                    elif (
                        convertible_display_model is not None
                        and display_source == convertible_mix.DISPLAY_SOURCE
                        and slot_source == "拟合"
                    ):
                        _disp_slot[_CONVERTIBLE_DISPLAY_MODEL_KEY] = copy.deepcopy(
                            convertible_display_model
                        )
                    else:
                        _disp_slot.pop(_CONVERTIBLE_DISPLAY_MODEL_KEY, None)
                    if _champion_stamped:
                        # v1.15.2:槽里的持仓穿透来源证据是训练轮按现行算法写的,原样留着;展示章是候选的,
                        # 配对时不会把它当成校准展示收进去(那要求展示标签是「持仓穿透·校准」)。
                        pass
                    elif (
                        holding_amp_beta is not None
                        and str(est_source or "").startswith("持仓穿透")
                        and slot_source.startswith("持仓穿透")
                    ):
                        _disp_slot.update(holding_amp_provenance)
                    else:
                        for key in _HOLDING_AMP_PROVENANCE_FIELDS:
                            _disp_slot.pop(key, None)
                    # 海外分场记录:展示章同时盖到**本轮写入的那一场**上,且只在展示值确由本轮
                    # raw 产出时(非 carry 回放、盖到的正是本轮写的槽);stamp 内部再核 raw 一致。
                    if (
                        session_written
                        and not carry_replayed
                        and effective_date == est_trading_date
                    ):
                        overseas_sessions.stamp_session_display(
                            _disp_slot, session_written,
                            display_rate=_disp_f, display_source=display_source,
                            display_policy_version=(
                                champion_display_identity if _champion_stamped else _DISPLAY_POLICY_VERSION
                            ),
                            fit_amp_beta=fit_amp_beta, raw_rate=est_rate_raw,
                        )

        # v1.15.2:保留槽的轮次、本轮展示的又不是候选(开关关了、设成不估、候选算不出),按上面的规则不盖章;
        # 但槽里若还留着记账台候选的展示章,那一章已经不描述页面上的值——退回它当时留下的「现行算法本来要
        # 展示的值」(正是没有接管时保留槽会留着的那一章),没留就整组摘掉(宁缺勿错)。
        if pending_slot_preserved and not _champion_round:
            _stale_slot = entry.get("pending_estimates", {}).get(effective_date)
            if isinstance(_stale_slot, dict) and (
                champion_display.is_champion_identity(_stale_slot.get("display_policy_version"))
                or champion_display.is_champion_source(_stale_slot.get("display_source"))
            ):
                _restored = champion_display.kept_base_display(_stale_slot, _DISPLAY_POLICY_VERSION)
                for _k in (
                    "display_rate", "display_source", "fit_amp_beta", *_DISPLAY_BAND_FIELDS,
                    _CONVERTIBLE_DISPLAY_MODEL_KEY, "display_anchor", *champion_display.BASE_SLOT_KEYS,
                ):
                    _stale_slot.pop(_k, None)
                _stale_slot["display_policy_version"] = _DISPLAY_POLICY_VERSION
                if _restored is not None:
                    _stale_slot["display_rate"] = round(_restored[0], 4)
                    _stale_slot["display_source"] = _restored[1]
                    _stale_slot["display_status"] = _DISPLAY_STATUS_RECORDED
                else:
                    _stale_slot["display_status"] = _DISPLAY_STATUS_UNATTRIBUTED

        # v1.9.30 0B:只在内存收集现成候选；真正 sidecar IO 在 run_monitor 离开
        # CACHE_LOCK 后统一完成。该快照只出不进,主选择/守门从不读 evidence ledger。
        if candidate_rates or model_shadow_snap or shadow_rates:
            self._collect_replay_observations(
                code=code,
                entry=entry,
                strat=strat,
                name=name,
                market_group=market_group,
                target_date=candidate_target_date,
                candidate_rates=candidate_rates,
                shadow_rates=shadow_rates,
                model_shadow_snap=model_shadow_snap,
                # v1.15.2:证据账本记的是现行算法。候选接管展示的轮次,现行候选的「是否中选」按现行算法
                # 本轮自己的选择记(它本来要展示的那个来源),不因为页面换成了候选就全记成没中选;
                # 隔夜回放候选那一笔时也不拿白天的选择顶替(ledger_selected_method 在回放之前定下)。
                selected_method=ledger_selected_method,
                holding_candidate_rate=holding_candidate_rate,
                prices=prices,
                fx_rates=fx_rates,
                # 按拟合自身的汇率证据核对回放资格，与最终中选来源无关。
                fx_mode=candidate_fx.get("_fit_fx_mode"),
            )

        _anchor_source = strat.get("anchor_source") or anchor_adapt.infer_anchor_source(strat)
        return ValuationResult(
            fund_code=code, name=name, effective_date=effective_date,
            # v1.9.27:透出**展示口径**(fit β 生效时为「拟合·校准」);raw 训练口径
            # est_source 只活在引擎内(写 pending 槽 source / 推导 effective_pair)。
            est_rate=est_rate, est_nav=est_nav, est_source=display_source,
            # v1.15.2:本轮展示值的身份跟着值走(候选接管 = 那一段的候选身份,否则 None = 全局版本);
            # 展示账本按它记,不从待配对槽推断——槽可能被保留着上一轮的章。
            display_identity=champion_display_identity if _champion_round else None,
            # v1.15.2:「不估」标记与现行算法本来要展示的标签(见 ValuationResult 字段说明)。
            no_estimate=no_estimate_applied,
            base_display_source=(
                champion_base_display[1] if _champion_round and champion_base_display else None
            ),
            est_rate_raw=round(est_rate_raw, 4), error_offset=round(error_offset, 4),
            # v1.10.13 提示 3:raw 仍是 float(消费面太宽,不能改 None),但带上「它是不是
            # 兜底」的标记,让快照侧能拒绝把假 raw 当昨日模型判断。
            est_rate_raw_fallback=est_rate_raw_fallback,
            official_rate_unusable=official_rate_unusable,
            error_history_n=history_n_out,
            fit_mae=fit_mae_val,
            fit_amp_beta=(round(fit_amp_beta, 4) if fit_amp_beta is not None else None),
            fit_amp_mae=fit_amp_mae, fit_amp_n=fit_amp_n,
            est_rate_band=band_val, est_rate_band_source=band_src, est_rate_band_n=band_n,
            est_rate_low=est_rate_low, est_rate_high=est_rate_high,
            fx_adjustment_pp=round(float(fx_adjustment_pp), 4), fx_pair=fx_pair,
            region=region, is_today_real=is_today_real,
            market_closed_today=market_closed_today,
            # 真实估值时间戳:fit anchor 实时报价时刻(见上),缺(官方/均值/anchor 无报价)为 None。
            # 海外隔夜冻结时为今晨快照时间戳(见上)。
            est_time=est_time_val,
            anomaly=anomaly,
            confidence=confidence, confidence_reason=confidence_reason,
            candidates=candidates_out,
            desc=strat["desc"], actual=act,
            anchor_code=strat.get("anchor", ""),
            anchor_source=_anchor_source,
            tracking_name=strat.get("tracking"),
            # v1.7.5 #9:用 confidence_raw(降档前)派生 —— 冷启动 guard 把 confidence 降档只为透出
            # 展示,adapt_status 的 verifying(样本没攒够)须与 low_confidence(实测质量差)两层正交。
            adapt_status=anchor_adapt.derive_adapt_status(
                _anchor_source, confidence_raw, history_n_out),
        )

    def _estimate_fund(self, item, cache, prices, bond_avg, max_price_date, is_overseas_keys, fx_rates=None):
        """对单只持仓基金估值并叠加持仓盈亏,返回 row dict 或 None。

        估值维度委托 estimate_one(不依赖 shares);本方法只负责份额/成本/市值/当日盈亏/
        待结算详情等持仓字段,再映射成前端 row(字段保持向后兼容)。
        """
        code = item["code"]
        shares = D(item.get("shares"))
        vr = self.estimate_one(
            code, item["name"], cache, prices, bond_avg, max_price_date,
            is_overseas_keys, has_position=(shares != _D_ZERO), fx_rates=fx_rates,
            market_group=item.get("market_group"),
        )
        if vr is None:
            index = self._cycle_nav_index
            if index is None:
                index = nav_confirm_log.settlement_index()
            today = today_bjt()
            display = self._reference_price(code, index, today, _cache_actual(cache, code),
                                            self._cycle_reference_nav.get(code))
            floor, withdrawn = index.get(code, (None, {}))
            if display is None:
                if shares <= 0:
                    return None
                status = "missing"
            elif str(parse_ymd(display["date"])) in withdrawn:
                status = "withdrawn"
            elif official_guard.behind(display, floor, today):
                status = "lagging"
            else:
                status = "expired"
            return self._degraded_row(item, {"actual": display}, None, reference=status, lag_floor=floor)
        act = vr.actual
        act_nav = D(act["nav"])
        est_rate_d = D(vr.est_rate)
        total_cost, _total_why = holding_total_cost(item)
        if total_cost is None:
            total_cost = _D_ZERO
        market_val = shares * act_nav if shares else _D_ZERO
        daily_est_pnl = shares * act_nav * est_rate_d / _D_HUNDRED if shares else _D_ZERO
        delta = official_sanity.official_per_share_delta(act)
        daily_actual_pnl = shares * delta if shares and delta is not None else _D_ZERO
        adj_actual, adj_est = self._today_sell_pnl_adj(item, act, vr.est_rate)
        daily_est_pnl += adj_est
        daily_actual_pnl += adj_actual
        # v1.6.21 P0(codex):海外 anchor 整日休市 → daily_est_pnl 基于 est_rate(stale 周五回声)是虚构值,
        #   归零。gate 用 market_closed_today 而非 is_today_real —— 后者也含"官方/均值 echo",那种 est_rate
        #   是今日官方率、daily_est_pnl 合法不能归零。这样 compute_summary(Σ daily_est_pnl ≡ total_est_pnl)
        #   及任何直接消费 monitor row 的路径(非 daily_pnl_service)也不显示虚构休市收益。
        if vr.market_closed_today:
            daily_est_pnl = _D_ZERO
        pending_detail = self._build_pending_detail(item, act)
        return {
            "code": code, "name": item["name"], "est_nav": vr.est_nav, "est_rate": vr.est_rate,
            "est_rate_raw": vr.est_rate_raw,
            # v1.10.13 提示 3:**只在兜底时**带这把键 —— 正常 row 的形状逐字不变
            # (下游一律 `row.get("est_rate_raw_fallback")`,缺键即假)。
            **({"est_rate_raw_fallback": True} if vr.est_rate_raw_fallback else {}),
            # D 批(v1.10.17):官方路径 rate 不可用 / 被合理性规则拒 → 缺键即假;payload 层据此把 est_rate 透 None
            **({"official_rate_unusable": True} if vr.official_rate_unusable else {}),
            "error_offset": vr.error_offset,
            "error_history_n": vr.error_history_n,
            "fit_mae": vr.fit_mae,
            "fit_amp_beta": vr.fit_amp_beta,
            "fit_amp_mae": vr.fit_amp_mae,
            "fit_amp_n": vr.fit_amp_n,
            "est_rate_band": vr.est_rate_band,
            "est_rate_band_source": vr.est_rate_band_source,
            "est_rate_band_n": vr.est_rate_band_n,
            "est_rate_low": vr.est_rate_low,
            "est_rate_high": vr.est_rate_high,
            "fx_adjustment_pp": vr.fx_adjustment_pp,
            "fx_pair": vr.fx_pair,
            # A 批:actual 内部的官净窗口不进公开 payload(api_service 白名单整键透出 actual)。
            "actual": official_window.public_actual(act), "desc": vr.desc, "success": True, "shares": shares,
            "anchor_code": vr.anchor_code, "anchor_source": vr.anchor_source,
            "anchor_label": vr.desc, "tracking_name": vr.tracking_name,
            "adapt_status": vr.adapt_status,
            "cost": total_cost, "market_val": market_val, "daily_est_pnl": daily_est_pnl,
            "daily_actual_pnl": daily_actual_pnl, "est_source": vr.est_source,
            "display_identity": vr.display_identity,
            "no_estimate": vr.no_estimate,
            "base_display_source": vr.base_display_source,
            # v1.9.23 codex R3:改成与紧邻的 pending_detail **同源** —— 旧写法对「容器非 list」
            # 判 truthy,会出现 pending=True 但 pending_detail=[](前端亮着待结算却点不开明细)。
            # 现在两者恒一致:有明细才算有待结算。
            "pending": bool(pending_detail),
            "pending_detail": pending_detail,
            "region": vr.region, "anomaly": vr.anomaly, "is_today_real": vr.is_today_real,
            "market_closed_today": vr.market_closed_today,
            "est_time": vr.est_time,
            "confidence": vr.confidence, "confidence_reason": vr.confidence_reason,
            # M4:透出 M2/M3 的候选对比 + 估值代表交易日,供 /api/valuation 投影(老前端忽略多余键)。
            # v1.3.0:加 selected(winner 标记),前端在详情抽屉展示 ✓。
            # v1.3.1:加 win_rate_recent/sample_n(同日比较胜率),候选表新增两列。
            "effective_date": vr.effective_date,
            "candidates": [
                {
                    "method": c.method, "rate": c.rate,
                    "error_recent": c.error_recent,
                    "selected": c.selected,
                    "win_rate_recent": c.win_rate_recent, "sample_n": c.sample_n,
                }
                for c in vr.candidates
            ],
        }

    @contextmanager
    def _preserve_expired_actual(self, cache):
        """策略等字段变动会整条替换分片。仅在提交期间原样保留盘上已过期的官净和时间戳。

        不保存被拒的网络候选，不恢复本轮主动失效的字段。版本与文件身份仍由 save_cache 核对。
        计算视图与提交后的比较基线都保持去过期的形态，下一轮只读也不会续期。
        """
        changed = []
        if isinstance(cache, _core_config.CacheSnapshot):
            for code in self._cycle_reference_nav:
                entry = cache.get(code)
                before = cache.baseline.get(code)
                if (code in cache.versions and isinstance(entry, dict) and "actual" not in entry
                        and not (isinstance(before, dict) and "actual" in before)
                        and not cache_schema.same_persisted(entry, before)):
                    changed.append(code)
        raw = _core_config.load_cache_raw_view(changed) if changed else {}
        original = {}
        try:
            for code in changed:
                disk = raw.get(code)
                act = _cache_actual(raw, code)
                if (official_guard.basic_valid(act, today_bjt())
                        and cache_schema.field_expired(disk, cache_schema.ACTUAL, time.time())):
                    original[code] = cache[code]
                    cache[code] = {**cache[code], "actual": act, "actual_ts": disk["actual_ts"]}
            yield
        finally:
            for code, entry in original.items():
                cache[code] = entry
                baseline = cache.baseline.get(code)
                if isinstance(baseline, dict):
                    baseline.pop("actual", None)
                    baseline.pop("actual_ts", None)

    def _save_cache_scrubbed(self, cache, store):
        """save_cache 的多用户安全包装:先把用户私有三字段从视图剥回 user_map(全局文件
        不再承载),落盘全局后重新 overlay 回视图(后续代码继续读),返回最新 user_map
        (调用方在 run 尾持 store.lock 落 user_cache)。"""
        require_store(store)
        user_map = extract_user_fields(cache)
        restore_tokens = {}
        for code, entry in cache.items():
            if isinstance(entry, dict) and entry.get("_restore_auto_token"):
                token = entry["_restore_auto_token"]
                current = anchor_overrides.get_override(code)
                if not (isinstance(current, dict)
                        and current.get("restore_auto") is True
                        and current.get("request_token") == token):
                    raise _core_config.CacheConflictError("恢复自动请求已被更新")
                restore_tokens[code] = entry.pop("_restore_auto_token")
        try:
            with self._preserve_expired_actual(cache):
                save_cache(cache)
        finally:
            for code, token in restore_tokens.items():
                if isinstance(cache.get(code), dict):
                    cache[code]["_restore_auto_token"] = token
        overlay_user_cache(cache, user_map)
        self._check_cache_commit(cache)
        return user_map

    @staticmethod
    def _check_cache_commit(cache):
        """把提交失败交给轮次协调层，禁止继续持久化派生结果。"""
        if getattr(cache, "commit_failed", False):
            raise _core_config.CacheWriteError("估值缓存写入失败")
        if getattr(cache, "conflicts", None):
            raise _core_config.CacheConflictError(
                "估值计算期间数据已更新", deleted=bool(cache.deleted_conflicts),
            )

    @staticmethod
    def _drop_holding_runtime_state(entry):
        """Remove only runtime outputs whose numeric value came from holding_top10."""
        if not isinstance(entry, dict):
            return
        for field in ("intraday_carry", "intraday_pnl_snapshot"):
            value = entry.get(field)
            if isinstance(value, dict) and str(value.get("est_source") or "").startswith("持仓穿透"):
                entry.pop(field, None)

    @staticmethod
    def _build_intraday_pnl_snapshot(entry, row, today_ymd):
        """Build the user-private intraday snapshot and bind holding output to its basket.

        `est_rate` 存的是**展示值**(fit β 生效时 = raw×β、offset 生效时 = raw−offset);v1.10.13 起另存
        `est_rate_raw`(= row 的同名字段,raw 训练口径)+ `method`(展示 source 归一后的候选名)。两个键都
        **只在可用时才写**:`est_rate_raw` 非有限就不写。
        (v1.16.0:这两个键原本主要喂「盘后失真守门」;守门要靠盘中估值 GSZ 做交叉候选,随 GSZ 移除后已删除。
        键照常写——持仓穿透的运行态校验仍按 `method` 认身份。专供守门的 `guard_source` / `guard_method` 不再写。)

        carry:`intraday_carry` 不复制快照字段,它回放的是 **row**(含 `est_rate_raw` 与
        v1.10.13 起的 `est_rate_raw_fallback`),本快照随后仍由同一个 row 构建 ——
        新字段自然一致回放,无需另加回放分支。
        """
        snapshot = {
            "date": today_ymd,
            # v1.9.26:row 由本引擎产出(正常是有限 float),这里补 safe_finite 兜底 0.0 ——
            # 快照要落盘,写进 inf/超大整数会让后续 json.dumps(allow_nan=False) 失败。
            "est_rate": safe_finite(row.get("est_rate")) or 0.0,
            "est_nav": str(row.get("est_nav") or ""),
            "est_source": row.get("est_source") or "",
            "est_time": row.get("est_time") or "",
            "daily_est_pnl": str(row.get("daily_est_pnl") or "0"),
        }
        # v1.10.13:raw 口径与候选名。`est_rate` 那条用 `or 0.0` 兜底(它是必填展示值),
        # 这里**不兜底** —— 写一个假的 0.0 raw 比缺键更坏;缺键 = 「这张快照没有可比 raw」。
        # 独立 Review 提示 3:row 里那个 0.0 本身就可能是引擎的兜底(训练率非有限时
        # `est_rate_raw = ... else 0.0`,row 级必须留 float)。所以除了有限性,还要看
        # row 自带的 `est_rate_raw_fallback` 标记 —— 它为真时同样不写 raw 键。
        # 提示 2:判据用 `strict_finite`(显式排 bool)。
        _raw = (
            None if row.get("est_rate_raw_fallback")
            else strict_finite(row.get("est_rate_raw"))
        )
        if _raw is not None:
            snapshot["est_rate_raw"] = _raw
        _method = _SOURCE_TO_METHOD.get(
            str(snapshot["est_source"]).removesuffix("(海外)"), ""
        )
        if _method:
            snapshot["method"] = _method
        if str(snapshot["est_source"]).startswith("持仓穿透"):
            diagnostics = entry.get("model_shadow_diag") if isinstance(entry, dict) else None
            model_diag = (
                diagnostics.get(holding_basket.MODEL_NAME)
                if isinstance(diagnostics, dict) else None
            )
            fingerprint = (
                str(model_diag.get("basket_fingerprint") or "").strip()
                if isinstance(model_diag, dict) else ""
            )
            if fingerprint:
                snapshot["basket_fingerprint"] = fingerprint
            snapshot["formula_version"] = holding_basket.FORMULA_VERSION
            if str(snapshot["est_source"]).startswith("持仓穿透·校准"):
                pending = entry.get("pending_estimates") if isinstance(entry, dict) else None
                slot = (
                    pending.get(str(row.get("effective_date") or ""))
                    if isinstance(pending, dict) else None
                )
                if isinstance(slot, dict):
                    provenance = {
                        key: slot[key]
                        for key in _HOLDING_AMP_PROVENANCE_FIELDS
                        if key in slot
                    }
                    snapshot.update(provenance)
        return snapshot

    def run_monitor(self, fund_list, store):
        """并发运行使用独立计算视图，版本冲突由 cache 提交层拒绝。"""
        require_store(store)     # T57:入口即拒 None,别等到 overlay 时抛 AttributeError
        token = self._cycle_context.set({})
        try:
            return self._run_monitor(fund_list, store=store)
        finally:
            self._cycle_context.reset(token)

    def _reload_conflicted_view(self, store, fund_list: FundViews | None = None):
        '只重读权威缓存。'
        with stage_timing.stage("monitor_conflict_reload"):
            rows = store.load_funds_table().views if fund_list is None else fund_list
            selected_codes = funds_schema.view_codes(rows)
            codes = tuple(sorted(selected_codes))
            with _core_config.cache_read_scope(codes):
                cache = load_cache()
            overlay_user_cache(cache, {code: fields for code, fields in store.load_user_cache().items()
                                       if code in selected_codes})
        self._cycle_known_official_dates = evidence_ledger.known_official_dates(cache)
        self._cycle_replay_observations = []
        self._cycle_replay_producer_diagnostics = {
            "attempted": 0, "accepted": 0, "discarded": 0, "discard_reasons": {},
        }
        return cache

    def estimate_rows(self, inputs: EstimateInputs):
        """纯计算入口(v1.13.0 首页永不重建 阶段 A):`EstimateInputs` → 估值行列表。

        实现就是 `_estimate_cycle_results`(单一实现,完整周期与状态机共用);唯一多做的是按
        `inputs.now_bjt` 钉死 `today_bjt()` / `now_bjt()`(None = 实时钟,周期路径逐字同今)。
        零网络:行情 / FX / 债基均值全部来自 inputs;`inputs.cache` 上推进的留样字段由调用方决定
        提交(周期)或丢弃(状态机副本)。必须在一轮上下文内调用(`run_monitor` 或 `cycle_scope`)。
        """
        with _clock_override(inputs.now_bjt):
            return self._estimate_cycle_results(
                inputs.fund_list, inputs.cache, inputs.prices, inputs.bond_avg,
                inputs.max_price_date, inputs.is_overseas_keys, inputs.fx_rates,
            )

    def summarize_rows(self, results, failures=()):
        """行 → summary(hero 合计 / 主导市场)并就地给行加 contribution;`failures` 非空时进 estimate_failed。

        与 `_run_monitor` 的 monitor_summary 段逐字同口径(T56:被隔离的失败基金进 summary,缺键即 0 只)。
        """
        summary = self.compute_summary(results)
        self.decorate_contribution(results, summary["total_est_pnl"])
        failed = list(failures)
        if failed:
            summary["estimate_failed"] = failed
        return summary

    def cycle_state_snapshot(self) -> dict:
        """当前一轮上下文的浅拷贝(持仓穿透 / 影子篮子视图、已知官净日期等),供状态机以同一输入重算。

        当前上下文尚无轮状态时返回 {}。累加器(观测缓冲 / 诊断 / 失败名单)也在其中,但 `cycle_scope` 另开一轮时
        会把它们重置,不会带着本轮的半截观测跑到别处去。
        """
        state = self._cycle_context.get()
        return dict(state) if state else {}

    @contextmanager
    def cycle_scope(self, seed=None):
        """另开一轮独立计算上下文(v1.13.0 阶段 A):以 `seed`(通常来自 `cycle_state_snapshot`)为初值。

        篮子 / 影子视图等只读映射按引用沿用(与完整周期同一输入);每轮累加器一律重置为空,退出即整轮丢弃、
        还原调用线程原有上下文。状态机在覆盖路径里用它包住 `estimate_rows`,不污染正在跑的周期。
        """
        state = dict(seed or {})
        for name, factory in _CYCLE_ACCUMULATOR_FACTORIES.items():
            state[name] = factory()
        token = self._cycle_context.set(state)
        try:
            yield state
        finally:
            self._cycle_context.reset(token)

    def _estimate_cycle_results(self, fund_list, cache, prices, bond_avg,
                                max_price_date, is_overseas_keys, fx_rates):
        """仅重新计算估值与内存快照，不重新抓行情或执行交易结算。"""
        results = []
        # CAS 冲突重试会再次进入本函数:失败名单按轮次重置,不把上一轮的残留带进 summary。
        self._cycle_estimate_failures = []
        # 同一轮提交冲突后会用新缓存重算，不能沿用失效的收盘汇率记录。
        self._cycle_fx_recovery_meta = {}
        # 这一遍看到的记账台(备忘表与开始的时刻):每一遍一份新的,遍历结束即摘掉(见 _cycle_frozen_batches)。
        self._cycle_frozen_batches = {}
        self._cycle_champion_now = _bjt_now_aware()
        self._cycle_champion_unreadable = []
        try:
            for item in fund_list:
                with stage_timing.stage("monitor_estimate"):
                    row = self._estimate_fund_isolated(item, cache, prices, bond_avg,
                                                       max_price_date, is_overseas_keys, fx_rates=fx_rates)
                if row:
                    results.append(row)
        finally:
            self._cycle_frozen_batches = None
            self._cycle_champion_now = None
        today_ymd = today_bjt().strftime("%Y%m%d")
        for row in results:
            if not row.get("is_today_real") or not row.get("code"):
                continue
            entry = cache.setdefault(row["code"], {})
            entry["intraday_pnl_snapshot"] = self._build_intraday_pnl_snapshot(entry, row, today_ymd)
        return results

    def _estimate_fund_isolated(self, item, cache, prices, bond_avg,
                                max_price_date, is_overseas_keys, fx_rates=None):
        'v1.10.21 T56:单只基金估值异常隔离 —— 一只抛未预期异常不再中止整轮刷新。'
        code = item.get("code") if isinstance(item, dict) else None
        had_entry = isinstance(cache, dict) and code in cache
        entry_before = cache.get(code) if had_entry else None
        entry_snapshot = copy.deepcopy(entry_before) if isinstance(entry_before, dict) else None
        sink = self._cycle_replay_observations
        sink_len = len(sink) if isinstance(sink, list) else None
        try:
            return self._estimate_fund(item, cache, prices, bond_avg,
                                       max_price_date, is_overseas_keys, fx_rates=fx_rates)
        except Exception as exc:  # noqa: BLE001 — 单只隔离:该行降级、entry 回滚,其余基金照常
            if isinstance(cache, dict) and code is not None:
                if entry_snapshot is not None:
                    cache[code] = entry_snapshot
                elif not had_entry:
                    cache.pop(code, None)
            if sink_len is not None and isinstance(sink, list):
                del sink[sink_len:]
            logger.warning(
                "估值异常已隔离 %s(%s: %s):本轮该行降级为持仓行、entry 回滚,其余基金照常",
                code, type(exc).__name__, exc, exc_info=True,
            )
            self._cycle_estimate_failures.append(str(code))
            try:
                return self._degraded_row(item, cache.get(code) if isinstance(cache, dict) else None, exc)
            except Exception as exc2:  # noqa: BLE001 — 降级行都造不出(item 极脏):不出行,但不中止整轮
                logger.warning("估值异常隔离:降级行构造失败 %s(%s: %s),本轮不出行",
                               code, type(exc2).__name__, exc2)
                return None

    @staticmethod
    def _degraded_row(item, entry, exc, *, reference=None, lag_floor=None):
        """估值失败或只剩参考价时保留持仓行，估值字段全空。

        异常隔离行保留原官净收益。参考价仅供市值展示，不当作当日收益；无价时市值显式留空。
        `region` 走与 estimate_one 同一个 `classify_region(name)`,市场 / 分组卡照常归桶。
        """
        code = str(item.get("code") or "") if isinstance(item, dict) else ""
        name = (item.get("name") if isinstance(item, dict) else None) or code
        shares = D(item.get("shares")) if isinstance(item, dict) else _D_ZERO
        stored_total_cost, _total_why = holding_total_cost(item)
        act = hk_mutual.verified_actual(code, entry.get("actual")) if isinstance(entry, dict) else None
        act = act if isinstance(act, dict) else {}
        nav = D(act.get("nav")) if act.get("nav") is not None else None
        delta = None if reference else official_sanity.official_per_share_delta(act)
        reason = {
            "lagging": f"净值日期落后，账本已到 {lag_floor}",
            "expired": "净值已过期，仅供参考",
            "withdrawn": "净值待核实，该日净值已撤回",
            "missing": "暂无可用净值，市值待确认",
        }.get(reference)
        # Decimal 乘法在 Emax 之外抛 decimal.Overflow(ArithmeticError):份额本身极端(如 1e999999)时
        # 这里也算不出 —— 市值 / 盈亏按 0,行仍要出(success=False 明示),不把它再抛回隔离层。
        try:
            market_val = shares * nav if (shares and nav is not None) else _D_ZERO
            cost_total = stored_total_cost if stored_total_cost is not None else _D_ZERO
            daily_actual_pnl = (
                shares * delta if shares and delta is not None else _D_ZERO
            )
        except ArithmeticError:
            market_val = cost_total = daily_actual_pnl = _D_ZERO
        return {
            "code": code, "name": name, "est_nav": None, "est_rate": None, "est_rate_raw": None,
            "error_offset": 0.0, "error_history_n": 0, "fit_mae": None,
            "fit_amp_beta": None, "fit_amp_mae": None, "fit_amp_n": 0,
            "est_rate_band": None, "est_rate_band_source": None, "est_rate_band_n": 0,
            "est_rate_low": None, "est_rate_high": None, "fx_adjustment_pp": None, "fx_pair": None,
            "actual": None if reference == "missing" else official_window.public_actual(act),
            "desc": "", "success": False, "shares": shares,
            "anchor_code": None, "anchor_source": None, "anchor_label": "", "tracking_name": None,
            "adapt_status": None,
            "cost": cost_total, "market_val": None if reference == "missing" else market_val,
            "daily_est_pnl": _D_ZERO, "daily_actual_pnl": daily_actual_pnl,
            "est_source": None if reference else _EST_SOURCE_ISOLATED,
            **({"nav_reference_status": reference} if reference else {}),
            **({"nav_lag_ledger_date": lag_floor} if reference == "lagging" else {}),
            "pending": False, "pending_detail": [],
            "region": "MRF" if hk_mutual.is_mutual(code) else regions.classify_region(name),
            "anomaly": None, "is_today_real": False,
            "market_closed_today": False, "est_time": None,
            "confidence": "low",
            "confidence_reason": reason or f"估值异常已隔离:{type(exc).__name__}",
            "effective_date": None, "candidates": [],
        }

    def _run_monitor(self, fund_list: FundViews, store):
        # 缓存冲突只重算、不重抓行情。首页核底稿时使用首次读取输入之前的时刻。
        monitor_started_at = time.time()
        # 只在读取/提交视图时持全局锁；网络与计算在锁外，entry CAS 拒绝陈旧提交。
        # v1.9.0 多用户:store = 该用户数据目录句柄,结算读写其 funds.json;市场数据
        # (cache/strategy/误差表)仍全局共享;buy_ljjz_map/buy_ljjz_info/
        # intraday_pnl_snapshot 三个用户私有字段以 overlay 视图并入(load_cache 是
        # deepcopy,可安全就地覆盖),save 时经 _save_cache_scrubbed 剥回 user_cache。
        # v1.10.18 T57:store 必传(legacy 全局 funds.json 分支已收口)。
        # 注意锁序:本方法 CACHE_LOCK → funds/user 锁。web 写入口必须把任何会取 CACHE_LOCK
        # 的响应归一化放到 funds/user 锁外；迁移(migrate_multi_user)仍反序持锁,但只在
        # serve 前/脚本入口单线程跑,与 monitor 无并发窗口。
        # 已知边界:A 用户触发换锚会清自己视图的 intraday_pnl_snapshot;其他用户该字段
        # 保留到各自下一次 is_today_real 刷新被覆盖(盘中秒级自愈,收盘后隔日自愈)——
        # 单用户时代该清理本也只作用于同一份快照,属可接受的过渡语义。
        monitor_result = None
        ledger_observations = []
        ledger_official_rates = {}
        ledger_migration_identity = None
        ledger_producer_diagnostics = {
            "attempted": 0,
            "accepted": 0,
            "discarded": 0,
            "discard_reasons": {},
        }
        # 全局 CACHE_LOCK 的**等待**耗时:它整个埋在下面这一行里,不单独记就变成
        # `monitor_run` 内的黑盒 —— 分不清「自己抓行情慢」还是「排在别人的 run_monitor
        # 后面」。这里仅记录取得读取快照锁的等待时间。
        cache_lock_wait_started = time.perf_counter()
        with CACHE_LOCK:
            stage_timing.record_stage(
                "monitor_cache_lock_wait",
                (time.perf_counter() - cache_lock_wait_started) * 1000,
            )
            # v1.9.44 第二批:主链阶段计时。所有阶段名都是**字面量常量**,由 web 侧
            # `stage_timing.stage_sink(record_stage)` 在请求范围内接收;无 sink(cron /
            # 脚本 / 单测直调)时全部 no-op,不改任何返回值与落盘行为。
            with stage_timing.stage("monitor_cache_load"):
                selected_codes = funds_schema.view_codes(fund_list)
                with _core_config.cache_read_scope(tuple(sorted(selected_codes))):
                    cache = load_cache()
                overlay_user_cache(cache, {code: fields for code, fields in store.load_user_cache().items()
                                           if code in selected_codes})
        # 0B look-ahead guard:freeze outcomes already known *before* any pairing in this
        # cycle. estimate_one only buffers observations whose target was not in this set.
        self._cycle_known_official_dates = evidence_ledger.known_official_dates(cache)
        self._cycle_replay_observations = []
        self._cycle_replay_producer_diagnostics = dict(
            ledger_producer_diagnostics,
            discard_reasons={},
        )
        with stage_timing.stage("monitor_strategy_init"):
            self._init_strategies(fund_list, cache)
        with stage_timing.stage("monitor_anchor_refresh"):
            self._maybe_refresh_anchors(fund_list)
        # 两路并发(NAV / 行情)的**等待**耗时:池内 worker 不各记一条
        # (那会变成 per-code 动态阶段),这一段就是主线程真正被阻塞的时间。
        # 内部再拆 monitor_nav_wait / monitor_price_wait 两段
        # (`_fetch_all_data`):底层任务并发,但这两段是主线程依次等待 future 的残余
        # 区间,顺序发生、互不重叠;它们嵌在本段之内 —— 内层与外层不可相加。
        with stage_timing.stage("monitor_fetch_data"):
            prices = self._fetch_all_data(fund_list, cache)
        # 含锁外的结算净值预取(_prefetch_settle_navs)与 funds 锁内结算写盘。
        with stage_timing.stage("monitor_settle_pending"):
            settled_msgs = self._try_settle_pending(fund_list, cache, store=store)
        # ── user_cache 陈旧 writer 守门基线(v1.9.23 R4)────────────────────────
        # 本轮开头 overlay 进来的 user_cache 视图,到 run 尾整体覆盖写之间隔着全部网络
        # 往返;窗口期内的删除 / 加减仓 invalidate 会被那次覆盖写回来。这里冻结「本轮
        # 实际使用的 funds 完整状态」,落盘前在 store.lock 内与权威 funds 重新比对。
        # ★ 必须取在 _try_settle_pending **之后**:结算本身合法改写 funds.json,
        #   拿结算前的 token 去比会把自己的更新误判成并发变化 → 永远放弃写入。
        user_cache_state_token = user_cache_guard.capture_fund_state_token(
            fund_list, scope=store.username, writer=user_cache_guard.WRITER_MONITOR)
        # 内部嵌 monitor_gold(唯一网络往返);两者可重叠、不可相加。
        gold_token = _GOLD_AS_OF.set(0.0)
        with stage_timing.stage("monitor_market_times"):
            market_times = self._compute_market_times(prices)
        gold_as_of = _GOLD_AS_OF.get()
        _GOLD_AS_OF.reset(gold_token)

        # v1.12.43:三指数 canary 权重并入条目、官净前进时排队后台重算(零网络;随下面准备阶段落盘)。
        self._sync_convertible_weights(fund_list, cache)
        bond_codes = [item["code"] for item in fund_list
                      if cache_schema.strategy_of(cache, item["code"]).get("algo_id") == "BOND"]
        with stage_timing.stage("monitor_bond_avg"):
            bond_avg = self._compute_bond_averages(bond_codes, cache)
        # 此处的 save_cache 只是把 strategy/actual/bond_avg 等"准备阶段"的写入落盘 ——
        # _estimate_fund 还会向 entry 写 pending_estimates / error_history / error_offset,
        # 必须在估值循环结束后再 save 一次,否则误差回测数据不落盘,offset 永远停在 0。
        with stage_timing.stage("monitor_prepare_save"):
            cache_persisted = True
            conflict_count = 0
            try:
                self._save_cache_scrubbed(cache, store)
            except _core_config.CacheConflictError as exc:
                if exc.deleted:
                    raise  # 维护删除后的旧持仓列表不能重建 entry。
                conflict_count += 1
                cache = self._reload_conflicted_view(store, fund_list)
            except _core_config.CacheWriteError:
                cache_persisted = False
        price_dates = [p.get("date", "") for p in prices.values() if p.get("date")]
        max_price_date = max(price_dates) if price_dates else ""
        is_overseas_keys = set(INDICES_GLOBAL) | (set(INDICES_ETF) - {"eSZ50", "eDIV"})
        # v0.5.64 P0-1:一次性抓 FX 行情,所有基金共用(60s TTL,fetch_fx_rates 内部有缓存)。
        # 失败返 {} 时依赖该汇率的外盘候选暂不可用，其他合法来源仍可估值。
        # v0.5.64 codex P2 四轮:_portfolio_needs_fx 守门,纯 A 股 / BOND / CNY ETF portfolio
        # 直接跳过整轮汇率请求，只有实际需要汇率的账户才抓。
        # v1.8.6 step2:再 OR 上 _shadow_needs_fx —— 外盘影子候选(usIXIC/usINX)也要 FX,
        # 否则 would-be rate 漏 FX 分量、A/B 被污染;不依赖某只无关持仓主锚偶然带 FX。
        # v1.8.14 M3-1:再 OR 上 _holding_shadow_needs_fx —— 持仓穿透篮子的 US/HK 腿要
        # USDCNH/HKDCNH,缺 FX 时 holding_basket 按 missing_fx 拉低 coverage(不用 0/旧汇率
        # 静默顶替),但那是"降级",能拉就拉。
        # v1.9.45:同一个判据同时告诉热流「这台实例要不要预热 FX」——
        # 纯 A 股 / BOND / CNY ETF 组合不该被后台白抓 4 路汇率,所以**不另抄**一份
        # 判据,直接复用这里算好的结果(TTL 见 quote_stream.FX_NEED_TTL_SECONDS)。
        fx_needed = (
            self._portfolio_needs_fx(fund_list, cache)
            or self._shadow_needs_fx()
            or self._holding_shadow_needs_fx()
        )
        quote_stream.note_fx_needed(fx_needed)
        fx_as_of = 0.0
        if fx_needed:
            # 异常路径也计时(stage 的 finally):FX 上游卡住多久不能因为最后抛异常就消失。
            with stage_timing.stage("monitor_fx"):
                try:
                    # v1.13.0 阶段 A:版本与本轮实际消费的那份 FX 配对(不在周期尾部再 peek)。
                    fx_rates, fx_as_of = fx_rates_mod.fetch_fx_rates_versioned()
                except Exception as e:
                    logger.debug("FX 行情拉取异常，对应外盘候选暂不可用: %s", e)
                    fx_rates = {}
        else:
            fx_rates = {}

        user_map = None
        for attempt in range(3):
            # v1.13.0:与状态机共用同一纯计算入口(now_bjt=None → 实时钟,逐字同今)。
            results = self.estimate_rows(EstimateInputs(
                fund_list=fund_list, cache=cache, prices=prices, bond_avg=bond_avg,
                max_price_date=max_price_date, is_overseas_keys=is_overseas_keys, fx_rates=fx_rates,
            ))
            if not cache_persisted:
                break
            try:
                with stage_timing.stage("monitor_cache_save"):
                    user_map = self._save_cache_scrubbed(cache, store)
                break
            except _core_config.CacheConflictError as exc:
                if exc.deleted:
                    raise
                conflict_count += 1
                if attempt == 2:
                    cache_persisted = False
                    break
                cache = self._reload_conflicted_view(store, fund_list)
            except _core_config.CacheWriteError:
                cache_persisted = False
                break
        if user_map is not None:
            # 用户私有字段(本轮 intraday_pnl_snapshot 覆盖写 + 结算/换锚的增删)落该用户
            # user_cache.json。extract 自完整视图 = 完整新状态,整体覆盖写正确 —— 前提是
            # 视图没过期,故走守门:锁内重读权威 funds 比对 token,不一致就整轮放弃
            # (fail-closed,下一轮用新视图重算);一致才按当前有效 code 过滤后落盘。
            # 全局 cache(误差表等)已在上面 _save_cache_scrubbed 落过,不受放弃影响。
            with stage_timing.stage("monitor_user_cache_save"):
                user_cache_guard.save_user_cache_guarded(
                    store, user_map, user_cache_state_token,
                    writer=user_cache_guard.WRITER_MONITOR,
                )
        with stage_timing.stage("monitor_summary"):
            # v1.10.21 T56:被隔离的失败基金进 summary(缺键即 0 只;前端 / 观测按需消费)。
            summary = self.summarize_rows(results, self._cycle_estimate_failures)
        monitor_result = (results, market_times, settled_msgs, summary)
        if conflict_count:
            summary["cache_conflicts"] = conflict_count
        if not cache_persisted:
            # 临时读结果可展示，但不能成为下一次请求、用户收益或训练账本的缓存。
            summary["cache_persisted"] = False
            # 未提交的结果没有可供核对的缓存视图，读不到账的基金仍需通知展示证据写者。
            if self._cycle_champion_unreadable:
                summary["uncommitted_champion_unreadable"] = list(self._cycle_champion_unreadable)
            logger.warning("估值缓存未提交，本轮仅返回临时读结果（冲突次数 %d）", conflict_count)
            return monitor_result
        ledger_observations = list(self._cycle_replay_observations)
        current_diagnostics = self._replay_producer_diagnostics()
        ledger_producer_diagnostics = {
            "attempted": current_diagnostics["attempted"],
            "accepted": current_diagnostics["accepted"],
            "discarded": current_diagnostics["discarded"],
            "discard_reasons": dict(current_diagnostics["discard_reasons"]),
        }
        # Only already-paired official rows are offered to the sidecar.  Pairing there
        # happens before current observations merge, adding a second same-cycle guard.
        # 写权模式(任务书 §8.1 第 5 项):证据配对归官净流(`pair_official_outcomes`,用已提交的官方值),
        # 周期不再给官方涨幅、只追加观测。
        ledger_write_mode = official_mode.write_mode()
        ledger_official_rates = (
            {} if ledger_write_mode else evidence_ledger.official_rates_from_cache(cache)
        )
        try:
            ledger_target_families = (
                evidence_ledger.target_market_families_for_portfolio(
                    fund_list,
                    cache,
                )
            )
            ledger_migration_identity = evidence_ledger.migration_identity_fingerprint(
                ledger_target_families,
            )
        except Exception:  # noqa: BLE001 — migration guard must not break dashboard output
            # An explicit invalid value prevents the v1 write gate from falling back to a
            # possibly stale process environment.  Schema-v2 writes ignore this migration-
            # only argument and therefore keep their existing diagnostic-only behaviour.
            ledger_migration_identity = ""
        # 收割本轮旁路缓冲；ContextVar 保证并发轮次不会相互清空。
        self._cycle_replay_observations = []
        self._cycle_replay_producer_diagnostics = {
            "attempted": 0,
            "accepted": 0,
            "discarded": 0,
            "discard_reasons": {},
        }
        self._cycle_known_official_dates = {}

        # 旁路账本 IO 独立于全局 cache 事务；诊断落盘失败不阻断已完成的估值输出。
        try:
            cache_path = getattr(_core_config, "CACHE_FILE", None)
            ledger_path = (
                cache_path.with_name("valuation_replay_ledger.json")
                if hasattr(cache_path, "with_name") else evidence_ledger.DEFAULT_PATH
            )
            # 锁外的旁路文件事务:它不进估值链,但确实占本次请求的墙钟,必须单独可见
            # (异常路径也计时 —— 见 stage 的 finally)。
            ledger_unverified = 0
            with stage_timing.stage("monitor_ledger_flush"):
                if ledger_write_mode:
                    # 只追加观测。本轮视图可能落后于官净流：账本锁外按盘上原样官净核对，目标日官净已落盘的
                    # 观测不收、不覆盖早先的同 id 观测(迟到数据不补造官净前预测)。
                    ledger_unverified = evidence_ledger.append_observations(
                        ledger_observations,
                        committed_official_dates=evidence_ledger.committed_official_dates_reader(
                            _core_config.load_cache_raw_view,
                        ),
                        path=ledger_path,
                        start_collector=True,
                        producer_diagnostics=ledger_producer_diagnostics,
                        migration_identity_fingerprint=ledger_migration_identity,
                    )["unverified_dropped"]
                else:
                    evidence_ledger.flush_observations(
                        ledger_observations,
                        ledger_official_rates,
                        path=ledger_path,
                        start_collector=True,
                        producer_diagnostics=ledger_producer_diagnostics,
                        migration_identity_fingerprint=ledger_migration_identity,
                    )
            hard_discard_reasons = evidence_ledger.producer_hard_discard_counts(
                ledger_producer_diagnostics,
            )
            if hard_discard_reasons:
                global _EVIDENCE_PRODUCER_LAST_WARN_TS
                now_ts = time.monotonic()
                if (
                    _EVIDENCE_PRODUCER_LAST_WARN_TS == 0.0
                    or now_ts - _EVIDENCE_PRODUCER_LAST_WARN_TS
                    >= _EVIDENCE_LEDGER_WARN_INTERVAL
                ):
                    logger.warning(
                        "估值证据旁路 producer 本轮硬拒绝原因出现 %s 次"
                        "（非互斥；discarded observations %s/%s）: %s",
                        sum(hard_discard_reasons.values()),
                        ledger_producer_diagnostics["discarded"],
                        ledger_producer_diagnostics["attempted"],
                        hard_discard_reasons,
                    )
                    _EVIDENCE_PRODUCER_LAST_WARN_TS = now_ts
            if ledger_unverified:
                # 读不出盘上官净的基金本轮未收(下一轮同 id 重采);借下面的限频告警报出来，不静默丢样本。
                raise evidence_ledger.LedgerError(
                    f"写权周期 {ledger_unverified} 条观测无法核对盘上官净，本轮未收",
                )
        except Exception as exc:  # noqa: BLE001 — evidence sidecar must never break main output
            global _EVIDENCE_LEDGER_LAST_WARN_TS
            now_ts = time.monotonic()
            if (
                _EVIDENCE_LEDGER_LAST_WARN_TS == 0.0
                or now_ts - _EVIDENCE_LEDGER_LAST_WARN_TS >= _EVIDENCE_LEDGER_WARN_INTERVAL
            ):
                logger.warning("估值证据旁路账本落盘失败(主链不受影响): %s", exc)
                _EVIDENCE_LEDGER_LAST_WARN_TS = now_ts
        publish_cache_view(cache)
        # v1.13.0 阶段 A:把本轮(已提交)的全部估值输入交给读侧,状态机以同一基底只换行情重算。
        # 无 sink 时零行为;cache 即上面已发布的计算视图,消费方重算前自行深拷贝。
        _cycle_inputs.publish_cycle_inputs({
            "monitor_started_at": monitor_started_at,
            "fund_list": fund_list, "cache": cache, "prices": prices,
            "bond_avg": bond_avg, "max_price_date": max_price_date, "is_overseas_keys": is_overseas_keys,
            "fx_rates": fx_rates, "fx_needed": fx_needed, "fx_as_of": float(fx_as_of or 0.0),
            "gold_as_of": float(gold_as_of or 0.0), "market_times": market_times,
            "settled_msgs": settled_msgs, "cycle_state": self.cycle_state_snapshot(),
        })
        return monitor_result
