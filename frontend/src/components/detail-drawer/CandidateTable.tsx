import type { ValuationFund } from '../../api/types'
import { dirClass, fmtNum, fmtPct, methodLabel } from '../../format'

/** v1.6.8 P1-4:从 DetailDrawer 主体拆出 —— 候选源对比表。
 *  candidates 为空时显示「暂无候选快照」空态。
 *  v1.16.0:「混合估值 = 盘中行情 x% + 走势模型 y%」的权重提示与权重列随混合候选退役删除。
 *
 *  v1.9.40 UI-COPY:胜率 / 比较样本是**候选之间**的同日对比(evaluation.candidate_win_rates
 *  只取"同一天 ≥2 个候选都有误差"的日期)—— 只有一个候选时它天然无从计算,却和"样本还没攒够"
 *  一样显「—」,而下方误差历史明明有样本,读起来像自相矛盾。单候选且后端确实没给值时改显
 *  「不适用」并加一行说明;候选自身的近期平均误差(MAE)与主误差历史不受影响,照常展示。 */
const SINGLE_CANDIDATE_NA_TITLE = '胜率与比较样本取自"同一天有 ≥2 个候选"的日期;当前仅一个可比较候选'

export default function CandidateTable({ candidates, unavailableReason }: {
  candidates: ValuationFund['candidates']
  unavailableReason?: string | null
}) {
  const list = candidates ?? []
  const singleCandidate = list.length === 1
  // 单候选时后端仍可能带回历史可比日算出的值(过去曾有第二候选)—— 有值就照实显示,
  // 只有"确实没有"才落「不适用」。
  const na = (
    <span className="cand-na" title={SINGLE_CANDIDATE_NA_TITLE}>不适用</span>
  )
  return (
    <>
      <h5 className="drawer-subh">候选源对比</h5>
      {list.length === 0 ? (
        <p className="drawer-empty">{unavailableReason ?? '暂无候选快照'}</p>
      ) : (
        <table className="cand-table">
          <thead>
            <tr>
              <th>候选源</th><th>估值</th>
              <th title="近期样本的平均绝对误差，越低越准">近期平均误差</th><th>胜率</th><th>样本</th>
              <th>入选</th>
            </tr>
          </thead>
          <tbody>
            {list.map((c) => (
              <tr key={c.method} className={c.selected ? 'cand-winner' : ''}>
                <td>{methodLabel(c.method)}</td>
                <td className={dirClass(c.rate)}>{fmtPct(c.rate)}</td>
                <td>{c.error_recent == null ? '—' : `${fmtNum(c.error_recent)} pp`}</td>
                <td>{c.win_rate_recent == null ? (singleCandidate ? na : '—') : `${(c.win_rate_recent * 100).toFixed(0)}%`}</td>
                <td>{c.sample_n ? `n=${c.sample_n}` : (singleCandidate ? na : '—')}</td>
                <td>
                  {c.selected ? <span className="cand-tick" aria-label="已入选">✓ 入选</span> : null}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  )
}
