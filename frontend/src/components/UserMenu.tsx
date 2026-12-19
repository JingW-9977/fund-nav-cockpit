import { useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import { beginSessionEnd, isSessionEnding, redirectToLogin } from '../api/sessionLifecycle'
import { clearReturnsBrowserCache } from '../api/returnsBrowserCache'
import { PROJECT_ISSUES_URL, PROJECT_REPO_URL } from '../aboutLinks'
import { useAuth } from './AuthContext'
import ChangePasswordModal from './ChangePasswordModal'
import SecurityModal from './SecurityModal'
import SettingsModal from './SettingsModal'
import { useMediaQuery } from '../useMediaQuery'

// 顶栏用户菜单:展示当前登录账户 + 登出 + 设置入口。
// 用户名和密码用于登录；桌面菜单和移动设置面共用改密弹窗。
// 请求由 ChangePasswordModal 发送到后端改密接口。
// v1.9.4 #3:身份改走 AuthContext 单一真源(此前这里自拉 status 且把 role 丢了);
// read_only 隐藏「修改密码」(后端 403,入口留着是死路)。
export default function UserMenu({ version }: { version?: string }) {
  const { user, role, canWrite, expiresAt } = useAuth()
  const isMobile = useMediaQuery('(max-width: 640px)')
  const [open, setOpen] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  const [showChangePwd, setShowChangePwd] = useState(false)
  const [showSecurity, setShowSecurity] = useState(false)
  const [loggingOut, setLoggingOut] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)

  // v1.6.42:会话临期预警 —— session TTL 固定不滑动(web/auth.py),到点突然被踢很突兀。
  // 剩余 <1h:头像亮角标 + 菜单内倒计时行;每分钟重算一次剩余。
  const [nowTick, setNowTick] = useState(() => Date.now())
  useEffect(() => {
    const t = window.setInterval(() => setNowTick(Date.now()), 60_000)
    return () => window.clearInterval(t)
  }, [])
  const remainMs = expiresAt != null ? expiresAt * 1000 - nowTick : null
  const sessionExpiring = remainMs != null && remainMs > 0 && remainMs < 3_600_000
  const remainMin = remainMs != null && sessionExpiring ? Math.max(1, Math.round(remainMs / 60_000)) : 0

  // 点击菜单外区域 / 按 Esc 关闭(v1.6.17:补 Esc,与项目其它浮层一致,键盘用户可关)
  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { setOpen(false); triggerRef.current?.focus() }
    }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const logout = async () => {
    if (loggingOut || isSessionEnding()) return
    setLoggingOut(true)
    beginSessionEnd()
    clearReturnsBrowserCache()
    try {
      await api.post('/api/logout')
    } catch {
      // 网络失败 / 超时仍离开账户；登出请求由 client 保留默认超时。
    } finally {
      redirectToLogin()
    }
  }

  const label = user ?? '账户'
  const initial = (user ?? '?').trim().charAt(0).toUpperCase()
  const accountRole = !user ? '未登录' : role === 'read_only' ? '只读账户' : role === 'admin' ? '管理员账户' : '普通账户'

  // 菜单项随菜单一起卸载：先把焦点交回头像按钮，弹窗关闭后才有稳定的入口可回。
  const openFromMenu = (show: (open: boolean) => void) => {
    setOpen(false)
    triggerRef.current?.focus()
    show(true)
  }

  const focusMenuEdge = (last = false) => {
    window.setTimeout(() => {
      const items = Array.from(ref.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)') ?? [])
      const target = last ? items[items.length - 1] : items[0]
      target?.focus()
    }, 0)
  }

  const onMenuKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    // v1.9.40:「关于」段是 <a role="menuitem">,键盘漫游要一起算进来 → 取 HTMLElement
    const items = Array.from(e.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)'))
    if (items.length === 0) return
    const current = items.indexOf(document.activeElement as HTMLElement)
    let next: number | null = null
    if (e.key === 'ArrowDown') next = current < 0 ? 0 : (current + 1) % items.length
    else if (e.key === 'ArrowUp') next = current < 0 ? items.length - 1 : (current - 1 + items.length) % items.length
    else if (e.key === 'Home') next = 0
    else if (e.key === 'End') next = items.length - 1
    if (next == null) return
    e.preventDefault()
    items[next].focus()
  }

  return (
    <div className="user-menu" ref={ref}>
      {/* v1.9.4 codex R2-P2:≤640 隐藏 .user-name 后,可访问名会退化成头像单字母 —— 显式 aria-label */}
      <button ref={triggerRef} className="user-trigger" onClick={() => setOpen((v) => !v)}
        onKeyDown={(e) => {
          if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault(); setOpen(true); focusMenuEdge(e.key === 'ArrowUp')
          }
        }}
        aria-haspopup="menu" aria-expanded={open}
        aria-label={user ? `${user} 账户菜单` : '账户菜单'}>
        <span className="user-avatar">{initial}</span>
        <span className="user-name">{label}</span>
        {sessionExpiring ? <span className="user-dot" aria-hidden="true" /> : null}
      </button>
      {open ? (
        <div className="user-pop" role="menu" aria-label="账户操作" onKeyDown={onMenuKeyDown}>
          <div className="user-pop-head">
            <div className="user-pop-email">{user ?? '未登录'}</div>
            <div className="user-pop-sub">{accountRole}</div>
            {version && <div className="user-pop-version">当前版本 {version}</div>}
          </div>
          {sessionExpiring ? (
            <div className="session-warn">⏳ 会话将于约 {remainMin} 分钟后过期,届时需重新登录</div>
          ) : null}
          {/* v1.9.42:手机顶部头像只承载账户身份与退出；设置、数据、安全、反馈统一走
              底栏「更多 / 设置」，避免同一批入口在两个面板重复。桌面没有底栏，保留完整菜单。 */}
          {!isMobile ? (
            <>
              {/* v1.9.5:菜单项 emoji 前缀删除，无 emoji 字体的环境不再出现方框。 */}
              <button className="menu-item" role="menuitem" onClick={() => openFromMenu(setShowSettings)}>
                数据与设置
              </button>
              {canWrite ? (
                <button className="menu-item" role="menuitem" onClick={() => openFromMenu(setShowChangePwd)}>
                  修改密码
                </button>
              ) : null}
              <button className="menu-item" role="menuitem" onClick={() => openFromMenu(setShowSecurity)}>
                安全与日志
              </button>
              {/* v1.9.40 UI-COPY:原常驻页脚的「反馈 / GitHub」迁到低频菜单。 */}
              <div className="menu-sep" role="separator" />
              <a className="menu-item menu-item-link" role="menuitem" href={PROJECT_ISSUES_URL}
                target="_blank" rel="noopener noreferrer" onClick={() => setOpen(false)}>
                反馈 / 提问题
              </a>
              <a className="menu-item menu-item-link" role="menuitem" href={PROJECT_REPO_URL}
                target="_blank" rel="noopener noreferrer" onClick={() => setOpen(false)}>
                GitHub 项目主页
              </a>
              <div className="menu-sep" role="separator" />
            </>
          ) : null}
          <button className="menu-item danger" role="menuitem" onClick={() => void logout()} disabled={loggingOut}>
            {loggingOut ? '登出中…' : '登出'}
          </button>
        </div>
      ) : null}
      {showSettings ? <SettingsModal onClose={() => setShowSettings(false)} /> : null}
      {showChangePwd ? <ChangePasswordModal onClose={() => setShowChangePwd(false)} /> : null}
      {showSecurity ? <SecurityModal onClose={() => setShowSecurity(false)} /> : null}
    </div>
  )
}
