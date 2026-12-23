import { useMemo, useState } from 'react'
import { toNum } from './format'

// 表格列排序。numericKeys 内的列按数值比(null 恒排末尾),其余按中文 localeCompare。
// numericKeys 须用稳定引用(模块常量),否则每次渲染新建 Set 会让 useMemo 失效。
export interface SortState { key: string | null; dir: 'asc' | 'desc' }

export type SortValueGetter<T> = (row: T, key: string) => unknown

/** 排序和可用性判断共用。整数分保留 bigint，避免转成浮点后相邻金额相等。 */
export function numericSortValue(value: unknown): number | bigint | null {
  return typeof value === 'bigint' ? value : toNum(value)
}

export function useSort<T>(
  rows: T[],
  numericKeys: Set<string>,
  initial: SortState = { key: null, dir: 'desc' },
  getValue?: SortValueGetter<T>,
) {
  const [sort, setSort] = useState<SortState>(initial)
  const sorted = useMemo(() => {
    const key = sort.key
    if (!key) return rows
    const mul = sort.dir === 'asc' ? 1 : -1
    const numeric = numericKeys.has(key)
    return [...rows].sort((a, b) => {
      const av = getValue ? getValue(a, key) : (a as Record<string, unknown>)[key]
      const bv = getValue ? getValue(b, key) : (b as Record<string, unknown>)[key]
      if (numeric) {
        const an = numericSortValue(av)
        const bn = numericSortValue(bv)
        if (an === null && bn === null) return 0
        if (an === null) return 1 // null 永远沉底
        if (bn === null) return -1
        return (an < bn ? -1 : an > bn ? 1 : 0) * mul
      }
      return String(av ?? '').localeCompare(String(bv ?? ''), 'zh') * mul
    })
  }, [rows, sort, numericKeys, getValue])

  const toggle = (key: string) =>
    setSort((s) => (s.key === key ? { key, dir: s.dir === 'asc' ? 'desc' : 'asc' } : { key, dir: 'desc' }))

  return { sorted, sort, toggle, setSort }
}
