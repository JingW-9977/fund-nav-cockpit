#!/usr/bin/env python3
'Fail-closed schema-v1 → v2 valuation-ledger migration preflight.。'

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.valuation import market_facts  # noqa: E402
from core.quant_cache_store import read_cache_at  # noqa: E402
from core.fund_sanitizer import (  # noqa: E402
    DROP_REASONS,
    canonical_code,
    classify_fund_row,
)
from core.valuation import evidence_ledger  # noqa: E402
from core.valuation import nav_alignment  # noqa: E402


SCHEMA_VERSION = "a1_shadow_preflight_v1"
DEFAULT_LEDGER = evidence_ledger.DEFAULT_PATH
DEFAULT_CACHE = ROOT / "data" / "quant_engine_cache.json"
DEFAULT_DATA_DIR = ROOT / "data"


class PreflightError(RuntimeError):
    'Preflight input or contract error。'


def _load_json(path: Path, label: str):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PreflightError(f"{label}不存在") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PreflightError(f"{label}不可读或损坏") from exc
    if not isinstance(value, dict):
        raise PreflightError(f"{label}顶层不是object")
    return value


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def attestation_path(backup: Path, identity: str) -> Path:
    return evidence_ledger.migration_attestation_path(backup, identity)


def _attestation_payload(
    backup_bytes: bytes, store: dict, identity: str, target_families: dict,
    *, archive_legacy=False,
) -> dict:
    return evidence_ledger.migration_attestation_payload(
        backup_bytes,
        store,
        identity_fingerprint=identity,
        target_families=target_families,
        archive_legacy=archive_legacy,
    )


def write_preflight_attestation(backup: Path, report: dict) -> dict:
    """Exclusively attest a successful dynamic v1 preflight for the shared write gate."""
    if report.get("ready") is not True or report.get("migration_required") is not True:
        raise PreflightError("只有成功的 schema-v1 动态 preflight 可生成 attestation")
    try:
        # One snapshot only: hashing one read while inspecting another could attest
        # bytes that were never the bytes this command checked.
        backup_bytes = Path(backup).read_bytes()
        store, meta = evidence_ledger.read_store_bytes_with_meta(backup_bytes)
    except (OSError, evidence_ledger.LedgerError) as exc:
        raise PreflightError("schema-v1 attestation 输入不可读") from exc
    if (
        meta["source_schema_version"] != evidence_ledger.LEGACY_SCHEMA_VERSION
        or meta["migrated_in_memory"] is not True
    ):
        raise PreflightError("attestation 必须绑定 schema-v1 备份")
    if report.get("backup_sha256") != _sha256_bytes(backup_bytes):
        raise PreflightError("preflight 后 schema-v1 备份发生变化")
    identity = report.get("identity_fingerprint")
    # The verified plan travels inside the proof so the shared first-write gate archives
    # exactly the rows this preflight could not verify.  It is bound to ``identity``: a
    # rebuilt fingerprint that disagrees fails closed inside the ledger.
    target_families = report.get("target_families")
    # The ledger owns the single fingerprint-format authority and signals a bad value with
    # ``LedgerError``.  This command's contract is that every input/contract problem leaves
    # through ``PreflightError`` so ``main`` keeps returning a bounded exit code instead of
    # letting a traceback reach the cron log.
    try:
        payload = _attestation_payload(
            backup_bytes, store, identity, target_families,
            archive_legacy=report.get("archive_legacy", False),
        )
        target = attestation_path(backup, identity)
    except evidence_ledger.LedgerError as exc:
        raise PreflightError("preflight 缺合法 target identity fingerprint") from exc
    if (
        report.get("nav_day_mode_contract") != payload["nav_day_mode_contract"]
        or report.get("latest_nav_day_mode_change_at")
        != payload["latest_nav_day_mode_change_at"]
    ):
        raise PreflightError("preflight 期间 NAV-day mode 契约发生变化")
    if report.get("collector_started_at") != payload["collector_started_at"]:
        raise PreflightError("preflight 后 schema-v1 collector 身份发生变化")
    try:
        with target.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except FileExistsError:
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PreflightError("既有 preflight attestation 损坏") from exc
        if existing != payload:
            raise PreflightError("既有 preflight attestation 与当前契约不一致")
        return {
            "created": False,
            "verified": True,
            "identity_fingerprint": identity,
        }
    except OSError as exc:
        raise PreflightError("preflight attestation 写入失败") from exc
    return {
        "created": True,
        "verified": True,
        "identity_fingerprint": identity,
    }


