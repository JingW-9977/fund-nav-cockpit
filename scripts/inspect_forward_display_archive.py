#!/usr/bin/env python3
"""只读巡检前向展示归档，或向标准输出导出已冻结的40日输入。

巡检输出逐组附带 ``inference`` 描述统计（单侧配对 t 为主，块 bootstrap / HAC / 一阶自相关
为诊断，见 ``stat_inference``）；只作描述，不改冻结、复评与退出码。冻结导出不带该字段。
"""
from __future__ import annotations

import argparse
import copy
import csv
import importlib.util
import io
import json
import logging
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "forward_archive_reader", Path(__file__).with_name("archive_forward_display.py"),
)
archive = importlib.util.module_from_spec(_SPEC)
_STATS_SPEC = importlib.util.spec_from_file_location(
    "forward_archive_stats", Path(__file__).with_name("stat_inference.py"),
)
stats = importlib.util.module_from_spec(_STATS_SPEC)
# 首次运行也不向脚本目录写pyc；作为模块被测试导入时恢复调用方设置。
_previous_bytecode = sys.dont_write_bytecode
try:
    sys.dont_write_bytecode = True
    _SPEC.loader.exec_module(archive)
    _STATS_SPEC.loader.exec_module(stats)
finally:
    sys.dont_write_bytecode = _previous_bytecode
logger = logging.getLogger("inspect_forward_display_archive")
INFERENCE_SCHEMA = "forward_display_inference_v1"


INFERENCE_MIN_N = 20
BLOCK_LENGTHS = (2, 3, 4, 5)
# 各块长用独立 Random(20261016+L)；归档 comparison 的 iid 流（Random(20261016)）一字不动。
BLOCK_SEED_BASE = 20261016
BLOCK_RESAMPLES = 2000
INFERENCE_NOTE = ("只作描述：主统计量为单侧配对 t（DM-HLN h=1 等价，H1=因子候选更准）；"
                  "块 bootstrap / HAC / 一阶自相关为诊断，n<20 时块 CI 与 HAC 不出值。"
                  "复评触发口径（主统计量、最小 n）另行拍板，本字段不改冻结、复评与退出码。")


def _snapshot(path, instance_name):
    """一次读取原子快照；文件缺失或损坏时拒绝伪造空归档。"""
    archive.label(instance_name)
    payload, file_sha = archive.read_json(Path(path))
    archive.validate_archive(payload)
    if instance_name not in payload["instances"]:
        raise archive.ArchiveError("归档中没有指定实例")
    instance = payload["instances"][instance_name]
    metadata = {
        "instance": instance_name, "archive_schema_version": payload["schema_version"],
        "archive_file_sha256": file_sha, "archive_content_sha256": payload["content_sha256"],
        "live_sources_checked": False,
        # 离线文件只能证明已归档事实，不能冒充本轮在线源验收通过。
        "source_inputs_ok": None, "review_ready": None,
        "last_batch_at": max((b["collected_at"] for b in instance["batches"].values()),
                             key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")),
                             default=None),
    }
    return payload, instance, metadata


def _groups(instance, now):
    summary = archive.report(instance, now=now, freeze=False)
    for group in summary["groups"]:
        code, policy, lifecycle = (group[k] for k in ("code", "display_policy_version", "lifecycle"))
        records = instance["records"].values()
        group["group_key"] = archive.digest([policy, lifecycle, code])
        group["days_to_40"] = max(0, 40 - group["common_days"])
        group["latest_common_date"] = max(group["dates"], default=None)
        for kind, partition in (("display", policy), ("factor", lifecycle)):
            group[f"latest_{kind}_date"] = max((r["date"] for r in records
                if r["kind"] == kind and r["code"] == code and r["partition"] == partition), default=None)
        state_key = archive.digest([code, group["model"], group["epoch"]])
        group["stream"] = copy.deepcopy(instance["streams"].get(state_key))
        group["blocking_inputs"] = None
        group["source_inputs_ok"] = None
        group["review_ready"] = None
    return summary


def _metric_rows(instance, group, index):
    """复原 report() 交给 comparison 的同一批配对行（冻结组取冻结行，否则前 40 个共同日）。"""
    if group.get("metrics") is None:
        return None
    frozen = instance["frozen"].get(group["group_key"])
    if frozen is not None:
        return frozen["rows"]
    rows = []
    for target in group["dates"][:40]:
        left = index.get(("display", group["code"], group["display_policy_version"], target), [])
        right = index.get(("factor", group["code"], group["lifecycle"], target), [])
        if len(left) != 1 or len(right) != 1:
            raise archive.ArchiveError("共同日不能唯一复原配对行")
        rows.append({"baseline": left[0]["raw"]["estimate"], "candidate": right[0]["raw"]["est"],
                     "official": left[0]["raw"]["official"]})
    return rows


