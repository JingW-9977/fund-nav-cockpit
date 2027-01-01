"""收益日历(月度收益)服务：后台单飞计算、可失效的计算缓存与只收精确日子的固化账本。

请求路径只读已完成的结果，不在 HTTP 线程里等上游(lifespan 未启动的脚本 / 直调测试除外)：

* 结果按「账户 + 流水指纹 + 算法版本 + 代码身份」识别。同一账户同时只跑一个计算任务，
  算完写进内存与 ``<账户>/.fc_earnings_monthly_cache.json``(0600)，重开页面或进程重启后
  直接读取。流水、算法或代码身份不一致的旧结果一律不展示(前端显示「待校准」)。
* 同一份事实的结果超过 5 分钟、跨北京日或被要求重试时在后台刷新；刷新期间继续返回上次
  结果，并给出计算时间与已确认截止日。「重试」每账户最多每 15 秒越过一次新鲜度与失败退避，
  循环刷新占不满后台工位。
* 取数走共享历史官净层(专用超时 / 有限重试 / 总预算)。刷新失败的基金退回已校验旧官净，
  其最后一笔之后按抓取失败未确认；有历史缺口的基金每个北京日最多定向深抓一次。
* 固化账本 ``<账户>/.fc_earnings_ledger.json``(0600)从启用日起只追加「已过去、状态完整、
  不含近似基金」的日子，已固化日期永不改写；删基金后固化日照样计入。计算缓存可随时失效
  重算，两者互不替代。账本随用户备份 zip 归档，上传恢复只回写 funds.json、不碰账本。
* 有未结算买入(在途申购 / 定投预判)时，买入日之后的净值日标待确认、不固化(v1.14.2)：
  这些天缺这笔买入的份额，落账后才算得出完整金额。已固化的日子不因此回改。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field as dataclass_field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from typing import Mapping, Sequence

from core import config as core_config
from core import cost_order, funds_schema
from core.mutual_identity import is_mutual
from core.mutual_trades import valid_terms
from core.funds_schema import FundViews
from core.fund_sanitizer import (
    FIELD_FAILED_PENDING,
    FIELD_HISTORY,
    FIELD_LEGACY_PENDING_SELL,
    FIELD_PENDING_SELLS,
    display_name_or_code,
)
from core.monthly_earnings import (
    ALGORITHM_VERSION,
    DAY_COMPLETE,
    DAY_PARTIAL,
    EarningsFund,
    build_monthly_earnings,
    quantize_pnl,
)
from core.money import strict_decimal
from core.pending_projection import active_buy_entries, failed_buy_entries
from core.portfolio_returns import OfficialNavSeries, build_share_timeline
from core.timeutil import parse_ymd, today_bjt
from core.user_store import require_store
from core.valuation.nav_alignment import single_us_market_mode
from web.observability import bind_observation, start_observation, unbind_observation
from web.services.official_nav_history import (
    _holding_start,
    _nav_max_pages,
    _nav_series_from_records_window,
    _relevant_funds,
    fetch_official_nav_records,
    history_policy,
)

logger = logging.getLogger(__name__)

SCHEMA = "portfolio_monthly_earnings_v1"
STATE_READY = "ready"
STATE_REFRESHING = "refreshing"
STATE_CALIBRATING = "calibrating"
STATE_FAILED = "failed"

RESULT_FRESH_SECONDS = 300.0
RETRY_AFTER_MS = 2000
_FAILURE_BACKOFF_SECONDS = (15.0, 60.0, 180.0)
# 「重试」(refresh=1)越过新鲜度与失败退避的最小间隔：不比首档失败退避更严，又挡住循环刷新。
FORCE_MIN_INTERVAL_SECONDS = 15.0

_CACHE_SCHEMA = "monthly_earnings_cache_v1"
_CACHE_FILE = ".fc_earnings_monthly_cache.json"
_LEDGER_SCHEMA = "monthly_earnings_ledger_v1"
_MONEY = Decimal("0.01")
_LEDGER_FIELDS = (
    "code", "name", "shares", "created",
    FIELD_HISTORY, FIELD_PENDING_SELLS, FIELD_FAILED_PENDING, FIELD_LEGACY_PENDING_SELL,
)


def _code_identity() -> str | None:
    # 部署后旧代码算出的结果不展示；page_refresh 已在进程启动时散列 core/web 源码。
    from web.services.page_refresh import _CODE_FINGERPRINT

    return _CODE_FINGERPRINT


class _IncompleteHistory(Exception):
    """本轮持仓不完整；不能展示过滤后的合计，也不能发布、固化或复用上轮结果。"""


def _incomplete_response():
    return {**_response(STATE_FAILED, None), "error": "持仓记录不完整，收益待校准"}


def earnings_funds(store) -> FundViews:
    """收益日历的基金集合：与收益走势同一套「相关基金」，共享官净缓存不会互相淘汰。

    v1.12.23 T11 第③组：改读 `FundTable.views`(与此前 `sanitize_fund_list` 逐位相同、同一条脏行告警)。
    本模块下游的 `funds` 参数全部出自这里，code / name 恒可用，不再逐处重跑 `addressable_rows`。"""
    return earnings_snapshot(store)[0]


def earnings_snapshot(store) -> tuple[FundViews, dict[str, date]]:
    """同一次读取得到的 (相关基金, 各基金最早一笔未结算买入的买入日)。

    未结算买入要看**全部**基金：只有一笔在途申购的新基金还没有份额、没有流水，不在「相关基金」里，
    但它的买入同样让买入日之后的净值日不完整。两者同源于一次读取，指纹与计算不会各看各的。"""
    resolved = require_store(store)
    table = resolved.load_funds_table()
    clean = funds_schema.read_views(table, consumer="monthly_earnings", scope=resolved.username)
    # 路由读缓存前、计算前、持仓锁内写永久账本前均走这一处。
    # 缺名称仍可寻址；整行隔离会让剩余基金凑成一个看似正确的完整日。
    if not table.ok or any(issue.form == funds_schema.FORM_L7_DUPLICATE_CODE for issue in table.issues):
        raise _IncompleteHistory
    return _relevant_funds(clean), _unsettled_buy_starts(clean)


def _unsettled_buy_starts(funds: FundViews) -> dict[str, date]:
    """各基金最早一笔未结算买入(在途申购 / 定投预判)的买入日。买入日读不出时退到录入时刻的日期，
    仍读不出按最早日期处理：宁可多标待确认，不让日子带着缺口固化。"""
    starts: dict[str, date] = {}
    for fund in funds or ():
        # 整批延迟的定投可能尚无任何持仓。在全部基金上取最早待核日，
        # 与在途申购走同一条「次日起未完整」路径，并让它参加缓存指纹。
        if "cost_review" in fund:
            review = cost_order.review_status(fund)
            if not review:
                raise _IncompleteHistory
            days = review["late"] + review["deferred"] + review.get("retracted", [])
            starts[fund["code"]] = min(parse_ymd(d) for d in days)
        # 结算超限归档后钱仍已扣，未人工处理前不能把缺份额的日收益永久固化。
        for entry, _field in active_buy_entries(fund) + failed_buy_entries(fund):
            # 缺香港编号或锁定费率的旧互认记录从未参与结算，不作为待补份额冻结此后的日历。
            # 正常在途与暂缺净值转人工的记录仍需等待份额落账。
            if is_mutual(fund["code"]) and not valid_terms(entry):
                continue
            day = (parse_ymd(entry.get("buy_date"))
                   or parse_ymd(str(entry.get("submitted_at") or "")[:10])
                   or date.min)
            code = fund["code"]
            if code not in starts or day < starts[code]:
                starts[code] = day
    return starts


def ledger_fingerprint(funds: FundViews, unsettled_buys: Mapping[str, date] | None = None) -> str:
    """指纹包含逐基金休市依据，旧算法缓存自然失效。只有存在未结算买入时才加入其起算日。"""
    rows = [
        {name: fund.get(name) for name in _LEDGER_FIELDS if name in fund}
        for fund in sorted(funds, key=lambda item: item["code"])
    ]
    facts: dict = {"algorithm": ALGORITHM_VERSION, "rows": rows,
                   "closure_modes": {row["code"]: single_us_market_mode(row["code"]) for row in rows}}
    if any(is_mutual(row["code"]) for row in rows):
        facts["mutual_history"] = "verified_dividend_v1"
    if unsettled_buys:
        facts["unsettled_buys"] = {code: day.isoformat() for code, day in sorted(unsettled_buys.items())}
    payload = json.dumps(
        facts, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"),
    )
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _money(value) -> float | None:
    """金额 / 份数统一两位小数投影。"""
    amount = strict_decimal(value)
    if amount is None:
        return None
    try:
        quantized = amount.quantize(_MONEY, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    result = float(quantized)
    return result if math.isfinite(result) else None


def _iso(value) -> str | None:
    return value.isoformat() if isinstance(value, date) else None


# ── 固化账本 ──────────────────────────────────────────────────────────────────

@dataclass
class _Ledger:
    valid: bool = True
    enabled_from: date | None = None
    days: dict[date, Decimal] = dataclass_field(default_factory=dict)


def _ledger_path(store) -> Path:
    return require_store(store).earnings_ledger_file


def _load_ledger(store) -> _Ledger:
    """读取固化账本：只有文件不存在才是「尚未启用」。读不出、JSON 损坏(含截断、空文件、
    null)或结构不符一律标 invalid：不投影、不追加，绝不覆盖可能仍可恢复的旧内容。"""
    path = _ledger_path(store)
    try:
        # 不用 load_json_file：它把 JSON 解析失败折叠成默认值，坏账本会被当成未创建而覆盖。
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return _Ledger()
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        logger.warning("收益日历固化账本不可读(%s)，本轮不投影也不追加", path.parent.name)
        return _Ledger(valid=False)
    if not isinstance(raw, dict) or raw.get("schema") != _LEDGER_SCHEMA:
        logger.warning("收益日历固化账本格式不符(%s)，本轮不投影也不追加", path.parent.name)
        return _Ledger(valid=False)
    enabled_from = parse_ymd(raw.get("enabled_from"))
    days_raw = raw.get("days")
    if enabled_from is None or not isinstance(days_raw, dict):
        logger.warning("收益日历固化账本字段损坏(%s)，本轮不投影也不追加", path.parent.name)
        return _Ledger(valid=False)
    days: dict[date, Decimal] = {}
    for key, value in days_raw.items():
        day = parse_ymd(key)
        amount = strict_decimal(value) if isinstance(value, str) else None
        if day is None or day.isoformat() != key or day < enabled_from or amount is None:
            logger.warning("收益日历固化账本条目损坏(%s)，本轮不投影也不追加", path.parent.name)
            return _Ledger(valid=False)
        days[day] = amount
    return _Ledger(True, enabled_from, days)


def _freeze_days(store, raw: Mapping, fingerprint: str, ledger: _Ledger) -> _Ledger:
    """把启用日起已过去、完整、不含近似基金的日子追加进固化账本；返回写后的账本。"""
    if not ledger.valid:
        return ledger
    today = raw["end_day"]
    eligible = {
        day["date"]: day["pnl"]
        for day in raw["days"]
        if not day["frozen"] and day["status"] == DAY_COMPLETE
        and not day["approximate_codes"] and day["date"] < today
    }
    if ledger.enabled_from is not None and not any(day >= ledger.enabled_from for day in eligible):
        return ledger
    resolved = require_store(store)
    try:
        with resolved.lock:
            # 锁内复核：计算期间有交易写入时本轮结果对应旧流水，不能固化。
            if ledger_fingerprint(*earnings_snapshot(resolved)) != fingerprint:
                return ledger
            current = _load_ledger(resolved)
            if not current.valid:
                return current
            enabled_from = current.enabled_from or today
            days = dict(current.days)
            changed = current.enabled_from is None
            for day, amount in eligible.items():
                if day < enabled_from or day in days:
                    continue  # 启用日前不追溯；已固化日期永不改写
                # 内核已按 0.01 元量化日收益；固化值与本轮展示值逐分一致。
                days[day] = quantize_pnl(amount)
                changed = True
            if not changed:
                return current
            resolved.ensure_dirs()
            core_config.save_json_file(_ledger_path(resolved), {
                "schema": _LEDGER_SCHEMA,
                "enabled_from": enabled_from.isoformat(),
                "basis": ALGORITHM_VERSION,
                "days": {day.isoformat(): format(amount, "f") for day, amount in sorted(days.items())},
            }, mode=0o600)
            return _Ledger(True, enabled_from, days)
    except OSError:
        logger.warning("收益日历固化账本写入失败(%s)，本轮只返回计算结果", resolved.username, exc_info=True)
        return ledger


# ── 计算 ──────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class EarningsResult:
    fingerprint: str
    code_identity: str | None
    computed_at: float
    business_day: str
    payload: dict
    gap_codes: frozenset = frozenset()


def _project(raw: Mapping, funds: FundViews, *, stale_codes, ledger: _Ledger,
             computed_at: float) -> dict:
    names = {fund["code"]: display_name_or_code(fund) for fund in funds}
    return {
        "algorithm_version": raw["algorithm_version"],
        "computed_at": datetime.fromtimestamp(computed_at, timezone.utc).isoformat(),
        "business_day": raw["end_day"].isoformat(),
        "start": _iso(raw["start"]),
        "confirmed_through": _iso(raw["confirmed_through"]),
        "frozen_from": _iso(ledger.enabled_from) if ledger.valid else None,
        "months": [
            {
                "month": month["month"],
                "pnl": _money(month["pnl"]),
                "status": month["status"],
                "approximate": month["approximate"],
                "approximate_codes": month["approximate_codes"],
                "missing_dates": [day.isoformat() for day in month["missing_dates"]],
                "missing_codes": month["missing_codes"],
                "pending_dates": [day.isoformat() for day in month["pending_dates"]],
                "confirmed_through": _iso(month["confirmed_through"]),
            }
            for month in raw["months"]
        ],
        "years": [
            {
                "year": year["year"],
                "pnl": _money(year["pnl"]),
                "status": year["status"],
                "approximate": year["approximate"],
                "partial_months": year["partial_months"],
            }
            for year in raw["years"]
        ],
        "approximate_funds": [
            {
                "code": item["code"],
                "name": names.get(item["code"]),
                "reasons": list(item["reasons"]),
                "residual_shares": _money(item["residual_shares"]),
                "opening_shares": _money(item["opening_shares"]),
            }
            for item in raw["approximate_funds"]
        ],
        "unavailable_codes": raw["unavailable_codes"],
        "stale_codes": sorted(stale_codes),
    }


def compute_monthly_earnings(store, funds: FundViews, fingerprint: str, *,
                             force_full_codes: Sequence[str] = (),
                             unsettled_buys: Mapping[str, date] | None = None) -> EarningsResult:
    """取官净(共享缓存 + 专用请求策略)→ 份额时间线 → 逐日收益 → 固化 → 投影。

    `unsettled_buys` 与 `fingerprint` 须出自同一次 `earnings_snapshot`。"""
    today = today_bjt()
    start = _holding_start(funds)
    stale_codes: list[str] = []
    nav_by_code: dict[str, OfficialNavSeries] = {}
    if start is not None:
        fetched = fetch_official_nav_records(
            funds, max_pages=_nav_max_pages(start, today), require_complete=True,
            store=store, policy=history_policy(), allow_stale=True,
            force_full_codes=force_full_codes,
        )
        stale_codes = fetched.stale_codes
        nav_by_code = _nav_series_from_records_window(
            fetched.records_by_code, start=start, end=today,
        )
    stale = set(stale_codes)
    inputs = []
    for fund in funds:
        code = fund["code"]
        nav = nav_by_code.get(code, OfficialNavSeries((), ()))
        mode = single_us_market_mode(code)
        inputs.append(EarningsFund(code, build_share_timeline(fund, nav), nav, mode, code in stale))
    ledger = _load_ledger(store)
    raw = build_monthly_earnings(
        inputs, end_day=today, frozen=ledger.days if ledger.valid else None,
        unsettled_buys=unsettled_buys,
    )
    ledger = _freeze_days(store, raw, fingerprint, ledger)
    computed_at = time.time()
    payload = _project(raw, funds, stale_codes=stale, ledger=ledger, computed_at=computed_at)
    payload["nav_only_excluded_count"] = 0
    excluded = set(raw["unavailable_codes"]) | stale
    gap_codes = frozenset(
        code
        for day in raw["days"] if day["status"] == DAY_PARTIAL
        for code in day["missing_codes"] if code not in excluded
    )
    return EarningsResult(fingerprint, _code_identity(), computed_at, today.isoformat(), payload, gap_codes)


# ── 计算缓存(可失效、可重算)──────────────────────────────────────────────────

def _cache_path(store) -> Path:
    return Path(require_store(store).root) / _CACHE_FILE


def _save_cached_result(store, result: EarningsResult) -> None:
    resolved = require_store(store)
    try:
        resolved.ensure_dirs()
        core_config.save_json_file(_cache_path(resolved), {
            "schema": _CACHE_SCHEMA,
            "account": resolved.username,
            "fingerprint": result.fingerprint,
            "code_identity": result.code_identity,
            "computed_at": result.computed_at,
            "business_day": result.business_day,
            "gap_codes": sorted(result.gap_codes),
            "payload": result.payload,
        }, mode=0o600)
    except (OSError, TypeError, ValueError):
        logger.warning("收益日历计算缓存写入失败(%s)", resolved.username, exc_info=True)


def _load_cached_result(store, fingerprint: str) -> EarningsResult | None:
    """只认同账户、同流水指纹、同代码身份、结构完整的上次结果。"""
    resolved = require_store(store)
    try:
        raw = core_config.load_json_file(_cache_path(resolved), None)
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != _CACHE_SCHEMA:
        return None
    computed_at = raw.get("computed_at")
    payload = raw.get("payload")
    gap_codes = raw.get("gap_codes")
    if (raw.get("account") != resolved.username
            or raw.get("fingerprint") != fingerprint
            or raw.get("code_identity") != _code_identity()
            or _code_identity() is None
            or isinstance(computed_at, bool) or not isinstance(computed_at, (int, float))
            or not math.isfinite(computed_at) or computed_at > time.time() + 5
            or parse_ymd(raw.get("business_day")) is None
            or not isinstance(payload, dict)
            or payload.get("algorithm_version") != ALGORITHM_VERSION
            or not isinstance(payload.get("months"), list)
            or not isinstance(payload.get("years"), list)
            or not isinstance(gap_codes, list)
            or not all(isinstance(code, str) for code in gap_codes)):
        return None
    return EarningsResult(
        fingerprint, raw["code_identity"], float(computed_at), raw["business_day"],
        payload, frozenset(gap_codes),
    )


# ── 后台任务 ──────────────────────────────────────────────────────────────────

def _matches(result: EarningsResult | None, fingerprint: str) -> bool:
    return (result is not None and result.fingerprint == fingerprint
            and result.code_identity == _code_identity())


def _is_fresh(result: EarningsResult | None) -> bool:
    return (result is not None
            and result.business_day == today_bjt().isoformat()
            and 0 <= time.time() - result.computed_at < RESULT_FRESH_SECONDS)


@dataclass
class _AccountState:
    result: EarningsResult | None = None
    future: Future | None = None
    failures: int = 0
    retry_at: float = 0.0
    last_submit: float | None = None
    gap_retry_day: dict = dataclass_field(default_factory=dict)


class MonthlyEarningsTasks:
    """每账户最多一个在途计算；结果常驻内存并落盘，失败按 15s / 60s / 180s 退避。"""

    def __init__(self, *, workers: int = 2, clock=time.monotonic):
        self._workers = workers
        self._clock = clock
        self._lock = Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._accounts: dict[tuple, _AccountState] = {}
        self._generation = 0

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._executor is not None

    def start(self) -> bool:
        with self._lock:
            if self._executor is None:
                self._generation += 1
                self._executor = ThreadPoolExecutor(
                    max_workers=self._workers, thread_name_prefix="monthly-earnings",
                )
            return True

    def stop(self) -> None:
        with self._lock:
            executor, self._executor = self._executor, None
            self._generation += 1
            self._accounts.clear()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _state(self, account) -> _AccountState:
        state = self._accounts.get(account)
        if state is None:
            state = self._accounts[account] = _AccountState()
        return state

    def _force_full_codes(self, account, fingerprint: str, today: str) -> list[str]:
        """上次结果里的历史缺口基金：每个北京日最多定向深抓一次。"""
        with self._lock:
            state = self._state(account)
            previous = state.result
            if previous is None or previous.fingerprint != fingerprint:
                return []
            codes = sorted(code for code in previous.gap_codes
                           if state.gap_retry_day.get(code) != today)
            for code in codes:
                state.gap_retry_day[code] = today
            return codes

    def _compute(self, store, account) -> EarningsResult:
        funds, unsettled_buys = earnings_snapshot(store)
        fingerprint = ledger_fingerprint(funds, unsettled_buys)
        force = self._force_full_codes(account, fingerprint, today_bjt().isoformat())
        return compute_monthly_earnings(store, funds, fingerprint, force_full_codes=force,
                                        unsettled_buys=unsettled_buys)

    def _run(self, store, account, generation) -> None:
        started = time.perf_counter()
        obs = start_observation("GET")
        token = bind_observation(obs)
        outcome = "failed"
        try:
            result = self._compute(store, account)
            with self._lock:
                if generation != self._generation:
                    outcome = "discarded"
                    return
                state = self._state(account)
                state.result = result
                state.failures = 0
                state.retry_at = 0.0
            _save_cached_result(store, result)
            outcome = "published"
        except _IncompleteHistory:
            # 读取请求会重新校验原表，修好后不必等待上游取数失败的退避期。
            outcome = "incomplete"
        except Exception:  # noqa: BLE001 — 单账户计算失败不影响其他账户与已发布结果
            logger.warning("收益日历计算失败(%s)", account[0], exc_info=True)
            with self._lock:
                if generation == self._generation:
                    state = self._state(account)
                    state.failures += 1
                    delay = _FAILURE_BACKOFF_SECONDS[min(state.failures, len(_FAILURE_BACKOFF_SECONDS)) - 1]
                    state.retry_at = self._clock() + delay
        finally:
            unbind_observation(token)
            logger.info("earnings.monthly %s", json.dumps({
                "outcome": outcome,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "stages": {name: round(ms, 1) for name, ms, _ in obs.stages_snapshot()},
            }))

    def read(self, store, *, force: bool = False) -> dict:
        resolved = require_store(store)
        account = (resolved.username, str(resolved.root))
        try:
            fingerprint = ledger_fingerprint(*earnings_snapshot(resolved))
        except _IncompleteHistory:
            return _incomplete_response()
        with self._lock:
            result = self._state(account).result
        if not _matches(result, fingerprint):
            result = _load_cached_result(resolved, fingerprint)
            if result is not None:
                with self._lock:
                    state = self._state(account)
                    if state.result is None or state.result.computed_at < result.computed_at:
                        state.result = result
        if not self.enabled:
            # 脚本 / 直调测试：同步算一次，不起后台线程。
            if not force and _is_fresh(result):
                return _response(STATE_READY, result)
            try:
                result = self._compute(resolved, account)
            except _IncompleteHistory:
                return _incomplete_response()
            except Exception:  # noqa: BLE001
                logger.warning("收益日历同步计算失败(%s)", resolved.username, exc_info=True)
                return _response(STATE_FAILED, result)
            with self._lock:
                self._state(account).result = result
            _save_cached_result(resolved, result)
            return _response(STATE_READY, result)
        with self._lock:
            state = self._state(account)
            if _matches(state.result, fingerprint):
                result = state.result  # 其他请求刚算完：以内存里的最新结果判断新鲜度
            running = state.future is not None and not state.future.done()
            now = self._clock()
            # 「重试」的最小间隔与是否提交在同一把锁内判定，并发请求不能同时越过；
            # 间隔内的重试按普通读取处理(仍遵守新鲜度与失败退避)。
            forced = force and (state.last_submit is None
                                or now - state.last_submit >= FORCE_MIN_INTERVAL_SECONDS)
            if (not running and self._executor is not None
                    and (forced or (not _is_fresh(result) and now >= state.retry_at))):
                state.future = self._executor.submit(self._run, resolved, account, self._generation)
                state.last_submit = now
                running = True
            failed = state.failures > 0 and not running
        if running:
            return _response(STATE_REFRESHING if result is not None else STATE_CALIBRATING,
                             result, retry_after_ms=RETRY_AFTER_MS)
        if failed:
            # 最近一次计算失败：如实标出，同时仍返回上次结果(若有)及其计算时间。
            return _response(STATE_FAILED, result)
        return _response(STATE_READY, result)


def _response(state: str, result: EarningsResult | None, *, retry_after_ms: int | None = None) -> dict:
    payload = {
        "schema": SCHEMA,
        "state": state,
        "retry_after_ms": retry_after_ms,
        "result": result.payload if result is not None else None,
    }
    if state == STATE_FAILED:
        payload["error"] = "收益校准暂时失败，稍后重试"
    return payload


TASKS = MonthlyEarningsTasks()


def start() -> bool:
    return TASKS.start()


def stop() -> None:
    TASKS.stop()


def get_monthly_earnings_payload(store, *, force: bool = False) -> dict:
    return TASKS.read(store, force=force)
