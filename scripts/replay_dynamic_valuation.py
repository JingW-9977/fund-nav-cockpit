#!/usr/bin/env python3
"""Valuation evidence-v2 policy research: strict offline walk-forward replay.

Read-only / zero-network by construction.  The baseline is *only*
``error_history.diff_display`` from one ``display_policy_version``.  Raw
candidate inputs stay in their own evidence tables:

* fit: ``candidate_errors["fit"]`` (gsz / hybrid retired in v1.16.0: their runtime tables are no
  longer read; gsz rows already in the long-horizon ledger stay replayable history);
* holding_top10: ``model_shadow_errors.holding_top10[].est``;
* holding_top10_amp: a holding-family variant from
  ``model_shadow_errors.holding_top10[].est_amp``;
* factor_pool: ``data/factor_pool_shadow.json``;
* long-horizon additions: ``data/valuation_replay_ledger.json``.

``error_history.diff`` is never used as a baseline or candidate proxy.  A day
without sufficient/available candidate evidence executes the real fallback to
the recorded display baseline and is still scored.  ``hybrid`` is reported for
historical coverage only; because it is derived from gsz+fit it is not treated
as an independent family.

No final-test hyperparameter tuning occurs: two small, pre-registered policies
are reported side-by-side.  Candidate beta uses only earlier dates; alpha is not
implemented.  Bootstrap blocks are ``(session_family, target_nav_date)``.
The detailed report additionally carries audit-only ``bootstrap_time_block``
(date-ordered circular blocks within each family, L=2..5, overall and QDII
bucket) and ``gain_serial`` (daily gain lag-1 autocorrelation / one-sided t /
HAC).  Neither enters ``decision()``, the canary gate or ``--summary-json``.

Use ``--summary-json`` for logs/daily reporting.  It directly emits an aggregate
allowlist and never serializes fund codes, names, weights, market values or raw
candidate records.  ``--json`` remains the local detailed research payload.
"""
from __future__ import annotations

import argparse
import hashlib
import functools
import json
import math
import os
import random
import statistics
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.quant_cache_store import read_cache_at  # noqa: E402
from core.fund_sanitizer import DROP_REASONS, canonical_code, classify_fund_row  # noqa: E402
from core.safe_num import finite_mean, safe_finite  # noqa: E402
from core.valuation import champion_model, evidence_ledger, holding_basket, regions  # noqa: E402
from scripts import stat_inference  # noqa: E402
from core.valuation.constants import (  # noqa: E402
    _AMP_BETA_MAX,
    _AMP_BETA_MIN,
    _AMP_BETA_MIN_SAMPLES,
    _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS,
    _CANDIDATE_FORMULA_VERSIONS,
    _DISPLAY_POLICY_VERSION,
    _FIT_AMP_BETA_FLOOR,
    _FIT_AMP_BETA_REJECT_AT,
    _normalise_display_policy_version,
    _normalise_display_status,
)


DEFAULT_CACHE = ROOT / "data" / "quant_engine_cache.json"
DEFAULT_LEDGER = ROOT / "data" / "valuation_replay_ledger.json"
DEFAULT_FACTOR_LEDGER = ROOT / "data" / "factor_pool_shadow.json"
MIN_PRIOR = 8
TRAILING_WINDOW = 20
INVERSE_WEIGHT_CAP = 0.75
BOOTSTRAP_ITERATIONS = 2000
# 审计口径（只作并列描述，不进 decision / canary 门槛 / --summary-json）：按日期的循环块
# bootstrap 块长与种子基数。种子与判定用的 bootstrap_gain_ci(seed=1930) 区分，各块长独立。
TIME_BLOCK_LENGTHS = (2, 3, 4, 5)
TIME_BLOCK_SEED_BASE = 19300
SERIAL_STATS_MIN_N = 20
OBSERVE_MIN_BLOCKS = 20
STOP_MAX_BLOCKS = 40
STOP_MAX_WEEKS = 12
TARGET_RELATIVE_GAIN = 0.08
TARGET_ABSOLUTE_GAIN_PP = 0.03
BIAS_LIMIT_PP = 0.05
P90_MAX_DEGRADATION = 0.05
POLICIES = ("hard_best", "inverse_mae_cap75")
PRIMARY_SOFT_WEIGHT_POLICY = "inverse_mae_cap75"
SUMMARY_SCHEMA_VERSION = "valuation_evidence_summary_v1"
SELECTOR_POLICY_VERSIONS = {
    "hard_best": "hard_best_family_v1",
    "inverse_mae_cap75": "inverse_mae_family_cap75_v1",
}
ELIGIBLE_CANDIDATE_FAMILIES = frozenset({
    "fit", "factor", "holding", "realtime_provider",
})
CANDIDATE_FAMILY_EXCLUSIONS = {


    "017730": frozenset({"holding"}),
}
POLICY_EVALUATION_ROLES = {
    "hard_best": {
        "role": "control_current_hard_selector",
        "decision_scope": "policy_only",
        "drives_soft_weight_research_decision": False,
        "interpretation": "仅衡量硬择源对照策略相对现网展示基线的增量；其 stop 不终止软权重研究",
    },
    "inverse_mae_cap75": {
        "role": "primary_soft_weight_policy",
        "decision_scope": "soft_weight_research",
        "drives_soft_weight_research_decision": True,
        "interpretation": "首版软权重研究主策略；整体研究状态仅由本策略的预注册判定产生",
    },
}
REPLAY_SESSION_FAMILIES = frozenset({"cn", "hk", "us", "qdii", "mixed"})
SUMMARY_BUCKETS = ("domestic", "qdii", "bond_fof")
SUMMARY_CANDIDATE_FAMILIES = {
    "gsz": "realtime_provider",
    "fit": "fit",
    "holding": "holding",
    "factor": "factor",
    "fixed_income": "fixed_income",
}
SUMMARY_DECISION_STATES = (
    "observe",
    "canary_candidate",
    "not_eligible",
    "stop_clear_failure",
    "stop_insufficient_value",
    "unknown",
)
SUMMARY_WEIGHTING_MODES = (
    "explicit_fixed_at_replay_start",
    "current_assets_fixed_at_replay_start_not_historical",
    "current_portfolio_no_positive_assets",
    "equal_weight_fallback_no_asset_snapshot",
    "unknown",
)
INDEPENDENT_CANDIDATES = frozenset({
    "gsz",
    "fit",
    holding_basket.MODEL_NAME,
    holding_basket.AMP_MODEL_NAME,
    "factor_pool",
    # A1 fixed-income rows are replayable evidence but intentionally absent from
    # ELIGIBLE_CANDIDATE_FAMILIES: QDII-only policy replay must keep bond/FOF on display.
    "convertible_mix",
    "bond_mean_current",
})
FACTOR_LEDGER_TABLES = ("factor_pool", "factor_pool_v2")
# 0B 故意保留「现行策略拒绝」但会计日/数据完整的 holding。离线只放宽
# 策略性原因；session/coverage/FX/formula 等数据安全闸仍 fail-closed。
HOLDING_REPLAY_POLICY_ONLY_REASONS = frozenset({
    "runtime_wall_clock_freshness_failed",
    "not_runtime_candidate",
    "holding_candidate_disabled",
})


class ReplayError(RuntimeError):
    """Input/schema error; replay refuses to invent or silently overwrite evidence."""


