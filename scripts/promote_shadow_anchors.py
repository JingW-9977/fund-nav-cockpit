#!/usr/bin/env python3
'v1.8.2 影子锚自动晋升(dry-run 默认 / execute / rollback)。'
import argparse
import copy
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# scripts/ 不在默认 sys.path:先把 project root 插进去再 import core.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import anchor_overrides  # noqa: E402
from core import cache_schema  # noqa: E402
from core.config import (  # noqa: E402
    DATA_DIR,
    chmod_best_effort,
    is_valid_anchor,
    load_cache,
)
from core.migrate_multi_user import ensure_multi_user_layout  # noqa: E402
from core.user_store import iter_user_stores  # noqa: E402
from core.engine.anchor_resolver import peek_all_shadow_candidate_names  # noqa: E402
from core.valuation import promotion as promotion_rules  # noqa: E402
from core.valuation.constants import _CANDIDATE_ERROR_RECENT_N, _PROMOTE_STALE_MAX_LAG_DAYS  # noqa: E402
from core.valuation.evaluation import (  # noqa: E402
    _dated_diff_map,
    baseline_common_stats,
    candidate_errors_for_current_formulas,
)
from core.valuation.promotion import (  # noqa: E402
    PROMOTED_SOURCE,
    _PROMOTE_MARGIN_PP,
    _PROMOTE_MIN_SAMPLES,
    evaluate_promotion,
    promotion_enabled,
)
from scripts import stat_inference  # noqa: E402

logger = logging.getLogger("promote_shadow_anchors")

_AUDIT_FILE = DATA_DIR / "anchor_promotion_audit.jsonl"
_BJT = timezone(timedelta(hours=8))
SIGNIFICANCE_NOTE = "影子值收盘与盘中混表，仅作方向参考；显著性只作审计，不改晋升判定"


def _now_iso() -> str:
    """当前北京时间 ISO 串(审计时间戳;脚本上下文可用 datetime)。"""
    return datetime.now(_BJT).isoformat(timespec="seconds")


def _append_audit(record: dict, *, strict: bool = False) -> None:
    """append 一条审计记录到 jsonl。

    strict=False(默认):best-effort,写失败只 WARNING 不中断。dry-run 用它;
    **rollback 也用它** —— 回滚是先 `set_override`/`clear_override` 落盘、**之后**才记审计,
    审计丢了下次 rollback 仍见 committed 记录 → 幂等重恢复,故无须阻断。
    strict=True:抛 OSError,**只在 execute 的两个 phase 用**,但两处后果不同 ——
      - phase=pending(改盘**前**):调用方不捕获 → 直接阻断,overrides 一字不动。这才是
        「overrides 改了 ⟹ 审计在」的保证,杜绝「盘已改、审计没落、rollback 找不到依据」。
      - phase=committed(改盘**后**):调用方 try/except OSError 接住,降级成 loud ERROR ——
        盘已经落了,不能因为审计写不进就回滚,只能留依据让人工核对。
    """
    try:
        with _AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        chmod_best_effort(_AUDIT_FILE, 0o600)
    except OSError as e:
        if strict:
            raise
        logger.warning("审计写入失败(%s): %s", _AUDIT_FILE, e)


def _load_audit() -> list[dict]:
    """读全部审计记录(跳过坏行);文件缺失返回空。"""
    if not _AUDIT_FILE.exists():
        return []
    out = []
    try:
        for line in _AUDIT_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError as e:
        logger.warning("读审计日志失败: %s", e)
    return out


def _held_funds_union() -> list[dict]:
    """v1.9.0 多用户:晋升评估范围 = **全部用户持仓的并集**(按 code 去重,name 取首见)。

    误差表/影子样本按 code 全局,锚也是系统级 —— 任一用户持有即值得评估。"""
    seen: dict[str, dict] = {}
    for store in iter_user_stores():
        for f in store.load_funds():
            code = str(f.get("code") or "")
            if code and code not in seen:
                seen[code] = f
    return list(seen.values())


