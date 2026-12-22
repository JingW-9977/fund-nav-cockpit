/** @vitest-environment jsdom */
// v1.6.44:安全与日志弹窗 —— 会话列表渲染 / 单个注销请求契约 / 审计「加载更多」offset 累计 /
// 日志加载失败不影响会话区。入口可达性交 e2e(security-center.spec.ts)。

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import SecurityModal, { formatAuditDetails } from './SecurityModal'

const apiGet = vi.fn()
const apiPost = vi.fn()
vi.mock('../api/client', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
  },
  ApiError: class extends Error {
    status = 500
  },
}))

const SESSIONS = {
  sessions: [
    { id: 'a'.repeat(64), current: true, created: 1765000000, expires: 1765604800, ip: '1.1.1.1', ua: 'Chrome/130' },
    { id: 'b'.repeat(64), current: false, created: 1764000000, expires: 1765604800, ip: '2.2.2.2', ua: 'iPhone Mobile Safari/17' },
  ],
}
const AUDIT_P1 = {
  entries: [
    { ts: '2026-06-10T12:01:02+08:00', user: 'admin', action: 'login', ok: true, ip: '1.1.1.1', details: {} },
    {
      ts: '2026-06-10T11:00:00+08:00', user: 'admin', action: 'sell', ok: false, ip: '1.1.*.*',
      details: {
        code: '000001', shares: 21.88, nav: 4.6188, pnl: -45.6,
        fields: { group: '私密分组', anchor: 'sh000300' }, error: '内部异常', secret: 'must-not-render',
      },
    },
  ],
  offset: 0,
  limit: 20,
  has_more: true,
}

function mockRoutes() {
  apiGet.mockImplementation((p: unknown) =>
    String(p).startsWith('/api/auth/sessions') ? Promise.resolve(SESSIONS) : Promise.resolve(AUDIT_P1))
}

beforeEach(() => {
  apiGet.mockReset()
  apiPost.mockReset()
  apiPost.mockResolvedValue({ ok: true })
})
afterEach(() => cleanup())

describe('SecurityModal', () => {
  it('会话列表:本机 badge + 其它设备给注销按钮;审计行中文 action + 失败标记', async () => {
    mockRoutes()
    render(<SecurityModal onClose={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('本机')).toBeTruthy())
    expect(screen.getByText(/Chrome · 1\.1\.1\.1/)).toBeTruthy()
    expect(screen.getByText(/Safari · 2\.2\.2\.2/)).toBeTruthy()
    expect(screen.getByRole('img', { name: '桌面设备' })).toBeTruthy()
    expect(screen.getByRole('img', { name: '移动设备' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '注销' })).toBeTruthy()
    expect(screen.getByText('登录')).toBeTruthy()
    expect(screen.getByText(/卖出 ✗/)).toBeTruthy()
    expect(screen.getByText('基金').nextSibling?.textContent).toBe('000001')
    expect(screen.getByText('修改字段').nextSibling?.textContent).toBe('分组、估值锚')
    expect(screen.getByText('失败详情').nextSibling?.textContent).toBe('已保护')
    expect(document.querySelector('.audit-list')!.textContent).not.toContain('21.88')
    expect(document.querySelector('.audit-list')!.textContent).not.toContain('4.6188')
    expect(document.querySelector('.audit-list')!.textContent).not.toContain('私密分组')
    expect(document.querySelector('.audit-list')!.textContent).not.toContain('内部异常')
    expect(document.querySelector('.audit-list')!.textContent).not.toContain('must-not-render')
    expect(document.querySelector('.audit-list')!.textContent).not.toContain('{')
  })

  it('单个注销:POST /revoke {id} 后重拉会话列表', async () => {
    mockRoutes()
    render(<SecurityModal onClose={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '注销' })).toBeTruthy())
    const before = apiGet.mock.calls.filter((c) => String(c[0]).startsWith('/api/auth/sessions')).length
    fireEvent.click(screen.getByRole('button', { name: '注销' }))
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/api/auth/sessions/revoke', { id: 'b'.repeat(64) }))
    await waitFor(() => {
      const after = apiGet.mock.calls.filter((c) => String(c[0]).startsWith('/api/auth/sessions')).length
      expect(after).toBe(before + 1)
    })
  })

  it('加载更多:按累计 offset 追加请求', async () => {
    mockRoutes()
    render(<SecurityModal onClose={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: '加载更多' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }))
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/api/audit/log?offset=2&limit=20'))
  })

  it('下一页日志失败后从同一位置重试，保留第一页并只追加一次', async () => {
    mockRoutes()
    render(<SecurityModal onClose={vi.fn()} />)
    const more = await screen.findByRole('button', { name: '加载更多' })
    apiGet.mockRejectedValueOnce(new Error('测试失败'))
    fireEvent.click(more)
    const retry = await screen.findByRole('button', { name: '重试操作日志' })
    expect(screen.getAllByText('登录')).toHaveLength(1)
    apiGet.mockResolvedValueOnce({ entries: [{ ...AUDIT_P1.entries[0], action: 'logout' }], has_more: false })
    fireEvent.click(retry)
    await waitFor(() => expect(screen.queryByText('测试失败')).toBeNull())
    expect(document.querySelectorAll('.audit-row')).toHaveLength(3)
    expect(apiGet.mock.calls.slice(-2).map(([path]) => path)).toEqual(Array(2).fill('/api/audit/log?offset=2&limit=20'))
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('日志加载失败 → form-error 展示,不影响会话区', async () => {
    apiGet.mockImplementation((p: unknown) =>
      String(p).startsWith('/api/auth/sessions') ? Promise.resolve(SESSIONS) : Promise.reject(new Error('boom')))
    render(<SecurityModal onClose={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('boom')).toBeTruthy())
    expect(screen.getByText('本机')).toBeTruthy()
  })

  it('会话加载失败 → 只留错误,不再卡「加载中…」(codex P2)', async () => {
    apiGet.mockImplementation((p: unknown) =>
      String(p).startsWith('/api/auth/sessions') ? Promise.reject(new Error('sess-boom')) : Promise.resolve(AUDIT_P1))
    render(<SecurityModal onClose={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('sess-boom')).toBeTruthy())
    expect(screen.queryByText('加载中…')).toBeNull()
    apiGet.mockResolvedValueOnce({ sessions: [] })
    fireEvent.click(screen.getByRole('button', { name: '重试会话列表' }))
    await screen.findByText('暂无活跃会话')
    expect(screen.queryByText('sess-boom')).toBeNull()
    expect(apiPost).not.toHaveBeenCalled()
  })
})

