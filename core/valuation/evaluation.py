"""估值评估纯函数(v1.0 重构 M1.3,从 core/engine/monitor.py 迁出,行为零变化)。

盘后误差配对 / 滚动偏移 / 不确定性 band / 置信度分档 / 异常标记 / 市场状态 —— 这些都是
不依赖持仓、不做 IO 的纯函数。core/engine/monitor.py 的同名方法现已改为薄 wrapper 委托到
这里,测试(直接调 LiveMonitorEngine._xxx)仍走同一份逻辑。
"""
from __future__ import annotations

import math
import statistics
from datetime import date
from decimal import Decimal

from core.cache_schema import normalized_date, text_field
from core.safe_num import finite_mean, safe_finite
from core.valuation import champion_model as _champion_model
from core.valuation import registry
from core.valuation.anchor_adapt import VERIFYING_SAMPLE_FLOOR
from core.valuation.constants import (
    _AMP_BETA_MAX,
    _AMP_BETA_MIN,
    _AMP_BETA_MIN_SAMPLES,
    _BAND_MAX_PP,
    _BAND_MIN_PP,
    _BAND_MIN_SAMPLES,
    _BAND_RECENT_N,
    _CANDIDATE_ERROR_MIN_SAMPLES,
    _CANDIDATE_ERROR_RECENT_N,
    _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS,
    _CANDIDATE_FORMULA_VERSIONS,
    _COLD_START_BAND_INFLATE,
    _CONFIDENCE_FIT_MAE_LOW,
    _ERROR_HISTORY_MAX,
    _ERROR_OFFSET_CLAMP,
    _ERROR_OFFSET_MIN_SAMPLES,
    _ERROR_OFFSET_RECENT_N,
    _HISTORY_FORMULA_VERSIONS,
    _OFFSET_CANDIDATE_FORWARD_WINDOW,
    _OFFSET_CANDIDATE_MIN_ABSOLUTE_GAIN_PP,
    _OFFSET_CANDIDATE_MIN_FORWARD_SAMPLES,
    _OFFSET_CANDIDATE_MIN_RELATIVE_GAIN,
    _RETIRED_CANDIDATE_METHODS,
    _OFFSET_CANDIDATE_P90_MAX_DEGRADATION,
    _DISPLAY_BAND_FIELDS,
    _DISPLAY_POLICY_INVALID_VERSION,
    _DISPLAY_STATUS_RECORDED,
    _normalise_display_policy_version,
    _normalise_display_status,
    _FIT_AMP_BETA_FLOOR,
    _FIT_AMP_BETA_REJECT_AT,
    _FIT_AMP_MAE_MIN_SAMPLES,
    _FIT_AMP_MIN_SAMPLES,
    _FIT_AMP_RECENT_N,
    _SHADOW_ERRORS_FORMULA_VERSION,
)
from core.valuation.holding_basket import FORMULA_VERSION as _HOLDING_TOP10_FORMULA_VERSION
from core.valuation.holding_basket import MODEL_NAME as _HOLDING_TOP10_MODEL_NAME
from core.valuation.holding_basket import AMP_FORMULA_VERSION as _HOLDING_TOP10_AMP_FORMULA_VERSION
from core.valuation import official_window
from core.valuation.holding_basket import AMP_MODEL_NAME as _HOLDING_TOP10_AMP_MODEL_NAME
from core.valuation.holding_basket import V2_FORMULA_VERSION as _HOLDING_TOP10_V2_FORMULA_VERSION
from core.valuation.holding_basket import V2_MODEL_NAME as _HOLDING_TOP10_V2_MODEL_NAME
from core.valuation.anchor_iopv import FORMULA_VERSION as _ANCHOR_IOPV_FORMULA_VERSION
from core.valuation.anchor_iopv import MODEL_NAME as _ANCHOR_IOPV_MODEL_NAME
from core.valuation import convertible_mix as _convertible_mix
from core.valuation.convertible_mix import DISPLAY_SOURCE as _CONVERTIBLE_MIX_DISPLAY_SOURCE

_D_ZERO = Decimal("0")
# 非锚模型影子的公式版本登记(版本表里没有的 model 配对时直接跳过 —— 回滚到旧代码时新模型的
# 存量快照只被忽略、不报错)。anchor_iopv(2026-10)只观察:不进 candidates / shadow_errors /
# 证据账本 / 择源 / T20;holding_top10_v2(2026-10)同样只观察,不进 RUNTIME 名单与 terminal。
_MODEL_SHADOW_FORMULA_VERSIONS = {
    _HOLDING_TOP10_MODEL_NAME: _HOLDING_TOP10_FORMULA_VERSION,
    _HOLDING_TOP10_V2_MODEL_NAME: _HOLDING_TOP10_V2_FORMULA_VERSION,
    _ANCHOR_IOPV_MODEL_NAME: _ANCHOR_IOPV_FORMULA_VERSION,
}
# 各模型额外落表的原始字段(按白名单 .get() 复制;缺 / 类型不对的字段不写)。
_MODEL_SHADOW_EXTRA_NUMERIC_FIELDS = {
    _ANCHOR_IOPV_MODEL_NAME: ("iopv", "ref_nav", "premium_pct"),
}
_MODEL_SHADOW_EXTRA_TEXT_FIELDS = {
    _ANCHOR_IOPV_MODEL_NAME: ("anchor", "premium_basis", "quote_date", "quote_time", "ref_check", "captured_at"),
    _HOLDING_TOP10_V2_MODEL_NAME: ("target_nav_date",),
}
_MODEL_SHADOW_EXTRA_LIST_FIELDS = {
    _HOLDING_TOP10_V2_MODEL_NAME: ("holiday_zero_markets", "fx_neutral_markets"),
}
# 绑定「当前披露篮子指纹」的模型:配对时快照指纹须等于 model_shadow_diag[model] 记录的当前指纹
# (否则拒收这枚快照),写入时表内指纹不同的旧行一并丢弃 —— 回滚期间换仓留下的旧篮子样本不会
# 混进新篮子的表(holding_top10_v2 维护自己的指纹,不依赖 raw 的清表时机)。
_MODEL_SHADOW_FINGERPRINT_BOUND = frozenset({_HOLDING_TOP10_V2_MODEL_NAME})
# 绑定「当前锚」的模型(样本只对产出它的锚 ETF 有意义):配对时快照的 anchor 须等于 entry 当前
# strategy.anchor(否则拒收这枚快照),写入时表内 anchor 不同的旧行一并丢弃 —— 换锚(A→B)后
# B 的样本数 / MAE / bias / amp β 不会混进 A 的历史(换锚路径不清 model_shadow_errors)。
_MODEL_SHADOW_ANCHOR_BOUND = frozenset({_ANCHOR_IOPV_MODEL_NAME})


def _current_model_fingerprint(entry, model) -> str:
    diags = entry.get("model_shadow_diag") if isinstance(entry, dict) else None
    diag = diags.get(model) if isinstance(diags, dict) else None
    if not isinstance(diag, dict):
        return ""
    return str(diag.get("last_basket_fingerprint") or diag.get("basket_fingerprint") or "").strip()


def _current_strategy_anchor(entry) -> str:
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    anchor = strategy.get("anchor") if isinstance(strategy, dict) else None
    return anchor.strip() if isinstance(anchor, str) else ""


def candidate_errors_for_current_formulas(candidate_errors) -> dict:
    """Return a non-mutating view whose base-candidate branches match current formulas.

    Monitor calls :func:`ensure_candidate_formula_versions` and persists the migrated/cleared
    active tables.  Read-only consumers (quality board, shadow advice, promotion dry-run) must
    still fail closed if they run before the next monitor cycle.  Unknown/non-base branches are
    preserved because callers may add independently versioned models such as holding_top10.
    Retired base candidates (gsz / hybrid, v1.16.0) are left out: their tables may still sit in
    the cache, but they no longer take part in any comparison.
    """
    if not isinstance(candidate_errors, dict):
        return {}
    current = {}
    for method, rows in candidate_errors.items():
        if method in _RETIRED_CANDIDATE_METHODS:
            continue
        if method not in _CANDIDATE_FORMULA_VERSIONS:
            current[method] = rows
            continue
        if not isinstance(rows, list):
            continue
        expected = _CANDIDATE_FORMULA_VERSIONS[method]
        grandfather = _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS[method]
        mismatch = any(
            isinstance(row, dict)
            and (
                grandfather if row.get("formula_version") is None
                else row.get("formula_version")
            ) != expected
            for row in rows
        )
        if not mismatch:
            current[method] = rows
    return current


def ensure_candidate_formula_versions(entry) -> bool:
    """Grandfather unversioned active rows and clear explicit formula mismatches.

    This must run before any selector/quality consumer sees ``candidate_errors``.  Waiting
    until the next official pairing would leave a one-or-more-day window where a new formula
    is judged by stale evidence.  Only the mismatched candidate branch is cleared.
    """
    if not isinstance(entry, dict):
        return False
    tables = entry.get("candidate_errors")
    if not isinstance(tables, dict):
        return False
    changed = False
    for method, expected_version in _CANDIDATE_FORMULA_VERSIONS.items():
        rows = tables.get(method)
        if not isinstance(rows, list):
            continue
        grandfather_version = _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS[method]
        if any(
            isinstance(row, dict)
            and (
                row.get("formula_version") not in (None, expected_version)
                or (
                    row.get("formula_version") is None
                    and grandfather_version != expected_version
                )
            )
            for row in rows
        ):
            tables.pop(method, None)
            changed = True
            continue
        migrated = []
        branch_changed = False
        for row in rows:
            if isinstance(row, dict) and row.get("formula_version") is None:
                row = {**row, "formula_version": grandfather_version}
                branch_changed = True
            migrated.append(row)
        if branch_changed:
            tables[method] = migrated
            changed = True
    if changed:
        if tables:
            entry["candidate_errors"] = tables
        else:
            entry.pop("candidate_errors", None)
    return changed


# 海外分场累计:多场 / 场次未知目标的官净配对只留诊断,有界保留。
_MULTI_SESSION_DIAG_MAX = 20


def _record_multi_session_diag(entry, nav_date, matched, official_rate, learning_block):
    """把「本应多场累计」的槽与官净的对照留作诊断(不进任何学习表、不参与择源)。"""
    diag = entry.get("multi_session_diag")
    if not isinstance(diag, list):
        diag = []
    sessions = matched.get("sessions")
    n_sessions = len(sessions) if isinstance(sessions, dict) else 0
    diag.append({
        "date": f"{nav_date[:4]}-{nav_date[4:6]}-{nav_date[6:8]}" if len(nav_date) == 8 else nav_date,
        "official": safe_finite(official_rate),
        "slot_rate": safe_finite(matched.get("rate")),
        "source": matched.get("source") or "",
        "sessions_recorded": n_sessions,
        "block": learning_block,
    })
    entry["multi_session_diag"] = diag[-_MULTI_SESSION_DIAG_MAX:]


def _has_dated_row(rows, date_value) -> bool:
    """误差表内是否已有同一净值日的行(`normalized_date` 口径,紧凑 / dash 同归一)。"""
    target = normalized_date(date_value)
    if not target or not isinstance(rows, list):
        return False
    return any(isinstance(r, dict) and normalized_date(r.get("date")) == target for r in rows)


