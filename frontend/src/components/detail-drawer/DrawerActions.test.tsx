/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../api/client'
import { AuthProvider } from '../AuthContext'
import { DELETE_UNKNOWN, DELETE_UNVERIFIED, deleteKeptText } from '../deleteCheck'
import DrawerActions from './DrawerActions'

const apiPut = vi.fn()
const apiDel = vi.fn()
const apiGet = vi.fn()
const authStatus = vi.fn()
vi.mock('../../api/client', () => ({
  api: {
    put: (...args: unknown[]) => apiPut(...args),
    del: (...args: unknown[]) => apiDel(...args),
    get: (...args: unknown[]) => apiGet(...args),
  },
  ApiError: class extends Error {
    status: number
    constructor(status = 500, message = '') { super(message); this.status = status }
  },
}))
vi.mock('../../api/authRole', () => ({ fetchAuthStatus: () => authStatus() }))

beforeEach(() => {
  apiPut.mockReset()
  apiPut.mockResolvedValue({})
  authStatus.mockReset()
  authStatus.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
})
afterEach(cleanup)

function renderActions(onChanged = vi.fn()) {
  return render(<AuthProvider><DrawerActions code="009860" name="测试基金" position={null}
    currentAnchor="sh000300" onChanged={onChanged} /></AuthProvider>)
}

async function openMaintenance() {
  fireEvent.click(await screen.findByRole('button', { name: '更多' }))
  fireEvent.click(screen.getByRole('menuitem', { name: '维护跟踪基准' }))
  return screen.getByRole('dialog', { name: '维护跟踪基准' })
}

