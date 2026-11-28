#!/usr/bin/env python3
"""只读核估值槽、四张误差表、v3 账本水位及 B1 下限。"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import re
import sys
from datetime import datetime
from pathlib import Path

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z")
PLAIN_CODE = re.compile(r"[A-Za-z0-9_-]+\Z")
TABLES = ("error_history", "candidate_errors", "shadow_errors", "model_shadow_errors")
# 纯常量镜像：core/quant_cache_store.py::read_manifest/ENTRY_SCHEMA、
# core/valuation/ledger_v3.py::LAYOUT_VERSION；不导入可能触发初始化的 core。
QUANT_LAYOUT = 6
QUANT_ENTRY_SCHEMA = "5.1"
LEDGER_LAYOUT = 3


def guard_path(data_dir: Path, path: Path):
    """拒绝数据根及其下任一符号链接路径分量。"""
    stop = data_dir.parent
    current = path
    while current != stop:
        if current.is_symlink():
            raise ValueError("数据路径符号链接")
        if current == data_dir:
            return
        if current == current.parent:
            break
        current = current.parent
    raise ValueError("路径越出数据根")


def read_json(path: Path, data_dir: Path):
    """只读 JSON，拒绝符号链接及读取期间发生的变化。"""
    guard_path(data_dir, path)
    before = path.stat()
    result = json.loads(path.read_text(encoding="utf-8"))
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (
        after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size
    ):
        raise ValueError("读取期间变化")
    return result


def code_filename(code: str) -> str:
    """按 v6 原始代码规则得出分片文件名。"""
    if not isinstance(code, str) or not code or code in {"_version", "_entry_versions"}:
        raise ValueError("代码非法")
    if PLAIN_CODE.fullmatch(code) and not code.startswith("_") and len(code.encode()) <= 240:
        return code
    return "__code_" + hashlib.sha256(code.encode("utf-8", "surrogatepass")).hexdigest()


def valid_ymd(value: str) -> bool:
    """只接受存在于公历中的八位日期。"""
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}", value):
        return False
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def finite(value):
    """只为诊断解析有限涨幅。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def watermark(rows):
    """返回数组行数与日期水位。"""
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("样本表结构非法")
    dates = [row["date"] for row in rows if isinstance(row.get("date"), str)]
    return {"count": len(rows), "latest_date": max(dates) if dates else None}


def tables(entry):
    """缺表单独标记，分支表逐分支计数。"""
    out = {}
    for key in TABLES:
        if key not in entry:
            out[key] = {"status": "missing"}
        elif key == "error_history":
            out[key] = {"status": "ok", **watermark(entry[key])}
        else:
            value = entry[key]
            if not isinstance(value, dict):
                raise ValueError("分支表结构非法")
            out[key] = {"status": "ok", "branches": {
                branch: watermark(rows) for branch, rows in sorted(value.items())
            }}
    return out


def slot_projection(slot):
    """只输出预先列明的估值字段。"""
    if not isinstance(slot, dict):
        raise ValueError("槽结构非法")
    fields = ("rate", "nav_date", "source", "display_rate", "display_source",
              "display_status", "updated_at", "nav_day_mode", "session_family",
              "sessions_version", "fx_pair", "fx_pp", "fx_mode", "learning_block",
              "carry_rate", "carry_source")
    result = {key: slot[key] for key in fields if key in slot}
    recovery = slot.get("fx_recovery")
    if recovery is not None:
        if not isinstance(recovery, dict):
            raise ValueError("FX 补算结构非法")
        keep_recovery = ("pair", "level_before", "ts_before", "level_after", "ts_after")
        result["fx_recovery"] = {key: recovery[key] for key in keep_recovery if key in recovery}
    sessions = slot.get("sessions")
    if sessions is not None:
        if not isinstance(sessions, dict):
            raise ValueError("场次结构非法")
        keep = ("raw_rate", "raw_source", "phase", "fx_pair", "fx_pp",
                "quote_as_of", "updated_at", "compoundable", "display_rate", "display_source",
                "fx_mode", "fx_known", "index_rate", "learning_block")
        if slot.get("sessions_version") != 1:
            raise ValueError("场次版本非法")
        if any(not isinstance(day, str) or not re.fullmatch(r"\d{8}", day)
               or not isinstance(item, dict) or item.get("session_date") != day
               or not isinstance(item.get("target_nav_date"), str)
               or finite(item.get("raw_rate")) is None
               or not isinstance(item.get("raw_source"), str)
               or item.get("phase") not in ("inflight", "closed")
               or not isinstance(item.get("updated_at"), str)
               for day, item in sessions.items()):
            raise ValueError("场次行非法")
        result["sessions"] = {day: {key: item[key] for key in keep if key in item}
                              for day, item in sorted(sessions.items())}
    shadow = slot.get("shadow")
    if shadow is not None:
        if not isinstance(shadow, dict):
            raise ValueError("影子槽非法")
        result["shadow"] = {key: value for key, value in shadow.items() if finite(value) is not None}
    return result


