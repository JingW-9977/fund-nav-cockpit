import { useCallback, useState } from 'react'
import type { ToastMessage } from '../../components/Toast'
import type { Num } from '../../api/types'
import type { FundsRow } from './types'

/** 持仓表单目标:create = 从搜索「加持仓」进入、基金尚未加入;否则为已有基金(自选录入 / 调整)。 */
export interface PosFormTarget {
  code: string
  name: string
  create: boolean
  /** create 时一并加入的自定义分组(在分组页添加)。 */
  group?: string
  /** 已知的最新官方单位净值(搜索结果 / 页面数据自带),表单直接折算不再等待。 */
  officialNav?: { nav: string; date: string } | null
}

/**
 * v1.6.3:Funds.tsx 拆出来的"覆盖层 / 弹窗 / Toast / 详情抽屉" hook。
 *
 * 管理域(全部短生命周期,不持久化):
 *   - selected:详情抽屉(右侧 drawer)当前展开行
 *   - showAdd + addPrefill:添加基金面板 + 预填关键词(从搜索框 / 空状态带过来)
 *   - posForm / buyFund / sellFund:持仓表单与买卖 modal 的目标基金
 *   - toast:操作反馈(加入 / 批量删除等)
 *   - showSortMore / showColCfg / showSettings / showMobileSet:各种浮层
 *
 * 不管:展示偏好(view/mask 等去 useFundsPreferences)/筛选(useFundsFilters)。
 */
export function useFundsOverlays() {
  const [selected, setSelected] = useState<FundsRow | null>(null)
  // v1.6.12 P2 / codex P0 #1:DetailDrawer 初始 tab。'auto'=详情入口(按持仓决定默认);
  // 'mine'=今日收益小标签;'chart'=卡片「走势」;'hold'=卡片「重仓」。切 selected 时同步 reset。
  const [selectedDrawerTab, setSelectedDrawerTab] = useState<'auto' | 'chart' | 'hold' | 'mine'>('auto')

  /** v1.6.12 P2:打开抽屉的统一入口 —— 同步设置 tab,避免散在各个 callsite 漏。
   *  默认 tab='auto'(详情入口,按持仓决定);走势/重仓/收益 tag 显式传 'chart'/'hold'/'mine'。 */
  const openDrawer = useCallback((row: FundsRow, tab: 'auto' | 'chart' | 'hold' | 'mine' = 'auto') => {
    setShowFilter(false)
    setShowSortMore(false)
    setShowSettings(false)
    setShowColCfg(false)
    setSelectedDrawerTab(tab)
    setSelected(row)
  }, [])

  const [showAdd, setShowAdd] = useState(false)
  const [addPrefill, setAddPrefill] = useState('')

  // 搜索结果逐只「加持仓」后不再有批量导入队列:一次只开一张持仓表单。
  const [posForm, setPosForm] = useState<PosFormTarget | null>(null)

  const [toast, setToast] = useState<ToastMessage | null>(null)

  const [buyFund, setBuyFund] = useState<{ code: string; name: string } | null>(null)
  // v1.6.38-C2 codex P2:加 region 字段(从 ValuationFund.region 透传 → SellModal QDII hint)。
  // 表格/移动行入口走此 state,不再缺失 region。
  const [sellFund, setSellFund] = useState<{ code: string; name: string; shares: Num } | null>(null)

  const [showSortMore, setShowSortMore] = useState(false)
  const [showColCfg, setShowColCfg] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  const [showMobileSet, setShowMobileSet] = useState(false)
  // v1.6.40 #4:「筛选(N)」popover(风险/收益质量/标签合并入口)开关
  const [showFilter, setShowFilter] = useState(false)

  return {
    selected, setSelected, openDrawer,
    selectedDrawerTab, setSelectedDrawerTab,
    showAdd, setShowAdd, addPrefill, setAddPrefill,
    posForm, setPosForm,
    toast, setToast,
    buyFund, setBuyFund,
    sellFund, setSellFund,
    showSortMore, setShowSortMore,
    showColCfg, setShowColCfg,
    showSettings, setShowSettings,
    showMobileSet, setShowMobileSet,
    showFilter, setShowFilter,
  }
}
