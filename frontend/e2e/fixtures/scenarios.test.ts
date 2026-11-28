// scenario builders 单元测试(vitest 纯函数,node 环境)。
//
// 被测:frontend/e2e/fixtures/scenarios.ts 的 7 个 builder。这些 builder 在
// playwright spec 里被反复调用造极端数据 payload,其核心契约有三条:
//   1. 纯函数 / 不 mutate 入参 —— 每次构造从干净 baseline 出发,杜绝跨 test 串味。
//   2. 可组合 —— 第一个参数是 payload(默认 fresh clone),返回同型 Dashboard,能层层套。
//   3. 关键效果 —— 每个 builder 真改了它该改的字段。
//
// 「不 mutate」的判定方式(贯穿全文件):
//   - 对全局单例 dashboardPayload:在每个 builder 调用前后比较 JSON.stringify
//     快照(deep 文本对比),快照不变 = 没动到 baseline。
//   - 对传入的 payload 参数:用 structuredClone 造一份「克隆入参」喂给 builder,
//     再比较该克隆入参调用前后的 JSON 快照不变 = builder 没改它收到的对象。
// JSON.stringify 对纯数据 payload(无函数/无循环引用)是充分的深快照手段。

import { describe, expect, it } from 'vitest'
import { dashboardPayload, fund, position as positionFromFunds } from './funds'
import {
  ALL_LONG_NAMES,
  LONG_GAINER_NAME,
  LONG_LOSER_NAME,
  type Dashboard,
  emptyPortfolio,
  position,
  qdiiFund,
  withAllLongNames,
  withLongNames,
  withOfficialLag,
  withValuationException,
  zeroHoldings,
} from './scenarios'

// baseline 文本快照:任何 builder 跑完后,全局 dashboardPayload 必须与此完全一致。
const BASELINE_SNAPSHOT = JSON.stringify(dashboardPayload)

// 断言「全局 baseline 未被 mutate」。每个 builder 测试都在调用后跑一遍。
function expectBaselineUntouched(): void {
  expect(JSON.stringify(dashboardPayload)).toBe(BASELINE_SNAPSHOT)
}

// 断言「传入的 payload 入参未被 mutate」:builder 收到 clone,跑完 clone 文本不变。
// 返回 builder 的结果,方便链式断言。
function expectInputUntouched(
  builder: (p: Dashboard) => Dashboard,
  base: Dashboard,
): Dashboard {
  const input = structuredClone(base)
  const before = JSON.stringify(input)
  const result = builder(input)
  expect(JSON.stringify(input)).toBe(before)
  return result
}

// 同型校验:返回值结构与 baseline 顶层契约一致(顶层 key 齐 + 三大区块齐)。
function expectSameShape(d: Dashboard): void {
  expect(Object.keys(d).sort()).toEqual(Object.keys(dashboardPayload).sort())
  expect(Array.isArray(d.valuation.funds)).toBe(true)
  expect(Array.isArray(d.watchlist.funds)).toBe(true)
  expect(Array.isArray(d.portfolio.positions)).toBe(true)
  expect(d.portfolio.summary).toBeDefined()
}

// ─────────────────────────────────────────────────────────────────────────
// 全局不 mutate 守卫:逐个 builder 用默认参数(fresh clone 路径)调用,
// 断言全局 dashboardPayload 文本快照不变。这是「纯函数」契约的总闸。
// ─────────────────────────────────────────────────────────────────────────
describe('builders 不 mutate 全局 dashboardPayload(JSON 快照对比)', () => {
  it('withLongNames() 不动 baseline', () => {
    withLongNames()
    expectBaselineUntouched()
  })
  it('withAllLongNames() 不动 baseline', () => {
    withAllLongNames()
    expectBaselineUntouched()
  })
  it('emptyPortfolio() 不动 baseline', () => {
    emptyPortfolio()
    expectBaselineUntouched()
  })
  it('zeroHoldings() 不动 baseline', () => {
    zeroHoldings()
    expectBaselineUntouched()
  })
  it('qdiiFund() 不动 baseline', () => {
    qdiiFund()
    expectBaselineUntouched()
  })
  it('withOfficialLag() 不动 baseline', () => {
    withOfficialLag()
    expectBaselineUntouched()
  })
  it('withValuationException() 不动 baseline', () => {
    withValuationException()
    expectBaselineUntouched()
  })
  it('连续调用全部 builder 后 baseline 仍与初始快照逐字符相等', () => {
    withLongNames()
    withAllLongNames()
    emptyPortfolio({ watchlistFunds: [] })
    zeroHoldings()
    qdiiFund()
    withOfficialLag()
    withValuationException()
    expect(JSON.stringify(dashboardPayload)).toBe(BASELINE_SNAPSHOT)
  })
})

