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

/** 按实际基金列表分出已删除 / 仍在的代码；列表取不到或不可信时返回 null(结果仍未知)。 */
export async function checkDeleted(codes: string[]): Promise<DeleteCheck | null> {
  try {
    const body = await api.get<{ funds?: { code?: unknown }[] }>('/api/funds')
    if (!Array.isArray(body?.funds)) return null
    const live = new Set(body.funds.map((f) => String(f?.code ?? '').trim()))
    const gone = codes.filter((code) => !live.has(code))
    // 持仓文件损坏时列表同样是空的，用单只查询区分「确实删空了」。
    if (!live.size && gone.length && !(await isMissing(gone[0]))) return null
    return { gone, kept: codes.filter((code) => live.has(code)) }
  } catch {
    return null
  }
}
