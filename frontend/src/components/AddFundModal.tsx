import { useId, useRef, useState } from 'react'
import type { FundSearchResult } from '../api/types'
import Modal from './Modal'
import { AddableResultRow, TrackedResultRow, useFundSearch, type AddKind } from './fundSearch'

// 添加基金面板(汇总页「＋ 添加基金」、空状态与搜索框「按代码添加」共用)。
// 与搜索框下拉同一套结果行:可添加项直接「加自选 / 加持仓」;搜不到时按代码兜底添加。
// 份额 / 成本统一交给持仓表单(按持有金额或份额录入),本面板不再收集。
interface Props {
  onClose: () => void
  status: (code: string) => 'held' | 'watch' | null
  initialKeyword?: string // 从搜索框 / 空状态带入的关键字,免去重输
  defaultAddKind: AddKind
  busyCodes?: ReadonlySet<string>
  /** 刚加入、页面数据还没带上的代码:结果行标「刚加入」。 */
  pendingCodes?: ReadonlySet<string>
  /** 加自选后面板保持打开,可连续添加;结果行随即显示「已自选」。 */
  onAddWatch: (fund: FundSearchResult) => void
  /** 加持仓:由父级关闭面板并打开持仓表单。 */
  onAddHold: (fund: FundSearchResult) => void
  /** 已在列表的结果:关闭面板并打开详情。 */
  onShowTracked?: (kind: 'held' | 'watch', code: string) => void
}

export function parseInitialKeyword(kw: string): { code: string; name: string } {
  const s = kw.trim()
  const m1 = s.match(/^(\d{6})$/)
  if (m1) return { code: m1[1], name: '' }
  const m2 = s.match(/^(\d{6})\s+(.+)$/)
  if (m2) return { code: m2[1], name: m2[2].trim() }
  return { code: '', name: '' }
}

export default function AddFundModal({
  onClose, status, initialKeyword, defaultAddKind, busyCodes, pendingCodes, onAddWatch, onAddHold, onShowTracked,
}: Props) {
  const uid = useId()
  const initParsed = parseInitialKeyword(initialKeyword ?? '')
  const [keyword, setKeyword] = useState(initialKeyword ?? '')
  const searchRef = useRef<HTMLInputElement>(null)
  const { results, searching, error, retry, total, loadMore } = useFundSearch(keyword, true, 10)
  // 带入的是 6 位代码时直接展开兜底区:多数是搜索接口查不到、需要按代码加的场景。
  const [manualOpen, setManualOpen] = useState(!!initParsed.code)
  const [code, setCode] = useState(initParsed.code)
  const [name, setName] = useState(initParsed.name)
  const [manualError, setManualError] = useState<string | null>(null)


  const manualFund = (): FundSearchResult | null => {
    const c = code.trim()
    if (!/^\d{6}$/.test(c)) { setManualError('基金代码为 6 位数字'); return null }
    if (status(c)) { setManualError(`${c} 已在列表中`); return null }
    setManualError(null)
    return { code: c, name: name.trim(), category: '' }
  }

  return (
    <Modal
      title="添加基金"
      onClose={onClose}
      footer={<button type="button" className="btn" onClick={onClose}>完成</button>}
    >
      <div className="form-row">
        <label className="form-label" htmlFor={`${uid}-keyword`}>搜索基金</label>
        <input
          id={`${uid}-keyword`}
          ref={searchRef}
          className="input"
          placeholder="输入代码或名称关键字"
          value={keyword}
          onChange={(e) => setKeyword(e.target.value)}
          autoFocus
        />
      </div>
      {keyword.trim() ? (
        <ul className="fund-search-list" aria-label="基金搜索结果" aria-busy={searching}>
          {searching ? <li className="searchadd-dd-hint">搜索中…</li> : null}
          {error ? (
            <li className="searchadd-dd-empty">
              <span>搜索暂时失败，可按代码添加</span>
              <button type="button" className="btn btn-sm" onClick={() => { searchRef.current?.focus(); retry() }}>重试搜索</button>
            </li>
          ) : null}
          {/* 按搜索相关度原样排列,每行就地显示状态:加自选后该行原位变成「已自选 · 刚加入」,不跳动。 */}
          {results.map((fund) => {
            const kind = status(fund.code)
            return kind ? (
              <TrackedResultRow key={fund.code} variant="list" fund={fund} kind={kind}
                pending={pendingCodes?.has(fund.code)}
                onOpen={onShowTracked ? () => onShowTracked(kind, fund.code) : undefined} />
            ) : (
              <AddableResultRow key={fund.code} variant="list" fund={fund} defaultKind={defaultAddKind}
                busy={busyCodes?.has(fund.code)} onAddWatch={onAddWatch} onAddHold={onAddHold} />
            )
          })}
          {results.length < total ? (
            <li className="searchadd-dd-more">
              <button type="button" className="btn btn-sm" disabled={searching}
                onClick={loadMore}>
                {error ? '重试加载' : '加载更多互认基金'}（{results.length} / {total}）
              </button>
            </li>
          ) : null}
          {!searching && !error && results.length === 0 ? (
            <li className="searchadd-dd-hint">没有找到可场外申购的基金</li>
          ) : null}
        </ul>
      ) : null}
      <details className="add-manual" open={manualOpen} onToggle={(e) => setManualOpen(e.currentTarget.open)}>
        <summary>搜不到？按代码添加</summary>
        <div className="form-grid">
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-code`}>代码</label>
            <input id={`${uid}-code`} className="input" value={code} onChange={(e) => setCode(e.target.value)}
              placeholder="6 位" maxLength={6} inputMode="numeric" />
          </div>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-name`}>名称(可选)</label>
            <input id={`${uid}-name`} className="input" value={name} onChange={(e) => setName(e.target.value)}
              placeholder="留空自动获取" />
          </div>
        </div>
        <div className="add-manual-actions">
          <button type="button" className={`btn btn-sm${defaultAddKind === 'watch' ? ' btn-primary' : ''}`}
            disabled={!!code && busyCodes?.has(code.trim())}
            onClick={() => { const f = manualFund(); if (f) onAddWatch(f) }}>加自选</button>
          <button type="button" className={`btn btn-sm${defaultAddKind === 'hold' ? ' btn-primary' : ''}`}
            disabled={!!code && busyCodes?.has(code.trim())}
            onClick={() => { const f = manualFund(); if (f) onAddHold(f) }}>加持仓</button>
        </div>
        {manualError ? <div className="form-error">{manualError}</div> : null}
      </details>
    </Modal>
  )
}
