#!/usr/bin/env python3

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

# 防御性统一 UTF-8 输出:UTF-8 环境下为 no-op,非 UTF-8 locale 下防中文输出报错。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_ROOT = "/root"
DEFAULT_KEEP_LAST = 10
DEFAULT_KEEP_DAYS = 7
DEFAULT_WARN_USAGE_PCT = 85.0

KEEP_SUFFIX = ".keep"
NAME_RE = re.compile(r"^(fc-dist-backup|fc-backend-backup)-(\d{8}-\d{6})(\..+)$")
# 每类认识的后缀;须与 deploy.sh step ④ 与 scripts/backend_snapshot.sh 的产物同步。
SUFFIX_RE = {
    "fc-dist-backup": re.compile(r"\.tgz"),
    "fc-backend-backup": re.compile(
        r"\.(?:tgz|freeze\.txt|fc_version|snapshot\.sh|sys\.\d+|freeze\.install\.txt(?:\.tmp\.[A-Za-z0-9]+)?)"
    ),
}
FAMILIES = tuple(SUFFIX_RE)


@dataclass
class BackupSet:
    family: str
    stamp: str
    when: datetime
    files: list[str] = field(default_factory=list)
    size: int = 0
    pinned: bool = False
    anomalies: list[str] = field(default_factory=list)
    keep_reasons: list[str] = field(default_factory=list)


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def scan(root: Path) -> tuple[dict[tuple[str, str], BackupSet], list[tuple[str, str]]]:
    """按类与时间戳把 root 下(不递归)的备份文件分组;返回 (套, 无法归套的条目及原因)。"""
    sets: dict[tuple[str, str], BackupSet] = {}
    skipped: list[tuple[str, str]] = []
    with os.scandir(root) as entries:
        for entry in entries:
            m = NAME_RE.match(entry.name)
            if not m:
                continue
            family, stamp, suffix = m.groups()
            try:
                when = datetime.strptime(stamp, "%Y%m%d-%H%M%S")
            except ValueError:
                skipped.append((entry.name, "时间戳不合法"))
                continue
            bset = sets.setdefault((family, stamp), BackupSet(family, stamp, when))
            if suffix == KEEP_SUFFIX:
                bset.pinned = True
                continue
            if not SUFFIX_RE[family].fullmatch(suffix):
                bset.anomalies.append(f"{entry.name}(未知后缀)")
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                bset.anomalies.append(f"{entry.name}(无法读取:{exc.strerror})")
                continue
            if not stat.S_ISREG(st.st_mode):
                bset.anomalies.append(f"{entry.name}(不是普通文件)")
                continue
            bset.files.append(entry.name)
            bset.size += st.st_size
    return sets, skipped


def plan(sets: dict[tuple[str, str], BackupSet], now: datetime, keep_last: int,
         keep_days: int) -> dict[str, tuple[list[BackupSet], list[BackupSet]]]:
    """逐类给出 (保留, 删除),均按时间戳新→旧;保留原因写进 keep_reasons。"""
    cutoff = now - timedelta(days=keep_days)
    result: dict[str, tuple[list[BackupSet], list[BackupSet]]] = {}
    for family in FAMILIES:
        ordered = sorted((s for s in sets.values() if s.family == family),
                         key=lambda s: s.when, reverse=True)
        keep: list[BackupSet] = []
        drop: list[BackupSet] = []
        rank = 0  # 只给完整的套排名,孤立的 .keep 或异常条目不占「最新 N 套」名额
        for bset in ordered:
            bset.keep_reasons = []
            if bset.files and not bset.anomalies:
                rank += 1
                if rank <= keep_last:
                    bset.keep_reasons.append(f"最新{keep_last}套")
            if bset.when >= cutoff:
                bset.keep_reasons.append(f"近{keep_days}天")
            if bset.pinned:
                bset.keep_reasons.append("已钉住")
            if bset.anomalies:
                bset.keep_reasons.append("含异常条目")
            (keep if bset.keep_reasons else drop).append(bset)
        result[family] = (keep, drop)
    return result


