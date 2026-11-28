'v1.12.43:可转债三指数展示 canary(纯函数,零 IO / 零网络)。'
from __future__ import annotations

import math
from bisect import bisect_right
from datetime import date, datetime, timedelta

from core.safe_num import safe_finite

CANDIDATE = "convertible_mix"
FORMULA_VERSION = "convertible_mix_ridge_cny_v1"
# 展示标签(训练口径仍是「拟合」);与 shadow.KNOWN_SOURCE_LABELS / 前端 srcShort 同步登记。
DISPLAY_SOURCE = "拟合·三指数"

RUNTIME_CODES = frozenset({"470058"})

LEGS = {
    "convertible": "sh000832",
    "equity": "sh000300",
    "bond": "sz399481",
}
WINDOW = 60
MIN_SAMPLES = 40
RIDGE_LAMBDA = 0.1
TILT_CAP = 0.75


MIN_COMMON = 120
NAV_PAGES = 7
KLINE_COUNT = 320
MIN_FACTOR_POINTS = 120
STALE_DAYS = 8
MAX_NAV_GAP_DAYS = 20
NAV_GAP_TAIL = 320

# 条目里权重之和的浮点容差(1 − 两条 tilt 的往返误差远小于此)。
_WEIGHT_SUM_TOL = 1e-9
# 「历史末日之后的下一个交易日」最多向后找 20 个自然日(覆盖春节 / 国庆长假)。
_NEXT_SESSION_SEARCH_DAYS = 20


def nav_series(records):
    """lsjz records → [(date, rate_pct)] 升序;跳过空涨幅,同日重复保留最后一次出现。

    与 ``replay_factor_pool.nav_records_to_series`` 逐位相同。"""
    by_date = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        day, rate = rec.get("FSRQ"), rec.get("JZZZL")
        if not day or rate in (None, "", "--"):
            continue
        parsed = safe_finite(rate)
        if parsed is None:
            continue
        by_date[day] = parsed
    return sorted(by_date.items())


def kline_closes(payload, qt_code):
    """腾讯 fqkline 响应 → [(date, close)];与 ``replay_factor_pool.fetch_qt_kline`` 的解析逐位相同。

    响应结构不对返回 []:点数守门在 ``build_weights_record`` 里按「点数不足」拒绝。"""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    node = (data.get(qt_code) if isinstance(data, dict) else None) or {}
    if not isinstance(node, dict):
        return []
    rows = node.get("qfqday") or node.get("day") or []
    out = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        close = safe_finite(row[2])
        if close is None:
            continue
        out.append((row[0], close))
    return out


def close_returns(closes):
    """[(date, close)] → {date: pct_change};与 ``replay_factor_pool.to_returns`` 逐位相同。"""
    seq = sorted({day: close for day, close in closes if close > 0}.items())
    out = {}
    for i in range(1, len(seq)):
        (_, prev), (day, cur) = seq[i - 1], seq[i]
        out[day] = (cur / prev - 1) * 100
    return out


def _align_same(nav, factor_rets):
    """净值日 d_i 吸收 (d_{i-1}, d_i] 内全部 session 复利;与 ``replay_factor_pool.align(..., "same")`` 相同。"""
    fdates = sorted(factor_rets)
    out = []
    if not fdates:
        return out
    for j in range(1, len(nav)):
        (prev_d, _), (day, rate) = nav[j - 1], nav[j]
        if prev_d < fdates[0]:
            continue
        lo, hi = bisect_right(fdates, prev_d), bisect_right(fdates, day)
        window = fdates[lo:hi]
        if not window:
            continue
        acc = 1.0
        for session in window:
            acc *= 1 + factor_rets[session] / 100
        out.append((day, rate, (acc - 1) * 100))
    return out


