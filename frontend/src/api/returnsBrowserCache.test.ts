/** @vitest-environment jsdom */

import { beforeEach, describe, expect, it, vi } from 'vitest'

const get = vi.hoisted(() => vi.fn())
vi.mock('./client', () => ({ api: { get } }))

import {
  clearReturnsBrowserCache,
  fetchAndCacheReturnsValue,
  hasReturnsBrowserCache,
  readReturnsBrowserCache,
  readReturnsBrowserCaches,
  writeReturnsBrowserCaches,
} from './returnsBrowserCache'

const token = (account = 'account-a', dataToken = 'facts-1', seconds = 21600) => ({
  schema: 'portfolio_returns_cache_token_v1' as const,
  account,
  data_token: dataToken,
  exact_revalidate_after_seconds: seconds,
})

/** 模拟重新打开页面:只丢内存副本，本机存储保留。 */
function clearMemoryOnly() {
  const saved = localStorage.getItem('fc:portfolio-returns-cache:v1')
  clearReturnsBrowserCache()
  if (saved !== null) localStorage.setItem('fc:portfolio-returns-cache:v1', saved)
}

function mockIdentity(account = 'account-a', dataToken = 'facts-1', version = 'v1') {
  get.mockImplementation(async (path: string) => path === '/healthz'
    ? { version }
    : token(account, dataToken))
}

describe('returnsBrowserCache', () => {
  beforeEach(() => {
    clearReturnsBrowserCache()
    localStorage.clear()
    get.mockReset()
    vi.useRealTimers()
  })

  it('没有本地缓存时不发元数据请求', async () => {
    expect(await readReturnsBrowserCache('trend')).toBeNull()
    expect(get).not.toHaveBeenCalled()
  })

  it('损坏的本地存储立即清理并拒绝使用', async () => {
    localStorage.setItem('fc:portfolio-returns-cache:v1', '{broken')
    expect(hasReturnsBrowserCache()).toBe(false)
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()
    expect(await readReturnsBrowserCache('trend')).toBeNull()
  })

  it('v1.15.3:本机副本超过 7 天或没有写入时间就删除，7 天内照常读', async () => {
    mockIdentity()
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-11-01T10:00:00+08:00'))
    await writeReturnsBrowserCaches([['trend', { amount: 10 }]])
    clearMemoryOnly()
    vi.setSystemTime(new Date('2026-11-07T10:00:00+08:00'))
    expect(hasReturnsBrowserCache()).toBe(true)
    vi.setSystemTime(new Date('2026-11-08T10:00:01+08:00'))
    expect(hasReturnsBrowserCache()).toBe(false)
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()
    localStorage.setItem('fc:portfolio-returns-cache:v1',
      JSON.stringify({ account: 'account-a', dataToken: 'facts-1', serverVersion: 'v1', values: {} }))
    expect(hasReturnsBrowserCache()).toBe(false)
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()
  })

  it('账户、资金事实或服务端版本改变时拒绝旧值', async () => {
    mockIdentity()
    await writeReturnsBrowserCaches([['trend', { amount: 10 }]])
    for (const identity of [
      ['account-b', 'facts-1', 'v1'],
      ['account-a', 'facts-2', 'v1'],
      ['account-a', 'facts-1', 'v2'],
    ] as const) {
      mockIdentity()
      await writeReturnsBrowserCaches([['trend', { amount: 10 }]])
      mockIdentity(...identity)
      expect(await readReturnsBrowserCache('trend')).toBeNull()
      expect(hasReturnsBrowserCache()).toBe(false)
    }
  })

  it('精确数据到期后可显示但必须重验', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-09-24T00:00:00Z'))
    mockIdentity()
    await writeReturnsBrowserCaches([['monthly', { exact: true }]])
    expect((await readReturnsBrowserCache('monthly'))?.exactFresh).toBe(true)
    vi.advanceTimersByTime(21600 * 1000 + 1)
    expect((await readReturnsBrowserCache('monthly'))?.exactFresh).toBe(false)
  })

  it('大型全量收益缓存压缩后落盘并可完整读回', async () => {
    if (typeof CompressionStream === 'undefined' || typeof DecompressionStream === 'undefined') return
    mockIdentity()
    const value = { points: Array.from({ length: 10000 }, (_, index) => ({ date: `2026-${index}`, value: index })) }
    await writeReturnsBrowserCaches([['large', value]])
    const raw = localStorage.getItem('fc:portfolio-returns-cache:v1') ?? ''
    expect(raw.length).toBeLessThan(JSON.stringify(value).length)
    expect(JSON.parse(raw).compressedValues).toBeTruthy()
    expect((await readReturnsBrowserCache<typeof value>('large'))?.value).toEqual(value)
  })

  it('显式清理可用于登出和 401', async () => {
    mockIdentity()
    await writeReturnsBrowserCaches([['trend', { amount: 10 }]])
    expect(hasReturnsBrowserCache()).toBe(true)
    clearReturnsBrowserCache()
    expect(hasReturnsBrowserCache()).toBe(false)
  })

  it('持久配额失败时退化为会话内缓存，当前页仍可复用', async () => {
    mockIdentity()
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('quota', 'QuotaExceededError') })
    await writeReturnsBrowserCaches([['trend', { amount: 10 }]])
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()   // 未落持久存储
    expect((await readReturnsBrowserCache<{ amount: number }>('trend'))?.value.amount).toBe(10)
    setItem.mockRestore()
  })

  it('一批收益只校验一次身份，页内读取不按 key 重复请求元数据', async () => {
    mockIdentity()
    await writeReturnsBrowserCaches([['a', { n: 1 }], ['b', { n: 2 }]])
    get.mockClear()
    expect((await readReturnsBrowserCaches<{ n: number }>(['a', 'b']))?.values).toEqual({
      a: { n: 1 }, b: { n: 2 },
    })
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('取数期间事实身份变化时不把旧响应写成新 token', async () => {
    let current = 'facts-1'
    get.mockImplementation(async (path: string) => path === '/healthz'
      ? { version: 'v1' }
      : token('account-a', current))
    const value = await fetchAndCacheReturnsValue('trend', async () => {
      current = 'facts-2'
      return { amount: 10 }
    })
    expect(value).toEqual({ amount: 10 })
    expect(hasReturnsBrowserCache()).toBe(false)
  })

  it('精确收益取数期间身份变化时拒用旧响应', async () => {
    let current = 'facts-1'
    get.mockImplementation(async (path: string) => path === '/healthz'
      ? { version: 'v1' }
      : token('account-a', current))
    await expect(fetchAndCacheReturnsValue('monthly:exact', async () => {
      current = 'facts-2'
      return { history: [] }
    }, (value) => value, { requireCurrentIdentity: true })).rejects.toThrow('收益事实在取数期间已变化')
    expect(hasReturnsBrowserCache()).toBe(false)
  })
})

