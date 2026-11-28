import type { MarketGroup } from '../../api/types'
import type { WatchMeta } from './types'

// v1.8.3 市场分组视图:系统级「市场桶」的单一前端口径(桶序 / tab 前缀 / URL slug / 兜底取桶),
// 供 filterFundsRows / useFundsFilters / SummaryView(汇总市场卡 + 上下文条)/ URL 深链共用,避免散落。
// 桶本身由后端 classify_market_group 派生(v1.8.12 复验拍板两桶:A股/海外,美股并入海外 ——
// 系统桶只承担「本土 vs 跨境」粗分,细分交给用户自定义手动分组),与用户手动 group 正交并存。
// 市场不再占导航 tab —— 仅经汇总页市场卡进入,列表顶部用可关闭上下文条(MarketSummaryBar)表达当前市场。

// 固定展示序;「海外」(美股 + 港股 + 全部 QDII)有基金才出卡/视图(useFundsFilters 按非空过滤)。
export const MARKET_ORDER: MarketGroup[] = ['A股', '海外']

/** 汇总页市场识别色(色点 / 占比条)的 class 后缀：只用于市场桶，手动分组另用 tone-group。 */
export const marketTone = (g: string): 'a' | 'overseas' => (g === 'A股' ? 'a' : 'overseas')

// market 视图内部 tab 值前缀。'mkt:' 是系统保留前缀 —— 后端 schemas._validate_group_name 拒绝用户
// 分组名以此开头(命名空间互斥),保证 tab 字符串空间里 isMarketTab 前缀判定可靠、市场视图永不与
// 手动 group 名碰撞(否则同名手动分组会被误路由进市场过滤分支,显示错行/空)。
const MKT_PREFIX = 'mkt:'
export const marketTabKey = (g: string): string => `${MKT_PREFIX}${g}`
export const isMarketTab = (tab: string): boolean => tab.startsWith(MKT_PREFIX)
export const groupFromMarketTab = (tab: string): string => tab.slice(MKT_PREFIX.length)

// 旧版本残留在 localStorage('fc-tab')的市场值在新桶下会过滤不到任何基金,显示空账户视图。
// 读 fc-tab 时过一遍清洗(v1.8.3 4桶→3桶引入;v1.8.12 3桶→2桶追加 美股/海外其他 → 海外):
//   - 老桶名 → 合并后的对应桶(保留用户上次的市场上下文)
//   - 现存桶(A股/海外)原样保留
//   - 其它无法识别的 mkt:* → 回汇总首页('summary')
//   - 非市场 tab(summary/holding/watch/all/手动分组)原样返回(手动分组的清洗不归这里管)
const LEGACY_MARKET_REMAP: Record<string, MarketGroup> = { 港日: '海外', 其他: '海外', 美股: '海外', 海外其他: '海外' }

export function sanitizeStoredTab(tab: string): string {
  if (!isMarketTab(tab)) return tab
  const g = groupFromMarketTab(tab)
  if ((MARKET_ORDER as string[]).includes(g)) return tab
  const remapped = LEGACY_MARKET_REMAP[g]
  return remapped ? marketTabKey(remapped) : 'summary'
}

// URL 深链 slug ↔ market_group(/?market=overseas 分享/刷新保持)。
// v1.8.12:旧 slug 'us' 作为 legacy 入口继续接受(老书签/分享链→海外),写出侧不再产生。
const GROUP_TO_SLUG: Record<MarketGroup, string> = { A股: 'cn', 海外: 'overseas' }
const SLUG_TO_GROUP: Record<string, MarketGroup> = { cn: 'A股', overseas: '海外', us: '海外' }
export const slugFromGroup = (g: string): string | undefined => GROUP_TO_SLUG[g as MarketGroup]
export const groupFromSlug = (slug: string): MarketGroup | undefined => SLUG_TO_GROUP[slug]

// 行的市场桶:估值行直接带(后端 valuation 注入);估值缺失的兜底行回退 watchMeta
// (后端 watchlist 注入,全量自选清单)—— 与 region/group 同款「不依赖估值可用性」口径,
// 避免持仓估值缺失时从市场 tab/卡消失。
export function marketGroupOf(
  row: { code: string; market_group?: string | null },
  watchMeta: Record<string, WatchMeta>,
): string | undefined {
  return row.market_group ?? watchMeta[row.code]?.market_group
}
