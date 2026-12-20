"""Long-horizon valuation candidate evidence ledger.

This sidecar is deliberately independent from ``quant_engine_cache.json``:

* the monitor only contributes values already computed in memory (zero network);
* rows contain candidate/market diagnostics, never shares, cost or PnL;
* runtime candidate tables keep their 30-row cap while this ledger keeps 400
  paired rows per fund/versioned variant for offline walk-forward replay; session-closed
  evidence has retention priority and in-progress rows use only spare capacity;
* the sidecar is output-only.  Runtime selection/gates must never read it.

Legacy schema-v1 rows only become formal evidence through the attested first write:
``flush_observations`` verifies the preflight attestation, takes the verified migration
plan (``target_families``) from it and disposes every row under that plan before pairing
or persisting.  Any row without a live target identity to check against — a fund that
left the portfolio, an unresolvable target, or a plan-free read-only migration — stays
``archived_unverified`` forever.  The public readers (``read_store``,
``read_store_with_meta``, ``read_store_bytes_with_meta``) therefore accept no plan at
all and can only archive; ``inspect_migration_plan`` lets preflight review a plan through
the very same per-row logic but hands back counts instead of consumable rows.

The monitor builds small observations while holding ``CACHE_LOCK`` and calls
``flush_observations`` only after leaving that lock.  The flush uses its own
short transaction lock and atomic replace.  Existing malformed files are
rejected rather than treated as empty, so a bad sidecar can never be silently
overwritten.

写权模式(``FC_OFFICIAL_STREAM=1``,任务书 §8.1 第 5 项)把同一事务拆成两种调用权限，共用同一套锁、
合并与配对逻辑:完整周期只经 ``append_observations`` 追加观测(从不配对);官净流在误差表提交之后经
``pair_official_outcomes`` 用已提交的官方涨幅配对。关闭 / 影子模式仍走 ``flush_observations``,行为不变。
锁序约定:缓存锁在外、账本锁在内(与启动闸 ``state_file_lock(cache)`` → 账本事务锁一致)。本模块从不在持
账本锁时读缓存，迟到核对的盘上读取放在账本锁之外。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from core import runtime_paths, stage_timing
from core.fund_sanitizer import NAME_REPAIRED_FLAG
from core.safe_num import safe_finite
from core.valuation import official_window


SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 1
MIGRATION_BACKUP_ENV = "FC_VALUATION_LEDGER_V1_BACKUP"
MIGRATION_IDENTITY_ENV = "FC_VALUATION_LEDGER_V1_IDENTITY"
MIGRATION_IDENTITY_PREFIX = "valuation-ledger-v1-identity-v1:"
# v2 payload/文件名:证明里额外携带经严格校验的迁移计划(target_families)。旧 v1 证明既不在
# 新文件名上,也无法逐字段匹配新 payload,因此一律 fail-closed,不存在「旧证明照旧放行」。
MIGRATION_ATTESTATION_SCHEMA = "valuation_ledger_v1_preflight_v2"
_MIGRATION_ATTESTATION_NAME_TAG = MIGRATION_ATTESTATION_SCHEMA.rsplit("_", 1)[-1]
DEFAULT_PATH = runtime_paths.DATA_DIR / "valuation_replay_ledger.json"
PAIR_CAP_PER_CANDIDATE = 400
PENDING_CAP_PER_FUND = 240
IN_PROGRESS_UPDATE_INTERVAL_SECONDS = 15 * 60
PRODUCER_DIAGNOSTICS_UPDATE_INTERVAL_SECONDS = 15 * 60
CAPTURE_PHASE_SESSION_CLOSED = "session_closed"
CAPTURE_PHASE_IN_PROGRESS = "in_progress"
CAPTURE_PHASES = frozenset({CAPTURE_PHASE_SESSION_CLOSED, CAPTURE_PHASE_IN_PROGRESS})
SESSION_FAMILIES = frozenset({"cn", "hk", "us", "qdii", "mixed", "unknown"})
# Formal identity cap for the session-family axis; derived from the enum so a new family
# cannot silently exceed it.
_SESSION_FAMILY_MAX_LEN = max(len(name) for name in SESSION_FAMILIES)
HOLDING_ALIGNMENT_PREFIX = "basket_nav_date_equals_target"
IDENTITY_NATIVE_V2 = "native_v2"
IDENTITY_RECONSTRUCTED_V1 = "reconstructed_v1"
IDENTITY_ARCHIVED_UNVERIFIED = "archived_unverified"
IDENTITY_STATUSES = frozenset({
    IDENTITY_NATIVE_V2,
    IDENTITY_RECONSTRUCTED_V1,
    IDENTITY_ARCHIVED_UNVERIFIED,
})
# 每条 v1 行的迁移处置。只有 ``reconstructed`` 才成为正式证据;其余一律永久
# ``archived_unverified``(``identity_complete=False``),基金日后重新加入持仓也不会复活。
MIGRATION_DISPOSITION_RECONSTRUCTED = "reconstructed"
MIGRATION_DISPOSITION_NOT_HELD = "archived_not_held"
MIGRATION_DISPOSITION_UNRESOLVED_TARGET = "archived_unresolved_target"
MIGRATION_DISPOSITION_INCOMPLETE = "archived_incomplete_identity"
MIGRATION_DISPOSITION_TARGET_MISMATCH = "archived_target_identity_mismatch"
MIGRATION_DISPOSITION_NO_PLAN = "archived_no_migration_plan"
MIGRATION_DISPOSITIONS = (
    MIGRATION_DISPOSITION_RECONSTRUCTED,
    MIGRATION_DISPOSITION_NOT_HELD,
    MIGRATION_DISPOSITION_UNRESOLVED_TARGET,
    MIGRATION_DISPOSITION_INCOMPLETE,
    MIGRATION_DISPOSITION_TARGET_MISMATCH,
    MIGRATION_DISPOSITION_NO_PLAN,
)
PRODUCER_DISCARD_REASONS = frozenset({
    "fund_code_missing_or_invalid",
    "candidate_missing_or_invalid",
    "formula_version_missing_or_invalid",
    "target_nav_date_invalid",
    "estimate_non_finite",
    "identity_delimiter_forbidden",
    "identity_field_too_long",
    "eligible_flag_invalid",
    "selected_flag_invalid",
    "backfill_flag_invalid",
    "official_known_flag_invalid",
    "identity_status_invalid",
    "captured_at_invalid",
    "recorded_at_invalid",
    "capture_phase_invalid",
    "candidate_contract_missing",
    "alignment_mode_missing",
    "basket_fingerprint_missing",
    "source_fingerprint_missing",
    "display_policy_version_missing",
    "candidate_identity_missing",
    "session_family_unknown",
    "official_already_known",
    "observation_rejected_unknown",
})
PRODUCER_EXPECTED_GUARD_REASONS = frozenset({
    # This is the intended no-look-ahead guard, not a producer outage or corrupt identity.
    "official_already_known",
})
PRODUCER_HARD_DISCARD_REASONS = (
    PRODUCER_DISCARD_REASONS - PRODUCER_EXPECTED_GUARD_REASONS
)

_PROCESS_LOCK = RLock()


class LedgerError(RuntimeError):
    """The evidence sidecar is unreadable or violates its strict schema."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _timestamp(value) -> str:
    text = _short_text(value, max_len=40)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        return ""
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _date(value) -> str:
    compact = "".join(ch for ch in str(value or "") if ch.isdigit())[:8]
    if len(compact) != 8:
        return ""
    try:
        parsed = datetime.strptime(compact, "%Y%m%d")
    except ValueError:
        return ""
    return parsed.strftime("%Y-%m-%d")


def _short_text(value, *, max_len=160) -> str:
    """Bounded *diagnostic* text.  Never use this for a formal identity axis."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value[:max_len]


# Formal identity axes.  Every cap must also cover the deterministic defaults derived
# in ``_source_defaults`` / ``candidate_contract`` (e.g. ``holding_disclosure:<basket>``
# and ``<candidate>@<formula_version>``); otherwise a row this module can produce would
# be rejected on read-back.
_IDENTITY_MAX_LEN = {
    "fund_code": 32,
    "candidate": 96,
    "candidate_family": 96,
    "candidate_variant": 200,
    "formula_version": 96,
    "alignment_mode": 96,
    "basket_fingerprint": 160,
    "source_fingerprint": 200,
    "candidate_identity": 176,
    "display_policy_version": 96,
    "legacy_observation_id": 400,
}


def _identity_text(value, *, max_len):
    """Bounded identity text that fails closed instead of truncating.

    Truncating a formal identity axis collapses two different real values onto one
    ``observation_id`` / candidate contract / migration identity, so an over-long value
    returns ``None`` and every entry point rejects the row (or raises ``LedgerError``)
    rather than persisting a silently shortened identity.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return None if len(text) > max_len else text


def _oversized_identity_fields(pairs) -> list[str]:
    """Return the identity axes whose resolved value exceeds its documented cap."""
    return [
        field
        for field, value in pairs
        if isinstance(value, str) and len(value) > _IDENTITY_MAX_LEN[field]
    ]


def _text_list(value, *, cap=20, max_len=80) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for item in value:
        text = _short_text(item, max_len=max_len)
        if text and text not in out:
            out.append(text)
        if len(out) >= cap:
            break
    return out


def _finite_or_none(value, *, digits=6):
    if isinstance(value, bool):
        return None
    parsed = safe_finite(value)
    return round(parsed, digits) if parsed is not None else None


def _normalise_health(value) -> dict:
    """Whitelist diagnostic fields; unknown containers/private payloads are dropped."""
    raw = value if isinstance(value, dict) else {}
    out = {}
    for key in (
        "quote_coverage_ratio",
        "fresh_quote_coverage_ratio",
        "quote_age_seconds",
        "nav_covered_pct",
        "disclosed_nav_pct",
    ):
        val = _finite_or_none(raw.get(key))
        if val is not None:
            out[key] = val
    for key in ("fx_ok", "session_aligned", "freshness_gate_passed"):
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    for key in ("basket_nav_date",):
        val = _date(raw.get(key))
        if val:
            out[key] = val
    fingerprint = _short_text(raw.get("basket_fingerprint"), max_len=80)
    if fingerprint:
        out["basket_fingerprint"] = fingerprint
    dates = [_date(v) for v in raw.get("accounting_nav_dates", [])] \
        if isinstance(raw.get("accounting_nav_dates"), (list, tuple)) else []
    dates = sorted({v for v in dates if v})
    if dates:
        out["accounting_nav_dates"] = dates[:10]
    diagnostics = _text_list(raw.get("diagnostics"))
    if diagnostics:
        out["diagnostics"] = diagnostics
    missing = raw.get("missing_reasons")
    if isinstance(missing, dict):
        clean_missing = {}
        for key, count in sorted(missing.items(), key=lambda item: str(item[0])):
            name = _short_text(key, max_len=60)
            if name and isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 10_000:
                clean_missing[name] = count
            if len(clean_missing) >= 20:
                break
        if clean_missing:
            out["missing_reasons"] = clean_missing
    return out


def candidate_contract(candidate, *, formula_version="", family="", variant="") -> dict:
    """Return the pre-registered family/variant and bounded input lineage."""
    candidate_s = _identity_text(candidate, max_len=_IDENTITY_MAX_LEN["candidate"])
    formula_s = _identity_text(formula_version, max_len=_IDENTITY_MAX_LEN["formula_version"])
    family_s = _identity_text(family, max_len=_IDENTITY_MAX_LEN["candidate_family"])
    variant_s = _identity_text(variant, max_len=_IDENTITY_MAX_LEN["candidate_variant"])
    if any(value is None for value in (candidate_s, formula_s, family_s, variant_s)):
        # An over-long axis is a broken contract, not a shorter one.
        return {}
    if not candidate_s:
        return {}
    if not family_s:
        if candidate_s in {"holding_top10", "holding_top10_amp"}:
            family_s = "holding"
        elif candidate_s.startswith("factor"):
            family_s = "factor"
        elif candidate_s == "gsz" or candidate_s.startswith("realtime:"):
            family_s = "realtime_provider"
        elif candidate_s == "hybrid":
            family_s = "hybrid"
        elif candidate_s == "fit" or candidate_s.startswith("shadow:"):
            family_s = "fit"
        else:
            family_s = candidate_s
    if not variant_s:
        # A factor formula upgrade is a new variant even if its producer keeps the
        # historical ``factor_pool`` label.  Other formulas remain their own axis.
        variant_s = (
            f"{candidate_s}@{formula_s}" if family_s == "factor" and formula_s
            else candidate_s
        )
    lineage = {
        "holding": ["holding_disclosure", "market_quotes", "fx"],
        "factor": ["market_index", "fx", "rolling_beta"],
        "fixed_income": ["official_nav_history", "cn_market_indices", "rolling_beta"],
        "realtime_provider": ["realtime_provider"],
        "fit": ["market_index", "fx", "single_anchor"],
        "hybrid": ["derived:realtime_provider", "derived:fit"],
    }.get(family_s, [f"candidate:{family_s}"])
    independence_group = {
        # fit/factor share the same market-index + FX input trunk.  Until an
        # empirical independence review says otherwise, they cannot alone satisfy
        # the selector's two-independent-family prerequisite.
        "fit": "market_fx_model",
        "factor": "market_fx_model",
        "holding": "holdings_disclosure_model",
        "fixed_income": "fixed_income_market_model",
        "realtime_provider": "realtime_provider",
        "hybrid": "derived",
    }.get(family_s, family_s)
    return {
        "candidate_family": family_s,
        "candidate_variant": variant_s,
        "input_lineage": lineage,
        "independence_group": independence_group,
        "is_derived_candidate": family_s == "hybrid",
    }


