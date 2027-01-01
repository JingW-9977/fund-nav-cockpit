"""v1.0 M4:干净 REST API 的数据投影层(从 get_monitor_result 现成结果投影,不重抓行情)。

把 run_monitor 产出的 result row(估值 + 持仓混合)投影成互不依赖的干净 payload:
- valuation:纯估值维度(**不含** shares / 成本 / 盈亏),供估值台主页(M6)。
旧端点(/api/funds / 监控页接口)保留并存,新前端只吃 /api/* 这套。

复用 monitor_service.get_monitor_result 的 5s 缓存 + single-flight,不额外抓行情。
"""

import logging
import time

from core import cache_schema, config, cost_order, funds_schema, hk_mutual, mutual_identity
from core.funds_schema import FundViews
from core.money import same_persisted
from core.config import load_cache_readonly
from core.user_store import require_store
from core.safe_num import finite_mean, safe_finite
from core.tags import merged_tags
from core.timeutil import BJT, today_bjt
from core.valuation import nav_alignment, regions
from core.valuation import champion_model, display_evidence, evidence_gate, official_window
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from core.engine import quote_stream
from web import dashboard_identity
from web.projection_facts import record_projection_read, reject_projection_proof
from web.decimal_utils import D
from web.fund_ops import (
    _mutual_row_fields, _row_pending_fields, dashboard_positions_copy, finish_positions_capture,
    resolve_market_group,
)
from web.observability import record_stage, stage, stage_elapsed_ms
from web.services import build_jobs
from web.services.daily_pnl_service import echo_valuation_override, without_stale_quote
from web.services.monitor_service import get_monitor_result, get_positions_result
from web.services.snapshot_service import get_portfolio_history
from web.services.valuation_semantics import derive_model_confidence

# 进程隔离 builder 内由 web/services/build_jobs.py 设置：展示证据批次交主进程写入，
# 保证全部证据写入都在主进程。主进程从不设置。
_REMOTE_EVIDENCE = None


def _record_display_batch(rows, **kwargs):
    """展示证据写入口:builder 内转主进程 RPC(主进程端同样经闸),主进程内直接过共享证据闸(v1.13.0 阶段 A)。"""
    remote = _REMOTE_EVIDENCE
    if remote is not None:
        return remote(rows, **kwargs)
    return evidence_gate.record_display_batch(rows, **kwargs)

# 单基金误差健康度(`_compute_fund_accuracy`,进 /api/valuation 每行 accuracy 块)的「大误差」阈值(pp):
# 单日实测误差 ≥1pp 即"模型这次明显不准"(与已删除的硬降级阈值同为 1.0pp,那条路径 v1.16.0 随 GSZ 清理删除)。
# (v1.12.62 删除首页 valuation_accuracy 组合摘要后,近 7/30 配对日窗口与北极星趋势阈值一并删除。)
_ACCURACY_WORST_THRESHOLD_PP = 1.0
# v1.4.0:单基金近窗 N(单基金每年盘后样本约 240 条,5 个样本就是"近一周左右"的精度健康度,
# 够小到反应快、够大到 noise 平滑)。
_ACCURACY_PER_FUND_RECENT = 5
logger = logging.getLogger(__name__)

# 收益曲线允许的窗口(自然日);0=全部。挡任意 days。
_ALLOWED_HIST_DAYS = {30, 90, 180, 365, 0}

# 估值维度字段白名单(从 result row 投影)。row 已含 M2/M3 的 candidates + effective_date。
# 显式列白名单而非黑名单去 shares/cost —— 新增持仓字段时不会意外漏进估值 payload。
_VALUATION_FIELDS = (
    "code", "name", "effective_date", "est_rate", "est_nav", "est_source",
    "est_rate_raw", "error_offset", "error_history_n", "fit_mae",
    # v1.9.27 fit 幅度校准:β 透出供详情页解释「offset=0 却 raw≠最终」;
    # fit_amp_mae/n 供前端风险判定优先消费校准口径(n 未达门槛时 mae 为 None)。
    "fit_amp_beta", "fit_amp_mae", "fit_amp_n",
    "est_rate_band", "est_rate_band_source", "est_rate_band_n",
    "est_rate_low", "est_rate_high", "fx_adjustment_pp", "fx_pair",
    "region", "is_today_real", "est_time", "anomaly",
    # v1.10.17 D 批:官方路径涨幅可证明非法(非有限 / 与单位净值不自洽)时为 True,est_rate 已透 None
    "official_rate_unusable",
    "confidence", "confidence_reason", "candidates", "actual",
    # v1.7.3 自动锚适配契约(provenance 上浮)
    "anchor_code", "anchor_source", "anchor_label", "tracking_name", "adapt_status",
)


def _funds_view(store, consumer) -> FundViews:
    """funds.json 的**只读净化视图**(v1.9.23 R5):非 dict / 缺 code 跳过,缺 name 兜底成 code。

    本模块两处直读 funds 的路径(valuation 的 market_group 覆盖 map、watchlist 列表)都用
    硬下标 `i["code"]` / `item["name"]`,一条坏行就 500。净化后 code/name 由加载边界的
    判据保证是非空 str,硬下标才成立。

    ★ 只影响读取视图,**绝不写回 funds.json** —— 磁盘上的坏行原样保留,读取链按原始行打限频告警
    (条数与下标)。
    ★ v1.12.23 T11 第④组：改读 `FundTable.views`(与此前 `sanitize_fund_list` 逐位相同、同一条脏行告警)。
    """
    with stage("funds_view_load"):
        table = require_store(store).load_funds_table()
        return funds_schema.read_views(table, consumer=consumer, scope=store.username)


def _cache_view():
    """`load_cache_readonly()` 的计时包装(2s 内存 TTL,冷读会真落盘 IO)。"""
    with stage("cache_read"):
        codes = config.current_cache_read_scope()
        before = dashboard_identity.cache_identity(codes) if codes is not None else None
        result = load_cache_readonly()
        if codes is not None:
            if before != dashboard_identity.cache_identity(codes):
                reject_projection_proof()
            record_projection_read("quant", before, lambda: dashboard_identity.cache_identity(codes))
        return result


