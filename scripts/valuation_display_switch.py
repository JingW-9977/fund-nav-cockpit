#!/usr/bin/env python3
'按基金代码的展示开关:查看与修改。'
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.valuation import display_switch  # noqa: E402

EXIT_OK, EXIT_INPUT, EXIT_FORMAT = 0, 2, 3
_BEIJING = timezone(timedelta(hours=8))


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def cmd_list(args) -> int:
    payload = display_switch.read_payload(args.file)
    _emit({"command": "list", "seq": payload["seq"], "updated_at": payload["updated_at"],
           "active": sum(1 for raw in payload["codes"].values() if raw["mode"] != display_switch.MODE_OFF),
           "codes": payload["codes"]})
    return EXIT_OK


def cmd_set(args, *, clock=lambda: datetime.now(timezone.utc)) -> int:
    if not re.fullmatch(r"\d{6}", args.code):
        print("基金代码必须是六位数字", file=sys.stderr)
        return EXIT_INPUT
    if args.mode == display_switch.MODE_PIN and not (args.lab and args.candidate):
        print("pin 模式要同时给 --lab 与 --candidate", file=sys.stderr)
        return EXIT_INPUT
    if args.mode != display_switch.MODE_PIN and (args.lab or args.candidate):
        print("--lab / --candidate 只用于 pin 模式", file=sys.stderr)
        return EXIT_INPUT
    now = clock()
    try:
        before, after, changed = display_switch.change(
            args.code, mode=args.mode, lab=args.lab or "", candidate=args.candidate or "", note=args.note or "",
            since=now.astimezone(_BEIJING).date().isoformat(),
            updated_at=now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            execute=args.execute, path=args.file,
        )
    except display_switch.SwitchInputError as exc:
        print(f"参数不对: {exc}", file=sys.stderr)
        return EXIT_INPUT
    _emit({"command": "set", "code": args.code, "execute": bool(args.execute), "changed": changed,
           "written": bool(changed and args.execute), "before": before, "after": after})
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", type=Path, default=None, help="开关文件;缺省是数据目录里的那一份")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="只读:列出全部条目")
    setter = sub.add_parser("set", help="改一只基金的开关")
    setter.add_argument("code")
    setter.add_argument("--mode", required=True, choices=display_switch.MODES)
    setter.add_argument("--lab", choices=("cn", "hk", "us"))
    setter.add_argument("--candidate")
    setter.add_argument("--note", default="")
    setter.add_argument("--execute", action="store_true", help="真正写入;缺省只试运行")
    args = parser.parse_args(argv)
    try:
        return cmd_list(args) if args.command == "list" else cmd_set(args)
    except display_switch.SwitchFormatError as exc:
        print(f"展示开关文件读不懂,没有改动: {exc}", file=sys.stderr)
        return EXIT_FORMAT


if __name__ == "__main__":
    raise SystemExit(main())
