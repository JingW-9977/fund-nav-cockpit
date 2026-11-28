// Funds 页常量集中:排序键、列配置、刷新间隔、区域颜色、风险文案、演示数据查询词。
// 全部从原 Funds.tsx 顶部原样迁来,不改值不改语义。

export const NUM_KEYS = new Set([
  'est_rate', 'market_val', 'pnl_rate', 'weight_pct', 'today_amt', 'daily_pnl_error',
])

// 排序 registry 是表头、桌面菜单、移动端 sheet 的唯一用户可见键表。
// v1.9.42:字段较多时按用户任务分成三组，移动端不再是一条十项的无层级长列表；
// SORT_FIELDS 仍由分组拍平生成，保持 useSort / 表头等消费方只有一个 registry。
export const SORT_GROUPS: ReadonlyArray<{
  key: 'return' | 'holding' | 'fund'
  label: string
  fields: ReadonlyArray<{ key: string; label: string }>
}> = [
  {
    key: 'return', label: '收益', fields: [
      { key: 'est_rate', label: '涨跌幅' },
      { key: 'today_amt', label: '当日收益' },
      { key: 'pnl_rate', label: '持有收益' },
      { key: 'daily_pnl_error', label: '收益误差' },
    ],
  },
  {
    key: 'holding', label: '持仓', fields: [
      { key: 'market_val', label: '持仓金额' },
      { key: 'weight_pct', label: '持仓占比' },
    ],
  },
  {
    key: 'fund', label: '基金信息', fields: [
      { key: 'name', label: '名称' },
    ],
  },
]

export const SORT_FIELDS: { key: string; label: string }[] = SORT_GROUPS.flatMap((group) => group.fields)

export const SORT_LABELS: Record<string, string> = Object.fromEntries(SORT_FIELDS.map((f) => [f.key, f.label]))
export const SORT_KEYS = new Set(SORT_FIELDS.map((f) => f.key))

// v1.6.40 #1:桌面基金数 > 此阈值时默认列表视图(卡片改可选);移动恒默认 list。
// 仅在用户从未手动切过视图(localStorage 无该端存值)时按数量定默认,见 useFundsPreferences。
export const DESKTOP_LIST_THRESHOLD = 12

// v1.6.40 #5:列表/卡片首屏分页 —— 首屏渲染 PAGE_SIZE 行,「加载更多」每次 +PAGE_SIZE。
export const PAGE_SIZE = 20

// v1.6.45:自动刷新间隔不再用户可选(原 REFRESH_OPTS 下拉已删)—— 盘中 5s / 盘后 5m 自动定。
// 5s 与后端 monitor_result 缓存 TTL(5s)+ single-flight 对齐:打满也只是每个 TTL 周期一次真实抓取。
export const REFRESH_TRADING_SEC = 5
export const REFRESH_IDLE_SEC = 300
// v1.8.13:首屏加载失败(valuation 还没拿到过)的重试档 —— 此时 market_times 未知,
// 按 IDLE 300s 睡会让「手机唤醒瞬间网络未就绪」这类瞬时失败空窗 5 分钟。
export const REFRESH_RETRY_SEC = 30
// v1.8.13:回前台(visibilitychange/pageshow)补刷的陈旧阈值 —— 距上次成功加载超过
// 该秒数才立即刷,频繁切标签页不打后端(后端另有 5s TTL + single-flight 兜底)。
// 定 30s 而非 IDLE 300s:回来时若还按停留档判断,盘前留的页在开盘后回来会继续睡满 5 分钟。
export const REFRESH_WAKE_STALE_SEC = 30
// v1.8.13:盘后档按 market_times.next_trading_ts 对齐一发唤醒的 grace(ms)—— 边界后再等
// 一点,容忍前后端时钟小偏差;客户端时钟偏快打早了也无妨:后端仍休市,新 payload 会带
// 指向同一边界的 ts,effect 依 payload 重挂,自愈收敛。
export const REFRESH_BOUNDARY_GRACE_MS = 2000
// v1.8.13:边界「刚过不久」的容忍窗(ms)+ 短重查间隔 —— 后端 monitor_result 有 5s TTL,
// 边界后 2~5s 内拿到的可能还是「边界前算的旧 payload」(status 休市 + ts 已成过去时);
// 客户端时钟偏快几秒同理。此窗内不放弃,3s 后短重查一次;超窗才交还常规 tick。
export const REFRESH_BOUNDARY_STALE_MS = 10_000
export const REFRESH_BOUNDARY_RECHECK_MS = 3000
// v1.9.2 轮询抗卡死:单次加载超时上限(ms)—— 自动 tick / 边界补刷改为「in-flight 就
// 跳过」后,轮询恢复依赖在途请求必然终结;浏览器 fetch 无默认超时,hang 死连接会让
 
