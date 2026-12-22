// v1.3.x:isQdiiAlphaRisk 边界用例。规则口径见 docs/LOGIC.md §十.8。
// 这是纯前端 UI 判定函数,不依赖 DOM,直接 Vitest node 环境跑。

import { afterEach, describe, expect, it, vi } from 'vitest'
import { bandSourceLabel, estStampShort, estUpdatedStamp, feeRateConversion, fmtNum, fmtPct, fmtQuote, fmtSignedNum, isDailyExcluded, isNavOnly, isQdiiAlphaRisk, isQdiiRegion, methodLabel, pctDir, quoteDigits, quotePresentation, srcShort, toFixedHalfUp } from './format'

// 1.005 是常见的二进制浮点舍入边界。
describe('fmtPct / toFixedHalfUp 十进制四舍五入', () => {
  it('五入远离 0,不受二进制浮点近似影响', () => {
    expect(fmtPct(1.005)).toBe('+1.01%')
    expect(fmtPct((201 / 20000) * 100)).toBe('+1.01%')
    expect(fmtPct(-10.065)).toBe('-10.07%')
    expect(toFixedHalfUp(1.005, 2)).toBe('1.01')
    expect(toFixedHalfUp(9.995, 2)).toBe('10.00')
    expect(toFixedHalfUp(2.5, 0)).toBe('3')
    expect(toFixedHalfUp(15.664, 2)).toBe('15.66')
  })
  it('位数不足补 0;整数、0 与负数符号不变;科学计数写法退回 toFixed', () => {
    expect(toFixedHalfUp(3, 2)).toBe('3.00')
    expect(toFixedHalfUp(0.1, 3)).toBe('0.100')
    expect(fmtPct(0)).toBe('0.00%')
    expect(toFixedHalfUp(1e-7, 2)).toBe('0.00')
    expect(toFixedHalfUp(1e21, 2)).toBe((1e21).toFixed(2))
    expect(fmtPct(null)).toBe('—')
  })
  it('符号由舍入后的结果决定:舍入为 0 时正负号都不留', () => {
    expect([-0.004, 0.004, -0.001, -1e-7, -0].map((v) => fmtPct(v))).toEqual(Array(5).fill('0.00%'))
    expect(fmtPct(-0.005)).toBe('-0.01%')
    expect(fmtPct(0.005)).toBe('+0.01%')
    expect(fmtPct(-0.04, 1)).toBe('0.0%')
    expect(fmtPct(-0.4, 0)).toBe('0%')
    expect(fmtPct(-10)).toBe('-10.00%')
    expect(toFixedHalfUp(-0.004, 2)).toBe('0.00')
    expect([-0.004, 0.004].map((v) => [fmtSignedNum(v), fmtNum(v)])).toEqual(Array(2).fill(['0.00', '0.00']))
    expect(fmtNum(-1.5)).toBe('-1.50')
    // 同一个数在各处显示一致:都按十进制舍入
    for (const v of [0.285, 1.005, -0.015, 2.675]) expect(`${fmtSignedNum(v)}%`).toBe(fmtPct(v))
  })
})

describe('百分比旁的涨跌方向', () => {
  it('显示为 0.00% 时是中性，否则与原值同向', () => {
    expect([-0.004, 0.004, 0, null, 'x'].map((v) => pctDir(v))).toEqual(Array(5).fill('flat'))
    expect([-0.005, 0.005, -1.2, '3'].map((v) => pctDir(v))).toEqual(['down', 'up', 'down', 'up'])
    expect(pctDir(0.04, 1)).toBe('flat')
  })
})

