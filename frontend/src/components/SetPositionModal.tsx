import { useMask } from './MaskContext'
import { useCallback, useEffect, useId, useMemo, useState } from 'react'
import { ApiError, api } from '../api/client'
import type { CostReview, NavHistoryPayload, Num, Position } from '../api/types'
import { dirClass, fmtMoney, fmtNav, fmtPct, isMutualFund, pctDir, toNum } from '../format'
import { bjtDateDaysAgo } from '../businessDate'
import { holdingPnlRate, pnlAmount, signed } from '../pages/funds/utils'
import Modal from './Modal'
import { type Dec, formatDecimal, multiplyDecimal, parseDecimal, roundDecimal } from '../decimal'

// 设置持仓(加入 / 录入 / 调整):总成本是持久化真源,保存一律提交 份额 + 总成本。两种填法 ——
//   份额 + 成本价(调整默认,对应招商银行等 App 的「持有份额 · 成本单价」):总成本 = 份额 × 成本价;
//   金额 + 收益(新录入默认):按最新官方净值折算份额,成本 = 金额 − 收益,
//     与支付宝 / 天天基金「持有金额 · 持有收益」的展示口径一致。
// 调整已有持仓时两种填法都先回填当前值,并列出「当前 / 保存后」对照;没动过的字段按原始精度保留,
// 不因显示取整悄悄改写成本(成本价只显示 4 位,真源总成本 8 位)。
// create = 基金尚未加入(从搜索「加持仓」进入):一次 POST 建行并写入份额 / 成本,不经过先加自选再改。
// v1.12.59 已收现金分红(录入 / 调整的「份额 + 成本价」):照招商填 份额 + 成本价(摊薄)+ 分红记录里的现金分红合计,
//   总成本(原始投入)= 份额 × 成本价 + 已收现金分红,截至今天;持有收益 = 市值 + 已收现金分红 − 原始投入,
//   收益率分母为原始投入,截至日及之前的分红不再按官方记录加回,从入口避免分红算两次。
interface Props {
  code: string
  name: string
  costReview?: CostReview | null
  position?: Position | null // 调整时回填份额/成本
  /** 基金尚未加入:保存时 POST /api/funds 建行;否则 PUT 更新已有行。 */
  create?: boolean
  /** create 时同时加入的分组(从自定义分组页添加)。 */
  group?: string
  /** 已知的最新官方单位净值(搜索结果 / 页面数据自带);有则直接用,没有再取净值走势。 */
  officialNav?: { nav: string; date: string } | null
  onClose: () => void
  /** info.groupFailed:create 时基金已加入、但分组没设上(不回滚,只提示)。 */
  onDone: (summary?: string, info?: { groupFailed?: boolean }) => void
}

/** 后端判定「折算依据已过期」时 409 文案的开头(`fund_service._HOLDING_CHANGED_DETAIL`)。 */
const HOLDING_CHANGED_PREFIX = '持仓已在别处变化'

type Mode = 'unit' | 'value'
/** dividend:保存后的已收现金分红(十进制文本,null = 不填 / 清除),计入 totalCost;
 *  dividendAsOf:它的截至日(null = 用户新填的值，提交时取北京今天)。 */
type Target = { shares: string; totalCost: string; dividend: string | null; dividendAsOf: string | null }

const MODES: { mode: Mode; label: string }[] = [
  { mode: 'unit', label: '份额 + 成本价' },
  { mode: 'value', label: '金额 + 收益' },
]

function subtractDecimal(a: Dec, b: Dec): Dec {
  const scale = Math.max(a.scale, b.scale)
  return {
    digits: a.digits * 10n ** BigInt(scale - a.scale) - b.digits * 10n ** BigInt(scale - b.scale),
    scale,
  }
}

function addDecimal(a: Dec, b: Dec): Dec {
  return subtractDecimal(a, { digits: -b.digits, scale: b.scale })
}

/** 摊薄成本 + 已收现金分红 = 原始投入(摊薄成本可为零或负:分红超过投入时招商也这样显示)。
 *  原始投入须大于 0;任一不可解析返回 null。 */
function addDividend(base: Dec, dividendText: string | null): Dec | null {
  if (dividendText === null) return base
  const dividend = parseDecimal(dividendText)
  return dividend ? addDecimal(base, dividend) : null
}

/** 两个十进制文本数值相等(忽略末尾 0 等写法差异);任一不可解析按不等。 */
function sameDecimalText(a: string, b: string, allowNegative = false): boolean {
  const x = parseDecimal(a, allowNegative)
  const y = parseDecimal(b, allowNegative)
  return !!x && !!y && subtractDecimal(x, y).digits === 0n
}

/** 比较输入与回填值时忽略数值末尾多余的零。 */
function sameEntry(text: string, prefill: string, allowNegative = false): boolean {
  return text.trim() === prefill || sameDecimalText(text, prefill, allowNegative)
}

function decimalDivideToFixed(numeratorText: string, denominatorText: string, places: number): string | null {
  const numerator = parseDecimal(numeratorText)
  const denominator = parseDecimal(denominatorText)
  if (!numerator || !denominator || numerator.digits <= 0n || denominator.digits <= 0n) return null
  const top = numerator.digits * 10n ** BigInt(denominator.scale + places)
  const bottom = denominator.digits * 10n ** BigInt(numerator.scale)
  let q = top / bottom
  const remainder = top % bottom
  // 与 Python Decimal.quantize 默认 ROUND_HALF_EVEN 对齐。
  if (remainder * 2n > bottom || (remainder * 2n === bottom && q % 2n === 1n)) q += 1n
  return formatDecimal({ digits: q, scale: places })
}

/** 分子可为零或负、分母为正的定点除法(摊薄成本价);舍入同 decimalDivideToFixed,按绝对值对称。 */
function signedDivideToFixed(numeratorText: string, denominatorText: string, places: number): string | null {
  const numerator = parseDecimal(numeratorText, true)
  if (!numerator) return null
  if (numerator.digits === 0n) {
    const denominator = parseDecimal(denominatorText)
    return denominator && denominator.digits > 0n ? formatDecimal({ digits: 0n, scale: places }) : null
  }
  const negative = numerator.digits < 0n
  const q = decimalDivideToFixed(formatDecimal({ digits: negative ? -numerator.digits : numerator.digits, scale: numerator.scale }), denominatorText, places)
  return q === null ? null : negative && /[1-9]/.test(q) ? `-${q}` : q
}

