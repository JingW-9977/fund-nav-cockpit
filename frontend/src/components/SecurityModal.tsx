import { useCallback, useEffect, useState } from 'react'
import { ApiError, api } from '../api/client'
import type { AuditEntry, AuditPage, SessionInfo, SessionsPayload } from '../api/types'
import { useAuth } from './AuthContext'
import Modal from './Modal'
import { useConfirmDialog } from './useConfirmDialog'

// 安全与日志(v1.6.44):活跃会话管理 + 操作审计日志,桌面 UserMenu / 移动设置面共用。
// 会话:后端按 cookie 标记 current;当前会话不提供「注销」(要下线本机走登出),
// 其余可单个注销,存在其它设备时给「注销其它全部设备」(useConfirmDialog 二次确认)。
// 日志:/api/audit/log 新→旧分页,「加载更多」追加；action 与 details 都按白名单字段化，
// 未收录内容统一收成「其他操作」或直接省略，不在浏览器复刻原始审计 JSON。

const PAGE = 20

// 与 web/ 各处 audit(user, "<action>") 的实际动作名对齐(grep 盘点于 v1.6.44)
const ACTION_LABELS: Record<string, string> = {
  login: '登录',
  change_password: '修改密码',
  session_revoke: '注销会话',
  session_revoke_others: '注销其它设备',
  create_fund: '添加基金',
  update_fund: '编辑基金',
  delete_fund: '删除基金',
  batch_delete_funds: '批量删除基金',
  batch_update_funds: '批量更新基金',
  reorder_funds: '调整排序',
  buy: '买入',
  retry_failed_buy: '重试申购结算',
  sell: '卖出',
  dca_check: '核对定投记录',
  dca_void: '撤销定投记录',
  void_mutual_pending: '撤销互认待结算记录',
  correct_mutual_pending: '更正互认待结算记录',
  backup_download: '下载备份',
  backup_upload: '恢复备份',
  logout: '退出登录',
  create_user: '创建账号',
  create_readonly_user: '创建只读账号',
  update_user: '更新账号',
  delete_user: '删除账号',
}

