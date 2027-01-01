import { dirClass, isDailyExcluded, isMutualFund, fmtDate, fmtMoney, srcShort, toFixedHalfUp, toNum } from '../../format'
import type { DisclosurePolicy, FundActual, Num, PortfolioSummary, Position, ValuationFund } from '../../api/types'
import type { MergedFields } from './types'
import { PREVIEW_STATUS } from '../../previewStatus'
import { accumulationScopeLabel } from '../../accumulation'

/** 保留两位定点字符串直到显示，避免大额持有收益转换成 number 后丢分。 */
function fixedAmount(amount: string | null): string | null {
  return typeof amount === 'string' && /^-?\d+\.\d{2}$/.test(amount) ? amount : null
}

function legacyHoldingAmount(rate: number | null, cost: number | null): number | null {
  return rate === null || cost === null ? null : toNum((rate / 100) * cost)
}

/** 定点金额直接取分。兼容旧快照时按显示精度比较，大整数避免科学计数写法。 */
export function holdingPnlCents(value: string | number): bigint {
  if (typeof value === 'string') return BigInt(value.replace('.', ''))
  return Number.isInteger(value) ? BigInt(value) * 100n : BigInt(toFixedHalfUp(value, 2).replace('.', ''))
}

/** 老快照缺字段时才按原官净收益率兼容显示。 */
export function pnlAmount(p: Position | undefined): Num {
  if (!p || p.pnl_method === 'unavailable' || p.cleared_today) return null
  if (p.holding_pnl_amount !== undefined) return fixedAmount(p.holding_pnl_amount)
  return legacyHoldingAmount(holdingPnlRate(p), toNum(p.total_cost))
}

/** v1.15.3:可显示的持有收益率。后端标 pnl_method=unavailable 时给的是兼容值 0,这里返回 null。 */
export function holdingPnlRate(p: Position | undefined): number | null {
  if (!p || p.pnl_method === 'unavailable') return null
  return toNum(p.pnl_rate)
}

/** 缺失与不可算的持仓不进入分组金额或成本分母。 */
export function summableHoldingPnl(p: Position | undefined): Num {
  return pnlAmount(p)
}

/** v1.10.16 E 批:详情页「持有收益」的轻量方法提示。只陈述后端真实走过的分支,不阻断、不
 *  推测上游故障;今日已卖虚拟行没有 pnl_method → null(不显示)。dividend_adjusted 的文案不得写成
 *  「资料完整 / 已对账」——它只说明本次用了分红修正(§7.1)。 */
export function holdingPnlMethodHint(p: Position | undefined, maskAmount: (text: string) => string): string | null {
  const method = p?.pnl_method
  if (!p || method === undefined) return null
  const reason = p.pnl_fallback_reason ?? null
  if (method === 'dividend_adjusted') return '已按持有期官方分红记录修正'
  if (method === 'recorded_dividend') {
    // 用本次实际计入的合计及其覆盖日期。旧接口缺少合计时，保留已填写的金额与截至日。
    const counted = p.cash_dividend_counted != null
    const amount = counted ? p.cash_dividend_counted : p.cash_dividend
    const date = counted ? p.cash_dividend_counted_date : p.cash_dividend_date
    const head = `含已收现金分红 ${maskAmount(fmtMoney(amount))} 元(截至 ${date ?? '—'})`
    switch (reason) {
      case 'dividend_records_missing': return `${head},之后的官方分红记录暂未取到、暂未计入`
      case 'share_conversion': return `${head},之后有份额折算、截至日后的分红暂未计入`
      case 'no_buy_records': return `${head},买入流水无法分批次、截至日后的分红暂未计入`
      default: return head
    }
  }
  if (method === 'cost_based') {
    switch (reason) {
      case 'no_buy_records': return '无可用买入记录,当前按成本法计算'
      case 'buy_nav_coverage_insufficient': return '买入净值资料不足,当前按成本法计算'
      case 'current_ljjz_missing': return '暂缺当前累计净值,当前按成本法计算'
      case 'buy_nav_invalid': return '买入净值资料异常,当前按成本法计算'
      case 'dividend_records_missing': return '暂未取到官方分红记录,当前按成本法计算'
      case 'share_conversion': return '持有期内有份额折算,当前按成本法计算'
      default: return '按成本法计算(持有期无分红修正)'
    }
  }
  if (method === 'unavailable') {
    if (reason === 'dividend_records_missing') return '实收分红待核对，暂不计算持有收益，以免漏算分红'
    if (reason === 'nav_missing') return '暂无官方净值,持有收益待计算'
    if (reason === 'cash_dividend_invalid') return '已收现金分红资料异常,持有收益待计算(可在「调整」里重新填写)'
    // cost_invalid:零份额(自选 / 已清仓)行没有持有收益可言,静默;有份额却成本非正是账本
    // 资料问题,兼容值 pnl_rate=0 不能被读成「真实收益为零」(Review P2)。
    if (reason === 'cost_invalid' && (toNum(p.shares) ?? 0) > 0) return '持仓成本不可用,持有收益待计算'
    return null
  }
  return null
}