// ─────────────────────────────────────────────────────────────────────────
// 传入 payload 不 mutate:每个能接 payload 的 builder 都喂一份 clone,
// 断言该 clone 调用前后 JSON 快照不变(builder 只改自己的 fresh clone)。
// emptyPortfolio 不接 payload(只接 opts),其入参隔离另测。
// ─────────────────────────────────────────────────────────────────────────
describe('builders 不 mutate 传入的 payload 入参', () => {
  it('withLongNames(input) 不改 input', () => {
    expectInputUntouched((p) => withLongNames(p), dashboardPayload)
  })
  it('withAllLongNames(input) 不改 input', () => {
    expectInputUntouched((p) => withAllLongNames(p), dashboardPayload)
  })
  it('zeroHoldings(input) 不改 input', () => {
    expectInputUntouched((p) => zeroHoldings(p), dashboardPayload)
  })
  it('qdiiFund(input) 不改 input', () => {
    expectInputUntouched((p) => qdiiFund(p), dashboardPayload)
  })
  it('withOfficialLag(input) 不改 input', () => {
    expectInputUntouched((p) => withOfficialLag(p), dashboardPayload)
  })
  it('withValuationException(input) 不改 input', () => {
    expectInputUntouched((p) => withValuationException(p), dashboardPayload)
  })
})

// ─────────────────────────────────────────────────────────────────────────
// 可组合:层层套用返回同型 + 字段齐 + 双效果叠加。
// ─────────────────────────────────────────────────────────────────────────
describe('builders 可组合(层层套用返回同型,效果叠加)', () => {
  it('withLongNames(qdiiFund()) 返回同型,两个 builder 的效果都在', () => {
    const d = withLongNames(qdiiFund())
    expectSameShape(d)
    // qdiiFund 效果:270042 valuation 行变 QDII / medium。
    const val270042 = d.valuation.funds.find((f) => f.code === '270042')
    expect(val270042?.region).toBe('QDII')
    expect(val270042?.confidence).toBe('medium')
    // withLongNames 效果:270042 / 161725 两只 position 名字换超长真名。
    const pos270042 = d.portfolio.positions.find((p) => p.code === '270042')
    const pos161725 = d.portfolio.positions.find((p) => p.code === '161725')
    expect(pos270042?.name).toBe(LONG_GAINER_NAME)
    expect(pos161725?.name).toBe(LONG_LOSER_NAME)
    expectBaselineUntouched()
  })

  it('多层嵌套 withValuationException(withOfficialLag(qdiiFund())) 同型且三效果共存', () => {
    const d = withValuationException(withOfficialLag(qdiiFund()))
    expectSameShape(d)
    expect(d.valuation.funds.find((f) => f.code === '270042')?.region).toBe('QDII')
    expect(
      d.portfolio.positions.find((p) => p.code === '161725')?.official_daily_pnl_status,
    ).toBe('stale')
    expect(d.valuation.funds.find((f) => f.code === '000001')?.anomaly).toBe(true)
    expectBaselineUntouched()
  })

  it('组合时内层产物即外层入参,外层不 mutate 内层(链路全程克隆)', () => {
    const inner = qdiiFund()
    const innerSnapshot = JSON.stringify(inner)
    const outer = withLongNames(inner)
    // 外层 builder 不应改内层返回值。
    expect(JSON.stringify(inner)).toBe(innerSnapshot)
    // 外层是另一个对象(深拷贝),不是同一引用。
    expect(outer).not.toBe(inner)
  })
})

// ─────────────────────────────────────────────────────────────────────────
// 关键效果:每个 builder 真改了它该改的字段(且只改该改的)。
// ─────────────────────────────────────────────────────────────────────────
describe('withLongNames — 改 270042 / 161725 两只 position 名', () => {
  it('默认换两只超长真名(gainer/loser)', () => {
    const d = withLongNames()
    expect(d.portfolio.positions.find((p) => p.code === '270042')?.name).toBe(LONG_GAINER_NAME)
    expect(d.portfolio.positions.find((p) => p.code === '161725')?.name).toBe(LONG_LOSER_NAME)
    // 第三只 000001 不在改名名单,保持 baseline。
    expect(d.portfolio.positions.find((p) => p.code === '000001')?.name).toBe('华夏成长')
    expectBaselineUntouched()
  })
  it('names 选项覆盖 gainer / loser', () => {
    const d = withLongNames(undefined, { gainer: '甲', loser: '乙' })
    expect(d.portfolio.positions.find((p) => p.code === '270042')?.name).toBe('甲')
    expect(d.portfolio.positions.find((p) => p.code === '161725')?.name).toBe('乙')
  })
})

