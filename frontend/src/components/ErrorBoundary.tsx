import { Component, Fragment, type ErrorInfo, type ReactNode } from 'react'

interface Props {
  children: ReactNode
  /** 降级提示里的对象名(区分整页还是某个子块崩了)。默认「页面」。 */
  label?: string
}

interface State {
  error: Error | null
  retryKey: number
}

/** React 错误边界:子树渲染期抛错(脏数据 / 意外 null / 组件 bug)时捕获,
 *  展示可重试的降级 UI,避免单个组件把整页打成白屏。
 *  必须是 class —— getDerivedStateFromError / componentDidCatch 无 hooks 等价物。
 *
 *  v1.6.18:全局两层(main.tsx 外壳兜底 + App.tsx 页面内容,后者崩了顶栏仍在)
 *  + 详情抽屉内容(DetailDrawer 的 tab 面板 / 估值解释)各挂一处。
 *  复用 .empty-state 既有空/错误态视觉,不新增 CSS。 */
export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, retryKey: 0 }

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // 项目无远端日志上报基建;开发期至少 console 出来便于定位,不静默吞掉。
    console.error(`[ErrorBoundary]${this.props.label ? ' ' + this.props.label : ''}`, error, info.componentStack)
  }

  private reset = () => this.setState((s) => ({ error: null, retryKey: s.retryKey + 1 }))

  render() {
    const { error, retryKey } = this.state
    if (!error) return <Fragment key={retryKey}>{this.props.children}</Fragment>
    const label = this.props.label ?? '页面'
    return (
      <div className="empty-state" role="alert">
        <div className="empty-icon">⚠️</div>
        <div className="empty-title">{label}加载出错</div>
        <div className="empty-action">
          <button className="btn" onClick={this.reset}>重试</button>
          <button className="btn" onClick={() => window.location.reload()}>刷新页面</button>
        </div>
      </div>
    )
  }
}
