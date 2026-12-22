import type { PortfolioSummary, PreviewKind } from './api/types'

/**
 * 组合预览状态的前端唯一词典。
 *
 * `short` 用在紧凑 chip，`label` 用在筛选结果与说明；所有 consumer 复用这里，
 * 避免同一状态在头条、诊断和列表分别叫“预估 / 待确认 / 待披露”。
 */
export const PREVIEW_STATUS: Record<PreviewKind, {
  short: string
  label: string
  description: string
}> = {
  official: {
    short: '确认',
    label: '官方确认',
    description: '官方净值已公布，且净值日与本次预览目标日一致',
  },
  live: {
    short: '实时',
    label: '盘中实时',
    description: '按当前盘中行情实时估算，数值仍会变化',
  },
  locked: {
    short: '锁定',
    label: '盘中锁定',
    description: '盘中估值已收盘锁定，等待官方净值披露',
  },
  // v1.12.36:债基没有实时行情，交易日官净未出前按近期官方涨幅均值估算(不冒充盘中实时 / 锁定)。
  estimate: {
    short: '均值估算',
    label: '均值估算',
    description: '债基没有实时行情，按近期官方涨幅均值估算今日收益，官方净值公布后以官方为准',
  },
  pending: {
    short: '待披露',
    label: '净值待披露',
    description: '最近已收盘市场对应的估值仍在等待官方净值披露',
  },
  cleared: {
    short: '已卖',
    label: '今日已卖',
    description: '今日卖出产生的收益调整，只计入今日预估，不计入持有收益',
  },
  closed: {
    short: '休市',
    label: '市场休市',
    description: '目标净值日对应的市场休市，本次今日预估按 0 计算',
  },
  missing: {
    short: '缺失',
    label: '数据缺失',
    description: '目标日应有数据但暂未取得，当前不计入今日预估',
  },
}

export type PreviewFilterKey = Exclude<PreviewKind, 'cleared'>

export const PREVIEW_FILTER_KEYS: PreviewFilterKey[] = [
  'official', 'live', 'locked', 'estimate', 'pending', 'closed', 'missing',
]

/** 入账日口径的无贡献状态不等同于市场休市，说明与原行情预览分开。 */
const BOOKING_PREVIEW_STATUS: typeof PREVIEW_STATUS = {
  ...PREVIEW_STATUS,
  official: { ...PREVIEW_STATUS.official, description: '今天已经实际入账的官方收益' },
  pending: { ...PREVIEW_STATUS.pending, description: '预计今天更新对应净值，当前仍待官方确认' },
  closed: {
    short: '无待确认',
    label: '无待确认收益',
    description: '目标日已在此前入账、目标日无持仓、目标净值日休市，或今天没有预计更新；本部分金额为零',
  },
  missing: { ...PREVIEW_STATUS.missing, description: '更新节奏尚未识别，或缺少可靠的同日期数据；金额仅含已有部分' },
}

export function previewStatusFor(summary: PortfolioSummary): typeof PREVIEW_STATUS {
  return summary.booking_preview ? BOOKING_PREVIEW_STATUS : PREVIEW_STATUS
}

/** 后端 summary 的七档今日预估来源计数(互斥、只数当前持仓；v1.12.36 加均值估算)；字段缺失按 0。 */
export function previewCounts(summary: PortfolioSummary): Record<PreviewFilterKey, number> {
  if (summary.booking_preview) {
    const counts = summary.booking_preview.counts
    return { official: counts.official ?? 0, live: counts.live ?? 0, locked: counts.locked ?? 0,
      estimate: counts.estimate ?? 0, pending: counts.pending ?? 0, closed: counts.closed ?? 0,
      missing: summary.booking_preview.missing_count }
  }
  return {
    official: summary.preview_official_count ?? 0,
    live: summary.preview_live_count ?? 0,
    locked: summary.preview_locked_count ?? 0,
    estimate: summary.preview_estimate_count ?? 0,
    pending: summary.preview_pending_count ?? 0,
    closed: summary.preview_closed_count ?? 0,
    missing: summary.preview_missing_count ?? 0,
  }
}