def target_market_contract_for(code, *, strategy=None, fund_labels=()) -> dict:
    """带官方证据的市场归属(v1.16.0):按基金代码取正式资料里的证据,再交给 ``target_market_contract``。

    生产者(monitor 留证)、候选记账台、冠军管理与离线回放都走这个入口,同一只基金在各处的判定因此一致。
    没有正式资料的基金与改动前完全一样。
    """
    from core.mutual_identity import is_mutual
    from core.valuation import market_facts, mutual_sessions

    if is_mutual(code) and isinstance(strategy, dict) and strategy.get("mutual_alignment") == mutual_sessions.JOINT:
        # 境内参照或含息均值明确按白天估值，与某账户的自定义名称无关。
        return target_market_contract(strategy={"algo_id": strategy.get("algo_id"), "anchor": strategy.get("anchor")})
    return target_market_contract(strategy=strategy, fund_labels=fund_labels, official=market_facts.lookup(code))


def official_reattribution(code, *, strategy=None, fund_labels=()):
    """官方证据有没有改掉这只基金的市场归属:改了返回 ``(改前, 改后)``,没改或没有正式资料返回 None。

    「改前」是只看锚与名称关键字的判定(v1.16.0 之前唯一的判法),「改后」是叠加官方证据后的判定。
    离线回放用它识别哪些基金的旧样本是在另一种归属下采的 —— 运行缓存里的样本不带采样时的归属,
    这类基金的旧样本得靠账本逐日作证,不能直接算进新归属。
    """
    from core.valuation import market_facts

    official = market_facts.lookup(code)
    if not official:
        return None
    before = target_market_contract(strategy=strategy, fund_labels=fund_labels)["session_family"]
    after = target_market_contract(
        strategy=strategy, fund_labels=fund_labels, official=official,
    )["session_family"]
    return None if before == after else (before, after)


def target_market_contract(*, strategy=None, fund_labels=(), official=None) -> dict:
    """Classify the fund's accounting market from one shared, pure contract.

    Quote venues are deliberately not the final authority: a CN-listed proxy can
    represent a US/HK/QDII fund.  Both the producer and offline replay call this
    function so evidence identity cannot drift between capture and consumption.

    ``official``(v1.16.0)是 ``market_facts.official_market`` 给出的官方证据,排在真外盘锚之后、名称关键字之上:

    - 正式类型是境内产品:名称关键字判成美股 / 海外的收回境内;证据明确指向 A 股(``pin == "cn"``:
      跟踪指数全称含「A股」/「沪深港」,或前十大全在沪深)的,名称关键字判成港股的也收回境内;
    - 正式类型是 QDII / 海外:名称里没有任何海外关键字的,记为 ``qdii``;
    - 标签里有调用方为「用户手动把市场归属设成海外」追加的 ``"QDII"`` 时,手动设置优先,不用官方证据收回;
    - ``official`` 为 None 时与改动前逐字相同。
    """
    strategy = strategy if isinstance(strategy, dict) else {}
    anchor = _short_text(strategy.get("anchor"), max_len=80)
    algo_id = _short_text(strategy.get("algo_id"), max_len=40).upper()
    official_source = ""        # 官方证据把名称关键字的海外 / 港股判定收回境内时的依据
    labels = []
    raw_labels = fund_labels if isinstance(fund_labels, (list, tuple, set, frozenset)) else ()
    for value in (*raw_labels, strategy.get("tracking"), strategy.get("desc")):
        label = _short_text(value, max_len=160)
        if label and label not in labels:
            labels.append(label)

    if anchor.startswith("us"):
        family, source = "us", "anchor:us"
    elif anchor.startswith("hk"):
        family, source = "hk", "anchor:hk"
    else:
        from core.valuation import regions

        family = ""
        source = ""
        for candidate_family, region in (("us", "US"), ("hk", "HK"), ("qdii", "QDII")):
            matched = next(
                (label for label in labels if regions.classify_region(label) == region),
                "",
            )
            if matched:
                family = candidate_family
                source = f"label_region:{region}:{matched}"
                break
        verdict = official if isinstance(official, dict) else {}
        official_text = _short_text(verdict.get("source"), max_len=80) or "official"
        if verdict.get("kind") == "domestic" and "QDII" not in labels:
            if family in ("us", "qdii") or (family == "hk" and verdict.get("pin") == "cn"):
                family, source, official_source = "", "", official_text
        elif verdict.get("kind") == "cross_border" and not family:
            family, source = "qdii", official_text
    if family:
        return {
            "session_family": family,
            "session_family_source": source,
            "bucket": "qdii",
            "bucket_source": source,
            "signals": labels,
        }

    special_source = ""
    if algo_id in {"BOND", "FOF"}:
        special_source = f"algo_id:{algo_id}"
    else:
        from core.tags import classify_fund
        from core.valuation import regions

        for label in labels:
            if regions.is_fof_like(label):
                special_source = f"label_fof:{label}"
                break
            special_tags = set(classify_fund(label, strategy=strategy)) & {"债基", "转债"}
            if special_tags:
                special_source = f"label_tag:{sorted(special_tags)[0]}:{label}"
                break
    if special_source:
        return {
            "session_family": "cn",
            "session_family_source": official_source or special_source,
            "bucket": "bond_fof",
            "bucket_source": special_source,
            "signals": labels,
        }
    if anchor.startswith(("sh", "sz", "bj")):
        return {
            "session_family": "cn",
            "session_family_source": official_source or "anchor:cn",
            "bucket": "domestic",
            "bucket_source": "default_domestic",
            "signals": labels,
        }
    return {
        "session_family": "unknown",
        "session_family_source": "unresolved",
        "bucket": "domestic",
        "bucket_source": "default_domestic",
        "signals": labels,
    }


def alignment_mode_for(code, session_family) -> str:
    """Canonical target-date alignment mode used in evidence identity."""
    family = session_family if session_family in SESSION_FAMILIES else "unknown"
    from core.mutual_identity import is_mutual
    if family in ("hk", "cn") and is_mutual(code):
        return f"{family}_nav_day:mutual_joint"
    if family == "us":
        # Lazy import avoids making the output-only ledger a dependency of alignment.
        from core.valuation import nav_alignment

        return f"us_nav_day:{nav_alignment.us_nav_day_mode(str(code or ''))}"
    return {
        "cn": "same_target_nav_date",
        "hk": "same_target_nav_date",
        "qdii": "declared_qdii_target_date",
        "mixed": "mixed_accounting_nav_dates",
    }.get(family, "")


def holding_alignment_mode_for(code) -> str:
    """Bind holding evidence to the per-fund US sleeve NAV-day contract."""
    from core.valuation import nav_alignment

    mode = nav_alignment.us_nav_day_mode(str(code or ""))
    return f"{HOLDING_ALIGNMENT_PREFIX}:us_nav_day:{mode}"


def row_target_identity_matches(row, *, code, target_session_family) -> bool:
    """Check one formal row against the current fund target-date identity."""
    if target_session_family not in SESSION_FAMILIES - {"unknown"}:
        return False
    if row.get("session_family") != target_session_family:
        return False
    contract = candidate_contract(
        row.get("candidate"),
        formula_version=row.get("formula_version"),
        family=row.get("candidate_family"),
        variant=row.get("candidate_variant"),
    )
    if not contract:
        return False
    family = contract.get("candidate_family")
    alignment = str(row.get("alignment_mode") or "")
    if family == "holding":
        return alignment == holding_alignment_mode_for(code)
    if family == "factor" and alignment.startswith("factor_mode:"):
        return True
    return alignment == alignment_mode_for(code, target_session_family)


def _identity_payload(
    *,
    fund_code,
    candidate,
    candidate_family,
    candidate_variant,
    formula_version,
    alignment_mode,
    basket_fingerprint,
    source_fingerprint,
    target_nav_date,
    capture_phase,
    display_policy_version,
    candidate_identity,
    session_family,
    is_backfill,
) -> dict:
    return {
        "fund_code": fund_code,
        "candidate": candidate,
        "candidate_family": candidate_family,
        "candidate_variant": candidate_variant,
        "formula_version": formula_version,
        "alignment_mode": alignment_mode,
        "basket_fingerprint": basket_fingerprint,
        "source_fingerprint": source_fingerprint,
        "target_nav_date": target_nav_date,
        "capture_phase": capture_phase,
        "display_policy_version": display_policy_version,
        "candidate_identity": candidate_identity,
        "session_family": session_family,
        "is_backfill": is_backfill,
    }


def observation_id(**identity) -> str:
    """Opaque v2 idempotence key covering every model/input identity axis."""
    payload = _identity_payload(**identity)
    encoded = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return f"obs-v2:{hashlib.sha256(encoded).hexdigest()}"


def strategy_lifecycle(
    *,
    selector_policy_version,
    baseline_display_policy_version,
    canary_scope,
    eligible_candidate_family_set,
    candidate_contract_fingerprint,
) -> dict:
    """Build the immutable identity of one selector evaluation lifecycle."""
    selector = _identity_text(selector_policy_version, max_len=96)
    baseline = _identity_text(baseline_display_policy_version, max_len=96)
    scope = _identity_text(canary_scope, max_len=160)
    contract_fp = _identity_text(candidate_contract_fingerprint, max_len=96)
    raw_families = [
        _identity_text(value, max_len=_IDENTITY_MAX_LEN["candidate_family"])
        for value in (
            eligible_candidate_family_set
            if isinstance(eligible_candidate_family_set, (list, tuple, set, frozenset))
            else ()
        )
    ]
    if any(
        value is None
        for value in (selector, baseline, scope, contract_fp, *raw_families)
    ):
        raise LedgerError("策略生命周期身份字段超长,拒绝截断")
    families = sorted({value for value in raw_families if value})
    if (
        not selector or not baseline or not scope or not families or not contract_fp
    ):
        raise LedgerError("策略生命周期身份字段不完整")
    payload = {
        "selector_policy_version": selector,
        "baseline_display_policy_version": baseline,
        "canary_scope": scope,
        "eligible_candidate_family_set": families,
        "candidate_contract_fingerprint": contract_fp,
    }
    encoded = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return {**payload, "lifecycle_id": f"lifecycle-v1:{hashlib.sha256(encoded).hexdigest()}"}


def _source_defaults(candidate, candidate_identity, basket_fingerprint):
    if candidate == "gsz":
        return "provider:fundgz_runtime_v1", "provider:fundgz"
    if candidate.startswith("shadow:"):
        anchor = candidate.split(":", 1)[1]
        return f"anchor:{anchor}:runtime_quote", f"anchor:{anchor}"
    if candidate in {"holding_top10", "holding_top10_amp"} and basket_fingerprint:
        return (
            f"holding_disclosure:{basket_fingerprint}",
            f"basket:{basket_fingerprint}",
        )
    if candidate in {"fit", "hybrid"} and candidate_identity:
        return f"{candidate_identity}:runtime_quote", candidate_identity
    return "", candidate_identity


