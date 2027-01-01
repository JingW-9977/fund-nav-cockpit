// 与后端 web/services/api_service.py 投影 payload 对齐。
// 数字字段:float 与 Decimal(est_nav 等,经 FastAPI jsonable_encoder)常规均为 JSON number;原样回显的
// 未 Decimal 化磁盘值与显式转串字段为定点字符串(见 docs/API.md「1. 说明」)。dashboard 冷启动快照
// 恢复的响应自 v1.12.8 起与实时同形(快照落盘前经 jsonable_encoder)。统一按 Num 处理。

export type Num = number | string | null

export interface Candidate {
  method: string
  rate: Num
  error_recent: Num
  // v1.3.0:候选 winner 标记。selected 仅一个候选为 true。
  // (v1.16.0:混合权重 weight 随混合候选退役删除;旧快照里带着这个键也不再读。)
  selected?: boolean
  // v1.3.1:同日比较胜率(近 _CANDIDATE_ERROR_RECENT_N 个 comparable 日期里 |diff| 最小的次数比例)。
  // 与 error_recent(纯 MAE)互补;无可比样本 → null/0。
  win_rate_recent?: number | null
  sample_n?: number
}

/** v1.4.0:单基金盘后误差健康度块(每只 fund 投影时附带,无样本时字段 null / 0)。
 *  与组合层 ValuationAccuracy 互补:组合看整体准不准,单基金看哪只在拖后腿。
 *  sample_count < 5 时前端展示"样本不足,暂不评估准确性"。 */
export interface FundAccuracy {
  mae_recent_5: number | null   // 近 5 样本 MAE(pp)
  bias_recent_5: number | null  // 近 5 样本 signed bias(pp);> 0 长期高估、< 0 长期低估
  last_error: number | null     // 最新一次 signed diff(按 date 降序取 [0])
  worst_recent: number          // 近 5 里 |diff| > 1.0pp 的次数
  sample_count: number          // 全部有效 diff 样本数(不限窗口,≈ error_history_n)
}

/** 市场分组视图(v1.8.3)系统桶:后端 classify_market_group 派生,与用户手动 group 正交并存。
 *  v1.8.12 起两桶(A股/海外)。 */

// 快照 by_market(后端 serve 时已归并)与 localStorage 残留(market.ts sanitize 清洗)。
export type MarketGroup = 'A股' | '海外'

/** /api/valuation 的单只基金(白名单 _VALUATION_FIELDS 投影,不含持仓字段)。 */
export interface MutualProfile {
  hk_code?: string
  currency?: 'CNY'
  hedge?: 'hedged' | 'unhedged' | 'unknown'
  payout?: 'distribution' | 'accumulation' | 'unknown'
  anchor?: string
  fx_hedged?: boolean | null
  family?: 'tracking' | 'combination' | 'fixed_income' | null
}

export interface ValuationFund {
  mutual_profile?: MutualProfile
  code: string
  /** 仅香港互认份额带：只有单位净值 / 是否参与今日预估与入账汇总 / 官方涨跌幅待核的原因。 */
  nav_only?: boolean
  daily_ready?: boolean
  official_pending?: MutualOfficialPending | null
  name: string
  effective_date: string | null
  est_rate: Num
  est_nav: Num
  est_source: string | null
  est_rate_raw: Num
  error_offset: Num
  error_history_n: number | null
  fit_mae: Num
  // v1.9.27 fit 幅度校准。三者同组:beta 为 null = 本轮未校准(未入白名单/开关关/样本不足/
  // beta 越界拒绝)。★ fit_amp_mae 与 fit_mae **不同口径** —— 前者是校准后前向残差、只统计
  // beta 生效日;为 null(暖机期 n 未达门槛)时消费方须保守沿用 fit_mae,不得互相顶替。
  fit_amp_beta: Num
  fit_amp_mae: Num
  fit_amp_n: number | null
  est_rate_band: Num
  est_rate_band_source: string | null
  est_rate_band_n: number | null
  est_rate_low: Num
  est_rate_high: Num
  fx_adjustment_pp: Num
  fx_pair: string | null
  region: string | null
  is_today_real: boolean | null
  /** v1.10.17 D 批:展示走官方路径但官方涨幅可证明非法(非有限 / 与单位净值不自洽 / 多来源冲突)时 true,
   *  此时 est_rate 为 null(渲染「—」);估值行恒带(常态 false),无估值行的自选为 undefined。 */
  official_rate_unusable?: boolean
  est_time: string | null   // 真实估值时间戳(GSZ gztime,如 "2026-05-25 11:15");无 GSZ 为 null
  // 跨日行情波动提示(今日估值 vs 上一净值日 >1.5pp),非模型质量或低可信定性。
  anomaly: boolean | null
  /** 引擎综合置信度。★ 两义混用的历史字段:est_source 为空 / 为「官方」时它裁的是
   *  「今天官净出没出 / 有没有可用估值源」,不是模型质量;海外 echo 覆盖还会把它拉到
   *  high。展示模型可信度请用 model_confidence,本字段只作兼容与详情页原样展示。 */
  confidence: string | null
  confidence_reason: string | null
  /** v1.9.40 UI-SEMANTICS:纯模型质量(high/medium/low),echo 覆盖**之前**的判断。
   *  null = 模型质量不适用(展示值来自 stale fallback / 已发布官净,不是模型算的),
   *  ≠「低」。估值行恒带;无估值行的自选为 undefined,同样按「不适用」处理。 */
  model_confidence?: 'high' | 'medium' | 'low' | null
  model_confidence_reason?: string | null
  candidates: Candidate[] | null
  actual: FundActual | null
  /** 有值时仅展示较早的官方净值和参考市值，日期为账本已见的净值日。 */
  nav_lag_ledger_date?: string
  /** 仅可展示的参考价或完全缺价，不能用于记账。 */
  nav_reference_status?: 'lagging' | 'expired' | 'withdrawn' | 'missing'
  // v1.4.0:单基金误差健康度块;估值行恒带 5 字段(无样本时 null/0)。
  // 无估值行的自选没有这块 → 标 optional。
  accuracy?: FundAccuracy | null
  // v1.7.3 自动锚适配契约(provenance 上浮;估值行恒带,无估值行的自选缺 → optional)
  anchor_code?: string | null
  anchor_source?: 'manual' | 'f10' | 'f10_benchmark' | 'keyword' | 'default' | 'none' | null
  anchor_label?: string | null          // 展示名(= 后端 desc,如「中证银行指数跟踪」)
  tracking_name?: string | null         // F10 原始跟踪指数名(仅 f10 路径)
  adapt_status?: 'exact' | 'approximate' | 'verifying' | 'low_confidence' | 'unresolved' | 'not_applicable' | null
  // v1.8.3 市场分组视图系统桶(后端 classify_market_group 派生;估值行恒带)。
  market_group?: MarketGroup | null
  /** v1.12.17 #13:主动管理型跨境基金(US / QDII 区域且名称不是指数 / ETF / 联接等被动产品;
   *  估值行恒带,无估值行的自选缺省)。「QDII ⚠」与主动 QDII 风险筛选只对它判定。 */
  active_qdii?: boolean
  /** 海外按净值日分场复利累计明细(只有真外盘 us 锚的隔夜基金在未确认净值日才带;
   *  其它行缺省为 undefined)。前端只读它做「区间 / 场次 / 完整性」说明,数值仍以
   *  est_rate / est_nav 为准。 */
  est_accumulation?: EstAccumulation | null
}

