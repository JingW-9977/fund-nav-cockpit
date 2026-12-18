import { useId, useRef, useState } from 'react'
import { useAuth } from './AuthContext'
import { isCompositionKey } from '../keyboard'
import type { FundSearchResult } from '../api/types'
import { AddableResultRow, TrackedResultRow, useFundSearch, type AddKind } from './fundSearch'

// v1.0.2 合并两个搜索框为唯一入口:
// - 输入即过滤已跟踪列表(query 上抛 → Funds 的 searchQ)
// - 同时 debounce fund-search,下拉分「已在列表」与「可添加」两区;可添加项直接给
//   「加自选 / 加持仓」两个按钮(当前页的默认方式高亮),不再经过「确认导入」弹窗。
// - 右侧「＋ 添加」只负责聚焦本搜索框并展开引导;搜不到时在下拉里转「按代码添加」面板。
//
// v1.6.12 P1:combobox 键盘导航(ArrowUp/ArrowDown 选,Enter 按默认方式执行,Escape 清空)。
// 下拉收起(Esc、选中已在列表、交给持仓表单)后输入框可能仍保有焦点，onFocus 不会再触发:
// 输入、点击或方向键负责重新展开，回车在下拉不可见时只展开、绝不对看不见的候选动作。
interface Props {
  query: string
  onQuery: (q: string) => void
  status: (code: string) => 'held' | 'watch' | null
  trackedResults?: FundSearchResult[]
  onShowTracked?: (kind: 'held' | 'watch', code: string) => void
  /** 当前列表的默认加入方式:持仓 / 市场页 = 加持仓,其余 = 加自选(仅决定高亮与 Enter 行为)。 */
  defaultAddKind: AddKind
  /** 正在加入的代码:按钮禁用,防止连点重复提交。 */
  busyCodes?: ReadonlySet<string>
  /** 刚加入、页面数据还没带上的代码:结果行标「刚加入」,不给「查看」。 */
  pendingCodes?: ReadonlySet<string>
  onAddWatch: (fund: FundSearchResult) => void
  onAddHold: (fund: FundSearchResult) => void
  /** 搜不到可添加结果时打开添加面板,按代码手动添加(预填当前关键字)。 */
  onAddManual: (prefill?: string) => void
}

/** 「已在列表」行数上限:有可添加结果(或还在搜)时收紧,不把可添加的结果挤出下拉可视区。 */
const TRACKED_LIMIT = 8
const TRACKED_LIMIT_WITH_ADDABLE = 3

