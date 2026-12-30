import { describe, expect, it } from 'vitest'
import { accumulationScopeLabel, describeAccumulation } from './accumulation'
import type { EstAccumulation } from './api/types'

const base = (over: Partial<EstAccumulation> = {}): EstAccumulation => ({
  target_nav_date: '2026-10-08', cutoff_session: '2026-10-02', includes_inflight: true,
  inflight_session: '2026-10-02', session_count: 2, inflight_count: 1,
  sessions: ['2026-10-01', '2026-10-02'], session_range: ['2026-10-01', '2026-10-02'],
  expected_count: 2, missing_sessions: [], completeness: 'complete', completeness_reason: 'ok',
  issues: [], as_of: '2026-10-02 23:30', quote_as_of: '2026-10-02 11:30', value_kind: 'compound',
  compound_block: null, formula_versions: ['fit_fx_nav_v3'], legacy_slot: false, session_aware: true,
  base_kind: 'estimated_chain', base_nav: '1.10', base_nav_date: '2026-09-30',
  official_nav_date: '2026-09-29', base_reason: 'ok',
  chain: [{ nav_date: '2026-09-30', growth: '1.1', kind: 'single' }],
  estimated_nav: '1.1332', amount_available: true, state: 'inflight_same_nav', complete: true,
  ...over,
})

