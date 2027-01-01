import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ApiError, api } from '../../api/client'
import type { FundSearchPayload, ValuationPayload } from '../../api/types'
import { bjtDateDaysAgo } from '../../businessDate'
import { toNum } from '../../format'
import { isSessionEnding } from '../../api/sessionLifecycle'
import { batchOutcome, checkDeleted, DELETE_UNKNOWN, DELETE_UNVERIFIED, deleteKeptText, isDeleted } from '../../components/deleteCheck'
import { isUncertainWriteError } from '../../components/tradeSubmit'
import { useMask } from '../../components/MaskContext'
import { DEMO_QUERIES } from './constants'
import type { FundsRow } from './types'
import { bulkPendingNote, navReferenceStatus, pendingNoteFromInfo, type PendingDeleteInfo } from './utils'

const rowPendingText = (info: PendingDeleteInfo | null, mask: boolean): string => (info ? ` ${pendingNoteFromInfo(info, mask)}` : '')

interface ConfirmOpts { title: string; msg: string; confirmLabel?: string; danger?: boolean }
interface PromptOpts { title: string; msg: string; defaultValue?: string; placeholder?: string; confirmLabel?: string; suggestions?: string[] }

interface Args {
  sorted: FundsRow[]
  fundsRevision?: string | null
  /** 当前请求会结束；后台重建可能跨越多次轮询，两种状态不能混用。 */
  fetching?: boolean
  refreshFailed?: boolean
  batchUpdating?: boolean
  reload: () => Promise<void>
  onToast: (msg: string) => void
  /** v1.6.7:Modal-based 替代 window.confirm。父组件渲染 {dialog}。 */
  confirm: (opts: ConfirmOpts) => Promise<boolean>
  /** v1.6.7:Modal-based 替代 window.prompt。返回 null = 用户取消。 */
  prompt: (opts: PromptOpts) => Promise<string | null>
  /** v1.8.12 #10:既有分组名 → 批量移动 prompt 的 datalist 建议(可选可新建)。 */
  groups?: string[]
  /** 删除成功的代码:列表立即隐藏,不等页面数据后台重建(usePendingFunds)。 */
  onRemoved?: (codes: string[]) => void
  /** 拖拽排序:先按即将提交的完整顺序展示(codes),保存失败撤销(null)。 */
  onReorder?: (codes: string[] | null) => void
  /** v1.15.3:某只基金删除会一并移除的在途 / 待处理(没有为 null),删除确认框写明笔数与金额。 */
  pendingInfoOf?: (code: string) => PendingDeleteInfo | null
}

/**
 * 用户动作:演示数据加载、批量(删/移动分组)、拖拽排序、行内删除。
 * 401 由 api client 自跳登录;其余失败一律 Toast,不抛到上层。
 * v1.6.7:批量删/移动 + 行内删 + 重排失败 全部走 Modal + Toast,不再用 window.* 原生弹窗。
 */