def _build_observation(
    *,
    code,
    candidate,
    formula_version,
    candidate_family="",
    candidate_variant="",
    candidate_identity="",
    alignment_mode="",
    basket_fingerprint="",
    source_fingerprint="",
    input_lineage=(),
    target_nav_date,
    estimate,
    capture_phase,
    session_family,
    eligible,
    gate_reasons=(),
    pipeline_health=None,
    selected=False,
    display_policy_version="",
    captured_at=None,
    recorded_at=None,
    is_backfill=False,
    official_known_at_capture=False,
    identity_status=IDENTITY_NATIVE_V2,
    legacy_observation_id="",
    allow_incomplete_identity=False,
    rejection_reasons=None,
):
    supplied_identity = {
        "fund_code": code,
        "candidate": candidate,
        "candidate_family": candidate_family,
        "candidate_variant": candidate_variant,
        "formula_version": formula_version,
        "alignment_mode": alignment_mode,
        "basket_fingerprint": basket_fingerprint,
        "source_fingerprint": source_fingerprint,
        "candidate_identity": candidate_identity,
        "display_policy_version": display_policy_version,
        "legacy_observation_id": legacy_observation_id,
    }
    bounded = {
        field: _identity_text(value, max_len=_IDENTITY_MAX_LEN[field])
        for field, value in supplied_identity.items()
    }
    if any(value is None for value in bounded.values()):
        # ★ 正式身份轴绝不截断:两个不同的真实值截成同一串会让 observation id /
        # candidate contract / 迁移身份发生碰撞,证明随之失真。超长直接拒行。
        if isinstance(rejection_reasons, list):
            rejection_reasons.append("identity_field_too_long")
        return None
    code_s = bounded["fund_code"]
    candidate_s = bounded["candidate"]
    version_s = bounded["formula_version"]
    identity_s = bounded["candidate_identity"]
    alignment_s = bounded["alignment_mode"]
    basket_s = bounded["basket_fingerprint"]
    source_s = bounded["source_fingerprint"]
    display_version = bounded["display_policy_version"]
    target = _date(target_nav_date)
    estimate_f = _finite_or_none(estimate)
    contract = candidate_contract(
        candidate_s,
        formula_version=version_s,
        family=bounded["candidate_family"],
        variant=bounded["candidate_variant"],
    )
    if not basket_s and candidate_s not in {"holding_top10", "holding_top10_amp"}:
        basket_s = "none"
    default_source, default_identity = _source_defaults(candidate_s, identity_s, basket_s)
    source_s = source_s or default_source
    identity_s = identity_s or default_identity
    family = session_family if session_family in SESSION_FAMILIES else "unknown"
    if not alignment_s:
        alignment_s = (
            holding_alignment_mode_for(code_s)
            if contract.get("candidate_family") == "holding"
            else alignment_mode_for(code_s, family)
        )
    captured = _utc_now() if captured_at is None else _timestamp(captured_at)
    recorded = captured if recorded_at is None else _timestamp(recorded_at)
    legacy_id = bounded["legacy_observation_id"]
    lineage = _text_list(input_lineage, cap=20, max_len=80) or contract.get("input_lineage", [])
    identity_complete = bool(
        code_s and candidate_s and version_s and target and contract
        and alignment_s and basket_s and source_s and display_version and identity_s
        and family != "unknown"
        # ★ 归档态按定义不是完整身份:一条字段齐备但从未核对过目标身份的旧行(例如迁移时
        # 该基金已不在持仓)必须永久留在 identity_complete=False 上,否则日后基金重新加入、
        # family 恰好匹配时会被 replay 当成正式证据接受。
        and identity_status != IDENTITY_ARCHIVED_UNVERIFIED
    )
    base_rejections = []
    if not code_s:
        base_rejections.append("fund_code_missing_or_invalid")
    if not candidate_s:
        base_rejections.append("candidate_missing_or_invalid")
    if not version_s:
        base_rejections.append("formula_version_missing_or_invalid")
    if not target:
        base_rejections.append("target_nav_date_invalid")
    if estimate_f is None:
        base_rejections.append("estimate_non_finite")
    if any("|" in part for part in (code_s, candidate_s, version_s)):
        base_rejections.append("identity_delimiter_forbidden")
    if not isinstance(eligible, bool):
        base_rejections.append("eligible_flag_invalid")
    if not isinstance(selected, bool):
        base_rejections.append("selected_flag_invalid")
    if not isinstance(is_backfill, bool):
        base_rejections.append("backfill_flag_invalid")
    if not isinstance(official_known_at_capture, bool):
        base_rejections.append("official_known_flag_invalid")
    if identity_status not in IDENTITY_STATUSES:
        base_rejections.append("identity_status_invalid")
    if not captured:
        base_rejections.append("captured_at_invalid")
    if not recorded:
        base_rejections.append("recorded_at_invalid")
    if capture_phase not in CAPTURE_PHASES:
        base_rejections.append("capture_phase_invalid")
    if not contract:
        # Hard rejection: the archived/incomplete path must never index a missing contract.
        base_rejections.append("candidate_contract_missing")
    # The defaults resolved above are deterministic functions of already-bounded inputs;
    # this guard keeps a later default change from re-introducing a truncated axis.
    if _oversized_identity_fields((
        ("candidate_family", contract.get("candidate_family", "")),
        ("candidate_variant", contract.get("candidate_variant", "")),
        ("alignment_mode", alignment_s),
        ("basket_fingerprint", basket_s),
        ("source_fingerprint", source_s),
        ("candidate_identity", identity_s),
    )):
        base_rejections.append("identity_field_too_long")

    identity_rejections = []
    if not alignment_s:
        identity_rejections.append("alignment_mode_missing")
    if not basket_s:
        identity_rejections.append("basket_fingerprint_missing")
    if not source_s:
        identity_rejections.append("source_fingerprint_missing")
    if not display_version:
        identity_rejections.append("display_policy_version_missing")
    if not identity_s:
        identity_rejections.append("candidate_identity_missing")
    if family == "unknown":
        identity_rejections.append("session_family_unknown")

    rejected = bool(base_rejections or (identity_rejections and not allow_incomplete_identity))
    if rejected:
        if isinstance(rejection_reasons, list):
            rejection_reasons.extend(base_rejections)
            if not allow_incomplete_identity:
                rejection_reasons.extend(identity_rejections)
        return None
    identity = _identity_payload(
        fund_code=code_s,
        candidate=candidate_s,
        candidate_family=contract["candidate_family"],
        candidate_variant=contract["candidate_variant"],
        formula_version=version_s,
        alignment_mode=alignment_s,
        basket_fingerprint=basket_s,
        source_fingerprint=source_s,
        target_nav_date=target,
        capture_phase=capture_phase,
        display_policy_version=display_version,
        candidate_identity=identity_s,
        session_family=family,
        is_backfill=is_backfill,
    )
    obs_id = observation_id(**identity)
    row = {
        "schema_version": SCHEMA_VERSION,
        "id": obs_id,
        "observation_id": obs_id,
        "fund_code": code_s,
        "target_nav_date": target,
        "candidate": candidate_s,
        "candidate_family": contract["candidate_family"],
        "candidate_variant": contract["candidate_variant"],
        "formula_version": version_s,
        "alignment_mode": alignment_s,
        "basket_fingerprint": basket_s,
        "source_fingerprint": source_s,
        "candidate_identity": identity_s,
        "input_lineage": lineage,
        "independence_group": contract["independence_group"],
        "is_derived_candidate": contract["is_derived_candidate"],
        "identity_complete": identity_complete,
        "identity_status": identity_status,
        "estimate": estimate_f,
        "capture_phase": capture_phase,
        "session_family": family,
        "captured_at": captured,
        "recorded_at": recorded,
        "is_backfill": is_backfill,
        "display_policy_version": display_version,
        "eligible": eligible,
        "selected": selected,
        "official_known_at_capture": official_known_at_capture,
    }
    reasons = _text_list(gate_reasons)
    if reasons:
        row["gate_reasons"] = reasons
    health = _normalise_health(pipeline_health)
    if health:
        row["pipeline_health"] = health
    if legacy_id:
        row["legacy_observation_id"] = legacy_id
    return row


def make_observation_with_reasons(
    *,
    code,
    candidate,
    formula_version,
    candidate_family="",
    candidate_variant="",
    candidate_identity="",
    alignment_mode="",
    basket_fingerprint="",
    source_fingerprint="",
    input_lineage=(),
    target_nav_date,
    estimate,
    capture_phase,
    session_family,
    eligible,
    gate_reasons=(),
    pipeline_health=None,
    selected=False,
    display_policy_version="",
    captured_at=None,
    recorded_at=None,
    is_backfill=False,
    official_known_at_capture=False,
):
    """Build one observation and expose bounded, non-sensitive rejection reason codes.

    Returns ``(row | None, reasons)``.  The monitor producer relies on the reason
    codes so an unknown accounting family or incomplete identity cannot stop shadow
    sampling silently (the former ``row``-only wrapper was removed in 2026-10).
    """
    reasons = []
    row = _build_observation(
        code=code,
        candidate=candidate,
        formula_version=formula_version,
        candidate_family=candidate_family,
        candidate_variant=candidate_variant,
        candidate_identity=candidate_identity,
        alignment_mode=alignment_mode,
        basket_fingerprint=basket_fingerprint,
        source_fingerprint=source_fingerprint,
        input_lineage=input_lineage,
        target_nav_date=target_nav_date,
        estimate=estimate,
        capture_phase=capture_phase,
        session_family=session_family,
        eligible=eligible,
        gate_reasons=gate_reasons,
        pipeline_health=pipeline_health,
        selected=selected,
        display_policy_version=display_policy_version,
        captured_at=captured_at,
        recorded_at=recorded_at,
        is_backfill=is_backfill,
        official_known_at_capture=official_known_at_capture,
        rejection_reasons=reasons,
    )
    if row is None and not reasons:
        reasons.append("observation_rejected_unknown")
    return row, tuple(reasons)


_ROW_VALIDATION_CACHE_LIMIT = 4096
_ROW_VALIDATION_KEY_LIMIT = 8192
_ROW_VALIDATION_CACHE = OrderedDict()
_ROW_VALIDATION_CACHE_LOCK = RLock()
_ROW_VALIDATION_SCAN = ContextVar("ledger_validation_scan", default=None)
_STORE_VALIDATION_CACHE_LIMIT = 8
_STORE_VALIDATION_CACHE = OrderedDict()
_STORE_VALIDATION_CACHE_LOCK = RLock()
# 每次编码只产生局部迭代状态，可在线程间复用。键顺序变化至多导致重验，不会误命中；
# 原生类型/循环检查已在编码前完成，因此无需排序或重复检查循环引用。
_ROW_KEY_ENCODER = json.JSONEncoder(
    ensure_ascii=True, check_circular=False, allow_nan=False, separators=(",", ":"),
)


def _row_validation_key(row, code, paired):
    """仅为原生 JSON 值构造完整内容键，拒绝 tuple/子类等序列化后会变形的输入。"""
    if (type(row) is not dict or type(code) is not str or len(code) > 32
            or type(paired) is not bool):
        return None
    pending = [row]
    visited = 0
    text_size = 0
    while pending:
        value = pending.pop()
        visited += 1
        # 异常深度、循环引用和超大输入只退出加速路径，仍由原校验器判定。
        if visited > 512:
            return None
        value_type = type(value)
        if value_type is str:
            text_size += len(value)
            if text_size > _ROW_VALIDATION_KEY_LIMIT:
                return None
        elif value is None or value_type is bool or value_type is float:
            continue
        elif value_type is int:
            if value.bit_length() > 4096:
                return None
        elif value_type is dict:
            if len(value) + len(pending) + visited > 512:
                return None
            if any(type(key) is not str for key in value):
                return None
            text_size += sum(map(len, value))
            if text_size > _ROW_VALIDATION_KEY_LIMIT:
                return None
            pending.extend(value.values())
        elif value_type is list:
            if len(value) + len(pending) + visited > 512:
                return None
            pending.extend(value)
        else:
            return None
    try:
        payload = _ROW_KEY_ENCODER.encode([code, paired, row])
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
    return payload if len(payload) <= _ROW_VALIDATION_KEY_LIMIT else None


def _validate_observation(row, *, code="", paired=False) -> dict:
    """只复用完整内容相同的成功校验；返回独立顶层字典，不缓存业务对象。"""
    key = _row_validation_key(row, code, paired)
    scan = _ROW_VALIDATION_SCAN.get()
    if key is not None:
        with _ROW_VALIDATION_CACHE_LOCK:
            if key in _ROW_VALIDATION_CACHE:
                if scan is not None:
                    _ROW_VALIDATION_CACHE[key] = scan
                _ROW_VALIDATION_CACHE.move_to_end(key)
                return dict(row)
    result = _validate_observation_uncached(row, code=code, paired=paired)
    if key is not None:
        with _ROW_VALIDATION_CACHE_LOCK:
            if _ROW_VALIDATION_CACHE_LIMIT <= 0:
                return result
            if key not in _ROW_VALIDATION_CACHE:
                while len(_ROW_VALIDATION_CACHE) >= _ROW_VALIDATION_CACHE_LIMIT:
                    oldest = next(iter(_ROW_VALIDATION_CACHE))
                    # 整表顺序扫描超出容量时，保留本轮已复用/插入的前缀；尾部只校验，
                    # 避免 LRU 在每一轮把所有条目互相挤掉。未在本轮使用的旧键仍可淘汰。
                    if scan is not None and _ROW_VALIDATION_CACHE[oldest] is scan:
                        return result
                    _ROW_VALIDATION_CACHE.popitem(last=False)
            _ROW_VALIDATION_CACHE[key] = scan
            _ROW_VALIDATION_CACHE.move_to_end(key)
    return result


def _validate_observation_uncached(row, *, code="", paired=False) -> dict:
    if not isinstance(row, dict):
        raise LedgerError("账本 observation 不是 dict")
    allowed = {
        "schema_version", "id", "observation_id", "fund_code",
        "target_nav_date", "candidate", "candidate_family", "candidate_variant",
        "formula_version", "alignment_mode", "basket_fingerprint",
        "source_fingerprint", "candidate_identity", "input_lineage",
        "independence_group", "is_derived_candidate", "identity_complete", "identity_status",
        "estimate", "capture_phase", "session_family", "captured_at", "recorded_at",
        "is_backfill", "display_policy_version", "eligible", "selected",
        "official_known_at_capture", "gate_reasons", "pipeline_health",
        "legacy_observation_id",
    }
    if paired:
        allowed.update({"official", "diff", "paired_at"})
    unknown = set(row) - allowed
    if unknown:
        raise LedgerError(f"账本 observation 含未知字段:{sorted(unknown)}")
    for bool_key in (
        "eligible", "selected", "official_known_at_capture", "is_backfill",
        "is_derived_candidate", "identity_complete",
    ):
        if not isinstance(row.get(bool_key), bool):
            raise LedgerError(f"账本 observation.{bool_key} 不是 bool")
    status = row.get("identity_status")
    if status not in IDENTITY_STATUSES:
        raise LedgerError("账本 observation.identity_status 非法")
    if (
        (status in {IDENTITY_NATIVE_V2, IDENTITY_RECONSTRUCTED_V1}
         and row.get("identity_complete") is not True)
        or (status == IDENTITY_ARCHIVED_UNVERIFIED
            and row.get("identity_complete") is not False)
    ):
        raise LedgerError("账本 observation 身份状态自相矛盾")
    oversized = _oversized_identity_fields(
        (field, row.get(field)) for field in _IDENTITY_MAX_LEN
    )
    if oversized:
        # Never shorten a stored identity axis into a colliding value; refuse the row.
        raise LedgerError(f"账本 observation 身份字段超长:{sorted(oversized)}")
    rebuilt = _build_observation(
        code=code or "ledger",
        candidate=row.get("candidate"),
        formula_version=row.get("formula_version"),
        candidate_family=row.get("candidate_family"),
        candidate_variant=row.get("candidate_variant"),
        candidate_identity=row.get("candidate_identity"),
        alignment_mode=row.get("alignment_mode"),
        basket_fingerprint=row.get("basket_fingerprint"),
        source_fingerprint=row.get("source_fingerprint"),
        input_lineage=row.get("input_lineage"),
        target_nav_date=row.get("target_nav_date"),
        estimate=row.get("estimate"),
        capture_phase=row.get("capture_phase"),
        session_family=row.get("session_family"),
        eligible=row.get("eligible"),
        gate_reasons=row.get("gate_reasons"),
        pipeline_health=row.get("pipeline_health"),
        selected=row.get("selected"),
        display_policy_version=row.get("display_policy_version"),
        captured_at=row.get("captured_at"),
        recorded_at=row.get("recorded_at"),
        is_backfill=row.get("is_backfill"),
        official_known_at_capture=row.get("official_known_at_capture"),
        identity_status=status,
        legacy_observation_id=row.get("legacy_observation_id"),
        allow_incomplete_identity=(status == IDENTITY_ARCHIVED_UNVERIFIED),
    )
    if rebuilt is None or not _short_text(row.get("id"), max_len=400):
        raise LedgerError("账本 observation 缺少合法必填字段")
    canonical_fields = (
        "schema_version", "id", "observation_id", "fund_code", "target_nav_date",
        "candidate", "candidate_family", "candidate_variant", "formula_version",
        "alignment_mode", "basket_fingerprint", "source_fingerprint",
        "candidate_identity", "input_lineage", "independence_group", "is_derived_candidate",
        "identity_complete", "identity_status", "estimate", "capture_phase",
        "session_family", "captured_at", "recorded_at", "is_backfill",
        "display_policy_version", "eligible", "selected", "official_known_at_capture",
    )
    if any(row.get(key) != rebuilt.get(key) for key in canonical_fields):
        raise LedgerError("账本 observation 必填字段不是 canonical 值")
    if row.get("gate_reasons", []) != rebuilt.get("gate_reasons", []):
        raise LedgerError("账本 observation.gate_reasons 非法")
    if rebuilt.get("eligible") is True and rebuilt.get("gate_reasons"):
        raise LedgerError("账本 observation eligible 与 gate_reasons 自相矛盾")
    if row.get("pipeline_health", {}) != rebuilt.get("pipeline_health", {}):
        raise LedgerError("账本 observation.pipeline_health 非法")
    if row.get("legacy_observation_id", "") != rebuilt.get("legacy_observation_id", ""):
        raise LedgerError("账本 observation.legacy_observation_id 非法")
    out = dict(row)
    if safe_finite(out.get("estimate")) is None:
        raise LedgerError("账本 observation estimate 非有限")
    if paired:
        official = _finite_or_none(out.get("official"))
        diff = _finite_or_none(out.get("diff"))
        expected_diff = safe_finite(out["estimate"] - official) if official is not None else None
        paired_at = _timestamp(out.get("paired_at"))
        if (
            official is None or diff is None or expected_diff is None
            or out.get("official") != official or out.get("diff") != diff
            or diff != round(expected_diff, 6) or not paired_at
            or out.get("paired_at") != paired_at
            or out.get("official_known_at_capture") is not False
        ):
            raise LedgerError("账本 paired row 缺少合法 official/diff/paired_at")
    return out


