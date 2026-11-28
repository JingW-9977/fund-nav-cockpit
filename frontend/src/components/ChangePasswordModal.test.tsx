/** @vitest-environment jsdom */
// v1.6.41:修改密码弹窗校验分支(文案镜像后端 web/auth.py change_user_password)。
//   非法输入被拦截 → 不发 API + form-error 显示具体文案;服务端 400 detail 原样展示。
//   成功路径只断言请求体 + 成功提示;1.5s 后的整页跳 /login 不在 jsdom 断言
//   (与 BuyModal 同哲学:跳转/导航类 happy-path 交给 e2e 与人工验证)。

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../api/client'
import ChangePasswordModal from './ChangePasswordModal'

const apiPost = vi.fn()
const rememberLoginReason = vi.hoisted(() => vi.fn())
vi.mock('../api/sessionLifecycle', () => ({ rememberLoginReason, redirectToLogin: vi.fn() }))
vi.mock('../api/client', () => {
  class ApiError extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
      this.name = 'ApiError'
    }
  }
  return {
    api: { post: (...args: unknown[]) => apiPost(...args) },
    ApiError,
  }
})

beforeEach(() => {
  apiPost.mockReset()
  rememberLoginReason.mockReset()
  apiPost.mockResolvedValue({ ok: true })
})
afterEach(() => cleanup())

function setup() {
  const onClose = vi.fn()
  render(<ChangePasswordModal onClose={onClose} />)
  return {
    oldInput: screen.getByLabelText('原密码') as HTMLInputElement,
    newInput: screen.getByLabelText('新密码') as HTMLInputElement,
    confirmInput: screen.getByLabelText('确认新密码') as HTMLInputElement,
    submit: screen.getByRole('button', { name: '确认修改' }) as HTMLButtonElement,
    onClose,
  }
}

function fill(input: HTMLInputElement, value: string) {
  fireEvent.change(input, { target: { value } })
}

describe('ChangePasswordModal 校验', () => {
  it('空原密码 → 提示「请输入原密码」+ 不发请求', () => {
    const { submit } = setup()
    fireEvent.click(submit)
    expect(screen.getByText(/请输入原密码/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('新密码不足 8 位 → 提示「新密码至少8位」', () => {
    const { oldInput, newInput, confirmInput, submit } = setup()
    fill(oldInput, 'old-pass-1')
    fill(newInput, 'short-7')
    fill(confirmInput, 'short-7')
    fireEvent.click(submit)
    expect(screen.getByText(/新密码至少8位/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('新密码与原密码相同 → 提示「新密码不能与原密码相同」', () => {
    const { oldInput, newInput, confirmInput, submit } = setup()
    fill(oldInput, 'same-pass-1')
    fill(newInput, 'same-pass-1')
    fill(confirmInput, 'same-pass-1')
    fireEvent.click(submit)
    expect(screen.getByText(/新密码不能与原密码相同/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('两次新密码不一致 → 提示「两次输入的新密码不一致」', () => {
    const { oldInput, newInput, confirmInput, submit } = setup()
    fill(oldInput, 'old-pass-1')
    fill(newInput, 'new-pass-22')
    fill(confirmInput, 'new-pass-33')
    fireEvent.click(submit)
    expect(screen.getByText(/两次输入的新密码不一致/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('合法输入 → POST {old_password,new_password} + 成功提示 + 锁住按钮', async () => {
    const { oldInput, newInput, confirmInput, submit } = setup()
    fill(oldInput, 'old-pass-1')
    fill(newInput, 'new-pass-22')
    fill(confirmInput, 'new-pass-22')
    fireEvent.click(submit)
    await waitFor(() => expect(screen.getByText(/密码已修改/)).toBeTruthy())
    expect(apiPost).toHaveBeenCalledWith('/api/auth/change-password', {
      old_password: 'old-pass-1',
      new_password: 'new-pass-22',
    })
    expect(rememberLoginReason).toHaveBeenCalledExactlyOnceWith('password_changed')
    expect(apiPost.mock.invocationCallOrder[0]).toBeLessThan(rememberLoginReason.mock.invocationCallOrder[0])
    // 成功后 busy 锁定(等待跳转),防止重复提交/误关弹窗
    expect((screen.getByRole('button', { name: '已修改' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('服务端 400(原密码错误)→ detail 原样展示 + 按钮恢复可重试', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(400, '原密码错误'))
    const { oldInput, newInput, confirmInput, submit } = setup()
    fill(oldInput, 'wrong-pass-1')
    fill(newInput, 'new-pass-22')
    fill(confirmInput, 'new-pass-22')
    fireEvent.click(submit)
    await waitFor(() => expect(screen.getByText('原密码错误')).toBeTruthy())
    expect((screen.getByRole('button', { name: '确认修改' }) as HTMLButtonElement).disabled).toBe(false)
    expect(rememberLoginReason).not.toHaveBeenCalled()
  })
})