describe('quotePresentation', () => {
  it('官方来源使用官方名称；均值属于估算，不能标成结算', () => {
    expect(quotePresentation({ est_source: '官方', effective_date: '20260904' }).rateLabel).toBe('官方涨跌幅')
    expect(quotePresentation({ est_source: '均值', effective_date: '20260904' }).rateLabel).toBe('估值涨跌幅')
    expect(quotePresentation({ est_source: '拟合', effective_date: '' }).date).toBe('日期未知')
  })
  // v1.10.14:在途行是估值不是官方,日期跟随 effective_date = **净值日**(非「现在几点」)。
  it('美股在途盘中值仍属估算，日期显示净值日', () => {
    const q = quotePresentation({ est_source: '拟合·盘中(海外)', effective_date: '2026-09-11' })
    expect(q.official).toBe(false)
    expect(q.rateLabel).toBe('估值涨跌幅')
    expect(q.navLabel).toBe('估值净值')
    expect(q.date).toBe('2026-09-11')
  })
})

// #16:统一 pp/百分号带符号格式化。符号口径与 fmtPct 一致(`> 0` 才加 `+`,
// 0 与负数不加 `+`,负号由 toFixed 自带)。锁住 0 边界 —— 防止退回 `>= 0`(0 误带 `+`)。
describe('fmtQuote / quoteDigits 行情报价按原精度(v1.13.3 Review final P2)', () => {
  it('至少 2 位、至多 4 位小数，去掉末尾 0；ETF 三位小数不丢精度', () => {
    expect(fmtQuote(8.127)).toBe('8.127')
    expect(quoteDigits(8.127)).toBe(3)
    expect(fmtQuote(3024.1)).toBe('3,024.10')
    expect(fmtQuote(2032.5)).toBe('2,032.50')
    expect(fmtQuote(17021)).toBe('17,021.00')
    expect(quoteDigits(17021)).toBe(2)
  })
  it('浮点尾差在 4 位内收敛，超过 4 位按 4 位四舍五入；缺值为占位符', () => {
    expect(fmtQuote(8.127000000000001)).toBe('8.127')
    expect(fmtQuote(1.23456)).toBe('1.2346')
    expect(fmtQuote(null)).toBe('—')
    expect(quoteDigits(null)).toBe(2)
  })
})

describe('fmtSignedNum', () => {
  it('正数加 +', () => {
    expect(fmtSignedNum(1.234)).toBe('+1.23')
    expect(fmtSignedNum(0.1)).toBe('+0.10')
  })
  it('0 不加 +(与 fmtPct 同口径,修 >0 vs >=0 漂移)', () => {
    expect(fmtSignedNum(0)).toBe('0.00')
    expect(fmtSignedNum(-0)).toBe('0.00')
  })
  it('负数不另加 +(负号由 toFixed 自带)', () => {
    expect(fmtSignedNum(-1.5)).toBe('-1.50')
  })
  it('digits 参数生效', () => {
    expect(fmtSignedNum(2, 0)).toBe('+2')
    expect(fmtSignedNum(1.2345, 3)).toBe('+1.235')
  })
})

// v1.6.46:移动列表短时间戳 —— 同日只显时分、跨日只显日期(防旧数据伪装成今天)。
// ★ V8 下 Date.now spy 不影响 new Date() —— 必须 useFakeTimers({ toFake: ['Date'] })
//   + setSystemTime(本仓 Date mock 既有教训,见 useFundsData.test.tsx 同款写法)。
// freeze 用显式 +08:00 时刻:同日判定是北京时间口径,测试不随跑测机时区漂移。
describe('estStampShort', () => {
  afterEach(() => {
    vi.useRealTimers()
  })
  const freeze = (iso: string) => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(iso))
  }

  it('est_time 与今天同日 → 只显 HH:MM', () => {
    freeze('2026-06-11T15:00:00+08:00')
    expect(estStampShort('20260611', '2026-06-11 14:49')).toBe('14:49')
  })
  it('est_time 跨日(QDII 隔夜/停牌旧数据)→ 只显 MM-DD', () => {
    freeze('2026-06-11T15:00:00+08:00')
    expect(estStampShort('20260610', '2026-06-10 04:00')).toBe('06-10')
  })
  it('跨年同月日不伪装成今天(codex P1:仅比 MM-DD 时 2025-06-11 会显成 14:30)', () => {
    freeze('2026-06-11T15:00:00+08:00')
    expect(estStampShort('20250611', '2025-06-11 14:30')).toBe('06-11')
    expect(estStampShort('20250611', null)).toBe('06-11')
  })
  it('缺少真实时分时，同日和跨日都显示净值日', () => {
    freeze('2026-06-11T15:00:00+08:00')
    expect(estStampShort('20260611', null)).toBe('06-11')
    expect(estStampShort('20260610', null)).toBe('06-10')
  })
  it('同日判定按北京时间,不随客户端时区(UTC 晚 23:30 = 北京次日 07:30)', () => {
    // 北京 2026-06-11 07:30(= UTC 06-10 23:30):对北京口径 06-11 是"今天"
    freeze('2026-06-10T23:30:00Z')
    expect(estStampShort('20260611', '2026-06-11 07:00')).toBe('07:00')
    expect(estStampShort('20260610', '2026-06-10 14:49')).toBe('06-10')
  })
  it('全缺 → 空串(L2 不渲染占位)', () => {
    freeze('2026-06-11T15:00:00+08:00')
    expect(estStampShort(null, null)).toBe('')
  })
})

