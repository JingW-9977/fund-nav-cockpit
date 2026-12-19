import { useEffect, useId, useState } from 'react'
import { feeRateConversion, isMutualFund } from '../format'
import { ApiError, api } from '../api/client'
import { useMask } from './MaskContext'
import Modal from './Modal'
import { Skeleton } from './Skeleton'

// 编辑基金元信息(阶段5):手动标签 / 分组 / 定投计划。读 GET /api/funds/{code}(normalize_fund
// 透传 user_tags/group/dca),保存走 PUT(自动带 CSRF)。空标签/空分组/关定投 = 清除。
interface FundDetail {
  user_tags?: string[]
  group?: string
  dca?: { amount: number | string; freq: string; day?: number; fee_rate?: string; mutual_hk?: string } | null
  // v1.6.21:对账脚本推进的游标(最近补录的净值日 YYYY-MM-DD)。GET 已透传,旧版被丢弃,只读展示。
  dca_last?: string | null
  // v1.8.12 #11:市场归属手动覆盖(缺失/空 = 自动)+ 按名派生的当前自动值(选项标签用)。
  market_group?: string
  market_group_auto?: string
}

// 两桶字面量(v1.8.12 复验拍板),与后端 core/valuation/regions.MARKET_GROUPS / 前端 market.MARKET_ORDER 同值。
const MARKET_GROUP_OPTIONS = ['A股', '海外'] as const