def common_rows(nav, factor_returns):
    """三腿共同净值日行 [(date, official, convertible, equity, bond)];对不齐返回 (None, 原因)。

    与影子 ``_common_factor_rows``(经 ``build_common_pairs(..., "same")``)逐位相同。"""
    if set(factor_returns) != set(LEGS):
        return None, "legs_mismatch"
    aligned = {key: _align_same(nav, rets) for key, rets in factor_returns.items()}
    common = None
    for pairs in aligned.values():
        days = {day for day, _, _ in pairs}
        common = days if common is None else common & days
    common = common or set()
    pair_map = {key: [p for p in pairs if p[0] in common] for key, pairs in aligned.items()}
    rows = []
    for index, (day, official, convertible) in enumerate(pair_map["convertible"]):
        try:
            equity_day, equity_official, equity = pair_map["equity"][index]
            bond_day, bond_official, bond = pair_map["bond"][index]
        except IndexError:
            return None, "common_length_mismatch"
        if (
            equity_day != day
            or bond_day != day
            or abs(equity_official - official) > 1e-9
            or abs(bond_official - official) > 1e-9
        ):
            return None, "common_identity_mismatch"
        values = (official, convertible, equity, bond)
        if not all(math.isfinite(float(value)) for value in values):
            return None, "common_non_finite"
        rows.append((day, official, convertible, equity, bond))
    return rows, ""


def tilt_weights(rows, index, *, window=WINDOW, min_samples=MIN_SAMPLES,
                 ridge_lambda=RIDGE_LAMBDA, tilt_cap=TILT_CAP):
    """只用 ``rows[j]``(j < index)拟合两条非负 tilt;与影子 ``rolling_tilt_weights`` 逐位相同。"""
    if min_samples <= 0 or window < min_samples or ridge_lambda <= 0 or not 0 < tilt_cap < 1:
        return None
    history = rows[max(0, index - window):index]
    if len(history) < min_samples:
        return None
    samples = []
    for _day, official, convertible, equity, bond in history:
        values = tuple(safe_finite(value) for value in (official, convertible, equity, bond))
        if any(value is None for value in values):
            return None
        official_f, convertible_f, equity_f, bond_f = values
        samples.append((
            equity_f - convertible_f,
            bond_f - convertible_f,
            official_f - convertible_f,
        ))
    count = len(samples)
    a = sum(equity * equity for equity, _bond, _target in samples) / count + ridge_lambda
    cross = sum(equity * bond for equity, bond, _target in samples) / count
    c = sum(bond * bond for _equity, bond, _target in samples) / count + ridge_lambda
    target_equity = sum(equity * target for equity, _bond, target in samples) / count
    target_bond = sum(bond * target for _equity, bond, target in samples) / count
    determinant = a * c - cross * cross
    if not math.isfinite(determinant) or abs(determinant) <= 1e-12:
        return None
    equity_weight = (target_equity * c - target_bond * cross) / determinant
    bond_weight = (a * target_bond - cross * target_equity) / determinant
    if not math.isfinite(equity_weight) or not math.isfinite(bond_weight):
        return None
    equity_weight = max(0.0, min(tilt_cap, equity_weight))
    bond_weight = max(0.0, min(tilt_cap, bond_weight))
    total_tilt = equity_weight + bond_weight
    if total_tilt > tilt_cap:
        scale = tilt_cap / total_tilt
        equity_weight *= scale
        bond_weight *= scale
    return {
        "convertible": 1.0 - equity_weight - bond_weight,
        "equity": equity_weight,
        "bond": bond_weight,
    }


def estimate(weights, convertible, equity, bond):
    """三腿加权;乘加顺序与影子 ``_estimate_from_weights`` 相同(浮点逐位一致)。非有限返回 None。"""
    value = (
        weights["convertible"] * convertible
        + weights["equity"] * equity
        + weights["bond"] * bond
    )
    return value if math.isfinite(value) else None


def _max_gap_ok(days):
    ordered = sorted(days)[-NAV_GAP_TAIL:]
    for first, second in zip(ordered, ordered[1:]):
        if (date.fromisoformat(second) - date.fromisoformat(first)).days > MAX_NAV_GAP_DAYS:
            return False
    return True


