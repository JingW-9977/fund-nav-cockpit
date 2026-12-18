import { useState } from 'react'
import { ApiError, api } from '../../api/client'
import { isMutualFund } from '../../format'
import { useAuth } from '../AuthContext'

/** 管理员维护入口中的改锚 / 恢复自动，保留系统级影响的二次确认。
 *  复用 PUT /api/funds/{code} 的 anchor 字段(空串 = 恢复自动适配)。保存成功调 onChanged → 父 reload。
 *  v1.9.0 多用户:手动锚升为全局系统级设置(影响所有用户估值口径),仅 admin 可改 ——
 *  非 admin 不渲染入口(服务端 403 是真闸,这里只是不给会失败的按钮)。
 *  ★ v1.9.24:这里改出来的新锚若没登记进 `core/engine/monitor.py::_ANCHOR_DESC`,
 *  详情页「跟踪锚」会兜底显示 f"{qt_code} 拟合" —— 换锚后记得补那张表(历史漏了三轮,
 *  2026-07-27 扫出 10 个锚缺文案、影响 5 只持仓)。 */
export default function AnchorEditControl({ code, currentAnchor, onChanged, onSavingChange }: {
  code: string
  currentAnchor: string
  onChanged?: () => void
  /** 外层弹窗同步在途状态，避免提交期间被关闭。 */
  onSavingChange?: (saving: boolean) => void
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [confirmAnchor, setConfirmAnchor] = useState<string | null>(null)
  // 香港互认份额：参照指数是美股、港股这类外币口径时，对冲份额不叠加汇率、非对冲份额叠加。
  // 名称写明的由后端按目录判断；没写明时管理员在这里说明，否则后端拒绝登记。
  const mutual = isMutualFund(code)
  const [hedge, setHedge] = useState<'' | 'hedged' | 'unhedged'>('')
  // 只有已确认的管理员身份可见；身份缺失不沿用旧的管理员兼容。
  const { isAdmin } = useAuth()

  if (!isAdmin) return null

  const submit = async (anchor: string) => {
    setSaving(true)
    onSavingChange?.(true)
    setErr(null)
    try {
      await api.put(`/api/funds/${code}`, mutual && anchor && hedge ? { anchor, anchor_fx_hedge: hedge } : { anchor })
      setEditing(false)
      setConfirmAnchor(null)
      onChanged?.()
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) return
      setErr(e instanceof Error ? e.message : '保存失败')
    } finally {
      setSaving(false)
      onSavingChange?.(false)
    }
  }

  if (!editing) {
    return (
      <button type="button" className="anchor-edit-btn" onClick={() => { setDraft(currentAnchor); setConfirmAnchor(null); setEditing(true) }}>
        改锚
      </button>
    )
  }
  return (
    <span className="anchor-edit">
      <input
        className="input anchor-edit-input" value={draft} maxLength={20} disabled={saving || confirmAnchor !== null}
        onChange={(e) => setDraft(e.target.value)} placeholder={mutual ? '如 usNDX 或 hkHSI' : '如 sh000300'} aria-label="手动锚代码"
      />
      {mutual ? (
        <select className="input" value={hedge} disabled={saving || confirmAnchor !== null}
          onChange={(e) => setHedge(e.target.value as '' | 'hedged' | 'unhedged')} aria-label="份额对冲方式">
          <option value="">对冲方式：按份额名称</option>
          <option value="hedged">人民币对冲（不叠加汇率）</option>
          <option value="unhedged">非对冲（叠加汇率）</option>
        </select>
      ) : null}
      <span className="muted">系统级锚，操作会影响所有账户并重建该基金误差样本。{mutual ? '互认份额只支持美股或港股指数作参照，没有自动识别，撤销后只显示官方净值。' : ''}</span>
      {confirmAnchor === null ? <>
      <button type="button" className="btn" onClick={() => setConfirmAnchor(draft.trim())} disabled={saving}>确定</button>
      <button type="button" className="btn" onClick={() => setConfirmAnchor('')} disabled={saving} title={mutual ? '撤销登记的参照指数，只显示官方净值' : '清手动锚,系统重新自动识别'}>{mutual ? '撤销登记' : '恢复自动'}</button>
      </> : <>
      <span className="muted">{currentAnchor || '未设置'} → {confirmAnchor || (mutual ? '撤销登记' : '恢复自动')}</span>
      <button type="button" className="btn" onClick={() => void submit(confirmAnchor)} disabled={saving}>确认应用到所有账户</button>
      <button type="button" className="btn" onClick={() => { setConfirmAnchor(null); setErr(null) }} disabled={saving}>返回修改</button>
      </>}
      <button type="button" className="btn" onClick={() => { setEditing(false); setConfirmAnchor(null); setErr(null) }} disabled={saving}>取消</button>
      {err ? <span className="form-error">{err}</span> : null}
    </span>
  )
}