describe('操作日志中文名', () => {
  it.each([true, false])('定投与互认待结算四种操作显示中文(成功 = %s)，未知操作不暴露原始内容', async (ok) => {
    const entry = (action: string, i: number) => ({
      ts: `2026-06-10T12:0${i}:00+08:00`, user: 'alice', action, ok, ip: null,
      details: { code: '990001', date: '2026-06-09', void_id: 'raw-id', mode: 'manual', ...(ok ? {} : { error: 'raw error' }) },
    })
    const actions = ['dca_check', 'dca_void', 'void_mutual_pending', 'correct_mutual_pending', 'brand_new_action']
    apiGet.mockImplementation((p: unknown) => Promise.resolve(String(p).startsWith('/api/auth/sessions')
      ? { sessions: [] } : { entries: actions.map(entry), offset: 0, limit: 20, has_more: false }))
    render(<SecurityModal onClose={vi.fn()} />)
    await screen.findByText(`核对定投记录${ok ? '' : ' ✗'}`)
    const shown = Array.from(document.querySelectorAll('.audit-act')).map((el) => el.textContent)
    const mark = ok ? '' : ' ✗'
    expect(shown).toEqual(['核对定投记录', '撤销定投记录', '撤销互认待结算记录', '更正互认待结算记录', '其他操作'].map((t) => t + mark))
    const text = document.querySelector('.audit-list')!.textContent ?? ''
    for (const raw of ['raw-id', 'raw error', 'manual', 'brand_new_action']) expect(text).not.toContain(raw)
  })
})

describe('formatAuditDetails(v1.9.47 安全日志字段化)', () => {
  it('交易数值始终遮蔽，代码和受控计数按标签输出', () => {
    const details = { code: '000001', shares: 21.88, nav: 4.6188, amount: 5000, cost: 1.23, pnl: -45.6 }
    expect(formatAuditDetails(details)).toEqual([
      { key: 'code', label: '基金', value: '000001' },
      { key: 'shares', label: '份额', value: '••••' },
      { key: 'nav', label: '成交净值', value: '••••' },
      { key: 'amount', label: '金额', value: '••••' },
      { key: 'cost', label: '成本', value: '••••' },
      { key: 'pnl', label: '收益', value: '••••' },
    ])
  })

  it('修改只展示字段名，旧后端的字段值和未知结构不渲染', () => {
    const details = {
      code: '000001', fields: { group: '宽基', cost: 1.5, unknown: 'secret' },
      list: [{ amount: 9 }], failed_codes: ['000002'], filename: 'private.zip', secret: 'hidden',
    }
    expect(formatAuditDetails(details)).toEqual([
      { key: 'code', label: '基金', value: '000001' },
      { key: 'changed_fields', label: '修改字段', value: '分组、成本' },
    ])
    expect(formatAuditDetails({ fields: { constructor: 'prototype-value' }, changed_fields: ['toString'] })).toEqual([])
  })

  it('投影计数/范围/失败状态可读，非法 code 与原始错误正文不透传', () => {
    expect(formatAuditDetails({
      code: '<script>', total: 3, failed_count: 1, all: true, self: false, error: 'raw stack',
    })).toEqual([
      { key: 'total', label: '总数', value: '3' },
      { key: 'failed_count', label: '失败', value: '1' },
      { key: 'all', label: '操作范围', value: '全部份额' },
      { key: 'self', label: '会话', value: '其它设备' },
      { key: 'error', label: '失败详情', value: '已保护' },
    ])
    expect(formatAuditDetails(null)).toEqual([])
  })
})
