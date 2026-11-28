#!/usr/bin/env python3


from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import sys
import time
from collections import Counter
from datetime import date, datetime, time as daytime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.valuation import evidence_ledger  # noqa: E402
from core.valuation.constants import _DISPLAY_POLICY_VERSION  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "replay_factor_pool_fixed_income",
    Path(__file__).resolve().parent / "replay_factor_pool.py",
)
rfp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rfp)

DEFAULT_STORE = evidence_ledger.DEFAULT_PATH
PRODUCER_CONVERTIBLE = "convertible"
PRODUCER_BOND_MEAN = "bond_mean"
PRODUCER_ALL = "all"
PRODUCER_MODES = (PRODUCER_CONVERTIBLE, PRODUCER_BOND_MEAN, PRODUCER_ALL)
CONVERTIBLE_FUNDS = ("163816", "470058")
BOND_MEAN_FUND = "018277"

SCHEMA_VERSION = "fixed_income_shadow_v1"
CONVERTIBLE_CANDIDATE = "convertible_mix"
CONVERTIBLE_FAMILY = "fixed_income"
CONVERTIBLE_VARIANT = "convertible_mix_ridge_v1"
CONVERTIBLE_FORMULA_VERSION = "convertible_mix_ridge_cny_v1"
BOND_MEAN_CANDIDATE = "bond_mean_current"
BOND_MEAN_FAMILY = "fixed_income"
BOND_MEAN_VARIANT = "bond_mean_runtime_response_v1"
BOND_MEAN_FORMULA_VERSION = "bond_mean_runtime_nav_response_v1"

FACTOR_CODES = {
    "convertible": "sh000832",
    "equity": "sh000300",
    "bond": "sz399481",
}
CONVERTIBLE_WINDOW = 60
CONVERTIBLE_MIN_SAMPLES = 40
CONVERTIBLE_MIN_COMMON = 120
CONVERTIBLE_RIDGE_LAMBDA = 0.1
CONVERTIBLE_TILT_CAP = 0.75
CONVERTIBLE_INTERCEPT = 0.0
BOND_MEAN_MIN_POINTS = 1
CONVERTIBLE_NAV_PAGES = 7
BOND_NAV_PAGE_SIZE = 5

REQUEST_INTERVAL_SECONDS = 0.3
REQUEST_BUDGET = 18
REQUEST_BUDGETS = {
    PRODUCER_CONVERTIBLE: 17,
    PRODUCER_BOND_MEAN: 2,
    PRODUCER_ALL: REQUEST_BUDGET,
}
SESSION_CLOSE_GRACE = daytime(15, 15)
BEIJING = ZoneInfo("Asia/Shanghai")

CONVERTIBLE_FORMULA_PARAMS = {
    "window": CONVERTIBLE_WINDOW,
    "min_samples": CONVERTIBLE_MIN_SAMPLES,
    "ridge_lambda": CONVERTIBLE_RIDGE_LAMBDA,
    "tilt_cap": CONVERTIBLE_TILT_CAP,
    "intercept": CONVERTIBLE_INTERCEPT,
}


class ShadowInputError(RuntimeError):
    """Public inputs do not satisfy the pre-registered fail-closed contract."""


def _stable_fingerprint(prefix, payload):
    encoded = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return f"{prefix}:{hashlib.sha256(encoded).hexdigest()}"


CONVERTIBLE_BASKET_FINGERPRINT = _stable_fingerprint(
    "fixed-income-basket-v1",
    {"legs": FACTOR_CODES, "formula": "anchor_plus_convex_tilts"},
)
CONVERTIBLE_SOURCE_FINGERPRINT = _stable_fingerprint(
    "fixed-income-source-v1",
    {
        "market_endpoint": "web.ifzq.gtimg.cn/fqkline",
        "official_nav_endpoint": "api.fund.eastmoney.com/f10/lsjz",
        "indices": FACTOR_CODES,
    },
)
CONVERTIBLE_CANDIDATE_IDENTITY = _stable_fingerprint(
    "fixed-income-formula-v1",
    {
        "formula_version": CONVERTIBLE_FORMULA_VERSION,
        "variant": CONVERTIBLE_VARIANT,
        "parameters": CONVERTIBLE_FORMULA_PARAMS,
    },
)
BOND_MEAN_BASKET_FINGERPRINT = _stable_fingerprint(
    "bond-mean-window-v1",
    {
        "field": "JZZZL",
        "request_page_size": BOND_NAV_PAGE_SIZE,
        "fetcher_effective_min_page_size": 20,
        "aggregation": "all_valid_response_rows",
        "round_digits": 4,
    },
)
BOND_MEAN_SOURCE_FINGERPRINT = _stable_fingerprint(
    "bond-mean-source-v1",
    {"endpoint": "api.fund.eastmoney.com/f10/lsjz", "field": "JZZZL"},
)
BOND_MEAN_CANDIDATE_IDENTITY = _stable_fingerprint(
    "fixed-income-formula-v1",
    {
        "formula_version": BOND_MEAN_FORMULA_VERSION,
        "variant": BOND_MEAN_VARIANT,
        "request_page_size": BOND_NAV_PAGE_SIZE,
        "aggregation": "all_valid_response_rows",
    },
)