/** 份额按后端精度(2 位)取整;非正数或不可解析返回 null。 */
function roundShares(text: string): string | null {
  const parsed = parseDecimal(text)
  if (!parsed) return null
  const rounded = roundDecimal(parsed, 2)
  return rounded.digits > 0n ? formatDecimal(rounded) : null
}

/** 科学计数写法 → 数值相等的普通十进制文本(`1e-7` → `0.0000001`，`1.5e+21` → `1500000000000000000000`)。
 *  只挪小数点、不做任何舍入;不是科学计数写法的原样返回(是否合法由后面的 parseDecimal 判)。 */
export function expandExponent(text: string): string {
  const m = /^([+-]?)(\d+)(?:\.(\d*))?[eE]([+-]?\d+)$/.exec(text)
  if (!m) return text
  const [, sign, whole, fraction = '', exponentText] = m
  const exponent = Number(exponentText)
  if (!Number.isSafeInteger(exponent) || Math.abs(exponent) > 400) return text   // 超出 JS 数字范围的写法不展开
  const digits = whole + fraction
  const point = whole.length + exponent      // 小数点落在 digits 的第几位之后
  const plain = point <= 0 ? `0.${'0'.repeat(-point)}${digits}`
    : point >= digits.length ? digits + '0'.repeat(point - digits.length)
      : `${digits.slice(0, point)}.${digits.slice(point)}`
  return (sign === '-' ? '-' : '') + plain.replace(/^0+(?=\d)/, '')
}

/** 页面数值(JSON number / 十进制串)→ 十进制文本;无效时 null。
 *  接口把很小 / 很大的合法数值按 JSON 数字下发，JS 里的最短写法是科学计数(总成本 0.0000001 → `1e-7`)，这里先展开成
 *  普通写法。v1.15.5(第三轮 Review P2):此前科学计数一律当成读不出，这类持仓的写入前提就成了「总成本读不出」
 *  或「没有持仓」，后端认为原值有效 → 没有任何并发修改也永远 409。 */
function decimalText(v: unknown): string | null {
  if (toNum(v) === null) return null
  const text = expandExponent(String(v).trim())
  return parseDecimal(text) ? text : null
}

/** 按持有金额折算:份额 = 金额 ÷ 最新官方净值(2 位,与后端份额精度一致),成本 = 金额 − 收益。
 *  收益是成本口径(不含持有期分红):分红修正依赖保存后按新份额重建的买入基线,前端不预估、不参与落盘。 */
export function convertHoldingValue(amountText: string, profitText: string, navText: string, dividendText: string | null = null):
  { shares: string; totalCost: string } | { error: string } {
  const amount = parseDecimal(amountText)
  if (!amount || amount.digits <= 0n) return { error: '持有金额需为大于 0 的数字' }
  const profit = parseDecimal(profitText.trim() || '0', true)
  if (!profit) return { error: '持有收益需为数字(亏损填负数)' }
  // 有已收现金分红时，金额 − 收益是摊薄成本(可为零或负),加回分红后的原始投入须大于 0。
  const cost = addDividend(subtractDecimal(amount, profit), dividendText)
  if (!cost) return { error: '已收现金分红需为 ≥ 0 的数字,没有可留空' }
  if (cost.digits <= 0n) {
    return { error: dividendText === null ? '持有金额减去持有收益后的成本需大于 0' : '持有金额 − 持有收益 + 已收现金分红需大于 0' }
  }
  const shares = decimalDivideToFixed(amountText, navText, 2)
  if (!shares || !(Number(shares) > 0)) return { error: '持有金额折算后的份额过小' }
  return { shares, totalCost: formatDecimal(cost) }
}

/** 按成本价折算:份额取 2 位,总成本 = 份额 × 成本价(8 位,与后端总成本真源精度一致)。
 *  dividendText(已收现金分红)非空时成本价是摊薄成本价，可为零或负，总成本 = 份额 × 成本价 + 分红须大于 0。 */
export function convertUnitCost(sharesText: string, unitText: string, dividendText: string | null = null): { shares: string; totalCost: string } | { error: string } {
  const shares = roundShares(sharesText)
  if (!shares) return { error: '持仓份额需为大于 0 的数字' }
  const unit = parseDecimal(unitText, dividendText !== null)
  if (!unit || (dividendText === null && unit.digits <= 0n)) return { error: '成本价需为大于 0 的数字' }
  const sharesDec = parseDecimal(shares)
  const base = sharesDec ? roundDecimal(multiplyDecimal(sharesDec, unit), 8) : null
  const total = base ? addDividend(base, dividendText) : null
  if (!total) return { error: '已收现金分红需为 ≥ 0 的数字,没有可留空' }
  if (total.digits <= 0n) {
    return { error: dividendText === null ? '份额乘成本价后的持仓成本过小' : '份额 × 成本价 + 已收现金分红需大于 0' }
  }
  return { shares, totalCost: formatDecimal(total) }
}

/** 「按天数」上限(约 100 年),远超后端最早可填日期,只防换算溢出。 */
const MAX_HOLDING_DAYS = 36500

/** 要提交的首次买入日期:收起或留空不传(新加入按今天,已有记录沿用原日期)。
 *  v1.6.17:填了天数就必须合法 —— 旧实现对非法值(NaN/负)静默丢弃、按今天建仓,用户填了却被无声忽略。 */
function resolveCreated(open: boolean, mode: 'date' | 'days', date: string, days: string): { created?: string; error?: string } {
  if (!open) return {}
  if (mode === 'date') return { created: date || undefined }
  if (!days.trim()) return {}
  const n = Number(days)
  if (!Number.isInteger(n) || n < 0) return { error: '持有天数需为 ≥ 0 的整数,或留空' }
  // 渲染时也会换算:超出日期可表示范围(toISOString 抛错)先拦下;更早的日期交给后端按下限校验。
  if (n > MAX_HOLDING_DAYS) return { error: `持有天数不能超过 ${MAX_HOLDING_DAYS}` }
  return { created: bjtDateDaysAgo(n) }
}

