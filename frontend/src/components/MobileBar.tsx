import type { ReactNode } from 'react'
import { isMarketTab } from '../pages/funds/market'

// 移动端底部主导航(v1.9.4 M5,重做 v1.1.0「添加/设置/回顶」操作栏职责)。
// 实景截图核实:列表深滚后页内 vtabs 完全滚出,三大主视图不可达;而「添加/回顶」低频却常驻。
// 改为 汇总 / 持仓 / 自选 / 更多 四格:重复点当前视图回顶(替代常驻回顶),切视图同时回顶;
// 添加入口收敛到搜索框右侧(SearchAddBar,read_only 门控在那);「更多」= 设置面(主题/脱敏/
// 收益单位/备份/改密/安全/登出)。市场视图(mkt:*)时汇总格 on-soft 软高亮 —— 与 FundsTabs
// 同语义(「点汇总即回汇总」,不谎称当前就是汇总页)。
// 图标用内联 SVG(currentColor)—— 本组件原用 emoji(＋/⚙/↑),无 emoji 字体的环境渲染成
// 方框(Linux 实景截图核实),SVG 字形跨系统稳定。
interface Props {
  tab: string
  setTab: (t: string) => void
  onMore: () => void
}

const IC: Record<string, ReactNode> = {
  summary: (
    <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
      <g fill="none" stroke="currentColor" strokeWidth="1.5">
        <rect x="1.5" y="1.5" width="5.3" height="5.3" rx="1.2" />
        <rect x="9.2" y="1.5" width="5.3" height="5.3" rx="1.2" />
        <rect x="1.5" y="9.2" width="5.3" height="5.3" rx="1.2" />
        <rect x="9.2" y="9.2" width="5.3" height="5.3" rx="1.2" />
      </g>
    </svg>
  ),
  holding: (
    <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
      <path d="M2 4h12M2 8h12M2 12h8" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  ),
  watch: (
    <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
      <path
        d="M8 1.8l1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z"
        fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round"
      />
    </svg>
  ),
  more: (
    <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
      <g fill="currentColor">
        <circle cx="3" cy="8" r="1.4" />
        <circle cx="8" cy="8" r="1.4" />
        <circle cx="13" cy="8" r="1.4" />
      </g>
    </svg>
  ),
}

const VIEWS = [
  { key: 'summary', label: '汇总' },
  { key: 'holding', label: '持仓' },
  { key: 'watch', label: '自选' },
] as const

export default function MobileBar({ tab, setTab, onMore }: Props) {
  const go = (t: string) => {
    if (tab === t) {
      // 重复点当前视图 = 回顶(替代旧常驻「回顶」格)
      window.scrollTo({ top: 0, behavior: 'smooth' })
      return
    }
    setTab(t)
    // 切视图内容整体重排,直接回顶(不 smooth,避免与重排打架)
    window.scrollTo({ top: 0 })
  }
  const cls = (t: string) => {
    if (tab === t) return 'mobilebar-btn on'
    if (t === 'summary' && isMarketTab(tab)) return 'mobilebar-btn on-soft'
    return 'mobilebar-btn'
  }
  return (
    <nav className="mobilebar" aria-label="移动端主导航">
      {VIEWS.map((v) => (
        <button
          key={v.key}
          type="button"
          className={cls(v.key)}
          aria-current={tab === v.key ? 'page' : undefined}
          onClick={() => go(v.key)}
          aria-label={v.label}
        >
          <span className="mb-ic" aria-hidden>{IC[v.key]}</span>
          <span className="mb-tx">{v.label}</span>
        </button>
      ))}
      <button type="button" className="mobilebar-btn" onClick={onMore} aria-label="更多">
        <span className="mb-ic" aria-hidden>{IC.more}</span>
        <span className="mb-tx">更多</span>
      </button>
    </nav>
  )
}
