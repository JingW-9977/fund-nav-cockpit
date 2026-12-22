"""资金流调整后的组合收益曲线服务。

官方历史与今日预估分开计算、分开缓存：官方段复用真实份额流水与官方复权净值，
今日预估复用 positions 的 preview 真源，并按目标净值日剔除已进入官方曲线的贡献。
前端只消费服务端给出的点，不自行拼收益算法。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from pathlib import Path
from threading import Lock
from typing import Mapping, Sequence

from core import funds_schema, mutual_history
from core.mutual_identity import is_mutual
from core.funds_schema import FundViews
from core.data import FETCHER
from core.user_store import require_store
from core.fund_sanitizer import (
    FIELD_FAILED_PENDING,
    FIELD_HISTORY,
    FIELD_LEGACY_PENDING_SELL,
    FIELD_PENDING_SELLS,
)
from core.money import money_state_token, stored_decimal, strict_decimal
from core.portfolio_returns import (
    FORMULA_VERSION,
    SCOPE_A_SHARE,
    SCOPE_ALL,
    SCOPE_OVERSEAS,
    SHARES_DUST,
    VALID_SCOPES,
    OfficialNavSeries,
    build_portfolio_return_series,
    build_share_timeline,
)
from core.monthly_earnings import timeline_is_approximate
from core.timeutil import parse_ymd, today_bjt
from core.valuation import market_facts
from web.fund_ops import PNL_METHOD_UNAVAILABLE, resolve_market_group
from web import dashboard_identity
from web.observability import record_stage, stage, stage_elapsed_ms
from web.services.monitor_service import get_positions_result
from web.services.official_nav_history import (
    _fetch_nav_records,
    _holding_start,
    _nav_max_pages,
    _nav_series_from_records_window,
    _relevant_funds,
    _history_series,
    _slice_nav_records as _slice_nav_records,
    _stat_identity,
    history_policy,
)


PERIOD_DAYS = "days"
PERIOD_YTD = "ytd"
PERIOD_HOLDING = "holding"
VALID_PERIODS = frozenset({PERIOD_DAYS, PERIOD_YTD, PERIOD_HOLDING})
ALLOWED_DAYS = frozenset({7, 30, 90})

OFFICIAL_COVERAGE_PCT = Decimal("95")
PARTIAL_COVERAGE_PCT = Decimal("80")


logger = logging.getLogger(__name__)

_MARKET_TO_SCOPE = {"A股": SCOPE_A_SHARE, "海外": SCOPE_OVERSEAS}
_PCT_QUANTUM = Decimal("0.000001")
_MONEY_QUANTUM = Decimal("0.01")
_COVERAGE_QUANTUM = Decimal("0.01")
_MARKET_RECONCILE_FIELDS = (
    "daily_pnl",
    "cumulative_pnl",
    "actual_exposure",
    "covered_exposure",
    "closing_exposure",
)

_OFFICIAL_CACHE_TTL_SEC = 60.0
_OFFICIAL_CACHE_MAX_ENTRIES = 16
_OFFICIAL_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_OFFICIAL_CACHE_LOCK = Lock()
_TOKEN_MEMO_MAX_ENTRIES = 32
_TOKEN_MEMO: "OrderedDict[tuple[str, str], tuple[tuple, str]]" = OrderedDict()
_TOKEN_MEMO_LOCK = Lock()


@dataclass
class _KeyLockEntry:
    lock: Lock
    users: int = 0


_OFFICIAL_KEY_LOCKS: dict[tuple, _KeyLockEntry] = {}


def _scope_of(store) -> str:
    return f"user:{require_store(store).username}"      # T57:store 必传,无 legacy 槽


def _memoized_file_token(kind: str, path, builder) -> str:
    """stat 未变时复用已验证摘要；构建前后身份不同则重读，避免把旧字节绑到新身份。"""
    path = Path(path)
    key = (kind, str(path))
    for _attempt in range(3):
        before = _stat_identity(path)
        with _TOKEN_MEMO_LOCK:
            cached = _TOKEN_MEMO.get(key)
            if cached is not None and cached[0] == before:
                _TOKEN_MEMO.move_to_end(key)
                return cached[1]
        token = builder(path)
        after = _stat_identity(path)
        if before != after:
            continue
        with _TOKEN_MEMO_LOCK:
            _TOKEN_MEMO[key] = (after, token)
            _TOKEN_MEMO.move_to_end(key)
            while len(_TOKEN_MEMO) > _TOKEN_MEMO_MAX_ENTRIES:
                _TOKEN_MEMO.popitem(last=False)
        return token
    raise dashboard_identity.IdentityDrift(f"收益缓存事实文件持续变化:{path}")


def _file_content_token_uncached(path) -> str:
    """按确切文件字节生成轻量校验令牌；缺失与读取失败使用不同状态。"""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise RuntimeError(f"收益缓存事实文件不可读:{path}") from exc
    return f"sha256:{digest.hexdigest()}"


def _file_content_token(path) -> str:
    return _memoized_file_token("content", path, _file_content_token_uncached)


def get_portfolio_returns_cache_token(*, user: str, store) -> dict:
    """返回浏览器收益缓存的本地事实令牌，不触发 monitor 或历史 NAV 网络请求。

    令牌覆盖账户资金文件、组合历史快照、当前官方缓存,以及决定「A股 / 海外」分组的官方市场证据
    (v1.16.0:正式资料更新改了某只基金的归属时,持仓文件不变,分组却变了)。上游对旧 NAV 的事后修订只有在
    下一次精确收益构建取到后才能发现，因此前端仍需按 ``exact_revalidate_after_seconds``
    周期性精确重验，不能把本令牌当成远端历史永久新鲜证明。
    """
    resolved = require_store(store)
    subject = hashlib.sha256(
        f"{user}\0{resolved.username}\0{resolved.root}".encode("utf-8")
    ).hexdigest()
    codes = dashboard_identity.fund_codes(resolved)
    sources = {
        "business_date": today_bjt().isoformat(),
        "mutual_history": "verified_dividend_v3",
        "funds": _file_content_token(resolved.funds_file),
        "history": _file_content_token(resolved.history_file),
        # 账户相关分片的 actual、买入累计净值与入账账本共同构成官方金额依据；
        # identity helper 每次核完整 entry 文件身份，不再读取已退役的整表 CACHE_FILE。
        "money_basis": dashboard_identity.money_basis(resolved, codes),
        "market_evidence": market_facts.evidence_identity(codes),
    }
    encoded = json.dumps(sources, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema": "portfolio_returns_cache_token_v1",
        "account": f"sha256:{subject}",
        "data_token": f"sha256:{hashlib.sha256(encoded).hexdigest()}",
        "exact_revalidate_after_seconds": 21600,
    }


def _funds_view(store) -> FundViews:
    """收益走势的基金读取视图(v1.12.23 T11 第③组改读 `FundTable.views`)。

    ok 行原对象、缺 name 行兜底成 code 的浅拷贝，隔离行剔除 —— 与此前 `sanitize_fund_list` 逐位相同、
    同一条脏行告警。本模块下游的 `funds` 参数全部出自这里(经 `_relevant_funds` 过滤),code / name
    恒可用，不再逐处重跑 `addressable_rows`。"""
    with stage("funds_view_load"):
        table = require_store(store).load_funds_table()
    return funds_schema.read_views(
        table,
        consumer="portfolio_returns",
        scope=getattr(store, "username", None),
    )


def _fund_scope(fund: Mapping) -> str:
    market = resolve_market_group(fund.get("name"), fund.get("market_group"), fund.get("code"))
    return _MARKET_TO_SCOPE[market]


def _position_official_navs(positions_data: Mapping) -> dict[str, Decimal]:
    """提取 positions 已确认的最近官方单位净值，供 NAV 全段失败时估 coverage。"""

    result = {}
    for position in positions_data.get("positions") or ():
        if not isinstance(position, Mapping):
            continue
        code = position.get("code")
        nav = strict_decimal(position.get("nav"))
        if isinstance(code, str) and code and nav is not None and nav > 0:
            result[code] = nav
    return result


def _fallback_nav_fingerprint(nav_by_code: Mapping[str, Decimal]) -> str:
    payload = [
        [code, _decimal_fingerprint_token(nav)]
        for code, nav in sorted(nav_by_code.items())
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(raw.encode()).hexdigest()}"


def _fingerprint_value(value):
    """把交易相关原始值投影成稳定、可 JSON 化的无损令牌。"""

    if value is None:
        return ["none"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, (int, float, Decimal)):
        return ["number", money_state_token(value)]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, Mapping):
        return [
            "mapping",
            [
                [str(key), _fingerprint_value(item)]
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            ],
        ]
    if isinstance(value, (list, tuple)):
        return ["sequence", [_fingerprint_value(item) for item in value]]
    return ["unsupported", type(value).__name__]


def _transaction_fingerprint(funds: FundViews, scope_by_code: Mapping[str, str]) -> str:
    rows = []
    # 只记录会影响份额时间线的原始事实。公司行动由 nav_data 指纹负责；这里不能用
    # 缺 NAV 的 build_share_timeline 派生 steps，否则同一请求内会和正式 NAV-aware
    # 时间线出现两个口径。
    for fund in sorted(funds, key=lambda item: item["code"]):
        code = fund["code"]

        def field_token(field: str):
            return ["missing"] if field not in fund else _fingerprint_value(fund.get(field))

        rows.append({
            "code": code,
            "scope": scope_by_code.get(code),
            "current_shares": _fingerprint_value(fund.get("shares")),
            "created": _fingerprint_value(fund.get("created")),
            FIELD_HISTORY: field_token(FIELD_HISTORY),
            FIELD_PENDING_SELLS: field_token(FIELD_PENDING_SELLS),
            FIELD_FAILED_PENDING: field_token(FIELD_FAILED_PENDING),
            FIELD_LEGACY_PENDING_SELL: field_token(FIELD_LEGACY_PENDING_SELL),
        })
    payload = json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(payload.encode()).hexdigest()}"


def _decimal_fingerprint_token(value: Decimal | None) -> str:
    if value is None:
        return "none"
    parts = value.as_tuple()
    digits = "".join(str(digit) for digit in parts.digits) or "0"
    return f"{parts.sign}:{digits}:{parts.exponent}"


def _nav_fingerprint(
    codes: Sequence[str],
    nav_by_code: Mapping[str, OfficialNavSeries],
    fallback_nav_by_code: Mapping[str, Decimal],
) -> str:
    digest = hashlib.sha256()
    for code in sorted(codes):
        digest.update(f"code:{code}\n".encode())
        series = nav_by_code.get(code, OfficialNavSeries((), ()))
        if not series.points:
            fallback = fallback_nav_by_code.get(code)
            digest.update(
                f"unavailable|fallback:{_decimal_fingerprint_token(fallback)}\n".encode()
            )
            continue
        for point in series.points:
            row = "|".join((
                point.day.isoformat(),
                _decimal_fingerprint_token(point.nav),
                _decimal_fingerprint_token(point.wealth),
                point.event or "",
                str(point.segment),
                _decimal_fingerprint_token(point.cash_dividend),
                _decimal_fingerprint_token(point.share_multiplier),
            ))
            digest.update(f"{row}\n".encode())
    return f"sha256:{digest.hexdigest()}"


def _requested_start(
    period: str,
    days: int,
    today: date,
    funds: Sequence[Mapping],
) -> date | None:
    if period == PERIOD_DAYS:
        return today - timedelta(days=days)
    if period == PERIOD_YTD:
        return date(today.year, 1, 1)
    return _holding_start(funds)


def _fetch_nav_series(
    funds: FundViews,
    *,
    max_pages: int,
    require_complete: bool,
    start: date | None,
    end: date,
    policy=None,
) -> tuple[dict[str, OfficialNavSeries], list[str]]:
    nav_by_code: dict[str, OfficialNavSeries] = {}
    unavailable = []
    if not funds:
        return nav_by_code, unavailable

    with stage("returns_nav_fetch"):
        def fetch_one(fund):
            code = fund["code"]
            # 历史官净走专用超时 / 重试 / 总预算；未传策略的旧调用形状保持不变。
            extra = {} if policy is None else {"policy": policy}
            if is_mutual(code):
                records = mutual_history.records(
                    FETCHER.mutual_session, code, start=start, deadline=getattr(policy, "deadline", None),
                )
            else:
                records = FETCHER.get_nav_full(
                    code, max_pages=max_pages, require_complete=require_complete, **extra,
                )
            return code, _history_series(code, records or (), start=start, end=end)

        with ThreadPoolExecutor(
            max_workers=min(4, len(funds)),
            thread_name_prefix="returns-fetch",
        ) as pool:
            futures = {pool.submit(fetch_one, fund): fund["code"] for fund in funds}
            for future in as_completed(futures):
                code = futures[future]
                try:
                    fetched_code, series = future.result()
                except Exception:  # noqa: BLE001 - 单基金抓取失败不得拖垮其余覆盖率事实
                    unavailable.append(code)
                    continue
                nav_by_code[fetched_code] = series
                if not series.points:
                    unavailable.append(fetched_code)
    return nav_by_code, sorted(set(unavailable))


@contextmanager
def _official_key_lock(key: tuple):
    with _OFFICIAL_CACHE_LOCK:
        entry = _OFFICIAL_KEY_LOCKS.get(key)
        if entry is None:
            entry = _OFFICIAL_KEY_LOCKS[key] = _KeyLockEntry(Lock())
        entry.users += 1
    try:
        with entry.lock:
            yield
    finally:
        with _OFFICIAL_CACHE_LOCK:
            entry.users -= 1
            if (
                entry.users == 0
                and key not in _OFFICIAL_CACHE
                and _OFFICIAL_KEY_LOCKS.get(key) is entry
            ):
                _OFFICIAL_KEY_LOCKS.pop(key, None)


def _official_cache_get(key: tuple) -> dict | None:
    with _OFFICIAL_CACHE_LOCK:
        entry = _OFFICIAL_CACHE.get(key)
        if entry is None:
            return None
        if time.monotonic() - entry["ts"] >= _OFFICIAL_CACHE_TTL_SEC:
            _OFFICIAL_CACHE.pop(key, None)
            lock_entry = _OFFICIAL_KEY_LOCKS.get(key)
            if lock_entry is not None and lock_entry.users == 0:
                _OFFICIAL_KEY_LOCKS.pop(key, None)
            return None
        _OFFICIAL_CACHE.move_to_end(key)
        return entry["bundle"]


def _official_cache_put(key: tuple, bundle: dict) -> None:
    with _OFFICIAL_CACHE_LOCK:
        _OFFICIAL_CACHE[key] = {"ts": time.monotonic(), "bundle": bundle}
        _OFFICIAL_CACHE.move_to_end(key)
        while len(_OFFICIAL_CACHE) > _OFFICIAL_CACHE_MAX_ENTRIES:
            old_key, _entry = _OFFICIAL_CACHE.popitem(last=False)
            entry = _OFFICIAL_KEY_LOCKS.get(old_key)
            if entry is not None and entry.users == 0:
                _OFFICIAL_KEY_LOCKS.pop(old_key, None)


def _returns_cache_clear() -> None:
    """测试用：清空收益曲线官方段缓存与单飞锁。"""

    with _OFFICIAL_CACHE_LOCK:
        _OFFICIAL_CACHE.clear()
        _OFFICIAL_KEY_LOCKS.clear()


def _build_official_bundle(
    funds: FundViews,
    scope_by_code: Mapping[str, str],
    fallback_nav_by_code: Mapping[str, Decimal],
    *,
    requested_start: date | None,
    today: date,
) -> dict:
    max_pages = _nav_max_pages(requested_start, today)
    nav_by_code, nav_unavailable = _fetch_nav_series(
        funds,
        max_pages=max_pages,
        # 窗口页数可以裁剪，但裁剪范围内任一分页失败都必须整只降级。
        # 否则单基金日期网格也会跟着残缺，跨多日收益会被伪装成一个覆盖率 100% 的官方日。
        require_complete=True,
        start=requested_start,
        end=today,
        policy=history_policy(),
    )
    timeline_by_code = {
        fund["code"]: build_share_timeline(
            fund,
            nav_by_code.get(fund["code"], OfficialNavSeries((), ())),
        )
        for fund in funds
    }
    return _calculate_official_bundle(
        funds,
        scope_by_code,
        fallback_nav_by_code,
        nav_by_code=nav_by_code,
        nav_unavailable=nav_unavailable,
        timeline_by_code=timeline_by_code,
        requested_start=requested_start,
        today=today,
    )


def _calculate_official_bundle(
    funds: FundViews,
    scope_by_code: Mapping[str, str],
    fallback_nav_by_code: Mapping[str, Decimal],
    *,
    nav_by_code: Mapping[str, OfficialNavSeries],
    nav_unavailable: Sequence[str],
    timeline_by_code: Mapping,
    requested_start: date | None,
    today: date,
) -> dict:

    calculation_started = time.perf_counter()
    combined = build_portfolio_return_series(
        funds,
        nav_by_code,
        scope_by_code,
        requested_scope=SCOPE_ALL,
        requested_start=requested_start,
        end_day=today,
        timeline_by_code=timeline_by_code,
        fallback_nav_by_code=fallback_nav_by_code,
        official_threshold_pct=OFFICIAL_COVERAGE_PCT,
        partial_threshold_pct=PARTIAL_COVERAGE_PCT,
    )
    calendar_days = [date.fromisoformat(point["date"]) for point in combined["points"]]
    by_scope = {SCOPE_ALL: combined}
    for scope in (SCOPE_A_SHARE, SCOPE_OVERSEAS):
        by_scope[scope] = build_portfolio_return_series(
            funds,
            nav_by_code,
            scope_by_code,
            requested_scope=scope,
            requested_start=requested_start,
            end_day=today,
            calendar_days=calendar_days,
            timeline_by_code=timeline_by_code,
            fallback_nav_by_code=fallback_nav_by_code,
            official_threshold_pct=OFFICIAL_COVERAGE_PCT,
            partial_threshold_pct=PARTIAL_COVERAGE_PCT,
        )
    record_stage("returns_calculate", stage_elapsed_ms(calculation_started))
    return {
        "by_scope": by_scope,
        "nav_fingerprint": _nav_fingerprint(
            [fund["code"] for fund in funds],
            nav_by_code,
            fallback_nav_by_code,
        ),
        "nav_unavailable": nav_unavailable,
        # 流水与当前份额对不平、只能按已记流水近似的基金(与收益日历同一份额时间线口径)。
        "earnings_degraded_codes": sorted(
            code for code, timeline in timeline_by_code.items() if timeline_is_approximate(timeline)
        ),
    }


def _quantized_float(value, quantum: Decimal, *, rounding=None):
    if value is None:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        if not number.is_finite():
            return None
        with localcontext() as ctx:
            ctx.prec = 40
            quantized = (
                number.quantize(quantum, rounding=rounding)
                if rounding is not None
                else number.quantize(quantum)
            )
        result = float(quantized)
    except (ArithmeticError, InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result):
        return None
    return 0.0 if result == 0 else result


def _serialize_official(result: Mapping) -> dict:
    points = []
    for point in result.get("points") or ():
        points.append({
            "date": point.get("date"),
            "interval_start": point.get("interval_start"),
            "daily_return": _quantized_float(point.get("daily_return"), _PCT_QUANTUM),
            "cumulative_return": _quantized_float(
                point.get("cumulative_return"),
                _PCT_QUANTUM,
            ),
            "daily_pnl": _quantized_float(point.get("daily_pnl"), _MONEY_QUANTUM),
            "cumulative_pnl": _quantized_float(
                point.get("cumulative_pnl"),
                _MONEY_QUANTUM,
            ),
            "actual_exposure": _quantized_float(
                point.get("actual_exposure"),
                _MONEY_QUANTUM,
            ),
            "covered_exposure": _quantized_float(
                point.get("covered_exposure"),
                _MONEY_QUANTUM,
            ),
            "closing_exposure": _quantized_float(
                point.get("closing_exposure"),
                _MONEY_QUANTUM,
            ),
            "coverage_pct": _quantized_float(
                point.get("coverage_pct"),
                _COVERAGE_QUANTUM,
                rounding=ROUND_FLOOR,
            ),
            "quality": point.get("quality"),
            "precision": point.get("precision"),
            "events": list(point.get("events") or ()),
        })
    summary = result.get("summary") or {}
    return {
        "formula_version": result.get("formula_version"),
        "scope": result.get("scope"),
        "period_start": result.get("period_start"),
        "period_complete": bool(result.get("period_complete")),
        "official_as_of": result.get("official_as_of"),
        "summary": {
            "period_return": _quantized_float(summary.get("period_return"), _PCT_QUANTUM),
            "period_pnl": _quantized_float(summary.get("period_pnl"), _MONEY_QUANTUM),
            "precision": summary.get("precision"),
        },
        "points": points,
        "degraded_codes": list(result.get("degraded_codes") or ()),
        "degraded_reasons": dict(result.get("degraded_reasons") or {}),
        "mutual_gap_dates": list(result.get("mutual_gap_dates") or ()),
        "mutual_gap_codes": list(result.get("mutual_gap_codes") or ()),
    }


def _finite_decimal(value) -> Decimal | None:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def _reconcile_projected_triplet(
    combined: dict,
    domestic: dict,
    overseas: dict,
    field: str,
    quantum: Decimal,
) -> None:
    """消除三条 JSON number 各自量化产生的至多一个 quantum 舍入差。

    组合值保持权威；余数分配给绝对金额更大的市场桶，降低相对误差。只有差值不超过
    一个量化单位时才处理，不能拿投影层掩盖真正的分桶算法错误。
    """

    total = _finite_decimal(combined.get(field))
    a_share = _finite_decimal(domestic.get(field))
    abroad = _finite_decimal(overseas.get(field))
    if total is None or a_share is None or abroad is None:
        return
    residual = total - a_share - abroad
    if residual == 0 or abs(residual) > quantum:
        return
    if abs(a_share) >= abs(abroad):
        domestic[field] = _quantized_float(total - abroad, quantum)
    else:
        overseas[field] = _quantized_float(total - a_share, quantum)


def _reconcile_serialized_market_buckets(by_scope: Mapping[str, dict]) -> None:
    combined = by_scope[SCOPE_ALL]
    domestic = by_scope[SCOPE_A_SHARE]
    overseas = by_scope[SCOPE_OVERSEAS]
    combined_points = {point.get("date"): point for point in combined.get("points") or ()}
    domestic_points = {point.get("date"): point for point in domestic.get("points") or ()}
    overseas_points = {point.get("date"): point for point in overseas.get("points") or ()}
    for day in combined_points.keys() & domestic_points.keys() & overseas_points.keys():
        for field in _MARKET_RECONCILE_FIELDS:
            _reconcile_projected_triplet(
                combined_points[day],
                domestic_points[day],
                overseas_points[day],
                field,
                _MONEY_QUANTUM,
            )

    if len({result.get("official_as_of") for result in by_scope.values()}) == 1:
        _reconcile_projected_triplet(
            combined["summary"],
            domestic["summary"],
            overseas["summary"],
            "period_pnl",
            _MONEY_QUANTUM,
        )


def _reconcile_preview_market_buckets(
    preview_by_scope: Mapping[str, dict | None],
) -> None:
    combined = preview_by_scope.get(SCOPE_ALL)
    domestic = preview_by_scope.get(SCOPE_A_SHARE)
    overseas = preview_by_scope.get(SCOPE_OVERSEAS)
    if not isinstance(combined, dict) or not isinstance(domestic, dict) or not isinstance(overseas, dict):
        return
    # 三个 scope 的最后可见累计基点可能不同（组合 partial、A股 official、海外滞后）；
    # 只在真实残差 <= 1 分时投影对齐，因此无需用 base_date 相同作为先决条件。
    for field in ("daily_pnl", "cumulative_pnl"):
        _reconcile_projected_triplet(
            combined,
            domestic,
            overseas,
            field,
            _MONEY_QUANTUM,
        )


def _scope_codes(funds: FundViews, scope_by_code: Mapping[str, str], scope: str) -> set[str]:
    return {
        fund["code"]
        for fund in funds
        if scope == SCOPE_ALL or scope_by_code.get(fund["code"]) == scope
    }


def _holding_return(positions_data: Mapping, codes: set[str], scope: str):
    if scope == SCOPE_ALL:
        return _quantized_float(positions_data.get("total_rate"), _PCT_QUANTUM)
    numerator = Decimal("0")
    denominator = Decimal("0")
    for position in positions_data.get("positions") or ():
        if (position.get("cleared_today") or position.get("code") not in codes
                or position.get("pnl_method") == PNL_METHOD_UNAVAILABLE):
            continue
        try:
            cost = Decimal(str(position.get("total_cost")))
            rate = Decimal(str(position.get("pnl_rate")))
        except (ArithmeticError, InvalidOperation, TypeError, ValueError):
            continue
        if cost <= 0 or not cost.is_finite() or not rate.is_finite():
            continue
        numerator += rate * cost
        denominator += cost
    if denominator <= 0:
        return None
    return _quantized_float(numerator / denominator, _PCT_QUANTUM)


def _preview_base(result: Mapping) -> Mapping | None:
    """取最后一个可见累计点；它可以是 partial，不能退回更早 official 丢贡献。"""

    for point in reversed(result.get("points") or ()):
        if (
            isinstance(point.get("cumulative_return"), Decimal)
            and isinstance(point.get("cumulative_pnl"), Decimal)
        ):
            return point
    return None


def _preview_payload(
    positions_data: Mapping,
    funds: Sequence[Mapping],
    scope_by_code: Mapping[str, str],
    scope: str,
    official_result: Mapping,
    today: date,
    *,
    requested_start: date | None = None,
) -> dict | None:
    """把持仓预览接到官方曲线末端。只计目标净值日在请求区间内、且官方曲线还没计入的贡献。"""
    codes = _scope_codes(funds, scope_by_code, scope)
    base_point = _preview_base(official_result)
    base_date = base_point.get("date") if base_point is not None else None
    base_day = parse_ymd(base_date)
    base_quality = base_point.get("quality") if base_point is not None else None
    raw_covered_through = official_result.get("preview_covered_through_by_code")
    covered_through_by_code = {
        code: covered_day
        for code, raw_day in (
            raw_covered_through.items()
            if isinstance(raw_covered_through, Mapping)
            else ()
        )
        if isinstance(code, str) and (covered_day := parse_ymd(raw_day)) is not None
    }
    total = Decimal("0")
    contribution_dates = []
    contribution_count = 0
    duplicate_count = 0
    missing_count = 0
    known_zero = False
    real_position_codes = set()

    # 持仓预览先于历史取数。其后历史确认该只当日含息收益存疑时，不能再用旧预览补回。
    gaps = official_result.get("mutual_gap_days_by_code") or {}

    def already_covered(code: str, target_day: date | None) -> bool:
        covered_through = covered_through_by_code.get(code)
        return bool(
            target_day is not None
            and covered_through is not None
            and target_day <= covered_through
        )

    baseline_day = parse_ymd(official_result.get("period_start"))
    baseline_nav_codes = frozenset(official_result.get("baseline_nav_codes") or ())
    starts_at_request = requested_start is not None and baseline_day is not None and baseline_day <= requested_start

    def outside_window(code: str, target_day: date | None) -> bool:
        """目标净值日早于请求起点，或不晚于曲线基线日(基线那份官净只作计算起点，当天收益不属于本区间)。

        区间外的预估、锁定值与官方回显都不计入，也不算缺失、去重或参与只数。基线日不写进去重表，跨年或长假后
        第一笔新官净出来之前，只靠去重会把上一年最后一天的收益加进今年。官净历史取不到时，曲线起点可能只是
        某天的买卖日期，那天没有官净作起点，区间内的合法预估照常计入。"""
        if target_day is None:
            return False
        if requested_start is not None and target_day < requested_start:
            return True
        return (baseline_day is not None and target_day <= baseline_day
                and (starts_at_request or code in baseline_nav_codes))

    for position in positions_data.get("positions") or ():
        code = position.get("code")
        if code not in codes:
            continue
        if not position.get("cleared_today"):
            real_position_codes.add(position.get("code"))
        raw_value = position.get("preview_daily_pnl")
        target_day = parse_ymd(position.get("preview_nav_date"))
        if outside_window(code, target_day):
            continue
        if already_covered(code, target_day):
            # 该 code 的目标日已进入当前可见累计基点；partial 点未覆盖的 code 不会误删。
            duplicate_count += 1
            continue
        if raw_value is None or (target_day and target_day.isoformat() in gaps.get(code, ())):
            if not position.get("cleared_today"):
                missing_count += 1
            continue
        try:
            value = Decimal(str(raw_value))
        except (ArithmeticError, InvalidOperation, TypeError, ValueError):
            missing_count += 1
            continue
        if not value.is_finite():
            missing_count += 1
            continue
        if value == 0 and position.get("preview_kind") == "closed":
            # 契约明确给出的休市 0：不是缺失，也不算参与只数。带目标日的是「那一天确定没有收益」，单独成范围时
            # 预估就是 0；没有目标日的是当天本就没有净值日(周末、A 股休市)，不产生预估点。
            known_zero = known_zero or target_day is not None
            continue
        if target_day is None:
            # 其他状态缺日期时无法与官方曲线去重，也不能猜成 today，故按缺失排除。
            missing_count += 1
            continue
        total += value
        contribution_count += 1
        if value != 0 or not position.get("cleared_today"):
            contribution_dates.append(target_day)      # 已清仓且为 0 的行不影响增量，不凭它判「预估日期不一」

    held_codes = set()
    for fund in funds:
        code = fund.get("code")
        if code not in codes:
            continue
        shares, _why = stored_decimal(fund.get("shares"), "holding_shares")
        if shares is not None and shares > SHARES_DUST:
            held_codes.add(code)
    missing_count += len(held_codes - real_position_codes)

    # 兼容 v1.9.15 旧 payload：当时部分卖出 adjustment 与持仓行分开传递。新 payload 已把
    # adjustment 内联到持仓行且不再输出此字段，因此不会与上面的行级金额重复累计。
    sell_by_code = positions_data.get("preview_sell_by_code")
    if isinstance(sell_by_code, Mapping):
        for code, contribution in sell_by_code.items():
            if code not in codes or not isinstance(contribution, Mapping):
                continue
            target_day = parse_ymd(contribution.get("nav_date"))
            if outside_window(code, target_day):
                continue
            if already_covered(code, target_day):
                duplicate_count += 1
                continue
            if target_day and target_day.isoformat() in gaps.get(code, ()):
                missing_count += 1
                continue
            try:
                value = Decimal(str(contribution.get("amount")))
            except (ArithmeticError, InvalidOperation, TypeError, ValueError):
                missing_count += 1
                continue
            if not value.is_finite():
                missing_count += 1
                continue
            if value == 0 and contribution.get("kind") == "closed":
                known_zero = known_zero or target_day is not None
                continue
            if target_day is None:
                missing_count += 1
                continue
            total += value
            contribution_count += 1
            contribution_dates.append(target_day)

    # 预估点至少落在本次请求日和累计基点之后，不能因某只从未覆盖的 QDII
    # 仍回显较旧 target NAV date 就把虚线向左折返。真实目标日更晚时仍如实保留。
    preview_day = max(today, base_day or today, *contribution_dates)
    if contribution_count == 0 and (missing_count > 0 or not known_zero):
        if missing_count == 0:
            return None
        return {
            "date": preview_day.isoformat(),
            "base_date": base_date,
            "base_quality": base_quality,
            "base_exposure": _quantized_float(
                base_point.get("closing_exposure") if base_point else None,
                _MONEY_QUANTUM,
            ),
            "base_age_days": (
                max(0, (preview_day - base_day).days) if base_day is not None else None
            ),
            "as_of": positions_data.get("preview_as_of"),
            "daily_return": None,
            "cumulative_return": None,
            "daily_pnl": None,
            "cumulative_pnl": None,
            "quality": "estimated",
            "contribution_count": 0,
            "missing_count": missing_count,
            "deduplicated_count": duplicate_count,
            "mixed_nav_dates": False,
        }
    exposure = base_point.get("closing_exposure") if base_point is not None else None
    if not isinstance(exposure, Decimal) or exposure <= 0:
        exposure = None
    daily_return = None
    if exposure is not None and exposure > 0:
        daily_return = total / exposure * Decimal("100")
    period_return = base_point.get("cumulative_return") if base_point is not None else None
    period_pnl = base_point.get("cumulative_pnl") if base_point is not None else None
    cumulative_return = None
    if isinstance(period_return, Decimal) and daily_return is not None:
        cumulative_return = (
            (Decimal("1") + period_return / Decimal("100"))
            * (Decimal("1") + daily_return / Decimal("100"))
            - Decimal("1")
        ) * Decimal("100")
    cumulative_pnl = period_pnl + total if isinstance(period_pnl, Decimal) else None
    return {
        "date": preview_day.isoformat(),
        "base_date": base_date,
        "base_quality": base_quality,
        "base_exposure": _quantized_float(exposure, _MONEY_QUANTUM),
        "base_age_days": (
            max(0, (preview_day - base_day).days) if base_day is not None else None
        ),
        "as_of": positions_data.get("preview_as_of"),
        "daily_return": _quantized_float(daily_return, _PCT_QUANTUM),
        "cumulative_return": _quantized_float(cumulative_return, _PCT_QUANTUM),
        "daily_pnl": _quantized_float(total, _MONEY_QUANTUM),
        "cumulative_pnl": _quantized_float(cumulative_pnl, _MONEY_QUANTUM),
        "quality": "estimated",
        "contribution_count": contribution_count,
        "missing_count": missing_count,
        "deduplicated_count": duplicate_count,
        "mixed_nav_dates": len(set(contribution_dates)) > 1,
    }


def _comparison_domain(
    by_scope: Mapping[str, Mapping],
    preview_by_scope: Mapping[str, Mapping | None],
) -> dict:
    """给三个市场筛选返回同一纵轴范围，避免切换时因各自缩放造成视觉误判。"""

    domains = {}
    for field, quantum in (
        ("cumulative_return", _PCT_QUANTUM),
        ("cumulative_pnl", _MONEY_QUANTUM),
    ):
        values = [Decimal("0")]
        for result in by_scope.values():
            for point in result.get("points") or ():
                value = _finite_decimal(point.get(field))
                if value is not None:
                    values.append(value)
        for preview in preview_by_scope.values():
            if not preview:
                continue
            value = _finite_decimal(preview.get(field))
            if value is not None:
                values.append(value)
        domains[field] = {
            "min": _quantized_float(min(values), quantum),
            "max": _quantized_float(max(values), quantum),
        }
    return domains


def get_portfolio_returns_payload(
    days: int = 30,
    scope: str = SCOPE_ALL,
    period: str = PERIOD_DAYS,
    *,
    store,
) -> dict:
    """返回官方 TWR 主曲线与独立今日预估虚线点。"""

    validate_returns_params(days, scope, period)
    return get_portfolio_returns_payloads(days=days, period=period, store=store)[scope]


def validate_returns_params(days, scope, period):
    """派发后台任务前验证参数，错误仍直接返回 422。"""
    if scope not in VALID_SCOPES:
        raise ValueError(f"unsupported scope: {scope}")
    if period not in VALID_PERIODS:
        raise ValueError(f"unsupported period: {period}")
    if period == PERIOD_DAYS and days not in ALLOWED_DAYS:
        raise ValueError(f"unsupported days: {days}")


def _project_returns_payloads(
    *, bundle, positions_data, funds, scope_by_code, transaction_fingerprint,
    period, days, start, today,
) -> dict:
    """把已计算的官方 bundle 投影为三个 scope 的 HTTP 契约。"""
    serialized_by_scope = {
        candidate_scope: _serialize_official(bundle["by_scope"][candidate_scope])
        for candidate_scope in (SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS)
    }
    _reconcile_serialized_market_buckets(serialized_by_scope)
    preview_by_scope = {
        candidate_scope: _preview_payload(
            positions_data, funds, scope_by_code, candidate_scope,
            bundle["by_scope"][candidate_scope], today, requested_start=start,
        )
        for candidate_scope in (SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS)
    }
    _reconcile_preview_market_buckets(preview_by_scope)
    comparison_domain = _comparison_domain(serialized_by_scope, preview_by_scope)
    results = {}
    for scope, serialized in serialized_by_scope.items():
        all_codes = {code for code, market in scope_by_code.items() if scope == SCOPE_ALL or market == scope}
        serialized["summary"]["holding_return"] = _holding_return(positions_data, all_codes, scope)
        selected_codes = _scope_codes(funds, scope_by_code, scope)
        nav_degraded = set(bundle.get("nav_unavailable") or ()) & selected_codes
        earnings_degraded = set(bundle.get("earnings_degraded_codes") or ()) & selected_codes
        all_degraded = sorted(nav_degraded | set(serialized["degraded_codes"]) | earnings_degraded)
        degraded_reasons = dict(serialized["degraded_reasons"])
        for code in nav_degraded:
            degraded_reasons.setdefault(code, "nav_history_unavailable")
        results[scope] = {
            "formula_version": FORMULA_VERSION,
            "as_of": serialized["official_as_of"],
            "nav_only_excluded_count": 0,
            "scope": scope,
            "range": {
                "period": period,
                "days": days if period == PERIOD_DAYS else None,
                "requested_start": start.isoformat() if start is not None else None,
                "period_start": serialized["period_start"],
                "period_complete": serialized["period_complete"],
                "end": today.isoformat(),
            },
            "coverage_thresholds": {
                "official_min_pct": float(OFFICIAL_COVERAGE_PCT),
                "partial_min_pct": float(PARTIAL_COVERAGE_PCT),
            },
            "summary": serialized["summary"],
            "points": serialized["points"],
            "preview": preview_by_scope[scope],
            "comparison_domain": comparison_domain,
            "quality": {
                "precision": serialized["summary"]["precision"],
                "degraded_codes": all_degraded,
                "degraded_reasons": degraded_reasons,
                "mutual_gap_dates": serialized["mutual_gap_dates"],
                "mutual_gap_codes": serialized["mutual_gap_codes"],
                "nav_unavailable_codes": sorted(nav_degraded),
                "earnings_degraded_codes": sorted(earnings_degraded),
            },
            "fingerprints": {
                "transactions": transaction_fingerprint,
                "nav_data": bundle["nav_fingerprint"],
            },
        }
    return results


def get_portfolio_returns_payloads(days=30, period=PERIOD_DAYS, *, store) -> dict:
    """一次持仓投影和官净构建产出三个分组，复用同一交易事实与比较轴。"""
    validate_returns_params(days, SCOPE_ALL, period)
    today = today_bjt()
    # monitor 读取可能顺带结算已到官净的 pending 流水；先取得 positions，再重读 funds，
    # 保证正式曲线与 preview 消费的是结算后的同一份交易事实。
    positions_data = get_positions_result(store=store)
    funds = _relevant_funds(_funds_view(store))
    scope_by_code = {fund["code"]: _fund_scope(fund) for fund in funds}
    # positions 的 nav 是最近已确认官方单位净值；同时服务 NAV 全段失败时的 coverage
    # 分母与下方 holding/preview，避免第二套抓取或重复 monitor。
    fallback_nav_by_code = _position_official_navs(positions_data)
    transaction_fingerprint = _transaction_fingerprint(funds, scope_by_code)
    fallback_nav_fingerprint = _fallback_nav_fingerprint(fallback_nav_by_code)
    start = _requested_start(period, days, today, funds)
    cache_key = (
        _scope_of(store),
        today.isoformat(),
        period,
        days if period == PERIOD_DAYS else None,
        start.isoformat() if start is not None else None,
        transaction_fingerprint,
        fallback_nav_fingerprint,
        str(OFFICIAL_COVERAGE_PCT),
        str(PARTIAL_COVERAGE_PCT),
    )
    bundle = _official_cache_get(cache_key)
    if bundle is None:
        with _official_key_lock(cache_key):
            bundle = _official_cache_get(cache_key)
            if bundle is None:
                bundle = _build_official_bundle(
                    funds,
                    scope_by_code,
                    fallback_nav_by_code,
                    requested_start=start,
                    today=today,
                )
                _official_cache_put(cache_key, bundle)

    return _project_returns_payloads(
        bundle=bundle,
        positions_data=positions_data,
        funds=funds,
        scope_by_code=scope_by_code,
        transaction_fingerprint=transaction_fingerprint,
        period=period,
        days=days,
        start=start,
        today=today,
    )


_BOOTSTRAP_RANGES = (
    (PERIOD_DAYS, 7),
    (PERIOD_DAYS, 30),
    (PERIOD_DAYS, 90),
    (PERIOD_YTD, 30),
    (PERIOD_HOLDING, 30),
)


def get_portfolio_returns_bootstrap(*, store, positions_data=None) -> dict:
    """一次取全部官净/份额时间线；可复用路由预热后的持仓投影。"""
    today = today_bjt()
    if positions_data is None:
        positions_data = get_positions_result(store=store)
    funds = _relevant_funds(_funds_view(store))
    scope_by_code = {fund["code"]: _fund_scope(fund) for fund in funds}
    fallback_nav_by_code = _position_official_navs(positions_data)
    transaction_fingerprint = _transaction_fingerprint(funds, scope_by_code)
    specs = [
        (period, days, _requested_start(period, days, today, funds))
        for period, days in _BOOTSTRAP_RANGES
    ]
    starts = [start for _period, _days, start in specs if start is not None]
    earliest_start = min(starts) if starts else None
    # 宽抓与窄窗补取共用同一份历史官净预算，单次 bootstrap 不会被卡死的上游拖成几分钟。
    policy = history_policy()
    records_by_code, wide_unavailable = _fetch_nav_records(
        funds, max_pages=_nav_max_pages(earliest_start, today), require_complete=True,
        store=store, policy=policy,
    )
    ranges = {}
    for period, days, start in specs:
        nav_by_code = _nav_series_from_records_window(records_by_code, start=start, end=today)
        # 最宽窗口的深页只要某只基金失败，仅让该基金按旧窄窗契约重取；
        # 其他基金继续复用已取得的原始记录，避免局部上游故障拖垮整包。
        retry_codes = set(wide_unavailable) | {
            fund["code"] for fund in funds
            if not nav_by_code.get(fund["code"], OfficialNavSeries((), ())).points
        }
        failed_funds = [fund for fund in funds if fund["code"] in retry_codes]
        narrow_unavailable = []
        if failed_funds:
            narrow_series, narrow_unavailable = _fetch_nav_series(
                failed_funds,
                max_pages=_nav_max_pages(start, today),
                require_complete=True,
                start=start,
                end=today,
                policy=policy,
            )
            nav_by_code.update(narrow_series)
        nav_unavailable = sorted(set(narrow_unavailable) | {
            fund["code"] for fund in funds
            if not nav_by_code.get(fund["code"], OfficialNavSeries((), ())).points
        })
        timeline_by_code = {
            fund["code"]: build_share_timeline(
                fund, nav_by_code.get(fund["code"], OfficialNavSeries((), ())),
            )
            for fund in funds
        }
        bundle = _calculate_official_bundle(
            funds,
            scope_by_code,
            fallback_nav_by_code,
            nav_by_code=nav_by_code,
            nav_unavailable=nav_unavailable,
            timeline_by_code=timeline_by_code,
            requested_start=start,
            today=today,
        )
        request_key = f"days={days}&period={period}"
        ranges[request_key] = _project_returns_payloads(
            bundle=bundle,
            positions_data=positions_data,
            funds=funds,
            scope_by_code=scope_by_code,
            transaction_fingerprint=transaction_fingerprint,
            period=period,
            days=days,
            start=start,
            today=today,
        )
    return {
        "schema": "portfolio_returns_bootstrap_v1",
        "ranges": ranges,
    }
