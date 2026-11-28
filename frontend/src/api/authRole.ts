import { api } from './client'
import type { AuthStatus } from './types'

/** v1.9.0 多用户:/api/auth/status 模块级单次缓存(SPA 会话内角色不变;改密/登出都整页跳转)。
 *  失败清缓存下次重试;仅用于 UI 门控(如手动锚 admin-only),服务端 403 才是真闸。 */
let cached: Promise<AuthStatus> | null = null

export function fetchAuthStatus(): Promise<AuthStatus> {
  if (!cached) {
    cached = api.get<AuthStatus>('/api/auth/status').catch((e: unknown) => {
      cached = null
      throw e
    })
  }
  return cached
}
