// v1.6.42:「新版本可用」判定纯函数。无效值('unknown'/空)任一侧都不提示 ——
// prod FC_VERSION 漏配时后端报 unknown,不能变成永远横亘的假横幅。
import { describe, expect, it } from 'vitest'

import { shouldPromptUpdate } from './version'

describe('shouldPromptUpdate', () => {
  it('版本变化 → true', () => {
    expect(shouldPromptUpdate('v1.6.41', 'v1.6.42')).toBe(true)
  })

  it('版本相同 → false', () => {
    expect(shouldPromptUpdate('v1.6.42', 'v1.6.42')).toBe(false)
  })

  it('任一侧空串 → false', () => {
    expect(shouldPromptUpdate('', 'v1.6.42')).toBe(false)
    expect(shouldPromptUpdate('v1.6.42', '')).toBe(false)
  })

  it('任一侧 unknown → false', () => {
    expect(shouldPromptUpdate('unknown', 'v1.6.42')).toBe(false)
    expect(shouldPromptUpdate('v1.6.42', 'unknown')).toBe(false)
  })
})