def _current_anchor(fund: dict, override, cache: dict) -> tuple[str | None, str | None]:
    """取某基金当前**已应用**锚 + 来源。

    全局 anchor_overrides 显式锚 → 用之(promoted 标记 → shadow_promoted 可再评估;否则视作用户 manual,
    evaluate 的 source 守门会拦);无显式锚 → 取 cache.strategy(monitor 写的有效锚 + anchor_source)。
    v1.9.0:显式锚真源从 funds.json item.strategy 挪到全局 overrides 表。
    """
    if anchor_overrides.is_explicit_override(override):
        src = PROMOTED_SOURCE if override.get("anchor_source") == PROMOTED_SOURCE else "manual"
        return override["anchor"], src
    # R27-P2#1:`or {}` 只挡 falsy —— entry / strategy 是非 dict 且 truthy 时
    # 后面的 `.get` 照样 AttributeError,晋升脚本会整轮崩在一条坏 cache 上。
    cs = cache_schema.strategy_of(cache, str(fund.get("code")))
    return cs.get("anchor"), cs.get("anchor_source")


def _promotion_pool(current_anchor, current_name, fit_errors, shadow_errors, candidate_names):
    """与 evaluate_promotion 排名前过滤同口径:剔除镜像别名与报价 stale 候选。"""
    candidate_names = candidate_names or {}
    base_latest = promotion_rules._latest_date(fit_errors)
    pool = {}
    for qt in sorted(shadow_errors or {}):
        errors = (shadow_errors or {}).get(qt)
        if promotion_rules._is_mirror(current_anchor, qt, current_name, candidate_names.get(qt) or qt):
            continue
        lag = promotion_rules._date_lag_days(base_latest, promotion_rules._latest_date(errors))
        if lag is not None and lag > _PROMOTE_STALE_MAX_LAG_DAYS:
            continue
        pool[qt] = errors
    return pool


def significance_audit(fit_errors, pool, *, min_samples, recent_n=_CANDIDATE_ERROR_RECENT_N, focus=None):
    """统一窗口上的逐候选单侧配对 t + Holm / Bonferroni(k = 窗口内候选数);只审计不判定。

    窗口由 `baseline_common_stats` 决定(资格预筛 + 统一共同日期,近 recent_n 个);这里按同一
    规则复原逐日误差,并用它返回的 n 与 MAE 自校验 —— 对不上就标 window_mismatch 不出 p。
    p 不可算(常数损失差 / n<4)的候选按 p=1 参与校正(保守,不缩小 k)。
    """
    stats = baseline_common_stats(fit_errors, pool, recent_n=recent_n, min_samples=min_samples)
    base = {"audit_only": True, "note": SIGNIFICANCE_NOTE, "method": "paired_t_one_sided",
            "h1": "candidate_more_accurate", "margin_in_test": False}
    if stats is None:
        return {**base, "status": "no_common_window"}
    base_mae, cand_maes, window_n = stats
    base_map = _dated_diff_map(fit_errors)
    qualified = {}
    for key, errors in (pool or {}).items():
        dated = _dated_diff_map(errors)
        if dated and len(set(base_map) & set(dated)) >= min_samples:
            qualified[key] = dated
    common = set(base_map)
    for dated in qualified.values():
        common &= set(dated)
    window = sorted(sorted(common, reverse=True)[:recent_n])
    rebuilt_base = sum(abs(base_map[d]) for d in window) / len(window) if window else None
    if (len(window) != window_n or rebuilt_base is None or abs(rebuilt_base - base_mae) > 1e-9
            or any(abs(sum(abs(qualified[k][d]) for d in window) / len(window) - mae) > 1e-9
                   for k, mae in cand_maes.items())):
        return {**base, "status": "window_mismatch", "window_n": window_n}
    candidates, p_for_adjust = {}, {}
    for key in sorted(cand_maes):
        delta = [abs(base_map[d]) - abs(qualified[key][d]) for d in window]
        test = stat_inference.paired_t_one_sided(delta)
        candidates[key] = {"mae": round(cand_maes[key], 4), "delta_mae": round(base_mae - cand_maes[key], 4),
                           "t": round(test["t"], 4) if test else None,
                           "p_raw": test["p"] if test else None}
        p_for_adjust[key] = test["p"] if test else 1.0
    holm = stat_inference.holm_adjust(p_for_adjust) or {}
    bonf = stat_inference.bonferroni_adjust(p_for_adjust) or {}
    for key, row in candidates.items():
        # 自身 p 不可算的候选只用于把 k 计足,不给它报一个替代出来的校正 p。
        if row["p_raw"] is None:
            row["p_holm"] = row["p_bonf"] = None
        else:
            row["p_holm"], row["p_bonf"] = holm.get(key), bonf.get(key)
    if focus not in candidates:
        focus = min(candidates, key=lambda key: (cand_maes[key], key)) if candidates else None
    chosen = candidates.get(focus) or {}
    p_holm = chosen.get("p_holm")
    return {**base, "status": "ok", "window_n": window_n, "baseline_mae": round(base_mae, 4),
            "k": len(candidates), "focus_anchor": focus,
            "p_raw": chosen.get("p_raw"), "p_holm": p_holm, "p_bonf": chosen.get("p_bonf"),
            "would_pass_holm_0.10": bool(p_holm is not None and p_holm < 0.10),
            "would_pass_holm_0.05": bool(p_holm is not None and p_holm < 0.05),
            "candidates": candidates}


