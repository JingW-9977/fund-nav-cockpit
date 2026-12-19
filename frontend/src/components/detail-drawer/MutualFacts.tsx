import type { ValuationFund } from '../../api/types'
import { Row } from './shared'

/** 份额身份取核对过的目录，显示设置取实际运行策略。两者不能相互补猜。 */
export default function MutualFacts({ fund }: { fund: ValuationFund }) {
  const info = fund.mutual_profile
  const payout = info?.payout === 'distribution' ? '分派' : info?.payout === 'accumulation' ? '累算' : '分派方式待核'
  const hedge = typeof info?.fx_hedged === 'boolean' ? info.fx_hedged
    : info?.hedge === 'hedged' ? true : info?.hedge === 'unhedged' ? false : null
  const hedging = hedge === true ? '人民币对冲' : hedge === false ? '人民币非对冲' : '对冲方式待核'
  const family = info?.family === 'fixed_income' ? '固定收益'
    : info?.family === 'combination' ? '组合' : info?.family === 'tracking' ? '指数跟踪' : null
  const mean = info?.anchor === 'mutual_mean'
  const basis = !info?.anchor ? '尚未登记，当前按官方净值展示'
    : mean ? '近五期已核实的官方含息涨跌幅均值'
    : info.fx_hedged === true ? '参照外盘走势，人民币对冲份额不叠加汇率'
    : info.fx_hedged === false ? '参照外盘走势，计入相应汇率变动' : '采用人民币报价，不另加汇率'
  return (
    <details className="dt-explain">
      <summary className="dt-explain-sum">份额资料与估值依据</summary>
      <div className="myret-explain">
        <Row label="内地代码">{fund.code}</Row>
        <Row label="香港编号">{info?.hk_code ?? '待核实'}</Row>
        <Row label="份额类别">{info?.currency === 'CNY' ? '人民币' : '币种待核'} · {payout}</Row>
        <Row label="对冲方式">{hedging}</Row>
        {family && <Row label="登记类型">{family}</Row>}
        {info?.anchor && !mean && <Row label="估值参照">{info.anchor} {fund.anchor_label}</Row>}
        <Row label="估值方法">{basis}</Row>
        <Row label="净值日">按内地与香港共同开市日归属</Row>
        {info?.anchor && !mean && <p className="form-note">参照由管理员按份额登记，仅用于估算。实际持仓和现金比例可能带来偏差，业绩基准以基金文件为准。</p>}
        {info?.anchor && <p className="form-note">收盘估值只用于预览，持有收益按官方净值与已核实的实收分红计算。</p>}
      </div>
    </details>
  )
}
