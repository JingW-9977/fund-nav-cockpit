import type { ValuationFund } from '../../api/types'
import { accumulationScopeLabel, describeAccumulation } from '../../accumulation'
import { confidenceLabel, dirClass, estimateDateTime, fmtNum, fmtSignedNum, isQdiiAlphaRisk, quotePresentation, srcShort, toNum } from '../../format'
import { Row, Section } from './shared'
import FundErrorHistory from './FundErrorHistory'

interface Props {
  fund: ValuationFund
  refreshVersion: number
  visiblePnlTime?: string | null
}

/** 估值误差摘要：直接展示模型原始误差统计和最近展示误差记录。
 *  候选、校准、偏移和锚等排障字段不面向普通详情页。 */
export default function EstimateDecisionSection({ fund, refreshVersion, visiblePnlTime }: Props) {
  const qdiiAlpha = isQdiiAlphaRisk(fund)
  const stamp = estimateDateTime(fund.est_time, fund.est_accumulation)
  const pnlStamp = estimateDateTime(visiblePnlTime)
  // 模型质量(echo 覆盖之前);null = 展示值不是模型估算,不画可信度徽标。
  const modelConfidence = fund.model_confidence ?? null
  const modelConfidenceReason = fund.model_confidence_reason ?? null
  const candidates = fund.candidates ?? []
  // 海外分场累计明细(多场 / 含在途 / 不完整 / 起点串接才展示;常规单场日 show=false)
  const accumulation = describeAccumulation(fund.est_accumulation)
  // 归属前缀:这段解释的是头部估值;当日收益说明(DailyPnlPanel)零点前只到已收盘场,两段各自标明
  const accumulationScope = accumulationScopeLabel(fund.est_accumulation, 'valuation')
  const accuracy = fund.accuracy
  const accuracySampleCount = accuracy?.sample_count ?? 0
  const accuracyTooFew = accuracySampleCount > 0 && accuracySampleCount < 5

  return (
    <Section title="误差概览">
      <Row label="估值来源"><span title={fund.est_source ?? ''}>{srcShort(fund.est_source) || '—'}</span></Row>
      {stamp && stamp !== pnlStamp && fund.est_source && !quotePresentation(fund).official ? (
        <Row label={pnlStamp ? '行情估值时间' : '估值时间'}>{stamp}</Row>
      ) : null}
      <Row label="可信度">
        {modelConfidence ? (
          <span className={`badge conf-${modelConfidence}`}>{confidenceLabel(modelConfidence)}</span>
        ) : (
          <span className="badge badge-dim" title="当前展示值不是模型估算">无需模型评分</span>
        )}
      </Row>
      {modelConfidence === 'low' && modelConfidenceReason ? <p className="drawer-reason">{modelConfidenceReason}</p> : null}
      {/* 在途时点、净值归属和缺数说明独立于模型质量，保持可见。 */}
      {fund.model_confidence !== undefined && fund.confidence_reason
        && (fund.confidence !== fund.model_confidence || fund.confidence_reason !== modelConfidenceReason) ? (
        <p className="drawer-reason">{fund.confidence_reason}</p>
      ) : null}

      {/* 海外按净值日分场复利累计:中国长假多场美股 session 累进同一净值日时,说清
          累计区间 / 场次 / 截至 / 完整性 / 起点净值;缺场或起点链缺失只描述原因,金额留空。 */}
      {accumulation?.show ? (
        <div className="drawer-accumulation" data-testid="est-accumulation">
          <Row label="累计明细">
            {accumulationScope ? `${accumulationScope}：` : null}
            {accumulation.range ?? '尚无已记录场次'}
            {fund.est_accumulation?.target_nav_date ? (
              <span className="drawer-hint">（净值日 {fund.est_accumulation.target_nav_date}）</span>
            ) : null}
          </Row>
          <Row label="场次完整性">
            <span className={accumulation.completenessLevel === 'warn' ? 'badge conf-low' : 'badge conf-high'}>
              {accumulation.completeness}
            </span>
          </Row>
          {accumulation.base ? <p className="drawer-reason">{accumulation.base}</p> : null}
          {/* 缺汇率的参考态必须显式交代,不能被当普通收盘估值读。 */}
          {accumulation.fx ? (
            <p className="drawer-reason" data-testid="est-accumulation-fx">{accumulation.fx}</p>
          ) : null}
        </div>
      ) : null}

      {/* 只保留能帮助判断当前估值的风险；不展开候选和校准过程。 */}
      {(() => {
        const reasons: { key: string; text: string }[] = []
        if (fund.error_history_n != null && fund.error_history_n < 5 && !accuracyTooFew) {
          reasons.push({ key: 'few', text: `当前公式样本不足（${fund.error_history_n}/5）` })
        }
        const rates: number[] = []
        for (const candidate of candidates) {
          const rate = toNum(candidate.rate)
          if (rate !== null) rates.push(rate)
        }
        if (rates.length >= 2 && Math.max(...rates) - Math.min(...rates) > 1.0) {
          reasons.push({ key: 'spread', text: '候选来源分歧大' })
        }
        if (qdiiAlpha) {
          reasons.push({ key: 'qdii', text: '主动海外基金，白天估值偏差大' })
        }
        if (fund.is_today_real === false) {
          reasons.push({ key: 'echo', text: '含待披露或非实时数据' })
        }
        const band = toNum(fund.est_rate_band)
        if (band !== null && band > 0.8) {
          reasons.push({ key: 'wideband', text: '估值区间较宽' })
        }
        if (reasons.length === 0) return null
        return (
          <>
            <h5 className="drawer-subh">风险提示</h5>
            <ul className="drawer-risks">
              {reasons.map((reason) => <li key={reason.key}>{reason.text}</li>)}
            </ul>
          </>
        )
      })()}

      {accuracy && accuracySampleCount > 0 ? (
        <>
          <h5 className="drawer-subh">模型原始误差统计</h5>
          {accuracyTooFew ? (
            <p className="drawer-empty">样本不足（{accuracySampleCount}/5）</p>
          ) : null}
          <Row label="最新一次误差">
            {accuracy.last_error == null ? '—' : (
              <span className={dirClass(accuracy.last_error)}>{fmtSignedNum(accuracy.last_error)} pp</span>
            )}
          </Row>
          {!accuracyTooFew ? (
            <Row label="近 5 次平均误差（MAE）">
              {accuracy.mae_recent_5 == null ? '—' : `${fmtNum(accuracy.mae_recent_5)} pp`}
            </Row>
          ) : null}
          <Row label="历史有效误差记录">{accuracySampleCount} 条</Row>
        </>
      ) : null}

      {/* 最近展示误差优先，缺失时回退模型原始误差；随外层面板直接挂载。 */}
      <FundErrorHistory code={fund.code} sampleCount={accuracySampleCount} refreshVersion={refreshVersion} enabled />
    </Section>
  )
}
