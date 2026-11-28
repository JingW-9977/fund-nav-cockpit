import EmptyState from '../../components/EmptyState'
import { Icon } from '../../components/icons'
import { SkeletonCards, SkeletonTable } from '../../components/Skeleton'
import { useAuth } from '../../components/AuthContext'
import type { PnlQualityFilterKey, RiskKey } from './useFundsFilters'

interface Props {
  error: string | null
  loading: boolean
  view: 'card' | 'list'
  fundsLen: number
  // filters(决定"没有匹配" vs "tab 空")
  q: string
  searchQ: string
  activeTag: string | null
  riskFilter: RiskKey | null
  pnlQualityFilter: PnlQualityFilterKey | null
  tab: string
  // 操作 callback
  onReload: () => void
  /** 打开添加基金面板(默认加入方式随当前列表:持仓页加持仓,其余加自选)。 */
  onAddFund: () => void
  onLoadDemo: () => void
  demoBusy: boolean
  onAddManualWithPrefill: (kw: string) => void
  onClearFilters: () => void
}

/** v1.6.3:从 Funds.tsx 拆出来的空状态分支器。6 种 case 集中处理:
 *  错误 / 加载中 / 无基金 / 有筛选无匹配 / tab 空(holding/watch/其他分组)。
 *  原本 45 行 inline if/else 在 Funds.tsx 里把行数顶到 240+,拆出来后主文件 ≤220。 */
export default function FundsEmptyState(p: Props) {
  // v1.9.4 #3:read_only 隐藏添加/演示入口(写操作必 403);空态仍解释现状
  const { canWrite } = useAuth()
  if (p.error) {
    return <EmptyState icon={<Icon name="alert" size={40} />} title="加载失败" hint={p.error} action={<button className="btn btn-sm" onClick={p.onReload}>重试</button>} />
  }
  if (p.loading && p.fundsLen === 0) return p.view === 'list' ? <SkeletonTable /> : <SkeletonCards />
  if (p.fundsLen === 0) {
    return (
      <EmptyState
        icon={<Icon name="clipboard" size={40} />} title="还没有基金"
        hint={canWrite ? '加载演示数据会在当前账户添加基金，并为有净值的基金记一笔模拟买入。' : undefined}
        action={canWrite ? (
          <>
            <button className="btn btn-primary" onClick={p.onAddFund}>+ 添加基金</button>
            <button className="btn" onClick={p.onLoadDemo} disabled={p.demoBusy}>{p.demoBusy ? '加载中…' : '加载演示数据'}</button>
          </>
        ) : undefined}
      />
    )
  }
  if (p.q || p.activeTag || p.riskFilter || p.pnlQualityFilter) {
    return (
      <EmptyState
        icon={<Icon name="search" size={40} />} title="没有匹配的基金"
        action={
          <>
            {p.q && canWrite ? <button className="btn btn-sm btn-primary" onClick={() => p.onAddManualWithPrefill(p.searchQ.trim())}>＋ 添加「{p.searchQ.trim()}」</button> : null}
            <button className="btn btn-sm" onClick={p.onClearFilters}>清除筛选</button>
          </>
        }
      />
    )
  }
  // v1.9.40 UI-COPY:read_only 没有买入 / 改分组入口(写操作必 403)—— 空态只陈述现状,
  // 不给「买入后 / 归入此分组」这类做不到的指引。自选空态本就是中性陈述,两端共用。
  if (p.tab === 'holding') {
    return (
      <EmptyState
        icon={<Icon name="briefcase" size={40} />} title="暂无持仓"
        action={canWrite ? <button className="btn btn-sm btn-primary" onClick={p.onAddFund}>＋ 添加持仓</button> : undefined}
      />
    )
  }
  if (p.tab === 'watch') {
    return (
      <EmptyState
        icon={<Icon name="star" size={40} />} title="暂无自选"
        action={canWrite ? <button className="btn btn-sm btn-primary" onClick={p.onAddFund}>＋ 添加自选</button> : undefined}
      />
    )
  }
  return (
    <EmptyState
      icon={<Icon name="folder" size={40} />} title="该分组暂无基金"
      action={canWrite ? <button className="btn btn-sm btn-primary" onClick={p.onAddFund}>＋ 添加基金</button> : undefined}
    />
  )
}
