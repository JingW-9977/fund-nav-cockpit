import { useRef, type KeyboardEvent } from 'react'

interface Props {
  tab: string
  setTab: (t: string) => void
  groups: string[]
  /** v1.8.12 #3:当前在市场视图(tab='mkt:*')—— 汇总 tab 给软高亮表达「从汇总进来的子视图」。 */
  marketActive?: boolean
  /**
   * v1.9.40 UI-RESP:手机(≤640px)底栏已是主导航,顶部再放一排同名「汇总/持仓/自选」
   * 是重复导航 —— 传 true 只隐藏这三个**系统** tab,用户自定义分组 tab 原地保留
   * (分组在底栏没有对应格,隐掉就真丢入口了);移动端「更多」面里另有一份分组入口。
   * 三个系统 tab 全隐且没有分组时整行不渲染,不留空白与 margin。
   */
  hideSystemTabs?: boolean
}

// v1.8.3:导航 tab 收敛为 汇总 / 持仓 / 自选 + 用户手动分组;系统市场桶(A股/海外)
//   不在导航出现 —— 仅经汇总页市场卡进入,列表顶部用可关闭上下文条(MarketSummaryBar)表达当前市场。
// v1.8.12 拍板:「全部」tab 不要(实景复验嫌重)—— 持仓/自选两分即完备(市场分布只算持仓,
//   未持仓全归自选)。拖拽排序门控随之从 tab='all' 挪到 'holding'(TODO 记录过的替代方案);
//   'all' 成为死 tab 值,存量 localStorage 残留在 useFundsFilters init 清洗为 'holding'。
// v1.8.12 #3:市场视图(mkt:*)时汇总 tab 给 on-soft 软高亮 —— 之前无任何 tab 高亮,
//   用户失去「我在哪」锚点;软态(描边非实底)不谎称「当前就是汇总页」,语义是「× 即回汇总」。
export default function FundsTabs({ tab, setTab, groups, marketActive, hideSystemTabs }: Props) {
  const ref = useRef<HTMLDivElement>(null)
  const visibleGroupSelected = hideSystemTabs && groups.includes(tab)
  const hasVisibleSelection = hideSystemTabs ? groups.includes(tab)
    : ['summary', 'holding', 'watch', ...groups].includes(tab) || !!marketActive
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return
    const tabs = Array.from(ref.current?.querySelectorAll<HTMLButtonElement>('[role="tab"]') ?? [])
    if (tabs.length === 0) return
    const current = Math.max(0, tabs.indexOf(document.activeElement as HTMLButtonElement))
    const next = e.key === 'Home' ? 0
      : e.key === 'End' ? tabs.length - 1
        : e.key === 'ArrowRight' ? (current + 1) % tabs.length
          : (current - 1 + tabs.length) % tabs.length
    e.preventDefault()
    tabs[next].focus()
    tabs[next].click()
  }
  const tabProps = (key: string, fallbackFocusable = false) => {
    const selected = tab === key || (key === 'summary' && !!marketActive)
    return {
      type: 'button' as const,
      role: 'tab' as const,
      'aria-selected': selected,
      // 系统 tab 被手机底栏接管时，当前通常是 holding/watch/summary；可见分组里没有
      // aria-selected=true。给首个分组一个 roving focus 锚，否则整排全是 -1，Tab 键进不来。
      tabIndex: selected || fallbackFocusable ? 0 : -1,
    }
  }
  // 手机上三个系统 tab 与底栏重复 → 只隐它们;没有自定义分组时整行不渲染
  if (hideSystemTabs && groups.length === 0) return null
  return (
    <div ref={ref} className="vtabs" role="tablist" aria-label={hideSystemTabs ? '基金分组' : '基金视图'} onKeyDown={onKeyDown}>
      {hideSystemTabs ? null : (
        <>
          <button {...tabProps('summary', !hasVisibleSelection)} className={tab === 'summary' ? 'vtab on' : marketActive ? 'vtab on-soft' : 'vtab'} onClick={() => setTab('summary')}>汇总</button>
          <button {...tabProps('holding')} className={tab === 'holding' ? 'vtab on' : 'vtab'} onClick={() => setTab('holding')}>持仓</button>
          <button {...tabProps('watch')} className={tab === 'watch' ? 'vtab on' : 'vtab'} onClick={() => setTab('watch')}>自选</button>
        </>
      )}
      {groups.map((g, index) => (
        <button {...tabProps(g, !!hideSystemTabs && !visibleGroupSelected && index === 0)} key={g} className={tab === g ? 'vtab on vtab-group' : 'vtab vtab-group'} onClick={() => setTab(g)}>{g}</button>
      ))}
    </div>
  )
}
