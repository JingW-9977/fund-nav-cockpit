import type { ReactNode } from 'react'
import { useTheme, type ThemePref } from '../theme'

// 主题切换:单按钮循环 跟随系统 → 亮 → 暗 → 跟随系统。图标即当前态,title 提示下一步。
// v1.9.5:emoji 图标(🖥/☀/🌙)→ 内联 SVG(currentColor)—— 无 emoji 字体的环境(Linux
// Chrome 实测)渲染成空方框,且各平台 emoji 风格不一;SVG 跨系统稳定(MobileBar v1.9.4 同模式)。
const NEXT: Record<ThemePref, ThemePref> = { system: 'light', light: 'dark', dark: 'system' }
const SVG_ATTRS = {
  width: 16, height: 16, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
  strokeWidth: 2, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true,
} as const
const ICON: Record<ThemePref, ReactNode> = {
  system: (
    <svg {...SVG_ATTRS}>
      <rect x="2" y="3" width="20" height="14" rx="2" />
      <line x1="8" y1="21" x2="16" y2="21" />
      <line x1="12" y1="17" x2="12" y2="21" />
    </svg>
  ),
  light: (
    <svg {...SVG_ATTRS}>
      <circle cx="12" cy="12" r="5" />
      <line x1="12" y1="1" x2="12" y2="3" />
      <line x1="12" y1="21" x2="12" y2="23" />
      <line x1="4.22" y1="4.22" x2="5.64" y2="5.64" />
      <line x1="18.36" y1="18.36" x2="19.78" y2="19.78" />
      <line x1="1" y1="12" x2="3" y2="12" />
      <line x1="21" y1="12" x2="23" y2="12" />
      <line x1="4.22" y1="19.78" x2="5.64" y2="18.36" />
      <line x1="18.36" y1="5.64" x2="19.78" y2="4.22" />
    </svg>
  ),
  dark: (
    <svg {...SVG_ATTRS}>
      <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
    </svg>
  ),
}
const LABEL: Record<ThemePref, string> = { system: '跟随系统', light: '亮色', dark: '暗色' }

export default function ThemeToggle() {
  const { pref, setPref } = useTheme()
  return (
    <button
      className="icon-btn theme-toggle"
      onClick={() => setPref(NEXT[pref])}
      title={`主题:${LABEL[pref]}(点击切到${LABEL[NEXT[pref]]})`}
      aria-label={`主题:${LABEL[pref]}`}
    >
      {ICON[pref]}
    </button>
  )
}