class _ReadSnapshot:
    """一次读请求内共享的三份**只读快照**(v1.9.44 第二批去重)。

    ★ 存在的理由(去重前已坐实的重复):`/api/dashboard` 顺序调 valuation → portfolio
    → watchlist → aggregate,四段各自现取自己那份 ——
      · `funds.json` 读 + 净化:valuation 1 次、watchlist 1 次、positions 1 次
        (`get_positions_result` 只为算 cache key 而重载一遍),外加 `get_monitor_result`
        内部 1 次 = **4 次**;
      · `load_cache_readonly()`:valuation / watchlist / aggregate 各 1 次 = **3 次**。
    快照把它们收敛成 funds **2 次**(monitor 内部那次保持不动 + 这里这份共享视图)、
    cache **1 次**。

    ☠ **不省的那一项**:`MONITOR_CACHE_LOCK` 内的 monitor 槽二次校验仍然做
    (`get_positions_result` 的私有复用入参路径,`get_monitor_result` 里一次 +
    positions 一次 = 2 次)。
    它是正确性闸门,不是重复计算 —— 少了它,「monitor 返回之后、positions 投影之前」发生的
    买入 / 在途写入就会被旧 `monitor_data` 盖掉。`self.funds` 除了给 valuation 的
    market_group 覆盖 map 与 watchlist 列表用,还兼任那道校验的**指纹来源**。

    ☠ 边界:快照**只在 dashboard 内部构造并向下传**。三个独立端点默认 `_snapshot=None`,
    各自现取、consumer 标签与调用顺序一字不改,JSON shape 与默认行为完全兼容。
    """

    __slots__ = ("monitor_data", "funds", "cache")

    def __init__(self, monitor_data, funds, cache):
        self.monitor_data = monitor_data
        self.funds = funds
        self.cache = cache


def _compute_fund_accuracy(error_history):
    """v1.4.0:单只基金的盘后误差健康度(从 cache[code]['error_history'] 现算)。

    date 字典序降序排,取近 _ACCURACY_PER_FUND_RECENT=5 个样本;sample_count 是全量(不限窗口)有效 diff 数,与 error_history_n 量级相同但更宽容
    (bad/NaN/missing-date 跳过而不抛)。

    返回固定 shape(无样本时字段全 null / worst_recent=0 / sample_count=0),前端不需要
    optional chaining —— accuracy 块始终存在,只是数值可能为 None。
    """
    empty = {
        "mae_recent_5": None,
        "bias_recent_5": None,
        "last_error": None,
        "worst_recent": 0,
        "sample_count": 0,
    }
    if not isinstance(error_history, list) or not error_history:
        return empty
    samples = []
    for s in error_history:
        if not isinstance(s, dict):
            continue
        d = safe_finite(s.get("diff"))
        if d is None:
            continue
        samples.append((cache_schema.normalized_date(s.get("date")) or "", d))
    if not samples:
        return empty
    # date 字典序 == YYYY-MM-DD 时间序;不强保证升序(stale write / 回填),sort-desc 后再取窗口。
    # v1.10.13(B 类):排序键先过 `normalized_date` —— 混 int/str 的脏 cache 原先在这里
    # TypeError 打崩 /api/valuation,紧凑串还会被字典序排成最新。无效日期落 ""、
    # 降序排到末尾(视同很久以前),与 _summarize_history 的升序序首同一语义。
    samples.sort(key=lambda t: t[0], reverse=True)
    recent = samples[:_ACCURACY_PER_FUND_RECENT]
    # v1.9.26 round-1 P1:样本各自有限 ≠ 和有限 —— 这个 accuracy 块直接进 /api/valuation,
    # 聚合出的 inf 会被 DecimalJSONResponse(allow_nan=False)打成 500。不可用 → None,
    # 与 empty shape 的 mae/bias 为 None 一致(前端 accuracy 块本就按 nullable 渲染)。
    mae = finite_mean([abs(d) for _, d in recent])
    bias = finite_mean([d for _, d in recent])
    return {
        "mae_recent_5": round(mae, 4) if mae is not None else None,
        "bias_recent_5": round(bias, 4) if bias is not None else None,
        "last_error": round(recent[0][1], 4),
        "worst_recent": sum(1 for _, d in recent if abs(d) > _ACCURACY_WORST_THRESHOLD_PP),
        "sample_count": len(samples),
    }