def _attach_significance(decision, *, entry, current_anchor, current_name, names, min_samples):
    """给判定附显著性审计;任何异常只记 status=error,绝不打断评估 / 晋升流程。"""
    try:
        fit_errors = candidate_errors_for_current_formulas(entry.get("candidate_errors")).get("fit")
        if not fit_errors or not isinstance(entry.get("shadow_errors"), dict):
            decision["significance"] = {"audit_only": True, "status": "not_evaluated"}
            return
        pool = _promotion_pool(current_anchor, current_name, fit_errors, entry.get("shadow_errors"), names)
        decision["significance"] = significance_audit(
            fit_errors, pool, min_samples=min_samples,
            focus=decision.get("to_anchor") if decision.get("eligible") else None,
        )
        sig = decision["significance"]
        if decision.get("eligible") and sig.get("status") == "ok" and (
                sig.get("window_n") != decision.get("sample_count")
                or sig["candidates"].get(decision["to_anchor"], {}).get("mae") != decision.get("candidate_mae")
                or sig.get("baseline_mae") != decision.get("baseline_mae")):
            decision["significance"] = {"audit_only": True, "status": "window_mismatch",
                                        "note": SIGNIFICANCE_NOTE}
    except Exception as exc:  # noqa: BLE001 — 审计统计失败不影响晋升判定
        decision["significance"] = {"audit_only": True, "status": f"error:{type(exc).__name__}"}


