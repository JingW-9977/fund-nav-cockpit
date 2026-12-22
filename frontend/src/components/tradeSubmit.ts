// v1.14.3 买卖提交的去重标识与结果提示。
//   浏览器超时、断网或网关 / 服务端 5xx 时，服务端可能已经把这笔记进账，只是没收到回应；按提示重提会再记一笔。
//   每次打开买卖弹窗取一个标识，同一笔重试沿用，服务端据此不重复记账(请求头 Idempotency-Key，
//   见 web/services/write_requests.py)。
//   每笔提交在**发出之前**就记在浏览器本地(只存标识、内容摘要、时间、自动成交日与申购费率，不存份额 / 金额):之后同一账户、
//   同一只基金、同一动作、内容相同的提交沿用它的标识和当时发出的请求体 —— 提交途中刷新页面、超时后重开弹窗或重开
//   App 再原样重提，仍算同一笔。结果明确之后(成功，或这次提交明确没有写入)即清掉。
//   本地存储写不进去时(隐私模式 / 站点存储被禁 / 配额已满)改记在页面内存里:这个页面内照样沿用并标明重试，刷新即丢。
import { ApiError } from '../api/client'
import { currentAccount } from '../api/sessionLifecycle'
import { storageGet, storageRemove, storageSet } from '../storage'

export type TradeAction = 'buy' | 'sell'

const KEY_FORMAT = /^[A-Za-z0-9_-]{16,64}$/
const SLOT_PREFIX = 'fc:uncertain-submit:'
/** 提交在本地记多久(与服务端完整记录的保留期一致)；过期后同内容的提交按新的一笔处理。 */
export const UNCERTAIN_SUBMIT_TTL_MS = 7 * 24 * 60 * 60 * 1000
const SLOT_CAPACITY = 8
/** 服务端「上次那笔去核对」的三种 409(已记账但内容不同 / 结果无法确认 / 记录已清掉)都以这几个字开头，见 write_requests.py。 */
const CHECK_LEDGER_PREFIX = '上一次提交'
/** 服务端拒绝未来成交日的提示开头(web/fund_ops.py `_validate_sell_date`、web/services/fund_service.py)。 */
const PENDING_DATE_PREFIX = '待结算成交日须为'

interface StoredSubmit { key: string; digest: string; at: number; autoDate?: string; soft?: string | null }

/** 不参与「是不是同一笔」判断的字段:界面会自动预填、留空时服务端按同一口径取默认值(买入的申购费率)。
 *  `edited` = 用户在这次弹窗里亲手改过它。 */
export interface SoftField { field: string; edited: boolean }

/** 一次提交实际要发的内容。 */
export interface SubmitPlan {
  /** 请求头 Idempotency-Key 的值。 */
  key: string
  /** 请求体。沿用旧标识时是当时发出的那份(软字段取当时的值)，保证服务端按内容核对时认得出是同一笔。 */
  body: Record<string, unknown>
  /** 这个标识此前已经发出过、结果未知 → 请求头 Idempotency-Retry: 1。 */
  retry: boolean
  autoDate?: string
  digest: string
  soft: string | null
}

/** 一笔提交的去重标识:16～64 位字母 / 数字 / `-`，与服务端校验的格式一致。只用来区分提交，不承担保密。 */
export function newRequestKey(): string {
  const source = globalThis.crypto
  if (source && typeof source.randomUUID === 'function') return source.randomUUID()
  const bytes = new Uint8Array(16)
  if (source && typeof source.getRandomValues === 'function') source.getRandomValues(bytes)
  else for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

function fnv1a(text: string, seed: number): string {
  let hash = seed >>> 0
  for (let i = 0; i < text.length; i++) {
    hash ^= text.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193) >>> 0
  }
  return hash.toString(16).padStart(8, '0')
}

