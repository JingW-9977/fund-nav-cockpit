import { useCallback, useEffect, useMemo, useReducer, useRef } from 'react'
import type { Position, ValuationPayload } from '../../api/types'
import type { AddKind } from '../../components/fundSearch'
import { isMarketTab } from './market'
import type { FundsRow, WatchMeta } from './types'
import { fallbackRow } from './utils'

/** 刚加入的基金:服务端已写入,首页数据还在后台重建(加自选数秒,加持仓要重算持仓,更久)。 */
export interface PendingAdd {
  code: string
  name: string
  kind: AddKind
  /** 加入时一并设置成功的自定义分组;没有为空串。 */
  group: string
  at: number
  /** 标记时页面数据对应的资金文件版本;页面换成更新版本的数据后才据此撤销。 */
  rev: string | null
}

interface PendingRemove { code: string; at: number; rev: string | null }

/** 兜底时限:页面数据迟迟没追上时以页面数据为准,不留永久的占位行 / 隐藏行。 */
export const PENDING_TTL_MS = 120_000

/** 已提交的拖拽顺序:页面数据换成更新版本(资金文件版本变了)前按它展示,避免行先弹回原位。 */
interface SavedOrder { codes: string[]; rev: string | null; at: number }

interface State {
  added: PendingAdd[]
  removed: PendingRemove[]
  /** 本次会话里已被页面数据带上的新加入基金(最近的在前),默认排序下置顶;手动排序后取消。 */
  recent: string[]
  order: SavedOrder | null
}

type Action =
  | { type: 'add'; entry: PendingAdd }
  | { type: 'remove'; codes: string[]; at: number; rev: string | null }
  | { type: 'sync'; present: (code: string) => boolean; revision: string | null }
  | { type: 'reorder'; order: SavedOrder | null }
  | { type: 'expire'; cutoff: number }

const INITIAL: State = { added: [], removed: [], recent: [], order: null }

function reducer(state: State, action: Action): State {
  switch (action.type) {
    case 'add': {
      const { code } = action.entry
      return {
        ...state,
        added: [action.entry, ...state.added.filter((p) => p.code !== code)],
        removed: state.removed.filter((r) => r.code !== code),
        recent: state.recent.filter((c) => c !== code),
      }
    }
    case 'remove': {
      const drop = new Set(action.codes)
      return {
        ...state,
        added: state.added.filter((p) => !drop.has(p.code)),
        removed: [
          ...state.removed.filter((r) => !drop.has(r.code)),
          ...action.codes.map((code) => ({ code, at: action.at, rev: action.rev })),
        ],
        recent: state.recent.filter((c) => !drop.has(c)),
      }
    }
    case 'sync': {
      const newer = (rev: string | null) => rev === null || action.revision === null || action.revision !== rev
      const arrived = state.added.filter((p) => newer(p.rev) && action.present(p.code))
      const gone = new Set(state.removed.filter((r) => newer(r.rev) && !action.present(r.code)).map((r) => r.code))
      // 拖拽顺序:版本未知时下一份数据即以页面为准;版本变了说明重建已带上新顺序。
      const orderSettled = state.order !== null && newer(state.order.rev)
      if (!arrived.length && !gone.size && !orderSettled) return state
      const arrivedCodes = new Set(arrived.map((p) => p.code))
      return {
        added: state.added.filter((p) => !arrivedCodes.has(p.code)),
        removed: state.removed.filter((r) => !gone.has(r.code)),
        recent: arrived.length
          ? [...arrived.map((p) => p.code), ...state.recent.filter((c) => !arrivedCodes.has(c))]
          : state.recent,
        order: orderSettled ? null : state.order,
      }
    }
    case 'reorder':
      // 用户手动排序即取消新加入基金的临时置顶;保存失败只撤销展示顺序。
      return action.order ? { ...state, recent: [], order: action.order } : { ...state, order: null }
    case 'expire': {
      const added = state.added.filter((p) => p.at > action.cutoff)
      const removed = state.removed.filter((r) => r.at > action.cutoff)
      const order = state.order && state.order.at > action.cutoff ? state.order : null
      if (added.length === state.added.length && removed.length === state.removed.length && order === state.order) {
        return state
      }
      return { ...state, added, removed, order }
    }
  }
}

interface Args {
  valuation: ValuationPayload | null
  watchMeta: Record<string, WatchMeta>
  posMap: Record<string, Position>
  /** 当前页面数据构建时的资金文件版本(dashboard.funds_revision);未知为 null。 */
  fundsRevision: string | null
}

/**
 * 加入 / 删除后的乐观状态。写入成功到页面数据带上新基金之间有一段重建时间,这期间:
 *   - 刚加入的基金在当前列表顶部占一行「刚加入」,搜索结果立即显示「已自选 / 已持仓」,防重复添加;
 *   - 刚删除的基金立即从列表和搜索状态里去掉,不等后台重建。
 * 页面换成写入之后的数据(资金文件版本变了)且已体现变化 —— 加入的出现在自选清单 / 估值 / 持仓任一处,
 * 删除的三处都不再有 —— 或超过兜底时限后自动撤销。版本未知时只看是否已体现变化。
 * 版本闸防的是「删掉又马上加回」:后台重建前的旧数据里本来就有这只基金,不能据此撤掉刚加入状态。
 * 占位换成正式行后记入 recent:默认排序下置顶,正式行停在占位行的位置,不跳到列表末尾(首屏分页外);
 * 用户拖拽排序后取消置顶,并在页面数据带上新顺序前按刚提交的顺序展示(保存失败撤销)。
 */