/** 组合级金额直接显示服务端对可确认持仓的逐行合计。 */
export function summaryPnlAmount(s: Pick<PortfolioSummary, 'total_cost' | 'total_rate' | 'holding_pnl_cost' | 'holding_pnl_amount'>): Num {
  if (s.holding_pnl_amount !== undefined) return fixedAmount(s.holding_pnl_amount)
  const rate = toNum(s.total_rate)
  const c = toNum(s.holding_pnl_cost === undefined ? s.total_cost : s.holding_pnl_cost)
  return legacyHoldingAmount(rate, c)
}

/** 把 YYYY-MM-DD / YYYYMMDD / 带时分秒日期收敛为可见的净值日期范围。 */
export function formatDateSpan(values: Array<string | null | undefined>): string | null {
  const dates = values.flatMap((raw) => {
    if (!raw) return []
    const m = String(raw).match(/^(\d{4})-?(\d{2})-?(\d{2})/)
    return m ? [`${m[1]}-${m[2]}-${m[3]}`] : []
  })
  const unique = [...new Set(dates)].sort()
  if (unique.length === 0) return null
  const md = (v: string) => v.slice(5)
  return unique.length === 1 ? md(unique[0]) : `${md(unique[0])}～${md(unique[unique.length - 1])}`
}

/** v1.6.0:displayDailyPnl 返回 meta —— 让卡片 / 表格 / 移动列表能区分"确认/预估/—"
 *  口径,而不是统一叫"当日收益"误导用户(43 持仓场景下不同基金来源差异极大)。
 *
 *  优先级:official_daily_pnl > estimated_daily_pnl > null。kind/label 同步切换:
 *  - 'official' + '确认' :今日 act.date == today,后端有 official_daily_pnl
 *  - 'estimated' + '预估':仅有 snapshot/intraday est,无今日 official
 *  - null + '—'         :都没(全新基金 / QDII 滞后 / 抓数失败)
 *
 *  date 字段透出展示用日期:official 模式 = official_daily_pnl_date,estimated 模式 =
 *  estimated_daily_pnl_time(盘中估值时戳)。confidence 始终透 pnl_est_confidence(关于
 *  estimate 本身的可信度,即使展示 official 也有用 — 可用来标"模型当时是否信得过")。
 */
export interface DailyPnlDisplay {
  value: number | null
  // v1.6.21:加 'closed' —— 海外 anchor 市场整日休市,当日收益已归零,展示"X休市"chip 而非空白 '—'。
  kind: 'official' | 'estimated' | 'closed' | null
  label: string   // '确认' / '实时' / '锁定' / '最近确认' / '待披露' / '美股休市' / '—'
  date: string | null
  confidence: 'high' | 'medium' | 'low' | null





  echo: 'official' | 'estimate' | null
}

const EMPTY_DAILY_PNL: DailyPnlDisplay = {
  value: null, kind: null, label: '—', date: null, confidence: null, echo: null,
}

export function displayDailyPnl(p: Position | undefined): DailyPnlDisplay {
  if (!p || isDailyExcluded(p)) return EMPTY_DAILY_PNL
  const booking = p.booking_preview
  if (booking) {
    const official = booking.kind === 'official'
    return {
      value: booking.amount,
      kind: booking.amount === null ? null : official ? 'official' : booking.kind === 'closed' ? 'closed' : 'estimated',
      label: !booking.complete ? (booking.policy.status === 'identified' ? '部分确认' : '识别中')
        : official ? '入账确认' : booking.kind === 'closed' ? (booking.reason === 'already_booked' ? '无新入账' : booking.reason === 'no_target_shares' ? '目标日无持仓' : booking.reason === 'market_closed' ? '休市' : '无预计更新')
          : booking.kind === 'live' ? '实时' : booking.kind === 'locked' ? '锁定' : booking.kind === 'estimate' ? '估算' : '待披露',
      date: booking.nav_dates.length === 1 ? booking.nav_dates[0] : null,
      confidence: official ? 'high' : 'medium',
      echo: official ? 'official' : 'estimate',
    }
  }
  if (p.official_daily_pnl != null) {
    return {
      value: p.official_daily_pnl,
      kind: 'official',
      label: '确认',
      date: p.official_daily_pnl_date ?? null,
      confidence: p.pnl_est_confidence ?? null,
      // official_daily_pnl 仅在 act.date == today 时由后端产出(v1.5.0 P1),恒为真今日
      echo: null,
    }
  }
  if (p.estimated_daily_pnl != null) {
    // v1.9.4 #1:echo 态不再压成普通「预估」—— 后端 status 明确区分,展示层如实透出。
    // echo_official=最近官方确认；echo_estimate=等待官方披露；live/locked 直接说清是否仍会变化。
    // kind 维持 'estimated'(tag-pnl-estimated 视觉体系不动),聚合/榜单侧凭 echo 排除。
    const st = p.estimated_daily_pnl_status
    // 清仓行取的是更早净值日的待公布收益时，同样不属于今日(后端状态固定为 cleared_today)。
    const echo = st === 'echo_official' ? 'official' as const
      : st === 'echo_estimate' || (p.cleared_today && p.preview_source === 'pending') ? 'estimate' as const : null
    return {
      value: p.estimated_daily_pnl,
      kind: 'estimated',
      label: echo === 'official' ? '最近确认'
        : echo === 'estimate' ? PREVIEW_STATUS.pending.short
        : st === 'live_row' ? PREVIEW_STATUS.live.short
        : st === 'locked_intraday' ? PREVIEW_STATUS.locked.short
        : st === 'mean_estimate' ? PREVIEW_STATUS.estimate.short
        : '预估',
      date: p.estimated_daily_pnl_time ?? null,
      confidence: p.pnl_est_confidence ?? null,
      echo,
    }
  }
  // v1.6.21:官方/预估都缺,且 anchor 市场整日休市 → 'closed',value 仍 null(归零/排除聚合),
  // 但出"X休市"chip 解释这个空,而非 EMPTY 的纯 '—'(被误读成抓数失败)。
  if (p.market_closed_today) {
    return { value: null, kind: 'closed', label: `${p.market_closed_today}休市`, date: null, confidence: null, echo: null }
  }
  return EMPTY_DAILY_PNL
}