/** 内容摘要:账户 + 动作 + 基金 + 请求体(不含软字段)。只用来认「是不是同一笔」，撞了也只是沿用标识，由服务端按内容再核对。 */
function contentDigest(action: TradeAction, code: string, body: unknown): string {
  const text = JSON.stringify([currentAccount(), action, code, body])
  return fnv1a(text, 0x811c9dc5) + fnv1a(text, 0x9747b28c)
}

const slotOf = (action: TradeAction, code: string) => `${SLOT_PREFIX}${action}:${code}`

/** 本地存储写不进去时的退路:这个页面里还没落进存储的改动 —— 新记的提交(added)和已经清掉的标识(removed)。
 *  读的时候叠在**最新的**存储内容上，写的时候也先取最新的存储内容、叠上这些改动再整体写回；写成功一次，这个槽位
 *  没落进存储的改动即清空。别的标签页后来记下或清掉的记录因此不受影响:不会被这个页面的旧内容盖掉，也不会从这里
 *  复活。服务端的去重记录丢了的时候，只能靠「这个标识发过」的标记分出重提和新的一笔，所以同一弹窗里再点一次也
 *  不能漏标。 */
interface UnsyncedChanges { added: StoredSubmit[]; removed: string[] }
const unsynced = new Map<string, UnsyncedChanges>()

/** 仅测试用:清掉页面内存里还没落进存储的改动。 */
export function resetSubmitMemory(): void {
  unsynced.clear()
}

function validEntries(parsed: unknown): StoredSubmit[] {
  if (!Array.isArray(parsed)) return []
  const now = Date.now()
  return parsed.filter((entry): entry is StoredSubmit => {
    if (!entry || typeof entry !== 'object') return false
    const e = entry as StoredSubmit
    return typeof e.key === 'string' && KEY_FORMAT.test(e.key) && typeof e.digest === 'string'
      && typeof e.at === 'number' && e.at <= now && now - e.at < UNCERTAIN_SUBMIT_TTL_MS
      && (e.autoDate === undefined || (typeof e.autoDate === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(e.autoDate)))
      && (e.soft === undefined || e.soft === null || typeof e.soft === 'string')
  })
}

function storedEntries(slot: string): StoredSubmit[] {
  const raw = storageGet(slot)
  if (!raw) return []
  try { return validEntries(JSON.parse(raw)) } catch { return [] }
}

const sameSubmit = (a: StoredSubmit, b: StoredSubmit) => a.key === b.key && a.digest === b.digest

/** 存储里此刻记着哪些标识(不管那条记录此刻算不算有效)；存储读不了(访问抛异常 / 没有存储)时返回 null = 不知道。
 *  这里要分清「读到了、里面没有」和「没读到」，所以不走 storageGet(它把两者都报成 null)。 */
function storedKeys(slot: string): Set<string> | null {
  let raw: string | null
  try {
    if (typeof localStorage === 'undefined') return null
    raw = localStorage.getItem(slot)
  } catch { return null }
  const keys = new Set<string>()
  if (!raw) return keys
  let parsed: unknown
  try { parsed = JSON.parse(raw) } catch { return keys }
  if (!Array.isArray(parsed)) return keys
  for (const entry of parsed) {
    const key = entry && typeof entry === 'object' ? (entry as { key?: unknown }).key : undefined
    if (typeof key === 'string') keys.add(key)
  }
  return keys
}

/** 删除标记只用来遮住存储里还在的旧记录，所以**只在读到存储、确认里面已经没有这个标识时才丢**，不按个数淘汰:
 *  存储里还记着的那笔已经有了结果，标记一丢它就会被重新沿用 —— 之后内容相同的新一笔带着旧标识发出去，服务端当成
 *  旧的那笔回放，新的一笔就漏记了。留下的标记不超过存储里现有的记录数；存储读不了的期间一个都不丢(每完成一笔多
 *  一个短字符串，刷新页面即清)。 */
