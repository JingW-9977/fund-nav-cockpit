// 同源取数封装:带 fctoken(same-origin cookie),写操作自动塞 X-CSRF-Token
// (读 fccsrf cookie,后端 httponly=False 可读)命中现有 verify_csrf;
// 401 → 整页跳服务端 /login(沿用旧登录页 + M5 Google 按钮,非 SPA 路由)。

import { currentAccount, isSessionEnding, observeAccount, redirectToLogin, subscribeSessionEnd } from './sessionLifecycle'

/** v1.12.41:后端在核实过会话的 /api 响应上标注本次请求的登录账户(百分号编码)。 */
export const ACCOUNT_HEADER = 'X-FC-Account'

function responseAccount(resp: Response): string | null {
  // 单测里的 fetch 替身可能没有 headers;真实浏览器响应总有。
  const raw = resp.headers?.get(ACCOUNT_HEADER)
  if (!raw) return null
  try { return decodeURIComponent(raw) } catch { return raw }
}

function readCookie(name: string): string | null {
  const m = document.cookie.match('(?:^|;)\\s*' + name + '\\s*=\\s*([^;]+)')
  return m ? decodeURIComponent(m[1]) : null
}

export class ApiError extends Error {
  status: number
  retryAfterMs?: number
  constructor(status: number, message: string, retryAfterMs?: number) {
    super(message)
    this.status = status
    this.retryAfterMs = retryAfterMs
    this.name = 'ApiError'
  }
}

export const DEFAULT_REQUEST_TIMEOUT_MS = 20_000

/** v1.14.3:写请求的去重标识请求头。同一笔提交重试沿用同一个值，服务端据此不重复记账。 */
export const IDEMPOTENCY_HEADER = 'Idempotency-Key'
/** 这个标识此前已经发出过、结果未知时带 `1`:服务端的去重记录丢了的话，据此不把重试当作新的一笔。 */
export const IDEMPOTENCY_RETRY_HEADER = 'Idempotency-Retry'

const ERROR_FIELD_LABELS: Record<string, string> = {
  date: '成交日期', cutoff_mode: '下单时段', nav: '卖出净值', shares: '卖出份额',
  percent: '卖出比例', redeem_fee_rate: '赎回费率',
}

/** 把 FastAPI/Pydantic 的 422 detail 数组收成一条可操作文案，不回显原始 payload。 */
export function formatApiErrorDetail(detail: unknown): string | null {
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  if (!Array.isArray(detail)) {
    if (detail && typeof detail === 'object' && typeof (detail as { msg?: unknown }).msg === 'string') {
      return String((detail as { msg: string }).msg).replace(/^Value error,\s*/i, '').trim() || null
    }
    return null
  }
  for (const item of detail) {
    if (!item || typeof item !== 'object') continue
    const msg = typeof (item as { msg?: unknown }).msg === 'string' ? String((item as { msg: string }).msg) : ''
    if (!msg) continue
    const loc = (item as { loc?: unknown }).loc
    const parts = Array.isArray(loc) ? loc.filter((v): v is string | number => typeof v === 'string' || typeof v === 'number') : []
    const fieldRaw = parts.length ? String(parts[parts.length - 1]) : ''
    const field = ERROR_FIELD_LABELS[fieldRaw] ?? (fieldRaw && fieldRaw !== 'body' ? fieldRaw : '')
    const clean = msg.replace(/^Value error,\s*/i, '').trim()
    return field ? `${field}：${clean}` : clean
  }
  return null
}

interface RequestOptions extends RequestInit { timeoutMs?: number; idempotencyKey?: string; idempotencyRetry?: boolean }