/** 当日收益小标签的颜色类。kind 仍决定聚合 / 筛选归类，这里只按状态追加颜色修饰，
 *  与首页今日预估来源色点 tf-st-* 和行状态徽标同一套状态色：确认 / 最近确认 / 盘中锁定 = 流程蓝灰，
 *  盘中实时 = 主色蓝，待披露、均值估算(及无细态的旧口径预估)= 弱化等待色；橙黄只留给低可信、缺失与异常。 */
export function dailyPnlTagClass(m: Pick<DailyPnlDisplay, 'kind' | 'echo' | 'label'>): string {
  if (!m.kind) return ''
  if (m.kind !== 'estimated') return `tag-pnl-${m.kind}`
  const tone = m.echo === 'official' ? 'confirmed'
    : m.echo === 'estimate' ? 'pending'
    : m.label === PREVIEW_STATUS.live.short ? 'live'
    : m.label === PREVIEW_STATUS.locked.short ? 'locked'
    : 'pending'
  return `tag-pnl-estimated tag-pnl-is-${tone}`
}

type NavReference = Pick<ValuationFund, 'nav_reference_status' | 'nav_lag_ledger_date'>

/** 兼容只带账本日期的首页快照。 */
export function navReferenceStatus(f: NavReference | null | undefined) {
  return f?.nav_reference_status ?? (f?.nav_lag_ledger_date ? 'lagging' : undefined)
}

/** 持仓表单按持有金额折算份额用，参考价与无效值均不可用。 */
export function officialNavOf(f: (NavReference & { actual?: FundActual | null }) | null | undefined): { nav: string; date: string } | null {
  if (navReferenceStatus(f)) return null
  const nav = toNum(f?.actual?.nav)
  const date = f?.actual?.date
  if (nav === null || !(nav > 0) || !date || !/^\d{4}-\d{2}-\d{2}/.test(date)) return null
  const text = String(f?.actual?.nav).trim()
  return /^\d+(\.\d+)?$/.test(text) ? { nav: text, date: date.slice(0, 10) } : null
}

/** 刚加入占位行的说明:页面数据还在后台重建,算出估值后自动换成正常行。 */
export function pendingAddNote(kind: 'watch' | 'hold'): string {
  return kind === 'hold' ? '已加入持仓，正在计算估值与收益' : '已加入自选，正在计算估值'
}





export function isNotableDailyPnlError(p: Position | undefined): boolean {
  const err = p?.daily_pnl_error
  if (err == null) return false
  const mv = toNum(p?.market_val)
  if (mv === null || mv <= 0) return true
  return Math.abs(err) >= mv * 0.003
}

/** v1.9.15:行级组合预览契约的唯一前端入口。后端持仓行(含今日已卖虚拟行)恒带
 *  preview_kind / preview_daily_pnl;没有持仓行时返回 null。value=null 表示后端已明确分类为
 *  missing,不得当 0。消费方只读闭合 preview_kind，不从 estimated_daily_pnl_status 的
 *  echo_* 字符串反推日期归属。 */
export function displayPreviewPnl(p: Position | undefined): {
  value: number | null
  kind: NonNullable<Position['preview_kind']>
  navDate: string | null
} | null {
  if (isDailyExcluded(p)) return null
  if (p?.booking_preview) {
    const b = p.booking_preview
    return { value: b.amount, kind: b.kind, navDate: b.nav_dates.length === 1 ? b.nav_dates[0] : null }
  }
  if (!p || !p.preview_kind) return null
  return {
    value: p.preview_daily_pnl ?? null,
    kind: p.preview_kind,
    navDate: p.preview_nav_date ?? null,
  }
}

/** `inRow`:行内主值已经就是这笔金额(更早净值日的待公布收益)，补充行只写净值日。 */
export interface ClearedPreviewNote { value: number; navDate: string; inRow?: true }

/** v1.12.16 D02:今日已卖虚拟行的「计入今日预估」补充。行内当日收益(官方 / 估值)为空、组合预览
 *  已按目标净值日计入这笔卖出时返回金额与净值日；行内主值是今天的数、预览缺失或净值日不明时返回 null。
 *  有效的 0(如休市卖出调整为已知 0)照常返回，不与缺失混同。只补说明，行内「当日收益」仍显示「—」。 */
