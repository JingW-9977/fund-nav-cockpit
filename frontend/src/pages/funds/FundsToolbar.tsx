import { useLayoutEffect, useRef, useState, type CSSProperties, type RefObject } from 'react'
import { useBodyScrollLock, useDialogA11y, useEscapeStack } from '../../components/useDialog'
import {
  COL_GROUPS, COL_META, PROFIT_DISPLAY_HELP, RISK_LABEL,
  SORT_FIELDS, SORT_GROUPS, type ColKey,
} from './constants'
import type { PnlQualityFilterKey } from './useFundsFilters'
import type { SortAvailability } from './useFundsFilters'
import { Icon } from '../../components/icons'

interface SortState { key: string | null; dir: 'asc' | 'desc' }
type RiskKey = 'low' | 'anomaly' | 'qdii'

interface Props {
  filteredCount: number | null
  // filter indicator(列表上方"已生效筛选"可移除 chip)+ v1.6.40 #4 合并入口数据源
  riskFilter: null | RiskKey
  toggleRisk: (k: RiskKey) => void
  clearRisk: () => void
  activeTag: string | null
  setActiveTag: (t: string | null) => void
  clearTag: () => void
  allTags: string[]
  pnlQualityFilter: null | PnlQualityFilterKey
  togglePnlQualityFilter: (k: PnlQualityFilterKey) => void
  clearPnlQualityFilter: () => void
  // v1.6.40 #4:「筛选(N)」popover
  showFilter: boolean
  setShowFilter: (v: boolean | ((p: boolean) => boolean)) => void
  filterRef: RefObject<HTMLDivElement | null>
  // sort
  sort: SortState
  setSort: (s: SortState) => void
  sortBy: (k: string) => void
  sortAvailability: SortAvailability
  showSortMore: boolean
  setShowSortMore: (v: boolean | ((p: boolean) => boolean)) => void
  sortRef: RefObject<HTMLDivElement | null>
  isMobile: boolean
  /** ≤768px 列表由紧凑 mrow 接管，不消费桌面表格列配置。 */
  isCompactList: boolean
  // view
  view: 'card' | 'list'
  changeView: (v: 'card' | 'list') => void
  // settings popover
  showSettings: boolean
  setShowSettings: (v: boolean | ((p: boolean) => boolean)) => void
  settingsRef: RefObject<HTMLDivElement | null>
  mask: boolean
  toggleMask: () => void
  profitAmt: boolean
  toggleProfit: () => void
  showColCfg: boolean
  setShowColCfg: (v: boolean | ((p: boolean) => boolean)) => void
  toggleCol: (k: ColKey) => void
  listCols: Set<ColKey>
  resetCols: () => void
  /** 当前列表不适用的列(自选 / 无持仓分组的持仓类列):面板里不列出,已保存的勾选保持不变。 */
  hiddenColKeys?: ReadonlySet<ColKey>
  // v1.6.45:刷新按钮移顶栏(App #fc-header-refresh 插槽),自动刷新间隔改盘中/盘后自动定,
  // 本组件不再持有 refresh 相关 props 与「自动刷新」下拉。
}

const QUALITY_LABEL: Record<PnlQualityFilterKey, string> = {
  locked: '盘中锁定',
  live: '盘中实时',
  stale: '等待官方更新',
  both_missing: '数据缺失',
}


const RISK_KEYS: RiskKey[] = ['low', 'anomaly', 'qdii']
const QUALITY_KEYS: PnlQualityFilterKey[] = ['locked', 'live', 'stale', 'both_missing']

