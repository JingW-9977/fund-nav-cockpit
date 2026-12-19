"""估值调参集中定义(v1.0 重构 M1.2,从 core/engine/monitor.py 迁出)。

误差回测 / 滚动偏移 / 不确定性 band / QDII FX 调整 / 置信度阈值的所有数值常量
集中在此。core/engine/monitor.py 以 `from core.valuation.constants import ...` 再导出,
保证历史 `from core.engine.monitor import _BAND_MAX_PP` 等用法(含测试)不变。

名字保留 monitor.py 历史命名(下划线前缀),便于 1:1 迁移、零行为变化。
"""
from core.valuation import registry as _registry

# === 误差回测 + 滚动校准偏移(v0.5.64)===
# 每只基金 cache[code]['error_history'] 最多保留 30 条 (date, est_raw, official, diff, source),
# offset 用其中"近 N 条 diff"的均值。30 条≈6 周交易日,足够吸纳短期波动又不至于过陈旧;
# 近 N=10 条对应≈2 周窗口(定标时参照 v0.5.55 旧 20 期回测窗口的量级;该回测已随 v1.6.18 删除)。
_ERROR_HISTORY_MAX = 30
_ERROR_OFFSET_RECENT_N = 10
# offset 上下限 — 防止历史异常波动产生过校正,把 est_rate 拉到反方向假数字。
# 0.5pp 与 _CONFIDENCE_FIT_MAE_LOW 同阈,意味着"过度修正"会先被 confidence 路径标低置信,
# offset 本身止步,不再继续放大修正幅度。
_ERROR_OFFSET_CLAMP = 0.5
# offset 生效的最少样本数:不到 5 条配对历史,均值不稳定,offset 视为 0 不修正。
# 新部署 / 重校准 / 新建仓的基金会经历几天"无修正"窗口 — 体感与"没数据先不动手"一致。
_ERROR_OFFSET_MIN_SAMPLES = 5

# pending_estimates dict 的 nav_date 槽位上限。每条 monitor 写入一个 nav_date 槽位,
# 容量超过上限时按"v0.5.66 旧物优先 → 同类最早 nav_date 优先"剔除。30 槽 ≈ 6 周交易日,
# 足以覆盖国庆/春节连休 + QDII T+N 延迟 + 后续误差回测窗口;再老的样本即使等到
# official 也已无统计价值。(v0.5.68 W2:20 → 30)
_PENDING_ESTIMATES_MAX = 30

# === per-candidate 误差表(v0.6.1 / M2:误差驱动择源基建)===
# 每只基金 cache[code]['candidate_errors'] = {"fit":[...]}(v1.16.0 前另有 gsz / hybrid 两张,已退役),
# 每条 (date, est, official, diff) 记录"该候选源当时给的 raw 估值 vs 真 official"。与
# error_history 同源同窗口:估值时把候选快照写进 pending_estimates[date]['candidates'],
# 盘后官净公布时随 record_error_history 主配对一起逐候选配对累积。M3 误差驱动择源读近
# _CANDIDATE_ERROR_RECENT_N 条算 per-candidate MAE,谁近期真准选谁;不足
# _CANDIDATE_ERROR_MIN_SAMPLES 条返回 None → 回退现状阶梯。
# 逐候选拆分样本比单一 offset 更慢攒够,min 取 8(plan §三 建议 8~10 的下沿)。
# 滚动上限沿用 _ERROR_HISTORY_MAX(30)。
# v1.15.2:候选名单、公式版本与平手优先级的唯一定义在候选注册表(core/valuation/registry.py),
# 这里的三个名字是它的别名。
_CANDIDATE_METHODS = _registry.base_methods()
_CANDIDATE_ERROR_RECENT_N = 10
_CANDIDATE_ERROR_MIN_SAMPLES = 8

# === v1.9.30:候选公式 / 展示策略双版本轴 ===
# candidate_formula_version 管「raw 候选证据是否仍可比」:公式、FX 合成或会计日拓扑变化时
# bump 对应候选版本,record_candidate_errors 会清该候选的运行时 30 条证据后 forward 重攒。
# 存量无版本行固定归属 rollout 版本；新写 pending 与误差行都显式带版本。
_CANDIDATE_FORMULA_GRANDFATHER_VERSIONS = _registry.base_grandfather_versions()
# 固定保存 v1.9.30 rollout 时的无版本语义，不能做成 current 的动态别名。以后 bump 某候选
# 公式时，遗留无版本 active 行 / pending 槽仍属于这份旧公式，必须清表 / 拒绝入样。
# 同目标净值日候选门与 FX 新鲜度门改变可比样本，候选前向重攒。
_CANDIDATE_FORMULA_VERSIONS = _registry.base_formula_versions()
# v1.16.0:读历史用。gsz / hybrid 已退役(天天基金盘中估值 2026-07 下线),但误差历史里可能还有它们当年
# 中选时留下的行;那些行仍按各自停下时的公式版本认身份,与退役前的判定逐字相同。
_RETIRED_CANDIDATE_METHODS = _registry.retired_methods()
_HISTORY_FORMULA_VERSIONS = _registry.history_formula_versions()