describe('withAllLongNames — valuation/watchlist/positions 三处全改', () => {
  it('三个区块里匹配 code 的行都换成 ALL_LONG_NAMES 对应长名', () => {
    const d = withAllLongNames()
    for (const code of Object.keys(ALL_LONG_NAMES)) {
      const long = ALL_LONG_NAMES[code]
      expect(d.valuation.funds.find((f) => f.code === code)?.name).toBe(long)
      expect(d.watchlist.funds.find((w) => w.code === code)?.name).toBe(long)
      expect(d.portfolio.positions.find((p) => p.code === code)?.name).toBe(long)
    }
    expectBaselineUntouched()
  })
  it('不在 ALL_LONG_NAMES 的 code 名字不变(rn 只改命中行)', () => {
    // 注入一只不在名单里的 valuation 行,确认它不被改名。
    const base = structuredClone(dashboardPayload)
    base.valuation.funds.push(fund('999999', '不在名单'))
    const d = withAllLongNames(base)
    expect(d.valuation.funds.find((f) => f.code === '999999')?.name).toBe('不在名单')
  })
})

describe('emptyPortfolio — 清空 positions 与 valuation.funds', () => {
  it('positions 与 valuation.funds 清空,summary 原样保留', () => {
    const d = emptyPortfolio()
    expect(d.portfolio.positions).toEqual([])
    expect(d.valuation.funds).toEqual([])
    // summary 不被清,仍是 baseline 的对象。
    expect(d.portfolio.summary).toEqual(dashboardPayload.portfolio.summary)
    // watchlist 默认保留 baseline(未传 opts)。
    expect(d.watchlist.funds.length).toBe(dashboardPayload.watchlist.funds.length)
    expectBaselineUntouched()
  })
  it('传 watchlistFunds 覆盖 watchlist.funds', () => {
    const custom = [
      { code: 'C1', name: '自定义', region: 'A', has_position: false, algo_id: null, desc: '', tags: [], group: '', dca: null },
    ]
    const d = emptyPortfolio({ watchlistFunds: custom })
    expect(d.watchlist.funds).toEqual(custom)
  })
  it('传 watchlistFunds:[] 把 watchlist 清空(undefined 才走默认,[] 是显式覆盖)', () => {
    const d = emptyPortfolio({ watchlistFunds: [] })
    expect(d.watchlist.funds).toEqual([])
  })
  // 边界:structuredClone 隔离 —— 改返回值的 watchlist.funds 不回流到传入数组。
  it('边界:返回值 watchlist.funds 与传入数组是隔离副本(structuredClone)', () => {
    const custom = [
      { code: 'C1', name: '自定义', region: 'A', has_position: false, algo_id: null, desc: '', tags: [], group: '', dca: null },
    ]
    const customSnapshot = JSON.stringify(custom)
    const d = emptyPortfolio({ watchlistFunds: custom })
    // 返回值不是传入数组同一引用。
    expect(d.watchlist.funds).not.toBe(custom)
    // 改返回值的元素 + push 新元素,都不应影响传入数组。
    d.watchlist.funds[0].name = '被改了'
    d.watchlist.funds.push({
      code: 'C2', name: '新增', region: 'A', has_position: false, algo_id: null, desc: '', tags: [], group: '', dca: null,
    })
    expect(JSON.stringify(custom)).toBe(customSnapshot)
    expect(custom.length).toBe(1)
    expect(custom[0].name).toBe('自定义')
  })
})

describe('zeroHoldings — 追加一只 has_position:false 的非持仓行', () => {
  it('valuation 与 watchlist 各多一行,watchlist 行 has_position:false', () => {
    const d = zeroHoldings()
    // valuation 多一行(走 fund(),est_rate:0.1)。
    expect(d.valuation.funds.length).toBe(dashboardPayload.valuation.funds.length + 1)
    const valNew = d.valuation.funds.find((f) => f.code === '300033')
    expect(valNew).toBeDefined()
    expect(valNew?.est_rate).toBe(0.1)
    // watchlist 多一行,且 has_position 为 false。
    expect(d.watchlist.funds.length).toBe(dashboardPayload.watchlist.funds.length + 1)
    const watchNew = d.watchlist.funds.find((w) => w.code === '300033')
    expect(watchNew).toBeDefined()
    expect(watchNew?.has_position).toBe(false)
    // positions 不变(非持仓不进 positions)。
    expect(d.portfolio.positions.length).toBe(dashboardPayload.portfolio.positions.length)
    expectBaselineUntouched()
  })
  it('spec 覆盖 code / name / region(region 只进 watchlist 行)', () => {
    const d = zeroHoldings(undefined, { code: '888888', name: '海外新基', region: 'QDII' })
    expect(d.valuation.funds.find((f) => f.code === '888888')).toBeDefined()
    const watchNew = d.watchlist.funds.find((w) => w.code === '888888')
    expect(watchNew?.name).toBe('海外新基')
    expect(watchNew?.region).toBe('QDII')
  })
})

