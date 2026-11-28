#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'chinese-calendar 年度节假日数据自动刷新(零维护)。'
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

# 防御性统一 UTF-8 输出(最初为 Win11 GBK 终端而加):UTF-8 环境下为 no-op,非 UTF-8 locale 下防中文输出报错。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

logger = logging.getLogger("calendar_refresh")

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = REPO_ROOT / "requirements.txt"
RESTART_PENDING = REPO_ROOT / "data" / ".calendar_refresh_restart_pending"
PKG = "chinese-calendar"

# 子进程探测片段:已装版本 + core.trading_calendar.calendar_coverage()(上游 + 覆盖层覆盖年限)。
# 用独立子进程跑,保证升级前/后两次探测互不受本进程 import 缓存影响;argv[1] 传仓库根并插进
# sys.path、cwd 也设为仓库根 —— cron 以绝对路径启动本脚本时同样能导入项目 core。
_PROBE = (
    "import importlib.metadata as m, json, sys; sys.path.insert(0, sys.argv[1]); "
    "from core.trading_calendar import calendar_coverage; "
    "c = calendar_coverage(); c['version'] = m.version('chinese-calendar'); "
    "print(json.dumps(c))"
)


def _int_list(value) -> bool:
    return isinstance(value, list) and all(type(item) is int for item in value)