# display_policy_version 管「用户最终看到的展示值」:选择、校准、守门或后处理策略变化
# 时 bump。它只给 diff_display 分段,绝不清 error_history；跨版本展示误差不可直接拼窗。
# 日期、FX 与偏差样本边界变更后，展示误差也重新分段。
_DISPLAY_POLICY_VERSION = "display_policy_v4"
# v1.10.16 C 批:误差驱动择源新增相对陈旧度守门(候选最新有效样本落后可参评基准 >7 天不参评),
# 改变陈旧场景下的 winner / correction / 展示值,属「选择 / 守门策略变化」,current 升 v4;
# 候选公式未变,_CANDIDATE_FORMULA_VERSIONS 不动。v1.10.5 offset 公式变化曾升 v3。
# v1.9.36 因 017730 live holding 分流与 offset 候选门控改变展示数值，current 升 v2。
# v1.9.30 只补元数据、没有改变当时既有 display 数值链；因此此前已经记录了有限
# diff_display、但没有版本字段的行可明确归入 v1。常量固定为 v1（不是“当前版本”
# 的动态别名）：未来 bump v2 后，缺字段存量仍留在 v1 段，不会被误迁到 v2。
_DISPLAY_POLICY_GRANDFATHER_VERSION = "display_policy_v1"
_DISPLAY_POLICY_LEGACY_VERSION = "legacy"
_DISPLAY_POLICY_INVALID_VERSION = "invalid"

# 展示归因是显式四态。老槽无状态且无 display_rate 只能判 legacy_missing,不得事后猜
# 是休市还是漏盖章；market_closed_removed 是 session 语义的摘除,不是壁钟过期。
_DISPLAY_STATUS_RECORDED = "recorded"
_DISPLAY_STATUS_LEGACY_MISSING = "legacy_missing"
_DISPLAY_STATUS_MARKET_CLOSED = "market_closed_removed"
_DISPLAY_STATUS_UNATTRIBUTED = "unattributed"
_DISPLAY_STATUSES = frozenset({
    _DISPLAY_STATUS_RECORDED,
    _DISPLAY_STATUS_LEGACY_MISSING,
    _DISPLAY_STATUS_MARKET_CLOSED,
    _DISPLAY_STATUS_UNATTRIBUTED,
})
# 估值区间审计字段(五元一组):展示时实际给出的 ±band / 下界 / 上界 / 来源 / 样本数,只为事后
# 测覆盖率。monitor 收尾盖章与 display_rate 同一守门整组写入 pending 槽(band 不可用整组 pop,
# 盖章被跳过的轮次不动),record_error_history 仅在 diff_display 有效且整组合法时原样复制进
# error_history 行。不改展示值与任何学习口径,按 v1.9.30「只补元数据」先例不 bump 展示版本;
# display_evidence 行 / 前向归档 / 证据账本 v3 / candidate_errors 一律不带这组字段。
_DISPLAY_BAND_FIELDS = (
    "display_band",
    "display_band_low",
    "display_band_high",
    "display_band_source",
    "display_band_n",
)


def _normalise_display_policy_version(row, *, has_display):
    """Strict cache boundary for the display policy axis.

    Only a genuinely absent field may use the rollout grandfather rule.  An explicit
    blank/non-string value is corrupt input and must never be promoted into the current
    policy segment merely because ``diff_display`` happens to be finite.
    """
    if not isinstance(row, dict):
        return _DISPLAY_POLICY_INVALID_VERSION
    if "display_policy_version" not in row:
        return (
            _DISPLAY_POLICY_GRANDFATHER_VERSION
            if has_display else _DISPLAY_POLICY_LEGACY_VERSION
        )
    value = row.get("display_policy_version")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _DISPLAY_POLICY_INVALID_VERSION


def _normalise_display_status(row, *, has_display):
    """Map persisted attribution to the declared four states, fail-closed on corruption."""
    if has_display:
        return _DISPLAY_STATUS_RECORDED
    if not isinstance(row, dict):
        return _DISPLAY_STATUS_LEGACY_MISSING
    if "display_status" not in row:
        # A display-shaped field that failed finite pairing is a real attempted stamp,
        # not an unknowable legacy omission.
        if any(
            key in row
            for key in (
                "display_rate",
                "est_display",
                "diff_display",
                "display_policy_version",
            )
        ):
            return _DISPLAY_STATUS_UNATTRIBUTED
        return _DISPLAY_STATUS_LEGACY_MISSING
    value = row.get("display_status")
    if value == _DISPLAY_STATUS_RECORDED or value not in _DISPLAY_STATUSES:
        return _DISPLAY_STATUS_UNATTRIBUTED
    return value


