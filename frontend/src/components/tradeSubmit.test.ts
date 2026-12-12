/** @vitest-environment jsdom */
// v1.14.3:买卖提交的去重标识与结果提示(./tradeSubmit)。
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../api/client'
import { observeAccount, resetAccountBinding } from '../api/sessionLifecycle'
import {
  forgetSubmitKey, isUncertainWriteError, newRequestKey, planSubmit, rememberSubmit, resetSubmitMemory, submitFailed,
  submitSucceeded, tradeErrorMessage, UNCERTAIN_SUBMIT_TTL_MS,
} from './tradeSubmit'

const KEY_FORMAT = /^[A-Za-z0-9_-]{16,64}$/

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
  localStorage.clear()
  resetAccountBinding()
  resetSubmitMemory()
})

describe('newRequestKey', () => {
  it('格式符合服务端校验，每次不同', () => {
    const keys = new Set(Array.from({ length: 50 }, () => newRequestKey()))
    expect(keys.size).toBe(50)
    for (const key of keys) expect(key).toMatch(KEY_FORMAT)
  })

  it.each([
    ['没有 randomUUID，有 getRandomValues', { getRandomValues: (b: Uint8Array) => { b.fill(171); return b } }],
    ['没有 crypto', undefined],
  ])('%s 时退回本地生成，格式不变', (_label, cryptoLike) => {
    vi.stubGlobal('crypto', cryptoLike)
    const key = newRequestKey()
    expect(key).toMatch(/^[0-9a-f]{32}$/)
    expect(key).toMatch(KEY_FORMAT)
  })
})

describe('isUncertainWriteError / tradeErrorMessage', () => {
  it.each([
    [new ApiError(408, '请求超时，请稍后重试'), true],
    [new ApiError(500, '请求失败(500)'), true],
    [new ApiError(502, '请求失败(502)'), true],
    [new TypeError('Failed to fetch'), true],
    [new SyntaxError('Unexpected token'), true],
    ['字符串异常', true],
    [new ApiError(400, '参数不对'), false],
    [new ApiError(401, '未登录'), false],
    [new ApiError(409, '冲突'), false],
    [new ApiError(422, '校验失败'), false],
    [new ApiError(429, '太频繁'), false],
  ])('%o → 不确定=%s', (error, uncertain) => {
    expect(isUncertainWriteError(error)).toBe(uncertain)
  })

  it('不确定的结果说明可能已记账、重试不重复；明确失败用服务端的话；401 不提示', () => {
    expect(tradeErrorMessage(new ApiError(408, '请求超时，请稍后重试'), '买入'))
      .toBe('没有收到服务器的回应，这笔买入可能已经记账。再点一次「确认买入」会先核对，已记过的不会重复记账。')
    expect(tradeErrorMessage(new TypeError('Failed to fetch'), '卖出'))
      .toBe('没有收到服务器的回应，这笔卖出可能已经记账。再点一次「确认卖出」会先核对，已记过的不会重复记账。')
    expect(tradeErrorMessage(new ApiError(400, '卖出份额超过持仓'), '卖出')).toBe('卖出份额超过持仓')
    expect(tradeErrorMessage(new ApiError(409, ''), '买入')).toBe('买入失败')
    expect(tradeErrorMessage(new ApiError(401, '未登录'), '买入')).toBeNull()
  })
})

