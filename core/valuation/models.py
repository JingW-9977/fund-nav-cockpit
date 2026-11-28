"""估值契约(v1.0 重构 M1)。

这两个 dataclass 是估值内核对外的数据形态:
- Candidate:单个候选估值(fit / holding_top10 / 记账台候选;gsz / hybrid 已于 v1.16.0 退役)。
- ValuationResult:`LiveMonitorEngine.estimate_one` 的输出 —— 只含"估值"维度,**不含**
  持仓(shares/cost/market_val/daily_*_pnl)。持仓盈亏由 portfolio 层在外层叠加;
  monitor 再把它显式映射成前端 row dict。
(v1.0 计划中的 Observation 取数契约与 freshness / explanation 字段从未接线,2026-10 删除。)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass
class Candidate:
    """单个候选估值。error_recent 在 M2 误差基建落地后填入(谁近期更准)。"""

    method: str                       # fit / holding_top10 / 记账台候选名
    rate: float | None                # 当日估值涨跌幅 %(None=该候选当前不可用)
    error_recent: float | None = None  # 近窗口实测 MAE(pp);M2 之前为 None
    # v1.3.0:候选 winner 标记。selected 仅一个候选为 True;est_source="官方"/"均值" 时
    # 没有候选被选中,所有 selected=False(用户可见为"无 winner")。
    # (v1.16.0:原 `weight` 字段——混合(hybrid)中选时 gsz / fit 两个分量的权重——随 hybrid 退役删除;
    # 旧 carry / 旧行里带着这个键也无妨,读的时候直接略过。)
    selected: bool = False
    # v1.3.1:同日比较胜率(近 _CANDIDATE_ERROR_RECENT_N 个 comparable 日期里 |diff| 最小的次数比例)。
    # 与 error_recent(纯 MAE)互补:同一 MAE 下胜率高的候选更稳;胜率 high 但 MAE 也高 → 各候选普遍不准。
    # 算法:evaluation.candidate_win_rates(candidate_errors)。样本不足 / 跨候选无 comparable 日期 → None/0。
    win_rate_recent: float | None = None  # 0~1 小数;None = 无可比样本
    sample_n: int = 0                     # 该候选在窗口内 comparable 日期出现的次数


@dataclass
class ValuationResult:
    """估值内核唯一输出契约 —— 只含估值维度,不含持仓。

    字段分三组:
    1) 主结果:est_rate / est_nav / est_source / selected_method
    2) 误差与可信度:est_rate_raw / error_offset / band / confidence / candidates
    3) 透出:fx / region / 锚适配 provenance / actual
    """

    fund_code: str
    name: str
    effective_date: str               # 估值代表的交易日(yyyymmdd)

    # —— 主结果 ——
    est_rate: float                   # 最终估值涨跌幅 %(已减 error_offset)
    est_nav: Decimal | float | None   # 最终估值净值
    est_source: str                   # 现役内部源标签:官方/拟合/持仓穿透/均值 (+(海外))
    # v1.15.2:本轮展示值的展示身份。None = 全局展示策略版本;记账台候选接管展示的轮次 = 那一段的候选身份
    # (``champion_model.display_identity``)。身份跟着值走,展示账本按它记,不从待配对槽推断。
    display_identity: str | None = None
    # v1.15.2「不估」:展示开关设成不估、官方净值还没公布的轮次为 True。下游(今日预估、海外回显、披露预览)
    # 据此不再从盘中快照、待配对槽里取模型值,只回显官方。
    no_estimate: bool = False
    # v1.15.2:记账台候选接管展示的轮次 = 现行算法本轮本来要展示的标签;
    # 其余轮次为 None。
    base_display_source: str | None = None
    selected_method: str = ""         # 对用户措辞:官方已出/模型修正/数据不足

    # —— 误差与可信度 ——
    est_rate_raw: float = 0.0         # 未减 offset 的模型原始输出
    # v1.10.13:`est_rate_raw` **恒为 float**(消费面含 round / Decimal 金额链),但引擎在
    # 训练率非有限时会兜底成 0.0。本标记回答「这个 0.0 是真值还是编出来的」——
    # True 时下游**不得**把它当模型证据用(不写 pending 槽的 rate、不进 intraday 快照的
    # est_rate_raw)。正常路径恒 False。
    est_rate_raw_fallback: bool = False
    # v1.10.17 D 批:展示走官方路径但官方涨幅「可证明非法」(A1 非有限 / A2 与单位净值不自洽
    # 来源冲突)时为 True —— est_rate 只是 0.0 占位,payload 层按拍板 ④ 透 None,不冒充「今日 0.00%」。
    # B1 / B4 有限可疑只隔离学习标签,不置此标记、展示不动。
    official_rate_unusable: bool = False
    error_offset: float = 0.0         # 本次应用的滚动偏移(est_rate_raw - est_rate)
    error_history_n: int = 0          # 已配对的盘后误差样本数
    fit_mae: float | None = None      # 拟合近窗实测 MAE(pp;effective_deviation 真源,v1.9.3 #2)
    # v1.9.27 fit per-fund 幅度校准(白名单基金,est = raw×β)。三者同组:β 为 None = 本轮
    # 未校准(未入白名单 / 开关关 / 样本不足 / β 越界拒绝),此时 mae 必为 None、n 必为 0。
    # ★ fit_amp_mae 与上面 fit_mae **不是同一口径**:前者是校准后前向残差、只统计 β 真正
    #   生效日;后者是未校准 raw 模型的近窗 MAE。fit_amp_mae 为 None(暖机期 n < 门槛)时
    #   下游必须保守沿用 raw fit_mae,不得互相顶替。
    fit_amp_beta: float | None = None
    fit_amp_mae: float | None = None
    fit_amp_n: int = 0
    est_rate_band: float | None = None        # 不确定性半宽(pp)
    est_rate_band_source: str | None = None   # error_history_resid / fit_mae
    est_rate_band_n: int = 0
    est_rate_low: float | None = None
    est_rate_high: float | None = None
    confidence: str = "medium"        # high / medium / low
    confidence_reason: str = ""
    candidates: list[Candidate] = field(default_factory=list)  # M2 起填充

    # —— 透出与解释 ——
    fx_adjustment_pp: float = 0.0     # 已计入 est_rate 的 FX 净 pp
    fx_pair: str | None = None        # USDCNH / HKDCNH / MIXED / None
    region: str = "A"                 # A / HK / US / QDII
    is_today_real: bool = True        # False=官方/均值 echo 昨日结算
    # v1.6.21:海外 anchor 市场今天整日休市(美股 Memorial Day 等)→ 非空=该市场休市,当日收益已归零
    # (is_today_real 同时置 False),值为市场标签("美股"/"港股"/"海外")供前端展示"已休市"chip。
    market_closed_today: str | None = None
    est_time: str | None = None       # 估值数据时间戳:fit anchor 报价时刻(如 "2026-05-25 11:15");官方/均值/anchor 无报价为 None
    anomaly: bool = False
    desc: str = ""                    # 策略描述(= anchor_label 展示名)
    # v1.7.3 自动锚适配契约(provenance 上浮):
    anchor_code: str = ""             # 当前估值锚 qt_code(not_applicable 时前端不展示)
    # 取值真源 = `anchor_adapt.VALID_ANCHOR_SOURCES`。★ 此处**故意不列枚举** —— v1.9.25 前
    # 这里复述过一份、且已经漏了两个值;第二份名单必然漂,要看取值就去那个常量。
    anchor_source: str = ""
    tracking_name: str | None = None  # F10 原始跟踪指数名(仅 f10 路径有)
    adapt_status: str = ""            # 派生产品态(exact/approximate/verifying/low_confidence/unresolved/not_applicable)
    actual: Any = None                # 配套的最新官方净值 record(供前端展示/portfolio 叠加)
