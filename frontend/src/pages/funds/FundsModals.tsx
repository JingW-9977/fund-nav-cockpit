import type { FundSearchResult, Num, Position } from '../../api/types'
import AddFundModal from '../../components/AddFundModal'
import BuyModal from '../../components/BuyModal'
import DetailDrawer from '../../components/DetailDrawer'
import type { AddKind } from '../../components/fundSearch'
import MobileSettingsSheet from '../../components/MobileSettingsSheet'
import PositionBasis from '../../components/PositionBasis'
import SellModal from '../../components/SellModal'
import SetPositionModal from '../../components/SetPositionModal'
import Toast, { type ToastMessage } from '../../components/Toast'
import type { FundsRow, WatchMeta } from './types'
import { pendingDeleteNote } from './utils'
import type { PosFormTarget } from './useFundsOverlays'

interface Props {
  // detail drawer
  holdingUnavailable?: boolean
  selected: FundsRow | null
  selectedDrawerTab?: 'auto' | 'chart' | 'hold' | 'mine'
  onCloseDrawer: () => void
  /** v1.6.18 #10:买/卖/调整/编辑后原地刷新(抽屉保持打开)。 */
  onDrawerChanged: () => void
  /** v1.6.18 #10:删除成功后关闭抽屉。 */
  onDrawerDeleted: () => void
  posMap: Record<string, Position>
  /** v1.15.3:删除确认的在途提示要用零份额自选的申购在途(持仓行之外)。 */
  watchMeta?: Record<string, WatchMeta>
  /** 组合 summary.booked_date → 详情抽屉「入账」行标签(加载中或账本冷启动为 null)。 */
  bookedDate?: string | null
  // add
  showAdd: boolean
  setShowAdd: (v: boolean) => void
  addPrefill: string
  setAddPrefill: (s: string) => void
  fundStatus: (code: string) => 'held' | 'watch' | null
  groups: string[]
  defaultAddKind: AddKind
  busyCodes: ReadonlySet<string>
  pendingCodes: ReadonlySet<string>
  /** 加自选:一键加入,面板保持打开可连续添加。 */
  onAddWatch: (fund: FundSearchResult) => void
  /** 加持仓:关闭面板,打开持仓表单(create)。 */
  onAddHold: (fund: FundSearchResult) => void
  onShowTracked: (kind: 'held' | 'watch', code: string) => void
  // set position(搜索「加持仓」新建 / 自选「录入持仓」)
  posForm: PosFormTarget | null
  setPosForm: (v: PosFormTarget | null) => void
  onPosFormDone: (target: PosFormTarget, summary?: string, info?: { groupFailed?: boolean }) => void
  // buy / sell
  buyFund: { code: string; name: string } | null
  setBuyFund: (v: { code: string; name: string } | null) => void
  sellFund: { code: string; name: string; shares: Num } | null
  setSellFund: (v: { code: string; name: string; shares: Num } | null) => void
  // toast
  toast: ToastMessage | null
  setToast: (v: ToastMessage | null) => void
  // mobile bar / settings
  showMobileSet: boolean
  /** v1.9.40 UI-RESP:「更多」面里的分组入口(手机顶部系统 tab 隐掉后的可发现替代)。 */
  tab: string
  setTab: (t: string) => void
  setShowMobileSet: (v: boolean) => void
  view: 'card' | 'list'
  mask: boolean
  toggleMask: () => void
  profitAmt: boolean
  toggleProfit: () => void
  onOpenCols: () => void
  // reload after action
  onReload: () => void
  /** v1.6.6:主刷新版本号,透传到 DetailDrawer → FundErrorHistory 触发重拉。 */
  refreshVersion?: number
  fundsRevision?: string | null
}