describe('DrawerActions 管理员基准维护', () => {
  it.each([
    { logged_in: true, user: 'alice', role: 'user' },
    { logged_in: true, user: 'alice' },
    { logged_in: false, role: 'admin' },
  ])('普通或身份不完整账户无基准维护入口：%j', async (status) => {
    authStatus.mockResolvedValue(status)
    renderActions()
    fireEvent.click(await screen.findByRole('button', { name: '更多' }))
    expect(screen.queryByRole('menuitem', { name: '维护跟踪基准' })).toBeNull()
    expect(screen.queryByText('改锚')).toBeNull()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('只读和身份加载期间均无更多维护操作', async () => {
    authStatus.mockImplementationOnce(() => new Promise(() => {}))
    const pending = renderActions()
    expect(screen.queryByRole('button', { name: '更多' })).toBeNull()
    pending.unmount()
    authStatus.mockResolvedValue({ logged_in: true, role: 'read_only' })
    renderActions()
    expect(await screen.findByText(/只读账号/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: '更多' })).toBeNull()
    expect(screen.queryByText('维护跟踪基准')).toBeNull()
  })

  it('身份请求失败不开放系统级操作', async () => {
    authStatus.mockRejectedValue(new Error('network'))
    renderActions()
    fireEvent.click(await screen.findByRole('button', { name: '更多' }))
    expect(screen.queryByRole('menuitem', { name: '维护跟踪基准' })).toBeNull()
  })

  it('已确认管理员从更多打开独立弹窗，菜单关闭后仍能改锚与恢复自动', async () => {
    renderActions()
    const dialog = await openMaintenance()
    expect(screen.queryByRole('menu')).toBeNull()
    expect(within(dialog).getByText(/当前基准 sh000300/)).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: '改锚' }))
    expect(within(dialog).getByLabelText('手动锚代码')).toBeTruthy()
    expect(within(dialog).getByRole('button', { name: '恢复自动' })).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: '关闭' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '更多' }))
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('两步确认后才写系统基准，保存期间锁关闭，成功仅刷新一次', async () => {
    let resolveSave!: (value: unknown) => void
    apiPut.mockImplementation(() => new Promise((resolve) => { resolveSave = resolve }))
    const onChanged = vi.fn()
    renderActions(onChanged)
    const dialog = await openMaintenance()
    fireEvent.click(within(dialog).getByRole('button', { name: '改锚' }))
    fireEvent.change(within(dialog).getByLabelText('手动锚代码'), { target: { value: 'sz399986' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '确定' }))
    expect(apiPut).not.toHaveBeenCalled()
    expect(within(dialog).getByText(/影响所有账户并重建/)).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: '确认应用到所有账户' }))
    expect(apiPut).toHaveBeenCalledWith('/api/funds/009860', { anchor: 'sz399986' })
    expect((within(dialog).getByRole('button', { name: '关闭' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.click(document.querySelector('.modal-scrim')!)
    expect(screen.getByRole('dialog', { name: '维护跟踪基准' })).toBeTruthy()
    await act(async () => { resolveSave({}) })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(onChanged).toHaveBeenCalledTimes(1)
    expect(apiPut).toHaveBeenCalledTimes(1)
  })

  it('保存失败保留确认态和错误，恢复关闭能力', async () => {
    apiPut.mockRejectedValue(new Error('保存失败示例'))
    renderActions()
    const dialog = await openMaintenance()
    fireEvent.click(within(dialog).getByRole('button', { name: '改锚' }))
    fireEvent.click(within(dialog).getByRole('button', { name: '恢复自动' }))
    expect(apiPut).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: '确认应用到所有账户' }))
    expect(await within(dialog).findByText('保存失败示例')).toBeTruthy()
    expect(apiPut).toHaveBeenCalledWith('/api/funds/009860', { anchor: '' })
    expect((within(dialog).getByRole('button', { name: '关闭' }) as HTMLButtonElement).disabled).toBe(false)
    fireEvent.click(within(dialog).getByRole('button', { name: '关闭' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('DrawerActions 删除结果', () => {
  const NAME = '测试基金'
  beforeEach(() => { apiDel.mockReset(); apiGet.mockReset() })

  async function confirmDelete() {
    const onDeleted = vi.fn()
    render(<AuthProvider><DrawerActions code="009860" name={NAME} position={null} onDeleted={onDeleted} /></AuthProvider>)
    fireEvent.click(await screen.findByRole('button', { name: '更多' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '删除基金' }))
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }))
    return onDeleted
  }

  it('结果未知时先说明正在核对，核对到已删除才关闭，不重发删除', async () => {
    let answer!: (body: unknown) => void
    apiDel.mockRejectedValue(new ApiError(408, '请求超时'))
    apiGet.mockImplementation(() => new Promise((resolve) => { answer = resolve }))
    const onDeleted = await confirmDelete()
    expect(await screen.findByText(DELETE_UNKNOWN)).toBeTruthy()
    expect(screen.getByRole('button', { name: '删除中…' })).toBeTruthy()
    expect(onDeleted).not.toHaveBeenCalled()
    await act(async () => { answer({ funds: [{ code: '990001' }] }) })
    expect(onDeleted).toHaveBeenCalledTimes(1)
    expect(apiDel).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it.each([
    ['仍在列表', { funds: [{ code: '009860' }] }, deleteKeptText(NAME)],
    ['核对失败', null, DELETE_UNVERIFIED],
    ['核对列表认不出代码', { funds: [{}] }, DELETE_UNVERIFIED],
  ])('结果未知且%s：保留弹窗并照实提示', async (_label, body, text) => {
    apiDel.mockRejectedValue(new TypeError('Failed to fetch'))
    apiGet.mockResolvedValue(body)
    const onDeleted = await confirmDelete()
    expect(await screen.findByText(text)).toBeTruthy()
    expect(onDeleted).not.toHaveBeenCalled()
    expect((screen.getByRole('button', { name: '确认删除' }) as HTMLButtonElement).disabled).toBe(false)
  })

  it('回应 200 但没写明已删除：先核对，不关闭弹窗', async () => {
    apiDel.mockResolvedValue({})
    apiGet.mockResolvedValue({ funds: [{ code: '009860' }] })
    const onDeleted = await confirmDelete()
    expect(await screen.findByText(deleteKeptText(NAME))).toBeTruthy()
    expect(onDeleted).not.toHaveBeenCalled()
    expect(apiDel).toHaveBeenCalledTimes(1)
  })

  it('明确拒绝显示服务端原因；查无此基金按已删除关闭', async () => {
    apiDel.mockRejectedValue(new ApiError(409, '持仓表处于损坏态'))
    let onDeleted = await confirmDelete()
    expect(await screen.findByText('持仓表处于损坏态')).toBeTruthy()
    expect(onDeleted).not.toHaveBeenCalled()
    cleanup()
    apiDel.mockReset().mockRejectedValue(new ApiError(404, '未找到基金 009860'))
    onDeleted = await confirmDelete()
    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1))
    expect(apiGet).not.toHaveBeenCalled()
  })
})
