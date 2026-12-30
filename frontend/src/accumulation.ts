import type { EstAccumulation } from './api/types'
import { fmtPct } from './format'

/** 海外分场累计明细 → 用户可读文案(纯函数,详情抽屉 / 当日收益说明共用)。
 *
 *  后端 `est_accumulation` / `preview_accumulation` 只在真外盘 us 锚的隔夜基金未确认净值日
 *  才带。常规单场日(应有 1 场、起点是最近官净)不额外展示,避免每只海外基金都多一段
 *  说明;多场(中国长假)、含在途、不完整 / 待确认、起点由前序未确认日推算 才展示。
 *  金额缺失(amount_available=false)只描述原因,绝不格式化成 0。 */
export interface AccumulationText {
  /** 是否值得单独展示(常规单场日为 false) */
  show: boolean
  /** 累计区间 · 截至 · 场次:「累计区间 10-01 ~ 10-02 · 包含 2 场，其中 1 场盘中 · 截至 23:30」 */
  range: string | null
  /** 完整性:「数据不完整：缺少 1 场（10-02）」/「场次完整性待确认」/「场次完整」 */
  completeness: string
  /** 完整性告警等级:partial / unknown 为 warn */
  completenessLevel: 'ok' | 'warn'
  /** 起点净值说明 */
  base: string | null
  /** v1.10.23:缺汇率说明——「缺汇率：2 场按汇率不变假设估算（不进学习样本）」;
   *  已整段补算时改为「…已按假期前后汇率整段补算」。非参考态为 null。 */
  fx: string | null
}

/** 后端 `completeness_reason`(见 `overseas_sessions.derive_target_accumulation`)→ 中文。未登记的给通用说法，不显示内部代号。 */
const PARTIAL_REASON: Record<string, string> = {
  missing_sessions: '缺少应有的场次',
  unexpected_session: '记录里有不属于这个净值日的场次',
  mapping_mismatch: '有场次记录对应的净值日与现行规则不符',
  mode_mismatch: '有场次记录的净值日口径与当前设置不同',
  final_quote_missing: '上一场只有盘中样本，收盘最终行情未到',
  fx_fallback_disabled: '缺少可用汇率，保底估值已关闭',
  fx_session_mismatch: '汇率报价与交易场次不符，暂不展示估值',
}
const partialReason = (reason: string | null | undefined): string =>
  (reason && Object.prototype.hasOwnProperty.call(PARTIAL_REASON, reason) ? PARTIAL_REASON[reason] : '场次记录异常，暂不展示完整估值')

const md = (d: string | null | undefined): string => (d && d.length === 10 ? d.slice(5) : d ?? '')

/** 「值得单独展示」判据:多场 / 含在途 / 不完整 / 起点串接 / 缺汇率参考 / 起点链缺失。
 *  常规单场日(应有 1 场、起点最近官净)为 false。describeAccumulation.show 与归属前缀共用。 */
function accumulationWorthShowing(acc: EstAccumulation): boolean {
  const n = acc.session_count ?? 0
  const expected = acc.expected_count
  const multi = n >= 2 || (expected !== null && expected !== undefined && expected >= 2)
  return multi || acc.completeness !== 'complete' || acc.includes_inflight
    || acc.base_kind === 'estimated_chain' || acc.reference === true || acc.base_kind === 'unavailable'
}

/** 累计说明解释的是哪个数:`pnl` = 当日收益预览(`preview_accumulation`),
 *  `valuation` = 头部估值(`est_accumulation`)。 */
export type AccumulationScope = 'pnl' | 'valuation'

const SCOPE_NAME: Record<AccumulationScope, string> = { pnl: '当日收益', valuation: '当前估值' }

/** 详情抽屉两段累计说明的归属前缀。北京零点前当日收益只累计到已收盘场、头部估值含盘中场,
 *  两段并排时各自标明对应哪个数,避免被读成自相矛盾;零点后两者同源含在途,前缀按明细里的
 *  `inflight_count` / `state` 一起变,不沿用零点前措辞。
 *  - 只给「值得单独展示」的累计(与 describeAccumulation.show 同一判据);缺明细 / 非场次感知 /
 *    常规单场 → null,调用方文案保持原样;
 *  - 盘中场数为 0 →「（已收盘场）」;零点后(state=inflight_after_midnight)含在途 →「（含在途）」,
 *    当日收益只在零点后含在途,同用「（含在途）」;其余含盘中场 →「（含盘中场）」;
 *  - 尚无已记录场次 → 只写归属名,不声称覆盖哪类场次。 */