function fmtEpoch(sec?: number | null): string {
  if (!sec) return '—'
  const d = new Date(sec * 1000 + 8 * 3600_000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`
}

/** "2026-06-10T12:01:02+08:00" → "06-10 12:01"(审计行紧凑显示;ts 本就是 BJT,不做换算) */
function fmtAuditTs(ts?: string): string {
  if (!ts || ts.length < 16) return ts ?? '—'
  return `${ts.slice(5, 10)} ${ts.slice(11, 16)}`
}

function deviceInfo(ua?: string | null): { mobile: boolean | null; browser: string } {
  if (!ua) return { mobile: null, browser: '未知设备' }
  const mobile = /Mobile|Android|iPhone|iPad/i.test(ua)
  let browser = '浏览器'
  if (/Edg\//.test(ua)) browser = 'Edge'
  else if (/Chrome\//.test(ua)) browser = 'Chrome'
  else if (/Firefox\//.test(ua)) browser = 'Firefox'
  else if (/Safari/.test(ua)) browser = 'Safari'
  return { mobile, browser }
}

function DeviceIcon({ mobile }: { mobile: boolean }) {
  return mobile ? (
    <svg className="sess-device-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" role="img" aria-label="移动设备">
      <rect x="7" y="2.5" width="10" height="19" rx="2" /><line x1="10" y1="18.5" x2="14" y2="18.5" />
    </svg>
  ) : (
    <svg className="sess-device-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" role="img" aria-label="桌面设备">
      <rect x="3" y="4" width="18" height="13" rx="2" /><line x1="8" y1="21" x2="16" y2="21" /><line x1="12" y1="17" x2="12" y2="21" />
    </svg>
  )
}

export interface AuditDetailItem {
  key: string
  label: string
  value: string
}

const SENSITIVE_DETAIL_LABELS: Record<string, string> = {
  shares: '份额',
  nav: '成交净值',
  amount: '金额',
  cost: '成本',
  pnl: '收益',
  percent: '比例',
  fee: '费用',
  market_val: '市值',
  value: '输入值',
}
const COUNT_DETAIL_LABELS: Record<string, string> = {
  count: '数量',
  total: '总数',
  succeeded_count: '成功',
  failed_count: '失败',
  fund_count: '基金数',
  size: '文件大小(B)',
  declared: '声明大小(B)',
  received: '已接收(B)',
  limit: '上限(B)',
}
const CHANGED_FIELD_LABELS: Record<string, string> = {
  name: '名称',
  shares: '份额',
  cost: '成本',
  created: '持有日期',
  user_tags: '标签',
  group: '分组',
  dca: '定投',
  anchor: '估值锚',
  market_group: '市场归属',
}
const hasOwn = (record: Record<string, unknown>, key: string) => Object.prototype.hasOwnProperty.call(record, key)

function auditActionLabel(action?: string): string {
  return action && hasOwn(ACTION_LABELS, action) ? ACTION_LABELS[action] : '其他操作'
}

/** 安全中心详情固定字段化；即使连到旧后端，也不渲染未知键或任何精确交易数值。 */
export function formatAuditDetails(v: unknown): AuditDetailItem[] {
  if (!v || typeof v !== 'object' || Array.isArray(v)) return []
  const details = v as Record<string, unknown>
  const items: AuditDetailItem[] = []
  const code = details.code
  if (typeof code === 'string' && /^[A-Za-z0-9._-]{1,32}$/.test(code)) {
    items.push({ key: 'code', label: '基金', value: code })
  }

  const changed = new Set<string>()
  if (details.fields && typeof details.fields === 'object' && !Array.isArray(details.fields)) {
    Object.keys(details.fields as Record<string, unknown>).forEach((key) => {
      if (hasOwn(CHANGED_FIELD_LABELS, key)) changed.add(key)
    })
  }
  if (Array.isArray(details.changed_fields)) {
    details.changed_fields.forEach((key) => {
      if (typeof key === 'string' && hasOwn(CHANGED_FIELD_LABELS, key)) changed.add(key)
    })
  }
  if ('group' in details) changed.add('group')
  if (changed.size > 0) {
    items.push({
      key: 'changed_fields',
      label: '修改字段',
      value: Array.from(changed).map((key) => CHANGED_FIELD_LABELS[key]).join('、'),
    })
  }

  Object.entries(SENSITIVE_DETAIL_LABELS).forEach(([key, label]) => {
    if (details[key] != null) items.push({ key, label, value: '••••' })
  })
  Object.entries(COUNT_DETAIL_LABELS).forEach(([key, label]) => {
    const value = details[key]
    if (typeof value === 'number' && Number.isFinite(value) && value >= 0) {
      items.push({ key, label, value: String(value) })
    }
  })
  if (typeof details.all === 'boolean') {
    items.push({ key: 'all', label: '操作范围', value: details.all ? '全部份额' : '指定份额' })
  }
  if (typeof details.self === 'boolean') {
    items.push({ key: 'self', label: '会话', value: details.self ? '本机' : '其它设备' })
  }
  if (details.error != null) {
    items.push({ key: 'error', label: '失败详情', value: '已保护' })
  }
  return items
}

export default function SecurityModal({ onClose }: { onClose: () => void }) {
  // v1.9.4 #3:read_only 隐藏注销会话入口(POST 必 403);查看会话/审计日志是 GET 保留
  const { canWrite } = useAuth()
  const [sessions, setSessions] = useState<SessionInfo[] | null>(null)
  // codex P2:sessions==null 不能身兼「加载中」与「未加载」双语义 —— 首载失败时
  // 错误与「加载中…」会并排永驻。loading 单独成态,失败后归位只留错误。
  const [sessLoading, setSessLoading] = useState(true)
  const [sessErr, setSessErr] = useState<{ message: string; readFailed: boolean } | null>(null)
  const [busy, setBusy] = useState<string | null>(null) // 注销中的会话 id / 'others'
  const [audit, setAudit] = useState<AuditEntry[]>([])
  const [auditOffset, setAuditOffset] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [auditLoading, setAuditLoading] = useState(true)
  const [auditErr, setAuditErr] = useState<string | null>(null)
  const { confirm, dialog: confirmDialog } = useConfirmDialog()

  const loadSessions = useCallback(async () => {
    setSessLoading(true)
    try {
      const p = await api.get<SessionsPayload>('/api/auth/sessions')
      setSessions(p.sessions ?? [])
      setSessErr(null)
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) setSessErr({ message: e instanceof Error ? e.message : '会话列表加载失败', readFailed: true })
    } finally {
      setSessLoading(false)
    }
  }, [])

  const loadAudit = useCallback((offset: number) => {
    setAuditLoading(true)
    api.get<AuditPage>(`/api/audit/log?offset=${offset}&limit=${PAGE}`)
      .then((p) => {
        const got = p.entries ?? []
        setAudit((prev) => (offset === 0 ? got : [...prev, ...got]))
        setAuditOffset(offset + got.length)
        setHasMore(Boolean(p.has_more))
        setAuditErr(null)
      })
      .catch((e) => {
        if (!(e instanceof ApiError && e.status === 401)) setAuditErr(e instanceof Error ? e.message : '日志加载失败')
      })
      .finally(() => setAuditLoading(false))
  }, [])

  useEffect(() => { void loadSessions(); loadAudit(0) }, [loadSessions, loadAudit])

  const revoke = async (sid: string) => {
    setBusy(sid)
    try {
      await api.post('/api/auth/sessions/revoke', { id: sid })
      await loadSessions()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) setSessErr({ message: e instanceof Error ? e.message : '注销失败', readFailed: false })
    } finally {
      setBusy(null)
    }
  }

  const others = (sessions ?? []).filter((s) => !s.current).length

  const revokeOthers = async () => {
    const ok = await confirm({
      title: '注销其它设备',
      msg: `将注销除本机外的 ${others} 个会话,对应设备需重新登录。确定继续?`,
      confirmLabel: '注销',
      danger: true,
    })
    if (!ok) return
    setBusy('others')
    try {
      await api.post('/api/auth/sessions/revoke-others')
      await loadSessions()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) setSessErr({ message: e instanceof Error ? e.message : '注销失败', readFailed: false })
    } finally {
      setBusy(null)
    }
  }

  return (
    <>
    <Modal title="安全与日志" onClose={onClose} footer={<button className="btn" onClick={onClose}>关闭</button>}>
      <div className="set-group">
        <h4>活跃会话</h4>
        {sessLoading && sessions == null ? <div className="form-hint">加载中…</div> : null}
        {!sessLoading && !sessErr && sessions?.length === 0 ? <div className="form-hint">暂无活跃会话</div> : null}
        {sessions?.map((s) => {
          const device = deviceInfo(s.ua)
          return <div key={s.id} className="sess-row">
            <div className="sess-main">
              <div className="sess-dev">
                {device.mobile == null ? null : <DeviceIcon mobile={device.mobile} />}
                <span>{device.browser}{s.ip ? ` · ${s.ip}` : ''}</span>
              </div>
              <div className="sess-meta">登录 {fmtEpoch(s.created)} · 到期 {fmtEpoch(s.expires)}</div>
            </div>
            {s.current
              ? <span className="sess-cur">本机</span>
              : canWrite ? (
                <button className="btn btn-sm" onClick={() => void revoke(s.id)} disabled={busy != null || sessLoading}>
                  {busy === s.id ? '注销中…' : '注销'}
                </button>
              ) : null}
          </div>
        })}
        {others > 0 && canWrite ? (
          <button className="btn btn-sm sess-revoke-all" onClick={() => void revokeOthers()} disabled={busy != null || sessLoading}>
            {/* v1.9.5:⏻(U+23FB)前缀删 —— Win/iOS 默认字体覆盖差,多平台渲染成方框 */}
            {busy === 'others' ? '注销中…' : `注销其它全部设备(${others})`}
          </button>
        ) : null}
        {sessErr ? <div className="form-error" role="alert">{sessErr.message}</div> : null}
        {sessErr?.readFailed && (
          <button type="button" className="btn btn-sm" disabled={sessLoading || busy != null} onClick={() => void loadSessions()}>
            {sessLoading ? '重试中…' : '重试会话列表'}
          </button>
        )}
      </div>

      <div className="set-group">
        <h4>操作日志</h4>
        <div className="audit-list">
          {audit.map((e, i) => {
            const details = formatAuditDetails(e.details)
            return (
              <div key={`${e.ts}-${i}`} className="audit-row">
                <span className="audit-ts">{fmtAuditTs(e.ts)}</span>
                <span className={e.ok ? 'audit-act' : 'audit-act fail'}>
                  {auditActionLabel(e.action)}{e.ok ? '' : ' ✗'}
                </span>
                <span className="audit-det">
                  {e.ip ? (
                    <span className="audit-field">
                      <span className="audit-field-label">来源</span><span className="audit-field-value">{e.ip}</span>
                    </span>
                  ) : null}
                  {details.map((item) => (
                    <span className="audit-field" key={item.key}>
                      <span className="audit-field-label">{item.label}</span><span className="audit-field-value">{item.value}</span>
                    </span>
                  ))}
                </span>
              </div>
            )
          })}
        </div>
        {auditLoading && audit.length === 0 ? <div className="form-hint">加载中…</div> : null}
        {!auditLoading && audit.length === 0 && !auditErr ? <div className="form-hint">暂无日志</div> : null}
        {auditErr ? <div className="form-error" role="alert">{auditErr}</div> : null}
        {hasMore || auditErr ? (
          <button className="btn btn-sm audit-more" onClick={() => loadAudit(auditOffset)} disabled={auditLoading}>
            {auditLoading ? '加载中…' : auditErr ? '重试操作日志' : '加载更多'}
          </button>
        ) : null}
      </div>
    </Modal>
    {/* useConfirmDialog 渲染插槽:DOM source order 在 Modal 之后,同 z-index 盖上层(同 SettingsModal 注) */}
    {confirmDialog}
    </>
  )
}