describe('提交发出前记在本地，同内容重提沿用标识与请求体', () => {
  const BODY = { shares: '100', nav: '1.5', date: undefined, fee_rate: '0.0012' }
  const SAVED = 'saved-key-0123456789abcdef'
  const OWN = 'own-key-0123456789abcdef00'
  const SLOT = 'fc:uncertain-submit:buy:000001'
  const FEE = { field: 'fee_rate', edited: false }
  /** 以 key 发出过一笔(发出前记下)。 */
  const sent = (body: Record<string, unknown>, key = SAVED, soft = FEE) => {
    const plan = planSubmit('buy', '000001', body, key, soft)
    rememberSubmit('buy', '000001', plan)
    return plan
  }

  it.each(['buy', 'sell'] as const)('%s 跨周末换时段后仍回发首次请求，成功后才能再次记账', (action) => {
    const first = action === 'buy'
      ? { amount: '100', date: '2026-11-16', cutoff_mode: 'after15', fee_rate: '0.001' }
      : { nav: undefined, date: '2026-11-16', cutoff_mode: 'after15', shares: '100' }
    const soft = action === 'buy' ? FEE : undefined
    rememberSubmit(action, '000001', planSubmit(action, '000001', first, SAVED, soft))
    resetSubmitMemory()
    const next = { ...first, cutoff_mode: 'before15', ...(soft ? { fee_rate: '0.002' } : {}) }
    const retry = planSubmit(action, '000001', next, OWN, soft)
    expect(retry).toMatchObject({ key: SAVED, retry: true, body: first })
    expect(planSubmit(action, '000001', { ...next, date: '2026-11-17' }, OWN, soft).retry).toBe(false)
    submitSucceeded(action, '000001', retry)
    expect(planSubmit(action, '000001', next, OWN, soft).retry).toBe(false)
  })

  it.each(['buy', 'sell'] as const)('%s 自动日期跳到次日时能找回原请求，手动改日则独立', (action) => {
    const first = { amount: '100', date: '2026-11-16', cutoff_mode: 'before15' }
    rememberSubmit(action, '000001', planSubmit(action, '000001', first, SAVED, undefined, true))
    resetSubmitMemory()
    const next = { ...first, date: '2026-11-17', cutoff_mode: 'after15' }
    expect(planSubmit(action, '000001', next, OWN, undefined, true)).toMatchObject({ key: SAVED, body: first })
    expect(planSubmit(action, '000001', next, OWN)).toMatchObject({ key: OWN, retry: false })
  })

  it('手填成交日期和自动算出的同一日期共用首次请求', () => {
    const body = { amount: '100', date: '2026-11-16', cutoff_mode: 'after15' }
    sent(body)
    const retry = planSubmit('buy', '000001', { ...body, cutoff_mode: undefined }, OWN, FEE)
    expect(retry).toMatchObject({ key: SAVED, retry: true, body })
  })

  it('没有记录时用弹窗自己的标识和原样的请求体，不算重试', () => {
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, body: BODY, retry: false })
  })

  it('同一只基金、同一动作、内容相同才沿用', () => {
    sent(BODY)
    expect(planSubmit('buy', '000001', { ...BODY }, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })
    expect(planSubmit('buy', '000001', { ...BODY, shares: '200' }, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
    expect(planSubmit('buy', '000002', BODY, OWN, FEE).key).toBe(OWN)
    expect(planSubmit('sell', '000001', BODY, OWN, FEE).key).toBe(OWN)
  })

  it('本地只存标识、摘要、时间与费率，不存份额 / 净值 / 金额', () => {
    sent({ ...BODY, amount: '8888.88' })
    const raw = localStorage.getItem(SLOT) as string
    const stored = JSON.parse(raw) as Record<string, unknown>[]
    expect(stored).toHaveLength(1)
    expect(Object.keys(stored[0]).sort()).toEqual(['at', 'digest', 'key', 'soft'])
    expect(stored[0].soft).toBe('0.0012')
    for (const secret of ['"100"', '1.5', '8888.88']) expect(raw).not.toContain(secret)
  })

  // fix_incremental P1:首次在默认费率到之前提交(请求体没有费率)并超时，重开后费率已自动预填 —— 仍是同一笔，
  //   而且重发的请求体得和当时一样(服务端按内容核对同一标识)。
  it.each([
    ['当时没带费率，现在自动预填了', { ...BODY, fee_rate: undefined }, BODY, { shares: '100', nav: '1.5', date: undefined }],
    ['当时带的是自动预填的费率，现在还没预填', BODY, { ...BODY, fee_rate: undefined }, BODY],
    ['默认费率换了一档', BODY, { ...BODY, fee_rate: '0.0015' }, BODY],
  ])('自动预填的费率不让同一笔变成新标识:%s', (_label, first, second, resent) => {
    sent(first)
    const plan = planSubmit('buy', '000001', second, OWN, FEE)
    expect(plan).toMatchObject({ key: SAVED, retry: true })
    expect(JSON.stringify(plan.body)).toBe(JSON.stringify(resent))
  })

  it('用户亲手改的费率与当时发出的不同 = 另一笔；改回相同的值仍是同一笔', () => {
    sent(BODY)
    const edited = { field: 'fee_rate', edited: true }
    expect(planSubmit('buy', '000001', { ...BODY, fee_rate: '0.002' }, OWN, edited)).toMatchObject({ key: OWN, retry: false })
    expect(planSubmit('buy', '000001', { ...BODY, fee_rate: undefined }, OWN, edited).key).toBe(OWN)
    expect(planSubmit('buy', '000001', { ...BODY }, OWN, edited)).toMatchObject({ key: SAVED, retry: true })
  })

  it('没有软字段的提交(卖出)整份请求体都算内容', () => {
    const body = { shares: '10', nav: '1.5', redeem_fee_rate: '0.005' }
    rememberSubmit('sell', '000001', planSubmit('sell', '000001', body, SAVED))
    expect(planSubmit('sell', '000001', { ...body }, OWN)).toMatchObject({ key: SAVED, body, retry: true })
    expect(planSubmit('sell', '000001', { ...body, redeem_fee_rate: '0.01' }, OWN).key).toBe(OWN)
  })

  it('同一个弹窗里改了内容再提交:还是弹窗的标识，并标明这个标识发过', () => {
    sent(BODY, OWN)
    expect(planSubmit('buy', '000001', { ...BODY, shares: '200' }, OWN, FEE)).toMatchObject({ key: OWN, retry: true })
  })

  it('换了账户不沿用', () => {
    observeAccount('alice')
    sent(BODY)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(SAVED)
    resetAccountBinding()
    observeAccount('bob')
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(OWN)
  })

  it('过期后按新的一笔处理', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-11-10T10:00:00+08:00'))
    sent(BODY)
    vi.setSystemTime(Date.now() + UNCERTAIN_SUBMIT_TTL_MS - 1)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(SAVED)
    vi.setSystemTime(Date.now() + 1)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(OWN)
  })

  it('同一只基金可以同时记着几笔，超出容量丢最早的', () => {
    for (let i = 0; i < 9; i++) sent({ ...BODY, shares: String(100 + i) }, `key-${i}-0123456789abcdef`)
    expect(planSubmit('buy', '000001', { ...BODY, shares: '100' }, OWN, FEE).key).toBe(OWN)        // 最早的一笔被挤出
    expect(planSubmit('buy', '000001', { ...BODY, shares: '101' }, OWN, FEE).key).toBe('key-1-0123456789abcdef')
    expect(planSubmit('buy', '000001', { ...BODY, shares: '108' }, OWN, FEE).key).toBe('key-8-0123456789abcdef')
  })

  it('已经记着的那笔再发一次不重复记、不刷新时间', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-11-10T10:00:00+08:00'))
    sent(BODY)
    const before = localStorage.getItem(SLOT)
    vi.setSystemTime(Date.now() + 60_000)
    sent(BODY, OWN)                                    // 沿用 SAVED
    expect(localStorage.getItem(SLOT)).toBe(before)
  })

  it('forgetSubmitKey 只清这个标识', () => {
    sent(BODY)
    sent({ ...BODY, shares: '200' }, OWN)
    forgetSubmitKey('buy', '000001', SAVED)
    expect(planSubmit('buy', '000001', BODY, 'x'.repeat(20), FEE).key).toBe('x'.repeat(20))
    expect(planSubmit('buy', '000001', { ...BODY, shares: '200' }, 'x'.repeat(20), FEE).key).toBe(OWN)
    forgetSubmitKey('buy', '000001', OWN)
    expect(localStorage.getItem(SLOT)).toBeNull()
  })

  it.each([
    ['不是 JSON', '{oops'],
    ['不是数组', '{"key":"saved-key-0123456789abcdef"}'],
    ['标识格式不对', JSON.stringify([{ key: 'bad key', digest: 'x', at: 1 }])],
    ['时间在未来', JSON.stringify([{ key: 'saved-key-0123456789abcdef', digest: 'x', at: 9e15 }])],
    ['字段类型不对', JSON.stringify([{ key: 'saved-key-0123456789abcdef', digest: 1, at: 'now' }, null, 'x'])],
    ['费率不是字符串', JSON.stringify([{ key: 'saved-key-0123456789abcdef', digest: 'x', at: 1, soft: 0.5 }])],
  ])('本地内容%s时当作没有记录', (_label, raw) => {
    localStorage.setItem(SLOT, raw)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
    sent(BODY)                                          // 之后照常可写
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(SAVED)
  })

  // 旧版本审查 P2 的余项:本地存储用不了时，同一弹窗里再点一次曾经不带「发过」的标记 ——
  //   服务端的去重记录恰好丢了的话，这次重提会被当作新的一笔。
  const denied = () => { throw new DOMException('denied', 'SecurityError') }

  it('本地存储不可用时记在页面内存里:这个页面内照样沿用并标明重试，不抛异常', () => {
    vi.stubGlobal('localStorage', { getItem: denied, setItem: denied, removeItem: denied })
    const plan = sent(BODY)
    expect(planSubmit('buy', '000001', { ...BODY }, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })       // 重开弹窗
    sent({ ...BODY, shares: '200' }, OWN)
    expect(planSubmit('buy', '000001', { ...BODY, shares: '200' }, OWN, FEE)).toMatchObject({ key: OWN, retry: true })   // 同一弹窗再点
    submitFailed('buy', '000001', plan, new ApiError(408, '请求超时，请稍后重试'))
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(SAVED)
    submitSucceeded('buy', '000001', plan)                 // 结果明确:不再沿用
    const fresh = 'fresh-key-0123456789abcdef'
    expect(planSubmit('buy', '000001', BODY, fresh, FEE)).toMatchObject({ key: fresh, retry: false })
    expect(planSubmit('buy', '000001', { ...BODY, shares: '200' }, fresh, FEE).key).toBe(OWN)          // 另一笔还记着
  })

  it('只是写不进去(配额已满)时:这个页面新记的叠在存储里读得到的内容上', () => {
    const stale = JSON.stringify([{ key: 'stale-key-0123456789abcdef', digest: 'x', at: Date.now() - 1000 }])
    vi.stubGlobal('localStorage', { getItem: () => stale, setItem: denied, removeItem: denied })
    const plan = sent(BODY)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })
    submitSucceeded('buy', '000001', plan)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
  })

  it('本地存储恢复可用后以存储为准，内存里的退路记录随之停用', () => {
    vi.stubGlobal('localStorage', { getItem: denied, setItem: denied, removeItem: denied })
    sent(BODY)
    vi.unstubAllGlobals()
    expect(localStorage.getItem(SLOT)).toBeNull()
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })     // 还没写成功过:仍认内存
    sent({ ...BODY, shares: '200' }, OWN)                  // 这次写成功:内存里记着的连同新的一起落进存储
    expect(JSON.parse(localStorage.getItem(SLOT) ?? '[]')).toHaveLength(2)
    localStorage.clear()                                   // 此后以存储为准(别的标签页清掉的记录不会从内存里复活)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
  })

  // fix_incremental 第三轮 P1:页面内存里留的若是整组内容的快照，会看不到别的标签页后来记下的提交，恢复写入时
  //   还会把它们盖掉、把别的标签页已经清掉的标识写回去。两个标签页 = 两份模块实例，共用同一个存储。
  describe('两个标签页共用存储，其中一个一度写不进去', () => {
    const OTHER = 'other-page-key-0123456789ab'
    const FRESH = 'fresh-key-0123456789abcdef'
    const BODY_B = { ...BODY, shares: '300' }
    const BODY_C = { ...BODY, shares: '400' }
    let blocked = false
    let unreadable = false

    /** 存储读得到(`unreadable` 期间除外)；`blocked` 期间写不进去、也删不掉。返回真实的存储。 */
    const shareStorage = () => {
      const real = localStorage
      blocked = false
      unreadable = false
      const full = () => { throw new DOMException('full', 'QuotaExceededError') }
      vi.stubGlobal('localStorage', {
        getItem: (key: string) => { if (unreadable) denied(); return real.getItem(key) },
        setItem: (key: string, value: string) => { if (blocked) full(); real.setItem(key, value) },
        removeItem: (key: string) => { if (blocked) full(); real.removeItem(key) },
      })
      return real
    }
    const openOtherPage = async () => { vi.resetModules(); return await import('./tradeSubmit') }

    it('这个页面写不进去之后，别的页面新记的提交照样认得', async () => {
      shareStorage()
      const other = await openOtherPage()
      blocked = true
      sent(BODY)                                           // 本页:写不进去，留在页面内存里
      blocked = false
      other.rememberSubmit('buy', '000001', other.planSubmit('buy', '000001', BODY_B, OTHER, FEE))
      expect(planSubmit('buy', '000001', { ...BODY_B }, OWN, FEE)).toMatchObject({ key: OTHER, retry: true })
      expect(planSubmit('buy', '000001', { ...BODY }, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })
    })

    it('这个页面恢复写入时不盖掉别的页面新记的提交', async () => {
      shareStorage()
      const other = await openOtherPage()
      blocked = true
      sent(BODY)
      blocked = false
      other.rememberSubmit('buy', '000001', other.planSubmit('buy', '000001', BODY_B, OTHER, FEE))
      sent(BODY_C, OWN)                                    // 本页这次写成功
      // 另一个页面只读得到存储:三笔都在
      expect(other.planSubmit('buy', '000001', { ...BODY_B }, FRESH, FEE).key).toBe(OTHER)
      expect(other.planSubmit('buy', '000001', { ...BODY }, FRESH, FEE).key).toBe(SAVED)
      expect(other.planSubmit('buy', '000001', { ...BODY_C }, FRESH, FEE).key).toBe(OWN)
    })

    it('别的页面已经清掉的标识不会被这个页面写回去', async () => {
      shareStorage()
      const other = await openOtherPage()
      const theirs = other.planSubmit('buy', '000001', BODY_B, OTHER, FEE)
      other.rememberSubmit('buy', '000001', theirs)        // 存储里先有别的页面的一笔
      blocked = true
      sent(BODY)                                           // 本页写不进去
      blocked = false
      other.submitSucceeded('buy', '000001', theirs)       // 那一笔有了结果，别的页面把它清掉
      sent(BODY_C, OWN)                                    // 本页恢复写入
      expect(planSubmit('buy', '000001', { ...BODY_B }, FRESH, FEE)).toMatchObject({ key: FRESH, retry: false })
      expect(other.planSubmit('buy', '000001', { ...BODY_B }, FRESH, FEE)).toMatchObject({ key: FRESH, retry: false })
      expect(other.planSubmit('buy', '000001', { ...BODY }, FRESH, FEE).key).toBe(SAVED)      // 本页那笔照样落进了存储
    })

    it('本页清掉的标识在删不掉存储期间不再沿用，恢复写入后从存储里去掉', () => {
      const real = shareStorage()
      const plan = sent(BODY)                              // 写成功:在存储里
      blocked = true
      submitSucceeded('buy', '000001', plan)               // 删不掉:记在页面内存里
      expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
      sent(BODY, OWN)                                      // 同样内容的新一笔:仍写不进去
      expect(planSubmit('buy', '000001', BODY, FRESH, FEE)).toMatchObject({ key: OWN, retry: true })
      blocked = false
      sent(BODY_C, FRESH)
      const keys = (JSON.parse(real.getItem(SLOT) ?? '[]') as Array<{ key: string }>).map((entry) => entry.key)
      expect(keys).toEqual([OWN, FRESH])
    })

    // fix_incremental 第四轮 P2:删除标记曾按个数淘汰(只留最近 64 个) —— 存储里还记着的旧标识，标记被挤掉之后又会
    //   被沿用:内容相同的新一笔带着它发出去，服务端当成旧的那笔回放，新的一笔漏记。
    it('删不掉存储期间完成再多笔，存储里那笔已有结果的标识也不再沿用', () => {
      const real = shareStorage()
      const plan = sent(BODY)                              // 写成功:在存储里
      blocked = true
      submitSucceeded('buy', '000001', plan)               // 有了结果，但删不掉
      for (let i = 0; i < 80; i++) {                       // 同一槽位又完成 80 笔别的提交，都写不进去
        submitSucceeded('buy', '000001', sent({ ...BODY, shares: String(1000 + i) }, `done-${i}-0123456789abcdef`))
      }
      expect(JSON.parse(real.getItem(SLOT) ?? '[]')).toHaveLength(1)          // 旧的那笔还在存储里
      expect(planSubmit('buy', '000001', { ...BODY }, FRESH, FEE)).toMatchObject({ key: FRESH, retry: false })
      blocked = false
      sent(BODY_C, FRESH)                                  // 恢复写入:旧的那笔随之从存储里去掉
      const keys = (JSON.parse(real.getItem(SLOT) ?? '[]') as Array<{ key: string }>).map((entry) => entry.key)
      expect(keys).toEqual([FRESH])
    })

    it('存储一时读不了的期间删除标记一个都不丢，读得到之后那笔照样不沿用', () => {
      shareStorage()
      const plan = sent(BODY)                              // 写成功:在存储里
      blocked = true
      submitSucceeded('buy', '000001', plan)               // 有了结果，但删不掉
      unreadable = true
      submitSucceeded('buy', '000001', sent(BODY_B, OTHER))   // 读不了的期间又完成一笔:确认不了存储里还有没有那个标识
      unreadable = false
      expect(planSubmit('buy', '000001', { ...BODY }, FRESH, FEE)).toMatchObject({ key: FRESH, retry: false })
    })
  })

  it('成功后清掉', () => {
    submitSucceeded('buy', '000001', sent(BODY))
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(OWN)
    expect(localStorage.getItem(SLOT)).toBeNull()
  })

  // fix_incremental P2:此前只在捕获到错误之后才记，请求返回前刷新页面 / 关掉 App 就没有记录
  it('发出之后、返回之前:记录已经在', () => {
    sent(BODY)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })
  })

  it.each([
    ['超时', new ApiError(408, '请求超时，请稍后重试')],
    ['断网', new TypeError('Failed to fetch')],
    ['服务端 500', new ApiError(500, '请求失败(500)')],
  ])('结果不确定(%s):留着', (_label, error) => {
    submitFailed('buy', '000001', sent(BODY), error)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(SAVED)
  })

  it.each([
    ['校验失败 400', new ApiError(400, '份额不合法')],
    ['限流 429', new ApiError(429, '操作过于频繁')],
    ['别的 409', new ApiError(409, '持仓表处于损坏态(decode_error)')],
  ])('头一回发出就明确失败(%s):清掉', (_label, error) => {
    submitFailed('buy', '000001', sent(BODY), error)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
  })

  // fix_incremental 第二轮 P1:会话在请求途中结束(别处退出 / 换了账户)时，请求层在收到回应之后本地抛 401 ——
  //   服务端可能已经记了账，401 不能当作「明确没有写入」。
  it.each([
    ['未登录', new ApiError(401, '未登录')],
    ['账户已切换', new ApiError(401, '账户已切换')],
  ])('401(%s)不清记录:头一回发出也留着', (_label, error) => {
    submitFailed('buy', '000001', sent(BODY), error)
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: SAVED, retry: true })
  })

  it.each([
    '上一次提交已经记账，这次内容不同、没有再提交；请关闭弹窗，刷新后核对流水',
    '上一次提交的结果无法确认；请关闭弹窗，刷新后核对流水，确认没有记账再重新提交',
    '上一次提交的记录已经清掉，无法核对是否已记账；请关闭弹窗，刷新后核对流水，确认没有记账再重新提交',
  ])('重试时:别的明确失败保留，服务端答复去核对流水才清掉:%s', (detail) => {
    sent(BODY)
    for (const kept of [new ApiError(400, '份额不合法'), new ApiError(429, '操作过于频繁'), new ApiError(401, '未登录'),
      new ApiError(409, '持仓表处于损坏态(decode_error)')]) {
      const retry = sent(BODY, OWN)
      expect(retry).toMatchObject({ key: SAVED, retry: true })
      submitFailed('buy', '000001', retry, kept)
      expect(planSubmit('buy', '000001', BODY, OWN, FEE).key).toBe(SAVED)
    }
    submitFailed('buy', '000001', sent(BODY, OWN), new ApiError(409, detail))
    expect(planSubmit('buy', '000001', BODY, OWN, FEE)).toMatchObject({ key: OWN, retry: false })
  })
})