export function accumulationScopeLabel(
  acc: EstAccumulation | null | undefined, scope: AccumulationScope,
): string | null {
  if (!acc || !acc.session_aware || !accumulationWorthShowing(acc)) return null
  const name = SCOPE_NAME[scope]
  if ((acc.session_count ?? 0) <= 0) return name
  if ((acc.inflight_count ?? 0) <= 0) return `${name}（已收盘场）`
  const afterMidnight = acc.state === 'inflight_after_midnight' || scope === 'pnl'
  return `${name}（${afterMidnight ? '含在途' : '含盘中场'}）`
}

export function describeAccumulation(acc: EstAccumulation | null | undefined): AccumulationText | null {
  if (!acc || !acc.session_aware) return null
  const n = acc.session_count ?? 0
  const expected = acc.expected_count
  const chain = acc.base_kind === 'estimated_chain'
  const reference = acc.reference === true
  const show = accumulationWorthShowing(acc)

  let range: string | null = null
  if (n > 0 && acc.session_range) {
    const [a, b] = acc.session_range
    const span = a === b ? md(a) : `${md(a)} ~ ${md(b)}`
    const parts = [`累计区间 ${span}`, `包含 ${n} 场${acc.inflight_count > 0 ? `，其中 ${acc.inflight_count} 场盘中` : ''}`]
    if (acc.as_of) parts.push(`截至 ${acc.as_of.slice(-5)}`)
    range = parts.join(' · ')
  }

  let completeness: string
  let completenessLevel: AccumulationText['completenessLevel'] = 'ok'
  if (acc.completeness_reason === 'fx_session_mismatch') {
    completenessLevel = 'warn'
    completeness = PARTIAL_REASON.fx_session_mismatch
  } else if (acc.completeness === 'partial') {
    completenessLevel = 'warn'
    const missing = acc.missing_sessions ?? []
    if (missing.length === 1 && acc.issues?.some(([day, why]) => day === missing[0] && why === 'final_quote_missing')) {
      completeness = PARTIAL_REASON.final_quote_missing
    } else if (missing.length > 0) {
      completeness = `数据不完整：缺少 ${missing.length} 场（${missing.map(md).join('、')}）`
    } else if (acc.issues?.some(([, why]) => why === 'final_quote_missing')) {
      completeness = `数据不完整：${PARTIAL_REASON.final_quote_missing}`
    } else {
      completeness = `数据不完整：${partialReason(acc.completeness_reason)}`
    }
  } else if (acc.completeness === 'unknown') {
    completenessLevel = 'warn'
    completeness = acc.completeness_reason === 'legacy_slot'
      ? '场次完整性待确认（升级前的单场记录）'
      : acc.completeness_reason === 'calendar_uncovered:CN'
        ? '场次完整性待确认（中国交易日历未覆盖，净值日归属待确认）'
        : acc.completeness_reason === 'invalid_session_records'
          ? '场次完整性待确认（场次记录损坏或版本不兼容）'
          : acc.completeness_reason?.startsWith('calendar_uncovered')
            ? '场次完整性待确认（交易所日历未覆盖）'
            : '场次完整性待确认'
  } else {
    completeness = expected !== null && expected !== undefined ? `场次完整（应有 ${expected} 场）` : '场次完整'
  }
  if (acc.compound_block) {
    completenessLevel = 'warn'
    completeness = `${completeness}；来源不可复利，未累计`
  }
  // 不完整 / 待确认时主估值留空,「已记录部分」只在这里给出,绝不冒充完整值
  if (acc.completeness_reason !== 'fx_session_mismatch' && acc.partial_rate !== null && acc.partial_rate !== undefined && acc.complete === false) {
    completeness = `${completeness}；已记录部分 ${fmtPct(acc.partial_rate)}（仅供参考，不进主估值）`
  }

  let base: string | null = null
  if (acc.base_kind === 'official') {
    base = acc.base_nav ? `起点净值 ${acc.base_nav}（${md(acc.official_nav_date)} 官方净值）` : null
  } else if (chain) {
    const k = acc.chain?.filter((c) => c.kind !== 'flat').length ?? 0
    base = `起点净值 ${acc.base_nav ?? '—'}（由 ${md(acc.official_nav_date)} 官净串接 ${k} 个未确认净值日推算，官方披露后自动校准）`
  } else if (acc.base_kind === 'unavailable') {
    base = '起点净值链缺失：估算净值与预估金额暂缺，不套用最新官净'
  }

  // v1.10.23 假期 FX 保底分层:缺汇率的场用「汇率不变假设」算,必须显式交代,
  // 不能让用户把它当普通收盘估值(拍板 §2.2:独立展示状态)。
  let fx: string | null = null
  if (reference) {
    const k = acc.fx_unknown_sessions?.length ?? 0
    fx = `缺汇率：${k > 0 ? `${k} 场` : ''}按汇率不变假设估算（低可信，不进学习样本）`
    if (acc.fx_recovered) fx += '；已按假期前后汇率整段补算'
  }

  return { show, range, completeness, completenessLevel, base, fx }
}