/** 海外分场累计明细(后端 core/valuation/overseas_sessions.accumulation_detail)。
 *  日期均为 YYYY-MM-DD;金额不可用时 estimated_nav 为 null、amount_available 为 false ——
 *  消费方不得把缺失格式化成 0。 */
export interface EstAccumulation {
  target_nav_date: string | null
  cutoff_session: string | null
  includes_inflight: boolean
  inflight_session: string | null
  session_count: number
  inflight_count: number
  sessions: string[]
  session_range: [string, string] | null
  expected_count: number | null
  missing_sessions: string[]
  completeness: 'complete' | 'partial' | 'unknown'
  completeness_reason: string
  issues: [string, string][]
  as_of: string | null
  quote_as_of: string | null
  value_kind: 'single' | 'compound' | 'legacy'
  compound_block: string | null
  formula_versions: string[]
  legacy_slot: boolean
  session_aware: boolean
  base_kind?: 'official' | 'estimated_chain' | 'unavailable'
  base_nav?: string | null
  base_nav_date?: string | null
  official_nav_date?: string | null
  base_reason?: string
  chain?: { nav_date: string | null; growth: string; kind: string }[]
  estimated_nav: string | null
  amount_available: boolean | null
  /** 累计不完整 / 待确认时「已记录部分」的涨幅(pp);此时 est_rate / preview 金额为 null,
   *  它只进明细,不得当主估值渲染。完整时为 null。 */
  partial_rate?: number | null
  state?: string
  complete?: boolean
  /** v1.10.23 假期 FX 保底分层(设计稿 §6/§7;overseas_sessions.accumulation_detail 恒带)。 */
  /** 该场缺汇率(L3 参考场)的 session 列表(YYYY-MM-DD)。 */
  fx_unknown_sessions?: string[]
  /** 任一场缺汇率 → 整段是「FX 未知的参考累计」:值按汇率不变假设算,confidence 恒 low。 */
  reference?: boolean
  /** 节后首笔新鲜汇率到来后已按假期前后报价做整段补算。 */
  fx_recovered?: boolean
  /** v1.10.23 R5:`FC_FX_FALLBACK=0` 且该槽带保底出身 → 该目标的值被整体拒收
   *  (主值 / partial_rate / 估算净值 / 金额全空,completeness_reason=fx_fallback_disabled)。
   *  前端只读:不必据此改渲染,既有「不完整」分支已覆盖;留字段供排障看清原因。 */
  fallback_rejected?: boolean
  /** 整段汇率因子 level_after / level_before(Decimal 字符串);未补算为 null。 */
  fx_growth?: string | null
  /** 逐场汇率层 {session: 'fresh' | 'close_recovery' | 'neutral_reference'}。 */
  fx_modes?: Record<string, string>
}

/** 互认份额最新净值日的官方涨跌幅为什么还空着(后端 `_mutual_row_fields.official_pending`):
 *  dividend = 两处来源在分红上对不上；coverage = 净值已出、核对材料还没取全(含窗口边界)。 */
export type MutualOfficialPending = 'dividend' | 'coverage'

/** 官方结算口径(估值台 row 自带):单位净值 + 当日官方涨幅 + 净值日期。 */
export interface FundActual {
  nav_only?: boolean
  nav?: Num
  ljjz?: Num
  rate?: Num
  date?: string
}

/** market_times 里单只市场指数(monitor._build_market_times 透传,腾讯实时)。 */
export interface MarketIndex {
  name: string
  price: number
  change_pct: number
  date?: string
}

/** 单个市场槽位:开闭市状态 + 文案 + 该市场指数列表(jp 无 indices)。 */
export interface MarketSlot {
  status: string
  text: string
  indices?: MarketIndex[]
  /** 日历确认今天开市、但指数行情仍停在更早的日期:行情陈旧，不是休市。 */
  quote_stale?: boolean
  /** 仅港股:各指数这一轮的行情日(YYYYMMDD)，没取到的不列。页面不直接使用。 */
  quote_dates?: Record<string, string>
}

/** /api/valuation 的 market_times:各市场状态 + 指数行情 + A股是否交易日。 */
export interface MarketTimes {
  cn?: MarketSlot
  hk?: MarketSlot
  us?: MarketSlot
  jp?: MarketSlot
  gold?: MarketSlot
  is_trading_day?: boolean
  /** v1.8.13:下一交易时段开始时刻(epoch 秒)—— 盘后档对齐唤醒用;算不出下一时段时为 null。 */
  next_trading_ts?: number
  /** v1.12.22:本轮 monitor 计算各市场状态所用的时钟快照(北京时间 ISO-8601);与同轮 `snapshot.as_of` 配对判行情滞后。 */
  as_of?: string | null
}