export function clearedPreviewNote(p: Position | undefined): ClearedPreviewNote | null {
  // 有按入账日预览时，行内已使用它的金额。该金额缺失也不能拿行情预估冒充入账。
  if (!p?.cleared_today || p.booking_preview) return null
  const shown = displayDailyPnl(p)
  // 行内金额属于更早的待公布净值日时，只补一句是哪一天。
  if (shown.value !== null && shown.echo !== 'estimate') return null
  const value = toNum(p.preview_daily_pnl)
  const navDate = p.preview_nav_date
  if (value === null || !navDate || !/^\d{4}-\d{2}-\d{2}$/.test(navDate)) return null
  return { value, navDate, ...(shown.value !== null ? { inRow: true as const } : {}) }
}

/** 表格 / 卡片 / 手机列表共用:「计入今日预估 ±金额 · 净值日 MM-DD」,金额经调用方脱敏；行内已有这笔金额时只写净值日。 */
export function clearedPreviewText(note: ClearedPreviewNote, mm: (text: string) => string): string {
  const day = `净值日 ${note.navDate.slice(5)}`
  return note.inRow ? `${day} · 待披露` : `计入今日预估 ${mm(signed(note.value))} · ${day}`
}

/** 补充行的悬停说明。不带金额：开启金额隐藏时不会从 title 漏出。 */
export function clearedPreviewTitle(note: ClearedPreviewNote): string {
  return note.inRow ? `净值日 ${note.navDate} 的待披露收益，按那一天的适用份额计算，不是今天卖出的浮动`
    : `首页「今日预估」已按净值日 ${note.navDate} 计入这笔卖出；行内当日收益待今日估值或官方净值公布`
}

/** 最近确认 / 待披露的金额不属于今日：返回它所属的净值日(MM-DD)；桌面表格与卡片标在状态旁，与手机列表一致。 */
export function echoNavDate(td: DailyPnlDisplay): string | null {
  return td.echo && td.date ? fmtDate(td.date.slice(0, 10)).slice(5) : null
}

/** v1.6.1 helper:单只基金当日收益"大字标题"(详情页我的收益)。
 *  kind=official → "今日确认收益";estimated → "今日预估收益";closed → "今日休市";
 *  null → "今日收益"。组合头条另走 summary/deriveSummaryDailyPnl。 */
export function dailyPnlBigLabel(kind: DailyPnlDisplay['kind'], echo?: DailyPnlDisplay['echo']): string {
  // v1.9.4 #1:echo 态大标题不再冒充「今日」—— 值属于历史确认日 / 待确认 NAV 日
  if (echo === 'official') return '最近确认收益'
  if (echo === 'estimate') return '待披露估值'
  if (kind === 'official') return '今日确认收益'
  if (kind === 'estimated') return '今日预估收益'
  if (kind === 'closed') return '今日休市'
  return '今日收益'
}

/** v1.6.64 helper:把 estimated_daily_pnl_status 翻成中文直白态 —— 回答"这个预估值此刻
 *  是还在变、已锁定,还是回显历史/待确认日"。对齐后端 daily_pnl_service 的五态语义:
 *  - live_row        → 本轮 monitor 实时算出、尚未冻结 → 交易时段还会随行情跳动
 *  - locked_intraday → 盘中已拍快照冻结(官方公布后仍生效)→ 不再变
 *  - echo_official   → 海外昨日官方落账后同源回显(显示 act.date 那天已确认 PnL)
 *  - echo_estimate   → 海外官方滞后 ≥2 交易日,回显「下一待确认 NAV 日」的留存估值
 *  - mean_estimate   → v1.12.36 债基无实时行情,按近期官方涨幅均值估算今日收益(不随行情变)
 *  missing / cleared_today / undefined → null(不展示直白态,由别处的「—」/「今日已卖」处理)。 */
export function estStatusText(status: Position['estimated_daily_pnl_status']): string | null {
  switch (status) {
    case 'live_row': return PREVIEW_STATUS.live.label
    case 'locked_intraday': return PREVIEW_STATUS.locked.label
    case 'mean_estimate': return '债基均值估算(无实时行情)'
    case 'echo_official': return '最近官方确认'
    case 'echo_estimate': return '等待官方披露'
    default: return null
  }
}

/** v1.6.1 helper:kind 小标记 tooltip —— FundCard / FundsTable 桌面与移动列表共用。
 *  hover 时给完整解释,比短 label("确认"/"预估"/"—")信息更丰富:
 *  - official → "今日官方确认值 · 2026-05-21"
 *  - estimated(live_row)        → "盘中预估 · 实时(还在变) · 源: … · 时戳: …"
 *  - estimated(locked_intraday) → "盘中预估 · 盘中已锁定 · 源: … · 时戳: …"
 *  - estimated(echo_official)   → "上一确认日官方收益(同源回显) · 源: … · 时戳: …"
 *  - estimated(echo_estimate)   → "待确认 NAV 日估值(官方未公布) · 源: … · 时戳: …"
 *  - null + stale → "今日无估值 · 最近官方净值 2026-05-22(QDII 滞后常见)"
 *  - null + missing → "今日无估值数据(休市 / 盘前 / 等净值公布 / 抓数失败)"
 *  v1.6.64:estimated 首句按 estimated_daily_pnl_status 区分语义 —— echo 态本质是"回显历史/
 *  待确认日",不是"盘中预估",首句不再统一硬编"盘中预估(官方尚未公布)"(否则与"历史同源回显"
 *  自相矛盾,codex round-1 跟进)。其余状态(如今日已卖虚拟行的 cleared_today)用通用首句。
 */