// 海外分场累计行:est_time 只有净值日,时间只认 est_accumulation.as_of(北京墙钟,与详情「截至」同源),
// 不再拿 region 补区域收盘时分(全球类基金归 QDII 会显 15:00,跟随美股场次却误导)。
describe('估值时间:海外累计行', () => {
  afterEach(() => {
    vi.useRealTimers()
  })
  const freeze = (iso: string) => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(iso))
  }

  it('累计行有 as_of → 显示 as_of 的「MM-DD HH:MM」;移动端同日只显时分、跨日只显日期', () => {
    const acc = { as_of: '2026-10-08 09:12' }
    expect(estUpdatedStamp('2026-10-07', acc)).toBe('10-08 09:12')
    // 长假目标净值日在未来:不拼「净值日 + 截至时分」造出不存在的时刻
    expect(estUpdatedStamp('2026-10-09', { as_of: '2026-10-08 23:30' })).toBe('10-08 23:30')
    freeze('2026-10-08T10:00:00+08:00')
    expect(estStampShort('2026-10-07', '2026-10-07', acc)).toBe('09:12')
    freeze('2026-10-09T10:00:00+08:00')
    expect(estStampShort('2026-10-07', '2026-10-07', acc)).toBe('10-08')
  })
  it('累计行无 as_of(或解析不出)→ 只显日期,不补区域收盘时分', () => {
    expect(estUpdatedStamp('2026-10-08', { as_of: null })).toBe('')
    expect(estUpdatedStamp('2026-10-08', { as_of: '23:30' })).toBe('')
    expect(estUpdatedStamp(null, { as_of: null })).toBe('')
    freeze('2026-10-08T10:00:00+08:00')
    expect(estStampShort('2026-10-08', '2026-10-08', { as_of: null })).toBe('10-08')
    expect(estStampShort('2026-10-07', '2026-10-07', { as_of: null })).toBe('10-07')
  })
  it('非累计行只在有真实时分时显示时分', () => {
    expect(estUpdatedStamp('2026-10-08')).toBe('')
    expect(estUpdatedStamp(null)).toBe('')
    expect(estUpdatedStamp('2026-10-08 14:49')).toBe('10-08 14:49')
    freeze('2026-10-08T10:00:00+08:00')
    expect(estStampShort('2026-10-08', '2026-10-08', null)).toBe('10-08')
    expect(estStampShort('2026-10-07', null, undefined)).toBe('10-07')
  })
})

