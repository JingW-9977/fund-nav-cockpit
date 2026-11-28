'v1.8.2 影子锚自动晋升判定(纯函数,零 IO / 零网络)。'
from __future__ import annotations

import os
from datetime import date

from core.cache_schema import normalized_date
from core.config import is_domestic_qt
from core.valuation import anchor_adapt
from core.valuation.constants import (
    _CANDIDATE_ERROR_RECENT_N,
    _PROMOTE_COLDSTART_MIN,
    _PROMOTE_MARGIN_PP,
    _PROMOTE_MIN_SAMPLES,
    _PROMOTE_STALE_MAX_LAG_DAYS,
)
from core.valuation.evaluation import baseline_common_stats, candidate_errors_for_current_formulas


# 当前锚来源可晋升白名单:弱锚(启发式 / 业绩基准近似)才允许被实证更优的候选替换。
_PROMOTABLE_SOURCES = frozenset({"default", "keyword", "f10_benchmark"})
# 晋升后写入 anchor_overrides entry 的来源标记;再评估时据此与「用户 manual」区分(可再晋升)。
# 字面量与 `anchor_adapt.SOURCE_SHADOW_PROMOTED` 相同,测试锁住两者相等(白名单少一个就误杀合法晋升锚)。
PROMOTED_SOURCE = "shadow_promoted"

# 同一指数在沪/深两所双挂的镜像别名对(代码异、标的同)。晋升到镜像 = 纯代码口径切换、零实测收益,
# 不晋升。只收已核实的常见双挂宽基(避开 sh000001 上证综指 / sz399001 深证成指这类「后三位相同但实为
# 不同指数」的假镜像,故用显式集合而非「后三位相同」结构规则)。镜像 MAE 与当前锚近乎相同 → 通常也过
# 不了 margin 门槛,本守门是二次兜底 + 显式语义。
# v1.10.20 T55:上证50(sh000016)**没有**深市镜像 —— sz399016 是「深证创新」(2026-09-18 腾讯 qt 实测:
# 名称不同、点位 6280 vs 2859、8 日涨跌逐日不同),原表把它当上证50 镜像属假镜像,已删。其余五组同日实测
# 昨收 / 涨幅逐位一致(sz399906 中证800 深市为死报价 09:00:00 / volume 0,镜像语义仍对,保留)。
_MIRROR_GROUPS = (
    frozenset({"sh000300", "sz399300"}),  # 沪深300
    frozenset({"sh000905", "sz399905"}),  # 中证500
    frozenset({"sh000852", "sz399852"}),  # 中证1000
    frozenset({"sh000906", "sz399906"}),  # 中证800
    frozenset({"sh000903", "sz399903"}),  # 中证100 / 中证A100(沪市已更名,同一指数)
)


def promotion_enabled() -> bool:
    '自动晋升**写盘武装闸**(`FC_AUTO_PROMOTE_ANCHORS`,默认关)。'
    return os.environ.get("FC_AUTO_PROMOTE_ANCHORS", "0") == "1"


def _norm_index_name(s):
    """归一指数名(额外去ETF/联接尾缀),仅供镜像比较；不应用解析器官方三元特例。"""
    s = (s or "").strip()
    for suf in ("（价格）", "(价格)", "收益率", "指数", "ETF", "联接"):
        while s.endswith(suf):
            s = s[: -len(suf)].strip()
    return s


def _is_mirror(a, b, name_a=None, name_b=None) -> bool:
    """a、b 两 qt 是否同指数(镜像别名)。同码 / 同镜像组 / 归一名相等任一成立即 True。"""
    if not a or not b:
        return False
    if a == b:
        return True
    for g in _MIRROR_GROUPS:
        if a in g and b in g:
            return True
    na, nb = _norm_index_name(name_a), _norm_index_name(name_b)
    return bool(na and nb and na == nb)