def _read_schema_version(payload: bytes):
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PreflightError("valuation ledger不可读或损坏") from exc
    if not isinstance(value, dict):
        raise PreflightError("valuation ledger顶层不是object")
    return value.get("_schema_version")


def create_v1_backup(source: Path, backup: Path) -> dict:
    """Create one immutable-by-name backup and verify its bytes independently."""
    source = Path(source)
    backup = Path(backup)
    if source.resolve(strict=False) == backup.resolve(strict=False):
        raise PreflightError("备份路径不得与原账本相同")
    try:
        payload = source.read_bytes()
    except FileNotFoundError as exc:
        raise PreflightError("原 schema-v1 valuation ledger 不存在") from exc
    except OSError as exc:
        raise PreflightError("原 valuation ledger 不可读") from exc
    if _read_schema_version(payload) != evidence_ledger.LEGACY_SCHEMA_VERSION:
        raise PreflightError("只允许备份 schema-v1 valuation ledger")
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        with backup.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except FileExistsError as exc:
        raise PreflightError("备份目标已存在,拒绝覆盖") from exc
    except OSError as exc:
        raise PreflightError("schema-v1 备份写入失败") from exc
    try:
        copied = backup.read_bytes()
    except OSError as exc:
        raise PreflightError("schema-v1 备份无法回读") from exc
    if copied != payload or _sha256_bytes(copied) != _sha256_bytes(payload):
        raise PreflightError("schema-v1 备份逐字节校验失败")
    return {
        "created": True,
        "source_schema_version": evidence_ledger.LEGACY_SCHEMA_VERSION,
        "bytes": len(payload),
        "sha256": _sha256_bytes(payload),
    }


def _portfolio_path(data_dir: Path, user: str | None) -> tuple[Path, str]:
    user_paths = sorted((Path(data_dir) / "users").glob("*/funds.json"))
    if user is not None:
        requested = str(user).strip()
        matches = [path for path in user_paths if path.parent.name == requested]
        if len(matches) != 1:
            raise PreflightError("找不到唯一指定用户持仓")
        return matches[0], "explicit_user"
    if len(user_paths) > 1:
        raise PreflightError("检测到多个用户,须用 --user 明确目标市场身份范围")
    if len(user_paths) == 1:
        return user_paths[0], "single_user_auto"
    legacy = Path(data_dir) / "funds.json"
    if legacy.exists():
        return legacy, "legacy_single_portfolio"
    raise PreflightError("缺少持仓快照,无法核对目标市场身份")


def _portfolio_snapshot(data_dir: Path, user: str | None) -> tuple[list[dict], dict, str]:
    path, scope = _portfolio_path(data_dir, user)
    payload = _load_json(path, "持仓快照")
    rows = payload.get("funds")
    if not isinstance(rows, list):
        raise PreflightError("持仓快照 funds 字段不是array")
    labels = {}
    for row in rows:
        if classify_fund_row(row) in DROP_REASONS:
            raise PreflightError("持仓快照含无法定位身份的行")
        code = canonical_code(row)
        if not code:
            raise PreflightError("持仓快照基金代码非法")
        if code in labels:
            raise PreflightError("持仓快照含重复基金代码")
        values = []
        name = row.get("name")
        if isinstance(name, str) and name.strip():
            values.append(name.strip())
        if row.get("market_group") == "海外":
            values.append("QDII")
        labels[code] = tuple(values)
    return rows, labels, scope