// 来源短标签：内部技术名转成用户可读文案，同时把「(海外)」后缀移到前面。
describe('srcShort', () => {
  it('海外后缀变前缀', () => {
    expect(srcShort('拟合(海外)')).toBe('海外走势模型')
    expect(srcShort('混合(海外)')).toBe('海外综合模型')
    expect(srcShort('实时拟合(海外)')).toBe('海外盘中走势模型')
    expect(srcShort('持仓穿透(海外)')).toBe('海外重仓跟踪')
  })
  // V2:monitor.py 的 v1.9.14 幅度校准变体。断言**完整原串**(带「(海外)」后缀)的最终输出 ——
  // srcShort 先剥后缀再查表,只测剥离后的片段会漏掉「映射键写成完整原串」这类退化。
  it('持仓穿透·校准 有中文映射(不把内部术语直显给用户)', () => {
    expect(srcShort('持仓穿透·校准(海外)')).toBe('海外重仓跟踪（校准）')
    expect(srcShort('持仓穿透·校准')).toBe('重仓跟踪（校准）')
  })
  // v1.10.14:估值列的美股在途盘中值。后端固定发「拟合·盘中(海外)」,映射键必须是
  // **剥离后缀后**的裸值,否则查不到表、把内部术语直显给用户。
  it('拟合·盘中 有中文映射(美股在途盘中值)', () => {
    expect(srcShort('拟合·盘中(海外)')).toBe('海外走势模型（盘中）')
    expect(srcShort('拟合·盘中')).toBe('走势模型（盘中）')
  })
  // 海外按净值日分场复利累计:后端固定发「拟合·累计(海外)」/「拟合·累计·盘中(海外)」。
  it('拟合·累计 / 拟合·累计·盘中 有中文映射(多场累计预估)', () => {
    expect(srcShort('拟合·累计(海外)')).toBe('海外累计预估 · 待披露')
    expect(srcShort('拟合·累计·盘中(海外)')).toBe('海外累计预估 · 在途')
  })
  // v1.10.23 假期 FX 保底分层 L3:后端固定发「拟合·参考(海外)」/「拟合·累计·参考(海外)」。
  // 缺映射会把内部术语直显给用户,所以这条必须钉死。
  it('拟合·参考 / 拟合·累计·参考 有中文映射(缺汇率参考估值)', () => {
    expect(srcShort('拟合·参考(海外)')).toBe('海外参考估值 · 缺汇率')
    expect(srcShort('拟合·累计·参考(海外)')).toBe('海外累计参考估值 · 缺汇率')
  })
  // v1.12.43 可转债三指数展示 canary:后端固定发境内「拟合·三指数」,缺映射会把内部术语直显给用户。
  it('拟合·三指数 有中文映射(三指数展示 canary)', () => {
    expect(srcShort('拟合·三指数')).toBe('走势模型（三指数）')
  })
  // v1.15.2 统一估值系统:记账台候选接管展示的三个标签(境内 + 海外后缀),不得直显内部名词。
  it('记账台候选的展示标签 有中文映射', () => {
    expect(srcShort('记账台·跟踪')).toBe('跟踪模型')
    expect(srcShort('记账台·组合')).toBe('组合模型')
    expect(srcShort('记账台·固收')).toBe('固收模型')
    expect(srcShort('记账台·组合(海外)')).not.toContain('记账台')
    expect(srcShort('记账台·组合(海外)')).toContain('组合模型')
    expect(srcShort('记账台·恒定')).toBe('净值恒定')
  })
  it('非海外技术名转通俗名称', () => {
    expect(srcShort('实时')).toBe('盘中行情')
    expect(srcShort('官方')).toBe('官方净值')
    expect(srcShort('均值')).toBe('近期官方涨幅均值')
    expect(srcShort('未知源')).toBe('未知源')
  })
  it('null/undefined → 空串(L2 不渲染占位)', () => {
    expect(srcShort(null)).toBe('')
    expect(srcShort(undefined)).toBe('')
  })
})

