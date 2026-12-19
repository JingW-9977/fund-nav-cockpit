"""v0.5.64 盘后误差回测服务。

把 monitor 引擎写入的 cache[code]['error_history'] 包装成
持仓视角的报表:每只基金近 5 / 近 20 日 MAE、最大单日偏差、当前证据允许的 offset、
来源分布,供前端 /api/error-history 直接消费。
"""
from __future__ import annotations

import logging
from typing import Any

from core import funds_schema, mutual_identity
from core.cache_schema import normalized_date, text_field
from core.config import cache_read_scope, load_cache_readonly
from core.user_store import require_store
from core.safe_num import finite_mean, safe_finite
from core.valuation import evaluation
from core.valuation import champion_display, display_evidence
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from web.services.system_fund_scope import tracked_funds as system_tracked_funds


_NEAR_RECENT_N = 5
_FULL_WINDOW_N = 20
logger = logging.getLogger(__name__)


def _latest_history_source(history) -> str:
    """Return the latest dated, non-empty raw source without trusting append order.

    v1.10.13:date / source 两把守门收口到 `core.cache_schema`(本函数原先自带的
    「抽数字 + 长度 8」idiom 正是那个 helper 的原型)。差别只在 date 归一成带横线的
    ISO 串 —— 同格式下字典序仍是时间序,`candidate[:2]` 的比较语义逐字不变。
    """
    latest = None
    if not isinstance(history, list):
        return ""
    for index, row in enumerate(history):
        if not isinstance(row, dict):
            continue
        source = text_field(row.get("source"))
        date_key = normalized_date(row.get("date"))
        if not source or not date_key:
            continue
        candidate = (date_key, index, source)
        if latest is None or candidate[:2] > latest[:2]:
            latest = candidate
    return latest[2] if latest is not None else ""


def _safe_float(v) -> float | None:
    """转 float,不可转 → None。**故意不查有限性** —— inf 原样返回。

    v1.9.26:只补 `OverflowError`(超大 JSON 整数),isfinite 那一步不加 ——
    本函数还用于 shares(`_safe_float(f.get("shares")) or 0.0` 之后 `> 0` 判持仓),
    加了会把 `inf` 份额从「算持仓」变成「不算持仓」,静默改掉既有持仓判定。
    需要**有限**值的地方(diff / error_offset / 展示数值)一律改用
    `core.safe_num.safe_finite`,见本模块下面的用法。
    """
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError, OverflowError):
        return None


# history_preview 直接把 cache 原始记录透传给前端,这些键是数值字段;存量脏 cache
# 里的 inf / NaN 一旦进响应,默认响应类 `json.dumps(allow_nan=False)`
# (web/decimal_utils.py)会让整个 /api/error-history 进 500。
_PREVIEW_NUMERIC_KEYS = ("est_raw", "official", "diff", "est_display", "diff_display")


def _rounded(value, places: int = 4):
    """有限值 → round;None 原样。聚合出口的统一收尾(v1.9.26)。"""
    return round(value, places) if value is not None else None


def _sanitize_preview_row(row, iso_date=None):
    """逐行净化 history_preview:数值字段非有限 → **剔除该键**(前端按缺失渲染「—」);
    `date` / `source` 归一成 str;其余字段原样透传。

    v1.9.26:兼容**已有脏缓存** —— 写入侧(evaluation.record_error_history)本版已补
    有限性守门,但历史落盘的 inf / 超大整数仍在盘上,读路径必须自己扛住。

    ★ v1.10.13 独立 Review 提示 1(残余暴露面):本函数原先只净化 `_PREVIEW_NUMERIC_KEYS`,
    `date` / `source` **原样透传给前端**。而 `frontend/src/api/types.ts` 的
    `ErrorHistoryRecord` 声明 `date: string` / `source: string | null`,
    `FundErrorHistory.tsx` 直接渲染 `{h.date}`(并用作 `key`)—— date 是 dict 时 React 抛
    「Objects are not valid as a React child」,整个 DetailDrawer 子树降级到 ErrorBoundary。
    所以排序链上守住了、展示链上还漏着。

    归一口径按前端声明的类型选,不按「缺失」选:
    - `date`:键**存在**才处理(缺键的存量行保持缺键,逐字不变);合法 → 写回归一后的
      `YYYY-MM-DD`,非法 → `""`。选 `""` 而不是剔除键,是因为 TS 声明 `date: string`
      非空 —— 剔键会让运行时出现 `undefined`,比空串更偏离契约;空串在前端渲染成空单元格。
    - `source`:键**存在**才处理;非空 str 原样,其余 → `""`(`srcShort("") || '—'` 已是
      既有的「无来源」渲染路径)。
    `iso_date` 由调用方把**排序时已算好**的归一值传进来,避免同一行算两遍 `normalized_date`。
    """
    if not isinstance(row, dict):
        return row
    out = {}
    for key, value in row.items():
        if key in _PREVIEW_NUMERIC_KEYS:
            finite = safe_finite(value)
            if finite is not None:
                out[key] = finite
            continue
        if key == "date":
            out[key] = iso_date if iso_date is not None else (normalized_date(value) or "")
            continue
        if key == "source":
            out[key] = text_field(value)
            continue
        out[key] = value
    return out