export interface ValuationPayload {
  funds: ValuationFund[]
  market_times: MarketTimes | null
  cached: boolean
  server_elapsed_ms: number | null
  snapshot?: {
    as_of: string | null
    age_ms: number
    seq: number | null
    source: string | null
    stale: boolean
    degraded: boolean
  } | null
}

/** 定投计划(阶段5):金额 + 频率 [+ 执行日]。 */
export interface DcaPlan {
  /** 人民币互认计划锁定的渠道费率与香港份额编号。 */
  fee_rate?: string
  mutual_hk?: string
  // 后端金额域为 Decimal(业务 loader 已转换),响应为 JSON number(v1.12.8 起 dashboard 冷启动快照恢复亦然);
  // 类型保留 string 以兼容 v1.12.7 及更早后端冷启动快照里的定点字符串。
  amount: number | string
  freq: 'weekly' | 'monthly' | 'daily'
  day?: number
}

export interface CostReview {
  retracted?: string[]
  deferred: string[]
  late: string[]
  revision: string
}

/** dashboard.watchlist 的单只基金(轻量,不跑估值)。 */
export interface WatchlistFund {
  code: string
  name: string
  region: string
  /** 仅香港互认份额带：只有单位净值 / 是否参与今日预估与入账汇总 / 官方涨跌幅待核的原因。 */
  nav_only?: boolean
  daily_ready?: boolean
  official_pending?: MutualOfficialPending | null
  // v1.8.3:市场分组视图系统桶 —— 全量自选清单口径,供估值缺失的持仓兜底落桶(不从市场视图消失)。
  market_group?: MarketGroup | null
  has_position: boolean
  /** v1.10.17(T52):该基金申购在途笔数 / 扣款金额(零份额自选也有)。 */
  pending_buy_count?: number
  mutual_unchecked_count?: number
  pending_buy_amount?: Num
  /** v1.15.3:在途赎回笔数与结算失败待处理笔数(零份额基金也有),删除确认框用。 */
  pending_sell_count?: number
  failed_pending_count?: number
  algo_id: string | null
  desc: string
  // 阶段5:标签(自动+手动)/ 分组 / 定投
  tags: string[]
  group: string
  dca: DcaPlan | null
  cost_review?: CostReview | null
  cost_review_invalid?: boolean
}

export interface WatchlistPayload {
  funds: WatchlistFund[]
}

/** v1.5.0:当日预估/官方/误差收益块,挂在 Position 与 PortfolioSummary。
 *  核心机制:estimated_daily_pnl 在官方公布后仍保留盘中最后值(由后端 intraday_pnl_snapshot 实现),
 *  与 official_daily_pnl 同时存在 → 用户能比较"盘中预估 vs 官方确认"。
 *  pnl_est_confidence 为 null 表示无估值;reason 文案"今日无实时估值/缺少估值净值/QDII Alpha 风险/
 *  估值样本不足/有效盘中估值"对应展示策略(低可信带橙标记,无估值整段灰显)。
 *  v1.6.0:加 official_daily_pnl_status(三态)+ official_nav_date(即使 stale 也透出,
 *  让前端在"为什么没有今日确认收益"问题上能展示"最近官方净值: YYYY-MM-DD"而不是空白)。 */
export interface DailyPnlFields {
  estimated_daily_pnl: number | null
  estimated_daily_pnl_pct: number | null   // / total_cost * 100
  estimated_daily_pnl_source: string | null
  estimated_daily_pnl_time: string | null
  // v1.6.8 P0-2:估值状态多态 + 锁定时戳。回答"这个预估值是冻结的还是实时的"。
  //   locked_intraday → 走 intraday_pnl_snapshot frozen 值(monitor 已在 is_today_real==True 时冻住),
  //                     官方公布后此值仍生效;v1.12.34 起所属市场收盘后才出
  //   live_row        → snapshot 未命中今日 / 未写,用 row 当前估值(本 cycle 实时,尚未锁定);
  //                     v1.12.34 起也含收盘前的 snapshot 路径(快照每轮刷新,值仍随行情变)
  //   echo_official   → v1.6.58:QDII 等海外昨日官方落账后,row.est_rate 已被 act.rate echo,
  //                     daily_pnl 同源用 shares*(act.nav-act.base_nav) 算(跟 valuation 字段 est_rate
  //                     对齐，避免把上一交易日的涨跌与当日盘前快照混用)。
  //                     语义≠locked_intraday(那是今日盘中冻结);pnlQualityFilter='locked' 不命中本档。
  //   echo_estimate   → v1.6.60:海外官方 NAV 滞后 ≥2 交易日,显示「下一待确认 NAV 日」的留存
  //                     pending 估值(官方未出,如 06-17 显示 06-16 估值),非已确认 → confidence=medium。
  //                     语义≠echo_official(那是已确认 T-1 官方);pnlQualityFilter='locked' 不命中本档。
  //   missing         → 无法算出 est_pnl(无 snapshot + row 非 today_real / 估值缺失 / 算崩兜底)
  //   cleared_today   → v1.6.57 虚拟行,fund 今日已清仓但仍要显示 sell drift;cell 挂「今日已卖」chip
  // _locked_at: locked_intraday=snapshot.est_time;echo_official=act.date;echo_estimate=next_confirm 日。
  //   mean_estimate   → v1.12.36:债基「均值」今日估算(无实时行情,交易日官净未出前)
  estimated_daily_pnl_status?: 'locked_intraday' | 'live_row' | 'mean_estimate' | 'echo_official' | 'echo_estimate' | 'missing' | 'cleared_today' | 'not_applicable'
  estimated_daily_pnl_locked_at?: string | null
  official_daily_pnl: number | null
  official_daily_pnl_pct: number | null
  official_daily_pnl_date: string | null    // 仅 confirmed_today 时有值
  // v1.6.0:三态 status — 'confirmed_today'/'stale'/'missing';UI 据此切换"确认"/"暂无"/"—"。
  official_daily_pnl_status: 'confirmed_today' | 'stale' | 'missing' | 'not_applicable'
  // v1.6.0:最近一次官方净值日期(即使 stale 也给值),DetailDrawer 用它显示"最近官方净值"。
  official_nav_date: string | null
  daily_pnl_error: number | null            // estimated - official(两者都在时才算)
  daily_pnl_error_pct: number | null
  /** ★ 兼容字段:echo_official 会把它强制拉到 high、echo_estimate 拉到 medium
   *  —— 那是数据生命周期裁决,不是模型质量。判模型质量用 pnl_model_confidence。 */
  pnl_est_confidence: 'high' | 'medium' | 'low' | null
  pnl_est_reason: string | null
  /** v1.9.40 UI-SEMANTICS:echo 覆盖前的模型质量;null = 不适用(非模型路径)。 */
  pnl_model_confidence?: 'high' | 'medium' | 'low' | null
  pnl_model_confidence_reason?: string | null
  /** v1.9.40 UI-SEMANTICS:数据披露状态 —— estimated/official 两台状态机 + 休市标的
   *  确定性投影(后端 web/services/valuation_semantics.py::derive_data_status)。
   *  只讲「数据到哪一步」,永不含模型质量结论。持仓行(含今日已卖虚拟行)恒带。 */
  data_status?: DataStatus
  // v1.6.21:海外 anchor 市场整日休市('美股'/'港股')→ 当日收益已归零;前端据此出"X休市"chip。非休市 null。
  market_closed_today?: string | null
  /** v1.9.15:组合估值预览行级契约。前端不再解析 estimated status 拼汇总。
   *  official 只表示官方净值日与本轮目标日对齐；pending 是最近已收盘
   *  海外 session 对应的待披露估值；closed 是已知 0，missing 才是应有数但缺失。 */
  preview_daily_pnl?: number | null
  preview_kind?: PreviewKind
  /** 只有清仓行带:`preview_kind` 固定为 cleared，这里是金额实际取自哪一档(closed = 目标净值日确定休市)。 */
  preview_source?: PreviewKind
  preview_nav_date?: string | null
  /** 海外分场累计明细(与 ValuationFund.est_accumulation 同结构,当日收益口径:晚间只到
   *  已收盘场、零点后含在途);非真外盘 us 锚为 null。 */
  preview_accumulation?: EstAccumulation | null
  /** 累计不完整 / 起点净值链缺失 / 起点由前序未确认日推算 等说明;无则 null。 */
  preview_note?: string | null
}