def _evaluate_all(funds, overrides, cache, all_names, *, margin, min_samples) -> list[dict]:
    """对每只基金跑 evaluate_promotion,返回**全部**判定(eligible 与 skip 都在,供日志统计)。"""
    decisions = []
    for fund in funds:
        code = str(fund.get("code") or "")
        if not code:
            continue
        # R27-P2#1:同上 —— entry 与 strategy 都按结构合法性降级,
        # 下面 entry.get("candidate_errors") / ("shadow_errors") 同受益。
        entry = cache_schema.entry_of(cache, code)
        cs = cache_schema.strategy_of(cache, code)
        override = overrides.get(code)
        fs_anchor = override.get("anchor") if anchor_overrides.is_explicit_override(override) else None
        # 刚改锚(晋升 / 手动)但 monitor 还没同步 cache + 清误差表 → 显式锚 ≠ cache 锚:此刻误差表仍是
        # 旧锚样本,拿「新锚身份 + 旧锚误差基线」评估会误判 → 跳过,等 monitor 清表 forward 重攒后再评估。
        if fs_anchor and cs.get("anchor") and fs_anchor != cs.get("anchor"):
            logger.info("  · %s 跳过:overrides 锚 %s ≠ cache 锚 %s(刚改锚,等 monitor 清表重攒)",
                        code, fs_anchor, cs.get("anchor"))
            continue
        cur_anchor, cur_source = _current_anchor(fund, override, cache)
        if not cur_anchor:
            continue  # 冷启动还没 cache.strategy / 无锚 → 跳过(无当前锚可比)
        decision = evaluate_promotion(
            code=code,
            name=fund.get("name") or "",
            current_anchor=cur_anchor,
            current_source=cur_source,
            candidate_errors=entry.get("candidate_errors"),
            shadow_errors=entry.get("shadow_errors"),
            candidate_names=all_names.get(code),
            error_history_n=len(entry.get("error_history") or []),
            current_name=cs.get("tracking") or cs.get("desc"),
            margin=margin,
            min_samples=min_samples,
        )
        # 判定只来自 evaluate_promotion;显著性是旁挂的审计字段,不参与 eligible / to_anchor。
        _attach_significance(decision, entry=entry, current_anchor=cur_anchor,
                             current_name=cs.get("tracking") or cs.get("desc"),
                             names=all_names.get(code), min_samples=min_samples)
        decisions.append(decision)
    return decisions


def _log_decisions(decisions: list[dict], eligible: list[dict]) -> None:
    logger.info("评估 %d 只 | 达晋升门槛 %d 只", len(decisions), len(eligible))
    for d in eligible:
        logger.info("  ★ %s %s  %s(%s)→ %s「%s」 | 样本 %d | MAE %.3f→%.3f(低 %.3fpp)",
                    d["code"], d["name"][:16], d["from_anchor"], d["from_source"],
                    d["to_anchor"], d["to_name"] or "候选名缺失", d["sample_count"],
                    d["baseline_mae"], d["candidate_mae"], d["delta_mae"])
        sig = d.get("significance") or {}
        if sig.get("status") == "ok":
            logger.info("    显著性(审计) k=%d n=%d p=%s Holm=%s Bonf=%s Holm<0.10=%s Holm<0.05=%s | %s",
                        sig["k"], sig["window_n"], _fmt_p(sig.get("p_raw")), _fmt_p(sig.get("p_holm")),
                        _fmt_p(sig.get("p_bonf")), sig["would_pass_holm_0.10"], sig["would_pass_holm_0.05"],
                        SIGNIFICANCE_NOTE)
        else:
            logger.info("    显著性(审计) 未出值:%s", sig.get("status"))
    # skip 原因只在 DEBUG 透出(40 只逐条 INFO 太吵)
    for d in decisions:
        if not d["eligible"]:
            logger.debug("  · %s 跳过: %s", d["code"], d.get("skip_reason"))


def _fmt_p(value) -> str:
    return "—" if value is None else f"{value:.4f}"


def _compact_ts(now_iso: str) -> str:
    """ISO 时间戳压成紧凑串(备份文件名用):去掉 `:`/`-`/`+0800`。"""
    return now_iso.replace(":", "").replace("-", "").replace("+0800", "")


def _audit_record(d: dict, *, executed: bool, phase: str, now: str, from_strategy, margin, min_samples) -> dict:
    """组一条晋升审计记录。phase 三态:dryrun(executed=false)/ pending(executed=false,改盘前意图)/
    committed(executed=true,save 成功后)。rollback 只认 committed(executed=true)—— pending/dryrun 不算数。"""
    return {
        "ts": now, "reason": "shadow_win", "phase": phase, "executed": executed,
        "code": d["code"], "name": d["name"],
        "from_anchor": d["from_anchor"], "from_source": d["from_source"],
        "to_anchor": d["to_anchor"], "to_name": d["to_name"],
        "sample_count": d["sample_count"],
        "baseline_mae": d["baseline_mae"], "candidate_mae": d["candidate_mae"],
        "delta_mae": d["delta_mae"], "margin": margin, "min_samples": min_samples,
        "from_strategy": from_strategy,  # 晋升前 strategy 快照(回滚据此整段恢复)
        # 只审计:单侧配对 t + Holm/Bonferroni;rollback 只读 phase/from_strategy,不读本字段。
        "significance": d.get("significance"),
    }