describe('收益缓存的退出边界', () => {
  it('退出清理内存缓存，迟到写入不能恢复旧账户缓存', async () => {
    vi.resetModules()
    const cache = await import('./returnsBrowserCache')
    const lifecycle = await import('./sessionLifecycle')
    localStorage.clear()
    mockIdentity()
    await cache.writeReturnsBrowserCaches([['trend', { amount: 10 }]])
    expect(cache.hasReturnsBrowserCache()).toBe(true)

    let finish!: (value: unknown) => void
    get.mockImplementation((path: string) => path === '/healthz'
      ? Promise.resolve({ version: 'v1' })
      : new Promise((resolve) => { finish = resolve }))
    const pending = cache.writeReturnsBrowserCaches([['trend', { amount: 20 }]])
    await vi.waitFor(() => expect(finish).toBeTypeOf('function'))
    lifecycle.beginSessionEnd()
    expect(cache.hasReturnsBrowserCache()).toBe(false)
    finish(token())
    await pending
    expect(cache.hasReturnsBrowserCache()).toBe(false)
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBeNull()
    get.mockClear()
    await cache.writeReturnsBrowserCaches([['trend', { amount: 30 }]])
    expect(get).not.toHaveBeenCalled()
  })

  it('别处切换账户只丢内存副本：不删同浏览器共用的新账户缓存，迟到写入也不落盘', async () => {
    vi.resetModules()
    const cache = await import('./returnsBrowserCache')
    const lifecycle = await import('./sessionLifecycle')
    localStorage.clear()
    sessionStorage.clear()
    mockIdentity()
    await cache.writeReturnsBrowserCaches([['trend', { amount: 10 }]])
    // 另一标签页登录 account-b 后写入的缓存
    const otherTab = JSON.stringify({ account: 'account-b', dataToken: 'facts-9', serverVersion: 'v1', values: {} })
    localStorage.setItem('fc:portfolio-returns-cache:v1', otherTab)
    // 刚自动重载过：走守门、不触发 jsdom 未实现的导航，切换收尾逻辑相同
    sessionStorage.setItem('fc:account-switch-reload-at', String(Date.now()))
    expect(lifecycle.observeAccount('account-a')).toBe(true)
    expect(lifecycle.observeAccount('account-b')).toBe(false)
    expect(lifecycle.sessionEndReason()).toBe('account_switch')
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBe(otherTab)
    get.mockClear()
    await cache.writeReturnsBrowserCaches([['trend', { amount: 30 }]])
    expect(get).not.toHaveBeenCalled()
    expect(localStorage.getItem('fc:portfolio-returns-cache:v1')).toBe(otherTab)
    // 内存副本(切换前 account-a 写入的)已丢弃
    localStorage.removeItem('fc:portfolio-returns-cache:v1')
    expect(cache.hasReturnsBrowserCache()).toBe(false)
  })
})
