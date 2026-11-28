import { api } from './client'
import { isSessionEnding, sessionEndReason, subscribeSessionEnd } from './sessionLifecycle'

const STORAGE_KEY = 'fc:portfolio-returns-cache:v1'
/** v1.15.3(11-10 审查 P3):本机持久副本最多保留 7 天(按最后一次写入算),过期或没有写入时间的旧副本直接删掉。 */
export const RETURNS_BROWSER_CACHE_RETENTION_MS = 7 * 24 * 3600 * 1000
let memoryEnvelope: CacheEnvelope | null = null

export interface ReturnsCacheToken {
  schema: 'portfolio_returns_cache_token_v1'
  account: string
  data_token: string
  exact_revalidate_after_seconds: number
}
export type ReturnsCacheIdentity = { token: ReturnsCacheToken; version: string }

export function sameReturnsCacheIdentity(left: ReturnsCacheIdentity, right: ReturnsCacheIdentity): boolean {
  return left.version === right.version
    && left.token.schema === right.token.schema
    && left.token.account === right.token.account
    && left.token.data_token === right.token.data_token
}

interface CacheEnvelope {
  account: string
  dataToken: string
  serverVersion: string
  /** v1.15.3:最后一次写入的时刻(ms);超过保留期限的本机副本读取时删除。 */
  writtenAt?: number
  values?: Record<string, { savedAt: number; value: unknown }>
  compressedValues?: string
}

export function clearReturnsBrowserCache(): void {
  memoryEnvelope = null
  try { window.localStorage.removeItem(STORAGE_KEY) } catch { /* 存储不可用时静默退化 */ }
}

// 登出 / 会话失效：清内存与本机缓存(隐私)。v1.12.41 别处切换账户：本页随即整页重载，只丢内存副本 ——
// localStorage 由同一浏览器各标签页共用，此刻可能已是另一标签页写入的新账户缓存(读取按服务端账户身份校验，不串号)。
subscribeSessionEnd(() => {
  if (sessionEndReason() === 'account_switch') memoryEnvelope = null
  else clearReturnsBrowserCache()
})

export async function getReturnsBrowserCacheIdentity(): Promise<ReturnsCacheIdentity> {
  const [token, health] = await Promise.all([
    api.get<ReturnsCacheToken>('/api/portfolio/returns/cache-token'),
    api.get<{ version?: string }>('/healthz'),
  ])
  return { token, version: health.version ?? 'unknown' }
}

function persistedExpired(envelope: CacheEnvelope): boolean {
  const writtenAt = envelope.writtenAt
  return typeof writtenAt !== 'number' || !Number.isFinite(writtenAt)
    || Date.now() - writtenAt > RETURNS_BROWSER_CACHE_RETENTION_MS
}

function readEnvelope(): CacheEnvelope | null {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? 'null')
    const envelope = parsed && typeof parsed === 'object'
      && ((parsed.values && typeof parsed.values === 'object') || typeof parsed.compressedValues === 'string')
      ? parsed as CacheEnvelope : null
    if (envelope && persistedExpired(envelope)) {
      try { window.localStorage.removeItem(STORAGE_KEY) } catch { /* 会话内缓存仍可用 */ }
      return memoryEnvelope
    }
    if (envelope) return envelope
    return memoryEnvelope
  } catch {
    try { window.localStorage.removeItem(STORAGE_KEY) } catch { /* 会话内缓存仍可用 */ }
    return memoryEnvelope
  }
}

async function decodeValues(envelope: CacheEnvelope): Promise<Record<string, { savedAt: number; value: unknown }>> {
  if (envelope.values) return envelope.values
  if (!envelope.compressedValues || typeof DecompressionStream === 'undefined') throw new Error('浏览器不支持解压缓存')
  const binary = atob(envelope.compressedValues)
  const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0))
  const source = new Response(bytes).body
  if (!source) throw new Error('收益缓存内容损坏')
  const stream = source.pipeThrough(new DecompressionStream('gzip'))
  const parsed = JSON.parse(await new Response(stream).text())
  if (!parsed || typeof parsed !== 'object') throw new Error('收益缓存内容损坏')
  return parsed as Record<string, { savedAt: number; value: unknown }>
}

async function encodeValues(values: Record<string, { savedAt: number; value: unknown }>): Promise<Pick<CacheEnvelope, 'values' | 'compressedValues'>> {
  const json = JSON.stringify(values)
  if (json.length < 256 * 1024 || typeof CompressionStream === 'undefined') return { values }
  const source = new Response(json).body
  if (!source) return { values }
  const stream = source.pipeThrough(new CompressionStream('gzip'))
  const bytes = new Uint8Array(await new Response(stream).arrayBuffer())
  let binary = ''
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000))
  }
  return { compressedValues: btoa(binary) }
}

// 页面一打开就清掉过期的本机副本(不必等到读收益缓存)。
readEnvelope()

