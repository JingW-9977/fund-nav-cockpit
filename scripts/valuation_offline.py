#!/usr/bin/env python3
"""统一估值系统的离线验证(v1.15.2,分支三;合同见 docs/VALUATION_BRANCH3.md 第 8 节)。

只读所选候选记账台实例的训练历史(净值与因子),在本进程里重放,不联网、不写数据目录;要留结果用 ``--out`` 指定文件。
全部是事后重放,不是前向样本——见 ``core/valuation/offline.py`` 文首的说明。``--lab`` 选实例:``cn``(缺省)/ ``hk`` / ``us``。

    scripts/valuation_offline.py replay [--days 120] [--retrain-every 1] [--out panel.json]
    scripts/valuation_offline.py trial --kind equal_skill|clearly_worse [--replications N] [--panel panel.json]
                                       [--out trial.json]
    scripts/valuation_offline.py sealed [--panel panel.json]

- ``replay``:整套重放。对最近 ``--days`` 个净值日逐日「只用之前的历史训练 → 预测当天」,打印各候选与代理对照的
  平均绝对误差;``--out`` 把逐日的预测存下来,给后两个命令复用(重放一次要几分钟)。
- ``trial``:评价协议里的两个误报率试验,全部候选联合跑正式流程。同等准确缺省重复 200 次(协议定的),验收线是
  「没有优势的挑战者过关(晋升 + 回退)的检验占全部检验的比例」平均不超过 5%;明显更差把预测错后 1～5 个交易日
  各跑一遍,验收线 1%。分块与错后都按 A 股交易日历数。试验不过以 1 退出;``--out`` 另存逐次重复的计数。
- ``sealed``:封存验证,只统计候选定义冻结(2026-11-12)之后的日子。

第一次切换页面估值之前,两个误报率试验必须跑过。之后如果改了评价协议,前向验收从改动那天重新算。

退出码:0 正常;1 误报率试验没过验收线;2 输入不可用(没有训练历史、重放不出样本)。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import candidate_lab as base  # noqa: E402
from core.valuation import market_facts  # noqa: E402
from core import trading_calendar  # noqa: E402
from core.candidate_lab import contract, second_source, universe  # noqa: E402
from core.candidate_lab.store import LabStore, StoreError  # noqa: E402
from core.valuation import offline  # noqa: E402

EXIT_OK, EXIT_FAILED, EXIT_INPUT = 0, 1, 2
LABS = ("cn", "hk", "us")
PANEL_SCHEMA = 1


def _emit(summary: dict) -> None:
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def target_days(nav_history: dict, count: int) -> list[str]:
    """重放哪些净值日:净值历史里出现过的日子,去掉最早的训练窗口(前面要留够最少训练行数),取最近 ``count`` 个。"""
    days = sorted({day for rows in nav_history.values() for day in rows})
    usable = days[contract.TRAIN_MIN_ROWS:]
    return usable[-count:] if count > 0 else usable


def _lab_inputs(data_dir: Path, lab: str):
    """一个实例的参评基金与训练历史 → ``(profiles, 净值历史所在的 LabStore)``。"""
    cache = base._load_cache(data_dir)
    if lab == "cn":
        return base._load_profiles(data_dir, cache), LabStore(data_dir)
    import candidate_lab_ov as ovs
    spec = ovs.ov.LABS[lab]
    return ovs._load_profiles(spec, data_dir, cache), LabStore(data_dir, spec.store_name)


def build_panel(data_dir: Path, *, days: int, retrain_every: int, lab: str = "cn") -> dict:
    profiles, store = _lab_inputs(data_dir, lab)
    if not store.nav_history_path.exists() or not store.factor_history_path.exists():
        raise base.InputError(f"记账台实例 {lab} 还没有训练历史(先做历史回填)")
    nav_history, factor_history = store.load_nav_history(), store.load_factor_history()
    if base._second_source_on():
        factor_history = second_source.masked(factor_history, store.load_second_source())
    picked = target_days({code: universe.training_nav(profiles[code], rows)
                          for code, rows in nav_history.items() if code in profiles}, days)
    if not picked:
        raise base.InputError("净值历史太短,重放不出任何一天")
    result = offline.walk_forward(profiles, nav_history, factor_history, days=picked, retrain_every=retrain_every,
                                  lab=lab)
    if not result["panel"]:
        raise base.InputError("重放没有得到任何样本")
    return {"schema": PANEL_SCHEMA, "lab": lab, "first_day": picked[0], "last_day": picked[-1],
            "retrain_every": retrain_every, "retrained": result["retrained"], "panel": result["panel"]}


def _panel(args) -> dict:
    if args.panel:
        try:
            payload = json.loads(Path(args.panel).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise base.InputError(f"重放文件读不出: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("schema") != PANEL_SCHEMA \
                or payload.get("lab") != args.lab or not isinstance(payload.get("panel"), dict):
            raise base.InputError("重放文件结构不对(或者不是这个实例的)")
        return payload
    return build_panel(args.data_dir, days=args.days, retrain_every=args.retrain_every, lab=args.lab)


def _head(payload: dict) -> dict:
    panel = payload["panel"]
    return {"lab": payload["lab"], "first_day": payload["first_day"], "last_day": payload["last_day"],
            "retrain_every": payload["retrain_every"], "funds": len(panel),
            "rows": sum(len(rows) for rows in panel.values()), "kind_of_evidence": "replay_not_forward"}


def _portfolio_of(data_dir: Path) -> dict:
    """正式分类里的份额关系 → ``{代码: 所属组合的代表代码}``;分类文件不存在、读不懂就是空(不去重)。"""
    from core.valuation import profile_store
    path = Path(data_dir) / "valuation_profile.json"
    if not path.exists():
        return {}
    try:
        return profile_store.portfolio_of(path)
    except profile_store.ProfileFormatError:
        return {}


def cmd_replay(args) -> int:
    payload = build_panel(args.data_dir, days=args.days, retrain_every=args.retrain_every, lab=args.lab)
    if args.out:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    portfolio = _portfolio_of(args.data_dir)
    _emit({"command": "replay", **_head(payload),
           "candidates": offline.summary(payload["panel"], portfolio_of=portfolio),
           "share_classes_merged": sum(1 for code, head in portfolio.items()
                                       if code != head and code in payload["panel"]),
           "out": str(args.out) if args.out else None})
    return EXIT_OK


def cmd_trial(args) -> int:
    payload = _panel(args)
    result = offline.false_promotion_trial(payload["panel"], args.kind, lab=args.lab,
                                           is_trading_day=trading_calendar.is_trading_day,
                                           replications=args.replications)
    detail = result.pop("per_replication")
    if args.out:
        Path(args.out).write_text(json.dumps({**_head(payload), **result, "per_replication": detail},
                                             ensure_ascii=False), encoding="utf-8")
    _emit({"command": "trial", **_head(payload), **result, "out": str(args.out) if args.out else None})
    return EXIT_OK if result["passed"] else EXIT_FAILED


def cmd_sealed(args) -> int:
    payload = _panel(args)
    _emit({"command": "sealed", **_head(payload),
           **offline.sealed_summary(payload["panel"], args.lab, portfolio_of=_portfolio_of(args.data_dir))})
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("replay", "整套重放"), ("trial", "误报率试验"), ("sealed", "封存验证")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--lab", choices=LABS, default="cn", help="记账台实例:境内 / 港股截面 / 美股截面")
        cmd.add_argument("--days", type=int, default=120, help="重放最近多少个净值日")
        cmd.add_argument("--retrain-every", type=int, default=1, help="每隔几个净值日重学一次参数(1 = 每天,与每晚任务一致)")
        if name == "replay":
            cmd.add_argument("--out", type=Path, default=None, help="把逐日预测存到这个文件")
        else:
            cmd.add_argument("--panel", type=Path, default=None, help="复用 replay --out 存下的文件")
        if name == "trial":
            cmd.add_argument("--kind", required=True, choices=(offline.TRIAL_EQUAL, offline.TRIAL_WORSE))
            cmd.add_argument("--replications", type=int, default=None, help="重复次数(缺省按协议)")
            cmd.add_argument("--out", type=Path, default=None, help="把汇总连同逐次重复的计数存到这个文件")
    args = parser.parse_args(argv)
    handler = {"replay": cmd_replay, "trial": cmd_trial, "sealed": cmd_sealed}[args.command]
    try:
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            return handler(args)
    except (base.InputError, StoreError, NotImplementedError) as exc:
        print(f"valuation_offline: 输入不可用: {exc}", file=sys.stderr)
        return EXIT_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