def _latest_date(errors):
    """误差表里最新样本日(ISO YYYY-MM-DD,字典序 = 时间序);无**合法**日期样本返回 None。

    v1.10.13 同类扫描:旧写法对**原始值**求 `max`,date 混 int 与 str 时直接
    `TypeError: '>' not supported between instances of 'int' and 'str'`,打断整个晋升
    dry-run(`scripts/promote_shadow_anchors.py`)。与 `evaluation.latest_sample_date`
    同口径改走 `normalized_date`:非 str / 位数不对 / 非真日历日一律不参与取最大。
    """
    dates = [
        d for d in (
            normalized_date(e.get("date")) for e in (errors or []) if isinstance(e, dict)
        ) if d
    ]
    return max(dates) if dates else None


def _date_lag_days(newer_iso, older_iso):
    """older_iso 比 newer_iso 落后多少天(正 = 落后);任一解析失败返回 None。"""
    try:
        return (date.fromisoformat(newer_iso) - date.fromisoformat(older_iso)).days
    except (ValueError, TypeError):
        return None


def evaluate_promotion(
    *,
    code,
    name,
    current_anchor,
    current_source,
    candidate_errors,
    shadow_errors,
    candidate_names=None,
    error_history_n=0,
    current_name=None,
    margin=_PROMOTE_MARGIN_PP,
    min_samples=_PROMOTE_MIN_SAMPLES,
    recent_n=_CANDIDATE_ERROR_RECENT_N,
    coldstart_min=_PROMOTE_COLDSTART_MIN,
    stale_max_lag_days=_PROMOTE_STALE_MAX_LAG_DAYS,
):
    """单只基金 → 晋升判定 dict。eligible=True 时带 to_anchor + 全套审计度量;否则带 skip_reason。

    入参(由脚本从 anchor_overrides entry / cache.strategy × cache entry × 解析缓存候选名拼装):
      current_anchor / current_source  当前**已应用**锚 + 其来源(manual/f10/f10_benchmark/keyword/default/
                                       none/shadow_promoted;非显式锚走 cache.strategy.anchor_source)
      candidate_errors                 cache[code]['candidate_errors']({gsz/fit/hybrid: [...]});基线 = fit
      shadow_errors                    cache[code]['shadow_errors']({qt: [...]});候选锚锦标赛误差表
      candidate_names                  {qt: 命中名}(显示 + 镜像名比较)
      error_history_n                  盘后实测样本数(冷启动守门)
      current_name                     当前锚指数名(镜像名比较用;cache.strategy.tracking/desc)

    返回 {code, name, eligible, skip_reason?, from_anchor, from_source, to_anchor, to_name,
          sample_count, baseline_mae, candidate_mae, delta_mae}。
    """
    candidate_names = candidate_names or {}

    def _skip(reason):
        return {"code": code, "name": name, "eligible": False, "skip_reason": reason,
                "from_anchor": current_anchor, "from_source": current_source}

    # 0 来源白名单总守门(v1.9.25 codex round-12 P2):`current_source` 由晋升脚本从
    # quant_engine_cache 的存量 strategy 原样取出(`_current_anchor` → `cs.get("anchor_source")`),
    # 那是可手改文件 —— **不可哈希的脏值(dict/list)会让下面的集合成员判断直接抛
    # `TypeError: unhashable type`**,整轮晋升评估崩在一条坏 cache 上。monitor 侧虽已在
    # `_sanitize_existing_strategy` 净化,但本脚本是独立进程、可能早于下一轮 monitor 跑,
    # 守门必须落在**本函数入口**才算数(不靠调用方先净化)。
    if not anchor_adapt.is_valid_anchor_source(current_source):
        return _skip(f"来源非法({type(current_source).__name__}),不可晋升")
    # 1 source 守门:manual(用户)/ f10(精确)/ none(债券)不晋升;弱锚 + 已晋升(可再评估)才放行。
    if current_source not in _PROMOTABLE_SOURCES and current_source != PROMOTED_SOURCE:
        return _skip(f"来源 {current_source} 不可晋升(仅弱锚 / 已晋升锚)")
    # 2 domestic 守门:overseas / 债券锚不进锦标赛。
    # v1.9.24 round-6 扫同类:`or ""` 只挡 falsy,脏类型 anchor 会让 re.match 抛 TypeError
    # (同 monitor._is_valid_anchor 的口径);非字符串直接判非 domestic 跳过晋升。
    if not is_domestic_qt(current_anchor):
        return _skip("当前锚非 A 股 domestic")
    # 3 baseline:当前锚 fit 误差表缺 / 无带日期样本 → 无从比较(样本不足的情形由 #4 的
    #   共同日期窗口门槛覆盖,v1.9.3 #3)。
    fit_errors = candidate_errors_for_current_formulas(candidate_errors).get("fit")
    if not fit_errors:
        return _skip("基线 fit MAE 样本不足")
    # 4/5/7 合并重排(codex v1.9.3 round-1 P1):mirror / stale 在排名**之前**过滤 ——
    #   旧序「先选唯一 winner 再守门直接退出」会让被守门毙掉的候选(镜像 / 停报价旧窗)
    #   挡住近期合格候选;且排名本身须全体候选与基线共享同一日期窗口
    #   (baseline_common_stats),per-候选各自求窗再互比 MAE 仍是跨窗伪比较。
    base_latest = _latest_date(fit_errors)
    pool = {}
    filtered_mirror, filtered_stale = [], []
    for qt in sorted(shadow_errors or {}):
        errors = (shadow_errors or {}).get(qt)
        cand_name = candidate_names.get(qt) or qt
        if _is_mirror(current_anchor, qt, current_name, cand_name):
            filtered_mirror.append(qt)
            continue
        lag = _date_lag_days(base_latest, _latest_date(errors))
        if lag is not None and lag > stale_max_lag_days:
            filtered_stale.append(qt)
            continue
        pool[qt] = errors
    if not pool and (filtered_mirror or filtered_stale):
        parts = []
        if filtered_mirror:
            parts.append(f"镜像别名 {','.join(filtered_mirror)}")
        if filtered_stale:
            parts.append(f"报价 stale {','.join(filtered_stale)}")
        return _skip(f"候选在排名前被守门滤除({';'.join(parts)})")
    stats = baseline_common_stats(fit_errors, pool, recent_n=recent_n, min_samples=min_samples)
    if stats is None:
        return _skip(f"无候选达 margin {margin}pp / 共同样本 {min_samples} 门槛")
    base_mae, cand_maes, window_n = stats
    qualified = {qt: mae for qt, mae in cand_maes.items() if mae <= base_mae - margin}
    if not qualified:
        return _skip(f"无候选达 margin {margin}pp / 共同样本 {min_samples} 门槛")
    to_anchor = min(qualified, key=lambda q: (qualified[q], q))
    cand_mae = qualified[to_anchor]
    # T60(v1.10.17):取不到候选名就给 None,不再拿 qt_code 顶替 —— 否则下游会把
    # 「sz399987跟踪(影子晋升)」这种直显 qt_code 的兜底串写进用户可见的 desc。
    to_name = candidate_names.get(to_anchor) or None
    sample_n = window_n
    # 6 coldstart 守门:估值还没被足够官净验证。
    if (error_history_n or 0) < coldstart_min:
        return _skip(f"冷启动(实测 {error_history_n}/{coldstart_min} 期)")

    delta = base_mae - cand_mae
    return {
        "code": code,
        "name": name,
        "eligible": True,
        "skip_reason": None,
        "from_anchor": current_anchor,
        "from_source": current_source,
        "to_anchor": to_anchor,
        "to_name": to_name,
        "sample_count": sample_n,
        "baseline_mae": round(base_mae, 4),
        "candidate_mae": round(cand_mae, 4),
        "delta_mae": round(delta, 4),
    }
