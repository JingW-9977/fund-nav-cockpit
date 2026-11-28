import { useEffect, useId, useRef, useState } from 'react'
import { ApiError, api } from '../api/client'
import Modal from './Modal'
import { redirectToLogin, rememberLoginReason } from '../api/sessionLifecycle'

// 修改密码弹窗:桌面 UserMenu 与移动设置面(MobileSettingsSheet)共用(v1.6.41)。
// 前端校验只做即时反馈,文案与后端 web/auth.py change_user_password 对齐
// (新密码 ≥8 位、不得与原密码相同);后端仍是权威闸,服务端 400 detail 原样展示
// (「原密码错误」/ 限速 429 等)。
// 成功后后端已作废该用户全部 session + 删双 cookie(全端强制重登),这里展示提示
// 1.5s 后整页跳 /login?reason=password_changed(登录页按白名单显示绿色语境提示,
// v1.6.42,见 web/static/login-error.js);期间 busy 锁住关闭入口,
// 防止用户在「已改密但还没跳走」的窗口里继续操作页面(下一个请求必然 401)。
export default function ChangePasswordModal({ onClose }: { onClose: () => void }) {
  const uid = useId()
  const [oldPwd, setOldPwd] = useState('')
  const [newPwd, setNewPwd] = useState('')
  const [confirmPwd, setConfirmPwd] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [done, setDone] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // 跳转定时器随组件卸载清理(vitest 下防 cleanup 后才触发 jsdom 不支持的 navigation)
  const redirectTimer = useRef<number | null>(null)
  useEffect(() => () => {
    if (redirectTimer.current != null) window.clearTimeout(redirectTimer.current)
  }, [])

  const submit = async () => {
    if (submitting || done) return
    if (!oldPwd) { setError('请输入原密码'); return }
    if (newPwd.length < 8) { setError('新密码至少8位'); return }
    if (newPwd === oldPwd) { setError('新密码不能与原密码相同'); return }
    if (confirmPwd !== newPwd) { setError('两次输入的新密码不一致'); return }
    setSubmitting(true)
    setError(null)
    try {
      await api.post('/api/auth/change-password', { old_password: oldPwd, new_password: newPwd })
      rememberLoginReason('password_changed')
      setDone(true)
      redirectTimer.current = window.setTimeout(() => { redirectToLogin('password_changed') }, 1500)
    } catch (e) {
      // 401:client 已整页跳登录,这里不再覆盖文案
      if (!(e instanceof ApiError && e.status === 401)) {
        setError(e instanceof Error ? e.message : '修改失败,请稍后重试')
      }
      setSubmitting(false)
    }
  }

  const busy = submitting || done
  return (
    <Modal
      title="修改密码"
      onClose={onClose}
      busy={busy}
      onSubmit={() => void submit()}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>取消</button>
          <button type="submit" className="btn btn-primary" onClick={(e) => { e.preventDefault(); void submit() }} disabled={busy}>
            {done ? '已修改' : submitting ? '提交中…' : '确认修改'}
          </button>
        </>
      }
    >
      <div className="form-row">
        <label className="form-label" htmlFor={`${uid}-old`}>原密码</label>
        <input
          id={`${uid}-old`} className="input" type="password" value={oldPwd}
          onChange={(e) => setOldPwd(e.target.value)} placeholder="当前登录密码"
          autoComplete="current-password" maxLength={128} autoFocus disabled={busy}
        />
      </div>
      <div className="form-row">
        <label className="form-label" htmlFor={`${uid}-new`}>新密码</label>
        <input
          id={`${uid}-new`} className="input" type="password" value={newPwd}
          onChange={(e) => setNewPwd(e.target.value)} placeholder="至少 8 位"
          autoComplete="new-password" maxLength={128} disabled={busy}
        />
      </div>
      <div className="form-row">
        <label className="form-label" htmlFor={`${uid}-confirm`}>确认新密码</label>
        <input
          id={`${uid}-confirm`} className="input" type="password" value={confirmPwd}
          onChange={(e) => setConfirmPwd(e.target.value)} placeholder="再输入一遍新密码"
          autoComplete="new-password" maxLength={128} disabled={busy}
        />
      </div>
      {error ? <div className="form-error">{error}</div> : null}
      {done ? <div className="form-hint down">密码已修改,所有设备已退出登录,正在跳转登录页…</div> : null}
    </Modal>
  )
}
