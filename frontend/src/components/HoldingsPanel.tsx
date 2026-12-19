import { useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../api/client'
import type { Holding, HoldingsPayload } from '../api/types'
import { dirClass, fmtMD, fmtNum, fmtPct, isMutualFund } from '../format'
import { formatDateSpan } from '../pages/funds/utils'
import { describeHoldingsDisclosure } from './holdingsDisclosure'
import { SkeletonRows } from './Skeleton'

// 前十大重仓面板(季报口径 + 重仓股今日实时涨跌)。卡片内联与详情抽屉共用;
// 挂载即拉一次(卡片折叠态不挂载 → 天然懒加载)。失败只提示,不打断外层。
//
// v1.6.37-C8(codex P2 fold):DetailDrawer 改 lazy mount(C4)后,本组件 mount 后
// 保留挂载,切 tab 不再 unmount/remount → 失败后切走再切回不会自动重 fetch
// (useEffect deps [code] 不变化);异步错误是 setState(setErr) 渲染出来的,不是
// throw,所以 ErrorBoundary catch 不到 + 内置重试按钮也不会出现 → 用户必须关 drawer
// 重开才能恢复。加一个本组件内的「重试」按钮显式触发(reloadKey deps 重发),
// 跟 HistoryList stale fallback 风格一致。
export default function HoldingsPanel({ code, active = true }: { code: string; active?: boolean }) {
  const [result, setResult] = useState<{
    code: string; data: HoldingsPayload | null; error: string | null
  } | null>(null)
  const [loading, setLoading] = useState(true)
  const current = result?.code === code ? result : null
  const payload = current?.data
  const [reloadKey, setReloadKey] = useState(0)
  const [visible, setVisible] = useState(() => !document.hidden)
  const lastLoadedAt = useRef(0)

  useEffect(() => {
    const onVisibility = () => {
      const awake = !document.hidden
      setVisible(awake)
      if (awake && active && Date.now() - lastLoadedAt.current >= 60_000) setReloadKey((k) => k + 1)
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [active])
  useEffect(() => {
    if (!active || !visible) return
    const id = window.setInterval(() => setReloadKey((k) => k + 1), 60_000)
    return () => window.clearInterval(id)
  }, [active, visible])
  useEffect(() => {
    if (!active || document.hidden) return
    let alive = true
    setLoading(true)
    const showFailure = (message: string) => {
      // 只保留同一只基金上次实际展示过的重仓，不跨基金借用。
      setResult((old) => ({ code, data: old?.code === code && old.data?.stocks.length ? old.data : null, error: message }))
    }
    api
      .get<HoldingsPayload>(`/api/funds/${code}/holdings`)
      .then((p) => {
        if (!alive) return
        const stocks = p.stocks ?? []
        const disclosure = describeHoldingsDisclosure(p)
        if (!stocks.length && (disclosure.kind === 'throttled' || disclosure.kind === 'unavailable')) {
          showFailure(disclosure.note ?? '持仓数据加载失败')
        } else {
          setResult({ code, data: { ...p, stocks }, error: null })
          lastLoadedAt.current = Date.now()
        }
      })
      .catch((e) => {
        if (alive && !(e instanceof ApiError && e.status === 401)) showFailure('持仓数据加载失败')
      })
      .finally(() => { if (alive) setLoading(false) })
    return () => { alive = false }
  }, [code, reloadKey, active])

  const failure = current?.error ? (
    <p className="drawer-empty" role="status">
      {current.error}{payload ? '。下表为上次获取的重仓与行情' : ''} ·{' '}
      <button type="button" className="acc-chip" disabled={loading}
        onClick={() => setReloadKey((k) => k + 1)}>{loading ? '重试中…' : '重试'}</button>
    </p>
  ) : null
  if (!payload) return failure ?? <SkeletonRows />
  const holdings: Holding[] = payload.stocks
  // v1.9.40 UI-COPY:「只有 N 只」的原因来自后端披露口径三字段,不再用 stocks.length 猜。
  const disclosure = describeHoldingsDisclosure(payload)
  if (holdings.length === 0) {
    return <p className="drawer-empty">{disclosure.note ?? '暂无持仓披露'}</p>
  }
  const quoted = holdings.filter((h) => h.change_today != null && h.quote_date)
  const quoteDate = formatDateSpan(quoted.map((h) => h.quote_date))
  const missingQuotes = holdings.length - quoted.length
  const mutual = isMutualFund(code)

  return (
    <>
      {failure}
      <div className="holdings-asof">
        <span>{mutual ? '月度重仓报告期' : '重仓报告期'} {payload.report_date ?? '未提供'}</span>
        {quoteDate ? <span>有报价行情日期 {quoteDate}</span> : null}
        {missingQuotes > 0 ? <span>{missingQuotes} 只无当前行情</span> : null}
      </div>
      {/* 有行但不满十(FOF 常见)或解析丢行时,把原因讲清楚,别让用户以为数据坏了 */}
      {disclosure.note ? <p className="holdings-note">{disclosure.note}</p> : null}
      {mutual && holdings.some(h => !h.code) ? (
        <p className="holdings-note">月报按持仓名称披露。缺少证券代码或交易所时，无法核对行情与上期变动。</p>
      ) : null}
      <table className="cand-table holdings-table">
      <thead>
        <tr><th>{mutual ? '持仓名称' : '股票'}</th><th>占净值</th><th>行情涨跌幅</th></tr>
      </thead>
      <tbody>
        {holdings.map((h, index) => (
          <tr key={h.code || h.name + '-' + index}>
            <td>
              <div className="stk-name">
                {h.name}
                {h.change_type === '增持' ? <span className="tag tag-add" title={`较上期变动 ${fmtNum(h.change, 2)} 个百分点`}>较上期增持</span> : null}
                {h.change_type === '减持' ? <span className="tag tag-cut" title={`较上期变动 ${fmtNum(h.change, 2)} 个百分点`}>较上期减持</span> : null}
              </div>
              <div className="stk-sub">{h.code || '代码未披露'}{h.industry ? ` · ${h.industry}` : ''}{h.quote_date && h.change_today != null ? ` · 行情 ${fmtMD(h.quote_date)}` : ' · 无当前行情'}</div>
            </td>
            <td>{fmtNum(h.position_pct, 2)}%</td>
            <td className={dirClass(h.change_today)} title={h.quote_date ? `行情日期 ${h.quote_date}` : '无行情日期'}>{h.change_today == null ? '—' : fmtPct(h.change_today)}</td>
          </tr>
        ))}
      </tbody>
      </table>
    </>
  )
}
