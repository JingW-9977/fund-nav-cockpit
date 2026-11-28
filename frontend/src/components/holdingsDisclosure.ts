import type { HoldingsPayload } from '../api/types'

// v1.9.40 UI-COPY:「前十重仓」只展示少量条目时的说明文案。
//
// 此前 UI 只有 `stocks.length` 一个信号,「上游本期只披露这么多」「解析丢了几行」
// 「这次压根没取到」被压成同一句「暂无持仓披露」——用户无从判断该不该重试。
// 后端 v1.9.40 起在 /api/funds/{code}/holdings 透出 fetch_status / source_count /
// parsed_count(core/data.py::get_fund_holdings),这里只做投影,不猜。

/** 「前十大」的名义条数;上游给不满时才提示"只披露 N 只"。 */
const TOP_N = 10

export type HoldingsDisclosureKind =
  | 'full'          // 满额披露,无需解释
  | 'partial'       // 上游本期就只给了 N 只(N < 10),FOF / 新基金常见
  | 'parse_loss'    // 上游给了 N 只但只解析出 M 只(字段缺失被丢弃)
  | 'empty'         // 上游正常应答但本期 0 行
  | 'throttled'     // 上游限流 / 暂无数据,值得稍后重试
  | 'unavailable'   // 请求或解析异常
  | 'unknown'       // 加载中，或状态 / 计数缺失、取值非预期(不猜)

export interface HoldingsDisclosure {
  kind: HoldingsDisclosureKind
  /** 需要向用户解释时的文案;满额或无从判断时为 null。 */
  note: string | null
}

/** 只读投影:payload → 披露状态 + 说明文案。缺字段一律落 unknown,不用 stocks.length 反推。 */
export function describeHoldingsDisclosure(payload: HoldingsPayload | null): HoldingsDisclosure {
  if (!payload) return { kind: 'unknown', note: null }
  const status = payload.fetch_status
  if (status === 'throttled') return { kind: 'throttled', note: '本次未取到披露:上游限流或暂无数据,可稍后重试' }
  if (status === 'unavailable') return { kind: 'unavailable', note: '本次未取到披露:披露接口异常,可稍后重试' }
  if (status !== 'ok') return { kind: 'unknown', note: null }

  const source = numberOrNull(payload.source_count)
  const parsed = numberOrNull(payload.parsed_count)
  if (source === null || parsed === null) return { kind: 'unknown', note: null }
  if (source === 0) return { kind: 'empty', note: '上游本期未披露到个股' }
  if (parsed < source) {
    return { kind: 'parse_loss', note: `上游披露 ${source} 只,本次仅解析到 ${parsed} 只` }
  }
  if (parsed < TOP_N) return { kind: 'partial', note: `上游本期仅披露 ${parsed} 只` }
  return { kind: 'full', note: null }
}

function numberOrNull(v: number | null | undefined): number | null {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null
}
