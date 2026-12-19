import { useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../../api/client'
import { dirClass, fmtDate, fmtNav, fmtNum, fmtSignedNum, feePercent, isMutualFund, toNum } from '../../format'
import { maskMoney, useMask } from '../MaskContext'
import { useAuth } from '../AuthContext'
import { useConfirmDialog } from '../useConfirmDialog'
import MutualPendingDialog, { type PendingSelection } from './MutualPendingDialog'

/** v1.6.37:本基金交易流水(buy / sell / ⏳ 待结算赎回)。
 *  后端 /api/funds/{code}/history 已 sort(date desc)+ 把 pending_sells 注入条目
 *  (pending=true, nav=null, pnl=null),前端按字段渲染即可,不需要再次排序。
 *
 *  仅交易变动版本使缓存失效；行情快照版本不影响交易流水。
 *
 *  状态机(v1.6.37 review fold):
 *    loading + !data → 「加载交易记录…」(冷启动)
 *    error + !data → 「加载失败 · 重试」(冷启动失败)
 *    error + data → 表格 + 顶部 stale 提示带「更新失败,显示上次记录 · 重试」
 *                   (refreshVersion 触发的二次拉失败时不静默,跟 FundErrorHistory 对齐;
 *                    避免用户买/卖后看到旧表却以为下单失败重复操作)
 *    data + 0 history → 「暂无交易记录」
 *    data + N history → 分页表格（每页最多 100 笔）
 *
 *  注:后端 Decimal 常规为 JSON number,在途 / 失败买入的 amount 与失败卖出行的 shares 为定点字符串,
 *  fmtNum / fmtNav / dirClass / toNum 都接 unknown;
 *  fmtSignedNum 形参是 number,落入 sell 分支前用 toNum 收拢类型。 */
const PAGE_SIZE = 100

/** 原定成交日的显示文字；空串 = 没有顺延。接口约定是字符串(后端把读不出的值投影成文字)，这里再挡一层:
 *  这个字段在 funds.json 里按未知键原样保留，可能是任意 JSON 值 —— 对象不能当 React 子节点，数字交给 fmtDate
 *  会在切片时抛异常，整张交易记录表都渲染不出来。别的类型先转成文字再显示，坏值看得见。 */
function appliedDateText(value: unknown): string {
  if (value == null || value === '') return ''
  if (typeof value === 'string') return fmtDate(value)
  return fmtDate(typeof value === 'object' ? JSON.stringify(value) : String(value))
}

export interface HistoryItem {
  type: 'buy' | 'sell'
  date: string
  shares: number | string | null
  nav: number | string | null
  pnl?: number | string | null
  fee_rate?: number | string | null
  pending?: boolean
  mutual_legacy?: boolean
  // v1.8.5:待结算买入透出申购金额(份额/净值此刻未知 → 用金额展示「⏳ 待结算买入 ¥X」)
  amount?: number | string | null
  /** 待结算卖出的预估成本，仅作金额级参考，不冒充最终赎回款。 */
  reference_amount?: number | string | null
  submitted_at?: string | null
  order_date?: string | null
  order_date_inferred?: boolean
  expected_trade_date?: string | null
  stage?: 'waiting_nav' | 'retrying' | 'failed'
  retry_id?: string
  correction_id?: string
  correction_ref?: string
  correction_min_date?: string
  correction_max_date?: string
  void_id?: string
  void_mode?: 'remove' | 'restore' | 'confirm_holding'
  void_holding?: { shares: string; total_cost: string; cash_dividend: string | null; cash_dividend_date: string | null }
  void_blocked_reason?: string
  mutual_original_date?: string
  stage_label?: string
  next_action?: string
  /** v1.14.3:原定成交日。有值 = 那天这只基金没有净值，结算顺延到 date(其后最早的净值日)。 */
  applied_date?: string | null
  /** v1.15.3:定投自动记下的记录 —— 待核对 / 已与券商核对；其它行没有。 */
  cost_review_pending?: boolean
  dca_status?: 'checked' | 'unchecked'
}

interface HistoryPayload {
  code: string
  name: string
  history: HistoryItem[]
}

export default function HistoryList({
  code, refreshVersion = 0, fundsRevision = null, active = true, hasHoldingDays, onChanged,
}: {
  code: string; refreshVersion?: number; fundsRevision?: string | null; active?: boolean
  hasHoldingDays?: boolean
  /** v1.15.3:撤销定投记录改了持仓,通知父组件刷新。 */
  onChanged?: () => void
}) {
  // v1.9.4 #2:金额脱敏接入 —— 卖出盈亏 / 待结算申购金额是金额,此前不受 fc-mask 控制
  const mask = useMask()
  const mm = maskMoney(mask)
  const mutual = isMutualFund(code)
  const canWrite = useAuth().canWrite
  const { confirm, dialog } = useConfirmDialog()
  const [selected, setSelected] = useState<PendingSelection | null>(null)
  const [dcaBusy, setDcaBusy] = useState<string | null>(null)
  const [dcaNote, setDcaNote] = useState<{ text: string; masked?: string } | null>(null)
  const [page, setPage] = useState(0)
  const [data, setData] = useState<HistoryPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const loadedKey = useRef<string | null>(null)

  useEffect(() => {
    if (!active) return
    const key = JSON.stringify([code, refreshVersion, fundsRevision, reloadKey])
    if (loadedKey.current === key) return
    let cancelled = false
    const ctrl = new AbortController()
    setLoading(true)
    setError(null)
    api.get<HistoryPayload>(`/api/funds/${code}/history`, { signal: ctrl.signal })
      .then((d) => {
        if (cancelled) return
        loadedKey.current = key
        setData(d)
        setPage((current) => Math.min(current, Math.max(0, Math.ceil((d.history?.length ?? 0) / PAGE_SIZE) - 1)))
        setLoading(false)
      })
      .catch((e) => {
        if (cancelled) return
        if (e instanceof Error && e.name === 'AbortError') return
        if (e instanceof ApiError && e.status === 401) return
        setError(e instanceof Error ? e.message : '加载失败')
        setLoading(false)
      })
    return () => { cancelled = true; ctrl.abort() }
  }, [code, refreshVersion, fundsRevision, active, reloadKey])

  const retry = () => setReloadKey((k) => k + 1)

  // v1.15.3(11-10 审查 P2):定投自动记账的核对与撤销。公布净值证明不了那天真的扣了款，与券商流水对过后
  // 标「已核对」；那天没扣款就撤销(在途预判直接删；已记进持仓的只在它是最新一笔交易时才允许，后端把关)。
  const dcaAction = async (date: string, action: 'check' | 'void', pending: boolean) => {
    if (action === 'void') {
      const ok = await confirm({
        title: '撤销这笔定投记录',
        msg: pending
          ? `撤销 ${date} 这笔定投预判在途？撤销后它不会再结算成买入。只在那天券商实际没有扣款时这样做。`
          : `撤销 ${date} 这笔定投买入？会从当前持仓减去它当初加上的份额和成本。只在那天券商实际没有扣款时这样做；`
            + '如果之后已经用「调整持仓」把份额改成了券商的数，不要撤销，改用调整持仓核对。',
        confirmLabel: '撤销',
        danger: true,
      })
      if (!ok) return
    }
    setDcaBusy(`${date}:${action}`)
    setDcaNote(null)
    try {
      const r = await api.post<{ message?: string }>(`/api/funds/${code}/dca-records/${action}`, { date })
      const receipt = `${date} 的定投记录已${action === 'void' ? '撤销' : '核对'}`
      setDcaNote({ text: r?.message || receipt, masked: receipt })
      setLoading(true)
      setReloadKey((k) => k + 1)
      if (mutual || action === 'void') onChanged?.()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) setDcaNote({ text: e instanceof Error ? e.message : '操作失败' })
    } finally {
      setDcaBusy(null)
    }
  }
  const retryBuy = async (row: HistoryItem) => {
    if (!row.retry_id || !canWrite || dcaBusy || loading || error || data?.code !== code) return
    const ok = await confirm({
      title: '重试申购结算',
      msg: `${data.name}（${code}）${row.date} 申购 ¥${mm(fmtNum(row.amount, 2))}。已核对实际扣款且没有另行补录？确认后只重新核对官方净值，不会再次下单。`,
      confirmLabel: '已核对，重试结算',
    })
    if (!ok) return
    setDcaBusy(row.retry_id)
    setDcaNote(null)
    try {
      const result = await api.post<{ message: string }>(`/api/funds/${code}/failed-buys/retry`, { retry_id: row.retry_id })
      setDcaNote({ text: result.message })
      onChanged?.()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) {
        setDcaNote({ text: e instanceof ApiError && e.status === 409 ? e.message : '重试结果未确认，核对最新交易记录后再操作' })
      }
    } finally {
      setDcaBusy(null)
      setLoading(true)
      retry()
    }
  }

  if (loading && !data) return <p className="drawer-empty">加载交易记录…</p>
  if (error && !data) {
    return (
      <p className="drawer-empty">
        交易记录加载失败 · <button type="button" className="acc-chip" onClick={retry} title="重试">重试</button>
      </p>
    )
  }
  const statusNote = dcaNote && <p className="drawer-empty" role="status">{(mask && dcaNote.masked) || dcaNote.text}</p>
  const history = data?.history ?? []
  const showOrder = selected && selected.code === code && data?.code === code && active && mutual && canWrite
  if (history.length === 0 && !showOrder) {
    // v1.6.37-C5 codex P2:首次拉空 + 二次拉失败时,error 与 data(=[])同时存在,
    // 不能落到「暂无交易记录」吞错;此时显示 stale error 提示用户「刚买/卖那笔可能没拉到」。
    if (error !== null) {
      return (
        <p className="drawer-empty">
          交易记录更新失败 · <button type="button" className="acc-chip" onClick={retry} title="重试">重试</button>
        </p>
      )
    }
    return <>{statusNote}<p className="drawer-empty">暂无交易记录</p>
      {hasHoldingDays && <p className="drawer-empty">持有天数可按持仓登记日期计算，未录入买入流水时也会显示。</p>}
    </>
  }

  const start = page * PAGE_SIZE
  const display = history.slice(start, start + PAGE_SIZE)
  const pendingRead = loading || error !== null
  // refreshVersion 触发的重拉失败:旧表保留,顶部带 stale 提示 + 重试入口(对齐 FundErrorHistory)
  const showStaleError = error !== null
  const openOrder = (row: HistoryItem, action: PendingSelection['action']) => {
    const ref = row.correction_ref
    const uniqueRef = ref && history.filter(h => h.pending && h.correction_ref === ref).length === 1 ? ref : undefined
    setSelected({ action, code, row, uniqueRef })
    setDcaNote(null)
  }

  return (
    <>
      {dialog}
      {showOrder && <MutualPendingDialog selection={selected} name={data.name} history={history}
        loading={loading} readError={showStaleError} refresh={retry} close={() => setSelected(null)}
        done={message => {
          setSelected(null)
          setDcaNote({ text: message })
          setLoading(true)
          retry()
          onChanged?.()
        }} />}
      {statusNote}
      {showStaleError ? (
        <p className="drawer-empty">
          交易记录更新失败,显示上次记录 · <button type="button" className="acc-chip" onClick={retry} title="重试">重试</button>
        </p>
      ) : null}
      {/* v1.6.37-C5 codex P2:窄屏 + 大份额/大 nav 时 nowrap 5 列表会溢出抽屉,
          外包 .err-history-wrap(overflow-x:auto)兜底。 */}
      <div className="err-history-wrap">
        <table className="err-history-table">
          <thead>
            <tr>
              <th>日期</th>
              <th>类型</th>
              <th>份额</th>
              <th>净值</th>
              <th title="卖出已结算的实际盈亏(成本差);买入与待结算赎回不展示">盈亏</th>
            </tr>
          </thead>
          <tbody>
            {display.map((h, i) => {
              const pnlNum = toNum(h.pnl)
              const showPnl = h.type === 'sell' && !h.pending && pnlNum !== null
              const applied = h.pending ? '' : appliedDateText(h.applied_date)
              const original = mutual && typeof h.mutual_original_date === 'string' ? h.mutual_original_date : null
              // key 用 date+type+shares+i:同一天多笔(DCA 自动补录场景)date+type 会撞,
              // shares 进一步降碰撞概率;index 做最终兜底防止后端字段同值
              return (
                <tr key={`${h.date}-${h.type}-${String(h.shares)}-${i}`}>
                  <td title={h.pending && h.submitted_at ? `录入时间 ${h.submitted_at}` : undefined}>
                    {h.pending ? (
                      <div className="pending-date">
                        <span>{h.order_date_inferred ? '记录' : '下单'} {fmtDate(h.order_date ?? h.date) || '—'}</span>
                        <span>预计成交 {fmtDate(h.expected_trade_date ?? h.date) || '—'}</span>
                        {original && original !== h.date && <span>原定 {fmtDate(original)}</span>}
                      </div>
                    ) : original && original !== h.date ? (
                      <div className="pending-date">
                        <span>{fmtDate(h.date) || '—'}</span>
                        <span>回单更正，原定 {fmtDate(original)}</span>
                      </div>
                    ) : applied ? (
                      <div className="pending-date" title="原定成交日当天这只基金没有净值，按其后最早的净值日成交">
                        <span>{fmtDate(h.date) || '—'}</span>
                        <span>原定 {applied}，顺延</span>
                      </div>
                    ) : fmtDate(h.date) || '—'}
                  </td>
                  <td className={h.pending ? 'pending-trade-cell' : undefined}>
                    {h.pending ? (
                      <div className="pending-trade">
                        <span className="pending-trade-name">⏳ {mutual && h.dca_status === 'unchecked' ? '待核对扣款' : h.type === 'buy' ? '待结算买入' : '待结算赎回'}</span>
                        {h.type === 'buy' && h.amount != null ? (
                          <span className="pending-trade-amount">{mutual && h.dca_status === 'unchecked' ? '计划金额' : '申购金额'} ¥{mm(fmtNum(h.amount, 2))}</span>
                        ) : h.type === 'sell' && h.reference_amount != null ? (
                          <span className="pending-trade-amount" title="按卖出份额 × 记录时成本净值估算；不是最终赎回款">
                            参考成本 ¥{mm(fmtNum(h.reference_amount, 2))}
                          </span>
                        ) : null}
                        <span className={`pending-stage pending-stage-${h.stage ?? 'waiting_nav'}`}>
                          阶段：{h.stage_label ?? '等待官方净值'}
                        </span>
                        {mutual && h.fee_rate != null && <span className="pending-next">费率 {feePercent(String(h.fee_rate))}</span>}
                        <span className="pending-next">下一步：{h.next_action ?? '官方净值公布后系统自动结算'}</span>
                      </div>
                    ) : h.type === 'buy' ? '✓ 买入' : '✓ 卖出'}
                    {h.type === 'sell' && h.cost_review_pending ? (
                      <div className="dca-check"><span className="tag tag-pending">卖出收益待核对</span></div>
                    ) : null}
                    {canWrite && mutual && h.pending && h.correction_id && (
                      <button type="button" className="acc-chip" disabled={pendingRead || dcaBusy !== null || data?.code !== code}
                        onClick={() => openOrder(h, 'correct')}>
                        核对成交日
                      </button>
                    )}
                    {canWrite && mutual && h.pending && !h.dca_status && h.void_id && h.void_mode && (
                      <button type="button" className="acc-chip" disabled={pendingRead || dcaBusy !== null || data?.code !== code}
                        onClick={() => openOrder(h, 'void')}>撤销未成交记录</button>
                    )}
                    {canWrite && mutual && h.pending && h.void_blocked_reason &&
                      <span className="pending-next">{h.void_blocked_reason}</span>}
                    {canWrite && h.pending && h.type === 'buy' && h.stage === 'failed' && h.retry_id && !h.dca_status ? (
                      <button type="button" className="acc-chip" disabled={pendingRead || dcaBusy !== null || data?.code !== code}
                        onClick={() => void retryBuy(h)}>重试结算</button>
                    ) : null}
                    {h.dca_status ? (
                      <div className="dca-check" title="定投是系统按净值或交易日自动记下的，公布净值不能证明那天真的扣了款">
                        <span className={h.dca_status === 'checked' ? 'tag' : 'tag tag-pending'}>
                          {h.dca_status === 'checked' ? '定投·已核对' : '定投·待核对'}
                        </span>
                        {h.dca_status === 'unchecked' && canWrite && !h.mutual_legacy ? (
                          <>
                            <button type="button" className="acc-chip" disabled={dcaBusy !== null || pendingRead}
                              onClick={() => void dcaAction(original ?? h.date, 'check', !!h.pending)}>核对无误</button>
                            <button type="button" className="acc-chip" disabled={dcaBusy !== null || pendingRead}
                              onClick={() => void dcaAction(original ?? h.date, 'void', !!h.pending)}>撤销这笔</button>
                          </>
                        ) : null}
                      </div>
                    ) : null}
                  </td>
                  <td>{h.shares != null ? fmtNum(h.shares, 2) : '—'}</td>
                  <td>{h.nav != null ? fmtNav(h.nav) : '—'}</td>
                  <td className={showPnl ? dirClass(pnlNum) : ''}>
                    {showPnl ? mm(fmtSignedNum(pnlNum as number, 2)) : '—'}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {history.length > PAGE_SIZE ? (
        <nav className="history-pages" aria-label="交易记录分页">
          <button type="button" className="btn btn-sm" disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</button>
          <span aria-live="polite">{start + 1}–{start + display.length} / 共 {history.length} 笔</span>
          <button type="button" className="btn btn-sm" disabled={start + display.length >= history.length} onClick={() => setPage(page + 1)}>下一页</button>
        </nav>
      ) : null}
    </>
  )
}
