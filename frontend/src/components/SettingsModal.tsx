import { useRef, useState } from 'react'
import { isSessionEnding, redirectToLogin, subscribeSessionEnd } from '../api/sessionLifecycle'
import { useAuth } from './AuthContext'
import Modal from './Modal'
import { useConfirmDialog } from './useConfirmDialog'

// 数据与设置:CSV 导出 + 账户备份下载与持仓恢复。全部走现成运维端点(ops_routes)。
// 导出/下载是 GET(带 cookie 的普通链接即可);恢复是 raw body POST,需手动带 CSRF + X-Filename。
function readCsrf(): string {
  const m = document.cookie.match(/(?:^|;)\s*fccsrf\s*=\s*([^;]+)/)
  return m ? decodeURIComponent(m[1]) : ''
}

const EXPORTS = [
  { href: '/api/export/positions.csv', label: '持仓 CSV' },
  { href: '/api/export/funds.csv', label: '基金 CSV' },
  { href: '/api/export/transactions.csv', label: '流水 CSV' },
  { href: '/api/export/portfolio-history.csv', label: '组合历史 CSV' },
]

export default function SettingsModal({ onClose }: { onClose: () => void }) {
  const { canWrite } = useAuth()
  const fileRef = useRef<HTMLInputElement>(null)
  const [restoring, setRestoring] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  // v1.6.8 P1-3:备份恢复二次确认从 window.confirm 迁到项目 Modal(useConfirmDialog)。
  // 原生 confirm 在 iOS Safari 系统弹窗里 zindex 异常 / 触发 visualViewport resize,
  // 移动端体验割裂;改成同款 .modal-scrim Modal 后视觉与 SettingsModal 一致。
  const { confirm, dialog: confirmDialog } = useConfirmDialog()

  const onPickFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    e.target.value = '' // 允许重选同名文件
    if (!file) return
    // v1.6.17:前端先校验类型/大小给即时反馈(后端 ops_service MAX_UPLOAD_BYTES=10MB 仍是权威闸)。
    if (!/\.(zip|json)$/i.test(file.name)) {
      setMsg(null); setErr('请选择 .zip 或 .json 备份文件')
      return
    }
    const MAX_MB = 10
    if (file.size > MAX_MB * 1024 * 1024) {
      setMsg(null); setErr(`文件过大(${(file.size / 1024 / 1024).toFixed(1)}MB),备份上限 ${MAX_MB}MB,请确认选对文件`)
      return
    }
    const ok = await confirm({
      title: '从备份恢复持仓',
      msg: `恢复将用「${file.name}」覆盖当前账户的基金列表和持仓记录。组合历史和收益日历账本仅供归档。网页内无法撤销此次覆盖。确定恢复？`,
      confirmLabel: '恢复',
      danger: true,
    })
    if (!ok || isSessionEnding()) return
    setRestoring(true)
    setMsg(null)
    setErr(null)
    const controller = new AbortController()
    const timeoutId = window.setTimeout(() => controller.abort(), 30_000)
    const unsubscribe = subscribeSessionEnd(() => controller.abort())
    try {
      const resp = await fetch('/api/backup/upload', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'X-CSRF-Token': readCsrf(), 'X-Filename': encodeURIComponent(file.name) },
        body: file,
        signal: controller.signal,
      })
      if (resp.status === 401) { redirectToLogin(); return }
      let body: unknown
      try {
        body = await resp.json()
      } catch (parseError) {
        if (controller.signal.aborted) throw new DOMException('请求超时', 'AbortError')
        if (!resp.ok) throw new Error(`恢复失败(${resp.status})`)
        throw new Error('恢复响应无法确认；请核对当前数据后再操作')
      }
      if (controller.signal.aborted) throw new DOMException('请求超时', 'AbortError')
      const result = body && typeof body === 'object' ? body as Record<string, unknown> : null
      if (!resp.ok) throw new Error(typeof result?.detail === 'string' ? result.detail : `恢复失败(${resp.status})`)
      if (!result || !Number.isInteger(result.fund_count) || (result.fund_count as number) < 0) {
        throw new Error('恢复响应无法确认；请核对当前数据后再操作')
      }
      setMsg(`恢复成功:导入 ${result.fund_count} 只基金，正在更新页面数据。`)
      window.dispatchEvent(new Event('fc:data-restored'))
    } catch (e2) {
      setErr(controller.signal.aborted || (e2 && typeof e2 === 'object' && 'name' in e2 && e2.name === 'AbortError')
        ? '恢复请求超时；请核对当前数据后再操作' : e2 instanceof Error ? e2.message : '恢复失败')
    } finally {
      unsubscribe()
      window.clearTimeout(timeoutId)
      setRestoring(false)
    }
  }

  return (
    <>
    <Modal
      title="数据与设置"
      onClose={onClose}
      busy={restoring}
      footer={<button className="btn" onClick={onClose} disabled={restoring}>关闭</button>}
    >
      <div className="set-group">
        <h4>导出 CSV</h4>
        <div className="set-links">
          {EXPORTS.map((x) => (
            <a key={x.href} className="btn btn-sm" href={x.href} download>{x.label}</a>
          ))}
        </div>
      </div>

      {/* v1.9.40 UI-SEC:整块对 read_only 隐藏 —— 下载(GET)与恢复(POST)后端都已
          require_write_role 403,只留一个必然失败的按钮反而误导。逐表 CSV 导出不受影响。 */}
      {canWrite ? (
        <div className="set-group">
          <h4>账户备份</h4>
          <p className="form-hint">备份包含基金与持仓数据，并归档已有的组合历史和收益日历账本。网页恢复仅导入基金与持仓数据。</p>
          <div className="set-links">
            <a className="btn btn-sm" href="/api/backup/download" download>下载备份(.zip)</a>
            <button className="btn btn-sm" onClick={() => fileRef.current?.click()} disabled={restoring}>
              {restoring ? '恢复中…' : '从备份恢复持仓…'}
            </button>
            <input
              ref={fileRef}
              type="file"
              accept=".zip,.json,application/zip,application/json"
              hidden
              onChange={(e) => void onPickFile(e)}
            />
          </div>
          {msg ? <div className="form-hint down">{msg}</div> : null}
          {err ? <div className="form-error">{err}</div> : null}
        </div>
      ) : null}
    </Modal>
    {/* v1.6.8 P1-3:useConfirmDialog 渲染插槽 — DOM source order 在 SettingsModal Modal 之后,
        同 z-index=30 但盖到上面;onClose 走自己的 resolve(false) 不影响 SettingsModal。 */}
    {confirmDialog}
    </>
  )
}
