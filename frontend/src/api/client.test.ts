/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
let api: typeof import('./client').api
let DEFAULT_REQUEST_TIMEOUT_MS: number
let formatApiErrorDetail: typeof import('./client').formatApiErrorDetail

beforeEach(async () => {
  vi.resetModules()
  ;({ api, DEFAULT_REQUEST_TIMEOUT_MS, formatApiErrorDetail } = await import('./client'))
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('API 错误文案归一化', () => {
  it('401 立即清理持久收益缓存', async () => {
    localStorage.setItem('fc:portfolio-returns-cache:v1', '{"values":{}}')
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 401 })))
    await expect(api.get('/api/private')).rejects.toEqual(expect.objectContaining({ status: 401 }))
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()
  })

  it('202 后台等待返回可识别状态，不冒充业务数据', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ status: 'refreshing', retry_after_ms: 2000 }), { status: 202 },
    )))
    await expect(api.get('/api/dashboard')).rejects.toEqual(expect.objectContaining({ status: 202 }))
  })
  it('提取 Pydantic 422 的首个字段错误，不回显输入值', () => {
    expect(formatApiErrorDetail([
      { type: 'value_error', loc: ['body', 'date'], msg: 'Value error, 日期不能晚于今天', input: '2026-08-03' },
    ])).toBe('成交日期：日期不能晚于今天')
  })

  it('model_validator 的 body 错误去掉 Value error 前缀', () => {
    expect(formatApiErrorDetail([
      { type: 'value_error', loc: ['body'], msg: 'Value error, 未来成交日请留空净值' },
    ])).toBe('未来成交日请留空净值')
  })

  it('非结构化错误保持安全默认值', () => {
    expect(formatApiErrorDetail({ detail: 'secret-token' })).toBeNull()
    expect(formatApiErrorDetail([{ input: '不应回显' }])).toBeNull()
  })
})

describe('API 默认超时', () => {
  function neverCompletesUntilAbort() {
    return vi.fn((_path: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => {
        reject(new DOMException('Aborted', 'AbortError'))
      }, { once: true })
    }))
  }

  it('默认 20 秒中断并返回可识别的 408 错误', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('fetch', neverCompletesUntilAbort())

    const pending = api.get('/api/slow')
    const assertion = expect(pending).rejects.toEqual(
      expect.objectContaining({ status: 408, message: '请求超时，请稍后重试' }),
    )
    await vi.advanceTimersByTimeAsync(DEFAULT_REQUEST_TIMEOUT_MS)
    await assertion
  })

  it('调用方主动取消仍保留 AbortError，不伪装成超时', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('fetch', neverCompletesUntilAbort())
    const controller = new AbortController()

    const pending = api.get('/api/cancelled', { signal: controller.signal })
    const assertion = expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    controller.abort()
    await assertion
  })

  it('错误响应解析期间撞上 timeout 仍保留真实 HTTP 状态码', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('fetch', vi.fn((_path: string, init?: RequestInit) => Promise.resolve({
      ok: false,
      status: 422,
      json: () => new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'))
        }, { once: true })
      }),
    } as Response)))

    const pending = api.get('/api/invalid')
    const assertion = expect(pending).rejects.toEqual(
      expect.objectContaining({ status: 422, message: '请求失败(422)' }),
    )
    await vi.advanceTimersByTimeAsync(DEFAULT_REQUEST_TIMEOUT_MS)
    await assertion
  })

  it('timeoutMs=0 可供长任务显式关闭默认超时', async () => {
    vi.useFakeTimers()
    const fetchMock = neverCompletesUntilAbort()
    vi.stubGlobal('fetch', fetchMock)

    void api.get('/api/long-running', { timeoutMs: 0 })
    await vi.advanceTimersByTimeAsync(DEFAULT_REQUEST_TIMEOUT_MS * 2)

    expect(fetchMock.mock.calls[0]?.[1]?.signal?.aborted).toBe(false)
  })
})

describe('写请求去重标识(v1.14.3)', () => {
  function captureFetch() {
    const seen: { path: string; headers: Headers }[] = []
    vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
      seen.push({ path, headers: new Headers(init?.headers) })
      return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }))
    return seen
  }

  it('带 idempotencyKey 的 POST 发 Idempotency-Key 请求头，不带则没有', async () => {
    const seen = captureFetch()
    await api.post('/api/funds/000001/buy', { shares: '1', nav: '1' }, { idempotencyKey: 'key-0123456789abcdef' })
    await api.post('/api/funds/000001/buy', { shares: '1', nav: '1' })
    await api.put('/api/funds/000001', { group: 'x' }, { idempotencyKey: 'key-put-0123456789ab' })
    expect(seen.map((call) => call.headers.get('Idempotency-Key'))).toEqual([
      'key-0123456789abcdef', null, 'key-put-0123456789ab',
    ])
  })

  it('GET 不带这个请求头', async () => {
    const seen = captureFetch()
    await api.get('/api/funds', { idempotencyKey: 'key-0123456789abcdef', idempotencyRetry: true })
    expect(seen[0].headers.get('Idempotency-Key')).toBeNull()
    expect(seen[0].headers.get('Idempotency-Retry')).toBeNull()
  })

  it('idempotencyRetry 只在带标识时发 Idempotency-Retry: 1', async () => {
    const seen = captureFetch()
    await api.post('/api/funds/000001/buy', {}, { idempotencyKey: 'key-0123456789abcdef', idempotencyRetry: true })
    await api.post('/api/funds/000001/buy', {}, { idempotencyKey: 'key-0123456789abcdef', idempotencyRetry: false })
    await api.post('/api/funds/000001/buy', {}, { idempotencyRetry: true })
    expect(seen.map((call) => call.headers.get('Idempotency-Retry'))).toEqual(['1', null, null])
  })
})

it('同一账户能下载原始文件，普通页面响应不作为附件交付', async () => {
  const { observeAccount } = await import('./sessionLifecycle')
  observeAccount('demo_a')
  const filename = '持仓 12.csv'
  const headers = {
    'X-FC-Account': 'demo_a',
    'Content-Disposition': "attachment; filename=\"demo.csv\"; filename*=UTF-8''" + encodeURIComponent(filename),
  }
  const send = vi.fn()
    .mockResolvedValueOnce(new Response('test-data', { headers }))
    .mockResolvedValueOnce(new Response('<html></html>'))
  vi.stubGlobal('fetch', send)
  const result = await api.download('/api/export/positions.csv')
  expect(result.name).toBe(filename)
  expect(await result.blob.text()).toBe('test-data')
  await expect(api.download('/api/backup/download')).rejects.toThrow('下载响应无法确认')
})

it('写请求和导出都绑定本页账户，切换账户后不交付下载内容', async () => {
  const { observeAccount } = await import('./sessionLifecycle')
  observeAccount('demo_a')
  const send = vi.fn(async (_path: string, _init: RequestInit) =>
    new Response('{}', { headers: { 'X-FC-Account': 'demo_a' } }))
  vi.stubGlobal('fetch', send)
  await api.del('/api/funds/990884')
  send.mockResolvedValueOnce(new Response('{}', { status: 409, headers: { 'X-FC-Account': 'demo_b' } }))
  await expect(api.download('/api/export/funds.csv')).rejects.toMatchObject({ status: 401 })
  expect(send.mock.calls.map(([, init]) => new Headers(init.headers).get('X-FC-Account')))
    .toEqual(['demo_a', 'demo_a'])
})