function neededRemovals(slot: string, removed: string[]): string[] {
  const present = storedKeys(slot)
  return present ? removed.filter((key) => present.has(key)) : removed
}

/** 存储里此刻的内容，叠上这个页面还没落进存储的改动:清掉的标识先从存储内容里去掉，再接上新记的提交。 */
function slotEntries(slot: string): StoredSubmit[] {
  const stored = storedEntries(slot)
  const changes = unsynced.get(slot)
  if (!changes) return stored
  const kept = stored.filter((entry) => !changes.removed.includes(entry.key))
  return [...kept, ...validEntries(changes.added).filter((entry) => !kept.some((known) => sameSubmit(known, entry)))]
}

function readSlot(action: TradeAction, code: string): StoredSubmit[] {
  return slotEntries(slotOf(action, code))
}

/** 记下一笔(add)或清掉一个标识(remove):在最新内容上应用后整体写回；写不进去就把这次改动留在页面内存里。 */
function changeSlot(action: TradeAction, code: string, change: { add?: StoredSubmit; remove?: string }): void {
  const slot = slotOf(action, code)
  const { add, remove } = change
  let entries = slotEntries(slot)
  if (remove !== undefined) entries = entries.filter((entry) => entry.key !== remove)
  if (add) entries = [...entries, add]
  const kept = entries.slice(-SLOT_CAPACITY)
  const stored = kept.length ? storageSet(slot, JSON.stringify(kept)) : storageRemove(slot)
  if (stored) {
    unsynced.delete(slot)
    return
  }
  const changes = unsynced.get(slot) ?? { added: [], removed: [] }
  if (remove !== undefined) {
    changes.added = changes.added.filter((entry) => entry.key !== remove)
    changes.removed = [...changes.removed.filter((key) => key !== remove), remove]
  }
  changes.removed = neededRemovals(slot, changes.removed)
  // 清掉的标识只遮住存储里的旧内容；同一个标识之后重新记下的那笔在 added 里，不受它影响
  if (add) changes.added = [...changes.added.filter((entry) => !sameSubmit(entry, add)), add].slice(-SLOT_CAPACITY)
  unsynced.set(slot, changes)
}

/** 这次提交发什么:内容与本地记着的某笔相同就沿用那笔的标识与当时的请求体，否则用弹窗自己的标识。
 *  软字段不参与「相同」的判断，除非用户这次亲手改过它且与当时发出的不一样(那就是另一笔)。 */
export function planSubmit(
  action: TradeAction, code: string, body: Record<string, unknown>, ownKey: string, soft?: SoftField, automaticDate = false,
): SubmitPlan {
  const identity = { ...body }
  if (soft) delete identity[soft.field]
  const digest = contentDigest(action, code, identity)
  const softNow = soft && body[soft.field] != null ? String(body[soft.field]) : null
  const entries = readSlot(action, code)
  // 保留旧摘要和服务端指纹。枚举首次提交可能携带的时段，只有原请求摘要相同才沿用，
  // 包括升级前已发出的请求。先找本次日期，再检查重新打开弹窗时自动跳到另一交易日的情况。
  const autoDate = automaticDate && typeof body.date === 'string' ? body.date : undefined
  const dates = new Set([body.date])
  if (autoDate) for (const e of entries) if (e.autoDate) dates.add(e.autoDate)
  const modes = 'cutoff_mode' in body ? new Set([body.cutoff_mode, 'before15', 'after15', undefined]) : [undefined]
  for (const date of dates) {
    for (const mode of modes) {
      const resend = { ...identity }
      if ('date' in body) resend.date = date
      if ('cutoff_mode' in body) resend.cutoff_mode = mode
      const candidate = contentDigest(action, code, resend)
      const saved = entries.find((entry) => entry.digest === candidate
        && (date === body.date || entry.autoDate === date)
        && (!soft || !soft.edited || (entry.soft ?? null) === softNow))
      if (!saved) continue
      if (soft && saved.soft != null) resend[soft.field] = saved.soft
      return { key: saved.key, body: resend, retry: true, digest: candidate, soft: saved.soft ?? null, autoDate: saved.autoDate }
    }
  }
  return { key: ownKey, body, retry: entries.some((entry) => entry.key === ownKey), digest, soft: softNow, autoDate }
}