/** v1.12.14:「今日已卖」标签的悬停说明。今日全部卖出的基金一律保留虚拟行，当天既无估值率、
 *  官方净值也未出时当日收益为空(显示「—」),说明改讲「待公布」,不再声称在显示浮动收益。
 *  v1.12.16 D02:这笔卖出已按净值日计入今日预估时一并说明(不带金额，金额只在行内经脱敏显示)。 */
export function clearedTodayTitle(p: Position | undefined): string {
  const note = clearedPreviewNote(p)
  if (note?.inRow) return `今日已清仓 — ${clearedPreviewTitle(note)}`
  if (displayDailyPnl(p).value !== null) return '今日已清仓 — 卖出当日的净值浮动收益，非持仓贡献'
  return note
    ? `今日已清仓 — 行内当日收益待今日估值或官方净值公布；这笔卖出已按净值日 ${note.navDate} 计入今日预估`
    : '今日已清仓 — 卖出当日收益待今日估值或官方净值公布'
}

/** 更新档位的依据说明（v1.16.0）：入账记录 / 此前的入账记录 / 官方最新净值日期 / 基金类型暂定；没有可说的返回空串。 */
export function disclosureBasisText(policy: DisclosurePolicy): string {
  if (policy.source === 'ledger_saved') return '按此前的入账记录'
  if (policy.source === 'snapshot') return '按官方最新净值日期判定'
  if (policy.source === 'official_type') return '按基金类型暂定，当晚复核'
  return policy.sample_count > 0 ? '近 ' + policy.sample_count + ' 次入账记录' : ''
}

/** 列表与详情共用同一份更新说明。净值日期也可以用于识别，不承诺固定等待天数。 */
export function disclosureTimingText(policy: DisclosurePolicy, code: string): string {
  const basis = disclosureBasisText(policy)
  const label = policy.status === 'identified'
    ? policy.lag === 0 ? '通常当天更新' : '通常 T+' + policy.lag + ' 更新'
    : policy.status === 'unstable' ? '更新时间不稳定'
      : policy.status === 'unavailable' ? '暂时无法判断更新日期'
        : '更新节奏识别中，等待新的官方净值或入账记录'
  return label + (basis ? '（' + basis + '）' : '') + (isMutualFund(code) ? ' · 按内地和香港共同交易日计算' : '')
}

/** 待核只对应具体净值日，不能遮住后续日期的估值或已有的入账金额。 */
export function pendingDailyPnlLabel(p: Position | undefined): string {
  if (!p || isDailyExcluded(p)) return ''
  const booking = p.booking_preview
  if (booking) {
    if (booking.amount != null || booking.reason !== 'official_pending') return ''
    if (booking.target_nav_date !== p.official_nav_date) return '官方待核'
  } else if (!p.official_nav_date || p.preview_nav_date !== p.official_nav_date || p.preview_kind !== 'missing') {
    return ''
  }
  return p.official_pending === 'dividend' ? '分红待核' : p.official_pending === 'coverage' ? '官方待核' : ''
}

export function dailyPnlTooltip(p: Position | undefined): string {
  if (isDailyExcluded(p)) return '这只互认基金暂未纳入今日收益：只有单位净值，或参照指数尚未核实'
  const pending = pendingDailyPnlLabel(p)
  if (pending) {
    const day = p?.booking_preview?.target_nav_date ?? p?.official_nav_date
    return [day, pending, '官方净值已公布，含息涨跌待核实，当日收益留空'].filter(Boolean).join(' · ')
  }
  if (p?.booking_preview) {
    const b = p.booking_preview
    const dates = b.nav_dates.length ? '净值日 ' + b.nav_dates.join('、')
      : b.reason === 'already_booked' ? '目标日已于此前入账，今天不再重复计入'
        : b.kind === 'closed' ? displayDailyPnl(p).label : '净值日待确定'
    return '按入账日预览 · ' + dates + ' · ' + disclosureTimingText(b.policy, p.code)
      + (b.complete ? '' : b.reason === 'calendar_unavailable'
        ? ' · 交易日历资料未齐，暂无法对齐更新日期；金额仅含已有部分'
        : ' · 数据尚未齐全，金额仅含已有部分')
  }
  const m = displayDailyPnl(p)
  if (m.kind === 'official') {
    return m.date ? `今日官方确认值 · ${m.date}` : '今日官方确认值'
  }
  if (m.kind === 'estimated') {
    const src = srcShort(p?.estimated_daily_pnl_source)
    const time = p?.estimated_daily_pnl_time ?? ''
    const status = p?.estimated_daily_pnl_status
    const lead =
      status === 'echo_official' ? '最近净值日官方确认收益'
      : status === 'echo_estimate' ? '待披露净值日估值(官方未公布)'
      : status === 'live_row' ? '盘中实时估值(仍会变化)'
      : status === 'locked_intraday' ? '盘中锁定估值(等待官方净值)'
      : status === 'mean_estimate' ? '债基均值估算(无实时行情,等待官方净值)'
      : '盘中预估(官方尚未公布)'
    return [lead, src ? `源: ${src}` : '', time ? `时戳: ${time}` : '']
      .filter(Boolean).join(' · ')
  }
  if (m.kind === 'closed') {
    return `${p?.market_closed_today ?? ''}今日休市,已收盘市场不计当日浮动,当日收益不计入`
  }
  // m.kind === null:两端都缺
  if (p?.official_daily_pnl_status === 'stale') {
    const navDate = p.official_nav_date
    return navDate ? `今日无估值 · 最近官方净值 ${navDate}(QDII 滞后常见)` : '今日无估值'
  }
  return '今日无估值数据(休市 / 盘前 / 等净值公布 / 抓数失败)'
}