def _gated(value, reason):
    return {"value": value, "reason": None if value is not None else reason}


def inference(rows, metrics):
    """并列描述统计；任何异常、样本不足、常数损失差或非有限值都只出 None 加原因。

    行与 comparison 同源（同一 delta=|基线误差|−|候选误差|），先用其 delta_mae 自校验，
    对不上就整组不出值，不让两套口径各说各话。
    """
    result = {"schema": INFERENCE_SCHEMA, "descriptive_only": True, "note": INFERENCE_NOTE,
              "n": None, "primary": {"statistic": "paired_t_one_sided", "h1": "candidate_more_accurate",
                                     "value": None, "reason": "no_metrics"},
              "diagnostics": None}
    try:
        if not rows or not isinstance(metrics, dict):
            return result
        baseline = [float(archive.number(r["baseline"]) - archive.number(r["official"])) for r in rows]
        candidate = [float(archive.number(r["candidate"]) - archive.number(r["official"])) for r in rows]
        delta = [abs(a) - abs(b) for a, b in zip(baseline, candidate)]
        expected = metrics.get("delta_mae")
        if (isinstance(expected, bool) or not isinstance(expected, (int, float))
                or not math.isclose(statistics.mean(delta), expected, rel_tol=0.0, abs_tol=1e-12)):
            result["primary"]["reason"] = "rows_mismatch_metrics"
            return result
        n = len(delta)
        result["n"] = n
        primary = stats.paired_t_one_sided(delta)
        result["primary"].update(value=primary, reason=None if primary is not None else (
            "n<=3" if n < stats.MIN_T_SAMPLES else "constant_or_nonfinite_delta"))
        small = f"n<{INFERENCE_MIN_N}"
        blocks = None
        if n >= INFERENCE_MIN_N:
            blocks = {str(length): stats.circular_block_bootstrap_ci(
                delta, length, resamples=BLOCK_RESAMPLES, seed=BLOCK_SEED_BASE + length)
                for length in BLOCK_LENGTHS}
        hac = stats.hac_t_one_sided(delta) if n >= INFERENCE_MIN_N else None
        result["diagnostics"] = {
            "delta_lag1_autocorr": _gated(stats.lag1_autocorr(delta), "n<3_or_constant"),
            "block_bootstrap_95_ci": {**_gated(blocks, small), "min_n": INFERENCE_MIN_N,
                                      "method": "circular_block", "resamples": BLOCK_RESAMPLES,
                                      "seed_base": BLOCK_SEED_BASE},
            "hac_t_one_sided": {**_gated(hac, small if n < INFERENCE_MIN_N else "constant_or_nonfinite_delta"),
                                "min_n": INFERENCE_MIN_N, "kernel": "bartlett"},
        }
    except Exception as exc:  # noqa: BLE001 — 描述统计失败不得影响巡检输出
        result.update(n=None, diagnostics=None)
        result["primary"].update(value=None, reason=f"error:{type(exc).__name__}")
    return result


def _attach_inference(instance, summary):
    index = {}
    for record in instance["records"].values():
        index.setdefault((record["kind"], record["code"], record["partition"], record["date"]), []).append(record)
    for group in summary["groups"]:
        try:
            rows = _metric_rows(instance, group, index)
        except (archive.ArchiveError, KeyError, TypeError):
            rows = None
        group["inference"] = inference(rows, group.get("metrics"))


def inspect_archive(path, *, instance_name, now=None):
    """逐版本展示有效日与缺口；不导入在线源，不创建锁、目录或冻结输入。"""
    payload, instance, metadata = _snapshot(path, instance_name)
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    summary = _groups(instance, now)
    # 只读巡检附带描述统计；冻结导出不带，其字节与 export_sha256 不受影响。
    _attach_inference(instance, summary)
    funds = []
    for code in archive.CODES:
        kinds = {r["kind"] for r in instance["records"].values() if r["code"] == code}
        funds.append({"code": code, "group_count": sum(g["code"] == code for g in summary["groups"]),
                      "missing_evidence": [k for k in ("display", "factor") if k not in kinds]})
    size = len(archive.canonical(payload))
    return {"mode": "report_only", **metadata, "inspected_at": now, **summary, "funds": funds,
            "capacity": {"canonical_bytes": size, "warn_bytes": archive.WARN_BYTES,
                         "max_bytes": archive.MAX_BYTES, "warning": size >= archive.WARN_BYTES}}


