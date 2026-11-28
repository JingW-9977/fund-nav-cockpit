import { createContext, useCallback, useContext, useState, type ReactNode } from 'react'
import { storageGet, storageSet } from '../storage'

/** v1.9.4 #2:金额脱敏单一真源(FR-POS-010)。
 *  codex R2-P2 收编:Provider 从 Funds 页提升到 App 壳层(MaskProvider 自管 fc-mask 状态)——
 *  原先挂在 Funds 顶层,壳层 UserMenu 树(设置/安全与日志弹窗)在 Provider 外,useMask 恒 false,
 *  审计日志等壳层金额面遮不到。useFundsPreferences 的 mask/toggleMask 改消费此处(签名不变)。
 *  口径:金额类(市值/成本/收益额/误差额)遮 '••••';百分比/份额/净值不遮(不泄露资金规模)。 */
export const MaskContext = createContext(false)
const MaskToggleContext = createContext<() => void>(() => {})

export const useMask = () => useContext(MaskContext)
export const useMaskToggle = () => useContext(MaskToggleContext)

export function MaskProvider({ children }: { children: ReactNode }) {
  const [mask, setMask] = useState(() => storageGet('fc-mask') === '1')
  const toggle = useCallback(() => {
    setMask((v) => {
      const n = !v
      storageSet('fc-mask', n ? '1' : '0')
      return n
    })
  }, [])
  return (
    <MaskContext.Provider value={mask}>
      <MaskToggleContext.Provider value={toggle}>{children}</MaskToggleContext.Provider>
    </MaskContext.Provider>
  )
}

/** 全库统一遮罩函数(替代各组件内联重复的 `mask ? '••••' : s` 惯用体)。
 *  接受 undefined:部分组件的 mask prop 可选,缺省视为不遮。 */
export const maskMoney = (mask: boolean | undefined) => (s: string) => (mask ? '••••' : s)