def delete_set(root: Path, bset: BackupSet) -> tuple[int, list[str]]:
    """删除一套里的普通文件;返回 (释放字节, 失败说明)。删前再核一次仍是普通文件。"""
    freed = 0
    errors: list[str] = []
    for name in bset.files:
        path = root / name
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                errors.append(f"{name}: 已不是普通文件,未删")
                continue
            os.unlink(path)
            freed += st.st_size
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{name}: {exc}")
    return freed, errors


def disk_usage_pct(root: Path) -> tuple[float, int]:
    """返回 (使用率%, 可用字节);口径同 df Use% = used / (used + avail)。"""
    usage = shutil.disk_usage(root)
    denom = usage.used + usage.free
    return (usage.used * 100.0 / denom if denom else 0.0), usage.free


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="清理 /root 下 deploy.sh 生成的旧部署回滚备份(默认 dry-run)")
    ap.add_argument("--root", default=DEFAULT_ROOT, help=f"备份所在目录(默认 {DEFAULT_ROOT})")
    ap.add_argument("--keep-last", type=int, default=DEFAULT_KEEP_LAST,
                    help=f"每类始终保留的最新套数(默认 {DEFAULT_KEEP_LAST},至少 1)")
    ap.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS,
                    help=f"保留最近多少天内的套(默认 {DEFAULT_KEEP_DAYS})")
    ap.add_argument("--warn-usage-pct", type=float, default=DEFAULT_WARN_USAGE_PCT,
                    help=f"磁盘使用率告警阈值(默认 {DEFAULT_WARN_USAGE_PCT:g})")
    ap.add_argument("--execute", action="store_true", help="真删;不加只打印计划")
    args = ap.parse_args(argv)

    if args.keep_last < 1 or args.keep_days < 0 or not 0 < args.warn_usage_pct <= 100:
        print("✗ 参数不合法:--keep-last ≥ 1、--keep-days ≥ 0、0 < --warn-usage-pct ≤ 100", file=sys.stderr)
        return 2
    root = Path(args.root)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        print(f"✗ 备份目录须为非符号链接的绝对目录:{root}", file=sys.stderr)
        return 2

    mode = "execute" if args.execute else "dry-run(加 --execute 才删除)"
    print(f"模式 {mode};目录 {root};保留 最新{args.keep_last}套 + 近{args.keep_days}天 + {KEEP_SUFFIX} 钉住")
    sets, skipped = scan(root)
    decisions = plan(sets, datetime.now(), args.keep_last, args.keep_days)

    failures: list[str] = []
    for family, (keep, drop) in decisions.items():
        total = len(keep) + len(drop)
        drop_size = sum(s.size for s in drop)
        verb = "删除" if args.execute else "将删除"
        print(f"{family}: 共 {total} 套 {_fmt_size(sum(s.size for s in keep) + drop_size)},"
              f"保留 {len(keep)} 套,{verb} {len(drop)} 套 {_fmt_size(drop_size)}")
        for bset in keep:
            if bset.pinned or bset.anomalies:
                print(f"  保留 {bset.stamp}({'、'.join(bset.keep_reasons)})")
                for note in bset.anomalies:
                    print(f"    未动 {note}")
        freed = 0
        for bset in drop:
            if args.execute:
                got, errors = delete_set(root, bset)
                freed += got
                failures.extend(errors)
                print(f"  删除 {bset.stamp}({len(bset.files)} 个文件 {_fmt_size(got)})")
            else:
                print(f"  将删除 {bset.stamp}({len(bset.files)} 个文件 {_fmt_size(bset.size)})")
        if args.execute and drop:
            print(f"  已释放 {_fmt_size(freed)}")
    for name, reason in skipped:
        print(f"未动 {name}({reason})")
    for line in failures:
        print(f"✗ 删除失败 {line}", file=sys.stderr)

    pct, free = disk_usage_pct(root)
    print(f"{root} 所在文件系统使用 {pct:.1f}%,可用 {_fmt_size(free)}")
    if failures:
        return 1
    if pct >= args.warn_usage_pct:
        print(f"WARNING 磁盘使用率 {pct:.1f}% ≥ {args.warn_usage_pct:g}%,部署备份之外的占用需人工排查",
              file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