def _build_promoted_strategy(old_strategy, d: dict, now: str) -> dict:
    """据判定 d 组晋升后的 override entry(保留 old 非锚字段,覆盖锚 + 写晋升标记)。

    T60(v1.10.17):有候选名才写 desc(「XX指数跟踪(影子晋升)」);缺候选名**不合成**
    「{qt_code}跟踪(影子晋升)」这种直显 qt_code 的串,并把旧锚的 desc 一并摘掉 —— desc 交给
    monitor `_override_anchor` 的 `_desc_for_anchor`(登记表 / 可自愈的兜底)单一来源。
    """
    new = dict(old_strategy) if isinstance(old_strategy, dict) else {}
    new["anchor"] = d["to_anchor"]
    if d.get("to_name"):
        new["desc"] = f"{d['to_name']}跟踪(影子晋升)"
    else:
        new.pop("desc", None)
    new["anchor_source"] = PROMOTED_SOURCE
    new["promoted_from_anchor"] = d["from_anchor"]
    new["promoted_from_source"] = d["from_source"]
    new["promoted_at"] = now
    return new


def _preflight(funds, cache, overrides) -> list[str]:
    """T60(v1.10.17)操作级 preflight:返回阻断原因列表(空 = 可继续)。

    合法空表 vs 意外空基线必须显式分开:
      - overrides 文件不存在 / 存在但无条目 → 合法空表(首次晋升就是这样),只记 INFO;
      - overrides 真源 schema 不兼容 / 损坏 → `load_overrides()` 回的空表**不是**真实基线,
        写路径本就会拒,但评估也不该拿它当「没有手动锚」跑 → 阻断;
      - 全部用户持仓并集为空 → 无事可做(INFO,不阻断,主流程会「无操作」退出);
      - 有持仓但 cache 里一只都没有条目 → 意外空基线(cache 文件缺失 / 被清 / 路径错),
        每只都会因「无当前锚」静默跳过,看起来像「无基金达门槛」→ 阻断,说清楚。
    存储层的跨进程锁 / 损坏恢复 / schema 拒写仍在,这里只补业务语义守门。
    """
    problems: list[str] = []
    status = anchor_overrides.overrides_status()
    if status == "missing":
        logger.info("preflight:anchor_overrides.json 不存在 → 合法空表(首次晋升)")
    elif status == "ok" and not overrides:
        logger.info("preflight:anchor_overrides.json 存在但无条目 → 合法空表")
    elif status != "ok":
        problems.append(f"anchor_overrides 真源状态 {status}:读到的空表不是真实基线,禁止评估 / 写盘,"
                        "先按存储层提示迁移或恢复")
    codes = [str(f.get("code") or "") for f in funds]
    codes = [c for c in codes if c]
    if not codes:
        logger.info("preflight:全部用户持仓并集为空,无基金可评估")
    elif not any(cache_schema.entry_of(cache, c) for c in codes):
        problems.append(f"持仓 {len(codes)} 只但 quant_engine_cache 里一只都没有条目:意外空基线"
                        "(cache 缺失 / 被清 / DATA_DIR 指错?),评估会把每只都当「无当前锚」静默跳过")
    return problems