def b1_diagnostic(entry):
    """计算未按 B3 跨休市放宽的 3pp 下限影响面。"""
    actual = entry.get("actual")
    if not isinstance(actual, dict):
        return {"status": "missing_actual"}
    window = actual.get("official_window")
    if not isinstance(window, dict):
        return {"status": "missing_window"}
    rates = {day: finite(value) for day, value in window.items()
             if valid_ymd(day)}
    target = re.sub(r"\D", "", str(actual.get("date") or ""))
    if not valid_ymd(target):
        return {"status": "missing_actual_date"}
    rate = rates.get(target)
    others = sorted(abs(value) for day, value in rates.items()
                    if day < target and value is not None)
    affected = []
    if rate is not None and len(others) >= 8:
        p90 = others[min(len(others)-1, round(0.9 * (len(others)-1)))]
        without = min(30.0, 4.0*p90)
        with_floor = min(30.0, max(4.0*p90, 3.0))
        if with_floor > without:
            affected.append({"date": target, "abs_rate": abs(rate), "p90": p90,
                             "without_floor": without, "with_floor": with_floor,
                             "floor_changes_rejection": without < abs(rate) <= with_floor})
    rejected = entry.get("official_rate_rejected")
    if rejected is not None and not isinstance(rejected, list):
        raise ValueError("拒样诊断非法")
    return {"status": "ok", "target_date": target, "prior_samples": len(others),
            "floor_affected": affected,
            "recorded_b1_rejections": [item.get("date") for item in (rejected or [])
                                       if isinstance(item, dict) and item.get("rule") == "B1_outlier"],
            "scope": "latest_actual_prior_window_without_B3"}


def cache_entry(data_dir: Path, code: str):
    """按 core/quant_cache_store.py 的 v6/ENTRY_SCHEMA 契约读取分片。"""
    root = data_dir / "quant_cache"
    if root.is_symlink() or (root / "entries").is_symlink():
        raise ValueError("缓存目录符号链接")
    manifest = read_json(root / "_manifest.json", data_dir)
    if not isinstance(manifest, dict) or manifest.get("layout") != QUANT_LAYOUT or manifest.get("entry_schema") != QUANT_ENTRY_SCHEMA or not isinstance(manifest.get("tombstones"), dict):
        raise ValueError("v6 manifest 非法")
    path = root / "entries" / (code_filename(code) + ".json")
    if not path.exists():
        return None, "tombstoned" if code in manifest["tombstones"] else "missing"
    payload = read_json(path, data_dir)
    if not isinstance(payload, dict):
        raise ValueError("缓存分片身份非法")
    binding = payload.get("code") if path.stem.startswith("__code_") else payload.get("code", code)
    if (type(payload.get("version")) is not int
            or payload["version"] < 0 or not isinstance(payload.get("entry"), dict)
            or binding != code):
        raise ValueError("缓存分片身份非法")
    if payload["version"] <= manifest["tombstones"].get(code, -1):
        return None, "tombstoned"
    return payload["entry"], "ok"


