/** @vitest-environment jsdom */
import { afterEach, describe, expect, it } from 'vitest'
import { applyTheme } from './theme'

afterEach(() => {
  document.documentElement.removeAttribute('data-theme')
  document.head.innerHTML = ''
})

describe('applyTheme', () => {
  it('同步 html data-theme 与移动浏览器 theme-color', () => {
    const meta = document.createElement('meta')
    meta.name = 'theme-color'
    document.head.appendChild(meta)
    const apple = document.createElement('meta')
    apple.name = 'apple-mobile-web-app-status-bar-style'
    document.head.appendChild(apple)
    applyTheme('light')
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(meta.content).toBe('#eef2f7')
    expect(apple.content).toBe('default')
    applyTheme('dark')
    expect(meta.content).toBe('#0b1120')
    expect(apple.content).toBe('black-translucent')
  })
})