/** 发出之前记下这笔提交(已经记着的不动，保留首次的时间与请求体)。本地存储写不进去时记在页面内存里
 *  (见 unsynced):这个页面内照样沿用，刷新即丢。 */
export function rememberSubmit(action: TradeAction, code: string, plan: SubmitPlan): void {
  const entries = readSlot(action, code)
  if (entries.some((entry) => entry.key === plan.key && entry.digest === plan.digest)) return
  changeSlot(action, code, { add: { key: plan.key, digest: plan.digest, at: Date.now(), soft: plan.soft, autoDate: plan.autoDate } })
}

/** 这个标识的结果已经明确:不再沿用。 */
export function forgetSubmitKey(action: TradeAction, code: string, key: string): void {
  const entries = readSlot(action, code)
  if (!entries.length || entries.some((entry) => entry.key === key)) changeSlot(action, code, { remove: key })
}

/** 提交成功(含服务端认出是已记录的那一笔)。 */
export function submitSucceeded(action: TradeAction, code: string, plan: SubmitPlan): void {
  forgetSubmitKey(action, code, plan.key)
}

/** 写请求的结果是否不确定:请求可能已在服务端完成，只是没收到回应(超时 / 断网 / 网关或服务端 5xx / 回应读不出)。
 *  其余 4xx(校验、冲突、限流)是明确没有写入。401 不提示(会话层处理)，但也不说明没写入，见 submitFailed。 */
export function isUncertainWriteError(e: unknown): boolean {
  if (e instanceof ApiError) return e.status === 408 || e.status >= 500
  return true
}

/** 提交出错后维护本地记录。结果不确定、或 401:留着。明确没有写入:这个标识是头一回发出就清掉；此前发过(结果未知的
 *  重试)则留着 —— 之前那次若已写入，仍要靠它认出来；唯独服务端答复「上次那笔去核对」或待结算日期不合法时清掉
 *  (留着只会一直被拒)。 */
export function submitFailed(action: TradeAction, code: string, plan: SubmitPlan, e: unknown): void {
  if (isUncertainWriteError(e)) return
  // 401 不说明这笔没写进去:会话在请求途中结束(别处退出 / 换了账户)时，请求层在收到回应**之后**本地抛 401，
  //   服务端可能已经记了账。留着记录，重新登录后原样重提仍沿用这个标识。
  if (e instanceof ApiError && e.status === 401) return
  const mustCheck = e instanceof ApiError && e.status === 409 && e.message.startsWith(CHECK_LEDGER_PREFIX)
  // 日期校验排在「这笔是否已记过」之后:重试收到它，说明上次没有记账，而且同样的内容再发也一直会被拒。
  const badDate = e instanceof ApiError && e.status === 400 && e.message.startsWith(PENDING_DATE_PREFIX)
  if (!plan.retry || mustCheck || badDate) forgetSubmitKey(action, code, plan.key)
}

/** 买卖提交出错时给用户的话:结果不确定与明确失败分开说。401 由会话层处理，返回 null(不提示)。 */
export function tradeErrorMessage(e: unknown, action: '买入' | '卖出'): string | null {
  if (e instanceof ApiError && e.status === 401) return null
  if (isUncertainWriteError(e)) {
    return `没有收到服务器的回应，这笔${action}可能已经记账。再点一次「确认${action}」会先核对，已记过的不会重复记账。`
  }
  return e instanceof Error && e.message ? e.message : `${action}失败`
}

/** 重试命中已记录的那一笔时，附在成功提示后面的一句。 */
export const REPLAYED_NOTE = '（上次提交已成功，未重复记账）'
