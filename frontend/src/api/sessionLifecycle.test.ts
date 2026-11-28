/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const replace = vi.fn()
const reload = vi.fn()
let lifecycle: typeof import('./sessionLifecycle')
let api: typeof import('./client').api

beforeEach(async () => {
  vi.resetModules()
  vi.useFakeTimers()
  replace.mockReset()
  reload.mockReset()
  const storage = window.localStorage
  storage.clear()
  const session = window.sessionStorage
  session.clear()
  vi.stubGlobal('window', {
    localStorage: storage, sessionStorage: session, location: { replace, reload },
    setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout,
  })
  lifecycle = await import('./sessionLifecycle')
  ;({ api } = await import('./client'))
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

describe('会话退出边界', () => {
  it('并发迟到的 401 只发起一次登录导航，后续调用不再出网', async () => {
    const finish: Array<(response: Response) => void> = []
    const signals: AbortSignal[] = []
    const fetchMock = vi.fn((_path: string, init: RequestInit) => {
      signals.push(init.signal!)
      // 模拟已经返回 / 不响应 abort 的迟到响应，仍应由会话状态守门。
      return new Promise<Response>((resolve) => { finish.push(resolve) })
    })
    vi.stubGlobal('fetch', fetchMock)
    window.localStorage.setItem('fc:portfolio-returns-cache:v1', '{"values":{}}')
    const first = expect(api.get('/api/dashboard')).rejects.toMatchObject({ status: 401 })
    const second = expect(api.get('/api/funds/000001')).rejects.toMatchObject({ status: 401 })
    finish[0](new Response('{}', { status: 401 }))
    await first
    expect(signals.every((signal) => signal.aborted)).toBe(true)
    finish[1](new Response('{}', { status: 401 }))
    await second
    lifecycle.redirectToLogin()
    await expect(api.get('/api/dashboard')).rejects.toMatchObject({ status: 401 })
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(replace).toHaveBeenCalledExactlyOnceWith('/login')
    expect(window.localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()
  })

  it('主动登出先中断在途业务请求，并且只放行登出接口', async () => {
    const fetchMock = vi.fn((path: string, init: RequestInit) => path === '/api/logout'
      ? Promise.resolve(new Response('{"ok":true}'))
      : new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
        }))
    vi.stubGlobal('fetch', fetchMock)
    const pending = expect(api.get('/api/dashboard')).rejects.toMatchObject({ name: 'AbortError' })
    const stop = vi.fn()
    const unsubscribe = lifecycle.subscribeSessionEnd(stop)
    lifecycle.beginSessionEnd()
    lifecycle.beginSessionEnd()
    await pending
    await expect(api.get('/api/private')).rejects.toMatchObject({ status: 401 })
    await expect(api.post('/api/private')).rejects.toMatchObject({ status: 401 })
    await expect(api.post('/api/logout')).resolves.toEqual({ ok: true })
    expect(stop).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(['/api/dashboard', '/api/logout'])
    expect(replace).not.toHaveBeenCalled()
    unsubscribe()
  })

  it('退出后不交付已经进入 JSON 解析阶段的旧账户响应', async () => {
    let finish!: (value: unknown) => void
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true, status: 200,
      json: () => new Promise((resolve) => { finish = resolve }),
    }))
    const pending = expect(api.get('/api/dashboard')).rejects.toMatchObject({ status: 401 })
    await vi.advanceTimersByTimeAsync(0)
    lifecycle.beginSessionEnd()
    finish({ privateAmount: 123 })
    await pending
    expect(replace).not.toHaveBeenCalled()
  })

  it('改密先记原因，后台 401 先于提示定时器也保留原因且只跳一次', async () => {
    lifecycle.rememberLoginReason('password_changed')
    expect(lifecycle.isSessionEnding()).toBe(false)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 401 })))
    await expect(api.get('/api/dashboard')).rejects.toMatchObject({ status: 401 })
    lifecycle.redirectToLogin('password_changed')
    expect(replace).toHaveBeenCalledExactlyOnceWith('/login?reason=password_changed')
  })

  it('改密导航保留原因参数，后续 401 不覆盖或重复导航', () => {
    lifecycle.redirectToLogin('password_changed')
    lifecycle.redirectToLogin()
    expect(replace).toHaveBeenCalledExactlyOnceWith('/login?reason=password_changed')
  })
})

const withAccount = (account: string | null, body = '{"ok":true}', status = 200) =>
  new Response(body, { status, headers: account === null ? {} : { 'X-FC-Account': account } })

