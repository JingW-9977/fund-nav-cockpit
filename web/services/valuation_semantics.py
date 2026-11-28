"""「模型质量」与「数据披露状态」两维度的服务端投影(v1.9.40 UI-SEMANTICS)。

两义混用的历史现场(修前):

1. `core.valuation.evaluation.classify_confidence` 的判定 #1/#2/#3 —— `est_source`
   缺失或 `est_source == "官方"` 时,返回的 high/low 讲的是**今天官净出没出 / 有没有
   可用估值源**,跟模型准不准无关。可前端拿同一个 `confidence` 画「低可信」徽标,于是
   「官净未披露、只能沿用昨日结算」被显示成「模型很差」。
2. `web.services.daily_pnl_service` 里 `est_status == "echo_official"` 会把
   `pnl_est_confidence` 强制拉到 `high` —— 一只近窗实测误差很大的基金,只要今天走
   echo 回显,模型质量就被「升级」成高。

本模块只做**纯派生**,不改任何既有字段:
- `derive_model_confidence`:把数据生命周期口径的裁决剥掉,只留真模型质量(剥掉的返 None)。
- `derive_data_status`:把两台真实状态机(`estimated_daily_pnl_status` /
  `official_daily_pnl_status` + 休市标)投影成一个显式的数据状态枚举。

旧字段 `confidence` / `confidence_reason` / `pnl_est_confidence` / `pnl_est_reason`
一律保留原值原语义,消费方可按需迁移。
"""

# 数据生命周期口径的 est_source —— 它们对应 classify_confidence 判定 #1/#2/#3,
# 结论讲的是「今天有没有官方数字 / 有没有估值源」,不是模型质量。
_LIFECYCLE_SOURCES = frozenset({"官方"})

# data_status 枚举(顺序即 derive_data_status 的判定优先级)
DATA_STATUS_CLEARED = "cleared_today"          # 今日已清仓虚拟行
DATA_STATUS_CONFIRMED = "confirmed"            # 今日官方净值已确认
DATA_STATUS_ECHO_OFFICIAL = "echo_official"    # 最近确认日官方收益回显(海外隔夜)
DATA_STATUS_PENDING = "pending_disclosure"     # 待披露:留存估值已出、官净未出
DATA_STATUS_LOCKED = "locked"                  # 盘中估值已锁定
DATA_STATUS_LIVE = "live"                      # 本轮实时估值
DATA_STATUS_ESTIMATE = "estimate"              # 债基均值今日估算(无实时行情,v1.12.36)
DATA_STATUS_CLOSED = "closed"                  # 对应市场整日休市
DATA_STATUS_AWAITING = "awaiting_official"     # 官净滞后且估值链也没值
DATA_STATUS_MISSING = "missing"                # 两端都缺

DATA_STATUS_VALUES = frozenset({
    DATA_STATUS_CLEARED, DATA_STATUS_CONFIRMED, DATA_STATUS_ECHO_OFFICIAL,
    DATA_STATUS_PENDING, DATA_STATUS_LOCKED, DATA_STATUS_LIVE, DATA_STATUS_ESTIMATE,
    DATA_STATUS_CLOSED, DATA_STATUS_AWAITING, DATA_STATUS_MISSING,
})


def is_lifecycle_source(est_source) -> bool:
    """展示值是否来自**数据生命周期**兜底而非模型 —— 即 `classify_confidence` 的 #1/#3
    (`est_source` 缺失 / `"官方"` 但今日官净其实没发布)与 #2(官净已发布)。

    这三条给出的 high/low 讲的是「今天官净出没出 / 有没有可用估值源」,不是模型质量;
    模型可信度对这些行**不适用**(N/A),不是「低」。
    """
    src = str(est_source or "").strip()
    return (not src) or src in _LIFECYCLE_SOURCES


def derive_model_confidence(est_source, confidence, confidence_reason):
    """返回 (model_confidence, model_confidence_reason) —— 只保留模型质量裁决。

    剥掉的两类(返 `(None, None)`,前端据此**不画**模型可信度徽标):
    - `est_source` 为空:`classify_confidence` #1「估值源缺失,沿用昨日结算」——
      这是数据缺失,不是模型差。
    - `est_source == "官方"`:#2「官方已公布净值」= high、#3「无可用拟合估值,沿用
      昨日结算净值」= low。两条都是「今天官净出没出」的裁决,展示值根本不是模型算的。

    其余来源(拟合 / 拟合·校准 / 均值 / 持仓穿透)都是真模型
    路径,原样透传 —— 包括 `均值` 的 medium(债券均值兜底本身就是个弱模型)。
    """
    if is_lifecycle_source(est_source):
        return None, None
    return confidence, confidence_reason


def derive_data_status(estimated_status, official_status, market_closed=None):
    """把 estimated/official 两台状态机投影成单一 `data_status`。

    判定按下列**固定优先级**短路,每条都只读既有状态机、不引入新判断:

      1. `estimated_daily_pnl_status == 'cleared_today'`  → cleared_today
      2. `official_daily_pnl_status == 'confirmed_today'` → confirmed(官方最权威)
      3. `estimated_daily_pnl_status == 'echo_official'`  → echo_official
      4. `estimated_daily_pnl_status == 'echo_estimate'`  → pending_disclosure
      5. `estimated_daily_pnl_status == 'locked_intraday'`→ locked
      6. `estimated_daily_pnl_status == 'live_row'`       → live
      7. `estimated_daily_pnl_status == 'mean_estimate'`  → estimate(v1.12.36 债基均值今日估算)
      8. `market_closed_today` 非空                        → closed
      9. `official_daily_pnl_status == 'stale'`           → awaiting_official
     10. 其余                                              → missing

    ★ 本函数只讲「数据到哪一步了」,永远不讲模型准不准 —— 官净未披露落
    `pending_disclosure` / `awaiting_official`,不会连带出任何低可信结论。
    """
    est = estimated_status or ""
    off = official_status or ""
    if est == "cleared_today":
        return DATA_STATUS_CLEARED
    if off == "confirmed_today":
        return DATA_STATUS_CONFIRMED
    if est == "echo_official":
        return DATA_STATUS_ECHO_OFFICIAL
    if est == "echo_estimate":
        return DATA_STATUS_PENDING
    if est == "locked_intraday":
        return DATA_STATUS_LOCKED
    if est == "live_row":
        return DATA_STATUS_LIVE
    if est == "mean_estimate":
        return DATA_STATUS_ESTIMATE
    if market_closed:
        return DATA_STATUS_CLOSED
    if off == "stale":
        return DATA_STATUS_AWAITING
    return DATA_STATUS_MISSING