def _validate_legacy_observation(row, *, code, paired=False) -> dict:
    """Strictly validate the v1 shape before deterministic in-memory migration."""
    if not isinstance(row, dict):
        raise LedgerError("v1 账本 observation 不是 dict")
    allowed = {
        "id", "target_nav_date", "candidate", "formula_version", "estimate",
        "capture_phase", "session_family", "captured_at", "eligible", "selected",
        "official_known_at_capture", "gate_reasons", "pipeline_health",
        "display_policy_version", "candidate_identity",
    }
    if paired:
        allowed.update({"official", "diff", "paired_at"})
    unknown = set(row) - allowed
    if unknown:
        raise LedgerError(f"v1 账本 observation 含未知字段:{sorted(unknown)}")
    for bool_key in ("eligible", "selected", "official_known_at_capture"):
        if not isinstance(row.get(bool_key), bool):
            raise LedgerError(f"v1 账本 observation.{bool_key} 不是 bool")
    # A v1 identity axis is migrated verbatim into the v2 identity, so an over-long value
    # must fail closed here instead of being shortened into a colliding one.
    for field, max_len in (
        ("id", _IDENTITY_MAX_LEN["legacy_observation_id"]),
        ("candidate", _IDENTITY_MAX_LEN["candidate"]),
        ("formula_version", _IDENTITY_MAX_LEN["formula_version"]),
        ("candidate_identity", 96),
        ("display_policy_version", 96),
    ):
        if row.get(field, "") != _short_text(row.get(field), max_len=max_len):
            raise LedgerError(f"v1 账本 observation.{field} 非法")
    code_s = _identity_text(code, max_len=_IDENTITY_MAX_LEN["fund_code"])
    if code_s is None:
        raise LedgerError("v1 账本 observation fund code 超长")
    candidate = _short_text(row.get("candidate"), max_len=_IDENTITY_MAX_LEN["candidate"])
    formula = _short_text(
        row.get("formula_version"), max_len=_IDENTITY_MAX_LEN["formula_version"],
    )
    target = _date(row.get("target_nav_date"))
    captured = _timestamp(row.get("captured_at"))
    estimate = _finite_or_none(row.get("estimate"))
    expected_id = "|".join((
        code_s, candidate, formula, target, str(row.get("capture_phase") or ""),
    ))
    if (
        not code_s or not candidate or not formula or not target or not captured
        or estimate is None or row.get("capture_phase") not in CAPTURE_PHASES
        or row.get("session_family") not in SESSION_FAMILIES
        or row.get("id") != expected_id
        or row.get("target_nav_date") != target
        or row.get("captured_at") != captured
        or row.get("estimate") != estimate
    ):
        raise LedgerError("v1 账本 observation 缺少合法必填字段")
    reasons = _text_list(row.get("gate_reasons"))
    if row.get("gate_reasons", []) != reasons:
        raise LedgerError("v1 账本 observation.gate_reasons 非法")
    if row.get("eligible") is True and reasons:
        raise LedgerError("账本 observation eligible 与 gate_reasons 自相矛盾")
    if row.get("pipeline_health", {}) != _normalise_health(row.get("pipeline_health")):
        raise LedgerError("v1 账本 observation.pipeline_health 非法")
    if paired:
        official = _finite_or_none(row.get("official"))
        diff = _finite_or_none(row.get("diff"))
        expected_diff = safe_finite(estimate - official) if official is not None else None
        paired_at = _timestamp(row.get("paired_at"))
        if (
            official is None or diff is None or expected_diff is None
            or row.get("official") != official or row.get("diff") != diff
            or diff != round(expected_diff, 6) or row.get("paired_at") != paired_at
            or row.get("official_known_at_capture") is not False
        ):
            raise LedgerError("v1 账本 paired row 非法")
    return row


def _legacy_migration_disposition(
    migrated, *, code, target_families, identity_complete,
) -> str:
    """Decide one legacy row's permanent migration disposition.

    ``target_families`` is the authorized migration plan (the exact current-portfolio
    target identity that preflight verified and the attestation binds).  Without a plan
    nothing can be verified, so every row is archived; a row whose fund is no longer in
    that plan has no live target identity at all and is archived forever, even if the
    fund is added back later.
    """
    if target_families is None:
        return MIGRATION_DISPOSITION_NO_PLAN
    family = target_families.get(code)
    if family is None:
        return MIGRATION_DISPOSITION_NOT_HELD
    if family not in SESSION_FAMILIES - {"unknown"}:
        return MIGRATION_DISPOSITION_UNRESOLVED_TARGET
    if not identity_complete:
        return MIGRATION_DISPOSITION_INCOMPLETE
    if not row_target_identity_matches(
        migrated, code=code, target_session_family=family,
    ):
        return MIGRATION_DISPOSITION_TARGET_MISMATCH
    return MIGRATION_DISPOSITION_RECONSTRUCTED


def _migrate_legacy_observation(
    row, *, code, paired=False, target_families=None,
) -> tuple[dict, str]:
    _validate_legacy_observation(row, code=code, paired=paired)
    health = row.get("pipeline_health") if isinstance(row.get("pipeline_health"), dict) else {}
    basket = _identity_text(
        health.get("basket_fingerprint"), max_len=_IDENTITY_MAX_LEN["basket_fingerprint"],
    )
    candidate_identity = _identity_text(
        row.get("candidate_identity"), max_len=_IDENTITY_MAX_LEN["candidate_identity"],
    )
    display_version = _identity_text(
        row.get("display_policy_version"),
        max_len=_IDENTITY_MAX_LEN["display_policy_version"],
    )
    if basket is None or candidate_identity is None or display_version is None:
        raise LedgerError("v1 账本 observation 身份字段超长,拒绝截断")
    candidate = row["candidate"]
    if not basket and candidate not in {"holding_top10", "holding_top10_amp"}:
        basket = "none"
    source, candidate_identity = _source_defaults(candidate, candidate_identity, basket)
    contract = candidate_contract(candidate, formula_version=row.get("formula_version"))
    alignment = (
        holding_alignment_mode_for(code)
        if contract.get("candidate_family") == "holding"
        else alignment_mode_for(code, row.get("session_family"))
    )
    complete = bool(
        alignment and basket and source and candidate_identity and display_version
        and row.get("session_family") != "unknown"
    )

    def _build(status):
        return _build_observation(
            code=code,
            candidate=candidate,
            formula_version=row.get("formula_version"),
            candidate_identity=candidate_identity,
            alignment_mode=alignment,
            basket_fingerprint=basket,
            source_fingerprint=source,
            target_nav_date=row.get("target_nav_date"),
            estimate=row.get("estimate"),
            capture_phase=row.get("capture_phase"),
            session_family=row.get("session_family"),
            eligible=row.get("eligible"),
            gate_reasons=row.get("gate_reasons"),
            pipeline_health=row.get("pipeline_health"),
            selected=row.get("selected"),
            display_policy_version=display_version,
            captured_at=row.get("captured_at"),
            recorded_at=row.get("captured_at"),
            is_backfill=False,
            official_known_at_capture=row.get("official_known_at_capture"),
            identity_status=status,
            legacy_observation_id=row.get("id"),
            allow_incomplete_identity=(status == IDENTITY_ARCHIVED_UNVERIFIED),
        )

    migrated = _build(
        IDENTITY_RECONSTRUCTED_V1 if complete else IDENTITY_ARCHIVED_UNVERIFIED,
    )
    if migrated is None:
        raise LedgerError("v1 账本 observation 无法安全迁移")
    disposition = _legacy_migration_disposition(
        migrated,
        code=code,
        target_families=target_families,
        identity_complete=complete,
    )
    if (
        disposition != MIGRATION_DISPOSITION_RECONSTRUCTED
        and migrated["identity_status"] != IDENTITY_ARCHIVED_UNVERIFIED
    ):
        migrated = _build(IDENTITY_ARCHIVED_UNVERIFIED)
        if migrated is None:
            raise LedgerError("v1 账本 observation 无法安全归档")
    if paired:
        migrated.update({
            "official": row["official"],
            "diff": row["diff"],
            "paired_at": row["paired_at"],
        })
    return migrated, disposition


def _canonical_producer_diagnostics(raw, *, observed_at=None) -> dict:
    """Validate one privacy-safe producer health snapshot.

    Only aggregate counters and fixed reason codes may enter the sidecar.  Fund
    identifiers, candidate rows and arbitrary diagnostic strings are rejected at
    this boundary rather than filtered after persistence.
    """
    if not isinstance(raw, dict):
        raise LedgerError("账本 producer_diagnostics 不是 dict")
    allowed = {"observed_at", "attempted", "accepted", "discarded", "discard_reasons"}
    unknown = set(raw) - allowed
    if unknown:
        raise LedgerError(f"账本 producer_diagnostics 含未知字段:{sorted(unknown)}")

    counts = {}
    for field in ("attempted", "accepted", "discarded"):
        value = raw.get(field)
        if (
            not isinstance(value, int) or isinstance(value, bool)
            or value < 0 or value > 1_000_000
        ):
            raise LedgerError(f"账本 producer_diagnostics.{field} 非法")
        counts[field] = value
    if counts["attempted"] != counts["accepted"] + counts["discarded"]:
        raise LedgerError("账本 producer_diagnostics 计数不守恒")

    raw_reasons = raw.get("discard_reasons")
    if not isinstance(raw_reasons, dict):
        raise LedgerError("账本 producer_diagnostics.discard_reasons 不是 dict")
    reasons = {}
    for reason, count in sorted(raw_reasons.items(), key=lambda item: str(item[0])):
        if not isinstance(reason, str) or reason not in PRODUCER_DISCARD_REASONS:
            raise LedgerError("账本 producer_diagnostics 含未知拒绝原因")
        if (
            not isinstance(count, int) or isinstance(count, bool)
            or count <= 0 or count > counts["discarded"]
        ):
            raise LedgerError("账本 producer_diagnostics 拒绝原因计数非法")
        reasons[reason] = count
    if bool(counts["discarded"]) != bool(reasons):
        raise LedgerError("账本 producer_diagnostics 拒绝原因与总数不一致")
    # Reasons are non-exclusive: one rejected observation may increment several fixed
    # reason counters, so the total may exceed ``discarded`` but may never under-cover it.
    if sum(reasons.values()) < counts["discarded"]:
        raise LedgerError("账本 producer_diagnostics 拒绝原因覆盖不足")

    timestamp = _timestamp(observed_at if observed_at is not None else raw.get("observed_at"))
    if not timestamp:
        raise LedgerError("账本 producer_diagnostics.observed_at 非法")
    return {
        "observed_at": timestamp,
        **counts,
        "discard_reasons": reasons,
    }


def _empty_store() -> dict:
    return {"_schema_version": SCHEMA_VERSION, "funds": {}}


def _validate_store(raw) -> dict:
    """整表结构每次校验，未变化行的重建由内容缓存复用。"""
    token = _ROW_VALIDATION_SCAN.set(object())
    try:
        with stage_timing.stage("ledger_validate", cpu_name="ledger_validate_cpu"):
            return _validate_store_uncached(raw)
    finally:
        _ROW_VALIDATION_SCAN.reset(token)


