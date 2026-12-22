// 删除请求没收到明确回应(超时 / 断网 / 服务端 5xx / 回应读不出)时，基金可能已经删掉。这里只读核对实际基金列表，
// 不会再发一次删除请求。行内删除、批量删除与详情页删除共用。
import { ApiError, api } from '../api/client'

export const DELETE_UNKNOWN = '删除结果尚未确认，正在重新核对'
export const DELETE_UNVERIFIED = '暂时无法确认删除结果，请刷新页面核对后再操作'

/** 核对时基金还在:请求可能仍在服务端排队，不断言「删除失败」。 */
export const deleteKeptText = (name: string) => `核对时「${name}」仍在列表中，请稍后刷新再看，确认未删除再重试`

export interface DeleteCheck { gone: string[]; kept: string[] }

/** 明确查无此基金(404)才算已删；持仓文件读不出来(409)、超时等都不算。 */
async function isMissing(code: string): Promise<boolean> {
  try {
    await api.get(`/api/funds/${encodeURIComponent(code)}`)
    return false
  } catch (e) {
    return e instanceof ApiError && e.status === 404
  }
}

/** 单只删除的回应是否明确写着已删除；空对象、别的结构都不算，按结果未知处理。 */
export const isDeleted = (body: unknown): boolean => (body as { ok?: unknown } | null)?.ok === true

interface BatchReply {
  ok?: unknown; total?: unknown; succeeded?: unknown; failed?: unknown; succeeded_count?: unknown; failed_count?: unknown
}

/** 批量删除 / 移动分组(同一种回应)的逐项结果，代码按页面上的原样给出；与本次请求的代码对不上(漏报、多报、
 *  重复、数量不符、结构不对)，或总数、总体结果与逐项结果自相矛盾时返回 null，按结果未知处理。服务端的约定是:`total` 为
 *  请求的只数，全部成功 `ok` 才为 true。盘上的代码可能带首尾空格，服务端按去掉空格后的代码回报。 */
export function batchOutcome(codes: string[], body: unknown): { succeeded: string[]; failed: string[] } | null {
  const r = body as BatchReply | null
  if (!r || !Array.isArray(r.succeeded) || !Array.isArray(r.failed)) return null
  if (r.succeeded_count !== r.succeeded.length || r.failed_count !== r.failed.length) return null
  if (r.total !== codes.length || r.ok !== (r.failed.length === 0)) return null
  const waiting = new Map(codes.map((code) => [code.trim(), code]))
  if (waiting.size !== codes.length) return null
  const take = (reported: unknown): string | null => {
    const key = typeof reported === 'string' ? reported.trim() : ''
    const code = waiting.get(key) ?? null
    waiting.delete(key)
    return code
  }
  const succeeded = r.succeeded.map(take)
  const failed = r.failed.map((item) => take((item as { code?: unknown } | null)?.code))
  if (waiting.size || succeeded.includes(null) || failed.includes(null)) return null
  return { succeeded: succeeded as string[], failed: failed as string[] }
}

const FUND_CODE = /^\d{6}$/

/** 按实际基金列表分出已删除 / 仍在的代码；列表取不到、有行认不出代码或不可信时返回 null(结果仍未知)。 */
export async function checkDeleted(codes: string[]): Promise<DeleteCheck | null> {
  try {
    const body = await api.get<{ funds?: { code?: unknown }[] }>('/api/funds')
    if (!Array.isArray(body?.funds)) return null
    const listed = body.funds.map((f) => (typeof f?.code === 'string' ? f.code.trim() : ''))
    // 有一行认不出代码，就说不清被删的那只是不是还在里面。
    if (!listed.every((code) => FUND_CODE.test(code))) return null
    const live = new Set(listed)
    const listedNow = (code: string) => live.has(code.trim())
    const gone = codes.filter((code) => !listedNow(code))
    // 持仓文件损坏时列表同样是空的，用单只查询区分「确实删空了」。
    if (!live.size && gone.length && !(await isMissing(gone[0]))) return null
    return { gone, kept: codes.filter(listedNow) }
  } catch {
    return null
  }
}