def _retain_latest_window(rows, max_n=_ERROR_HISTORY_MAX):
    """误差表容量裁剪:按**净值日**保留最新 max_n 个独立日期,不再按 append 位置切尾。

    A 批(方案 §3.2「迟到写入与 30 条窗口」):补配会把更早的净值日 append 到尾部,旧的
    `lst[-max_n:]` 会把头部**更新**的日期永久挤掉 —— 下游 offset / band / 共同窗 / fit β
    全按日期取窗,被挤掉的日期就真丢了。规则:
      - 同一合法日期多行只保留**先写入**的那条(既有证据不被事后改写,方案 §3.1.6;下游
        `_recent_finite_values` 的「同日后来者优先」是读侧口径,写侧已去重后两者不再冲突);
      - 合法日期按日历降序保留最新 max_n 个独立日期(补一条比全表都旧的样本 → 不入窗);
      - 缺 / 非法 date 的行视同最旧(与 `_recent_finite_values` 同口径):表满时最先被裁,
        表未满时原位保留 —— 本函数只裁容量,不静默清脏;
      - 输出保持原 append 相对顺序,不重排。
    四张表(error_history / candidate_errors / shadow_errors / model_shadow_errors)各自调用,
    不跨候选 / 版本合并。
    """
    if not isinstance(rows, list) or max_n <= 0:
        return []
    first_idx_by_date = {}
    undated_idx = []
    for idx, row in enumerate(rows):
        day = normalized_date(row.get("date")) if isinstance(row, dict) else None
        if day is None:
            undated_idx.append(idx)
        elif day not in first_idx_by_date:
            first_idx_by_date[day] = idx
    keep = {first_idx_by_date[d] for d in sorted(first_idx_by_date, reverse=True)[:max_n]}
    room = max_n - len(keep)
    if room > 0 and undated_idx:
        keep.update(undated_idx[-room:])
    return [row for idx, row in enumerate(rows) if idx in keep]


_OFFICIAL_REJECTED_DIAG_MAX = 20
_PENDING_ORPHAN_DIAG_MAX = 20
_PENDING_MISSING_DIAG_MAX = 20


def prune_orphaned_pending(entry, act):
    """清理官净窗口已证实跳过的待配槽，并把原因有界留档。"""
    pending = entry.get("pending_estimates")
    days = official_window.orphaned_pending_days(act, pending)
    if not days:
        return ()
    diag = entry.get("pending_orphan_diag")
    if not isinstance(diag, list):
        diag = []
    for day in days:
        slot = pending.pop(day, None)
        diag.append({
            "date": day,
            "reason": "official_nav_skipped",
            "source": slot.get("source") if isinstance(slot, dict) else "",
        })
    entry["pending_orphan_diag"] = diag[-_PENDING_ORPHAN_DIAG_MAX:]
    if not pending:
        entry.pop("pending_estimates", None)
    return days


def record_official_rate_rejected(entry, nav_date, official_rate, rule):
    """D 批:某净值日的官方涨幅被判不可作学习标签 —— 只留诊断,不进任何学习表。"""
    diag = entry.get("official_rate_rejected")
    if not isinstance(diag, list):
        diag = []
    diag = [d for d in diag if not (isinstance(d, dict) and d.get("date") == nav_date)]
    diag.append({"date": nav_date, "rule": rule, "official": safe_finite(official_rate)})
    entry["official_rate_rejected"] = diag[-_OFFICIAL_REJECTED_DIAG_MAX:]


# 互认份额：已配对样本的官方含息涨幅被后到的分红证据改写时，旧标签失效（见 relabel_paired_days）。
LABEL_VOIDED_KEY = "label_voided"
_LABEL_VOIDED_MAX_DAYS = _ERROR_HISTORY_MAX
_LABEL_TABLES = ("error_history", "candidate_errors", "shadow_errors", "model_shadow_errors")
# 行里每个误差字段由哪个当时记下的预测值减去标签得到；预测值缺失的误差字段无法重配，整字段去掉。
_LABEL_DIFF_SOURCES = (("diff", ("est_raw", "est")), ("diff_display", ("est_display",)),
                       ("diff_display_base", ("est_display_base",)), ("diff_amp", ("est_amp",)))
_LABEL_EPS = 1e-9


def _label_rows(entry):
    """四张误差表里的 `(表名, 子表键, 行列表)`；子表键为 None 表示 error_history 本身。"""
    out = []
    for table in _LABEL_TABLES:
        value = entry.get(table)
        if table == "error_history":
            if isinstance(value, list):
                out.append((table, None, value))
        elif isinstance(value, dict):
            out.extend((table, key, rows) for key, rows in value.items() if isinstance(rows, list))
    return out


def _relabeled(row, label, voided=None):
    """用新标签重算一行：误差只由行里当时记下的预测值减新标签得出；主预测值缺失返回 None（只能作废）。"""
    new = dict(row)
    for diff_key, est_keys in _LABEL_DIFF_SOURCES:
        if diff_key not in row:
            continue
        est = next((safe_finite(row.get(k)) for k in est_keys if safe_finite(row.get(k)) is not None), None)
        diff = safe_finite(est - label) if est is not None else None
        if diff is None:
            if diff_key == "diff":
                return None
            new.pop(diff_key, None)
            continue
        new[diff_key] = round(diff, 4)
    trail = row.get("label_history")
    trail = list(trail) if isinstance(trail, list) else []
    old = {key: row[key] for key in ("official", *(k for k, _ in _LABEL_DIFF_SOURCES)) if key in row}
    if voided:
        old["voided"] = voided
    trail.append(old)
    new["label_history"] = trail
    new["official"] = round(label, 4)
    return new


def relabel_paired_days(entry, labels, voids):
    """互认份额：已配对样本的官方标签被后到的证据改写时，让旧标签退出全部学习统计。

    ``labels``：``{YYYYMMDD: 已核实的现行官方含息涨幅}``；``voids``：``{YYYYMMDD: 原因}``，这一天出现了推翻
    旧标签的证据但还没有新的已核实涨幅。只动表里已有该净值日的行，不新增配对。

    - 标签变了：每行按当时记下的预测值（``est_raw`` / ``est`` / ``est_display`` …）重算误差，旧标签与旧误差
      追加进该行 ``label_history``；主预测值缺失的行只能作废。
    - 作废：整行从学习表移入 ``entry["label_voided"]``（原样保留，附原因），留缺口；之后这一天有了已核实的涨幅，
      再按同一规则用原预测值重配放回。表里已有同日新行时不放回，避免同日两条。
    判定只看盘上状态与本次证据，重复调用不再变化，重启后结论一致。返回是否改动了学习表。
    """
    days = {d for d in (*labels, *voids) if isinstance(d, str) and len(d) == 8 and d.isdigit()}
    voided = entry.get(LABEL_VOIDED_KEY)
    voided = [v for v in voided if isinstance(v, dict)] if isinstance(voided, list) else []
    if not days or not (voided or any(entry.get(t) for t in _LABEL_TABLES)):
        return False
    changed = False
    kept_voided = list(voided)
    for day in sorted(days):
        iso = normalized_date(f"{day[:4]}-{day[4:6]}-{day[6:]}")
        label = safe_finite(labels.get(day)) if day in labels else None
        for table, key, rows in _label_rows(entry):
            for idx, row in enumerate(rows):
                if not (isinstance(row, dict) and normalized_date(row.get("date")) == iso):
                    continue
                if label is not None:
                    old = safe_finite(row.get("official"))
                    if old is not None and abs(old - round(label, 4)) <= _LABEL_EPS:
                        continue
                    new = _relabeled(row, label)
                    if new is not None:
                        rows[idx] = new
                        changed = True
                        continue
                    reason = "prediction_missing"
                else:
                    reason = voids.get(day) or "label_disputed"
                rows[idx] = None
                kept_voided.append({"date": iso, "table": table, "key": key, "row": row, "reason": reason})
                changed = True
        if label is None:
            continue
        restored = []
        for item in kept_voided:
            if normalized_date(item.get("date")) != iso or not isinstance(item.get("row"), dict):
                restored.append(item)
                continue
            new = _relabeled(item["row"], label, item.get("reason") or "label_disputed")
            target = entry.get(item.get("table"))
            if item.get("table") == "error_history":
                rows = target if isinstance(target, list) else None
            elif item.get("table") in _LABEL_TABLES and isinstance(target, dict) and isinstance(item.get("key"), str):
                rows = target.setdefault(item["key"], [])
            else:
                rows = None
            # 原预测缺失、原表已不在、已有同日新行或该表已换了公式版本：继续留在作废记录里。
            # 版本不同的行放回去会让下一次配对把整张表当成旧版本清掉。
            if (new is None or rows is None or _has_dated_row(rows, iso)
                    or any(isinstance(r, dict) and r.get("formula_version") != new.get("formula_version")
                           for r in rows)):
                restored.append(item)
                continue
            rows.append(new)
            changed = True
        kept_voided = restored
    if not changed:
        return False
    for table, key, rows in _label_rows(entry):
        live = _retain_latest_window([r for r in rows if r is not None])
        if key is None:
            entry[table] = live
        else:
            entry[table][key] = live
    recent = sorted({normalized_date(v.get("date")) or "" for v in kept_voided}, reverse=True)[:_LABEL_VOIDED_MAX_DAYS]
    kept_voided = [v for v in kept_voided if (normalized_date(v.get("date")) or "") in recent]
    if kept_voided:
        entry[LABEL_VOIDED_KEY] = kept_voided
    else:
        entry.pop(LABEL_VOIDED_KEY, None)
    return True


