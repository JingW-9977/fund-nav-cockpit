"""Top holding basket valuation helpers.

This module is intentionally pure: callers provide disclosed holdings, per-stock
quotes, and FX moves; the module only validates alignment and computes a
would-be model shadow candidate.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import date, timedelta

from core import trading_calendar
from core.safe_num import safe_finite
from core.valuation import candidates, fx_quality, nav_alignment, session_schedule


MODEL_NAME = "holding_top10"
AMP_MODEL_NAME = "holding_top10_amp"
AMP_FORMULA_VERSION = "holding_top10_amp_beta_v1"
AMP_OBSERVE_CODES = frozenset({"017730"})
# v1.9.43:017730 的 amp 作为独立候选挑战 fit，不再依赖 raw holding 先中选。
# 这里只登记代码与证据门槛；真正运行还须同时通过 FC_MODEL_SHADOW、
# FC_HOLDING_CANDIDATE、FC_HOLDING_AMP 与逐基金默认关闭开关。
AMP_RUNTIME_CANDIDATE_MIN_SAMPLES = {"017730": 20}
AMP_RUNTIME_CANDIDATE_CODES = frozenset(AMP_RUNTIME_CANDIDATE_MIN_SAMPLES)
# v1.9.36 runtime 分流的共享真源。monitor 用样本门槛决定是否能中选，web 只用
# code 集合拒绝回放已经退场基金的旧 carry / intraday snapshot。
RUNTIME_CANDIDATE_MIN_SAMPLES = {"018229": 6, "270023": 7}
RUNTIME_CANDIDATE_CODES = frozenset(RUNTIME_CANDIDATE_MIN_SAMPLES)


FORMULA_VERSION = "holding_top10_jzbl_nav_v2"
DEFAULT_MIN_QUOTE_COVERAGE_RATIO = 0.6
# 2026-10 holding_top10_v2 **影子变体**(只观察:不进 RUNTIME 名单 / 证据账本 / 择源 / T20 /
# terminal_selection)。与 raw 同一保守公式,另加:休市腿按日历确认 0 收益、日韩腿(FX 中性近似)、
# 单成分离群守卫。见 build_holding_top10_v2_candidate 与 docs/LOGIC.md §十.6.4。
V2_MODEL_NAME = "holding_top10_v2"
V2_FORMULA_VERSION = "holding_top10_v2_shadow_v1"

_MARKET_ALIASES = {
    "A": "CN",
    "CN": "CN",
    "SH": "CN",
    "SZ": "CN",
    "HK": "HK",
    "HKG": "HK",
    "US": "US",
    "NYSE": "US",
    "NASDAQ": "US",
    "NASD": "US",
    "AMEX": "US",
}
_MARKET_CURRENCY = {"CN": "CNY", "HK": "HKD", "US": "USD"}
_CURRENCY_FX_PAIR = {"HKD": "HKDCNH", "USD": "USDCNH"}

# v2 自己的市场映射 —— 另起一份,raw 的 _MARKET_ALIASES(只认 CN/HK/US)逐位不变。
_V2_MARKET_ALIASES = {**_MARKET_ALIASES, "JP": "JP", "JPN": "JP", "KR": "KR", "KOR": "KR"}
_V2_MARKET_CURRENCY = {**_MARKET_CURRENCY, "JP": "JPY", "KR": "KRW"}
# 日韩腿首版 FX 按中性处理:本币涨跌直接当人民币涨跌(不出网、不加 JPY/KRW 源);行带
# fx_neutral_markets、诊断记 fx_neutral_approx,评估单独分桶。合同口径:JPY 按估值日中间价,
# KRW 按美元中间价 × 伦敦 16:00 USD/KRW 套算 —— 两者都不是中性,这是已知近似。
_V2_FX_NEUTRAL_MARKETS = frozenset({"JP", "KR"})
# 单成分离群守卫 |change_pct| 上限(pp):A 股按板块涨跌停 +0.5(主板 10 / 科创板 688·689 与创业板
# 300·301 为 20 / 北交所 30);KR 30.5(±30% 涨跌停);JP 35(暂定,价格限制按价位分档,待核);
# US / HK 无涨跌停,取 50(港股 02513 实测 +42.7% 属真实行情,固定 20% 会误杀)。
_V2_CN_LIMIT_MAIN = 10.5
_V2_CN_LIMIT_GROWTH = 20.5
_V2_CN_LIMIT_BSE = 30.5
_V2_ABS_CHANGE_LIMIT = {"HK": 50.0, "US": 50.0, "KR": 30.5, "JP": 35.0}
_V2_SESSION_FAMILY = {"US": "us", "HK": "hk", "JP": "jp", "KR": "kr"}
# 目标净值日向前回看多少个日历日找「映射到该日的 session」(覆盖春节等长假的多场归并)。
_V2_TARGET_SESSION_LOOKBACK_DAYS = 15


def _finite_float(value) -> float | None:
    """委托 `core.safe_num.safe_finite`(v1.9.26 收敛到真源)。

    原实现与真源完全同构(float + isfinite → None),唯一差别是 `except` 少捕
    `OverflowError` —— 超大 JSON 整数会直接逃逸打崩调用链。除此之外行为逐位不变,
    故保留本地名,17 个调用点无需改动。
    """
    return safe_finite(value)


def normalize_market(market: str | None) -> str:
    raw = (market or "").strip().upper()
    return _MARKET_ALIASES.get(raw, "")


def v2_normalize_market(market: str | None) -> str:
    """v2 影子专用:在 raw 三市场外另认 JP / KR(raw 的 normalize_market 不变)。"""
    raw = (market or "").strip().upper()
    return _V2_MARKET_ALIASES.get(raw, "")


def basket_fingerprint(holdings: list[dict] | tuple[dict, ...] | None) -> str:
    """Return a stable fingerprint for the disclosed basket composition.

    Quote-derived fields are deliberately excluded, including market/currency:
    those identities are filled by the quote adapter and can disappear for one
    leg during a partial refresh.  The disclosure-native code + NAV weight are
    the stable composition axes, so quote availability cannot invalidate the
    accumulated forward evidence.
    """
    canonical = []
    rows = holdings if isinstance(holdings, (list, tuple)) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pos = _finite_float(row.get("position_pct"))
        if pos is None or pos <= 0:
            continue
        code = str(row.get("code") or "").strip().upper()
        canonical.append(f"{code}|{pos:.6f}")
    if not canonical:
        return ""
    payload = "\n".join(sorted(canonical)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def accounting_nav_date(
    quote_date: str | None,
    market: str | None,
    us_nav_day_mode: str = nav_alignment.NAV_DAY_MODE_US_SAME,
) -> str:
    """Convert a quote date into the fund NAV accounting date.

    A/HK holdings use the same China-day date. US holdings map their session
    calendar day through ``nav_alignment.us_session_nav_date`` — the caller
    resolves the per-fund mode from the explicit config table. Default
    ``us_next_day`` keeps the pre-v1.8.16 next-China-workday behavior bit-for-bit
    (unconfigured funds unchanged); ``us_same_day`` is the 2026-07-06 对表实证
    的口径(官净 T ← 美东日历日 T 那场 session)。
    """
    compact = re.sub(r"\D", "", quote_date or "")[:8]
    if len(compact) != 8:
        return ""
    mk = normalize_market(market)
    if mk == "US":
        return nav_alignment.us_session_nav_date(compact, us_nav_day_mode)
    if mk in ("CN", "HK"):
        return compact
    return ""


def _us_fx_evidence(fx_rates, quote_date, quote_time=None):
    """优先用成分原场次实时汇率。独立确认收盘后才可从该场留价中回补。"""
    if not isinstance(fx_rates, dict):
        return None
    info = fx_rates.get("USDCNH")
    day = _compact_ymd(quote_date)
    pct = fx_quality.fx_change(info)
    if (pct is not None and fx_quality.fx_quote_is_current(info, now=fx_rates.get("_fx_now"))
            and fx_quality.fx_quote_matches_session(info, "us", day)):
        return {"day": day, "ts": safe_finite(info["ts"]), "change_pct": pct}
    saved = candidates.confirmed_us_recovery(fx_rates, day, quote_time)
    if saved is None:
        return None
    return {**saved, "day": day, "quote_time": quote_time, "mode": "close_recovery"}


def us_fx_issue(snap, fx_rates):
    """主选、影子和回放共用。部分覆盖率过关也不能把无效美元腿当成普通缺行情。"""
    if "mixed_us_sessions" in (snap.get("diagnostics") or ()):
        return "usdcnh_session_mismatch"
    missing = snap.get("missing_quotes")
    if isinstance(missing, list) and any(
        isinstance(item, dict) and item.get("reason") == "missing_fx" and item.get("fx_pair") == "USDCNH"
        for item in missing
    ):
        return "missing_fx"
    sleeves = snap.get("sleeves")
    sleeve = sleeves.get("US") if isinstance(sleeves, dict) else None
    if not isinstance(sleeve, dict) or not sleeve.get("quote_count"):
        return None
    if "US" in (snap.get("holiday_zero_markets") or ()):
        return None
    evidence = snap.get("us_fx")
    if (not isinstance(evidence, dict)
            or _us_fx_evidence(fx_rates, evidence.get("day"), evidence.get("quote_time")) != evidence):
        return "usdcnh_session_mismatch"
    return None


def rmb_change_pct(local_change_pct, *, currency: str | None, fx_rates: dict | None) -> tuple[float | None, str | None]:
    """按调用方已核验的同区间涨跌幅做人民币复合折算，历史中间价无需实时报价时间。"""
    local = _finite_float(local_change_pct)
    if local is None:
        return None, None
    cur = (currency or "CNY").strip().upper()
    if cur in ("", "CNY", "CNH"):
        return local, None
    pair = _CURRENCY_FX_PAIR.get(cur)
    if not pair:
        return None, None
    info = fx_rates.get(pair) if isinstance(fx_rates, dict) else None
    fx = _finite_float(info.get("change_pct") if isinstance(info, dict) else None)
    if fx is None:
        return None, pair
    composed = ((1.0 + local / 100.0) * (1.0 + fx / 100.0) - 1.0) * 100.0
    return composed, pair


def _rmb_leg(local_change_pct, currency, fx_rates, quote_date, row):
    """实时篮子逐腿核对原始报价日，只把本次核验过的美元汇率交给折算公式。"""
    evidence = None
    if (currency or "").strip().upper() == "USD":
        stamp = row.get("quote_time") if row.get("_quote_refreshed") is True else None
        evidence = _us_fx_evidence(fx_rates, quote_date, stamp)
        if evidence is None:
            return None, "USDCNH", None
        fx_rates = {"USDCNH": evidence}
    rate, pair = rmb_change_pct(local_change_pct, currency=currency, fx_rates=fx_rates)
    return rate, pair, evidence


def build_holding_top10_candidate(
    holdings: list[dict] | tuple[dict, ...] | None,
    *,
    fx_rates: dict | None = None,
    min_quote_coverage_ratio: float = DEFAULT_MIN_QUOTE_COVERAGE_RATIO,
    us_nav_day_mode: str = nav_alignment.NAV_DAY_MODE_US_SAME,
) -> dict:
    """Build the holding_top10 observation/challenger snapshot.

    The conservative NAV-contribution form: rate = sum(JZBL_i * RMB_return_i) / 100.
    ``us_nav_day_mode`` threads the fund's 净值适用日 mode into US-leg accounting
    dates (v1.8.16) — it decides which official NAV day the basket snapshot is
    eligible for (basket_nav_date == pending slot key 契约).  Selection policy,
    minimum evidence and live freshness remain monitor-side concerns.
    """
    diagnostics: list[str] = []
    missing: list[dict] = []
    sleeves: dict[str, dict] = defaultdict(lambda: {
        "weight_pct": 0.0,
        "contribution_pp": 0.0,
        "quote_count": 0,
        "nav_dates": set(),
    })
    disclosed_nav_pct = 0.0
    nav_covered_pct = 0.0
    fresh_nav_covered_pct = 0.0
    fresh_quote_timestamps: list[float] = []
    weighted_sum = 0.0
    covered_nav_dates: set[str] = set()
    us_fx = None
    us_final = None

    rows = holdings if isinstance(holdings, (list, tuple)) else []
    fingerprint = basket_fingerprint(rows)
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = (row.get("code") or "").strip()
        name = (row.get("name") or "").strip()
        pos = _finite_float(row.get("position_pct"))
        if pos is None or pos <= 0:
            missing.append({"code": code, "name": name, "reason": "bad_position"})
            continue
        disclosed_nav_pct += pos

        market = normalize_market(row.get("market"))
        if not market:
            missing.append({"code": code, "name": name, "position_pct": round(pos, 4), "reason": "unknown_market"})
            continue

        local_change = row.get("change_pct")
        if local_change is None:
            local_change = row.get("change_today")
        local = _finite_float(local_change)
        if local is None:
            missing.append({"code": code, "name": name, "position_pct": round(pos, 4), "reason": "missing_quote"})
            continue

        quote_date = row.get("quote_date") or row.get("date")
        nav_date = accounting_nav_date(quote_date, market, us_nav_day_mode=us_nav_day_mode)
        if not nav_date:
            missing.append({"code": code, "name": name, "position_pct": round(pos, 4), "reason": "missing_quote_date"})
            continue

        currency = (row.get("currency") or _MARKET_CURRENCY.get(market) or "").upper()
        rmb_change, fx_pair, evidence = _rmb_leg(local, currency, fx_rates, quote_date, row)
        if rmb_change is None:
            missing.append({
                "code": code,
                "name": name,
                "position_pct": round(pos, 4),
                "reason": "missing_fx" if fx_pair else "unsupported_currency",
                **({"fx_pair": fx_pair} if fx_pair else {}),
            })
            continue

        if evidence is not None:
            us_final = us_final is not False and fx_quality.us_final_quote(
                evidence["day"], row.get("quote_time"), now=fx_rates.get("_fx_now"),
            )
            if us_fx and us_fx["day"] != evidence["day"]:
                diagnostics.append("mixed_us_sessions")
            us_fx = evidence
        nav_covered_pct += pos
        refresh_ts = _finite_float(row.get("_quote_refresh_ts"))
        if row.get("_quote_refreshed") is True and refresh_ts is not None:
            fresh_nav_covered_pct += pos
            fresh_quote_timestamps.append(refresh_ts)
        weighted_sum += pos * rmb_change
        covered_nav_dates.add(nav_date)
        sleeve = sleeves[market]
        sleeve["weight_pct"] += pos
        sleeve["contribution_pp"] += pos * rmb_change / 100.0
        sleeve["quote_count"] += 1
        sleeve["nav_dates"].add(nav_date)

    if disclosed_nav_pct <= 0:
        diagnostics.append("no_disclosed_weight")
    if nav_covered_pct <= 0:
        diagnostics.append("no_valid_quotes")

    quote_coverage_ratio = nav_covered_pct / disclosed_nav_pct if disclosed_nav_pct > 0 else 0.0
    fresh_quote_coverage_ratio = (
        fresh_nav_covered_pct / disclosed_nav_pct if disclosed_nav_pct > 0 else 0.0
    )
    if 0 < quote_coverage_ratio < min_quote_coverage_ratio:
        diagnostics.append("coverage_below_threshold")

    basket_nav_date = ""
    if len(covered_nav_dates) == 1:
        basket_nav_date = next(iter(covered_nav_dates))
    elif len(covered_nav_dates) > 1:
        diagnostics.append("mixed_nav_dates")

    # 跨市场北京白天常见 CN/HK=T、US=T-1。这个数可用于观察“此刻已知腿”的
    # partial nowcast，但不能进入 pending/error 学习：它没有唯一 NAV 会计日，
    # 后续 US=T 收盘值也尚未知。严格 rate/eligible 契约保持不变，避免把 T-1
    # 美股腿错配给 T 官净；诊断层单独暴露 mixed_nowcast_rate 供后续回放决策。
    mixed_nowcast_rate = None
    if len(covered_nav_dates) > 1 and nav_covered_pct > 0:
        mixed_nowcast_rate = round(weighted_sum / 100.0, 4)

    rate = None
    if basket_nav_date and nav_covered_pct > 0:
        rate = round(weighted_sum / 100.0, 4)

    sleeve_out = {}
    for market, data in sorted(sleeves.items()):
        sleeve_out[market] = {
            "weight_pct": round(data["weight_pct"], 4),
            "contribution_pp": round(data["contribution_pp"], 4),
            "quote_count": data["quote_count"],
            "nav_dates": sorted(data["nav_dates"]),
        }

    eligible = rate is not None and quote_coverage_ratio >= min_quote_coverage_ratio and "mixed_nav_dates" not in diagnostics
    return {
        "model": MODEL_NAME,
        "formula_version": FORMULA_VERSION,
        "basket_fingerprint": fingerprint,
        "rate": rate,
        "mixed_nowcast_rate": mixed_nowcast_rate,
        "accounting_nav_dates": sorted(covered_nav_dates),
        "basket_nav_date": basket_nav_date,
        "eligible": eligible,
        "quote_coverage_ratio": round(quote_coverage_ratio, 4),
        "fresh_quote_coverage_ratio": round(fresh_quote_coverage_ratio, 4),
        "quote_refresh_oldest_ts": min(fresh_quote_timestamps) if fresh_quote_timestamps else None,
        "nav_covered_pct": round(nav_covered_pct, 4),
        "disclosed_nav_pct": round(disclosed_nav_pct, 4),
        "min_quote_coverage_ratio": min_quote_coverage_ratio,
        **({"us_fx": us_fx, "us_final": us_final} if us_fx is not None else {}),
        "sleeves": sleeve_out,
        "missing_quotes": missing,
        "diagnostics": diagnostics,
    }


def _compact_ymd(value) -> str:
    compact = re.sub(r"\D", "", str(value or ""))[:8]
    return compact if len(compact) == 8 else ""


def _parse_ymd(compact: str) -> date | None:
    try:
        return date(int(compact[:4]), int(compact[4:6]), int(compact[6:8]))
    except (TypeError, ValueError):
        return None


def v2_accounting_nav_date(quote_date, market, us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME) -> str:
    """v2 腿报价日 → 官净会计日:US 按净值适用日模式映射;CN / HK / JP / KR 即报价日(北京白天收盘)。"""
    compact = _compact_ymd(quote_date)
    if not compact:
        return ""
    mk = v2_normalize_market(market)
    if mk == "US":
        return nav_alignment.us_session_nav_date(compact, us_nav_day_mode)
    if mk in ("CN", "HK", "JP", "KR"):
        return compact
    return ""


def _v2_market_session_open(market: str, session_date: str):
    """该市场在 session_date 是否开市:True / False(周末、全休日)/ None(日历未覆盖、无法判定)。"""
    if market == "CN":
        day = _parse_ymd(session_date)
        if day is None:
            return None
        try:
            return trading_calendar.is_trading_day(day)
        except NotImplementedError:
            return None
    family = _V2_SESSION_FAMILY.get(market)
    if not family:
        return None
    return session_schedule.is_session_day(family, session_date)


def v2_target_sessions(market: str, target_nav_date: str, us_nav_day_mode: str) -> list[str]:
    """会计日恰为目标净值日的该市场 session 日历日(升序)。

    CN / HK / JP / KR 的会计日即报价日 → 只有目标日本身;US 按净值适用日模式反查:same 模式是
    (上一 A 股交易日, T],next 模式是 [上一 A 股交易日, T)(含中国长假期间并入的多场)。
    """
    target = _compact_ymd(target_nav_date)
    if not target:
        return []
    if market != "US":
        return [target]
    day = _parse_ymd(target)
    if day is None:
        return []
    out = []
    for back in range(_V2_TARGET_SESSION_LOOKBACK_DAYS + 1):
        candidate = (day - timedelta(days=back)).strftime("%Y%m%d")
        if nav_alignment.us_session_nav_date(candidate, us_nav_day_mode) == target:
            out.append(candidate)
    return sorted(out)


def v2_target_session_status(market: str, target_nav_date: str, us_nav_day_mode: str) -> str:
    """目标净值日对应 session 的开市状态:open(任一场开市)/ closed(全部日历确认休市)/ unknown。"""
    sessions = v2_target_sessions(market, target_nav_date, us_nav_day_mode)
    if not sessions:
        return "unknown"
    statuses = [_v2_market_session_open(market, s) for s in sessions]
    if any(st is True for st in statuses):
        return "open"
    if all(st is False for st in statuses):
        return "closed"
    return "unknown"


def v2_abs_change_limit(market: str, row: dict | None = None) -> float | None:
    """单成分 |change_pct| 上限(pp);未知市场 → None(不设限,该腿本就进不来)。"""
    if market == "CN":
        quote_code = str((row or {}).get("quote_code") or "").strip().lower()
        prefix = quote_code[:2] if quote_code[:2] in ("sh", "sz", "bj") else ""
        digits = quote_code[2:] if prefix else str((row or {}).get("code") or "").strip()
        if prefix == "bj" or (prefix not in ("sh", "sz") and digits.startswith(("4", "8", "92"))):
            return _V2_CN_LIMIT_BSE
        if (prefix in ("sh", "") and digits.startswith(("688", "689"))) or (
            prefix in ("sz", "") and digits.startswith(("300", "301"))
        ):
            return _V2_CN_LIMIT_GROWTH
        return _V2_CN_LIMIT_MAIN
    return _V2_ABS_CHANGE_LIMIT.get(market)


def build_holding_top10_v2_candidate(
    holdings: list[dict] | tuple[dict, ...] | None,
    *,
    target_nav_date: str,
    fx_rates: dict | None = None,
    min_quote_coverage_ratio: float = DEFAULT_MIN_QUOTE_COVERAGE_RATIO,
    us_nav_day_mode: str = nav_alignment.NAV_DAY_MODE_US_SAME,
) -> dict:
    """holding_top10_v2 影子快照(纯函数,零网络)。公式与 raw 相同:sum(JZBL × 人民币涨跌) / 100。

    相对 raw 的差别(raw ``build_holding_top10_candidate`` 逐位不变):

    1. **逐腿对照目标净值日**(``target_nav_date`` = pending 槽 key):腿的会计日早于目标(lag)时,
       看该市场映射到目标日的 session —— 日历确认整日休市(CN 用 ``trading_calendar``,US / HK / JP /
       KR 用 ``session_schedule.is_session_day``)→ 按 **0 收益保留权重**(本币与汇率都按 0,近似),
       诊断记 ``holiday_zero:{市场}``;开市却停在旧 session → ``missing_quote``;日历未覆盖 / 无法判定 →
       ``session_unconfirmed``。两者都剔除、不计覆盖率。单一会计日但过期同样逐腿按此处理。
       会计日晚于目标(lead,如北京白天 A / 港股腿已滚到 T+1)维持 mixed、不处理。
    2. **日韩腿**:JP / KR 市场身份由 v2 专用的报价适配器 opt-in 填入;会计日 = 报价日;FX 中性近似,
       行带 ``fx_neutral_markets``、诊断记 ``fx_neutral_approx``。
    3. **离群守卫**:|本币涨跌| 超 ``v2_abs_change_limit`` → ``abnormal_quote`` 剔除、不计覆盖率。

    合格条件与 raw 相同(覆盖率 ≥ 阈值、唯一会计日);是否与槽 key 一致、报价新鲜度由 monitor 判。
    """
    target = _compact_ymd(target_nav_date)
    diagnostics: list[str] = []
    missing: list[dict] = []
    sleeves: dict[str, dict] = defaultdict(lambda: {
        "weight_pct": 0.0,
        "contribution_pp": 0.0,
        "quote_count": 0,
        "nav_dates": set(),
    })
    disclosed_nav_pct = 0.0
    nav_covered_pct = 0.0
    fresh_nav_covered_pct = 0.0
    fresh_quote_timestamps: list[float] = []
    weighted_sum = 0.0
    covered_nav_dates: set[str] = set()
    us_fx = None
    us_final = None
    holiday_zero_markets: set[str] = set()
    fx_neutral_markets: set[str] = set()
    session_status_cache: dict[str, str] = {}

    def _session_status(market):
        if market not in session_status_cache:
            session_status_cache[market] = v2_target_session_status(market, target, us_nav_day_mode)
        return session_status_cache[market]

    rows = holdings if isinstance(holdings, (list, tuple)) else []
    fingerprint = basket_fingerprint(rows)
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = (row.get("code") or "").strip()
        name = (row.get("name") or "").strip()
        pos = _finite_float(row.get("position_pct"))
        if pos is None or pos <= 0:
            missing.append({"code": code, "name": name, "reason": "bad_position"})
            continue
        disclosed_nav_pct += pos
        leg = {"code": code, "name": name, "position_pct": round(pos, 4)}

        market = v2_normalize_market(row.get("market"))
        if not market:
            missing.append({**leg, "reason": "unknown_market"})
            continue

        local_change = row.get("change_pct")
        if local_change is None:
            local_change = row.get("change_today")
        local = _finite_float(local_change)
        if local is None:
            missing.append({**leg, "market": market, "reason": "missing_quote"})
            continue

        quote_date = row.get("quote_date") or row.get("date")
        nav_date = v2_accounting_nav_date(quote_date, market, us_nav_day_mode=us_nav_day_mode)
        if not nav_date:
            missing.append({**leg, "market": market, "reason": "missing_quote_date"})
            continue

        holiday_zero = False
        if target and nav_date < target:
            status = _session_status(market)
            if status == "closed":
                holiday_zero = True
            elif status == "open":
                missing.append({**leg, "market": market, "reason": "missing_quote",
                                "quote_nav_date": nav_date})
                continue
            else:
                missing.append({**leg, "market": market, "reason": "session_unconfirmed",
                                "quote_nav_date": nav_date})
                continue

        evidence = None
        if holiday_zero:
            rmb_change = 0.0
            nav_date = target
            holiday_zero_markets.add(market)
        else:
            limit = v2_abs_change_limit(market, row)
            if limit is not None and abs(local) > limit:
                missing.append({**leg, "market": market, "reason": "abnormal_quote",
                                "change_pct": round(local, 4)})
                continue
            if market in _V2_FX_NEUTRAL_MARKETS:
                rmb_change = local
                fx_neutral_markets.add(market)
            else:
                currency = (row.get("currency") or _V2_MARKET_CURRENCY.get(market) or "").upper()
                rmb_change, fx_pair, evidence = _rmb_leg(local, currency, fx_rates, quote_date, row)
                if rmb_change is None:
                    missing.append({
                        **leg,
                        "market": market,
                        "reason": "missing_fx" if fx_pair else "unsupported_currency",
                        **({"fx_pair": fx_pair} if fx_pair else {}),
                    })
                    continue

        if evidence is not None:
            us_final = us_final is not False and fx_quality.us_final_quote(
                evidence["day"], row.get("quote_time"), now=fx_rates.get("_fx_now"),
            )
            if us_fx and us_fx["day"] != evidence["day"]:
                diagnostics.append("mixed_us_sessions")
            us_fx = evidence
        nav_covered_pct += pos
        refresh_ts = _finite_float(row.get("_quote_refresh_ts"))
        if row.get("_quote_refreshed") is True and refresh_ts is not None:
            fresh_nav_covered_pct += pos
            fresh_quote_timestamps.append(refresh_ts)
        weighted_sum += pos * rmb_change
        covered_nav_dates.add(nav_date)
        sleeve = sleeves[market]
        sleeve["weight_pct"] += pos
        sleeve["contribution_pp"] += pos * rmb_change / 100.0
        sleeve["quote_count"] += 1
        sleeve["nav_dates"].add(nav_date)

    if disclosed_nav_pct <= 0:
        diagnostics.append("no_disclosed_weight")
    if nav_covered_pct <= 0:
        diagnostics.append("no_valid_quotes")
    if not target:
        diagnostics.append("target_nav_date_invalid")

    quote_coverage_ratio = nav_covered_pct / disclosed_nav_pct if disclosed_nav_pct > 0 else 0.0
    fresh_quote_coverage_ratio = (
        fresh_nav_covered_pct / disclosed_nav_pct if disclosed_nav_pct > 0 else 0.0
    )
    if 0 < quote_coverage_ratio < min_quote_coverage_ratio:
        diagnostics.append("coverage_below_threshold")

    basket_nav_date = ""
    if len(covered_nav_dates) == 1:
        basket_nav_date = next(iter(covered_nav_dates))
    elif len(covered_nav_dates) > 1:
        diagnostics.append("mixed_nav_dates")
    for market in sorted(holiday_zero_markets):
        diagnostics.append(f"holiday_zero:{market}")
    if fx_neutral_markets:
        diagnostics.append("fx_neutral_approx")

    mixed_nowcast_rate = None
    if len(covered_nav_dates) > 1 and nav_covered_pct > 0:
        mixed_nowcast_rate = round(weighted_sum / 100.0, 4)

    rate = None
    if basket_nav_date and nav_covered_pct > 0:
        rate = round(weighted_sum / 100.0, 4)

    sleeve_out = {}
    for market, data in sorted(sleeves.items()):
        sleeve_out[market] = {
            "weight_pct": round(data["weight_pct"], 4),
            "contribution_pp": round(data["contribution_pp"], 4),
            "quote_count": data["quote_count"],
            "nav_dates": sorted(data["nav_dates"]),
        }

    eligible = (
        rate is not None
        and quote_coverage_ratio >= min_quote_coverage_ratio
        and "mixed_nav_dates" not in diagnostics
    )
    return {
        "model": V2_MODEL_NAME,
        "formula_version": V2_FORMULA_VERSION,
        "basket_fingerprint": fingerprint,
        "target_nav_date": target,
        "rate": rate,
        "mixed_nowcast_rate": mixed_nowcast_rate,
        "accounting_nav_dates": sorted(covered_nav_dates),
        "basket_nav_date": basket_nav_date,
        "eligible": eligible,
        "quote_coverage_ratio": round(quote_coverage_ratio, 4),
        "fresh_quote_coverage_ratio": round(fresh_quote_coverage_ratio, 4),
        "quote_refresh_oldest_ts": min(fresh_quote_timestamps) if fresh_quote_timestamps else None,
        "nav_covered_pct": round(nav_covered_pct, 4),
        "disclosed_nav_pct": round(disclosed_nav_pct, 4),
        "min_quote_coverage_ratio": min_quote_coverage_ratio,
        "holiday_zero_markets": sorted(holiday_zero_markets),
        "fx_neutral_markets": sorted(fx_neutral_markets),
        **({"us_fx": us_fx, "us_final": us_final} if us_fx is not None else {}),
        "sleeves": sleeve_out,
        "missing_quotes": missing,
        "diagnostics": diagnostics,
    }