describe('methodLabel', () => {
  it('持仓穿透候选使用中文标签', () => {
    expect(methodLabel('holding_top10')).toBe('重仓跟踪')
  })

  // v1.15.2:接管展示的记账台候选列进候选明细,method 是候选名;每个登记过的候选都要有中文名。
  it('记账台候选名 有中文标签', () => {
    const names = [
      'lab_track_unit', 'lab_track_beta', 'lab_combo_core', 'lab_combo_ext', 'lab_fi_median', 'lab_fi_mean',
      'lab_fi_few', 'lab_constant', 'lab_ov_track_unit', 'lab_ov_track_beta', 'lab_ov_combo_core',
      'lab_ov_combo_ext',
    ]
    for (const name of names) {
      expect(methodLabel(name)).not.toContain('lab_')
    }
    expect(methodLabel('lab_combo_core')).toBe('组合模型')
    expect(methodLabel('lab_ov_track_beta')).toBe('海外跟踪模型')
  })
})

describe('bandSourceLabel', () => {
  it('已知 band 来源映射中文', () => {
    expect(bandSourceLabel('error_history_std')).toBe('历史误差波动')
    // v1.9.3 #4:band 主口径改校正后残差(std ⊕ 未修正系统偏差)
    expect(bandSourceLabel('error_history_resid')).toBe('校正后历史误差')
    expect(bandSourceLabel('winner_errors_resid')).toBe('入选模型历史误差')
    // v1.9.13 #2:FOF robust 口径(MAD/median)后缀
    expect(bandSourceLabel('error_history_resid_robust')).toBe('校正后历史误差（抗异常值）')
    expect(bandSourceLabel('winner_errors_resid_robust')).toBe('入选模型历史误差（抗异常值）')
    expect(bandSourceLabel('fit_mae')).toBe('走势模型平均误差')
    // v1.7.5 #9 P3:冷启动放宽后缀,与「拟合 MAE」行数值脱节的透明化
    expect(bandSourceLabel('fit_mae_cold_start')).toBe('走势模型平均误差（样本少，区间放宽）')
    // v1.12.43:三指数展示的 band 走它自己的展示误差序列(后缀组合同 fit_amp_resid)
    expect(bandSourceLabel('convertible_mix_resid')).toBe('三指数模型历史误差')
    expect(bandSourceLabel('convertible_mix_resid_robust')).toBe('三指数模型历史误差（抗异常值）')
    expect(bandSourceLabel('convertible_mix_resid_cold_start')).toBe('三指数模型历史误差（样本少，区间放宽）')
    expect(bandSourceLabel('convertible_mix_resid_robust_cold_start')).toBe('三指数模型历史误差（抗异常值，区间放宽）')
    // v1.15.2:记账台候选接管展示的 band(后缀组合同上)
    expect(bandSourceLabel('champion_resid')).toBe('所用模型历史误差')
    expect(bandSourceLabel('champion_resid_robust')).toBe('所用模型历史误差（抗异常值）')
    expect(bandSourceLabel('champion_resid_cold_start')).toBe('所用模型历史误差（样本少，区间放宽）')
    expect(bandSourceLabel('champion_resid_robust_cold_start')).toBe('所用模型历史误差（抗异常值，区间放宽）')
  })
  it('未知 key 原样保留 / null·undefined → —', () => {
    expect(bandSourceLabel('P50')).toBe('P50')
    expect(bandSourceLabel(null)).toBe('—')
    expect(bandSourceLabel(undefined)).toBe('—')
  })
})

describe('isQdiiRegion(v1.12.17 #13)', () => {
  it('美股区域与 QDII 区域同属跨境,港股 / A 股不算', () => {
    expect(isQdiiRegion('US')).toBe(true)
    expect(isQdiiRegion('QDII')).toBe(true)
    expect(isQdiiRegion('HK')).toBe(false)
    expect(isQdiiRegion('A')).toBe(false)
    expect(isQdiiRegion(null)).toBe(false)
    expect(isQdiiRegion(undefined)).toBe(false)
  })
})

