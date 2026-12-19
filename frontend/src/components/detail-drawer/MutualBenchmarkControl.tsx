import { useEffect, useState } from 'react'
import { api } from '../../api/client'

interface Registration {
  price_anchor: string
  total_code: string
  effective_from: string
  revision: string
}

interface Props {
  code: string
  onClose: () => void
  onChanged?: () => void
  onSavingChange?: (saving: boolean) => void
}

/** 仅由管理员维护。与改估值锚各自独立，保存时必须核实金额口径、份额和起始日。 */
export default function MutualBenchmarkControl({ code, onClose, onChanged, onSavingChange }: Props) {
  const [old, setOld] = useState<Registration | null>(null)
  const [price, setPrice] = useState('')
  const [total, setTotal] = useState('')
  const [since, setSince] = useState('')
  const [stage, setStage] = useState<'edit' | 'apply' | 'remove'>('edit')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    let active = true
    api.get<{ fund: { mutual_benchmark: Registration | null } }>('/api/funds/' + code).then(({ fund }) => {
      if (!active) return
      const value = fund.mutual_benchmark
      if (!value || typeof value.revision !== 'string') {
        setError('无法核对当前登记，未开放修改')
        return
      }
      setOld(value)
      setPrice(value.price_anchor)
      setTotal(value.total_code)
      setSince(value.effective_from)
    }).catch(() => { if (active) setError('当前业绩基准读取失败') })
    return () => { active = false }
  }, [code])

  const save = async () => {
    if (!old || saving || stage === 'edit') return
    const clear = stage === 'remove'
    setSaving(true)
    onSavingChange?.(true)
    setError('')
    try {
      await api.put('/api/funds/' + code, { mutual_benchmark: {
        price_anchor: clear ? '' : price.trim(),
        total_code: clear ? '' : total.trim(),
        effective_from: clear ? '' : since,
        expected: old.revision, confirmed: true,
      } })
      onClose()
      onChanged?.()
    } catch (e) {
      setError(e instanceof Error ? e.message : '保存失败')
    } finally {
      onSavingChange?.(false)
      setSaving(false)
    }
  }
  return (
    <div className="anchor-edit">
      <div className="form-note">仅登记基金文件明确指定的单一人民币全收益基准。影响所有账户的业绩比较，不改估值参照。</div>
      {old ? <>
        <div>当前登记　{old.total_code ? old.total_code + ' · ' + old.effective_from + ' 起' : '未登记'}</div>
        {stage === 'edit' ? <>
          <label className="form-label">对应价格指数（交易所前缀及六位代码）
            <input className="input" value={price} maxLength={8} onChange={e => setPrice(e.target.value)} />
          </label>
          <label className="form-label">中证人民币全收益代码
            <input className="input" value={total} maxLength={20} onChange={e => setTotal(e.target.value)} />
          </label>
          <label className="form-label">文件载明的生效日
            <input type="date" className="input" value={since} onChange={e => setSince(e.target.value)} />
          </label>
          <button type="button" className="btn" onClick={() => setStage('apply')}
            disabled={!price.trim() || !total.trim() || !since}>核对变更</button>
          {old.total_code && <button type="button" className="btn" onClick={() => setStage('remove')}>撤销业绩基准</button>}
        </> : <>
          <div>{stage === 'remove' ? '撤销此份额业绩基准' : [code, price, total, since + ' 起'].join(' · ')}</div>
          <button type="button" className="btn" disabled={saving} onClick={() => void save()}>
            {stage === 'remove' ? '确认从所有账户撤销' : '已按份额文件核实，确认应用到所有账户'}
          </button>
          <button type="button" className="btn" disabled={saving} onClick={() => setStage('edit')}>返回修改</button>
        </>}
      </> : !error ? <span role="status">读取中…</span> : null}
      <button type="button" className="btn" disabled={saving} onClick={onClose}>取消</button>
      {error && <span role="alert" className="form-error">{error}</span>}
    </div>
  )
}