export default function FundMetaModal({
  code, name, groups = [], onClose, onSaved,
}: { code: string; name: string; groups?: string[]; onClose: () => void; onSaved: () => void }) {
  // a11y(v1.6.28 #10):label↔input 显式关联(htmlFor/id),读屏点 label 聚焦对应输入框。
  const uid = useId()
  const mutual = isMutualFund(code)
  const [original, setOriginal] = useState<FundDetail | null>(null)
  const mask = useMask()
  const [revealDca, setRevealDca] = useState(false)
  const [tagsInput, setTagsInput] = useState('')
  const [group, setGroup] = useState('')
  // v1.8.12 #11:'' = 自动(按名派生);marketGroupAuto 仅作选项标签展示。
  const [marketGroup, setMarketGroup] = useState('')
  const [marketGroupAuto, setMarketGroupAuto] = useState<string | null>(null)
  const [dcaOn, setDcaOn] = useState(false)
  const [dcaFee, setDcaFee] = useState('')
  const legacy = mutual && original?.dca && (!original.dca.mutual_hk || original.dca.fee_rate == null)
  const [dcaAmount, setDcaAmount] = useState('')
  const [dcaFreq, setDcaFreq] = useState<'weekly' | 'monthly' | 'daily'>('monthly')
  const [dcaDay, setDcaDay] = useState('')
  // v1.6.21:只读游标(对账脚本写,前端不改),展示"最近自动补录"日期。
  const [dcaLast, setDcaLast] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadFailed, setLoadFailed] = useState(false)
  const [loadVersion, setLoadVersion] = useState(0)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    let active = true
    setOriginal(null)
    setRevealDca(false)
    setLoading(true)
    setLoadFailed(false)
    setErr(null)
    setTagsInput('')
    setGroup('')
    setMarketGroup('')
    setMarketGroupAuto(null)
    setDcaOn(false)
    setDcaAmount('')
    setDcaFee('')
    setDcaFreq('monthly')
    setDcaDay('')
    setDcaLast(null)
    api
      .get<{ fund: FundDetail }>(`/api/funds/${code}`)
      .then(({ fund }) => {
        if (!active) return
        setOriginal(fund)
        setTagsInput((fund.user_tags ?? []).join(' '))
        setGroup(fund.group ?? '')
        setMarketGroup(fund.market_group ?? '')
        setMarketGroupAuto(fund.market_group_auto ?? null)
        if (fund.dca && Number(fund.dca.amount) > 0) {
          setDcaOn(true)
          setDcaFee(fund.dca.fee_rate == null ? '' : String(fund.dca.fee_rate))
          setDcaAmount(String(fund.dca.amount))
          setDcaFreq(fund.dca.freq === 'weekly' || fund.dca.freq === 'daily' ? fund.dca.freq : 'monthly')
          setDcaDay(fund.dca.day != null ? String(fund.dca.day) : '')
        }
        setDcaLast(fund.dca_last ?? null)
      })
      .catch((e) => {
        if (!active) return
        setLoadFailed(true)
        if (!(e instanceof ApiError && e.status === 401)) setErr('读取信息失败，未加载原数据，已禁止保存')
      })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [code, loadVersion])

  const save = async () => {
    if (loading || loadFailed || !original || saving) return
    setErr(null)
    const user_tags = tagsInput.split(/[\s,、]+/).map((s) => s.trim()).filter(Boolean)
    // 只写实际修改的字段，不能用旧窗口的快照覆盖其他设备刚设置的计划。
    const patch: Record<string, unknown> = {}
    if (tagsInput !== (original.user_tags ?? []).join(' ')) patch.user_tags = user_tags
    if (group.trim() !== (original.group ?? '')) patch.group = group.trim()
    if (marketGroup !== (original.market_group ?? '')) patch.market_group = marketGroup
    const prior = original.dca
    const wasOn = !!prior && Number(prior.amount) > 0
    const planChanged = dcaOn !== wasOn || (!legacy && dcaOn && (
      (mutual && dcaFee.trim() !== String(prior?.fee_rate ?? '')) ||
      dcaAmount.trim() !== String(prior?.amount) || dcaFreq !== prior?.freq
      || (dcaFreq !== 'daily' && dcaDay !== String(prior?.day ?? ''))
    ))
    if (planChanged) {
      patch.expected_dca = prior ?? {}
      patch.dca = {}
    }
    if (planChanged && dcaOn) {
      const amountText = dcaAmount.trim()
      const amount = Number(amountText)
      if (!amountText || !Number.isFinite(amount) || amount <= 0) { setErr('定投金额须大于 0'); return }
      // 每天定投无执行日,不带 day(后端也会忽略)。
      // v1.9.23 codex R20-P1#2:weekly/monthly 的 day 从「可选」改为**必填** ——
      // 此前留空能保存,但对账 cron 把缺 day 判永久 invalid、跳过补录,等于造出
      // 一个永远不执行的计划(后端 schema 已同步强制)。
      let day: number | undefined
      if (dcaFreq !== 'daily') {
        if (!dcaDay.trim()) {
          setErr(dcaFreq === 'weekly' ? '每周定投须填写周几(1-7)' : '每月定投须填写几号(1-28)')
          return
        }
        // v1.6.17:校验执行日落在 label 标注范围(周 1-7 / 月 1-28),旧实现 Number(dcaDay) 不校验,
        // 可填 99 / -3 与文案不符直接提交。
        const d = Number(dcaDay)
        const max = dcaFreq === 'weekly' ? 7 : 28
        if (!Number.isInteger(d) || d < 1 || d > max) {
          setErr(dcaFreq === 'weekly' ? '周几需为 1-7 的整数' : '每月几号需为 1-28 的整数')
          return
        }
        day = d
      }
      // 金额按输入文本交给后端 Decimal 权威校验/量化,不先用 JS number 改写小数。
      if (mutual && (!dcaFee.trim() || !Number.isFinite(Number(dcaFee)) || Number(dcaFee) < 0 || Number(dcaFee) >= 1)) {
        setErr('互认定投按渠道填写申购费率，免手续费填 0')
        return
      }
      patch.dca = { amount: amountText, freq: dcaFreq, ...(day != null ? { day } : {}),
        ...(mutual ? { fee_rate: dcaFee.trim() } : {}) }
    }
    if (!Object.keys(patch).length) { onClose(); return }
    setSaving(true)
    try {
      await api.put(`/api/funds/${code}`, patch)
      onSaved()
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) return
      setErr(e instanceof Error ? e.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      title={`编辑信息 · ${name}`}
      onClose={onClose}
      busy={saving}
      // v1.6.18 #11:Enter 提交(与 Buy/Sell/SetPos 对齐)。
      onSubmit={() => void save()}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={saving}>取消</button>
          <button type="submit" className="btn btn-primary" onClick={(e) => { e.preventDefault(); void save() }} disabled={saving || loading || loadFailed}>
            {saving ? '保存中…' : '保存'}
          </button>
        </>
      }
    >
      {loading ? (
        <div className="skel-form">
          <Skeleton h={36} r={8} /><Skeleton h={36} r={8} /><Skeleton h={36} r={8} />
        </div>
      ) : loadFailed ? (
        <div className="empty-state" role="alert">
          <div className="empty-title">读取信息失败</div>
          <div className="empty-action">
            <button type="button" className="btn" onClick={() => setLoadVersion((v) => v + 1)}>重试</button>
          </div>
          {err ? <div className="form-error">{err}</div> : null}
        </div>
      ) : (
        <>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-tags`}>标签(空格分隔)</label>
            <input id={`${uid}-tags`} className="input" value={tagsInput} onChange={(e) => setTagsInput(e.target.value)} placeholder="如 核心 长期 观察" />
          </div>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-group`}>分组(留空 = 不分组)</label>
            {/* v1.8.12 #10:datalist 建议既有分组(可选可新建)—— 纯自由文本时打错一个字
                就静默裂出新组(「核心仓/核心倉」);这里要支持新建故用 input+datalist。
                (添加基金不再选分组:在自定义分组页加入的基金直接归入该分组。) */}
            <input
              id={`${uid}-group`} className="input" value={group}
              onChange={(e) => setGroup(e.target.value)}
              placeholder="如 核心仓 / 卫星仓" maxLength={20}
              list={groups.length > 0 ? `${uid}-group-list` : undefined}
            />
            {groups.length > 0 ? (
              <datalist id={`${uid}-group-list`}>
                {groups.map((g) => <option key={g} value={g} />)}
              </datalist>
            ) : null}
          </div>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-mkt`}>市场归属</label>
            {/* v1.8.12 #11:冷门海外基金名不含关键字会被自动判 A股(v1.8.3 押后项①),
                这里手动改口 —— 类比 v1.7.4 手动锚。'自动' = 按名称派生(留空后端字段)。 */}
            <select id={`${uid}-mkt`} className="input" value={marketGroup} onChange={(e) => setMarketGroup(e.target.value)}>
              <option value="">{marketGroupAuto ? `自动(当前:${marketGroupAuto})` : '自动'}</option>
              {MARKET_GROUP_OPTIONS.map((g) => <option key={g} value={g}>{g}</option>)}
            </select>
          </div>
          <div className="form-row">
            <label className="form-label form-label-check">
              <input type="checkbox" checked={dcaOn} onChange={(e) => setDcaOn(e.target.checked)} /> {legacy ? '保留原定投计划（缺少渠道依据，关闭后可重新设置）' : '定投计划'}
            </label>
          </div>
          {legacy ? null : dcaOn && mask && !revealDca ? (
            <button type="button" className="btn" onClick={() => setRevealDca(true)}>仅在本次编辑显示定投金额</button>
          ) : dcaOn ? (
            <>
            <div className="form-grid">
              <div className="form-row">
                <label className="form-label" htmlFor={`${uid}-dca-amount`}>金额(元)</label>
                <input id={`${uid}-dca-amount`} className="input" type="number" min="0.01" max="1000000000" step="0.01" inputMode="decimal" value={dcaAmount} onChange={(e) => setDcaAmount(e.target.value)} />
              </div>
              <div className="form-row">
                <label className="form-label" htmlFor={`${uid}-dca-freq`}>频率</label>
                <select id={`${uid}-dca-freq`} className="input" value={dcaFreq} onChange={(e) => setDcaFreq(e.target.value as 'weekly' | 'monthly' | 'daily')}>
                  <option value="monthly">每月</option>
                  <option value="weekly">每周</option>
                  <option value="daily">每天</option>
                </select>
              </div>
              {mutual && <div className="form-row">
                <label className="form-label" htmlFor={`${uid}-dca-fee`}>定投申购费率</label>
                <input id={`${uid}-dca-fee`} className="input" type="number" min="0" max="1" step="any"
                  value={dcaFee} onChange={(e) => setDcaFee(e.target.value)} placeholder="免手续费填 0" inputMode="decimal" />
                <div className="form-hint muted">{feeRateConversion(dcaFee, '0.0015')}</div>
              </div>}
              {dcaFreq !== 'daily' ? (
                <div className="form-row">
                  <label className="form-label" htmlFor={`${uid}-dca-day`}>{dcaFreq === 'weekly' ? '周几(1-7,必填)' : '每月几号(1-28,必填)'}</label>
                  <input id={`${uid}-dca-day`} className="input" type="number" value={dcaDay} onChange={(e) => setDcaDay(e.target.value)} placeholder={dcaFreq === 'weekly' ? '1-7' : '1-28'} />
                </div>
              ) : null}
            </div>
            {mutual && <div className="form-note">计划次日生效，遇休市顺延到两地共同交易日。仅生成待核记录，核对实际扣款后按当日官净结算。未扣款、日期或费率不符可撤销后按回单补录。</div>}
            <div className="form-hint muted">
              {dcaLast
                ? `最近补录 ${dcaLast}`
                : '尚未补录'}
            </div>
            </>
          ) : null}
          {err ? <div className="form-error">{err}</div> : null}
        </>
      )}
    </Modal>
  )
}
