#!/usr/bin/env python3
"""带外留存最终展示与因子原行；默认只读预演，不导入应用、不抓行情。"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import logging
import math
import random
import statistics
import os
import re
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODES = ("017730", "270023", "018229")
MODELS = {"factor_pool": "forward_watermark", "factor_pool_v2": "forward_watermark_v2"}
DISPLAY_FIELDS = {"date", "estimate", "official", "diff", "source", "display_policy_version",
                  "captured_at", "official_base_nav", "close_estimate"}
FACTOR_FIELDS = {"date", "est", "official", "diff", "formula_version", "mode", "recorded_at",
                 "betas", "factor_keys", "formula_params", "basket_fingerprint", "source_fingerprint",
                 "candidate_identity", "weights", "backfill", "is_backfill"}
DIAGNOSTIC_FIELDS = {"date", "display_policy_version", "reason", "block", "estimate", "official"}
WARN_BYTES = 20 * 1024 * 1024
MAX_BYTES = 128 * 1024 * 1024
TOLERANCE = Decimal("0.00011")
logger = logging.getLogger("forward_display_archive")


class ArchiveError(ValueError):
    """源或归档不可信时显式失败，不能按空表覆盖。"""


def canonical(value):
    """统一摘要编码，不把采集时刻混进原行身份。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def day(value):
    if not isinstance(value, str):
        raise ArchiveError("日期缺失")
    value = value if "-" in value else f"{value[:4]}-{value[4:6]}-{value[6:]}"
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ArchiveError("日期不是标准格式")
    return value


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ArchiveError("数值缺失")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ArchiveError("数值非法") from exc
    if not result.is_finite():
        raise ArchiveError("数值非有限")
    return result


def stamp(value, *, date_only=False):
    if not isinstance(value, str):
        raise ArchiveError("采集时刻缺失")
    if date_only and len(value) == 10:
        return day(value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ArchiveError("采集时刻缺时区")
    return parsed.date().isoformat()


def label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value):
        raise ArchiveError("身份缺失或非法")
    return value


# 展示身份:全局展示策略版本,或 v1.15.2 起某只基金被候选记账台的候选接管展示时它那一段的身份
# (``<全局版本>+lab.<实例>.<候选>@<公式版本>#s<开关段>``,core/valuation/champion_model.display_identity)。
POLICY_RE = re.compile(
    r"display_policy_v[0-9]+(?:(?:\+lab\.(?:cn|hk|us)\.[a-z0-9_]{1,64}"
    r"|_etf1\+lab\.cn\.lab_track_(?:beta|unit))@[A-Za-z0-9_]{1,80}#s[0-9]{1,6})?")


def policy_label(value):
    """展示身份的格式检查:普通标签,或候选那一类身份(带 ``+ @ #``,普通标签的字符集不收)。"""
    if isinstance(value, str) and len(value) <= 160 and POLICY_RE.fullmatch(value):
        return value
    return label(value)


def _pairs_unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError("JSON有重复键")
        result[key] = value
    return result