def ledger_watermark(data_dir: Path, code: str):
    """按 core/valuation/ledger_v3.py 的 LAYOUT_VERSION 验证代次摘要与水位。"""
    root = data_dir / "valuation_ledger"
    meta = read_json(root / "_meta.json", data_dir)
    if root.is_symlink() or (root / "funds").is_symlink():
        raise ValueError("账本目录符号链接")
    if not isinstance(meta, dict) or meta.get("_schema_version") != LEDGER_LAYOUT:
        raise ValueError("v3 meta 非法")
    fund_dir = root / "funds" / hashlib.sha256(code.encode()).hexdigest()
    if not fund_dir.exists():
        return {"status": "missing"}
    if fund_dir.is_symlink():
        raise ValueError("账本目录符号链接")
    current = read_json(fund_dir / "CURRENT", data_dir)
    if not isinstance(current, dict) or current.get("code") != code:
        raise ValueError("账本身份非法")
    generation, digests = current.get("generation"), current.get("digests")
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation) or not isinstance(digests, dict) or set(digests) != {"pending", "paired_session_closed", "paired_in_progress", "paired_ids"}:
        raise ValueError("账本指针非法")
    out = {}
    for name in ("pending", "paired_session_closed", "paired_in_progress", "paired_ids"):
        digest = digests.get(name)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("账本摘要非法")
        path = fund_dir / "generations" / generation / (name + ".json")
        if path.is_symlink():
            raise ValueError("账本分区符号链接")
        guard_path(data_dir, path)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("账本分区摘要不符")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("rows"), list):
            raise ValueError("账本分区非法")
        rows = parsed["rows"]
        if name == "pending" and len(rows) != current.get("pending_count"):
            raise ValueError("账本 pending_count 不符")
        dates = [str(row.get("target_nav_date")) for row in rows
                 if isinstance(row, dict) and row.get("target_nav_date")]
        out[name] = {"count": len(rows), "latest_target_date": max(dates) if dates else None}
    return {"status": "ok", "partitions": out}