def _parse_utc(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise PreflightError(f"{label}时间戳非法") from exc
    if parsed.tzinfo is None:
        raise PreflightError(f"{label}时间戳缺时区")
    return parsed.astimezone(timezone.utc)


def inspect_backup(
    backup: Path,
    *,
    cache_path: Path,
    data_dir: Path,
    user: str | None,
    latest_alignment_change_at: str | None = None,
    backup_bytes: bytes | None = None,
    archive_legacy: bool = False,
) -> dict:
    try:
        cache = read_cache_at(cache_path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise PreflightError("quant cache 不可读或损坏") from exc
    portfolio_rows, _labels, portfolio_scope = _portfolio_snapshot(data_dir, user)
    # The ledger owns the identity contract and reports a violation with ``LedgerError``;
    # converge it here so a dirty portfolio still leaves through the bounded exit code.
    try:
        target_families = evidence_ledger.target_market_families_for_portfolio(
            portfolio_rows,
            cache,
        )
        identity_fingerprint = evidence_ledger.migration_identity_fingerprint(
            target_families,
        )
    except evidence_ledger.LedgerError as exc:
        raise PreflightError("当前持仓 target identity 非法") from exc

    # The identity checks, the reported SHA-256 and the attestation must all describe the
    # same bytes; a per-phase re-read could inspect the old store and attest the new file.
    # The dry-run migration itself runs under this exact plan, so the counts below describe
    # the very dispositions the attested first write will persist.  It deliberately returns
    # counts and the collector identity only: reviewing a plan is not authorization to
    # consume migrated rows, which stays behind the attested write.
    try:
        if backup_bytes is None:
            backup_bytes = Path(backup).read_bytes()
        plan = evidence_ledger.inspect_migration_plan(
            backup_bytes, target_families=target_families, archive_legacy=archive_legacy,
        )
    except OSError as exc:
        raise PreflightError("schema-v1 备份不可读") from exc
    except evidence_ledger.LedgerError as exc:
        raise PreflightError("schema-v1 备份迁移计划核对失败") from exc
    migration = plan["migration"]
    if (
        migration["source_schema_version"] != evidence_ledger.LEGACY_SCHEMA_VERSION
        or migration["migrated_in_memory"] is not True
    ):
        raise PreflightError("preflight 必须针对 schema-v1 备份执行")
    latest_alignment_change_at = (
        nav_alignment.latest_us_nav_day_mode_change_at()
        if latest_alignment_change_at is None else latest_alignment_change_at
    )
    collector_started = plan["collector_started_at"]
    if not collector_started:
        raise PreflightError("v1 ledger 缺 collector_started_at")
    collector_after_alignment = _parse_utc(collector_started, "collector_started_at") > _parse_utc(
        latest_alignment_change_at, "latest_alignment_change_at",
    )
    if not collector_after_alignment and not archive_legacy:
        raise PreflightError("collector 启动时间未晚于最近净值日对齐变更")

    # Row buckets come from the ledger's own dispositions, so the report can never drift
    # from what the migration actually did:
    # * ``reconstructed`` — held fund, complete identity, target identity re-verified;
    # * ``archived_incomplete_identity`` — still held but not reconstructable;
    # * ``archived_not_held`` / ``archived_unresolved_target`` — no live target identity to
    #   compare against, so nothing about the row was verified.  Both are permanently
    #   archived, which is why they never block a one-way migration;
    # * ``archived_target_identity_mismatch`` — held fund whose row contradicts the current
    #   target identity; this must fail closed here, exactly as before.
    dispositions = migration["migration_dispositions"]
    reconstructed_rows = dispositions[
        evidence_ledger.MIGRATION_DISPOSITION_RECONSTRUCTED
    ]
    archived_rows = (
        dispositions[evidence_ledger.MIGRATION_DISPOSITION_INCOMPLETE]
        + dispositions[evidence_ledger.MIGRATION_DISPOSITION_NO_PLAN]
    )
    unverifiable_rows = (
        dispositions[evidence_ledger.MIGRATION_DISPOSITION_NOT_HELD]
        + dispositions[evidence_ledger.MIGRATION_DISPOSITION_UNRESOLVED_TARGET]
    )
    identity_mismatches = dispositions[
        evidence_ledger.MIGRATION_DISPOSITION_TARGET_MISMATCH
    ]
    unresolved_funds = {
        code for code, family in target_families.items() if family == "unknown"
    }
    identity_mismatches += len(unresolved_funds)
    return {
        "live_schema_version": evidence_ledger.LEGACY_SCHEMA_VERSION,
        "migration_required": True,
        "backup_sha256": _sha256_bytes(backup_bytes),
        "collector_started_at": collector_started,
        "identity_fingerprint": identity_fingerprint,
        # Local report payload only; ``build_summary`` never echoes it to cron/stdout.
        "target_families": target_families,
        "nav_day_mode_contract": nav_alignment.us_nav_day_mode_contract_fingerprint(),
        "latest_nav_day_mode_change_at": latest_alignment_change_at,
        "migration": migration,
        "collector_started_after_alignment_change": collector_after_alignment,
        "archive_legacy": archive_legacy,
        "portfolio_scope": portfolio_scope,
        "identity": {
            "reconstructed_rows_checked": reconstructed_rows,
            "archived_unverified_rows": archived_rows,
            "unverifiable_rows": unverifiable_rows,
            "target_identity_mismatches": identity_mismatches,
            "unresolved_fund_count": len(unresolved_funds),
        },
        "ready": identity_mismatches == 0,
    }


@market_facts.bound_to_data_dir
def inspect_preflight(
    ledger: Path,
    backup: Path,
    *,
    cache_path: Path,
    data_dir: Path,
    user: str | None,
    latest_alignment_change_at: str | None = None,
    archive_legacy: bool = False,
) -> dict:
    """Inspect dynamic v1 identity only until the live ledger reaches schema v2."""
    try:
        live_store, live_meta = evidence_ledger.read_store_with_meta(ledger)
    except evidence_ledger.LedgerError as exc:
        raise PreflightError("live valuation ledger read_store 检查失败") from exc

    if live_meta["source_schema_version"] == evidence_ledger.LEGACY_SCHEMA_VERSION:
        try:
            live_bytes = Path(ledger).read_bytes()
            backup_bytes = Path(backup).read_bytes()
        except OSError as exc:
            raise PreflightError("schema-v1 live 或备份不可读") from exc
        if live_bytes != backup_bytes:
            raise PreflightError("schema-v1 live 与备份不一致")
        return inspect_backup(
            backup,
            cache_path=cache_path,
            data_dir=data_dir,
            user=user,
            latest_alignment_change_at=latest_alignment_change_at,
            backup_bytes=backup_bytes,
            archive_legacy=archive_legacy,
        )

    try:
        backup_store, backup_meta = evidence_ledger.read_store_with_meta(backup)
    except evidence_ledger.LedgerError as exc:
        raise PreflightError("schema-v1 回滚备份 read_store 检查失败") from exc
    if (
        backup_meta["source_schema_version"] != evidence_ledger.LEGACY_SCHEMA_VERSION
        or backup_meta["migrated_in_memory"] is not True
    ):
        raise PreflightError("schema-v2 live 必须保留 schema-v1 回滚备份")
    backup_started = backup_store.get("collector_started_at")
    if not backup_started:
        raise PreflightError("schema-v1 回滚备份缺 collector_started_at")
    if live_store.get("collector_started_at") != backup_started:
        raise PreflightError("schema-v2 live 与 v1 回滚备份 collector 身份不一致")
    return {
        "live_schema_version": evidence_ledger.SCHEMA_VERSION,
        "migration_required": False,
        "archive_legacy": archive_legacy,
        "backup_sha256": None,
        "collector_started_at": backup_started,
        "identity_fingerprint": None,
        "target_families": None,
        "nav_day_mode_contract": nav_alignment.us_nav_day_mode_contract_fingerprint(),
        "latest_nav_day_mode_change_at": nav_alignment.latest_us_nav_day_mode_change_at(),
        "migration": backup_meta,
        "collector_started_after_alignment_change": None,
        "portfolio_scope": "not_required_after_v2",
        "identity": {
            "reconstructed_rows_checked": 0,
            "archived_unverified_rows": 0,
            "unverifiable_rows": 0,
            "target_identity_mismatches": 0,
            "unresolved_fund_count": 0,
        },
        "ready": True,
    }


def build_summary(
    report: dict,
    backup: dict | None,
    attestation: dict | None = None,
    *,
    include_identity_fingerprint: bool = False,
) -> dict:
    migration = report["migration"]
    identity = report["identity"]
    summary = {
        "schema": SCHEMA_VERSION,
        "ready": report["ready"] is True,
        "live_schema_version": report["live_schema_version"],
        "migration_required": report["migration_required"] is True,
        "archive_legacy": report.get("archive_legacy", False),
        "nav_day_mode_contract_verified": bool(report.get("nav_day_mode_contract")),
        "attestation": {
            "created": bool(attestation and attestation.get("created")),
            "verified": bool(attestation and attestation.get("verified")),
            "required": report["migration_required"] is True,
        },
        "backup": {
            "created": bool(backup and backup.get("created")),
            "verified": True,
        },
        # ``migration.*`` 是迁移后账本的整体行计数(``archived_unverified_rows`` 含非持仓
        # 孤儿行);``identity.*`` 是按核对结果分桶(孤儿行单列 ``unverifiable_rows``)。
        # 两者口径不同但同源,``migration.dispositions`` 给出逐原因码明细。
        "migration": {
            "source_schema_version": migration["source_schema_version"],
            "target_schema_version": migration["target_schema_version"],
            "migrated_in_memory": migration["migrated_in_memory"] is True,
            "fund_count": migration["fund_count"],
            "pending_rows": migration["pending_rows"],
            "paired_rows": migration["paired_rows"],
            "reconstructed_rows": migration["reconstructed_rows"],
            "archived_unverified_rows": migration["archived_unverified_rows"],
            # Fixed disposition reason codes with counts only.
            "dispositions": dict(migration["migration_dispositions"]),
        },
        "collector_started_after_alignment_change": report[
            "collector_started_after_alignment_change"
        ],
        "portfolio_scope": report["portfolio_scope"],
        "identity": {
            "reconstructed_rows_checked": identity["reconstructed_rows_checked"],
            "archived_unverified_rows": identity["archived_unverified_rows"],
            "unverifiable_rows": identity["unverifiable_rows"],
            "target_identity_mismatches": identity["target_identity_mismatches"],
            "unresolved_fund_count": identity["unresolved_fund_count"],
        },
    }
    if include_identity_fingerprint and attestation and attestation.get("verified"):
        summary["migration_identity_fingerprint"] = attestation.get(
            "identity_fingerprint",
        )
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="A1 schema-v1 valuation ledger 首次迁移 fail-closed preflight",
    )
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--user")
    parser.add_argument(
        "--write-backup", action="store_true",
        help="从 live schema-v1 ledger 创建不可覆盖备份；默认只检查既有备份",
    )
    parser.add_argument(
        "--write-attestation", action="store_true",
        help="动态 v1 preflight 成功后排他写首迁证明；默认只检查、不写证明",
    )
    parser.add_argument(
        "--print-identity-fingerprint", action="store_true",
        help="与 --write-attestation 同用；在 summary 中输出供本次 writer 子进程使用的摘要",
    )
    parser.add_argument("--summary-json", action="store_true")
    parser.add_argument("--archive-legacy", action="store_true",
                        help="显式归档全部旧样本，不把旧日期/公式样本计入新版证据")
    parser.add_argument("--migrate", action="store_true",
                        help="与 --write-attestation 同用，经共享锁和证明守门执行首次迁移")
    args = parser.parse_args(argv)
    if args.migrate and not args.write_attestation:
        parser.error("--migrate requires --write-attestation")
    if args.migrate and args.write_backup:
        parser.error("--write-backup and --migrate must run separately after plan review")
    if args.print_identity_fingerprint and not args.write_attestation:
        parser.error("--print-identity-fingerprint requires --write-attestation")
    backup_result = None
    try:
        if args.write_backup:
            backup_result = create_v1_backup(args.ledger, args.backup)
        report = inspect_preflight(
            args.ledger,
            args.backup,
            cache_path=args.cache,
            data_dir=args.data_dir,
            user=args.user,
            archive_legacy=args.archive_legacy,
        )
        if not report["ready"]:
            raise PreflightError("目标市场或日期身份存在 mismatch")
        attestation_result = None
        if args.write_attestation and report["migration_required"]:
            attestation_result = write_preflight_attestation(args.backup, report)
        if args.migrate and report["migration_required"]:
            evidence_ledger.flush_observations(
                [], {}, path=args.ledger,
                migration_backup_path=args.backup,
                migration_identity_fingerprint=report["identity_fingerprint"],
            )
            # Independent read confirms the actual on-disk transition, not just the plan.
            migrated, _meta = evidence_ledger.read_store_with_meta(args.ledger)
            if migrated.get("_schema_version") != evidence_ledger.SCHEMA_VERSION:
                raise PreflightError("迁移回读未确认 schema-v2")
    except (PreflightError, evidence_ledger.LedgerError) as exc:
        if args.summary_json:
            print("✗ A1 preflight 失败；请在本地人工模式查看原因", file=sys.stderr)
        else:
            print(f"✗ A1 preflight 失败:{exc}", file=sys.stderr)
        return 2
    summary = build_summary(
        report,
        backup_result,
        attestation_result,
        include_identity_fingerprint=args.print_identity_fingerprint,
    )
    summary["migration_executed"] = bool(args.migrate and report["migration_required"])
    if summary["migration_executed"]:
        summary["live_schema_version"] = evidence_ledger.SCHEMA_VERSION
        summary["migration_required"] = False
        summary["attestation"]["required"] = False
    if args.summary_json:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False))
    else:
        identity = summary["identity"]
        print(
            "A1 preflight | ready=true | "
            f"rows={identity['reconstructed_rows_checked']} | "
            f"archived={identity['archived_unverified_rows']} | "
            f"unverifiable={identity['unverifiable_rows']} | mismatch=0"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
