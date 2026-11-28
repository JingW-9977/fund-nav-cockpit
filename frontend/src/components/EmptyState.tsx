import type { ReactNode } from 'react'

// 空 / 错误态统一展示:大图标 + 标题 + 说明 + 可选操作。
// 比纯文字 "暂无数据" 更友好,且能直接挂操作按钮(添加 / 重试 / 清筛选)。
// v1.10.17(T58):icon 接 ReactNode —— 调用方传 <Icon name=… size={40} />(内联 SVG,
// currentColor),不再传 emoji;字符串仍兼容(老调用 / 测试)。
export default function EmptyState({
  icon, title, hint, action,
}: {
  icon: ReactNode
  title: string
  hint?: string
  action?: ReactNode
}) {
  return (
    <div className="empty-state">
      <div className="empty-icon" aria-hidden="true">{icon}</div>
      <div className="empty-title">{title}</div>
      {hint ? <div className="empty-hint">{hint}</div> : null}
      {action ? <div className="empty-action">{action}</div> : null}
    </div>
  )
}
