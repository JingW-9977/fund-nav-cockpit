import type { CostReview, DcaPlan, MarketGroup, Num, ValuationFund } from '../../api/types'
import type { AddKind } from '../../components/fundSearch'

export interface WatchMeta {
  name?: string
  has_position: boolean
  desc: string
  tags: string[]
  group: string
  dca: DcaPlan | null
  cost_review?: CostReview | null
  cost_review_invalid?: boolean
  /** 估值行缺失时给 fallbackRow 保留区域/QDII 语义。 */
  region?: string | null
  // v1.8.3:市场分组视图系统桶(全量自选口径)—— 给估值缺失的兜底行回退落桶,见 market.ts marketGroupOf。
  market_group?: MarketGroup
  /** v1.10.17(T52):申购在途笔数(零份额自选也有),行级「申购在途」徽标依据。 */
  pending_buy_count?: number
  mutual_unchecked_count?: number
  /** v1.15.3:申购在途扣款金额(零份额自选也有),删除确认提示用。 */
  pending_buy_amount?: Num
  /** v1.15.3:在途赎回 / 结算失败待处理笔数(零份额基金也有),删除确认提示用。 */
  pending_sell_count?: number
  failed_pending_count?: number
}

export type MergedFields = {
  market_val: Num
  pnl_rate: Num
  weight_pct: Num
}

// rows[]:估值字段 + 合并后的持仓维度 + 拍平的排序/展示派生值。
// v1.6.12 P0:加 daily_pnl_error 拍平 —— 让"收益误差"列(v1.6.64 改名,原"预估误差")可排序(不是只在 pos 上读)。
export type FundsRow = ValuationFund &
  Partial<MergedFields> & {
    today_amt: number | null
    /** 持有收益金额排序值；只在当前收益显示为金额时被 useSort 消费。 */
    pnl_amount: number | null
    daily_pnl_error: number | null
    /** v1.10.17(T52):watchlist / position 任一给出的申购在途笔数,rowStatus 挂徽标。 */
    pending_buy_count: number
    mutual_unchecked_count?: number
    /** 刚加入、页面数据还没带上的占位行(usePendingFunds);只展示,不可操作。 */
    pending_add?: AddKind
  }