describe('别处切换账户(v1.12.41)', () => {
  it('响应换了账户：不交付数据、收起页面并只整页重载一次，之后不再出网', async () => {
    await import('./returnsBrowserCache')      // 真实的收益缓存会话订阅(与生产同时在场)
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(withAccount('admin', '{"amount":1}'))
      .mockResolvedValueOnce(withAccount('demo_user', '{"amount":2}'))
      .mockResolvedValueOnce(withAccount('demo_user', '{"amount":3}'))
    vi.stubGlobal('fetch', fetchMock)
    window.localStorage.setItem('fc:portfolio-returns-cache:v1', '{"values":{}}')
    const stop = vi.fn()
    lifecycle.subscribeSessionEnd(stop)

    await expect(api.get('/api/dashboard')).resolves.toEqual({ amount: 1 })
    await expect(api.get('/api/dashboard')).rejects.toMatchObject({ status: 401, message: '账户已切换' })
    await expect(api.get('/api/dashboard')).rejects.toMatchObject({ status: 401 })

    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(lifecycle.isSessionEnding()).toBe(true)
    expect(lifecycle.sessionEndReason()).toBe('account_switch')
    expect(stop).toHaveBeenCalledTimes(1)
    expect(reload).toHaveBeenCalledTimes(1)
    expect(replace).not.toHaveBeenCalled()
    // 收益缓存按服务端账户身份校验；切换账户不清，免得删掉另一标签页刚写入的新账户缓存
    expect(window.localStorage.getItem('fc:portfolio-returns-cache:v1')).toBe('{"values":{}}')
  })

  it('同一账户、缺头响应与登出接口不触发切换', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(withAccount('admin'))
      .mockResolvedValueOnce(withAccount(null))
      .mockResolvedValueOnce(withAccount('admin'))
      .mockResolvedValueOnce(withAccount('demo_user')))
    await api.get('/api/funds')
    await api.get('/api/auth/status')
    await api.get('/api/funds')
    await expect(api.post('/api/logout')).resolves.toEqual({ ok: true })
    expect(lifecycle.isSessionEnding()).toBe(false)
    expect(reload).not.toHaveBeenCalled()
  })

  it('顶栏身份与先到的响应账户不同同样触发；账户头按百分号编码解码后比对', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(withAccount(encodeURIComponent('张三'))))
    await api.get('/api/dashboard')
    expect(lifecycle.observeAccount('张三')).toBe(true)
    expect(lifecycle.observeAccount('admin')).toBe(false)
    expect(lifecycle.sessionEndReason()).toBe('account_switch')
    expect(reload).toHaveBeenCalledTimes(1)
  })

  it('刚自动重载过又不一致：停在提示页，不循环重载', () => {
    window.sessionStorage.setItem('fc:account-switch-reload-at', String(Date.now() - 3000))
    lifecycle.observeAccount('admin')
    expect(lifecycle.observeAccount('demo_user')).toBe(false)
    expect(lifecycle.isSessionEnding()).toBe(true)
    expect(reload).not.toHaveBeenCalled()
  })

  it('上次自动重载已超过守门时长：照常重载并记下时间', () => {
    const old = Date.now() - lifecycle.ACCOUNT_SWITCH_RELOAD_GUARD_MS - 1
    window.sessionStorage.setItem('fc:account-switch-reload-at', String(old))
    lifecycle.observeAccount('admin')
    lifecycle.observeAccount('demo_user')
    expect(reload).toHaveBeenCalledTimes(1)
    expect(Number(window.sessionStorage.getItem('fc:account-switch-reload-at'))).toBeGreaterThan(old)
  })

  it('复位绑定后重新以首个账户绑定(身份树卸载时调用)', () => {
    expect(lifecycle.observeAccount('admin')).toBe(true)
    lifecycle.resetAccountBinding()
    expect(lifecycle.observeAccount('demo_user')).toBe(true)
    expect(lifecycle.observeAccount('demo_user')).toBe(true)
    expect(lifecycle.isSessionEnding()).toBe(false)
    expect(reload).not.toHaveBeenCalled()
  })

  it('已在登出流程中不再改判为切换账户', () => {
    lifecycle.observeAccount('admin')
    lifecycle.beginSessionEnd()
    expect(lifecycle.observeAccount('demo_user')).toBe(false)
    expect(lifecycle.sessionEndReason()).toBe('logout')
    expect(reload).not.toHaveBeenCalled()
  })
})