def _incomparable_reasons(total, blocks) -> dict[str, int]:
    """展示「多场不可比」诊断按 block 细分；各项之和恒等于 ``display_incomparable``。

    细分与总数来自两次只读账本投影，期间账本被改写导致对不上时，整体退回家族名
    ``multi_session_incomparable``，不让细分与总数口径分叉。
    """
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        return {}
    clean = {
        key: value for key, value in (blocks or {}).items()
        if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool)
        and value > 0
    } if isinstance(blocks, dict) else {}
    if sum(clean.values()) != total:
        return {display_evidence.MULTI_SESSION_INCOMPARABLE: total}
    return dict(sorted(clean.items()))


def _summarize_history(history: list[dict]) -> dict[str, Any]:
    """对单只基金的 error_history 计算近 5 / 近 20 日 MAE + 最大偏差 + 源分布。

    history 元素结构(monitor._record_error_history 写入):
        {date, est_raw, official, diff, source}

    v1.6.6:必须按 date 升序排序后再切窗口。monitor 不强保证写入顺序
    (stale write / 回填 / pending 后补 / 并发覆盖都可能让 hist 乱序),
    旧实现直接拿 valid[-1] / valid[-N:] 按 append 顺序判最新,乱序 cache 下
    "最新误差""近 5 MAE""history_preview"全错。与 api_service._compute_fund_accuracy
    (那里 sort-desc 取头)同口径,仅排序方向相反 —— 这里升序保留 history_preview
    "尾部最新"语义,前端 DetailDrawer.tsx:495 reverse 后才能把新顶到表头。
    """
    # v1.9.26:判「有效样本」用 safe_finite 而非 _safe_float —— 后者不查有限性,
    # 会把 diff=inf 当有效样本,MAE / latest_diff / preview 全部带 inf 出去,
    # 最终 json.dumps(allow_nan=False) 让本接口 500(纯内存实测)。
    valid = [h for h in (history or []) if isinstance(h, dict) and safe_finite(h.get("diff")) is not None]
    if not valid:
        return {
            "samples": 0,
            "mae_5": None,
            "mae_20": None,
            "max_abs_diff": None,
            "latest_diff": None,
            "source_dist": {},
            "history_preview": [],
        }
    # date 字典序 == YYYY-MM-DD 时间序;缺 date / 非法 date 归一后为 "",排到序首
    # 视同"很久以前",不会污染 [-1] / [-N:] 窗口的"最新"语义。
    # ★ v1.10.13(B 类):排序键必须走 `normalized_date`,原写法 `h.get("date") or ""`
    #   有两个实测缺陷 ——
    #   ① date 混 str/int 时 sort 直接 `TypeError: '<' not supported between
    #      instances of 'int' and 'str'`,打崩整个 /api/error-history;
    #   ② 紧凑串 `"20260901"` 与 `"2026-09-08"` 比较时 `-`(0x2D) < `0`(0x30),
    #      脏行被排成「最新」,latest_diff / 近 5 / 近 20 窗口全取错。
    #   归一后两种形态同格式、非 str 一律判无效,窗口语义恢复。
    # v1.10.13 提示 1:改成 decorate-sort-undecorate,把归一值留到下面给 history_preview
    #   复用(同一行不算两遍 normalized_date)。原始下标作次级键 = 保持 `list.sort` 的
    #   稳定性语义,同日仍按 append 序,排序结果与上一版逐字相同。
    decorated = [
        (normalized_date(h.get("date")) or "", idx, h) for idx, h in enumerate(valid)
    ]
    decorated.sort(key=lambda t: (t[0], t[1]))
    valid = [h for _iso, _idx, h in decorated]
    diffs_all = [abs(safe_finite(h["diff"]) or 0.0) for h in valid]
    diffs_5 = diffs_all[-_NEAR_RECENT_N:]
    diffs_20 = diffs_all[-_FULL_WINDOW_N:]
    # 源分布:统计 "拟合(海外)" / "混合" / "实时" 等出现次数,反映此基金主要走哪条路
    # v1.10.13(B 类):source 必须过 `text_field` —— 它是 dict 的脏行会让
    # `source_dist[src]` 直接 `unhashable type: 'dict'`;非空 str 之外一律归「未知」,
    # 与既有的「缺 source → 未知」同一桶,不新增展示分类。
    source_dist: dict[str, int] = {}
    for h in valid:
        src = text_field(h.get("source")) or "未知"
        source_dist[src] = source_dist.get(src, 0) + 1
    # ★ v1.9.26 round-1 P1:**两条各自有限的 1e308 就让 statistics.fmean 抛**
    # `OverflowError: intermediate overflow in fsum` —— 而写入侧会合法放行这样的样本
    # (它本身有限)。这是本接口在「单值守门」之后残留的最后一个 500 入口。
    # max_abs_diff 是 max 不是聚合,1e308 本身有限、能过 allow_nan=False,原样保留。
    mae_5 = finite_mean(diffs_5)
    mae_20 = finite_mean(diffs_20)
    return {
        "samples": len(valid),
        "mae_5": round(mae_5, 4) if mae_5 is not None else None,
        "mae_20": round(mae_20, 4) if mae_20 is not None else None,
        "max_abs_diff": round(max(diffs_all), 4),
        "latest_diff": round(safe_finite(valid[-1].get("diff")) or 0.0, 4),
        "source_dist": source_dist,
        # 最近 5 条原始记录给前端展开看(date / est_raw / official / diff / source)。
        # v1.9.26:逐行净化 —— diff 已由 valid 过滤保证有限,但同行的 est_raw / official /
        # est_display / diff_display 在存量脏 cache 里仍可能是 inf。
        # v1.10.13 提示 1:date / source 也净化,并复用排序时算好的 iso(不算两遍)。
        "history_preview": [
            _sanitize_preview_row(h, iso_date=_iso)
            for _iso, _idx, h in decorated[-_NEAR_RECENT_N:]
        ],
    }



