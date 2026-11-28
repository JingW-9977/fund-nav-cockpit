#!/usr/bin/env python3
'限速重解析持仓 anchor:恢复 null 锚 + 收割影子候选(限速分批,只升不降)。'
import argparse
import json
import logging
import math
import os
import sys
import time
import uuid
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

# scripts/ 不在默认 sys.path:跑 `python scripts/reresolve_anchors.py` 时 project root 不自动加,
# 先把 project root 插进 sys.path[0],之后才能 import core.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.engine.anchor_resolver as ar  # noqa: E402
from core.engine.anchor_resolver import resolve_anchor  # noqa: E402
from core.fund_sanitizer import addressable_rows, canonical_code, display_name_or_code  # noqa: E402
from core.money import usable_decimal  # noqa: E402

logger = logging.getLogger("reresolve_anchors")


def _load_funds(funds_path: Path) -> list[dict]:
    """只读原件，保留CLI裸列表兼容；结构/身份坏值带路径拒绝。"""
    raw = json.loads(funds_path.read_text(encoding="utf-8"))
    flist = raw.get("funds", raw) if isinstance(raw, dict) else raw
    if not isinstance(flist, list):
        raise ValueError(f"{funds_path}：基金文件不是列表")
    rows = addressable_rows(flist)
    if len(rows) != len(flist):
        raise ValueError(f"{funds_path}：基金文件含不可寻址身份")
    return rows


