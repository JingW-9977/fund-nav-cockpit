#!/usr/bin/env python3
"""对比当前 venv 已装版本与 requirements.lock 的精确版本(只读,不装不删)。

deploy.sh --backend 在按 lock 安装依赖**之前**调用:任何包会被升级 / 降级 / 新装时,
列出差异并以退出码 3 返回,部署默认中止;确认差异后设 FC_ALLOW_DEP_CHANGES=1 重跑才继续。
即使 lock 已按 prod 实测版本钉齐,部署时出现依赖漂移也不会静默改动 prod 的科学计算栈。

用法:
    .venv/bin/python scripts/lock_diff.py requirements.lock
退出码:0 = 与 lock 一致;3 = 有差异(已打印);2 = lock 不可读或格式非法。
"""
from __future__ import annotations

import importlib.metadata as metadata
import re
import sys
from pathlib import Path

# name[extras]==version;uv 编译的 lock 不带 extras,pip-tools 生成的会带,两种都要认。
_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s\\;]+)")


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _PIN_RE.match(line.strip())
        if match:
            pins[_canonical(match.group(1))] = match.group(2)
    return pins


def installed_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            versions[_canonical(name)] = dist.version
    return versions


def diff(pins: dict[str, str], installed: dict[str, str]) -> list[str]:
    changes = []
    for name in sorted(pins):
        locked = pins[name]
        current = installed.get(name)
        if current is None:
            changes.append(f"  + {name} {locked}(新装)")
        elif current != locked:
            changes.append(f"  ~ {name} {current} → {locked}")
    return changes


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("用法: lock_diff.py <requirements.lock>", file=sys.stderr)
        return 2
    try:
        pins = parse_lock(Path(args[0]))
    except (OSError, UnicodeError) as exc:
        print(f"✗ 读取 lock 失败:{exc}", file=sys.stderr)
        return 2
    if not pins:
        print(f"✗ {args[0]} 中没有任何 name==version 条目", file=sys.stderr)
        return 2
    changes = diff(pins, installed_versions())
    if not changes:
        print(f"依赖与 lock 一致({len(pins)} 个包)")
        return 0
    print(f"按 lock 安装将改动 {len(changes)} 个包:")
    print("\n".join(changes))
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