def _validate_promoted_entry(code: str, d: dict, new: dict) -> str | None:
    """T60:批量提交前逐锚校验生成的 override entry;返回问题描述或 None。

    存储层只保证「entry 是 dict 且 anchor truthy」;这里守业务语义:锚在行情池 / domestic、
    锚确实变了、晋升标记齐全、desc 若存在必须是非空串且不是直显 qt_code 的兜底形状。
    """
    anchor = new.get("anchor")
    if not is_valid_anchor(anchor):
        return f"生成锚 {anchor!r} 不在行情池且非 A 股 domestic 码"
    if anchor == d.get("from_anchor"):
        return f"生成锚 {anchor} 与当前锚相同,不是有效晋升"
    if new.get("anchor_source") != PROMOTED_SOURCE:
        return f"anchor_source={new.get('anchor_source')!r} 不是 {PROMOTED_SOURCE}"
    if not new.get("promoted_from_anchor") or not new.get("promoted_at"):
        return "晋升标记 promoted_from_anchor / promoted_at 缺失"
    desc = new.get("desc")
    if desc is not None:
        if not isinstance(desc, str) or not desc.strip():
            return "desc 存在但为空"
        if desc.startswith(str(anchor)):
            return f"desc {desc!r} 直显 qt_code(兜底形状),不得写盘"
    return None


def _backup_overrides(now_compact: str) -> None:
    """execute 写前把 anchor_overrides.json 复制一份带时间戳备份。"""
    ov = anchor_overrides.overrides_file()
    if not (ov.exists() and ov.stat().st_size > 0):
        return
    bak = DATA_DIR / f"anchor_overrides.json.promote-bak-{now_compact}"
    try:
        bak.write_bytes(ov.read_bytes())
        logger.info("已备份 anchor_overrides.json → %s", bak.name)
    except OSError as e:
        logger.warning("备份 anchor_overrides.json 失败: %s", e)