async function request<T>(
  path: string, options: RequestOptions = {}, readBody?: (resp: Response) => Promise<T>,
): Promise<T> {
  const method = (options.method ?? 'GET').toUpperCase()
  // 仅放行退出本身；计时器 / 迟到回调在导航完成前也不能再发送业务请求。
  const isLogout = path === '/api/logout' && method === 'POST'
  if (isSessionEnding() && !isLogout) throw new ApiError(401, '未登录')
  const headers = new Headers(options.headers)
  const account = currentAccount()
  if (account && (method !== 'GET' || readBody)) {
    headers.set(ACCOUNT_HEADER, encodeURIComponent(account).replace(/[!'()*]/g, (c) =>
      '%' + c.charCodeAt(0).toString(16).toUpperCase()))
  }
  if (method !== 'GET' && method !== 'HEAD') {
    const csrf = readCookie('fccsrf')
    if (csrf) headers.set('X-CSRF-Token', csrf)
    if (options.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json')
    }
  }

  // 默认超时覆盖所有 API；调用方 signal 仍保留“新请求顶替旧请求”等主动取消语义。
  // timeoutMs=0 可显式关闭，长任务也可按端点覆盖，避免把 20s 写死在每个组件里。
  const {
    timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, signal: callerSignal, idempotencyKey, idempotencyRetry, ...fetchOptions
  } = options
  if (idempotencyKey && method !== 'GET' && method !== 'HEAD') {
    headers.set(IDEMPOTENCY_HEADER, idempotencyKey)
    if (idempotencyRetry) headers.set(IDEMPOTENCY_RETRY_HEADER, '1')
  }
  const controller = new AbortController()
  let abortCause: 'caller' | 'timeout' | 'session' | null = null
  const abortFromCaller = () => {
    if (abortCause !== null) return
    abortCause = 'caller'
    controller.abort(callerSignal?.reason)
  }
  if (callerSignal?.aborted) abortFromCaller()
  else callerSignal?.addEventListener('abort', abortFromCaller, { once: true })
  const unsubscribe = isLogout ? () => {} : subscribeSessionEnd(() => {
    if (abortCause !== null) return
    abortCause = 'session'
    controller.abort()
  })
  const timeoutId = timeoutMs > 0
    ? window.setTimeout(() => {
        if (abortCause !== null) return
        abortCause = 'timeout'
        controller.abort()
      }, timeoutMs)
    : null

  try {
    const resp = await fetch(path, {
      ...fetchOptions,
      headers,
      credentials: 'same-origin',
      signal: controller.signal,
    })

    // 同一浏览器别处换了登录账户：这份响应已属于另一个账户，不交给调用方(各调用方对 401 静默);
    // sessionLifecycle 同时收起业务页面并整页重载。
    if (!isLogout && !observeAccount(responseAccount(resp))) throw new ApiError(401, '账户已切换')
    if (resp.status === 401) {
      redirectToLogin()
      throw new ApiError(401, '未登录')
    }
    if (isSessionEnding() && !isLogout) throw new ApiError(401, '未登录')
    if (!resp.ok) {
      let detail = `请求失败(${resp.status})`
      let retryAfterMs: number | undefined
      try {
        const body = await resp.json()
        const parsed = formatApiErrorDetail(body?.detail)
        if (parsed) detail = parsed
        if (typeof body?.retry_after_ms === 'number' && Number.isFinite(body.retry_after_ms)) {
          retryAfterMs = Math.max(1000, Math.min(30000, body.retry_after_ms))
        }
      } catch {
        /* 非 JSON 错误体,保留默认文案 */
      }
      throw new ApiError(resp.status, detail, retryAfterMs)
    }
    if (readBody) {
      const result = await readBody(resp)
      if (isSessionEnding() || controller.signal.aborted) throw new DOMException('已中止', 'AbortError')
      return result
    }
    const body = await resp.json()
    if (isSessionEnding() && !isLogout) throw new ApiError(401, '未登录')
    // 后台尚无可用结果，调用方继续加载并短轮询，不能把它当作业务 payload。
    if (resp.status === 202 && body?.status === 'refreshing') {
      throw new ApiError(202, '后台更新中')
    }
    return body as T
  } catch (error) {
    // 只把 AbortController 真正中断产生的 AbortError 归类为 408。若超时计时器恰在
    // 错误响应 body 解析期间触发，下面仍须保留服务端已经返回的 4xx/5xx ApiError，
    // 不能因为 abortCause 已标 timeout 就把真实状态码覆盖掉。
    const isAbortError = (error instanceof DOMException || error instanceof Error)
      && error.name === 'AbortError'
    if (abortCause === 'timeout' && isAbortError) {
      throw new ApiError(408, '请求超时，请稍后重试')
    }
    throw error
  } finally {
    unsubscribe()
    if (timeoutId !== null) window.clearTimeout(timeoutId)
    callerSignal?.removeEventListener('abort', abortFromCaller)
  }
}

interface ReqOpts { signal?: AbortSignal; timeoutMs?: number; idempotencyKey?: string; idempotencyRetry?: boolean }

export const api = {
  uploadBackup: (file: File) => request<unknown>('/api/backup/upload', {
    method: 'POST', body: file, timeoutMs: 30_000,
    headers: { 'X-Filename': encodeURIComponent(file.name), 'Content-Type': 'application/octet-stream' },
  }, (resp) => resp.json()),
  download: (path: string) => request(path, { timeoutMs: 30_000 }, async (resp) => {
    const disposition = resp.headers.get('Content-Disposition') ?? ''
    const name = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1]
    if (!name || !/^attachment\b/i.test(disposition)) throw new Error('下载响应无法确认')
    return { name: decodeURIComponent(name), blob: await resp.blob() }
  }),
  get: <T>(path: string, opts?: ReqOpts) => request<T>(path, opts ?? {}),
  post: <T>(path: string, body?: unknown, opts?: ReqOpts) =>
    request<T>(path, { method: 'POST', body: body == null ? undefined : JSON.stringify(body), ...(opts ?? {}) }),
  put: <T>(path: string, body?: unknown, opts?: ReqOpts) =>
    request<T>(path, { method: 'PUT', body: body == null ? undefined : JSON.stringify(body), ...(opts ?? {}) }),
  del: <T>(path: string, opts?: ReqOpts) => request<T>(path, { method: 'DELETE', ...(opts ?? {}) }),
}
