// 数字/文案格式化。后端金额常规为 JSON number,少数路径为定点字符串(见 api/types.ts Num),这里统一吃 number|string|null。
import type { EstAccumulation, MutualOfficialPending, ValuationFund } from './api/types'
import { bjtDateDaysAgo } from './businessDate'

/** 互认份额操作入口分流。币种与是否可添加由后端核验。 */
export function isMutualFund(code?: string | null) {
  return typeof code === 'string' && /^968[0-9]{3}$/.test(code.trim())
}

/** 后端给互认份额行带的状态标记(普通基金没有)。 */
type MutualFlags = { code?: string | null; nav_only?: boolean; daily_ready?: boolean; official_pending?: MutualOfficialPending | null }

/** 互认份额此刻是否只有单位净值、没有可展示的官方涨跌幅。普通基金恒为 false；缺标记的旧数据按只有单价处理。 */
export function isNavOnly(row?: MutualFlags | null, code?: string | null) {
  return isMutualFund(row?.code ?? code) && row?.nav_only !== false
}

/** 互认份额是否不参与今日预估与入账汇总(只有单价，或参照指数尚未核实)。普通基金恒为 false；
 *  缺标记的旧数据、没有持仓行的持仓都按不参与处理，金额和成本分母因此保持同一批基金。 */
export function isDailyExcluded(row?: MutualFlags | null, code?: string | null) {
  return isMutualFund(row?.code ?? code) && row?.daily_ready !== true
}

/** 互认份额此刻没有可用官方涨跌幅或不出估值的原因(普通基金、一切就绪的份额为 null)。
 *  只读后端行字段 official_pending / nav_only / daily_ready，不自己解析 actual。
 *  涨幅待核排在前面：它说明官方收益本身为什么缺；参照指数待核只是不出估值，官方涨跌幅照常有。 */
export type MutualGap = MutualOfficialPending | 'nav_only' | 'unanchored'

export function mutualGap(row?: MutualFlags | null, code?: string | null): MutualGap | null {
  if (!isMutualFund(row?.code ?? code)) return null
  if (row?.official_pending === 'dividend' || row?.official_pending === 'coverage') return row.official_pending
  if (isNavOnly(row, code)) return 'nav_only'
  if (isDailyExcluded(row, code)) return 'unanchored'
  return null
}

/** 每种原因的短标签(表格、卡片、手机列表)与一句话说明(悬停、详情)。 */
export const MUTUAL_GAP_TEXT: Record<MutualGap, { label: string; detail: string }> = {
  dividend: { label: '分红待核', detail: '两处官方来源在分红上对不上，官方涨跌幅暂不展示，核对一致后补上' },
  coverage: { label: '证据不足', detail: '净值已公布，核对涨跌幅的资料还没取全，取全后补上' },
  nav_only: { label: '只有单位净值', detail: '目前只有单位净值，涨跌幅待核实' },
  unanchored: { label: '参照指数待核', detail: '官方记录完整，参照指数还没核实，暂不做盘中估值' },
}

/** 互认份额此刻涨跌幅位置是否只能放「—」：只有单价，或涨幅待核且没有别的可展示数值。 */
export function mutualRateMissing(row?: (MutualFlags & { est_rate?: unknown }) | null, code?: string | null): boolean {
  if (!isMutualFund(row?.code ?? code)) return false
  return isNavOnly(row, code) || toNum(row?.est_rate) === null
}

/** 名称和日期跟随展示来源；不重新计算或替换收益数值。 */
export function quotePresentation(fund: Pick<ValuationFund, 'est_source' | 'effective_date'>) {
  const source = fund.est_source?.replace('·海外', '') ?? ''
  const official = source === '官方'
  return {
    rateLabel: official ? '官方涨跌幅' : '估值涨跌幅',
    navLabel: official ? '官方净值' : '估值净值',
    shortLabel: official ? '官方' : '估值',
    date: fund.effective_date ? fmtDate(fund.effective_date) : '日期未知',
    official,
  }
}

