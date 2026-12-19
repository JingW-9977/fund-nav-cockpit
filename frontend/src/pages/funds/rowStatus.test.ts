// v1.9.40 UI-SEMANTICS:行级状态徽标共享投影的契约。
// 守三条:①模型质量与数据披露状态互不污染;②三端(桌面/卡片/移动)同输入同主状态;
// ③只认后端 model_confidence / data_status(v1.12.13 删除老后端回落)。
import { describe, expect, it } from 'vitest'

import type { Position } from '../../api/types'
import { abnormalRowBadge, deriveRowStatus, isDataMissing, isModelLowConfidence } from './rowStatus'

const pos = (o: Partial<Position> = {}): Position => ({
  code: 'X', name: 'X', shares: 100, cost: 1, nav: 1, market_val: 10000, total_cost: 10000,
  pnl_rate: 0, weight_pct: 0, holding_days: 1,
  estimated_daily_pnl_status: 'live_row', official_daily_pnl_status: 'missing',
  data_status: 'live',
  ...o,
} as Position)

describe('isModelLowConfidence:模型质量与数据披露状态互不污染', () => {
  it('新 payload 优先用 model_confidence,不用被 echo 覆盖的裸 confidence', () => {
    // 海外 echo 把 confidence 覆盖成 high,底层模型仍是 low
    expect(isModelLowConfidence({ confidence: 'high', model_confidence: 'low' })).toBe(true)
    // 「官净未披露 / 沿用昨日结算」→ model_confidence=null(不适用),不算模型低可信
    expect(isModelLowConfidence({ adapt_status: 'low_confidence', confidence: 'low', model_confidence: null })).toBe(false)
  })

  it('FOF 波动守门的 model low 不被 adapt exact 盖掉,但 verifying 仍只表示样本成熟度', () => {
    expect(isModelLowConfidence({ adapt_status: 'exact', model_confidence: 'low' })).toBe(true)
    expect(isModelLowConfidence({ adapt_status: 'verifying', model_confidence: 'low' })).toBe(false)
  })

  it('无估值行的自选(model_confidence 缺省)不按裸 confidence / adapt_status 判低可信', () => {
    expect(isModelLowConfidence({ confidence: 'low' })).toBe(false)
    expect(isModelLowConfidence({ adapt_status: 'low_confidence', confidence: 'low' })).toBe(false)
    expect(deriveRowStatus({ confidence: 'low' }, undefined).primary).toBeNull()
  })
})

describe('isDataMissing', () => {
  it('优先信后端 data_status', () => {
    expect(isDataMissing({}, pos({ data_status: 'missing' }))).toBe(true)
    expect(isDataMissing({}, pos({ data_status: 'awaiting_official' }))).toBe(false)
  })

  it('只认 data_status:休市(closed)不算缺数，不从两条 status 反推', () => {
    expect(isDataMissing({}, pos({
      data_status: 'closed', estimated_daily_pnl_status: 'missing',
      official_daily_pnl_status: 'missing', market_closed_today: '美股',
    }))).toBe(false)
    expect(isDataMissing({}, pos({
      data_status: 'live', estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'missing',
    }))).toBe(false)
  })

  it('未持仓自选行与已清仓虚拟行都不算缺数', () => {
    expect(isDataMissing({ est_rate: null }, undefined)).toBe(false)
    expect(isDataMissing({}, pos({ cleared_today: true, data_status: 'missing' } as Partial<Position>))).toBe(false)
  })
})

