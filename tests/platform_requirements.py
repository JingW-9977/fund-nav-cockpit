"""只在 Linux 上成立的脚本测试:非 Linux 开发机(如 macOS)缺对应能力时跳过。

生产、WSL 与 GitHub CI 都是 Linux,部署 / 定时任务脚本依赖的 flock(util-linux)和 GNU mv -T
在那里都有。这些标记在 Linux 上一律不跳过——Linux 缺工具照常失败,不让安全测试悄悄变少;
只有非 Linux 且确实缺这项能力时才跳过(装了对应工具的非 Linux 机器照常跑)。

非 Linux 上的还原演练按普通用户跑:还原脚本在 root 下会 `chown root:root`,macOS 的 gid 0 是 wheel,
该命令报 illegal group name;属主归一只在 Linux root 下验证。
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

IS_LINUX = sys.platform.startswith("linux")


def _mv_supports_no_target_directory() -> bool:
    """实测 `mv -fT`(GNU coreutils 才有;BSD / macOS 的 mv 报 illegal option)。"""
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "source"
        source.write_text("x", encoding="utf-8")
        try:
            probe = subprocess.run(
                ["mv", "-fT", "--", str(source), str(Path(tmp) / "target")],
                capture_output=True, check=False, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return probe.returncode == 0


def install_uncalled_flock(bin_dir: Path) -> Path:
    """在 bin_dir 放一个找得到、但不应被调用的 flock 替身;返回调用记录文件(被调用才会出现)。

    用于「锁文件打不开」这类在调 flock 之前就该停下的路径:有了它,没装 flock 的机器也走到同一分支,
    而不是因 `command -v flock` 找不到才停;Linux 上它挡在真 flock 前面,同样核对没被调用。
    调用方把 bin_dir 放到 PATH 最前面。
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    calls = bin_dir / "flock.calls"
    fake = bin_dir / "flock"
    fake.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nexit 97\n', encoding="utf-8")
    fake.chmod(0o755)
    return calls


NEEDS_FLOCK = pytest.mark.skipif(
    not IS_LINUX and shutil.which("flock") is None,
    reason="需要 flock 命令(Linux util-linux);本机非 Linux 且没有 flock",
)

NEEDS_GNU_MV = pytest.mark.skipif(
    not IS_LINUX and not _mv_supports_no_target_directory(),
    reason="需要 GNU mv -T;本机非 Linux 且 mv 不支持 -T",
)