describe('isQdiiAlphaRisk', () => {
  it('只判主动管理型跨境基金(v1.12.17 #13:active_qdii 不为 true 早返 false)', () => {
    // 指数基金(含美股指数 QDII)、非跨境基金:指标再差也不标「主动管理型」
    expect(isQdiiAlphaRisk({ active_qdii: false, confidence: 'low', fit_mae: 99, est_rate_band: 99 })).toBe(false)
    expect(isQdiiAlphaRisk({ active_qdii: null, fit_mae: 0.9 })).toBe(false)
    expect(isQdiiAlphaRisk({ /* 无估值行的自选不带 active_qdii */ fit_mae: 0.9 })).toBe(false)
  })

  it('普通 QDII(低误差 / 窄区间 / 候选一致)→ false', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true,
      confidence: 'medium',
      fit_mae: 0.2,            // < 0.5
      est_rate_band: 0.3,      // < 0.8
      candidates: [
        { rate: 0.5 }, { rate: 0.55 },  // spread 0.05 < 1.0
      ],
    })).toBe(false)
  })

  it('confidence=low 任一情况均 true', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'low',
      fit_mae: 0.1, est_rate_band: 0.1,
    })).toBe(true)
  })

  it('波动提示不是 alpha 信号:anomaly 不在入参里(v1.9.6 R3-#4 拆义,v1.10.17 T45 移除兼容入参)', () => {
    // 旧 fund 对象带 anomaly=true 也只按剩余指标判:其余全健康 → 普通 QDII,不标 ⚠
    const legacyFund = { active_qdii: true, confidence: 'medium', fit_mae: 0.1, est_rate_band: 0.1 }
    expect(isQdiiAlphaRisk(legacyFund)).toBe(false)
  })

  it('fit_mae > 0.5pp 触发(0.51 是命中,0.50 不命中)', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.51, est_rate_band: 0.1,
    })).toBe(true)
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.5,  // 严格 > 0.5 才触发
      est_rate_band: 0.1,
    })).toBe(false)
  })

  it('est_rate_band > 0.8pp 触发(0.81 命中,0.80 不命中)', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.1, est_rate_band: 0.81,
    })).toBe(true)
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.1, est_rate_band: 0.8,
    })).toBe(false)
  })

  it('候选 rate spread > 1.0pp 触发(1.01 命中,1.0 不命中)', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.1, est_rate_band: 0.1,
      candidates: [{ rate: 0.0 }, { rate: 1.01 }],
    })).toBe(true)
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.1, est_rate_band: 0.1,
      candidates: [{ rate: 0.0 }, { rate: 1.0 }],
    })).toBe(false)
  })

  it('字符串数字字段(后端 Decimal 序列化为 string)正确 toNum 解析', () => {
    // toNum 接受 number | string;后端 est_rate_band 可能以 string 透出
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: '0.6',  // string > 0.5
      est_rate_band: '0.1',
    })).toBe(true)
  })

  it('候选 rate 含 null 时不参与 spread 计算', () => {
    // 只 1 个有效候选时无 spread 触发
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium',
      fit_mae: 0.1, est_rate_band: 0.1,
      candidates: [{ rate: 5.0 }, { rate: null }, { rate: undefined }],
    })).toBe(false)
  })
})