describe('deriveRowStatus 优先级', () => {
  it('互认扣款待核不能当作已扣款的在途', () => {
    expect(deriveRowStatus({ code: '968998', daily_ready: false, mutual_unchecked_count: 1 }, undefined).primary?.label).toBe('定投待核')
  })
  it('按真实累计契约区分不完整、参考、在途与多场', () => {
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'partial', session_count: 1, includes_inflight: false, reference: false,
    } }, undefined).primary?.kind).toBe('incomplete')
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'complete', session_count: 1, includes_inflight: false, reference: true,
    } }, undefined).primary?.kind).toBe('fx_reference')
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'complete', session_count: 1, includes_inflight: true, reference: false,
    } }, undefined).primary?.kind).toBe('inflight')
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'complete', session_count: 2, includes_inflight: false, reference: false,
    } }, undefined).primary?.kind).toBe('compound')
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'unknown', complete: true, amount_available: true,
      session_count: 1, includes_inflight: false, reference: false,
    } }, undefined).primary?.kind).toBeUndefined()
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'unknown', complete: false, amount_available: false,
      session_count: 2, includes_inflight: true, reference: false,
    } }, undefined).primary?.kind).toBe('incomplete')
    expect(deriveRowStatus({ est_accumulation: {
      completeness: 'complete', session_count: 2, includes_inflight: false, reference: false,
      compound_block: 'source_incompatible',
    } }, undefined).primary?.kind).toBe('incomplete')
  })

  it('缺数 > 模型低可信', () => {
    const st = deriveRowStatus(
      { adapt_status: 'low_confidence', model_confidence: 'low' },
      pos({ data_status: 'missing' }),
    )
    expect(st.primary?.kind).toBe('missing')
    expect(st.all.map((b) => b.kind)).toEqual(['missing', 'low_confidence'])
  })

  it('模型低可信 > 待披露', () => {
    const st = deriveRowStatus({ adapt_status: 'low_confidence', model_confidence: 'low' }, pos({ data_status: 'pending_disclosure' }))
    expect(st.primary?.kind).toBe('low_confidence')
    expect(st.all.map((b) => b.kind)).toEqual(['low_confidence', 'pending_disclosure'])
  })

  it('待披露 > QDII 提醒 > 波动', () => {
    const st = deriveRowStatus(
      { region: 'QDII', anomaly: true, confidence: 'high' },
      pos({ data_status: 'pending_disclosure' }),
    )
    expect(st.all.map((b) => b.kind)).toEqual(['pending_disclosure', 'qdii', 'anomaly'])
    expect(st.primary?.kind).toBe('pending_disclosure')
    // secondary 只补 QDII 归属,不把波动也堆上来
    expect(st.secondary?.kind).toBe('qdii')
  })

  it('校验中只在非低可信时出现,且明说不是质量差', () => {
    const st = deriveRowStatus({ adapt_status: 'verifying' }, pos())
    expect(st.primary?.kind).toBe('verifying')
    expect(st.primary?.tone).toBe('wait')
    expect(st.primary?.label).toBe('模型验证')
    expect(st.primary?.title).toContain('不代表模型质量差')
    expect(st.primary?.title).toContain('历史记录总数不等于当前可用数')
    // 已是模型低可信时不再叠校验中
    expect(deriveRowStatus({ adapt_status: 'low_confidence', model_confidence: 'low' }, pos()).all.map((b) => b.kind))
      .toEqual(['low_confidence'])
  })

  it('官净未披露不产生任何模型质量徽标', () => {
    const st = deriveRowStatus(
      { confidence: 'low', model_confidence: null, model_confidence_reason: null },
      pos({ data_status: 'awaiting_official', estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'stale' }),
    )
    expect(st.all.some((b) => b.kind === 'low_confidence')).toBe(false)
  })

  it('全正常 → 无徽标', () => {
    expect(deriveRowStatus({ region: 'A', confidence: 'high', adapt_status: 'exact' }, pos()).primary).toBeNull()
  })
})

