/**
 * 展示误差「不可比」诊断的细分原因文案(详情抽屉误差记录逐行原因用)。
 *
 * 多场诊断取 monitor 学习闸的 block，改版前未细分的旧记录记在 `multi_session_incomparable`。
 * 未登记的原因给通用中文，不显示内部代号。v1.12.60 删除误差诊断后，按原因计数拼接的 `formatIncomparableReasons` 已无消费方，一并删除。
 */
const REASON_LABELS: Record<string, string> = {
  multi_session_target: '多场目标不可比',
  fx_close_recovery: '汇率收盘回补',
  fx_neutral_reference: '假期汇率参考态',
  fx_session_mismatch: '汇率报价与交易场次不符',
  final_quote_missing: '只有盘中估值，缺少收盘终值',
  overnight_identity_unverified: '隔夜身份未证实',
  session_calendar_unknown: '交易日历未覆盖',
  fx_fallback_provenance: '汇率保底来源',
  official_nav_gap: '官净跨多场',
  official_nav_gap_unknown: '官净缺口未证实',
  multi_session_incomparable: '多场不可比(旧记录未细分)',
  official_label_rejected: '官方涨幅未作标签',
  official_label_unusable: '官方涨幅不可用',
  market_closed_zero_capture: '休市当天的占位 0，不是有效估值',
}

export function incomparableReasonLabel(reason: string): string {
  return Object.prototype.hasOwnProperty.call(REASON_LABELS, reason) ? REASON_LABELS[reason] : '其他原因，暂不可比'
}