def get_valuation_payload(store, *, _snapshot=None, _monitor_data=None, _evidence_sink=None):
    """每只基金的估值维度(不含持仓)+ 行情时间 + 缓存元信息。

    funds 顺序与监控结果一致;每只只取 _VALUATION_FIELDS 白名单字段(shares/市值/盈亏被剔除)。
    v1.4.0:每只 fund 多挂一个 accuracy 块 —— 从 cache[code]['error_history'] 现算的单基金
    误差健康度(mae/bias_recent_5 / last_error / worst_recent / sample_count),前端
    DetailDrawer 展示。accuracy 块独立于 _VALUATION_FIELDS 白名单(数据源是 cache 不是
    monitor row),投影后追加。

    v1.13.0(首页永不重建 阶段 A):取数 → `project_valuation`(纯投影)→ `record_valuation_evidence`
    (展示证据记录)三段拆开；行情覆盖只调投影，最终展示证据在发布时记录。
    `_evidence_sink`(私有,首页状态机启用时由 dashboard 路径传入 dict):不在这里记证据,把 `capture_rows` /
    `incomparable_dates` / `identities` / `scope` 放进 sink,由发布入口统一经共享证据闸记录;
    此时 `display_evidence_status` 先标 deferred,发布时再回填。
    """
    # `_snapshot` 是**私有** keyword-only 入参,只由 get_dashboard_payload 传入;
    # 默认 None = 与 v1.9.44 之前逐字相同的独立取数路径。
    data = (_snapshot.monitor_data if _snapshot is not None else
            _monitor_data if _monitor_data is not None else get_monitor_result(store=store))
    if _snapshot is not None:
        cache = _snapshot.cache
    else:
        # monitor 结果的 fund_list 出自 monitor_service._load_fund_list(读取视图),取码不再逐行跑判据。
        with config.cache_read_scope(tuple(sorted(funds_schema.view_codes(data.get("fund_list", ()))))):
            cache = _cache_view()
    # v1.8.12 #11:市场归属手动覆盖 map(funds.json 用户字段;缺失/非法回退按名派生)。
    fund_rows = _snapshot.funds if _snapshot is not None else _funds_view(store, "valuation")
    projection_started = time.perf_counter()
    funds, capture_rows, incomparable_dates = project_valuation(data, cache, fund_rows)
    # v1.13.0 阶段 A:把本轮消费的分片身份交给证据闸(身份未变免读正文);无视图时闸按正文比对。
    identities = evidence_gate.identities_for(
        data.get("_cache_view"), [row.get("code") for row in capture_rows],
    )
    scope = getattr(store, "username", "")
    if _evidence_sink is not None:
        _evidence_sink.update({
            "capture_rows": capture_rows, "incomparable_dates": incomparable_dates,
            "identities": identities, "scope": scope,
        })
        evidence_status = {"persisted": None, "reason": "deferred"}
    else:
        fallback = evidence_gate.FallbackCheck.from_monitor(data)
        evidence_status = record_valuation_evidence(
            capture_rows, incomparable_dates, scope=scope, identities=identities, fallback=fallback,
        )
        if _snapshot is not None and fallback is not None and evidence_status["persisted"] is not True:
            # 预建首页也不能安装未通过核对的底稿；独立估值读取沿用原有的记账状态响应。
            from web.services.page_refresh import StaleBuild
            raise StaleBuild("首页沿用的记账台展示值未能核实，等下一次构建")
    # 纯 CPU 投影段(白名单裁剪 + echo override + 单基金 accuracy 现算),不含取数。
    record_stage("valuation_project", stage_elapsed_ms(projection_started))
    return {
        "funds": funds,
        "market_times": data.get("market_times"),
        "cached": data.get("cached", False),
        "server_elapsed_ms": data.get("server_elapsed_ms"),
        # v1.9.45:产出这批估值的那次**原始行情抓取**的身份(热流快照 / inline 真抓)。
        # `age_ms` / `stale` 在这里现算 —— monitor 结果被 5s 缓存复用时年龄会继续增长,
        # 如实反映「这批行情已经多旧」,绝不随响应时间刷新时间戳。热流未启用 / 本轮
        # 身份不可用时为 null,老客户端读不到该键与读到 null 行为一致。
        "snapshot": quote_stream.describe(data.get("quote_snapshot")),
        "display_evidence_status": evidence_status,
    }


def _mutual_profile_fields(code, cache):
    """只投影已核身份与实际生效的估值设置。缺目录、旧缓存时不猜对冲和分派方式。"""
    if not hk_mutual.is_mutual(code):
        return {}
    info = dict(hk_mutual.local_profile(code) or {})
    strategy = cache_schema.strategy_of(cache, code)
    if hk_mutual.strategy_ready(strategy):
        family = strategy.get("mutual_family")
        info.update(anchor=strategy["anchor"], fx_hedged=strategy.get("fx_hedged"),
                    family=family if family in ("tracking", "combination", "fixed_income") else None)
    return {"mutual_profile": info}