/** 与后端 valuation_semantics.DATA_STATUS_* 一一对应。 */
export type DataStatus =
  | 'not_applicable'
  | 'cleared_today'
  | 'confirmed'
  | 'echo_official'
  | 'pending_disclosure'
  | 'locked'
  | 'live'
  | 'estimate'
  | 'closed'
  | 'awaiting_official'
  | 'missing'

export type PreviewKind = 'official' | 'live' | 'locked' | 'estimate' | 'pending' | 'cleared' | 'closed' | 'missing'

/** /api/portfolio 的持仓行（常态 shares>0；今日完全清仓可有 cleared_today 虚拟行）。
 * 金额(market_val/cost/nav)服务端为 Decimal，响应为 JSON number（v1.12.8 起 dashboard 冷启动快照恢复亦然；
 * 仍用 Num 以兼容 v1.12.7 及更早后端冷启动快照里的定点字符串）；
 * 比率(pnl_rate/est_rate/weight_pct)为 float 百分比数值。
 * pnl_rate 与 holding_pnl_amount 只认已公布官净、分红修正与成本，不使用 est/preview。 */
/** v1.10.16 E 批:持有收益计算方法。dividend_adjusted 只说明本次计算用了分红修正,
 *  不等于买入资料完整 / 已对账;cost_based 且 pnl_fallback_reason 为空 = 持有期无实质分红的
 *  正常成本法,不是故障;recorded_dividend(v1.12.59)= 持仓填写了已收现金分红:市值 + 已收现金分红 +
 *  截至日后按官方记录的分红 − 原始投入(total_cost),截至日后那段算不出时原因随行、填写值照常计入;
 *  unavailable = 无法计算(缺官方净值 / 成本非正 / 已收现金分红资料异常),pnl_rate 沿用 0。 */
export type HoldingPnlMethod = 'dividend_adjusted' | 'cost_based' | 'recorded_dividend' | 'unavailable'
/** 回退原因只来自后端真实执行分支(不推测上游故障):无可用买入记录 / 买入净值覆盖不足(<70%) /
 *  缺当前累计净值 / 买入净值异常(防御分支) / 疑似分红但官方分红记录未取到 / 持有期内有份额折算
 *  (v1.12.58) / 缺官方净值 / 成本非正 / 已收现金分红字段坏或只填了一半(v1.12.59)。 */
export type HoldingPnlFallbackReason =
  | 'no_buy_records' | 'buy_nav_coverage_insufficient' | 'current_ljjz_missing' | 'buy_nav_invalid'
  | 'dividend_records_missing' | 'share_conversion'
  | 'nav_missing' | 'cost_invalid' | 'cash_dividend_invalid'
/** v1.10.17 E §7.1:资料完整性诊断,独立于 pnl_method / pnl_fallback_reason。
 *  history_basis_incomplete = 买入流水未覆盖当前份额(缺期初 / 再投未记账同一形状);
 *  unknown = 流水不自洽或脏,无法判定;null = 自洽。 */
export type PnlDataWarning = 'history_basis_incomplete' | 'unknown'

/** 更新档位（当天 / T+1 / T+2）只决定预计今天入账哪个净值日，不改变行情日期或官方入账。
 *  source（v1.16.0）= 档位依据：ledger 入账记录 / ledger_saved 此前由入账记录定下、已存档的档位（那些记录已过保留期）/
 *  snapshot 官方最新净值日期 / official_type 基金类型暂定；
 *  sample_count = 参与判断的入账记录条数（新加入的基金可以是 0）。 */