function MobileSortSheet({ sort, setSort, sortBy, sortAvailability, onClose }: {
  sort: SortState
  setSort: (s: SortState) => void
  sortBy: (k: string) => void
  sortAvailability: SortAvailability
  onClose: () => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  useEscapeStack(onClose)
  useBodyScrollLock()
  const { onKeyDown } = useDialogA11y(ref)
  return (
    <div className="sortsheet-scrim" onClick={onClose}>
      <div ref={ref} className="sortsheet" role="dialog" aria-modal="true" aria-label="排序方式" onClick={(e) => e.stopPropagation()} onKeyDown={onKeyDown}>
        <div className="sortsheet-handle" aria-hidden="true" />
        <div className="sortsheet-head sortsheet-head-sort">
          <span>排序方式</span>
          <button type="button" className="sortsheet-close" onClick={onClose} aria-label="关闭排序">×</button>
        </div>
        <button className={!sort.key ? 'sortsheet-row on' : 'sortsheet-row'} aria-pressed={!sort.key} onClick={() => { setSort({ key: null, dir: 'desc' }); onClose() }}>默认{!sort.key ? ' ✓' : ''}</button>
        {SORT_GROUPS.map((group) => (
          <section key={group.key} className="sortsheet-group" aria-labelledby={`sortsheet-${group.key}`}>
            <div id={`sortsheet-${group.key}`} className="sortsheet-group-label">{group.label}</div>
            <div className="sortsheet-group-items">
              {group.fields.map((o) => {
                const availability = sortAvailability[o.key]
                const disabled = availability?.available === false
                return (
                  <button key={o.key} className={o.key === sort.key ? 'sortsheet-row on' : 'sortsheet-row'} aria-pressed={o.key === sort.key} onClick={() => { sortBy(o.key); if (!disabled) onClose() }} disabled={disabled} title={availability?.reason}>
                    {o.label}{o.key === sort.key ? (sort.dir === 'asc' ? ' ▲' : ' ▼') : ''}
                    {/* 触屏没有悬停提示:置灰原因直接写在行内 */}
                    {disabled && availability?.reason ? <span className="sortsheet-note">{availability.reason}</span> : null}
                  </button>
                )
              })}
            </div>
          </section>
        ))}
      </div>
    </div>
  )
}

/** 桌面浮层按锚点后的实际空间限高；菜单内部滚动，避免末尾选项落到屏幕外。 */
function useViewportPopoverStyle(open: boolean, anchorRef: RefObject<HTMLDivElement | null>, panelRef: RefObject<HTMLDivElement | null>, side: 'left' | 'right') {
  const [style, setStyle] = useState<CSSProperties>({ visibility: 'hidden' })
  useLayoutEffect(() => {
    if (!open) return
    const place = () => {
      const anchor = anchorRef.current?.getBoundingClientRect()
      const panel = panelRef.current?.getBoundingClientRect()
      if (!anchor || !panel) return
      const edge = 12
      const gap = 6
      const minPanelHeight = Math.min(180, Math.max(0, window.innerHeight - edge * 2))
      const desiredTop = Math.round(anchor.bottom + gap)
      const top = Math.max(edge, Math.min(desiredTop, window.innerHeight - minPanelHeight - edge))
      const next: CSSProperties = {
        top,
        ...(side === 'right'
          ? { right: Math.max(edge, Math.round(window.innerWidth - anchor.right)) }
          : { left: Math.max(edge, Math.min(Math.round(anchor.left), window.innerWidth - panel.width - edge)) }),
        maxHeight: Math.max(0, window.innerHeight - top - edge),
        visibility: 'visible',
      }
      setStyle((prev) => (
        prev.top === next.top
        && prev.left === next.left
        && prev.right === next.right
        && prev.maxHeight === next.maxHeight
        && prev.visibility === next.visibility
          ? prev
          : next
      ))
    }
    place()
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(place)
    if (panelRef.current) observer?.observe(panelRef.current)
    window.addEventListener('resize', place)
    window.addEventListener('scroll', place, true)
    return () => {
      observer?.disconnect()
      window.removeEventListener('resize', place)
      window.removeEventListener('scroll', place, true)
    }
  }, [anchorRef, panelRef, open, side])
  return style
}

function ColumnGroup({ group, prefs }: { group: typeof COL_GROUPS[number]; prefs: Props }) {
  const keys = group.keys.filter((k) => !prefs.hiddenColKeys?.has(k))
  if (!keys.length) return null
  return (
    <fieldset className="sort-cfg-group">
      <legend>{group.label}</legend>
      <div className="sort-cfg-items">
        {keys.map((k) => (
          <label key={k} className="sort-cfg-item">
            <input type="checkbox" checked={prefs.listCols.has(k)} onChange={() => prefs.toggleCol(k)} /> {COL_META[k].label}
          </label>
        ))}
      </div>
    </fieldset>
  )
}

/** 只在面板打开时按可见的勾选项定初始状态，勾选或刷新不会打断手动开合。 */
function MoreColumns({ prefs }: { prefs: Props }) {
  const groups = COL_GROUPS.slice(1)
  const [open, setOpen] = useState(() => groups.some((group) =>
    group.keys.some((key) => !prefs.hiddenColKeys?.has(key) && prefs.listCols.has(key))))
  return (
    <details className="sort-cfg-more" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>更多</summary>
      {groups.map((group) => <ColumnGroup key={group.key} group={group} prefs={prefs} />)}
    </details>
  )
}

export default function FundsToolbar(p: Props) {
  const colCfgRef = useRef<HTMLDivElement>(null)
  const sortPopoverRef = useRef<HTMLDivElement>(null)
  const colCfgStyle = useViewportPopoverStyle(p.showColCfg, p.settingsRef, colCfgRef, 'right')
  const sortPopoverStyle = useViewportPopoverStyle(p.showSortMore && !p.isMobile, p.sortRef, sortPopoverRef, 'left')

  const curSortLabel = p.sort.key && SORT_FIELDS.some((o) => o.key === p.sort.key)
    ? `${SORT_FIELDS.find((o) => o.key === p.sort.key)?.label ?? '默认'}${p.sort.dir === 'asc' ? ' ▲' : ' ▼'}`
    : '默认'
  // v1.6.40 #4:popover 内可控筛选的生效数(标签 / 风险 / 收益质量)
  const filterN = (p.riskFilter ? 1 : 0) + (p.pnlQualityFilter ? 1 : 0) + (p.activeTag ? 1 : 0)
  const clearPopFilters = () => { p.clearRisk(); p.clearPnlQualityFilter(); p.clearTag() }

  return (
    <>
      <div className="toolbar">
        <div className="toolbar-info">
          {p.filteredCount !== null && <span>共 <b>{p.filteredCount}</b> 只</span>}
          {/* #8 当前筛选指示:一眼看出在筛什么 + 一键清除(已生效筛选可移除 chip,在列表上方) */}
          {p.riskFilter ? <button className="filter-active" onClick={p.clearRisk} title="清除风险筛选">筛选 · {RISK_LABEL[p.riskFilter]} ✕</button> : null}
          {p.activeTag ? <button className="filter-active" onClick={p.clearTag} title="清除标签筛选">标签 · {p.activeTag} ✕</button> : null}

          {p.pnlQualityFilter ? (
            <button className="filter-active" onClick={p.clearPnlQualityFilter} title="清除收益质量筛选">
              收益质量 · {QUALITY_LABEL[p.pnlQualityFilter]} ✕
            </button>
          ) : null}
        </div>
        <div className="toolbar-actions">
          {/* v1.6.40 #4:「筛选(N)」合并入口 —— 风险 / 收益质量 / 标签三组 chip,替代散在三处的筛选源 */}
          <div className="filter-wrap" ref={p.filterRef}>
            <button
              className={`filter-btn${filterN > 0 ? ' on' : ''}`}
              onClick={() => p.setShowFilter((v) => !v)}
              aria-expanded={p.showFilter} aria-controls={p.showFilter ? 'funds-filter-options' : undefined}
            >筛选{filterN > 0 ? `(${filterN})` : ''} ▾</button>
            {p.showFilter ? (
              <div id="funds-filter-options" className="filter-pop" role="group" aria-label="筛选">
                <div className="filter-group">
                  <div className="filter-group-label">风险</div>
                  <div className="filter-chips">
                    {RISK_KEYS.map((k) => (
                      <button key={k} type="button" className={`fpchip${p.riskFilter === k ? ' on' : ''}`} aria-pressed={p.riskFilter === k} onClick={() => p.toggleRisk(k)}>{RISK_LABEL[k]}</button>
                    ))}
                  </div>
                </div>
                <div className="filter-group">
                  <div className="filter-group-label">收益质量</div>
                  <div className="filter-chips">
                    {QUALITY_KEYS.map((k) => (
                      <button key={k} type="button" className={`fpchip${p.pnlQualityFilter === k ? ' on' : ''}`} aria-pressed={p.pnlQualityFilter === k} onClick={() => p.togglePnlQualityFilter(k)}>{QUALITY_LABEL[k]}</button>
                    ))}
                  </div>
                </div>
                {p.allTags.length > 0 ? (
                  <div className="filter-group">
                    <div className="filter-group-label">标签</div>
                    <div className="filter-chips">
                      {p.allTags.map((t) => (
                        <button key={t} type="button" className={`fpchip${p.activeTag === t ? ' on' : ''}`} aria-pressed={p.activeTag === t} onClick={() => p.setActiveTag(p.activeTag === t ? null : t)}>{t}</button>
                      ))}
                    </div>
                  </div>
                ) : null}
                {filterN > 0 ? <button type="button" className="filter-clear" onClick={clearPopFilters}>清除全部筛选</button> : null}
              </div>
            ) : null}
          </div>
          {/* v1.6.40 #4:排序收成单一下拉(桌面原多 chip 平铺 → 单按钮 + popover;移动仍底部 sheet) */}
          <div className="sortchips" ref={p.sortRef}>
            {p.isMobile ? (
              <div className="sortmore-wrap">
                <button className={`sortchip${p.sort.key ? ' on' : ''}`} onClick={() => p.setShowSortMore((v) => !v)} aria-haspopup="dialog" aria-expanded={p.showSortMore}>
                  排序 · {curSortLabel} ▾
                </button>
                {p.showSortMore ? (
                  <MobileSortSheet sort={p.sort} setSort={p.setSort} sortBy={p.sortBy} sortAvailability={p.sortAvailability} onClose={() => p.setShowSortMore(false)} />
                ) : null}
              </div>
            ) : (
              /* 桌面:单一排序下拉(锚定 popover,列全部字段 + 默认) */
              <div className="sortmore-wrap">
                <button className={`sortchip${p.sort.key ? ' on' : ''}`} onClick={() => p.setShowSortMore((v) => !v)} aria-expanded={p.showSortMore} aria-controls={p.showSortMore ? 'funds-sort-popover' : undefined} title="排序方式">
                  排序 · {curSortLabel} ▾
                </button>
                {p.showSortMore ? (
                  <div ref={sortPopoverRef} id="funds-sort-popover" className="sortmore-pop" style={sortPopoverStyle} role="group" aria-label="排序方式">
                    <button className={!p.sort.key ? 'sortmore-row on' : 'sortmore-row'} aria-pressed={!p.sort.key} onClick={() => { p.setSort({ key: null, dir: 'desc' }); p.setShowSortMore(false) }}>默认{!p.sort.key ? ' ✓' : ''}</button>
                    {SORT_GROUPS.map((group) => (
                      <div key={group.key} className="sortmore-group">
                        <div className="sortmore-group-label">{group.label}</div>
                        {group.fields.map((o) => {
                          const availability = p.sortAvailability[o.key]
                          const disabled = availability?.available === false
                          return (
                            <button key={o.key} className={o.key === p.sort.key ? 'sortmore-row on' : 'sortmore-row'} aria-pressed={o.key === p.sort.key} onClick={() => { p.sortBy(o.key); if (!disabled) p.setShowSortMore(false) }} disabled={disabled} title={availability?.reason}>
                              {o.label}{o.key === p.sort.key ? (p.sort.dir === 'asc' ? ' ▲' : ' ▼') : ''}
                            </button>
                          )
                        })}
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>
            )}
            <button
              type="button"
              className="sort-direction"
              disabled={!p.sort.key || p.sortAvailability[p.sort.key]?.available === false}
              aria-label={!p.sort.key ? '先选择排序字段' : `当前${p.sort.dir === 'asc' ? '升序，切换为降序' : '降序，切换为升序'}`}
              onClick={() => { if (p.sort.key) p.setSort({ key: p.sort.key, dir: p.sort.dir === 'asc' ? 'desc' : 'asc' }) }}
            >{p.sort.dir === 'asc' ? '↑ 升序' : '↓ 降序'}</button>
          </div>
          <div className="toolbar-icons">
            {/* #4 工具区分组:视图组(卡片/列表)| 系统组(设置 + 刷新)。
                v1.6.14:废全局 📊「展开重仓走势」—— 改单卡受控展开,无全局开关。 */}
            {/* v1.9.40 UI-RESP(拍板):手机固定紧凑列表 → 整个切换组不渲染
                (留一个必然被收敛回 list 的按钮只会让人以为坏了)。平板/桌面不变。 */}
            {p.isMobile ? null : (
              <div className="tgroup">
                <div className="view-toggle">
                  <button className={p.view === 'card' ? 'on' : ''} aria-pressed={p.view === 'card'} onClick={() => p.changeView('card')} title="卡片视图" aria-label="卡片视图"><Icon name="grid" /></button>
                  <button className={p.view === 'list' ? 'on' : ''} aria-pressed={p.view === 'list'} onClick={() => p.changeView('list')} title="列表视图" aria-label="列表视图"><Icon name="list" /></button>
                </div>
              </div>
            )}
            <div className="tgroup">
              <div className="settings-wrap" ref={p.settingsRef}>
                <button className="icon-btn" onClick={() => { p.setShowSettings((v) => !v); p.setShowColCfg(false) }} title="显示设置" aria-label="显示设置" aria-expanded={p.showSettings || p.showColCfg}><Icon name="gear" /></button>
                {p.showSettings ? (
                  <div className="settings-pop">
                    {/* v1.9.5:状态 emoji(🙈/👁)删除 —— 无 emoji 字体的环境渲染成方框;「已隐藏/显示中」文字已达意 */}
                    <button className="settings-row" onClick={p.toggleMask}><span>金额脱敏</span><span className="settings-act">{p.mask ? '已隐藏' : '显示中'}</span></button>
                    <button className="settings-row" onClick={p.toggleProfit}><span>收益显示</span><span className="settings-act">{p.profitAmt ? '¥ 金额' : '% 百分比'}</span></button>
                    <p className="settings-help">{PROFIT_DISPLAY_HELP}</p>
                    {/* v1.6.45:「自动刷新」下拉已删 —— 间隔由市场状态自动定(盘中 5s / 盘后 5m) */}
                    {/* v1.6.2:移动端「显示列」对紧凑 mrow 无效(列控制只影响桌面表格),隐藏入口避免误导 */}
                    {/* codex P0 #5:点「显示列」先关 settings 菜单 → 不再两浮层叠;col-cfg 改 ⚙ 下锚定 popover */}
                    {p.view === 'list' && !p.isCompactList ? <button className="settings-row" onClick={() => { p.setShowColCfg(true); p.setShowSettings(false) }}><span>显示列</span><span className="settings-act">设置…</span></button> : null}
                  </div>
                ) : null}
                {/* codex P0 #5:列设置改 ⚙ 下锚定 popover(原整行插入 79px 推布局)。放 settings-wrap 内,
                    与 settings-pop 共用 settingsRef 点外关闭,不改变列表位置。 */}
                {p.showColCfg && p.view === 'list' && !p.isCompactList ? (
                  <div ref={colCfgRef} className="sort-cfg" style={colCfgStyle}>
                    <div className="sort-cfg-head">显示列</div>
                    <div className="sort-cfg-body">
                      {p.hiddenColKeys ? <div className="sort-cfg-note">当前列表没有持仓，持仓类列已收起。</div> : null}
                      <ColumnGroup group={COL_GROUPS[0]} prefs={p} />
                      <MoreColumns prefs={p} />
                    </div>
                    <button className="sort-cfg-reset" type="button" onClick={p.resetCols} title="恢复当前列表默认列">↺ 恢复默认</button>
                  </div>
                ) : null}
              </div>
              {/* v1.6.45:RefreshButton 移顶栏(App #fc-header-refresh 插槽),工具栏系统组只剩 ⚙ */}
            </div>
          </div>
        </div>
      </div>
    </>
  )
}
