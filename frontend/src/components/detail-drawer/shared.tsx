import { useId, useState, type ReactNode } from 'react'

/** DetailDrawer 共享的 Section/Row 包装,所有子组件复用同款卡片视觉。 */
export function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="drawer-section">
      <h4>{title}</h4>
      {children}
    </section>
  )
}

export function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="drawer-row">
      <span className="drawer-row-label">{label}</span>
      <span className="drawer-row-val">{children}</span>
    </div>
  )
}

/** 专业明细按需挂载，默认不占阅读空间，也不触发子组件取数。 */
export function DetailGroup({ title, children }: { title: string; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  const headId = `detail-group-head-${id}`
  const panelId = `detail-group-panel-${id}`
  return (
    <section className="detail-group">
      <button type="button" id={headId} className="detail-group-toggle"
        aria-expanded={open} aria-controls={panelId} onClick={() => setOpen((value) => !value)}>
        <span aria-hidden="true">{open ? '▾' : '▸'}</span> {title}
      </button>
      <div id={panelId} role="region" aria-labelledby={headId} hidden={!open}>
        {open ? children : null}
      </div>
    </section>
  )
}