export function toNum(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null
  const n = typeof v === 'number' ? v : Number(v)
  return Number.isFinite(n) ? n : null
}

/** 按十进制四舍五入(五入远离 0)定 digits 位小数。取数值的最短十进制写法再进位，不受二进制浮点影响:
 *  例如 1.005 按十进制保留两位为 1.01。科学计数写法退回 toFixed。舍入后为 0 时不留负号。 */
export function toFixedHalfUp(n: number, digits: number): string {
  return withoutNegativeZero(roundHalfUp(n, digits))
}

/** 「-0.00」→「0.00」:负号只在舍入后仍有非零数字时保留。 */
function withoutNegativeZero(text: string): string {
  return text.startsWith('-') && !/[1-9]/.test(text) ? text.slice(1) : text
}

/** 舍入后的文本是否该加正号:原值为正，且舍入后不是 0。 */
const plusFor = (n: number, text: string): string => (n > 0 && /[1-9]/.test(text) ? '+' : '')

function roundHalfUp(n: number, digits: number): string {
  const text = String(Math.abs(n))
  if (!/^\d+(\.\d+)?$/.test(text)) return n.toFixed(digits)
  const [whole, frac = ''] = text.split('.')
  const sign = n < 0 ? '-' : ''
  if (frac.length <= digits) return sign + whole + (digits > 0 ? `.${frac.padEnd(digits, '0')}` : '')
  let scaled = BigInt(whole + frac.slice(0, digits))
  if (frac.charCodeAt(digits) >= 53) scaled += 1n   // '5'
  const raw = scaled.toString().padStart(digits + 1, '0')
  return sign + (digits > 0 ? `${raw.slice(0, -digits)}.${raw.slice(-digits)}` : raw)
}

/** 涨跌幅与收益率使用带符号的百分数，按十进制舍入，符号由舍入后的结果决定(±0.004 → 0.00%)。null 显示占位符。 */
export function fmtPct(v: unknown, digits = 2): string {
  const n = toNum(v)
  if (n === null) return '—'
  const text = toFixedHalfUp(n, digits)
  return plusFor(n, text) + text + '%'
}

/** 小数费率文本 → 百分比文本(0.0012 → 0.12%,0.012 → 1.2%)。 */
export function feePercent(rate: string): string {
  return `${Number((Number(rate) * 100).toFixed(4))}%`
}

/** 费率输入框下的换算提示：空时给示例，填了 0~1 的小数时给换算结果，避免把百分数当小数填(0.15 会是 15%)。 */
export function feeRateConversion(rate: string, example: string): string | null {
  const text = rate.trim()
  if (!text) return `按小数填写：${example} = ${feePercent(example)}`
  const n = Number(text)
  return Number.isFinite(n) && n >= 0 && n < 1 ? `按小数填写：${text} = ${feePercent(text)}` : null
}

/** 净值:固定小数位。 */
export function fmtNav(v: unknown, digits = 4): string {
  const n = toNum(v)
  return n === null ? '—' : n.toFixed(digits)
}

/** 普通数值(pp 等)，舍入口径与 fmtPct 一致，舍入后为 0 时不留负号。 */
export function fmtNum(v: unknown, digits = 2): string {
  const n = toNum(v)
  return n === null ? '—' : toFixedHalfUp(n, digits)
}

/** 带符号的普通数值(pp / 误差等):正数加 `+`,负数带 `-`,舍入后为 0 时都不带。
 *  符号口径与 fmtPct 一致,统一散落在各处的 `${v > 0 ? '+' : ''}${fmtNum(v)}`
 *  写法 —— 调用方各自拼自己的单位后缀(" pp"/"%"/""),不在这里附带。 */
export function fmtSignedNum(v: number, digits = 2): string {
  const text = fmtNum(v, digits)
  return plusFor(v, text) + text
}