def probe(py: str) -> dict | None:
    """返回覆盖信息 dict(version / upstream_max / effective_max / overlay_years / overlay_invalid /
    overlay_superseded);库缺失、项目导入失败、API 变动或解析失败 → None。"""
    try:
        proc = subprocess.run(
            [py, "-c", _PROBE, str(REPO_ROOT)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
    except OSError as e:
        logger.warning("探测子进程启动失败:%s", e)
        return None
    if proc.returncode != 0:
        tail = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "(无 stderr)"
        logger.warning("探测中国交易日历覆盖失败(库缺失、项目导入失败或 API 变动):%s", tail)
        return None
    try:
        info = json.loads(proc.stdout)
    except ValueError:
        logger.warning("探测输出无法解析:%r", proc.stdout.strip())
        return None
    if (
        not isinstance(info, dict)
        or not isinstance(info.get("version"), str)
        or type(info.get("upstream_max")) is not int
        or type(info.get("effective_max")) is not int
        or not _int_list(info.get("overlay_years"))
        or not _int_list(info.get("overlay_superseded"))
        or not isinstance(info.get("overlay_invalid"), list)
        or not all(isinstance(item, str) for item in info["overlay_invalid"])
    ):
        logger.warning("探测输出字段缺失或类型不符:%r", proc.stdout.strip())
        return None
    return info


def requirement_spec() -> str:
    """从 requirements.txt 取 chinese-calendar 的版本约束行(`<2.0` 上限单一真源)。

    取不到(文件缺失 / 行被删)→ 回退保守 floor `chinese-calendar>=1.11,<2.0`。
    """
    fallback = f"{PKG}>=1.11,<2.0"
    try:
        for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("#") or not line:
                continue
            # 行首是包名(允许下划线/连字符差异),抓整条 spec(去行内注释)
            if re.match(r"^chinese[-_]calendar\b", line, re.IGNORECASE):
                return line.split("#", 1)[0].strip()
    except OSError as e:
        logger.warning("读 requirements.txt 失败,回退默认约束:%s", e)
    return fallback


def do_upgrade(py: str, spec: str) -> bool:
    """把 chinese-calendar 升到 spec 约束内最新。成功 True,失败 False。

    uv 优先(`--upgrade-package` + `-r requirements.txt`,尊重整树约束);无 uv 回退
    `pip install -U <spec>`(spec 自带 `<2.0` 上限,不会跨大版本)。
    """
    import shutil

    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", py, "--upgrade-package", PKG,
               "-r", str(REQUIREMENTS), "-q"]
    else:
        cmd = [py, "-m", "pip", "install", "-U", "-q", spec]
    logger.info("升级命令:%s", " ".join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:
        logger.error("升级子进程启动失败:%s", e)
        return False
    if proc.returncode != 0:
        tail = proc.stderr.strip() or proc.stdout.strip() or "(无输出)"
        logger.error("升级失败(退出码 %d):%s", proc.returncode, tail)
        return False
    return True


def mark_restart_pending(version: str) -> bool:
    """持久化“服务仍需重启加载 version”;失败返回 False。"""
    tmp = RESTART_PENDING.with_name(f"{RESTART_PENDING.name}.tmp")
    try:
        RESTART_PENDING.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(f"{version}\n", encoding="utf-8")
        tmp.replace(RESTART_PENDING)
    except OSError as e:
        logger.error("写待重启标记失败:%s", e)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def clear_restart_pending() -> bool:
    """服务重启成功后清标记;失败返回 False,让下次任务保守重试。"""
    try:
        RESTART_PENDING.unlink(missing_ok=True)
    except OSError as e:
        logger.error("清待重启标记失败:%s", e)
        return False
    return True


def run_restart(cmd: str) -> bool:
    """执行重启命令(shell=False,按空格分词);成功 True,失败 False。"""
    import shlex

    parts = shlex.split(cmd)
    logger.info("执行服务重启:%s", cmd)
    try:
        proc = subprocess.run(parts, capture_output=True, text=True)
    except OSError as e:
        logger.error("重启命令启动失败:%s", e)
        return False
    if proc.returncode != 0:
        logger.error("重启命令非零退出(%d):%s", proc.returncode, proc.stderr.strip())
        return False
    logger.info("重启命令成功")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="chinese-calendar 年度数据自动刷新(探测覆盖 + 升级到 requirements 约束内最新)。",
    )
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--execute", action="store_true", help="真升级(默认仅干跑报告)")
    g.add_argument("--dry-run", action="store_true", help="干跑(默认):只报告,不动环境")
    g.add_argument("--check", action="store_true",
                   help="只读探测(prod cron / deploy 用):当前年未覆盖或探测失败退出 2,不升级不重启")
    parser.add_argument("--restart-cmd", default="",
                        help="版本变化时执行的重启命令(仅 --execute);如 'systemctl restart fund-cockpit-web'")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    py = sys.executable  # 本脚本由目标 venv python 调起(cron 用全路径),探测/升级都用它
    current_year = date.today().year

    before = probe(py)
    if before is None:
        before_ver, before_upstream, before_max = "(未装/未知)", None, None
    else:
        before_ver, before_upstream, before_max = before["version"], before["upstream_max"], before["effective_max"]

    covered = before_max is not None and before_max >= current_year
    next_covered = before_max is not None and before_max > current_year
    logger.info(
        "当前:chinese-calendar=%s 上游覆盖到 %s,覆盖层 %s,合计覆盖到 %s;当前年=%s(当前年覆盖=%s,次年覆盖=%s)",
        before_ver, before_upstream, before["overlay_years"] if before else None, before_max,
        current_year, covered, next_covered,
    )

    if args.check:
        if before is not None and before["overlay_invalid"]:
            for reason in before["overlay_invalid"]:
                logger.error("[check] 覆盖层不合法:%s", reason)
            logger.error("[check] core/cn_calendar_overlay 覆盖层不合法(运行时按未覆盖 fail-closed),须修正后发布。")
            return 2
        if before_max is None or before_max < current_year:
            logger.error("[check] 中国交易日历未覆盖当前年 %s(上游 + 覆盖层只到 %s)—— 交易日历不可用,须走年度维护。",
                         current_year, before_max)
            return 2
        if not next_covered and date.today().month >= 11:
            logger.warning("[check] 次年 %s 未覆盖;上游发布后改 requirements.prod-pins.txt 重编 lock 并发布,"
                           "上游未发版而 gov.cn 已发布通知时录入覆盖层(12 月起 verify_all 会阻断)。",
                           current_year + 1)
        elif before["overlay_years"]:
            logger.warning("[check] 覆盖层 %s 生效中(上游只到 %s);上游发版后升级 pin 并删除覆盖层条目。",
                           before["overlay_years"], before_upstream)
        else:
            logger.info("[check] 覆盖正常。")
        if before["overlay_superseded"]:
            logger.warning("[check] 覆盖层 %s 已被上游覆盖、不再生效;核对一致后删除条目。",
                           before["overlay_superseded"])
        return 0

    if not args.execute:
        # 干跑:是否值得升级只看上游(覆盖层不改包版本;上游次年缺失 → 建议升级)
        if before is None:
            logger.info("[dry-run] 库缺失/异常 —— --execute 会尝试安装。")
        elif before_upstream <= current_year:
            logger.info("[dry-run] 上游次年(%s)未覆盖 —— --execute 会升级到 <2.0 内最新(若已发布即就位)。", current_year + 1)
        else:
            logger.info("[dry-run] 上游次年已覆盖,无需升级。")
        logger.info("[dry-run] 未改动环境;真升级请加 --execute。")
        return 0

    # --execute:尝试升级到约束内最新(幂等,已最新则 no-op)
    spec = requirement_spec()
    if not do_upgrade(py, spec):
        if before_max is None or before_max < current_year:
            logger.error("升级失败且当前年覆盖无法保证。")
            return 2
        return 1

    after = probe(py)
    if after is None:
        logger.error("升级命令成功但升级后探测失败,不能确认环境可用。")
        return 2
    after_ver, after_max = after["version"], after["effective_max"]
    if after_max < current_year:
        logger.error(
            "升级后仍仅覆盖到 %s < 当前年 %s,不能安全提供交易日历。",
            after_max,
            current_year,
        )
        return 2
    # 「是否变化」只看上游包版本:覆盖层随代码发布,不需要本脚本重启服务。
    changed = before is None or after_ver != before_ver
    pending = RESTART_PENDING.exists()

    if changed:
        logger.info("已升级:%s → %s(覆盖 %s → %s)", before_ver, after_ver, before_max, after_max)
        if args.restart_cmd:
            if not mark_restart_pending(after_ver):
                logger.warning("无法持久化待重启标记,仍立即尝试重启。")
            pending = True

    if args.restart_cmd and pending:
        if not run_restart(args.restart_cmd):
            return 1
        if RESTART_PENDING.exists() and not clear_restart_pending():
            return 1

    if changed:
        return 10
    if pending and not args.restart_cmd:
        logger.warning("存在待重启标记,但未提供 --restart-cmd;调用方须负责重启服务。")
        return 10
    logger.info("已是约束内最新(%s,覆盖到 %s),无需升级/重启。", after_ver, after_max)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
