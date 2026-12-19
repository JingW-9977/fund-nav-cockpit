import type { DataStatus, Position } from '../../api/types'
import { isDailyExcluded, isQdiiAlphaRisk, isQdiiRegion } from '../../format'

/**
 * v1.9.40 UI-SEMANTICS:行级状态徽标的**单一真源**。
 *
 * 修前三端各写各的:桌面 status 列按 adapt_status 判、
 * FundCard 与移动列表直接读 `fund.confidence === 'low'`(会被海外 echo 覆盖成 high)
 * → 同一只基金桌面显「低可信」、卡片/移动端却什么都没有。本模块把判定收敛到一处,
 * 三端渲染同一份结果。
 *
 * 两个维度严格分开(后端 web/services/valuation_semantics.py 同款拆分):
 * - **模型质量**:模型准不准 —— low / verifying。「官净未披露」永远不进这一维。
 * - **数据披露状态**:数据到哪一步了 —— 缺失 / 待披露 / 锁定 / 休市。
 *
 * 优先级(高 → 低,`primary` 取第一条命中):
 *   1. 数据缺失(两端都没有数)
 *   2. 模型低可信(实测误差质量)
 *   3. 模型验证(冷启动样本没攒够,不是质量差)
 *   4. 待披露 / 锁定
 *   5. QDII 类型提醒(alpha 风险优先于普通归属)
 *   6. 跨日波动提示
 *
 * 信息密度:`primary` + 至多一条 `secondary`(只在主徽标不是 QDII 类时补 QDII 归属),
 * 不把命中的档全堆成徽标;完整列表要用 `all`(详情抽屉)。
 */

export type RowStatusKind =
  | 'missing'
  | 'inflight'
  | 'fx_reference'
  | 'compound'
  | 'incomplete'
  | 'low_confidence'
  | 'verifying'
  | 'pending_disclosure'
  | 'locked'
  | 'closed'
  | 'mutual_unchecked'
  | 'pending_buy'
  | 'qdii_alpha'
  | 'qdii'
  | 'anomaly'

/** 可点筛选的三档(与 FundsToolbar / 汇总风险 chip 同口径);其余档只展示。 */
export type RiskKey = 'low' | 'anomaly' | 'qdii'

export interface RowStatusBadge {
  kind: RowStatusKind
  /** 徽标文案。 */
  label: string
  /** hover/长按提示。 */
  title: string
  /** 视觉基调 → CSS class 由消费方按此选;risk=警示,wait=等待,info=中性。 */
  tone: 'risk' | 'wait' | 'info'
  /** 额外 class(沿用既有 .tag-* 视觉体系,避免新造样式)。 */
  cls: string
  /** 有值 = 点击可进对应筛选。 */
  riskKey?: RiskKey
}

export interface RowStatus {
  /** 最高优先级的一条;全无异常时为 null。 */
  primary: RowStatusBadge | null
  /** 至多一条补充(当前只用于「主徽标非 QDII 时补 QDII 归属」)。 */
  secondary: RowStatusBadge | null
  /** 命中的全部档,按优先级排序(详情抽屉/测试用)。 */
  all: RowStatusBadge[]
}

/** 参与判定的行字段子集 —— 只依赖这些,便于单测直接构造。 */
export interface RowStatusInput {
  code?: string
  daily_ready?: boolean
  nav_only?: boolean
  region?: string | null
  /** v1.12.17 #13:后端判定的主动管理型跨境基金(QDII ⚠ 只对它判)。 */
  active_qdii?: boolean | null
  anomaly?: boolean | null
  adapt_status?: string | null
  confidence?: string | null
  confidence_reason?: string | null
  model_confidence?: string | null
  model_confidence_reason?: string | null
  est_rate?: unknown
  fit_mae?: unknown
  fit_amp_mae?: unknown
  est_source?: string | null
  est_rate_band?: unknown
  candidates?: { rate?: unknown }[] | null
  actual?: { rate?: unknown } | null
  /** v1.10.17(T52):申购在途笔数(watchlist / position 同源);>0 挂「申购在途」。 */
  pending_buy_count?: number | null
  mutual_unchecked_count?: number | null
  est_accumulation?: {
    completeness?: 'complete' | 'partial' | 'unknown'
    complete?: boolean
    amount_available?: boolean | null
    session_count?: number
    includes_inflight?: boolean
    reference?: boolean
    compound_block?: string | null
    fallback_rejected?: boolean
  } | null
}

const PRIORITY: RowStatusKind[] = [
  'mutual_unchecked', 'missing', 'incomplete', 'fx_reference', 'inflight', 'compound', 'low_confidence', 'verifying', 'pending_disclosure',
  'locked', 'closed', 'pending_buy', 'qdii_alpha', 'qdii', 'anomaly',
]

