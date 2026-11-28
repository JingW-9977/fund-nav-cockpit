/** localStorage 安全薄层：隐私模式、禁用站点存储或安全策略下访问可能抛 SecurityError。
 * 偏好持久化不是应用启动前提，失败时统一降级为内存默认值。 */
export function storageGet(key: string): string | null {
  try { return typeof localStorage === 'undefined' ? null : localStorage.getItem(key) } catch { return null }
}

export function storageSet(key: string, value: string): boolean {
  try {
    if (typeof localStorage === 'undefined') return false
    localStorage.setItem(key, value)
    return true
  } catch { return false }
}

export function storageRemove(key: string): boolean {
  try {
    if (typeof localStorage === 'undefined') return false
    localStorage.removeItem(key)
    return true
  } catch { return false }
}