_AMP_BETA_MIN_SAMPLES = 5
_AMP_BETA_MIN = 0.5
_AMP_BETA_MAX = 5.0

# === v1.9.36:全局回退 offset 改为同源、严格前向的候选 ======================
# 旧链只要 cache.error_offset 非零就直接减，无法回答「这只基金历史上减 offset 是否真比
# raw 好」。新链按 source 分表，每个目标日只用更早样本计算当时 offset，再在最近 20 个
# 可评分日比较 raw / corrected。20 是独立观察门槛，不足时保持 raw；价值门槛沿用 0A
# 预注册的 8% 或 0.03pp，并额外要求偏差不扩大、P90 不恶化超过 5%、前后半窗均不退化。
_OFFSET_CANDIDATE_MIN_FORWARD_SAMPLES = 20
_OFFSET_CANDIDATE_FORWARD_WINDOW = 20
_OFFSET_CANDIDATE_MIN_RELATIVE_GAIN = 0.08
_OFFSET_CANDIDATE_MIN_ABSOLUTE_GAIN_PP = 0.03
_OFFSET_CANDIDATE_P90_MAX_DEGRADATION = 0.05


_FIT_AMP_RECENT_N = _CANDIDATE_ERROR_RECENT_N          # 10:与 fit_mae 近窗同口径
_FIT_AMP_MIN_SAMPLES = _CANDIDATE_ERROR_MIN_SAMPLES    # 8:与择源资格窗同门槛
_FIT_AMP_BETA_FLOOR = 0.5                              # 下界 clamp(保守缩幅)
_FIT_AMP_BETA_REJECT_AT = 1.0                          # 上界拒绝(>= 即 no-op),不 clamp
# fit_amp_mae / fit_amp_n 的替代门槛:只统计 **β 真正生效** 的前向日期(拒绝日、样本不足日
# 一律不计),最近 _FIT_AMP_RECENT_N 个**原始候选日期**内生效日仍须 ≥ 此值才允许替代 raw
# fit_mae 参与质量判定。否则会出现「β 一次没生效、fit_amp_n 已凑满 8」,验证门槛失去意义。
_FIT_AMP_MAE_MIN_SAMPLES = _CANDIDATE_ERROR_MIN_SAMPLES


_BIAS_CLAMP_BASE = _ERROR_OFFSET_CLAMP   # 0.5,MAE→0 时收敛回旧口径
_BIAS_CLAMP_MAE_SLOPE = 0.3
_BIAS_CLAMP_MAX = 1.5

# === v1.9.6 P2-1 择源打分:滚动前序「校正后 MAE」 ===
# 择源目标须与展示目标一致(展示 est = raw − correction,评分却按 raw MAE 是目标错位:
# bias 稳定的大偏差候选校正后误差极小,仍会输给 raw MAE 略低但没什么可校正的候选)。
# 打分用滚动模拟在线行为:窗口内样本 i 的 correction 只用 i 之前(前序)样本的 bias
# (clamp 同应用侧公式),**不用同窗全体** —— 同窗样本既算 bias 又评自己是泄漏自美化。
# 前 _ROLLING_CORR_MIN_PRIOR 条**仅 warm-up、不计入评分**(codex R3-#1:短窗里 2 条未校正
# raw 占比 25%,计入会让每次择源重付冷启动惩罚,稀释可校正候选优势);评分只在其后窗口,
# 各候选同窗同 warm-up 公平。门槛取 2:资格窗 ≥8,评分窗 ≥6;门槛再大评分窗太短。
_ROLLING_CORR_MIN_PRIOR = 2

# === v1.8.2 影子锚自动晋升门槛(比 v1.8.0 只读建议更严)===
# 自动晋升 = 真写 funds.json 改锚,风险比只读高一档,门槛系统性更严:
#  - 样本:候选与基线各需近窗 ≥ _PROMOTE_MIN_SAMPLES 条实测(复用 _CANDIDATE_ERROR_MIN_SAMPLES=8);
#  - 边际:候选近窗 MAE 须比基线低 ≥ _PROMOTE_MARGIN_PP(0.15pp,严于展示 0.1pp,首批求稳防噪声晋升);
#  - 冷启动:error_history < _PROMOTE_COLDSTART_MIN(5,与 VERIFYING_SAMPLE_FLOOR 同阈)= 估值还没被
#    足够官方净值验证,不晋升;
#  - 报价 stale:候选最新实测样本日比基线最新落后 > _PROMOTE_STALE_MAX_LAG_DAYS 天 = 候选锚近期没报价
#    (停牌/退市),其 MAE 是陈旧样本不可信,不晋升。
# 同指数镜像别名(沪深300 sh000300↔sz399300 等)、manual 用户锚、f10 精确锚、债券锚均不晋升 —— 见
# core/valuation/promotion.py 守门。「只升不降」+ 默认 dry-run + FC_AUTO_PROMOTE_ANCHORS 武装闸见同文件。
_PROMOTE_MIN_SAMPLES = _CANDIDATE_ERROR_MIN_SAMPLES
_PROMOTE_MARGIN_PP = 0.15
_PROMOTE_COLDSTART_MIN = 5
_PROMOTE_STALE_MAX_LAG_DAYS = 7