export function hasReturnsBrowserCache(): boolean {
  return readEnvelope() !== null
}

export async function readReturnsBrowserCache<T>(key: string): Promise<{
  value: T
  exactFresh: boolean
  expiresAt: number
  identity: { token: ReturnsCacheToken; version: string }
} | null> {
  const envelope = readEnvelope()
  if (!envelope) return null
  const current = await getReturnsBrowserCacheIdentity()
  if (!envelope
      || envelope.account !== current.token.account
      || envelope.dataToken !== current.token.data_token
      || envelope.serverVersion !== current.version) {
    clearReturnsBrowserCache()
    return null
  }
  let values: Record<string, { savedAt: number; value: unknown }>
  try {
    values = await decodeValues(envelope)
  } catch {
    clearReturnsBrowserCache()
    return null
  }
  const entry = values[key]
  if (!entry) return null
  const maxAgeMs = current.token.exact_revalidate_after_seconds * 1000
  return {
    value: entry.value as T,
    exactFresh: Date.now() - entry.savedAt < maxAgeMs,
    expiresAt: entry.savedAt + maxAgeMs,
    identity: current,
  }
}

export async function readReturnsBrowserCaches<T>(keys: string[]): Promise<{
  values: Record<string, T>
  exactFresh: boolean
  expiresAt: number
  identity: { token: ReturnsCacheToken; version: string }
} | null> {
  const envelope = readEnvelope()
  if (!envelope) return null
  const current = await getReturnsBrowserCacheIdentity()
  if (envelope.account !== current.token.account
      || envelope.dataToken !== current.token.data_token
      || envelope.serverVersion !== current.version) {
    clearReturnsBrowserCache()
    return null
  }
  let stored: Record<string, { savedAt: number; value: unknown }>
  try { stored = await decodeValues(envelope) } catch { clearReturnsBrowserCache(); return null }
  const values: Record<string, T> = {}
  let exactFresh = true
  let expiresAt = Number.POSITIVE_INFINITY
  const maxAgeMs = current.token.exact_revalidate_after_seconds * 1000
  for (const key of keys) {
    const entry = stored[key]
    if (!entry) return null
    values[key] = entry.value as T
    if (Date.now() - entry.savedAt >= maxAgeMs) exactFresh = false
    expiresAt = Math.min(expiresAt, entry.savedAt + maxAgeMs)
  }
  return { values, exactFresh, expiresAt, identity: current }
}

let writeQueue: Promise<void> = Promise.resolve()

export function writeReturnsBrowserCaches(
  entries: Array<readonly [string, unknown]>, expectedIdentity?: ReturnsCacheIdentity,
): Promise<void> {
  writeQueue = writeQueue.catch(() => { /* 上一次元数据校验失败不阻断后续写入重试 */ }).then(async () => {
    if (isSessionEnding()) return
    const current = await getReturnsBrowserCacheIdentity()
    if (expectedIdentity && !sameReturnsCacheIdentity(current, expectedIdentity)) return
    const previous = readEnvelope()
    const values: Record<string, { savedAt: number; value: unknown }> = previous
      && previous.account === current.token.account
      && previous.dataToken === current.token.data_token
      && previous.serverVersion === current.version
      ? await decodeValues(previous).catch(() => ({} as Record<string, { savedAt: number; value: unknown }>)) : {}
    const savedAt = Date.now()
    for (const [key, value] of entries) values[key] = { savedAt, value }
    const encoded = await encodeValues(values)
    const nextEnvelope = {
        account: current.token.account,
        dataToken: current.token.data_token,
        serverVersion: current.version,
        writtenAt: Date.now(),
        ...encoded,
      } satisfies CacheEnvelope
    // 元数据 / 压缩完成可能晚于登出，不能把已清除的旧账户缓存重新写回。
    if (isSessionEnding()) return
    memoryEnvelope = nextEnvelope
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(nextEnvelope))
    } catch {
      // 持久配额失败:退化为会话内缓存(memoryEnvelope 已写入),清掉可能残留的旧持久副本。
      try { window.localStorage.removeItem(STORAGE_KEY) } catch { /* 会话内缓存仍可用 */ }
    }
  })
  return writeQueue
}

export async function fetchAndCacheReturnsValue<T>(
  key: string, fetcher: () => Promise<T>, cacheProject: (value: T) => unknown = (value) => value,
  options: { requireCurrentIdentity?: boolean } = {},
): Promise<T> {
  const before = await getReturnsBrowserCacheIdentity()
  const value = await fetcher()
  const after = await getReturnsBrowserCacheIdentity()
  if (sameReturnsCacheIdentity(before, after)) {
    await writeReturnsBrowserCaches([[key, cacheProject(value)]], after)
  } else if (options.requireCurrentIdentity) {
    throw new Error('收益事实在取数期间已变化，请重试')
  }
  return value
}
