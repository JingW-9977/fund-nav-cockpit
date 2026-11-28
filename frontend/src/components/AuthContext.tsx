import { createContext, useContext, useEffect, useState, useSyncExternalStore, type ReactNode } from 'react'
import { isSessionEnding, observeAccount, resetAccountBinding, sessionEndReason, subscribeSessionEnd } from '../api/sessionLifecycle'
import { fetchAuthStatus } from '../api/authRole'
import type { AuthStatus } from '../api/types'

/** v1.9.4 #3:登录身份/能力单一真源。
 *  后端 web/auth.py 对 read_only 角色除 /api/logout 外拦截一切写操作(403),但前端此前
 *  没有能力模型 —— 只读用户看得到添加/买卖/编辑/删除/恢复备份/修改密码等全部写入口,
 *  点进去必然 403 死路。App 壳层挂 Provider 拉一次 /api/auth/status,写入口消费 canWrite
 *  决定隐藏(纯展示层门控,权限真源仍在后端)。
 *
 *  三态(v1.9.4 codex R2-P2):
 *  - loading(ready=false,status 在途):canWrite=false **fail-closed** —— 堵住慢请求窗口
 *    (只读用户短暂看到写入口、SearchAddBar 提前外呼 fund-search);普通用户 status 通常
 *    数十 ms 即落定,入口闪现代价可接受。
 *  - 成功落定:canWrite = role !== 'read_only'。
 *  - 失败落定:fail-open(canWrite=true)—— 自托管环境瞬时网络错不该锁死 UI,只读用户最坏
 *    回到「入口可见但 403」的旧行为,后端兜底不破防(维持 R1 拍板)。
 *  管理员能力只认已登录且明确 role=admin；缺失身份或角色不开放系统设置。 */
export interface AuthCaps {
  user: string | null
  role: AuthStatus['role'] | null
  canWrite: boolean
  isAdmin: boolean
  /** 会话到期时间(epoch 秒);未知为 null。UserMenu 临期预警消费。 */
  expiresAt: number | null
  /** status 是否已落定(成功或失败)。false = 在途,写入口 fail-closed。 */
  ready: boolean
}

/** 无 Provider 时的兜底(测试/降级场景):视为已落定 + 可写,行为等同旧结构。 */
const DEFAULT_CAPS: AuthCaps = { user: null, role: null, canWrite: true, isAdmin: false, expiresAt: null, ready: true }

/** Provider 初始态:在途 fail-closed。 */
const LOADING_CAPS: AuthCaps = { user: null, role: null, canWrite: false, isAdmin: false, expiresAt: null, ready: false }

const AuthContext = createContext<AuthCaps>(DEFAULT_CAPS)

export const useAuth = () => useContext(AuthContext)

export function AuthProvider({ children }: { children: ReactNode }) {
  const ending = useSyncExternalStore(subscribeSessionEnd, isSessionEnding)
  const [caps, setCaps] = useState<AuthCaps>(LOADING_CAPS)
  useEffect(() => {
    let alive = true
    // fetchAuthStatus 模块级单次缓存(v1.9.0)—— 与其它零散消费方共享同一次请求
    fetchAuthStatus()
      .then((s) => {
        if (!alive) return
        // v1.12.41:顶栏身份与本页数据必须是同一账户；与先到的 API 响应账户不同即整页重载。
        if (s.logged_in && !observeAccount(s.user)) return
        setCaps({
          user: s.logged_in ? (s.user ?? null) : null,
          role: s.role ?? null,
          canWrite: s.role !== 'read_only',
          isAdmin: s.logged_in === true && s.role === 'admin',
          expiresAt: s.logged_in && s.expires_at ? s.expires_at : null,
          ready: true,
        })
      })
      .catch(() => {
        // 失败落定 fail-open:不打断主视图、不锁死 UI(后端仍是真闸);ready=true 结束 fail-closed 窗口
        if (alive) setCaps({ ...DEFAULT_CAPS })
      })
    return () => {
      alive = false
      resetAccountBinding()
    }
  }, [])
  // 卸载业务树会清理轮询、唤醒监听与在途请求，并立即收起旧账户金额。
  if (ending) {
    return sessionEndReason() === 'account_switch'
      ? (
        <main className="app-main" role="status">
          账户已在其他页面切换，正在重新载入… <button type="button" className="btn btn-sm" onClick={() => window.location.reload()}>重新载入</button>
        </main>
      )
      : <main className="app-main" role="status">正在离开账户，返回登录页… <a href="/login">前往登录页</a></main>
  }
  return <AuthContext.Provider value={caps}>{children}</AuthContext.Provider>
}