def _validate_store_uncached(raw) -> dict:
    """Validate the canonical schema-v2 store without coercion."""
    if not isinstance(raw, dict):
        raise LedgerError(f"账本顶层不是 dict(实为 {type(raw).__name__})")
    if raw.get("_schema_version") != SCHEMA_VERSION:
        raise LedgerError(f"账本 schema 不兼容:{raw.get('_schema_version')!r}")
    unknown_top = set(raw) - {
        "_schema_version", "collector_started_at", "producer_diagnostics", "funds",
    }
    if unknown_top:
        raise LedgerError(f"账本顶层含未知字段:{sorted(unknown_top)}")
    funds = raw.get("funds")
    if not isinstance(funds, dict):
        raise LedgerError("账本 funds 不是 dict")
    for code, entry in funds.items():
        canonical_code = _short_text(code, max_len=32)
        if (
            not canonical_code
            or canonical_code != code
            or "|" in canonical_code
            or not isinstance(entry, dict)
        ):
            raise LedgerError("账本 fund key/entry 非法")
        unknown_entry = set(entry) - {"pending", "paired"}
        if unknown_entry:
            raise LedgerError(f"账本 {code} 含未知字段:{sorted(unknown_entry)}")
        seen_ids = set()
        paired_counts = {}
        for field, paired in (("pending", False), ("paired", True)):
            rows = entry.get(field, [])
            if not isinstance(rows, list):
                raise LedgerError(f"账本 {code}.{field} 不是 list")
            if not paired and len(rows) > PENDING_CAP_PER_FUND:
                raise LedgerError(f"账本 {code}.pending 超出容量上限")
            for row in rows:
                _validate_observation(row, code=code, paired=paired)
                row_id = row.get("id")
                if row_id in seen_ids:
                    raise LedgerError(f"账本 {code} 含重复 observation.id")
                seen_ids.add(row_id)
                if paired:
                    identity = (
                        row.get("candidate_family"), row.get("candidate_variant"),
                        row.get("formula_version"), row.get("alignment_mode"),
                        row.get("basket_fingerprint"), row.get("source_fingerprint"),
                    )
                    paired_counts[identity] = paired_counts.get(identity, 0) + 1
        if any(count > PAIR_CAP_PER_CANDIDATE for count in paired_counts.values()):
            raise LedgerError(f"账本 {code}.paired 超出单候选容量上限")
    started = raw.get("collector_started_at")
    if started is not None:
        canonical_started = _timestamp(started)
        if not canonical_started or started != canonical_started:
            raise LedgerError("账本 collector_started_at 非法")
    if "producer_diagnostics" in raw:
        canonical_diagnostics = _canonical_producer_diagnostics(raw["producer_diagnostics"])
        if raw["producer_diagnostics"] != canonical_diagnostics:
            raise LedgerError("账本 producer_diagnostics 不是 canonical 值")
    return raw


def _validate_legacy_store(raw) -> dict:
    if not isinstance(raw, dict):
        raise LedgerError(f"v1 账本顶层不是 dict(实为 {type(raw).__name__})")
    if raw.get("_schema_version") != LEGACY_SCHEMA_VERSION:
        raise LedgerError(f"账本 schema 不兼容:{raw.get('_schema_version')!r}")
    unknown_top = set(raw) - {"_schema_version", "collector_started_at", "funds"}
    if unknown_top:
        raise LedgerError(f"v1 账本顶层含未知字段:{sorted(unknown_top)}")
    funds = raw.get("funds")
    if not isinstance(funds, dict):
        raise LedgerError("v1 账本 funds 不是 dict")
    for code, entry in funds.items():
        canonical_code = _short_text(code, max_len=32)
        if (
            not canonical_code or canonical_code != code or "|" in canonical_code
            or not isinstance(entry, dict)
        ):
            raise LedgerError("v1 账本 fund key/entry 非法")
        if set(entry) - {"pending", "paired"}:
            raise LedgerError(f"v1 账本 {code} 含未知字段")
        seen_ids = set()
        paired_counts = {}
        for field, paired in (("pending", False), ("paired", True)):
            rows = entry.get(field, [])
            if not isinstance(rows, list):
                raise LedgerError(f"v1 账本 {code}.{field} 不是 list")
            if not paired and len(rows) > PENDING_CAP_PER_FUND:
                raise LedgerError(f"v1 账本 {code}.pending 超出容量上限")
            for row in rows:
                _validate_legacy_observation(row, code=code, paired=paired)
                if row["id"] in seen_ids:
                    raise LedgerError(f"v1 账本 {code} 含重复 observation.id")
                seen_ids.add(row["id"])
                if paired:
                    candidate = row.get("candidate")
                    paired_counts[candidate] = paired_counts.get(candidate, 0) + 1
        if any(count > PAIR_CAP_PER_CANDIDATE for count in paired_counts.values()):
            raise LedgerError(f"v1 账本 {code}.paired 超出单候选容量上限")
    started = raw.get("collector_started_at")
    if started is not None and started != _timestamp(started):
        raise LedgerError("v1 账本 collector_started_at 非法")
    return raw


def _new_migration_info(migrated=False) -> dict:
    return {
        "migrated": migrated,
        "dispositions": {name: 0 for name in MIGRATION_DISPOSITIONS},
    }


def _migrate_legacy_store(raw, *, target_families=None) -> tuple[dict, dict]:
    _validate_legacy_store(raw)
    migrated = _empty_store()
    info = _new_migration_info(migrated=True)
    counts = info["dispositions"]
    if raw.get("collector_started_at"):
        migrated["collector_started_at"] = raw["collector_started_at"]
    for code, entry in raw["funds"].items():
        rows = {"pending": [], "paired": []}
        for field, paired in (("pending", False), ("paired", True)):
            for row in entry.get(field, []):
                row_out, disposition = _migrate_legacy_observation(
                    row, code=code, paired=paired, target_families=target_families,
                )
                counts[disposition] += 1
                rows[field].append(row_out)
        migrated["funds"][code] = rows
    return _validate_store(migrated), info


def _peek_schema_version(payload: bytes):
    """Read only the declared schema version; malformed input stays ``None``.

    A ``None`` here never means "accepted": the caller still parses the same bytes with
    ``_store_from_bytes``, which raises the canonical unreadable/incompatible error.
    """
    try:
        with stage_timing.stage("ledger_parse"):
            raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw.get("_schema_version") if isinstance(raw, dict) else None


def _validated_store_from_v2_bytes(payload: bytes, raw: dict) -> dict:
    """复用与确切字节绑定的整表成功证明，返回本轮新解析出的独立对象。

    摘要只在完整 ``_validate_store`` 成功后登记；任何字节变化都会重新走整表校验。
    缓存不保存业务对象，避免调用方修改共享引用后污染后续读取。
    """
    digest = hashlib.sha256(payload).digest()
    with _STORE_VALIDATION_CACHE_LOCK:
        if digest in _STORE_VALIDATION_CACHE:
            _STORE_VALIDATION_CACHE.move_to_end(digest)
            return raw
    validated = _validate_store(raw)
    with _STORE_VALIDATION_CACHE_LOCK:
        if _STORE_VALIDATION_CACHE_LIMIT <= 0:
            return validated
        _STORE_VALIDATION_CACHE[digest] = None
        _STORE_VALIDATION_CACHE.move_to_end(digest)
        while len(_STORE_VALIDATION_CACHE) > _STORE_VALIDATION_CACHE_LIMIT:
            _STORE_VALIDATION_CACHE.popitem(last=False)
    return validated


def _store_from_bytes(payload: bytes, *, label="账本内容", target_families=None):
    """Parse/migrate one already-read byte snapshot; no second filesystem read."""
    try:
        with stage_timing.stage("ledger_parse"):
            raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerError(f"{label}不可读/损坏,拒绝覆盖:{exc}") from exc
    schema = raw.get("_schema_version") if isinstance(raw, dict) else None
    if schema == SCHEMA_VERSION:
        return _validated_store_from_v2_bytes(payload, raw), _new_migration_info()
    if schema == LEGACY_SCHEMA_VERSION:
        return _migrate_legacy_store(raw, target_families=target_families)
    raise LedgerError(f"账本 schema 不兼容:{schema!r}")


def _read_store(path=DEFAULT_PATH, *, missing_ok=True):
    """Path-based archive-only load; it deliberately has no migration-plan parameter.

    Only ``flush_observations`` (holding the transaction lock and an attestation) and
    ``inspect_migration_plan`` (counts only) may run a plan-aware migration, and both do
    it from bytes they already hold.  Keeping the plan out of this helper means the public
    path readers have no argument to forward even by accident.
    """
    store_path = Path(path)
    from core.valuation import ledger_v3
    v3_root = ledger_v3.directory(store_path)
    if ledger_v3.rollback_state_path(store_path).exists():
        raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
    if v3_root.exists():
        if store_path.exists():
            raise LedgerError("新旧证据账本同时存在；停全部写者后执行迁移 --resume 对账")
        store = ledger_v3.read_store(v3_root)
        return store, {**_new_migration_info(), "source_schema_version": 3}
    try:
        payload = store_path.read_bytes()
    except FileNotFoundError as exc:
        if ledger_v3.rollback_state_path(store_path).exists():
            raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复") from exc
        if missing_ok:
            return _empty_store(), _new_migration_info()
        raise LedgerError(f"账本 {store_path} 不存在,无法执行迁移预检") from exc
    except OSError as exc:
        raise LedgerError(f"账本 {store_path} 不可读/损坏,拒绝覆盖:{exc}") from exc
    return _store_from_bytes(payload, label=f"账本 {store_path} ")


def migration_attestation_payload(
    backup_bytes: bytes,
    backup_store: dict,
    *,
    identity_fingerprint: str,
    target_families: dict,
    archive_legacy: bool = False,
) -> dict:
    """Canonical proof that dynamic v1 preflight covered mode and target identity.

    The proof carries the verified migration plan itself, so the shared first-write gate
    can apply exactly the per-fund disposition that preflight reviewed instead of
    re-deriving "who is held" from whatever the portfolio looks like at write time.  The
    plan is bound cryptographically: an edited ``target_families`` no longer hashes to the
    ``identity_fingerprint`` the writer must present, so tampering fails closed.
    """
    from core.valuation import nav_alignment

    identity = _validate_migration_identity_fingerprint(identity_fingerprint)
    families = _canonical_target_families(target_families)
    if migration_identity_fingerprint(families) != identity:
        raise LedgerError("schema-v1 迁移计划与 identity fingerprint 不一致")
    if not isinstance(archive_legacy, bool):
        raise LedgerError("schema-v1 archive_legacy 必须为 bool")
    payload = {
        "schema": MIGRATION_ATTESTATION_SCHEMA,
        "backup_sha256": hashlib.sha256(backup_bytes).hexdigest(),
        "collector_started_at": backup_store.get("collector_started_at"),
        "identity_fingerprint": identity,
        "target_families": families,
        "nav_day_mode_contract": nav_alignment.us_nav_day_mode_contract_fingerprint(),
        "latest_nav_day_mode_change_at": nav_alignment.latest_us_nav_day_mode_change_at(),
    }
    if archive_legacy:
        payload["archive_legacy"] = True
    return payload


def migration_attestation_path(backup_path: Path, identity_fingerprint: str) -> Path:
    """Derive an immutable attestation name for mode and target identity."""
    from core.valuation import nav_alignment

    backup = Path(backup_path)
    mode_fingerprint = nav_alignment.us_nav_day_mode_contract_fingerprint().rsplit(":", 1)[-1]
    identity = _validate_migration_identity_fingerprint(identity_fingerprint)
    identity_suffix = identity.rsplit(":", 1)[-1]
    return backup.with_name(
        f"{backup.name}.preflight-ok-{_MIGRATION_ATTESTATION_NAME_TAG}"
        f"-{mode_fingerprint}-{identity_suffix}.json",
    )


def target_market_families_for_portfolio(portfolio_rows, cache) -> dict[str, str]:
    """Classify the complete current portfolio using the shared target contract.

    The migration proof must cover funds that have no legacy evidence rows yet.  Keep
    the portfolio-to-strategy projection here so the preflight and monitor cannot
    silently drift in how they derive labels or read a malformed cache entry.
    """
    if not isinstance(portfolio_rows, (list, tuple)):
        raise LedgerError("schema-v1 preflight portfolio identity 非法")
    cache = cache if isinstance(cache, dict) else {}
    families = {}
    for item in portfolio_rows:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if not isinstance(code, str) or not code.strip():
            continue
        code = code.strip()
        if code in families:
            raise LedgerError("schema-v1 preflight portfolio 含重复基金代码")
        labels = []
        name = item.get("name")
        # ``monitor_service`` may project a missing name to the code.  That
        # synthetic value must not change the identity relative to preflight's
        # raw funds.json view.
        name_repaired = item.get(NAME_REPAIRED_FLAG) is True
        if not name_repaired and isinstance(name, str) and name.strip():
            labels.append(name.strip())
        if item.get("market_group") == "海外":
            labels.append("QDII")
        entry = cache.get(code)
        strategy = entry.get("strategy") if isinstance(entry, dict) else None
        families[code] = target_market_contract_for(
            code,
            strategy=strategy,
            fund_labels=labels,
        )["session_family"]
    return families


def _validate_migration_identity_fingerprint(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        re.escape(MIGRATION_IDENTITY_PREFIX) + r"[0-9a-f]{64}",
        value,
    ):
        raise LedgerError("schema-v1 preflight identity fingerprint 非法")
    return value


