/** @vitest-environment jsdom */
// 估值误差区只保留用户可判断的信息：来源、可信度、近期误差、风险与海外累计状态。

import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Candidate, ValuationFund } from '../../api/types'

import EstimateDecisionSection from './EstimateDecisionSection'

const useErrorHistoryMock = vi.fn()
vi.mock('../../pages/funds/useErrorHistory', () => ({
  useErrorHistory: (...args: unknown[]) => useErrorHistoryMock(...args),
}))

const baseFund: ValuationFund = {
  code: '000001',
  name: '测试基金',
  effective_date: '2026-05-27',
  est_rate: 1.2,
  est_nav: 1.1,
  est_source: '拟合',
  est_rate_raw: 1.3,
  error_offset: -0.1,
  fit_amp_beta: 0.9,
  fit_amp_mae: 0.12,
  fit_amp_n: 10,
  error_history_n: 20,
  fit_mae: 0.3,
  est_rate_band: 0.5,
  est_rate_band_source: 'P50',
  est_rate_band_n: 18,
  est_rate_low: 0.7,
  est_rate_high: 1.7,
  fx_adjustment_pp: null,
  fx_pair: null,
  region: 'A',
  is_today_real: true,
  est_time: '12:30',
  anomaly: false,
  confidence: 'medium',
  confidence_reason: null,
  candidates: [],
  actual: null,
  accuracy: {
    sample_count: 20,
    last_error: 0.15,
    mae_recent_5: 0.25,
    bias_recent_5: 0.3,
    worst_recent: 1,
  },
}

