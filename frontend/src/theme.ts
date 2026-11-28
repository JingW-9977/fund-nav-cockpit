// 明暗主题:三态偏好(system/light/dark)。v1.1.0 起默认深色(dark-first 视觉,
// 对齐"驾驶舱"霓虹风格);用户可一键切 light/system,选择持久化在 localStorage。
// 解析后的实际主题写到 <html data-theme="...">,CSS 据此切换变量。
import { useEffect, useState } from 'react'
import { storageGet, storageSet } from './storage'

export type ThemePref = 'system' | 'light' | 'dark'

const KEY = 'fc-theme'
const mql = () => window.matchMedia('(prefers-color-scheme: light)')

export function getStoredPref(): ThemePref {
  const v = storageGet(KEY)
  // 无存储偏好(首次访问)→ 默认 dark;已存过 system/light/dark 则尊重用户选择。
  return v === 'light' || v === 'dark' || v === 'system' ? v : 'dark'
}

export function resolveTheme(pref: ThemePref): 'light' | 'dark' {
  if (pref === 'system') return mql().matches ? 'light' : 'dark'
  return pref
}

/** 把解析后的实际主题写到 <html data-theme>。在 main.tsx 启动时先调一次防闪烁。 */
export function applyTheme(pref: ThemePref): void {
  const resolved = resolveTheme(pref)
  document.documentElement.dataset.theme = resolved
  document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')
    ?.setAttribute('content', resolved === 'light' ? '#eef2f7' : '#0b1120')
  document.querySelector<HTMLMetaElement>('meta[name="apple-mobile-web-app-status-bar-style"]')
    ?.setAttribute('content', resolved === 'light' ? 'default' : 'black-translucent')
}

/** 组件侧:读/写偏好 + 跟随系统时监听系统切换。 */
export function useTheme(): { pref: ThemePref; setPref: (p: ThemePref) => void } {
  const [pref, setPref] = useState<ThemePref>(getStoredPref)
  useEffect(() => {
    applyTheme(pref)
    storageSet(KEY, pref)
    if (pref !== 'system') return
    // 仅"跟随系统"时随系统明暗变化实时跟动
    const mq = mql()
    const onChange = () => applyTheme('system')
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [pref])
  return { pref, setPref }
}
