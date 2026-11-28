import { useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../../api/client'
import type { ErrorHistoryPayload } from '../../api/types'

/** v1.6.6:共享 /api/error-history 请求 + 缓存的 hook。
 *
 *  /api/error-history 一次返回全部基金的误差记录。本 hook 模块级缓存按 refreshVersion
 *  失效:详情抽屉 FundErrorHistory(v1.12.60 删除误差诊断 Top N 后的唯一消费方)在同一
 *  刷新周期内切换 / 重开基金不重复拉取整份 payload。
 *
 *  refreshVersion 设计:
 *    - Funds 页持有 refreshVersion(从主刷新按钮的 lastFetched 派生),经详情抽屉传入
 *    - 主刷新 → version 自增 → hook 缓存失效 → 重拉一次,所有消费方同步更新
 *    - 不传 refreshVersion 时默认 0,仅在首次启用时拉(冷启动行为兼容)
 *
 *  错误态:静默(panel 是次要信息)但暴露 error 给消费方,允许显示"暂不可用 · 重试"
 *  轻量提示(不弹 toast)。若刷新失败但仍有旧 payload,返回 isStale=true,消费方可
 *  明示"显示上次结果"而不是把旧数据伪装成最新数据。retry() 强制重拉。
 */

interface ModuleState {
  payload: ErrorHistoryPayload | null
  payloadVersion: number
  inFlight: Map<number, Promise<ErrorHistoryPayload>>
  requestSeq: number
  committedSeq: number
}

const state: ModuleState = {
  payload: null,
  payloadVersion: -1,
  inFlight: new Map(),
  requestSeq: 0,
  committedSeq: 0,
}

function fetchOnce(version: number): Promise<ErrorHistoryPayload> {
  // 同一 version 多消费者共享 in-flight promise,避免并发重复请求
  const existing = state.inFlight.get(version)
  if (existing) return existing
  const requestSeq = ++state.requestSeq
  const promise = api.get<ErrorHistoryPayload>('/api/error-history').then((d) => {
    // 旧 refreshVersion 后返回时不得覆盖模块级新缓存；对应旧 hook 自己仍可消费本 promise。
    if (requestSeq >= state.committedSeq) {
      state.payload = d
      state.payloadVersion = version
      state.committedSeq = requestSeq
    }
    if (state.inFlight.get(version) === promise) state.inFlight.delete(version)
    return d
  }).catch((e) => {
    if (state.inFlight.get(version) === promise) state.inFlight.delete(version)
    throw e
  })
  state.inFlight.set(version, promise)
  return promise
}

export interface UseErrorHistoryResult {
  data: ErrorHistoryPayload | null
  loading: boolean
  error: string | null
  /** true = 当前 data 来自旧 refreshVersion,本轮刷新失败或仍在重拉。 */
  isStale: boolean
  retry: () => void
}

export function useErrorHistory(enabled: boolean, refreshVersion: number = 0): UseErrorHistoryResult {
  const initial = state.payloadVersion === refreshVersion && state.payload ? state.payload : null
  const [data, setData] = useState<ErrorHistoryPayload | null>(initial)
  const [dataVersion, setDataVersion] = useState(initial ? refreshVersion : -1)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [retryNonce, setRetryNonce] = useState(0)
  const handledRetryRef = useRef(0)

  useEffect(() => {
    if (!enabled) return
    const forceRetry = retryNonce !== handledRetryRef.current
    handledRetryRef.current = retryNonce
    // 缓存命中 + 非 retry 路径 → 直接用,不发请求
    if (!forceRetry && state.payloadVersion === refreshVersion && state.payload) {
      setData(state.payload)
      setDataVersion(refreshVersion)
      setError(null)
      setLoading(false)
      return
    }
    let cancelled = false
    setLoading(true)
    setError(null)
    fetchOnce(refreshVersion).then((d) => {
      if (cancelled) return
      setData(d)
      setDataVersion(refreshVersion)
      setLoading(false)
    }).catch((e) => {
      if (cancelled) return
      // 401 由 api client 自跳;非 401 暴露 error 字符串给消费方
      if (!(e instanceof ApiError && e.status === 401)) {
        setError(e instanceof Error ? e.message : '加载失败')
      }
      setLoading(false)
    })
    return () => { cancelled = true }
  }, [enabled, refreshVersion, retryNonce])

  return {
    data,
    loading,
    error,
    isStale: data !== null && dataVersion !== refreshVersion,
    retry: () => setRetryNonce((n) => n + 1),
  }
}

export const __testing = {
  reset: () => {
    state.payload = null
    state.payloadVersion = -1
    state.inFlight.clear()
    state.requestSeq = 0
    state.committedSeq = 0
  },
}