describe('QDII 徽标与主动风险筛选一致', () => {
  it('被动 QDII 只展示归属，主动管理 QDII 才可点击主动风险筛选', () => {
    const passive = deriveRowStatus({ region: 'QDII', confidence: 'high', model_confidence: 'high' }, pos())
    expect(passive.all.find((badge) => badge.kind === 'qdii')?.riskKey).toBeUndefined()
    const active = deriveRowStatus({
      region: 'QDII', active_qdii: true, confidence: 'high', model_confidence: 'high',
      fit_mae: 2, est_source: 'fit',
    }, pos())
    expect(active.all.find((badge) => badge.kind === 'qdii_alpha')?.riskKey).toBe('qdii')
  })

  it('v1.12.17 #13:美股区域同属跨境;指数基金误差再大也只展示归属', () => {
    const kinds = (f: Parameters<typeof deriveRowStatus>[0]) => deriveRowStatus(f, pos()).all.map((b) => b.kind)
    expect(kinds({ region: 'US', confidence: 'high', model_confidence: 'high' })).toEqual(['qdii'])
    expect(kinds({ region: 'US', active_qdii: true, model_confidence: 'high', fit_mae: 2 })).toEqual(['qdii_alpha'])
    expect(kinds({ region: 'US', active_qdii: false, model_confidence: 'high', fit_mae: 2 })).toEqual(['qdii'])
    expect(kinds({ region: 'QDII', active_qdii: false, model_confidence: 'high', fit_mae: 2 })).toEqual(['qdii'])
    // 港股桶含港股通境内基金,不挂 QDII 归属
    expect(kinds({ region: 'HK', model_confidence: 'high' })).toEqual([])
  })
})

describe('三端一致性:同一输入得到同一主状态', () => {
  const cases: { name: string; f: Parameters<typeof deriveRowStatus>[0]; p: Position | undefined; kind: string | null }[] = [
    { name: 'echo 覆盖后的低可信 QDII', f: { region: 'QDII', confidence: 'high', model_confidence: 'low' }, p: pos({ data_status: 'echo_official' }), kind: 'low_confidence' },
    { name: '普通 QDII', f: { region: 'QDII', confidence: 'high', model_confidence: 'high' }, p: pos(), kind: 'qdii' },
    { name: '缺数持仓', f: { confidence: 'medium' }, p: pos({ data_status: 'missing' }), kind: 'missing' },
    { name: '正常 A 股', f: { region: 'A', confidence: 'high' }, p: pos(), kind: null },
  ]
  for (const c of cases) {
    it(c.name, () => {
      // 桌面/卡片走 deriveRowStatus.primary,移动走 abnormalRowBadge —— 同一底座
      const st = deriveRowStatus(c.f, c.p)
      expect(st.primary?.kind ?? null).toBe(c.kind)
      const mobile = abnormalRowBadge(c.f, c.p)
      // 移动端额外规则:普通 QDII / 波动这类中性信息不占位
      if (c.kind === 'qdii' || c.kind === null) expect(mobile).toBeNull()
      else expect(mobile?.kind).toBe(c.kind)
    })
  }
})

describe('v1.10.17 T52:申购在途徽标', () => {
  it('零份额自选行(无 position)按 watchlist 笔数挂「申购在途」', () => {
    const st = deriveRowStatus({ pending_buy_count: 2 }, undefined)
    expect(st.primary?.kind).toBe('pending_buy')
    expect(st.primary?.label).toBe('申购在途')
    expect(st.primary?.tone).toBe('wait')
    expect(st.primary?.title).toContain('2 笔')
    // 移动端「异常」徽标也给它占位:钱在途是用户要看到的状态
    expect(abnormalRowBadge({ pending_buy_count: 2 }, undefined)?.kind).toBe('pending_buy')
  })

  it('持仓行:缺数 / 低可信仍优先于申购在途,QDII 归属退到 secondary', () => {
    const p = pos({ data_status: 'missing', estimated_daily_pnl_status: 'missing' })
    const st = deriveRowStatus({ pending_buy_count: 1, region: 'QDII' }, p)
    expect(st.primary?.kind).toBe('missing')
    expect(st.all.map((b) => b.kind)).toEqual(['missing', 'pending_buy', 'qdii'])
    const ok = deriveRowStatus({ pending_buy_count: 1, region: 'QDII' }, pos())
    expect(ok.primary?.kind).toBe('pending_buy')
    expect(ok.secondary?.kind).toBe('qdii')
  })

  it('无在途:字段缺失或 0 / null 都不挂徽标', () => {
    expect(deriveRowStatus({}, undefined).primary).toBeNull()
    expect(deriveRowStatus({ pending_buy_count: 0 }, undefined).primary).toBeNull()
    expect(deriveRowStatus({ pending_buy_count: null }, undefined).primary).toBeNull()
  })
})