def build_weights_record(nav_records, closes_by_leg, *, today, computed_at):
    """后台取数结果 → 缓存条目 ``convertible_mix`` 的权重记录;任一守门不过返回 (None, 原因)。

    ``today``:北京日(新鲜度基准);``computed_at``:写入记录的 ISO 时刻(诊断用)。
    权重训练到**最新一条官净**为止(``history_end``),只服务它之后的下一个 A 股交易日;
    最新官净那天三腿任一缺 session(对不齐)就拒绝,不拿更旧的窗口凑。"""
    try:
        nav = nav_series(nav_records)
        if len(nav) < MIN_COMMON + 1:
            return None, "nav_points"
        floor = (today - timedelta(days=STALE_DAYS)).isoformat()
        if nav[-1][0] < floor:
            return None, "nav_stale"
        if not _max_gap_ok([day for day, _rate in nav]):
            return None, "nav_gap"
        factor_returns = {}
        for key in LEGS:
            closes = closes_by_leg.get(key) if isinstance(closes_by_leg, dict) else None
            if not isinstance(closes, list) or len(closes) < MIN_FACTOR_POINTS:
                return None, f"factor_points:{key}"
            if max(day for day, _close in closes) < floor:
                return None, f"factor_stale:{key}"
            factor_returns[key] = close_returns(closes)
        rows, reason = common_rows(nav, factor_returns)
        if rows is None:
            return None, reason
        if len(rows) < MIN_COMMON:
            return None, "common_points"
        if rows[-1][0] != nav[-1][0]:
            return None, "latest_nav_unaligned"
        weights = tilt_weights(rows, len(rows))
        if weights is None:
            return None, "weights_unavailable"
    except (TypeError, ValueError, AttributeError, OverflowError, ZeroDivisionError):
        # 上游脏数据(日期非 ISO、价格类型错等)按输入不合格处理,不把异常抛进后台任务。
        return None, "input_malformed"
    record = {
        "formula_version": FORMULA_VERSION,
        "weights": weights,
        "history_end": nav[-1][0],
        "samples": min(WINDOW, len(rows)),
        "computed_at": computed_at,
    }
    # 出口再过一遍读侧同一把尺(如上游日期是紧凑格式):写进条目的记录必须能被热路径认出。
    return (record, "") if record_ok(record) else (None, "record_invalid")


def record_ok(record):
    """缓存里的权重记录是否结构合法且是当前公式(可手改 / 旧版本写坏的一律不认)。"""
    if not isinstance(record, dict) or record.get("formula_version") != FORMULA_VERSION:
        return False
    weights = record.get("weights")
    if not isinstance(weights, dict) or set(weights) != set(LEGS):
        return False
    values = {}
    for key in LEGS:
        value = weights.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        value = safe_finite(value)
        if value is None:
            return False
        values[key] = value
    tilt = values["equity"] + values["bond"]
    if (
        values["equity"] < 0 or values["bond"] < 0
        or tilt > TILT_CAP + _WEIGHT_SUM_TOL
        or abs(values["convertible"] - (1.0 - tilt)) > _WEIGHT_SUM_TOL
    ):
        return False
    samples = record.get("samples")
    if isinstance(samples, bool) or not isinstance(samples, int) or not MIN_SAMPLES <= samples <= WINDOW:
        return False
    return _iso_day(record.get("history_end")) is not None


def _iso_day(value):
    """只认 ``YYYY-MM-DD`` 原样格式(3.11+ 的 fromisoformat 也收紧凑「20261020」,这里要拒绝:
    训练末日按字符串比新旧,两种格式混在一起会比错先后)。"""
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _compact_day(value):
    text = str(value or "")
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def next_session_after(day, is_trading_day):
    """``day`` 之后的第一个 A 股交易日;日历覆盖外或找不到返回 None(fail-closed)。"""
    probe = day
    for _ in range(_NEXT_SESSION_SEARCH_DAYS):
        probe = probe + timedelta(days=1)
        try:
            if is_trading_day(probe):
                return probe
        except NotImplementedError:
            return None
    return None


def refresh_needed(record, act_date):
    """官净已前进到 ``act_date``(``YYYY-MM-DD``)而条目权重还没训练到它 → 需要后台重算。"""
    if not record_ok(record):
        return True
    return record.get("history_end") != act_date