export interface DisclosurePolicy {
  lag: 0 | 1 | 2 | null
  status: 'learning' | 'identified' | 'unstable' | 'relearning' | 'unavailable'
  sample_count: number
  source?: 'ledger' | 'ledger_saved' | 'snapshot' | 'official_type' | null
}
export interface BookingPreview {
  amount: number | null
  nav_dates: string[]
  target_nav_date: string | null
  date: string
  kind: PreviewKind
  complete: boolean
  reason: string | null
  policy: DisclosurePolicy
}
export interface BookingPreviewSummary {
  amount: number | null
  pct: number | null
  date: string
  as_of: string
  missing_count: number
  learning_count: number
  counts: Partial<Record<PreviewKind, number>>
  complete: boolean
}

export interface Position extends Partial<DailyPnlFields> {
  mutual_cash?: {
    checked_through: string | null
    nav_date: string
    gross: Num | null
    difference: Num | null
    last_ex_date: string | null
    announcement?: { registered: string | null; issued: string | null; per_unit: string } | null
    status: 'confirmed' | 'missing' | 'verified_no_payout' | 'receipt_pending'
  }
  booking_preview?: BookingPreview | null
  /** 仅香港互认份额带：只有单位净值 / 是否参与今日预估与入账汇总 / 官方涨跌幅待核的原因。 */
  nav_only?: boolean
  daily_ready?: boolean
  official_pending?: MutualOfficialPending | null
  code: string
  name: string
  shares: Num
  cost: Num
  nav: Num
  market_val: Num
  total_cost: Num
  pnl_rate: Num
  /** 已确认持有收益，单位元，固定两位。null 表示不可算，仅旧响应缺字段。 */
  holding_pnl_amount?: string | null
  /** 仅调整成本试算使用的分红修正原值，非用户填写的已收分红。 */
  holding_pnl_cash_adjustment?: string
  /** v1.10.16:持有收益计算方法与回退原因;今日已卖虚拟行没有 → undefined,不显示方法提示。 */
  pnl_method?: HoldingPnlMethod
  pnl_fallback_reason?: HoldingPnlFallbackReason | null
  /** v1.12.59:已收现金分红(截至 cash_dividend_date 的合计，计入 total_cost 原始投入);未填写 / 资料异常为 null。 */
  cash_dividend?: Num | null
  cash_dividend_date?: string | null
  /** v1.12.59:recorded_dividend 时本次持有收益实际计入的现金分红合计(填写值 + 截至日后官方记录),其余 null。 */
  cash_dividend_counted?: Num | null
  /** 上面合计覆盖到的日期:官方记录已核到当前官净日时为官净日，否则为填写的截至日。 */
  cash_dividend_counted_date?: string | null
  /** v1.10.17 E §7.1(/api/funds 与 positions 同源;今日已卖虚拟行没有)。 */
  pnl_data_warning?: PnlDataWarning | null
  /** 所收集买入流水份额(= 分红修正 70% 覆盖率的分母),配合当前 shares 给两个数,不算百分比。 */
  pnl_history_shares?: Num
  est_rate: Num
  /** 本轮持仓的自然日天数(买入当天为 0)；当前没有份额时为 null。 */
  holding_days: number | null
  /** 流水与份额没能完全对上，或分不清同一天的买卖先后，天数按现有记录估算；旧快照缺字段按 false。 */
  holding_days_approx?: boolean
  /** 批次资料不全，不填费率时赎回费只能近似估算；只用于卖出弹窗提示。 */
  redeem_fee_approx?: boolean
  is_today_real: boolean | null
  /** v1.10.17(T52):待结算赎回 **或** 申购任一非空(此前只看赎回);两个计数与在途金额随行。 */
  pending: boolean
  pending_sell_count?: number
  pending_buy_count?: number
  mutual_unchecked_count?: number
  pending_buy_amount?: Num
  /** v1.15.3:结算失败、等人工处理的在途笔数。 */
  failed_pending_count?: number
  tags: Record<string, unknown> | null
  weight_pct: Num
  // v1.6.57:虚拟「今日已卖」清仓行标识。shares/cost/market_val 都为 0,只有
  // estimated_daily_pnl / official_daily_pnl 是 sell drift 的真实数。前端 cell 据此挂
  // 「今日已卖」chip + 区别样式,避免被当成正常持仓的 0 收益误读。
  cleared_today?: boolean
  /** dashboard 202 重建期间只保留持仓身份；金额和份额已隐藏，依赖份额的操作应禁用。 */
  refresh_pending?: boolean
  /** 有持仓但缺少估值行，记账前从该基金详情读取实际份额和成本。 */
  unpriced?: boolean
  // v1.9.12:入账口径逐持仓金额(summary.booked_date 那天该基金全部披露事件之和;
  // 该日无事件 → null)。市场卡/分组卡按此求和 = 头条 booked_daily_pnl,永不打架。
  booked_daily_pnl?: number | null
  booked_nav_dates?: string[] | null
}

/** v1.5.0:组合 summary 6 daily pnl 聚合字段(各只非 None 贡献求和;_pct 用 total_cost 归一)。
 *  v1.6.0:加 4 覆盖率计数(SummaryBar 直读不再前端派生)。
 *  v1.6.39:加 pending_market / pending_count(已卖待结算份额估算总额 + 笔数,
 *           FundsSummaryBar 副标签「+ 赎回中市值 ¥XXX(N 笔)」用)。 */
