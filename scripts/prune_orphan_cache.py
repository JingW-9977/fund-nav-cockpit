#!/usr/bin/env python3
'离线维护:清理全局 quant_engine_cache.json 的孤儿 entry(默认 dry-run)。'
import argparse
import json
import logging
import shutil
import sys
import time
from pathlib import Path

# scripts/ 不在默认 sys.path:跑 `python scripts/prune_orphan_cache.py` 时 project root
# 不自动加,先插进 sys.path[0],之后才能 import core.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core.fund_sanitizer import DROP_REASONS, addressable_codes, classify_fund_row  # noqa: E402
from core.user_store import iter_user_stores  # noqa: E402

logger = logging.getLogger("prune_orphan_cache")

# 中止信息里最多列几条坏行(定位够用;总条数永远精确)。
_MAX_LISTED_BAD_ROWS = 10


def _codes_from_funds_file(path):
    """raw 读单个 funds.json 取 code 集合。文件不存在返回 None;解析 / 结构 / 脏行抛 ValueError。

    刻意不用 ``load_funds_at`` —— 它带 schema 迁移落盘副作用,dry-run 要严格只读。
    迁移只动 pending_sell → pending_sells,不影响 code 集合,raw 读同样准确。

    ★ v1.9.23 R5 codex 第三轮 #4:判据换成 ``core.fund_sanitizer`` 真源,并对
    ``DROP_REASONS``(非 dict / code 非字符串或空)**整轮中止**。

    旧写法 ``{str(f["code"]) for f in flist if isinstance(f, dict) and f.get("code")}``
    是第三份近似判据,``str()`` 把 ``["002"]`` 转成 ``"['002']"``、把 ``2`` 转成 ``"2"``:
    真 code ``002`` 从此不在 held 里,它在 cache 里的 entry 就被判成孤儿 —— 而这是个带
    ``--apply`` 的**删除**工具,判错就是误删用户攒了几个月的 error_history / 锚。

    为什么是中止而不是跳过:一条拿不出身份的行 = **这一行持有什么无从知晓**,与本脚本
    既有的「某份 funds.json 读不出来就整轮中止」是同一条理由(见 ``collect_holding_codes``),
    所以处置也必须一样。中止走 ValueError,``main`` 在基线守门**之前**就返回 1,
    ``--force`` 同样不放行 —— 与既有「funds.json 损坏一律 abort」双层守门口径一致。

    缺 name 的行属 ``REPAIR_REASONS``(身份完好、只是没名字),``addressable_codes``
    正常保留它的 code,不影响孤儿判定、也不中止。
    """
    p = Path(path)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"funds.json 读取/解析失败({p}): {e}") from e
    flist = raw.get("funds", raw) if isinstance(raw, dict) else raw
    if not isinstance(flist, list):
        raise ValueError(f"funds.json 结构异常(funds 非 list): {p}")
    bad = [f"[{idx}]{reason}" for idx, item in enumerate(flist)
           if (reason := classify_fund_row(item)) in DROP_REASONS]
    if bad:
        shown = ", ".join(bad[:_MAX_LISTED_BAD_ROWS])
        more = ("" if len(bad) <= _MAX_LISTED_BAD_ROWS
                else f" …(共 {len(bad)} 条,仅列前 {_MAX_LISTED_BAD_ROWS} 条)")
        raise ValueError(
            f"funds.json 含 {len(bad)} 条无法定位身份的行(非 dict / code 非字符串或空),"
            f"这些行持有什么无从知晓,孤儿判定会失准({p});"
            f"原始下标与原因: {shown}{more};修好这些行后再跑"
        )
    return addressable_codes(flist)


def collect_holding_codes():
    """全部用户 funds.json ∪ legacy data/funds.json 的 code 并集。

    返回 (codes:set, sources:list[(路径, 该文件 code 数)])。任一 funds.json **读不了**、
    **结构异常**或**含无法定位身份的行**都抛 ValueError —— 读不到某份持仓(哪怕只是其中
    一行)就无从判定孤儿,宁可整轮中止也不能误删别人的 entry。
    """
    codes, sources = set(), []
    for store in iter_user_stores():
        got = _codes_from_funds_file(store.funds_file)
        if got is None:
            logger.info("  用户 %s 无 funds.json,跳过", store.username)
            continue
        codes |= got
        sources.append((str(store.funds_file), len(got)))
    legacy = _codes_from_funds_file(config.FUNDS_FILE)
    if legacy is not None:
        codes |= legacy
        sources.append((f"{config.FUNDS_FILE} (legacy)", len(legacy)))
    return codes, sources


def load_cache_raw():
    """raw 读 cache(不走 load_cache:避开 2s 内存缓存 + clean_expired_cache 的字段清理,
    统计口径 = 磁盘现状)。文件缺失/损坏/结构异常抛 ValueError。"""
    p = Path(config.CACHE_FILE)
    try:
        raw = config.read_cache_at(p)
    except (OSError, ValueError, RuntimeError) as e:
        raise ValueError(f"cache 读取/解析失败({p}): {e}") from e
    if not isinstance(raw, dict):
        raise ValueError(f"cache 顶层不是 dict: {p}")
    return raw


