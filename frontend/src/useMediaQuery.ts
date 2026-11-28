import { useEffect, useState } from 'react'

// 响应式断点 hook:把 CSS media query 接到 React,用于"移动端换一种渲染"
// (如工具栏排序:窄屏收成单个下拉,宽屏铺开 chips)。纯展示分流,不改数据。
export function useMediaQuery(query: string): boolean {
  const [match, setMatch] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const mq = window.matchMedia(query)
    const onChange = () => setMatch(mq.matches)
    onChange()   // 订阅前同步一次,避免 query 变化期错过
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [query])
  return match
}