def _recent_display_unpaired(rows, entry, paired_dates) -> list[dict[str, Any]]:
    """只按相同净值日补诊断数值；缺日期或证据时留空，不借用最新官净。"""
    multi_rows = entry.get("multi_session_diag")
    rejected_rows = entry.get("official_rate_rejected")
    multi = {
        normalized_date(item.get("date")): item
        for item in (multi_rows if isinstance(multi_rows, list) else [])
        if isinstance(item, dict) and normalized_date(item.get("date"))
    }
    rejected = {
        normalized_date(item.get("date")): item
        for item in (rejected_rows if isinstance(rejected_rows, list) else [])
        if isinstance(item, dict) and normalized_date(item.get("date"))
    }
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        day = normalized_date(row.get("date"))
        reason = text_field(row.get("reason"))
        if not day or not reason or day in paired_dates:
            continue
        estimate = safe_finite(row.get("estimate"))
        official = safe_finite(row.get("official"))
        estimate_kind = "display"
        if reason == display_evidence.MULTI_SESSION_INCOMPARABLE and day in multi:
            if estimate is None:
                estimate = safe_finite(multi[day].get("slot_rate"))
                estimate_kind = "diagnostic_slot"
            if official is None:
                official = safe_finite(multi[day].get("official"))
        if reason == "official_label_rejected" and day in rejected and official is None:
            official = safe_finite(rejected[day].get("official"))
        result.append({
            "date": day,
            "estimate": estimate,
            "estimate_kind": estimate_kind,
            "official": official,
            "reason": reason,
            "block": text_field(row.get("block")),
        })
    result.sort(key=lambda row: row["date"])
    return result[-10:]


def _mutual_display_labels(code, rows, entry) -> list[dict]:
    """互认份额：展示误差的官方标签以学习表里现行的为准。普通基金原样返回。

    展示证据在官方涨跌幅公布当时配对并固化。互认份额的含息涨幅可能被后到的分红证据改写：学习表
    （`error_history`）那一天的标签已经更正或作废（`evaluation.relabel_paired_days`），展示证据里还是旧的。
    只在读出时对齐，不改展示证据文件：标签变了的按现行标签重算这一行的误差；标签作废、还没有新结论的
    那一天不计展示误差。学习表里没有那一天（例如多场日不进学习）的行不动。
    """
    if not mutual_identity.is_mutual(code) or not rows:
        return rows
    history = entry.get("error_history")
    labels = {}
    for row in history if isinstance(history, list) else ():
        day = normalized_date(row.get("date")) if isinstance(row, dict) else None
        label = safe_finite(row.get("official")) if day else None
        if label is not None:
            labels[day] = label
    voided = entry.get(evaluation.LABEL_VOIDED_KEY)
    disputed = {normalized_date(item.get("date")) for item in voided if isinstance(item, dict)} \
        if isinstance(voided, list) else set()
    out = []
    for row in rows:
        day = normalized_date(row.get("date"))
        label = labels.get(day)
        if label is None:
            if day not in disputed:
                out.append(row)
            continue
        official, estimate = safe_finite(row.get("official")), safe_finite(row.get("estimate"))
        diff = safe_finite(estimate - label) if estimate is not None else None
        if official is not None and diff is not None and abs(official - label) > 1e-9:
            row = {**row, "official": round(label, 4), "diff": round(diff, 4)}
        out.append(row)
    return out


