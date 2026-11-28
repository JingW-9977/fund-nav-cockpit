/** @vitest-environment jsdom */
// v1.9.40 UI-COPY:单候选场景 —— 胜率/比较样本是候选**之间**的同日对比,只有一个候选时
// 天然无从计算。原来和"样本没攒够"一样显「—」,而下方误差历史又明明有样本,读起来自相矛盾。
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import CandidateTable from './CandidateTable'

afterEach(() => cleanup())

const cand = (over: Record<string, unknown> = {}) => ({
  method: 'fit', rate: 0.42, error_recent: 0.18, selected: true,
  win_rate_recent: null, sample_n: 0, ...over,
})

describe('CandidateTable 单候选口径', () => {
  it('单候选且后端无可比样本:胜率/样本显「不适用」', () => {
    render(<CandidateTable candidates={[cand()]} />)
    expect(screen.getAllByText('不适用')).toHaveLength(2)
    expect(screen.queryByText(/仅一个可比较候选/)).toBeNull()
    // 候选自身的 MAE 照常展示,不被"不适用"连坐
    expect(screen.getByText('0.18 pp')).toBeTruthy()
  })

  it('单候选但后端带回历史可比样本:照实显示数值,不落「不适用」', () => {
    render(<CandidateTable candidates={[cand({ win_rate_recent: 0.6, sample_n: 8 })]} />)
    expect(screen.queryByText('不适用')).toBeNull()
    expect(screen.getByText('60%')).toBeTruthy()
    expect(screen.getByText('n=8')).toBeTruthy()
    expect(screen.queryByText(/仅一个可比较候选/)).toBeNull()
  })

  it('多候选无样本:仍是「—」(是"还没攒够",不是"不适用")', () => {
    render(<CandidateTable candidates={[cand(), cand({ method: 'holding_top10', selected: false })]} />)
    expect(screen.queryByText('不适用')).toBeNull()
    expect(screen.queryByText(/仅一个可比较候选/)).toBeNull()
    expect(screen.getAllByText('—').length).toBeGreaterThanOrEqual(4)
  })

  // v1.16.0:混合候选退役,权重列与「混合估值 = …」提示一并删除;旧快照带着 weight 键也不显示。
  it('不再有权重列与混合估值提示', () => {
    const legacy = [
      cand({ method: 'gsz', selected: false, weight: 0.85 }),
      cand({ method: 'fit', selected: false, weight: 0.15 }),
      cand({ method: 'hybrid', selected: true, weight: null }),
    ]
    render(<CandidateTable candidates={legacy} />)
    expect(screen.queryByText(/权重/)).toBeNull()
    expect(screen.queryByText(/混合估值/)).toBeNull()
    expect(screen.queryByText('85%')).toBeNull()
    expect(screen.getByText('✓ 入选')).toBeTruthy()
    expect(screen.getByText('综合模型')).toBeTruthy()   // 旧记录里的候选名照常有中文名
  })

  it('无候选:仍走空态,不出单候选说明', () => {
    render(<CandidateTable candidates={[]} />)
    expect(screen.getByText(/暂无候选快照/)).toBeTruthy()
    expect(screen.queryByText(/仅一个可比较候选/)).toBeNull()
  })
})