def describe(entry):
    """孤儿 entry 的人工核对摘要:锚 / 误差样本条数 / 待配对槽数 / 最后一条样本日期。"""
    if not isinstance(entry, dict):
        return {"anchor": "-", "anchor_source": "-", "error_history": 0,
                "pending": 0, "last_date": "-", "note": "非 dict entry"}
    strategy = entry.get("strategy") if isinstance(entry.get("strategy"), dict) else {}
    history = entry.get("error_history") if isinstance(entry.get("error_history"), list) else []
    pending = entry.get("pending_estimates") if isinstance(entry.get("pending_estimates"), dict) else {}
    last = "-"
    for row in reversed(history):
        if isinstance(row, dict) and row.get("date"):
            last = str(row["date"])
            break
    return {
        "anchor": strategy.get("anchor") or "-",
        "anchor_source": strategy.get("anchor_source") or "-",
        "error_history": len(history),
        "pending": len(pending),
        "last_date": last,
        "note": "",
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="清理 quant_engine_cache.json 孤儿 entry(默认 dry-run,--apply 才真删)")
    ap.add_argument("--apply", action="store_true",
                    help="真删(默认 dry-run 只统计打印);删前自动备份 cache")
    ap.add_argument("--force", action="store_true",
                    help="放行「没找到任何 funds.json / 持仓并集为空」的基线守门"
                         "(仅当确认环境正确、确实无持仓时用)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    mode = "APPLY(真删)" if args.apply else "DRY-RUN(不写盘)"
    logger.info("模式=%s | cache=%s | DATA_DIR=%s", mode, config.CACHE_FILE, config.DATA_DIR)

    try:
        held, sources = collect_holding_codes()
        cache = load_cache_raw()
    except ValueError as e:
        logger.error("★ 中止:%s", e)
        return 1

    for path, n in sources:
        logger.info("  持仓源 %s → %d 只", path, n)
    if not sources or not held:
        logger.error(
            "★ 基线守门:%s —— 无法判定孤儿(这种环境下全部 entry 都会算孤儿),已中止;"
            "确认环境正确且确实无持仓可加 --force 放行",
            "未找到任何 funds.json" if not sources else "持仓并集为空")
        if not args.force:
            return 1
        logger.warning("--force 已放行基线守门")

    cache_codes = {k for k in cache if not str(k).startswith("_")}
    orphans = sorted(cache_codes - held)
    logger.info("cache 顶层 entry %d 个 | 持仓并集 %d 只 | 孤儿 %d 个",
                len(cache_codes), len(held), len(orphans))

    if not orphans:
        logger.info("★ 无孤儿,无需清理")
        return 0

    logger.info("待删孤儿明细(code / anchor / anchor_source / error_history 条 / pending 槽 / 最后样本日):")
    for code in orphans:
        d = describe(cache.get(code))
        logger.info("  %-10s %-10s %-10s hist=%-4d pending=%-3d last=%s%s",
                    code, d["anchor"], d["anchor_source"], d["error_history"],
                    d["pending"], d["last_date"], f"  [{d['note']}]" if d["note"] else "")

    if not args.apply:
        logger.info("DRY-RUN 未写盘;核对上面明细无误后加 --apply 真删")
        return 0

    logger.warning("★ 服务应已停止再执行，避免持仓统计与清理之间出现新增引用；"
                   "旧估值快照由 entry 版本墓碑拒绝提交")
    src = Path(config.CACHE_FILE)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if src.exists():
        bak = src.with_name(f"{src.name}.bak-{stamp}")
        shutil.copy2(src, bak)
    else:
        from core import quant_cache_store
        layout = quant_cache_store.directory(src)
        if not quant_cache_store.manifest_path(src).exists():
            logger.error("★ 分片 manifest 不存在，拒绝清理")
            return 1
        bak = layout.with_name(f"{layout.name}.pre-prune-{stamp}.bak")
        shutil.copytree(layout, bak)
    logger.info("已备份 %s", bak)

    try:
        removed = config.prune_cache_entries(orphans)
    except (ValueError, TypeError) as e:
        logger.error("★ 删除失败(未改动 cache):%s;备份仍在 %s", e, bak)
        return 1

    # 落盘后回读坐实(不信内存返回值)
    try:
        after = load_cache_raw()
    except ValueError as e:
        logger.error("★ 删除后回读 cache 失败:%s;可从备份 %s 恢复", e, bak)
        return 1
    left = sorted(c for c in orphans if c in after)
    if left:
        logger.error("★ 回读发现仍残留 %d 个(%s);可从备份 %s 恢复",
                     len(left), ",".join(left), bak)
        return 1
    logger.info("★ 已删除 %d 个孤儿 entry;剩余顶层 entry %d 个,_version=%r",
                len(removed), len([k for k in after if not str(k).startswith("_")]),
                after.get("_version"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
