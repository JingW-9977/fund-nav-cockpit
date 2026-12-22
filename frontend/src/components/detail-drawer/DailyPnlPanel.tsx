import type { Position } from '../../api/types'
import { isDailyExcluded, dirClass, estimateDateTime, fmtMD, fmtMoney, fmtNav, fmtPct, pctDir } from '../../format'
import { maskMoney, useMask } from '../MaskContext'
import {
  clearedPreviewNote, dailyPnlBigLabel, dailyPnlTagClass, dailyPnlTooltip, disclosureTimingText, displayDailyPnl, explainDailyPnl,
  holdingPnlMethodHint,
  holdingPnlRate, pnlAmount, signed,
} from '../../pages/funds/utils'
import { bjtTodayIso } from '../../pages/funds/summary/deriveSummaryDailyPnl'
import { DetailGroup, Row } from './shared'

/** 入账逐只:行级 booked_daily_pnl 对应 summary.booked_date 这一入账日。北京今日才叫「今日入账」,
 *  白天 booked_date 仍停在上一入账日时如实标该日，避免把昨晚入账说成今日。 */
function bookedRowLabel(bookedDate: string | null | undefined): string {
  if (!bookedDate) return '最新入账'
  return bookedDate === bjtTodayIso() ? '今日入账' : `${fmtMD(bookedDate)} 入账`
}

/** 手机折叠完整原因时，状态行仍保留分场在途与缺汇率这两项关键事实。 */
function previewStatusFacts(position: Position): string | null {
  const acc = position.preview_accumulation
  if (!acc) return null
  const facts: string[] = []
  if (acc.includes_inflight) {
    const count = acc.inflight_count ?? 0
    const verb = acc.amount_available === false ? '有' : '含'
    facts.push(count > 0 ? `${verb} ${count} 场盘中在途` : `${verb}盘中在途`)
  }
  if (acc.reference) facts.push(
    acc.amount_available === false ? '缺汇率，金额待补齐' : '缺汇率，按汇率不变估算',
  )
  return facts.length ? facts.join(' · ') : null
}

/** 我的收益只展示持仓与收益要点；金额仍消费官方口径，异常原因和日期始终可见。
 *  bookedDate = summary.booked_date(行级入账金额所属入账日;账本冷启动为 null、未传为 undefined)。 */