def project_valuation(data, cache, fund_rows):
    """纯投影(v1.13.0 阶段 A):monitor 结果 + 估值缓存快照 + 资金视图 → `(funds, capture_rows, incomparable_dates)`。

    不取数、不写盘、不记证据;时钟只在本函数开头取一次(`today_bjt` / 美东钟)。`capture_rows` 是展示证据
    的候选行(含 `_display_pending` / `_display_revision`),由调用方决定何时、经哪道闸记录。
    """
    today_ymd = today_bjt().strftime("%Y%m%d")
    # v1.8.17 codex round-1 P2-1:美股已收盘 session 钟快照 payload 级取一次,全部行同快照。
    # v1.10.14:在途 session 同一只美东钟一起取 —— 两者严格互斥,分开各取一次 now() 会在
    # 恰跨收盘时刻的请求里出现「既不算已收盘、也不算在途」或两边都命中的混判。
    _now_et = nav_alignment.now_us_eastern()
    now_hhmmss = _now_et.astimezone(BJT).strftime("%H%M%S")
    closed_us_session = nav_alignment.last_closed_us_session(_now_et)
    inflight_us_session = nav_alignment.us_session_in_progress(_now_et)
    # 两条来源都已经过 sanitizer,但这里仍用安全读取，既避免私有快照被误传脏行时
    # 硬下标 500，也遵守全库「不新增 ad-hoc 行判据」门禁。
    mg_overrides = {i.get("code"): i.get("market_group") for i in fund_rows}
    funds = []
    # v1.15.2:每一行展示值的身份跟着值的来源走——引擎本轮的值用引擎给的身份;被海外回显改写成槽里那一笔的,
    # 用那个槽的章(且要与这一行的值、标签对得上)。休市占位也只跟随引擎原值。
    capture_inputs = []
    unusable_labels = set()
    for row in (data.get("results") or []):
        # 港股开市却断行情:引擎归零的估值不是今天的涨跌，按缺失展示；证据采集仍按引擎的休市标记跳过。
        shown = without_stale_quote(row, today_ymd, now_hhmmss, cache.get(row.get("code")), data.get("market_times"))
        projected = {k: shown.get(k) for k in _VALUATION_FIELDS}
        projected["actual"] = official_window.public_actual(projected["actual"])
        if row.get("nav_reference_status"):
            projected["nav_reference_status"] = row["nav_reference_status"]
        if row.get("nav_lag_ledger_date"):
            projected["nav_lag_ledger_date"] = row["nav_lag_ledger_date"]
        code = projected.get("code")
        # ★ v1.9.40 UI-SEMANTICS:模型质量必须取 **echo override 之前** 的真实模型判断。
        # echo_valuation_override 会把 est_source 改写成「官方」、confidence 拉到 high
        # (或 pending 分支的 medium「官方净值未出」)—— 那是数据生命周期裁决,拿它当模型
        # 质量会把一只近窗实测很差的基金"升级"成高可信。override 里没有 model_confidence
        # 键,下面的 update 不会覆盖这两个字段。
        # 反向也守住:est_source 为空 / 为「官方」(引擎自身的 stale fallback)时模型质量
        # 不适用 → None,前端据此不画「低可信」,不再把「官净未披露」读成「模型差」。
        projected["model_confidence"], projected["model_confidence_reason"] = derive_model_confidence(
            row.get("est_source"), row.get("confidence"), row.get("confidence_reason"))
        # v1.6.60 → v1.8.17:海外 echo 行 → 估值块与「当日收益」同源同日(未确认日 pending
        # 估值优先:主选最近已收盘 session 净值日、回退 next_confirm;否则 act 已确认),
        # 消除「估值涨跌=今日盘前 / 当日收益=昨日」错位。A股 / 白天市场返 None。
        # v1.10.14:美股在途时段(北京 21:30 起)改显在途 session 的盘中值(方案 A′);同批
        # 去掉 shares>0 门槛,零份额自选行与持仓行估值列同规则。
        override = echo_valuation_override(cache.get(code), row, today_ymd, code=code,
                                           closed_session=closed_us_session,
                                           inflight_session=inflight_us_session, payload_now=_now_et)
        if override:
            projected.update(override)
        capture_inputs.append((row.get("display_identity"), bool(override), row.get("market_closed_today")))
        # 回显接管成另一个净值日的估值后，页面上的数已不是引擎那笔官方涨跌幅：
        # 那笔涨跌幅缺失或不可用，不能把接管后的估值也抹掉。
        estimate_shown = bool(override) and override.get("est_source") != "官方"


        price_only = mutual_identity.entry_price_only(cache.get(code), code)
        # 前端据此分流：只有单价时不展示涨跌与估值；参与今日汇总的与普通基金同样处理；
        # 涨幅待核时按 official_pending 说明原因。与持仓行、自选清单同一函数，三处口径不会分叉。
        projected.update(_mutual_row_fields(code, cache))
        projected.update(_mutual_profile_fields(code, cache))
        if price_only:
            # 只展示单价，不是涨幅异常，也不形成模型证据。
            projected.update(est_rate=None, est_rate_raw=None, est_nav=None, official_rate_unusable=False)
        elif row.get("official_rate_unusable") and not estimate_shown:
            projected["official_rate_unusable"] = True
            projected["est_rate"] = None
            # R6 P3-1:raw 同为引擎 0.0 占位,详情页「修正前估值」直接 fmtPct 会显 0.00% → 同样透 None(渲染「—」)
            projected["est_rate_raw"] = None
        else:
            projected["official_rate_unusable"] = False
        if row.get("official_rate_unusable") and not price_only:
            # 这笔官方涨跌幅能不能作展示误差的标签，只看引擎的判断，与页面此刻展示哪个数无关。
            unusable_labels.add(code)
        hist = (cache.get(code) or {}).get("error_history") if code else None
        projected["accuracy"] = _compute_fund_accuracy(hist)
        # v1.8.3 市场分组视图:market_group(A股/美股/海外其他)投影后追加(与白名单字段独立)。
        # v1.8.12 #11:手动覆盖优先,否则按名派生(resolve_market_group)。
        projected["market_group"] = resolve_market_group(projected.get("name"), mg_overrides.get(code), code)
        # v1.12.17 #13:主动管理型跨境基金(US / QDII 区域,以及香港互认份额 MRF,且非指数基金)。前端
        # 「QDII ⚠」与主动 QDII 风险筛选只对它判定,与持仓收益置信度的「QDII Alpha 风险」同一判据。
        # 互认份额只有真在用参照指数估值时(参与今日汇总)才谈得上「指数近似」的风险;只有单价、
        # 或参照指数未核实不出估值的份额不标,免得把「没有估值」说成「估值不准」。
        projected["active_qdii"] = projected.get("daily_ready") is not False and regions.index_approximation_risk(
            projected.get("region"), projected.get("name"), projected.get("est_source"),
            (projected.get("mutual_profile") or {}).get("anchor"),
        )
        funds.append(projected)
    # 最终展示证据必须在 echo / 官净不可用投影之后采集。一次请求整批合并、至多一次原子写，
    # 同代码由全局账本按「目标净值日 × 展示策略版本」去重；训练 error_history 完全不动。
    incomparable_dates = {}
    for projected in funds:
        code = projected.get("code")
        entry = cache.get(code) if code else None
        if not isinstance(entry, dict):
            continue
        # 多场诊断按家族名记账，另带 monitor 学习闸的具体拦截原因(block)供展示诊断细分。
        blocked = {
            (cache_schema.normalized_date(item.get("date")) or "").replace("-", ""): {
                "reason": display_evidence.MULTI_SESSION_INCOMPARABLE,
                "block": item.get("block"),
            }
            for item in (entry.get("multi_session_diag") or [])
            if isinstance(item, dict)
        }
        blocked.update({
            (cache_schema.normalized_date(item.get("date")) or "").replace("-", ""):
                "official_label_rejected"
            for item in (entry.get("official_rate_rejected") or [])
            if isinstance(item, dict)
        })
        actual = projected.get("actual") if isinstance(projected.get("actual"), dict) else {}
        if code in unusable_labels and not _rate_awaiting_verification(code, actual):
            unusable_day = cache_schema.normalized_date(actual.get("date"))
            if unusable_day:
                blocked[unusable_day.replace("-", "")] = "official_label_unusable"
        blocked.pop("", None)
        if blocked:
            incomparable_dates[code] = blocked
    quote_identity = data.get("quote_snapshot") if isinstance(data.get("quote_snapshot"), dict) else {}
    seq = quote_identity.get("seq")
    published_wall = quote_identity.get("published_wall")
    # mixed/inline 可能含账户本轮独立补抓，外层 meta 不能证明逐行输入相同；只有纯 stream
    # 快照可用于跨账户投影冲突判断。
    display_revision = (
        f"quote:{seq}:{published_wall}"
        if quote_identity.get("source") == "stream" and seq is not None
        and published_wall is not None else ""
    )
    capture_rows = []
    for row, (engine_identity, overridden, closed) in zip(funds, capture_inputs, strict=True):
        code = row.get("code")
        if row.get("nav_reference_status") or hk_mutual.daily_excluded(cache.get(code) if code else None, code):
            continue
        target = cache_schema.normalized_date(row.get("effective_date"))
        entry = cache.get(code) if code else None
        pending = entry.get("pending_estimates") if isinstance(entry, dict) else None
        pending_days = {
            cache_schema.normalized_date(day) for day in pending
        } if isinstance(pending, dict) else set()
        capture = {
            **row,
            "_display_pending": bool(target and target in pending_days),
            "_display_revision": display_revision,
        }
        # 只有原拟合因缺汇率被拦的单场冠军才可能独立结算。公开 actual 已剥离官净窗口，
        # 在同一份缓存的内部官净上核验披露间隔，结论仅随采集行交给证据闸。
        actual = row.get("actual")
        if isinstance(actual, dict):
            day = official_window.compact_ymd(actual.get("date"))
            block = incomparable_dates.get(code, {}).get(day)
            if isinstance(block, dict) and block.get("block") == "fx_neutral_reference":
                internal = mutual_identity.actual_of(entry, code)
                if internal and same_persisted(official_window.public_actual(internal), actual):
                    capture["_us_display_label"] = display_evidence.us_display_label(code, internal)
        # 只给证据行传递休市标记。回显接管时展示的是独立的历史值，零涨幅也可能有效。
        if closed and not overridden:
            capture["market_closed_today"] = closed
        if hk_mutual.is_mutual(code):
            # 互认份额的涨跌幅逐日核实、可能迟到几天：把官方记录里每个净值日的结论带给展示账本，
            # 待核的日子留着等核实，核实后按那一天的涨跌幅补配。普通基金不带，账本行为不变。
            window = official_window.daily_conclusions(mutual_identity.actual_of(entry, code))
            if window is not None:
                capture["_official_window"] = window
        # v1.15.2:这只基金这一行的展示是候选记账台的候选给的 → 把那一段展示身份带给展示账本(逐代码的
        # 展示身份);其余行不带,账本按全局版本记。标签是候选的却定不出身份的行,账本不记(身份不明)。
        if champion_model.is_champion_source(row.get("est_source")):
            identity = (
                _slot_display_identity(pending, target, row) if overridden
                else engine_identity if champion_model.is_champion_identity(engine_identity) else None
            )
            if identity:
                capture["_display_identity"] = identity
        capture_rows.append(capture)
    return funds, capture_rows, incomparable_dates