export interface PortfolioSummary {
  daily_cost?: Num
  booking_preview?: BookingPreviewSummary | null
  total_market: Num
  total_cost: Num
  total_rate: Num
  /** 已确认持仓逐只舍入到分后的金额合计。没有可确认持仓时为 null。 */
  holding_pnl_amount?: string | null
  /** 能计算官方持有收益的持仓成本合计与只数。 */
  holding_pnl_cost?: Num
  holding_pnl_count?: number | null
  estimated_daily_pnl?: number | null
  estimated_daily_pnl_pct?: number | null
  official_daily_pnl?: number | null
  official_daily_pnl_pct?: number | null
  // v1.8.7:组合头条口径,逐持仓 official 优先,否则 estimated;任一持仓两端缺失时为 null。
  actual_daily_pnl?: number | null
  actual_daily_pnl_pct?: number | null
  daily_pnl_error?: number | null
  daily_pnl_error_pct?: number | null
  // v1.9.15:组合估值预览。daily = holding + sell；holding 与市场卡行级求和一致，
  // sell 只承载当日完全清仓 + 部分卖出调整。as_of 为同一 payload 时钟快照。
  preview_daily_pnl?: number | null
  preview_daily_pnl_pct?: number | null
  preview_holding_pnl?: number | null
  preview_sell_pnl?: number | null
  preview_as_of?: string | null
  preview_official_count?: number | null
  preview_live_count?: number | null
  preview_locked_count?: number | null
  /** v1.12.36:债基均值今日估算只数。 */
  preview_estimate_count?: number | null
  preview_pending_count?: number | null
  preview_closed_count?: number | null
  preview_missing_count?: number | null
  /** 海外分场累计:pending 行中含在途美股场的只数(北京零点后在途场已计入主预估);
   *  头条覆盖文案「含在途 K 只」用,不是正式入账数量。 */
  preview_inflight_count?: number | null
  /** v1.10.23:pending 行中「缺汇率参考态」的只数(头条覆盖文案「含参考 K 只」,
   *  与「含在途 K 只」同位置);不是正式入账数量。 */
  preview_reference_count?: number | null
  // v1.6.39:pending 赎回中市值汇总
  pending_market?: Num
  pending_count?: number
  // v1.8.5:pending 申购在途汇总(对称赎回中市值;Σ buy_amount 扣款总额 + 笔数)
  pending_buy_market?: Num
  pending_buy_count?: number
  /** v1.15.3:自动结算失败、等人工处理的在途(卖出份额已扣 / 买入钱已扣),单列,不在上面两组里。 */
  failed_pending_count?: number
  failed_pending_market?: Num
  // v1.6.0:覆盖率三档互斥 + matched 子集(三档之和恒等于 positions.length)
  daily_pnl_official_count?: number
  daily_pnl_estimated_count?: number
  daily_pnl_missing_count?: number
  daily_pnl_error_matched_count?: number
  // v1.9.12:按披露日入账。v1.9.16 起不再常驻首页，继续作为收益日历/对账真源；
  // booked_date == 北京今日(今晚披露批次已开始入账)且北京 ≥19:30(v1.12.45,isBookedToday)时接管头条主位;
  // booked_date = 最新入账日(YYYY-MM-DD),账本冷启动为 null。
  booked_daily_pnl?: number | null
  booked_daily_pnl_pct?: number | null
  booked_date?: string | null
  booked_count?: number | null
  booked_missing_count?: number | null
  /** 已清仓基金的延迟披露入账(计入 booked_daily_pnl 但无 position 行,
   *  收益日历/账本按 booked_date 对账;无此情形为 null)。 */
  booked_cleared_pnl?: number | null
}

export interface PortfolioPayload {
  positions: Position[]
  summary: PortfolioSummary
}

/** /api/dashboard 首屏聚合:一次返回 valuation / portfolio / watchlist + 持仓低可信计数。
 * 后端另带的估值质量摘要 / 锚适配 / 待办 / 误差健康度在 v1.12.60 删除误差诊断后前端不再读取,此处不声明。
 *
 * v1.6.7 起 dashboard 不再返回 portfolio_history;正式收益图只走 /api/portfolio/returns。
 */
export interface DashboardPayload {
  /** 账户持仓/交易文件修订；行情轮询本身不会改变。 */
  funds_revision?: string | null
  refresh?: PageRefresh
  valuation: ValuationPayload
  portfolio: PortfolioPayload
  watchlist: WatchlistPayload
  low_confidence_count: number
}

/** /api/fund-search 的单条结果(天天基金 fundsuggest)。 */
export interface FundSearchResult {
  code: string
  name: string
  category?: string
  /** 上游自带的最新官方单位净值与净值日(缺失时不带);加持仓按持有金额折算份额用。 */
  nav?: string
  nav_date?: string
}

export interface FundSearchPayload {
  total?: number
  keyword: string
  results: FundSearchResult[]
}

/** /api/funds/{code}/holdings 的单只重仓股(季报口径披露 + 腾讯实时行情合并)。
 * position_pct/change 为 float 百分比数值;change_today/price_today 仅 A 股有(腾讯映射成功)。 */
export interface Holding {
  code: string
  name: string
  industry: string
  position_pct: Num
  change: Num
  change_type: string
  change_today?: Num
  price_today?: Num
  quote_date?: string | null
  quote_time?: string | null
}

export interface HoldingsPayload {
  code: string
  stocks: Holding[]
  /** 天天基金重仓披露报告期截止日。 */
  report_date?: string | null
  /** v1.9.40:本次取披露的结果。ok = 上游给出本批(哪怕 0 行);
   *  throttled = Success=false(风控/暂无数据);unavailable = 请求或解析异常。
   *  缺失或非预期值 → 消费方落 unknown,不拿 stocks.length 反推。 */
  fetch_status?: 'ok' | 'throttled' | 'unavailable'
  /** v1.9.40:上游本批披露的原始行数。 */
  source_count?: number
  /** v1.9.40:通过字段校验、真正进 stocks 的行数(≤ source_count)。 */
  parsed_count?: number
  /** v1.10.17(T49):披露非空但整批没有 adapter 认得的交易所元数据(NEWTEXCH/TEXCH 全空 / 未知)
   *  → 全部 quote 按设计 fail-closed。缺键 = 正常。本版无 UI 消费方,仅供诊断 / 解释「为什么整批没报价」。 */
  exchange_meta_missing?: boolean
}

/** /api/auth/status 当前登录态(自托管 file session)。 */
export interface AuthStatus {
  logged_in: boolean
  user?: string
  role?: 'admin' | 'user' | 'read_only'
  /** 会话到期时间(epoch 秒,v1.6.42)。未登录时缺省。 */
  expires_at?: number
}

/** /api/auth/sessions 活跃会话(v1.6.44,安全中心)。 */
export interface SessionInfo {
  id: string
  current: boolean
  created?: number | null
  expires: number
  ip?: string | null
  ua?: string | null
}

export interface SessionsPayload {
  sessions: SessionInfo[]
}