def build_error_history_payload(store, *, viewer_role="user") -> dict[str, Any]:
    """组装 /api/error-history 响应。

    同时包含持仓与自选。误差样本本来按基金代码全局积累，自选正是用于积累和检查样本；
    `has_position` 让消费方分别展示，组合聚合指标仍只统计持仓，避免零份额改变组合口径。

    v0.5.68 W3:load_cache → load_cache_readonly。本函数全程只 .get(code, {}) 不
    mutate cache,无需 deepcopy 的隔离;readonly 返 MappingProxyType 共享内部嵌套
    dict,大缓存(几十只基金 × error_history 30 条)时省一次 deepcopy。

    v1.9.23 R5(codex 第一轮 P2#3):funds 走**统一只读净化视图** —— 下面 `f.get("code")`
    对一条非 dict 脏行会直接 AttributeError,把 /api/error-history 整个打成 500。
    净化只作用于本次读取,**绝不写回磁盘**;磁盘上的坏行原样保留,读取链按原始行
    打限频告警(条数与下标)。判据见 `core/fund_sanitizer.py`。
    v1.12.23 T11 第④组：改读 `FundTable.views`(与此前 `sanitize_fund_list` 逐位相同、同一条脏行告警)。
    """
    fund_list = funds_schema.read_views(
        require_store(store).load_funds_table(), consumer="error_history", scope=store.username,
    )
    current_by_code = {row.get("code"): row for row in fund_list if row.get("code")}
    scope_kind = "account"
    if viewer_role == "admin":
        try:
            tracked = system_tracked_funds()
            scope_kind = "system"
        except Exception as exc:
            logger.warning("全系统误差范围读取失败，回退当前账户: %s", type(exc).__name__)
            tracked = {}
    else:
        tracked = {}
    for code, row in current_by_code.items():
        tracked.setdefault(code, {"code": code, "name": row.get("name") or code})
    # 先完成权限作用域判定，再只读相关 entry。继续走零参数 loader，保留旧测试与
    # 诊断 monkeypatch 接缝；分片布局会按当前上下文只触碰这些代码。
    with cache_read_scope(tuple(sorted(tracked))):
        cache = load_cache_readonly()
    # v1.15.2:被候选记账台的候选接管展示的基金,误差样本取它那一段的展示身份;隔离原因两段都看。
    # 其余基金照旧按全局展示策略版本。开关文件不存在时这里是空映射。
    display_identities = champion_display.effective_identities(_DISPLAY_POLICY_VERSION)
    shared_display = display_evidence.display_histories(
        display_policy_version=_DISPLAY_POLICY_VERSION, identities=display_identities,
    )
    shared_diagnostics = display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION, identities=display_identities,
    )
    shared_diagnostic_rows = display_evidence.display_diagnostic_rows(
        display_policy_version=_DISPLAY_POLICY_VERSION, identities=display_identities,
    )
    shared_incomparable_blocks = display_evidence.display_incomparable_blocks(
        display_policy_version=_DISPLAY_POLICY_VERSION, identities=display_identities,
    )
    items = []
    aggregate_mae_5: list[float] = []
    aggregate_mae_20: list[float] = []
    funds_with_data = 0
    funds_with_offset = 0
    for f in tracked.values():
        code = f.get("code")
        if not code:
            continue
        # ★ shares 继续走 _safe_float(不查有限性):inf 份额仍按「有持仓」处理,
        # 与本版之前逐位一致 —— 持仓判定不在本版收口范围内(评审明确)。
        account_row = current_by_code.get(code) or {}
        shares = _safe_float(account_row.get("shares")) or 0.0
        has_position = shares > 0
        entry = cache.get(code, {}) if isinstance(cache.get(code), dict) else {}
        history = entry.get("error_history") or []
        display_history = [
            {**row, "est_raw": row.get("estimate"), "est_display": row.get("estimate")}
            for row in _mutual_display_labels(
                code, [row for row in (shared_display.get(code) or []) if isinstance(row, dict)], entry)
        ]
        summary = _summarize_history(history if isinstance(history, list) else [])
        display_summary = _summarize_history(
            display_history if isinstance(display_history, list) else [],
        )
        # v1.9.36:cache.error_offset 是旧滚动均值诊断，不能再等同于“当前已启用”。
        # 报表按最近 raw source 走与 monitor 相同的严格前向门控；来源不明/证据不足即 0。
        latest_source = _latest_history_source(history)
        offset_decision = evaluation.select_fallback_error_offset(history, latest_source)
        offset = safe_finite(offset_decision.get("offset")) or 0.0
        if "均值" in latest_source:
            offset = 0.0
        if has_position and summary["samples"] > 0:
            funds_with_data += 1
        if has_position and offset:
            funds_with_offset += 1
        if has_position and summary["mae_5"] is not None:
            aggregate_mae_5.append(summary["mae_5"])
        if has_position and summary["mae_20"] is not None:
            aggregate_mae_20.append(summary["mae_20"])
        diagnostics = {
            "multi_session_blocked": len(entry.get("multi_session_diag") or [])
            if isinstance(entry.get("multi_session_diag"), list) else 0,
            "official_rate_rejected": len(entry.get("official_rate_rejected") or [])
            if isinstance(entry.get("official_rate_rejected"), list) else 0,
            "pending_orphaned": len(entry.get("pending_orphan_diag") or [])
            if isinstance(entry.get("pending_orphan_diag"), list) else 0,
            "pending_missing": len(entry.get("pending_missing_diag") or [])
            if isinstance(entry.get("pending_missing_diag"), list) else 0,
            "display_conflict": (shared_diagnostics.get(code) or {}).get(
                "account_projection_conflict", 0,
            ),
            "display_incomparable": (shared_diagnostics.get(code) or {}).get(
                "multi_session_incomparable", 0,
            ),
            # 多场不可比按具体拦截原因(block)细分的条数；旧账本行无 block，记在
            # multi_session_incomparable 名下，各项之和与 display_incomparable 同口径。
            "display_incomparable_reasons": _incomparable_reasons(
                (shared_diagnostics.get(code) or {}).get("multi_session_incomparable", 0),
                shared_incomparable_blocks.get(code),
            ),
            "display_pending_evicted": (shared_diagnostics.get(code) or {}).get(
                "pending_capacity_evicted", 0,
            ),
            "display_official_rejected": (shared_diagnostics.get(code) or {}).get(
                "official_label_rejected", 0,
            ),
            "display_official_unusable": (shared_diagnostics.get(code) or {}).get(
                "official_label_unusable", 0,
            ),
            "display_official_skipped": (shared_diagnostics.get(code) or {}).get(
                "official_skipped_pending", 0,
            ),
            # v1.11.3:最后一次展示仍在所属市场收盘前，官净到达时不配对。
            "display_pre_close": (shared_diagnostics.get(code) or {}).get(
                "display_pre_close", 0,
            ),
        }
        items.append({
            "code": code,
            "name": f.get("name") or "",
            "has_position": has_position,
            "in_account": code in current_by_code,
            "error_offset": round(offset, 4),
            "diagnostics": diagnostics,
            "display": display_summary,
            "display_unpaired": _recent_display_unpaired(
                shared_diagnostic_rows.get(code), entry,
                {normalized_date(row.get("date")) for row in display_history},
            ),
            **summary,
        })
    # 按"近 20 日 MAE" 降序排,误差最大的基金顶到前面便于排查
    items.sort(key=lambda x: (
        x["display"].get("mae_20")
        if x["display"].get("mae_20") is not None
        else x.get("mae_20") if x.get("mae_20") is not None else -1
    ), reverse=True)
    aggregate = {
        "total_held": sum(1 for item in items if item["has_position"]),
        "total_watchlist": sum(1 for item in items if not item["has_position"]),
        "total_tracked": len(items),
        "funds_with_data": funds_with_data,
        "funds_with_offset": funds_with_offset,
        # 组合层同理(review 点名的同类第二处):per-fund 的 mae 已各自有限,
        # 但跨基金求平均仍可能在 fsum 中间步溢出。
        "avg_mae_5": _rounded(finite_mean(aggregate_mae_5)),
        "avg_mae_20": _rounded(finite_mean(aggregate_mae_20)),
    }
    return {"items": items, "aggregate": aggregate, "scope": scope_kind}