def _rate_awaiting_verification(code, actual) -> bool:
    """互认份额最新净值日的涨跌幅只是还没核实（分红待核、证据没取全）。

    这不是上游给了一笔坏涨跌幅：净值已出，核实后会补上。展示样本要留着等，不能记成「官方涨跌幅不可用」。
    """
    return (hk_mutual.is_mutual(code) and isinstance(actual, dict) and actual.get("rate") is None
            and isinstance(actual.get("rate_pending"), str) and bool(actual["rate_pending"]))


def _slot_display_identity(pending, target, row):
    """这一行的值取自目标净值日的待配对槽(海外回显)时,那个槽的展示章给出的候选身份;对不上返回 None。

    要求槽里的身份、来源证据、标签成组成立,并且槽里盖的展示值与标签正是这一行展示的。
    """
    if not target or not isinstance(pending, dict):
        return None
    shown = safe_finite(row.get("est_rate"))
    for day, slot in pending.items():
        if cache_schema.normalized_date(day) != target or not isinstance(slot, dict):
            continue
        identity = slot.get("display_policy_version")
        stamped = safe_finite(slot.get("display_rate"))
        if (
            champion_model.is_champion_identity(identity)
            and champion_model.slot_identity_ok(slot, _DISPLAY_POLICY_VERSION)
            and slot.get("display_source") == row.get("est_source")
            and shown is not None and stamped is not None and abs(shown - stamped) < 5e-5
        ):
            return identity
        return None
    return None


def record_valuation_evidence(capture_rows, incomparable_dates, *, scope, identities=None, fallback=None):
    """展示证据记录(今日行为,v1.13.0 由 `get_valuation_payload` 拆出):整批合并、至多一次原子写。

    返回 `display_evidence_status`。独立估值读取回传该状态，首页据此决定能否发布底稿。
    同代码由全局账本按「目标净值日 × 展示策略版本」去重;训练 error_history 完全不动。
    `identities`:本轮消费的分片身份(code → 身份),交给共享证据闸核「行消费的 actual 仍是盘上当前值」。
    """
    evidence_status = {"persisted": True, "reason": None}
    try:
        if display_evidence.load_display_evidence().get("corrupt"):
            raise display_evidence.DisplayEvidenceCorruptError("展示证据账本损坏")
        # 远程写者只转发核对依据；核对和写盘都在主进程的同一组锁内完成。
        _record_display_batch(
            capture_rows,
            display_policy_version=_DISPLAY_POLICY_VERSION,
            incomparable_dates=incomparable_dates,
            scope=scope,
            identities=identities,
            fallback=fallback,
        )
    except evidence_gate.EvidenceGateRejected as exc:
        # 官净、已配对目标日或沿用的展示值校验失败；整份不记，交由调用方处理发布。
        # (不新增 observability 数值元数据:静态槽位 _MAX_METRICS 已满,拒绝原因以 WARNING 可见。)
        logger.warning("展示误差证据被共享证据闸拒绝,本次不记: %s", exc)
        evidence_status = {"persisted": False, "reason": "evidence_gate_rejected"}
    except build_jobs.EvidenceAckLost:
        # 已送达主进程、回执丢失：主进程照常写完并回调观察者，这里不重发，状态记未知。
        logger.warning("展示误差证据回执丢失，本次页面继续返回")
        evidence_status = {"persisted": None, "reason": "evidence_ack_lost"}
    except build_jobs.EvidenceRpcFailed:
        logger.warning("展示误差证据未送达主进程，本次页面继续返回")
        evidence_status = {"persisted": False, "reason": "evidence_rpc_failed"}
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning("展示误差证据写入失败，本次页面继续返回: %s", type(exc).__name__)
        evidence_status = {"persisted": False, "reason": "evidence_write_failed"}
    return evidence_status