/** 调整前的持仓:原始精度 + 各填法的回填文本 + 与详情同源的持有收益。 */
interface Current {
  shares: string
  totalCost: string
  /** 已存的已收现金分红(原始精度,未填 null)。 */
  dividend: string | null
  /** 本次持有收益实际计入的分红合计(已存值 + 截至日后官方记录,后端 cash_dividend_counted);
   *  成本价与「金额 + 收益」的收益都按 总成本 − 它(摊薄)回填，改动保存时按它截至今天重存，
   *  截至日后的分红不会在保存后又按记录加一次。 */
  counted: string | null
  /** counted 覆盖到的日期(后端 cash_dividend_counted_date):官方记录已核到的官净日，否则为已存截至日。
   *  自动合并沿用它 —— 写北京今天会把官净日之后才公布的分红排除在外(Review R2 P1)。 */
  countedAsOf: string | null
  /** 已存的截至日。 */
  storedAsOf: string | null
  dividendText: string
  /** 摊薄成本 = 总成本 − 计入的分红合计(未填即总成本),可为零或负。 */
  baseTotal: string
  sharesText: string
  unitText: string
  valueText: string
  profitText: string
  pnl: Num
  /** 持有收益走分红修正:「金额 + 收益」的收益按成本口径回填,标签注明不含分红。 */
  dividendAdjusted: boolean
}

/** 持有收益只在最终金额舍入到分，正负半分均远离零。 */
function holdingProfitText(raw: Dec): string {
  return formatDecimal(roundDecimal(raw, 2, 'halfUp'))
}

function currentHolding(position: Position | null | undefined, navText: string | null, navDate?: string): Current | null {
  const shares = decimalText(position?.shares)
  const totalCost = decimalText(position?.total_cost)
  const sharesDec = shares ? parseDecimal(shares) : null
  const totalDec = totalCost ? parseDecimal(totalCost) : null
  if (!position || !shares || !totalCost || !sharesDec || !totalDec || sharesDec.digits <= 0n || totalDec.digits <= 0n) return null
  const pnl = pnlAmount(position)
  const dividendAdjusted = position.pnl_method === 'dividend_adjusted' && pnl !== null
  const stored = decimalText(position.cash_dividend)
  const dividend = stored && parseDecimal(stored) ? stored : null
  const counted = dividend === null ? null : decimalText(position.cash_dividend_counted) ?? dividend
  const countedAsOf = dividend === null ? null : position.cash_dividend_counted_date ?? position.cash_dividend_date ?? null
  const countedDec = counted ? parseDecimal(counted) : null
  const baseDec = countedDec ? subtractDecimal(totalDec, countedDec) : totalDec
  const baseTotal = formatDecimal(baseDec)
  const navDec = navText ? parseDecimal(navText) : null
  const value = navDec ? multiplyDecimal(sharesDec, navDec) : null
  // 同一官净下优先用后端定点金额。自动分红不参与反算成本，仍按不含分红的价差回填。
  const sameNav = navText && sameDecimalText(navText, decimalText(position.nav) ?? '')
    && (!navDate || !position.official_nav_date || navDate === position.official_nav_date)
  const reportedProfit = sameNav && !dividendAdjusted && typeof pnl === 'string' ? pnl : null
  return {
    shares,
    totalCost,
    dividend,
    counted,
    countedAsOf,
    storedAsOf: dividend === null ? null : position.cash_dividend_date ?? null,
    dividendText: countedDec ? formatDecimal(roundDecimal(countedDec, 2)) : '',
    baseTotal,
    sharesText: formatDecimal(roundDecimal(sharesDec, 2)),
    unitText: signedDivideToFixed(baseTotal, shares, 4) ?? '',
    valueText: value ? formatDecimal(roundDecimal(value, 2)) : '',
    profitText: value ? reportedProfit ?? holdingProfitText(subtractDecimal(value, baseDec)) : '',
    pnl,
    dividendAdjusted,
  }
}

/** 保存后用未舍入的官净市值、分红和目标总成本试算，金额与后端同样只在最后舍入一次。 */
function previewHoldingPnl(target: Target, navText: string, cashText: string) {
  const nav = parseDecimal(navText)
  const shares = parseDecimal(target.shares)
  const cash = parseDecimal(cashText)
  const total = parseDecimal(target.totalCost)
  if (!nav || !shares || !cash || !total || total.digits <= 0n) return null
  const raw = subtractDecimal(addDecimal(multiplyDecimal(shares, nav), cash), total)
  return {
    amount: holdingProfitText(raw),
    rate: Number(formatDecimal(raw)) / Number(target.totalCost) * 100,
  }
}

/** 对照表的一列。当前金额取后端定点值，调整后的金额取精确试算。 */
function holdingView(sharesText: string, totalText: string, dividendText: string | null, navText: string | null,
  pnl: Num, pnlRate: number | null) {
  const shares = Number(sharesText)
  const total = Number(totalText)
  const dividend = dividendText !== null ? Number(dividendText) : null
  const nav = navText ? Number(navText) : null
  return {
    shares: fmtMoney(shares),
    unit: fmtNav((total - (dividend ?? 0)) / shares),
    dividend: dividend !== null ? fmtMoney(dividend) : '—',
    hasDividend: dividend !== null,
    total: fmtMoney(total),
    value: nav !== null ? fmtMoney(shares * nav) : '—',
    profit: signed(pnl),
    rate: fmtPct(pnlRate),
    dir: { profit: dirClass(pnl), rate: pctDir(pnlRate) },
  }
}