export function useFundsActions({ sorted, fundsRevision, fetching = false, refreshFailed = false, batchUpdating = false, reload, onToast, confirm, prompt, groups, onRemoved, onReorder, pendingInfoOf }: Args) {
  const [demoBusy, setDemoBusy] = useState(false)
  const mask = useMask()
  const [selection, setSelCodes] = useState<Set<string>>(new Set())
  // sorted 是筛选全集，不能拿分页后可见的行判断。
  const selCodes = useMemo(() => {
    if (!selection.size) return selection
    const active = new Set(sorted.map(f => f.code))
    const kept = new Set([...selection].filter(code => active.has(code)))
    return kept.size === selection.size ? selection : kept
  }, [selection, sorted])
  const latest = useRef({ selCodes, fundsRevision, batchUpdating, fetching, mask })
  const [batchWaiting, setBatchWaiting] = useState(false)
  const pendingCheck = useRef<((ready: boolean) => void) | null>(null)
  useLayoutEffect(() => {
    const previous = latest.current
    latest.current = { selCodes, fundsRevision, batchUpdating, fetching, mask }
    if (selection !== selCodes) setSelCodes(selCodes)
    // 等 React 提交刷新后的列表和版本再唤醒，不能在网络请求的 finally 里读取上次渲染的值。
    if (!pendingCheck.current) return
    const changed = previous.selCodes !== selCodes || previous.fundsRevision !== fundsRevision
    if (fetching && !changed) return
    const finish = pendingCheck.current
    pendingCheck.current = null
    setBatchWaiting(false)
    if (changed) onToast('选择或基金记录已变化，本次未执行，请重新核对')
    else if (refreshFailed) onToast('刷新失败，本次未执行，请刷新后重试')
    finish(!changed && !refreshFailed)
  }, [selection, selCodes, fundsRevision, batchUpdating, fetching, refreshFailed, mask, onToast])
  useLayoutEffect(() => () => {
    pendingCheck.current?.(false)
    pendingCheck.current = null
  }, [])
  const waitForRefresh = useCallback(() => new Promise<boolean>(resolve => {
    if (pendingCheck.current) return resolve(false)
    pendingCheck.current = resolve
    setBatchWaiting(true)
  }), [])
  const targets = useMemo(() => sorted.filter(f => selCodes.has(f.code))
    .map(f => f.name + '（' + f.code + '）').join('、'), [sorted, selCodes])
  const stillSelected = useCallback(() => {
    // 软更新会暂时返回旧版本，弹窗打开后也可能进入此状态。不要发送注定过期的请求。
    if (latest.current.batchUpdating) {
      onToast('基金记录正在更新，请稍候再操作，已保留当前选择')
      return false
    }
    if (!fundsRevision) {
      onToast('暂时无法核对基金记录，本次未执行，请刷新后重试')
      return false
    }
    if (selCodes.size && latest.current.selCodes === selCodes && latest.current.fundsRevision === fundsRevision) return true
    const removed = [...selCodes].filter(code => !latest.current.selCodes.has(code))
    onToast((removed.length ? '已移出选择：' + removed.join('、') : '基金记录已变化') + '，本次未执行，请重新核对')
    return false
  }, [selCodes, fundsRevision, onToast])
  // 确认前、确认后都可能恰逢轮询。只等待当前请求，重建中仍交由 stillSelected 拦截。
  const askForBatch = useCallback(async <T extends boolean | string | null>(ask: () => Promise<T>) => {
    if (latest.current.fetching && !(await waitForRefresh())) return null
    if (!stillSelected()) return null
    const answer = await ask()
    if (answer === false || answer === null) return null
    if (latest.current.fetching && !(await waitForRefresh())) return null
    return answer
  }, [stillSelected, waitForRefresh])
  const batchFailure = useCallback(async (error: unknown, fallback: string) => {
    if (error instanceof ApiError && error.status === 409) {
      setSelCodes(new Set())
      onToast('基金记录已变化，本次未执行，请刷新后重新选择')
      await reload()
    } else if (!(error instanceof ApiError && error.status === 401)) onToast(fallback)
  }, [onToast, reload])
  const [dragCode, setDragCode] = useState<string | null>(null)
  const [bulkBusy, setBulkBusy] = useState(false)

  const toggleSel = useCallback((code: string) => setSelCodes((s) => {
    const n = new Set(s)
    n.has(code) ? n.delete(code) : n.add(code)
    return n
  }), [])
  const allSelected = sorted.length > 0 && sorted.every((f) => selCodes.has(f.code))
  const toggleSelAll = useCallback(
    () => setSelCodes(() => (allSelected ? new Set() : new Set(sorted.map((f) => f.code)))),
    [allSelected, sorted],
  )
  const clearSel = useCallback(() => setSelCodes(new Set()), [])

  // 空仓首屏:加载演示数据 = 真实建仓(添加 + 回拨 120 天买入,~¥1万/只)
  // 按主题搜索取首条适配数据源;取最新净值定份额(买价≈现价 → 盈亏从小起);单条失败跳过,全程容错。
  const loadDemo = useCallback(async () => {
    setDemoBusy(true)
    try {
      const date = bjtDateDaysAgo(120)
      const picked: { code: string; name: string }[] = []
      for (const query of DEMO_QUERIES) {
        try {
          const r = await api.get<FundSearchPayload>(`/api/fund-search?q=${encodeURIComponent(query)}&limit=1`)
          const hit = r.results[0]
          if (hit && !picked.some((p) => p.code === hit.code)) {
            await api.post('/api/funds', { code: hit.code, name: hit.name, created: date })
            picked.push({ code: hit.code, name: hit.name })
          }
        } catch (e) { if (e instanceof ApiError && e.status === 401) return }
      }
      let built = 0
      if (picked.length) {
        try {
          const val = await api.get<ValuationPayload>('/api/valuation')
          const navOf: Record<string, number> = {}
          for (const f of val.funds) {
            if (navReferenceStatus(f)) continue
            const nav = toNum(f.actual?.nav) ?? toNum(f.est_nav)
            if (nav && nav > 0) navOf[f.code] = nav
          }
          for (const p of picked) {
            const nav = navOf[p.code]
            if (!nav) continue
            const shares = Math.max(1, Math.round(10000 / nav))
            try {
              await api.post(`/api/funds/${p.code}/buy`, { shares: String(shares), nav: String(nav), date })
              built++
            } catch (e) { if (e instanceof ApiError && e.status === 401) return }
          }
        } catch (e) { if (e instanceof ApiError && e.status === 401) return }
      }
      await reload()
      if (picked.length === 0) {
        onToast('演示数据加载失败，可手动添加')
      } else {
        const summary = `已添加 ${picked.length} 只演示基金，${built} 只模拟买入成功`
        onToast(built === picked.length ? `✓ ${summary}` : `⚠ ${summary}，${picked.length - built} 只未确认建仓`)
      }
    } finally { setDemoBusy(false) }
  }, [reload, onToast])

  // v1.6.8 P1-5:bulk 走单次 POST /api/funds/batch-{delete,update},
  // partial 报告 — failed.code 保留选中给用户重试入口,成功的从选择中清。
  const bulkDelete = useCallback(async () => {
    const ok = await askForBatch(() => confirm({
      title: '批量删除',
      msg: `确认删除选中的 ${selCodes.size} 只基金?该基金及持仓 / 流水将从关注列表移除,不可撤销。`
        + (pendingInfoOf ? bulkPendingNote(Array.from(selCodes).map((code) => [code, pendingInfoOf(code)]), latest.current.mask) : '') + '\n' + targets,
      confirmLabel: '删除',
      danger: true,
    }))
    if (!ok || !stillSelected()) return
    setBulkBusy(true)
    const codes = Array.from(selCodes)
    try {
      let r: ReturnType<typeof batchOutcome>
      try {
        r = batchOutcome(codes, await api.post('/api/funds/batch-delete', { codes, expected_revision: fundsRevision }))
        if (!r) throw new TypeError('批量删除响应无法确认')
      } catch (e) {
        if (!isUncertainWriteError(e)) return await batchFailure(e, '批量删除失败')
        // 没收到明确回应:可能已删除。只核对实际列表，不重发删除请求。
        onToast(DELETE_UNKNOWN)
        const checked = await checkDeleted(codes)
        if (isSessionEnding()) return
        if (checked) {
          setSelCodes(new Set(checked.kept))
          onRemoved?.(checked.gone)
        }
        // 核对完先报结论再刷新:整页刷新可能要等很久，不让用户一直看不到结果。
        if (!checked) onToast(DELETE_UNVERIFIED)
        else if (!checked.kept.length) onToast(`✓ 已核对，${checked.gone.length} 只基金均已删除`)
        else onToast(`⚠ 已核对：删除 ${checked.gone.length} 只，仍在列表 ${checked.kept.length} 只，仍在的已保留选中，请稍后刷新再看`)
        await reload()
        return
      }
      // 选择保留:把失败 code 设回 selected,成功 code 从 selection 移除
      setSelCodes(new Set(r.failed))
      onRemoved?.(r.succeeded)
      // 先报删除结果再刷新:刷新失败由顶栏刷新钮提示，不影响这里已经明确的删除结果。
      if (!r.failed.length) {
        onToast(`✓ 已删除 ${r.succeeded.length} 只基金`)
      } else if (!r.succeeded.length) {
        onToast(`✗ 批量删除全部失败(${r.failed.length} 只)`)
      } else {
        onToast(`⚠ 成功 ${r.succeeded.length} 只,失败 ${r.failed.length} 只 — 失败项已保留选中`)
      }
      await reload()
    } finally { setBulkBusy(false) }
  }, [selCodes, reload, confirm, onToast, onRemoved, pendingInfoOf, askForBatch, stillSelected, targets, fundsRevision, batchFailure])

  const bulkMove = useCallback(async () => {
    const g = await askForBatch(() => prompt({
      title: '批量移动分组',
      msg: '把选中的基金移动到哪个分组?\n' + targets,
      placeholder: '分组名(留空 = 移出分组)',
      confirmLabel: '移动',
      suggestions: groups,  // v1.8.12 #10:datalist 建议既有分组,防手打错字裂组
    }))
    if (g === null || !stillSelected()) return
    setBulkBusy(true)
    const target = g.trim()
    const codes = Array.from(selCodes)
    try {
      let r: ReturnType<typeof batchOutcome>
      try {
        r = batchOutcome(codes, await api.post('/api/funds/batch-update', { codes, group: target, expected_revision: fundsRevision }))
        if (!r) throw new TypeError('批量移动响应无法确认')
      } catch (e) {
        if (!isUncertainWriteError(e)) return await batchFailure(e, '批量移动失败')
        // 可能已经移动:不断言失败，保留选中并刷新，由页面上的分组说话。
        onToast('移动结果无法确认，请核对分组后再操作')
        await reload()
        return
      }
      setSelCodes(new Set(r.failed))
      // 与批量删除一致:先报结果再刷新，刷新失败不改口。
      if (!r.failed.length) {
        onToast(target ? `✓ 已移动到「${target}」(${r.succeeded.length} 只)` : `✓ 已移出分组(${r.succeeded.length} 只)`)
      } else if (!r.succeeded.length) {
        onToast(`✗ 批量移动全部失败(${r.failed.length} 只)`)
      } else {
        onToast(`⚠ 成功 ${r.succeeded.length} 只,失败 ${r.failed.length} 只 — 失败项已保留选中`)
      }
      await reload()
    } finally { setBulkBusy(false) }
  }, [selCodes, reload, prompt, onToast, groups, askForBatch, stillSelected, targets, fundsRevision, batchFailure])

  const reorderTo = useCallback((from: string, to: string) => {
    if (from === to) return
    const order = sorted.map((x) => x.code)
    const fi = order.indexOf(from), ti = order.indexOf(to)
    if (fi < 0 || ti < 0) return
    order.splice(ti, 0, order.splice(fi, 1)[0])
    setDragCode(null)
    // 先按新顺序展示:保存与后台重建期间行停在拖放位置,不先弹回原位。
    onReorder?.(order)
    // v1.6.7:重排失败不再静默 — 给 toast,用户知道顺序没存上(否则刷新一次还能回来,
    // 但中间状态用户已经操作过,体验上等于"明明拖动了但没生效")。
    void api.post('/api/funds/reorder', { codes: order }).then(
      () => reload(),
      (e) => {
        onReorder?.(null)
        if (e instanceof ApiError && e.status === 401) return
        onToast('排序保存失败,刷新后会回到原顺序')
      },
    )
  }, [sorted, reload, onToast, onReorder])

  // 行内删除:轻量入口 + Modal 二次确认(与批量删除一致);调用方 stopPropagation 不触发行详情。
  // FundsTable 移动 mrow 路径也接入这里,不在 FundsTable 本地再起 Modal(避免双弹)。
  const rowDelete = useCallback(async (code: string, name: string) => {
    // 行内操作也用同一个确认框，不让等待中的批量操作在稍后顶掉它。
    if (pendingCheck.current) {
      pendingCheck.current(false)
      pendingCheck.current = null
      setBatchWaiting(false)
      onToast('已取消等待中的批量操作')
    }
    const ok = await confirm({
      title: '删除基金',
      msg: `确认删除「${name}」?该基金及持仓 / 流水将从关注列表移除,不可撤销。`
        + rowPendingText(pendingInfoOf?.(code) ?? null, mask),
      confirmLabel: '确认删除',
      danger: true,
    })
    if (!ok) return
    try {
      if (!isDeleted(await api.del(`/api/funds/${code}`))) throw new TypeError('删除响应无法确认')
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) return
      if (isUncertainWriteError(e)) {
        // 没收到明确回应:可能已删除。只核对实际列表，不重发删除请求。
        onToast(DELETE_UNKNOWN)
        const checked = await checkDeleted([code])
        if (isSessionEnding()) return
        if (checked?.gone.length) onRemoved?.([code])
        onToast(!checked ? DELETE_UNVERIFIED : checked.gone.length ? `✓ 已删除「${name}」` : deleteKeptText(name))
        await reload()
      } else if (e instanceof ApiError && e.status === 404) {
        // 服务端明确没有这只基金(例如上次删除已生效):从列表去掉即可。
        onRemoved?.([code])
        onToast(`「${name}」已不在基金列表中`)
        await reload()
      } else {
        onToast(e instanceof Error && e.message ? `删除失败：${e.message}` : '删除失败')
      }
      return
    }
    // 删除已明确成功:先报结果再刷新，刷新失败不改口说删除失败。
    onRemoved?.([code])
    onToast(`✓ 已删除「${name}」`)
    await reload()
  }, [reload, confirm, onToast, onRemoved, pendingInfoOf, mask])

  return {
    demoBusy, loadDemo,
    selCodes, dragCode, setDragCode, bulkBusy, batchWaiting,
    allSelected, toggleSel, toggleSelAll, clearSel,
    bulkDelete, bulkMove, reorderTo, rowDelete,
  }
}