/** 行情报价的小数位：按报价本身保留(至少 2 位、至多 4 位，去掉末尾 0)。黄金 ETF 等 A 股 ETF 报价有 3 位小数，
 *  固定 2 位会丢精度(v1.13.3 Review final P2)；浮点尾差(如 8.127000000000001)在 4 位内收敛。 */
export function quoteDigits(v: unknown): number {
  const n = toNum(v)
  if (n === null) return 2
  const fraction = n.toFixed(4).replace(/0+$/, '').split('.')[1] ?? ''
  return Math.max(2, fraction.length)
}

/** 行情报价(指数点位 / ETF 价格):千分位 + 按报价精度保留小数(见 quoteDigits)。 */
export function fmtQuote(v: unknown): string {
  const n = toNum(v)
  if (n === null) return '—'
  const digits = quoteDigits(n)
  return n.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

/** 金额(元):千分位 + 固定小数位;null → 占位符。 */
export function fmtMoney(v: unknown, digits = 2): string {
  const n = toNum(v)
  if (n === null) return '—'
  return n.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

/** 涨跌方向类名(中国习惯:涨红跌绿,在 CSS 里映射颜色)。 */
export function dirClass(v: unknown): 'up' | 'down' | 'flat' {
  const n = toNum(v)
  if (n === null || n === 0) return 'flat'
  return n > 0 ? 'up' : 'down'
}

/** 百分比文字旁的涨跌方向:按 fmtPct 显示出来的数判断，显示 0.00% 时为中性，不带涨跌颜色与箭头。 */
export function pctDir(v: unknown, digits = 2): 'up' | 'down' | 'flat' {
  const n = toNum(v)
  return n === null ? 'flat' : dirClass(toFixedHalfUp(n, digits))
}

/** yyyymmdd → yyyy-mm-dd;已带横线或非 8 位数字原样返回。 */
export function fmtDate(s: string | null | undefined): string {
  if (!s) return '—'
  return /^\d{8}$/.test(s) ? `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}` : s
}

/** 紧凑日期 MM-DD(列表/卡片涨幅下的小日期);空 → ''。 */
export function fmtMD(s: string | null | undefined): string {
  if (!s) return ''
  const d = fmtDate(s)
  const m = /^\d{4}-(\d{2})-(\d{2})$/.exec(d)
  return m ? `${m[1]}-${m[2]}` : (d === '—' ? '' : d)
}

/** 海外累计估值优先使用已计入场次的实际截至时间。 */
type StampAccumulation = Pick<EstAccumulation, 'as_of'> | null | undefined
const STAMP_RE = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/
function estimateTimestamp(estTimeRaw?: string | null, accumulation?: StampAccumulation) {
  return STAMP_RE.exec(accumulation?.as_of ?? '') ?? STAMP_RE.exec(estTimeRaw ?? '')
}

/** 详情和去重共用同一日期与分钟；缺少真实时刻时不补造。 */
export function estimateDateTime(estTimeRaw?: string | null, accumulation?: StampAccumulation): string {
  const stamp = estimateTimestamp(estTimeRaw, accumulation)
  return stamp ? `${stamp[1]}-${stamp[2]}-${stamp[3]} ${stamp[4]}:${stamp[5]}` : ''
}

/** 卡片的「更新」省略年份。 */
export function estUpdatedStamp(estTimeRaw?: string | null, accumulation?: StampAccumulation): string {
  return estimateDateTime(estTimeRaw, accumulation).slice(5)
}

/** 手机列表保留北京时间当天的时分，跨日显示日期，避免把历史报价读成今天。 */
export function estStampShort(
  effectiveDate: string | null | undefined,
  estTimeRaw?: string | null,
  accumulation?: StampAccumulation,
): string {
  const stamp = estimateTimestamp(estTimeRaw, accumulation)
  if (!stamp) return fmtMD(effectiveDate)
  const [, year, month, day, hour, minute] = stamp
  return `${year}-${month}-${day}` === bjtDateDaysAgo(0) ? `${hour}:${minute}` : `${month}-${day}`
}

/** 面向用户的估值来源短标签。
 *  后端保留「拟合 / 均值」等稳定内部值；界面优先展示通俗名称，原值留在 title
 *  供排障。monitor.py 的海外口径统一追加「(海外)」，这里一并转成前缀。
 *  「实时 / 实时(降级) / 混合 / 实时拟合」是已退役来源的标签(天天基金盘中估值 2026-07 下线，v1.16.0 起
 *  引擎不再产出)；映射留着，是为了旧的误差历史、旧快照里的记录照常显示成通俗名称。 */
export function srcShort(s: string | null | undefined): string {
  if (!s) return ''
  const overseas = s.endsWith('(海外)')
  const raw = overseas ? s.slice(0, -4) : s
  const plain: Record<string, string> = {
    官方: '官方净值',
    实时: '盘中行情',
    '实时(降级)': '盘中行情（备用）',
    实时拟合: '盘中走势模型',
    拟合: '走势模型',
    混合: '综合模型',
    持仓穿透: '重仓跟踪',
    // v1.9.14 幅度校准中选(rate×β)的 source 变体。★ 键必须是**剥离「(海外)」后缀后**的
    // 裸值 —— 上面 raw 已 slice 掉后缀,写完整原串永远匹配不到,会把内部术语直显给用户。
    '持仓穿透·校准': '重仓跟踪（校准）',
    // v1.9.27 fit 幅度校准中选(est = raw×β)。键同样是剥离「(海外)」后的裸值。
    '拟合·校准': '走势模型（校准）',
    // v1.12.43 可转债三指数展示 canary(中证转债 / 沪深300 / 企债加权,只有境内形态)。
    '拟合·三指数': '走势模型（三指数）',
    // v1.15.2 统一估值系统:展示开关打开的基金,展示值由候选记账台的候选给出(只换展示值)。
    // 键同样是剥离「(海外)」后的裸值;缺映射会把「记账台」这个内部名词直显给用户。
    '记账台·跟踪': '跟踪模型',
    '记账台·组合': '组合模型',
    '记账台·固收': '固收模型',
    // 净值恒定型(摊余成本法货币基金):单位净值不动,展示开关手动锁定后才会出现。
    '记账台·恒定': '净值恒定',
    // v1.10.14 估值列的美股在途盘中值(后端 echo_valuation_override 固定标签)。键同样是
    // 剥离「(海外)」后的裸值,实际唯一形态是「拟合·盘中(海外)」→「海外走势模型（盘中）」。
    '拟合·盘中': '走势模型（盘中）',
    // 海外按净值日分场复利累计(中国长假多场美股 session 累进同一净值日;后端
    // daily_pnl_service 固定标签)。键同样是剥离「(海外)」后的裸值,实际形态是
    // 「拟合·累计(海外)」→「海外累计预估 · 待披露」、「拟合·累计·盘中(海外)」→「海外累计预估 · 在途」。
    '拟合·累计': '累计预估 · 待披露',
    '拟合·累计·盘中': '累计预估 · 在途',
    // v1.10.23 假期 FX 保底分层 L3 参考态(后端 daily_pnl_service 固定标签)。键同样是剥离
    // 「(海外)」后的裸值,实际形态是「拟合·参考(海外)」→「海外参考估值 · 缺汇率」、
    // 「拟合·累计·参考(海外)」→「海外累计参考估值 · 缺汇率」。
    '拟合·参考': '参考估值 · 缺汇率',
    '拟合·累计·参考': '累计参考估值 · 缺汇率',
    均值: '近期官方涨幅均值',
  }
  const label = plain[raw] ?? raw
  return overseas ? `海外${label}` : label
}

const METHOD_LABELS: Record<string, string> = {
  official: '官方净值',
  fit: '走势模型',
  // gsz / hybrid:已退役候选(v1.16.0)，只为旧记录保留中文名。
  gsz: '盘中行情',
  hybrid: '综合模型',
  holding_top10: '重仓跟踪',
  // v1.15.2:记账台候选接管展示时,候选明细里列出它(method = 候选名)。缺映射会把内部代号直显给用户。
  lab_track_unit: '跟踪模型（系数 1）',
  lab_track_beta: '跟踪模型',
  lab_combo_core: '组合模型',
  lab_combo_ext: '组合模型（扩展池）',
  lab_fi_median: '固收模型',
  lab_fi_mean: '固收模型（均值）',
  lab_fi_few: '固收模型（少因子）',
  lab_constant: '净值恒定',
  lab_ov_track_unit: '海外跟踪模型（系数 1）',
  lab_ov_track_beta: '海外跟踪模型',
  lab_ov_combo_core: '海外组合模型',
  lab_ov_combo_ext: '海外组合模型（扩展池）',
  bond: '债券',
  fallback: '兜底',
}

/** 候选源内部标识 → 中文标签。 */
export function methodLabel(method: string): string {
  return METHOD_LABELS[method] ?? method
}

const CONFIDENCE_LABELS: Record<string, string> = {
  high: '高',
  medium: '中',
  low: '低',
}

export function confidenceLabel(c: string | null | undefined): string {
  if (!c) return '—'
  return CONFIDENCE_LABELS[c] ?? c
}

// v1.7.5 #9:band(估值不确定区间半宽)来源中文标签。_cold_start 后缀 = 盘后样本<5 时冷启动
// 放宽(×1.5),让详情抽屉「±0.6 · 拟合误差·冷启动放宽」不与「拟合 MAE」行(0.4)数值脱节(codex P3)。
const BAND_SOURCE_LABELS: Record<string, string> = {
  error_history_std: '历史误差波动',            // v1.9.3 前旧值,兼容 intraday_carry/缓存残留
  error_history_resid: '校正后历史误差',   // v1.9.3 #4:sqrt(std² + 未修正偏差²)
  winner_errors_resid: '入选模型历史误差',   // selector 中选源的共同日期证据窗
  // v1.9.13 #2:FOF 类基金 robust 口径(MAD/median 抗单日尾部误差)
  error_history_resid_robust: '校正后历史误差（抗异常值）',
  winner_errors_resid_robust: '入选模型历史误差（抗异常值）',
  fit_mae: '走势模型平均误差',
  fit_mae_cold_start: '走势模型平均误差（样本少，区间放宽）',
  // v1.9.27:fit 幅度校准生效时 band 走校准残差序列。缺这两条会把内部标识直显给用户，
  // 且是当前白名单就能触发的路径（不是理论分支）。冷启动后缀同样要覆盖。
  fit_amp_resid: '校准后模型误差',
  fit_amp_resid_robust: '校准后模型误差（抗异常值）',
  fit_amp_resid_cold_start: '校准后模型误差（样本少，区间放宽）',
  fit_amp_resid_robust_cold_start: '校准后模型误差（抗异常值，区间放宽）',
  // v1.12.43:三指数展示时 band 只走它自己的展示误差序列，后缀组合与 fit_amp_resid 同形。
  convertible_mix_resid: '三指数模型历史误差',
  convertible_mix_resid_robust: '三指数模型历史误差（抗异常值）',
  convertible_mix_resid_cold_start: '三指数模型历史误差（样本少，区间放宽）',
  convertible_mix_resid_robust_cold_start: '三指数模型历史误差（抗异常值，区间放宽）',
  // v1.15.2:记账台候选接管展示时 band 只走它自己的展示误差序列，后缀组合与上面同形。
  champion_resid: '所用模型历史误差',
  champion_resid_robust: '所用模型历史误差（抗异常值）',
  champion_resid_cold_start: '所用模型历史误差（样本少，区间放宽）',
  champion_resid_robust_cold_start: '所用模型历史误差（抗异常值，区间放宽）',
}

export function bandSourceLabel(s: string | null | undefined): string {
  if (!s) return '—'
  return BAND_SOURCE_LABELS[s] ?? s
}

const ANCHOR_SOURCE_LABELS: Record<string, string> = {
  manual: '手动指定',
  f10: 'F10 跟踪标的',
  f10_benchmark: 'F10 业绩基准',
  keyword: '名称关键字',
  default: '沪深300兜底',
  none: '固收(无需锚)',
}

export function anchorSourceLabel(s: string | null | undefined): string {
  if (!s) return '—'
  return ANCHOR_SOURCE_LABELS[s] ?? s
}

// v1.12.17 #13:跨境(QDII)属性 = 后端 region 为 US 或 QDII(与 core/valuation/regions.QDII_REGIONS
// 同值)。US 只是纳指 / 标普等美股基金的市场归属,产品同样是 QDII;港股桶含港股通境内基金,不算。
export function isQdiiRegion(region: string | null | undefined): boolean {
  return region === 'US' || region === 'QDII'
}

// v1.3.0:QDII alpha 风险判定 —— 不是所有 QDII 都同等不可信。普通 QDII(被动指数 + 误差小
// + 候选一致)只显示一个 QDII 标签即可;只在 *实测* 不可信的子集触发显式警告文案,避免
// "区域=QDII 就一律警告"的过度风控让标签疲劳。
// v1.12.17 #13:只对主动管理型跨境基金判定 —— 后端 active_qdii(US / QDII 区域且名称不是指数 /
// ETF / 联接等被动产品,与持仓收益置信度的「QDII Alpha 风险」同一判据);指数基金估值偏差大
// 由模型可信度提示,不标「主动管理型」。触发条件(任一):
//   1. fit_mae > 0.5pp      —— 长期拟合误差大,模型本身就不准
//   2. est_rate_band > 0.8pp —— 当日不确定性半宽大,估值散
//   3. confidence === 'low' —— 后端综合置信度低
//   4. 候选 max-min > 1pp   —— 各候选源对当日涨跌看法分歧大(主动管理 alpha 信号)
// v1.9.6 codex R3-#4:原「anomaly === true」条件删除 —— anomaly 是跨日行情波动提示
// (P2-3 拆义),既非 alpha 信号也非模型质量;MAE/band/confidence/候选分歧全健康的普通
// QDII 不该因一次行情反转被标「主动管理型,估值仅供参考」。v1.10.17(T45):anomaly 入参已移除 ——
// 它自 v1.9.6 起就不参与判定,类型上留着只会让人误以为波动仍是 alpha 信号。
// 输入只取 ValuationFund 的子集,便于 utility test。
// v1.9.27:fit 幅度校准生效时,条件 1 的 MAE 换**校准口径**残差 —— raw fit_mae 度量的是
// 未校准模型,拿它判一个已按 β 缩幅的展示值会长期误报。替代双门槛:est_source 确为
// 「拟合·校准」**且** fit_amp_mae 非 null(后端只在 fit_amp_n 达门槛时才给值);任一
// 不满足就保守沿用 raw。与后端 daily_pnl_service 的同款判定保持单一口径。
export function isQdiiAlphaRisk(fund: {
  active_qdii?: boolean | null
  fit_mae?: unknown
  fit_amp_mae?: unknown
  est_source?: string | null
  est_rate_band?: unknown
  confidence?: string | null
  candidates?: { rate?: unknown }[] | null
}): boolean {
  if (fund.active_qdii !== true) return false
  if (fund.confidence === 'low') return true
  const ampMae = toNum(fund.fit_amp_mae)
  const calibrated = (fund.est_source ?? '').startsWith('拟合·校准') && ampMae !== null
  const mae = calibrated ? ampMae : toNum(fund.fit_mae)
  if (mae !== null && mae > 0.5) return true
  const band = toNum(fund.est_rate_band)
  if (band !== null && band > 0.8) return true
  const rates: number[] = []
  for (const c of fund.candidates ?? []) {
    const r = toNum(c?.rate)
    if (r !== null) rates.push(r)
  }
  if (rates.length >= 2) {
    if (Math.max(...rates) - Math.min(...rates) > 1.0) return true
  }
  return false
}