describe('EstimateDecisionSection', () => {
  beforeEach(() => {
    useErrorHistoryMock.mockReset()
    useErrorHistoryMock.mockReturnValue({
      data: null,
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })
  })
  afterEach(cleanup)

  it('估值时间只展示真实时刻，官方回显不带模型更新时间', () => {
    const fund = { ...baseFund, est_time: '2026-05-27 14:30' }
    const { rerender } = render(<EstimateDecisionSection fund={fund} refreshVersion={0} />)
    expect(screen.getByText('2026-05-27 14:30')).toBeTruthy()
    rerender(<EstimateDecisionSection fund={fund} refreshVersion={0} visiblePnlTime="2026-05-27T14:30:40" />)
    expect(screen.queryByText('估值时间')).toBeNull()
    // 不同年份也属于不同的行情和收益估算时点。
    rerender(<EstimateDecisionSection fund={fund} refreshVersion={0} visiblePnlTime="2025-05-27 14:30" />)
    expect(screen.getByText('行情估值时间')).toBeTruthy()
    expect(screen.getByText('2026-05-27 14:30')).toBeTruthy()
    rerender(<EstimateDecisionSection fund={{ ...fund, est_time: '2026-05-27' }} refreshVersion={0} />)
    expect(screen.queryByText('估值时间')).toBeNull()
    rerender(<EstimateDecisionSection fund={{ ...fund, est_source: '官方·海外' }} refreshVersion={0} />)
    expect(screen.queryByText('估值时间')).toBeNull()
  })

  it('默认直接展示模型原始误差摘要，并移除候选、校准、锚与偏移明细', () => {
    render(<EstimateDecisionSection fund={{
      ...baseFund,
      anchor_code: 'sh000300',
      anchor_label: '沪深300',
      adapt_status: 'exact',
      tracking_name: '沪深300指数',
      candidates: [{ method: 'fit', rate: 1.2, error_recent: 0.2, selected: true } as Candidate],
    }} refreshVersion={0} />)

    expect(screen.getByText('误差概览')).toBeTruthy()
    expect(screen.getByText('估值来源')).toBeTruthy()
    expect(screen.getByText('可信度')).toBeTruthy()
    expect(screen.getByText('模型原始误差统计')).toBeTruthy()
    expect(screen.getByText('最新一次误差')).toBeTruthy()
    expect(screen.getByText('+0.15 pp')).toBeTruthy()
    expect(screen.getByText('近 5 次平均误差（MAE）')).toBeTruthy()
    expect(screen.getByText('0.25 pp')).toBeTruthy()
    expect(screen.getByText('历史有效误差记录')).toBeTruthy()
    expect(screen.queryByText(/模型明细|候选源对比|幅度校准系数|本次偏差修正|修正前估值/)).toBeNull()
    expect(screen.queryByText(/跟踪基准|跟踪标的|沪深300/)).toBeNull()
  })

  it('模型原始误差少于 5 条时仍显示最新误差，但不展示 MAE', () => {
    render(<EstimateDecisionSection fund={{
      ...baseFund,
      error_history_n: 3,
      accuracy: {
        sample_count: 3,
        last_error: -0.4,
        mae_recent_5: null,
        bias_recent_5: null,
        worst_recent: 0,
      },
    }} refreshVersion={0} />)

    expect(screen.getByText('样本不足（3/5）')).toBeTruthy()
    expect(screen.getByText('-0.40 pp')).toBeTruthy()
    expect(screen.queryByText('近 5 次平均误差（MAE）')).toBeNull()
    expect(screen.getByText('历史有效误差记录')).toBeTruthy()
  })

  it('历史样本充足但当前公式不足时，明确区分当前公式门槛', () => {
    render(<EstimateDecisionSection fund={{ ...baseFund, error_history_n: 2 }} refreshVersion={0} />)

    expect(screen.getByText('当前公式样本不足（2/5）')).toBeTruthy()
    expect(screen.getByText('近 5 次平均误差（MAE）')).toBeTruthy()
  })

  it('外层面板打开后直接请求并展示最近展示误差，不再有第二层 disclosure', () => {
    useErrorHistoryMock.mockReturnValue({
      data: {
        items: [{
          code: '000001',
          display: {
            history_preview: [{
              date: '2026-05-26',
              est_raw: 0.5,
              official: 0.4,
              diff: 0.1,
              source: '展示',
            }],
          },
        }],
      },
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<EstimateDecisionSection fund={baseFund} refreshVersion={7} />)

    expect(useErrorHistoryMock).toHaveBeenCalledWith(true, 7)
    expect(screen.getByText('最近 1 次展示误差')).toBeTruthy()
    expect(screen.getByText('2026-05-26')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /历史误差与记录|模型明细/ })).toBeNull()
  })

  it('模型原始样本为零时仍请求并展示 ledger 的展示误差', () => {
    useErrorHistoryMock.mockReturnValue({
      data: {
        items: [{
          code: '000001',
          display: {
            history_preview: [{
              date: '2026-05-27',
              est_raw: 1.1,
              official: 0.9,
              diff: 0.2,
              source: '展示',
            }],
          },
        }],
      },
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<EstimateDecisionSection fund={{
      ...baseFund,
      error_history_n: 0,
      accuracy: {
        sample_count: 0,
        last_error: null,
        mae_recent_5: null,
        bias_recent_5: null,
        worst_recent: 0,
      },
    }} refreshVersion={2} />)

    expect(useErrorHistoryMock).toHaveBeenCalledWith(true, 2)
    expect(screen.queryByText('模型原始误差统计')).toBeNull()
    expect(screen.getByText('最近 1 次展示误差')).toBeTruthy()
    expect(screen.getByText('+0.20 pp')).toBeTruthy()
    expect(screen.queryByText(/暂无.*误差记录/)).toBeNull()
  })


  it('低可信原因、候选分歧、宽区间和海外风险保持可见', () => {
    render(<EstimateDecisionSection fund={{
      ...baseFund,
      region: 'QDII',
      active_qdii: true,
      confidence: 'low',
      confidence_reason: '近窗误差较大',
      model_confidence: 'low',
      model_confidence_reason: '近窗误差较大',
      fit_mae: 0.8,
      est_rate_band: 0.9,
      candidates: [
        { method: 'A', rate: 0 } as Candidate,
        { method: 'B', rate: 2 } as Candidate,
      ],
    }} refreshVersion={0} />)

    expect(screen.getByText('近窗误差较大')).toBeTruthy()
    expect(screen.getByText(/候选来源分歧大/)).toBeTruthy()
    expect(screen.getByText('主动海外基金，白天估值偏差大')).toBeTruthy()
    expect(screen.getByText('估值区间较宽')).toBeTruthy()
  })
})