export default function FundsModals(p: Props) {
  const closeAdd = () => { p.setShowAdd(false); p.setAddPrefill('') }
  const { posForm, sellFund } = p
  return (
    <>
      {/* v1.9.4 M5:MobileBar 升级为主导航(需要 tab/setTab),挪到 Funds.tsx 渲染 */}
      {p.showMobileSet ? (
        <MobileSettingsSheet
          mask={p.mask}
          onToggleMask={p.toggleMask}
          profitAmt={p.profitAmt}
          onToggleProfit={p.toggleProfit}
          // v1.6.2:移动端紧凑 mrow 不受桌面表格列配置影响,隐藏入口避免"点了不生效"。
          showCols={false}
          onOpenCols={p.onOpenCols}
          onClose={() => p.setShowMobileSet(false)}
          groups={p.groups}
          tab={p.tab}
          onPickGroup={p.setTab}
        />
      ) : null}

      {/* v1.6.17:条件挂载(此前常驻 + 内部 fund==null 返 null)—— 让 DetailDrawer 的
          useEscapeStack / focus-trap 仅在抽屉真正打开时进栈,关闭即 unmount 出栈。 */}
      {p.selected ? (
        <DetailDrawer
          key={p.selected.code}
          fund={p.selected}
          holdingUnavailable={p.holdingUnavailable}
          onRetry={p.onReload}
          costReview={p.watchMeta?.[p.selected.code]?.cost_review}
          position={p.posMap[p.selected.code] ?? null}
          pendingDeleteNote={pendingDeleteNote(p.posMap[p.selected.code], p.watchMeta?.[p.selected.code], p.mask)}
          onClose={p.onCloseDrawer}
          onChanged={p.onDrawerChanged}
          onDeleted={p.onDrawerDeleted}
          refreshVersion={p.refreshVersion ?? 0}
          fundsRevision={p.fundsRevision}
          initialTab={p.selectedDrawerTab ?? 'auto'}
          groups={p.groups}
          bookedDate={p.bookedDate}
        />
      ) : null}
      {p.showAdd ? (
        <AddFundModal
          onClose={closeAdd}
          status={p.fundStatus}
          initialKeyword={p.addPrefill}
          defaultAddKind={p.defaultAddKind}
          busyCodes={p.busyCodes}
          pendingCodes={p.pendingCodes}
          onAddWatch={p.onAddWatch}
          onAddHold={(fund) => { closeAdd(); p.onAddHold(fund) }}
          onShowTracked={(kind, code) => { closeAdd(); p.onShowTracked(kind, code) }}
        />
      ) : null}
      {posForm ? (
        <PositionBasis key={posForm.code} code={posForm.code} position={posForm.create ? null : p.posMap[posForm.code] ?? null} onClose={() => p.setPosForm(null)}>
          {basis => <SetPositionModal
            code={posForm.code}
            name={posForm.name}
            create={posForm.create}
            costReview={posForm.create ? null : p.watchMeta?.[posForm.code]?.cost_review}
            group={posForm.group}
            officialNav={posForm.officialNav}
            position={basis}
            onClose={() => p.setPosForm(null)}
            onDone={(msg, info) => { p.setPosForm(null); p.onPosFormDone(posForm, msg, info) }}
          />}
        </PositionBasis>
      ) : null}
      {/* v1.6.4:onDone 接 summary 字符串后弹 toast(基金名 + 金额/份额),用户能看清"这笔做成了"。 */}
      {p.buyFund ? <BuyModal code={p.buyFund.code} name={p.buyFund.name} onClose={() => p.setBuyFund(null)} onDone={(text, masked) => { p.setBuyFund(null); p.onReload(); p.setToast({ text, masked }) }} /> : null}
      {sellFund ? (
        <PositionBasis key={sellFund.code} code={sellFund.code} position={p.posMap[sellFund.code] ?? null} onClose={() => p.setSellFund(null)}>
          {basis => <SellModal code={sellFund.code} name={sellFund.name} shares={sellFund.shares ?? basis?.shares ?? null} feeApprox={basis?.redeem_fee_approx}
            onClose={() => p.setSellFund(null)} onDone={(msg) => { p.setSellFund(null); p.onReload(); if (msg) p.setToast(msg) }} />}
        </PositionBasis>
      ) : null}
      {p.toast ? <Toast msg={p.toast} onDone={() => p.setToast(null)} /> : null}
    </>
  )
}