describe('describeAccumulation', () => {
  it('非场次感知 / 缺明细 → null', () => {
    expect(describeAccumulation(null)).toBeNull()
    expect(describeAccumulation(base({ session_aware: false }))).toBeNull()
  })
  it('长假两场含在途:区间 / 场次 / 截至 / 起点串接', () => {
    const t = describeAccumulation(base())!
    expect(t.show).toBe(true)
    expect(t.range).toBe('累计区间 10-01 ~ 10-02 · 包含 2 场，其中 1 场盘中 · 截至 23:30')
    expect(t.completeness).toBe('场次完整（应有 2 场）')
    expect(t.completenessLevel).toBe('ok')
    expect(t.base).toBe('起点净值 1.10（由 09-29 官净串接 1 个未确认净值日推算，官方披露后自动校准）')
  })
  it('常规单场、起点官净 → 不展示', () => {
    const t = describeAccumulation(base({
      includes_inflight: false, inflight_count: 0, session_count: 1, expected_count: 1,
      sessions: ['2026-09-11'], session_range: ['2026-09-11', '2026-09-11'], value_kind: 'single',
      base_kind: 'official', base_nav: '1.81', official_nav_date: '2026-09-10', chain: [],
    }))!
    expect(t.show).toBe(false)
    expect(t.range).toBe('累计区间 09-11 · 包含 1 场 · 截至 23:30')
    expect(t.base).toBe('起点净值 1.81（09-10 官方净值）')
  })
  it('缺中间场:明确列出缺失,金额不格式化', () => {
    const t = describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'missing_sessions', missing_sessions: ['2026-10-02'],
      includes_inflight: false, inflight_count: 0, sessions: ['2026-10-01', '2026-10-05'],
      session_range: ['2026-10-01', '2026-10-05'], expected_count: 3, estimated_nav: null,
      amount_available: false, base_kind: 'unavailable', base_nav: null,
    }))!
    expect(t.show).toBe(true)
    expect(t.completeness).toBe('数据不完整：缺少 1 场（10-02）')
    expect(t.completenessLevel).toBe('warn')
    expect(t.base).toBe('起点净值链缺失：估算净值与预估金额暂缺，不套用最新官净')
  })
  it('不完整时「已记录部分」只在明细给出', () => {
    const t = describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'missing_sessions', missing_sessions: ['2026-10-02'],
      partial_rate: 1.202, complete: false, amount_available: false, estimated_nav: null,
    }))!
    expect(t.completeness).toBe('数据不完整：缺少 1 场（10-02）；已记录部分 +1.20%（仅供参考，不进主估值）')
  })
  it.each(['unknown', 'partial'] as const)('汇率场次冲突 %s 说明原因且不展示错价', (completeness) => {
    const detail = describeAccumulation(base({
      completeness, completeness_reason: 'fx_session_mismatch', complete: false,
      partial_rate: 1.2, amount_available: false, estimated_nav: null,
    }))!
    expect(detail.completeness).toBe('汇率报价与交易场次不符，暂不展示估值')
    expect(detail.completenessLevel).toBe('warn')
  })
  it('缺少一场且只有盘中行情时说明缺失原因', () => {
    const detail = describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'missing_sessions', missing_sessions: ['2026-10-02'],
      issues: [['2026-10-02', 'final_quote_missing']], complete: false,
    }))!
    expect(detail.completeness).toContain('上一场只有盘中样本')
  })
  it('上一场只剩盘中样本 → 收盘最终行情未到', () => {
    const t = describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'final_quote_missing', missing_sessions: [],
      issues: [['2026-10-02', 'final_quote_missing']],
    }))!
    expect(t.completeness).toBe('数据不完整：上一场只有盘中样本，收盘最终行情未到')
  })
  it.each([
    ['unexpected_session', '记录里有不属于这个净值日的场次'],
    ['mapping_mismatch', '有场次记录对应的净值日与现行规则不符'],
    ['mode_mismatch', '有场次记录的净值日口径与当前设置不同'],
    ['fx_fallback_disabled', '缺少可用汇率，保底估值已关闭'],
    ['brand_new_reason', '场次记录异常，暂不展示完整估值'],
    ['constructor', '场次记录异常，暂不展示完整估值'],
    ['', '场次记录异常，暂不展示完整估值'],
  ])('不完整原因 %s 用中文说明', (reason, text) => {
    expect(describeAccumulation(base({ completeness: 'partial', completeness_reason: reason }))!.completeness)
      .toBe(`数据不完整：${text}`)
  })
  it('已记录部分的符号按舍入后的结果', () => {
    const text = (partial_rate: number) => describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'mapping_mismatch', complete: false, partial_rate,
    }))!.completeness
    expect(text(-0.004)).toContain('已记录部分 0.00%')
    expect(text(0)).toContain('已记录部分 0.00%')
    expect(text(-0.25)).toContain('已记录部分 -0.25%')
  })
  it('旧槽 / 日历未覆盖 → 待确认措辞', () => {
    expect(describeAccumulation(base({ completeness: 'unknown', completeness_reason: 'legacy_slot' }))!.completeness)
      .toBe('场次完整性待确认（升级前的单场记录）')
    expect(describeAccumulation(base({ completeness: 'unknown', completeness_reason: 'calendar_uncovered:2028' }))!.completeness)
      .toBe('场次完整性待确认（交易所日历未覆盖）')
    expect(describeAccumulation(base({ completeness: 'unknown', completeness_reason: 'calendar_uncovered:CN' }))!.completeness)
      .toBe('场次完整性待确认（中国交易日历未覆盖，净值日归属待确认）')
    expect(describeAccumulation(base({ completeness: 'unknown', completeness_reason: 'invalid_session_records' }))!.completeness)
      .toBe('场次完整性待确认（场次记录损坏或版本不兼容）')
  })
  it('来源不可复利 → 追加说明', () => {
    const t = describeAccumulation(base({ compound_block: 'source_incompatible:2026-10-02' }))!
    expect(t.completeness.endsWith('；来源不可复利，未累计')).toBe(true)
    expect(t.completenessLevel).toBe('warn')
  })
})

