// 本页进入登出 / 会话失效后不再恢复；重新登录会加载新文档，重新初始化状态。
let ending = false
let redirecting = false
let loginReason: 'password_changed' | undefined
const listeners = new Set<() => void>()

/** 本页为什么停止业务：登出 / 会话失效，或同一浏览器另一标签页切换了账户(v1.12.41)。 */
export type SessionEndReason = 'logout' | 'account_switch'
let endReason: SessionEndReason = 'logout'

export const isSessionEnding = () => ending
export const sessionEndReason = (): SessionEndReason => endReason

export function subscribeSessionEnd(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

function endSession(reason: SessionEndReason): void {
  if (ending) return
  ending = true
  endReason = reason
  // 登出清掉本机收益缓存(returnsBrowserCache 的订阅同口径);切换账户不清 —— 缓存按服务端账户身份校验，
  // 另一标签页可能刚写入新账户的。
  if (reason === 'logout') {
    try { window.localStorage.removeItem('fc:portfolio-returns-cache:v1') } catch { /* 存储不可用不阻断退出 */ }
  }
  for (const listener of listeners) listener()
}

/** 先停业务页面与请求，再等待登出响应或登录页导航，避免慢导航期间继续轮询。 */
export function beginSessionEnd(): void {
  endSession('logout')
}

/** 成功改密后立即保存原因，1.5s 提示期间的 401 也能带上该原因。 */
export function rememberLoginReason(reason: 'password_changed'): void {
  loginReason = reason
}

/** 多个并发 401 / 登出回调共用一次导航，避免反复替换尚未完成的登录页请求。 */
export function redirectToLogin(reason?: 'password_changed'): void {
  if (reason) rememberLoginReason(reason)
  beginSessionEnd()
  if (redirecting) return
  redirecting = true
  window.location.replace(loginReason ? `/login?reason=${loginReason}` : '/login')
}

// v1.12.41:本页绑定的登录账户。同一浏览器的标签页共用一份登录 cookie —— 别处换了账户后，本页后续
// 请求拿到的已是新账户的数据，而顶栏身份只在加载时取一次。首个可信来源(/api/auth/status 或带
// X-FC-Account 头的 API 响应)定下绑定，之后出现任何不同账户都整页重载，不在旧顶栏下展示别的账户。
let boundAccount: string | null = null

const ACCOUNT_SWITCH_RELOAD_KEY = 'fc:account-switch-reload-at'
/** 自动重载后短时间内又不一致(别处仍在来回切换)就停在提示页，等用户手动重新载入，不循环重载。 */
export const ACCOUNT_SWITCH_RELOAD_GUARD_MS = 10_000

/** 本页已绑定的账户；还没见过带账户头的响应时为 null。 */
export const currentAccount = (): string | null => boundAccount

/** 身份树(AuthProvider)卸载即结束本页绑定；生产中它与文档同生命周期，测试中每个用例各自重新绑定。 */
export function resetAccountBinding(): void {
  boundAccount = null
}

/** 记录本页看到的账户；与已绑定账户不同返回 false 并开始切换(收起业务页面、整页重载)。 */
export function observeAccount(account: string | null | undefined): boolean {
  if (!account) return true
  if (boundAccount === null) {
    boundAccount = account
    return true
  }
  if (account === boundAccount) return true
  beginAccountSwitch()
  return false
}

function beginAccountSwitch(): void {
  if (ending) return
  endSession('account_switch')
  const now = Date.now()
  let last = 0
  try { last = Number(window.sessionStorage.getItem(ACCOUNT_SWITCH_RELOAD_KEY)) || 0 } catch { /* 无会话存储时照常重载 */ }
  if (last > 0 && now >= last && now - last < ACCOUNT_SWITCH_RELOAD_GUARD_MS) return
  try { window.sessionStorage.setItem(ACCOUNT_SWITCH_RELOAD_KEY, String(now)) } catch { /* 同上 */ }
  redirecting = true
  window.location.reload()
}
