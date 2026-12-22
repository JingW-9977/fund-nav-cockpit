import { useErrorHistory } from '../../pages/funds/useErrorHistory'
import { pctDir, fmtSignedNum, srcShort } from '../../format'
import { incomparableReasonLabel } from '../../pages/funds/summary/incomparableReasons'

interface Props {
  code: string
  sampleCount: number
  refreshVersion: number
  /** 是否请求并展示记录；未传时兼容旧调用方，仍按模型原始样本数判断。 */
  enabled?: boolean
}

/** 本基金最近 5 次误差记录。
 *  优先展示最终页面口径的 display.history_preview；没有展示记录时回退模型原始记录。
 *  enabled 可让调用方独立于模型原始 sampleCount 请求展示误差账本。 */
export default function FundErrorHistory({
  code, sampleCount, refreshVersion, enabled = sampleCount > 0,
}: Props) {
  const { data, loading, error, isStale, retry } = useErrorHistory(enabled, refreshVersion)

  if (!enabled) return null
  if (loading && !data) {
    return <p className="drawer-empty">加载最近误差记录…</p>
  }
  if (error && !data) {
    return (
      <p className="drawer-empty">
        误差记录暂不可用 · <button type="button" className="acc-chip" onClick={retry} title="重试">重试</button>
      </p>
    )
  }
  // enabled 后首次 effect 尚未启动时没有数据，不能抢先断言记录为空。
  if (!data) return null
  if (!Array.isArray(data.items)) return null

  // 异常 payload 静默隐藏，不把字段缺失误报为“暂无记录”。
  const item = data.items?.find((candidate) => candidate.code === code)
  const displayHistory = item?.display?.history_preview ?? []
  const rawHistory = item?.history_preview ?? []
  const unpaired = (item?.display_unpaired ?? []).slice().reverse()
  const isDisplay = displayHistory.length > 0
  const history = isDisplay ? displayHistory : rawHistory
  if (history.length === 0 && unpaired.length === 0) {
    if (error && isStale) {
      return (
        <p className="drawer-empty">
          误差记录更新失败 · <button type="button" className="acc-chip" onClick={retry} title="重试">重试</button>
        </p>
      )
    }
    return <p className="drawer-empty">暂无误差记录</p>
  }

  // 倒序:最近一条顶部(history_preview 按时间顺序,反转后 newest first)
  const ordered = history.slice().reverse()
  return (
    <>
      {error && isStale ? (
        <p className="drawer-empty">
          误差记录更新失败,显示上次记录 · <button type="button" className="acc-chip" onClick={retry} title="重试">重试</button>
        </p>
      ) : null}
      {ordered.length > 0 ? <><h5 className="drawer-subh">最近 {ordered.length} 次{isDisplay ? '展示' : '模型原始'}误差</h5>
      <div className="err-history-wrap"><table className="err-history-table">
        <thead>
          <tr>
            <th>日期</th>
            <th>{isDisplay ? '展示估值' : '估值'}</th>
            <th title="官方公布涨幅">官方</th>
            <th>{isDisplay ? '展示误差' : '原始误差'}</th>
            <th>源</th>
          </tr>
        </thead>
        <tbody>
          {ordered.map((record, index) => (
            <tr key={`${record.date}-${index}`}>
              <td>{record.date}</td>
              <td className={record.est_raw != null ? pctDir(record.est_raw) : ''}>
                {record.est_raw != null ? `${fmtSignedNum(record.est_raw)}%` : '—'}
              </td>
              <td className={record.official != null ? pctDir(record.official) : ''}>
                {record.official != null ? `${fmtSignedNum(record.official)}%` : '—'}
              </td>
              <td className={record.diff != null ? pctDir(record.diff) : ''}>
                {record.diff != null ? `${fmtSignedNum(record.diff)} pp` : '—'}
              </td>
              <td className="err-history-src" title={record.source ?? ''}>{srcShort(record.source) || '—'}</td>
            </tr>
          ))}
        </tbody>
      </table></div></> : null}
      {unpaired.length > 0 ? (
        <>
          <h5 className="drawer-subh">未纳入展示评估的逐日记录（{unpaired.length} 条）</h5>
          <div className="err-history-wrap"><table className="err-history-table">
            <thead><tr><th>净值日</th><th>估值</th><th>官方</th><th>可比性与原因</th></tr></thead>
            <tbody>{unpaired.map((row, index) => (
              <tr key={`${row.date}-${row.reason}-${index}`}>
                <td>{row.date}</td>
                <td title={row.estimate_kind === 'diagnostic_slot' ? '模型诊断槽估值，非最终页面展示值' : '页面展示估值'}>{row.estimate == null ? '未取得/未保留' : `${fmtSignedNum(row.estimate)}%`}</td>
                <td>{row.official == null ? '未取得/未保留' : `${fmtSignedNum(row.official)}%`}</td>
                <td className="err-history-reason">{diagnosticReason(row.reason, row.block)}</td>
              </tr>
            ))}</tbody>
          </table></div>
        </>
      ) : null}
    </>
  )
}

function diagnosticReason(reason: string, block: string): string {
  const labels: Record<string, string> = {
    multi_session_incomparable: '多场累计口径不可比',
    account_projection_conflict: '账户展示冲突',
    display_pre_close: '收盘前展示，缺收盘后可比值',
    official_label_rejected: '官方涨幅校验未通过',
    official_label_unusable: '官方涨幅不可用',
    official_skipped_pending: '待配对日期已越过',
    pending_capacity_evicted: '待配对记录超出保留窗口',
    market_closed_zero_capture: '休市当天的占位 0，不是有效估值',
  }
  const detail = block ? ` · ${incomparableReasonLabel(block)}` : ''
  return `未纳入评估 · ${Object.prototype.hasOwnProperty.call(labels, reason) ? labels[reason] : '其他原因，暂不可比'}${detail}`
}
