#!/usr/bin/env python3
"""冠军管理的每周任务(v1.15.2,统一估值系统分支三;合同见 docs/VALUATION_BRANCH3.md 第 5 节)。

每周第一个 A 股交易日跑一批:读各候选记账台实例的记录 → 按冻结的最小评价协议判定每只基金换不换冠军 →
把这一批的全部检验与决定追加进只追加的变更记录 → 发布冠军状态文件。判定逻辑在 ``core/valuation/champion.py``。

三个命令,缺省都是试运行(不写任何文件),加 ``--execute`` 才写:

    scripts/valuation_champion.py run [--execute]     # 每周一批;不是本周第一个交易日直接退出
    scripts/valuation_champion.py verify               # 核对变更记录的校验链,以及状态文件是否等于记录的投影
    scripts/valuation_champion.py status               # 只读汇总

总开关:环境变量 ``FC_VALUATION_CHAMPION``。

- 未设置或其它取值:关。``run`` 什么都不算,以 0 退出。
- ``record``:只记录。照常判定,结果记进「影子」那一条变更记录(``data/valuation_champion/shadow/``)和
  ``shadow_state.json``——主服务不读它们,页面估值不受影响。用来回看「本应换」是否靠谱。
- ``auto``:自动。结果记进正式的变更记录(``data/valuation_champion/live/``)和 ``state.json``;
  展示开关设为「跟随冠军」的基金,页面估值随之切换。

只给正式分类(``data/valuation_profile.json``,见 ``scripts/valuation_profile.py``)分出「跟踪型 / 组合型 / 固收型」的基金
晋升对应类别的候选(海外跟踪型另可晋升扩展组合);分类文件不存在或读不懂、基金还没分出类,一律不晋升(回退检验不受影响)。

两条记录各算各的:从「只记录」改成「自动」,正式那一条从空白开始,不沿用影子那一条的状态。
``FC_VALUATION_CHAMPION_FAMILIES``(可选,逗号分隔的 tracking / combination / fixed_income)限定允许晋升的算法类别,
回退检验不受它限制。

**状态是记录的投影。** 每一批的记录里带着状态有变化的那些基金的新状态,状态文件 = 把历次批次依次并起来。
先追加记录、再发布状态;中途崩溃、重启、重复执行都不出错:同一个评价日只记一批,状态文件与记录对不上时按记录重发。

退出码:0 正常(含「开关关闭」「不是评价日」「这一批已经做过」);2 输入不可用(开关取值、算法类别写错,日历未覆盖);
3 记录或状态不一致,拒绝写入,需要人工处理;4 另一个任务正在运行(含候选记账台的任务)。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.valuation import market_facts  # noqa: E402
from core import trading_calendar  # noqa: E402
from core.candidate_lab import contract  # noqa: E402
from core.candidate_lab.chainlog import ChainError, ChainLog, format_ts  # noqa: E402
from core.candidate_lab.store import JobBusy, LabStore  # noqa: E402
from core.config import save_json_file  # noqa: E402
from core.valuation import champion, champion_state, profile_store, registry  # noqa: E402

EXIT_OK, EXIT_INPUT, EXIT_INCONSISTENT, EXIT_BUSY = 0, 2, 3, 4
SWITCH_ENV = "FC_VALUATION_CHAMPION"
FAMILIES_ENV = "FC_VALUATION_CHAMPION_FAMILIES"
MODE_OFF, MODE_RECORD, MODE_AUTO = "off", "record", "auto"
TRACK_BY_MODE = {MODE_RECORD: "shadow", MODE_AUTO: "live"}
STATE_NAME = {"live": "state.json", "shadow": "shadow_state.json"}
FAMILIES = ("tracking", "combination", "fixed_income")
RECORD_SCHEMA = 1
_BEIJING = timezone(timedelta(hours=8))


class InputError(Exception):
    """输入不可用:本次不写。"""


class Inconsistent(Exception):
    """变更记录或状态文件不一致:拒绝写入。"""


def _emit(summary: dict) -> None:
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _mode() -> str:
    value = os.environ.get(SWITCH_ENV, "")
    return value if value in TRACK_BY_MODE else MODE_OFF


def _families():
    raw = os.environ.get(FAMILIES_ENV, "").strip()
    if not raw:
        return None
    names = {item.strip() for item in raw.split(",") if item.strip()}
    if not names or not names <= set(FAMILIES):
        raise InputError(f"{FAMILIES_ENV} 只能是 {' / '.join(FAMILIES)} 的逗号分隔列表")
    return names


def _root(data_dir: Path) -> Path:
    return data_dir / "valuation_champion"


def _track_log(data_dir: Path, track: str) -> ChainLog:
    return ChainLog(_root(data_dir) / track, mirror=data_dir / f"valuation_champion_{track}_head.json")


def _state_path(data_dir: Path, track: str) -> Path:
    return _root(data_dir) / STATE_NAME[track]


def _lab_store(data_dir: Path, lab: str) -> LabStore:
    if lab == "cn":
        return LabStore(data_dir)
    from core.candidate_lab import overseas
    return LabStore(data_dir, overseas.LABS[lab].store_name)


@contextmanager
def _job_lock(data_dir: Path):
    root = _root(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / ".job.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise JobBusy("另一个冠军管理任务正在运行") from exc
        yield
    finally:
        os.close(fd)


def _batches(log: ChainLog) -> list[dict]:
    return [row["body"] for row in log.iter_records(kinds=("batch",))]


def _projection(batches: list[dict]) -> dict:
    """历次批次 → 状态文件应有的内容。"""
    last = batches[-1] if batches else None
    payload = {
        "schema": champion_state.SCHEMA,
        "seq": len(batches),
        "updated_at": last["recorded_at"] if last else "",
        "as_of": last["as_of"] if last else "",
        "protocol_digest": last["protocol_digest"] if last else "",
        "funds": champion.replay(batches),
    }
    try:
        champion_state.parse(payload)
    except champion_state.StateFormatError as exc:
        raise Inconsistent(f"变更记录并出来的状态不合法: {exc}") from exc
    return payload


def _state_matches(data_dir: Path, track: str, payload: dict) -> bool:
    path = _state_path(data_dir, track)
    try:
        current = champion_state.read_payload(path)
    except champion_state.StateFormatError:
        return False
    if not path.exists():
        return payload["seq"] == 0
    return current == payload


def _state_ahead(data_dir: Path, track: str, batches: list[dict]) -> bool:
    """状态文件记的批次比变更记录还多:记录丢了、被截断,或者状态是别处拷来的。这不是「发布没收尾」,不能按记录重发。"""
    path = _state_path(data_dir, track)
    if not path.exists():
        return False
    try:
        current = champion_state.read_payload(path)
    except champion_state.StateFormatError:
        return False
    return current["seq"] > len(batches)


def _publish(data_dir: Path, track: str, payload: dict) -> None:
    path = _state_path(data_dir, track)
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json_file(path, payload, mode=0o600)
    champion_state.reset_cache()


def _evaluation_cache(data_dir: Path, codes=None):
    """只在两个路径都不存在时允许降级。已有文件读取失败、混放、读期间变化仍中止。"""
    from core.quant_cache_store import read_cache_at

    try:
        for root in (data_dir / "quant_cache", data_dir / "quant_engine_cache.json"):
            try:
                root.lstat()
            except FileNotFoundError:
                continue
            return read_cache_at(root, codes)
    except (OSError, ValueError, RuntimeError) as exc:
        raise InputError(f"估值缓存读不出: {exc}") from exc
    return None


def _load_samples(data_dir: Path, before_ts: str, stack: ExitStack | None, *, cache=None, notes=None):
    """各记账台实例的合格配对样本 → ``(samples_by_lab, labs_info)``。实例目录不存在就跳过。

    ``stack`` 不为空时逐个拿实例的任务锁再读(与采样、每晚任务互斥);试运行不拿锁、不建任何文件。
    """
    from core.candidate_lab import universe
    from core.mutual_identity import is_mutual

    # 不在不同锚、对冲方式或上一次登记的误差上做晋升判断。
    registrations = {}
    codes = [code for code in universe.fund_names(data_dir) if is_mutual(code)]
    if codes:
        if cache is None:
            cache = _evaluation_cache(data_dir, codes)
        if cache is None:
            if notes is not None:
                notes.append(f"估值缓存缺失，{len(codes)} 只互认份额的登记无法核对，本批跳过互认样本。")
        else:
            registrations = {code: universe.registration(code, cache.get(code)).get("mutual_registration")
                             for code in codes}
    samples_by_lab, info = {}, {}
    for lab in registry.LAB_NAMES:
        store = _lab_store(data_dir, lab)
        if not store.root.is_dir():
            continue
        if stack is not None:
            stack.enter_context(store.job_lock())
        ledger = store.ledger()
        head = ledger.verify()
        samples = champion.samples_from_records(
            ledger.iter_records(kinds=("fund_pair", "pair_revision")), before_ts=before_ts,
            mutual_registrations=registrations)
        samples_by_lab[lab] = samples
        info[lab] = {"funds": len(samples), "samples": sum(len(rows) for rows in samples.values()),
                     "head_seq": head["seq"], "head_hash": head["hash"]}
    return samples_by_lab, info


def _allowed_families(data_dir: Path):
    """正式分类的结果 → ``(允许晋升的候选类别, 建仓期结束日, 海外跟踪型名单, 分类文件的情况)``。

    文件不存在、读不懂或读不出:所有基金都当作待核(不晋升任何候选),回退检验照做。
    """
    path = data_dir / "valuation_profile.json"
    try:
        return (*profile_store.promotion_inputs(path), "ok")
    except FileNotFoundError:
        return {}, {}, set(), "missing"
    except profile_store.ProfileFormatError as exc:
        print(f"valuation_champion: 分类文件读不懂,本批不晋升任何候选: {exc}", file=sys.stderr)
        return {}, {}, set(), "unreadable"


def _share_groups(data_dir: Path) -> dict:
    """同一组合的各份额(正式分类里的产品关系);分类文件不存在、读不懂就是空。"""
    path = data_dir / "valuation_profile.json"
    if not path.exists():
        return {}
    try:
        return profile_store.share_groups(path)
    except profile_store.ProfileFormatError:
        return {}


def _summary(result: dict, **extra) -> dict:
    reasons = {}
    for item in result["skipped"]:
        reasons[item["reason"]] = reasons.get(item["reason"], 0) + 1
    return {
        "tests": len(result["tests"]),
        "gates_passed": sum(1 for test in result["tests"] if test["gates"]["passed"]),
        "batch_passed": sum(1 for test in result["tests"] if test["batch_passed"]),
        "decisions": [{key: item[key] for key in ("code", "lab", "action", "from", "to")}
                      for item in result["decisions"]],
        "skipped": reasons,
        "duplicate_codes": len(result["duplicate_codes"]),
        **extra,
    }


def cmd_run(args, *, clock=_utc_now) -> int:
    mode = _mode()
    summary = {"command": "run", "mode": mode, "execute": bool(args.execute)}
    if mode == MODE_OFF:
        _emit({**summary, "result": "switch_off"})
        return EXIT_OK
    families = _families()
    now = clock()
    today = now.astimezone(_BEIJING).date()
    try:
        first = champion.first_trading_day_of_week(today, trading_calendar.is_trading_day)
    except NotImplementedError as exc:
        raise InputError(f"交易日历没有覆盖 {today.isoformat()} 这一周") from exc
    summary.update(as_of=today.isoformat(), track=TRACK_BY_MODE[mode])
    if first != today:
        _emit({**summary, "result": "not_evaluation_day",
               "evaluation_day": first.isoformat() if first else None})
        return EXIT_OK
    data_dir, track = args.data_dir, TRACK_BY_MODE[mode]
    midnight = datetime.combine(today, time(0, 0), tzinfo=_BEIJING)
    with ExitStack() as stack:
        if args.execute:
            stack.enter_context(_job_lock(data_dir))
        log = _track_log(data_dir, track)
        if args.execute:
            check = log.ensure_consistent()
            if check["recovered"]:
                print(f"valuation_champion: 上次写入没收尾,已另存: {check['orphans']}", file=sys.stderr)
        # 试运行时这条记录可能还不存在(第一次跑之前):不建目录,当作空记录。目录不在也照样核对——
        # 另存的链头还在而记录没了,核对会报不一致。
        log.verify()
        batches = _batches(log)
        if _state_ahead(data_dir, track, batches):
            raise Inconsistent(f"{STATE_NAME[track]} 记的批次比变更记录多(记录丢失或被截断),不按记录重发")
        republished = False
        if not _state_matches(data_dir, track, _projection(batches)):
            # 上次追加了记录、还没来得及发布状态就中断了:记录是事实,按它重发。
            if args.execute:
                _publish(data_dir, track, _projection(batches))
            republished = True
        summary["state_republished"] = republished
        if any(body["as_of"] == today.isoformat() for body in batches):
            _emit({**summary, "result": "already_evaluated", "batches": len(batches)})
            return EXIT_OK
        notes = []
        samples_by_lab, labs = _load_samples(data_dir, format_ts(midnight), stack if args.execute else None, notes=notes)
        if notes:
            summary["input_notes"] = notes
        allowed, floors, overseas_tracking, profile_status = _allowed_families(data_dir)
        result = champion.evaluate_batch(
            as_of=today, samples_by_lab=samples_by_lab, funds=champion.replay(batches),
            is_trading_day=trading_calendar.is_trading_day, families=families, allowed_families=allowed,
            sample_floors=floors, overseas_tracking=overseas_tracking)
        # 同一组合的各份额各有各的净值、各判各的,但它们不是独立的证据:汇总里另报「去重后是多少个组合」。
        groups = _share_groups(data_dir)
        portfolio = {code: codes[0] for codes in groups.values() for code in codes}
        tested = {item["code"] for item in result["tests"]}
        summary.update(_summary(result, labs=labs, profile=profile_status))
        summary["funds_tested"] = len(tested)
        summary["portfolios_tested"] = len({portfolio.get(code, code) for code in tested})
        if not args.execute:
            _emit({**summary, "result": "dry_run"})
            return EXIT_OK
        body = {
            "schema": RECORD_SCHEMA, "as_of": today.isoformat(), "mode": mode, "track": track,
            "recorded_at": format_ts(now), "protocol_digest": contract.protocol_digest(),
            "families": sorted(families) if families is not None else None, "labs": labs,
            "profile": profile_status, **({"input_notes": notes} if notes else {}),
            # 这一批里实际起作用的建仓期结束日(评价日往前一年以内的;更早的不会挡住任何样本)
            "sample_floors": {code: floor for code, floor in sorted(floors.items())
                              if floor > (today - timedelta(days=366)).isoformat()
                              and any(code in (samples_by_lab.get(lab) or {}) for lab in samples_by_lab)},
            # 这一批参评的基金里,属于同一组合的各份额(正式产品关系)
            "share_groups": {key: codes for key, codes in groups.items() if tested & set(codes)},
            "tests": result["tests"],
            "skipped": [[item["code"], item["challenger"], item["reason"]] for item in result["skipped"]],
            "decisions": result["decisions"], "funds_after": result["funds_after"],
            "duplicate_codes": result["duplicate_codes"],
        }
        rows = log.append([("batch", body)], now=now)
        _publish(data_dir, track, _projection(batches + [body]))
        _emit({**summary, "result": "evaluated", "batches": len(batches) + 1,
               "head_seq": rows[-1]["seq"], "head_hash": rows[-1]["hash"]})
    return EXIT_OK


def _track_status(data_dir: Path, track: str) -> dict:
    log = _track_log(data_dir, track)
    # 记录目录不存在也照常核对:空记录应当对应「没有状态文件、没有另存的链头」。状态文件还在生效而记录没了
    # (孤立状态)要报对不上,不能当成还没开始。
    head = log.verify()
    batches = _batches(log)
    payload = _projection(batches)
    champions = {}
    for fund in payload["funds"].values():
        if fund["champion"]:
            champions[fund["champion"]] = champions.get(fund["champion"], 0) + 1
    return {"batches": len(batches), "last_as_of": payload["as_of"], "funds": len(payload["funds"]),
            "champions": champions, "state_matches": _state_matches(data_dir, track, payload),
            "head_seq": head["seq"], "head_hash": head["hash"]}


def cmd_status(args) -> int:
    _emit({"command": "status", "mode": _mode(),
           "tracks": {track: _track_status(args.data_dir, track) for track in sorted(STATE_NAME)}})
    return EXIT_OK


def cmd_verify(args) -> int:
    tracks = {track: _track_status(args.data_dir, track) for track in sorted(STATE_NAME)}
    bad = [track for track, info in tracks.items() if not info["state_matches"]]
    _emit({"command": "verify", "result": "ok" if not bad else "state_mismatch", "tracks": tracks})
    if bad:
        raise Inconsistent(f"状态文件与变更记录对不上: {', '.join(bad)}")
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="每周一批")
    run.add_argument("--execute", action="store_true", help="真正写入;缺省只试运行")
    sub.add_parser("verify", help="核对变更记录与状态文件")
    sub.add_parser("status", help="只读汇总")
    args = parser.parse_args(argv)
    handler = {"run": cmd_run, "verify": cmd_verify, "status": cmd_status}[args.command]
    try:
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            return handler(args)
    except InputError as exc:
        print(f"valuation_champion: 输入不可用,本次没有写入: {exc}", file=sys.stderr)
        return EXIT_INPUT
    except (ChainError, Inconsistent) as exc:
        print(f"valuation_champion: 记录或状态不一致,拒绝写入: {exc}", file=sys.stderr)
        return EXIT_INCONSISTENT
    except JobBusy as exc:
        print(f"valuation_champion: {exc}", file=sys.stderr)
        return EXIT_BUSY


if __name__ == "__main__":
    raise SystemExit(main())
