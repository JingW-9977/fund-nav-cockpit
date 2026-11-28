#!/usr/bin/env python3
'funds.json 加载期 schema **只读**预检。'
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config, funds_schema  # noqa: E402
from core.user_store import iter_user_stores  # noqa: E402


def _read_document(path: Path):
    """严格读原始文档:返回 (payload, status)。三态与 core.config._funds_snapshot 同口径。"""
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh), config.FUNDS_STATUS_OK
    except FileNotFoundError:
        return None, "missing"
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, config.FUNDS_STATUS_DECODE_ERROR
    except OSError:
        return None, "read_error"


def preflight_file(path: Path) -> dict:
    payload, status = _read_document(path)
    if status == "missing":
        return {"status": "missing", "rows": 0, "blocking": 0, "by_verdict": {}, "by_severity": {},
                "by_field": {}, "by_form": {}, "issues": 0, "schema_version": None}
    if status != config.FUNDS_STATUS_OK:
        table = funds_schema.validate_document(None, status=status)
    else:
        table = funds_schema.validate_document(payload)
    out = table.summary()
    out["schema_version"] = table.extra.get("schema_version")
    return out


def _fmt_row(label: str, s: dict) -> str:
    bv = s.get("by_verdict") or {}
    sev = s.get("by_severity") or {}
    return (f"{label:<10} status={s['status']:<13} rows={s['rows']:<4} "
            f"ok={bv.get('ok', 0):<3} repaired={bv.get('repaired', 0):<3} quarantined={bv.get('quarantined', 0):<3} "
            f"issues={s['issues']:<3} (E{sev.get('error', 0)}/W{sev.get('warning', 0)}/I{sev.get('info', 0)}) "
            f"blocking={s['blocking']} schema={s.get('schema_version')!r}")


def main() -> int:
    ap = argparse.ArgumentParser(description="funds.json 加载期 schema 只读预检(只输出计数)")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--legacy", action="store_true", help="顺带检查 data/funds.json(未迁移的 legacy 文件)")
    ap.add_argument("--data-dir", default=None, help="覆盖 DATA_DIR(测试 / 离线核对备份用;默认取 core.config.DATA_DIR)")
    args = ap.parse_args()
    if args.data_dir:
        root = Path(args.data_dir).resolve()
        config.DATA_DIR = root
        config.FUNDS_FILE = root / "funds.json"

    targets: list[tuple[str, Path]] = []
    for n, store in enumerate(iter_user_stores(), start=1):
        targets.append((f"user#{n}", store.funds_file))
    if args.legacy:
        targets.append(("legacy", Path(config.FUNDS_FILE)))
    if not targets:
        print(f"未找到任何用户目录:{Path(config.DATA_DIR) / 'users'}", file=sys.stderr)
        return 2

    results = {label: preflight_file(path) for label, path in targets}
    total_blocking = sum(r["blocking"] for r in results.values())
    total_forms: dict[str, int] = {f: 0 for f in funds_schema.FORMS}
    total_fields: dict[str, int] = {}
    for r in results.values():
        for k, v in (r.get("by_form") or {}).items():
            total_forms[k] = total_forms.get(k, 0) + v
        for k, v in (r.get("by_field") or {}).items():
            total_fields[k] = total_fields.get(k, 0) + v

    if args.json:
        print(json.dumps({"data_dir": os.fspath(config.DATA_DIR), "files": results,
                          "total_blocking": total_blocking, "by_form": total_forms,
                          "by_field": dict(sorted(total_fields.items()))},
                         ensure_ascii=False, indent=2))
    else:
        print(f"DATA_DIR={config.DATA_DIR}  files={len(results)}")
        for label, r in results.items():
            print(_fmt_row(label, r))
        hit_forms = {k: v for k, v in total_forms.items() if v}
        print("兼容形态命中:", json.dumps(hit_forms, ensure_ascii=False) if hit_forms else "无")
        hit_fields = {k: v for k, v in sorted(total_fields.items()) if v}
        print("issues by field:", json.dumps(hit_fields, ensure_ascii=False) if hit_fields else "无")
        print("结论:", "★ 无阻断项" if total_blocking == 0 else f"有阻断项 {total_blocking} 处(文档级损坏 / 隔离行)")
    return 1 if total_blocking else 0


if __name__ == "__main__":
    sys.exit(main())