export default function SearchAddBar({
  query, onQuery, status, trackedResults = [], onShowTracked,
  defaultAddKind, busyCodes, pendingCodes, onAddWatch, onAddHold, onAddManual,
}: Props) {
  // v1.9.4 #3:read_only 收起全部添加入口(POST /api/funds 必 403);搜索框保留纯过滤已有列表。
  // codex R1-P2(v1.9.4):read_only 也不发 /api/fund-search(无缓存的外部东财请求)。
  const { canWrite } = useAuth()
  const kw = query.trim()
  const { results, searching, error, retry, total, loadMore } = useFundSearch(kw, canWrite)
  const [focused, setFocused] = useState(false)
  // 由「＋ 添加」打开:关键字为空时也展开一行引导,说明在哪里加。
  // 高亮项按基金代码记:加入后该结果从「可添加」移到「已在列表」,高亮跟着它走,
  // 连按回车不会落到下一只基金上被误加。
  const [activeCode, setActiveCode] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const listId = useId()

  const addable = canWrite ? results.filter((r) => status(r.code) === null) : []
  // 已在列表 = 本地名称 / 代码匹配 ∪ 远端结果里已跟踪的(拼音缩写等只有远端能搜到);
  // 刚点「加自选」的结果随即从「可添加」移到这里并标「刚加入」,不会再被重复添加。
  const tracked: FundSearchResult[] = []
  const trackedSeen = new Set<string>()
  for (const r of [...trackedResults, ...(canWrite ? results : [])]) {
    if (trackedSeen.has(r.code) || status(r.code) === null) continue
    trackedSeen.add(r.code)
    tracked.push(r)
  }
  // 刚加入的排最前(通常就是用户正在找的那只),其余保持匹配顺序。
  tracked.sort((a, b) => Number(!!pendingCodes?.has(b.code)) - Number(!!pendingCodes?.has(a.code)))
  const shownTracked = tracked.slice(0, searching || addable.length > 0 ? TRACKED_LIMIT_WITH_ADDABLE : TRACKED_LIMIT)
  const moreTracked = tracked.length - shownTracked.length
  const showDD = canWrite && focused && kw.length > 0
  const options: Array<{ fund: FundSearchResult; kind: 'held' | 'watch' | null }> = kw ? [
    ...shownTracked.map((fund) => ({ fund, kind: status(fund.code) })),
    ...addable.map((fund) => ({ fund, kind: null })),
  ] : []
  const activeFound = activeCode ? options.findIndex((o) => o.fund.code === activeCode) : -1
  const activeIdx = activeFound >= 0 ? activeFound : 0
  const idxValid = activeIdx < options.length
  const moveActive = (delta: number) => {
    const n = options.length
    const nextIndex = (activeIdx + delta + n) % n
    setActiveCode(options[nextIndex].fund.code)
    // 焦点留在输入框。只滚动候选列表，给顶部粘住的分区标题留出位置。
    const option = document.getElementById(optId(nextIndex))
    const list = option?.parentElement
    if (!option || !list) return
    const row = option.getBoundingClientRect()
    const bounds = list.getBoundingClientRect()
    const heading = list.querySelector('.searchadd-dd-hint')
    const styles = getComputedStyle(list)
    const innerTop = bounds.top + list.clientTop
    const top = innerTop + (parseFloat(styles.paddingTop) || 0) + (heading?.getBoundingClientRect().height ?? 0)
    const bottom = innerTop + list.clientHeight - (parseFloat(styles.paddingBottom) || 0)
    if (row.top < top) list.scrollTop += row.top - top
    else if (row.bottom > bottom) list.scrollTop += row.bottom - bottom
  }
  const optId = (i: number) => `${listId}-opt-${i}`

  // 用户改关键字时高亮回到首项。在输入事件里重置、不用 effect:搜索结果异步到达后的 effect 重置
  // 可能晚于紧随其后的方向键，把用户刚移动的高亮打回首项，回车就加错基金。
  const editQuery = (value: string) => { setActiveCode(null); onQuery(value) }
  const close = () => { setFocused(false) }
  const openTracked = (kind: 'held' | 'watch', code: string) => {
    close()
    onShowTracked?.(kind, code)
  }
  const addHold = (fund: FundSearchResult) => { inputRef.current?.focus(); close(); onAddHold(fund) }
  const addWatch = (fund: FundSearchResult) => {
    // 键盘点行内按钮后，该行可能立即消失或被禁用。先交还焦点并固定目标。
    setActiveCode(fund.code)
    inputRef.current?.focus()
    onAddWatch(fund)
  }
  const choose = (index: number, kind = defaultAddKind) => {
    const selected = options[index]
    if (!selected) return
    setActiveCode(selected.fund.code)
    if (selected.kind) { if (!pendingCodes?.has(selected.fund.code)) openTracked(selected.kind, selected.fund.code) }
    else if (busyCodes?.has(selected.fund.code)) return
    else if (kind === 'hold') addHold(selected.fund)
    else addWatch(selected.fund)
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (isCompositionKey(e.nativeEvent)) return
    if (e.key === 'Escape') { close(); editQuery(''); return }
    if (!showDD && (e.key === 'Enter' || e.key === 'ArrowDown')) {
      // 下拉不可见:先展开让用户看到候选(只读账号不展开)，不按看不见的首项加入或打开详情。
      if (canWrite && kw.length > 0) {
        e.preventDefault()
        setFocused(true)
      }
      return
    }
    if (e.key === 'ArrowDown' && showDD && options.length > 0) {
      e.preventDefault()
      moveActive(1)
      return
    }
    if (e.key === 'ArrowUp' && showDD && options.length > 0) {
      e.preventDefault()
      moveActive(-1)
      return
    }
    if (e.key === 'Enter') {
      if (idxValid) {
        e.preventDefault()
        choose(activeIdx, !e.shiftKey ? defaultAddKind : defaultAddKind === 'hold' ? 'watch' : 'hold')
      } else if (canWrite && kw.length > 0) {
        // 没有可选项(结果未到 / 搜不到)时回车打开添加面板:面板按同一关键字搜索,并可按代码添加。
        e.preventDefault()
        close()
        onAddManual(kw)
      }
    }
  }

  const statusLine = searching ? '搜索中…'
    : error ? '新基金搜索失败，已有基金仍可查看'
    : addable.length > 0 ? `可添加 · ${addable.length}`
    : null

  return (
    <div className="searchadd" onBlur={(e) => {
      // 焦点仍留在搜索区(含下拉按钮)时不收起;点到外面才收起。
      if (!e.currentTarget.contains(e.relatedTarget as Node | null)) close()
    }}>
      <div className="searchadd-field">
        {/* v1.9.5:emoji 🔍 → 内联 SVG —— 无 emoji 字体的环境渲染成方框(MobileBar 同模式) */}
        <span className="searchadd-icon" aria-hidden>
          <svg width={14} height={14} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round">
            <circle cx="11" cy="11" r="8" />
            <line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
        </span>
        <input
          ref={inputRef}
          className="input"
          aria-label="搜索基金"
          placeholder={canWrite ? '搜索已有基金,或输入代码 / 名称添加新基金' : '搜索基金'}
          value={query}
          onChange={(e) => { setFocused(true); editQuery(e.target.value) }}
          onFocus={() => setFocused(true)}
          onClick={() => setFocused(true)}
          onKeyDown={onKeyDown}
          role="combobox"
          aria-autocomplete="list"
          aria-expanded={showDD}
          aria-controls={showDD ? listId : undefined}
          aria-describedby={showDD && addable.length ? listId + '-keys' : undefined}
          aria-activedescendant={showDD && idxValid ? optId(activeIdx) : undefined}
        />
        {query ? <button className="searchadd-clear" onMouseDown={(e) => e.preventDefault()} onClick={() => editQuery('')} aria-label="清除" title="清除">×</button> : null}
      </div>
      {canWrite ? (
        <button className="searchadd-plus btn" onMouseDown={(e) => e.preventDefault()}
          onClick={() => { setFocused(true); inputRef.current?.focus() }}
          title="搜索并添加基金" aria-label="添加基金">＋ 添加</button>
      ) : null}
      {showDD ? (
        <ul className="searchadd-dd" id={listId} role="listbox" aria-label="基金搜索结果"
          onKeyDown={e => {
            if (e.key !== 'Escape' || isCompositionKey(e.nativeEvent)) return
            e.preventDefault()
            e.stopPropagation()
            inputRef.current?.focus()
            close()
          }}>
          {tracked.length > 0 ? <li className="searchadd-dd-hint" role="presentation">已在列表 · {tracked.length}</li> : null}
          {shownTracked.map((fund, i) => (
            <TrackedResultRow key={`tracked-${fund.code}`} id={optId(i)} fund={fund}
              kind={status(fund.code) as 'held' | 'watch'} pending={pendingCodes?.has(fund.code)} active={i === activeIdx}
              onHover={() => setActiveCode(fund.code)}
              onOpen={() => openTracked(status(fund.code) as 'held' | 'watch', fund.code)} />
          ))}
          {moreTracked > 0 ? <li className="searchadd-dd-more" role="presentation">另有 {moreTracked} 只已在列表</li> : null}
          {statusLine ? <li className="searchadd-dd-hint" role="presentation">{statusLine}</li> : null}
          {addable.length > 0 ? (
            <li className="searchadd-dd-hint" id={listId + '-keys'} role="presentation">
              {defaultAddKind === 'hold' ? '回车加持仓，Shift + 回车加自选' : '回车加自选，Shift + 回车加持仓'}
            </li>
          ) : null}
          {addable.map((fund, i) => (
            <AddableResultRow key={fund.code} id={optId(shownTracked.length + i)} fund={fund}
              defaultKind={defaultAddKind} active={shownTracked.length + i === activeIdx}
              busy={busyCodes?.has(fund.code)} onHover={() => setActiveCode(fund.code)}
              onAddWatch={addWatch} onAddHold={addHold} />
          ))}
          {results.length < total ? (
            <li className="searchadd-dd-more" role="presentation">
              <button type="button" className="btn btn-sm" disabled={searching}
                onMouseDown={(e) => e.preventDefault()} onClick={loadMore}>
                {error ? '重试加载' : '加载更多互认基金'}（{results.length} / {total}）
              </button>
            </li>
          ) : null}
          {!searching && addable.length === 0 ? (
            <li className="searchadd-dd-empty" role="presentation">
              {error ? (
                <button type="button" className="btn btn-sm" onMouseDown={(e) => e.preventDefault()}
                  onClick={() => { inputRef.current?.focus(); retry() }}>重试搜索</button>
              ) : <span>{tracked.length > 0 ? '没有其他可添加的场外基金' : '没有找到可场外申购的基金'}</span>}
              <button type="button" className="btn btn-sm" onMouseDown={(e) => e.preventDefault()}
                onClick={() => { close(); onAddManual(kw) }}>按代码添加</button>
            </li>
          ) : null}
        </ul>
      ) : null}
    </div>
  )
}