def _load_json(path: Path, *, missing_ok=False):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise ReplayError(f"输入不存在:{path}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f"输入不可读/损坏:{path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ReplayError(f"输入顶层不是 dict:{path}")
    return value


def _date(value) -> str:
    compact = "".join(ch for ch in str(value or "") if ch.isdigit())[:8]
    if len(compact) != 8:
        return ""
    try:
        return datetime.strptime(compact, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _classification_signals(entry, fund_labels=(), code=None):
    'Return canonical strategy fields and the exact strings used for classification.。'
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    strategy = strategy if isinstance(strategy, dict) else {}
    contract = evidence_ledger.target_market_contract_for(
        code,
        strategy=strategy,
        fund_labels=fund_labels,
    )
    return (
        strategy,
        str(strategy.get("anchor") or "").strip(),
        contract["signals"],
    )


def _session_family_with_source(entry, fund_labels=(), code=None):
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    contract = evidence_ledger.target_market_contract_for(
        code,
        strategy=strategy,
        fund_labels=fund_labels,
    )
    return contract["session_family"], contract["session_family_source"]


def _session_family(entry, fund_labels=(), code=None) -> str:
    "Return the fund's target-market family, not merely the quote venue.。"
    return _session_family_with_source(entry, fund_labels, code)[0]


def _bucket_with_source(entry, fund_labels=(), code=None):
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    contract = evidence_ledger.target_market_contract_for(
        code,
        strategy=strategy,
        fund_labels=fund_labels,
    )
    return contract["bucket"], contract["bucket_source"]


def _bucket(entry, fund_labels=(), code=None) -> str:
    return _bucket_with_source(entry, fund_labels, code)[0]


def _baseline_display(row):
    """误差表的一行 → 现行算法这一天的展示 ``(展示误差, 展示值, 版本)``;没有返回 None。

    基线是**现行算法**的展示策略。v1.15.2 起某只基金的页面可以被候选记账台的候选接管:那些日子行里的
    ``diff_display`` 是候选的,现行算法本来要展示的值另存在 ``diff_display_base`` / ``est_display_base``,
    基线取它,记在**它原本所属的全局展示策略版本**下(候选身份里 ``+lab.`` 之前那一段),接管前后基线不断;
    接管了却没留下这一份的、身份无效说不清属于哪个版本的,这一天没有基线。
    """
    if champion_model.claims_takeover(row):
        base_version = champion_model.identity_base(row.get("display_policy_version"))
        base_diff = safe_finite(row.get("diff_display_base"))
        base_source = row.get("display_source_base")
        if (
            base_version is None
            or base_diff is None or not isinstance(base_source, str) or not base_source
            or champion_model.is_champion_source(base_source)
        ):
            return None
        return base_diff, safe_finite(row.get("est_display_base")), base_version
    display_diff = safe_finite(row.get("diff_display"))
    if display_diff is None:
        return None
    return (display_diff, safe_finite(row.get("est_display")),
            _normalise_display_policy_version(row, has_display=True))


def extract_baselines(
    cache,
    *,
    policy_version=_DISPLAY_POLICY_VERSION,
    funds=None,
    fund_labels=None,
):
    """Return current-policy display rows plus raw/display/version coverage diagnostics."""
    selected = None if funds is None else set(funds)
    baselines = defaultdict(dict)
    coverage = {
        "paired_rows": 0,
        "display_rows_all_versions": 0,
        "display_rows_current_version": 0,
        # v1.15.2:页面被记账台候选接管过的配对行(基线取现行算法当时留下的那一份)
        "taken_over_rows": 0,
        "missing_reasons": defaultdict(int),
        "version_counts": defaultdict(int),
    }
    metadata = {}
    for code, entry in cache.items():
        if str(code).startswith("_"):
            continue
        if selected is not None and code not in selected:
            continue
        if not isinstance(entry, dict):
            continue
        labels = fund_labels.get(code, ()) if isinstance(fund_labels, dict) else ()
        metadata[code] = {
            "session_family": _session_family(entry, labels, code),
            "bucket": _bucket(entry, labels, code),
        }
        history = entry.get("error_history")
        if not isinstance(history, list):
            continue
        for row in history:
            if not isinstance(row, dict):
                continue
            date_s = _date(row.get("date"))
            official = safe_finite(row.get("official"))
            if not date_s or official is None:
                continue
            coverage["paired_rows"] += 1
            taken_over = champion_model.claims_takeover(row)
            found = _baseline_display(row)
            if taken_over:
                coverage["taken_over_rows"] += 1
            if found is None:
                has_display = safe_finite(row.get("diff_display")) is not None
                version = _normalise_display_policy_version(row, has_display=has_display)
                coverage["version_counts"][version] += 1
                if taken_over:
                    reason = ("taken_over_without_base"
                              if champion_model.identity_base(row.get("display_policy_version"))
                              else "taken_over_unattributable")
                else:
                    reason = _normalise_display_status(row, has_display=False)
                coverage["missing_reasons"][reason] += 1
                continue
            display_diff, display_estimate, version = found
            coverage["version_counts"][version] += 1
            if display_estimate is None:
                display_estimate = safe_finite(official + display_diff)
            if display_estimate is None:
                coverage["missing_reasons"]["unattributed"] += 1
                continue
            coverage["display_rows_all_versions"] += 1
            coverage["missing_reasons"]["recorded"] += 1
            if version != policy_version:
                continue
            coverage["display_rows_current_version"] += 1
            baselines[code][date_s] = {
                "estimate": display_estimate,
                "official": official,
                "error": display_diff,
                "display_policy_version": version,
            }
    coverage["missing_reasons"] = dict(sorted(coverage["missing_reasons"].items()))
    coverage["version_counts"] = dict(sorted(coverage["version_counts"].items()))
    coverage["display_coverage_ratio"] = (
        round(coverage["display_rows_all_versions"] / coverage["paired_rows"], 4)
        if coverage["paired_rows"] else None
    )
    return dict(baselines), coverage, metadata


def _short_fingerprint(prefix, value):
    encoded = json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return f"{prefix}:{hashlib.sha256(encoded).hexdigest()}"


def _put_candidate(
    target,
    code,
    candidate,
    row,
    *,
    prefer_existing=False,
):
    date_s = _date(row.get("date") or row.get("target_nav_date"))
    estimate = safe_finite(row.get("est") if "est" in row else row.get("estimate"))
    official = safe_finite(row.get("official"))
    version = row.get("formula_version")
    version = version.strip() if isinstance(version, str) and version.strip() else "legacy"
    pipeline_health = row.get("pipeline_health") if isinstance(row.get("pipeline_health"), dict) else {}
    basket_fingerprint = row.get("basket_fingerprint")
    if not isinstance(basket_fingerprint, str) or not basket_fingerprint.strip():
        basket_fingerprint = pipeline_health.get("basket_fingerprint")
    basket_fingerprint = (
        basket_fingerprint.strip()
        if isinstance(basket_fingerprint, str) and basket_fingerprint.strip() else ""
    )
    is_backfill = row.get("is_backfill") is True or row.get("backfill") is True
    if not date_s or estimate is None or official is None:
        return False
    candidate_identity = row.get("candidate_identity")
    candidate_identity = (
        candidate_identity.strip()
        if isinstance(candidate_identity, str) and candidate_identity.strip() else ""
    )
    contract = evidence_ledger.candidate_contract(
        candidate,
        formula_version=version,
        family=row.get("candidate_family"),
        variant=row.get("candidate_variant"),
    )
    if not contract or contract.get("is_derived_candidate"):
        return False
    candidate_family = contract["candidate_family"]
    candidate_variant = contract["candidate_variant"]
    session_family = row.get("session_family")
    session_family = (
        session_family
        if isinstance(session_family, str) and session_family in REPLAY_SESSION_FAMILIES
        else ""
    )
    alignment_mode = row.get("alignment_mode")
    alignment_mode = (
        alignment_mode.strip()
        if isinstance(alignment_mode, str) and alignment_mode.strip() else ""
    )
    mode = row.get("mode")
    if not alignment_mode and candidate_family == "factor" and isinstance(mode, str) and mode.strip():
        alignment_mode = f"factor_mode:{mode.strip()}"
    if (
        not alignment_mode
        and candidate_family == "holding"
        and _date(row.get("basket_nav_date")) == date_s
    ):
        alignment_mode = evidence_ledger.holding_alignment_mode_for(code)
    if not alignment_mode and session_family:
        alignment_mode = evidence_ledger.alignment_mode_for(code, session_family)
    if not basket_fingerprint and candidate_family == "factor":
        factor_weights = row.get("weights")
        if isinstance(factor_weights, dict) and factor_weights:
            # The fingerprint identifies the pre-registered factor universe, not the
            # learned daily beta values.  Including rolling weights would manufacture a
            # new evidence segment every day and prevent any candidate from maturing.
            basket_fingerprint = _short_fingerprint(
                "factor-basket-v1", sorted(str(key) for key in factor_weights),
            )
    if not basket_fingerprint and candidate_family not in {"holding", "factor"}:
        basket_fingerprint = "none"
    if not candidate_identity:
        if candidate == "gsz":
            candidate_identity = "provider:fundgz"
        elif candidate.startswith("shadow:"):
            candidate_identity = f"anchor:{candidate.split(':', 1)[1]}"
        elif candidate_family == "holding" and basket_fingerprint:
            candidate_identity = f"basket:{basket_fingerprint}"
        elif candidate_family == "factor":
            candidate_identity = f"factor_pool:{version}"
    source_fingerprint = row.get("source_fingerprint")
    source_fingerprint = (
        source_fingerprint.strip()
        if isinstance(source_fingerprint, str) and source_fingerprint.strip() else ""
    )
    if not source_fingerprint:
        if candidate == "gsz":
            source_fingerprint = "provider:fundgz_runtime_v1"
        elif candidate.startswith("shadow:") and candidate_identity:
            source_fingerprint = f"{candidate_identity}:runtime_quote"
        elif candidate == "fit" and candidate_identity:
            source_fingerprint = f"{candidate_identity}:runtime_quote"
        elif candidate_family == "holding" and basket_fingerprint:
            source_fingerprint = f"holding_disclosure:{basket_fingerprint}"
        elif candidate_family == "factor" and basket_fingerprint:
            source_fingerprint = f"factor_pool_shadow:{basket_fingerprint}"
    display_policy_version = row.get("display_policy_version")
    display_policy_version = (
        display_policy_version.strip()
        if isinstance(display_policy_version, str) and display_policy_version.strip() else ""
    )
    explicit_identity_complete = row.get("identity_complete")
    identity_complete = (
        explicit_identity_complete
        if isinstance(explicit_identity_complete, bool)
        else bool(
            version != "legacy" and alignment_mode and basket_fingerprint
            and source_fingerprint and candidate_identity and display_policy_version
            and session_family
        )
    )
    # A runtime row whose capture-time market family was judged unprovable (see
    # extract_candidates) is diagnostic-only, whatever other metadata it carries.
    capture_family_unverified = row.get("capture_family_unverified") is True
    if is_backfill or capture_family_unverified:
        identity_complete = False
    input_lineage = row.get("input_lineage")
    if not isinstance(input_lineage, list) or not input_lineage:
        input_lineage = contract["input_lineage"]
    independence_group = row.get("independence_group")
    if not isinstance(independence_group, str) or not independence_group.strip():
        independence_group = contract["independence_group"]
    state_axes = {
        "formula_version": version,
        "alignment_mode": alignment_mode or "unverified",
        "basket_fingerprint": basket_fingerprint or "unverified",
        "source_fingerprint": source_fingerprint or "unverified",
        "candidate_identity": candidate_identity or "unverified",
        "display_policy_version": display_policy_version or "unverified",
    }
    # The family-free core is what a runtime/ledger overlap must agree on before the ledger
    # may supply a missing family.  The segment identity itself includes the market family:
    # samples captured under another attribution never share a segment or a lifecycle.
    evidence_core = json.dumps(
        state_axes, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    )
    evidence_state = json.dumps(
        {**state_axes, "session_family": session_family or "unverified"},
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    )
    record = {
        "date": date_s,
        "estimate": estimate,
        "official": official,
        "error": safe_finite(estimate - official),
        "formula_version": version,
        "evidence_state": evidence_state,
        "evidence_core": evidence_core,
        "candidate_family": candidate_family,
        "candidate_variant": candidate_variant,
        "candidate_identity": candidate_identity,
        "alignment_mode": alignment_mode,
        "basket_fingerprint": basket_fingerprint,
        "source_fingerprint": source_fingerprint,
        "display_policy_version": display_policy_version,
        "input_lineage": input_lineage,
        "independence_group": independence_group,
        "identity_complete": identity_complete,
        "identity_status": row.get("identity_status") or "runtime_reconstructed",
        "is_backfill": is_backfill,
        "captured_at": row.get("captured_at") or row.get("recorded_at") or "",
        "session_family": session_family,
        "capture_family_unverified": capture_family_unverified,
    }
    if record["error"] is None:
        return None
    table_key = candidate_variant
    table = target.setdefault(code, {}).setdefault(table_key, {})
    if prefer_existing and date_s in table:
        existing = table[date_s]
        if existing.get("capture_family_unverified"):
            # Not ordinary missing metadata: this runtime row was already judged "attribution
            # unprovable".  A ledger row of the new market must not re-certify it (its numbers
            # would still be the unprovable runtime ones), so the date stays diagnostic-only.
            return "overlap_capture_family_unverified"
        incoming_family = record.get("session_family")
        existing_family = existing.get("session_family")
        if existing.get("evidence_core") != record.get("evidence_core"):
            return "overlap_state_mismatch"
        if existing_family and incoming_family and existing_family != incoming_family:
            return "overlap_family_conflict"
        family_enriched = False
        if not existing_family and incoming_family:
            # Runtime keeps authority over estimate/official.  The strict output-only ledger
            # is nevertheless the only source of the capture-time session family, so enrich
            # that missing metadata when both rows describe the same evidence segment.
            existing["session_family"] = incoming_family
            existing["evidence_state"] = record["evidence_state"]
            family_enriched = True
        enriched = False
        for field in (
            "alignment_mode", "basket_fingerprint", "source_fingerprint",
            "candidate_identity", "display_policy_version", "captured_at",
        ):
            if not existing.get(field) and record.get(field):
                existing[field] = record[field]
                enriched = True
        if record.get("identity_complete") and not existing.get("identity_complete"):
            existing["identity_complete"] = True
            existing["identity_status"] = record.get("identity_status")
            enriched = True
        if family_enriched:
            return "overlap_family_enriched"
        if enriched:
            return "overlap_identity_enriched"
        return "overlap_kept"
    table[date_s] = record
    return "inserted" if not prefer_existing else "ledger_inserted"


def _ledger_family_witness(ledger_funds, selected=None):
    """Formal ledger rows are the only record of a fund's capture-time market family.

    Returns ``{code: {target_nav_date: {session_family, ...}}}`` built from formal, forward,
    session-closed rows.  Runtime cache rows carry no family of their own, so this is what
    proves which attribution a same-day runtime sample was captured under.
    """
    witness = {}
    for code, entry in (ledger_funds if isinstance(ledger_funds, dict) else {}).items():
        if (selected is not None and code not in selected) or not isinstance(entry, dict):
            continue
        for row in entry.get("paired") or []:
            if (
                not isinstance(row, dict)
                or row.get("schema_version") != evidence_ledger.SCHEMA_VERSION
                or row.get("identity_complete") is not True
                or row.get("is_backfill") is True
                or row.get("capture_phase") != evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
            ):
                continue
            date_s = _date(row.get("target_nav_date") or row.get("date"))
            family = row.get("session_family")
            if date_s and isinstance(family, str) and family in REPLAY_SESSION_FAMILIES:
                witness.setdefault(code, {}).setdefault(date_s, set()).add(family)
    return witness


def _ledger_row_replayable(row, candidate):
    """Apply explicit evidence gates; pipeline_health itself is diagnostic-only."""
    if row.get("is_backfill") is True:
        return False
    if row.get("schema_version") == evidence_ledger.SCHEMA_VERSION:
        if row.get("identity_complete") is not True:
            return False
    if row.get("eligible") is True:
        return True
    if candidate not in {holding_basket.MODEL_NAME, holding_basket.AMP_MODEL_NAME}:
        return False
    reasons = row.get("gate_reasons")
    if not isinstance(reasons, list) or not reasons:
        return False
    return set(reasons) <= HOLDING_REPLAY_POLICY_ONLY_REASONS


def _display_identity_by_date(entry):
    """Deterministically bind legacy candidate rows to their paired display policy."""
    out = {}
    conflicts = set()
    history = entry.get("error_history") if isinstance(entry, dict) else None
    for row in history if isinstance(history, list) else ():
        if not isinstance(row, dict):
            continue
        date_s = _date(row.get("date"))
        official = safe_finite(row.get("official"))
        found = _baseline_display(row)
        if not date_s or official is None or found is None or date_s in conflicts:
            continue
        version = found[2]
        if version in {"invalid", "legacy"}:
            continue
        identity = (official, version)
        previous = out.get(date_s)
        if previous is not None and previous != identity:
            out.pop(date_s, None)
            conflicts.add(date_s)
        else:
            out[date_s] = identity
    return out


def _enrich_display_identity(row, display_by_date):
    enriched = dict(row)
    date_s = _date(row.get("date") or row.get("target_nav_date"))
    official = safe_finite(row.get("official"))
    display_identity = display_by_date.get(date_s)
    if (
        display_identity is not None and official is not None
        and abs(display_identity[0] - official) <= 1e-6
    ):
        enriched["display_policy_version"] = display_identity[1]
    return enriched


def extract_candidates(
    cache,
    ledger_store=None,
    factor_store=None,
    *,
    funds=None,
    fund_labels=None,
    family_overrides=None,
):
    selected = None if funds is None else set(funds)
    family_overrides = family_overrides or {}
    out = {}
    excluded_hybrid_rows = 0
    ledger_gate_excluded_rows = 0
    ledger_identity_excluded_rows = 0
    ledger_backfill_excluded_rows = 0
    ledger_overlap_rows = 0
    ledger_overlap_session_family_enriched = 0
    ledger_overlap_family_conflicts = 0
    ledger_overlap_evidence_state_mismatches = 0
    ledger_overlap_capture_family_unverified = 0
    ledger_target_identity_mismatches = 0
    holding_runtime_rows = {
        "rows_seen": 0,
        "accepted": 0,
        "excluded_formula_version": 0,
        "excluded_missing_basket_nav_date": 0,
        "excluded_basket_nav_date_mismatch": 0,
        "grandfathered_missing_fingerprint": 0,
    }
    display_identity_by_code = {
        code: _display_identity_by_date(entry)
        for code, entry in cache.items()
        if not str(code).startswith("_") and isinstance(entry, dict) and (selected is None or code in selected)
    }
    ledger_funds = ledger_store.get("funds") if isinstance(ledger_store, dict) else {}
    family_witness = _ledger_family_witness(ledger_funds, selected)
    reattributed = {}
    runtime_rows_without_capture_family = 0

    def capture_family(code, family, row):
        """The family a runtime row may claim: the current one only when provable.

        Runtime tables do not record the attribution a sample was captured under.  For a fund
        whose attribution was changed by official evidence, stamping the current family onto
        every retained row would merge the old-attribution samples into the new one.  Such a
        row keeps the current family only when a formal ledger row of the same fund and target
        date carries exactly that family; otherwise it stays diagnostic-only.  A ``--family``
        override is an explicit operator decision and is left alone.
        """
        nonlocal runtime_rows_without_capture_family
        if code in family_overrides:
            return family
        if code not in reattributed:
            cache_entry = cache.get(code) if isinstance(cache.get(code), dict) else {}
            reattributed[code] = evidence_ledger.official_reattribution(
                code,
                strategy=cache_entry.get("strategy"),
                fund_labels=fund_labels.get(code, ()) if isinstance(fund_labels, dict) else (),
            )
        if reattributed[code] is None:
            return family
        date_s = _date(row.get("date") or row.get("target_nav_date"))
        if date_s and family_witness.get(code, {}).get(date_s) == {family}:
            return family
        runtime_rows_without_capture_family += 1
        return ""

    def stamp_capture_family(enriched, code, family, row):
        """Write the family a runtime row may claim; flag the row when it is unprovable."""
        proven = capture_family(code, family, row)
        enriched["session_family"] = proven
        if family and not proven:
            enriched["capture_family_unverified"] = True
        return proven

    for code, entry in cache.items():
        if str(code).startswith("_"):
            continue
        if selected is not None and code not in selected:
            continue
        if not isinstance(entry, dict):
            continue
        labels = fund_labels.get(code, ()) if isinstance(fund_labels, dict) else ()
        entry_session_family = family_overrides.get(code, _session_family(entry, labels, code))
        entry_alignment_mode = evidence_ledger.alignment_mode_for(code, entry_session_family)
        tables = entry.get("candidate_errors")
        tables = tables if isinstance(tables, dict) else {}
        for method in ("fit",):
            expected = _CANDIDATE_FORMULA_VERSIONS[method]
            grandfather = _CANDIDATE_FORMULA_GRANDFATHER_VERSIONS[method]
            anchor = str((entry.get("strategy") or {}).get("anchor") or "").strip()
            for row in tables.get(method) or []:
                if not isinstance(row, dict):
                    continue
                version = row.get("formula_version")
                effective_version = grandfather if version is None else version
                if effective_version != expected:
                    continue
                enriched = _enrich_display_identity(
                    row, display_identity_by_code.get(code, {}),
                )
                enriched["formula_version"] = effective_version
                enriched["candidate_family"] = "fit"
                enriched["candidate_variant"] = method
                row_family = stamp_capture_family(enriched, code, entry_session_family, row)
                # The fit alignment follows the family, so an unprovable family leaves it
                # unverified as well.
                enriched["alignment_mode"] = entry_alignment_mode if row_family else ""
                enriched["basket_fingerprint"] = "none"
                if anchor:
                    # Active runtime tables have already been cleared on anchor change; bind
                    # their remaining rows to the current anchor so they join the matching 0B
                    # segment and never the retained old-anchor ledger segment.
                    enriched["candidate_identity"] = f"anchor:{anchor}"
                    enriched["source_fingerprint"] = f"anchor:{anchor}:runtime_quote"
                _put_candidate(out, code, method, enriched)
        excluded_hybrid_rows += sum(1 for row in tables.get("hybrid") or [] if isinstance(row, dict))

        model_tables = entry.get("model_shadow_errors")
        model_tables = model_tables if isinstance(model_tables, dict) else {}
        holding_rows = model_tables.get(holding_basket.MODEL_NAME) or []
        active_fingerprints = {
            str(row.get("basket_fingerprint") or "").strip()
            for row in holding_rows
            if isinstance(row, dict) and str(row.get("basket_fingerprint") or "").strip()
        }
        grandfather_fingerprint = next(iter(active_fingerprints)) if len(active_fingerprints) == 1 else ""
        for row in holding_rows:
            if not isinstance(row, dict):
                continue
            holding_runtime_rows["rows_seen"] += 1
            if row.get("formula_version") != holding_basket.FORMULA_VERSION:
                holding_runtime_rows["excluded_formula_version"] += 1
                continue
            basket_nav_date = _date(row.get("basket_nav_date"))
            row_date = _date(row.get("date"))
            if not basket_nav_date:
                holding_runtime_rows["excluded_missing_basket_nav_date"] += 1
                continue
            if basket_nav_date != row_date:
                holding_runtime_rows["excluded_basket_nav_date_mismatch"] += 1
                continue
            enriched = _enrich_display_identity(
                row, display_identity_by_code.get(code, {}),
            )
            enriched["candidate_family"] = "holding"
            enriched["candidate_variant"] = holding_basket.MODEL_NAME
            # The holding alignment does not depend on the family, so only the flag keeps an
            # unprovable row (and its amp variant, copied from it below) from being re-certified.
            stamp_capture_family(enriched, code, entry_session_family, row)
            enriched["alignment_mode"] = evidence_ledger.holding_alignment_mode_for(code)
            if not str(enriched.get("basket_fingerprint") or "").strip() and grandfather_fingerprint:
                # Active runtime tables clear on a real basket change.  Therefore old v2 rows
                # without this later-added field may be grandfathered to the sole fingerprint
                # still present in that active branch, matching holding_candidate semantics.
                enriched["basket_fingerprint"] = grandfather_fingerprint
                holding_runtime_rows["grandfathered_missing_fingerprint"] += 1
            if _put_candidate(
                out, code, holding_basket.MODEL_NAME, enriched,
            ):
                holding_runtime_rows["accepted"] += 1
            # v1.9.36:配对侧已经用当日之前的 raw holding 样本算好 amp_beta / est_amp。
            # 将该 forward 输出作为 holding 家族内的独立 variant 交给研究重放；不在这里
            # 二次拟合 beta。family 层每天只会从 raw/amp 中选一个，缺 est_amp 的冷启动日
            # 自然不入表。
            amp_estimate = safe_finite(enriched.get("est_amp"))
            if code in holding_basket.AMP_OBSERVE_CODES and amp_estimate is not None:
                amp_row = dict(enriched)
                amp_row["est"] = amp_estimate
                amp_row["formula_version"] = holding_basket.AMP_FORMULA_VERSION
                amp_row["candidate_variant"] = holding_basket.AMP_MODEL_NAME
                _put_candidate(
                    out, code, holding_basket.AMP_MODEL_NAME, amp_row,
                )

    if isinstance(ledger_funds, dict):
        for code, entry in ledger_funds.items():
            if selected is not None and code not in selected:
                continue
            if not isinstance(entry, dict):
                continue
            for row in entry.get("paired") or []:
                if not isinstance(row, dict):
                    continue
                candidate = str(row.get("candidate") or "")
                if candidate == "hybrid":
                    excluded_hybrid_rows += 1
                    continue
                if candidate not in INDEPENDENT_CANDIDATES and not candidate.startswith("shadow:"):
                    continue
                if row.get("capture_phase") != evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED:
                    continue
                if row.get("is_backfill") is True:
                    ledger_backfill_excluded_rows += 1
                    continue
                if (
                    row.get("schema_version") == evidence_ledger.SCHEMA_VERSION
                    and row.get("identity_complete") is not True
                ):
                    ledger_identity_excluded_rows += 1
                    continue
                if row.get("schema_version") == evidence_ledger.SCHEMA_VERSION:
                    cache_entry = cache.get(code) if isinstance(cache.get(code), dict) else {}
                    labels = (
                        fund_labels.get(code, ()) if isinstance(fund_labels, dict) else ()
                    )
                    target_family = family_overrides.get(
                        code, _session_family(cache_entry, labels, code),
                    )
                    if not evidence_ledger.row_target_identity_matches(
                        row,
                        code=code,
                        target_session_family=target_family,
                    ):
                        ledger_target_identity_mismatches += 1
                        continue
                if not _ledger_row_replayable(row, candidate):
                    ledger_gate_excluded_rows += 1
                    continue
                # Runtime 30-row tables were loaded first and are the authoritative source
                # for overlapping dates; the long ledger only extends their horizon.
                merge_status = _put_candidate(
                    out, code, candidate, row, prefer_existing=True,
                )
                if merge_status and merge_status.startswith("overlap_"):
                    ledger_overlap_rows += 1
                if merge_status == "overlap_family_enriched":
                    ledger_overlap_session_family_enriched += 1
                elif merge_status == "overlap_family_conflict":
                    ledger_overlap_family_conflicts += 1
                elif merge_status == "overlap_state_mismatch":
                    ledger_overlap_evidence_state_mismatches += 1
                elif merge_status == "overlap_capture_family_unverified":
                    ledger_overlap_capture_family_unverified += 1

    if isinstance(factor_store, dict):
        for code, entry in factor_store.items():
            if (
                code.startswith("_")
                or (selected is not None and code not in selected)
                or not isinstance(entry, dict)
            ):
                continue
            for factor_table in FACTOR_LEDGER_TABLES:
                for row in entry.get(factor_table) or []:
                    if not isinstance(row, dict) or row.get("backfill"):
                        continue
                    enriched = _enrich_display_identity(
                        row, display_identity_by_code.get(code, {}),
                    )
                    enriched["candidate_family"] = "factor"
                    cache_entry = (
                        cache.get(code) if isinstance(cache.get(code), dict) else {}
                    )
                    labels = (
                        fund_labels.get(code, ()) if isinstance(fund_labels, dict) else ()
                    )
                    stamp_capture_family(
                        enriched,
                        code,
                        family_overrides.get(code, _session_family(cache_entry, labels, code)),
                        row,
                    )
                    enriched["candidate_variant"] = evidence_ledger.candidate_contract(
                        "factor_pool",
                        formula_version=row.get("formula_version") or "legacy",
                    ).get("candidate_variant")
                    _put_candidate(out, code, "factor_pool", enriched)
    # Count the final de-duplicated evidence, not every source row considered during merge.
    # Runtime/ledger overlap is normal during the 30-row rollover and must count once.
    versions = defaultdict(lambda: defaultdict(int))
    contracts = {}
    for tables in out.values():
        for candidate, rows in tables.items():
            for row in rows.values():
                versions[candidate][str(row.get("formula_version") or "legacy")] += 1
                contract = contracts.setdefault(candidate, {
                    "candidate_family": row.get("candidate_family"),
                    "candidate_variant": row.get("candidate_variant"),
                    "input_lineage": row.get("input_lineage") or [],
                    "independence_group": row.get("independence_group"),
                    "formal_identity_rows": 0,
                    "unverified_identity_rows": 0,
                })
                identity_key = (
                    "formal_identity_rows"
                    if row.get("identity_complete") is True
                    else "unverified_identity_rows"
                )
                contract[identity_key] += 1
    return out, {
        "versions": {candidate: dict(sorted(counts.items())) for candidate, counts in sorted(versions.items())},
        "candidate_contracts": dict(sorted(contracts.items())),
        "hybrid_rows_excluded_as_derived": excluded_hybrid_rows,
        "ledger_rows_excluded_by_explicit_gate": ledger_gate_excluded_rows,
        "ledger_rows_excluded_by_incomplete_identity": ledger_identity_excluded_rows,
        "ledger_backfill_rows_excluded": ledger_backfill_excluded_rows,
        "ledger_overlap_rows": ledger_overlap_rows,
        "ledger_overlap_session_family_enriched": ledger_overlap_session_family_enriched,
        "ledger_overlap_family_conflicts": ledger_overlap_family_conflicts,
        "ledger_overlap_evidence_state_mismatches": ledger_overlap_evidence_state_mismatches,
        "ledger_rows_excluded_by_target_identity_mismatch": ledger_target_identity_mismatches,
        "runtime_rows_without_capture_family": runtime_rows_without_capture_family,
        "ledger_overlap_capture_family_unverified": ledger_overlap_capture_family_unverified,
        "official_reattributed_funds": {
            code: {"keyword_family": pair[0], "official_family": pair[1]}
            for code, pair in sorted(reattributed.items())
            if pair is not None
        },
        "holding_runtime_rows": holding_runtime_rows,
    }


def candidate_comparisons(baselines, candidates, *, recent_n=20):
    """Diagnose individual raw variants on identical dates; never authorize promotion.

    Use only the latest contiguous identity segment. Formula, basket, source,
    alignment and display-policy changes therefore restart this diagnostic too.
    Fixed-income rows are included here even though the QDII selector excludes them.
    Counts are paired diagnostic days, not actual selector execution blocks.
    Unlike identity_births (eligible selector lifecycle age), this current-state
    diagnosis retains an unverified newest segment as a boundary with zero samples.
    """
    def metrics(values):
        absolute = sorted(abs(value) for value in values)
        return {
            "mae": finite_mean(absolute),
            "bias": finite_mean(values),
            "p90": absolute[math.ceil(0.9 * len(absolute)) - 1] if absolute else None,
            "max": absolute[-1] if absolute else None,
        }

    comparisons = {}
    for code, tables in sorted(candidates.items()):
        comparisons[code] = {}
        for name, table in sorted(tables.items()):
            ordered = sorted(table.items(), reverse=True)
            if not ordered:
                continue
            # Even an unverified latest segment restarts the window. Looking past it
            # would present a previous basket/source regime as the current diagnosis.
            state = ordered[0][1].get("evidence_state")
            pairs = []
            for date_s, row in ordered:
                if row.get("evidence_state") != state:
                    break
                base = baselines.get(code, {}).get(date_s)
                if (
                    row.get("identity_complete") is not True
                    or row.get("is_backfill") is True
                    or not base
                    or row.get("display_policy_version") != base.get("display_policy_version")
                    or safe_finite(row.get("official")) is None
                    or safe_finite(base.get("official")) is None
                    or not math.isclose(row["official"], base["official"], rel_tol=0, abs_tol=1e-9)
                    or safe_finite(row.get("error")) is None
                    or safe_finite(base.get("error")) is None
                ):
                    continue
                pairs.append((date_s, base["error"], row["error"]))
                if len(pairs) >= recent_n:
                    break
            pairs.reverse()
            base_metrics = metrics([pair[1] for pair in pairs])
            candidate_metrics = metrics([pair[2] for pair in pairs])
            gains = [abs(pair[1]) - abs(pair[2]) for pair in pairs]
            split = len(pairs) // 2
            comparisons[code][name] = {
                "role": "diagnostic_only_not_a_promotion_gate",
                "formula_version": ordered[0][1].get("formula_version"),
                "paired_days": len(pairs),
                "dates": [pair[0] for pair in pairs],
                "baseline": base_metrics,
                "candidate": candidate_metrics,
                "gain_pp": finite_mean(gains),
                "early_gain_pp": finite_mean(gains[:split]),
                "late_gain_pp": finite_mean(gains[split:]),
                "diagnostic_checkpoints": {str(n): len(pairs) >= n for n in (5, 10, 20)},
            }
    return comparisons


def _zero_intercept_beta(prior, candidate):
    if candidate not in {"fit", holding_basket.MODEL_NAME} or len(prior) < MIN_PRIOR:
        return None
    recent = prior[-TRAILING_WINDOW:]
    numerator = finite_mean([row["estimate"] * row["official"] for row in recent])
    denominator = finite_mean([row["estimate"] * row["estimate"] for row in recent])
    if numerator is None or denominator is None or denominator <= 1e-12:
        return None
    beta = safe_finite(numerator / denominator)
    if beta is None or beta <= 0:
        return None
    if candidate == "fit":
        if beta >= _FIT_AMP_BETA_REJECT_AT:
            return None
        return max(_FIT_AMP_BETA_FLOOR, beta)
    return min(_AMP_BETA_MAX, max(_AMP_BETA_MIN, beta))


def forward_candidate_predictions(candidates):
    """Each prediction/calibration for date d uses only rows with date < d."""
    out = {}
    for code, tables in candidates.items():
        out[code] = {}
        for candidate, by_date in tables.items():
            prior = []
            predicted = {}
            active_state = None
            evidence_segment = 0
            for date_s in sorted(by_date):
                raw = by_date[date_s]
                version = raw.get("formula_version") or "legacy"
                state = raw.get("evidence_state") or version
                if active_state is not None and state != active_state:
                    # candidate_formula_version / holding basket fingerprint 都是失效轴：
                    # 长账本保留旧段，但新段 β / trailing MAE 不得吃旧证据。
                    prior = []
                    evidence_segment += 1
                active_state = state
                beta = _zero_intercept_beta(prior, candidate)
                estimate = raw["estimate"] if beta is None else safe_finite(raw["estimate"] * beta)
                if estimate is not None:
                    error = safe_finite(estimate - raw["official"])
                    if error is not None:
                        predicted[date_s] = {
                            **raw,
                            "estimate_calibrated": estimate,
                            "error_calibrated": error,
                            "beta": beta,
                            "calibration": "beta_only" if beta is not None else "identity",
                            "evidence_state": state,
                            "evidence_segment": evidence_segment,
                        }
                prior.append(raw)
            out[code][candidate] = predicted
    return out


def _trailing_mae(predictions, date_s):
    current = predictions.get(date_s)
    current_version = current.get("formula_version") if isinstance(current, dict) else None
    current_state = current.get("evidence_state") if isinstance(current, dict) else None
    current_segment = current.get("evidence_segment") if isinstance(current, dict) else None
    errors = [
        row["error_calibrated"]
        for d, row in sorted(predictions.items())
        if d < date_s
        and row.get("formula_version") == current_version
        and row.get("evidence_state") == current_state
        and row.get("evidence_segment") == current_segment
        and safe_finite(row.get("error_calibrated")) is not None
    ][-TRAILING_WINDOW:]
    if len(errors) < MIN_PRIOR:
        return None
    mean = finite_mean([abs(value) for value in errors])
    return mean


def _comparable_trailing_maes(candidate_tables, date_s):
    'Score multiple candidates on one strict common prior-date window.。'
    prior_by_candidate = {}
    for candidate, table in candidate_tables.items():
        current = table.get(date_s)
        if not isinstance(current, dict):
            continue
        version = current.get("formula_version")
        state = current.get("evidence_state")
        segment = current.get("evidence_segment")
        prior = {
            d: row["error_calibrated"]
            for d, row in table.items()
            if d < date_s
            and row.get("formula_version") == version
            and row.get("evidence_state") == state
            and row.get("evidence_segment") == segment
            and safe_finite(row.get("error_calibrated")) is not None
        }
        if len(prior) >= MIN_PRIOR:
            prior_by_candidate[candidate] = prior

    available_count = len(candidate_tables)
    # Insufficient-history candidates have explicit zero eligibility. If that leaves only
    # one of several available candidates, fall back rather than pretend a comparison took
    # place. Two or more qualified candidates may proceed, but only on their strict common
    # prior-date window below; an immature third candidate remains at zero weight.
    if len(prior_by_candidate) == 1:
        if available_count != 1:
            return {}
        candidate, prior = next(iter(prior_by_candidate.items()))
        dates = sorted(prior)[-TRAILING_WINDOW:]
        mae = finite_mean([abs(prior[d]) for d in dates])
        return {candidate: mae} if mae is not None else {}
    if len(prior_by_candidate) < 2:
        return {}

    common_dates = set.intersection(*(set(prior) for prior in prior_by_candidate.values()))
    dates = sorted(common_dates)[-TRAILING_WINDOW:]
    if len(dates) < MIN_PRIOR:
        return {}
    out = {}
    for candidate, prior in prior_by_candidate.items():
        mae = finite_mean([abs(prior[d]) for d in dates])
        if mae is None:
            return {}
        out[candidate] = mae
    return out


def _select_family_variants(
    candidate_tables,
    date_s,
    *,
    eligible_families=ELIGIBLE_CANDIDATE_FAMILIES,
):
    """Choose at most one strictly-prior-scored variant per candidate family."""
    qualified_by_family = defaultdict(list)
    for table_key, table in candidate_tables.items():
        current = table.get(date_s)
        if not isinstance(current, dict):
            continue


        if current.get("identity_complete") is False or current.get("is_backfill") is True:
            continue
        family = current.get("candidate_family")
        if not isinstance(family, str) or not family:
            family = evidence_ledger.candidate_contract(table_key).get("candidate_family")
        if family not in eligible_families:
            continue
        variant = current.get("candidate_variant")
        if not isinstance(variant, str) or not variant:
            variant = table_key
        mae = _trailing_mae(table, date_s)
        if mae is None:
            continue
        qualified_by_family[family].append((mae, variant, table_key, table, current))

    selected = {}
    for family, choices in qualified_by_family.items():
        if len(choices) == 1:
            comparable_variant_maes = {choices[0][2]: choices[0][0]}
        else:
            comparable_variant_maes = _comparable_trailing_maes(
                {table_key: table for _mae, _variant, table_key, table, _current in choices},
                date_s,
            )
        if not comparable_variant_maes:
            continue
        # Both the score and deterministic tie-break use only registered identity plus
        # strict common dates before the target. Today's realised error is never consulted.
        mae, variant, table_key, table, current = min(
            (
                (comparable_variant_maes[table_key], variant, table_key, table, current)
                for _own_mae, variant, table_key, table, current in choices
                if table_key in comparable_variant_maes
            ),
            key=lambda item: (item[0], item[1], item[2]),
        )
        selected[family] = {
            "variant_prior_mae": mae,
            "variant": variant,
            "table_key": table_key,
            "table": table,
            "current": current,
            "independence_group": (
                current.get("independence_group")
                or evidence_ledger.candidate_contract(
                    table_key, family=family, variant=variant,
                ).get("independence_group")
            ),
        }

    comparable = _comparable_trailing_maes(
        {family: item["table"] for family, item in selected.items()}, date_s,
    )
    return {
        family: {**selected[family], "family_mae": comparable[family]}
        for family in comparable
    }


def _capped_inverse_weights(maes, cap=INVERSE_WEIGHT_CAP):
    if not maes:
        return {}
    if len(maes) == 1:
        key = next(iter(maes))
        return {key: 1.0}
    raw = {key: 1.0 / max(value, 0.02) for key, value in maes.items()}
    remaining = set(raw)
    weights = {}
    budget = 1.0
    while remaining:
        denom = sum(raw[key] for key in remaining)
        provisional = {key: budget * raw[key] / denom for key in remaining}
        over = [key for key, value in provisional.items() if value > cap]
        if not over:
            weights.update(provisional)
            break
        for key in over:
            weights[key] = cap
            budget -= cap
            remaining.remove(key)
        if budget <= 0:
            break
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()} if total > 0 else {}


def replay_policy(
    baselines,
    forward_candidates,
    metadata,
    weights,
    *,
    policy,
    bucket_overrides=None,
    family_overrides=None,
    candidate_scope_codes=None,
):
    rows = []
    bucket_overrides = bucket_overrides or {}
    family_overrides = family_overrides or {}
    scoped_codes = None if candidate_scope_codes is None else set(candidate_scope_codes)
    for code, baseline_by_date in baselines.items():
        candidate_tables = forward_candidates.get(code) or {}
        for date_s, baseline in sorted(baseline_by_date.items()):
            available = {}
            for candidate, table in candidate_tables.items():
                today = table.get(date_s)
                if not isinstance(today, dict):
                    continue
                if abs(today["official"] - baseline["official"]) > 1e-6:
                    continue
                available[candidate] = today
            selection = (
                _select_family_variants(
                    {candidate: candidate_tables[candidate] for candidate in available},
                    date_s,
                    eligible_families=(
                        ELIGIBLE_CANDIDATE_FAMILIES
                        - CANDIDATE_FAMILY_EXCLUSIONS.get(code, frozenset())
                    ),
                )
                if scoped_codes is None or code in scoped_codes
                else {}
            )
            maes = {family: item["family_mae"] for family, item in selection.items()}
            available_by_family = {
                family: item["current"] for family, item in selection.items()
            }

            chosen_weights = {}
            fallback_reason = "outside_candidate_scope" if scoped_codes is not None and code not in scoped_codes else "insufficient_prior_or_common_dates"
            if policy == "hard_best" and available_by_family:
                winner = min(maes, key=lambda key: (maes[key], key))
                chosen_weights = {winner: 1.0}
            elif policy == "inverse_mae_cap75" and len(available_by_family) >= 2:
                independent_groups = {
                    selection[family]["independence_group"] for family in available_by_family
                }
                if len(independent_groups) >= 2:
                    chosen_weights = _capped_inverse_weights(maes)
                else:
                    fallback_reason = "fewer_than_two_independent_input_groups"
            if (
                policy == "inverse_mae_cap75"
                and (scoped_codes is None or code in scoped_codes)
                and len(available_by_family) < 2
            ):
                fallback_reason = "fewer_than_two_qualified_families"

            fallback = not chosen_weights
            if fallback:
                estimate = baseline["estimate"]
                error = baseline["error"]
            else:
                estimate = sum(
                    chosen_weights[family] * available_by_family[family]["estimate_calibrated"]
                    for family in chosen_weights
                )
                error = safe_finite(estimate - baseline["official"])
                fallback_reason = ""
            if error is None:
                continue
            meta = metadata.get(code) or {}
            bucket = bucket_overrides.get(code, meta.get("bucket") or "unknown")
            family = family_overrides.get(code, meta.get("session_family") or "unknown")
            # Sidecar candidate family is more precise for alternative/mixed candidates.
            used_families = {
                available_by_family[candidate].get("session_family")
                for candidate in chosen_weights
                if available_by_family[candidate].get("session_family")
            }
            if code not in family_overrides and len(used_families) == 1:
                candidate_family = next(iter(used_families))
                # A CN quote venue is not the accounting market of a CN-listed QDII
                # proxy. Keep the fund-label-derived family so QDII T-1 and domestic T
                # cannot collapse into one bootstrap block.
                if not (bucket == "qdii" and candidate_family == "cn"):
                    family = candidate_family
            elif code not in family_overrides and len(used_families) > 1:
                family = "mixed"
            rows.append({
                "code": code,
                "date": date_s,
                "block": f"{family}|{date_s}",
                "session_family": family,
                "bucket": bucket,
                "fund_weight": weights.get(code, 0.0),
                "baseline_error": baseline["error"],
                "policy_error": error,
                "fallback": fallback,
                "fallback_reason": fallback_reason,
                "candidate_weights": {key: round(value, 6) for key, value in chosen_weights.items()},
                "candidate_variants": {
                    family: selection[family]["variant"] for family in chosen_weights
                },
                "candidate_independence_groups": {
                    family: selection[family]["independence_group"] for family in chosen_weights
                },
            })
    return rows


def _asset_weighted_rows(rows):
    """Give every fund its fixed asset weight once, independent of history length.

    A replayable fund with 30 display rows must not outweigh a larger holding that only
    has 10 display rows.  Split each fund's fixed weight equally across its rows, which is
    equivalent to taking a per-fund time mean first and then asset-weighting the funds.
    Missing ``code`` is supported only for small direct/unit callers and becomes one row-
    local pseudo fund.  Real replay rows always carry a code.
    """
    grouped = defaultdict(list)
    fund_weights = {}
    for index, row in enumerate(rows):
        weight = safe_finite(row.get("fund_weight"))
        if weight is None or weight <= 0:
            continue
        code = row.get("code")
        identity = str(code) if code not in (None, "") else f"__row_{index}"
        previous = fund_weights.get(identity)
        if previous is not None and not math.isclose(previous, weight, rel_tol=1e-12, abs_tol=1e-12):
            raise ReplayError(f"同一基金固定权重不一致:{identity}")
        fund_weights[identity] = weight
        grouped[identity].append(row)
    if grouped:
        weighted = []
        for identity, fund_rows in grouped.items():
            row_weight = fund_weights[identity] / len(fund_rows)
            weighted.extend((row, row_weight) for row in fund_rows)
        return weighted, sum(fund_weights.values())
    if not rows:
        return [], 0.0
    return [(row, 1.0) for row in rows], float(len(rows))


def _weighted_quantile(weighted, value_fn, quantile):
    pairs = sorted((value_fn(row), weight) for row, weight in weighted if weight > 0)
    total = sum(weight for _value, weight in pairs)
    if not pairs or total <= 0:
        return None
    threshold = quantile * total
    cumulative = 0.0
    for value, weight in pairs:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return pairs[-1][0]


def metric_summary(rows, *, weighting="asset"):
    if weighting == "asset":
        weighted, denominator = _asset_weighted_rows(rows)
        weighting_label = "current_fixed_asset_weight_after_per_fund_time_mean"
    elif weighting == "date_equal":
        weighted = [(row, 1.0) for row in rows]
        denominator = float(len(rows))
        weighting_label = "date_equal"
    else:
        raise ReplayError(f"未知指标权重口径:{weighting}")
    if not rows or denominator <= 0:
        return {
            "weighting": weighting_label,
            "n": 0, "blocks": 0, "baseline_mae": None, "policy_mae": None,
            "absolute_gain_pp": None, "relative_gain": None,
            "baseline_bias": None, "policy_bias": None,
            "baseline_p90": None, "policy_p90": None, "policy_max": None,
            "fallback_count": 0, "fallback_ratio": None, "candidate_blocks": 0,
        }
    baseline_mae = safe_finite(
        sum(abs(row["baseline_error"]) * weight for row, weight in weighted) / denominator)
    policy_mae = safe_finite(
        sum(abs(row["policy_error"]) * weight for row, weight in weighted) / denominator)
    policy_bias = safe_finite(
        sum(row["policy_error"] * weight for row, weight in weighted) / denominator)
    baseline_bias = safe_finite(
        sum(row["baseline_error"] * weight for row, weight in weighted) / denominator)
    gain = (
        safe_finite(baseline_mae - policy_mae)
        if baseline_mae is not None and policy_mae is not None else None
    )
    relative_gain = (
        safe_finite(gain / baseline_mae)
        if gain is not None and baseline_mae is not None and baseline_mae > 0 else None
    )
    fallback_count = sum(1 for row in rows if row["fallback"])
    return {
        "weighting": weighting_label,
        "n": len(rows),
        "blocks": len({row["block"] for row in rows}),
        "candidate_blocks": len({row["block"] for row in rows if not row["fallback"]}),
        "baseline_mae": round(baseline_mae, 6) if baseline_mae is not None else None,
        "policy_mae": round(policy_mae, 6) if policy_mae is not None else None,
        "absolute_gain_pp": round(gain, 6) if gain is not None else None,
        "relative_gain": round(relative_gain, 6) if relative_gain is not None else None,
        "baseline_bias": round(baseline_bias, 6) if baseline_bias is not None else None,
        "policy_bias": round(policy_bias, 6) if policy_bias is not None else None,
        "baseline_p90": round(_weighted_quantile(
            weighted, lambda row: abs(row["baseline_error"]), 0.9,
        ), 6),
        "policy_p90": round(_weighted_quantile(
            weighted, lambda row: abs(row["policy_error"]), 0.9,
        ), 6),
        "policy_max": round(max(abs(row["policy_error"]) for row in rows), 6),
        "fallback_count": fallback_count,
        "fallback_ratio": round(fallback_count / len(rows), 6),
    }


def temporal_half_stability(rows, *, weighting="asset"):
    """Split chronological time blocks; neither half may have negative MAE gain."""
    candidate_rows = [row for row in rows if not row.get("fallback")]
    if not candidate_rows:
        return {
            "evaluation_blocks": 0,
            "first_half": metric_summary([], weighting=weighting),
            "second_half": metric_summary([], weighting=weighting),
            "both_nonnegative": False,
        }
    first_candidate_date = min(row["date"] for row in candidate_rows)
    evaluation_rows = [row for row in rows if row.get("date", "") >= first_candidate_date]
    blocks = sorted(
        {row["block"] for row in evaluation_rows},
        key=lambda block: min(
            (row["date"], row["block"])
            for row in evaluation_rows if row["block"] == block
        ),
    )
    split = (len(blocks) + 1) // 2
    first_blocks = set(blocks[:split])
    second_blocks = set(blocks[split:])
    first = metric_summary(
        [row for row in evaluation_rows if row["block"] in first_blocks],
        weighting=weighting,
    )
    second = metric_summary(
        [row for row in evaluation_rows if row["block"] in second_blocks],
        weighting=weighting,
    )
    gains = (first.get("absolute_gain_pp"), second.get("absolute_gain_pp"))
    return {
        "evaluation_blocks": len(blocks),
        "first_half": first,
        "second_half": second,
        "both_nonnegative": all(value is not None and value >= 0 for value in gains),
    }


def bootstrap_gain_ci(
    rows,
    *,
    iterations=BOOTSTRAP_ITERATIONS,
    seed=1930,
    weighting="asset",
):
    by_block = defaultdict(list)
    for row in rows:
        by_block[row["block"]].append(row)
    blocks = sorted(by_block)
    if len(blocks) < 2 or iterations <= 0:
        return {"iterations": 0, "relative_gain_ci95": None, "absolute_gain_pp_ci95": None}
    rng = random.Random(seed)
    relative = []
    absolute = []
    for _ in range(iterations):
        sampled = [rng.choice(blocks) for _ in blocks]
        draw = [row for block in sampled for row in by_block[block]]
        metrics = metric_summary(draw, weighting=weighting)
        if metrics["relative_gain"] is not None:
            relative.append(metrics["relative_gain"])
            absolute.append(metrics["absolute_gain_pp"])

    def ci(values):
        if not values:
            return None
        values.sort()
        low = values[int(0.025 * (len(values) - 1))]
        high = values[int(0.975 * (len(values) - 1))]
        return [round(low, 6), round(high, 6)]

    return {
        "iterations": len(relative),
        "relative_gain_ci95": ci(relative),
        "absolute_gain_pp_ci95": ci(absolute),
    }


def _time_block_atoms(rows):
    """按 (session_family, date) 原子分组；返回 {family: [(date, rows), ...] 按日期升序}。"""
    by_atom = defaultdict(list)
    for row in rows:
        by_atom[row["block"]].append(row)
    families = defaultdict(list)
    for block, atom_rows in by_atom.items():
        family_part, _sep, date_part = str(block).partition("|")
        family = atom_rows[0].get("session_family") or family_part
        date_s = atom_rows[0].get("date") or date_part
        families[family].append((date_s, block, atom_rows))
    return {
        family: [(date_s, atom_rows) for date_s, _block, atom_rows in sorted(atoms, key=lambda a: (a[0], a[1]))]
        for family, atoms in sorted(families.items())
    }


def bootstrap_gain_ci_time_block(
    rows,
    *,
    block_length,
    iterations=BOOTSTRAP_ITERATIONS,
    seed=None,
    weighting="asset",
):
    """审计用的按日期循环块 bootstrap（只作并列描述，不进 decision）。

    原子仍是 ``(session_family, date)``（与 bootstrap_gain_ci 同一簇，同日跨基金相关留在簇内）；
    区别在于每个 family 内按日期顺序做 circular 块重抽（块长 L，首尾相接），保留相邻交易日
    的相关，family 之间各自独立重抽、原子数不变。块长 > 该 family 日数时退化为整段循环平移。
    种子缺省 ``TIME_BLOCK_SEED_BASE + L``，只用独立 ``random.Random``，不影响判定用 CI 的流。
    """
    if not isinstance(block_length, int) or isinstance(block_length, bool) or block_length < 1:
        raise ReplayError(f"时间块长度非法:{block_length!r}")
    families = _time_block_atoms(rows)
    total_atoms = sum(len(atoms) for atoms in families.values())
    empty = {"iterations": 0, "block_length": block_length, "relative_gain_ci95": None,
             "absolute_gain_pp_ci95": None,
             "family_atoms": {family: len(atoms) for family, atoms in families.items()}}
    if total_atoms < 2 or iterations <= 0:
        return empty
    rng = random.Random(TIME_BLOCK_SEED_BASE + block_length if seed is None else seed)  # nosec B311
    relative, absolute = [], []
    for _ in range(iterations):
        draw = []
        for atoms in families.values():
            count = len(atoms)
            length = min(block_length, count)
            picked = []
            while len(picked) < count:
                start = rng.randrange(count)
                picked.extend((start + offset) % count for offset in range(length))
            for index in picked[:count]:
                draw.extend(atoms[index][1])
        metrics = metric_summary(draw, weighting=weighting)
        if metrics["relative_gain"] is not None:
            relative.append(metrics["relative_gain"])
            absolute.append(metrics["absolute_gain_pp"])

    def ci(values):
        if not values:
            return None
        values.sort()
        low = values[int(0.025 * (len(values) - 1))]
        high = values[int(0.975 * (len(values) - 1))]
        return [round(low, 6), round(high, 6)]

    return {**empty, "iterations": len(relative),
            "relative_gain_ci95": ci(relative), "absolute_gain_pp_ci95": ci(absolute)}


def time_block_bootstrap_report(rows, *, block_lengths=TIME_BLOCK_LENGTHS, iterations=BOOTSTRAP_ITERATIONS):
    """多个块长并列输出，不挑最优；明确标注只作审计。"""
    return {
        "audit_only": True,
        "atom": "(session_family, target_nav_date)",
        "resample": "circular_block_within_family_by_date",
        "note": "只作审计并列：decision / canary 门槛 / --summary-json 仍只看 bootstrap_gain_ci；"
                "块长待 40 个以上交易日证据再拍板，不据此否决或放行",
        "by_block_length": {
            str(length): bootstrap_gain_ci_time_block(rows, block_length=length, iterations=iterations)
            for length in block_lengths
        },
    }


def _gain_series_stats(series):
    values = [value for _date, value in series]
    n = len(values)
    serial = {
        "n": n,
        "first_date": series[0][0] if series else None,
        "last_date": series[-1][0] if series else None,
        "mean_gain_pp": round(statistics.fmean(values), 6) if values else None,
        "lag1_autocorr": stat_inference.lag1_autocorr(values),
        "paired_t_one_sided": stat_inference.paired_t_one_sided(values),
        "hac_t_one_sided": stat_inference.hac_t_one_sided(values) if n >= SERIAL_STATS_MIN_N else None,
    }
    if serial["hac_t_one_sided"] is None:
        serial["hac_reason"] = (
            f"n<{SERIAL_STATS_MIN_N}" if n < SERIAL_STATS_MIN_N else "constant_or_nonfinite_gain"
        )
    return serial


def daily_gain_serial_stats(rows):
    """审计用：逐 (family, date) 原子聚合 gain 后看日序列的自相关与单侧 t（不进 decision）。

    原子 gain = 原子内各行 ``|baseline_error| − |policy_error|`` 的等权均值（正 = 策略更准）。
    ``families`` 为各 family 内的日序列；``pooled_by_date`` 把同日各 family 原子再等权平均，
    对应「跨基金逐日聚合」口径。配对 t 假设日序列不相关；HAC 仅 n≥20 时出值。
    """
    families = _time_block_atoms(rows)
    per_family = {}
    pooled = defaultdict(list)
    for family, atoms in families.items():
        series = []
        for date_s, atom_rows in atoms:
            gains = [
                abs(row["baseline_error"]) - abs(row["policy_error"])
                for row in atom_rows
            ]
            gain = safe_finite(statistics.fmean(gains)) if gains else None
            if gain is None:
                continue
            series.append((date_s, gain))
            pooled[date_s].append(gain)
        per_family[family] = _gain_series_stats(series)
    pooled_series = [(date_s, statistics.fmean(values)) for date_s, values in sorted(pooled.items())]
    return {
        "audit_only": True,
        "atom": "(session_family, target_nav_date)",
        "gain": "abs(baseline_error) - abs(policy_error), equal-weight within atom",
        "h1": "policy_more_accurate",
        "families": per_family,
        "pooled_by_date": _gain_series_stats(pooled_series),
    }


def candidate_correlations(candidates):
    output = {}
    for code, tables in candidates.items():
        names = sorted(tables)
        per_code = {}
        for index, left in enumerate(names):
            for right in names[index + 1:]:
                common = sorted(set(tables[left]) & set(tables[right]))
                pairs = [(tables[left][d]["error"], tables[right][d]["error"]) for d in common]
                corr = None
                if len(pairs) >= 3:
                    xs = [pair[0] for pair in pairs]
                    ys = [pair[1] for pair in pairs]
                    try:
                        if statistics.pstdev(xs) > 1e-12 and statistics.pstdev(ys) > 1e-12:
                            corr = safe_finite(statistics.correlation(xs, ys))
                    except (OverflowError, statistics.StatisticsError):
                        corr = None
                per_code[f"{left}~{right}"] = {
                    "n": len(pairs),
                    "pearson_r": round(corr, 6) if corr is not None else None,
                }
        if per_code:
            output[code] = per_code
    return output


def _oracle_rows(
    baselines,
    predictions,
    metadata,
    weights,
    bucket_overrides=None,
    family_overrides=None,
    candidate_scope_codes=None,
):
    rows = []
    bucket_overrides = bucket_overrides or {}
    family_overrides = family_overrides or {}
    scoped_codes = None if candidate_scope_codes is None else set(candidate_scope_codes)
    for code, baseline_by_date in baselines.items():
        tables = predictions.get(code) or {}
        for date_s, baseline in baseline_by_date.items():
            available = [
                table[date_s]
                for table in tables.values()
                if date_s in table
                and abs(table[date_s]["official"] - baseline["official"]) <= 1e-6
            ] if scoped_codes is None or code in scoped_codes else []
            if available:
                best = min(available, key=lambda row: abs(row["error_calibrated"]))
                error = best["error_calibrated"]
                fallback = False
            else:
                error = baseline["error"]
                fallback = True
            meta = metadata.get(code) or {}
            family = family_overrides.get(code, meta.get("session_family") or "unknown")
            rows.append({
                "code": code,
                "date": date_s,
                "block": f"{family}|{date_s}",
                "session_family": family,
                "bucket": bucket_overrides.get(code, meta.get("bucket") or "unknown"),
                "fund_weight": weights.get(code, 0.0),
                "baseline_error": baseline["error"],
                "policy_error": error,
                "fallback": fallback,
                "candidate_weights": {},
            })
    return rows


def oracle_summary(
    baselines,
    predictions,
    metadata,
    weights,
    bucket_overrides=None,
    family_overrides=None,
    candidate_scope_codes=None,
):
    """Hindsight upper bound with the same aggregate and bucket metrics as policies."""
    rows = _oracle_rows(
        baselines,
        predictions,
        metadata,
        weights,
        bucket_overrides=bucket_overrides,
        family_overrides=family_overrides,
        candidate_scope_codes=candidate_scope_codes,
    )
    summary = metric_summary(rows)
    summary["buckets"] = {
        bucket: metric_summary([row for row in rows if row["bucket"] == bucket])
        for bucket in ("domestic", "qdii", "bond_fof")
    }
    return summary


def _portfolio_scope(data_dir, *, user=None):
    """Resolve exactly one portfolio without ever merging users.

    A single user is auto-selected for the common self-hosted case.  Multi-user
    instances must pass ``--user`` so weights, names and market overrides all
    come from the same owner.  The lookup enumerates existing directories rather
    than interpolating user input into a path, preventing traversal.
    """
    user_paths = sorted((data_dir / "users").glob("*/funds.json"))
    if user is not None:
        requested = str(user).strip()
        matches = [path for path in user_paths if path.parent.name == requested]
        if len(matches) != 1:
            raise ReplayError(f"找不到唯一用户持仓:{requested!r}")
        return matches, {
            "mode": "user",
            "user": requested,
            "selection": "explicit",
        }
    if len(user_paths) > 1:
        users = ", ".join(path.parent.name for path in user_paths)
        raise ReplayError(f"检测到多个用户({users})，须用 --user 明确回放范围")
    if len(user_paths) == 1:
        return user_paths, {
            "mode": "user",
            "user": user_paths[0].parent.name,
            "selection": "single_user_auto",
        }
    legacy = data_dir / "funds.json"
    if legacy.exists():
        return [legacy], {
            "mode": "legacy",
            "user": None,
            "selection": "legacy_single_portfolio",
        }
    return [], {
        "mode": "none",
        "user": None,
        "selection": "no_portfolio_snapshot",
    }


def _load_portfolio_rows(portfolio_paths):
    'Load the selected portfolio once and canonicalise its on-disk envelope.。'
    if not portfolio_paths:
        return (), "none"
    if len(portfolio_paths) != 1:
        raise ReplayError(f"组合范围应恰有一个持仓文件，实际 {len(portfolio_paths)} 个")
    path = portfolio_paths[0]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReplayError(f"组合快照不可读/损坏:{path}: {exc}") from exc
    if isinstance(payload, list):
        rows = payload
        payload_format = "legacy_list"
    elif isinstance(payload, dict):
        rows = payload.get("funds")
        if not isinstance(rows, list):
            raise ReplayError(f"组合快照 funds 字段不是 list:{path}")
        payload_format = "funds_wrapper"
    else:
        raise ReplayError(f"组合快照顶层既不是 wrapper dict 也不是 legacy list:{path}")
    invalid_rows = []
    canonical_rows = []
    for index, row in enumerate(rows):
        reason = classify_fund_row(row)
        if reason in DROP_REASONS:
            invalid_rows.append(f"{index}:{reason}")
            continue
        canonical_rows.append({**row, "code": canonical_code(row)})
    if invalid_rows:
        preview = ",".join(invalid_rows[:5])
        raise ReplayError(f"组合快照含无法定位身份的行:{path}: index={preview}")
    return tuple(canonical_rows), payload_format


def _fixed_weights(
    cache,
    codes,
    *,
    portfolio_rows,
    portfolio_payload_format,
    explicit=None,
):
    explicit = explicit or {}
    if explicit:
        positive = {}
        for code, value in explicit.items():
            value_f = safe_finite(value)
            if code in codes and value_f is not None and value_f > 0:
                positive[code] = value_f
        if not positive:
            raise ReplayError("显式权重没有覆盖任何可回放基金")
        scale = max(positive.values())
        scaled = {code: value / scale for code, value in positive.items()}
        total = sum(scaled.values())
        return {code: value / total for code, value in scaled.items()}, "explicit_fixed_at_replay_start"

    totals = defaultdict(lambda: Decimal("0"))
    missing_nav = set()
    selected = set(codes)
    for fund in portfolio_rows:
        code = fund["code"]
        raw_shares = fund.get("shares", 0)
        if raw_shares in (None, ""):
            raw_shares = 0
        try:
            shares = Decimal(str(raw_shares))
        except (DecimalException, TypeError, ValueError) as exc:
            raise ReplayError(f"组合快照 shares 非法:{code or '<empty>'}") from exc
        if not shares.is_finite() or shares < 0:
            raise ReplayError(f"组合快照 shares 须为非负有限数:{code or '<empty>'}")
        if shares == 0 or code not in selected:
            continue
        entry = cache.get(code)
        actual = entry.get("actual") if isinstance(entry, dict) else None
        raw_nav = actual.get("nav") if isinstance(actual, dict) else None
        try:
            nav = Decimal(str(raw_nav))
            market_value = shares * nav
        except (DecimalException, TypeError, ValueError):
            missing_nav.add(code or "<empty>")
            continue
        if not nav.is_finite() or nav <= 0 or not market_value.is_finite():
            missing_nav.add(code or "<empty>")
            continue
        totals[code] += market_value
    if missing_nav:
        raise ReplayError("正持仓缺有效官方净值:" + ",".join(sorted(missing_nav)))
    positive_totals = {code: value for code, value in totals.items() if value.is_finite() and value > 0}
    if positive_totals:
        scale = max(positive_totals.values())
        scaled = {code: value / scale for code, value in positive_totals.items()}
        scaled_total = sum(scaled.values(), Decimal("0"))
        return (
            {code: float(value / scaled_total) for code, value in scaled.items()},
            "current_assets_fixed_at_replay_start_not_historical",
        )
    if portfolio_payload_format != "none":
        return {}, "current_portfolio_no_positive_assets"
    equal = 1.0 / len(codes) if codes else 0.0
    return {code: equal for code in codes}, "equal_weight_fallback_no_asset_snapshot"


def _fund_labels_from_rows(portfolio_rows, codes):
    """Read names/market overrides from the same canonical rows used for weights."""
    selected = set(codes)
    labels = defaultdict(set)
    for fund in portfolio_rows:
        code = fund["code"]
        name = fund.get("name")
        if code in selected and isinstance(name, str) and name.strip():
            labels[code].add(name.strip())
        if code in selected and fund.get("market_group") == "海外":
            # Reuse the user's existing market override without importing web-layer code.
            labels[code].add("QDII")
    return {code: tuple(sorted(values)) for code, values in labels.items()}


def _parse_assignments(values, *, numeric=False):
    out = {}
    for value in values or []:
        if "=" not in value:
            raise ReplayError(f"参数须为 CODE=VALUE:{value}")
        code, raw = value.split("=", 1)
        code = code.strip()
        if not code:
            raise ReplayError(f"参数 code 为空:{value}")
        if numeric:
            parsed = safe_finite(raw)
            if parsed is None or parsed <= 0:
                raise ReplayError(f"权重须为正有限数:{value}")
            out[code] = parsed
        else:
            bucket = raw.strip().lower()
            if bucket not in {"domestic", "qdii", "bond_fof"}:
                raise ReplayError(f"未知分桶:{value}")
            out[code] = bucket
    return out


def _parse_family_assignments(values):
    out = {}
    for value in values or []:
        if "=" not in value:
            raise ReplayError(f"参数须为 CODE=VALUE:{value}")
        code, raw = value.split("=", 1)
        code = code.strip()
        family = raw.strip().lower()
        if not code:
            raise ReplayError(f"参数 code 为空:{value}")
        if family not in REPLAY_SESSION_FAMILIES:
            raise ReplayError(f"未知 session family:{value}")
        out[code] = family
    return out


def _weight_snapshot_fingerprint(weights):
    canonical = [
        [str(code), format(value, ".12g")]
        for code, value in sorted(weights.items())
        if safe_finite(value) is not None and value > 0
    ]
    return _short_fingerprint("weights-v1", canonical)


def _evidence_timestamp(row):
    if not isinstance(row, dict):
        return ""
    raw = row.get("captured_at")
    raw = raw if isinstance(raw, str) and raw.strip() else row.get("date")
    text = str(raw or "").strip()
    if len(text) == 10 and _date(text):
        return f"{_date(text)}T00:00:00Z"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        fallback = _date(row.get("date"))
        return f"{fallback}T00:00:00Z" if fallback else ""
    if parsed.tzinfo is None:
        return ""
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _active_contract_clock(predictions, scope_codes):
    """Fingerprint current evidence identities and start at the newest identity's birth."""
    scope = set(scope_codes)
    identities = []
    identity_births = []
    for code in sorted(scope):
        eligible_families = (
            ELIGIBLE_CANDIDATE_FAMILIES
            - CANDIDATE_FAMILY_EXCLUSIONS.get(code, frozenset())
        )
        for table_key, table in sorted((predictions.get(code) or {}).items()):
            usable = [
                row for _date_s, row in sorted(table.items())
                if row.get("identity_complete") is not False
                and row.get("is_backfill") is not True
                and row.get("candidate_family") in eligible_families
            ]
            if not usable:
                continue
            latest = usable[-1]
            active_state = latest.get("evidence_state")
            active_rows = [row for row in usable if row.get("evidence_state") == active_state]
            if not active_rows:
                continue
            identity = {
                "fund_code": code,
                "table_key": table_key,
                "candidate_family": latest.get("candidate_family"),
                "candidate_variant": latest.get("candidate_variant"),
                "evidence_state": active_state,
            }
            identities.append(identity)
            timestamps = [value for value in map(_evidence_timestamp, active_rows) if value]
            identity_births.append({
                **identity,
                "first_valid_forward_evidence_at": min(timestamps) if timestamps else None,
                "first_target_date": min(row["date"] for row in active_rows),
            })
    first_timestamps = [
        row["first_valid_forward_evidence_at"]
        for row in identity_births
        if row["first_valid_forward_evidence_at"]
    ]
    first_target_dates = [row["first_target_date"] for row in identity_births]
    latest_timestamp = max(first_timestamps) if first_timestamps else None
    evaluation_start = max(first_target_dates) if first_target_dates else None
    restart_triggers = [
        row for row in identity_births
        if row["first_target_date"] == evaluation_start
    ]
    return {
        "candidate_contract_fingerprint": _short_fingerprint(
            "candidate-contracts-v1", identities,
        ),
        # The policy lifecycle cannot predate its newest registered input identity.
        # Thus a parallel factor v2 (or any formula/mode/source change) starts fresh.
        "first_valid_forward_evidence_at": latest_timestamp,
        "first_valid_forward_evidence_date": (
            latest_timestamp[:10] if latest_timestamp else None
        ),
        "evaluation_start_target_date": evaluation_start,
        "lifecycle_restart_triggers": restart_triggers,
        "active_contract_count": len(identities),
    }


def _rows_in_lifecycle(rows, lifecycle):
    start_date = lifecycle.get("evaluation_start_target_date")
    if not start_date:
        return list(rows)
    return [row for row in rows if row.get("date", "") >= start_date]


def _policy_lifecycle(policy, predictions, scope_codes, weights, rows):
    clock = _active_contract_clock(predictions, scope_codes)
    scope_codes = sorted(set(scope_codes))
    canary_scope = (
        f"qdii_single:{scope_codes[0]}" if len(scope_codes) == 1
        else "qdii_research_set"
    )
    lifecycle_families = sorted({
        family
        for code in scope_codes
        for family in (
            ELIGIBLE_CANDIDATE_FAMILIES
            - CANDIDATE_FAMILY_EXCLUSIONS.get(code, frozenset())
        )
    }) or sorted(ELIGIBLE_CANDIDATE_FAMILIES)
    lifecycle = evidence_ledger.strategy_lifecycle(
        selector_policy_version=SELECTOR_POLICY_VERSIONS[policy],
        baseline_display_policy_version=_DISPLAY_POLICY_VERSION,
        canary_scope=canary_scope,
        eligible_candidate_family_set=lifecycle_families,
        candidate_contract_fingerprint=clock["candidate_contract_fingerprint"],
    )
    started_at = clock["first_valid_forward_evidence_at"]
    age_weeks = None
    if started_at:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        age_weeks = max(
            0.0,
            (datetime.now(timezone.utc) - start).total_seconds() / 604800,
        )
    lifecycle = {
        **lifecycle,
        "replay_weight_snapshot_fingerprint": _weight_snapshot_fingerprint(weights),
        "first_valid_forward_evidence_at": started_at,
        "evaluation_start_target_date": clock["evaluation_start_target_date"],
        "lifecycle_restart_triggers": clock["lifecycle_restart_triggers"],
        "age_weeks": round(age_weeks, 3) if age_weeks is not None else None,
        "active_contract_count": clock["active_contract_count"],
        "stop_max_blocks": STOP_MAX_BLOCKS,
        "stop_max_weeks": STOP_MAX_WEEKS,
    }
    lifecycle_rows = _rows_in_lifecycle(rows, lifecycle)
    lifecycle["actual_execution_blocks"] = len({
        row["block"] for row in lifecycle_rows if not row.get("fallback")
    })
    return lifecycle


def _ci_clears_gain_gate(ci):
    if not isinstance(ci, dict):
        return False
    relative = ci.get("relative_gain_ci95")
    absolute = ci.get("absolute_gain_pp_ci95")
    return bool(
        (relative and relative[0] >= TARGET_RELATIVE_GAIN)
        or (absolute and absolute[0] >= TARGET_ABSOLUTE_GAIN_PP)
    )


def _bucket_risk_guard(metrics):
    """A populated bucket may not hide bias or tail degradation behind aggregate gains."""
    if not isinstance(metrics, dict) or metrics.get("n", 0) <= 0:
        return True
    # A fallback-only bucket is unchanged by this policy.  Its pre-existing baseline bias/tail
    # is still reported, but must not veto a candidate that never executed in that bucket.
    if metrics.get("candidate_blocks", 0) <= 0:
        return True
    baseline_mae = safe_finite(metrics.get("baseline_mae"))
    policy_mae = safe_finite(metrics.get("policy_mae"))
    baseline_bias = safe_finite(metrics.get("baseline_bias"))
    policy_bias = safe_finite(metrics.get("policy_bias"))
    baseline_p90 = safe_finite(metrics.get("baseline_p90"))
    policy_p90 = safe_finite(metrics.get("policy_p90"))
    return bool(
        baseline_mae is not None
        and policy_mae is not None
        and policy_mae <= baseline_mae
        and baseline_bias is not None
        and policy_bias is not None
        and abs(policy_bias) <= BIAS_LIMIT_PP
        and abs(policy_bias) <= abs(baseline_bias) + 1e-12
        and baseline_p90 is not None
        and policy_p90 is not None
        and policy_p90 <= baseline_p90 * (1 + P90_MAX_DEGRADATION)
    )


def _metric_gate_status(metrics, ci, stability):
    baseline_bias = safe_finite(metrics.get("baseline_bias")) if isinstance(metrics, dict) else None
    policy_bias = safe_finite(metrics.get("policy_bias")) if isinstance(metrics, dict) else None
    baseline_p90 = safe_finite(metrics.get("baseline_p90")) if isinstance(metrics, dict) else None
    policy_p90 = safe_finite(metrics.get("policy_p90")) if isinstance(metrics, dict) else None
    relative_gain = safe_finite(metrics.get("relative_gain")) if isinstance(metrics, dict) else None
    absolute_gain = safe_finite(metrics.get("absolute_gain_pp")) if isinstance(metrics, dict) else None
    return {
        "candidate_blocks": (metrics or {}).get("candidate_blocks", 0),
        "point_gain": bool(
            (relative_gain is not None and relative_gain >= TARGET_RELATIVE_GAIN)
            or (absolute_gain is not None and absolute_gain >= TARGET_ABSOLUTE_GAIN_PP)
        ),
        "ci_gain": _ci_clears_gain_gate(ci),
        "bias_absolute": policy_bias is not None and abs(policy_bias) <= BIAS_LIMIT_PP,
        "bias_not_worse_than_baseline": bool(
            baseline_bias is not None and policy_bias is not None
            and abs(policy_bias) <= abs(baseline_bias) + 1e-12
        ),
        "p90": bool(
            baseline_p90 is not None and policy_p90 is not None
            and policy_p90 <= baseline_p90 * (1 + P90_MAX_DEGRADATION)
        ),
        "both_halves_nonnegative": bool(
            isinstance(stability, dict) and stability.get("both_nonnegative") is True
        ),
    }


def decision(
    summary,
    ci,
    bucket_summaries,
    *,
    bucket_bootstraps=None,
    stability=None,
    bucket_stabilities=None,
    lifecycle_age_weeks=None,
    require_qdii=True,
    single_fund_gate=None,
):
    # baseline-only fallback days remain in MAE (real policy would execute them), but they
    # cannot satisfy the 20/40 evidence clock: only blocks where a candidate actually ran count.
    blocks = summary.get("candidate_blocks", 0)
    time_stop = lifecycle_age_weeks is not None and lifecycle_age_weeks >= STOP_MAX_WEEKS
    gates = _metric_gate_status(summary, ci, stability)
    gates["evidence_blocks"] = blocks >= OBSERVE_MIN_BLOCKS
    bucket_summaries = bucket_summaries if isinstance(bucket_summaries, dict) else {}
    bucket_contract = set(bucket_summaries).issubset(SUMMARY_BUCKETS)
    bucket_bootstraps = bucket_bootstraps if isinstance(bucket_bootstraps, dict) else {}
    bucket_stabilities = bucket_stabilities if isinstance(bucket_stabilities, dict) else {}
    qdii = bucket_summaries.get("qdii")
    qdii_ci = bucket_bootstraps.get("qdii")
    qdii_gates = _metric_gate_status(
        qdii or {}, qdii_ci, bucket_stabilities.get("qdii"),
    )
    qdii_gates["evidence_blocks"] = bool(
        (not require_qdii)
        or (qdii and qdii.get("candidate_blocks", 0) >= OBSERVE_MIN_BLOCKS)
    )
    other_bucket_gates = {
        bucket: _bucket_risk_guard(bucket_summaries.get(bucket))
        for bucket in SUMMARY_BUCKETS
        if bucket != "qdii"
    }
    fund_ok = single_fund_gate is not False
    gate_report = {
        **gates,
        "bucket_contract": bucket_contract,
        "qdii": qdii_gates,
        "other_buckets": other_bucket_gates,
        "single_fund": fund_ok,
        "stop_conditions": {
            "max_blocks_reached": blocks >= STOP_MAX_BLOCKS,
            "max_weeks_reached": time_stop,
        },
    }
    if blocks < OBSERVE_MIN_BLOCKS:
        if time_stop:
            return {
                "state": "stop_insufficient_value",
                "reason": "旁路已满 12 周但有效候选 block 仍不足 20，按预注册止损收口",
                "gates": gate_report,
            }
        return {
            "state": "observe",
            "reason": f"有效候选 block {blocks}/{OBSERVE_MIN_BLOCKS}",
            "gates": gate_report,
        }


    qdii_ok = (not require_qdii) or bool(
        qdii and qdii.get("candidate_blocks", 0) >= OBSERVE_MIN_BLOCKS
        and all(value for key, value in qdii_gates.items() if key != "candidate_blocks")
    )
    other_buckets_ok = bucket_contract and all(other_bucket_gates.values())
    ci_relative = ci.get("relative_gain_ci95") if isinstance(ci, dict) else None
    ci_absolute = ci.get("absolute_gain_pp_ci95") if isinstance(ci, dict) else None
    # Pre-registered three-state rule: only an interval whose lower bound clears an
    # acceptance threshold may advance. Merely being above zero is not enough; an
    # interval crossing 8% / 0.03pp remains observation evidence until the 40-block or
    # 12-week stop. The two gain gates remain alternatives, matching the point estimate.
    required_overall_gates = all(
        value for key, value in gates.items() if key != "candidate_blocks"
    )
    if (
        required_overall_gates
        and qdii_ok
        and other_buckets_ok
        and fund_ok
    ):
        return {
            "state": "canary_candidate",
            "reason": "组合、QDII 与单基金（如适用）的 MAE/CI、bias、P90、前后半窗门禁均通过；仍需独立 Review 与人工拍板",
            "gates": gate_report,
        }
    maxed = blocks >= STOP_MAX_BLOCKS or time_stop
    if maxed:
        return {
            "state": "stop_insufficient_value",
            "reason": "达到 40 个独立市场 block 或 12 周止损，证据仍未同时过线",
            "gates": gate_report,
        }
    ci_cannot_reach_gate = bool(
        ci_relative
        and ci_absolute
        and ci_relative[1] < TARGET_RELATIVE_GAIN
        and ci_absolute[1] < TARGET_ABSOLUTE_GAIN_PP
    )
    if ci_cannot_reach_gate:
        return {
            "state": "stop_clear_failure",
            "reason": "95% CI 上界同时低于 8% 与 0.03pp 验收门槛，改善不足以支付复杂度",
            "gates": gate_report,
        }
    return {
        "state": "observe",
        "reason": "区间/守门尚未同时过线，继续旁路但不超过既定止损",
        "gates": gate_report,
    }


def _soft_weight_research_decision(policy_reports):
    """Expose one unambiguous terminal state for the soft-weight research track."""
    primary_report = policy_reports.get(PRIMARY_SOFT_WEIGHT_POLICY)
    primary_decision = (
        primary_report.get("decision") if isinstance(primary_report, dict) else None
    )
    if (
        not isinstance(primary_decision, dict)
        or not isinstance(primary_decision.get("state"), str)
        or not isinstance(primary_decision.get("reason"), str)
    ):
        raise ReplayError(
            f"主研究策略 {PRIMARY_SOFT_WEIGHT_POLICY} 缺少合法 decision"
        )
    control_policies = [
        policy
        for policy in POLICIES
        if not POLICY_EVALUATION_ROLES[policy][
            "drives_soft_weight_research_decision"
        ]
    ]
    return {
        "scope": "soft_weight_research",
        "primary_policy": PRIMARY_SOFT_WEIGHT_POLICY,
        "decision_source": f"policies.{PRIMARY_SOFT_WEIGHT_POLICY}.decision",
        "state": primary_decision["state"],
        "reason": primary_decision["reason"],
        "control_policies": control_policies,
        "control_states": {
            policy: (policy_reports.get(policy) or {}).get("decision", {}).get("state")
            for policy in control_policies
        },
        "control_decisions_are_terminal": False,
    }


def _bounded_version(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > 96 or any(not char.isprintable() for char in value):
        return ""
    return value


def _resolve_code_version():

    env_version = _bounded_version(os.environ.get("FC_VERSION", ""))
    if env_version:
        return env_version
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return _bounded_version(result.stdout) if result.returncode == 0 else "unknown"


def _summary_metric(metrics, bootstrap):
    metrics = metrics if isinstance(metrics, dict) else {}
    bootstrap = bootstrap if isinstance(bootstrap, dict) else {}
    return {
        "sample_n": metrics.get("n", 0),
        "blocks": metrics.get("blocks", 0),
        "candidate_blocks": metrics.get("candidate_blocks", 0),
        "baseline_mae": metrics.get("baseline_mae"),
        "candidate_mae": metrics.get("policy_mae"),
        "absolute_gain_pp": metrics.get("absolute_gain_pp"),
        "relative_gain": metrics.get("relative_gain"),
        "baseline_bias": metrics.get("baseline_bias"),
        "candidate_bias": metrics.get("policy_bias"),
        "baseline_p90": metrics.get("baseline_p90"),
        "candidate_p90": metrics.get("policy_p90"),
        "fallback_count": metrics.get("fallback_count", 0),
        "fallback_rate": metrics.get("fallback_ratio"),
        "relative_gain_ci95": bootstrap.get("relative_gain_ci95"),
        "absolute_gain_pp_ci95": bootstrap.get("absolute_gain_pp_ci95"),
    }


def _summary_decision_state(value):
    return value if value in SUMMARY_DECISION_STATES else "unknown"


def _summary_weighting_mode(value):
    return value if value in SUMMARY_WEIGHTING_MODES else "unknown"


def _summary_gate(decision):
    decision = decision if isinstance(decision, dict) else {}
    gates = decision.get("gates") if isinstance(decision.get("gates"), dict) else {}
    bool_fields = (
        "evidence_blocks", "point_gain", "ci_gain", "bias_absolute",
        "bias_not_worse_than_baseline", "p90", "both_halves_nonnegative",
    )
    overall = {field: gates.get(field) is True for field in bool_fields}
    qdii_raw = gates.get("qdii") if isinstance(gates.get("qdii"), dict) else {}
    qdii = {field: qdii_raw.get(field) is True for field in bool_fields}
    other_raw = (
        gates.get("other_buckets") if isinstance(gates.get("other_buckets"), dict) else {}
    )
    other_buckets = {
        bucket: other_raw.get(bucket) is True
        for bucket in SUMMARY_BUCKETS
        if bucket != "qdii"
    }
    stop_raw = (
        gates.get("stop_conditions") if isinstance(gates.get("stop_conditions"), dict) else {}
    )
    stop_conditions = {
        "max_blocks_reached": stop_raw.get("max_blocks_reached") is True,
        "max_weeks_reached": stop_raw.get("max_weeks_reached") is True,
    }
    bucket_contract = gates.get("bucket_contract") is True
    single_fund = gates.get("single_fund") is True
    failed = [f"overall.{field}" for field, passed in overall.items() if not passed]
    failed.extend(f"qdii.{field}" for field, passed in qdii.items() if not passed)
    failed.extend(
        f"{bucket}.risk_guard"
        for bucket, passed in other_buckets.items()
        if not passed
    )
    if not bucket_contract:
        failed.append("bucket_contract")
    if not single_fund:
        failed.append("single_fund")
    return {
        "state": _summary_decision_state(decision.get("state")),
        "checks": {
            "overall": overall,
            "qdii": qdii,
            "other_buckets": other_buckets,
            "bucket_contract": bucket_contract,
            "single_fund": single_fund,
            "stop_conditions": stop_conditions,
        },
        "failed_checks": failed,
    }


def _summary_lifecycle(lifecycle):
    lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
    return {
        "selector_policy_version": lifecycle.get("selector_policy_version"),
        "baseline_display_policy_version": lifecycle.get("baseline_display_policy_version"),
        "first_valid_forward_evidence_at": lifecycle.get("first_valid_forward_evidence_at"),
        "evaluation_start_target_date": lifecycle.get("evaluation_start_target_date"),
        "age_weeks": lifecycle.get("age_weeks"),
        "actual_execution_blocks": lifecycle.get("actual_execution_blocks", 0),
        "active_contract_count": lifecycle.get("active_contract_count", 0),
        "stop_max_blocks": lifecycle.get("stop_max_blocks", STOP_MAX_BLOCKS),
        "stop_max_weeks": lifecycle.get("stop_max_weeks", STOP_MAX_WEEKS),
    }


def _summary_single_fund_states(policy_report):
    states = {state: 0 for state in SUMMARY_DECISION_STATES}
    eligible_trials = 0
    passed = 0
    funds = policy_report.get("funds") if isinstance(policy_report, dict) else {}
    for report in funds.values() if isinstance(funds, dict) else ():
        if not isinstance(report, dict) or report.get("scope") != "qdii_single_fund":
            continue
        eligible_trials += 1
        decision = report.get("decision") if isinstance(report.get("decision"), dict) else {}
        state = _summary_decision_state(decision.get("state"))
        states[state] += 1
        if state == "canary_candidate":
            passed += 1
    return {
        "eligible_trials": eligible_trials,
        "passed": passed,
        "state_counts": states,
    }


def _summary_candidate_coverage(candidates, baselines):
    baseline_keys = {
        (code, date_s)
        for code, rows in baselines.items()
        for date_s in rows
    }
    family_keys = {label: set() for label in SUMMARY_CANDIDATE_FAMILIES}
    latest = {label: None for label in SUMMARY_CANDIDATE_FAMILIES}
    family_to_label = {
        family: label for label, family in SUMMARY_CANDIDATE_FAMILIES.items()
    }
    for code, tables in candidates.items():
        for rows in tables.values():
            for date_s, row in rows.items():
                label = family_to_label.get(row.get("candidate_family"))
                if label is None:
                    continue
                family_keys[label].add((code, date_s))
                if latest[label] is None or date_s > latest[label]:
                    latest[label] = date_s
    coverage = {}
    for label in SUMMARY_CANDIDATE_FAMILIES:
        common = family_keys[label] & baseline_keys
        coverage[label] = {
            "fund_date_rows": len(family_keys[label]),
            "display_common_rows": len(common),
            "display_coverage_rate": (
                round(len(common) / len(baseline_keys), 6) if baseline_keys else None
            ),
        }
    display_dates = [date_s for _code, date_s in baseline_keys]
    return coverage, {
        "display": max(display_dates) if display_dates else None,
        **latest,
    }


def _summary_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _summary_pipeline_health(candidate_meta, ledger_store):
    candidate_meta = candidate_meta if isinstance(candidate_meta, dict) else {}
    ledger_store = ledger_store if isinstance(ledger_store, dict) else {}
    ledger_counter_fields = (
        "hybrid_rows_excluded_as_derived",
        "ledger_rows_excluded_by_explicit_gate",
        "ledger_rows_excluded_by_incomplete_identity",
        "ledger_backfill_rows_excluded",
        "ledger_overlap_rows",
        "ledger_overlap_session_family_enriched",
        "ledger_overlap_family_conflicts",
        "ledger_overlap_evidence_state_mismatches",
        "ledger_rows_excluded_by_target_identity_mismatch",
    )
    def count(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    ledger_counts = {field: count(candidate_meta.get(field)) for field in ledger_counter_fields}
    holding_fields = (
        "rows_seen", "accepted", "excluded_formula_version",
        "excluded_missing_basket_nav_date", "excluded_basket_nav_date_mismatch",
        "grandfathered_missing_fingerprint",
    )
    holding_raw = candidate_meta.get("holding_runtime_rows")
    holding_raw = holding_raw if isinstance(holding_raw, dict) else {}
    holding = {field: count(holding_raw.get(field)) for field in holding_fields}

    raw_producer = ledger_store.get("producer_diagnostics")
    producer_available = isinstance(raw_producer, dict)
    raw_producer = raw_producer if producer_available else {}
    discard_reasons = raw_producer.get("discard_reasons")
    discard_reasons = discard_reasons if isinstance(discard_reasons, dict) else {}
    hard_discard_reasons = evidence_ledger.producer_hard_discard_counts(raw_producer)
    producer = {
        "available": producer_available,
        "observed_at": _summary_timestamp(raw_producer.get("observed_at")),
        "attempted": count(raw_producer.get("attempted")),
        "accepted": count(raw_producer.get("accepted")),
        "discarded": count(raw_producer.get("discarded")),
        "discard_reasons": {
            reason: count
            for reason, count in sorted(discard_reasons.items(), key=lambda item: str(item[0]))
            if reason in evidence_ledger.PRODUCER_DISCARD_REASONS
            and isinstance(count, int) and not isinstance(count, bool) and count > 0
        },
        "reason_counts_non_exclusive": True,
        "hard_discard_reasons": hard_discard_reasons,
    }
    hard_failures = (
        int(bool(hard_discard_reasons))
        + ledger_counts["ledger_rows_excluded_by_incomplete_identity"]
        + ledger_counts["ledger_overlap_family_conflicts"]
        + ledger_counts["ledger_overlap_evidence_state_mismatches"]
        + ledger_counts["ledger_rows_excluded_by_target_identity_mismatch"]
        + holding["excluded_formula_version"]
        + holding["excluded_missing_basket_nav_date"]
        + holding["excluded_basket_nav_date_mismatch"]
    )
    status = (
        "degraded" if hard_failures
        else "guarded" if producer_available and producer["discarded"]
        else "ok" if producer_available
        else "unknown"
    )
    schema = ledger_store.get("_schema_version")
    return {
        "status": status,
        "ledger_schema_version": schema if isinstance(schema, int) else None,
        "producer": producer,
        "ledger_evidence": ledger_counts,
        "holding_runtime": holding,
    }


def _build_summary_report(
    *,
    generated_at,
    code_version,
    display_coverage,
    replayable_weight_rate,
    weighting_mode,
    candidates,
    baselines,
    candidate_meta,
    ledger_store,
    policy_reports,
    research_decision,
):
    candidate_coverage, latest_dates = _summary_candidate_coverage(candidates, baselines)
    policies = {}
    for policy in POLICIES:
        report = policy_reports.get(policy) if isinstance(policy_reports, dict) else {}
        report = report if isinstance(report, dict) else {}
        bucket_metrics = report.get("buckets") if isinstance(report.get("buckets"), dict) else {}
        bucket_bootstrap = (
            report.get("bucket_bootstrap")
            if isinstance(report.get("bucket_bootstrap"), dict) else {}
        )
        lifecycle = _summary_lifecycle(report.get("lifecycle"))
        policies[policy] = {
            "metrics": {
                "overall": _summary_metric(report.get("summary"), report.get("bootstrap")),
                "buckets": {
                    bucket: _summary_metric(
                        bucket_metrics.get(bucket), bucket_bootstrap.get(bucket),
                    )
                    for bucket in SUMMARY_BUCKETS
                },
            },
            "lifecycle": lifecycle,
            "checkpoints": {
                str(checkpoint): lifecycle["actual_execution_blocks"] >= checkpoint
                for checkpoint in (5, 10, 20)
            },
            "gate": _summary_gate(report.get("decision")),
            "single_fund_gates": _summary_single_fund_states(report),
        }

    coverage = display_coverage if isinstance(display_coverage, dict) else {}
    research_decision = research_decision if isinstance(research_decision, dict) else {}
    return {
        "schema": {
            "summary": SUMMARY_SCHEMA_VERSION,
            "evidence_ledger": evidence_ledger.SCHEMA_VERSION,
        },
        "generated_at": generated_at,
        "versions": {
            "code": _bounded_version(code_version) or "unknown",
            "display_policy": _DISPLAY_POLICY_VERSION,
            "selector_policies": {
                policy: SELECTOR_POLICY_VERSIONS[policy] for policy in POLICIES
            },
        },
        "coverage": {
            "display": {
                "paired_rows": coverage.get("paired_rows", 0),
                "all_version_rows": coverage.get("display_rows_all_versions", 0),
                "current_version_rows": coverage.get("display_rows_current_version", 0),
                "coverage_rate": coverage.get("display_coverage_ratio"),
            },
            "replayable_weight_rate": replayable_weight_rate,
            "weighting_mode": _summary_weighting_mode(weighting_mode),
            "candidate_families": candidate_coverage,
        },
        "latest_evidence_dates": latest_dates,
        "policies": policies,
        "research_gate": {
            "primary_policy": PRIMARY_SOFT_WEIGHT_POLICY,
            "state": _summary_decision_state(research_decision.get("state")),
            "failed_checks": policies[PRIMARY_SOFT_WEIGHT_POLICY]["gate"]["failed_checks"],
        },
        "pipeline_health": _summary_pipeline_health(candidate_meta, ledger_store),
    }


def _bound_to_data_dir(func):
    """官方市场证据跟着调用方给的 ``data_dir`` 走(没给就用进程默认目录)。延迟导入:本脚本 import 时不载入运行时配置。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        from core.valuation import market_facts
        with market_facts.use_data_dir(kwargs.get("data_dir")):
            return func(*args, **kwargs)
    return wrapper


@_bound_to_data_dir
def build_report(
    cache,
    ledger_store,
    factor_store,
    *,
    funds=None,
    explicit_weights=None,
    bucket_overrides=None,
    family_overrides=None,
    data_dir=None,
    user=None,
    bootstrap_iterations=BOOTSTRAP_ITERATIONS,
    summary_only=False,
    code_version=None,
    time_block_lengths=TIME_BLOCK_LENGTHS,
):
    family_overrides = family_overrides or {}
    invalid_families = {
        code: family
        for code, family in family_overrides.items()
        if family not in REPLAY_SESSION_FAMILIES
    }
    if invalid_families:
        raise ReplayError(f"未知 session family 覆盖:{invalid_families}")
    initial_baselines, _, _ = extract_baselines(cache, funds=funds)
    initial_codes = sorted(code for code, rows in initial_baselines.items() if rows)
    resolved_data_dir = data_dir or ROOT / "data"
    requested = None if funds is None else set(funds)
    scope_candidates = sorted(
        code
        for code in cache
        if isinstance(code, str) and (requested is None or code in requested)
    )
    portfolio_paths, portfolio_scope = _portfolio_scope(resolved_data_dir, user=user)
    portfolio_rows, portfolio_payload_format = _load_portfolio_rows(portfolio_paths)
    portfolio_codes = {row["code"].strip() for row in portfolio_rows}
    if requested is None:
        # A positive current holding missing from runtime cache cannot simply disappear and
        # make the remaining assets renormalise upward. Include portfolio identities in the
        # scope so _fixed_weights can reject the missing official NAV fail-closed.
        scope_candidates = sorted(set(scope_candidates) | portfolio_codes)
    else:
        # Preserve an explicit --fund request even when its cache entry is missing, for the
        # same fail-closed reason. Other current holdings are intentionally outside this study.
        scope_candidates = sorted(requested)
    portfolio_scope = {
        **portfolio_scope,
        "payload_format": portfolio_payload_format,
    }
    fund_labels = _fund_labels_from_rows(portfolio_rows, scope_candidates)
    weights, weight_source = _fixed_weights(
        cache,
        scope_candidates,
        portfolio_rows=portfolio_rows,
        portfolio_payload_format=portfolio_payload_format,
        explicit=explicit_weights,
    )
    if weight_source == "equal_weight_fallback_no_asset_snapshot":
        # Without a current asset snapshot, do not promote every stale/watch-only cache key
        # into scope. Explicit --fund keeps the requested set; otherwise use only funds with
        # a current-policy display baseline and label the fallback in the report.
        fallback_codes = scope_candidates if requested is not None else initial_codes
        equal = 1.0 / len(fallback_codes) if fallback_codes else 0.0
        weights = {code: equal for code in fallback_codes}
    # Historical cache rows can survive after a position is sold. Determine the full positive
    # asset scope first so raw-only / missing-display held funds remain in coverage diagnostics.
    scope_codes = sorted(
        code for code in scope_candidates
        if (safe_finite(weights.get(code)) or 0.0) > 0
    )
    weights = {code: weights[code] for code in scope_codes}
    baselines, display_coverage, metadata = extract_baselines(
        cache,
        funds=scope_codes,
        fund_labels=fund_labels,
    )
    codes = sorted(code for code, rows in baselines.items() if rows)
    unresolved = [
        code
        for code in codes
        if family_overrides.get(code, (metadata.get(code) or {}).get("session_family")) == "unknown"
    ]
    resolved = [
        code
        for code in codes
        if family_overrides.get(code, (metadata.get(code) or {}).get("session_family")) != "unknown"
    ]
    if unresolved and resolved:
        raise ReplayError(
            "可回放组合同时含已知与未知 session family，拒绝虚增独立 block:"
            + ",".join(unresolved)
            + "；请修分类或显式传 --family CODE=cn|hk|us|qdii|mixed"
        )
    candidates, candidate_meta = extract_candidates(
        cache,
        ledger_store,
        factor_store,
        funds=codes,
        fund_labels=fund_labels,
        family_overrides=family_overrides,
    )
    predictions = forward_candidate_predictions(candidates)
    bucket_overrides = bucket_overrides or {}
    qdii_codes = [
        code for code in codes
        if bucket_overrides.get(code, (metadata.get(code) or {}).get("bucket")) == "qdii"
    ]
    collector_started = ledger_store.get("collector_started_at") if isinstance(ledger_store, dict) else None
    collector_age_weeks = None
    if isinstance(collector_started, str):
        try:
            start = datetime.fromisoformat(collector_started.replace("Z", "+00:00"))
            collector_age_weeks = max(0.0, (datetime.now(timezone.utc) - start).total_seconds() / 604800)
        except ValueError:
            collector_age_weeks = None

    policy_reports = {}
    for policy in POLICIES:
        raw_rows = replay_policy(
            baselines,
            predictions,
            metadata,
            weights,
            policy=policy,
            bucket_overrides=bucket_overrides,
            family_overrides=family_overrides,
            candidate_scope_codes=qdii_codes,
        )
        lifecycle = _policy_lifecycle(
            policy, predictions, qdii_codes, weights, raw_rows,
        )
        rows = _rows_in_lifecycle(raw_rows, lifecycle)
        summary = metric_summary(rows)
        ci = bootstrap_gain_ci(rows, iterations=bootstrap_iterations)
        stability = temporal_half_stability(rows)
        bucket_rows = {
            bucket: [row for row in rows if row["bucket"] == bucket]
            for bucket in ("domestic", "qdii", "bond_fof")
        }
        bucket_summaries = {
            bucket: metric_summary(values) for bucket, values in bucket_rows.items()
        }
        bucket_bootstraps = {
            bucket: bootstrap_gain_ci(values, iterations=bootstrap_iterations)
            for bucket, values in bucket_rows.items()
        }
        bucket_stabilities = {
            bucket: temporal_half_stability(values)
            for bucket, values in bucket_rows.items()
        }
        # 审计并列（只算整体与 QDII 桶）：按日期时间块 CI 与逐日 gain 序列诊断。decision()、
        # _ci_clears_gain_gate 与 --summary-json 只读上面的 bootstrap，摘要模式直接不算。
        serial_audit = {}
        if not summary_only:
            serial_audit = {
                "bootstrap_time_block": {
                    scope: time_block_bootstrap_report(
                        scope_rows, block_lengths=time_block_lengths, iterations=bootstrap_iterations,
                    )
                    for scope, scope_rows in (("overall", rows), ("qdii", bucket_rows["qdii"]))
                },
                "gain_serial": {
                    "overall": daily_gain_serial_stats(rows),
                    "qdii": daily_gain_serial_stats(bucket_rows["qdii"]),
                },
            }
        canary_trials = {}
        fund_reports = {}
        for code in codes:
            aggregate_fund_rows = [row for row in rows if row["code"] == code]
            aggregate_fund_summary = metric_summary(
                aggregate_fund_rows, weighting="date_equal",
            )
            aggregate_fund_ci = bootstrap_gain_ci(
                aggregate_fund_rows,
                iterations=bootstrap_iterations,
                weighting="date_equal",
            )
            aggregate_fund_stability = temporal_half_stability(
                aggregate_fund_rows, weighting="date_equal",
            )
            if code not in qdii_codes:
                fund_reports[code] = {
                    "scope": "baseline_only_outside_qdii",
                    "summary": aggregate_fund_summary,
                    "bootstrap": aggregate_fund_ci,
                    "stability": aggregate_fund_stability,
                    "decision": {
                        "state": "not_eligible",
                        "reason": "A0 QDII-only：该基金固定使用 display 基线",
                    },
                }
                continue

            raw_trial_rows = replay_policy(
                baselines,
                predictions,
                metadata,
                weights,
                policy=policy,
                bucket_overrides=bucket_overrides,
                family_overrides=family_overrides,
                candidate_scope_codes={code},
            )
            trial_lifecycle = _policy_lifecycle(
                policy, predictions, {code}, weights, raw_trial_rows,
            )
            trial_rows = _rows_in_lifecycle(raw_trial_rows, trial_lifecycle)
            trial_summary = metric_summary(trial_rows)
            trial_ci = bootstrap_gain_ci(trial_rows, iterations=bootstrap_iterations)
            trial_stability = temporal_half_stability(trial_rows)
            trial_bucket_rows = {
                bucket: [row for row in trial_rows if row["bucket"] == bucket]
                for bucket in ("domestic", "qdii", "bond_fof")
            }
            trial_bucket_summaries = {
                bucket: metric_summary(values)
                for bucket, values in trial_bucket_rows.items()
            }
            trial_bucket_bootstraps = {
                bucket: bootstrap_gain_ci(values, iterations=bootstrap_iterations)
                for bucket, values in trial_bucket_rows.items()
            }
            trial_bucket_stabilities = {
                bucket: temporal_half_stability(values)
                for bucket, values in trial_bucket_rows.items()
            }
            single_rows = [row for row in trial_rows if row["code"] == code]
            single_summary = metric_summary(single_rows, weighting="date_equal")
            single_ci = bootstrap_gain_ci(
                single_rows,
                iterations=bootstrap_iterations,
                weighting="date_equal",
            )
            single_stability = temporal_half_stability(
                single_rows, weighting="date_equal",
            )
            single_decision = decision(
                single_summary,
                single_ci,
                {},
                stability=single_stability,
                lifecycle_age_weeks=trial_lifecycle.get("age_weeks"),
                require_qdii=False,
            )
            trial_decision = decision(
                trial_summary,
                trial_ci,
                trial_bucket_summaries,
                bucket_bootstraps=trial_bucket_bootstraps,
                stability=trial_stability,
                bucket_stabilities=trial_bucket_stabilities,
                lifecycle_age_weeks=trial_lifecycle.get("age_weeks"),
                single_fund_gate=(single_decision["state"] == "canary_candidate"),
            )
            fund_reports[code] = {
                "scope": "qdii_single_fund",
                "summary": single_summary,
                "bootstrap": single_ci,
                "stability": single_stability,
                "decision": single_decision,
            }
            canary_trials[code] = {
                "scope": "only_this_qdii_uses_candidate_all_other_funds_use_display",
                "summary": trial_summary,
                "bootstrap": trial_ci,
                "stability": trial_stability,
                "buckets": trial_bucket_summaries,
                "bucket_bootstrap": trial_bucket_bootstraps,
                "bucket_stability": trial_bucket_stabilities,
                "single_fund": fund_reports[code],
                "lifecycle": trial_lifecycle,
                "decision": trial_decision,
            }
        any_canary_fund = any(
            trial["decision"]["state"] == "canary_candidate"
            for trial in canary_trials.values()
        )
        policy_reports[policy] = {
            **POLICY_EVALUATION_ROLES[policy],
            "scope": "qdii_candidates_only_domestic_and_bond_fof_display_baseline",
            "summary": summary,
            "bootstrap": ci,
            "stability": stability,
            "buckets": bucket_summaries,
            "bucket_bootstrap": bucket_bootstraps,
            "bucket_stability": bucket_stabilities,
            **serial_audit,
            "funds": fund_reports,
            "canary_trials": canary_trials,
            "lifecycle": lifecycle,
            "decision": decision(
                summary,
                ci,
                bucket_summaries,
                bucket_bootstraps=bucket_bootstraps,
                stability=stability,
                bucket_stabilities=bucket_stabilities,
                lifecycle_age_weeks=lifecycle.get("age_weeks"),
                single_fund_gate=any_canary_fund,
            ),
        }

    candidate_coverage = {}
    for candidate in sorted({name for tables in candidates.values() for name in tables}):
        total = sum(len(tables.get(candidate) or {}) for tables in candidates.values())
        common = sum(
            len(set(tables.get(candidate) or {}) & set(baselines.get(code) or {}))
            for code, tables in candidates.items()
        )
        candidate_coverage[candidate] = {"rows": total, "display_common_rows": common}
    holding_runtime = candidate_meta.get("holding_runtime_rows") or {}
    if holding_runtime.get("rows_seen") or holding_basket.MODEL_NAME in candidate_coverage:
        candidate_coverage.setdefault(
            holding_basket.MODEL_NAME,
            {"rows": 0, "display_common_rows": 0},
        )["runtime_table"] = holding_runtime

    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    replayable_asset_weight = round(sum(weights.get(code, 0.0) for code in codes), 8)
    research_decision = _soft_weight_research_decision(policy_reports)
    if summary_only:
        return _build_summary_report(
            generated_at=generated_at,
            code_version=code_version or _resolve_code_version(),
            display_coverage=display_coverage,
            replayable_weight_rate=replayable_asset_weight,
            weighting_mode=weight_source,
            candidates=candidates,
            baselines=baselines,
            candidate_meta=candidate_meta,
            ledger_store=ledger_store,
            policy_reports=policy_reports,
            research_decision=research_decision,
        )

    fund_classification = {}
    for code in scope_codes:
        entry = cache.get(code) if isinstance(cache.get(code), dict) else {}
        strategy = entry.get("strategy") if isinstance(entry.get("strategy"), dict) else {}
        labels = fund_labels.get(code, ())
        inferred_family, family_source = _session_family_with_source(entry, labels, code)
        inferred_bucket, bucket_inference_source = _bucket_with_source(entry, labels, code)
        inferred = metadata.get(code) or {
            "session_family": inferred_family,
            "bucket": inferred_bucket,
        }
        effective_family = family_overrides.get(code, inferred["session_family"])
        effective_bucket = bucket_overrides.get(code, inferred["bucket"])
        _strategy, _anchor, all_signals = _classification_signals(entry, labels, code)
        fund_classification[code] = {
            "session_family": effective_family,
            "inferred_session_family": inferred["session_family"],
            "session_family_source": (
                "cli_override" if code in family_overrides else family_source
            ),
            "bucket": effective_bucket,
            "inferred_bucket": inferred["bucket"],
            "bucket_source": "cli_override" if code in bucket_overrides else "inferred",
            "bucket_inference_source": bucket_inference_source,
            "anchor": str(strategy.get("anchor") or ""),
            "algo_id": str(strategy.get("algo_id") or ""),
            "labels": list(labels),
            "classification_signals": {
                "strategy_tracking": (
                    strategy.get("tracking")
                    if isinstance(strategy.get("tracking"), str) else ""
                ),
                "strategy_desc": (
                    strategy.get("desc") if isinstance(strategy.get("desc"), str) else ""
                ),
                "regions": [
                    {"value": value, "region": regions.classify_region(value)}
                    for value in all_signals
                ],
            },
            "replayable": code in codes,
        }

    weight_snapshot_fingerprint = _weight_snapshot_fingerprint(weights)
    replay_identity_payload = {
        "display_policy_version": _DISPLAY_POLICY_VERSION,
        "weight_snapshot_fingerprint": weight_snapshot_fingerprint,
        "candidate_scope": "qdii_only",
        "qdii_scope_codes": qdii_codes,
    }
    return {
        "schema_version": 2,
        "generated_at": generated_at,
        "mode": "read_only_zero_network",
        "replay_identity": {
            **replay_identity_payload,
            "replay_id": _short_fingerprint("replay-v2", replay_identity_payload),
        },
        "display_policy_version": _DISPLAY_POLICY_VERSION,
        "baseline_field": "error_history.diff_display",
        "forbidden_baseline_field": "error_history.diff",
        "weight_source": weight_source,
        "portfolio_scope": portfolio_scope,
        "weights": {code: round(value, 8) for code, value in sorted(weights.items())},
        "in_scope_funds": scope_codes,
        "replayable_funds": codes,
        "fund_classification": fund_classification,
        "replayable_asset_weight": replayable_asset_weight,
        "display_coverage": display_coverage,
        "candidate_coverage": candidate_coverage,
        "candidate_evidence": candidate_meta,
        "candidate_comparisons": candidate_comparisons(baselines, candidates),
        "candidate_residual_correlations": candidate_correlations(candidates),
        "collector": {
            "started_at": collector_started,
            "age_weeks": round(collector_age_weeks, 3) if collector_age_weeks is not None else None,
            "used_for_lifecycle_gate": False,
            "note": "legacy collector diagnostic only; every selector/canary uses its own lifecycle clock",
            "stop_max_blocks": STOP_MAX_BLOCKS,
            "stop_max_weeks": STOP_MAX_WEEKS,
        },
        "pre_registered_policies": {
            "hard_best": {
                "min_prior": MIN_PRIOR,
                "window": TRAILING_WINDOW,
                "calibration": "identity_or_beta_only; alpha_disabled",
                "role": "research_control_only",
                "selection_unit": "candidate_family_after_prior_only_variant_selection",
            },
            "inverse_mae_cap75": {
                "min_prior": MIN_PRIOR,
                "min_qualified_candidate_families": 2,
                "min_independent_input_groups": 2,
                "window": TRAILING_WINDOW,
                "weight": "inverse_trailing_mae",
                "candidate_family_weight_cap": INVERSE_WEIGHT_CAP,
                "fit_factor_independence": "shared_market_fx_input_group",
                "calibration": "identity_or_beta_only; alpha_disabled",
            },
        },
        "candidate_calibration": {
            "fit": {
                "method": "zero_intercept_beta",
                "min_prior": MIN_PRIOR,
                "window": TRAILING_WINDOW,
                "floor": _FIT_AMP_BETA_FLOOR,
                "reject_raw_beta_gte": _FIT_AMP_BETA_REJECT_AT,
            },
            holding_basket.MODEL_NAME: {
                "method": "zero_intercept_beta",
                "min_prior": MIN_PRIOR,
                "window": TRAILING_WINDOW,
                "clamp": [_AMP_BETA_MIN, _AMP_BETA_MAX],
            },
            holding_basket.AMP_MODEL_NAME: {
                "method": "identity_precalibrated_forward",
                "source_field": "model_shadow_errors.holding_top10[].est_amp",
                "beta_min_prior": _AMP_BETA_MIN_SAMPLES,
            },
            "other_candidates": "identity_only",
            "alpha": "disabled",
        },
        "soft_weight_research": research_decision,
        "policies": policy_reports,
        "hindsight_oracle_upper_bound": oracle_summary(
            baselines,
            predictions,
            metadata,
            weights,
            bucket_overrides=bucket_overrides,
            family_overrides=family_overrides,
            candidate_scope_codes=qdii_codes,
        ),
        "limitations": [
            "cache runtime tables are capped at 30 rows; this is partial replay, not a full product ceiling",
            "historical candidate eligibility/gate state is incomplete before the 0B collector started",
            "holding runtime rows without basket_nav_date are reported and excluded fail-closed",
            "weights are fixed at replay start when historical as-of weights are unavailable",
            "hybrid is derived from gsz+fit and is excluded as independent evidence",
            "holding raw/amp and factor formula variants are de-duplicated within family before weighting",
            "domestic and bond/FOF rows, plus non-target funds in each canary trial, always execute display baseline",
            "fixed-income shadow rows are coverage/research evidence only and cannot enter the QDII selector",
            "legacy collector_started_at is diagnostic and never drives a selector stop decision",
            "pipeline_health is diagnostic only and never zeroes a numeric weight",
        ],
    }


def _print_human(report):
    print("== 动态估值 evidence-v2 A0（只读 / 零网络）==")
    scope = report.get("portfolio_scope") or {}
    scope_label = (
        f"user:{scope.get('user')}"
        if scope.get("mode") == "user" else str(scope.get("mode") or "unknown")
    )
    print(
        f"展示策略 {report['display_policy_version']} | 范围基金 {len(report['in_scope_funds'])} | "
        f"可回放 {len(report['replayable_funds'])} | "
        f"可回放资产权重 {report['replayable_asset_weight'] * 100:.2f}% | "
        f"组合 {scope_label} | 权重 {report['weight_source']}"
    )
    coverage = report["display_coverage"]
    print(
        f"display 覆盖 {coverage['display_rows_all_versions']}/{coverage['paired_rows']} "
        f"({coverage['display_coverage_ratio']})；当前版本 {coverage['display_rows_current_version']} 条"
    )
    for name, result in report["policies"].items():
        summary = result["summary"]
        ci = result["bootstrap"]["relative_gain_ci95"]
        role_label = "主研究" if result["drives_soft_weight_research_decision"] else "对照"
        print(
            f"{name}[{role_label}]: display weighted MAE {summary['baseline_mae']} → {summary['policy_mae']} | "
            f"Δ {summary['absolute_gain_pp']}pp / {summary['relative_gain']} | "
            f"fallback {summary['fallback_count']}/{summary['n']} | blocks {summary['blocks']} | "
            f"有效候选 blocks {summary['candidate_blocks']} | "
            f"CI {ci} | {result['decision']['state']}"
        )
    research = report["soft_weight_research"]
    print(
        f"软权重研究总判定（仅取 {research['primary_policy']}）: "
        f"{research['state']} | {research['reason']}；hard_best 只作对照，不终止软权重研究"
    )
    print("说明：完整机器可读证据请加 --json；本脚本不写文件、不触网。")


def _parse_block_lengths(value):
    """``2,3,4,5`` → (2, 3, 4, 5)；空串 = 不算时间块审计。块长限 1..60。"""
    text = str(value or "").strip()
    if not text:
        return ()
    try:
        lengths = tuple(int(part) for part in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"块长须为逗号分隔整数:{value!r}") from None
    if any(length < 1 or length > 60 for length in lengths) or len(set(lengths)) != len(lengths):
        raise argparse.ArgumentTypeError(f"块长须为 1..60 且不重复:{value!r}")
    return lengths


def main(argv=None):
    parser = argparse.ArgumentParser(description="动态估值 0A 严格 walk-forward 重放(只读/零网络)")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--factor-ledger", type=Path, default=DEFAULT_FACTOR_LEDGER)
    parser.add_argument("--fund", action="append", default=[], help="只回放指定基金；可重复")
    parser.add_argument("--user", help="多用户实例须指定 data/users/<user> 的用户目录名")
    parser.add_argument("--weight", action="append", default=[], help="固定权重 CODE=VALUE；可重复")
    parser.add_argument("--bucket", action="append", default=[], help="分桶覆盖 CODE=domestic|qdii|bond_fof")
    parser.add_argument(
        "--family",
        action="append",
        default=[],
        help="会计市场覆盖 CODE=cn|hk|us|qdii|mixed；可重复",
    )
    parser.add_argument("--bootstrap", type=int, default=BOOTSTRAP_ITERATIONS)
    parser.add_argument(
        "--time-block-lengths",
        type=_parse_block_lengths,
        default=TIME_BLOCK_LENGTHS,
        metavar="L1,L2,...",
        help="审计用按日期时间块 bootstrap 的块长列表（默认 2,3,4,5；空串关闭；只作并列，不进判定/摘要）",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json",
        action="store_true",
        help="输出完整研究 JSON（含逐基金身份/固定权重，不得写入日报日志）",
    )
    output.add_argument(
        "--summary-json",
        action="store_true",
        help="输出隐私安全 allowlist 聚合 JSON（日报/监控使用）",
    )
    args = parser.parse_args(argv)
    try:
        try:
            cache = read_cache_at(args.cache)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReplayError(f"quant cache 不可读或损坏:{args.cache}") from exc
        ledger_store = evidence_ledger.read_store(args.ledger)
        factor_store = _load_json(args.factor_ledger, missing_ok=True)
        report = build_report(
            cache,
            ledger_store,
            factor_store,
            funds=args.fund or None,
            explicit_weights=_parse_assignments(args.weight, numeric=True),
            bucket_overrides=_parse_assignments(args.bucket),
            family_overrides=_parse_family_assignments(args.family),
            data_dir=args.cache.parent,
            user=args.user,
            bootstrap_iterations=max(0, args.bootstrap),
            summary_only=args.summary_json,
            time_block_lengths=args.time_block_lengths,
        )
    except (ReplayError, evidence_ledger.LedgerError) as exc:
        if args.summary_json:
            print("✗ summary-json 输入守门失败；请在本地完整模式查看详情", file=sys.stderr)
        else:
            print(f"✗ 0A 输入守门失败:{exc}", file=sys.stderr)
        return 2
    if args.json or args.summary_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        _print_human(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