def _canonical_target_families(target_families) -> dict[str, str]:
    """Validate one migration plan without normalising anything into a legal value."""
    if not isinstance(target_families, dict):
        raise LedgerError("schema-v1 preflight target identity 非法")
    normalized = {}
    for code, family in target_families.items():
        # ★ Truncating or silently trimming an over-long / padded dirty value (``
        # classify_fund_row`` only requires a non-empty string, so such a row stays in the
        # business view) would let its tail change without changing the proof, i.e. an old
        # attestation would survive a real identity change.  Both axes therefore go through
        # the fail-closed identity helper *and* an explicit equality check: a value is only
        # accepted when it is already canonical (no surrounding whitespace, within cap).
        # ``_validate_store`` fails closed on exactly this shape for ledger fund keys; keep
        # the migration digest on the same contract.
        code_s = _identity_text(code, max_len=_IDENTITY_MAX_LEN["fund_code"])
        family_s = _identity_text(family, max_len=_SESSION_FAMILY_MAX_LEN)
        if (
            not code_s
            or code_s != code
            or not family_s
            or family_s != family
            or family_s not in SESSION_FAMILIES
        ):
            raise LedgerError("schema-v1 preflight target identity 字段非法")
        if code_s in normalized:
            raise LedgerError("schema-v1 preflight target identity 含重复基金代码")
        normalized[code_s] = family_s
    return dict(sorted(normalized.items()))


