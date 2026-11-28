/** @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { storageGet, storageRemove, storageSet } from './storage'

afterEach(() => vi.restoreAllMocks())

describe('localStorage 安全降级', () => {
  it('浏览器拒绝存储访问时不向应用抛错', () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new DOMException('blocked', 'SecurityError') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('blocked', 'SecurityError') })
    vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => { throw new DOMException('blocked', 'SecurityError') })
    expect(storageGet('x')).toBeNull()
    expect(storageSet('x', '1')).toBe(false)
    expect(storageRemove('x')).toBe(false)
  })
})