describe('qdiiFund — 把目标 region 改成 QDII', () => {
  it('默认 270042:valuation 行 region→QDII + medium + 理由,watchlist 行 region→QDII', () => {
    const d = qdiiFund()
    const valRow = d.valuation.funds.find((f) => f.code === '270042')
    expect(valRow?.region).toBe('QDII')
    expect(valRow?.confidence).toBe('medium')
    expect(valRow?.confidence_reason).toBe('QDII Alpha 风险')
    const watchRow = d.watchlist.funds.find((w) => w.code === '270042')
    expect(watchRow?.region).toBe('QDII')
    expectBaselineUntouched()
  })
  it('code 不在 payload 时补一只全新 QDII 行(valuation + watchlist 两处)', () => {
    const d = qdiiFund(undefined, { code: '513100', name: '纳指 ETF' })
    const valNew = d.valuation.funds.find((f) => f.code === '513100')
    const watchNew = d.watchlist.funds.find((w) => w.code === '513100')
    expect(valNew?.region).toBe('QDII')
    expect(valNew?.name).toBe('纳指 ETF')
    expect(watchNew?.region).toBe('QDII')
    expect(watchNew?.has_position).toBe(false)
    expect(d.valuation.funds.length).toBe(dashboardPayload.valuation.funds.length + 1)
    expect(d.watchlist.funds.length).toBe(dashboardPayload.watchlist.funds.length + 1)
  })
})

describe('withOfficialLag — official_daily_pnl_status→stale', () => {
  it('默认 161725:status→stale + official_nav_date 置为指定日期', () => {
    const d = withOfficialLag()
    const pos = d.portfolio.positions.find((p) => p.code === '161725')
    expect(pos?.official_daily_pnl_status).toBe('stale')
    expect(pos?.official_nav_date).toBe('2026-05-26')
    expectBaselineUntouched()
  })
  it('spec 覆盖 code / navDate', () => {
    const d = withOfficialLag(undefined, { code: '270042', navDate: '2026-04-01' })
    const pos = d.portfolio.positions.find((p) => p.code === '270042')
    expect(pos?.official_daily_pnl_status).toBe('stale')
    expect(pos?.official_nav_date).toBe('2026-04-01')
  })
  it('estimated_daily_pnl 维持不变(只动 official 字段)', () => {
    const before = dashboardPayload.portfolio.positions.find((p) => p.code === '161725')?.estimated_daily_pnl
    const d = withOfficialLag()
    expect(d.portfolio.positions.find((p) => p.code === '161725')?.estimated_daily_pnl).toBe(before)
  })
})

describe('withValuationException — anomaly→true', () => {
  it('默认 000001:anomaly→true + low 置信度 + 理由', () => {
    const d = withValuationException()
    const f = d.valuation.funds.find((f) => f.code === '000001')
    expect(f?.anomaly).toBe(true)
    expect(f?.confidence).toBe('low')
    expect(f?.confidence_reason).toBe('近窗实测误差偏大')
    expectBaselineUntouched()
  })
  it('spec 覆盖 code / reason', () => {
    const d = withValuationException(undefined, { code: '270042', reason: '盘中跳变' })
    const f = d.valuation.funds.find((f) => f.code === '270042')
    expect(f?.anomaly).toBe(true)
    expect(f?.confidence).toBe('low')
    expect(f?.confidence_reason).toBe('盘中跳变')
  })
})

// position re-export 烟雾测:确认 scenarios 导出的 position 与 funds.ts 同源同一函数。
describe('scenarios re-export position', () => {
  it('scenarios.position 与 funds.position 是同一函数引用', () => {
    expect(position).toBe(positionFromFunds)
  })
  it('re-export 的 position 仍能正常造持仓行', () => {
    const row = position('123456', '测试')
    expect(row.code).toBe('123456')
    expect(row.name).toBe('测试')
  })
})