def _run_promote(args) -> int:
    """dry-run / execute 主流程。返回 0。"""
    cache = load_cache()
    all_names = peek_all_shadow_candidate_names()
    funds = _held_funds_union()
    overrides = anchor_overrides.load_overrides()
    problems = _preflight(funds, cache, overrides)
    if problems:
        for p in problems:
            logger.error("★ preflight 阻断:%s", p)
        return 2
    decisions = _evaluate_all(funds, overrides, cache, all_names, margin=args.margin, min_samples=args.min_samples)
    eligible = [d for d in decisions if d["eligible"]]
    _log_decisions(decisions, eligible)

    armed = promotion_enabled()
    do_write = args.execute and armed
    if args.execute and not armed:
        logger.warning("--execute 未武装:环境 FC_AUTO_PROMOTE_ANCHORS≠1,本次按 dry-run 处理(不改 anchor_overrides)")
    mode = "EXECUTE(真写)" if do_write else "DRY-RUN(不写盘)"
    now = _now_iso()

    if not eligible:
        logger.info("模式=%s | 无基金达晋升门槛,无操作", mode)
        return 0

    if not do_write:
        if getattr(args, "no_audit", False):
            logger.info("模式=%s | %d 只达门槛;--no-audit:只看日志,未追加审计文件", mode, len(eligible))
            return 0
        # dry-run:只写审计(phase=dryrun,executed=false),留「若开启会晋升哪几只」证据
        for d in eligible:
            current = overrides.get(d["code"])
            from_strategy = copy.deepcopy(current) if anchor_overrides.is_explicit_override(current) else None
            _append_audit(_audit_record(d, executed=False, phase="dryrun", now=now, from_strategy=from_strategy,
                                        margin=args.margin, min_samples=args.min_samples))
        logger.info("模式=%s | %d 只达门槛已记审计(未改锚);武装后加 --execute 真执行", mode, len(eligible))
        return 0

    # execute:pending→save→committed 两阶段事务(解决双向不一致):
    #   phase1 pending(strict,改盘前):写不进 pending 就别碰 overrides —— 保证盘改 ⟹ 至少有 pending 痕迹。
    #   phase2 update_overrides 单次原子批量落盘(anchor_overrides.json 本身即 commit record)。
    #   phase3 committed(update_overrides 成功后逐只追加):rollback **只认 committed**。
    #          update_overrides 失败 / 未到 phase3 → 无 committed,
    #          pending 孤立、rollback 不认(盘实际也没改);phase3 个别失败 → loud ERROR + overrides 里的
    #          promoted_from_anchor 仍可人工回滚,不静默丢。
    # 锁外 eligibility 只是**预览**;进锁后基于最新 funds + cache + 候选名**重跑 _evaluate_all 复评**,只写
    # 「预览 ∩ 复评」都达标的(用复评后的最新 decision)。杜绝窗口期里用户/接口手动改 strategy.anchor、改成
    # manual、或 monitor 迁锚清表后,仍拿锁外旧 decision 覆盖最新配置(TOCTOU,codex 三轮)。
    preview_codes = {d["code"] for d in eligible}
    promoted = 0
    # v1.9.0:写目标 = 全局 anchor_overrides(单文件原子批量写 update_overrides)。
    # 复评窗口(TOCTOU):写前基于最新持仓并集 + overrides + cache + 候选名重跑评估,
    # 只写「预览 ∩ 复评」都达标者 —— 语义与旧 FUNDS_LOCK 内复评一致(overrides 写方
    # 只有 admin API / 运维脚本,极低频,残余竞争窗口可忽略)。
    funds = _held_funds_union()
    fresh_overrides = anchor_overrides.load_overrides()
    fresh = _evaluate_all(funds, fresh_overrides, load_cache(), peek_all_shadow_candidate_names(),
                          margin=args.margin, min_samples=args.min_samples)
    fresh_elig = {d["code"]: d for d in fresh if d["eligible"]}
    for code in sorted(preview_codes - set(fresh_elig)):
        logger.warning("  ! %s 复评不再达标(窗口期 overrides/cache 已变?),跳过", code)
    by_code = {str(f.get("code")): f for f in funds}
    txn = []  # [(d, old_override)] —— 只取预览与复评都达标者,decision 取复评后最新值
    for code in sorted(preview_codes & set(fresh_elig)):
        if by_code.get(code) is None:
            logger.warning("  ! %s 评估后已不在任何用户持仓,跳过", code)
            continue
        current = fresh_overrides.get(code)
        old = copy.deepcopy(current) if anchor_overrides.is_explicit_override(current) else None
        txn.append((fresh_elig[code], old))
    if txn:
        # T60:先把整批 entry 生成并逐只校验,任一不合格整批不写(也不写 pending 审计)
        staged = {d["code"]: _build_promoted_strategy(old, d, now) for d, old in txn}
        invalid = [(d["code"], why) for d, _old in txn
                   if (why := _validate_promoted_entry(d["code"], d, staged[d["code"]]))]
        if invalid:
            for code, why in invalid:
                logger.error("★ 生成锚校验失败 %s:%s", code, why)
            logger.error("★ 本批 %d 只中 %d 只校验失败,整批不写盘", len(txn), len(invalid))
            return 2
        kw = {"now": now, "margin": args.margin, "min_samples": args.min_samples}
        # phase1 pending(strict):任一条抛 → 未落盘,anchor_overrides 不变
        for d, old in txn:
            _append_audit(_audit_record(d, executed=False, phase="pending", from_strategy=old, **kw), strict=True)
        # phase2 原子批量落盘(update_overrides 单次写,要么全上要么全不上)
        _backup_overrides(_compact_ts(now))
        anchor_overrides.update_overrides(staged)
        # phase3 committed(写成功后):个别审计写失败不回滚已落盘的 overrides,loud ERROR 留依据
        for d, old in txn:
            try:
                _append_audit(_audit_record(d, executed=True, phase="committed", from_strategy=old, **kw),
                              strict=True)
            except OSError as e:
                logger.error("★ %s 已改盘但 committed 审计写入失败: %s —— 该晋升 rollback 暂不可见,"
                             "需人工核对 anchor_overrides.json(promoted_from_anchor=%s)", d["code"], e, d["from_anchor"])
            logger.info("  ✓ 晋升 %s %s  %s → %s", d["code"], d["name"][:16], d["from_anchor"], d["to_anchor"])
            promoted += 1
    logger.info("模式=%s | 已晋升 %d 只(下一轮 monitor 自动清旧误差表 + forward 重攒)", mode, promoted)
    return 0