// v1.9.27:fit 幅度校准的展示与风险判定口径。
describe('fit 幅度校准（v1.9.27）', () => {
  it('srcShort 认「拟合·校准」并保留海外前缀', () => {
    expect(srcShort('拟合·校准')).toBe('走势模型（校准）')
    expect(srcShort('拟合·校准(海外)')).toBe('海外走势模型（校准）')
    // 未映射时会把内部术语直显给用户，这里钉死不回退成原串
    expect(srcShort('拟合·校准')).not.toContain('·')
  })

  it('校准生效且 fit_amp_mae 可用时，MAE 判据换校准口径', () => {
    // raw MAE 0.9 超标，但校准后残差 0.2 —— 不应再报 alpha 风险
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium', est_source: '拟合·校准',
      fit_mae: 0.9, fit_amp_mae: 0.2, est_rate_band: 0.1,
    })).toBe(false)
  })

  it('校准后仍超标则照常报风险', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium', est_source: '拟合·校准',
      fit_mae: 0.9, fit_amp_mae: 0.9, est_rate_band: 0.1,
    })).toBe(true)
  })

  it('暖机期（fit_amp_mae 为 null）保守沿用 raw fit_mae', () => {
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium', est_source: '拟合·校准',
      fit_mae: 0.9, fit_amp_mae: null, est_rate_band: 0.1,
    })).toBe(true)
  })

  it('bandSourceLabel 认校准残差来源（否则详情页直显内部标识）', () => {
    expect(bandSourceLabel('fit_amp_resid')).toBe('校准后模型误差')
    expect(bandSourceLabel('fit_amp_resid_robust')).toBe('校准后模型误差（抗异常值）')
    expect(bandSourceLabel('fit_amp_resid_cold_start')).toBe('校准后模型误差（样本少，区间放宽）')
    // 钉死不回退成原串：白名单基金今天就会走到这个 band 来源
    expect(bandSourceLabel('fit_amp_resid')).not.toContain('_')
  })

  it('来源不是校准时不得消费 fit_amp_mae', () => {
    // 防「β 已退出、槽里残留旧 fit_amp_mae」被当成当前口径
    expect(isQdiiAlphaRisk({
      active_qdii: true, confidence: 'medium', est_source: '拟合',
      fit_mae: 0.9, fit_amp_mae: 0.2, est_rate_band: 0.1,
    })).toBe(true)
  })
})

describe('feeRateConversion', () => {
  it('空时给示例，填小数时给换算；超出 0~1 或非数字不给(提交时校验报错)', () => {
    expect(feeRateConversion('', '0.005')).toBe('按小数填写：0.005 = 0.5%')
    expect(feeRateConversion('0.0012', '0.005')).toBe('按小数填写：0.0012 = 0.12%')
    // 把百分数当小数填时，换算结果立刻暴露出来
    expect(feeRateConversion('0.15', '0.005')).toBe('按小数填写：0.15 = 15%')
    expect(feeRateConversion('1.5', '0.005')).toBeNull()
    expect(feeRateConversion('abc', '0.005')).toBeNull()
  })
})

describe('estUpdatedStamp', () => {
  it('只认真实时刻：est_time 带时分或累计 as_of；缺失时返回空，不补区域收盘时分', () => {
    expect(estUpdatedStamp('2026-10-16 14:30:00')).toBe('10-16 14:30')
    expect(estUpdatedStamp(null)).toBe('')
    expect(estUpdatedStamp('2026-10-08', { as_of: '2026-10-09 05:12' })).toBe('10-09 05:12')
    // 累计行 est_time 只有净值日、as_of 缺失 → 不造时刻
    expect(estUpdatedStamp('2026-10-08', { as_of: null })).toBe('')
    // 手机自选列表仍能显示净值日。
    expect(estStampShort('2026-10-16', null)).toBe('10-16')
  })
})

describe('香港互认份额的行状态', () => {
  it('普通基金不受影响，互认份额缺标记时按只有单价、不参与今日汇总处理', () => {
    expect(isNavOnly({ code: '000001' })).toBe(false)
    expect(isDailyExcluded({ code: '000001' })).toBe(false)
    expect(isNavOnly({ code: '968998' })).toBe(true)
    expect(isDailyExcluded({ code: '968998' })).toBe(true)
    expect(isDailyExcluded(undefined, '968998')).toBe(true)
  })

  it('有官方涨跌幅但参照指数未核实：展示涨跌幅，仍不参与今日汇总', () => {
    const row = { code: '968998', nav_only: false, daily_ready: false }
    expect(isNavOnly(row)).toBe(false)
    expect(isDailyExcluded(row)).toBe(true)
  })

  it('参与今日汇总的互认份额与普通基金同样处理', () => {
    const row = { code: '968998', nav_only: false, daily_ready: true }
    expect(isNavOnly(row)).toBe(false)
    expect(isDailyExcluded(row)).toBe(false)
  })
})
