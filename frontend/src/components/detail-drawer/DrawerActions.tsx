import { useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../../api/client'
import type { CostReview, MutualProfile, Position } from '../../api/types'
import PositionBasis from '../PositionBasis'
import { useAuth } from '../AuthContext'
import { checkDeleted, DELETE_UNKNOWN, DELETE_UNVERIFIED, deleteKeptText, isDeleted } from '../deleteCheck'
import { isUncertainWriteError } from '../tradeSubmit'
import BuyModal from '../BuyModal'
import SellModal from '../SellModal'
import SetPositionModal from '../SetPositionModal'
import FundMetaModal from '../FundMetaModal'
import Modal, { ModalPauseContext } from '../Modal'
import Toast, { type ToastMessage } from '../Toast'
import AnchorEditControl from './AnchorEditControl'

interface Props {
  code: string
  name: string
  position: Position | null
  unavailable?: boolean
  onRetry?: () => void
  costReview?: CostReview | null
  /** v1.15.3:删除会一并移除的在途申购 / 赎回(没有在途为 null)。 */
  pendingNote?: string | null
  /** 买/卖/调整/编辑完成后通知父组件 reload —— v1.6.18 #10:父组件原地刷新数据,抽屉保持打开。 */
  onChanged?: () => void
  /** v1.6.18 #10:删除成功的独立回调 —— 父组件据此关闭抽屉(基金已不存在,原地刷新无意义)。
   *  不复用"从 rows 消失即关闭",避免被筛选隐藏时误关。 */
  onDeleted?: () => void
  /** v1.8.12 #10:既有分组名 → FundMetaModal datalist 建议。 */
  groups?: string[]
  /** 管理员在更多操作中维护的当前系统级跟踪基准。 */
  currentAnchor?: string
  mutualProfile?: MutualProfile
  /** 页面数据里的最新官方单位净值:持仓表单按持有金额折算份额直接用。 */
  officialNav?: { nav: string; date: string } | null
}

/** 基金详情底部记账操作与弹窗；系统级基准维护仅向已确认的管理员开放。 */
export default function DrawerActions({ code, name, position, unavailable, onRetry, costReview, pendingNote = null, onChanged, onDeleted, groups, currentAnchor = '', mutualProfile, officialNav }: Props) {
  // v1.9.4 #3:read_only 隐藏全部写操作(后端 web/auth.py 一律 403,入口留着是死路)
  const { canWrite, ready, isAdmin } = useAuth()
  const [action, setAction] = useState<'buy' | 'sell' | 'adjust' | 'delete' | 'edit' | 'anchor' | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [anchorSaving, setAnchorSaving] = useState(false)
  const [delError, setDelError] = useState<string | null>(null)
  const [moreOpen, setMoreOpen] = useState(false)
  const [feedback, setFeedback] = useState<ToastMessage | null>(null)
  const moreRef = useRef<HTMLDivElement>(null)
  const moreButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (unavailable) { setMoreOpen(false); return }
    if (!moreOpen) return
    const menu = moreRef.current?.querySelector('.drawer-more-menu')
    if (menu && menu.getBoundingClientRect().bottom > window.innerHeight) {
      menu.scrollIntoView?.({ block: 'nearest' })
    }
    const closeOutside = (event: PointerEvent) => {
      if (!moreRef.current?.contains(event.target as Node)) setMoreOpen(false)
    }
    document.addEventListener('pointerdown', closeOutside)
    return () => document.removeEventListener('pointerdown', closeOutside)
  }, [moreOpen, unavailable])

  // v1.6.18 #10:买/卖/调整/编辑 → 原地刷新(抽屉保持打开,Funds.tsx 用新 rows 重导出 selected)。
  const handleDone = (summary?: ToastMessage) => {
    setAction(null)
    if (summary) setFeedback(summary)
    onChanged?.()
  }

  const openMoreAction = (next: 'edit' | 'delete' | 'anchor') => {
    if (next === 'anchor' && !isAdmin) return
    setMoreOpen(false)
    // 菜单项会卸载，先把焦点交回稳定的触发按钮，弹窗关闭后可恢复。
    moreButtonRef.current?.focus()
    setAction(next)
  }

  const doDelete = async () => {
    setDeleting(true)
    setDelError(null)
    let removed = false
    try {
      if (!isDeleted(await api.del(`/api/funds/${code}`))) throw new TypeError('删除响应无法确认')
      removed = true
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        removed = true   // 服务端明确没有这只基金(例如上次删除已生效)
      } else if (isUncertainWriteError(e)) {
        // 没收到明确回应:可能已删除。只核对实际列表，不重发删除请求。
        setDelError(DELETE_UNKNOWN)
        const checked = await checkDeleted([code])
        removed = !!checked?.gone.length
        if (!removed) setDelError(checked ? deleteKeptText(name) : DELETE_UNVERIFIED)
      } else if (!(e instanceof ApiError && e.status === 401)) {
        setDelError(e instanceof Error ? e.message : '删除失败')
      }
    } finally {
      setDeleting(false)
    }
    if (!removed) return
    // v1.6.18 #10:删除走独立 onDeleted —— 父组件关闭抽屉(基金已删,不能原地刷新)。
    setAction(null)
    onDeleted?.()
  }

  // v1.6.57 codex round-2 P2:cleared_today 虚拟行 shares=0,卖出/调整都无效。视作"非持仓"对待,
  // 这两个按钮禁用,买入/编辑/删除照常(用户仍可重开仓 / 改 fund 元数据 / 删除跟踪基金)。
  const isCleared = !!position?.cleared_today
  const refreshPending = !!position?.refresh_pending
  const positionDisabled = isCleared || refreshPending
  const positionDisabledTitle = refreshPending ? '持仓数据更新中' : isCleared ? '已清仓,无可用份额' : ''
  if (!canWrite) {
    // codex R2-P2 三态:status 在途(ready=false)渲染空 —— 身份未定时挂「只读账号」会误标普通用户
    return ready ? <p className="drawer-empty">只读账号</p> : null
  }
  return (
    <>
      {!unavailable && position?.unpriced && !refreshPending ? (
        <div className="form-note">暂缺净值，卖出或调整时会先核对账面份额和成本。</div>
      ) : null}
      {!unavailable ? <div className="drawer-actions">
        <button className="btn btn-primary" onClick={() => setAction('buy')}>买入</button>
        {/* 未持仓的自选没有可卖份额:不放灰掉的「卖出」,第二个主操作换成「录入持仓」
            (同一张持仓表单,按持有金额 / 份额录入已有持仓)。 */}
        {position ? (
          <button className="btn" disabled={positionDisabled} title={positionDisabledTitle} onClick={() => { if (!positionDisabled) setAction('sell') }}>卖出{refreshPending ? ' · 更新中' : ''}</button>
        ) : null}
        <button className="btn" disabled={positionDisabled} title={positionDisabledTitle} onClick={() => { if (!positionDisabled) setAction('adjust') }}>{position ? '调整' : '录入持仓'}{refreshPending ? ' · 更新中' : ''}</button>
        <div
          ref={moreRef}
          className="drawer-more-wrap"
          onKeyDown={(event) => {
            if (event.key === 'Escape' && moreOpen) {
              event.stopPropagation()
              setMoreOpen(false)
              moreButtonRef.current?.focus()
            }
          }}
        >
          <button
            ref={moreButtonRef}
            type="button"
            className={`btn${moreOpen ? ' on' : ''}`}
            aria-haspopup="menu"
            aria-expanded={moreOpen}
            onClick={() => setMoreOpen((open) => !open)}
          >更多</button>
          {moreOpen ? (
            <div className="drawer-more-menu" role="menu" aria-label="更多基金操作">
              <button type="button" role="menuitem" onClick={() => openMoreAction('edit')}>编辑基金</button>
              {isAdmin ? <button type="button" role="menuitem" onClick={() => openMoreAction('anchor')}>维护跟踪基准</button> : null}
              <button type="button" role="menuitem" className="danger" onClick={() => openMoreAction('delete')}>删除基金</button>
            </div>
          ) : null}
        </div>
      </div> : null}
      <ModalPauseContext.Provider value={unavailable ? <>
        <p role="alert">持仓暂时无法获取，已保留当前表单。重新加载后可继续核对。</p>
        <button type="button" className="btn" onClick={onRetry}>重新加载持仓</button>
      </> : null}>
      {action === 'buy' ? (
        <BuyModal code={code} name={name} onClose={() => setAction(null)} onDone={(text, masked) => handleDone({ text, masked })} />
      ) : null}
      {action === 'sell' || action === 'adjust' ? (
        <PositionBasis key={code} code={code} position={position} onClose={() => setAction(null)}>
          {basis => action === 'sell'
            ? <SellModal code={code} name={name} shares={basis?.shares ?? null} feeApprox={basis?.redeem_fee_approx} onClose={() => setAction(null)} onDone={handleDone} />
            : <SetPositionModal costReview={costReview} code={code} name={name} position={basis} officialNav={officialNav} onClose={() => setAction(null)} onDone={(summary) => handleDone(summary)} />}
        </PositionBasis>
      ) : null}
      {action === 'edit' ? (
        <FundMetaModal code={code} name={name} groups={groups} onClose={() => setAction(null)} onSaved={() => handleDone(`✓ 已更新基金信息 ${name}`)} />
      ) : null}
      {action === 'anchor' && isAdmin ? (
        <Modal title="维护跟踪基准" onClose={() => setAction(null)} busy={anchorSaving}>
          <p>{name}（{code}） · 当前基准 {currentAnchor || '未设置'}</p>
          <AnchorEditControl code={code} currentAnchor={currentAnchor} mutualProfile={mutualProfile} onChanged={() => handleDone('✓ 已更新系统级跟踪基准')} onSavingChange={setAnchorSaving} />
        </Modal>
      ) : null}
      {action === 'delete' ? (
        <Modal
          title="删除基金"
          onClose={() => setAction(null)}
          busy={deleting}
          onSubmit={() => void doDelete()}
          footer={
            <>
              <button type="button" className="btn" onClick={() => setAction(null)} disabled={deleting}>取消</button>
              <button type="submit" className="btn btn-danger" onClick={(e) => { e.preventDefault(); void doDelete() }} disabled={deleting}>
                {deleting ? '删除中…' : '确认删除'}
              </button>
            </>
          }
        >
          <p>确认删除 <b>{name}</b>（{code}）?</p>
          <p className="form-note">该基金及其持仓 / 流水记录将从关注列表移除,不可撤销。</p>
          {pendingNote ? <p className="form-note"><b>{pendingNote}</b></p> : null}
          {delError ? <div className="form-error">{delError}</div> : null}
        </Modal>
      ) : null}
      </ModalPauseContext.Provider>
      {feedback ? <Toast msg={feedback} onDone={() => setFeedback(null)} /> : null}
    </>
  )
}