export default function SetPositionModal({ code, name, position: livePosition, costReview, create = false, group, officialNav, onClose, onDone }: Props) {
  // a11y(v1.6.28 #10):label↔input 显式关联(htmlFor/id),读屏点 label 聚焦对应输入框。
  const uid = useId()
  // v1.14.2:折算依据只取一次、此后固定 —— 打开弹窗时的完整持仓;打开时正在重建(refresh_pending)则取重建
  // 结束后的第一份;原来没有持仓的行同样固定在「没有持仓」(v1.15.5，见下方 effect)。提交时把依据一并送给后端核对(expected)。
  //   - 首页重建(202)期间上层会把持仓行的份额 / 总成本清成 null;此前弹窗跟着丢掉依据，已输入的值仍能提交，
  //     折算出的总成本漏加已收现金分红。
  //   - 依据不随页面轮询更新:别处买卖 / 定投落账后页面会刷新出新持仓，依据若跟着换，expected 永远与盘上
  //     一致，用户按旧持仓敲的值照样覆盖新持仓。固定之后这类保存由后端 409 拦下，弹窗关闭并刷新页面。
  const livePending = !!livePosition?.refresh_pending
  const [basis, setBasis] = useState<Position | null | undefined>(livePending ? null : livePosition)
  // 与折算依据一起冻结；轮询新增的待核对日期不能被旧弹窗确认。
  const [review] = useState(costReview)
  const [checked, setChecked] = useState(false)
  const [basisPending, setBasisPending] = useState(livePending)
  const position = basis
  const mutual = isMutualFund(code)
  const hasPosition = (toNum(position?.shares) ?? 0) > 0

  // 折算用最新**官方**单位净值(与持有金额的展示口径一致),不用盘中估值。调用方已知时直接用
  // (搜索结果 / 页面数据自带,秒开);否则取净值走势末点 —— 新基金首次取可能要几十秒。
  // 净值文本同样先展开科学计数写法(与 decimalText 同一处理)，后面的折算只认普通十进制文本。
  // 初次添加互认份额时，目录快照只作搜索提示。折算改用核过香港编号与币种的历史末点。
  const knownNav = !(create && mutual) && officialNav && Number(officialNav.nav) > 0
    ? { ...officialNav, nav: expandExponent(String(officialNav.nav).trim()) } : null
  const [official, setOfficial] = useState<{ nav: string; date: string } | null>(knownNav)
  const [navState, setNavState] = useState<'loading' | 'ok' | 'error'>(knownNav ? 'ok' : 'loading')
  const hasKnownNav = !!knownNav
  useEffect(() => {
    if (hasKnownNav) return undefined
    let alive = true
    setNavState('loading')
    api.get<NavHistoryPayload>(`/api/funds/${encodeURIComponent(code)}/nav-history?days=30`)
      .then((payload) => {
        if (!alive) return
        const points = payload?.raw_nav_list ?? payload?.nav_list
        const last = points?.[points.length - 1]
        if (last && Number.isFinite(last.nav) && last.nav > 0 && !((mutual || payload.nav_only) && payload.history_refresh_failed)) {
          setOfficial({ nav: expandExponent(String(last.nav)), date: last.date })
          setNavState('ok')
        } else {
          setNavState('error')
        }
      })
      .catch(() => { if (alive) setNavState('error') })
    return () => { alive = false }
  }, [code, hasKnownNav, mutual])

  // 对照表的持有金额与「金额 + 收益」回填用官方净值;净值没取到时退回持仓行自带的官净。
  const navText = official?.nav ?? decimalText(position?.nav)
  const current = useMemo(() => (hasPosition ? currentHolding(position, navText, official?.date) : null), [hasPosition, position, navText, official?.date])

  // 调整已有持仓默认「份额 + 成本价」(招商银行 App 的填法);新录入默认「金额 + 收益」(用户手里最常见的两个数)。
  const [mode, setMode] = useState<Mode>(hasPosition ? 'unit' : 'value')
  // null = 还没动过,显示回填值;「金额 + 收益」的回填依赖净值,净值异步到达后才有。
  const [sharesInput, setSharesInput] = useState<string | null>(null)
  const [unitInput, setUnitInput] = useState<string | null>(null)
  const [valueInput, setValueInput] = useState<string | null>(null)
  const [profitInput, setProfitInput] = useState<string | null>(null)
  const [dividendInput, setDividendInput] = useState<string | null>(null)
  const sharesText = sharesInput ?? current?.sharesText ?? (hasPosition ? decimalText(position?.shares) ?? '' : '')
  const unitText = unitInput ?? current?.unitText ?? ''
  const valueText = valueInput ?? current?.valueText ?? ''
  const pendingProfit = !!current && current.pnl === null
    && (mutual || position?.holding_pnl_amount === null || position?.pnl_method === 'unavailable')
  const profitText = profitInput ?? (pendingProfit ? '' : current?.profitText ?? '')
  const dividendText = dividendInput ?? current?.dividendText ?? ''
  // 已收现金分红只在录入 / 调整的「份额 + 成本价」里填(新加入的基金走 POST,没有持有期分红)。
  const showDividend = !create && mode === 'unit'
  const [confirmedDay, setConfirmedDay] = useState('')
  const [cashOnly, setCashOnly] = useState(false)
  // 单独核实渠道实收时保持原始投入，调整余额则沿用原有的摊薄成本输入。
  const receiptOnly = mutual && showDividend && !!current && !review && cashOnly

  const [fundName, setFundName] = useState('')
  // 调整时首次买入日期默认收起(不改就沿用原日期);新录入直接展开。
  const [dateOpen, setDateOpen] = useState(!hasPosition)
  const [dateMode, setDateMode] = useState<'date' | 'days'>('date')
  const [date, setDate] = useState('')
  const [days, setDays] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // 清空持仓:归零份额/成本但保留关注(区别于删除基金)。藏在弹窗内作为危险操作,二次确认才执行。
  const [confirmClear, setConfirmClear] = useState(false)
  const [clearing, setClearing] = useState(false)

  useEffect(() => {
    // 重建中不取;依据一旦到位就固定不变，原来没有持仓也一样。v1.15.5(Review P1):此前没有持仓的行一直跟随页面，
    // 编辑期间别处建了持仓、页面轮询到之后，依据换成新持仓，用户按「没有持仓」敲的值照样通过后端核对并覆盖它。
    if (livePending || !basisPending) return
    setBasis(livePosition)
    // 打开时还在重建:依据到位后按真实持仓重选默认填法与日期折叠状态。
    const held = (toNum(livePosition?.shares) ?? 0) > 0
    setMode(held ? 'unit' : 'value')
    setDateOpen(!held)
    setBasisPending(false)
  }, [livePosition, livePending, basisPending])

  const displayName = name || fundName.trim() || code
  // 按持有金额录入要等净值到位才能折算,期间主按钮不可点并说明原因。
  const navPending = mode === 'value' && navState === 'loading'

  /** 当前填法折算出的保存目标;没填完返回 null,填错返回 error。对照表与保存用同一份结果。 */
  const resolved = useMemo((): { target: Target } | { error: string } | null => {
    // 什么都没动(含只改写法):原样保留，包括已存的已收分红与截至日。
    const kept: Target | null = current
      ? { shares: current.shares, totalCost: current.totalCost, dividend: current.dividend, dividendAsOf: current.storedAsOf }
      : null
    // 动了任一项时，已收分红按计入的合计(已存值 + 截至日后官方记录)截至今天重存 ——
    // 回填的摊薄成本 / 收益都已扣掉这部分，仍按旧截至日存会让后端把截至日后的分红再加一次(Review R1 P1)。
    const countedDividend = current?.counted ?? null
    // 自动续算只证明期间无分红，不替用户移动实收确认日。
    const countedAsOf = (mutual ? current?.storedAsOf : current?.countedAsOf) ?? null
    if (mode === 'value') {
      if (!valueText.trim()) return null
      if (pendingProfit && !profitText.trim()) {
        if (current && kept && sameEntry(valueText, current.valueText)) return { target: kept }
        return { error: '持有收益待核对，修改金额时需填写渠道收益或改用份额和成本价' }
      }
      if (current && kept && sameEntry(valueText, current.valueText) && sameEntry(profitText, current.profitText, true)) return { target: kept }
      if (!official) return { error: navState === 'loading' ? '正在获取最新净值，稍候再保存' : '暂取不到最新净值，可改用份额填写' }
      // 「金额 + 收益」不改已收分红:收益按 持有金额 − 摊薄成本 反算，分红计回总成本。
      const result = convertHoldingValue(valueText, profitText, official.nav, countedDividend)
      return 'error' in result ? result : { target: { ...result, dividend: countedDividend, dividendAsOf: countedAsOf } }
    }
    if (!sharesText.trim() || !unitText.trim()) return null
    // 已收现金分红:留空 = 不填(原来填过则清除);与回填值等价时沿用计入合计的原始精度。
    const dividendSame = current ? sameEntry(dividendText, current.dividendText) : !dividendText.trim()
    const renewed = mutual && !!official?.date && confirmedDay === official.date && dividendSame && !!countedDividend
    let dividend: string | null = null
    let dividendAsOf: string | null = null
    if (dividendSame) {
      dividend = countedDividend
      dividendAsOf = renewed ? confirmedDay : countedAsOf
    } else if (dividendText.trim()) {
      if (mutual && !official?.date) return { error: '官方净值日待确认，暂无法核对分红' }
      if (mutual && official) dividendAsOf = official.date
      const parsed = parseDecimal(dividendText)
      if (!parsed) return { error: '已收现金分红需为 ≥ 0 的数字,没有可留空' }
      dividend = formatDecimal(parsed)
    }
    if (receiptOnly && current) {
      if (!official?.date || dividend === null) return { error: '核对收款需要实收合计和官方净值日' }
      if (dividendSame && current.storedAsOf !== official.date && !renewed) {
        return { error: '实收合计未变，核对渠道记录后勾选确认，才会更新核对日' }
      }
      return { target: { shares: current.shares, totalCost: current.totalCost, dividend, dividendAsOf } }
    }
    if (current && kept && sameEntry(unitText, current.unitText, true)) {
      // 成本价没动(含只改写法):按原始单位成本(摊薄成本 ÷ 份额,不取 4 位)换算;份额也没动就是原值。
      const sharesSame = sameEntry(sharesText, current.sharesText)
      if (sharesSame && dividendSame && !renewed) return { target: kept }
      const shares = sharesSame ? current.shares : roundShares(sharesText)
      const sharesDec = shares ? parseDecimal(shares) : null
      const baseDec = parseDecimal(current.baseTotal, true)
      if (!shares || !sharesDec || !baseDec) return { error: '持仓份额需为大于 0 的数字' }
      const baseText = sharesSame ? current.baseTotal
        : signedDivideToFixed(formatDecimal(multiplyDecimal(baseDec, sharesDec)), current.shares, 8)
      const base = baseText !== null ? parseDecimal(baseText, true) : null
      const total = base ? addDividend(base, dividend) : null
      if (!total || total.digits <= 0n) {
        return { error: dividend === null ? '份额乘成本价后的持仓成本过小' : '份额 × 成本价 + 已收现金分红需大于 0' }
      }
      return { target: { shares, totalCost: formatDecimal(total), dividend, dividendAsOf } }
    }
    const result = convertUnitCost(sharesText, unitText, dividend)
    return 'error' in result ? result : { target: { ...result, dividend, dividendAsOf } }
  }, [mode, current, official, navState, sharesText, unitText, valueText, profitText, dividendText, mutual, confirmedDay, pendingProfit, receiptOnly])

  const target = resolved && 'target' in resolved ? resolved.target : null
  const prevDividend = current?.dividend ?? null
  // 金额或截至日任一与已存值不同都要重存(Review R3 P1):把回填的合计改回已存金额时截至日也已推后，
  // 只比金额会丢掉新截至日，后端再按旧截至日把之后的分红加一次。新填的值截至北京今天。
  const dividendChanged = !!target && (target.dividend === null
    ? prevDividend !== null
    : prevDividend === null || !sameDecimalText(target.dividend, prevDividend)
      || (target.dividendAsOf ?? bjtDateDaysAgo(0)) !== current?.storedAsOf)
  const unchanged = !!current && !!target && !dividendChanged
    && sameDecimalText(target.shares, current.shares) && sameDecimalText(target.totalCost, current.totalCost)

  // 按天数换算的日期随北京日期走,渲染与提交各算一次,不缓存。
  const createdPreview = resolveCreated(dateOpen, dateMode, date, days)

  // 已经清仓且当天实际没扣款，也要能核对并恢复后续定投，不能要求造一笔正份额。
  const confirmEmpty = async () => {
    if (!review || !checked || hasPosition || basisPending || submitting) return
    setSubmitting(true)
    try {
      await api.put(`/api/funds/${code}`, { expected: { shares: '0' }, cost_review_revision: review.revision })
      onDone(`✓ 已核对 ${name} 当前无持仓`)
    } catch (e) {
      setError(e instanceof Error ? e.message : '核对失败')
    } finally {
      setSubmitting(false)
    }
  }

  // 调整与清空共用打开时的快照。清空还会删除分红记录，连原先未填写也要核对。
  const expected = useMemo(() => {
    if (!hasPosition) return { shares: '0' }
    const shares = decimalText(position?.shares)
    if (!shares) return null
    return {
      shares, total_cost: current?.totalCost ?? null,
      ...(current?.dividend != null || mutual ? { cash_dividend: current?.dividend ?? null, cash_dividend_date: current?.storedAsOf ?? null } : {}),
    }
  }, [position, current, hasPosition, mutual])
  const submit = useCallback(async () => {
    if (submitting || clearing) return
    if (!expected) { setError('持仓份额无法核对，刷新后再试'); return }
    if (basisPending) { setError('持仓数据更新中，稍候再保存'); return }
    if (review && !checked) { setError('核对实际扣款、份额和成本后再勾选确认。'); return }
    if (!resolved) {
      setError(mode === 'value' ? '请填写持有金额' : '请填写持仓份额和成本价')
      return
    }
    if ('error' in resolved) { setError(resolved.error); return }
    const createdResult = resolveCreated(dateOpen && !receiptOnly, dateMode, date, days)
    if (createdResult.error) { setError(createdResult.error); return }
    const created = createdResult.created
    // 调整时什么都没改:直接关闭,不发请求、不报「已更新」。
    if (unchanged && (!created || receiptOnly) && !review) { onClose(); return }
    const { shares: sharesValue, totalCost: totalCostValue } = resolved.target
    setSubmitting(true)
    setError(null)
    try {
      if (create) {
        await api.post('/api/funds', {
          code, name: (name || fundName.trim()) || undefined,
          shares: sharesValue, total_cost: totalCostValue, created,
        })
        // 建行与分组两阶段:基金已加入后分组失败只提示，不回滚(与原添加流程同口径)。
        let groupFailed = false
        if (group) {
          try { await api.put(`/api/funds/${code}`, { group }) } catch (e) {
            if (e instanceof ApiError && e.status === 401) return
            groupFailed = true
          }
        }
        onDone(groupFailed ? `⚠ 已加入持仓 ${displayName}，但分组设置失败` : `✓ 已加入持仓 ${displayName}`, { groupFailed })
      } else {
        // 已收现金分红只在金额变化时提交:新填的截至今天，自动合并的沿用合计覆盖到的日期;
        // 留空且原来填过 = {} 清除。未变化不传，保留原截至日。
        const { dividend: dividendValue, dividendAsOf } = resolved.target
        const dividendBody = !dividendChanged ? {}
          : { cash_dividend: dividendValue === null ? {} : { amount: dividendValue, date: dividendAsOf ?? bjtDateDaysAgo(0) } }
        const expectedBody = { expected, ...(review ? { cost_review_revision: review.revision } : {}) }
        // 只核对不改数字时，不把显示精度写回持仓。
        await api.put(`/api/funds/${code}`, receiptOnly ? { ...dividendBody, ...expectedBody }
          : unchanged && !created ? expectedBody
          : { shares: sharesValue, total_cost: totalCostValue, created, ...dividendBody, ...expectedBody })
        onDone(`✓ 已更新持仓 ${name}`)
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.message.startsWith(HOLDING_CHANGED_PREFIX)) {
        // 依据已过期:页面数据盘后几分钟才轮询一次，留在弹窗里重试或立刻重开拿到的还是旧数据、只会再 409。
        // 关闭弹窗并让上层刷新页面数据，提示核对后重新调整。
        onDone(`⚠ ${name} 的持仓已在别处变化，页面已刷新，请核对后重新调整`)
      } else if (!(e instanceof ApiError && e.status === 401)) {
        setError(e instanceof Error ? e.message : '保存失败')
      }
    } finally {
      setSubmitting(false)
    }
  }, [code, name, fundName, displayName, create, group, review, checked, mode, resolved, receiptOnly, unchanged, dividendChanged, dateOpen, dateMode, date, days, onClose, onDone, basisPending, expected, submitting, clearing])

  const doClear = useCallback(async () => {
    if (!hasPosition || basisPending || submitting || clearing) return
    if (!expected) { setError('持仓份额无法核对，刷新后再试'); return }
    if (review && !checked) { setError('核对实际扣款、份额和成本后再勾选确认。'); return }
    setClearing(true)
    setError(null)
    try {
      await api.put(`/api/funds/${code}`, {
        shares: '0', total_cost: '0',
        expected: {
          ...expected,
          cash_dividend: decimalText(position?.cash_dividend),
          cash_dividend_date: position?.cash_dividend_date ?? null,
        },
        ...(review ? { cost_review_revision: review.revision } : {}),
      })
      onDone(`✓ 已清空持仓 ${name}`)
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.message.startsWith(HOLDING_CHANGED_PREFIX)) {
        onDone(`⚠ ${name} 的持仓已在别处变化，未清空，正在重新加载`)
      } else if (!(e instanceof ApiError && e.status === 401)) {
        setError(e instanceof Error ? e.message : '清空失败')
      }
    } finally {
      setClearing(false)
    }
  }, [code, name, onDone, expected, position, hasPosition, basisPending, submitting, clearing, review, checked])

  const title = create ? `加入持仓 · ${displayName}` : hasPosition ? `调整持仓 · ${name}` : `录入持仓 · ${name}`
  const before = current
    ? holdingView(current.shares, current.totalCost, current.counted, navText, current.pnl, holdingPnlRate(position ?? undefined))
    : null
  // 新填分红截至今天。自动续接旧合计也会触发 dividendChanged，此时只覆盖原截至日。
  const navDay = official?.date ?? position?.official_nav_date
  const cashCoversNav = dividendChanged && target?.dividend != null
    && (target.dividendAsOf === null || target.dividendAsOf === navDay)
  const stableBasis = !!current && !!target && !mutual && !createdPreview.created && !dividendChanged
    && sameDecimalText(target.shares, current.shares) && position?.pnl_method !== 'unavailable'
    && (!position?.official_nav_date || !official?.date || position.official_nav_date === official.date)
  let cash: string | null = null
  if (cashCoversNav) cash = target.dividend
  else if (stableBasis) {
    const usesDividend = position?.pnl_method === 'dividend_adjusted' || position?.pnl_method === 'recorded_dividend'
    const sameDayReceipt = position?.pnl_method === 'recorded_dividend' && !!navDay && navDay === current.storedAsOf
    cash = usesDividend ? position.holding_pnl_cash_adjustment ?? (sameDayReceipt ? target.dividend : null) : '0'
  }
  const trial = target && navText && cash !== null ? previewHoldingPnl(target, navText, cash) : null
  const afterBase = current && target
    ? (unchanged ? before : holdingView(target.shares, target.totalCost, target.dividend, navText,
      trial?.amount ?? null, trial?.rate ?? null))
    : null
  const recompute = !trial && (!unchanged || !!createdPreview.created || mutual)
  const after = afterBase && recompute ? { ...afterBase, profit: '待重算', rate: '待重算', dir: { profit: 'flat', rate: 'flat' } as const } : afterBase
  const showDividendRows = !!before && (before.hasDividend || !!after?.hasDividend)
  // 末位:这一行按哪个数定涨跌颜色(金额看金额，收益率看显示出来的百分比)。
  const compareRows: [string, string, string | null, ('profit' | 'rate')?][] = before ? [
    ['持仓份额', before.shares, after?.shares ?? null],
    ['成本价', before.unit, after?.unit ?? null],
    ...(showDividendRows ? [['已收分红', before.dividend, after?.dividend ?? null] as [string, string, string | null]] : []),
    [showDividendRows ? '原始投入' : '持仓成本', before.total, after?.total ?? null],
    ['持有金额', before.value, after?.value ?? null],
    ['持有收益', before.profit, after?.profit ?? null, 'profit'],
    ['收益率', before.rate, after?.rate ?? null, 'rate'],
  ] : []
  // 新录入没有对照表,只在填完后给一行折算结果。
  const createPreview = !current && target
    ? mode === 'value' ? `折合 ${fmtMoney(target.shares)} 份 · 持仓成本 ${fmtMoney(target.totalCost)} 元`
      : `持仓成本 ${fmtMoney(target.totalCost)} 元`
    : null
  const pendingBuys = position?.pending_buy_count ?? 0
  const pendingBuyAmount = toNum(position?.pending_buy_amount)
  const pendingSells = position?.pending_sell_count ?? 0
  const mask = useMask()
  const [revealed, setRevealed] = useState(false)
  if (mask && !revealed && !create) {
    return (
      <Modal title={title} onClose={onClose} footer={<>
        <button type="button" className="btn" onClick={onClose}>关闭</button>
        <button type="button" className="btn btn-primary" onClick={() => setRevealed(true)}>仅在本次编辑显示金额</button>
      </>}>
        <p>金额已隐藏。编辑时会显示持仓成本、收益和分红等金额，关闭后恢复隐藏。</p>
        {pendingBuys || pendingSells ? <p>在途买入 {pendingBuys} 笔，待确认卖出 {pendingSells} 笔</p> : null}
      </Modal>
    )
  }

  return (
    <Modal
      title={title}
      onClose={onClose}
      busy={submitting || clearing}
      onSubmit={() => void submit()}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={submitting || clearing}>{create ? '取消' : '关闭编辑'}</button>
          <button type="submit" className="btn btn-primary" onClick={(e) => { e.preventDefault(); void submit() }} disabled={submitting || clearing || navPending || basisPending}>
            {submitting ? '保存中…' : basisPending ? '持仓更新中…' : navPending ? '获取净值中…' : create ? '加入持仓' : '保存'}
          </button>
        </>
      }
    >
      <div className="form-hint muted" data-testid="setpos-nav">
        {navState === 'ok' && official
          ? `最新净值 ${fmtNav(official.nav)} · 净值日 ${official.date.slice(5)}`
          : navState === 'loading' ? '正在获取最新净值…' : '暂取不到最新净值，可用份额填写'}
      </div>
      {review ? <div className="form-hint" role="status">
        {review.retracted?.length ? <p>{review.retracted.join('、')} 的成交净值已撤回。请对照渠道流水核实成交日、净值、份额、卖出收益和剩余成本。保存后恢复记账，原交易流水保留。</p> : null}
        {review.deferred.length ? <p>以下定投暂未记账，保存后不再重复补记这些日期，其他到期日由下次对账继续处理。{review.deferred.join('、')}</p> : null}
        {review.late.length ? <p>{review.late.join('、')} 的买入已计入份额，无需重复添加。核对卖出收益和剩余持仓成本后再保存，历史卖出金额保持原样。</p> : null}
        <label><input type="checkbox" checked={checked} onChange={e => setChecked(e.target.checked)} />
          {review.retracted?.length ? '已逐日核对买卖流水' : '已逐日核对扣款'}，保存后的份额和总成本与渠道一致
        </label>
        {!hasPosition && !basisPending ? (
          <button type="button" className="btn" disabled={!checked || submitting} onClick={() => void confirmEmpty()}>
            核对后仍为零份额，不录入持仓
          </button>
        ) : null}
      </div> : null}
      {basisPending ? (
        <div className="form-hint muted" role="status" data-testid="setpos-basis-pending">持仓数据更新中，更新完成后才能保存</div>
      ) : null}
      {before ? (
        <table className="setpos-compare" data-testid="setpos-compare">
          <thead>
            <tr><td /><th scope="col">当前</th><th scope="col">保存后</th></tr>
          </thead>
          <tbody>
            {compareRows.map(([label, was, will, tone]) => (
              <tr key={label}>
                <th scope="row">{label}</th>
                <td className={tone && before.dir[tone]}>{was}</td>
                <td className={[will !== null && will !== was ? 'chg' : 'same', tone && after ? after.dir[tone] : ''].filter(Boolean).join(' ')}>
                  {will ?? '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {mutual && <div className="form-note">人民币互认基金按官方净值计算市值。填写的持有收益只用于折算成本，实收分红待核对时不计持有收益。</div>}
      {create && !name && !mutual ? (
        <div className="form-row">
          <label className="form-label" htmlFor={`${uid}-name`}>名称(可选)</label>
          <input id={`${uid}-name`} className="input" value={fundName} onChange={(e) => setFundName(e.target.value)} placeholder="留空自动获取" />
        </div>
      ) : null}
      <div className="form-row">
        <div className="seg" role="group" aria-label="填写方式">
          {MODES.map((m) => (
            <button key={m.mode} type="button" className={mode === m.mode ? 'seg-btn on' : 'seg-btn'} aria-pressed={mode === m.mode}
              onClick={() => { setMode(m.mode); setError(null) }}>{m.label}</button>
          ))}
        </div>
      </div>
      {mode === 'value' ? (
        <div className="form-grid">
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-value`}>持有金额(元)</label>
            <input id={`${uid}-value`} className="input" value={valueText} onChange={(e) => setValueInput(e.target.value)} placeholder="如 10000" inputMode="decimal" autoFocus />
          </div>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-profit`}>{pendingProfit ? '渠道持有收益(元，仅用于折算成本)' : current?.dividendAdjusted ? '持有收益(元,不含分红)' : '持有收益(元)'}</label>
            <input id={`${uid}-profit`} className="input" value={profitText} onChange={(e) => setProfitInput(e.target.value)} placeholder={pendingProfit ? '待核对，原金额留空保留原成本' : '亏损填负数,不填按 0'} inputMode="decimal" />
          </div>
        </div>
      ) : (
        <div className="form-grid">
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-shares`}>持仓份额</label>
            <input id={`${uid}-shares`} disabled={receiptOnly} className="input" value={sharesText} onChange={(e) => setSharesInput(e.target.value)} placeholder="如 10000" inputMode="decimal" autoFocus />
          </div>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-unit`}>成本价(元/份)</label>
            <input id={`${uid}-unit`} disabled={receiptOnly} className="input" value={unitText} onChange={(e) => setUnitInput(e.target.value)} placeholder="如 1.2345" inputMode="decimal" />
          </div>
        </div>
      )}
      {showDividend ? (
        <div className="form-row">
          {mutual && current && !review ? <label className="form-label form-label-check">
            <input type="checkbox" checked={cashOnly} onChange={e => setCashOnly(e.target.checked)} />
            只核对分红，保持份额、原始投入和建仓日不变
          </label> : null}
          <label className="form-label" htmlFor={`${uid}-dividend`}>已收现金分红(元)</label>
          <input id={`${uid}-dividend`} className="input" value={dividendText} onChange={(e) => { setDividendInput(e.target.value); setConfirmedDay('') }} placeholder={mutual ? "没有填 0，待核对留空" : "没有可留空"} inputMode="decimal" />
          {mutual ? <>
            <div className="form-note">填写截至{official?.date ?? '官方净值日'}的实收现金分红合计，确认没有分红时填 0。连续核实无分红时会自动续算。已除息未到账时等到账后再核对，金额按税后实际收到的合计填写。{!receiptOnly && '成本价填渠道摊薄成本价。'}</div>
            {position?.mutual_cash?.status === 'receipt_pending' && <div role="alert" className="form-note">
              {position.mutual_cash.last_ex_date} 已除息，实收待核对。尚未到账时保留原核对日，到账后再核对合计。
            </div>}
            {official?.date && current?.dividend != null && current.storedAsOf !== official.date &&
              sameEntry(dividendText, current.dividendText) ? (
                <label className="form-label form-label-check">
                  <input type="checkbox" checked={confirmedDay === official.date}
                    onChange={e => setConfirmedDay(e.target.checked ? official.date : '')} />
                  已核对至 {official.date}，实收分红合计不变
                </label>
              ) : null}
          </> : <div className="form-note">App 分红记录里的现金分红合计(红利再投资不算),截至今天;成本价照 App 的摊薄成本价填</div>}
        </div>
      ) : null}
      {create && createPreview && mask ? (
        <button type="button" className="btn btn-sm" aria-expanded={revealed} onClick={() => setRevealed(v => !v)}>
          {revealed ? '隐藏折算预览' : '仅本次显示折算预览'}
        </button>
      ) : null}
      {createPreview && (!mask || revealed) ? <div className="form-note" data-testid="setpos-preview">{createPreview}</div> : null}
      {pendingBuys > 0 ? (
        <div className="form-note" data-testid="setpos-pending">
          另有 {pendingBuys} 笔买入在途{pendingBuyAmount ? ` ${fmtMoney(pendingBuyAmount)} 元` : ''}，确认后自动加进份额，这里不用算上
        </div>
      ) : null}
      {pendingSells > 0 ? <div className="form-note">{pendingSells} 笔卖出待确认，份额已先扣除</div> : null}
      {!receiptOnly && <div className="form-row">
        <div className="form-label-row">
          {dateOpen
            ? <label className="form-label" htmlFor={`${uid}-date`}>首次买入日期</label>
            : <span className="form-label">首次买入日期</span>}
          {dateOpen ? (
            <div className="seg seg-sm">
              <button type="button" className={dateMode === 'date' ? 'seg-btn on' : 'seg-btn'} onClick={() => setDateMode('date')}>选日期</button>
              <button type="button" className={dateMode === 'days' ? 'seg-btn on' : 'seg-btn'} onClick={() => setDateMode('days')}>按天数</button>
            </div>
          ) : (
            <button type="button" className="btn btn-sm" onClick={() => setDateOpen(true)}>修改</button>
          )}
        </div>
        {dateOpen ? (
          dateMode === 'days' ? (
            <input id={`${uid}-date`} className="input" value={days} onChange={(e) => setDays(e.target.value)} placeholder="持有天数,如 30" inputMode="numeric" />
          ) : (
            <input id={`${uid}-date`} className="input" type="date" value={date} onChange={(e) => setDate(e.target.value)} />
          )
        ) : null}
        <div className="form-note">
          {create ? '留空按今天算'
            : !dateOpen && position?.holding_days != null ? `已持有${position.holding_days_approx ? '约' : ''} ${position.holding_days} 天，不改就沿用`
              : '留空沿用原日期'}
        </div>
      </div>}
      {error ? <div className="form-error" role="alert">{error}</div> : null}
      {!create && hasPosition ? (
        <div className="form-danger">
          {confirmClear ? (
            <div className="form-danger-confirm">
              <span>清空后份额/成本归零(仍保留关注),不可撤销?</span>
              <div className="form-danger-acts">
                <button type="button" className="btn btn-sm" onClick={() => setConfirmClear(false)} disabled={clearing}>取消清空</button>
                <button type="button" className="btn btn-sm btn-danger" onClick={() => void doClear()} disabled={submitting || clearing || basisPending}>{clearing ? '清空中…' : '确认清空'}</button>
              </div>
            </div>
          ) : (
            <button type="button" className="link-danger" onClick={() => setConfirmClear(true)} disabled={submitting}>清空持仓</button>
          )}
        </div>
      ) : null}
    </Modal>
  )
}
