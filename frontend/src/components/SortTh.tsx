import type { SortState } from '../useSort'

// 可排序表头单元格:点击切换排序,激活时显示 ▲/▼。
export default function SortTh({
  label,
  sortKey,
  sort,
  onSort,
  className,
  disabled = false,
  disabledReason,
}: {
  label: string
  sortKey: string
  sort: SortState
  onSort: (key: string) => void
  className?: string
  disabled?: boolean
  disabledReason?: string
}) {
  const active = !disabled && sort.key === sortKey
  // aria-sort 留在 <th>(语义正确);可点元素改用原生 <button> —— 键盘可聚焦 +
  // Enter/Space 触发,无障碍可排序。视觉由 .sortable-btn 重置成与原表头一致。
  return (
    <th className={`sortable ${className ?? ''}`} aria-sort={active ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none'}>
      <button
        type="button"
        className="sortable-btn"
        onClick={() => onSort(sortKey)}
        disabled={disabled}
        aria-disabled={disabled || undefined}
        title={disabledReason}
      >
        {label}
        {active ? <span className="sort-ind">{sort.dir === 'asc' ? '▲' : '▼'}</span>
          : !disabled ? <span className="sort-hint" aria-hidden="true">↕</span> : null}
      </button>
    </th>
  )
}
