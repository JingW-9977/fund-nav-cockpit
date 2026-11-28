import { useEffect, useState } from 'react'
import { ALL_COL_KEYS, DEFAULT_COLS, WATCH_DEFAULT_COLS, DESKTOP_LIST_THRESHOLD, ESSENTIAL_COL_KEYS, type ColKey } from './constants'
import { useMask, useMaskToggle } from '../../components/MaskContext'
import { storageGet, storageSet } from '../../storage'

// v1.6.40 #1:无 localStorage 存值时的默认视图 —— 移动恒 list;桌面按基金数,> 阈值默认 list,否则 card。
function defaultView(isMobile: boolean, fundCount: number): 'card' | 'list' {
  if (isMobile) return 'list'
  return fundCount > DESKTOP_LIST_THRESHOLD ? 'list' : 'card'
}

/**
 * v1.9.40 UI-RESP(拍板):手机(≤640px)固定用紧凑列表,不再提供卡片切换 ——
 * 单列卡片在 320~390px 上一屏放不下两只,信息密度明显不如 mrow。
 *
 * 兼容存量:旧的 `fc-view-m=card` **一次性迁移**为 `list` 后写回,而不是每次读时静默
 * 忽略 —— 否则用户在别的设备把它改回 card,这台又会读到一个永远不生效的值。
 * 平板 / 桌面(>640px)的 `fc-view-d` 不动,卡片能力照旧。
 */
function migrateMobileCardPref(): void {
  if (storageGet('fc-view-m') === 'card') storageSet('fc-view-m', 'list')
}

/**
 * v1.6.3:Funds.tsx 拆出来的"展示偏好" hook —— 全部走 localStorage,refresh 不丢。
 *
 * 管理域:
 *   - view(card/list,v1.6.14 起桌面/移动分端记忆)
 *   - mask(金额脱敏)、profitAmt(¥/% 收益单位)
 *   - listCols + toggleCol(关键列锁住)+ resetCols(↺ 恢复默认)
 *
 * 不管:筛选 / 排序 / 弹窗 / 详情抽屉 —— 那些有专门 hook(useFundsFilters /
 * useFundsOverlays);本 hook 只关心"用户看长什么样"的偏好。
 */
export function useFundsPreferences(isMobile: boolean, fundCount: number) {
  // ——— 视图模式 ———
  // v1.6.14 P0 #4:桌面/移动分端记忆;移动默认 list(首屏早现基金列表,不被卡片挤掉)。
  // v1.6.40 #1:桌面默认改为按基金数 —— >DESKTOP_LIST_THRESHOLD 默认 list,否则 card(defaultView)。
  const viewKey = isMobile ? 'fc-view-m' : 'fc-view-d'
  const [view, setView] = useState<'card' | 'list'>(() => {
    // render 初始化保持纯读；旧偏好写回放在 effect，避免 render 阶段副作用。
    if (isMobile) return 'list'
    const v = storageGet(viewKey)
    return v === 'list' || v === 'card' ? v : defaultView(isMobile, fundCount)
  })
  // 设备类切换(resize 跨 640px 断点)或基金数到位(冷启动 fundCount 0→N)时,按新端记忆 / 数量默认重载。
  // ★ 坑:fundCount 首帧为 0(数据未到),useState 初始化器会按 0 算默认 → 把已 >12 的用户错判成 card;
  //   真正的"按数量切默认"靠此 effect 在 fundCount 到位后再跑一次纠正。严格 gated 在 localStorage 无存值时
  //   (changeView 一旦写过 localStorage 就读到非空 → 永远尊重用户手动选择,不被数量默认覆盖)。
  useEffect(() => {
    if (isMobile) { migrateMobileCardPref(); setView('list'); return }
    const v = storageGet(viewKey)
    setView(v === 'list' || v === 'card' ? v : defaultView(isMobile, fundCount))
  }, [viewKey, isMobile, fundCount])
  const changeView = (v: 'card' | 'list') => {
    // 手机上不提供卡片视图,任何来路的 card 请求都收敛到 list(入口本身也已隐藏)
    const next = isMobile ? 'list' : v
    setView(next); storageSet(viewKey, next)
  }

  // ——— 金额脱敏 + 收益单位 ———
  // v1.9.4 codex R2-P2:mask 真源提升到 App 壳层 MaskProvider(fc-mask 读写在那);
  // 这里改纯消费,返回签名不变 —— 既有 prop 链消费方零改动。
  const mask = useMask()
  const toggleMask = useMaskToggle()
  const [profitAmt, setProfitAmt] = useState(() => storageGet('fc-profit') === 'amt')
  const toggleProfit = () => {
    const v = !profitAmt; setProfitAmt(v); storageSet('fc-profit', v ? 'amt' : 'pct')
  }

  const columns = useColumnPreferences('fc-listcols3', DEFAULT_COLS)
  const watchColumns = useColumnPreferences('fc-watchcols1', WATCH_DEFAULT_COLS)

  return {
    view, changeView,
    mask, toggleMask,
    profitAmt, toggleProfit,
    ...columns, watchColumns,
  }
}

/** 自选独立记忆；持仓继续使用原键，保留已有列设置。 */
function useColumnPreferences(key: string, defaults: ColKey[]) {
  // ——— 列配置(桌面表格)———
  // v1.3 重排列序(P1 估值维度前置)→ 升 localStorage 键名,既有用户回退新默认值;
  // v1.6.2 加载时强制注入 ESSENTIAL_COL_KEYS(防老 localStorage 把 est_rate 关掉了找不回)。
  const [listCols, setListCols] = useState<Set<ColKey>>(() => {
    const raw = storageGet(key)
    let base = new Set<ColKey>(defaults)
    if (raw) {
      try {
        const parsed = JSON.parse(raw)
        // v1.6.17:只接受合法 ColKey —— 过滤老版本重命名前残留 / 手改的废键,
        // 否则废键经 toggleCol 的 JSON.stringify 反复写回 localStorage 无限驻留(渲染侧已 filter,
        // 但脏数据不该留)。非数组(损坏)直接回退默认。
        if (Array.isArray(parsed)) {
          base = new Set<ColKey>(parsed.filter((k): k is ColKey => (ALL_COL_KEYS as readonly string[]).includes(k)))
        }
      } catch { /* 坏数据回退默认 */ }
    }
    for (const k of ESSENTIAL_COL_KEYS) base.add(k)
    return base
  })
  // toggleCol:关键列(ESSENTIAL_COL_KEYS)无视移除请求 —— 防"恢复默认"按钮还没点用户就把主信息列关了。
  const toggleCol = (k: ColKey) => setListCols((s) => {
    if (s.has(k) && ESSENTIAL_COL_KEYS.has(k)) return s
    const n = new Set(s)
    n.has(k) ? n.delete(k) : n.add(k)
    storageSet(key, JSON.stringify([...n]))
    return n
  })
  const resetCols = () => {
    const next = new Set<ColKey>(defaults)
    setListCols(next)
    storageSet(key, JSON.stringify([...next]))
  }
  const visibleCols = ALL_COL_KEYS.filter((k) => listCols.has(k))

  return { listCols, toggleCol, resetCols, visibleCols }
}