def probe(data_dir: Path, users: list[str], codes: list[str], mode: str):
    """按认证角色和基金清单限定范围后，只投影共享证据。"""
    auth = read_json(data_dir / ".fc_auth.json", data_dir)
    auth_users = auth.get("users") if isinstance(auth, dict) else None
    if not isinstance(auth_users, dict):
        raise ValueError("认证用户表非法")
    accounts, union = {}, set()
    for user in users:
        if not USERNAME.fullmatch(user):
            raise ValueError("用户名非法")
        if user not in auth_users:
            accounts[user] = {"status": "unknown_user"}
            continue
        account = auth_users[user]
        raw_role = account.get("role") if isinstance(account, dict) else None
        role = "admin" if raw_role is None else str(raw_role).strip().lower()
        if role == "read_only":
            accounts[user] = {"status": "excluded_role"}
            continue
        if role not in ("admin", "user"):
            accounts[user] = {"status": "unknown_role"}
            continue
        try:
            funds = read_json(data_dir / "users" / user / "funds.json", data_dir)
            if not isinstance(funds, dict) or funds.get("_schema_version") != "1.1":
                raise ValueError("持仓文档版本非法")
            funds = funds.get("funds")
            if not isinstance(funds, list):
                raise ValueError("持仓清单非法")
            from core.fund_sanitizer import addressable_codes, addressable_rows

            # 共享身份判据；拒绝坏行，不把过滤后的账户冒充完整覆盖。
            if len(addressable_rows(funds)) != len(funds):
                raise ValueError("持仓行代码非法")
            owned = addressable_codes(funds)
            scoped = sorted(owned & set(codes)) if codes else sorted(owned)
            accounts[user] = {"status": "ok", "role": role, "codes": scoped,
                              "requested_out_of_scope": sorted(set(codes)-owned) if codes else []}
            union.update(scoped)
        except (OSError, ValueError, TypeError) as exc:
            accounts[user] = {"status": "error", "error": type(exc).__name__}
    evidence = {}
    for code in sorted(union):
        try:
            entry, status = cache_entry(data_dir, code)
            row = {"status": status}
            if entry is not None:
                carry = entry.get("intraday_carry")
                if mode in ("all", "slots"):
                    if carry is None:
                        row["carry"] = {"status": "missing"}
                    elif isinstance(carry, dict):
                        keep = ("date", "est_rate", "est_rate_raw", "est_source",
                                "display_source", "effective_date", "est_time", "fx_pair", "fx_pp")
                        row["carry"] = {"status": "ok", "value": {
                            key: carry[key] for key in keep if key in carry}}
                    else:
                        raise ValueError("carry 结构非法")
                if mode in ("all", "slots"):
                    pending = entry.get("pending_estimates")
                    if pending is None:
                        row["slots"] = {"status": "missing"}
                    elif not isinstance(pending, dict):
                        raise ValueError("估值槽非法")
                    else:
                        row["slots"] = {"status": "ok", "dates": {
                            day: slot_projection(slot) for day, slot in sorted(pending.items())}}
                if mode in ("all", "errors"):
                    row["tables"] = tables(entry)
                if mode in ("all", "b1"):
                    row["b1"] = b1_diagnostic(entry)
            if mode in ("all", "errors"):
                try:
                    row["ledger"] = ledger_watermark(data_dir, code)
                except (OSError, ValueError, TypeError) as exc:
                    row["ledger"] = {"status": "error", "error": type(exc).__name__}
            # JSON 标准不允许 NaN/Inf；坏值只隔离该基金，其他基金证据仍保留。
            json.dumps(row, ensure_ascii=False, allow_nan=False)
            evidence[code] = row
        except (OSError, ValueError, TypeError) as exc:
            evidence[code] = {"status": "error", "error": type(exc).__name__}
    result = {"mode": mode, "accounts": accounts, "funds": evidence,
              "unmatched_codes": sorted(set(codes) - union)}
    result["complete"] = (bool(union) and not result["unmatched_codes"]
                          and all(item["status"] in ("ok", "excluded_role")
                                  for item in accounts.values())
                          and all(item["status"] == "ok"
                                  and all(value.get("status") == "ok"
                                          for key, value in item.items()
                                          if key in ("slots", "carry", "b1", "ledger"))
                                  and all(value.get("status") == "ok"
                                          for value in item.get("tables", {}).values())
                                  for item in evidence.values()))
    return result


def main(argv=None):
    """CLI 入口；错误也返回结构化 JSON。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="数据目录；stdin 执行未指定时用当前目录/data")
    parser.add_argument("--users", nargs="+", required=True)
    parser.add_argument("--codes", nargs="*", default=[])
    parser.add_argument("--mode", choices=("all", "slots", "errors", "b1"), default="all")
    parser.add_argument("--json", action="store_true", help="输出 JSON（默认也是 JSON）")
    args = parser.parse_args(argv)
    script_file = globals().get("__file__", "")
    default_dir = (Path.cwd() / "data" if not script_file or str(script_file).startswith("<")
                   else Path(script_file).resolve().parents[1] / "data")
    data_dir = args.data_dir if args.data_dir is not None else default_dir
    if script_file and not str(script_file).startswith("<"):
        # 直接运行 scripts/ 文件时定位仓库内的纯标准库身份原语；stdin 用当前目录。
        sys.path.insert(0, str(Path(script_file).resolve().parents[1]))
    logging.basicConfig(level=logging.WARNING, format=LOG_FORMAT, stream=sys.stderr)
    try:
        result = probe(data_dir, args.users, args.codes, args.mode)
        sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")
        return 0 if result["complete"] else 2
    except (OSError, ValueError, TypeError, ImportError) as exc:
        logging.getLogger(__name__).error("探针失败：%s", type(exc).__name__)
        sys.stdout.write(json.dumps({"status": "error", "error": type(exc).__name__}) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