/** v1.6.3 helper:DetailDrawer "今日收益状态"块的完整解释 —— 用户最关心
 *  "为什么这只今天没有收益数字"。返回 4 个字段供小块直接渲染:
 *
 *  - status('confirmed' | 'estimated' | 'stale' | 'missing'):一眼看哪一档
 *  - statusLabel('确认' / '预估' / '滞后' / '缺失'):中文 chip 文案
 *  - reason:具体原因(休市 / QDII 滞后 / 抓数失败 / 估值源未给出 等)
 *  - officialNavDate / estTime:用户能看到具体日期/时戳,辅助判断
 *
 *  对比 officialStatusText:那个是 "官方行三态"(给"官方确认"专用 Row);
 *  这个是 "今日收益整体状态"(给"今日收益状态"独立小块用)。两者互补不重叠。
 */
export interface DailyPnlExplain {
  status: 'confirmed' | 'estimated' | 'stale' | 'closed' | 'missing'
  // echo 态与行标签同词：最近确认 / 待披露；避免内部术语“回显”进入默认界面。
  // status 维持 'estimated'(tag-pnl-estimated 视觉体系不动),只有文案如实。
  statusLabel: '确认' | '预估' | '实时' | '锁定' | '均值估算' | '最近确认' | '待披露' | '等待更新' | '待补齐' | '休市' | '缺失'
  reason: string
  officialNavDate: string | null
  estTime: string | null
}
export function explainDailyPnl(p: Position | undefined): DailyPnlExplain {
  if (!p) {
    return { status: 'missing', statusLabel: '缺失', reason: '未持仓 — 持有后才有收益数据', officialNavDate: null, estTime: null }
  }
  const hasOff = p.official_daily_pnl != null
  const hasEst = p.estimated_daily_pnl != null
  const officialNavDate = p.official_nav_date ?? p.official_daily_pnl_date ?? null
  const estTime = p.estimated_daily_pnl_time ?? null
  const officialStatus = p.official_daily_pnl_status ?? null
  if (hasOff) {
    return { status: 'confirmed', statusLabel: '确认', reason: '今日官方净值已公布,直接用 NAV 算收益', officialNavDate, estTime }
  }
  // 清仓行的收益算在更早的净值日上:说明计入了哪一天，不落到「缺失 / 抓数失败」。
  const cleared = clearedPreviewNote(p)
  if (cleared) {
    return {
      status: 'estimated', statusLabel: p.preview_source === 'official' ? '最近确认' : cleared.inRow ? '待披露' : '预估',
      reason: clearedPreviewTitle(cleared), officialNavDate, estTime: cleared.inRow ? estTime : null,
    }
  }
  if (hasEst) {
    // v1.9.4 codex R1-P2:echo 态不再解释成「用盘中估值代替」—— 值是历史确认日官方收益 /
    // 待确认净值日留存估值,不是今日盘中值(#1 只改了大标题,本 helper 的 chip/reason 漏改)。
    const st = p.estimated_daily_pnl_status
    if (st === 'mean_estimate') {
      return {
        status: 'estimated', statusLabel: '均值估算',
        reason: '债基没有实时行情，按近期官方涨幅均值估算今日收益；官方净值公布后以官方为准',
        officialNavDate, estTime,
      }
    }
    if (st === 'echo_official') {
      return {
        status: 'estimated', statusLabel: '最近确认',
        reason: `显示 ${estTime ?? '最近确认日'} 的官方确认收益；该值不属于今日收益`,
        officialNavDate, estTime,
      }
    }
    if (st === 'echo_estimate') {
      // 海外分场累计:多场 / 含在途时说清场次与截止;起点由前序未确认日推算也要交代
      const acc = p.preview_accumulation ?? null
      const multi = acc?.session_aware && ((acc.session_count ?? 0) >= 2 || acc.includes_inflight)
      const chain = acc?.session_aware && acc.base_kind === 'estimated_chain'
      // v1.10.23:缺汇率的参考态要在同一句里说清「按汇率不变假设」,不伪装成普通收盘估值
      const fxNote = acc?.reference
        ? `；缺汇率${(acc.fx_unknown_sessions?.length ?? 0) > 0 ? ` ${acc.fx_unknown_sessions!.length} 场` : ''}，按汇率不变假设估算${acc.fx_recovered ? '（已按假期前后汇率整段补算）' : ''}`
        : ''
      const body = multi
        ? `显示 ${estTime ?? '待披露净值日'} 的累计估值（含 ${acc!.session_count} 场${acc!.inflight_count > 0 ? `，其中 ${acc!.inflight_count} 场盘中` : ''}${acc!.as_of ? `，截至 ${acc!.as_of.slice(-5)}` : ''}），官方净值尚未公布${chain ? '；起点净值由前序未确认日推算' : ''}${fxNote}`
        : `显示 ${estTime ?? '待披露净值日'} 的留存估值，官方净值尚未公布；非今日盘中值${chain ? '；起点净值由前序未确认日推算' : ''}${fxNote}`
      // 抽屉「误差概览」另有头部估值的累计明细(est_accumulation,零点前含盘中场);这里解释的是
      // 当日收益预览(preview_accumulation),冠归属前缀免得两段并排被读成矛盾。常规单场 / 无明细不加。
      const scope = accumulationScopeLabel(acc, 'pnl')
      const reason = scope ? `${scope}：${body}` : body
      // statusLabel 是闭合枚举(样式与三端共用),参考态不另开一档 —— 它已由来源标签
      // 「海外累计参考估值 · 缺汇率」与上面 reason 里的 fxNote 说清。
      return { status: 'estimated', statusLabel: '待披露', reason, officialNavDate, estTime }
    }
    const baseReason = officialStatus === 'stale'
      ? `官方净值滞后(最近 ${officialNavDate}),用盘中估值代替 — 海外 QDII / 净值公布滞后常见`
      : '今日官方净值未公布,用盘中估值代替 — 休市 / 盘前 / 海外净值公布滞后等'
    const statusLabel = p.estimated_daily_pnl_status === 'live_row' ? '实时'
      : p.estimated_daily_pnl_status === 'locked_intraday' ? '锁定' : '预估'
    return { status: 'estimated', statusLabel, reason: baseReason, officialNavDate, estTime }
  }
  // v1.6.21(codex P2):海外 anchor 整日休市 → 当日收益已归零,明确标「休市」(优先于下方 stale/missing 的
  // 泛泛措辞;否则休市 QDII 会显示「滞后 · 官方净值滞后…」而非「休市」)。
  if (p.market_closed_today) {
    return {
      status: 'closed', statusLabel: '休市',
      reason: `${p.market_closed_today}今日休市,已收盘市场不计当日浮动,当日收益不计入`,
      officialNavDate, estTime,
    }
  }
  if (pendingDailyPnlLabel(p)) {
    return { status: 'missing', statusLabel: '待补齐', reason: dailyPnlTooltip(p), officialNavDate, estTime }
  }
  // 海外分场累计:累计不完整 / 起点净值链缺失 → 金额留空,但原因要说清(后端 preview_note)
  if (p.preview_note) {
    return {
      status: 'stale', statusLabel: '待补齐',
      reason: p.preview_note,
      officialNavDate, estTime,
    }
  }
  // 两端都缺
  if (officialStatus === 'stale') {
    return {
      status: 'stale', statusLabel: '等待更新',
      reason: `官方净值滞后(最近 ${officialNavDate ?? '未知'}),且估值源未给出 — 海外 QDII / 抓数失败常见`,
      officialNavDate, estTime,
    }
  }
  if (p.is_today_real === false) {
    return {
      status: 'missing', statusLabel: '缺失',
      reason: '今日 echo 昨日,可能非交易日 / 估值源未给出',
      officialNavDate, estTime,
    }
  }
  return {
    status: 'missing', statusLabel: '缺失',
    reason: '估值源缺失(抓数失败 / 新加未估值 / 今日不交易)',
    officialNavDate, estTime,
  }
}