/** /api/audit/log 审计日志分页；details 是服务端白名单投影，不与原始落盘详情等价。 */
export interface AuditEntry {
  ts?: string
  user?: string
  action?: string
  ok: boolean
  ip?: string | null
  details?: Record<string, unknown>
}

export interface AuditPage {
  entries: AuditEntry[]
  offset: number
  limit: number
  has_more: boolean
}

/** /api/funds/{code}/nav-history 复权总收益序列(图表用)。 */
export interface NavPoint {
  date: string
  nav: number
  /** 现金分红/份额折算已复权的单日收益；窗口首点无前值为 null。 */
  daily_return_pct: number | null
  /** 互认缺口后另起一段，孤立点没有收益。 */
  segment_start?: string
  return_pct: number | null
}

export interface BenchmarkPoint {
  date: string
  close: number
  return_pct: number
}

export interface NavHistorySummary {
  start_date: string
  end_date: string
  fund_return_pct: number
  benchmark_return_pct: number | null
  excess_return_pp: number | null
  reference_difference_pp?: number
  total_return: true
  period_complete: boolean
}

export interface NavHistoryPayload {
  code: string
  /** 互认份额缺含息证据时仍展示单位净值，复权图仅用连续已核实的区间。 */
  nav_only?: boolean
  raw_nav_list?: { date: string; nav: number; daily_return_pct: number | null; return_pct?: never }[]
  unverified_count?: number
  /** 待补总数和其中的月份数，新补月份可能揭示更多待核年报。 */
  pending_batches?: number
  pending_months?: number
  nav_list: (NavPoint | { date: string; nav: number; daily_return_pct?: never; return_pct?: never })[]
  date_range: string
  count?: number
  target_date?: string | null
  period_complete?: boolean
  /** 本次历史是否覆盖所请求的同日官净修订；false 时旧图不可标为已同步。 */
  official_revision_matched?: boolean
  /** 普通 TTL 刷新失败、本次返回的是已完整缓存历史；与官净是否同步无关。 */
  history_refresh_failed?: boolean
  summary: NavHistorySummary | null
  benchmark?: {
    code: string
    name: string
    total_return: boolean
    kind?: 'price_reference'
    effective_from?: string
    points: BenchmarkPoint[]
  } | null
}

/** /api/portfolio/history 组合每日资产快照（兼容接口，不作为收益曲线）。 */
export interface PortfolioHistoryPoint {
  date: string
  market_val: number
  total_cost: number
  pnl_rate: number | null
  fund_count: number
  // v1.6.55:真实历史持仓 × ΔLJJZ 的当日实际收益(收益日历按月累加)。首点/旧数据 → null,
  // 收益日历旧数据缺值时才使用 market_val 差分近似；正式收益图不消费本接口。
  actual_daily_pnl?: number | null
  // v1.8.3:按市场分桶的当日市值兼容字段(v1.8.12 起两桶 A股/海外;历史旧桶名后端 serve 时归并)。
  //   v1.9.46 起生产汇总页不再用它绘图；旧快照(backfill 前)仍可能没有该字段。
  by_market?: Record<string, number> | null
  // v1.9.23 codex R20-P1#4:该日快照不完整(部分持仓估值失败/被丢弃,市值偏低)。
  //   后端会在次日自动重算覆盖;前端曲线应跳过 partial 点,别把偏低市值画成真实下跌。
  partial?: boolean
  expected_fund_count?: number
}

export interface PortfolioHistoryPayload {
  history: PortfolioHistoryPoint[]
  days: number
}

// v1.12.12:收益日历(月度收益)由后端按官方净值日逐日计算，带逐月 / 逐年完整性与近似标记。
// state:ready 已是最新 / refreshing 返回上次结果并在后台更新 / calibrating 尚无可用结果 / failed。
export type MonthlyEarningsState = 'ready' | 'refreshing' | 'calibrating' | 'failed'
// complete 全部日子已确认 / partial 有净值缺失日(合计只含已确认部分) / in_progress 尚未结束或尾部待公布
export type MonthlyEarningsPeriodStatus = 'complete' | 'partial' | 'in_progress'

export interface MonthlyEarningsMonth {
  month: string
  pnl: number | null
  status: MonthlyEarningsPeriodStatus
  approximate: boolean
  approximate_codes: string[]
  missing_dates: string[]
  missing_codes: string[]
  pending_dates: string[]
  confirmed_through: string | null
}

export interface MonthlyEarningsYear {
  year: string
  pnl: number | null
  status: MonthlyEarningsPeriodStatus
  approximate: boolean
  partial_months: string[]
}

// 份额依据未经流水核实的原因：流水对不平(差额未计入) / 期初份额由当前份额倒推 / 流水日期顺延到下一净值日
export type MonthlyEarningsApproxReason =
  | 'transactions_do_not_reconcile'
  | 'opening_shares_inferred'
  | 'cash_flow_date_adjusted'

export interface MonthlyEarningsApproxFund {
  code: string
  name: string | null
  reasons: MonthlyEarningsApproxReason[]
  /** 流水对不平时：当前份额 − 按流水前推的份额(未计入收益) */
  residual_shares: number | null
  /** 期初份额推断时：放在建仓日的期初份额(已计入收益) */
  opening_shares: number | null
}

export interface MonthlyEarningsResult {
  nav_only_excluded_count?: number
  algorithm_version: string
  computed_at: string
  business_day: string
  start: string | null
  confirmed_through: string | null
  frozen_from: string | null
  months: MonthlyEarningsMonth[]
  years: MonthlyEarningsYear[]
  approximate_funds: MonthlyEarningsApproxFund[]
  unavailable_codes: string[]
  stale_codes: string[]
}

export interface MonthlyEarningsPayload {
  schema: 'portfolio_monthly_earnings_v1'
  state: MonthlyEarningsState
  retry_after_ms: number | null
  result: MonthlyEarningsResult | null
  error?: string
}

export type PortfolioReturnScope = 'all' | 'a_share' | 'overseas'
export type PortfolioReturnPeriod = 'days' | 'ytd' | 'holding'
export type PortfolioReturnQuality = 'baseline' | 'official' | 'partial' | 'unavailable' | 'no_exposure'
export type PortfolioReturnPrecision = 'exact' | 'inferred' | 'unavailable'

