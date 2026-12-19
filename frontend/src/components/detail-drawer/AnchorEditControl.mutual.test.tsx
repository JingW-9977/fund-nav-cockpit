/** @vitest-environment jsdom */
// 互认份额只支持美股或港股指数作参照：示例与说明不再举境内指数。
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { AuthProvider } from '../AuthContext'
import AnchorEditControl from './AnchorEditControl'

vi.mock('../../api/client', () => ({
  api: { put: vi.fn() },
  ApiError: class extends Error { status = 500 },
}))
vi.mock('../../api/authRole', () => ({
  fetchAuthStatus: () => Promise.resolve({ logged_in: true, user: 'admin', role: 'admin' }),
}))

afterEach(() => cleanup())

describe('AnchorEditControl 互认份额示例', () => {
  it('互认份额举美股 / 港股指数作示例并说明只支持这两类', async () => {
    render(<AuthProvider><AnchorEditControl code="968998" currentAnchor="" /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    const input = screen.getByLabelText('手动锚代码') as HTMLInputElement
    expect(input.placeholder).toBe('如 usNDX 或 hkHSI')
    expect(input.placeholder).not.toContain('sh000300')
    expect(screen.getByText(/只支持美股或港股指数作参照/)).toBeTruthy()
  })

  it('普通基金示例不变', async () => {
    render(<AuthProvider><AnchorEditControl code="990001" currentAnchor="sh000300" /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    expect((screen.getByLabelText('手动锚代码') as HTMLInputElement).placeholder).toBe('如 sh000300')
  })
})