/** v1.6.1 helper:DetailDrawer "官方确认"行的三态文案 —— 让 JSX 不再有 4 个 if/else 散落。
 *  - confirmed:今日 official 已出,前端展示金额 + date
 *  - stale:最近官方 NAV 不是今天(QDII 滞后等),展示"暂无 · 最近官方净值 YYYY-MM-DD"
 *  - missing:无 actual 数据(新加未估值 / 老持仓 ledger),整行不渲染
 *
 *  对比 displayDailyPnl:那个返回的是"主展示"(优先 official > estimated > null),
 *  这个返回"官方专用"——即使 estimated 在,只要 official stale 也要显示 hint。
 */
export interface OfficialStatusText {
  kind: 'confirmed' | 'stale' | 'missing'
  hint: string | null
  date: string | null
}
export function officialStatusText(p: Position | undefined): OfficialStatusText {
  if (!p) return { kind: 'missing', hint: null, date: null }
  if (p.official_daily_pnl != null) {
    return { kind: 'confirmed', hint: null, date: p.official_daily_pnl_date ?? null }
  }
  if (p.official_daily_pnl_status === 'stale') {
    const navDate = p.official_nav_date ?? null
    return {
      kind: 'stale',
      hint: navDate ? `最近官方净值 ${navDate}` : null,
      date: null,
    }
  }
  return { kind: 'missing', hint: null, date: null }
}

// 持仓存在但本轮估值结果暂缺的基金 → 用持仓数据兜底成一行(估值列显示 —),防止持仓被"隐藏"。
export function fallbackRow(p: Pick<Position, 'code' | 'name' | 'market_val' | 'pnl_rate' | 'weight_pct'>): ValuationFund & MergedFields {
  return {
    code: p.code, name: p.name, effective_date: null, est_rate: null, est_nav: null, est_source: null,
    est_rate_raw: null, error_offset: null, error_history_n: null, fit_mae: null,
    fit_amp_beta: null, fit_amp_mae: null, fit_amp_n: null,
    est_rate_band: null, est_rate_band_source: null, est_rate_band_n: null,
    est_rate_low: null, est_rate_high: null, fx_adjustment_pp: null, fx_pair: null,
    region: null, is_today_real: null, est_time: null, anomaly: null, confidence: null,
    confidence_reason: null, candidates: null, actual: null,
    market_val: p.market_val, pnl_rate: p.pnl_rate, weight_pct: p.weight_pct,
  }
}