def _load_cache_strict() -> dict:
    """维护脚本严格读原表，坏根或坏条目不当空表覆盖。"""
    if not ar._CACHE_FILE.exists():
        return {}
    raw = json.loads(ar._CACHE_FILE.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or any(not isinstance(value, dict) for value in raw.values()):
        raise ValueError("锚缓存结构损坏，拒绝继续解析或维护")
    return raw


def _backup_cache() -> Path:
    """锁内原样备份；独占新文件并刷盘，失败时不碰目标。"""
    backup = ar._CACHE_FILE.with_name(
        ar._CACHE_FILE.name + ".bak-reresolve-"
        + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex
    )
    payload = ar._CACHE_FILE.read_bytes() if ar._CACHE_FILE.exists() else b"{}"
    with backup.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(backup.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    logger.info("原缓存备份=%s；恢复前核后续写入并另获生产授权", backup)
    return backup


def _shares(row):
    """持仓筛选拒绝脏金额，不把未知份额当零份额。"""
    shares = usable_decimal(row.get("shares"))
    if shares is None:
        raise ValueError("基金份额非法或缺失，拒绝持仓筛选/跨账户去重")
    return shares


def _same_json(left, right) -> bool:
    """按JSON语义比较快照；未触碰的NaN不会把成功写入误报为失败。"""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _default_scope(codes) -> dict:
    """仅允许本轮仍为显式default的存量；坏真源/手动覆盖或来源漂移整批拒。"""
    from core import anchor_overrides, quant_cache_store

    override_path = anchor_overrides.overrides_file()
    if override_path.is_symlink():
        raise ValueError("手动锚真源为符号链接")
    if override_path.exists():
        raw = json.loads(override_path.read_text(encoding="utf-8"))
        if (not isinstance(raw, dict) or raw.get("_schema_version") != "1.0"
                or not isinstance(raw.get("overrides"), dict)):
            raise ValueError("手动锚真源结构无效")
        overrides = raw["overrides"]
    else:
        overrides = {}
    manifest = quant_cache_store.read_manifest(ar.config.CACHE_FILE, quant_cache_store.ENTRY_SCHEMA)
    result = {}
    for code in codes:
        if any(isinstance(key, str) and key.strip() == code for key in overrides):
            raise ValueError(f"{code} 已有手动锚记录，拒绝default计划")
        payload, corrupted = quant_cache_store.read_entry(ar.config.CACHE_FILE, code, manifest["tombstones"])
        strategy = payload["entry"].get("strategy") if payload is not None else None
        if (corrupted or not isinstance(strategy, dict)
                or strategy.get("algo_id") != "BASIC"
                or strategy.get("anchor") != "sh000300"
                or strategy.get("anchor_source") != "default"
                or (strategy.get("_anchor_source_inferred") is not None
                    and strategy.get("_anchor_source_inferred") is not False)):
            raise ValueError(f"{code} 旧策略不是明确BASIC/sh000300/default")
        result[code] = {"version": payload["version"], "strategy": strategy}
    return result


def _main() -> int:
    parser = argparse.ArgumentParser(
        description="限速重解析持仓 anchor(只成功才写、不降级);默认 dry-run。",
    )
    parser.add_argument("--execute", action="store_true",
                        help="真写 anchor_resolve_cache(默认 dry-run 只打印不写)")
    parser.add_argument("--delay", type=float, default=5.0,
                        help="单只触网间隔秒,防限流(默认 5.0)")
    parser.add_argument("--held-only", action="store_true",
                        help="只重解析持仓(shares>0)的基金")
    parser.add_argument("--codes", default=None,
                        help="逗号分隔基金代码白名单,只重解析这些(锚维护逐只点名用,"
                             "如 --codes 562930,021894;所有模式必填)")
    parser.add_argument("--funds", type=Path, default=None,
                        help="funds.json 路径(默认取 anchor cache 同目录)")
    parser.add_argument("--default-only", action="store_true",
                        help="仅升级仍为BASIC/sh000300/default且无手动覆盖的白名单")
    parser.add_argument("--clear-on-miss", action="store_true",
                        help="点名基金重解析为 None 时清除旧锚(写未命中);用于解析器修复后清已证伪的误配缓存")
    args = parser.parse_args()
    if not math.isfinite(args.delay) or args.delay < 0:
        parser.error("--delay 只能为有限非负秒数")
    if not args.codes:
        parser.error("解析与执行均需要显式 --codes 白名单")
    wanted = {c.strip() for c in args.codes.split(",") if c.strip()}
    if not wanted:
        parser.error("--codes 白名单不能为空")
    if args.clear_on_miss and args.default_only:
        parser.error("--clear-on-miss 与 --default-only 不能同时使用")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # v1.9.0 多用户:--funds 未指定时取全部用户持仓并集(code/name 去重;锚解析按 code 全局,
    # 任一用户持有即需解析);users 布局不存在(老布局/裸环境)才回退旧默认路径。
    funds = None
    if args.funds is None:
        from core.user_store import iter_user_stores
        seen = {}
        stores = iter_user_stores()
        for store in stores:
            for f in addressable_rows(_load_funds(store.funds_file)):
                code = canonical_code(f)
                # 先收窄显式作用域；无关基金的脏 shares 不应阻断定向维护。
                if code not in wanted:
                    continue
                if code not in seen or _shares(f) > _shares(seen[code]):
                    seen[code] = f
        # users 布局存在时，空集合也是权威作用域；仅零 store 才兼容旧布局。
        if stores:
            funds = list(seen.values())
    if funds is None:
        funds_path = args.funds or (ar._CACHE_FILE.parent / "funds.json")
        try:
            funds = _load_funds(funds_path)
        except (OSError, json.JSONDecodeError) as e:
            logger.error("读 funds.json 失败(%s): %s", funds_path, e)
            return 1

    funds = [f for f in addressable_rows(funds) if canonical_code(f) in wanted]
    # 白名单内一律严格核 shares；白名单外已过滤，不影响定向维护。
    for fund in funds:
        _shares(fund)
    if args.held_only:
        funds = [f for f in funds if _shares(f) > 0]

    missing = wanted - {canonical_code(f) for f in funds}
    if missing:
        logger.error("--codes 中 %s 不在作用范围；本轮不解析、不写入", sorted(missing))
        return 1

    mode = "EXECUTE(真写)" if args.execute else "DRY-RUN(不写盘)"
    logger.info("重解析 %d 只 | 模式=%s | 限速=%.1fs/只 | cache=%s",
                len(funds), mode, args.delay, ar._CACHE_FILE)

    # 读现有 cache:只成功才写的基线,解析 None 时保留这里的旧值(不降级)
    # 原子替换文件可无锁读快照；dry-run 不创建任何锁文件。
    cache = _load_cache_strict()
    baseline = dict(cache)
    default_baseline = _default_scope(wanted) if args.default_only else None

    now = time.time()
    updates = {}
    upgraded = same = missed = errored = preserved_source = cleared = 0
    for i, f in enumerate(funds):
        code = canonical_code(f)
        name = display_name_or_code(f)
        old = (cache.get(code) or {}).get("anchor")
        if i:
            time.sleep(args.delay)  # 触网之间限速(第一只不等);dry-run 也触网,同样限速
        try:
            strat = resolve_anchor(code, name)
        except Exception as e:  # noqa: BLE001 — 单只异常不应中断整批
            logger.warning("  ! %s %s 解析异常: %s", code, name, e)
            errored += 1
            continue

        if strat is not None:
            if (
                not isinstance(strat, dict)
                or not isinstance(strat.get("anchor_source"), str)
                or strat.get("anchor_source") not in ar._VALID_ENTRY_SOURCES
                or ar._entry_to_strategy(strat) is None
            ):
                logger.error("  ! %s 解析结果身份或来源非法，本轮不写入", code)
                errored += 1
                continue
            existing = cache.get(code) or {}
            old_source = existing.get("anchor_source")
            old_strategy = ar._entry_to_strategy(existing)
            if old_strategy:
                old_source = old_strategy["anchor_source"]
            if old_source == "manual" or (
                old_source == "f10" and strat["anchor_source"] == "f10_benchmark"
            ):
                logger.info("  = %s 保留更强或手动来源 %s", code, old_source)
                preserved_source += 1
                continue
            new = strat["anchor"]
            entry = {
                "anchor": new,
                "desc": strat.get("desc"),
                "tracking": strat.get("tracking"),
                "anchor_source": strat.get("anchor_source"),
                # v1.8.0:影子锚候选(同次响应顺手收)—— 必须随重解析一并落盘,否则本脚本重写条目时
                # 把 resolve_anchor 收到的候选丢掉,candidate_names 仍空、影子锦标赛攒不起来,且刷新
                # ts 把 30 天 TTL 重置(自然 harvest 再等 30 天)。与 get_resolved_anchor 写盘同 schema。
                "candidates": strat.get("candidates") or [],
                "candidate_names": strat.get("candidate_names") or {},
                "ts": now,
            }
            cache[code] = entry
            updates[code] = entry
            if new != old:
                logger.info("  ✓ %s %s  %s → %s  (%s, tracking=%s)",
                            code, name, old or "—", new,
                            strat.get("anchor_source"), strat.get("tracking"))
                upgraded += 1
            else:
                logger.info("  = %s %s  保持 %s", code, name, new)
                same += 1
        else:
            existing = cache.get(code) or {}
            if args.clear_on_miss and old is not None and existing.get("anchor_source") != "manual":
                # 与 get_resolved_anchor 写未命中同 schema;1 天未命中 TTL 后后台按修复后的判据再解析。
                entry = {
                    "anchor": None, "desc": None, "tracking": None, "anchor_source": None,
                    "candidates": [], "candidate_names": {}, "ts": now,
                }
                cache[code] = entry
                updates[code] = entry
                logger.info("  ⌫ %s %s  解析 None,按 --clear-on-miss 清除旧锚 %s(写未命中)", code, name, old)
                cleared += 1
            else:
                # 解析 None:保留现有(不写 null、不降级)
                logger.info("  ✗ %s %s  解析 None,保留现有 %s(不降级)", code, name, old or "—")
                missed += 1

    logger.info("汇总: 升级/新解析 %d | 与旧相同 %d | None保留 %d | 清除误配 %d | 来源保留 %d | 异常 %d",
                upgraded, same, missed, cleared, preserved_source, errored)

    if errored:
        logger.error("有解析错误；整轮不写入，修复后重新dry-run")
        return 1

    if args.execute:
        if updates:
            with ExitStack() as stack:
                if args.default_only:
                    from core import anchor_overrides
                    stack.enter_context(ar.config.CACHE_LOCK)
                    stack.enter_context(ar.config.state_file_lock(ar.config.CACHE_FILE))
                    stack.enter_context(anchor_overrides._overrides_lock())
                    # 锁序与 set_fund_anchor 一致；锁内复核 default 与 resolver 真源。
                    stack.enter_context(ar._resolve_lock())
                    if not _same_json(_default_scope(wanted), default_baseline):
                        raise ValueError("default策略在解析期间变化；整轮拒写")
                else:
                    stack.enter_context(ar._resolve_lock())
                fresh = _load_cache_strict()
                merged = preserved_newer = 0
                for code, entry in updates.items():
                    current = fresh.get(code) if isinstance(fresh.get(code), dict) else {}
                    # v1.9.24 round-8 codex P3:脏 ts 必须与 `get_resolved_anchor` 同判据 ——
                    # 原写法对 Infinity 得 has_newer=True,盘上那条脏缓存**拒绝被本脚本覆盖修复**
                    # (float(dict) 抛 TypeError 被 except 兜住,唯独非有限数溜过去)。
                    # `_entry_ts` 脏值返 None → 视为「盘上无更新」→ 照常覆盖。
                    current_ts = ar._entry_ts(current, now)
                    has_newer = (
                        not _same_json(fresh.get(code), baseline.get(code))
                        or (current_ts is not None and current_ts > float(entry["ts"]))
                    )
                    if has_newer:
                        preserved_newer += 1
                        continue
                    fresh[code] = entry
                    merged += 1
                if merged:
                    _backup_cache()
                    ar._save(fresh)
                    confirmed = _load_cache_strict()
                    if not _same_json(confirmed, fresh):
                        raise OSError("写后回读不一致；缓存可能已生效，按备份核查")
            if merged:
                logger.info("★ 已合并写入 %s(%d 条;保留并发较新条目 %d 条)",
                            ar._CACHE_FILE, merged, preserved_newer)
            else:
                logger.info("全部成功解析项已有并发较新版本,未改写 %s(%d 条)",
                            ar._CACHE_FILE, preserved_newer)
        else:
            logger.info("无成功解析增量,未改写 %s", ar._CACHE_FILE)
    else:
        logger.info("DRY-RUN 未写盘;确认无误后加 --execute 真执行")
    return 0


def main() -> int:
    """维护失败非零退出，避免把写失败报成成功。"""
    try:
        return _main()
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        logger.error("重解析失败：%s；若已开始写入，按备份核查是否生效", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
