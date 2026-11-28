'v1.7.3 自动锚适配契约:anchor provenance → 产品态 adapt_status 派生(纯函数)。'
from __future__ import annotations

# ── anchor_source 取值(strategy 生成时打标的「锚来历」事实)──────────────
SOURCE_MANUAL = "manual"      # 用户手填 anchor —— 最高优先级,精确
SOURCE_F10 = "f10"            # F10 跟踪标的自动解析 —— 精确
SOURCE_F10_BENCHMARK = "f10_benchmark"  # F10 业绩比较基准提取主指数(主动基金常宽基)—— 自动近似
SOURCE_KEYWORD = "keyword"    # 名称关键字命中具体类(转债/sector/海外/商品)—— 自动近似
SOURCE_DEFAULT = "default"    # 沪深300 纯兜底 —— 未识别·临时锚
SOURCE_NONE = "none"          # 无需指数适配(BOND/货币/现金)
SOURCE_SHADOW_PROMOTED = "shadow_promoted"  # 影子锚锦标赛晋升(= promotion.PROMOTED_SOURCE)

# 全部合法取值(**单一真源**)。`promotion.PROMOTED_SOURCE` 是同一字面量,测试锁住两者相等。
VALID_ANCHOR_SOURCES = frozenset({
    SOURCE_MANUAL, SOURCE_F10, SOURCE_F10_BENCHMARK,
    SOURCE_KEYWORD, SOURCE_DEFAULT, SOURCE_NONE, SOURCE_SHADOW_PROMOTED,
})


def is_absent_anchor_source(value) -> bool:
    """该 strategy 是否**真的没有** anchor_source(= 升级前落盘的老条目,legacy backfill 该接手)。

    ★ v1.9.25 codex round-11 P2:判据必须是「缺键 / None / 空串」,**不能用泛化 truthiness**。
    `not value` 会把 `False` / `0` / `0.0` / `[]` / `{}` 一起当成缺字段,而 quant_engine_cache
    可手改 —— 实测这五种值都会被 backfill 补成 `manual`(最高优先级、精确),等于给篡改过的
    strategy 发权威身份。falsy ≠ 缺失,这一课在 resolver 侧刚踩过一次。
    """
    return value is None or value == ""


def is_valid_anchor_source(value) -> bool:
    """`value` 是否合法 anchor_source。非字符串一律 False(可手改 JSON,脏类型直达 consumer)。

    有值但不在表内 = 被改过。**修此守门前**的实际后果(v1.9.25 之前,留作动机):
    `infer_anchor_source` 会把它原样回带 → `derive_adapt_status` 落 exact(挡住影子晋升);
    非空 dict 还会在 `promotion` 的集合成员判断里抛 `TypeError: unhashable type`。
    现在三处都已按本函数收口:`infer_anchor_source` 过白名单、`monitor._sanitize_existing_strategy`
    就地按事实反推、`promotion.evaluate_promotion` 入口总守门。
    """
    return isinstance(value, str) and value in VALID_ANCHOR_SOURCES

# ── adapt_status 取值(派生给前端的产品态)─────────────────────────────
STATUS_NOT_APPLICABLE = "not_applicable"   # 无需适配(债/货)
STATUS_UNRESOLVED = "unresolved"           # 未识别·临时锚(沪深300兜底)
STATUS_LOW_CONFIDENCE = "low_confidence"   # 低可信待观察(实测质量驱动)
STATUS_VERIFYING = "verifying"             # 样本验证中(识别了但样本没攒够)
STATUS_APPROXIMATE = "approximate"         # 自动近似(关键字)
STATUS_EXACT = "exact"                     # 精确匹配(manual/f10)

# error_history_n 低于此值 = 样本验证中:与现有 offset 激活线 / 当日盈亏 medium 同阈(均为 5),
# 语义一致 —— 误差样本不足 5 条时校正未激活,锚对不对也还没被实测检验过。
VERIFYING_SAMPLE_FLOOR = 5


def derive_adapt_status(anchor_source, confidence, error_history_n):
    'anchor_source + 实测质量 → 6 态 adapt_status(自上而下命中即取)。'
    if anchor_source == SOURCE_NONE:
        return STATUS_NOT_APPLICABLE
    if anchor_source == SOURCE_DEFAULT:
        return STATUS_UNRESOLVED
    if confidence == "low":
        return STATUS_LOW_CONFIDENCE
    if (error_history_n or 0) < VERIFYING_SAMPLE_FLOOR:
        return STATUS_VERIFYING
    if anchor_source in (SOURCE_KEYWORD, SOURCE_F10_BENCHMARK):
        return STATUS_APPROXIMATE
    return STATUS_EXACT


def infer_anchor_source(strategy):
    """存量 strategy(升级前落盘的老 cache,无 anchor_source 字段)best-effort 反推来源。

    新 strategy 生成时已打 anchor_source(见 monitor 各生成点 + _init_strategies 迁移);
    本函数仅兜底极少数仍缺标的老条目。已带 anchor_source 直接返回。反推:
      - BOND / anchor=='NONE'             → none
      - legacy sh000300 + BASIC + desc 含「转债」 → keyword(旧转债近似锚兼容)
      - sh000300 + BASIC(其它)            → default(纯兜底)
      - 其它任意锚                         → keyword(保守:存量无法区分 manual/f10/sector,
                                             统一近似;带真标签的下一轮解析会覆盖成 exact)
    """
    if not isinstance(strategy, dict):
        return SOURCE_DEFAULT
    src = strategy.get("anchor_source")
    # ★ v1.9.25 codex round-11 P2:原写法 `if src: return src` 会把**任何 truthy 值**原样回带 ——
    # quant_engine_cache 可手改,一个非法串就此被 `derive_adapt_status` 判成 exact(挡住影子晋升),
    # 非空 dict 还能在 promotion 里抛 TypeError。改成过白名单:非法值一律当「没记录」走下面的
    # 事实反推(只会给 none/keyword/default,给不出 manual/f10 这类权威档)。
    if is_valid_anchor_source(src):
        return src
    algo = strategy.get("algo_id")
    anchor = strategy.get("anchor") or ""
    if algo == "BOND" or anchor == "NONE":
        return SOURCE_NONE
    # 2026-08-03 catalog 已改为 INDEX + sh000832 且新策略自带 anchor_source=keyword。
    # 本分支只给升级前已落盘、缺 anchor_source 的 BASIC + sh000300 转债策略反推来源。
    if anchor == "sh000300" and algo == "BASIC":
        return SOURCE_KEYWORD if "转债" in (strategy.get("desc") or "") else SOURCE_DEFAULT
    return SOURCE_KEYWORD
