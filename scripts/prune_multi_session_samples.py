#!/usr/bin/env python3
"""定向剔除多场目标净值日已写入的误差学习样本（默认 dry-run）。

v1.12.6 前港股真外盘锚缺多场学习闸，A 股连休后首个净值日的「单场估值 vs 多场官净」
样本进了学习表与展示证据账本。本脚本只处理当前规则判为 ``multi_session_target`` 的
(基金, 净值日)：

- quant cache：删除 error_history / candidate_errors / shadow_errors /
  model_shadow_errors 中该日的行，补一条与运行时拦截同形的 multi_session_diag，
  按运行时公式重算 error_offset；
- 展示证据账本：删除该基金该日的 history 行，补 multi_session_incomparable 诊断
  (``block`` 同为 ``multi_session_target``)。

判据只认结构证据：真外盘 hk 锚走 ``hk_multi_session_gate``，真外盘 us 锚走
``multi_session_gate``；其它锚、日历未知或非多场目标一律拒绝。model_shadow_errors
在剔除日之后还有行时拒绝（后续行的 amp_beta 由前序样本学出，须人工复核）。
回放账本（valuation_ledger）不改写，离线分析按日期剔除。执行时 cache 复用
``clear_nav_alignment_state`` 的锁内 CAS / 备份 / 回读执行器，展示证据账本在其文件锁内
备份、写入并回读。
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config, quant_cache_store  # noqa: E402
from core.cache_schema import normalized_date  # noqa: E402
from core.valuation import display_evidence, evaluation, nav_alignment  # noqa: E402
from core.valuation import overseas_sessions, regions  # noqa: E402
from scripts import clear_nav_alignment_state as executor  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("prune_multi_session_samples")

BLOCK = "multi_session_target"
DISPLAY_REASON = display_evidence.MULTI_SESSION_INCOMPARABLE
BACKUP_TAG = "pre-multi-session-prune"
TABLE_FIELDS = ("candidate_errors", "shadow_errors", "model_shadow_errors")


def _dates(values) -> list[str]:
    result = set()
    for value in values or ():
        for raw in value.split(","):
            raw = raw.strip()
            day = normalized_date(raw)
            if not raw or day is None:
                raise ValueError(f"净值日非法: {raw!r}")
            result.add(day.replace("-", ""))
    return sorted(result)


def gate_reason(code: str, anchor) -> Callable[[str], str | None]:
    """返回按当前运行时规则给目标净值日判学习闸的函数；非真外盘锚拒绝。"""
    if regions.is_real_hk_anchor(anchor):
        return overseas_sessions.hk_multi_session_gate
    if regions.is_real_us_anchor(anchor):
        mode = nav_alignment.us_nav_day_mode(code)
        return lambda day: overseas_sessions.multi_session_gate(day, mode)
    raise ValueError(f"{code} 主锚 {anchor!r} 不是真外盘 hk/us 锚，拒绝清理")


def _split_rows(rows, day: str, where: str) -> tuple[list, list]:
    if not isinstance(rows, list):
        raise ValueError(f"{where} 不是数组")
    kept, removed = [], []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{where} 含非对象行")
        row_day = normalized_date(row.get("date"))
        (removed if row_day and row_day.replace("-", "") == day else kept).append(row)
    return kept, removed


def _prune_entry(code: str, entry: dict, days: list[str]) -> dict:
    """就地修改 entry，返回本基金摘要；任何结构异常 fail-closed。"""
    strategy = entry.get("strategy")
    if not isinstance(strategy, dict):
        raise ValueError(f"{code} 缺合法 strategy")
    anchor = strategy.get("anchor")
    gate = gate_reason(code, anchor)
    summary = {"code": code, "anchor": anchor, "dates": {}}
    for day in days:
        reason = gate(day)
        if reason != BLOCK:
            raise ValueError(f"{code} {day} 当前规则判为 {reason!r}，不是 {BLOCK}，拒绝清理")
        removed = {}
        history = entry.get("error_history")
        diag_row = None
        if history is not None:
            kept, hit = _split_rows(history, day, f"{code} error_history")
            if hit:
                removed["error_history"] = hit
                diag_row = hit[-1]
                if kept:
                    entry["error_history"] = kept
                else:
                    entry.pop("error_history")
        for field in TABLE_FIELDS:
            tables = entry.get(field)
            if tables is None:
                continue
            if not isinstance(tables, dict):
                raise ValueError(f"{code} {field} 不是对象")
            kept_tables = {}
            for key, rows in tables.items():
                kept, hit = _split_rows(rows, day, f"{code} {field}.{key}")
                if hit and field == "model_shadow_errors" and any(
                        (normalized_date(row.get("date")) or "").replace("-", "") > day
                        for row in kept):
                    raise ValueError(f"{code} {field}.{key} 剔除日之后仍有行，须人工复核")
                if hit:
                    removed[f"{field}.{key}"] = hit
                if kept:
                    kept_tables[key] = kept
            if kept_tables:
                entry[field] = kept_tables
            else:
                entry.pop(field)
        if not removed:
            summary["dates"][day] = {}
            continue
        diags = entry.get("multi_session_diag")
        if diags is not None and not isinstance(diags, list):
            raise ValueError(f"{code} multi_session_diag 不是数组")
        dashed = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        if not any(isinstance(d, dict) and normalized_date(d.get("date")) == dashed
                   for d in diags or ()):
            source_row = diag_row or next(iter(removed.values()))[-1]
            diags = list(diags or ())
            diags.append({
                "date": dashed,
                "official": source_row.get("official"),
                "slot_rate": source_row.get("est_raw", source_row.get("est")),
                "source": source_row.get("source") or "",
                "sessions_recorded": 0,
                "block": BLOCK,
                "pruned": True,
            })
            entry["multi_session_diag"] = diags[-evaluation._MULTI_SESSION_DIAG_MAX:]
        summary["dates"][day] = {
            key: [(row.get("est_raw", row.get("est")), row.get("official"), row.get("diff"))
                  for row in rows]
            for key, rows in removed.items()
        }
    if any(summary["dates"].values()):
        before = entry.get("error_offset")
        after = round(evaluation.compute_error_offset(
            evaluation.raw_history_for_current_formulas(entry.get("error_history"))), 4)
        if "error_offset" in entry or after:
            entry["error_offset"] = after
        summary["error_offset"] = (before, entry.get("error_offset"))
    return summary


def build_cache_plan(payload: dict, *, codes: set[str], days: list[str]) -> tuple[dict, list[dict]]:
    if not isinstance(payload, dict):
        raise ValueError("cache 根节点不是对象")
    missing = sorted(code for code in codes if not isinstance(payload.get(code), dict))
    if missing:
        raise ValueError(f"cache 缺少基金 entry: {','.join(missing)}")
    days = _dates(days)
    updated = copy.deepcopy(payload)
    summaries = [_prune_entry(code, updated[code], days) for code in sorted(codes)]
    versions = updated.get("_entry_versions")
    if versions is not None and not isinstance(versions, dict):
        raise ValueError("_entry_versions 不是对象")
    versions = dict(versions or {})
    for summary in summaries:
        if any(summary["dates"].values()):
            old = versions.get(summary["code"], 0)
            if not isinstance(old, int) or isinstance(old, bool) or old < 0:
                raise ValueError(f"{summary['code']} entry version 非法")
            versions[summary["code"]] = old + 1
    updated["_entry_versions"] = versions
    return updated, summaries


def build_display_plan(ledger: dict, *, codes: set[str], days: list[str]) -> tuple[dict, dict]:
    """展示证据账本结构异常时 fail-closed，与运行时写侧「损坏拒绝覆盖」同口径。"""
    if not isinstance(ledger, dict) or ledger.get("version") != 1:
        raise ValueError("展示证据账本结构或版本无效")
    updated = copy.deepcopy(ledger)
    for key in ("pending", "history", "diagnostics"):
        if not isinstance(updated.get(key, {}), dict):
            raise ValueError(f"展示证据字段 {key} 无效")
        updated.setdefault(key, {})
    display_evidence._validate_display_payload(updated)
    days = _dates(days)
    history = updated["history"]
    removed = {}
    for code in sorted(codes):
        rows = history.get(code)
        if rows is None:
            continue
        for day in days:
            kept, hit = _split_rows(rows, day, f"展示证据 {code}")
            if not hit:
                continue
            rows = kept
            removed.setdefault(code, {})[day] = [
                (row.get("estimate"), row.get("official"), row.get("diff")) for row in hit
            ]
            for version in sorted({row.get("display_policy_version") for row in hit
                                   if isinstance(row.get("display_policy_version"), str)}):
                display_evidence._append_diag(updated, code, {
                    "date": day, "display_policy_version": version, "reason": DISPLAY_REASON,
                    "block": BLOCK,
                })
        if rows:
            history[code] = rows
        else:
            history.pop(code)
    display_evidence._validate_display_payload(updated)
    return updated, removed


def _write_display(path: Path, *, codes: set[str], days: list[str], stamp: str):
    """展示证据账本文件锁内重算、fsync 备份、写入与回读；无变化不写。"""
    with display_evidence.state_file_lock(path):
        raw = path.read_bytes()
        ledger = json.loads(raw.decode("utf-8"))
        updated, removed = build_display_plan(ledger, codes=codes, days=days)
        if not removed:
            return None, removed
        backup = path.with_name(f"{path.name}.{BACKUP_TAG}-{stamp}.bak")
        with backup.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copystat(path, backup)
        if backup.read_bytes() != raw:
            raise RuntimeError("展示证据备份回读校验失败")
        display_evidence.save_json_file(path, updated, mode=0o600)
        if json.loads(path.read_text(encoding="utf-8")) != updated:
            raise RuntimeError(f"展示证据写后回读不一致，请用 {backup.name} 恢复")
        return backup, removed


def _cache_raw(path: Path, codes: set[str]) -> bytes:
    if path.exists():
        return path.read_bytes()
    if quant_cache_store.manifest_path(path).exists():
        return executor._raw_view_bytes(path, codes)
    raise FileNotFoundError(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code", action="append", default=[], help="基金代码，可重复/逗号分隔")
    parser.add_argument("--date", action="append", default=[], help="净值日 YYYY-MM-DD，可重复/逗号分隔")
    parser.add_argument("--execute", action="store_true", help="实际写入；省略时只输出计划")
    parser.add_argument("--cache-file", type=Path, help="覆盖 cache 路径（测试/离线演练）")
    parser.add_argument("--display-evidence-file", type=Path, help="覆盖展示证据账本路径（测试/离线演练）")
    args = parser.parse_args(argv)
    try:
        codes = executor._codes(args.code)
        days = _dates(args.date)
        if not codes or not days:
            raise ValueError("至少指定一个 --code 与一个 --date")
        cache_path = (args.cache_file or config.CACHE_FILE).resolve()
        display_path = (args.display_evidence_file or display_evidence.DISPLAY_EVIDENCE_FILE).resolve()
        raw = _cache_raw(cache_path, codes)
        payload = json.loads(raw.decode("utf-8"))
        _updated, summaries = build_cache_plan(payload, codes=codes, days=days)
        for summary in summaries:
            for day, rows in summary["dates"].items():
                logger.info("PLAN cache code=%s anchor=%s date=%s rows=%s", summary["code"],
                            summary["anchor"], day,
                            json.dumps(rows, ensure_ascii=False, sort_keys=True) if rows else "-")
            if "error_offset" in summary:
                logger.info("PLAN cache code=%s error_offset %s -> %s", summary["code"],
                            *summary["error_offset"])
        display_removed = {}
        if display_path.exists():
            ledger = json.loads(display_path.read_text(encoding="utf-8"))
            _ledger, display_removed = build_display_plan(ledger, codes=codes, days=days)
        for code, per_day in sorted(display_removed.items()):
            for day, rows in sorted(per_day.items()):
                logger.info("PLAN display code=%s date=%s rows=%s", code, day,
                            json.dumps(rows, ensure_ascii=False))
        cache_changes = any(any(s["dates"].values()) for s in summaries)
        if not cache_changes and not display_removed:
            logger.info("NOTHING 指定基金与日期没有可剔除的学习样本")
            return 0
        if not args.execute:
            logger.info("DRY-RUN cache=%s sha256=%s display=%s", cache_path,
                        executor._digest(raw)[:12], display_path)
            return 0
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        if cache_changes:
            backup, _done = executor.execute_plan(
                cache_path, expected_digest=executor._digest(raw), main_codes=codes,
                stamp=stamp, backup_tag=BACKUP_TAG,
                plan_fn=lambda current: build_cache_plan(current, codes=codes, days=days),
            )
            logger.info("DONE cache backup=%s", backup.name)
        if display_path.exists():
            backup, removed = _write_display(display_path, codes=codes, days=days, stamp=stamp)
            if removed:
                logger.info("DONE display rows=%s backup=%s",
                            sum(len(v) for v in removed.values()), backup.name)
        return 0
    except Exception as exc:
        logger.error("FAIL reason=%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
