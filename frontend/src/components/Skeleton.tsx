import type { CSSProperties } from 'react'

// 骨架屏:加载占位(微光横扫)。基元 Skeleton + 卡片/列表/重仓三种成型骨架。
// 颜色走 --skel-* 变量,明暗主题各自适配;prefers-reduced-motion 下停掉扫光(见 global.css)。
interface SkelProps {
  w?: number | string
  h?: number | string
  r?: number | string
  className?: string
}

export function Skeleton({ w, h, r, className }: SkelProps) {
  const style: CSSProperties = { width: w, height: h, borderRadius: r }
  return <span className={`skeleton ${className ?? ''}`} style={style} aria-hidden="true" />
}

// 单张卡片骨架(对齐富卡片:标题 + 代码 + 4 指标 + 一条折叠条)
export function SkeletonCard() {
  return (
    <div className="fund-card skel-card" aria-hidden="true">
      <div className="skel-line">
        <Skeleton w="55%" h={15} />
        <Skeleton w={36} h={18} r={10} />
      </div>
      <Skeleton w="42%" h={11} />
      <div className="skel-metrics">
        <Skeleton h={14} /><Skeleton h={14} /><Skeleton h={14} /><Skeleton h={14} />
      </div>
      <Skeleton h={32} r={8} />
    </div>
  )
}

// 卡片网格骨架(首屏加载用)
export function SkeletonCards({ n = 6 }: { n?: number }) {
  return (
    <div className="fund-grid">
      {Array.from({ length: n }, (_, i) => <SkeletonCard key={i} />)}
    </div>
  )
}

// 汇总首载按今日焦点、官方资产与市场卡占位，避免弱网时整列跳动。
export function SkeletonSummary() {
  return (
    <div role="status" aria-label="正在加载汇总">
      <div className="summary-cockpit" aria-hidden="true">
        <div className="today-focus summary-focus-skeleton">
          <div className="skel-line"><Skeleton w={80} h={18} /><Skeleton w={68} h={18} /></div>
          <Skeleton w="62%" h={42} />
          <Skeleton w="85%" h={12} />
          <div className="today-focus-markets">
            <div><Skeleton w={62} h={14} /><Skeleton w="70%" h={23} /></div>
            <div><Skeleton w={62} h={14} /><Skeleton w="70%" h={23} /></div>
          </div>
          <Skeleton w="78%" h={11} />
        </div>
        <div className="asset-bar asset-bar-full" aria-hidden="true">
          <div className="returns-overview summary-returns-skeleton">
            <div className="skel-line summary-skel-top">
              <Skeleton w="38%" h={27} />
              <Skeleton w={68} h={20} />
            </div>
            <div className="summary-skel-overview-metrics">
              <Skeleton w={108} h={17} />
              <Skeleton w={88} h={17} />
            </div>
            <Skeleton w="60%" h={18} />
            <Skeleton className="summary-skel-plot" r={8} />
          </div>
        </div>
      </div>
      <div className="sum-section-title" aria-hidden="true"><Skeleton w={72} h={13} /></div>
      <div className="sum-grid" aria-hidden="true">
        {Array.from({ length: 2 }, (_, i) => (
          <div className="sum-card summary-skel-card" key={i}>
            <div className="skel-line">
              <Skeleton w="38%" h={16} />
              <Skeleton w={52} h={14} />
            </div>
            <Skeleton w="30%" h={11} />
            <Skeleton w="58%" h={24} />
            <div className="skel-metrics">
              <Skeleton h={13} /><Skeleton h={13} />
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}

// 列表视图骨架(首屏加载且偏好列表时用)
export function SkeletonTable({ n = 8 }: { n?: number }) {
  return (
    <div className="table-wrap skel-table" aria-hidden="true">
      {Array.from({ length: n }, (_, i) => (
        <div className="skel-trow" key={i}>
          <Skeleton w="38%" h={13} />
          <Skeleton w={56} h={13} />
          <Skeleton w={48} h={13} />
        </div>
      ))}
    </div>
  )
}

// 重仓/小表骨架(NavChart 外的内联面板用)
export function SkeletonRows({ n = 4 }: { n?: number }) {
  return (
    <div className="skel-rows" aria-hidden="true">
      {Array.from({ length: n }, (_, i) => (
        <div className="skel-trow" key={i}>
          <Skeleton w="45%" h={12} />
          <Skeleton w={40} h={12} />
          <Skeleton w={36} h={12} />
        </div>
      ))}
    </div>
  )
}