def migration_identity_fingerprint(target_families: dict[str, str]) -> str:
    """Stable digest of the current portfolio/cache target-market identity."""
    normalized = _canonical_target_families(target_families)
    encoded = json.dumps(
        {"target_families": normalized},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return MIGRATION_IDENTITY_PREFIX + hashlib.sha256(encoded).hexdigest()


def _require_exact_v1_backup(
    store_path: Path,
    live_bytes: bytes,
    backup_path=None,
    identity_fingerprint=None,
) -> dict[str, str] | None:
    """Require exact v1 backup plus a matching dynamic-preflight attestation.

    Both monitor and standalone A1 producers eventually call ``flush_observations``.
    Keeping the guard at that shared write boundary prevents an ordinary dashboard
    refresh from migrating the sidecar before the deployment preflight/backup has
    happened.  Once the live sidecar is v2 this migration-only check is skipped.

    Returns the attested plan, or None for an explicitly attested archive-all migration.
    Archive-all retains every legacy row as unverified and never promotes old evidence.
    """
    configured = backup_path
    if configured is None:
        configured = os.environ.get(MIGRATION_BACKUP_ENV)
    if not isinstance(configured, (str, os.PathLike)) or not str(configured):
        raise LedgerError(
            f"schema-v1 首写缺 {MIGRATION_BACKUP_ENV} 备份路径,拒绝迁移",
        )
    configured_identity = identity_fingerprint
    if configured_identity is None:
        configured_identity = os.environ.get(MIGRATION_IDENTITY_ENV)
    if configured_identity is None:
        raise LedgerError(
            f"schema-v1 首写缺 {MIGRATION_IDENTITY_ENV} 身份指纹,拒绝迁移",
        )
    configured_identity = _validate_migration_identity_fingerprint(configured_identity)
    backup = Path(configured)
    if store_path.resolve(strict=False) == backup.resolve(strict=False):
        raise LedgerError("schema-v1 迁移备份路径不得与 live ledger 相同")
    try:
        backup_bytes = backup.read_bytes()
    except (OSError, FileNotFoundError) as exc:
        raise LedgerError("schema-v1 迁移备份不存在或不可读") from exc
    try:
        backup_raw = json.loads(backup_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerError("schema-v1 迁移备份损坏") from exc
    if (
        not isinstance(backup_raw, dict)
        or backup_raw.get("_schema_version") != LEGACY_SCHEMA_VERSION
    ):
        raise LedgerError("迁移备份不是 schema-v1 ledger")
    _validate_legacy_store(backup_raw)
    if not secrets.compare_digest(
        hashlib.sha256(live_bytes).digest(),
        hashlib.sha256(backup_bytes).digest(),
    ):
        raise LedgerError("schema-v1 live ledger 与迁移备份不一致,拒绝覆盖")
    attestation = migration_attestation_path(backup, configured_identity)
    try:
        attested = json.loads(attestation.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LedgerError("schema-v1 首写缺合法 preflight attestation") from exc
    if not isinstance(attested, dict):
        raise LedgerError("schema-v1 preflight attestation 形状非法")
    # A tampered plan cannot reproduce the fingerprint the writer must present, so this
    # rebuild raises before the payload comparison; the comparison then covers every other
    # attested field, including the versioned ``schema``.
    families = _canonical_target_families(attested.get("target_families"))
    expected = migration_attestation_payload(
        backup_bytes,
        backup_raw,
        identity_fingerprint=configured_identity,
        target_families=families,
        archive_legacy=attested.get("archive_legacy", False),
    )
    if attested != expected:
        raise LedgerError("schema-v1 preflight attestation 与当前迁移契约不一致")
    return None if attested.get("archive_legacy") is True else families


def read_store(path=DEFAULT_PATH) -> dict:
    """Strict read-only loader; legacy v1 rows are archived, never promoted.

    A public read is not an authorization, so it takes no migration plan at all: every
    v1 row it returns is ``archived_unverified`` / ``identity_complete=False``.  Only the
    attested first write (``flush_observations``) may turn v1 rows into formal evidence.
    Preflight reviews a plan through ``inspect_migration_plan``, which returns counts
    instead of consumable rows, so offline replay, CI or a future caller has no entry
    point that upgrades evidence without a backup and an attestation.
    """
    store, _info = _read_store(path)
    return store


def read_store_with_meta(path=DEFAULT_PATH) -> tuple[dict, dict]:
    """Strict read-only loader plus bounded migration diagnostics.

    Deployment preflight must prove that it inspected a real schema-v1 backup,
    not an absent file or an already-migrated schema-v2 sidecar.  Keep that
    distinction inside the ledger parser so callers never duplicate a looser
    JSON/schema check.  The returned metadata contains counts only; it cannot
    expose fund identities or row payloads in cron logs.  Like ``read_store`` this
    entry point has no migration plan, so every migrated row stays archived.
    """
    return _store_meta(*_read_store(path, missing_ok=False))


def read_store_bytes_with_meta(payload: bytes) -> tuple[dict, dict]:
    """``read_store_with_meta`` bound to one caller-held byte snapshot.

    The migration attestation proves ``sha256(backup_bytes)``.  A caller that hashes
    one read and inspects another could check an old store while attesting new bytes,
    so the preflight reads the backup once and parses that exact snapshot here.
    """
    return _store_meta(*_store_from_bytes(payload, label="账本内容"))


def inspect_migration_plan(payload: bytes, *, target_families, archive_legacy=False) -> dict:
    """Dry-run one migration plan through the first write's own disposition logic.

    Preflight has to review the exact plan it is about to attest, so it reuses the
    per-row disposition ``flush_observations`` will apply instead of a parallel check
    that could drift.  A preflight is not an authorization, though: returning the
    migrated rows would hand an ordinary caller ready-to-consume ``reconstructed_v1``
    evidence with no backup and no attestation.  The rows are therefore dropped here and
    only bounded counts plus the v1 collector identity leave this function.

    A current target plan is always validated. Explicit archive_legacy=True instead
    leaves every legacy row unverified; it cannot silently downgrade a reconstruction.
    """
    families = _canonical_target_families(target_families)
    if not isinstance(archive_legacy, bool):
        raise LedgerError("schema-v1 archive_legacy 必须为 bool")
    store, info = _store_from_bytes(
        payload, label="账本内容", target_families=None if archive_legacy else families,
    )
    _rows, meta = _store_meta(store, info)
    return {
        "collector_started_at": store.get("collector_started_at"),
        "migration": meta,
    }


def _store_meta(store: dict, migration_info: dict) -> tuple[dict, dict]:
    migrated = migration_info["migrated"]
    source_schema = migration_info.get("source_schema_version", LEGACY_SCHEMA_VERSION if migrated else SCHEMA_VERSION)

    pending_rows = 0
    paired_rows = 0
    reconstructed_rows = 0
    archived_rows = 0
    for entry in store["funds"].values():
        for field in ("pending", "paired"):
            rows = entry.get(field, [])
            if field == "pending":
                pending_rows += len(rows)
            else:
                paired_rows += len(rows)
            for row in rows:
                if row.get("identity_status") == IDENTITY_RECONSTRUCTED_V1:
                    reconstructed_rows += 1
                elif row.get("identity_status") == IDENTITY_ARCHIVED_UNVERIFIED:
                    archived_rows += 1
    return store, {
        "source_schema_version": source_schema,
        "target_schema_version": SCHEMA_VERSION,
        "migrated_in_memory": migrated,
        "fund_count": len(store["funds"]),
        "pending_rows": pending_rows,
        "paired_rows": paired_rows,
        "reconstructed_rows": reconstructed_rows,
        "archived_unverified_rows": archived_rows,
        # Fixed reason codes with counts only; safe for cron summaries.
        "migration_dispositions": dict(migration_info["dispositions"]),
    }


@contextmanager
def _transaction_lock(path: Path):
    """分别记录取得事务锁前的等待和持锁处理时间。"""
    started = time.perf_counter()
    with _transaction_lock_impl(path):
        stage_timing.record_stage("ledger_lock_wait", (time.perf_counter() - started) * 1000)
        with stage_timing.stage("ledger_lock_hold"):
            yield


@contextmanager
def _transaction_lock_impl(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _PROCESS_LOCK:
        handle = None
        try:
            handle = lock_path.open("a+", encoding="utf-8")
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield
        finally:
            if handle is not None:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                handle.close()


def _atomic_dump(path: Path, store: dict) -> None:
    temp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with stage_timing.stage("ledger_serialize"):
            payload = json.dumps(store, ensure_ascii=False, indent=2, allow_nan=False)
        with stage_timing.stage("ledger_persist"):
            with temp.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def official_rates_from_cache(cache) -> dict[str, dict[str, float]]:
    """Extract already-paired official rates; no IO and no inference from current ``actual``."""
    out = {}
    if not isinstance(cache, dict):
        return out
    for code, entry in cache.items():
        if str(code).startswith("_") or not isinstance(entry, dict):
            continue
        per_code = {}
        conflicting_dates = set()
        history = entry.get("error_history")
        if not isinstance(history, list):
            continue
        for row in history:
            if not isinstance(row, dict):
                continue
            date_s = _date(row.get("date"))
            official = _finite_or_none(row.get("official"))
            if not date_s or official is None or date_s in conflicting_dates:
                continue
            previous = per_code.get(date_s)
            if previous is not None and abs(previous - official) > 1e-9:
                # Duplicate date with contradictory outcomes is not an authoritative label.
                per_code.pop(date_s, None)
                conflicting_dates.add(date_s)
            else:
                per_code[date_s] = official
        if per_code:
            out[str(code)] = per_code
    return out


def known_official_dates(cache) -> dict[str, frozenset[str]]:
    """Freeze cycle-start known outcomes, including current actual and paired history.

    A 批(方案 §3.2「旁路零前视」):除已配 history 与 ``actual.date`` 外,还并入 actual 已证实的
    全部官净日 —— 多日窗口的每个键(含涨幅冲突 / 不可用的 None 日)与 ``base_date``。这些日期
    只表达「结果已知」;``official_rates_from_cache`` 仍只输出通过配对链的标签,不把窗口当标签。
    """
    rates = official_rates_from_cache(cache)
    out = {code: set(per_code) for code, per_code in rates.items()}
    if isinstance(cache, dict):
        for code, entry in cache.items():
            if str(code).startswith("_"):
                continue
            actual = entry.get("actual") if isinstance(entry, dict) else None
            date_s = _date(actual.get("date")) if isinstance(actual, dict) else ""
            if date_s:
                out.setdefault(str(code), set()).add(date_s)
            for compact in official_window.known_dates(actual):
                out.setdefault(str(code), set()).add(f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}")
    return {code: frozenset(dates) for code, dates in out.items()}


def _pair_loaded_pending(
    store,
    official_rates,
    paired_at,
    *,
    candidate_scope=None,
) -> int:
    paired_count = 0
    funds = store["funds"]
    for code, entry in funds.items():
        pending = entry.get("pending", [])
        paired = entry.get("paired", [])
        existing_paired = {row.get("id") for row in paired if isinstance(row, dict)}
        keep = []
        rates = official_rates.get(code) if isinstance(official_rates, dict) else None
        rates = rates if isinstance(rates, dict) else {}
        for row in pending:
            if candidate_scope is not None and row.get("candidate") not in candidate_scope:
                keep.append(row)
                continue
            official = _finite_or_none(rates.get(row.get("target_nav_date")))
            # Both phases are legitimate pre-outcome predictions.  Main 0A consumes only
            # session_closed; paired in_progress rows stay segmented for a future, explicitly
            # labelled intraday experiment and never leak into the primary policy.
            can_pair = row.get("official_known_at_capture") is False and official is not None
            if not can_pair:
                keep.append(row)
                continue
            if row.get("id") in existing_paired:
                continue
            diff = safe_finite(row["estimate"] - official)
            if diff is None:
                keep.append(row)
                continue
            paired_row = dict(row)
            paired_row.update({
                "official": round(official, 6),
                "diff": round(diff, 6),
                "paired_at": paired_at,
            })
            paired.append(paired_row)
            existing_paired.add(row.get("id"))
            paired_count += 1
        # Retain each fully versioned variant independently.  A formula/alignment/source
        # upgrade must not evict or merge evidence from its predecessor.
        grouped = {}
        for row in sorted(paired, key=lambda item: (item.get("target_nav_date") or "", item.get("captured_at") or "")):
            identity = (
                row.get("candidate_family") or "",
                row.get("candidate_variant") or "",
                row.get("formula_version") or "",
                row.get("alignment_mode") or "",
                row.get("basket_fingerprint") or "",
                row.get("source_fingerprint") or "",
            )
            grouped.setdefault(identity, []).append(row)
        retained = []
        for identity in sorted(grouped):
            rows = grouped[identity]
            session_closed = [
                row
                for row in rows
                if row.get("capture_phase") == CAPTURE_PHASE_SESSION_CLOSED
            ][-PAIR_CAP_PER_CANDIDATE:]
            remaining = PAIR_CAP_PER_CANDIDATE - len(session_closed)
            in_progress = [
                row
                for row in rows
                if row.get("capture_phase") == CAPTURE_PHASE_IN_PROGRESS
            ]
            if remaining:
                session_closed.extend(in_progress[-remaining:])
            retained.extend(sorted(
                session_closed,
                key=lambda item: (
                    item.get("target_nav_date") or "",
                    item.get("captured_at") or "",
                ),
            ))
        entry["paired"] = retained
        entry["pending"] = keep[-PENDING_CAP_PER_FUND:]
    return paired_count


def _substantive_observation(row):
    """Comparable payload for duplicate suppression.

    ``captured_at`` and monotonically increasing quote age alone do not create new evidence.
    A threshold crossing still updates because ``eligible`` / gate reasons /
    ``freshness_gate_passed`` change at the same time.  This keeps the independent sidecar
    from atomically rewriting on every monitor tick after a session has frozen.
    """
    comparable = {
        key: value for key, value in row.items()
        if key not in {"captured_at", "recorded_at"}
    }
    health = comparable.get("pipeline_health")
    if isinstance(health, dict) and "quote_age_seconds" in health:
        health = dict(health)
        health.pop("quote_age_seconds", None)
        if health:
            comparable["pipeline_health"] = health
        else:
            comparable.pop("pipeline_health", None)
    return comparable


def _gate_state_observation(row):
    """Comparable gate/identity state, excluding a live estimate's routine price movement."""
    comparable = _substantive_observation(row)
    comparable.pop("estimate", None)
    return comparable


def _elapsed_capture_seconds(newer, older):
    try:
        new_dt = datetime.fromisoformat(str(newer).replace("Z", "+00:00"))
        old_dt = datetime.fromisoformat(str(older).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return (new_dt - old_dt).total_seconds()


def _merge_observation(entry, row, paired_ids) -> str:
    """把一条观测并入单只基金的 pending(单文件与 v3 分片共用的唯一合并规则)。

    返回 ``"added"`` / ``"updated"`` / ``""``(重复或不该覆盖，无变化)。已配对的同一 id 不回到 pending;
    同 id 只在实质变化且不更旧时覆盖，盘中槽另需门控状态变化或满 15 分钟。调用方保证 ``entry["pending"]`` 存在。
    """
    if row["id"] in paired_ids:
        return ""
    pending = entry["pending"]
    by_id = {item.get("id"): idx for idx, item in enumerate(pending) if isinstance(item, dict)}
    if row["id"] in by_id:
        old = pending[by_id[row["id"]]]
        substantive_changed = (
            _substantive_observation(row) != _substantive_observation(old)
        )
        newer_or_equal = (
            str(row.get("captured_at") or "") >= str(old.get("captured_at") or "")
        )
        gate_state_changed = (
            _gate_state_observation(row) != _gate_state_observation(old)
        )
        elapsed = _elapsed_capture_seconds(
            row.get("captured_at"), old.get("captured_at"),
        )
        live_refresh_due = bool(
            row.get("capture_phase") == CAPTURE_PHASE_IN_PROGRESS
            and elapsed is not None
            and elapsed >= IN_PROGRESS_UPDATE_INTERVAL_SECONDS
        )
        if (
            substantive_changed
            and newer_or_equal
            and (
                row.get("capture_phase") != CAPTURE_PHASE_IN_PROGRESS
                or gate_state_changed
                or live_refresh_due
            )
        ):
            pending[by_id[row["id"]]] = row
            return "updated"
        return ""
    pending.append(row)
    pending.sort(key=lambda item: (item.get("target_nav_date") or "", item.get("captured_at") or ""))
    entry["pending"] = pending[-PENDING_CAP_PER_FUND:]
    return "added"


# 迟到核对时盘上官净读不出来的基金：无法证明观测早于官净，本批整只不收(下一轮同 id 重采)。
_COMMITTED_UNVERIFIED = object()


def _observations_change_pending(pending, rows, paired_ids) -> bool:
    """在 pending 副本上试合并：本批观测会不会新增或覆盖账本行。不改入参。"""
    scratch = {"pending": list(pending)}
    return any(_merge_observation(scratch, row, paired_ids) for row in rows)


def _screen_late_observations(clean, known_official_dates, pending_state):
    """写权周期的迟到核对，在账本锁内调用，只用锁外已读好的盘上官净日(锁内绝不读缓存)。

    ``known_official_dates``:``{code: frozenset(YYYY-MM-DD) | _COMMITTED_UNVERIFIED}``,只含已读盘的基金;
    ``pending_state(code)`` 返回该基金当前 ``(pending, paired_ids)``。逐只:

    * 已读盘：目标净值日官净已落盘的观测丢弃(late),读盘失败的整只丢弃(unverified);
    * 未读盘且本批会改动账本：整只延后(needs_probe),调用方放锁读盘后再来一轮;
    * 未读盘且本批全是重复(不改账本):照常合并(空操作),不必读盘。

    返回 ``(保序的剩余观测, needs_probe, late, unverified)``。
    """
    by_code = {}
    for code, row in clean:
        by_code.setdefault(code, []).append(row)
    verdict = {}
    needs_probe = []
    late = unverified = 0
    for code, rows in by_code.items():
        known = known_official_dates.get(code)
        if known is None:
            pending, paired_ids = pending_state(code)
            if _observations_change_pending(pending, rows, paired_ids):
                needs_probe.append(code)
                verdict[code] = None
            else:
                verdict[code] = frozenset()
        elif known is _COMMITTED_UNVERIFIED:
            unverified += len(rows)
            verdict[code] = None
        else:
            late += sum(1 for row in rows if row.get("target_nav_date") in known)
            verdict[code] = known
    kept = [
        (code, row) for code, row in clean
        if verdict[code] is not None and row.get("target_nav_date") not in verdict[code]
    ]
    return kept, needs_probe, late, unverified


def _probe_committed_official_dates(reader, codes) -> dict:
    """账本锁外读盘上已提交的官净日。读不出或返回值不合规的基金记为核对失败，不猜成「没有官净」。"""
    codes = tuple(sorted(set(codes)))
    try:
        raw = reader(codes)
        if not isinstance(raw, Mapping):
            raise LedgerError("盘上官净核对结果不是映射")
    except Exception:  # noqa: BLE001 — 核对失败按「不能证明早于官净」处理，不连累其它基金的观测
        return {code: _COMMITTED_UNVERIFIED for code in codes}
    out = {}
    for code in codes:
        dates = raw.get(code, ())
        if isinstance(dates, (str, bytes)) or not isinstance(dates, (set, frozenset, list, tuple)):
            out[code] = _COMMITTED_UNVERIFIED
            continue
        parsed = {_date(item) for item in dates}
        out[code] = _COMMITTED_UNVERIFIED if "" in parsed else frozenset(parsed)
    return out


def committed_official_dates_reader(load_raw_view):
    """把缓存**原样**读取函数(``config.load_cache_raw_view``)包成写权周期迟到核对用的读盘器。

    读盘器 ``(codes) -> {code: frozenset(YYYY-MM-DD)}``:按盘上原样条目(不按有效期剔除，官净过期仍算已出现)
    汇总已证实官净已出现的日期，口径同 ``known_official_dates``(已配误差表、``actual.date`` / ``base_date``、
    净值窗口)。盘上没有条目的基金不返回，即没有已提交的官净。只读；须在不持账本锁时调用。
    """
    def read(codes):
        view = load_raw_view(tuple(codes))
        if not isinstance(view, Mapping):
            raise LedgerError("盘上缓存视图结构非法")
        out = {}
        for code in codes:
            entry = view.get(code)
            if entry is None:
                continue
            if not isinstance(entry, Mapping):
                raise LedgerError(f"盘上缓存条目 {code} 结构非法")
            out[code] = known_official_dates({code: dict(entry)}).get(code, frozenset())
        return out

    return read


def producer_hard_discard_counts(diagnostics) -> dict[str, int]:
    """Return only fixed hard-failure reason occurrences from an aggregate snapshot."""
    raw = diagnostics.get("discard_reasons") if isinstance(diagnostics, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {
        reason: count
        for reason, count in sorted(raw.items(), key=lambda item: str(item[0]))
        if reason in PRODUCER_HARD_DISCARD_REASONS
        and isinstance(count, int) and not isinstance(count, bool) and count > 0
    }


def _producer_diagnostics_activity_signature(diagnostics):
    if not isinstance(diagnostics, dict):
        return None
    attempted = diagnostics.get("attempted")
    raw_reasons = diagnostics.get("discard_reasons")
    raw_reasons = raw_reasons if isinstance(raw_reasons, dict) else {}
    reasons = frozenset(
        reason
        for reason, count in raw_reasons.items()
        if reason in PRODUCER_DISCARD_REASONS
        and isinstance(count, int) and not isinstance(count, bool) and count > 0
    )
    return bool(isinstance(attempted, int) and not isinstance(attempted, bool) and attempted > 0), reasons


def _producer_diagnostics_update_due(existing, incoming) -> bool:
    if not isinstance(existing, dict):
        return True
    # Persist activity/reason-set transitions immediately.  Routine per-cycle count changes
    # within the same state are sampled at most every 15 minutes to avoid rewriting the full
    # sidecar on every monitor tick.
    if (
        _producer_diagnostics_activity_signature(existing)
        != _producer_diagnostics_activity_signature(incoming)
    ):
        return True
    elapsed = _elapsed_capture_seconds(
        incoming.get("observed_at"), existing.get("observed_at"),
    )
    return bool(
        elapsed is not None
        and elapsed >= PRODUCER_DIAGNOSTICS_UPDATE_INTERVAL_SECONDS
    )


def _clean_observations(observations) -> list:
    """IO 边界再校验一次观测；不合规的行静默跳过(生产者已按原因计数)。"""
    clean = []
    for item in observations if isinstance(observations, (list, tuple)) else []:
        if not isinstance(item, tuple) or len(item) != 2:
            continue
        code, row = item
        # An over-long code must not be shortened into another fund's ledger key.
        code_s = _identity_text(code, max_len=_IDENTITY_MAX_LEN["fund_code"])
        if not code_s or not isinstance(row, dict):
            continue
        # Rows were built by make_observation_with_reasons; validate again at the IO boundary.
        try:
            _validate_observation(row, code=code_s)
        except LedgerError:
            continue
        clean.append((code_s, dict(row)))
    return clean


def _flush_prologue(clean, path, now, *, start_collector, producer_diagnostics):
    """回滚守门、空安装短路与本次时间戳。返回 ``None`` 表示无事可做(不建任何文件)。"""
    from core.valuation import ledger_v3
    v3_root = ledger_v3.directory(Path(path))
    rollback_marker = ledger_v3.rollback_state_path(Path(path))
    if rollback_marker.exists():
        raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
    if (
        not clean and not Path(path).exists() and not v3_root.exists() and not start_collector
        and producer_diagnostics is None
    ):
        return None
    timestamp = _utc_now() if now is None else _timestamp(now)
    if not timestamp:
        raise LedgerError("账本 flush 时间戳非法")
    return timestamp


def flush_observations(
    observations,
    official_rates,
    *,
    path=DEFAULT_PATH,
    now=None,
    start_collector=False,
    producer_diagnostics=None,
    migration_backup_path=None,
    migration_identity_fingerprint=None,
    pair_candidates=None,
) -> dict:
    """Pair old pending rows, merge this cycle's observations, and atomically flush.

    Pairing deliberately happens *before* merging the current cycle.  ``None``
    pairs every candidate; an explicit ``pair_candidates`` collection limits
    externally supplied official outcomes to those candidate names.  Therefore
    an outcome that appears during this monitor cycle cannot pair a prediction
    first observed in the same cycle; it must survive to a later cycle, which
    closes the same-cycle look-ahead hole by construction.

    关闭 / 影子模式的完整周期与独立脚本使用。写权模式下周期改用 ``append_observations``(只追加),
    配对由官净流经 ``pair_official_outcomes`` 完成。
    """
    clean = _clean_observations(observations)
    timestamp = _flush_prologue(
        clean, path, now,
        start_collector=start_collector, producer_diagnostics=producer_diagnostics,
    )
    if timestamp is None:
        return {"observed": 0, "paired": 0, "written": False}
    return _flush_once(
        clean, official_rates,
        path=path,
        timestamp=timestamp,
        start_collector=start_collector,
        producer_diagnostics=producer_diagnostics,
        migration_backup_path=migration_backup_path,
        migration_identity_fingerprint=migration_identity_fingerprint,
        pair_candidates=pair_candidates,
        known_official_dates=None,
    )


def append_observations(
    observations,
    *,
    committed_official_dates,
    path=DEFAULT_PATH,
    now=None,
    start_collector=False,
    producer_diagnostics=None,
    migration_backup_path=None,
    migration_identity_fingerprint=None,
) -> dict:
    """写权模式完整周期的唯一写入口：只追加观测，从不配对(任务书 §8.1 第 5 项)。

    锁、合并、容量与迁移守门与 ``flush_observations`` 完全相同，只是不接收官方涨幅。

    迟到核对(不能补造官净前预测):周期视图可能落后于官净流的写入 —— 官净流已把某目标净值日的官净写进缓存，
    周期还拿着旧视图采到这一天的预测。``committed_official_dates`` 是读盘器 ``(codes) -> {code: 日期集合}``
    (见 ``committed_official_dates_reader``),在**账本锁之外**读盘上已提交的官净日:

    * 本批对某基金全是重复观测(不改账本)时不读盘;
    * 会新增或覆盖 pending 时，先放锁读盘，再在锁内重载合并：目标日官净已落盘的观测一律不收，也不覆盖
      已有的同 id 早期观测(``late_dropped``);读盘失败的基金整只本批不收(``unverified_dropped``)。

    读盘发生在观测采集之后，读盘时目标日官净尚未落盘即证明采集早于官净提交，是真正的官净前预测;官净流只在
    误差表提交后才配对，因此进入 pending 的行都能安全配对。读盘与入账之间若官净流恰好完成整条配对，该行暂留
    pending,官净流下次以全部已提交官方值配对时补上(幂等)。

    返回 ``{"observed", "paired"(恒 0), "written", "late_dropped", "unverified_dropped"}``。
    """
    if not callable(committed_official_dates):
        raise LedgerError("写权周期追加观测必须提供盘上官净核对读盘器")
    clean = _clean_observations(observations)
    empty = {"observed": 0, "paired": 0, "written": False, "late_dropped": 0, "unverified_dropped": 0}
    timestamp = _flush_prologue(
        clean, path, now,
        start_collector=start_collector, producer_diagnostics=producer_diagnostics,
    )
    if timestamp is None:
        return empty
    known = {}
    common = {
        "path": path,
        "timestamp": timestamp,
        "migration_backup_path": migration_backup_path,
        "migration_identity_fingerprint": migration_identity_fingerprint,
        "pair_candidates": None,
        "known_official_dates": known,
    }
    result = _flush_once(
        clean, {},
        start_collector=start_collector,
        producer_diagnostics=producer_diagnostics,
        **common,
    )
    deferred = result.pop("needs_probe")
    if deferred:
        # 账本锁已放开：此处读缓存不会与「缓存锁 → 账本锁」的既有锁序相反。
        known.update(_probe_committed_official_dates(committed_official_dates, deferred))
        deferred_codes = set(deferred)
        second = _flush_once(
            [(code, row) for code, row in clean if code in deferred_codes], {},
            start_collector=False,
            producer_diagnostics=None,
            **common,
        )
        if second.pop("needs_probe"):
            raise LedgerError("迟到核对后仍有基金未核对，拒绝写入")
        result = {
            "observed": result["observed"] + second["observed"],
            "paired": 0,
            "written": bool(result["written"] or second["written"]),
            "late_dropped": result["late_dropped"] + second["late_dropped"],
            "unverified_dropped": result["unverified_dropped"] + second["unverified_dropped"],
        }
    return result


def _flush_once(
    clean,
    official_rates,
    *,
    path,
    timestamp,
    start_collector,
    producer_diagnostics,
    migration_backup_path,
    migration_identity_fingerprint,
    pair_candidates,
    known_official_dates,
) -> dict:
    """一次账本事务。``known_official_dates`` 为 ``None`` 时与历史 ``flush_observations`` 逐字同义;
    为字典时(仅 ``append_observations``)做迟到核对，结果另带 ``needs_probe`` / ``late_dropped`` /
    ``unverified_dropped``。"""
    from core.valuation import ledger_v3
    v3_root = ledger_v3.directory(Path(path))
    rollback_marker = ledger_v3.rollback_state_path(Path(path))
    store_path = Path(path)
    with ledger_v3.layout_guard(store_path):
        if rollback_marker.exists():
            raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
        if v3_root.exists():
            if store_path.exists():
                raise LedgerError("新旧证据账本同时存在；停全部写者后执行迁移 --resume 对账")
            return ledger_v3.flush(
                v3_root, clean, official_rates, timestamp=timestamp,
                start_collector=start_collector, producer_diagnostics=producer_diagnostics,
                pair_candidates=pair_candidates, known_official_dates=known_official_dates,
            )
    with _transaction_lock(store_path):
        # 迁移可能在等旧事务锁期间完成；重新选布局，避免旧 writer 复活单文件。
        if rollback_marker.exists():
            raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
        if v3_root.exists():
            if store_path.exists():
                raise LedgerError("新旧证据账本同时存在；停全部写者后执行迁移 --resume 对账")
            return ledger_v3.flush(
                v3_root, clean, official_rates, timestamp=timestamp,
                start_collector=start_collector, producer_diagnostics=producer_diagnostics,
                pair_candidates=pair_candidates, known_official_dates=known_official_dates,
            )
        try:
            with stage_timing.stage("ledger_read"):
                payload = store_path.read_bytes()
        except FileNotFoundError:
            payload = None
        except OSError as exc:
            raise LedgerError(f"账本 {store_path} 不可读/损坏,拒绝覆盖:{exc}") from exc
        if payload is None:
            store, migration_info = _empty_store(), _new_migration_info()
        elif _peek_schema_version(payload) == LEGACY_SCHEMA_VERSION:
            # The gate runs *before* the migration so every row is disposed under the
            # attested plan.  Orphan rows are archived here, i.e. before pairing and
            # before anything is persisted.
            target_families = _require_exact_v1_backup(
                store_path,
                payload,
                migration_backup_path,
                migration_identity_fingerprint,
            )
            store, migration_info = _store_from_bytes(
                payload,
                label=f"账本 {store_path} ",
                target_families=target_families,
            )
            mismatches = migration_info["dispositions"][
                MIGRATION_DISPOSITION_TARGET_MISMATCH
            ]
            if mismatches:
                raise LedgerError(
                    f"schema-v1 迁移存在 {mismatches} 条目标身份不匹配的持仓行,拒绝首写",
                )
        else:
            store, migration_info = _store_from_bytes(
                payload, label=f"账本 {store_path} ",
            )
        schema_migrated = migration_info["migrated"]
        candidate_scope = None
        if pair_candidates is not None:
            candidate_scope = frozenset(
                candidate
                for candidate in pair_candidates
                if isinstance(candidate, str) and candidate
            )
        with stage_timing.stage("ledger_pair"):
            paired_count = _pair_loaded_pending(
                store,
                official_rates,
                timestamp,
                candidate_scope=candidate_scope,
            )
        offered = clean
        needs_probe = []
        late_dropped = unverified_dropped = 0
        if known_official_dates is not None:
            def pending_state(code):
                entry = store["funds"].get(code)
                if not isinstance(entry, dict):
                    return [], set()
                return list(entry.get("pending") or []), {
                    item.get("id") for item in entry.get("paired") or [] if isinstance(item, dict)
                }

            clean, needs_probe, late_dropped, unverified_dropped = _screen_late_observations(
                clean, known_official_dates, pending_state,
            )
        added = 0
        updated = 0
        for code, row in clean:
            entry = store["funds"].setdefault(code, {"pending": [], "paired": []})
            entry.setdefault("pending", [])
            paired = entry.setdefault("paired", [])
            paired_ids = {item.get("id") for item in paired if isinstance(item, dict)}
            outcome = _merge_observation(entry, row, paired_ids)
            if outcome == "added":
                added += 1
            elif outcome == "updated":
                updated += 1
        started = False
        if (offered or start_collector) and not store.get("collector_started_at"):
            store["collector_started_at"] = timestamp
            started = True
        diagnostics_updated = False
        if producer_diagnostics is not None:
            incoming_diagnostics = _canonical_producer_diagnostics(
                producer_diagnostics,
                observed_at=timestamp,
            )
            if _producer_diagnostics_update_due(
                store.get("producer_diagnostics"), incoming_diagnostics,
            ):
                store["producer_diagnostics"] = incoming_diagnostics
                diagnostics_updated = True
        changed = bool(
            added or updated or paired_count or started or schema_migrated
            or diagnostics_updated
        )
        if changed:
            _validate_store(store)
            _atomic_dump(store_path, store)
        result = {"observed": added, "paired": paired_count, "written": changed}
        if known_official_dates is not None:
            result.update(
                needs_probe=needs_probe,
                late_dropped=late_dropped,
                unverified_dropped=unverified_dropped,
            )
        return result


def _strict_official_rates(official_rates) -> dict[str, dict[str, float]]:
    """官净流配对输入的严格校验：只收已提交的有限官方涨幅，结构不对直接报错、不猜。"""
    if not isinstance(official_rates, Mapping):
        raise LedgerError("官净配对输入须为 {基金代码: {净值日: 官方涨幅}}")
    out = {}
    for code, per_date in official_rates.items():
        if (
            not isinstance(code, str) or not code or code.startswith("_")
            or len(code) > _IDENTITY_MAX_LEN["fund_code"] or "|" in code or code.strip() != code
        ):
            raise LedgerError(f"官净配对输入基金代码非法:{str(code)[:40]!r}")
        if not isinstance(per_date, Mapping):
            raise LedgerError(f"官净配对输入 {code} 不是 {{净值日: 官方涨幅}}")
        rates = {}
        for day, value in per_date.items():
            date_s = _date(day)
            official = _finite_or_none(value)
            if not date_s or official is None:
                raise LedgerError(f"官净配对输入 {code} 的 {str(day)[:20]!r} 日期或涨幅非法")
            if date_s in rates and rates[date_s] != official:
                raise LedgerError(f"官净配对输入 {code} 的 {date_s} 涨幅自相矛盾")
            rates[date_s] = official
        if rates:
            out[code] = rates
    return out


def pair_official_outcomes(
    official_rates,
    *,
    path=DEFAULT_PATH,
    now=None,
    pair_candidates=None,
) -> dict:
    """写权模式下官净流专用的证据配对入口：只配对，不收观测，不改采集元数据(任务书 §8.1 第 5 项)。

    ``official_rates``:``{基金代码: {净值日(YYYY-MM-DD 或 YYYYMMDD): 官方涨幅}}``,必须是**已提交**的官方值
    (建议直接用 ``official_rates_from_cache({code: 盘上条目})``,即误差表已配的官方涨幅)。在与周期追加同一把
    账本锁内，把这些基金 / 日期上 ``official_known_at_capture is False`` 的 pending 行按现行规则
    (``_pair_loaded_pending``:同样的候选范围、diff 校验、保留上限)移入 paired。``pair_candidates`` 为 ``None``
    时配所有候选，与周期原路径一致。

    幂等：已配对的行不在 pending,重复调用为 ``{"paired": 0, "written": False}``;传入该基金全部已提交官方值
    也只补配尚未配对的行。v3 按基金原子提交(新代次 + CURRENT 替换),失败时该基金仍是旧代次。

    任何失败(回滚未完成、新旧布局并存、schema-v1 未迁移、输入非法、读写 / 校验失败)一律抛 ``LedgerError``,
    不吞错、不返回部分成功，调用方据此保留待办并重试。一次传多只基金时，失败前已提交的基金重试为空操作。
    调用时不得已持有任何账本锁;持缓存锁调用不违反「缓存锁 → 账本锁」锁序，但没有必要。

    返回 ``{"paired": 本次新配对行数, "written": 是否写盘}``。
    """
    rates = _strict_official_rates(official_rates)
    timestamp = _utc_now() if now is None else _timestamp(now)
    if not timestamp:
        raise LedgerError("账本配对时间戳非法")
    from core.valuation import ledger_v3
    store_path = Path(path)
    v3_root = ledger_v3.directory(store_path)
    rollback_marker = ledger_v3.rollback_state_path(store_path)
    nothing = {"paired": 0, "written": False}
    try:
        if rollback_marker.exists():
            raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
        if not rates or (not store_path.exists() and not v3_root.exists()):
            # 账本从未建立：不可能有待配观测，不建任何文件。
            return nothing
        with ledger_v3.layout_guard(store_path):
            if rollback_marker.exists():
                raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
            if v3_root.exists():
                if store_path.exists():
                    raise LedgerError("新旧证据账本同时存在；停全部写者后执行迁移 --resume 对账")
                return ledger_v3.pair(
                    v3_root, rates, timestamp=timestamp, pair_candidates=pair_candidates,
                )
        with _transaction_lock(store_path):
            if rollback_marker.exists():
                raise LedgerError("证据账本回滚未完成；停全部写者后用原回滚命令恢复")
            if v3_root.exists():
                if store_path.exists():
                    raise LedgerError("新旧证据账本同时存在；停全部写者后执行迁移 --resume 对账")
                return ledger_v3.pair(
                    v3_root, rates, timestamp=timestamp, pair_candidates=pair_candidates,
                )
            try:
                with stage_timing.stage("ledger_read"):
                    payload = store_path.read_bytes()
            except FileNotFoundError:
                return nothing
            if _peek_schema_version(payload) == LEGACY_SCHEMA_VERSION:
                # schema-v1 只能经周期带证明的首写迁移；配对入口不迁移，留待办重试。
                raise LedgerError("证据账本仍是 schema-v1,须先完成带证明的迁移才能配对")
            store, _migration_info = _store_from_bytes(payload, label=f"账本 {store_path} ")
            scope = None if pair_candidates is None else frozenset(
                candidate for candidate in pair_candidates if isinstance(candidate, str) and candidate
            )
            with stage_timing.stage("ledger_pair"):
                paired_count = _pair_loaded_pending(store, rates, timestamp, candidate_scope=scope)
            if paired_count:
                _validate_store(store)
                _atomic_dump(store_path, store)
            return {"paired": paired_count, "written": bool(paired_count)}
    except OSError as exc:
        raise LedgerError(f"证据配对未完成(按基金原子提交，重试幂等):{exc}") from exc


def quote_age_seconds(snapshot, *, now_ts=None):
    """Wall-clock quote age for diagnostics only; never a numeric eligibility gate here."""
    ts = safe_finite(snapshot.get("quote_refresh_oldest_ts")) if isinstance(snapshot, dict) else None
    if ts is None:
        return None
    age = safe_finite((time.time() if now_ts is None else now_ts) - ts)
    return round(age, 3) if age is not None else None