def export_frozen(path, *, instance_name, group_key):
    """导出既定有效冻结，不新建窗口，也不把失效输入换成另外40日。"""
    _payload, instance, metadata = _snapshot(path, instance_name)
    frozen = instance["frozen"].get(group_key)
    if frozen is None:
        raise archive.ArchiveError("没有指定的冻结40日输入；先只读巡检核group_key")
    summary = _groups(instance, frozen["created_at"])
    group = next((g for g in summary["groups"] if g["group_key"] == group_key), None)
    if group is None or not group["frozen_valid"]:
        raise archive.ArchiveError("冻结输入已失效，拒绝作为有效40日导出；原输入仍保留在归档")
    records = {key: copy.deepcopy(instance["records"][key]) for row in frozen["rows"]
               for key in (row["display_event"], row["factor_event"])}
    batches = {r["batch"]: copy.deepcopy(instance["batches"][r["batch"]]) for r in records.values()}
    daily = [{**copy.deepcopy(row),
              "baseline_error": str(archive.number(row["baseline"]) - archive.number(row["official"])),
              "candidate_error": str(archive.number(row["candidate"]) - archive.number(row["official"]))}
             for row in frozen["rows"]]
    result = {"export_schema_version": 1, "mode": "export_frozen", **metadata,
              **{key: copy.deepcopy(group[key]) for key in (
                  "group_key", "code", "display_policy_version", "lifecycle", "model", "epoch", "identity", "metrics")},
              "frozen_valid": True, "error_unit": "pp", "error_official_basis": "frozen.official",
              "frozen": copy.deepcopy(frozen), "daily": daily, "records": records, "batches": batches}
    result["export_sha256"] = archive.digest(result)
    return result


def frozen_csv(bundle):
    """CSV给出40条可复算输入；整包审计与摘要校验使用JSON导出。"""
    metadata = ("instance", "group_key", "code", "display_policy_version", "lifecycle",
                "archive_file_sha256", "archive_content_sha256")
    fields = (*metadata, "frozen_sha256", "date", "baseline", "candidate", "official",
              "baseline_error", "candidate_error", "display_event", "factor_event",
              "display_row_sha256", "factor_row_sha256", "display_source_sha256", "factor_source_sha256",
              "display_raw_json", "factor_raw_json")
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for row in bundle["daily"]:
        display, factor = (bundle["records"][row[key]] for key in ("display_event", "factor_event"))
        values = {key: bundle[key] for key in metadata}
        values.update({"frozen_sha256": bundle["frozen"]["sha256"], **row})
        for kind, record in (("display", display), ("factor", factor)):
            values[f"{kind}_row_sha256"] = record["row_sha256"]
            values[f"{kind}_source_sha256"] = bundle["batches"][record["batch"]]["inputs"].get(kind)
            values[f"{kind}_raw_json"] = archive.canonical(record["raw"]).decode()
        # 身份列可能以减号开头；CSV文本列加前缀，数值误差列保持原数字。
        for key in metadata:
            if isinstance(values[key], str) and values[key].startswith(("=", "+", "-", "@", "\t", "\r")):
                values[key] = "'" + values[key]
        writer.writerow(values)
    return output.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=archive.ROOT / "data/forward_display_archive.json")
    parser.add_argument("--instance", required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--report-only", action="store_true", help="只读巡检（默认）")
    modes.add_argument("--export-frozen", metavar="GROUP_KEY", help="导出指定的有效冻结40日")
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    args = parser.parse_args(argv)
    if args.format == "csv" and not args.export_frozen:
        parser.error("CSV仅用于冻结输入导出")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        if args.export_frozen:
            bundle = export_frozen(args.archive, instance_name=args.instance, group_key=args.export_frozen)
            output = frozen_csv(bundle) if args.format == "csv" else archive.canonical(bundle).decode() + "\n"
        else:
            output = json.dumps(inspect_archive(args.archive, instance_name=args.instance),
                                ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        sys.stdout.write(output)
        return 0
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        logger.error("只读归档检查失败 %s: %s", type(exc).__name__, exc)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
