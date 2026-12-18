import { useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import type { FundSearchPayload, FundSearchResult } from '../api/types'

/** 加入方式:自选 = 零份额关注(一键加入);持仓 = 打开持仓表单录入金额。 */
export type AddKind = 'watch' | 'hold'

/** 基金搜索(后端只回场外可申购基金):300ms 防抖;每次关键字变化都推进序号,
 *  晚到的旧响应直接丢弃,防止快速输入时把上一个关键字的结果加错基金。 */
export function useFundSearch(keyword: string, enabled: boolean, limit = 8) {
  const [results, setResults] = useState<FundSearchResult[]>([])
  const [total, setTotal] = useState(0)
  const [searching, setSearching] = useState(false)
  const [error, setError] = useState(false)
  const seqRef = useRef(0)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    setTotal(0)
    const kw = keyword.trim()
    const seq = ++seqRef.current
    if (!enabled || !kw) {
      setResults([]); setSearching(false); setError(false)
      return undefined
    }
    setResults([]); setError(false); setSearching(true)
    const timer = window.setTimeout(async () => {
      try {
        const r = await api.get<FundSearchPayload>(`/api/fund-search?q=${encodeURIComponent(kw)}&limit=${limit}`)
        if (seq === seqRef.current) {
          setResults(r.results)
          setTotal(r.total ?? r.results.length)
        }
      } catch {
        if (seq === seqRef.current) { setResults([]); setError(true) }
      } finally {
        if (seq === seqRef.current) setSearching(false)
      }
    }, 300)
    return () => window.clearTimeout(timer)
  }, [keyword, enabled, limit, attempt])

  const loadMore = async () => {
    if (searching || results.length >= total) return
    const seq = ++seqRef.current
    setSearching(true)
    setError(false)
    try {
      const page = await api.get<FundSearchPayload>(`/api/fund-search?q=${encodeURIComponent(keyword.trim())}&limit=${limit}&offset=${results.length}`)
      if (seq !== seqRef.current) return
      const seen = new Set(results.map((r) => r.code))
      const extra = page.results.filter((r) => !seen.has(r.code))
      setResults([...results, ...extra])
      setTotal(extra.length ? (page.total ?? 0) : results.length)
    } catch {
      if (seq === seqRef.current) setError(true)
    } finally {
      if (seq === seqRef.current) setSearching(false)
    }
  }

  return { results, searching, error, total, loadMore, retry: () => setAttempt((n) => n + 1) }
}

/** combobox = 搜索框下拉:焦点始终留在输入框(方向键 + 回车),行内按钮只供指针点按;
 *  list = 添加面板里的普通列表:按钮可 Tab 聚焦,键盘直接操作。 */
type RowVariant = 'combobox' | 'list'

/** 指针按下先 preventDefault,不让搜索框失焦把下拉收起(仅 combobox)。 */
const keepInputFocus = (e: React.MouseEvent) => e.preventDefault()

interface AddableRowProps {
  fund: FundSearchResult
  defaultKind: AddKind
  variant?: RowVariant
  active?: boolean
  busy?: boolean
  id?: string
  onAddWatch: (fund: FundSearchResult) => void
  onAddHold: (fund: FundSearchResult) => void
  onHover?: () => void
}

/** 可添加结果行:名称 + 代码 · 基金类型,右侧「加自选 / 加持仓」直达,当前页的默认方式高亮。 */
export function AddableResultRow({
  fund, defaultKind, variant = 'combobox', active, busy, id, onAddWatch, onAddHold, onHover,
}: AddableRowProps) {
  const combobox = variant === 'combobox'
  const btn = (kind: AddKind, label: string, onAdd: (fund: FundSearchResult) => void) => (
    <button type="button" disabled={busy} tabIndex={combobox && !active ? -1 : undefined}
      className={`btn btn-sm${defaultKind === kind ? ' btn-primary' : ''}`}
      aria-label={`${label} ${fund.name}`}
      onMouseDown={combobox ? keepInputFocus : undefined} onClick={() => onAdd(fund)}>{label}</button>
  )
  return (
    <li id={id} role={combobox ? 'option' : undefined} aria-selected={combobox ? !!active : undefined}
      className={`fund-search-row${active ? ' active' : ''}`} onMouseEnter={onHover}>
      <span className="fund-search-main">
        <span className="search-name">{fund.name}</span>
        <span className="search-code">{fund.code}{fund.category ? ` · ${fund.category}` : ''}</span>
      </span>
      <span className="fund-search-actions">
        {btn('watch', '加自选', onAddWatch)}
        {btn('hold', '加持仓', onAddHold)}
      </span>
    </li>
  )
}

interface TrackedRowProps {
  fund: FundSearchResult
  kind: 'held' | 'watch'
  variant?: RowVariant
  /** 刚加入、页面数据还没带上:只标状态,不给「查看」(详情要等估值算出来)。 */
  pending?: boolean
  active?: boolean
  id?: string
  onOpen?: () => void
  onHover?: () => void
}

/** 已在列表的结果行:标明已持仓 / 已自选,可打开详情(不再出现可重复添加的入口)。 */
export function TrackedResultRow({ fund, kind, variant = 'combobox', pending, active, id, onOpen, onHover }: TrackedRowProps) {
  const combobox = variant === 'combobox'
  const open = pending ? undefined : onOpen
  const label = kind === 'held' ? '已持仓' : '已自选'
  return (
    <li id={id} role={combobox ? 'option' : undefined} aria-selected={combobox ? !!active : undefined}
      className={`fund-search-row is-tracked${active ? ' active' : ''}${combobox && open ? '' : ' is-static'}`}
      onMouseEnter={onHover}
      onMouseDown={combobox && open ? (e) => { e.preventDefault(); open() } : undefined}>
      <span className="fund-search-main">
        <span className="search-name">{fund.name}</span>
        <span className="search-code">{fund.code}</span>
      </span>
      {combobox ? (
        <span className={`addbar-tag addbar-tag-${kind}`}>{label}{pending ? ' · 刚加入' : open ? ' · 查看' : ''}</span>
      ) : (
        <span className="fund-search-actions">
          <span className={`addbar-tag addbar-tag-${kind}`}>{label}{pending ? ' · 刚加入' : ''}</span>
          {open ? <button type="button" className="btn btn-sm" aria-label={`查看 ${fund.name}`} onClick={open}>查看</button> : null}
        </span>
      )}
    </li>
  )
}