export default function DailyPnlPanel({ position, bookedDate }: { position: Position | null; bookedDate?: string | null }) {
  // v1.9.4 #2:金额脱敏接入(此前表格/卡片遮了、抽屉裸奔)。hook 在早退前调用(rules of hooks)。
  const mm = maskMoney(useMask())
  if (!position) {
    return (
      <p className="drawer-empty">
        未持仓
      </p>
    )
  }
  // 与卡片/表格/组合共用官方净值持有收益真源；估值字段只属于右侧“今日预估”。
  const pnl = pnlAmount(position)
  // v1.6.0:meta = displayDailyPnl 锁住"official > estimated > null"优先级;
  // v1.6.1:大字标题 + tooltip + 官方行三态文案全部走 utils helper,改文案只改一处。
  const meta = displayDailyPnl(position)
  const err = position.daily_pnl_error ?? null
  // v1.9.40 UI-SEMANTICS:模型质量单列,且取 echo 覆盖**之前**的判断 ——
  // echo_official 会把 pnl_est_confidence 拉到 high,拿它讲模型准不准会误导。
  const modelConf = position.pnl_model_confidence ?? null
  const statusFacts = previewStatusFacts(position)
  const briefStatus = [modelConf === 'low' ? '模型低可信' : null, statusFacts].filter(Boolean).join(' · ')
  // 已收分红会让持有收益与「市值减成本」不同，正常计入时也显示，不必进入编辑页核对。
  const cash = position.mutual_cash
  const hasDividend = position.pnl_method === 'recorded_dividend'
  const methodHint = hasDividend || position.pnl_fallback_reason ? holdingPnlMethodHint(position, mm) : null
  // 入账逐只:金额原样取后端行级值(零份额「今日已卖」行也按后端给的值),null/缺字段不显示。
  const mutual = isDailyExcluded(position)
  const booked = typeof position.booked_daily_pnl === 'number' && Number.isFinite(position.booked_daily_pnl)
    ? position.booked_daily_pnl : null
  const bookedNavMDs = (position.booked_nav_dates ?? []).map((d) => fmtMD(d)).filter((d) => d !== '')
  return (
    <div className="myret">
      <div className="myret-big">
        <div>
          <div className="myret-k">持有收益</div>
          <div className={`myret-v ${dirClass(pnl)}`}>{mm(signed(pnl))} <span className={`myret-pct ${pctDir(holdingPnlRate(position))}`}>{fmtPct(holdingPnlRate(position))}</span></div>
        </div>
        {mutual ? <div className="myret-k" title="只有单位净值，或参照指数尚未核实">暂未纳入今日收益</div> : <div>
          <div className="myret-k">
            {position.booking_preview ? '入账日预览' : dailyPnlBigLabel(meta.kind, meta.echo)}
            {meta.kind ? (
              <span className={`tag ${dailyPnlTagClass(meta)}`} title={dailyPnlTooltip(position)}>{meta.label}</span>
            ) : null}
          </div>
          <div className={`myret-v ${meta.value !== null ? dirClass(meta.value) : ''}`}>
            {mm(signed(meta.value))}
            {/* v1.6.21(codex P2):休市时 est_rate 仍是 stale 拟合率(后端只归零 daily PnL,不动 est_rate),
                隐藏百分比 —— 否则「今日休市」旁边露一个非零 stale %,误导。
                v1.9.4 codex R2-P2:echo 态同隐 —— est_rate 是原始 monitor 行的**今日**拟合率,
                与回显金额(历史确认日/待确认日)并排是跨日组合(「回显 +5.00 · 今日 9.99%」)。 */}
            {!position.booking_preview && meta.kind !== 'closed' && !meta.echo ? <span className={`myret-pct ${pctDir(position.est_rate)}`}>{fmtPct(position.est_rate)}</span> : null}
          </div>
        </div>}
      </div>

      {cash && <div className="myret-explain">
        {cash.status === 'receipt_pending' && <p className="form-note">已核实除息，到账后在调整持仓中核对实收合计。公告金额不自动入账为实收。</p>}
        {cash.status === 'verified_no_payout' && <Row label="分红核对">无新增分红，已续算至 {cash.checked_through}</Row>}
        {cash.last_ex_date && <Row label="最近核实除息日">{cash.last_ex_date}</Row>}
        {cash.announcement && <>
          <Row label="该次每份分红">{cash.announcement.per_unit} 元</Row>
          <Row label="权益登记日">{cash.announcement.registered ?? '未披露'}</Row>
          <Row label="公告发放日">{cash.announcement.issued ?? '未披露'}（以实际到账为准）</Row>
        </>}
        {cash.gross != null && cash.last_ex_date && <Row label="剩余份额公告合计">{mm(fmtMoney(cash.gross))} 元</Row>}
        {cash.difference != null && cash.last_ex_date && <Row label="实收减公告">{mm(fmtMoney(cash.difference))} 元（差额未另计）</Row>}
      </div>}
      {methodHint ? (
        <div className="myret-notice">
          <p className="myret-notice-line" data-testid="holding-pnl-method">{methodHint}</p>
        </div>
      ) : null}

      {/* v1.6.3:今日收益状态小块 —— 用户最关心"为什么没有数字"。
          始终渲染(包括 missing 也展示原因)。explainDailyPnl helper 给出 4 字段:
          status chip + 缺失原因 + 官方净值日期 + 盘中估值时间。 */}
      {(() => {
        if (mutual) return null
        if (position.booking_preview) {
          const b = position.booking_preview
          return <div className="myret-explain">
            <Row label="对应净值日">{b.nav_dates.length ? b.nav_dates.map(fmtMD).join('、') : b.kind === 'closed' ? meta.label : b.target_nav_date ? fmtMD(b.target_nav_date) : '待确定'}</Row>
            <Row label="更新节奏">{disclosureTimingText(b.policy, position.code)}</Row>
            {!b.complete ? <Row label="状态">{b.reason === 'official_pending' ? '官方涨跌待核实' :
              b.reason === 'target_estimate_missing' ? '对应净值日缺少完整估值' :
              b.reason === 'calendar_unavailable' ? '交易日历未覆盖' : '待确认，金额仅含已有部分'}</Row> : null}
          </div>
        }
        const ex = explainDailyPnl(position)
        const clearedNote = clearedPreviewNote(position)
        const statusCls = ex.status === 'confirmed' ? 'tag-pnl-official'
          : ex.status === 'estimated' ? dailyPnlTagClass(meta)
          : ex.status === 'stale' ? 'tag-pnl-stale'
          : ex.status === 'closed' ? 'tag-pnl-closed'
          : 'tag-pnl-missing'
        return (
          <div className="myret-explain">
            <Row label="状态">
              <span className={`tag ${statusCls}`} title={ex.reason}>{ex.statusLabel}</span>
              {briefStatus ? <span className="myret-hint" data-testid="daily-pnl-conclusion"> · {briefStatus}</span> : null}
            </Row>

            {clearedNote && !clearedNote.inRow ? <Row label="计入今日预估">{mm(signed(clearedNote.value))}（净值日 {fmtMD(clearedNote.navDate)}）</Row> : null}
            {ex.estTime && ex.estTime === ex.officialNavDate ? null
              : <Row label="官方净值日期">{ex.officialNavDate ?? <span className="muted">—</span>}</Row>}
            {ex.estTime ? <Row label={meta.echo === 'official' ? '最近确认净值日' : meta.echo === 'estimate' ? '待披露净值日' : '盘中估值时间'}>
              {meta.echo ? ex.estTime : estimateDateTime(ex.estTime) || ex.estTime}
            </Row> : null}
          </div>
        )
      })()}

      {!mutual && err !== null ? <Row label="收益误差（预估 − 官方）"><span className={dirClass(err)}>{mm(signed(err))} 元</span></Row> : null}
      {!mutual && booked !== null ? (
        <Row label={bookedRowLabel(bookedDate)}>
          <span className={dirClass(booked)} data-testid="booked-daily-pnl">{mm(signed(booked))}</span>
          {bookedNavMDs.length > 0 ? `（${bookedNavMDs.join('、')} 官净）` : null}
        </Row>
      ) : null}

      <Row label="持仓金额">{mm(fmtMoney(position.market_val))}</Row>
      <Row label="持仓份额">{fmtMoney(position.shares)}</Row>
      <DetailGroup title="持仓明细">
        <Row label="持有天数">
          {position.holding_days == null ? '—' : <span>{`${position.holding_days_approx ? '约 ' : ''}${position.holding_days} 天`}</span>}
          {position.holding_days != null && position.holding_days_approx
            ? <span className="myret-hint"> · 买卖流水不足以确定起算日，按现有记录估算</span> : null}
        </Row>
        {hasDividend ? <Row label="原始投入">{mm(fmtMoney(position.total_cost))}</Row> : null}
        <Row label={hasDividend ? '每份原始成本' : '成本净值'}>{fmtNav(position.cost)}</Row>
      </DetailGroup>
    </div>
  )
}