def get_portfolio_payload(store, *, _snapshot=None):
    """持仓维度:positions(shares/成本/市值/盈亏率/weight)+ 组合汇总。

    复用 get_positions_result(build_positions_payload),只把扁平的总计字段收进 summary,
    与 /api/valuation 的结构口径一致(数据列表 + 元信息分离)。仅含 shares>0 的持仓。

    ★ v1.9.44 第二批:带 `_snapshot` 时仍调**同一个** `get_positions_result`,只多传两个
    私有 keyword-only 入参(`_monitor_data` / `_fund_list`)。它在 `MONITOR_CACHE_LOCK` 内
    确认「槽还是这份 monitor_data、指纹与快照里的 funds 视图一致、未过 TTL」之后才复用,
    省掉的是**第二次 funds 载入**——槽的二次校验一次都没少;任一条不成立就在函数内部整条
    回落旧路径(重读 funds / 必要时重跑 monitor)。**绝不**直接
    `build_positions_payload(_snapshot.monitor_data)` —— 那会绕开二次校验,在「monitor 返回
    之后、投影之前发生买入并 invalidate」的窗口里漏掉刚下单的 pending_buy。
    阶段名沿用 `positions_build`,与独立端点同口径。
    """
    if _snapshot is not None:
        data = get_positions_result(
            store=store,
            _monitor_data=_snapshot.monitor_data,
            _fund_list=_snapshot.funds,
        )
    else:
        data = get_positions_result(store=store)
    return portfolio_from_positions(data)


def portfolio_from_positions(data):
    """持仓投影结果(`build_positions_payload` / `project_positions` 的返回)→ `/api/portfolio` 形状(v1.13.0 抽出,纯函数)。"""
    summary_keys = (
        "total_market", "total_cost", "total_rate", "holding_pnl_cost", "holding_pnl_count",
        "estimated_daily_pnl", "estimated_daily_pnl_pct",
        "official_daily_pnl", "official_daily_pnl_pct",
        "actual_daily_pnl", "actual_daily_pnl_pct",
        "daily_pnl_error", "daily_pnl_error_pct",
        # v1.9.15:组合估值预览单一真源。部分卖出 drift 已补进当前持仓行，
        # holding = Σ 当前持仓行，sell = 完全清仓虚拟行，daily = holding + sell。
        # as_of 是 payload 级单一时钟；七个 count 只数当前持仓(v1.12.36 加 estimate)。
        "preview_daily_pnl", "preview_daily_pnl_pct",
        "preview_holding_pnl",
        "preview_sell_pnl", "preview_as_of",
        "preview_official_count", "preview_live_count", "preview_locked_count",
        # v1.12.36:债基均值今日估算单列一档
        "preview_estimate_count",
        "preview_pending_count", "preview_closed_count", "preview_missing_count",
        # 海外累计版:pending 行中含在途场的只数(头条「含在途 K 只」)
        "preview_inflight_count",
        # v1.10.23:pending 行中「缺汇率参考态」的只数(头条「含参考 K 只」,同位置)
        "preview_reference_count",
        # v1.6.0:覆盖率 4 计数(SummaryBar"今日收益覆盖:N 确认 / N 预估 / N 缺失")
        "daily_pnl_official_count", "daily_pnl_estimated_count",
        "daily_pnl_missing_count", "daily_pnl_error_matched_count",
        # v1.6.39:pending 赎回中市值 + 笔数,前端 SummaryBar 副标签用
        "pending_market", "pending_count",
        # v1.8.5:pending 申购在途 + 笔数(对称赎回中市值),前端 SummaryBar 副标签用。
        # 缺这两个 key → /api/portfolio 与复用它的 /api/dashboard summary 都拿不到,
        # 前端「申购在途」副标签永不显示(consumer-side 投影白名单必须同步加)。
        "pending_buy_market", "pending_buy_count",
        # v1.15.3:自动结算失败、等人工处理的在途笔数与金额(单列)
        "failed_pending_count", "failed_pending_market",


        "booked_daily_pnl", "booked_daily_pnl_pct", "booked_date",
        "booked_count", "booked_missing_count", "booked_cleared_pnl",
    )
    return {
        "positions": data.get("positions") or [],
        "summary": {**{k: data.get(k) for k in summary_keys},
                    # 旧快照未提供定点金额时保留字段缺失，显式 null 表示没有可确认收益。
                    **({"holding_pnl_amount": data["holding_pnl_amount"]} if "holding_pnl_amount" in data else {}),
                    **({"daily_cost": data["daily_cost"]} if "daily_cost" in data else {}),
                    **({"booking_preview": data["booking_preview"]} if data.get("booking_preview") is not None else {})},
    }


