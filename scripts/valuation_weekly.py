#!/usr/bin/env python3
"""统一估值系统的每周报告(v1.15.2,分支三;合同见 docs/VALUATION_BRANCH3.md 第 7 节)。

每周第一个 A 股交易日、冠军管理那一批之后跑一次,把这一周要人看的东西汇成一份 JSON:

- 冠军管理:正式与影子两条记录各做到哪一批、上一批换了谁、现在各候选当冠军的基金数;
- 类型复核:正式分类各结果的只数、还没分类的只数、与上一份报告相比类型变了的基金;
- 建议(只出建议,不自动改):冠军的算法类别与最新分类不一致的基金;分成跟踪型 / 组合型但锚是兜底来的基金;
- 漂移检测:当前冠军的误差最近明显变大、且排除了全市场与波动放大两种解释的基金;
- 区间反馈:按算法类别的区间覆盖率、平均宽度、缺样率;
- 第二来源:对不上、被遮掉的因子与日子;
- 参数快照:各记账台实例当前快照的代次与新旧(太旧的,页面上的候选会自动回到现行算法);
- 展示开关:现在打开着的基金。

    scripts/valuation_weekly.py run [--execute] [--force]
    scripts/valuation_weekly.py show            # 打印最近一份报告的摘要

缺省试运行(只打印摘要,不写文件);``--execute`` 把完整报告写进 ``data/valuation_reports/weekly-<日期>.json``
(只留最近 26 份)。不是本周第一个交易日时直接退出,``--force`` 可以随时跑。只读各处的文件,不联网,不改任何状态。

退出码:0 正常;2 输入不可用;3 记录不一致(与冠军管理相同);4 候选记账台的任务正在运行。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import candidate_lab as base  # noqa: E402
import valuation_champion as vc  # noqa: E402
from core.valuation import market_facts  # noqa: E402
from core import trading_calendar  # noqa: E402
from core.candidate_lab import contract, second_source, universe  # noqa: E402
from core.candidate_lab.chainlog import ChainError, format_ts, parse_ts  # noqa: E402
from core.candidate_lab.store import JobBusy, StoreError  # noqa: E402
from core.config import save_json_file  # noqa: E402
from core.candidate_lab import factors as lab_factors  # noqa: E402
from core.valuation import (  # noqa: E402
    advice, champion, champion_model, display_switch, drift, profile, profile_store, registry,
)
from core.valuation.constants import (  # noqa: E402
    _DISPLAY_POLICY_VERSION, _normalise_display_policy_version,
)

EXIT_OK = 0
REPORT_SCHEMA = 1
KEEP_REPORTS = 26
_BEIJING = timezone(timedelta(hours=8))


def _emit(summary: dict) -> None:
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def _reports_dir(data_dir: Path) -> Path:
    return data_dir / "valuation_reports"


def _previous_report(data_dir: Path):
    files = sorted(_reports_dir(data_dir).glob("weekly-*.json")) if _reports_dir(data_dir).is_dir() else []
    for path in reversed(files):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(report, dict) and report.get("schema") == REPORT_SCHEMA:
            return report
    return None


def _champion_section(data_dir: Path) -> dict:
    out = {}
    for track in sorted(vc.STATE_NAME):
        try:
            status = vc._track_status(data_dir, track)
        except (ChainError, vc.Inconsistent) as exc:
            # 变更记录不一致(链断了、另存的链头还在而记录没了):照实写进报告,不让整份报告出不来
            out[track] = {"status": "inconsistent", "detail": str(exc)[:120], "batches": 0, "champions": {},
                          "state_matches": False, "last_batch": None}
            continue
        last = None
        log = vc._track_log(data_dir, track)
        if log.directory.is_dir():
            batches = vc._batches(log)
            if batches:
                body = batches[-1]
                last = {"as_of": body["as_of"], "tests": len(body["tests"]),
                        "decisions": [{key: item[key] for key in ("code", "action", "from", "to")}
                                      for item in body["decisions"]]}
        out[track] = {**status, "last_batch": last}
    return out


def _profile_section(data_dir: Path, names: dict, previous) -> tuple[dict, dict, dict, set[str]]:
    """→ ``(报告里的一段, {代码: 判定结果}, {代码: 事实}, 海外跟踪型名单)``。分类文件读不懂时照实写明,后三项按空处理。"""
    path = data_dir / "valuation_profile.json"
    try:
        payload = profile_store.read_payload(path)
    except profile_store.ProfileFormatError as exc:
        return {"status": "unreadable", "detail": str(exc)[:120]}, {}, {}, set()
    overseas_tracking = set()
    decisions, counts, reasons, outdated, facts = {}, {}, {}, 0, {}
    dims = {"currency": {}, "disclosure_lag": {}, "fx_hedged": 0, "build_up": 0}
    for code, row in payload["funds"].items():
        if code not in names:
            continue
        result = row["result"]
        if profile.is_overseas_tracking(result):
            overseas_tracking.add(code)
        decision = result["decision"]
        decisions[code] = decision
        facts[code] = row["facts"]
        found = result.get("dims") if isinstance(result.get("dims"), dict) else {}
        for key in ("currency", "disclosure_lag"):
            value = found.get(key) if isinstance(found.get(key), str) else profile.UNKNOWN
            dims[key][value] = dims[key].get(value, 0) + 1
        dims["fx_hedged"] += found.get("fx_hedged") is True
        dims["build_up"] += found.get("build_up") is True
        counts[decision] = counts.get(decision, 0) + 1
        outdated += result.get("rules") != profile.RULES_VERSION
        if decision == profile.DECISION_PENDING:
            for reason in result.get("reasons") or ["unspecified"]:
                reasons[reason] = reasons.get(reason, 0) + 1
    before = (previous or {}).get("profile_decisions") or {}
    changed = [{"code": code, "from": before[code], "to": decision}
               for code, decision in sorted(decisions.items()) if code in before and before[code] != decision]
    section = {"status": "ok" if path.exists() else "missing", "updated_at": payload["updated_at"],
               "decisions": dict(sorted(counts.items())), "unprofiled": len(names) - len(decisions),
               "outdated_rules": outdated, "pending_reasons": dict(sorted(reasons.items())), "changed": changed,
               "dimensions": {key: dict(sorted(value.items())) if isinstance(value, dict) else value
                              for key, value in dims.items()}}
    return section, decisions, facts, overseas_tracking


def _family_of(lab: str, name: str) -> str:
    spec = registry.lab_candidate(lab, name) if name else None
    return spec.family if spec is not None else ""


def _share_groups(data_dir: Path, names: dict) -> dict:
    """同一组合的各份额(只留在册的基金);分类文件读不懂就是空。"""
    try:
        groups = profile_store.share_groups(data_dir / "valuation_profile.json")
    except profile_store.ProfileFormatError:
        return {}
    kept = {key: [code for code in codes if code in names] for key, codes in groups.items()}
    return {key: codes for key, codes in kept.items() if len(codes) > 1}


def _holdings_section(facts: dict, today) -> dict:
    """披露持仓:多少只基金有、最近一周发现换了一版的是哪些(持仓指纹变了)。"""
    floor = (today - timedelta(days=7)).isoformat()
    have, changed = 0, []
    for code, fund in sorted(facts.items()):
        holdings = fund.get("holdings") if isinstance(fund, dict) else None
        if not isinstance(holdings, dict):
            continue
        have += 1
        day = holdings.get("changed_on")
        if isinstance(day, str) and day >= floor:
            changed.append({"code": code, "report_date": holdings.get("date"), "changed_on": day})
    return {"funds_with_holdings": have, "changed_this_week": changed}


def _lab_pools(lab: str, spec) -> tuple:
    """这个候选用的因子池、以及同一实例的核心池(只对扩展池候选给,用来看「扩展池独有的因子」)。"""
    if not spec.pool:
        return (), None
    if lab == "cn":
        return lab_factors.pool(spec.pool), (lab_factors.pool("core") if spec.pool == "ext" else None)
    from core.candidate_lab import overseas
    pools = overseas.POOLS
    return pools[f"{lab}_{spec.pool}"], (pools[f"{lab}_core"] if spec.pool == "ext" else None)


def _factor_suggestions(data_dir: Path) -> list[dict]:
    """因子增删的建议:看各实例当前参数快照里,每个带权重的候选实际用到了池子里的哪些因子。"""
    out = []
    for lab in registry.LAB_NAMES:
        store = vc._lab_store(data_dir, lab)
        if not store.root.is_dir():
            continue
        try:
            snapshot, _note = store.load_snapshot()
        except StoreError:
            continue
        funds = snapshot.get("funds") if isinstance(snapshot, dict) else None
        if not isinstance(funds, dict):
            continue
        if lab == "cn":
            specs = contract.CANDIDATES
        else:
            from core.candidate_lab import overseas
            specs = overseas.CANDIDATES
        for spec in specs:
            pool, core_pool = _lab_pools(lab, spec)
            if not pool:
                continue
            leg = contract.FI_LEG_WEIGHT if spec.family == "fixed_income" else contract.COMBO_LEG_WEIGHT
            count, usage = advice.factor_usage(funds, spec.name, leg)
            out.extend(advice.factor_review(lab, spec.name, pool, count, usage, core_pool=core_pool))
    return out


def _nav_day_suggestions(data_dir: Path, samples_by_lab: dict) -> list[dict]:
    """净值日模式复核的建议:只看海外两个实例(境内基金的净值日就是当天)。"""
    out = []
    for lab in ("hk", "us"):
        samples = samples_by_lab.get(lab) or {}
        if not samples:
            continue
        store = vc._lab_store(data_dir, lab)
        try:
            nav_history = store.load_nav_history()
        except StoreError:
            continue
        for code, rows in sorted(samples.items()):
            names = sorted({name for row in rows for name in row.errors})
            name = next((item for item in ("lab_ov_track_unit", *names) if item in names), None)
            if name is None:
                continue
            picked = [(row.day, row.errors[name], row.official) for row in rows if name in row.errors]
            found = advice.nav_day_shift(picked, nav_history.get(code) or {})
            if found is not None:
                out.append({"code": code, "kind": "nav_day_mode_review", "lab": lab, "candidate": name, **found})
    return out


def _suggestions(data_dir: Path, funds_state: dict, decisions: dict, facts: dict, cache: dict, switches: dict,
                 groups: dict, samples_by_lab: dict, *, overseas_tracking=frozenset()) -> list[dict]:
    """全部建议(方案 8.5:结构级的调整只出建议)。各条的判据见 ``core/valuation/advice.py``。"""
    # 未核实登记的互认份额没有参与分类，不能据此推断开关与分类不符。实际开关仍在单独一栏列全。
    switches = {code: row for code, row in switches.items() if universe.mutual_ready(code, cache.get(code))}
    return [
        *advice.champion_family(funds_state, decisions, _family_of, profile.CANDIDATE_FAMILIES,
                                overseas_tracking=overseas_tracking),
        *advice.anchor_review(decisions, facts, cache, (profile.DECISION_TRACKING, profile.DECISION_COMBINATION)),
        *advice.switch_review(decisions, switches, none_decision=profile.DECISION_NONE,
                              constant_decision=profile.DECISION_CONSTANT, none_mode=display_switch.MODE_NONE,
                              pin_mode=display_switch.MODE_PIN, constant_candidate="lab_constant"),
        *advice.share_class_review(groups, decisions, funds_state),
        *_nav_day_suggestions(data_dir, samples_by_lab),
        *_factor_suggestions(data_dir),
    ]


def _drift_section(samples_by_lab: dict, funds_state: dict, decisions: dict, portfolio: dict) -> list[dict]:
    series, groups = {}, {}
    for lab, samples in samples_by_lab.items():
        for code, rows in samples.items():
            name = (funds_state.get(code) or {}).get("champion", champion.BASELINE)
            picked = [(row.day, champion._error(row, name), row.official) for row in rows
                      if champion._error(row, name) is not None]
            if picked:
                series[code] = picked
                groups[code] = f"{lab}:{decisions.get(code) or 'unclassified'}:{name or 'current'}"
    return drift.detect(series, groups, portfolio_of=portfolio)


def _row_class(row) -> str | None:
    """区间统计里这一行算哪一类:候选接管的行(成组成立、身份里是当前全局版本)按候选的算法类别;
    现行算法的行只收当前全局版本;身份无效、说不清是谁的(Review 第二轮 P2-6)一律不计。"""
    if champion_model.claims_takeover(row):
        if not champion_model.current_takeover(row, _DISPLAY_POLICY_VERSION):
            return None
        model = row["display_model"]
        return _family_of(model["lab"], model["candidate"]) or None
    if _normalise_display_policy_version(row, has_display=True) != _DISPLAY_POLICY_VERSION:
        return None
    return drift.CLASS_CURRENT


def _snapshots_section(data_dir: Path, today) -> dict:
    out = {}
    try:
        floor = universe.trading_days_before(today + timedelta(days=1), contract.SNAPSHOT_MAX_AGE_TRADING_DAYS)[-1]
    except NotImplementedError:
        floor = ""
    for lab in registry.LAB_NAMES:
        store = vc._lab_store(data_dir, lab)
        if not store.root.is_dir():
            continue
        try:
            snapshot, note = store.load_snapshot()
        except StoreError as exc:
            out[lab] = {"note": f"unreadable:{exc}"[:120]}
            continue
        if snapshot is None:
            out[lab] = {"note": note}
            continue
        created = parse_ts(snapshot["created_at"]).astimezone(_BEIJING).date().isoformat()
        out[lab] = {"generation": snapshot["generation"], "created_on": created, "train_cutoff": snapshot["train_cutoff"],
                    "funds": len(snapshot.get("funds") or {}), "note": note,
                    "stale_for_display": bool(floor and created < floor)}
    return out


def _second_source_section(data_dir: Path) -> dict:
    """三个实例各自的第二来源核对状态(Review 第二轮 P2-8):没打开的、读不懂的照实写,不把「境内没打开」当成全部没打开。"""
    out = {}
    for lab in registry.LAB_NAMES:
        store = vc._lab_store(data_dir, lab)
        if not store.second_source_path.exists():
            out[lab] = {"status": "not_enabled"}
            continue
        try:
            state = store.load_second_source()
        except StoreError as exc:
            out[lab] = {"status": "unreadable", "detail": str(exc)[:120]}
            continue
        out[lab] = {"status": "ok", "source": state.get("source") or second_source.SOURCE_NAME,
                    "checked_codes": len(state["checked"]),
                    "excluded": {code: sorted(days) for code, days in sorted(state["excluded"].items())}}
    return out


def build_report(data_dir: Path, now: datetime) -> dict:
    today = now.astimezone(_BEIJING).date()
    cache = vc._evaluation_cache(data_dir)
    notes = []
    if cache is None:
        notes.append("估值缓存缺失，周报未统计估值区间、未复核参照，无法核对登记的互认份额未纳入。")
        cache = {}
    names = {code: name for code, name in universe.fund_names(data_dir).items()
             if universe.mutual_ready(code, cache.get(code))}
    previous = _previous_report(data_dir)
    profile_section, decisions, facts, overseas_tracking = _profile_section(data_dir, names, previous)
    champions = _champion_section(data_dir)
    live_log = vc._track_log(data_dir, "live")
    try:
        funds_state = champion.replay(vc._batches(live_log)) if live_log.directory.is_dir() else {}
    except ChainError:
        funds_state = {}                                    # 记录读不通:上面冠军那一段已经照实写了
    # 互认登记无法核对时，不能把被排除的样本误报为「正式分类与冠军不符」。
    funds_state = {code: row for code, row in funds_state.items() if universe.mutual_ready(code, cache.get(code))}
    groups = _share_groups(data_dir, names)
    # 同一组合的各份额:{代码: 组里代码最小的那只};漂移同行与区间样本按组合去重(Review 第二轮 P2-7)
    portfolio = {code: codes[0] for codes in groups.values() for code in codes}
    midnight = datetime.combine(today + timedelta(days=1), time(0, 0), tzinfo=_BEIJING)
    samples_by_lab, labs = vc._load_samples(data_dir, format_ts(midnight), None, cache=cache)
    histories = {code: entry.get("error_history") for code, entry in cache.items()
                 if isinstance(entry, dict) and universe.mutual_ready(code, entry)}
    try:
        switches = display_switch.read_payload(data_dir / "valuation_display_switch.json")["codes"]
        active = {code: raw for code, raw in sorted(switches.items()) if raw["mode"] != display_switch.MODE_OFF}
        switch_section = {"status": "ok", "active": active}
    except display_switch.SwitchFormatError as exc:
        switches = {}
        switch_section = {"status": "unreadable", "detail": str(exc)[:120], "active": {}}
    return {
        "schema": REPORT_SCHEMA, "as_of": today.isoformat(), "generated_at": format_ts(now),
        "funds": len(names), "labs": labs, "champion": champions, "profile": profile_section,
        **({"input_notes": notes} if notes else {}),
        "profile_decisions": decisions,
        "suggestions": _suggestions(data_dir, funds_state, decisions, facts, cache, switches, groups,
                                    samples_by_lab, overseas_tracking=overseas_tracking),
        # 同一组合的各份额(正式产品关系):统计时一个组合只算一次
        "share_classes": {"groups": len(groups), "funds": sum(len(codes) for codes in groups.values()),
                          "portfolios": len(names) - sum(len(codes) - 1 for codes in groups.values())},
        "holdings": _holdings_section(facts, today),
        "drift": _drift_section(samples_by_lab, funds_state, decisions, portfolio),
        "interval": drift.interval_stats(histories, _row_class, portfolio_of=portfolio),
        "second_source": _second_source_section(data_dir),
        "snapshots": _snapshots_section(data_dir, today),
        "display_switch": switch_section,
    }


def _digest(report: dict) -> dict:
    """打印用的摘要(完整内容在文件里)。"""
    return {
        "as_of": report["as_of"], "funds": report["funds"],
        **({"input_notes": report["input_notes"]} if report.get("input_notes") else {}),
        "champions": {track: info["champions"] for track, info in report["champion"].items()},
        "last_decisions": {track: len((info["last_batch"] or {}).get("decisions") or [])
                           for track, info in report["champion"].items()},
        "profile": {key: report["profile"].get(key) for key in ("status", "decisions", "unprofiled")},
        "type_changes": len(report["profile"].get("changed") or []),
        "suggestions": len(report["suggestions"]),
        "suggestion_kinds": {kind: sum(1 for item in report["suggestions"] if item["kind"] == kind)
                             for kind in sorted({item["kind"] for item in report["suggestions"]})},
        "share_class_groups": report["share_classes"]["groups"],
        "holdings_changed": len(report["holdings"]["changed_this_week"]),
        "drift": {verdict: sum(1 for item in report["drift"] if item["verdict"] == verdict)
                  for verdict in (drift.VERDICT_FUND, drift.VERDICT_MARKET, drift.VERDICT_VOLATILITY)},
        "interval": {name: {"coverage": row["coverage"], "missing_rate": row["missing_rate"]}
                     for name, row in report["interval"].items()},
        "second_source_excluded": sum(len(days) for lab in report["second_source"].values()
                                      for days in (lab.get("excluded") or {}).values()),
        "stale_snapshots": sorted(lab for lab, row in report["snapshots"].items() if row.get("stale_for_display")),
        "active_switches": len(report["display_switch"]["active"]),
    }


def cmd_run(args, *, clock=lambda: datetime.now(timezone.utc)) -> int:
    now = clock()
    today = now.astimezone(_BEIJING).date()
    summary = {"command": "run", "execute": bool(args.execute), "as_of": today.isoformat()}
    if not args.force:
        try:
            first = champion.first_trading_day_of_week(today, trading_calendar.is_trading_day)
        except NotImplementedError as exc:
            raise vc.InputError(f"交易日历没有覆盖 {today.isoformat()} 这一周") from exc
        if first != today:
            _emit({**summary, "result": "not_report_day", "report_day": first.isoformat() if first else None})
            return EXIT_OK
    report = build_report(args.data_dir, now)
    summary.update(_digest(report))
    if not args.execute:
        _emit({**summary, "result": "dry_run"})
        return EXIT_OK
    folder = _reports_dir(args.data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"weekly-{today.isoformat()}.json"
    save_json_file(path, report, mode=0o600)
    for old in sorted(folder.glob("weekly-*.json"))[:-KEEP_REPORTS]:
        old.unlink()
    _emit({**summary, "result": "written", "file": str(path.relative_to(args.data_dir))})
    return EXIT_OK


def cmd_show(args) -> int:
    report = _previous_report(args.data_dir)
    if report is None:
        _emit({"command": "show", "result": "no_report"})
        return EXIT_OK
    _emit({"command": "show", "result": "ok", **_digest(report)})
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="生成本周报告")
    run.add_argument("--execute", action="store_true", help="写报告文件;缺省只打印摘要")
    run.add_argument("--force", action="store_true", help="不是本周第一个交易日也跑")
    sub.add_parser("show", help="打印最近一份报告的摘要")
    args = parser.parse_args(argv)
    try:
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            return cmd_run(args) if args.command == "run" else cmd_show(args)
    except (vc.InputError, base.InputError) as exc:
        print(f"valuation_weekly: 输入不可用: {exc}", file=sys.stderr)
        return vc.EXIT_INPUT
    except (ChainError, vc.Inconsistent, StoreError) as exc:
        print(f"valuation_weekly: 记录不一致: {exc}", file=sys.stderr)
        return vc.EXIT_INCONSISTENT
    except JobBusy as exc:
        print(f"valuation_weekly: {exc}", file=sys.stderr)
        return vc.EXIT_BUSY


if __name__ == "__main__":
    raise SystemExit(main())