_SHADOW_ERRORS_FORMULA_VERSION = "shadow_fit_fx_v2"

# === 不确定性 band(v0.5.64 P1-4 → v1.9.3 #4 残差口径)===
# band(估值不确定性半宽)优先用近 _BAND_RECENT_N 条 error_history.diff 的**校正后残差**:
# sqrt(std(diffs)² + (mean(diffs) − applied_correction)²),source="error_history_resid" ——
# 纳入未修完的系统性偏差,反映"展示值 vs 真 official"的实测不确定性(纯 std 对连续同号
# 大 diff 会假精确);样本不足 _BAND_MIN_SAMPLES 条时退到 fit_mae 兜底。
# [_BAND_MIN_PP, _BAND_MAX_PP] 限幅:下限避免 band==0 误导"完全确定",上限避免极端历史
# 异常把 band 拉到主值十倍以上(也跟 _CONFIDENCE_FIT_MAE_LOW 量级一致)。
_BAND_RECENT_N = 10
_BAND_MIN_SAMPLES = 5
_BAND_MIN_PP = 0.05
_BAND_MAX_PP = 1.50


_COLD_START_BAND_INFLATE = 1.5

# === QDII 汇率因子(v0.5.64 P0-1)===
# 外盘指数(usIXIC/usNDX/usINX/usDJI/hkHSI/...)的 change_pct 是外币口径,QDII 基金净值是 CNY
# 口径,当日 FX 变动会让"指数涨 X%"与"基金 NAV 涨 X%"出现持续性偏差(USDCNY 日波动
# 通常 ±0.1~0.3%,极端 ±0.8%)。fit_rate 在 anchor 命中 _ANCHOR_CURRENCY 时叠加对应
# FX pair 的 change_pct。CN-listed ETF(sh513*/sz159*)以 CNY 报价,
# 无需 FX 调整,故此 map 仅包含真正外盘的 qt code:us* → USDCNH(离岸),hk* → HKDCNH。
# 改此 map 时同步检查 fx_rates._FX_PAIRS 覆盖,避免引用未抓取的 pair。
_ANCHOR_CURRENCY = {
    "usIXIC": "USDCNH",
    "usNDX": "USDCNH",
    "usINX": "USDCNH",
    "usDJI": "USDCNH",
    "usXOP": "USDCNH",  # 美元计价的同指数 ETF 代理，仍须叠合格汇率。
    "usIEO": "USDCNH",
    # v1.12.27：海外行业 / 单一市场 / 黄金 QDII 的美元 ETF 代理，同样叠合格汇率。
    "usVGK": "USDCNH", "usKWEB": "USDCNH", "usEWG": "USDCNH", "usEWQ": "USDCNH",
    "usIBB": "USDCNH", "usXBI": "USDCNH", "usRSPH": "USDCNH", "usIXJ": "USDCNH",
    "usXLY": "USDCNH", "usEWU": "USDCNH", "usEEM": "USDCNH", "usRWR": "USDCNH",
    "usREET": "USDCNH", "usINDA": "USDCNH", "usGLD": "USDCNH",
    # v1.12.28：原油 / 全球石油 QDII 的美元 ETF 代理。
    "usDBO": "USDCNH", "usUSL": "USDCNH", "usIXC": "USDCNH",
    "hkHSI": "HKDCNH",
    "hkHSTECH": "HKDCNH",
    "hkHSCEI": "HKDCNH",
    "hkHSF": "HKDCNH",
}
# FX 调整单日上限:单日 fx_change_pct |超过|此值视为接口异常,放弃调整(等价于无 FX 数据)。
# 1.5pp 比 fx_rates._FX_PCT_SANITY_CEILING(5%)更严 —— fx_rates 那层防"数据错乱",
# 这层防"业务异常"(FX 真的有 5% 单日波动时,QDII 估值本身已不可靠,不该叠加放大)。
_FX_CHANGE_PCT_CLAMP = 1.5


_CONFIDENCE_FIT_MAE_LOW = 0.5