def get_watchlist_payload(store, *, _snapshot=None):
    """轻量自选清单:全部跟踪基金的 code/name/region/是否持仓/策略元信息。

    **不跑 run_monitor**(不抓行情),只读 funds + cache.strategy,供前端先渲染列表骨架、
    再按需拉 /api/valuation 填估值。region 按基金名归类(与估值台 region 同口径的轻量版)。

    ★ 带 `_snapshot` 时复用 dashboard 那份 funds 视图与 cache 快照。安全性:本函数只从
    cache 读 `strategy`(`cache_schema.strategy_of`),而 dashboard 里唯一可能在快照之后
    改写 cache 的是 `build_positions_payload` 的 buy_ljjz 预取 —— 它不碰 strategy,
    所以「快照 vs 现取」在本函数的输出上没有差别。
    """
    fund_list = _snapshot.funds if _snapshot is not None else _funds_view(store, "watchlist")
    if _snapshot is not None:
        cache = _snapshot.cache
    else:
        with config.cache_read_scope(tuple(sorted(funds_schema.view_codes(fund_list)))):
            cache = _cache_view()
    funds = []
    projection_started = time.perf_counter()
    for item in fund_list:
        code = item["code"]
        # R27-P2#1:本模块直读 load_cache_readonly(不经 monitor 的 _init_strategies
        # 自愈),坏 entry / 坏 strategy 都得在读侧降级 —— 旧写法两处会抛
        # AttributeError:entry 非 dict 时 `.get`、strategy 非 dict 且 truthy 时
        # `or {}` 留下原值再 `.get("algo_id")`。
        strat = cache_schema.strategy_of(cache, code)
        _pending = _row_pending_fields(item)
        funds.append({
            "code": code,
            "name": item["name"],
            "region": "MRF" if hk_mutual.is_mutual(code) else regions.classify_region(item["name"]),
            **_mutual_row_fields(code, cache),
            **_mutual_profile_fields(code, cache),
            # v1.8.3:市场分组视图系统桶 —— 与 region 同款「不依赖估值可用性」口径(自选/估值缺失
            # 基金也有桶,避免市场 tab/卡漏基金)。v1.8.12 #11:手动覆盖优先(resolve_market_group)。
            "market_group": resolve_market_group(item["name"], item.get("market_group"), item.get("code")),
            "has_position": D(item.get("shares")) > 0,
            # v1.10.17(T52):申购在途落在零份额自选基金上时 positions 没有它,行上要能看到 ——
            # 与 /api/portfolio 行同一 helper,笔数 / 金额口径 = 汇总 pending_buy_count / _market。
            "pending_buy_count": _pending["pending_buy_count"],
            **({"mutual_unchecked_count": _pending["mutual_unchecked_count"]} if _pending.get("mutual_unchecked_count") else {}),
            "pending_buy_amount": _pending["pending_buy_amount"],
            # v1.15.3(Review R1):零份额基金也可能还有在途赎回 / 待处理,删除确认框要写明
            "pending_sell_count": _pending["pending_sell_count"],
            "failed_pending_count": _pending["failed_pending_count"],
            "algo_id": strat.get("algo_id"),
            "desc": strat.get("desc", ""),
            # 阶段5:标签(自动+手动合并)/ 分组 / 定投计划,供前端筛选/分组 tab/徽标
            "tags": merged_tags(item, strategy=strat),
            "group": item.get("group") or "",
            "dca": item.get("dca"),
            **({"cost_review_invalid": True} if cost_order.review_invalid(item) else
               {"cost_review": cost_order.review_status(item)} if "cost_review" in item else {}),
        })
    record_stage("watchlist_project", stage_elapsed_ms(projection_started))
    return {"funds": funds}


def get_portfolio_history_payload(days: int = 365, *, store):
    """组合资产每日快照兼容接口:[{date, market_val, total_cost, pnl_rate, fund_count}]。
    复用 snapshot_service.get_portfolio_history(.fc_portfolio_history.json),只读。days 限白名单。

    v1.12.12:月度收益改由 ``earnings_service`` 按官方净值日计算(带完整性与近似标记)，这里
    只投影资产快照，并剥离历史文件中未经校验的 actual_daily_pnl(旧版可能残留盘中估值)
    与旧固化字段，绝不把它们当成已确认收益。"""
    if days not in _ALLOWED_HIST_DAYS:
        days = 365
    history = get_portfolio_history(days=days, store=store)
    projected = []
    for point in history:
        clean_point = dict(point)
        clean_point.pop("actual_daily_pnl", None)
        clean_point.pop("_earnings_persist_from", None)
        clean_point.pop("actual_pnl_basis", None)
        projected.append(clean_point)
    return {"history": projected, "days": days}


def get_dashboard_payload(store, *, _quote_meta=None, viewer_role="user", _monitor_data=None, _state_seed=None):
    """账户作用域只限制估值缓存，不改变资金视图和 monitor 二次守门。

    `_state_seed`(私有,v1.13.0 阶段 A):首页状态机启用时传入 dict,本函数把基底所需的输入
    (monitor 结果含 `_cycle_inputs`、资金视图、缓存快照、推迟记录的证据批次)放进去,证据改由发布入口记。"""
    with dashboard_positions_copy():
        return _get_dashboard_payload(
            store, _quote_meta=_quote_meta, viewer_role=viewer_role, _monitor_data=_monitor_data,
            _state_seed=_state_seed,
        )


def assemble_dashboard(valuation, portfolio, watchlist, *, funds_revision):
    """首屏聚合(v1.13.0 抽出,纯函数):四段 → 单响应 + 持仓低可信计数。

    low_confidence_count 口径与前端摘要一致:**持仓内**(held)模型低可信的只数;
    数据生命周期裁决与冷启动 verifying 不计入(v1.9.6 P2-3:anomaly 波动提示也不计入)。
    """
    # v1.6.57 codex round-2 P2:positions 含 cleared_today 虚拟行(清仓 + 今日有 sell),低可信计数只看
    # "当前持仓",在源头过滤。
    held = {p.get("code") for p in portfolio["positions"] if not p.get("cleared_today")}
    low_confidence_count = 0
    for f in valuation["funds"]:
        if f.get("code") not in held:
            continue
        # v1.9.40 first_full P2:与前端 isModelLowConfidence 同口径 —— `model_confidence` 已剥掉
        # 「官净未披露 / 官方回显」等生命周期裁决；verifying 再排除冷启动降档。不能反过来只看
        # adapt_status：FOF 波动守门可能形成 adapt_status=exact + model_confidence=low，那仍是真模型质量风险。
        if f.get("model_confidence") == "low" and f.get("adapt_status") != "verifying":
            low_confidence_count += 1
    return {
        "valuation": valuation,
        "portfolio": portfolio,
        "watchlist": watchlist,
        "funds_revision": funds_revision,
        "low_confidence_count": low_confidence_count,
    }