export interface PortfolioReturnPoint {
  date: string
  interval_start: string | null
  daily_return: number | null
  cumulative_return: number | null
  daily_pnl: number | null
  cumulative_pnl: number | null
  actual_exposure: number | null
  covered_exposure: number | null
  closing_exposure: number | null
  coverage_pct: number | null
  quality: PortfolioReturnQuality
  precision: PortfolioReturnPrecision
  events: string[]
}

export interface PortfolioReturnPreview {
  date: string
  base_date: string | null
  base_quality: PortfolioReturnQuality | null
  base_exposure: number | null
  base_age_days: number | null
  as_of: string | null
  daily_return: number | null
  cumulative_return: number | null
  daily_pnl: number | null
  cumulative_pnl: number | null
  quality: 'estimated'
  contribution_count: number
  missing_count: number
  deduplicated_count: number
  mixed_nav_dates: boolean
}

/** 页面当前可见值由哪一层发布：`cycle` 完整周期、`overlay` 5 秒行情覆盖、`funds_event` 写后资金事件、
 *  `restored` 冷启动快照恢复。随 200 体的 `refresh` 下发；202 体没有这个键。目前只有首页读取。 */
export type PageRefreshLayer = 'cycle' | 'overlay' | 'funds_event' | 'restored'

/** 页面构建时间与底层官净/行情日期各自保留，取到缓存不等于刚算完。 */
export interface PageRefresh {
  state: 'fresh' | 'refreshing' | 'error'
  computed_at: string
  /** v1.15.3:完整重建最近一次成功的时间(computed_at 含行情覆盖);旧后端不带。 */
  rebuilt_at?: string
  age_ms: number
  retry_after_ms: number
  /** 发布层(见 PageRefreshLayer)；旧后端不带，按缺失处理。仅供观察，不参与展示判断。 */
  layer?: PageRefreshLayer | null
}

export interface PortfolioReturnsPayload {
  nav_only_excluded_count?: number
  refresh?: PageRefresh
  formula_version: 'portfolio_twr_official_v1'
  as_of: string | null
  scope: PortfolioReturnScope
  range: {
    period: PortfolioReturnPeriod
    days: number | null
    requested_start: string | null
    period_start: string | null
    period_complete: boolean
    end: string
  }
  coverage_thresholds: {
    official_min_pct: number
    partial_min_pct: number
  }
  summary: {
    period_return: number | null
    period_pnl: number | null
    holding_return: number | null
    precision: PortfolioReturnPrecision
  }
  points: PortfolioReturnPoint[]
  preview: PortfolioReturnPreview | null
  comparison_domain: {
    cumulative_return: { min: number; max: number }
    cumulative_pnl: { min: number; max: number }
  }
  quality: {
    precision: PortfolioReturnPrecision
    degraded_codes: string[]
    degraded_reasons: Record<string, string>
    mutual_gap_dates?: string[]
    mutual_gap_codes?: string[]
    nav_unavailable_codes: string[]
    earnings_degraded_codes: string[]
  }
  fingerprints: {
    transactions: string
    nav_data: string
  }
}

/** v1.6.4:/api/error-history 单条 raw 记录(monitor 写入 cache[code].error_history 的元素)。 */
export interface ErrorHistoryRecord {
  date: string
  est_raw: number | null
  official: number | null
  diff: number | null
  source: string | null
}

/** v1.6.4:/api/error-history 单只持仓基金的误差汇总(已按 mae_20 降序排好,误差最大顶在前)。
 *  mae_5/mae_20 = 近 5/近 20 个样本 MAE(pp);max_abs_diff = 全部样本最大 |diff|;
 *  latest_diff = 最新一条 signed diff;source_dist = 源出现次数表(给"主要走哪条路"判断);
 *  history_preview = 最近 5 条 raw 记录(给 DetailDrawer 误差时间线展示)。
 *  无样本基金:mae_5/mae_20/max_abs_diff/latest_diff 均 null,samples = 0,前端整行隐藏或空态。 */
export interface ErrorHistoryItem {
  code: string
  name: string
  has_position: boolean
  in_account?: boolean
  error_offset: number
  samples: number
  mae_5: number | null
  mae_20: number | null
  max_abs_diff: number | null
  latest_diff: number | null
  source_dist: Record<string, number>
  history_preview: ErrorHistoryRecord[]
  /** 未纳入展示误差评估的逐日诊断；部分行尚无官方值，不计入 display.samples/MAE。 */
  display_unpaired?: {
    date: string
    estimate: number | null
    estimate_kind: 'display' | 'diagnostic_slot'
    official: number | null
    reason: string
    block: string
  }[]
  /** web 最终展示值的共享基金级误差；无样本时字段保持 null/0，不用 raw 补位。 */
  display?: {
    samples: number
    mae_5: number | null
    mae_20: number | null
    max_abs_diff: number | null
    latest_diff: number | null
    source_dist: Record<string, number>
    history_preview: ErrorHistoryRecord[]
  }
  diagnostics: {
    multi_session_blocked: number
    official_rate_rejected: number
    pending_orphaned: number
    pending_missing?: number
    display_conflict?: number
    display_incomparable?: number
    /** display_incomparable 按具体拦截原因(block)细分的条数，各项之和等于 display_incomparable。 */
    display_incomparable_reasons?: Record<string, number>
    display_pending_evicted?: number
    display_official_rejected?: number
    display_official_unusable?: number
    display_official_skipped?: number
    /** v1.11.3 最后一次展示仍在所属市场收盘前，官净到达时不配对。 */
    display_pre_close?: number
  }
}

/** v1.6.4:/api/error-history 顶层 payload。aggregate 给组合层 KPI(funds_with_data/avg_mae 等)。 */
export interface ErrorHistoryPayload {
  items: ErrorHistoryItem[]
  scope?: 'system' | 'account'
  aggregate: {
    total_held: number
    total_watchlist: number
    total_tracked: number
    funds_with_data: number
    funds_with_offset: number
    avg_mae_5: number | null
    avg_mae_20: number | null
  }
}