export function usePendingFunds({ valuation, watchMeta, posMap, fundsRevision }: Args) {
  const [state, dispatch] = useReducer(reducer, INITIAL)
  const { added, removed, recent, order } = state
  const revRef = useRef(fundsRevision)
  useEffect(() => { revRef.current = fundsRevision }, [fundsRevision])

  const markAdded = useCallback((entry: Omit<PendingAdd, 'at' | 'rev'>) => {
    dispatch({ type: 'add', entry: { ...entry, at: Date.now(), rev: revRef.current } })
  }, [])

  const markRemoved = useCallback((codes: string[]) => {
    if (codes.length) dispatch({ type: 'remove', codes, at: Date.now(), rev: revRef.current })
  }, [])

  /** 拖拽排序:codes = 即将提交的完整顺序(先按它展示);null = 保存失败,撤销展示顺序。 */
  const markReordered = useCallback((codes: string[] | null) => {
    dispatch({ type: 'reorder', order: codes ? { codes, rev: revRef.current, at: Date.now() } : null })
  }, [])

  useEffect(() => {
    const valuationCodes = new Set((valuation?.funds ?? []).map((f) => f.code))
    const present = (code: string) => code in watchMeta || code in posMap || valuationCodes.has(code)
    dispatch({ type: 'sync', present, revision: fundsRevision })
  }, [valuation, watchMeta, posMap, fundsRevision])

  useEffect(() => {
    const times = [...added.map((p) => p.at), ...removed.map((r) => r.at), ...(order ? [order.at] : [])]
    if (!times.length) return undefined
    const wait = Math.max(0, Math.min(...times) + PENDING_TTL_MS - Date.now())
    const timer = window.setTimeout(() => dispatch({ type: 'expire', cutoff: Date.now() - PENDING_TTL_MS }), wait + 50)
    return () => window.clearTimeout(timer)
  }, [added, removed, order])

  const pendingCodes = useMemo(() => new Set(added.map((p) => p.code)), [added])
  const removedCodes = useMemo(() => new Set(removed.map((r) => r.code)), [removed])
  const kindOf = useMemo(() => new Map(added.map((p) => [p.code, p.kind])), [added])
  const savedOrder = order?.codes ?? null
  return {
    added, pendingCodes, removedCodes, kindOf, recentCodes: recent, savedOrder,
    markAdded, markRemoved, markReordered,
  }
}

/** codes 里出现的行按 codes 顺序提到最前,其余保持原相对顺序接后(与后端 reorder 语义一致)。 */
function bringToFront(rows: FundsRow[], codes: readonly string[] | null): FundsRow[] {
  if (!codes?.length) return rows
  const rank = new Map(codes.map((code, i) => [code, i]))
  const head = rows.filter((r) => rank.has(r.code))
  if (!head.length) return rows
  head.sort((a, b) => rank.get(a.code)! - rank.get(b.code)!)
  return [...head, ...rows.filter((r) => !rank.has(r.code))]
}

/** 默认排序下的展示顺序:先套用刚提交、页面数据还没体现的拖拽顺序,再把本次会话新加入的基金
 *  (recent,最近的在前)提到最前。显式排序时调用方不应调用。 */
export function orderRows(rows: FundsRow[], recent: readonly string[], savedOrder: readonly string[] | null): FundsRow[] {
  return bringToFront(bringToFront(rows, savedOrder), recent)
}

/** 当前视图顶部要放的占位行:持仓页放加持仓的,自选页放加自选的,自定义分组页按加入时的分组;
 *  市场页无法预知归属、汇总页没有列表,都不放。已出现在列表(shown)里的不再重复。 */
export function pendingRowsFor(
  added: readonly PendingAdd[], tab: string, q: string, shown: { has: (code: string) => boolean },
): FundsRow[] {
  return added.filter((p) => {
    if (shown.has(p.code)) return false
    if (tab === 'summary' || isMarketTab(tab)) return false
    if (tab === 'holding' && p.kind !== 'hold') return false
    if (tab === 'watch' && p.kind !== 'watch') return false
    if (tab !== 'holding' && tab !== 'watch' && tab !== 'all' && p.group !== tab) return false
    return !q || `${p.name}${p.code}`.toLowerCase().includes(q)
  }).map((p) => ({
    ...fallbackRow({ code: p.code, name: p.name, market_val: null, pnl_rate: null, weight_pct: null }),
    today_amt: null,
    pnl_amount: null,
    daily_pnl_error: null,
    pending_buy_count: 0,
    pending_add: p.kind,
  }))
}