/**
 * 数据缺失 = **当前持仓**的盘中估值与官方收益两条链今天都没有数据。
 *
 * 只判持仓行:未持仓的自选行本就没有收益链,把"没估值"叫「缺数」会让自选 tab 批量挂红标;
 * 估值列显示「—」已经足够说明。已清仓虚拟行同样不算。
 * 只认后端 `data_status`(单一真源,valuation_semantics.derive_data_status;持仓行恒带)。
 */
export function isDataMissing(_f: RowStatusInput, pos: Position | undefined): boolean {
  if (!pos || pos.cleared_today || isDailyExcluded(pos, _f.code)) return false
  return pos.data_status === 'missing'
}

/**
 * 模型是否低可信。
 *
 * 只看后端 `model_confidence`(已剥掉生命周期裁决;估值行恒带,null = 不适用)。
 * `adapt_status=verifying` 只负责排除冷启动降档;没有估值行的自选为 undefined,不算低可信。
 *
 * 不能让非 verifying 的 adapt_status 盖过 model_confidence:FOF 波动区间守门发生在
 * adapt_status 的 confidence_raw 快照之后,可能形成 `adapt_status=exact` 但
 * `model_confidence=low`。那仍是真实模型质量风险,三端都应显示。
 * ★ 「官净未披露 / 沿用昨日结算」在 model_confidence 里是 null(不适用),不会走到这。
 */
export function isModelLowConfidence(f: RowStatusInput): boolean {
  if (f.adapt_status === 'verifying') return false
  return f.model_confidence === 'low'
}

/** 模型可信度的展示原因(缺则给通用兜底)。模型路径下它就是 confidence_reason;
 *  不回落裸 confidence_reason —— 生命周期路径的原因(如沿用昨日结算)不是模型质量。 */
function modelReason(f: RowStatusInput): string {
  return f.model_confidence_reason ?? '近窗实测误差偏大,数值仅供参考'
}

const WAIT_LABELS: Partial<Record<DataStatus, { label: string; title: string }>> = {
  pending_disclosure: { label: '待披露', title: '显示的是待披露净值日的留存估值,官方净值尚未公布' },
  locked: { label: '锁定', title: '今日盘中估值已锁定,官方净值公布后仍保留该值供对比' },
  closed: { label: '休市', title: '对应市场今日休市,当日收益不计入' },
}