def _band_number(value):
    """区间审计数值只认真数值(拒 bool / 字符串),且须有限。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return safe_finite(value)


def display_band_group(band, low, high, source, n):
    """估值区间审计字段整组校验:五元全部合法返回 {display_band…} dict,否则 None。

    合法 = band/low/high 为有限真数值、band≥0、low≤high、source 为非空 str、n 为非负 int
    (非 bool)。调用方据 None 整组 pop / 不复制,绝不写半组(与 T51 band 三元组契约同理)。
    """
    band_f, low_f, high_f = _band_number(band), _band_number(low), _band_number(high)
    if (band_f is None or low_f is None or high_f is None or band_f < 0 or low_f > high_f
            or not isinstance(source, str) or not source.strip()
            or isinstance(n, bool) or not isinstance(n, int) or n < 0):
        return None
    return dict(zip(_DISPLAY_BAND_FIELDS, (round(band_f, 4), round(low_f, 4), round(high_f, 4), source, n)))


def record_error_history(entry, nav_date, official_rate, est_source_at_pair, *,
                         learning_block=None, label_reject=None):
    """官方净值公布日按 nav_date 从 pending_estimates 取出对应槽位与 official 配对写入 error_history。

    配对条件:pending_estimates 字典里有 nav_date 这把 key 才写入。命中则取该槽估值与 official
    写 history、pop 该槽、返回 True;未命中(含 nav_date 空 / 字典空)返回 False 不动任何槽位。
    rate 存 raw(未减 offset),est_source 取自 pop 出来那一槽的 source(参数 est_source_at_pair
    仅签名残留)。滚动保留最近 _ERROR_HISTORY_MAX 条。详见 docs/LOGIC.md §十.2。

    `learning_block`(海外分场累计,方案 §6):非空 = 该目标净值日按映射应有多场 / 场次未知,
    槽里的单场 rate 与多场官方不可比 —— **一条都不写**进 error_history / candidate_errors /
    shadow_errors / model_shadow_errors(四表同此入口),只留 multi_session_diag,再按现有
    确认清理机制 pop 槽;返回 False(不触发 offset 重算)。
    """
    if not nav_date:
        return False
    accounted = any(_has_dated_row(entry.get(key) or [], nav_date) for key in (
        "error_history", "multi_session_diag", "official_rate_rejected", LABEL_VOIDED_KEY,
    ))
    pending = entry.get("pending_estimates")
    if not isinstance(pending, dict) or not pending:
        if accounted:
            return False
        diag = entry.get("pending_missing_diag")
        if not isinstance(diag, list):
            diag = []
        diag = [d for d in diag if not (isinstance(d, dict) and d.get("date") == nav_date)]
        diag.append({"date": nav_date, "reason": "official_without_pending_slot"})
        entry["pending_missing_diag"] = diag[-_PENDING_MISSING_DIAG_MAX:]
        return False
    matched = pending.get(nav_date)
    if not isinstance(matched, dict):
        if accounted:
            return False
        diag = entry.get("pending_missing_diag")
        if not isinstance(diag, list):
            diag = []
        diag = [d for d in diag if not (isinstance(d, dict) and d.get("date") == nav_date)]
        diag.append({"date": nav_date, "reason": "official_without_pending_slot"})
        entry["pending_missing_diag"] = diag[-_PENDING_MISSING_DIAG_MAX:]
        return False
    if learning_block:
        _record_multi_session_diag(entry, nav_date, matched, official_rate, learning_block)
        pending.pop(nav_date, None)
        if not pending:
            entry.pop("pending_estimates", None)
        return False
    if label_reject:
        # D 批(v1.10.17):官方涨幅不可作标签(A1 / A2 / B1 / B4)—— 四表一条不写,槽按「结果已知」
        # 弹出(不再等、不盖展示章),只留 official_rate_rejected 诊断;返回 False 不触发 offset 重算。
        record_official_rate_rejected(entry, nav_date, official_rate, label_reject)
        pending.pop(nav_date, None)
        if not pending:
            entry.pop("pending_estimates", None)
        return False
    est_raw = safe_finite(matched.get("rate"))
    off = safe_finite(official_rate)
    # v1.9.26:两个各自有限的输入相减仍可能溢出成 inf(实测 1e308 − (−1e308)),
    # 而 diff 是要**落盘**的主字段 —— inf 写进 cache 后 json.dumps(allow_nan=False)
    # 直接让 /api/error-history 进 500(web/decimal_utils.py 的默认响应类就是它)。
    # 故差值本身也要过一遍有限性,不可用时与「rate 不可解析」同归异常配对语义。
    diff = safe_finite(est_raw - off) if (est_raw is not None and off is not None) else None
    if diff is None:
        # 仅 pop 异常槽位,不影响其他 nav_date 的 pending —— 数据异常隔离。
        pending.pop(nav_date, None)
        if not pending:
            entry.pop("pending_estimates", None)
        return False
    history = entry.get("error_history") or []
    if not isinstance(history, list):
        history = []
    if _has_dated_row(history, nav_date):
        # A 批 §3.1.6:该净值日已有入账标签 —— 不改写、不追加(四表一律不写);槽的结果
        # 已知且已入账,pop 掉不再等,返回 False 不触发 offset 重算。
        pending.pop(nav_date, None)
        if not pending:
            entry.pop("pending_estimates", None)
        return False
    record = {
        "date": f"{nav_date[:4]}-{nav_date[4:6]}-{nav_date[6:8]}" if len(nav_date) == 8 else nav_date,
        "est_raw": round(est_raw, 4),
        "official": round(off, 4),
        "diff": round(diff, 4),
        "source": matched.get("source") or "",
    }
    if isinstance(matched.get("candidate_versions"), dict):
        record["candidate_versions"] = dict(matched["candidate_versions"])
    # v1.9.3 #6 → codex round-1 P1-2:最终展示误差 —— 只认槽位 display_rate(estimate_one
    # 收尾、休市归零 / carry 回放等后处理**全部完成后**盖章的真实展示值);不再用
    # rate − correction 重建(槽写入时点上无法预知后处理,探针:页面 0.5 / 槽 rate 9.9 会
    # 落错 9.9)。diff 仍是 raw 模型口径(训练/择源真源),diff_display 回答「最终展示值估准
    # 了吗」。老槽 / 休市摘除 / 未获归因的槽无此键 → 不写这两个字段(宁缺勿错)。
    disp_f = safe_finite(matched.get("display_rate"))
    # v1.9.26:展示差值同样可能溢出 —— 这两个是**可选**字段,不可用就整对不写(宁缺勿错,
    # 与上面老槽 / 休市摘除的处理一致),绝不写半对或写 inf。
    diff_display = safe_finite(disp_f - off) if disp_f is not None else None
    if diff_display is not None:
        record["est_display"] = round(disp_f, 4)
        record["diff_display"] = round(diff_display, 4)
        record["display_status"] = _DISPLAY_STATUS_RECORDED
        # 区间审计字段:只随有效展示误差、且槽里整组合法时复制(老槽无字段 → 行逐字段不变)。
        band_group = display_band_group(*(matched.get(key) for key in _DISPLAY_BAND_FIELDS))
        if band_group is not None:
            record.update(band_group)
    else:
        record["display_status"] = _normalise_display_status(matched, has_display=False)
    display_policy_version = _normalise_display_policy_version(
        matched, has_display=diff_display is not None,
    )
    # Truly legacy missing-display rows retain no invented policy version.  Explicit corrupt
    # metadata is persisted as ``invalid`` so diagnostics can see it and current metrics reject it.
    if diff_display is not None or "display_policy_version" in matched:
        record["display_policy_version"] = display_policy_version
    # v1.9.36:终态 holding 槽的来源证据随 official 配对固化。只复制最小白名单字段，
    # 不把整个运行时槽位或诊断明细塞进 error_history。
    terminal = matched.get("terminal_selection")
    if (
        isinstance(terminal, dict)
        and str(matched.get("source") or "").startswith("持仓穿透")
        and str(terminal.get("source") or "").startswith("持仓穿透")
        and terminal.get("target_nav_date") == nav_date
        and terminal.get("candidate") == _HOLDING_TOP10_MODEL_NAME
    ):
        record["terminal_candidate"] = _HOLDING_TOP10_MODEL_NAME
        record["terminal_capture_phase"] = terminal.get("capture_phase") or ""
        record["terminal_captured_at"] = terminal.get("captured_at") or ""
        record["terminal_formula_version"] = terminal.get("formula_version") or ""
        terminal_beta = safe_finite(terminal.get("display_beta"))
        if (
            diff_display is not None
            and str(matched.get("display_source") or "").startswith("持仓穿透·校准")
            and str(terminal.get("display_source") or "").startswith("持仓穿透·校准")
            and terminal.get("display_candidate") == _HOLDING_TOP10_AMP_MODEL_NAME
            and terminal.get("display_formula_version") == _HOLDING_TOP10_AMP_FORMULA_VERSION
            and terminal_beta is not None
        ):
            record.update({
                "terminal_display_candidate": _HOLDING_TOP10_AMP_MODEL_NAME,
                "terminal_display_formula_version": _HOLDING_TOP10_AMP_FORMULA_VERSION,
                "terminal_display_beta": round(terminal_beta, 6),
                "terminal_display_bias_exception_used": bool(
                    terminal.get("display_bias_exception_used")
                ),
            })
    if isinstance(matched.get("display_source"), str):
        record["display_source"] = matched["display_source"]
    # v1.12.43:三指数 canary 展示槽的来源证据(公式版本 + 权重 + 训练末日)随有效展示误差固化;
    # 训练口径 source / diff 仍是现行 fit。整组不合法就不写,不做半组猜测(同 amp 段)。
    if (
        diff_display is not None
        and str(matched.get("source") or "") == "拟合"
        and matched.get("display_source") == _CONVERTIBLE_MIX_DISPLAY_SOURCE
        and _convertible_mix.display_model_ok(matched.get("display_model"))
    ):
        _model = matched["display_model"]
        record["display_model"] = {
            "candidate": _model["candidate"],
            "formula_version": _model["formula_version"],
            "weights": {key: _model["weights"][key] for key in _convertible_mix.LEGS},
            "history_end": _model["history_end"],
        }
    # v1.15.2:记账台候选展示槽的来源证据(实例、候选、公式版本、参数代次、第几段开关)随有效展示误差固化;
    # 训练口径 source / diff 仍是现行算法。身份、标签、来源证据三项成组成立才写来源证据;只要有一项表明
    # 接管过而三项不成组(来源证据缺损、公式版本已不被认可、身份对不上),这条展示误差说不清是谁的——
    # 身份记成 invalid,任何一段统计都不收它,更不能被当成现行算法的展示。
    if diff_display is not None and _champion_model.claims_takeover(matched):
        # 明写一个标记:之后不论标签、身份、来源证据哪一项再缺损,这一行都认得出是接管过的。
        record["display_taken_over"] = True
        if _champion_model.takeover_group_ok(matched):
            record["display_model"] = dict(matched["display_model"])
        else:
            record["display_policy_version"] = _DISPLAY_POLICY_INVALID_VERSION
        # 现行算法这一天本来要展示的值:候选接管期间它照常记账,回退时用它与候选比。整组可用才写
        # (与候选自己的证据是否成组无关:它是现行算法的值)。
        _base_rate = safe_finite(matched.get("base_display_rate"))
        _base_source = matched.get("base_display_source")
        _base_diff = safe_finite(_base_rate - off) if _base_rate is not None else None
        if (
            _base_diff is not None
            and not isinstance(matched.get("base_display_rate"), bool)
            and isinstance(_base_source, str) and _base_source
            and not _champion_model.is_champion_source(_base_source)
        ):
            record["est_display_base"] = round(_base_rate, 4)
            record["diff_display_base"] = round(_base_diff, 4)
            record["display_source_base"] = _base_source
    # v1.9.43:amp 槽的 raw/display 来源必须整组合法才固化；脏字段不做半组猜测。
    display_beta = safe_finite(matched.get("display_beta"))
    raw_fingerprint = str(matched.get("raw_basket_fingerprint") or "").strip()
    if (
        diff_display is not None
        and str(matched.get("source") or "").startswith("持仓穿透")
        and str(matched.get("display_source") or "").startswith("持仓穿透·校准")
        and matched.get("raw_candidate") == _HOLDING_TOP10_MODEL_NAME
        and matched.get("raw_formula_version") == _HOLDING_TOP10_FORMULA_VERSION
        and raw_fingerprint
        and matched.get("display_candidate") == _HOLDING_TOP10_AMP_MODEL_NAME
        and matched.get("display_formula_version") == _HOLDING_TOP10_AMP_FORMULA_VERSION
        and display_beta is not None
    ):
        record.update({
            "raw_candidate": _HOLDING_TOP10_MODEL_NAME,
            "raw_formula_version": _HOLDING_TOP10_FORMULA_VERSION,
            "raw_basket_fingerprint": raw_fingerprint,
            "display_candidate": _HOLDING_TOP10_AMP_MODEL_NAME,
            "display_formula_version": _HOLDING_TOP10_AMP_FORMULA_VERSION,
            "display_beta": round(display_beta, 6),
            "display_bias_exception_used": bool(
                matched.get("display_bias_exception_used")
            ),
        })
    history.append(record)
    # 按净值日保留最新 N 个独立日期(A 批,见 _retain_latest_window);JSON 持久化仍是 list。
    entry["error_history"] = _retain_latest_window(history)
    # M2:同一槽位携带的候选快照随主配对一起逐候选累积。三条配对分支(延迟/act/主)都经
    # 本函数 → 一处 hook 全覆盖,且与 error_history 用同一 nav_date 槽、同一 official rate。
    record_candidate_errors(
        entry,
        nav_date,
        off,
        matched.get("candidates"),
        candidate_versions=matched.get("candidate_versions"),
    )
    # v1.8.0:影子锚候选误差搭同一条配对机械(同 nav_date 槽 / 同 official),记进独立 shadow_errors。
    record_shadow_errors(entry, nav_date, off, matched.get("shadow"))
    # 非锚模型影子候选(如 holding_top10)不进 shadow_errors,避免被当成 qt_code 晋升锚。
    record_model_shadow_errors(entry, nav_date, off, matched.get("model_shadow"))
    pending.pop(nav_date, None)
    if not pending:
        entry.pop("pending_estimates", None)
    return True


def record_candidate_errors(
    entry,
    nav_date,
    official_rate,
    candidates,
    *,
    candidate_versions=None,
):
    """把候选快照逐候选与 official 配对,累积到 entry['candidate_errors'][method]。

    由 record_error_history 在主配对成功(pop 槽位前)调用 —— candidates 即
    pending[nav_date]['candidates'](估值时快照,raw 未减 offset),形如
    {"fit": 0.3}(旧槽里可能还带 gsz / hybrid 两个键,忽略)。只记录注册表里证据在估值缓存的候选;
    缺失 / 非 dict / 某候选 None 或非有限数 → 跳过该候选(向后兼容老 pending 无此键)。
    official_rate 调用方已解析,这里再守一层有限性。每候选滚动保留近 _ERROR_HISTORY_MAX 条。
    详见 docs/LOGIC.md §十.6(误差驱动择源)。
    """
    ensure_candidate_formula_versions(entry)
    if not isinstance(candidates, dict) or not candidates:
        return
    off = safe_finite(official_rate)
    if off is None:
        return
    date_str = f"{nav_date[:4]}-{nav_date[4:6]}-{nav_date[6:8]}" if len(nav_date) == 8 else nav_date
    tables = entry.get("candidate_errors")
    if not isinstance(tables, dict):
        tables = {}
    touched = False
    versions = candidate_versions if isinstance(candidate_versions, dict) else {}
    for method in registry.cache_evidence_methods():
        raw = candidates.get(method)
        if raw is None:
            # This pending slot has no snapshot for the method.  In particular, after a
            # future per-method formula bump an old gsz-only slot must not clear a newly
            # accumulated fit branch merely because its candidate_versions map lacks fit.
            continue
        expected_version = _CANDIDATE_FORMULA_VERSIONS[method]
        grandfather_version = _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS[method]
        raw_version = versions.get(method, grandfather_version)
        version = raw_version.strip() if isinstance(raw_version, str) else ""
        lst = tables.get(method)
        if not isinstance(lst, list):
            lst = []
        # formula_version 是 active candidate evidence 的失效轴。存量无字段 grandfather；
        # 一旦看见明确的其他版本就只清本候选,不牵连另外两张表。
        if any(
            isinstance(row, dict)
            and row.get("formula_version") not in (None, expected_version)
            for row in lst
        ):
            lst = []
            tables.pop(method, None)
            touched = True
        # 脏/未知版本快照不得进入当前证据。active 表的异版本已由
        # ensure_candidate_formula_versions / 上方分支清理；一枚迟到的旧
        # pending 只能被拒绝，不得反向删掉已重攒的当前版本证据。
        if version != expected_version:
            continue
        est = safe_finite(raw)
        if est is None:
            continue
        # v1.9.26:差值溢出只跳过**该候选**,同槽其他候选照常累积。
        diff = safe_finite(est - off)
        if diff is None:
            continue
        lst.append({
            "date": date_str,
            "est": round(est, 4),
            "official": round(off, 4),
            "diff": round(diff, 4),
            "formula_version": version,
        })
        tables[method] = _retain_latest_window(lst)
        touched = True
    if touched:
        entry["candidate_errors"] = tables


def record_shadow_errors(entry, nav_date, official_rate, shadow):
    """把影子锚候选快照逐候选锚与 official 配对,累积到 entry['shadow_errors'][qt_code]。

    v1.8.0 影子锚锦标赛:由 record_error_history 在主配对成功(pop 槽位前)调用 —— shadow 即
    pending[nav_date]['shadow'](估值时每个候选锚的 would-be fit raw 涨幅),形如
    {"sz399987": 0.42, "sh000300": 0.31}。结构与 candidate_errors 完全同(只是 key 是 qt_code),
    故 recent_candidate_mae 等近窗统计可直接复用读 shadow_errors[qt]。
    缺失 / 非 dict / 某候选 None 或非有限数 → 跳过该候选。每候选锚滚动保留近 _ERROR_HISTORY_MAX 条。

    v1.8.11 失效轴:每条新样本携带 formula_version(_SHADOW_ERRORS_FORMULA_VERSION,
    = would-be 涨幅的 fit+FX 计算拓扑版本)。某候选锚表内混有**其他版本**条目(不含
    grandfather 的无字段存量条目)→ 该锚清表重攒,旧口径样本不与新口径混算 MAE。
    换锚清整表仍归 monitor._override_anchor,本轴只管「口径变、锚没变」的情形。
    """
    if not isinstance(shadow, dict) or not shadow:
        return
    off = safe_finite(official_rate)
    if off is None:
        return
    date_str = f"{nav_date[:4]}-{nav_date[4:6]}-{nav_date[6:8]}" if len(nav_date) == 8 else nav_date
    tables = entry.get("shadow_errors")
    if not isinstance(tables, dict):
        tables = {}
    touched = False
    for qt, raw in shadow.items():
        if raw is None:
            continue
        est = safe_finite(raw)
        if est is None:
            continue
        # v1.9.26:同 record_candidate_errors —— 差值溢出只跳过该候选锚。
        diff = safe_finite(est - off)
        if diff is None:
            continue
        lst = tables.get(qt)
        if not isinstance(lst, list):
            lst = []
        # v1.8.11 失效轴:表内出现非当前版本(且非 grandfather 的无字段存量条目)→ 该锚清表重攒。
        if any(
            isinstance(x, dict) and x.get("formula_version") not in (None, _SHADOW_ERRORS_FORMULA_VERSION)
            for x in lst
        ):
            lst = []
        lst.append({
            "date": date_str,
            "est": round(est, 4),
            "official": round(off, 4),
            "diff": round(diff, 4),
            "formula_version": _SHADOW_ERRORS_FORMULA_VERSION,
        })
        tables[qt] = _retain_latest_window(lst)
        touched = True
    if touched:
        entry["shadow_errors"] = tables


def rolling_amplitude_beta(errors, recent_n=_CANDIDATE_ERROR_RECENT_N,
                           min_samples=_AMP_BETA_MIN_SAMPLES):
    """影子模型滚动幅度校准系数(v1.9.13 #3):零截距回归 β = Σ(est·official)/Σ(est²)。

    errors:model_shadow_errors[model] 样本表(每条含 est/official)。近窗按 date 降序取
    (与 _recent_finite_values 同口径),成对有限样本 ≥ min_samples 才出值。方向反了
    (β ≤ 0)或 Σest² = 0 → None(不校准);clamp [_AMP_BETA_MIN, _AMP_BETA_MAX] 防
    小样本爆系数。持仓穿透篮子覆盖 ~40% 净值 → 幅度系统性缩水(017730 幅度比 0.352),
    β 有结构性解释(≈ 1/披露覆盖率),不是纯拟合。
    """
    if not isinstance(errors, list) or not errors:
        return None
    dated = []
    for idx, e in enumerate(errors):
        if not isinstance(e, dict):
            continue
        est = safe_finite(e.get("est"))
        off = safe_finite(e.get("official"))
        if est is None or off is None:
            continue
        # v1.10.13 同类扫描:与 `_recent_finite_values` 同一个取窗排序键,`str(...)` 兜底会让
        # int / dict 的脏 date 排到真日期**之后**(降序即「最新」),挤占 β 的近窗样本位。
        dated.append((normalized_date(e.get("date")) or "", idx, est, off))
    dated.sort(key=lambda t: (t[0], t[1]), reverse=True)
    pairs = dated[:recent_n]
    if len(pairs) < min_samples:
        return None
    denom = sum(est * est for _, _, est, _ in pairs)
    if denom <= 0:
        return None
    beta = sum(est * off for _, _, est, off in pairs) / denom
    if not math.isfinite(beta) or beta <= 0:
        return None
    return max(_AMP_BETA_MIN, min(beta, _AMP_BETA_MAX))


def _dated_rows_asc(errors):
    """误差表 → 按净值日**升序**的 [(day, row), ...]:date 走 `normalized_date`,缺 / 脏 date 的
    行整行排除(定位不了时间轴),同日多行按 append 序后来者覆盖(读侧既有语义,与
    `_fit_amp_dated_pairs` / `_recent_finite_values` 一致)。
    幅度 β 的「严格早于目标日」前缀在 record 侧(`record_model_shadow_errors`)与回放侧
    (`amplitude_calibrated_dated_diffs`)共用本函数,保证两边同算法。"""
    if not isinstance(errors, list):
        return []
    by_date = {}
    for row in errors:
        if not isinstance(row, dict):
            continue
        day = normalized_date(row.get("date"))
        if day is None:
            continue
        by_date[day] = row
    return [(day, by_date[day]) for day in sorted(by_date)]


def amplitude_calibrated_dated_diffs(errors):
    """样本表逐条 forward 回放幅度校准误差(v1.9.14):第 i 条用**前缀样本**(errors[:i],
    与 record 侧 diff_amp 完全同算法/同语义)学 β,返回 [(date, est×β − official), ...],
    仅含 β 可用条(前 _AMP_BETA_MIN_SAMPLES 条冷启动天然缺席)。

    供中选后 band / 残差 MAE 使用 —— 校准输出(rate×β)必须配校准口径的不确定性,
    raw diffs 会把 band 撑到上限(017730 raw MAE 2.29 vs 校准后 0.91)。零 in-sample
    泄漏:每条的 β 只来自它之前的样本,与 2026-07-21 反推口径一致。

    A 批 review P1-1 同类:「之前」按**净值日**而不是 append 位置 —— 补配会把旧日追加到表尾,
    `errors[:i]` 前缀就会含未来日期。与 `_fit_amp_dated_pairs` 同口径:缺 / 脏 date 的行整行
    排除(定位不了时间轴,既不作目标条也不进前缀),同日多行按 append 序后来者覆盖(读侧既有
    语义;写侧 `_retain_latest_window` 已保证表内同日只剩一条),再按日期升序做严格前缀。
    与 record 侧 `record_model_shadow_errors` 的 diff_amp **同算法**(同一 `_dated_rows_asc`
    前缀);但补配把一个中间日期写进表之后,它之后各日的回放前缀会多出这条 —— 数值可以与当时
    record 的 diff_amp 不同。这是方案 §3.2「新增历史标签可以影响此后的模型学习,不可伪称它
    当时已被使用」的正常含义:record 侧字段记录「当时实际用了什么」,本函数回答「按现在的
    历史回放会怎样」;两者都不含目标日当天或之后的样本。
    """
    out = []
    if not isinstance(errors, list):
        return out
    ordered = [row for _day, row in _dated_rows_asc(errors)]
    for i, e in enumerate(ordered):
        beta = rolling_amplitude_beta(ordered[:i])
        if beta is None:
            continue
        est = safe_finite(e.get("est"))
        off = safe_finite(e.get("official"))
        if est is None or off is None:
            continue
        # v1.9.26:校准后残差溢出 → 跳过该条(与 β 不可用的冷启动条同样缺席),
        # 不让 inf 进入 band / 残差 MAE 的样本序列。
        calibrated = safe_finite(est * beta - off)
        if calibrated is None:
            continue
        # v1.10.13 同类扫描:日期标签与 `_dated_diff_map` / `_recent_finite_values` 统一归一,
        # 下游(holding_candidate 的 amp_by_date)才不会拿到一个 `str()` 造出来的伪日期。
        out.append((normalized_date(e.get("date")) or "", round(calibrated, 4)))
    return out


def _fit_amp_dated_pairs(errors):
    """candidate_errors['fit'] → **按独立日期升序去重**的 [(date, est, official), ...]。

    ★ 必须按日期排序而非吃 append 序:仓库其他取窗口径(`_recent_finite_values` /
    `comparable_dated_diffs`)早已承认 stale write / 回填会打乱 append 顺序。而 β 的语义是
    「用这一天**之前**的历史学系数」,append 序错乱会把未来样本喂进前缀 = 前视泄漏,正是
    幅度校准最不能犯的错。

    ★★ 排序**不足以**防泄漏,还必须按日期**去重**(codex review 实测):同一 nav_date 若有两条
    记录(重复配对 / 回填),排序后第二条的前缀 `pairs[:i]` 会含第一条 —— 那是**同一天的官净**,
    拿它学 β 再去估这一天,就是前视泄漏(实测残差 0 → 16)。同日按**后来者覆盖**(与
    `_recent_finite_values`「同日 append 序后来者优先」同语义)。
    去重同时修正窗口语义:`recent_n` 数的必须是**独立日期**,否则「最近 10 个原始候选日期」
    实际可能只有 9 天。

    缺 date 的条目**直接丢弃**,不是「按最旧处理」—— 它在时间轴上无法定位,排到最前就会作为
    伪历史参与所有后续日期的前缀学习(实测:一条 est=99 的无日期脏记录会污染整表 β)。
    ★ v1.10.13 同类扫描:上面这条纪律要成立,判据必须是 `normalized_date` 而不是
    `str(...).strip()` —— 后者把 `{"a": 1}` 变成非空串 `"{'a': 1}"`,它**不是**「缺 date」,
    于是照样进表、照样参与前缀学习,正是这条 docstring 要防的伪历史;同理 int `20260901`
    与另一条 `"2026-09-01"` 会被当成两天,去重(防前视泄漏)因此失效。
    """
    if not isinstance(errors, list) or not errors:
        return []
    by_date = {}
    for e in errors:
        if not isinstance(e, dict):
            continue
        date_str = normalized_date(e.get("date"))
        if not date_str:
            continue
        est = safe_finite(e.get("est"))
        off = safe_finite(e.get("official"))
        if est is None or off is None:
            continue
        by_date[date_str] = (est, off)
    return [(d, est, off) for d, (est, off) in sorted(by_date.items())]


def _fit_amp_beta_from_pairs(pairs, recent_n, min_samples):
    """已排序 (date, est, official) 序列 → fit 侧 applied β,不合格返 None。

    零截距回归 β = Σ(est·official)/Σ(est²),与 `rolling_amplitude_beta` 同公式但**门控不同**
    (见 constants 的 v1.9.27 段):样本 ≥8、上界 `_FIT_AMP_BETA_REJECT_AT` **拒绝**、下界
    `_FIT_AMP_BETA_FLOOR` clamp。★ 越界比较用**未舍入**的 raw β —— 先 round 再比会把
    0.9996 误判成 1.0 越界,把本该生效的日子刷掉。
    """
    window = pairs[-recent_n:] if recent_n else list(pairs)
    if len(window) < min_samples:
        return None
    denom = safe_finite(sum(est * est for _, est, _ in window))
    if denom is None or denom <= 0:
        return None
    numer = safe_finite(sum(est * off for _, est, off in window))
    if numer is None:
        return None
    raw = safe_finite(numer / denom)


    if raw is None or raw <= 0 or raw >= _FIT_AMP_BETA_REJECT_AT:
        return None
    return max(_FIT_AMP_BETA_FLOOR, raw)


def fit_amplitude_beta(errors, recent_n=_FIT_AMP_RECENT_N,
                       min_samples=_FIT_AMP_MIN_SAMPLES):
    'fit 候选 per-fund 幅度校准系数。'
    return _fit_amp_beta_from_pairs(_fit_amp_dated_pairs(errors), recent_n, min_samples)


def fit_amplitude_forward_residuals(errors, recent_n=_FIT_AMP_RECENT_N,
                                    min_samples=_FIT_AMP_MIN_SAMPLES):
    '严格前向回放,只返回 **β 真正生效日** 的 [(date, est×β − official), ...]。'
    pairs = _fit_amp_dated_pairs(errors)
    if not pairs:
        return []
    window_start = max(0, len(pairs) - recent_n) if recent_n else 0
    out = []
    for i in range(window_start, len(pairs)):
        date_str, est, off = pairs[i]
        # 前缀取**全局** pairs[:i](完整历史),不是窗口内切片 —— 见上面纪律 1。
        beta = _fit_amp_beta_from_pairs(pairs[:i], recent_n, min_samples)
        if beta is None:
            continue
        resid = safe_finite(est * beta - off)
        if resid is None:
            continue
        out.append((date_str, round(resid, 4)))
    return out


def fit_amplitude_mae(errors, recent_n=_FIT_AMP_RECENT_N,
                      min_samples=_FIT_AMP_MIN_SAMPLES):
    """(fit_amp_mae, fit_amp_n):校准口径近窗 MAE 与其**生效日**样本数。

    样本不足 `_FIT_AMP_MAE_MIN_SAMPLES` 时 MAE 返 None(n 照实返回),调用方须保守沿用
    raw fit_mae —— 这是「校准后残差可以替代 raw 判质量」的验证门槛,不能因为想早点用上
    就放宽。n 同时透出给前端/诊断识别样本量。
    """
    resid = fit_amplitude_forward_residuals(errors, recent_n, min_samples)
    n = len(resid)
    if n < _FIT_AMP_MAE_MIN_SAMPLES:
        return None, n
    mae = finite_mean([abs(v) for _, v in resid])
    return (round(mae, 4) if mae is not None else None), n


def record_model_shadow_errors(entry, nav_date, official_rate, model_shadow):
    """把非锚模型影子快照与 official 配对,累积到 entry['model_shadow_errors'][model]。

    model_shadow 来自 pending[nav_date]['model_shadow'],形如:
    {"holding_top10": {"rate": 0.42, "formula_version": "...", "quote_coverage_ratio": 0.7}}
    它与 shadow_errors 分表,因为 key 不是 qt_code,不得进入锚晋升/健康建议链路。

    v1.9.13 #3:append 前用**既有同版本样本**(不含本条,pure forward)学滚动幅度
    β(rolling_amplitude_beta),非 None 时给新样本附 amp_beta / est_amp / diff_amp
    可选诊断字段 —— 评估工具据此对比校准前后前向 MAE;老样本无此键向后兼容,
    不动 est/diff 主语义故 formula_version 不升(升版会清历史)。

    2026-10:模型按 `_MODEL_SHADOW_FORMULA_VERSIONS` 逐个配对;各模型额外的原始字段按
    `_MODEL_SHADOW_EXTRA_*_FIELDS` 白名单复制(如 anchor_iopv 的 iopv / ref_nav / anchor)。
    身份绑定:holding_top10_v2 按当前披露篮子指纹(`_MODEL_SHADOW_FINGERPRINT_BOUND`)、anchor_iopv
    按当前 strategy.anchor(`_MODEL_SHADOW_ANCHOR_BOUND`)—— 快照身份与当前不符即拒收,追加时只保留
    同身份旧行,表内永远只有一个身份的样本。
    """
    if not isinstance(model_shadow, dict) or not model_shadow:
        return
    off = safe_finite(official_rate)
    if off is None:
        return
    date_str = f"{nav_date[:4]}-{nav_date[4:6]}-{nav_date[6:8]}" if len(nav_date) == 8 else nav_date
    tables = entry.get("model_shadow_errors")
    if not isinstance(tables, dict):
        tables = {}
    touched = False
    for model, snapshot in model_shadow.items():
        expected_version = _MODEL_SHADOW_FORMULA_VERSIONS.get(model)
        if not expected_version or not isinstance(snapshot, dict):
            continue
        raw_version = snapshot.get("formula_version")
        # v1.9.26:非字符串 formula_version(手改 cache 塞数值 / 容器)原先 .strip()
        # 直接 AttributeError,把整条盘后配对链打断;非 str 一律视同「版本不匹配」,
        # 走下面既有的清表分支,与真正的旧版本样本同等处理。
        version = raw_version.strip() if isinstance(raw_version, str) else ""
        if version != expected_version:
            # A 批 review P1-2:与 record_candidate_errors 同口径 —— 槽里的快照是旧 / 脏版本
            # 时**只拒绝这枚快照**,不动当前表。旧写法 `tables.pop(model)` 在 append 序世界里
            # 等价于「代码升版后首次配对清旧表」,但补配会把迟到的旧 pending 送到**新版表已经
            # 重新攒好**之后,再 pop 就是旧槽反向清空新公式证据(方案 §3.2 明令禁止)。
            # 表内异版本行的清理仍由下方「表内出现非当前版本 → 该模型清表重攒」分支负责。
            continue
        est = safe_finite(snapshot.get("rate"))
        if est is None:
            continue
        diff = safe_finite(est - off)
        if diff is None:
            continue
        bound_fingerprint = ""
        if model in _MODEL_SHADOW_FINGERPRINT_BOUND:
            bound_fingerprint = str(snapshot.get("basket_fingerprint") or "").strip()
            if not bound_fingerprint or bound_fingerprint != _current_model_fingerprint(entry, model):
                continue
        bound_anchor = ""
        if model in _MODEL_SHADOW_ANCHOR_BOUND:
            raw_anchor = snapshot.get("anchor")
            bound_anchor = raw_anchor.strip() if isinstance(raw_anchor, str) else ""
            if not bound_anchor or bound_anchor != _current_strategy_anchor(entry):
                continue
        lst = tables.get(model)
        if not isinstance(lst, list):
            lst = []
        # Formula version is the invalidation axis. When code writes a new version,
        # discard only this model's stale branch before appending the new sample.
        if any(isinstance(e, dict) and e.get("formula_version") not in (None, version) for e in lst):
            lst = []
        if bound_fingerprint:
            lst = [
                e for e in lst
                if isinstance(e, dict)
                and str(e.get("basket_fingerprint") or "").strip() == bound_fingerprint
            ]
        if bound_anchor:
            lst = [
                e for e in lst
                if isinstance(e, dict)
                and isinstance(e.get("anchor"), str)
                and e["anchor"].strip() == bound_anchor
            ]
        record = {
            "date": date_str,
            "est": round(est, 4),
            "official": round(off, 4),
            "diff": round(diff, 4),
            "formula_version": version,
        }
        for key in (
            "quote_coverage_ratio",
            "fresh_quote_coverage_ratio",
            "quote_refresh_oldest_ts",
            "nav_covered_pct",
            "disclosed_nav_pct",
        ):
            val_f = safe_finite(snapshot.get(key))
            if val_f is not None:
                record[key] = round(val_f, 4)
        basket_nav_date = snapshot.get("basket_nav_date")
        if basket_nav_date:
            record["basket_nav_date"] = str(basket_nav_date)
        basket_fingerprint = str(snapshot.get("basket_fingerprint") or "").strip()
        if basket_fingerprint:
            record["basket_fingerprint"] = basket_fingerprint
        for key in _MODEL_SHADOW_EXTRA_NUMERIC_FIELDS.get(model, ()):
            val_f = safe_finite(snapshot.get(key))
            if val_f is not None:
                record[key] = round(val_f, 6)
        for key in _MODEL_SHADOW_EXTRA_TEXT_FIELDS.get(model, ()):
            text = snapshot.get(key)
            if isinstance(text, str) and text.strip():
                record[key] = text.strip()
        for key in _MODEL_SHADOW_EXTRA_LIST_FIELDS.get(model, ()):
            items = snapshot.get(key)
            if isinstance(items, list) and all(isinstance(item, str) for item in items):
                record[key] = list(items)
        # v1.9.13 #3:滚动幅度校准 —— β 只从既有样本(lst,不含本条)学,pure forward;
        # 样本不足 / 反向 → 不附字段(评估工具按键存在消费,宁缺勿错)。
        # A 批 review P1-1:「既有」必须按**日期**而不是 append 位置 —— 补配旧日时表里已有
        # 更新的日期,拿全表学 β 就是用未来官净评旧日,前向指标被污染。只取严格早于本条净值日
        # 的合法日期行;缺 / 脏 date 无法证明在目标日之前,一并排除。
        _target_day = normalized_date(date_str)
        _prior_rows = (
            [row for day, row in _dated_rows_asc(lst) if day < _target_day]
            if _target_day is not None else []
        )
        amp_beta = rolling_amplitude_beta(_prior_rows)
        if amp_beta is not None:
            # v1.9.26:校准值 / 校准残差任一溢出 → 三个诊断字段整组不写(评估工具按键
            # 存在消费,半组或 inf 比缺席更坏)。
            est_amp = safe_finite(est * amp_beta)
            diff_amp = safe_finite(est_amp - off) if est_amp is not None else None
            if diff_amp is not None:
                record["amp_beta"] = round(amp_beta, 4)
                record["est_amp"] = round(est_amp, 4)
                record["diff_amp"] = round(diff_amp, 4)
        tables[model] = _retain_latest_window(lst + [record])
        touched = True
    if touched:
        if tables:
            entry["model_shadow_errors"] = tables
        else:
            entry.pop("model_shadow_errors", None)


def _recent_finite_values(errors, recent_n, key):
    """误差表近 recent_n 条里 key 字段为有限数的 signed 值列表(date 降序取窗)。

    v1.8.11 引入(时为 diff 专用):近窗按 date 降序取(与 quality._finite_dated_diffs /
    candidate_win_rates 同口径),不再假设 append 顺序即时间序 —— stale write / 回填会打乱
    append 序,取「列表尾部」可能把旧样本当最新窗口喂给误差驱动择源 / 影子锦标赛。缺 date
    的条目按最旧处理;同日按 append 序后来者优先(保持旧「尾部最新」语义),用原始下标作
    次级键实现。v1.9.13 #2 泛化 key(diff / official 共用同一取窗口径)。
    v1.10.13:date 走 `normalized_date` —— 旧的 `str(...)` 兜底会把 int `20260901` 与
    紧凑串排到 `"2026-09-08"` **之后**(`-` < `0`),脏行反而占住「最新」窗口;非 str
    一律判无效落 `""`,与 docstring 既有的「缺 date 按最旧处理」同一路。
    """
    if not isinstance(errors, list) or not errors:
        return []
    dated = []
    for idx, e in enumerate(errors):
        if not isinstance(e, dict):
            continue
        v = safe_finite(e.get(key))
        if v is None:
            continue
        dated.append((normalized_date(e.get("date")) or "", idx, v))
    dated.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [v for _, _, v in dated[:recent_n]]


def _recent_finite_diffs(errors, recent_n):
    """候选误差表近 recent_n 条里 diff 为有限数的 signed 值列表(MAE / bias 共用)。"""
    return _recent_finite_values(errors, recent_n, "diff")


def recent_candidate_mae(errors, recent_n=_CANDIDATE_ERROR_RECENT_N, min_samples=_CANDIDATE_ERROR_MIN_SAMPLES):
    """某候选近窗口实测 MAE(abs diff 均值,pp);样本不足返回 None。

    errors:cache[code]['candidate_errors'][method] 列表(每条含 diff)。取近 recent_n 条里
    diff 为有限数的样本,数量 ≥ min_samples 才出均值,否则 None。
    min 默认 _CANDIDATE_ERROR_MIN_SAMPLES=8,见 constants 说明。
    """
    diffs = _recent_finite_diffs(errors, recent_n)
    if len(diffs) < min_samples:
        return None
    # v1.9.26:样本各自有限 ≠ 和有限 —— 聚合出口再守一道,非有限归「不可用」(同样本不足)。
    return finite_mean([abs(v) for v in diffs])


def _dated_diff_map(errors):
    """误差表 → {date: diff}(仅带**合法** date 且 diff 为有限数的条目;同日后写覆盖 =
    append 序后来者优先,与 _recent_finite_diffs 的同日次级键语义一致)。
    共同日期比较(v1.9.3 #3)的原料。

    v1.10.13:date 走 `normalized_date`。这里产出的是**共同日期窗口的配对键**,旧的
    `str(...)` 兜底会让 `{"a": 1}` 变成一个能参与交集的伪日期,int `20260901` 与
    另一表的 `"2026-09-01"` 又互不相认(真同日反被拆成两天)。非法 date 一律跳过。"""
    if not isinstance(errors, list):
        return {}
    out = {}
    for e in errors:
        if not isinstance(e, dict):
            continue
        d = normalized_date(e.get("date"))
        if not d:
            continue
        v = safe_finite(e.get("diff"))
        if v is None:
            continue
        out[d] = v
    return out


def comparable_candidate_stats(tables, recent_n=_CANDIDATE_ERROR_RECENT_N, min_samples=_CANDIDATE_ERROR_MIN_SAMPLES):
    """多候选「共同日期窗口」统计(v1.9.3 #3;codex round-2 P2 去字典序淘汰)。
    tables={key: 误差表};返回 {key: (mae, bias, n)} 或 {}。

    各候选各取自己近窗算 MAE 直接横比是伪比较 —— 两表日期可以完全不重叠(纯函数探针实证:
    gsz 只有 1 月样本、fit 只有 2 月样本,旧 selector 仍"选出"gsz)。本函数只在**全体参与 key
    的共同日期**(按日期降序取近 recent_n 个,数量 ≥ min_samples)上算 MAE / signed bias。

    两步,只按证据、绝不按 key 名淘汰(codex round-2 P2:旧版共同日期凑不齐时按
    (覆盖数, key 字典序) 逐个淘汰,平手时 winner 随 key 名改变 —— 那是丢掉一份合格证据,
    不是同窗比较):
      1. 资格预筛:候选**自身**带日期有效样本 < min_samples → 剔除(证据不足,证据行为);
      2. 合格候选(≥2)求统一共同窗口:凑不齐 ≥ min_samples → 返回 {}(不可比,调用方回退
         现状阶梯),不再淘汰到能凑齐为止。
    返回的所有 key 共享同一窗口,可直接横比。
    """
    seqs = comparable_dated_diffs(tables, recent_n=recent_n, min_samples=min_samples)
    out = {}
    for k, seq in seqs.items():
        diffs = [v for _, v in seq]
        mae = finite_mean([abs(v) for v in diffs])
        bias = finite_mean(diffs)
        # v1.9.26:聚合溢出 → **剔除该候选**(它的证据算不出可用统计量),与上面「自身有效
        # 样本不足即剔除」同性质;剩下的 key 仍共享同一窗口,横比前提不破。
        if mae is None or bias is None:
            continue
        out[k] = (mae, bias, len(diffs))
    return out


def comparable_dated_diffs(tables, recent_n=_CANDIDATE_ERROR_RECENT_N, min_samples=_CANDIDATE_ERROR_MIN_SAMPLES):
    """共同日期窗口的带日期误差序列(v1.9.6 P2-1,从 comparable_candidate_stats 抽出的底层)。

    资格/窗口构造与 comparable_candidate_stats 完全同(它已改为本函数薄壳):自身有效样本
    ≥ min_samples 的候选求统一共同日期窗口(近 recent_n 个,数量 ≥ min_samples),凑不齐返 {}。
    返回 {key: [(date, diff), ...]},窗口内按日期**升序**(滚动打分需要时间正序);所有 key
    共享同一窗口,可直接横比。
    """
    maps = {}
    for k, errors in (tables or {}).items():
        m = _dated_diff_map(errors)
        if len(m) >= min_samples:
            maps[k] = m
    if len(maps) < 2:
        return {}
    common = set.intersection(*(set(m) for m in maps.values()))
    window = sorted(common, reverse=True)[:recent_n]
    if len(window) < min_samples:
        return {}
    window_asc = sorted(window)
    return {k: [(d, m[d]) for d in window_asc] for k, m in maps.items()}


def latest_sample_date(errors):
    """误差表最新样本日(ISO YYYY-MM-DD,字典序 = 时间序);无**合法**日期样本返回 None。

    v1.10.13 同类扫描:旧的 `str(e.get("date"))` 会把 `{"a": 1}` 变成 `"{'a': 1}"`,
    `{`(0x7B)大于任何数字 → 它稳稳当上 `max`,随后 `date.fromisoformat` 抛 ValueError,
    `sample_date_lag_days` 返回 None = 「无法判定不拦截」—— 一条脏行就能悄悄关掉
    影子锦标赛的 staleness 闸。改用 `normalized_date` 后脏行直接不参与取最大。
    """
    if not isinstance(errors, list):
        return None
    dates = [
        d for d in (
            normalized_date(e.get("date")) for e in errors if isinstance(e, dict)
        ) if d
    ]
    return max(dates) if dates else None


def latest_valid_sample_date(errors, min_samples=1):
    """**有效**样本(合法 date + 有限 diff,与 `_dated_diff_map` / 共同日期窗口同口径)的
    最新日期,返回 `datetime.date`;有效样本不足 `min_samples`、或没有一条日期能解析时返回 None。

    与 `latest_sample_date` 的区别:那个只看 date 合法(供影子锦标赛判「候选锚还有没有报价」),
    这个要求该行真能进共同日期窗口 —— 误差驱动择源的相对陈旧度基准(v1.10.16 C 批)只能由
    「够资格参评」的候选提供:只有一条新样本、或新样本 diff 非有限的候选,不能借一条伪新鲜行
    当时间基准把其他候选挤掉。`normalized_date` 已过真实日历,`fromisoformat` 的 ValueError
    只是防御(伪日期不参与取最大,绝不关闭闸)。
    """
    dated = _dated_diff_map(errors)
    if len(dated) < max(1, int(min_samples)):
        return None
    days = []
    for key in dated:
        try:
            days.append(date.fromisoformat(key))
        except ValueError:
            continue
    return max(days) if days else None


def sample_date_lag_days(base_errors, cand_errors):
    """候选最新样本比基线最新样本落后的天数(正 = 落后)。

    任一侧无带日期样本 / 日期解析失败返回 None(调用方按「无法判定」不拦截)。
    影子锦标赛 / 自动晋升的排名前 staleness 过滤共用(codex v1.9.3 round-1 P1:
    停报价候选借旧窗胜出,必须在排名**之前**滤掉,不能选完唯一 winner 再守门退出)。
    """
    base_latest = latest_sample_date(base_errors)
    cand_latest = latest_sample_date(cand_errors)
    if not base_latest or not cand_latest:
        return None
    try:
        return (date.fromisoformat(base_latest) - date.fromisoformat(cand_latest)).days
    except ValueError:
        return None


def baseline_common_stats(base_errors, cand_tables, recent_n=_CANDIDATE_ERROR_RECENT_N,
                          min_samples=_CANDIDATE_ERROR_MIN_SAMPLES):
    """基线 + 多候选的**统一**共同日期窗口统计(codex v1.9.3 round-1 P1 / round-2 P2)。

    返回 (base_mae, {key: cand_mae}, n) 或 None。两步,只按证据、绝不按 key 名淘汰:
      1. 资格预筛:候选须**单独**与基线有 ≥ min_samples 个共同日期,凑不满 = 该候选自身
         证据不足,剔除(证据行为,与排名无关);
      2. 统一窗口:基线 + 全部合格候选的共同日期(降序取近 recent_n 个)须 ≥ min_samples,
         凑不齐 → None(不可比,调用方回退),**不再淘汰合格候选**。
    round-2 P2 探针:候选 A/B 各自与基线都有 8 个共同日、互相只有 1 个 —— 旧版按
    (覆盖数, key 字典序) 淘汰一个再排名,winner 随挂的 qt code 改变(交换两份历史后
    winner 跟着换),那是用代码名丢掉一份合格证据;新版此形态直接判不可比。

    ★ 反面口径(v1.9.3 曾短暂存在的 paired_common_stats,已删):per-候选各自与基线求窗,
    窗口互不相同,候选之间的 MAE 仍是跨窗横比(探针:旧窗候选 MAE=0/改善 1pp vs 近期候选
    MAE=5/改善 5pp,成对口径选中旧窗候选)—— 本函数让全部返回的候选共享同一窗口,候选间
    与候选对基线均可直接横比;单候选场景是其 len(cand_tables)==1 特例,勿再造成对版本。
    """
    base_map = _dated_diff_map(base_errors)
    if not base_map:
        return None
    base_dates = set(base_map)
    cand_maps = {}
    for k, errors in (cand_tables or {}).items():
        m = _dated_diff_map(errors)
        if m and len(base_dates & set(m)) >= min_samples:
            cand_maps[k] = m
    if not cand_maps:
        return None
    common = base_dates
    for m in cand_maps.values():
        common &= set(m)
    window = sorted(common, reverse=True)[:recent_n]
    if len(window) < min_samples:
        return None
    base_diffs = [base_map[d] for d in window]
    # v1.9.26:基线聚合溢出 → 整体不可比(返 None,调用方回退);单个候选溢出只剔除它自己。
    base_mae = finite_mean([abs(v) for v in base_diffs])
    if base_mae is None:
        return None
    cands = {}
    for k, m in cand_maps.items():
        cand_mae = finite_mean([abs(m[d]) for d in window])
        if cand_mae is None:
            continue
        cands[k] = cand_mae
    if not cands:
        return None
    return base_mae, cands, len(window)


def effective_deviation(deviation, candidate_errors):
    'fit_mae 的有效真源。'
    dev = dict(deviation) if isinstance(deviation, dict) else {}
    current_errors = candidate_errors_for_current_formulas(candidate_errors)
    fit_errors = current_errors.get("fit")
    live = recent_candidate_mae(fit_errors)
    if live is not None:
        dev["fit_mae"] = round(live, 4)
        dev["fit_mae_source"] = "candidate_errors"
    return dev


def candidate_win_rates(candidate_errors, recent_n=_CANDIDATE_ERROR_RECENT_N):
    """v1.3.1:per-候选近窗口同日比较"胜率"。返回 {method: (win_rate, sample_n)} dict;
    某 method 在窗口内无可比样本 → 不进 dict。详见 docs/LOGIC.md §十.9。

    "同日比较"的含义:同一 nav_date 配对的各候选误差存进各自表,所以同日期跨表是天然 comparable。算法:
      1. 把所有候选误差按 date 收集成 date → {method: |diff|} map
      2. 取**至少 2 个 method 都有 entry** 的日期(单 method 无法比较),按日期降序取近 recent_n 个
      3. 每个日期里 |diff| 最小的 method 获胜(并列时全算赢,极少见)
      4. win_rate = wins / sample_n,sample_n = 该 method 在 comparable 日期里出现的次数

    candidate_errors 形如 cache[code]['candidate_errors'] = {"fit":[{date,diff,..}], "holding_top10":[..]}
    每条 entry diff 字段为浮点;date 字段是 YYYY-MM-DD(record_error_history 同源)。

    v1.10.13(B 类脏 cache 守门):date **必须在本函数内部**过 `normalized_date`,
    不能指望上游 `candidate_errors_for_current_formulas` 过滤 —— 它只对基础候选
    (fit)按 formula_version 挑,**非基础分支(如 holding_top10)整表
    原样透传**。原写法 `e.get("date") or ""` 直接拿脏值当 dict key:date 为 dict / list
    时 `by_date.setdefault` unhashable TypeError,混 int/str 时 `sorted` TypeError ——
    而调用点在 `estimate_one` 收尾,每只基金每轮估值必走,属 monitor 热路径。
    """
    candidate_errors = candidate_errors_for_current_formulas(candidate_errors)
    if not candidate_errors:
        return {}
    # 构造 date → {method: abs(diff)}
    by_date: dict[str, dict[str, float]] = {}
    for method, entries in candidate_errors.items():
        if not isinstance(entries, list):
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            date = normalized_date(e.get("date"))
            if not date:
                continue
            diff = safe_finite(e.get("diff"))
            if diff is None:
                continue
            by_date.setdefault(date, {})[method] = abs(diff)
    # 只保留 ≥2 method 的日期 → 真正能比较的样本;按日期降序取近 recent_n
    comparable_dates = sorted(
        (d for d, ms in by_date.items() if len(ms) >= 2),
        reverse=True,
    )[:recent_n]
    wins: dict[str, int] = {}
    samples: dict[str, int] = {}
    for d in comparable_dates:
        ms = by_date[d]
        min_abs = min(ms.values())
        for method, abs_diff in ms.items():
            samples[method] = samples.get(method, 0) + 1
            # 浮点容忍:abs_diff == min_abs 时全算赢(并列罕见,不必 ε 比较;真要并列也无害)
            if abs_diff == min_abs:
                wins[method] = wins.get(method, 0) + 1
    result: dict[str, tuple[float, int]] = {}
    for method, n in samples.items():
        if n > 0:
            result[method] = (wins.get(method, 0) / n, n)
    return result


def compute_error_offset(history):
    """从 error_history 算滚动偏移:近 N 条 diff 的均值,clamp 到 [-0.5, 0.5]。

    样本不足 _ERROR_OFFSET_MIN_SAMPLES 条时返回 0.0(信号不可靠,不修正)。
    diff 字段缺失 / 非数字 / NaN / inf 跳过不计入分母。
    v1.8.11:近窗复用 _recent_finite_diffs 按 date 降序取(自审 #1 同类扫描:error_history
    三条配对分支跨 nav_date 槽,append 序不保证时间序,与 candidate_errors 同缺陷类)。
    """
    diffs = _recent_finite_diffs(history, _ERROR_OFFSET_RECENT_N)
    if len(diffs) < _ERROR_OFFSET_MIN_SAMPLES:
        return 0.0
    # v1.9.26:本函数契约是必返 float,故聚合不可用时归 0.0(= 不修正),与样本不足同路。
    # (+inf 会被下面的 clamp 收成 ±0.5,但 nan 会两个比较都为假、原样漏出去。)
    offset = finite_mean(diffs)
    if offset is None:
        return 0.0
    if offset > _ERROR_OFFSET_CLAMP:
        return _ERROR_OFFSET_CLAMP
    if offset < -_ERROR_OFFSET_CLAMP:
        return -_ERROR_OFFSET_CLAMP
    return offset


def raw_history_for_current_formulas(history):
    """历史记录保留供诊断；日期/FX 契约变更前的样本不再校准当前模型。"""
    if not isinstance(history, list):
        return []
    current = []
    for row in history:
        if not isinstance(row, dict):
            continue
        source = str(row.get("source") or "")
        method = next((method for prefix, method in (
            ("实时", "gsz"), ("拟合", "fit"), ("混合", "hybrid"),
        ) if source.startswith(prefix)), None)
        if method is not None:
            # gsz / hybrid 已退役(v1.16.0),旧行仍按它们停下时的公式版本认,判定与退役前逐字相同。
            versions = row.get("candidate_versions")
            if not isinstance(versions, dict) or versions.get(method) != _HISTORY_FORMULA_VERSIONS[method]:
                continue
        current.append(row)
    return current


def select_fallback_error_offset(history, source):
    """Choose raw or offset using only earlier, same-source observations.

    Returns an auditable dict. ``offset`` is the correction allowed for the current
    estimate; it is always 0 when the candidate is immature or fails any guard.
    ``computed_offset`` remains visible for diagnostics but is never applied by itself.
    """
    result = {
        "offset": 0.0,
        "computed_offset": 0.0,
        "applied": False,
        "reason": "insufficient_forward_samples",
        "forward_n": 0,
    }
    if not isinstance(history, list) or not isinstance(source, str) or not source:
        return result

    # Exact source is an evidence boundary: fit / hybrid / holding residuals must not teach
    # one shared correction.  Keep the latest valid row per date, then replay in date order.
    by_date = {}
    for row in raw_history_for_current_formulas(history):
        if not isinstance(row, dict) or row.get("source") != source:
            continue
        date_key = "".join(ch for ch in str(row.get("date") or "") if ch.isdigit())[:8]
        diff = safe_finite(row.get("diff"))
        if len(date_key) != 8 or diff is None:
            continue
        by_date[date_key] = {"date": date_key, "diff": diff, "source": source}
    rows = [by_date[key] for key in sorted(by_date)]
    result["computed_offset"] = round(compute_error_offset(rows), 4)

    scored = []
    for index, row in enumerate(rows):
        prior = rows[:index]
        if len(_recent_finite_diffs(prior, _ERROR_OFFSET_RECENT_N)) < _ERROR_OFFSET_MIN_SAMPLES:
            continue
        correction = compute_error_offset(prior)
        corrected = safe_finite(row["diff"] - correction)
        if corrected is None:
            continue
        scored.append({
            "date": row["date"],
            "raw": row["diff"],
            "corrected": corrected,
            "correction": correction,
        })
    scored = scored[-_OFFSET_CANDIDATE_FORWARD_WINDOW:]
    result["forward_n"] = len(scored)
    if len(scored) < _OFFSET_CANDIDATE_MIN_FORWARD_SAMPLES:
        return result

    raw_abs = [abs(row["raw"]) for row in scored]
    corrected_abs = [abs(row["corrected"]) for row in scored]
    raw_mae = finite_mean(raw_abs)
    corrected_mae = finite_mean(corrected_abs)
    raw_bias = finite_mean([row["raw"] for row in scored])
    corrected_bias = finite_mean([row["corrected"] for row in scored])
    if None in (raw_mae, corrected_mae, raw_bias, corrected_bias):
        result["reason"] = "non_finite_metrics"
        return result

    gain_pp = raw_mae - corrected_mae
    relative_gain = gain_pp / raw_mae if raw_mae > 1e-12 else 0.0

    def _p90(values):
        ordered = sorted(values)
        rank = max(1, math.ceil(0.9 * len(ordered)))
        return ordered[rank - 1]

    raw_p90 = _p90(raw_abs)
    corrected_p90 = _p90(corrected_abs)
    split = len(scored) // 2
    early_gain = finite_mean(
        [abs(row["raw"]) - abs(row["corrected"]) for row in scored[:split]],
    )
    late_gain = finite_mean(
        [abs(row["raw"]) - abs(row["corrected"]) for row in scored[split:]],
    )
    result.update({
        "raw_mae": round(raw_mae, 4),
        "corrected_mae": round(corrected_mae, 4),
        "gain_pp": round(gain_pp, 4),
        "relative_gain": round(relative_gain, 4),
        "raw_bias": round(raw_bias, 4),
        "corrected_bias": round(corrected_bias, 4),
        "raw_p90": round(raw_p90, 4),
        "corrected_p90": round(corrected_p90, 4),
        "early_gain_pp": round(early_gain, 4) if early_gain is not None else None,
        "late_gain_pp": round(late_gain, 4) if late_gain is not None else None,
    })

    value_pass = (
        gain_pp >= _OFFSET_CANDIDATE_MIN_ABSOLUTE_GAIN_PP
        or relative_gain >= _OFFSET_CANDIDATE_MIN_RELATIVE_GAIN
    )
    bias_pass = abs(corrected_bias) <= abs(raw_bias) + 1e-12
    p90_pass = corrected_p90 <= (
        raw_p90 * (1.0 + _OFFSET_CANDIDATE_P90_MAX_DEGRADATION) + 1e-12
    )
    stability_pass = (
        early_gain is not None and late_gain is not None
        and early_gain >= -1e-12 and late_gain >= -1e-12
    )
    if not value_pass:
        result["reason"] = "insufficient_historical_gain"
    elif not bias_pass:
        result["reason"] = "bias_guard_failed"
    elif not p90_pass:
        result["reason"] = "p90_guard_failed"
    elif not stability_pass:
        result["reason"] = "window_stability_failed"
    elif result["computed_offset"] == 0.0:
        result["reason"] = "current_offset_zero"
    else:
        result.update({
            "offset": result["computed_offset"],
            "applied": True,
            "reason": "historical_forward_gain",
        })
    return result


def compute_estimate_band(error_history, fit_mae, applied_correction=0.0, robust=False):
    """估值不确定性 band 半宽(pp),返回 (band, source, n)。

    v1.9.3 #4:优先口径从「raw diff 样本 std」改为「校正后残差」——
    band = sqrt(std(diffs)² + residual_bias²),residual_bias = mean(diffs) − applied_correction
    (applied_correction = 本次真正减到展示值上的修正:误差驱动 winner bias 或全局 offset)。
    raw std 不含未消除的系统性偏差,会假精确:探针实证连续 8 天固定高估 2pp、offset 只修
    0.5pp(clamp)时旧 band 仅 ±0.05(std=0 触下限),真实剩余偏差 1.5pp —— 新口径触上限 1.5。
    优先近 _BAND_RECENT_N 条 error_history.diff(_BAND_MIN_SAMPLES 才采),
    source="error_history_resid";不足则退 fit_mae,source="fit_mae";两源都不可用返
    (None, None, 0)。限幅 [_BAND_MIN_PP, _BAND_MAX_PP]。NaN/inf 守门。详见 docs/LOGIC.md §十.4。

    v1.9.13 #2:robust=True 时散度/中心换抗极端值统计 —— MAD×1.4826(正态一致标度)替代
    stdev、median 替代 mean。FOF 类基金(披露滞后、底层不可见)偶发单日尾部大误差
    (023004 07-17 diff +1.95pp,前两日仅 ±0.32pp),普通均值/std 会被单点长期抬高 band;
    robust 口径让「常态误差小、偶发尾部」的基金 band 反映常态。source 加 "_robust" 后缀
    以便前端/诊断区分口径。默认 False 行为逐位不变。
    """
    if isinstance(error_history, list) and error_history:
        # v1.8.11:近窗复用 _recent_finite_diffs 按 date 降序取(与 compute_error_offset 同修)。
        diffs = _recent_finite_diffs(error_history, _BAND_RECENT_N)
        if len(diffs) >= _BAND_MIN_SAMPLES:
            if robust:
                med = statistics.median(diffs)
                s = statistics.median([abs(d - med) for d in diffs]) * 1.4826
                center = med
            else:
                try:
                    s = statistics.stdev(diffs)
                except statistics.StatisticsError:
                    s = None
                center = finite_mean(diffs)   # T42:裸均值 → finite_mean;None 时下游按无 band
            if s is not None and math.isfinite(s) and center is not None:
                corr = safe_finite(applied_correction)
                if corr is None:
                    corr = 0.0
                residual_bias = center - corr
                combined = math.sqrt(s * s + residual_bias * residual_bias)
                band = max(_BAND_MIN_PP, min(combined, _BAND_MAX_PP))
                src = "error_history_resid_robust" if robust else "error_history_resid"
                return round(band, 4), src, len(diffs)
    # fit_mae 兜底:cache.deviation.fit_mae 本身就是 pp 单位。NaN/inf 守门(clamp 对 nan 是 no-op)。
    # v1.9.26:isinstance 这层**必须保留** —— safe_finite 与内建 float() 一样接受 "0.5",
    # 而本兜底历来只认真数值(字符串 fit_mae 视为不可用),去掉就是行为漂移。
    # isfinite 那半改走 safe_finite:超大 JSON 整数在这里原先直接 OverflowError。
    if isinstance(fit_mae, (int, float)) and not isinstance(fit_mae, bool):
        fit_mae_f = safe_finite(fit_mae)
        if fit_mae_f is not None and fit_mae_f > 0:
            band = max(_BAND_MIN_PP, min(fit_mae_f, _BAND_MAX_PP))
            return round(band, 4), "fit_mae", 0
    return None, None, 0


def classify_confidence(
    est_source,
    dev,
    is_official_published=False,
    selected_residual_mae=None,
):
    """返回 (level, reason):high / medium / low + 中文一句解释。

    判定优先级(短路返回):
      1. est_source 缺失 → low
      2. 官方+is_official_published → high   3. 官方+非真发布(stale fallback)→ low
      4. 中选源校正后 MAE>=0.5 → low   5. 纯"拟合"+fit_mae>=0.5 → low
      6. "均值" → medium   7. 其余在线估值 → medium
    (v1.16.0:原「含"(降级)" → medium」随硬降级路径删除,该标签不再产出。)
    顺序关键:#2/#3 须在模型质量分支前。详见 docs/LOGIC.md §十.3。
    (原 AI 校准 R² 两条规则随 v1.6.18 删校准后恒不触发,2026-10 连同 r2 入参一并删除。)
    v1.9.6 P2-3(codex 拆义):anomaly 不再参与 —— 它检测的是「今日估值 vs 上一净值日」的
    跨日**行情变化量**(正常 -1%→+1% 反转即命中),不是模型质量信号;拿它降 low 会把大盘
    波动日的正常基金批量打成「模型很差」。anomaly 降级为纯展示提示(波动标),模型质量仍由
    实测误差链(fit_mae / 低可信 / adapt_status)驱动。

    v1.10.13(B-1 脏 cache 守门):est_source 先过 `text_field`。它在正常链路上是引擎
    自产的 str,但 carry / 快照 / pending 槽里的 source 都可能被手改成数值或容器,
    而下面 `est_source.startswith(...)` 对非 str 直接 AttributeError。归一成 `""` 后落第 1 条「估值源缺失 → low」——
    与「真的没有来源」同一保守结论,不需要新分支。
    """
    est_source = text_field(est_source)
    if not est_source:
        return "low", "估值源缺失,沿用昨日结算"
    if est_source == "官方":
        if is_official_published:
            return "high", "官方已公布净值"
        return "low", "无可用拟合估值,沿用昨日结算净值"
    # v1.9.26:fit_mae(来自 cache.deviation / candidate_errors 实测)可能是手改进来的
    # 脏值,而下面每条分支都要 f"{x:.2f}" ——
    # **格式化本身**对超大 JSON 整数就抛 OverflowError(int.__format__ 内部要转 float),
    # 所以必须先落成有限 float 再进判定,不能判定用原值、格式化再用一次。
    # 虽无显式 isinstance 守门,旧比较/格式化仍隐式要求数值类型；因此不能借 safe_finite
    # 悄悄放行 "0.5"。字符串等 schema 错值按缺失走下一分支；bool 保留旧数值行为。
    fit_mae_raw = (dev or {}).get("fit_mae") if dev else None
    fit_mae = safe_finite(fit_mae_raw) if isinstance(fit_mae_raw, (int, float)) else None
    # v1.9.6 round-9:误差驱动 winner 的质量必须看它在**实际共同证据窗**应用本次
    # correction 后的残差 MAE。此前 anomaly 拆义后,winner 无论实测多差都落
    # medium,adapt_status 也随之误成 exact/approximate。阈值沿用纯拟合 MAE 的 0.5pp。
    # isinstance 这层保留(本判定历来只认真数值,不接受 "0.5" 之类字符串);
    # isfinite 那半改走 safe_finite —— 超大整数原先崩在 isfinite 上。
    residual_mae = (
        safe_finite(selected_residual_mae)
        if isinstance(selected_residual_mae, (int, float)) and not isinstance(selected_residual_mae, bool)
        else None
    )
    if residual_mae is not None and residual_mae >= _CONFIDENCE_FIT_MAE_LOW:
        return "low", f"中选源校正后 MAE={residual_mae:.2f}pp，实测误差偏大"
    # v1.9.27:「拟合·校准」在**已有合格校准残差**(residual_mae 非 None,即 fit_amp_n 已满
    # 门槛)时跳过这条 raw fit_mae 判定 —— 它命中 startswith("拟合"),而 raw fit_mae 度量的是
    # **未校准**模型;校准后残差已在上面第 4 条(residual_mae >= 0.5 → low)判过一次,再用 raw
    # 判一次等于「数值已经变准了、仍按旧模型判低可信」,band 与置信度会建立在两个模型上。
    # residual_mae 为 None(暖机期 fit_amp_n < 8)时**不跳过**,保守沿用 raw —— 这正是替代
    # raw 的验证门槛,不能因为想早点用上就放宽。
    # v1.12.43:「拟合·三指数」同理 —— 展示的是三指数模型,raw fit_mae 度量的是现行单锚 fit;
    # 三指数展示残差攒够(调用方给出 residual_mae)才换口径,不够仍保守沿用 raw。
    _amp_calibrated = (
        (est_source.startswith("拟合·校准") or est_source == _CONVERTIBLE_MIX_DISPLAY_SOURCE)
        and residual_mae is not None
    )
    if (
        est_source.startswith("拟合")
        and not _amp_calibrated
        and fit_mae is not None
        and fit_mae >= _CONFIDENCE_FIT_MAE_LOW
    ):
        return "low", f"近窗拟合 MAE={fit_mae:.2f}pp，纯拟合误差偏大"
    if est_source == "均值":
        return "medium", "债券近期均值兜底"
    # v1.15.2:展示值来自候选记账台的候选。它自己的展示误差偏大已在上面判过(residual_mae ≥ 阈值 → low);
    # 这里不把内部标签直显给用户。
    if _champion_model.is_champion_source(est_source):
        return "medium", "在线估值(新估值模型)"
    return "medium", f"在线估值({est_source})"


def apply_cold_start_guard(confidence, reason, band, sample_n):
    """冷启动保护(v1.7.5 #9):盘后实测样本不足时给 confidence/band/reason 叠一层保守化。

    判据:error_history 条数 sample_n < VERIFYING_SAMPLE_FLOOR(=5,与 adapt_status 的 verifying
    态 / band 走实测 std 的 _BAND_MIN_SAMPLES 同阈)—— 说明该估值还没被足够官方净值验证(刚建仓 /
    刚换锚)。此时:
      1. confidence 降一档:high→medium→low(low 不变);
      2. reason 追加「盘后实测仅 N/5 期,估值验证中」;
      3. band 放宽:×_COLD_START_BAND_INFLATE 后 clamp 到 _BAND_MAX_PP(band 为 None 不动)。
    样本充足(>=5)原样返回。返回 (confidence, reason, band)。

    ★ 调用方仅在真模型估值路径(is_today_real)调用 —— 官方/均值/休市 stale fallback 另有
      confidence 逻辑,不走本 guard。
    ★ 降档后的 confidence 仅用于透出展示;adapt_status 派生须用降档前的 confidence_raw。否则
      medium→low 会把 verifying(样本没攒够)错翻成 low_confidence(实测质量差),违反两层正交语义
      (low_confidence 仅由实测质量驱动,样本成熟度归 verifying)。详见 monitor.estimate_one 调用点。
    """
    n = sample_n or 0
    if n >= VERIFYING_SAMPLE_FLOOR:
        return confidence, reason, band
    downgraded = {"high": "medium", "medium": "low"}.get(confidence, confidence)
    note = f"盘后实测仅 {n}/{VERIFYING_SAMPLE_FLOOR} 期,估值验证中"
    new_reason = f"{reason};{note}" if reason else note
    # v1.9.26:band 正常是 compute_estimate_band 的产物(有限 float 或 None),但调用方
    # 传进脏值时 `band * 1.5` 会 OverflowError。不可用 → 置 None(= 无区间),让下游
    # `est_rate_low/high` 的 `if band_val is not None` 正常跳过;若原样透出脏值,
    # monitor 那边 `est_rate − band_val` 会接着崩。confidence 降档不受影响,照做。
    new_band = safe_finite(band)
    if new_band is not None:
        new_band = round(min(new_band * _COLD_START_BAND_INFLATE, _BAND_MAX_PP), 4)
    return downgraded, new_reason, new_band


def apply_volatility_range_guard(confidence, reason, est_rate, error_history,
                                 recent_n=_BAND_RECENT_N, min_samples=_BAND_MIN_SAMPLES):
    'v1.9.13 #2:当日估值幅度超出近窗官方波动区间时把 confidence 压到 low。'
    if confidence == "low":
        return confidence, reason
    est_f = safe_finite(est_rate)
    if est_f is None:
        return confidence, reason
    est_abs = abs(est_f)
    officials = _recent_finite_values(error_history, recent_n, "official")
    if len(officials) < min_samples:
        return confidence, reason
    peak = max(abs(o) for o in officials)
    if peak > 0 and est_abs > peak:
        note = (f"当日估值幅度 {est_abs:.2f}pp 超近{len(officials)}期官方最大 "
                f"{peak:.2f}pp，区间外保守展示")
        return "low", f"{reason};{note}" if reason else note
    return confidence, reason


def anomaly_flag(est_rate, act, est_source, shares):
    """est 与昨日 settled 偏离超过 1.5pp 视为「大幅波动」。官方分支 / 空仓 / 无 act.rate 不参与判定。

    v1.9.6 P2-3(codex 拆义):本质是**跨日行情变化量**(今日估 vs 上一净值日官净),不是
    同日模型误差 —— 正常 -1%→+1% 反转即命中,官净滞后时跨得更多天。自本版起仅作展示层
    波动提示(前端「波动」标 + 可筛),不再参与 confidence / 风险计数 / error_abnormal 待办;
    模型质量由实测误差链(fit_mae / adapt_status low_confidence)单独驱动。字段名 anomaly
    保留(json 契约兼容)。"""
    if not shares or shares == _D_ZERO:
        return False
    if not est_source or est_source == "官方":
        return False
    actual_rate = act.get("rate") if act else None
    if actual_rate is None:
        return False
    est_f = safe_finite(est_rate)
    act_f = safe_finite(actual_rate)
    if est_f is None or act_f is None:
        return False
    # v1.9.26:两侧各自有限但差值溢出 → 不标(与「不可解析」同归 False)。inf 说明数据
    # 已脏,给用户打「大幅波动」标没有信息量,保守不标。
    delta = safe_finite(est_f - act_f)
    return delta is not None and abs(delta) > 1.5


def market_status(total_est_rate_pct):
    """5 档:strong / mild_up / neutral / mild_down / weak。输入是百分比数字(如 0.5 = 0.5%)。"""
    # v1.9.26:不可解析 / 非有限 → neutral。原先 inf 会落 "strong"(inf >= 0.5),
    # 但上游是 Decimal 聚合(不产 inf),口径收严无实际影响且更保守。
    r = safe_finite(total_est_rate_pct)
    if r is None:
        return "neutral"
    if r >= 0.5:
        return "strong"
    if r >= 0.1:
        return "mild_up"
    if r <= -0.5:
        return "weak"
    if r <= -0.1:
        return "mild_down"
    return "neutral"