def read_json(path):
    """只读完整文件；拒绝重复键、非标准浮点与过大输入。"""
    if path.is_symlink():
        raise ArchiveError("拒绝符号链接数据文件")
    with path.open("rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ArchiveError("文件超过容量上限")
    def bad_constant(_value):
        raise ArchiveError("JSON含非有限数值")
    payload = json.loads(raw, object_pairs_hook=_pairs_unique, parse_constant=bad_constant)
    if not isinstance(payload, dict):
        raise ArchiveError("JSON根不是对象")
    return payload, hashlib.sha256(raw).hexdigest()


def row_issues(kind, raw):
    """原行资格独立复算；缺身份只诊断，绝不补成现行公式。"""
    try:
        target = day(raw.get("date"))
        if kind == "diagnostic":
            policy_label(raw.get("display_policy_version"))
            label(raw.get("reason"))
            return []
        estimate = number(raw.get("estimate" if kind == "display" else "est"))
        official = number(raw.get("official"))
        if abs(estimate - official - number(raw.get("diff"))) > TOLERANCE:
            raise ArchiveError("diff不自洽")
        if kind == "display":
            policy = policy_label(raw.get("display_policy_version"))
            if not POLICY_RE.fullmatch(policy):
                raise ArchiveError("展示策略不可识别")
            if stamp(raw.get("captured_at")) < target:
                raise ArchiveError("展示采集早于目标日")
            source = raw.get("source")
            if not isinstance(source, str) or not source or source == "官方" or "盘中" in source:
                raise ArchiveError("非可用最终展示")
            if number(raw.get("official_base_nav")) <= 0:
                raise ArchiveError("官净基准缺失")
            if raw.get("close_estimate") is not None:
                number(raw["close_estimate"])
        elif kind == "factor":
            for key in ("formula_version", "basket_fingerprint", "source_fingerprint"):
                label(raw.get(key))
            params = raw.get("formula_params")
            if not isinstance(params, dict) or not params:
                raise ArchiveError("因子参数身份缺失")
            for value in params.values():
                number(value)
            keys = raw.get("factor_keys")
            betas = raw.get("betas")
            if not isinstance(keys, list) or not keys or len(set(keys)) != len(keys):
                raise ArchiveError("因子集合身份缺失")
            for key in keys:
                label(key)
            if not isinstance(betas, dict) or set(betas) != set(keys):
                raise ArchiveError("因子系数与集合不符")
            for value in betas.values():
                number(value)
            if "candidate_identity" in raw and raw["candidate_identity"] != "factor_pool:" + raw["formula_version"]:
                raise ArchiveError("候选身份与公式不符")
            if raw.get("mode") != "same":
                raise ArchiveError("因子日期映射非本批same")
            if stamp(raw.get("recorded_at"), date_only=True) < target:
                raise ArchiveError("因子落盘早于目标日")
            for key in ("backfill", "is_backfill"):
                if key in raw and not isinstance(raw[key], bool):
                    raise ArchiveError("回填标记非法")
                if raw.get(key):
                    raise ArchiveError("回填不计前向")
        else:
            raise ArchiveError("未知原行类型")
    except (ValueError, TypeError, OverflowError) as exc:
        return [str(exc)]
    return []


def lifecycle(raw, model, epoch):
    """动态系数和每日水位不属于模型生命周期身份。"""
    return {"model": model, "epoch": epoch, **{key: raw.get(key) for key in (
        "formula_version", "formula_params", "basket_fingerprint", "source_fingerprint", "mode", "factor_keys")}}


def event_id(record):
    return digest([record["kind"], record["code"], record["partition"], record["date"], record["row_sha256"]])


def empty_archive():
    return {"schema_version": 1, "instances": {}, "content_sha256": digest({})}


def validate_archive(payload):
    """归档坏一处即拒绝写回；摘要校验覆盖原行、生命周期与冻结输入。"""
    if set(payload) != {"schema_version", "instances", "content_sha256"} or payload["schema_version"] != 1:
        raise ArchiveError("归档schema非法")
    if not isinstance(payload["instances"], dict):
        raise ArchiveError("归档实例层非法")
    if digest(payload["instances"]) != payload["content_sha256"]:
        raise ArchiveError("归档内容摘要错误")
    for name, instance in payload["instances"].items():
        label(name)
        required = {"sources", "records", "lifecycles", "streams", "batches", "frozen", "warnings"}
        if not required <= set(instance) or set(instance) - required - {"source_imports", "epoch_overrides", "stream_imports"}:
            raise ArchiveError("归档实例字段非法")
        if any(not isinstance(value, dict) for value in instance.values()):
            raise ArchiveError("归档分区不是对象")
        if set(instance["sources"]) != {"display", "factor"} or any(
                not isinstance(v, str) for v in instance["sources"].values()):
            raise ArchiveError("归档来源身份非法")
        for key, identity in instance["lifecycles"].items():
            if not isinstance(identity, dict) or digest(identity) != key:
                raise ArchiveError("生命周期摘要错误")
        for key, state in instance["streams"].items():
            if not isinstance(state, dict) or set(state) != {"code", "model", "epoch", "floor", "watermark", "paused"}:
                raise ArchiveError("水位状态非法")
            if state["code"] not in CODES or state["model"] not in MODELS or not isinstance(state["paused"], bool):
                raise ArchiveError("水位身份非法")
            label(state["epoch"])
            if key != digest([state["code"], state["model"], state["epoch"]]):
                raise ArchiveError("水位摘要错误")
            for value in (state["floor"], state["watermark"]):
                if value is not None and day(value) != value:
                    raise ArchiveError("水位不是标准日期")
        for key, batch in instance["batches"].items():
            if not isinstance(batch, dict) or set(batch) != {"inputs", "collected_at", "collector_version"}:
                raise ArchiveError("采集批次非法")
            if digest(batch["inputs"]) != key or batch["collector_version"] != 1:
                raise ArchiveError("采集批次摘要错误")
            stamp(batch["collected_at"])
        normalize_stream_epochs(instance.get("epoch_overrides", {}))
        for kind, batch_key in instance.get("source_imports", {}).items():
            if kind not in {"display", "factor"} or batch_key not in instance["batches"]:
                raise ArchiveError("首次源导入批次非法")
            if instance["batches"][batch_key]["inputs"].get(kind) in (None, "unavailable"):
                raise ArchiveError("首次源导入没有可用来源")
        for stream_key, batch_key in instance.get("stream_imports", {}).items():
            kind = _import_source(stream_key)
            if batch_key not in instance["batches"] or instance["batches"][batch_key]["inputs"].get(kind) in (None, "unavailable"):
                raise ArchiveError("首次分流导入没有可用来源")
        for key, record in instance["records"].items():
            if not isinstance(record, dict) or set(record) != {"kind", "code", "partition", "date", "raw", "row_sha256", "batch", "origin"}:
                raise ArchiveError("归档原行结构非法")
            if record["code"] not in CODES or record["kind"] not in {"display", "factor", "diagnostic"}:
                raise ArchiveError("归档原行身份非法")
            if record["origin"] not in {"existing_record_import", "observed_record"}:
                raise ArchiveError("原行导入来源非法")
            allowed = {"display": DISPLAY_FIELDS, "factor": FACTOR_FIELDS, "diagnostic": DIAGNOSTIC_FIELDS}[record["kind"]]
            if not isinstance(record["raw"], dict) or set(record["raw"]) - allowed:
                raise ArchiveError("归档原行有未知字段")
            if not isinstance(record["raw"], dict) or digest(record["raw"]) != record["row_sha256"]:
                raise ArchiveError("归档原行摘要错误")
            if day(record["raw"].get("date")) != record["date"] or event_id(record) != key:
                raise ArchiveError("归档原行键错误")
            if record["batch"] not in instance["batches"]:
                raise ArchiveError("原行采集批次缺失")
            if record["kind"] == "factor":
                identity = instance["lifecycles"].get(record["partition"])
                if not identity or identity != lifecycle(record["raw"], identity["model"], identity["epoch"]):
                    raise ArchiveError("原行生命周期不符")
            elif record["partition"] != record["raw"].get("display_policy_version", "unversioned"):
                raise ArchiveError("展示策略分区不符")
        for frozen_key, frozen in instance["frozen"].items():
            if not isinstance(frozen, dict) or set(frozen) != {"rows", "sha256", "created_at"}:
                raise ArchiveError("冻结输入非法")
            if not isinstance(frozen["rows"], list) or len(frozen["rows"]) != 40 or digest(frozen["rows"]) != frozen["sha256"]:
                raise ArchiveError("冻结输入摘要错误")
            dates = [row["date"] for row in frozen["rows"]]
            if len(set(dates)) != 40 or dates != sorted(dates):
                raise ArchiveError("冻结日期不是40个独立有序日")
            for row in frozen["rows"]:
                if not isinstance(row, dict) or set(row) != {"date", "baseline", "candidate", "official", "display_event", "factor_event"}:
                    raise ArchiveError("冻结输入字段非法")
                if row.get("display_event") not in instance["records"] or row.get("factor_event") not in instance["records"]:
                    raise ArchiveError("冻结输入原行缺失")
                a, b = (instance["records"][row[k]] for k in ("display_event", "factor_event"))
                if (a["kind"] != "display" or b["kind"] != "factor" or a["code"] != b["code"]
                        or a["date"] != b["date"] or row["date"] != a["date"]
                        or frozen_key != digest([a["partition"], b["partition"], a["code"]])
                        or row["baseline"] != a["raw"]["estimate"] or row["candidate"] != b["raw"]["est"]
                        or row["official"] != a["raw"]["official"]):
                    raise ArchiveError("冻结输入与原行不符")
            stamp(frozen["created_at"])


def load_archive(path):
    if path.is_symlink():
        raise ArchiveError("拒绝符号链接归档")
    if not path.exists():
        if path.with_suffix(path.suffix + ".bak").exists():
            raise ArchiveError("归档缺失但备份存在，拒绝重新初始化")
        return empty_archive()
    payload, _sha = read_json(path)
    validate_archive(payload)
    return payload


def _source(path, kind):
    payload, sha = read_json(path)
    if kind == "display":
        if payload.get("version") != 1 or any(not isinstance(payload.get(k), dict) for k in ("history", "diagnostics")):
            raise ArchiveError("展示源schema非法")
    elif payload.get("_version") != "1":
        raise ArchiveError("因子源schema非法")
    return payload, sha


def _state(instance, code, model, epoch, watermark):
    states = instance["streams"]
    key = digest([code, model, epoch])
    if key not in states:
        previous = [s for s in states.values() if s["code"] == code and s["model"] == model]
        floors = [s["watermark"] for s in previous if s["watermark"]]
        floor = max(floors + ([watermark] if watermark and previous else []), default=None)
        states[key] = {"code": code, "model": model, "epoch": epoch, "floor": floor,
                       "watermark": None, "paused": False}
    state = states[key]
    if state["watermark"] and watermark < state["watermark"]:
        state["paused"] = True
    elif not state["paused"]:
        state["watermark"] = watermark
    return state


def _window_warning(instance, kind, code, partition, rows):
    """源窗口越过上次归档时留覆盖告警，不虚构漏掉的日期。"""
    current = [day(r.get("date")) for r in rows if isinstance(r, dict)]
    previous = [r["date"] for r in instance["records"].values()
                if r["kind"] == kind and r["code"] == code and r["partition"] == partition]
    if current and previous and min(current) > max(previous):
        warning = {"reason": "source_window_passed", "kind": kind, "code": code,
                   "partition": partition, "previous_last": max(previous), "current_first": min(current)}
        instance["warnings"].setdefault(digest(warning), warning)
        return True
    return False


def _add(instance, kind, code, partition, raw, batch, origin):
    record = {"kind": kind, "code": code, "partition": partition, "date": day(raw.get("date")),
              "raw": copy.deepcopy(raw), "row_sha256": digest(raw), "batch": batch, "origin": origin}
    key = event_id(record)
    instance["records"].setdefault(key, record)


def normalize_stream_epochs(overrides):
    """仅接受基金／模型的明确覆盖，普通cron重跑沿用归档中保存的选择。"""
    if not isinstance(overrides, dict):
        raise ArchiveError("单流水位配置不是对象")
    result = {}
    for key, value in overrides.items():
        if not isinstance(key, str) or key.count("/") != 1:
            raise ArchiveError("单流身份格式应为代码/模型")
        code, model = key.split("/")
        if code not in CODES or model not in MODELS:
            raise ArchiveError("单流身份不在白名单")
        result[key] = label(value)
    return result


def parse_stream_epochs(values):
    result = {}
    for value in values:
        if value.count("=") != 1:
            raise ArchiveError("单流参数应为代码/模型=epoch")
        key, epoch = value.split("=")
        if key in result:
            raise ArchiveError("同一流不能重复指定epoch")
        result[key] = epoch
    return normalize_stream_epochs(result)


def _warn(instance, warning):
    instance["warnings"].setdefault(digest(warning), warning)


def _format_rows(instance, rows, allowed, scope, batch, failures):
    """格式坏行不入原行表；留下源批次、行摘要与原因，其余行继续留存。"""
    if not isinstance(rows, list):
        raise ArchiveError("原行集合不是列表")
    accepted = []
    for index, raw in enumerate(rows):
        try:
            if not isinstance(raw, dict) or set(raw) - allowed:
                raise ArchiveError("原行含未知字段或不是对象")
            day(raw.get("date"))
            if scope[0] == "display":
                policy_label(raw.get("display_policy_version", "unversioned"))
            accepted.append(raw)
        except (ValueError, TypeError) as exc:
            failures.append((scope, type(exc).__name__))
            _warn(instance, {"reason": "row_format_rejected", "scope": list(scope), "batch": batch,
                             "row_index": index, "row_sha256": digest(raw), "detail": str(exc)})
    return accepted


def _legacy_source_imports(instance):
    """兼容旧候选档：按源类型最早留存原行推断入口，不改写既有origin。"""
    result = {}
    for record in instance["records"].values():
        kind = "factor" if record["kind"] == "factor" else "display"
        batch = record["batch"]
        at = datetime.fromisoformat(instance["batches"][batch]["collected_at"].replace("Z", "+00:00"))
        previous = datetime.fromisoformat(instance["batches"][result[kind]]["collected_at"].replace("Z", "+00:00")) if kind in result else None
        if previous is None or at < previous:
            result[kind] = batch
    return result


def _import_source(key):
    """首导分流键只允许三只及两个模型；诊断使用展示文件。"""
    parts = key.split("/") if isinstance(key, str) else []
    if len(parts) == 2 and parts[0] in {"display", "diagnostic"} and parts[1] in CODES:
        return "display"
    if len(parts) == 3 and parts[0] == "factor" and parts[1] in CODES and parts[2] in MODELS:
        return "factor"
    raise ArchiveError("首导分流身份非法")


def _legacy_stream_imports(instance):
    """兼容旧档的整源成功标记与原行，保留原origin，不重贴来源。"""
    result = {}
    # 只用旧档显式保存的整源成功标记，不能用推断的单行入口替整源背书。
    source_imports = instance.get("source_imports", {})
    for code in CODES:
        for kind in ("display", "diagnostic"):
            if "display" in source_imports:
                result[f"{kind}/{code}"] = source_imports["display"]
        for model in MODELS:
            if "factor" in source_imports:
                result[f"factor/{code}/{model}"] = source_imports["factor"]
    for record in instance["records"].values():
        key = f"{record['kind']}/{record['code']}"
        if record["kind"] == "factor":
            key += "/" + instance["lifecycles"][record["partition"]]["model"]
        batch = record["batch"]
        at = datetime.fromisoformat(instance["batches"][batch]["collected_at"].replace("Z", "+00:00"))
        before = datetime.fromisoformat(instance["batches"][result[key]]["collected_at"].replace("Z", "+00:00")) if key in result else None
        if before is None or at < before:
            result[key] = batch
    return result


def _pause_reasons(instance, code, model, epoch):
    reasons = {w.get("cause") for w in instance["warnings"].values() if isinstance(w, dict)
               and w.get("reason") == "stream_paused" and w.get("code") == code
               and w.get("model") == model and w.get("epoch") == epoch and isinstance(w.get("cause"), str)}
    return sorted(reasons) or ["legacy_unclassified_pause"]

def collect(payload, *, sources, instance_name, epoch, now, stream_epochs=None):
    """新暂停边沿报错、持续暂停告警；格式错误仅阻断相关组的本轮冻结。"""
    label(instance_name)
    label(epoch)
    instance = payload["instances"].setdefault(instance_name, {
        "sources": {k: str(p.resolve()) for k, p in sources.items()}, "records": {},
        "lifecycles": {}, "streams": {}, "batches": {}, "frozen": {}, "warnings": {},
        "source_imports": {}, "epoch_overrides": {}, "stream_imports": {},
    })
    if instance["sources"] != {k: str(p.resolve()) for k, p in sources.items()}:
        raise ArchiveError("同一实例禁止混入其他来源路径")
    if "stream_imports" not in instance:
        instance["stream_imports"] = _legacy_stream_imports(instance)
    stream_imports = instance["stream_imports"]
    if "source_imports" not in instance:
        instance["source_imports"] = _legacy_source_imports(instance)
    imports = instance["source_imports"]
    overrides = instance.setdefault("epoch_overrides", {})
    requested = normalize_stream_epochs({} if stream_epochs is None else stream_epochs)
    for key, target_epoch in requested.items():
        code, model = key.split("/")
        current_epoch = overrides.get(key, epoch)
        if target_epoch != current_epoch and digest([code, model, target_epoch]) in instance["streams"]:
            raise ArchiveError("单流切换不能复用旧epoch，需显式选择全新批次")
    overrides.update(requested)
    inputs = {"epoch": epoch, "stream_epochs": dict(overrides)}
    loaded, failures, new_pauses = {}, [], []
    for kind, path in sources.items():
        try:
            loaded[kind], inputs[kind] = _source(path, kind)
        except (OSError, ValueError, TypeError) as exc:
            inputs[kind] = "unavailable"
            failures.append(((kind, None, None, None), type(exc).__name__))
    if not loaded:
        raise ArchiveError("没有可用的归档源")
    if "factor" in loaded:
        inputs["watermarks"] = {code: {model: loaded["factor"].get(code, {}).get(wm)
                                       for model, wm in MODELS.items()}
                                for code in CODES if isinstance(loaded["factor"].get(code), dict)}
    batch = digest(inputs)
    instance["batches"].setdefault(batch, {"inputs": inputs, "collected_at": now, "collector_version": 1})
    for kind, source in loaded.items():
        for code in CODES:
            code_scope = (kind, code, None, None)
            try:
                if kind == "display":
                    for table, record_kind, allowed in (("history", "display", DISPLAY_FIELDS),
                                                       ("diagnostics", "diagnostic", DIAGNOSTIC_FIELDS)):
                        import_key = f"{record_kind}/{code}"
                        origin = "observed_record" if import_key in stream_imports else "existing_record_import"
                        accepted = _format_rows(instance, source[table].get(code, []), allowed, code_scope, batch, failures)
                        partitions = defaultdict(list)
                        for raw in accepted:
                            partitions[raw.get("display_policy_version", "unversioned")].append(raw)
                        if record_kind == "display":
                            for partition, rows in partitions.items():
                                _window_warning(instance, record_kind, code, partition, rows)
                        for raw in accepted:
                            _add(instance, record_kind, code, raw.get("display_policy_version", "unversioned"), raw, batch, origin)
                        stream_imports.setdefault(import_key, batch)
                else:
                    entry = source.get(code)
                    if not isinstance(entry, dict):
                        raise ArchiveError("因子基金层缺失")
                    for model, watermark_key in MODELS.items():
                        selected_epoch = overrides.get(f"{code}/{model}", epoch)
                        scope = (kind, code, model, selected_epoch)
                        try:
                            rows = entry.get(model, [])
                            if not isinstance(rows, list):
                                raise ArchiveError("因子行集合非法")
                            import_key = f"factor/{code}/{model}"
                            origin = "observed_record" if import_key in stream_imports else "existing_record_import"
                            accepted = _format_rows(instance, rows, FACTOR_FIELDS, scope, batch, failures)
                            partitions = defaultdict(list)
                            for raw in accepted:
                                identity = lifecycle(raw, model, selected_epoch)
                                partition = digest(identity)
                                instance["lifecycles"].setdefault(partition, identity)
                                partitions[partition].append(raw)
                            previous = any(r["kind"] == "factor" and r["code"] == code
                                           and instance["lifecycles"][r["partition"]]["model"] == model
                                           and instance["lifecycles"][r["partition"]]["epoch"] == selected_epoch
                                           for r in instance["records"].values())
                            old_state = instance["streams"].get(digest([code, model, selected_epoch]))
                            was_paused = bool(old_state and old_state["paused"])
                            state = None
                            try:
                                wm = day(entry.get(watermark_key))
                            except (ValueError, TypeError) as exc:
                                # 水位格式坏仍留存原行；没有新可信水位，不推进资格边界。
                                failures.append((scope, type(exc).__name__))
                                _warn(instance, {"reason": "input_format_rejected", "scope": list(scope),
                                                 "batch": batch, "detail": str(exc)})
                            else:
                                state = _state(instance, code, model, selected_epoch, wm)
                                cause = "watermark_regressed" if state["paused"] and not was_paused else None
                                if not rows and previous:
                                    state["paused"] = True
                                    cause = "history_disappeared"
                                for partition, group in partitions.items():
                                    # 坏行可能正好是重叠窗口，不据过滤后的缺口判定历史断裂。
                                    if len(accepted) == len(rows) and _window_warning(instance, "factor", code, partition, group):
                                        state["paused"] = True
                                        cause = "continuity_unverified"
                                if state["paused"]:
                                    if not was_paused:
                                        pause = {"code": code, "model": model, "epoch": selected_epoch, "cause": cause}
                                        new_pauses.append(pause)
                                        _warn(instance, {"reason": "stream_paused", **pause})
                                    logger.warning("流暂停 code=%s model=%s epoch=%s reasons=%s", code, model, selected_epoch,
                                                   _pause_reasons(instance, code, model, selected_epoch))
                            for partition, group in partitions.items():
                                for raw in group:
                                    _add(instance, "factor", code, partition, raw, batch, origin)
                            # 可读快照即确立本流首导；一条坏行不让未来新增行永远冒充首导。
                            stream_imports.setdefault(import_key, batch)
                        except (ValueError, TypeError) as exc:
                            failures.append((scope, type(exc).__name__))
                            _warn(instance, {"reason": "input_format_rejected", "scope": list(scope),
                                             "batch": batch, "detail": str(exc)})
            except (ValueError, TypeError) as exc:
                failures.append((code_scope, type(exc).__name__))
                _warn(instance, {"reason": "input_format_rejected", "scope": list(code_scope),
                                 "batch": batch, "detail": str(exc)})
        if not any(scope[0] == kind for scope, _reason in failures):
            imports.setdefault(kind, batch)
    errors = [f"{'/'.join(str(v) for v in scope if v is not None)}:{reason}" for scope, reason in failures]
    errors.extend(f"factor/{p['code']}/{p['model']}/{p['epoch']}:new_pause:{p['cause']}" for p in new_pauses)
    return instance, errors, failures, new_pauses


def _group_failures(failures, code, identity):
    """整源失败影响全部，本基金展示或本模型epoch失败仅阻断本组。"""
    return [f"{'/'.join(str(v) for v in scope if v is not None)}:{reason}" for scope, reason in failures
            if (scope[1] is None or scope[1] == code)
            and (scope[0] == "display" or scope[2] is None
                 or (scope[2] == identity["model"] and scope[3] == identity["epoch"]))]


def comparison(rows):
    """描述性误差比较；不调用运行时选择器，也不自动晋升。"""
    if not rows:
        return None
    baseline = [float(number(r["baseline"]) - number(r["official"])) for r in rows]
    candidate = [float(number(r["candidate"]) - number(r["official"])) for r in rows]
    def metrics(values):
        absolute = sorted(abs(v) for v in values)
        return {"mae": statistics.mean(absolute), "bias": statistics.mean(values),
                "p90": absolute[math.ceil(.9 * len(values)) - 1], "max": absolute[-1]}
    delta = [abs(a) - abs(b) for a, b in zip(baseline, candidate)]
    ci = None
    if len(rows) >= 2:
        rng = random.Random(20261016)  # 固定重放种子，不随观察结果挑种子。
        samples = sorted(statistics.mean(rng.choices(delta, k=len(delta))) for _ in range(2000))
        ci = [samples[49], samples[1949]]
    cut = len(rows) // 2
    return {"baseline": metrics(baseline), "candidate": metrics(candidate),
            "delta_mae": statistics.mean(delta), "bootstrap_95_ci": ci,
            "bootstrap_seed": 20261016, "bootstrap_resamples": 2000,
            "daily_wins": sum(b > 0 for b in delta),
            "halves": [{"baseline": metrics(baseline[a:b]), "candidate": metrics(candidate[a:b])}
                       for a, b in ((0, cut), (cut, len(rows))) if a < b]}

def report(instance, *, now, freeze=False, input_failures=()):
    """每个策略／生命周期／基金独立配对；不把单侧数量当共同日。"""
    displays, factors, diagnostics = defaultdict(lambda: defaultdict(list)), defaultdict(lambda: defaultdict(list)), set()
    invalid, invalid_reasons = Counter(), Counter()
    for record in instance["records"].values():
        kind, code, partition, target = (record[k] for k in ("kind", "code", "partition", "date"))
        issues = row_issues(kind, record["raw"])
        if issues:
            invalid[kind] += 1
            invalid_reasons.update(f"{kind}:{reason}" for reason in issues)
        if kind == "diagnostic":
            # 原诊断存在但元数据残缺时也保守排除，不使旧有效记录重新获资格。
            diagnostics.add((partition, code, target))
        else:
            (displays if kind == "display" else factors)[(partition, code)][target].append(record)
    groups = []
    for (policy, code), base in sorted(displays.items()):
        for (partition, factor_code), candidates in sorted(factors.items()):
            if code != factor_code:
                continue
            identity = instance["lifecycles"][partition]
            state = instance["streams"].get(digest([code, identity["model"], identity["epoch"]]))
            paired, excluded = [], defaultdict(int)
            for target in sorted(set(base) | set(candidates)):
                left, right = base.get(target, []), candidates.get(target, [])
                if not left or not right:
                    excluded["missing_side"] += 1
                elif len(left) != 1 or len(right) != 1:
                    excluded["conflict"] += 1
                elif row_issues("display", left[0]["raw"]) or row_issues("factor", right[0]["raw"]):
                    excluded["invalid_row"] += 1
                elif (policy, code, target) in diagnostics:
                    excluded["display_diagnostic"] += 1
                elif state is None or state["paused"] or not state["watermark"] or target > state["watermark"]:
                    excluded["watermark_unverified"] += 1
                elif state["floor"] and target <= state["floor"]:
                    excluded["before_epoch_floor"] += 1
                else:
                    a, b = left[0]["raw"], right[0]["raw"]
                    if abs(number(a["official"]) - number(b["official"])) > Decimal("0.0001"):
                        excluded["official_mismatch"] += 1
                        continue
                    paired.append({"date": target, "baseline": a["estimate"], "candidate": b["est"],
                                   "official": a["official"], "display_event": event_id(left[0]),
                                   "factor_event": event_id(right[0])})
            key = digest([policy, partition, code])
            blocking = _group_failures(input_failures, code, identity)
            paused = bool(state and state["paused"])
            reasons = _pause_reasons(instance, code, identity["model"], identity["epoch"]) if paused else []
            if freeze and not blocking and len(paired) >= 40 and key not in instance["frozen"]:
                rows = paired[:40]
                instance["frozen"][key] = {"rows": rows, "sha256": digest(rows), "created_at": now}
            frozen = instance["frozen"].get(key)
            valid_frozen = bool(frozen and all(row in paired for row in frozen["rows"]))
            groups.append({"code": code, "display_policy_version": policy, "lifecycle": partition,
                           "model": identity["model"], "epoch": identity["epoch"], "identity": identity, "common_days": len(paired),
                           "dates": [r["date"] for r in paired], "excluded": dict(excluded),
                           "ready_40": len(paired) >= 40, "frozen_valid": valid_frozen,
                           "blocking_inputs": blocking, "source_inputs_ok": not blocking and not paused,
                           "stream_paused": paused, "pause_reasons": reasons,
                           "review_ready": not blocking and len(paired) >= 40 and valid_frozen,
                           "frozen_sha256": frozen["sha256"] if frozen else None,
                           "metrics_days": min(40, len(paired)) if not frozen else (40 if valid_frozen else 0),
                           "metrics": comparison(paired[:40] if frozen is None else frozen["rows"]) if (not frozen or valid_frozen) else None})
    return {"groups": groups, "invalid_rows": dict(invalid), "invalid_reasons": dict(invalid_reasons),
            "warnings": list(instance["warnings"].values())}


@contextmanager
def archive_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    if lock.is_symlink():
        raise ArchiveError("拒绝符号链接锁")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_write(path, data):
    """同目录原子替换；失败只清理本次创建的临时文件。"""
    if path.is_symlink():
        raise ArchiveError("拒绝符号链接输出")
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def run(*, display_file, factor_file, archive_file, instance_name, epoch, execute=False, now=None, stream_epochs=None):
    stream_epochs = normalize_stream_epochs({} if stream_epochs is None else stream_epochs)
    sources = {"display": Path(display_file), "factor": Path(factor_file)}
    archive_file = Path(archive_file)
    backup = archive_file.with_suffix(archive_file.suffix + ".bak")
    destinations = [archive_file, backup, archive_file.with_suffix(archive_file.suffix + ".lock")]
    for destination in destinations:
        for source in sources.values():
            if destination.resolve() == source.resolve() or (destination.exists() and source.exists() and destination.samefile(source)):
                raise ArchiveError("归档输出不可覆盖源文件")
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")

    def prepare():
        payload = load_archive(archive_file)
        before = canonical(payload)
        instance, errors, failures, new_pauses = collect(payload, sources=sources, instance_name=instance_name,
                                             epoch=epoch, now=now, stream_epochs=stream_epochs)
        summary = report(instance, now=now, freeze=True, input_failures=failures)
        summary["source_inputs_ok"] = not errors
        summary["new_pauses"] = new_pauses
        payload["content_sha256"] = digest(payload["instances"])
        validate_archive(payload)
        encoded = canonical(payload)
        if len(encoded) > MAX_BYTES:
            raise ArchiveError("归档达到容量上限，拒绝裁剪旧证据")
        if len(encoded) >= WARN_BYTES:
            logger.warning("归档容量接近上限 bytes=%s", len(encoded))
        return payload, before, encoded, summary, errors

    if execute:
        with archive_lock(archive_file):
            _payload, before, encoded, summary, errors = prepare()
            if encoded != before:
                if archive_file.exists():
                    atomic_write(backup, archive_file.read_bytes())
                atomic_write(archive_file, encoded)
            if not backup.exists():
                atomic_write(backup, encoded)
    else:
        _payload, _before, _encoded, summary, errors = prepare()
    return {"execute": execute, "errors": errors, **summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--display-file", type=Path, default=ROOT / "data/display_evidence.json")
    parser.add_argument("--factor-file", type=Path, default=ROOT / "data/factor_pool_shadow.json")
    parser.add_argument("--archive", type=Path, default=ROOT / "data/forward_display_archive.json")
    parser.add_argument("--instance", required=True)
    parser.add_argument("--epoch", required=True)
    parser.add_argument("--stream-epoch", action="append", default=[], metavar="CODE/MODEL=EPOCH",
                        help="仅切指定流并保存覆盖；默认dry-run，不影响其他流")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        result = run(display_file=args.display_file, factor_file=args.factor_file, archive_file=args.archive,
                     instance_name=args.instance, epoch=args.epoch, execute=args.execute,
                     stream_epochs=parse_stream_epochs(args.stream_epoch))
        logger.info("归档结果 %s", json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 2 if result["errors"] else 0
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        logger.error("归档失败 %s: %s", type(exc).__name__, exc)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
