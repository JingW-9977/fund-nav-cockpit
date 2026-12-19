import { useEffect, useState } from 'react'
import { Outlet } from 'react-router-dom'
import { AuthProvider, useAuth } from './components/AuthContext'
import { MaskProvider } from './components/MaskContext'
import ErrorBoundary from './components/ErrorBoundary'
import ThemeToggle from './components/ThemeToggle'
import UserMenu from './components/UserMenu'
import { shouldPromptUpdate } from './version'

// 顶栏保留品牌与账户工具；刷新状态通过插槽保留在 Funds，主导航位于行情条下方。

// 顶栏右侧工具区:身份(/api/auth/status)落定前整体不可见但占位 —— 用户名从占位「账户」换成实名会改变
// 用户菜单宽度,右对齐的刷新钮 / 主题钮随之横移几像素;落定后一次性显示,页面上没有任何东西动。
// AuthContext 成功与失败都会置 ready,不会长期隐藏。
function HeaderTools({ version }: { version: string }) {
  const { ready } = useAuth()
  return (
    <div className={`header-tools${ready ? '' : ' is-pending'}`}>
      {/* v1.6.45:刷新按钮从 funds 工具栏移入顶栏(主题切换左侧)。数据与回调归 Funds 页
          (useFundsData),这里只放插槽,Funds 用 createPortal 注入 —— 避免把估值数据态提升到壳层。 */}
      <div id="fc-header-refresh" className="header-refresh-slot" />
      <ThemeToggle />
      <UserMenu version={version} />
    </div>
  )
}

export default function App() {
  // 顶栏版本号:挂载后异步拉 /healthz 注入(后端 git describe / FC_VERSION env),
  // 失败/未知静默不显示,顶栏照常渲染,不抛错(/healthz 无需登录,但失败也不该影响 UI)。
  const [version, setVersion] = useState<string>('')
  // v1.6.42:serverVersion 是周期(5min)/回焦探测到的最新版;与首载锚点 version 不同
  // → 服务端跨了一次部署,顶栏下给「点击刷新」横幅(长开标签页/PWA 不会自知有新版)。
  const [serverVersion, setServerVersion] = useState<string>('')
  useEffect(() => {
    const ctrl = new AbortController()
    let probeSeq = 0
    const probe = () => {
      const seq = ++probeSeq
      fetch('/healthz', { credentials: 'same-origin', signal: ctrl.signal })
        .then((r) => (r.ok ? r.json() : null))
        .then((j: { version?: string } | null) => {
          if (seq !== probeSeq) return
          const v = j?.version ?? ''
          if (v && v !== 'unknown') setVersion((prev) => prev || v) // 首个有效版本作为本页锚点
          setServerVersion(v)
        })
        .catch(() => {
          /* 网络错误 / abort:静默,顶栏不显版本号、不出横幅 */
        })
    }
    probe()
    const onVisible = () => { if (!document.hidden) probe() }
    const timer = window.setInterval(probe, 5 * 60 * 1000)
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      ctrl.abort()
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [])
  const updateReady = shouldPromptUpdate(version, serverVersion)

  return (
    // v1.9.4 #3:身份/能力单一真源 —— 顶栏 UserMenu 与各页写入口共用一次 /api/auth/status
    // v1.9.4 codex R2-P2:MaskProvider 同挂壳层 —— 壳层 UserMenu 树(安全与日志/设置弹窗)
    // 也在脱敏范围内(原挂 Funds 页,审计日志金额遮不到)
    <AuthProvider>
    <MaskProvider>
    <div className="app">
      <header className="app-header">
        <div className="brand">
          <span className="brand-name">Fund Cockpit</span>
          <span className="brand-tag">基金估值与持仓{version ? ` · ${version}` : ''}</span>
        </div>
        <HeaderTools version={version} />
      </header>
      {updateReady ? (
        <button className="update-banner" onClick={() => window.location.reload()}>
          新版本 {serverVersion} 可用，点击刷新
        </button>
      ) : null}
      <main className="app-main">
        {/* 页面内容崩了只换降级 UI,顶栏(主题 / 用户菜单)仍可用。 */}
        <ErrorBoundary label="页面">
          <Outlet />
        </ErrorBoundary>
      </main>
      {/* v1.9.40 UI-COPY:常驻页脚已移除 —— 「反馈 / GitHub」是低频入口,却在每个业务页
          底部占一行(移动端本就 display:none,等于只有桌面在付这个成本)。功能没删,
          迁到桌面 UserMenu「关于」段与移动「更多」设置面,两端各有一条可达路径。 */}
    </div>
    </MaskProvider>
    </AuthProvider>
  )
}
