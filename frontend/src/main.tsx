import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import App from './App'
import ErrorBoundary from './components/ErrorBoundary'
import Funds from './pages/Funds'
import { applyTheme, getStoredPref } from './theme'
import './styles/global.css'

// 首屏前先落实主题(v1.1.0 起默认深色),避免暗/亮切换闪烁。
applyTheme(getStoredPref())

// v1.1.0 ⑤ PWA:注册 Service Worker(仅缓存指纹化 /assets/*,导航/API 一律走网络 → 尊重鉴权)。
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch(() => { /* 注册失败不影响应用 */ })
  })
}

// M7:SPA 切到根 /(删旧 vanilla UI)。basename=/ 与 vite base=/ 对齐。旧 /lab 书签(后端 301 已于 2026-10 删除):
// 未登录时后端 SPA 兜底 303 到 /login,已登录时返回 SPA,由下方 path="*" 导航回 /。
ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    {/* 最外层兜底:连应用外壳(顶栏 / UserMenu / 主题)都崩了也不白屏。 */}
    <ErrorBoundary>
      <BrowserRouter basename="/">
        <Routes>
          <Route path="/" element={<App />}>
            {/* 单页 + tab:/ 默认全部,/portfolio 进持仓 tab(旧书签兼容) */}
            <Route index element={<Funds initialTab="all" />} />
            <Route path="portfolio" element={<Funds initialTab="holding" />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Route>
        </Routes>
      </BrowserRouter>
    </ErrorBoundary>
  </React.StrictMode>,
)
