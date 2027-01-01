"""缓存字段集中定义。

所有 cache[code][field] 的字段名 / TTL / 依赖关系都集中在这里声明,
避免散落在 monitor.py / fund_ops.py / config.py 各处的字符串拼写和 TTL 数字
互相错位的历史问题。

历史教训(v0.5.55 之前):
    monitor.py 写盘用 `cache[code]["bond_avg_rate"]` + `["bond_avg_ts"]`,
    config.py CACHE_TTL 又把 TTL 挂在 key="bond_avg" 上,clean_expired_cache
    按 key 拼出 `bond_avg` 与 `bond_avg_ts`,前者根本不存在 → 12h 过期检查
    永远命中"key 不在 entry 里"的早返,bond_avg_rate 永久驻留缓存。

设计:
    1. 字段名 + ts 字段名 + TTL 在此声明,write/read/expire 三方都从这里取;
    2. depends_on 显式声明上下游(strategy → actual / deviation),invalidate
       时按依赖关系级联清理,避免"strategy 重算了但 actual 还是旧策略输出"。
    3. 读侧**结构/类型降级**也收在这里:`entry_of` / `strategy_of` 管容器形状,
       `normalized_date` / `text_field` 管 date / source 这类字符串字段被塞成
       数值或容器(v1.10.13 B 类)。判据是 isinstance 守门,不做数值强转。
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field as _dc_field
from datetime import date as _date

from core.money import same_persisted


@dataclass(frozen=True)
class CacheField:
    """单条缓存字段的定义。

    name:        cache[code][name] 的键名
    ts_field:    时间戳字段名;无 TTL 的长效缓存(如 buy_ljjz_map)填 None
    ttl_seconds: 过期秒数;None 表示不按时间过期(由 invalidate 触发清除)
    depends_on:  上游字段集合;上游被 invalidate 时本字段也被级联清除
    """

    name: str
    ts_field: str | None
    ttl_seconds: int | None
    depends_on: tuple = _dc_field(default_factory=tuple)

    @property
    def has_ttl(self) -> bool:
        return self.ttl_seconds is not None and self.ts_field is not None


# === 字段注册表 ===
# 顺序按 数据流上游 → 下游 排列,便于阅读 cascade 关系。

STRATEGY = CacheField(
    name="strategy",
    ts_field="strategy_ts",
    ttl_seconds=None,  # 长效;由 calibration 显式重算 + invalidate 触发
)

ACTUAL = CacheField(
    name="actual",
    ts_field="actual_ts",
    ttl_seconds=4 * 3600,
    depends_on=(STRATEGY,),
)

DEVIATION = CacheField(
    name="deviation",
    ts_field="deviation_ts",
    ttl_seconds=24 * 3600,
    depends_on=(STRATEGY,),
)

BOND_AVG = CacheField(
    name="bond_avg_rate",  # 历史已用名,不重命名(动到名字会让旧缓存全部失效一次)
    ts_field="bond_avg_ts",
    ttl_seconds=12 * 3600,
)

BUY_LJJZ_MAP = CacheField(
    name="buy_ljjz_map",
    ts_field=None,  # 历史 LJJZ 是事实,永不过期
    ttl_seconds=None,
)

BUY_LJJZ_INFO = CacheField(
    name="buy_ljjz_info",
    ts_field=None,
    ttl_seconds=None,
)

# v1.12.58:持有期官方分红 / 份额折算记录(用户私有，形态见 core/dividend_events.py)。官方事实，不按时间过期;
# 官净日前进时由 web/fund_ops 增量补齐。
DIV_EVENTS = CacheField(
    name="div_events",
    ts_field=None,
    ttl_seconds=None,
)

# v0.5.64 引入,v0.5.71 修 cascade 范围:盘后误差回测 + 滚动校准偏移。
# error_history:每天官方净值公布后,把"白天最后一次估值"与"今日 official rate"
# 配对存档,滚动保留近 30 条。diff 保持 raw 训练口径；v1.9.30 起有限 display pair
# 另带 est_display/diff_display/display_status/display_policy_version，Dashboard 与质量榜
# 只把当前展示策略的 diff_display 当用户精度，缺失不得拿 diff 回填。展示策略变更只分段，
# 不清历史；offset 仍只消费 raw diff。估值区间审计后另有可选五元组 display_band /
# display_band_low / display_band_high / display_band_source / display_band_n：只在
# diff_display 有效且配对槽里整组合法时复制，供 scripts/band_coverage_report.py 测覆盖率；
# 不参与任何学习、择源或展示口径，老行无此组字段。v1.12.43 起三指数 canary 展示日另带
# display_model(候选名 / 公式版本 / 权重 / 训练末日,槽里整组合法才复制);diff 仍是现行 fit。
# 事实数据,不按 TTL 过期。
#
# v0.5.64 旧版 depends_on=(STRATEGY,) — 理由"旧 strategy 算的 est 跟新的不可比"。
# v0.5.71 改回 ()  — 现场教训:用户日常点"重新校准"是同一个 AI 算法重跑,
# 数值波动小,history 是"过去某时刻 est vs official"的真实配对,清掉等于把
# 用户积累的样本归零;5 条 history 激活阈值永远凑不齐 → offset 永远=0、
# QDII T+N 等任何依赖 history 累积的验证窗口永远开不出来。同算法重校准时
# 把 history 当事实保留,反而对 offset 统计更稳。
ERROR_HISTORY = CacheField(
    name="error_history",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# error_offset:近 N 日 diff 均值的兼容诊断缓存。由 error_history 派生(每次 monitor
# 命中"官方公布"分支后顺手重算),clamp 到 [-0.5, 0.5]。v1.9.36 起估值热路径不再
# 直接应用该值：必须按当前 source 严格 walk-forward 比较 raw / corrected，达到 20 个
# 可评分日并通过价值、偏差、P90、前后窗守门后，才把同源 offset 减到展示值。
#
# v0.5.71:去掉对 STRATEGY 的 cascade(理由同 ERROR_HISTORY),保留对 ERROR_HISTORY
# 的派生关系 — history 若因别的路径被清空时,offset 也跟着归零(避免 stale 修正值)。
ERROR_OFFSET = CacheField(
    name="error_offset",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(ERROR_HISTORY,),
)

# pending_estimates:待结算 est_rate 缓存,**按 estimate 所代表的交易日(nav_date)
# 索引**的 dict:{ "20260511": {"rate": ..., "nav_date": "20260511", "source": ...}, ... }。
# 用于"对应交易日的 official 公布"时按 nav_date 精确配对写入 error_history。v1.9.30
# 新槽同时携带 candidate_versions（候选公式失效轴）与 display_policy_version /
# display_status（最终展示盖章归因）。v1.9.36 起 session-closed holding 主选择还带
# terminal_selection；同 target 后续低信息 fit 轮不得覆盖，UI 日期归属链不变。v1.9.43
# 的 holding amp canary 另成组携带 raw_candidate/raw_formula_version/raw_basket_fingerprint
# 与 display_candidate/display_formula_version/display_beta/display_bias_exception_used；
# rate/source 始终是 raw 训练口径，display_rate/display_source 始终是真展示口径，配对后
# 同组白名单字段进入 error_history。v1.12.43 的三指数 canary 展示槽另带 display_model(与
# display_rate 成对盖章,本轮非三指数展示即摘),rate/source/candidates 仍是现行 fit。v1.10.14 另加可选 updated_at（本槽最后一次写入的北京
# 时刻 "YYYY-MM-DD HH:MM"）：纯展示元数据，只供估值列的美股在途分支生成「截至 HH:MM」，
# 不进配对/证据契约（record_* 均按白名单另建 record dict），老槽无此键向后兼容。
# 估值区间审计另加可选五元组 display_band / display_band_low / display_band_high /
# display_band_source / display_band_n：收尾展示盖章与 display_rate 同一守门整组写入
# （本轮最终 band 与上下界，含 carry 回放值），band 不可用整组 pop，休市摘章一并摘除；
# 只在 diff_display 有效且整组合法时随配对复制进 error_history，不进 display_evidence /
# 证据账本 / candidate_errors，也不参与 _slot_content_unchanged 的内容比较。
# 海外分场累计版再加可选槽级键 sessions / sessions_version / nav_day_mode / session_family
# （真外盘 us 锚的隔夜基金才有）：sessions 按美东 session 日索引每场一条记录（raw_rate /
# raw_source / raw_method / formula_version / anchor / fx_pair / fx_pp / quote_as_of / phase /
# updated_at / compoundable，收尾盖章再补 display_*），契约与降级见
# core/valuation/overseas_sessions.py；顶层 rate/source 仍是最后一场的兼容语义。多场目标
# 官净落账时四张误差表一条不写，只留 entry 级 multi_session_diag（有界诊断）。
# 不带 TTL —— 由 _record_error_history 在配对成功后 pop 对应槽位,容量上限由写入侧限幅。
# v0.5.64 codex P2(三轮):旧版是单槽 last_est,T+1 估值会 overwrite T 估值,导致
# QDII 等 T+N 延迟基金等到 T 的 official 公布时配对不上而永久丢样本 → 多槽改造。
# v1.12.7 起不再迁移旧单槽 last_est,残留键原样忽略。
#
# v0.5.71 改 depends_on (STRATEGY,) → ():跨校准的 pending est 仍然是当时的"真实
# 预测值",跟未来的 official 配对是正确的样本(理由同 ERROR_HISTORY)。QDII T+N
# 场景下,中间任何一次校准都不能让 pending dict 蒸发,否则 history 永远开不出来。
PENDING_ESTIMATES = CacheField(
    name="pending_estimates",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# candidate_errors:per-candidate 误差表,v0.6.1 / M2 误差驱动择源基建。
# {"fit":[{date,est,official,diff,formula_version}], ...}(v1.16.0 起基础候选只写 fit;gsz / hybrid 已退役,
# 盘上旧表原样留着、不再读写)。估值时把候选快照写进
# pending_estimates[date]['candidates'],盘后官净公布时随 record_error_history 主配对一起
# 逐候选累积。事实数据,不按 TTL 过期。
# depends_on=() 与 ERROR_HISTORY 完全同口径:**等价**重校准(同 estimator 重跑)保留 ——
# 候选当时的真实预测 vs 未来 official 配对是有效样本,不该清零;但 fit 候选是
# estimator/FX/会计日公式产物。v1.9.30 起每个候选有独立 formula_version：选择前发现
# active 分支显式异版本就只清该分支，存量无版本行一次归入 v1.9.30 固定 grandfather
# 版本（不会跟 future current 漂移）；旧 pending 的异版本快照不得写进当前证据。运行时表
# 仍保留 30 条，不为离线重放扩容。
CANDIDATE_ERRORS = CacheField(
    name="candidate_errors",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# v1.8.0:shadow_errors —— 影子锚锦标赛 per-候选锚误差表,{qt_code: [{date,est,official,diff}], ...}。
# 估值时把每个候选锚(同次 smartbox 响应顺手收的近义指数)的 would-be fit 涨幅快照进
# pending_estimates[date]['shadow'],盘后官净公布时随 record_error_history 主配对一起逐候选锚累积
# (与 candidate_errors 完全同结构,只是 key 是 qt_code 而非候选名)。**只读证据**——
# 供「值得切到 X」从 v1.7.9「F10 解析不同就建议」升级为「影子 MAE 实证更低才建议」。
# depends_on=() 同 candidate_errors;换锚时与 candidate_errors 一道显式 invalidate(候选集随锚变)。
SHADOW_ERRORS = CacheField(
    name="shadow_errors",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# model_shadow_errors:非锚模型影子候选误差表,{model: [{date,est,official,diff,formula_version,...}]}。
# 与 shadow_errors 的区别:这里的 key 不是 qt_code,不能被影子锚晋升/健康建议消费。首个模型为
# holding_top10(公开持仓穿透),其样本与 anchor 无关,故 depends_on=() 且刻意不进 _override_anchor 换锚清表名单。
# 失效轴 = formula_version + basket_fingerprint(披露代码/权重):变化时只清对应 model 分支，
# 避免误清其它模型或基础候选。新样本另存 fresh_quote_coverage_ratio/quote_refresh_oldest_ts；
# 主选择与质量榜拒绝 fresh coverage <60%，本接线前已存在且缺该字段的 v2 样本一次 grandfather。
# 2026-10 起另有只观察的运行时影子(docs/LOGIC.md §十.6.4,不进择源 / 证据账本 / T20):
# anchor_iopv(公式 anchor_iopv_ref_nav_v1,境内 ETF 锚 IOPV 收盘截面;行另带 iopv / ref_nav /
# premium_pct / premium_basis / anchor / quote_date / quote_time / ref_check / captured_at,且绑定当前 strategy.anchor:
# 快照锚不符即拒收、其他锚旧行写入时丢弃 —— 换锚路径不清本表);
# holding_top10_v2(公式 holding_top10_v2_shadow_v1,休市腿 0 收益 / 日韩 FX 中性 / 离群守卫;行另带
# target_nav_date / holiday_zero_markets / fx_neutral_markets,且绑定 v2 自己的当前篮子指纹:
# 指纹不符的快照拒收、旧指纹行写入时丢弃)。
MODEL_SHADOW_ERRORS = CacheField(
    name="model_shadow_errors",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# v1.8.14 M3-4:model_shadow_diag —— 持仓穿透影子「最后一次尝试」的诊断面(覆盖写,非样本),
# {model: {date, eligible, formula_version, basket_nav_date, mixed_nowcast_rate,
#  accounting_nav_dates, basket_fingerprint,
#  last_basket_fingerprint, quote_coverage_ratio,
#  fresh_quote_coverage_ratio, quote_refresh_oldest_ts, nav_covered_pct, disclosed_nav_pct,
#  diagnostics[], missing{reason: count}}}。供质量榜 / 运维回答「为什么没攒到样本」
# (mixed_nav_dates / coverage 不足 / missing_fx / 报价预算……)。mixed_nowcast_rate 只是
# 无唯一会计日时的观察值，绝不进入 pending/error/main selection。与 model_shadow_errors 同理
# depends_on=() 且不进换锚清表名单 —— 诊断与 anchor 无关。v1.9.43 起 017730 还可带
# amp_canary 诊断：raw/corrected fit 与 amp 的 MAE/bias/P90/max、各闸 stricter-baseline kind、
# 前后窗与两条序列的 Wilson 胜率；仅作覆盖诊断，不是另一份训练真源。
# 2026-10 起按 model 子键合并写(只替换本 model 子键)。anchor_iopv 子键是 IOPV 影子的状态机:
# {anchor, ref_date, intraday_ref_nav, last_capture:{target, status}},只在状态变化时写;
# holding_top10_v2 子键与 raw 同形,另带 target_nav_date / holiday_zero_markets / fx_neutral_markets,
# 维护自己的 last_basket_fingerprint(换仓只清 v2)。
MODEL_SHADOW_DIAG = CacheField(
    name="model_shadow_diag",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# v1.5.0:intraday_pnl_snapshot —— 当日盘中最后一次 is_today_real==True 时的估值快照,
# 用于"官方公布后仍能看到盘中预估收益,不被 echo / official fallback 覆盖"。
# {"date": "20260526", "est_rate": 0.48, "est_nav": "1.508", "est_source": "实时拟合(海外)",
#  "est_time": "2026-05-26 15:00:00", "daily_est_pnl": "72.4"}。
# v1.10.13 追加两个**可选**键:est_rate_raw(未减 offset / 未乘 β 的 raw 训练口径)与
#  method(est_source 归一后的候选名)。est_rate 是展示值,est_rate_raw 是训练口径。
#  两键只在可用时才写(raw 非有限 / source 映射不到 method 就不写):缺键 = 存量旧快照。
#  若来源是持仓穿透，
#  额外存 formula_version + basket_fingerprint；读取时同时核对当前公式、披露指纹与两个运行时
#  开关与 runtime code 白名单，防多用户旧快照、已退场基金或升级前旧公式回显。
#  intraday_carry 还绑定 display_policy_version；展示策略升版后拒绝旧的非零 offset，
#  仅允许零 offset 冻结值过渡一天，以保持既有 UI 日期归属。
# v1.15.2 曾追加两个可选键 guard_source / guard_method,专供盘后失真守门认来源;守门依赖盘中估值 GSZ 做
#  交叉候选,v1.16.0 随 GSZ 清理删除,这两个键不再写(旧快照里带着也无妨,没有消费方)。
#  method 仍按 est_source 取(候选标签映射不到就不写)——下游的持仓穿透校验要求 method 与标签一致。
# 写时机:run_monitor 末尾,对每只 is_today_real==True 的 row 覆盖写;is_today_real=False 时
# 保留上一次 True 的快照(让"今日已结束盘中估值"的 frozen 视图能跨过 official 转换点)。
# 新交易日首次 monitor 跑到时 date 不匹配 → 自然被新一日的 True 写覆盖。
# 不带 TTL —— 由 date 字段做"日"边界;errord_history 同步累积不影响 snapshot 读路径。
INTRADAY_PNL_SNAPSHOT = CacheField(
    name="intraday_pnl_snapshot",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)

# v1.12.43:convertible_mix —— 可转债三指数展示 canary 的权重记录(只在 canary 名单基金且逐基金开关
# 打开时由 monitor 后台任务写入),{formula_version, weights{convertible,equity,bond}, history_end,
# samples, computed_at}。history_end = 训练用到的最新官净日,只服务它之后的下一个 A 股交易日;
# 官净前进而记录未跟上即失效(热路径退回现行 fit,后台重算)。派生数据、全局共享(非用户私有),
# 有效性由 history_end 与官净日比对决定,故无 TTL;权重与锚无关,不进换锚清表名单。
CONVERTIBLE_MIX = CacheField(
    name="convertible_mix",
    ts_field=None,
    ttl_seconds=None,
    depends_on=(),
)


ALL_FIELDS: tuple[CacheField, ...] = (
    STRATEGY, ACTUAL, DEVIATION, BOND_AVG, BUY_LJJZ_MAP, BUY_LJJZ_INFO, DIV_EVENTS,
    ERROR_HISTORY, ERROR_OFFSET, PENDING_ESTIMATES, CANDIDATE_ERRORS, SHADOW_ERRORS,
    MODEL_SHADOW_ERRORS, MODEL_SHADOW_DIAG, INTRADAY_PNL_SNAPSHOT, CONVERTIBLE_MIX,
)


# ── 损坏容忍读取(v1.9.23 codex R27-P2#1)────────────────────────────────────
# quant_engine_cache.json 是**可重建的派生数据**,但它同样会被手改 / 半截写坏。
# d4262c0 已在 `_init_strategies` 里把「entry 非 dict」重建成空槽,却漏了同一个
# entry 里的 `strategy` 字段 —— 实测 `{"000001": {"strategy": "junk"}}` 会在
# `_init_strategies` 显式 override 分支与 `run_monitor` 的 bond_codes 推导两处
# 抛 `AttributeError: 'str' object has no attribute 'get'`,两处都不在 try 里,
# 整个 monitor 500 → `/api/dashboard` 挂。同类判据此前散在 9 个消费点、各写各的
# (`.get(code, {})` / `.get(code) or {}` / `or {}` / `isinstance` 各一套),
# 收口到这里两个函数:**结构不合法一律按缺失降级**,读侧永不抛。
#
# 只做「读」的降级,不写盘 —— 自愈由 `_init_strategies` 负责(它是 strategy 的
# 唯一写入者,把坏值 pop 掉后按正常冷启动路径重解析并落盘)。
def entry_of(cache, code) -> dict:
    """取某只基金的 cache entry;cache 或 entry 结构不合法一律返回空 dict。"""
    # load_cache_readonly 返回 MappingProxyType；只读包装同样是合法缓存。
    if not isinstance(cache, Mapping):
        return {}
    entry = cache.get(code)
    return entry if isinstance(entry, dict) else {}


def normalized_date(value) -> str | None:
    """脏 cache 的**日期字段**守门:合法 → `YYYY-MM-DD`,其余一律 `None`。

    v1.10.13(B 类「字段类型错」收口)。与 v1.9.26 的数值溢出正交 —— 那类是数值字段
    被塞超大整数,这类是**字符串字段被塞成数值或容器**,普通值 `1` 就能触发:

        error_history[].date = 1            → 与 "2026-09-08" 同列排序即 TypeError
        candidate_errors[].date = {"a": 1}  → 当 dict key 用即 unhashable TypeError

    所以判据是 `isinstance` 守门,**不是数值强转**:

    - **只认 `str`**。int / float / dict / list / None 一律 `None`(「无效日期」),
      绝不 `str(value)` 兜底 —— 那会把 `{'a': 1}` 变成一个能排序、能当 key 的伪日期,
      崩溃是没了,伪配对日却留下了。
    - str 内提取数字,**恰好 8 位**才继续(`"2026-09-08"` / `"20260908"` 同归一);
      位数不对 → `None`。
    - 再过一遍真实日历(`20261345` 不是日期)。同 `core.valuation.holding_candidate`
      的 `_compact_date` 口径,全库一个写法。

    归一化顺带修掉**字典序错位**:`"20260901"` 与 `"2026-09-08"` 直接比较时
    `-`(0x2D) < `0`(0x30),紧凑串会被排成「更新」;归一后两者同格式,时间序 == 字典序。

    调用方按各自既有语义消费 `None`:「跳过该行」(配对 / 前缀学习)或
    「排到序首、视同很久以前」(近窗展示统计)。
    """
    if not isinstance(value, str):
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) != 8:
        return None
    iso = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    try:
        _date.fromisoformat(iso)
    except ValueError:
        return None
    return iso


def text_field(value) -> str:
    """脏 cache 的**文本字段**守门:非空 `str` 原样返回,其余(含 dict / list / 数值 /
    None / 空串)→ `""`。

    v1.10.13:`error_history[].source` 被塞成 dict 时 `source_dist[src] = ...` 直接
    `unhashable type: 'dict'`;`est_source` 被塞成数值时 `est_source.startswith(...)`
    直接 AttributeError。返回 `""` 与各调用点既有的「缺来源」分支(`or "未知"` /
    `if not est_source`)天然对接,不新增语义。

    **不做 strip / 不做归一**:来源标签是展示原文,同时兼作 `source_dist` 的键与
    `startswith` 判据,任何改写都会移动既有统计口径。
    """
    return value if isinstance(value, str) and value else ""


def strategy_of(cache, code) -> dict:
    """取某只基金的 strategy;cache / entry / strategy 任一不合法都返回空 dict。

    返回空 dict 而非 None:全部 9 个消费点原本就写成 `... or {}` / `.get(..., {})`
    再 `.get("algo_id")`,给空 dict 让它们的下游取值语义**逐字不变**(缺 strategy
    与 strategy 损坏都退化成「没有策略」,估值侧走 `_no_strategy_fallback` 回显官方涨幅,
    金额/份额照常进 results —— 绝不因为没策略就把基金从 results 里丢掉)。
    """
    strat = entry_of(cache, code).get(STRATEGY.name)
    return strat if isinstance(strat, dict) else {}


def official_writer_owns_actual() -> bool:
    """写权模式(`FC_OFFICIAL_STREAM=1`,见 `core.engine.official_mode`)下官方净值由官净流唯一负责:
    它是上游公布的事实,与锚无关,不按有效期过期、不随换锚级联清除;只由官净流写回更新的官净时替换。
    周期在这种模式下不再取官净,一旦被清就没有别人补回,基金会从结果里消失、悄悄少算钱。
    延迟导入:本模块位于引擎包之下层,导入期不能反向依赖 `core.engine`。"""
    from core.engine import official_mode
    return official_mode.write_mode()


def field_expired(entry: dict, field: CacheField, now: float) -> bool:
    """判断 entry[field] 是否过期。无 TTL 字段恒返回 False。

    注意:ts=0 (含字段缺失) 不算过期,只有 ts 存在且超时才算。
    写权模式下官方净值不按有效期过期(`official_writer_owns_actual`)。
    """
    if not field.has_ttl:
        return False
    if field is ACTUAL and official_writer_owns_actual():
        return False
    ts = entry.get(field.ts_field, 0) or 0
    if not ts:
        return False
    assert field.ttl_seconds is not None  # has_ttl 已保证
    return now - ts > field.ttl_seconds


def invalidate(entry: dict, field: CacheField) -> None:
    """清除 entry[field](含 ts),并级联清除所有 depends_on 包含 field 的下游字段。

    写权模式下官方净值不随上游(strategy)级联清除(`official_writer_owns_actual`);直接点名清它仍照办。"""
    entry.pop(field.name, None)
    if field.ts_field:
        entry.pop(field.ts_field, None)
    for downstream in ALL_FIELDS:
        if field in downstream.depends_on:
            if downstream is ACTUAL and official_writer_owns_actual():
                continue
            invalidate(entry, downstream)


def invalidate_dependents(entry: dict, field: CacheField) -> None:
    """只清下游(及下游的下游),保留 field 本身。

    calibration 写入新 strategy 时使用:strategy 本身要保留(刚算出的新值),
    但 actual / deviation 是用旧 strategy 算的输出,必须一起作废。
    """
    for downstream in ALL_FIELDS:
        if field in downstream.depends_on:
            if downstream is ACTUAL and official_writer_owns_actual():
                continue
            invalidate(entry, downstream)


# v1.12.23 D17:TTL 字段的值没变时，时间戳每过「TTL 的 1/8」才刷新一次(actual 4 h → 30 min)。
# 每轮都刷新会让值没变的分片也整片重写(10-13 收盘后实测 40 s 内 451 片改写 423 片);留 7/8 的余量，
# 读盘 TTL 清理不会提前丢掉仍有效的值。
TS_REFRESH_DIVISOR = 8


def ts_refresh_due(ts, now: float, f: CacheField) -> bool:
    """值没变时，`f` 的时间戳是否已到刷新间隔;缺失、非数值、非有限或晚于 now 都按到期处理。"""
    if not f.has_ttl or isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return True
    try:
        age = now - ts
    except OverflowError:
        return True
    if not math.isfinite(age) or age < 0:
        return True
    return age >= f.ttl_seconds / TS_REFRESH_DIVISOR


def put_ttl_value(entry: dict, f: CacheField, value, now: float) -> bool:
    """写入 TTL 字段并按需刷新时间戳，返回是否刷新了时间戳。

    值按落盘口径与原值相同、且时间戳未到刷新间隔 → 只换值(内存类型可以不同，落盘内容不变)、
    沿用原时间戳;否则值与时间戳一起写。"""
    unchanged = f.name in entry and same_persisted(entry[f.name], value)
    entry[f.name] = value
    if unchanged and not ts_refresh_due(entry.get(f.ts_field), now, f):
        return False
    entry[f.ts_field] = now
    return True


def clean_expired_entry(entry: dict, now: float) -> None:
    """对单只基金的 entry 做 in-place 过期清理。"""
    for f in ALL_FIELDS:
        if field_expired(entry, f, now):
            if f is ACTUAL and isinstance(actual := entry.get("actual"), Mapping) and actual.get("date"):
                # 只给日期守卫保留依据；不能当作有效净值展示、续期或结算。
                entry["expired_actual"] = {"date": actual["date"], "nav": actual.get("nav")}
            entry.pop(f.name, None)
            if f.ts_field:
                entry.pop(f.ts_field, None)