def _producer_flags(producer):
    if producer not in PRODUCER_MODES:
        raise ShadowInputError("未注册的固定收益 producer mode")
    return {
        PRODUCER_CONVERTIBLE: producer in {PRODUCER_CONVERTIBLE, PRODUCER_ALL},
        PRODUCER_BOND_MEAN: producer in {PRODUCER_BOND_MEAN, PRODUCER_ALL},
    }


def request_budget(producer=PRODUCER_ALL):
    flags = _producer_flags(producer)
    factor_requests = len(FACTOR_CODES) if flags[PRODUCER_CONVERTIBLE] else 1
    convertible_pages = (
        len(CONVERTIBLE_FUNDS) * CONVERTIBLE_NAV_PAGES
        if flags[PRODUCER_CONVERTIBLE] else 0
    )
    bond_pages = int(flags[PRODUCER_BOND_MEAN])
    return {
        "factor": factor_requests,
        "convertible_nav_pages": convertible_pages,
        "bond_nav_pages": bond_pages,
        "total": factor_requests + convertible_pages + bond_pages,
    }


def _finite(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _iso_utc(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _official_rates(records):
    return dict(rfp.nav_records_to_series(records))


def _factor_target_date(factor_returns):
    if set(factor_returns) != set(FACTOR_CODES):
        raise ShadowInputError("因子集合与预注册篮子不一致")
    latest = {}
    for key, values in factor_returns.items():
        if not isinstance(values, dict) or not values:
            raise ShadowInputError(f"因子 {key} 没有可用收益序列")
        latest[key] = max(values)
    if len(set(latest.values())) != 1:
        raise ShadowInputError("三条因子最新交易日不一致")
    return next(iter(latest.values()))


def _bond_target_date(factor_returns):
    equity = factor_returns.get("equity") if isinstance(factor_returns, dict) else None
    if not isinstance(equity, dict) or not equity:
        raise ShadowInputError("债券均值 producer 缺少沪深300交易日探针")
    return max(equity)


def _require_closed_cn_session(target_date, now_bjt):
    try:
        target = date.fromisoformat(target_date)
    except (TypeError, ValueError) as exc:
        raise ShadowInputError("目标交易日格式非法") from exc
    if now_bjt.tzinfo is None:
        now_bjt = now_bjt.replace(tzinfo=BEIJING)
    else:
        now_bjt = now_bjt.astimezone(BEIJING)
    if target > now_bjt.date():
        raise ShadowInputError("因子目标交易日晚于采集日")
    try:
        from core import trading_calendar

        trading_day = trading_calendar.is_trading_day(target)
    except NotImplementedError as exc:
        raise ShadowInputError("A股交易日历未覆盖目标日期") from exc
    if not trading_day:
        raise ShadowInputError("因子目标日期不是A股交易日")
    if target == now_bjt.date() and now_bjt.time() < SESSION_CLOSE_GRACE:
        raise ShadowInputError("A股收盘宽限时间尚未到达")


def _common_factor_rows(nav_series, factor_returns):
    pair_map = rfp.build_common_pairs(nav_series, factor_returns, "same")
    if set(pair_map) != set(FACTOR_CODES):
        raise ShadowInputError("因子共同日期配对缺腿")
    reference = pair_map["convertible"]
    rows = []
    for index, (date_s, official, convertible) in enumerate(reference):
        try:
            equity_date, equity_official, equity = pair_map["equity"][index]
            bond_date, bond_official, bond = pair_map["bond"][index]
        except IndexError as exc:
            raise ShadowInputError("因子共同日期配对长度不一致") from exc
        if (
            equity_date != date_s
            or bond_date != date_s
            or abs(equity_official - official) > 1e-9
            or abs(bond_official - official) > 1e-9
        ):
            raise ShadowInputError("因子共同日期配对身份不一致")
        values = (official, convertible, equity, bond)
        if not all(math.isfinite(float(value)) for value in values):
            raise ShadowInputError("因子共同日期配对出现非有限数")
        rows.append((date_s, official, convertible, equity, bond))
    return rows


def rolling_tilt_weights(
    rows,
    index,
    *,
    window=CONVERTIBLE_WINDOW,
    min_samples=CONVERTIBLE_MIN_SAMPLES,
    ridge_lambda=CONVERTIBLE_RIDGE_LAMBDA,
    tilt_cap=CONVERTIBLE_TILT_CAP,
):
    """Fit two non-negative convex tilts using only ``rows[j]`` where ``j < index``."""
    if min_samples <= 0 or window < min_samples or ridge_lambda <= 0 or not 0 < tilt_cap < 1:
        return None
    history = rows[max(0, index - window):index]
    if len(history) < min_samples:
        return None
    samples = []
    for _date_s, official, convertible, equity, bond in history:
        values = tuple(_finite(value) for value in (official, convertible, equity, bond))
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
    target_equity = sum(
        equity * target for equity, _bond, target in samples
    ) / count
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


def _estimate_from_weights(row, weights):
    _date_s, _official, convertible, equity, bond = row
    estimate = (
        weights["convertible"] * convertible
        + weights["equity"] * equity
        + weights["bond"] * bond
    )
    return estimate if math.isfinite(estimate) else None


def forward_convertible_rows(rows):
    """Return strict-forward estimates; every weight fit excludes the scored row."""
    out = []
    for index in range(len(rows)):
        weights = rolling_tilt_weights(rows, index)
        if weights is None:
            continue
        estimate = _estimate_from_weights(rows[index], weights)
        if estimate is not None:
            out.append((rows[index][0], rows[index][1], estimate))
    return out


def _empirical_p90(values):
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def _metrics(rows):
    errors = [estimate - official for _date_s, official, estimate in rows]
    if not errors:
        return {"n": 0, "mae": None, "bias": None, "p90": None}
    return {
        "n": len(errors),
        "mae": sum(abs(error) for error in errors) / len(errors),
        "bias": sum(errors) / len(errors),
        "p90": _empirical_p90([abs(error) for error in errors]),
    }


def _pearson(values):
    if len(values) < 3:
        return None
    xs = [item[0] for item in values]
    ys = [item[1] for item in values]
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    x_var = sum((value - x_mean) ** 2 for value in xs)
    y_var = sum((value - y_mean) ** 2 for value in ys)
    if x_var <= 0 or y_var <= 0:
        return None
    covariance = sum(
        (x_value - x_mean) * (y_value - y_mean)
        for x_value, y_value in zip(xs, ys)
    )
    return covariance / math.sqrt(x_var * y_var)


def _residual_correlations(rows):
    pairs = {
        "equity_tilt": [
            (official - convertible, equity - convertible)
            for _date_s, official, convertible, equity, _bond in rows
        ],
        "bond_tilt": [
            (official - convertible, bond - convertible)
            for _date_s, official, convertible, _equity, bond in rows
        ],
    }
    midpoint = len(rows) // 2
    return {
        key: {
            "full": _pearson(values),
            "first_half": _pearson(values[:midpoint]),
            "second_half": _pearson(values[midpoint:]),
        }
        for key, values in pairs.items()
    }


def research_snapshot(rows, *, start_date="2026-07-27"):
    """Same-date diagnostic only; returned history is never written to the ledger."""
    forward = {date_s: (date_s, official, estimate)
               for date_s, official, estimate in forward_convertible_rows(rows)}
    windows = {
        "full_forward_window": [row for row in rows if row[0] in forward],
        "latest_60": [row for row in rows[-60:] if row[0] in forward],
        "post_anchor": [row for row in rows if row[0] >= start_date and row[0] in forward],
    }
    out = {}
    for label, selected in windows.items():
        baseline_rows = [(row[0], row[1], row[2]) for row in selected]
        candidate_rows = [forward[row[0]] for row in selected]
        baseline = _metrics(baseline_rows)
        candidate = _metrics(candidate_rows)
        out[label] = {
            "baseline_sh000832": baseline,
            "candidate_strict_forward": candidate,
            "absolute_mae_improvement": (
                baseline["mae"] - candidate["mae"]
                if baseline["mae"] is not None and candidate["mae"] is not None
                else None
            ),
            "baseline_residual_correlations": _residual_correlations(selected),
        }
    return out


def _target_factor_row(nav_series, factor_returns, target_date):
    extended = list(nav_series) + [(target_date, 0.0)]
    rows = _common_factor_rows(extended, factor_returns)
    matches = [row for row in rows if row[0] == target_date]
    if len(matches) != 1:
        raise ShadowInputError("目标交易日无法形成唯一三因子窗口")
    return matches[0]


def plan_convertible(code, records, factor_returns, target_date, *, captured_at):
    nav_series = rfp.nav_records_to_series(records)
    if len(nav_series) < CONVERTIBLE_MIN_COMMON + 1:
        raise ShadowInputError(
            f"转债官净共同样本不足:{len(nav_series)} < {CONVERTIBLE_MIN_COMMON + 1}",
        )
    rfp.validate_max_gap(
        "转债官净", [date_s for date_s, _rate in nav_series], rfp.MAX_NAV_GAP_DAYS,
    )
    history = _common_factor_rows(nav_series, factor_returns)
    if len(history) < CONVERTIBLE_MIN_COMMON:
        raise ShadowInputError(
            f"转债与三因子共同样本不足:{len(history)} < {CONVERTIBLE_MIN_COMMON}",
        )
    research = research_snapshot(history)
    if target_date <= nav_series[-1][0]:
        return {
            "status": "official_already_known",
            "observation": None,
            "history_n": len(history),
            "research": research,
            "weights": None,
        }
    weights = rolling_tilt_weights(history, len(history))
    if weights is None:
        raise ShadowInputError("转债候选严格前向训练样本或矩阵不合格")
    target_row = _target_factor_row(nav_series, factor_returns, target_date)
    estimate = _estimate_from_weights(target_row, weights)
    if estimate is None:
        raise ShadowInputError("转债候选目标估值非有限数")
    observation, reasons = evidence_ledger.make_observation_with_reasons(
        code=code,
        candidate=CONVERTIBLE_CANDIDATE,
        candidate_family=CONVERTIBLE_FAMILY,
        candidate_variant=CONVERTIBLE_VARIANT,
        formula_version=CONVERTIBLE_FORMULA_VERSION,
        candidate_identity=CONVERTIBLE_CANDIDATE_IDENTITY,
        alignment_mode="same_target_nav_date",
        basket_fingerprint=CONVERTIBLE_BASKET_FINGERPRINT,
        source_fingerprint=CONVERTIBLE_SOURCE_FINGERPRINT,
        input_lineage=(
            "market_index:sh000832",
            "market_index:sh000300",
            "market_index:sz399481",
            "rolling_beta",
        ),
        target_nav_date=target_date,
        estimate=estimate,
        capture_phase=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="cn",
        eligible=True,
        pipeline_health={"session_aligned": True, "freshness_gate_passed": True},
        selected=False,
        display_policy_version=_DISPLAY_POLICY_VERSION,
        captured_at=captured_at,
        recorded_at=captured_at,
        is_backfill=False,
        official_known_at_capture=False,
    )
    if observation is None:
        raise ShadowInputError(f"转债候选证据身份被拒绝:{','.join(reasons)}")
    return {
        "status": "pending_forward_observation",
        "observation": observation,
        "history_n": len(history),
        "research": research,
        "weights": weights,
    }


def bond_mean_estimate(records, target_date):
    """Mirror ``LiveMonitorEngine._compute_bond_averages`` for a pre-outcome target date."""
    eligible = []
    for row in records if isinstance(records, list) else ():
        if not isinstance(row, dict):
            continue
        date_s = str(row.get("FSRQ") or "")
        if not date_s or date_s >= target_date:
            continue
        raw_rate = row.get("JZZZL")
        if raw_rate in (None, "", "--"):
            continue
        rate = _finite(raw_rate)
        if rate is None:
            return None
        eligible.append(rate)
    if len(eligible) < BOND_MEAN_MIN_POINTS:
        return None
    return round(sum(eligible) / len(eligible), 4)


def plan_bond_mean(records, target_date, *, captured_at):
    official = _official_rates(records)
    if official and target_date <= max(official):
        return {"status": "official_already_known", "observation": None}
    estimate = bond_mean_estimate(records, target_date)
    if estimate is None:
        raise ShadowInputError("018277 现行均值响应中的目标日前有效官净涨幅不足")
    observation, reasons = evidence_ledger.make_observation_with_reasons(
        code=BOND_MEAN_FUND,
        candidate=BOND_MEAN_CANDIDATE,
        candidate_family=BOND_MEAN_FAMILY,
        candidate_variant=BOND_MEAN_VARIANT,
        formula_version=BOND_MEAN_FORMULA_VERSION,
        candidate_identity=BOND_MEAN_CANDIDATE_IDENTITY,
        alignment_mode="same_target_nav_date",
        basket_fingerprint=BOND_MEAN_BASKET_FINGERPRINT,
        source_fingerprint=BOND_MEAN_SOURCE_FINGERPRINT,
        input_lineage=("official_nav_history", "runtime_response_mean"),
        target_nav_date=target_date,
        estimate=estimate,
        capture_phase=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="cn",
        eligible=True,
        pipeline_health={"session_aligned": True, "freshness_gate_passed": True},
        selected=False,
        display_policy_version=_DISPLAY_POLICY_VERSION,
        captured_at=captured_at,
        recorded_at=captured_at,
        is_backfill=False,
        official_known_at_capture=False,
    )
    if observation is None:
        raise ShadowInputError(f"债券均值证据身份被拒绝:{','.join(reasons)}")
    return {"status": "pending_forward_observation", "observation": observation}


def collect_public_inputs(producer=PRODUCER_ALL):
    flags = _producer_flags(producer)
    budget = request_budget(producer)
    if budget["total"] != REQUEST_BUDGETS[producer]:
        raise ShadowInputError(
            f"请求预算 {budget['total']} 与预注册上限 {REQUEST_BUDGETS[producer]} 不一致",
        )
    fresh_floor = (date.today() - timedelta(days=rfp.STALE_DAYS)).isoformat()
    factor_returns = {}
    required_factors = (
        FACTOR_CODES
        if flags[PRODUCER_CONVERTIBLE]
        else {"equity": FACTOR_CODES["equity"]}
    )
    for key, code in required_factors.items():
        try:
            closes = rfp.fetch_qt_kline(code)
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise ShadowInputError(f"固定收益因子 {key} 请求或解析失败") from exc
        time.sleep(REQUEST_INTERVAL_SECONDS)
        rfp.validate_points(f"固定收益因子 {key}", closes, rfp.MIN_FACTOR_POINTS)
        rfp.validate_fresh(
            f"固定收益因子 {key}", [date_s for date_s, _close in closes], fresh_floor,
        )
        factor_returns[key] = rfp.to_returns(closes)

    records = {}
    with rfp.bounded_shadow_nav_fetcher() as nav_fetcher:
        if flags[PRODUCER_CONVERTIBLE]:
            for code in CONVERTIBLE_FUNDS:
                records[code] = nav_fetcher.get_nav_full(
                    code,
                    max_pages=CONVERTIBLE_NAV_PAGES,
                    require_complete=True,
                )
                time.sleep(REQUEST_INTERVAL_SECONDS)
                nav = rfp.nav_records_to_series(records[code])
                rfp.validate_points(f"转债官净 {code}", nav, CONVERTIBLE_MIN_COMMON + 1)
                rfp.validate_fresh(
                    f"转债官净 {code}", [date_s for date_s, _rate in nav], fresh_floor,
                )
        if flags[PRODUCER_BOND_MEAN]:
            records[BOND_MEAN_FUND] = nav_fetcher.get_nav_raw(
                BOND_MEAN_FUND, page_size=BOND_NAV_PAGE_SIZE,
            )
            time.sleep(REQUEST_INTERVAL_SECONDS)
            bond_nav = rfp.nav_records_to_series(records[BOND_MEAN_FUND])
            rfp.validate_points(
                f"债券官净 {BOND_MEAN_FUND}", bond_nav, BOND_MEAN_MIN_POINTS,
            )
            rfp.validate_fresh(
                f"债券官净 {BOND_MEAN_FUND}",
                [date_s for date_s, _rate in bond_nav],
                fresh_floor,
            )
    return factor_returns, records


def run_once(
    factor_returns,
    records,
    *,
    store_path,
    execute,
    now_bjt,
    producer=PRODUCER_ALL,
):
    if execute and producer == PRODUCER_ALL:
        raise ShadowInputError(
            "execute 必须拆分 convertible 与 bond_mean，all 仅供 dry-run",
        )
    flags = _producer_flags(producer)
    convertible_target = (
        _factor_target_date(factor_returns) if flags[PRODUCER_CONVERTIBLE] else None
    )
    bond_target = _bond_target_date(factor_returns) if flags[PRODUCER_BOND_MEAN] else None
    target_dates = {value for value in (convertible_target, bond_target) if value}
    if not target_dates:
        raise ShadowInputError("没有启用的固定收益 producer")
    if len(target_dates) != 1:
        raise ShadowInputError("独立 producer 的目标交易日不一致")
    target_date = next(iter(target_dates))
    _require_closed_cn_session(target_date, now_bjt)
    captured_at = _iso_utc(now_bjt)
    plans = {}
    observations = []
    if flags[PRODUCER_CONVERTIBLE]:
        for code in CONVERTIBLE_FUNDS:
            if code not in records:
                raise ShadowInputError("转债官净输入缺失")
            plan = plan_convertible(
                code,
                records[code],
                factor_returns,
                convertible_target,
                captured_at=captured_at,
            )
            plans[code] = plan
            if plan["observation"] is not None:
                observations.append((code, plan["observation"]))
    if flags[PRODUCER_BOND_MEAN]:
        if BOND_MEAN_FUND not in records:
            raise ShadowInputError("018277 官净输入缺失")
        bond_plan = plan_bond_mean(
            records[BOND_MEAN_FUND], bond_target, captured_at=captured_at,
        )
        plans[BOND_MEAN_FUND] = bond_plan
        if bond_plan["observation"] is not None:
            observations.append((BOND_MEAN_FUND, bond_plan["observation"]))

    official_rates = {
        code: _official_rates(items)
        for code, items in records.items()
        if code in {*CONVERTIBLE_FUNDS, BOND_MEAN_FUND}
    }
    pair_candidates = set()
    if flags[PRODUCER_CONVERTIBLE]:
        pair_candidates.add(CONVERTIBLE_CANDIDATE)
    if flags[PRODUCER_BOND_MEAN]:
        pair_candidates.add(BOND_MEAN_CANDIDATE)
    if execute:
        ledger_result = evidence_ledger.flush_observations(
            observations,
            official_rates,
            path=store_path,
            now=captured_at,
            start_collector=True,
            pair_candidates=pair_candidates,
        )
    else:
        ledger_result = {
            "observed": len(observations),
            "paired": None,
            "written": False,
        }
    return {
        "target_nav_date": target_date,
        "captured_at": captured_at,
        "plans": plans,
        "ledger": ledger_result,
        "mode": "execute" if execute else "dry_run",
        "producer": producer,
    }


def build_summary(result):
    """Build the cron-safe allowlist directly; never serialize detailed plans first."""
    plans = result.get("plans") if isinstance(result, dict) else {}
    plans = plans if isinstance(plans, dict) else {}
    status_counts = Counter(
        plan.get("status", "invalid")
        for plan in plans.values()
        if isinstance(plan, dict)
    )
    convertible_plans = [
        plans.get(code) for code in CONVERTIBLE_FUNDS if isinstance(plans.get(code), dict)
    ]
    research_positive = 0
    for plan in convertible_plans:
        latest = (plan.get("research") or {}).get("latest_60") or {}
        improvement = _finite(latest.get("absolute_mae_improvement"))
        if improvement is not None and improvement > 0:
            research_positive += 1
    ledger = result.get("ledger") if isinstance(result.get("ledger"), dict) else {}
    return {
        "schema": SCHEMA_VERSION,
        "mode": result.get("mode"),
        "producer": result.get("producer"),
        "versions": {
            "evidence_ledger": evidence_ledger.SCHEMA_VERSION,
            "display_policy": _DISPLAY_POLICY_VERSION,
            "convertible_formula": CONVERTIBLE_FORMULA_VERSION,
            "bond_mean_formula": BOND_MEAN_FORMULA_VERSION,
        },
        "target_nav_date": result.get("target_nav_date"),
        "request_budget": {
            **request_budget(result.get("producer")),
            "limit": REQUEST_BUDGETS.get(result.get("producer")),
            "serial_interval_seconds": REQUEST_INTERVAL_SECONDS,
        },
        "coverage": {
            "convertible_targets": len(convertible_plans),
            "bond_mean_targets": int(isinstance(plans.get(BOND_MEAN_FUND), dict)),
            "pending_forward_observations": status_counts["pending_forward_observation"],
            "official_already_known": status_counts["official_already_known"],
            "convertible_latest_60_positive_mae_count": research_positive,
        },
        "pipeline_health": {
            "factor_dates_aligned": True,
            "session_closed": True,
            "historical_rows_written": 0,
            "runtime_eligible": False,
        },
        "ledger": {
            "observed": ledger.get("observed", 0),
            "paired": ledger.get("paired"),
            "written": ledger.get("written") is True,
        },
    }


def build_research_report(result):
    """Detailed local-only report.  Never use this shape in cron or shared logs."""
    return {
        "schema": SCHEMA_VERSION,
        "mode": result["mode"],
        "producer": result["producer"],
        "target_nav_date": result["target_nav_date"],
        "captured_at": result["captured_at"],
        "ledger": result["ledger"],
        "funds": {
            code: {
                "status": plan.get("status"),
                "history_n": plan.get("history_n"),
                "weights": plan.get("weights"),
                "research": plan.get("research"),
            }
            for code, plan in result["plans"].items()
        },
        "warning": "local research only; contains fund identities and must not enter daily logs",
    }


def _print_human(summary):
    coverage = summary["coverage"]
    ledger = summary["ledger"]
    print(
        "固定收益 shadow | "
        f"mode={summary['mode']} producer={summary['producer']} "
        f"target={summary['target_nav_date']} "
        f"pending={coverage['pending_forward_observations']} "
        f"known={coverage['official_already_known']}"
    )
    print(
        "研究预检 | "
        f"latest-60 MAE正改善={coverage['convertible_latest_60_positive_mae_count']}/"
        f"{coverage['convertible_targets']} | 历史写入=0"
    )
    print(
        f"账本 | observed={ledger['observed']} paired={ledger['paired']} "
        f"written={ledger['written']}"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="转债组合与018277债券均值独立 shadow 生产者；默认 dry-run",
    )
    parser.add_argument("--execute", action="store_true", help="写 shadow 账本；默认不写")
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    parser.add_argument(
        "--producer",
        choices=PRODUCER_MODES,
        help="生产者范围；execute 必须显式选 convertible / bond_mean",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--summary-json", action="store_true",
        help="只输出不含基金身份的 cron-safe 聚合 allowlist",
    )
    output.add_argument(
        "--research-json", action="store_true",
        help="输出含基金身份的本地研究明细；不得接入日报日志",
    )
    args = parser.parse_args(argv)
    producer = args.producer or PRODUCER_ALL
    if args.execute and producer == PRODUCER_ALL:
        print(
            "✗ execute 必须显式选择 convertible 或 bond_mean",
            file=sys.stderr,
        )
        return 2
    try:
        factor_returns, records = collect_public_inputs(producer)
        result = run_once(
            factor_returns,
            records,
            store_path=args.store,
            execute=args.execute,
            now_bjt=datetime.now(BEIJING),
            producer=producer,
        )
    except (
        ShadowInputError,
        rfp.DataSourceError,
        evidence_ledger.LedgerError,
        OSError,
    ) as exc:
        if args.summary_json:
            print("✗ fixed-income summary 输入守门失败；本地明细模式可查看原因", file=sys.stderr)
        else:
            print(f"✗ fixed-income shadow 守门失败:{exc}", file=sys.stderr)
        return 2
    if args.summary_json:
        print(json.dumps(build_summary(result), ensure_ascii=False, indent=2, allow_nan=False))
    elif args.research_json:
        print(json.dumps(build_research_report(result), ensure_ascii=False, indent=2, allow_nan=False))
    else:
        _print_human(build_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