def _run_rollback(code: str) -> int:
    """回滚某基金到最近一次晋升前的 strategy 快照。返回 0(无记录也 0,幂等)。"""
    code = str(code)
    # 只认 committed 晋升(phase=committed)+ 已有回滚记录;pending/dryrun 不算数(那些 overrides 实际没改)。
    recs = [r for r in _load_audit() if r.get("code") == code and (
        (r.get("reason") == "shadow_win" and r.get("phase") == "committed") or r.get("reason") == "rollback")]
    if not recs:
        logger.warning("基金 %s 无 committed 晋升记录,无可回滚", code)
        return 0
    last = recs[-1]
    if last.get("reason") == "rollback":
        logger.info("基金 %s 最近一次操作已是回滚,无需再回滚", code)
        return 0
    target_strategy = last.get("from_strategy")  # 晋升前快照(可能为 None = 当时无显式 override)
    now = _now_iso()
    current_strategy = copy.deepcopy(anchor_overrides.get_override(code))
    _backup_overrides(_compact_ts(now))
    if target_strategy is None:
        anchor_overrides.clear_override(code)  # 晋升前无显式 override → 回到自动解析
    else:
        anchor_overrides.set_override(code, target_strategy)
    # 原子恢复 = commit;rollback 审计是历史日志,丢了下次重恢复自愈(幂等)
    _append_audit({
        "ts": now, "reason": "rollback", "executed": True,
        "code": code, "name": last.get("name", ""),
        "from_anchor": last.get("to_anchor"), "to_anchor": last.get("from_anchor"),
        "rolled_back_promotion_at": last.get("ts"),
        "from_strategy": current_strategy, "restored_strategy": target_strategy,
    })  # best-effort:恢复已落盘,审计仅留痕;失败 → 下次 rollback 见 committed 仍在 → 幂等重恢复
    logger.info("✓ 已回滚 %s:%s → %s(下一轮 monitor 自动重同步 cache)",
                code, last.get("to_anchor"), last.get("from_anchor"))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="影子锚自动晋升(dry-run 默认 / execute 需 FC_AUTO_PROMOTE_ANCHORS=1 武装 / rollback)。",
    )
    parser.add_argument("--execute", action="store_true",
                        help="真写 anchor_overrides.json(还需环境 FC_AUTO_PROMOTE_ANCHORS=1;否则降级 dry-run)")
    parser.add_argument("--rollback", metavar="CODE", default=None,
                        help="回滚指定基金到最近一次晋升前的锚(不受武装闸限制)")
    parser.add_argument("--margin", type=float, default=_PROMOTE_MARGIN_PP,
                        help=f"候选 MAE 须比基线低 ≥ 此值 pp 才晋升(默认 {_PROMOTE_MARGIN_PP})")
    parser.add_argument("--min-samples", type=int, default=_PROMOTE_MIN_SAMPLES,
                        help=f"候选 + 基线各需近窗实测样本数(默认 {_PROMOTE_MIN_SAMPLES})")
    parser.add_argument("--no-audit", action="store_true",
                        help="dry-run 不追加 anchor_promotion_audit.jsonl(只看日志);不可与 --execute / --rollback 同用")
    args = parser.parse_args()
    if args.no_audit and (args.execute or args.rollback is not None):
        parser.error("--no-audit 只用于 dry-run;--execute 必须写两阶段审计,--rollback 需留回滚记录")
    # 「是否提供」用 is not None:空串回滚码按真值判会静默改跑晋升(v1.12.25 Review P1 同类)
    if args.rollback is not None and not args.rollback.strip():
        parser.error("--rollback 需要非空基金代码")

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ensure_multi_user_layout()  # v1.9.0:冷环境自愈到多用户布局(幂等)
    try:
        if args.rollback is not None:
            return _run_rollback(args.rollback)
        return _run_promote(args)
    except Exception as e:  # noqa: BLE001 — 运维脚本兜底,异常给线索不裸崩
        logger.error("执行失败: %s", e, exc_info=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
