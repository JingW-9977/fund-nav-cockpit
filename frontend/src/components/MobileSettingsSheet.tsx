import { useState } from 'react'
import { PROJECT_ISSUES_URL, PROJECT_REPO_URL } from '../aboutLinks'
import { PROFIT_DISPLAY_HELP } from '../pages/funds/constants'
import { useAuth } from './AuthContext'
import { useTheme, type ThemePref } from '../theme'
import ChangePasswordModal from './ChangePasswordModal'
import Modal from './Modal'
import SecurityModal from './SecurityModal'
import SettingsModal from './SettingsModal'

// 移动端「更多 / 设置」面(底部弹出 sheet — 复用 Modal 在窄屏的 sheet 形态,见 global.css @media)。
// 把主题、数据、安全、帮助与工具栏设置聚到一处,由底栏「更多」唤起；账户身份与登出
// 留在顶部头像菜单。桌面不走这里(底栏 display:none),仍用顶栏 + 工具栏 ⚙。
// v1.6.45:「自动刷新」档位已删 —— 间隔由市场状态自动定(盘中 5s / 盘后 5m)。
const THEMES: { pref: ThemePref; label: string }[] = [
  { pref: 'system', label: '跟随' },
  { pref: 'light', label: '亮' },
  { pref: 'dark', label: '暗' },
]

interface Props {
  mask: boolean
  onToggleMask: () => void
  profitAmt: boolean
  onToggleProfit: () => void
  showCols: boolean          // 仅当移动端字段控制真实生效时才显示;当前 mrow 不消费桌面表格列配置
  onOpenCols: () => void
  onClose: () => void
  /** v1.9.40 UI-RESP:用户自定义分组;手机顶部系统 tab 隐掉后,这里给一份可发现的分组入口。 */
  groups?: string[]
  tab?: string
  onPickGroup?: (g: string) => void
}

export default function MobileSettingsSheet({
  mask, onToggleMask, profitAmt, onToggleProfit, showCols, onOpenCols, onClose,
  groups, tab, onPickGroup,
}: Props) {
  const { pref, setPref } = useTheme()
  const { canWrite } = useAuth()
  const [showData, setShowData] = useState(false)
  const [showPwd, setShowPwd] = useState(false)
  const [showSec, setShowSec] = useState(false)

  return (
    <>
      {/* v1.9.4 M2:删底部「关闭」footer —— 与右上 × 重复(实景截图核实),矮屏还挤掉一行内容 */}
      <Modal title="更多 / 设置" onClose={onClose}>
        {/* v1.9.40 UI-RESP:分组入口 —— 手机顶部隐掉系统 tab 后,分组仍留在列表上方那排,
            这里再给一份「更多」里的可发现入口(原生 button,键盘/触控都可达)。
            无自定义分组时整段不渲染,不给空壳。 */}
        {groups && groups.length > 0 && onPickGroup ? (
          <div className="mset-groups" data-testid="mset-groups">
            <div className="mset-groups-h">我的分组</div>
            <div className="mset-groups-list">
              {groups.map((g) => (
                <button
                  key={g}
                  type="button"
                  className={`mset-group-chip${tab === g ? ' on' : ''}`}
                  aria-pressed={tab === g}
                  onClick={() => { onPickGroup(g); onClose() }}
                >{g}</button>
              ))}
            </div>
          </div>
        ) : null}
        <section className="mset-section" aria-labelledby="mset-display">
          <h4 id="mset-display" className="mset-section-title">显示</h4>
          <div className="mset-row">
            <span>主题</span>
            <div className="seg">
              {THEMES.map((t) => (
                <button key={t.pref} className={pref === t.pref ? 'on' : ''} aria-pressed={pref === t.pref} onClick={() => setPref(t.pref)}>{t.label}</button>
              ))}
            </div>
          </div>
          {/* v1.9.5:状态/装饰 emoji 收口，无 emoji 字体的环境不再出现方框。 */}
          <button className="settings-row" onClick={onToggleMask}>
            <span>金额脱敏</span><span className="settings-act">{mask ? '已隐藏' : '显示中'}</span>
          </button>
          <button className="settings-row" onClick={onToggleProfit}>
            <span>收益显示</span><span className="settings-act">{profitAmt ? '¥ 金额' : '% 百分比'}</span>
          </button>
          <p className="settings-help">{PROFIT_DISPLAY_HELP}</p>
          {showCols ? (
            <button className="settings-row" onClick={() => { onOpenCols(); onClose() }}>
              <span>显示列</span><span className="settings-act">设置…</span>
            </button>
          ) : null}
        </section>
        <section className="mset-section" aria-labelledby="mset-data-account">
          <h4 id="mset-data-account" className="mset-section-title">数据与安全</h4>
          <button className="settings-row" onClick={() => setShowData(true)}>
            <span>数据与备份</span><span className="settings-act">导出 / 备份…</span>
          </button>
          {/* v1.9.4 #3:read_only 隐藏修改密码(后端 403 死路),与桌面 UserMenu 同口径 */}
          {canWrite ? (
            <button className="settings-row" onClick={() => setShowPwd(true)}>
              <span>修改密码</span><span className="settings-act" aria-hidden>›</span>
            </button>
          ) : null}
          <button className="settings-row" onClick={() => setShowSec(true)}>
            <span>安全与日志</span><span className="settings-act" aria-hidden>›</span>
          </button>
        </section>
        <section className="mset-section" aria-labelledby="mset-help">
          <h4 id="mset-help" className="mset-section-title">帮助</h4>
          {/* v1.9.40 UI-COPY:原常驻页脚的「反馈 / GitHub」迁到这里。 */}
          <a className="settings-row" href={PROJECT_ISSUES_URL} target="_blank" rel="noopener noreferrer">
            <span>反馈 / 提问题</span><span className="settings-act" aria-hidden>↗</span>
          </a>
          <a className="settings-row" href={PROJECT_REPO_URL} target="_blank" rel="noopener noreferrer">
            <span>GitHub 项目主页</span><span className="settings-act" aria-hidden>↗</span>
          </a>
        </section>
      </Modal>
      {showData ? <SettingsModal onClose={() => setShowData(false)} /> : null}
      {showPwd ? <ChangePasswordModal onClose={() => setShowPwd(false)} /> : null}
      {showSec ? <SecurityModal onClose={() => setShowSec(false)} /> : null}
    </>
  )
}