def funds_revision_of(store):
    """资金文件版本串(inode:mtime_ns:size);缺文件 "missing",读失败 None。"""
    try:
        funds_stat = store.funds_file.stat()
        return f"{funds_stat.st_ino}:{funds_stat.st_mtime_ns}:{funds_stat.st_size}"
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        logger.warning("资金版本读取失败，本次退化为未知: %s", type(exc).__name__)
        return None


def _get_dashboard_payload(store, *, _quote_meta=None, viewer_role="user", _monitor_data=None, _state_seed=None):
    """首屏聚合:一次返回 valuation + portfolio + watchlist + 持仓低可信计数。

    valuation/portfolio 共享同一份 monitor 快照(get_monitor_result 5s 缓存 + single-flight,
    不重复抓行情),watchlist 只读 funds;聚合成单响应,省首屏 3 次并发请求 / 减少状态抖动。
    low_confidence_count 口径与前端摘要一致:**持仓内**(held)模型低可信的只数；
    数据生命周期裁决与冷启动 verifying 不计入(v1.9.6 P2-3:anomaly 波动提示也不计入)。
    v1.12.62:原供前端误差诊断的 valuation_quality / anchor_adapt / valuation_todo /
    valuation_accuracy 四块随之删除。viewer_role 当前不影响响应内容(按角色区分范围的只有已删的
    误差健康度);保留它是因为首页快照仍按 admin / nonadmin 两个页面变体分存,合并变体属存储布局变更。

    v1.6.7:portfolio_history 不再默认包含。首屏不消费历史资产快照(只显示当前持仓 +
    估值)。v1.9.46 正式收益图改走 /api/portfolio/returns；history 只保留收益日历兼容消费。首屏 payload
    减少 ~N*5 字段(每日快照 4 字段 × 365 天)。
    """
    # v1.9.44 可观测性:首屏各段各自计时,出参走 Server-Timing(响应 JSON 结构不变)。
    # 各段自身还会记 monitor 缓存 / run_monitor / positions_build 等下层阶段,
    # 于是「首屏慢在哪一段、那一段又慢在哪一步」一条响应头就能读出来。
    #
    # v1.9.44 第二批:先建一次性只读快照,再把同一份快照交给四段的纯投影路径。
    # ★ 取数顺序刻意保持与旧实现一致:monitor 必须在 cache 之前 —— run_monitor 会写
    #   error_history / pending_estimates,cache 先读就会拿到本轮之前的旧误差表,
    #   单基金 accuracy 会整体落后一轮。
    # ★ 组装顺序也不动(valuation → portfolio → watchlist → aggregate),不并行化。
    with stage("dashboard_monitor"):
        monitor_data = (_monitor_data if _monitor_data is not None
                        else get_monitor_result(store=store))
    finish_positions_capture()
    monitor_view = monitor_data.get("_cache_view")
    if monitor_view is not None:
        from web.services.page_refresh import StaleBuild

        codes = tuple(sorted(monitor_view.scope_codes or ()))
        consumed = tuple((code, monitor_view.file_identities.get(code)) for code in codes)
        record_projection_read("quant", consumed, lambda: dashboard_identity.cache_identity(codes))
        # v1.12.22:只在官净事实变化时整页重建；别的账户写回共有基金的估值槽 / 误差表不再作废本页
        # (持久化证明仍按完整文件身份，见上一行 record_projection_read)。
        if not config.view_official_facts_current(monitor_view):
            raise StaleBuild("monitor 输入已变化，整页重新构建")
    if _quote_meta is not None:
        _quote_meta.update(monitor_data.get("quote_snapshot") or {})
    # 先保留 monitor 后的资金视图校验，再由同一份账户代码限定缓存读取。
    funds = _funds_view(store, "dashboard")
    with config.cache_read_scope(tuple(sorted(funds_schema.view_codes(funds)))):
        cache = _cache_view()
    snapshot = _ReadSnapshot(monitor_data=monitor_data, funds=funds, cache=cache)
    evidence_sink = {} if _state_seed is not None else None
    with stage("dashboard_valuation"):
        valuation = get_valuation_payload(store=store, _snapshot=snapshot, _evidence_sink=evidence_sink)
    with stage("dashboard_portfolio"):
        portfolio = get_portfolio_payload(store=store, _snapshot=snapshot)
    with stage("dashboard_watchlist"):
        watchlist = get_watchlist_payload(store=store, _snapshot=snapshot)
    aggregate_started = time.perf_counter()
    funds_revision = funds_revision_of(store)
    payload = assemble_dashboard(valuation, portfolio, watchlist, funds_revision=funds_revision)
    # v1.12.62:估值质量 / 锚适配 / 待办 / 误差健康度四块(及其同名阶段)随前端误差诊断删除,这段只剩低可信计数。
    record_stage("dashboard_aggregate", stage_elapsed_ms(aggregate_started))
    if monitor_view is not None and not config.view_official_facts_current(monitor_view):
        # positions 的重查可能重跑 monitor；整页不能混拼两个官净事实轮次。
        raise StaleBuild("首页投影期间 monitor 输入已变化")
    if _state_seed is not None:
        # v1.13.0 阶段 A:基底 seed —— 状态机以同一 monitor 结果(含 `_cycle_inputs`)、资金视图与缓存快照只换行情重算;
        # 证据批次推迟到发布入口经共享证据闸记录(evidence_sink 为空 = 本轮没有可记行)。
        _state_seed.update({
            "store": store, "viewer_role": viewer_role, "monitor_data": monitor_data, "funds": funds,
            "cache": cache, "funds_revision": funds_revision, "evidence": evidence_sink,
        })
    return payload