export function deriveRowStatus(f: RowStatusInput, pos: Position | undefined): RowStatus {
  const excluded = isDailyExcluded(pos ?? f, f.code ?? pos?.code)
  const hits = new Map<RowStatusKind, RowStatusBadge>()

  if (isDataMissing(f, pos)) {
    hits.set('missing', {
      kind: 'missing', label: '缺数', tone: 'risk', cls: 'tag-missing',
      title: '盘中估值与官方收益两条链今天都没有数据',
    })
  }
  const acc = f.est_accumulation
  const source = f.est_source ?? ''
  if (acc?.complete === false || acc?.amount_available === false
      || (acc?.completeness === 'partial' && acc?.complete !== true)
      || !!acc?.compound_block || acc?.fallback_rejected === true) {
    hits.set('incomplete', {
      kind: 'incomplete', label: '累计不完整', tone: 'risk', cls: 'tag-missing',
      title: '目标净值日的海外场次不完整，主金额保持空值',
    })
  } else if (acc?.reference || source.includes('参考')) {
    hits.set('fx_reference', {
      kind: 'fx_reference', label: '参考·缺汇率', tone: 'wait', cls: 'tag-pending',
      title: '缺少对应场次汇率，当前按汇率不变假设给出参考值，不进入误差学习',
    })
  } else if (acc?.includes_inflight || source.includes('盘中')) {
    hits.set('inflight', {
      kind: 'inflight', label: '美股在途', tone: 'wait', cls: 'tag-pending',
      title: '当前包含尚未收盘的美股场次，数值会随盘中行情更新',
    })
  } else if ((acc?.session_count ?? 0) >= 2 || source.includes('累计')) {
    hits.set('compound', {
      kind: 'compound', label: `累计 ${acc?.session_count ?? ''} 场`.trim(), tone: 'info', cls: 'tag-qdii',
      title: '多个海外场次复利累计到同一个目标净值日',
    })
  }
  if (isModelLowConfidence(f)) {
    hits.set('low_confidence', {
      kind: 'low_confidence', label: '低可信', tone: 'risk', cls: 'tag-low',
      title: modelReason(f), riskKey: 'low',
    })
  } else if (f.adapt_status === 'verifying') {
    hits.set('verifying', {
      kind: 'verifying', label: '模型验证', tone: 'wait', cls: 'tag-verifying',
      title: '当前公式可用记录仍需积累；历史记录总数不等于当前可用数。这是样本成熟度，不代表模型质量差',
    })
  }
  const ds = pos?.data_status
  if (ds && WAIT_LABELS[ds]) {
    const meta = WAIT_LABELS[ds]!
    const kind: RowStatusKind = ds === 'pending_disclosure' ? 'pending_disclosure'
      : ds === 'locked' ? 'locked' : 'closed'
    hits.set(kind, { kind, label: meta.label, tone: 'wait', cls: `tag-${kind === 'pending_disclosure' ? 'pending' : kind}`, title: meta.title })
  }
  // v1.10.17(T52):申购在途 —— 钱已扣、份额未确认。零份额自选行没有收益链,此前只在汇总条
  // 看到「申购在途 ¥X」却找不到是哪只;这里按 watchlist / position 的笔数挂等待态徽标。
  if (f.mutual_unchecked_count) {
    hits.set('mutual_unchecked', {
      kind: 'mutual_unchecked', label: '定投待核', tone: 'wait', cls: 'tag-pending',
      title: `${f.mutual_unchecked_count} 笔互认定投待核对扣款，暂未计入申购在途。可在交易记录核对或撤销`,
    })
  }
  const pendingBuyN = f.pending_buy_count ?? 0
  if (pendingBuyN > 0) {
    hits.set('pending_buy', {
      kind: 'pending_buy', label: '申购在途', tone: 'wait', cls: 'tag-pending',
      title: `${pendingBuyN} 笔申购待结算,份额未确认;扣款金额已计入汇总「申购在途」`,
    })
  }
  // v1.12.17 #13:跨境属性含美股区域(纳指 / 标普 QDII);主动风险另由 isQdiiAlphaRisk 判。
  if (isQdiiRegion(f.region)) {
    if (isQdiiAlphaRisk(f)) {
      hits.set('qdii_alpha', {
        kind: 'qdii_alpha', label: 'QDII ⚠', tone: 'risk', cls: 'tag-qdii tag-qdii-alpha',
        title: '主动管理型海外基金,白天估值仅供参考,可能与晚间 NAV 偏差较大', riskKey: 'qdii',
      })
    } else {
      hits.set('qdii', {
        kind: 'qdii', label: 'QDII', tone: 'info', cls: 'tag-qdii',
        title: 'QDII 基金归属；主动 QDII 风险筛选仅含主动管理型海外基金',
      })
    }
  } else if (f.region === 'MRF' && isQdiiAlphaRisk(f)) {
    // 香港互认份额不是 QDII，不挂 QDII 归属标；主动管理的份额同样用外盘指数近似估值，挂同一档风险提示。
    hits.set('qdii_alpha', {
      kind: 'qdii_alpha', label: '互认 ⚠', tone: 'risk', cls: 'tag-qdii tag-qdii-alpha',
      title: '主动管理型香港互认基金,用指数近似估值,白天估值仅供参考,可能与晚间 NAV 偏差较大', riskKey: 'qdii',
    })
  }
  if (f.anomaly) {
    hits.set('anomaly', {
      kind: 'anomaly', label: '波动', tone: 'info', cls: 'tag-wave',
      title: '较上一净值日波动 >1.5pp,多为行情;点击只看波动行', riskKey: 'anomaly',
    })
  }

  // 未登记指数只影响估值，不能隐藏仍需核对的定投和申购在途。
  if (excluded) {
    const pending = hits.get('mutual_unchecked') ?? hits.get('pending_buy') ?? null
    return { primary: pending, secondary: null, all: pending ? [pending] : [] }
  }
  const all = PRIORITY.map((k) => hits.get(k)).filter((b): b is RowStatusBadge => b != null)
  const primary = all[0] ?? null
  const qdiiBadge = hits.get('qdii_alpha') ?? hits.get('qdii') ?? null
  const secondary = primary && qdiiBadge && primary.kind !== qdiiBadge.kind ? qdiiBadge : null
  return { primary, secondary, all }
}

/** 移动列表/卡片用:只在**异常**时给一条徽标;正常(含高可信)返回 null,不常驻噪音。 */
export function abnormalRowBadge(f: RowStatusInput, pos: Position | undefined): RowStatusBadge | null {
  const { primary } = deriveRowStatus(f, pos)
  if (!primary) return null
  // 普通 QDII 归属与跨日波动是中性信息,不算「异常」→ 移动端不占位
  if (primary.kind === 'qdii' || primary.kind === 'anomaly') return null
  return primary
}