// v1.10.23 假期 FX 保底分层:参考态文案(设计稿 §7)
describe('describeAccumulation — 缺汇率参考态', () => {
  it('参考态给出缺 FX 场数与汇率不变假设,且强制展示', () => {
    const t = describeAccumulation(base({
      reference: true, fx_unknown_sessions: ['2026-10-01', '2026-10-02'],
      fx_recovered: false, fx_growth: null,
      fx_modes: { '2026-10-01': 'neutral_reference', '2026-10-02': 'neutral_reference' },
    }))!
    expect(t.show).toBe(true)
    expect(t.fx).toBe('缺汇率：2 场按汇率不变假设估算（低可信，不进学习样本）')
  })
  it('已整段补算时追加说明', () => {
    const t = describeAccumulation(base({
      reference: true, fx_unknown_sessions: ['2026-10-01'], fx_recovered: true,
      fx_growth: '1.01',
    }))!
    expect(t.fx).toBe('缺汇率：1 场按汇率不变假设估算（低可信，不进学习样本）；已按假期前后汇率整段补算')
  })
  it('常规单场 + 参考态 → 仍强制展示(不能被 show=false 藏起来)', () => {
    const t = describeAccumulation(base({
      includes_inflight: false, inflight_count: 0, session_count: 1, expected_count: 1,
      sessions: ['2026-09-11'], session_range: ['2026-09-11', '2026-09-11'], value_kind: 'single',
      base_kind: 'official', base_nav: '1.81', official_nav_date: '2026-09-10', chain: [],
      reference: true, fx_unknown_sessions: ['2026-09-11'],
    }))!
    expect(t.show).toBe(true)
    expect(t.fx).toContain('按汇率不变假设估算')
  })
  // R4 P1 consumer-side:后端在 FC_FX_FALLBACK=0 时把被拒记录的 partial_rate 置 null,
  // 前端这一支就必须彻底不渲染「已记录部分」——否则开关关了、数还在页面上。
  it('partial_rate 为 null 时不渲染「已记录部分」(关闭开关的读侧契约)', () => {
    const t = describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'missing_sessions', complete: false,
      session_count: 0, sessions: [], session_range: null, missing_sessions: [],
      issues: [['2026-10-01', 'fx_fallback_disabled']], partial_rate: null,
      includes_inflight: false, inflight_count: 0,
    }))!
    expect(t.completeness).not.toContain('已记录部分')
    expect(t.completenessLevel).toBe('warn')
  })
  it('partial_rate 有值时仍照常渲染(其它不完整原因不受影响)', () => {
    const t = describeAccumulation(base({
      completeness: 'partial', completeness_reason: 'missing_sessions', complete: false,
      missing_sessions: ['2026-10-05'], partial_rate: 1.23,
    }))!
    expect(t.completeness).toContain('已记录部分 +1.23%')
  })
  it('老后端无新字段 → fx 为 null,其余逐位不变', () => {
    const t = describeAccumulation(base())!
    expect(t.fx).toBeNull()
    expect(t.show).toBe(true)
  })
})

describe('accumulationScopeLabel 两段累计说明归属前缀', () => {
  // 零点前:当日收益预览只累计到已收盘场(5 场),头部估值含盘中场(6 场,其中 1 场盘中)
  const previewBeforeMidnight = base({
    includes_inflight: false, inflight_session: null, session_count: 5, inflight_count: 0,
    expected_count: 5, state: 'closed',
  })
  const estBeforeMidnight = base({
    session_count: 6, inflight_count: 1, expected_count: 6, state: 'inflight_same_nav',
  })
  it('零点前两段前缀不同:当日收益（已收盘场）/ 当前估值（含盘中场）', () => {
    expect(accumulationScopeLabel(previewBeforeMidnight, 'pnl')).toBe('当日收益（已收盘场）')
    expect(accumulationScopeLabel(estBeforeMidnight, 'valuation')).toBe('当前估值（含盘中场）')
  })
  it('零点后两者同源含在途:前缀随状态变为「含在途」', () => {
    const after = base({
      session_count: 6, inflight_count: 1, expected_count: 6, state: 'inflight_after_midnight',
    })
    expect(accumulationScopeLabel(after, 'pnl')).toBe('当日收益（含在途）')
    expect(accumulationScopeLabel(after, 'valuation')).toBe('当前估值（含在途）')
  })
  it('盘中场数为 0 时不写「含盘中场」', () => {
    expect(accumulationScopeLabel(previewBeforeMidnight, 'valuation')).toBe('当前估值（已收盘场）')
  })
  it('尚无已记录场次 → 只写归属名', () => {
    expect(accumulationScopeLabel(base({
      session_count: 0, inflight_count: 0, includes_inflight: false, sessions: [], session_range: null,
      completeness: 'partial', completeness_reason: 'missing_sessions',
    }), 'valuation')).toBe('当前估值')
  })
  it('非累计行(缺明细 / 非场次感知 / 常规单场)→ null,调用方文案不变', () => {
    expect(accumulationScopeLabel(null, 'pnl')).toBeNull()
    expect(accumulationScopeLabel(undefined, 'valuation')).toBeNull()
    expect(accumulationScopeLabel(base({ session_aware: false }), 'valuation')).toBeNull()
    expect(accumulationScopeLabel(base({
      includes_inflight: false, inflight_count: 0, session_count: 1, expected_count: 1,
      sessions: ['2026-09-11'], session_range: ['2026-09-11', '2026-09-11'], value_kind: 'single',
      base_kind: 'official', base_nav: '1.81', official_nav_date: '2026-09-10', chain: [],
    }), 'pnl')).toBeNull()
  })
})
