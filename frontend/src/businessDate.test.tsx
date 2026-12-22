/** @vitest-environment jsdom */
// 业务时间一律按北京时间显示:上海、纽约、UTC 三种浏览器时区结果相同；纯日期字段不受影响。
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { bjtClock, bjtDay, bjtDayClock } from './businessDate'
import MarketIndexBar, { groupIndices } from './components/MarketIndexBar'
import RefreshButton from './components/RefreshButton'
import { formatMarketAlert } from './pages/Funds'
import type { MarketTimes } from './api/types'
import type { TickerIndex } from './pages/funds/useMarketIndexPrefs'

const env = (globalThis as unknown as { process: { env: Record<string, string | undefined> } }).process.env
const ORIGINAL_TZ = env.TZ
const AT = new Date('2026-12-24T16:05:09Z')            // 北京 2026-12-25 00:05:09，纽约仍是 24 日 11:05

describe.each(['Asia/Shanghai', 'America/New_York', 'UTC'])('浏览器时区 %s', (tz) => {
  beforeEach(() => { env.TZ = tz; localStorage.clear() })
  afterEach(() => {
    cleanup()
    if (ORIGINAL_TZ === undefined) delete env.TZ
    else env.TZ = ORIGINAL_TZ
  })

  it('时区确实切换了，时钟与日期仍按北京时间', () => {
    expect(new Intl.DateTimeFormat().resolvedOptions().timeZone).toBe(tz)
    expect([bjtDay(AT), bjtClock(AT), bjtDayClock(AT)]).toEqual(['2026-12-25', '00:05:09', '12-25 00:05:09'])
    expect([bjtDay(null), bjtClock(new Date(NaN)), bjtDayClock(undefined)]).toEqual(['', '', ''])
  })

  it('指数条:截至时间与「是不是今天的报价」都按北京日期；报价日原样显示', () => {
    const index = (name: string, date: string) => ({ name, price: 1, change_pct: 0.1, date })
    const times = {
      cn: { status: '已休市', text: '', indices: [index('上证指数', '2026-12-25')] },
      hk: { status: '已休市', text: '', indices: [index('恒生指数', '2026-12-24')] },
    } as unknown as MarketTimes
    const items = [
      { ...index('上证指数', '2026-12-25'), marketKey: 'cn', marketLabel: 'A股' },
      { ...index('恒生指数', '2026-12-24'), marketKey: 'hk', marketLabel: '港股' },
    ] as TickerIndex[]
    expect(groupIndices(items, times, AT).map((g) => g.date)).toEqual([null, '20261224'])
    render(<MarketIndexBar marketTimes={times} lastFetched={AT} />)
    expect(screen.getByText(/^截至/).getAttribute('title')).toBe('页面数据计算时间 12-25 00:05:09；各市场报价日见分组')
  })

  it('刷新按钮与行情延迟提示', () => {
    render(<RefreshButton loading={false} cached={false} elapsed={1} lastFetched={AT} rebuiltAt={AT} error={null}
      refreshState="error" refreshSec={300} nextRefreshAt={null} onReload={() => {}} />)
    const title = screen.getByRole('button').getAttribute('title')
    expect(title).toContain('页面数据截至 00:05:09')
    expect(title).toContain('上次完整重建 00:05:09')
    const snapshot = { as_of: '2026-12-24T16:00:09+00:00', age_ms: 0, seq: 1, source: 'stream', stale: true, degraded: false }
    expect(formatMarketAlert(snapshot, AT, true)?.title)
      .toBe('本轮估值计算时（00:05:09）正值交易时段，行情已超过 1 分钟未更新；行情快照 00:00:09')
  })
})
