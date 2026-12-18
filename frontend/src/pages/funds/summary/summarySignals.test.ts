import { describe, expect, it } from 'vitest'
import type { Position } from '../../../api/types'
import type { FundsRow } from '../types'
import { deriveSummaryDataStatus } from './summarySignals'

// 后端估值行里 adapt_status=low_confidence 与 model_confidence=low 成对出现;前端只认后者。
const row = (code: string, adaptStatus?: string): FundsRow => ({
  code,
  adapt_status: adaptStatus,
  model_confidence: adaptStatus === 'low_confidence' ? 'low' : 'high',
} as FundsRow)

const pos = (code: string, over: Partial<Position> = {}): Position => ({
  code,
  ...over,
} as Position)

describe('deriveSummaryDataStatus', () => {
  it('待更新包含低可信持仓，总数按基金去重', () => {
    const rows = [
      row('LOW_STALE', 'low_confidence'),
      row('MISSING'),
      row('WAITING'),
      row('OK'),
    ]
    const positions = {
      LOW_STALE: pos('LOW_STALE', { official_daily_pnl_status: 'stale' }),
      MISSING: pos('MISSING', {
        estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'missing', data_status: 'missing',
      }),
      WAITING: pos('WAITING', { official_daily_pnl_status: 'stale' }),
      OK: pos('OK', { official_daily_pnl_status: 'confirmed_today' }),
    }
    expect(deriveSummaryDataStatus(rows, positions)).toEqual({
      lowConfidence: 1,
      missing: 1,
      waitingUpdate: 2,
      total: 3,
    })
  })

  // v1.9.40 UI-SEMANTICS:优先级从「低可信优先」改成「缺数优先」——
  // 两端都没有数是「现在读不到真实情况」,比「读得到但不够准」更该先处理。
  it('同一只既缺数又低可信时,只计入缺数', () => {
    const rows = [row('BOTH', 'low_confidence')]
    const positions = {
      BOTH: pos('BOTH', {
        estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'missing', data_status: 'missing',
      }),
    }
    expect(deriveSummaryDataStatus(rows, positions)).toEqual({
      lowConfidence: 0, missing: 1, waitingUpdate: 0, total: 1,
    })
  })

  it('「官净未披露」不进低可信档 —— model_confidence 为 null 表示不适用', () => {
    const rows = [{ code: 'STALE', confidence: 'low', model_confidence: null } as unknown as FundsRow]
    const positions = { STALE: pos('STALE', { official_daily_pnl_status: 'stale', estimated_daily_pnl_status: 'locked_intraday' }) }
    expect(deriveSummaryDataStatus(rows, positions)).toEqual({
      lowConfidence: 0, missing: 0, waitingUpdate: 1, total: 1,
    })
  })

  it('后端 data_status 是缺数真源,优先于两条旧 status 的组合判断', () => {
    const rows = [row('DS')]
    const positions = { DS: pos('DS', { data_status: 'missing', official_daily_pnl_status: 'stale' }) }
    expect(deriveSummaryDataStatus(rows, positions)).toEqual({
      lowConfidence: 0, missing: 1, waitingUpdate: 1, total: 1,
    })
  })

  it('排除自选与 cleared_today；verifying 不算低可信', () => {
    const rows = [row('WATCH', 'low_confidence'), row('CLEARED', 'low_confidence'), row('VERIFY', 'verifying')]
    const positions = {
      CLEARED: pos('CLEARED', { cleared_today: true }),
      VERIFY: pos('VERIFY'),
    }
    expect(deriveSummaryDataStatus(rows, positions)).toEqual({
      lowConfidence: 0,
      missing: 0,
      waitingUpdate: 0,
      total: 0,
    })
  })

  it('防御重复 code：后出现的低优先级行不会覆盖既有低可信状态', () => {
    const rows = [row('DUP', 'low_confidence'), row('DUP')]
    const positions = { DUP: pos('DUP', { official_daily_pnl_status: 'stale' }) }
    expect(deriveSummaryDataStatus(rows, positions)).toEqual({
      lowConfidence: 1,
      missing: 0,
      waitingUpdate: 1,
      total: 1,
    })
  })
})

it('互认基金的旧等待与缺失字段不影响头条状态', () => {
  const code = '968998'
  const status = deriveSummaryDataStatus([row(code)], { [code]: pos(code, {
    data_status: 'missing', official_daily_pnl_status: 'stale',
  }) })
  expect(status).toMatchObject({ missing: 0, waitingUpdate: 0, total: 0 })
})