def live_rate(record, prices, *, act_date, quote_is_live, is_trading_day):
    """本轮三指数实时估值 → (rate, "") 或 (None, 原因)。

    全部成立才出值:权重记录合法、训练末日 == 本基金最新官净日 ``act_date``(``YYYY-MM-DD``);
    中证转债报价日恰是该日之后的下一个 A 股交易日(与影子目标行同为单 session);三腿报价同日、
    活报价、涨幅有限。"""
    if not record_ok(record):
        return None, "weights_invalid"
    if record.get("history_end") != act_date:
        return None, "weights_stale"
    history_end = _iso_day(act_date)
    anchor = prices.get(LEGS["convertible"]) if isinstance(prices, dict) else None
    session_raw = anchor.get("date") if isinstance(anchor, dict) else None
    session = _compact_day(session_raw)
    if history_end is None or session is None:
        return None, "session_missing"
    if session != next_session_after(history_end, is_trading_day):
        return None, "session_gap"
    rates = {}
    for key, qt_code in LEGS.items():
        quote = prices.get(qt_code)
        if not isinstance(quote, dict):
            return None, f"leg_missing:{key}"
        if quote.get("date") != session_raw:
            return None, f"leg_date:{key}"
        if not quote_is_live(quote):
            return None, f"leg_dead:{key}"
        change = quote.get("change_pct")
        if isinstance(change, bool):
            return None, f"leg_rate:{key}"
        change = safe_finite(change)
        if change is None:
            return None, f"leg_rate:{key}"
        rates[key] = change
    value = estimate(record["weights"], rates["convertible"], rates["equity"], rates["bond"])
    if value is None:
        return None, "rate_non_finite"
    return value, ""


def display_model(record):
    """展示槽 / 误差表随三指数展示值固化的最小来源证据(公式版本 + 权重 + 训练末日)。"""
    return {
        "candidate": CANDIDATE,
        "formula_version": FORMULA_VERSION,
        "weights": {key: round(record["weights"][key], 6) for key in LEGS},
        "history_end": record["history_end"],
    }


def display_model_ok(value):
    """槽 / 误差表里的 ``display_model`` 是否是本公式的合法整组(脏字段不做半组猜测)。"""
    if not isinstance(value, dict):
        return False
    if value.get("candidate") != CANDIDATE or value.get("formula_version") != FORMULA_VERSION:
        return False
    weights = value.get("weights")
    if not isinstance(weights, dict) or set(weights) != set(LEGS):
        return False
    for key in LEGS:
        item = weights.get(key)
        if isinstance(item, bool) or not isinstance(item, (int, float)) or safe_finite(item) is None:
            return False
    return _iso_day(value.get("history_end")) is not None


def display_residuals(error_history, *, policy_version):
    """误差表里三指数实际展示过的日子 → [{"date", "diff"}](diff = 展示误差 diff_display)。

    只收当前展示策略、来源证据整组合法、展示误差有限的行;供三指数展示时的区间与可信度用 ——
    raw ``diff`` 是现行 fit 的误差,不能拿来描述三指数展示值。"""
    out = []
    for row in error_history if isinstance(error_history, list) else ():
        if not isinstance(row, dict) or row.get("display_source") != DISPLAY_SOURCE:
            continue
        if row.get("display_policy_version") != policy_version:
            continue
        if not display_model_ok(row.get("display_model")):
            continue
        diff = row.get("diff_display")
        if isinstance(diff, bool) or not isinstance(diff, (int, float)):
            continue
        diff = safe_finite(diff)
        day = _iso_day(row.get("date"))
        if diff is None or day is None:
            continue
        out.append({"date": day.isoformat(), "diff": diff})
    return out


def display_residual_mae(rows, *, recent_n, min_samples):
    """最近 ``recent_n`` 个展示日的 |展示误差| 均值;不足 ``min_samples`` 返回 None(暖机期保守)。"""
    recent = sorted(rows, key=lambda row: row["date"], reverse=True)[:recent_n]
    if len(recent) < min_samples:
        return None
    total = math.fsum(abs(row["diff"]) for row in recent)
    value = total / len(recent)
    return value if math.isfinite(value) else None