// 0.75~2.9s,8s 慢桩实验极值 + 单飞排队)并给弱网传输留余量;到点主动 abort 并显式
// 报「刷新超时」,下一 tick 照常重试。
export const LOAD_TIMEOUT_MS = 20_000

export const PROFIT_DISPLAY_HELP = '切换基金卡片、汇总明细和桌面主数，并影响持有收益排序。首页和手机列表固定显示金额与比例。'

// Demo2：收益与持仓常用列靠前；保留已有勾选集合，列顺序统一按下面的展示顺序。
export const ALL_COL_KEYS = [
  'est_rate', 'today', 'pnl', 'market_val', 'status',
  'est_source', 'confidence', 'est_band', 'tags', 'nav', 'weight', 'total_cost',
] as const
export type ColKey = typeof ALL_COL_KEYS[number]

export const COL_META: Record<ColKey, { label: string; sortKey?: string; cls?: string }> = {
  // —— P1 估值台主信息 ——
  est_rate: { label: '涨跌幅', sortKey: 'est_rate' },
  est_source: { label: '数据来源', cls: 'col-src' },
  // v1.9.40 UI-SEMANTICS:改名点出这是**模型**质量,与「数据披露状态」区分开
  confidence: { label: '模型可信度', cls: 'col-conf' },
  est_band: { label: '误差区间', cls: 'col-band' },
  // —— P2 持仓收益维度 ——
  today: { label: SORT_LABELS.today_amt, sortKey: 'today_amt' },
  pnl: { label: SORT_LABELS.pnl_rate, sortKey: 'pnl_rate' },
  market_val: { label: SORT_LABELS.market_val, sortKey: 'market_val' },
  // —— P3 风险与标签 ——
  status: { label: '状态', cls: 'col-status' },
  tags: { label: '标签', cls: 'col-tags' },
  // —— 明细(默认隐藏)——
  nav: { label: '最新净值' },
  weight: { label: '持仓占比', sortKey: 'weight_pct' },
  total_cost: { label: '持仓成本' },
}

// 自选默认只放行情与估值列：净值日固定跟在涨跌幅下(不再另设「数据日期」列),
// 空出的宽度留给基金名称；诊断信息仍可由显示设置打开。
export const WATCH_DEFAULT_COLS: ColKey[] = ['est_rate', 'est_source', 'nav', 'status']

export const DEFAULT_COLS: ColKey[] = [
  'est_rate', 'today', 'pnl', 'market_val', 'status', 'tags', 'weight',
]

// 持仓类列只对有持仓(含今日已卖虚拟行)的行有值。自选页全是未持仓行、自定义分组当前没有持仓行时
// 整列只剩「—」占位，表格与「显示列」面板一并收起(见 holdingColumnsApplicable)。
export const HOLDING_ONLY_COL_KEYS: ReadonlySet<ColKey> = new Set<ColKey>([
  'today', 'pnl', 'market_val', 'weight', 'total_cost',
])

// 涨跌幅始终显示，读取旧偏好时补齐；设置面板只列可以开关的项目。
export const ESSENTIAL_COL_KEYS: Set<ColKey> = new Set(['est_rate'])

// 常用项直接显示，其余两组放在「更多」内。
export const COL_GROUPS: ReadonlyArray<{
  key: 'common' | 'valuation' | 'holding'
  label: string
  keys: readonly ColKey[]
}> = [
  { key: 'common', label: '常用', keys: ['today', 'pnl', 'market_val', 'weight', 'tags', 'status'] },
  { key: 'valuation', label: '估值诊断', keys: ['est_source', 'confidence', 'est_band'] },
  { key: 'holding', label: '持仓明细', keys: ['nav', 'total_cost'] },
]

// 持仓风险筛选键 → 中文(「筛选(N)」popover 风险组 + 当前筛选指示共用)
// qdii 风险只筛主动管理型海外基金，与普通 QDII 归属和用户自定义标签区分。
export const RISK_LABEL: Record<'low' | 'anomaly' | 'qdii', string> = {
  // v1.9.6 P2-3(拆义):anomaly = 跨日行情波动提示(非模型质量),label 从「异常」改「波动」
  low: '低可信', anomaly: '波动', qdii: '主动QDII风险',
}

// 演示数据:按主题搜索取首条加入(适配数据源,不硬编码代码);覆盖 A股/QDII/行业/商品;
// 含「纳斯达克100」展示 QDII 低可信估值;仅空仓首屏触发,不污染已有用户数据。
export const DEMO_QUERIES = ['沪深300', '纳斯达克100', '中证白酒', '中证医疗', '黄金', '中证红利']