describe('EstimateDecisionSection 海外在途与累计状态', () => {
  beforeEach(() => {
    useErrorHistoryMock.mockReset()
    useErrorHistoryMock.mockReturnValue({
      data: null,
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })
  })
  afterEach(cleanup)

  const inflight: ValuationFund = {
    ...baseFund,
    region: 'US',
    est_source: '拟合·盘中(海外)',
    est_rate: 1.16,
    est_rate_raw: 1.16,
    effective_date: '2026-09-11',
    est_time: '2026-09-11',
    is_today_real: false,
    error_offset: null,
    est_rate_band: null,
    est_rate_band_source: null,
    est_rate_band_n: null,
    est_rate_low: null,
    est_rate_high: null,
    fit_mae: 0.3,
    confidence: 'low',
    confidence_reason: '2026-09-11 盘中估值(美股在途,截至 23:41)',
    model_confidence: 'medium',
    model_confidence_reason: '模型样本仍在积累',
  }

  it('保留通俗来源与独立的美股在途时点说明', () => {
    render(<EstimateDecisionSection fund={inflight} refreshVersion={0} />)

    expect(screen.getByText('海外走势模型（盘中）')).toBeTruthy()
    expect(screen.getByText(/2026-09-11 盘中估值\(美股在途,截至 23:41\)/)).toBeTruthy()
    expect(screen.getByText(/待披露或非实时数据/)).toBeTruthy()
    expect(screen.queryByText('模型样本仍在积累')).toBeNull()
  })

  it('模型与引擎评分相同时仍保留独立数据说明', () => {
    render(<EstimateDecisionSection fund={{
      ...inflight,
      confidence: 'medium',
      confidence_reason: '盘中估值（美股在途，截至 22:30）',
    }} refreshVersion={0} />)

    expect(screen.getByText('盘中估值（美股在途，截至 22:30）')).toBeTruthy()
  })

  const compound: ValuationFund = {
    ...baseFund,
    est_rate: 3.02,
    est_rate_raw: 3.02,
    est_nav: '1.1332',
    est_source: '拟合·累计·盘中(海外)',
    effective_date: '2026-10-08',
    region: 'US',
    is_today_real: false,
    confidence: 'low',
    confidence_reason: '2026-10-08 累计估值(含 2 场,其中 1 场盘中,截至 23:30)',
    model_confidence: 'medium',
    model_confidence_reason: '模型样本仍在积累',
    est_accumulation: {
      target_nav_date: '2026-10-08',
      cutoff_session: '2026-10-02',
      includes_inflight: true,
      inflight_session: '2026-10-02',
      session_count: 2,
      inflight_count: 1,
      sessions: ['2026-10-01', '2026-10-02'],
      session_range: ['2026-10-01', '2026-10-02'],
      expected_count: 2,
      missing_sessions: [],
      completeness: 'complete',
      completeness_reason: 'ok',
      issues: [],
      as_of: '2026-10-02 23:30',
      quote_as_of: null,
      value_kind: 'compound',
      compound_block: null,
      formula_versions: ['fit_fx_nav_v3'],
      legacy_slot: false,
      session_aware: true,
      base_kind: 'estimated_chain',
      base_nav: '1.10',
      base_nav_date: '2026-09-30',
      official_nav_date: '2026-09-29',
      base_reason: 'ok',
      chain: [{ nav_date: '2026-09-30', growth: '1.1', kind: 'single' }],
      estimated_nav: '1.1332',
      amount_available: true,
    },
  }

  it('累计区间、完整性、净值日和起点说明保持可见', () => {
    render(<EstimateDecisionSection fund={compound} refreshVersion={0} />)

    expect(screen.getByText('海外累计预估 · 在途')).toBeTruthy()
    expect(screen.getByText(/累计区间 10-01 ~ 10-02 · 包含 2 场，其中 1 场盘中 · 截至 23:30/)).toBeTruthy()
    expect(screen.getByText(/净值日 2026-10-08/)).toBeTruthy()
    expect(screen.getByText('场次完整（应有 2 场）')).toBeTruthy()
    expect(screen.getByText(/起点净值 1.10（由 09-29 官净串接 1 个未确认净值日推算/)).toBeTruthy()
  })

  it('累计明细冠头部估值归属前缀:零点前含盘中场 / 零点后含在途 / 无盘中场写已收盘场', () => {
    const { unmount } = render(<EstimateDecisionSection fund={{
      ...compound, est_accumulation: { ...compound.est_accumulation!, state: 'inflight_same_nav' },
    }} refreshVersion={0} />)
    expect(screen.getByText(/^当前估值（含盘中场）：累计区间 10-01 ~ 10-02 · 包含 2 场，其中 1 场盘中/)).toBeTruthy()
    unmount()

    const after = render(<EstimateDecisionSection fund={{
      ...compound, est_accumulation: { ...compound.est_accumulation!, state: 'inflight_after_midnight' },
    }} refreshVersion={0} />)
    expect(screen.getByText(/^当前估值（含在途）：累计区间 10-01 ~ 10-02/)).toBeTruthy()
    after.unmount()

    render(<EstimateDecisionSection fund={{
      ...compound, est_accumulation: {
        ...compound.est_accumulation!, includes_inflight: false, inflight_session: null, inflight_count: 0, state: 'closed',
      },
    }} refreshVersion={0} />)
    expect(screen.getByText(/^当前估值（已收盘场）：累计区间 10-01 ~ 10-02 · 包含 2 场 · 截至 23:30/)).toBeTruthy()
    expect(screen.queryByText(/含盘中场/)).toBeNull()
  })

  it('缺场、起点链缺失与缺汇率警告保持可见', () => {
    render(<EstimateDecisionSection fund={{
      ...compound,
      est_source: '拟合·累计·参考(海外)',
      est_nav: null,
      est_accumulation: {
        ...compound.est_accumulation!,
        includes_inflight: false,
        inflight_count: 0,
        sessions: ['2026-10-01', '2026-10-05'],
        session_range: ['2026-10-01', '2026-10-05'],
        expected_count: 3,
        missing_sessions: ['2026-10-02'],
        completeness: 'partial',
        completeness_reason: 'missing_sessions',
        base_kind: 'unavailable',
        base_nav: null,
        estimated_nav: null,
        amount_available: false,
        reference: true,
        fx_unknown_sessions: ['2026-10-01'],
        fx_recovered: false,
      },
    }} refreshVersion={0} />)

    expect(screen.getByText('数据不完整：缺少 1 场（10-02）')).toBeTruthy()
    expect(screen.getByText(/起点净值链缺失/)).toBeTruthy()
    expect(screen.getByTestId('est-accumulation-fx').textContent).toContain('缺汇率：1 场按汇率不变假设估算')
  })

  it('常规单场、起点官净时不增加累计明细', () => {
    render(<EstimateDecisionSection fund={{
      ...compound,
      est_source: '拟合(海外)',
      confidence: 'medium',
      est_accumulation: {
        ...compound.est_accumulation!,
        includes_inflight: false,
        inflight_count: 0,
        session_count: 1,
        sessions: ['2026-09-11'],
        session_range: ['2026-09-11', '2026-09-11'],
        expected_count: 1,
        value_kind: 'single',
        base_kind: 'official',
        base_nav: '1.81',
        official_nav_date: '2026-09-10',
        chain: [],
      },
    }} refreshVersion={0} />)

    expect(screen.queryByTestId('est-accumulation')).toBeNull()
  })
})