// 金额带符号:>0 加 `+`,null → 占位符 `—`(吸收原 DailyPnlPanel 的 null 变体)。
// v1.8.12 #8:0 不再加 `+`(旧 >=0 口径把归零收益显示成 `+0.00`,方向暗示误导;
// dirClass(0) 本就返回 flat 中性色,符号与配色语义对齐)。
/** 定点金额直接对整数部分分组，保留小数位和不足一元的负号。 */
export function holdingMoneyText(v: Num): string {
  if (typeof v !== 'string') return fmtMoney(v)
  if (fixedAmount(v) === null) return '—'
  const negative = v.startsWith('-')
  const [whole, fraction] = (negative ? v.slice(1) : v).split('.')
  return (negative ? '-' : '') + BigInt(whole).toLocaleString('zh-CN') + '.' + fraction
}

export const signed = (v: Num): string => {
  if (typeof v !== 'string') return v === null ? '—' : (v > 0 ? '+' : '') + fmtMoney(v)
  return (dirClass(v) === 'up' ? '+' : '') + holdingMoneyText(v)
}

/** v1.15.3(11-10 审查 P2):删除基金会一并移除的在途 / 待处理。持仓行优先，没有持仓行(零份额)取 watchlist。 */
export interface PendingDeleteInfo { uncheckedCount?: number; buyCount: number; buyAmount: number | null; sellCount: number; failedCount: number }

type PendingSource = { mutual_unchecked_count?: number; pending_buy_count?: number; pending_buy_amount?: unknown; pending_sell_count?: number; failed_pending_count?: number }

export function pendingDeleteInfo(pos: PendingSource | undefined | null, meta?: PendingSource | null): PendingDeleteInfo | null {
  const src = pos ?? meta ?? null
  const buyCount = src?.pending_buy_count ?? meta?.pending_buy_count ?? 0
  const buyAmount = toNum(src?.pending_buy_amount ?? meta?.pending_buy_amount)
  const sellCount = src?.pending_sell_count ?? meta?.pending_sell_count ?? 0
  const failedCount = src?.failed_pending_count ?? meta?.failed_pending_count ?? 0
  const uncheckedCount = src?.mutual_unchecked_count ?? meta?.mutual_unchecked_count ?? 0
  if (buyCount <= 0 && sellCount <= 0 && failedCount <= 0 && uncheckedCount <= 0) return null
  return { ...(uncheckedCount ? { uncheckedCount } : {}), buyCount, buyAmount: buyAmount !== null && buyAmount > 0 ? buyAmount : null, sellCount, failedCount }
}

function pendingParts(info: PendingDeleteInfo, mask: boolean): string {
  const parts: string[] = []
  if (info.uncheckedCount) parts.push(`待核对扣款的互认定投 ${info.uncheckedCount} 笔`)
  if (info.buyCount > 0) parts.push(`在途申购 ${info.buyCount} 笔${!mask && info.buyAmount !== null ? `(约 ${fmtMoney(info.buyAmount)} 元)` : ''}`)
  if (info.sellCount > 0) parts.push(`在途赎回 ${info.sellCount} 笔`)
  if (info.failedCount > 0) parts.push(`结算失败待处理 ${info.failedCount} 笔`)
  return parts.join('、')
}

export function pendingNoteFromInfo(info: PendingDeleteInfo, mask = false): string {
  return `这只基金还有${pendingParts(info, mask)},删除后这些记录一并移除、之后不会再结算。`
}

/** 单只删除的提示文字；没有在途 / 待处理时返回 null。 */
export function pendingDeleteNote(
  pos: PendingSource | undefined | null, meta?: PendingSource | null, mask = false,
): string | null {
  const info = pendingDeleteInfo(pos, meta)
  return info ? pendingNoteFromInfo(info, mask) : null
}

/** 批量删除:合计各只的在途 / 待处理笔数与申购金额,列出涉及的基金(最多 3 只)。 */
export function bulkPendingNote(entries: Array<[string, PendingDeleteInfo | null]>, mask = false): string {
  const hit = entries.filter((e): e is [string, PendingDeleteInfo] => e[1] !== null)
  if (hit.length === 0) return ''
  const total = hit.reduce<PendingDeleteInfo>((acc, [, info]) => ({
    uncheckedCount: (acc.uncheckedCount ?? 0) + (info.uncheckedCount ?? 0),
    buyCount: acc.buyCount + info.buyCount,
    buyAmount: info.buyAmount === null ? acc.buyAmount : (acc.buyAmount ?? 0) + info.buyAmount,
    sellCount: acc.sellCount + info.sellCount,
    failedCount: acc.failedCount + info.failedCount,
  }), { buyCount: 0, buyAmount: null, sellCount: 0, failedCount: 0 })
  const shown = hit.slice(0, 3).map(([code]) => code).join('、')
  const more = hit.length > 3 ? ` 等 ${hit.length} 只` : ''
  return ` 其中 ${shown}${more} 还有${pendingParts(total, mask)},删除后这些记录一并移除、之后不会再结算。`
}
