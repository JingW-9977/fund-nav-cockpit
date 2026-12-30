"""冠军管理的每周任务(v1.15.2):开关三态、只在本周第一个交易日做、同一评价日只记一批、状态是记录的投影。"""
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.candidate_lab.store import LabStore
from core.valuation import champion_state, profile, profile_store

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("valuation_champion_script", ROOT / "scripts" / "valuation_champion.py")
vc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vc)

CODE, CORE = "100001", "lab_combo_core"
MONDAY = datetime(2026, 12, 21, 0, 20, tzinfo=timezone.utc)        # 北京时间周一 08:20
TUESDAY = MONDAY + timedelta(days=1)


def _weekdays_before(day, count):
    out, cursor = [], day
    while len(out) < count:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            out.append(cursor)
    return out[::-1]


def _seed_profile(data_dir, decisions):
    """正式分类的结果文件:``{代码: 判定结果}``。"""
    funds = {code: {"name": code, "facts": {}, "fetched_at": "t", "allocation_fetched_at": "t",
                    "classified_on": "2026-12-20",
                    "result": {"decision": decision, "step": 9, "reasons": [], "dims": {},
                               "rules": profile.RULES_VERSION}}
             for code, decision in decisions.items()}
    profile_store.write_payload({"schema": 1, "updated_at": "t", "rules": profile.RULES_VERSION, "funds": funds},
                                Path(data_dir) / "valuation_profile.json")


def _seed_lab(data_dir, *, candidate_error=0.05, baseline=0.4, count=25, extra=None, end=date(2026, 12, 21),
              decisions=None):
    """往境内记账台的记录层里写最近 ``count`` 个工作日的合格配对(每天当晚配上),并给这些基金一份分类。

    ``extra`` 是 ``{代码: 只有最近几天有配对}``:记录层不收时间倒退的写入,所以各基金按日期一起写。
    ``decisions`` 缺省把全部基金分成组合型(测试里的候选是组合型);传 ``{}`` 表示不写分类文件。
    """
    if decisions is None:
        decisions = {code: "combination" for code in [CODE, *(extra or {})]}
    if decisions:
        _seed_profile(data_dir, decisions)
    ledger = LabStore(data_dir).ledger()
    days = _weekdays_before(end, count)
    for index, day in enumerate(days):
        sign = 1 if index % 2 else -1
        codes = [CODE] + [code for code, last in (extra or {}).items() if index >= len(days) - last]
        ledger.append([("fund_pair", {
            "schema": 1, "code": code, "date": day.isoformat(), "status": "eligible", "reasons": [],
            "official": 0.1, "baseline": {"diff_display": sign * baseline},
            "errors": {CORE: sign * candidate_error}, "excluded": {},
        }) for code in codes], now=datetime(day.year, day.month, day.day, 16, 0, tzinfo=timezone.utc))


def _run(data_dir, capsys, *args, clock=MONDAY):
    code = vc.main(["--data-dir", str(data_dir), *args]) if args[0] != "run" else _run_cmd(data_dir, args, clock)
    out = capsys.readouterr()
    last = out.out.strip().splitlines()[-1] if out.out.strip() else "{}"
    return code, json.loads(last), out.err


def _run_cmd(data_dir, args, clock):
    parser_args = type("Args", (), {"data_dir": Path(data_dir), "execute": "--execute" in args})()
    try:
        return vc.cmd_run(parser_args, clock=lambda: clock)
    except vc.InputError:
        return vc.EXIT_INPUT
    except (vc.ChainError, vc.Inconsistent):
        return vc.EXIT_INCONSISTENT
    except vc.JobBusy:
        return vc.EXIT_BUSY


def _files(data_dir):
    """冠军管理自己写出来的文件(记账台的记录层与分类文件是测试准备的输入,不算)。"""
    return sorted(str(path.relative_to(data_dir)) for path in Path(data_dir).rglob("*")
                  if path.is_file() and "candidate_lab" not in path.parts[len(Path(data_dir).parts)]
                  and path.name != "valuation_profile.json")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(vc.SWITCH_ENV, raising=False)
    monkeypatch.delenv(vc.FAMILIES_ENV, raising=False)
    champion_state.reset_cache()
    yield
    champion_state.reset_cache()


def test_missing_cache_skips_only_mutual_and_records_why(tmp_path, capsys, monkeypatch):
    from scripts import valuation_weekly

    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    user = tmp_path / "users" / "u1"
    user.mkdir(parents=True)
    mutual = "968996"
    (user / "funds.json").write_text(json.dumps({"funds": [
        {"code": code, "name": "示例", "cost": "1", "shares": "1"} for code in (CODE, mutual)
    ]}))
    ledger = LabStore(tmp_path).ledger()
    ledger.append([("fund_pair", {"code": mutual, "date": "2026-12-18", "status": "eligible",
                                  "official": 1, "errors": {CORE: 0},
                                  "baseline": {"diff_display": 0.1, "mutual_registration": {"anchor": "usNDX"}}})],
                  now=MONDAY - timedelta(hours=12))
    result, out, _ = _run(tmp_path, capsys, "run", "--execute")
    assert result == vc.EXIT_OK and out["tests"] == 1 and out["decisions"][0]["code"] == CODE
    assert out["labs"]["cn"]["funds"] == 1 and "1 只互认" in out["input_notes"][0]
    assert vc._batches(vc._track_log(tmp_path, "shadow"))[-1]["input_notes"] == out["input_notes"]
    report = valuation_weekly.build_report(tmp_path, MONDAY)
    assert report["funds"] == 1 and report["labs"]["cn"]["funds"] == 1
    assert not report["interval"] and "缓存缺失" in valuation_weekly._digest(report)["input_notes"][0]


@pytest.mark.parametrize("mixed", [False, True])
def test_cache_present_but_damaged_or_mixed_is_not_missing(tmp_path, mixed):
    from scripts import valuation_weekly

    cache = tmp_path / "quant_engine_cache.json"
    cache.write_text("{}" if mixed else "{")
    if mixed:
        (tmp_path / "quant_cache").mkdir()
        (tmp_path / "quant_cache" / "manifest.json").write_text("{}")
    with pytest.raises(vc.InputError, match="缓存读不出"):
        vc._evaluation_cache(tmp_path, ["968996"])
    with pytest.raises(valuation_weekly.vc.InputError, match="缓存读不出"):
        valuation_weekly.build_report(tmp_path, MONDAY)


def test_switch_off_does_nothing(tmp_path, capsys):
    _seed_lab(tmp_path)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["mode"]) == (0, "switch_off", "off")
    assert _files(tmp_path) == []


def test_only_the_first_trading_day_of_the_week_evaluates(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute", clock=TUESDAY)
    assert (code, out["result"], out["evaluation_day"]) == (0, "not_evaluation_day", "2026-12-21")
    assert _files(tmp_path) == []


def test_dry_run_reports_but_writes_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    code, out, _err = _run(tmp_path, capsys, "run")
    assert (code, out["result"], out["track"]) == (0, "dry_run", "shadow")
    assert out["tests"] == 1 and out["decisions"] == [
        {"code": CODE, "lab": "cn", "action": "promote", "from": "", "to": CORE}]
    assert out["labs"]["cn"]["funds"] == 1 and out["labs"]["cn"]["samples"] == 25 and out["profile"] == "ok"
    assert _files(tmp_path) == []


@pytest.mark.parametrize("decisions, status, reason", [
    ({}, "missing", "profile_pending"),
    ({CODE: "pending"}, "ok", "profile_pending"),
    ({"999999": "combination"}, "ok", "profile_pending"),
    ({CODE: "tracking"}, "ok", "family_not_allowed"),
])
def test_only_classified_funds_are_promoted(tmp_path, capsys, monkeypatch, decisions, status, reason):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path, decisions=decisions)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["profile"]) == (0, "evaluated", status)
    assert out["tests"] == 0 and out["decisions"] == [] and out["skipped"] == {reason: 1}
    assert champion_state.display_champion(CODE, tmp_path / "valuation_champion" / "state.json") is None


def test_unreadable_classification_blocks_promotion(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path, decisions={})
    (tmp_path / "valuation_profile.json").write_text("{broken", encoding="utf-8")
    code, out, err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["profile"], out["decisions"]) == (0, "unreadable", []) and "分类文件读不懂" in err


def test_record_mode_writes_the_shadow_track_only(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["batches"]) == (0, "evaluated", 1)
    shadow = champion_state.read_payload(tmp_path / "valuation_champion" / "shadow_state.json")
    assert shadow["seq"] == 1 and shadow["as_of"] == "2026-12-21"
    assert shadow["funds"][CODE]["champion"] == CORE and shadow["funds"][CODE]["cooldown_until"] == "2027-01-19"
    assert not (tmp_path / "valuation_champion" / "state.json").exists(), "只记录:正式的状态文件不出现"
    assert champion_state.display_champion(CODE, tmp_path / "valuation_champion" / "state.json") is None
    assert (tmp_path / "valuation_champion_shadow_head.json").exists()
    assert not (tmp_path / "valuation_champion_live_head.json").exists()
    assert oct((tmp_path / "valuation_champion" / "shadow_state.json").stat().st_mode & 0o777) == "0o600"


def test_the_batch_record_carries_every_test_and_the_new_state(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path, extra={"100002": 10})
    _run(tmp_path, capsys, "run", "--execute")
    (row,) = list(vc._track_log(tmp_path, "shadow").iter_records(kinds=("batch",)))
    body = row["body"]
    assert (body["as_of"], body["mode"], body["track"]) == ("2026-12-21", "record", "shadow")
    assert len(body["protocol_digest"]) == 64 and body["families"] is None and body["profile"] == "ok"
    assert [t["challenger"] for t in body["tests"]] == [CORE] and body["tests"][0]["batch_passed"] is True
    assert body["skipped"] == [["100002", CORE, "not_enough_samples"]]
    assert set(body["funds_after"]) == {CODE} and body["labs"]["cn"]["funds"] == 2


def test_same_evaluation_day_is_recorded_once(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    _run(tmp_path, capsys, "run", "--execute")
    code, out, _err = _run(tmp_path, capsys, "run", "--execute", clock=MONDAY + timedelta(minutes=20))
    assert (code, out["result"], out["batches"]) == (0, "already_evaluated", 1)
    assert len(list(vc._track_log(tmp_path, "shadow").iter_records())) == 1


def test_auto_mode_publishes_the_state_the_service_reads(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["track"]) == (0, "evaluated", "live")
    state = tmp_path / "valuation_champion" / "state.json"
    assert champion_state.display_champion(CODE, state) == ("cn", CORE)
    assert not (tmp_path / "valuation_champion" / "shadow_state.json").exists()


def test_auto_starts_from_scratch_after_record(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    _run(tmp_path, capsys, "run", "--execute")
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (out["result"], out["batches"]) == ("evaluated", 1), "正式那一条不沿用影子那一条的状态"
    assert out["tests"] == 1


def test_state_is_republished_from_the_record_after_a_crash(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path)
    _run(tmp_path, capsys, "run", "--execute")
    state = tmp_path / "valuation_champion" / "state.json"
    good = state.read_text(encoding="utf-8")
    state.unlink()                                                   # 追加了记录、还没发布状态就中断
    code, out, _err = _run(tmp_path, capsys, "run")
    assert out["state_republished"] is True and not state.exists(), "试运行只报告,不写"
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["state_republished"]) == (0, "already_evaluated", True)
    assert json.loads(state.read_text(encoding="utf-8")) == json.loads(good)


def test_cooldown_holds_the_next_week(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path)
    _run(tmp_path, capsys, "run", "--execute")
    code, out, _err = _run(tmp_path, capsys, "run", "--execute", clock=MONDAY + timedelta(days=7))
    assert (out["result"], out["tests"], out["skipped"]) == ("evaluated", 0, {"cooldown": 1})
    state = champion_state.read_payload(tmp_path / "valuation_champion" / "state.json")
    assert state["seq"] == 2 and state["funds"][CODE]["champion"] == CORE


def test_verify_and_status(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    code, out, _err = _run(tmp_path, capsys, "verify")
    assert (code, out["result"]) == (0, "ok")
    _seed_lab(tmp_path)
    _run(tmp_path, capsys, "run", "--execute")
    code, out, _err = _run(tmp_path, capsys, "status")
    assert out["tracks"]["live"]["batches"] == 1 and out["tracks"]["live"]["champions"] == {CORE: 1}
    assert out["tracks"]["shadow"]["batches"] == 0
    state = tmp_path / "valuation_champion" / "state.json"
    payload = json.loads(state.read_text(encoding="utf-8"))
    payload["funds"][CODE]["champion"] = "lab_track_beta"            # 有人手改了状态文件
    state.write_text(json.dumps(payload), encoding="utf-8")
    code, out, err = _run(tmp_path, capsys, "verify")
    assert code == 3 and out["result"] == "state_mismatch" and "对不上" in err


def test_bad_family_list_is_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    monkeypatch.setenv(vc.FAMILIES_ENV, "tracking,stocks")
    _seed_lab(tmp_path)
    assert _run(tmp_path, capsys, "run", "--execute")[0] == 2
    assert _files(tmp_path) == []
    monkeypatch.setenv(vc.FAMILIES_ENV, "tracking")
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (out["result"], out["tests"], out["skipped"]) == ("evaluated", 0, {"family_switched_off": 1})


def test_busy_lab_job_defers_the_batch(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    with LabStore(tmp_path).job_lock():
        assert _run(tmp_path, capsys, "run", "--execute")[0] == 4
    assert not (tmp_path / "valuation_champion" / "shadow_state.json").exists()
    assert _run(tmp_path, capsys, "run", "--execute")[1]["result"] == "evaluated"


def test_damaged_lab_ledger_stops_the_batch(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(vc.SWITCH_ENV, "record")
    _seed_lab(tmp_path)
    segment = sorted((tmp_path / "candidate_lab" / "ledger").glob("ledger-*.jsonl"))[0]
    raw = segment.read_bytes()
    damaged = raw.replace(b'"official":0.1', b'"official":0.2', 1)
    assert damaged != raw, "前提:确实改到了一条已提交的记录"
    segment.write_bytes(damaged)
    code, _out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert code == 3
    assert not (tmp_path / "valuation_champion" / "shadow_state.json").exists()
    assert list(vc._track_log(tmp_path, "shadow").iter_records()) == [], "一条记录也没追加"


def test_cron_template_runs_this_script_with_execute():
    cron = (ROOT / "scripts" / "valuation-champion.cron").read_text(encoding="utf-8")
    lines = [line for line in cron.splitlines() if line and not line.startswith("#") and "cron_run.sh" in line
             and "valuation_champion.py" in line]
    assert len(lines) == 3
    assert all(line.endswith("scripts/valuation_champion.py run --execute") for line in lines)
    assert all("/etc/fund-cockpit/valuation-champion.env" in line for line in lines)


@pytest.mark.parametrize("mode, track, state_name", [("auto", "live", "state.json"),
                                                      ("record", "shadow", "shadow_state.json")])
def test_orphan_state_without_its_record_is_reported_not_treated_as_a_fresh_start(
        tmp_path, capsys, monkeypatch, mode, track, state_name):
    """Review R1-5:变更记录目录没了、状态文件还在生效——核对要报不一致,每周任务拒绝在它上面继续。"""
    import shutil
    monkeypatch.setenv(vc.SWITCH_ENV, mode)
    _seed_lab(tmp_path)
    _run(tmp_path, capsys, "run", "--execute")
    root = tmp_path / "valuation_champion"
    state = root / state_name
    before = state.read_text(encoding="utf-8")
    shutil.rmtree(root / track)
    mirror = tmp_path / f"valuation_champion_{track}_head.json"
    # 另存的链头还在:核对直接报记录层不一致
    code, _out, err = _run(tmp_path, capsys, "verify")
    assert code == 3 and "不一致" in err
    mirror.unlink()
    # 连另存的链头也没了:状态文件成了孤立的,仍然要报对不上
    code, out, err = _run(tmp_path, capsys, "verify")
    assert code == 3 and out["result"] == "state_mismatch"
    assert out["tracks"][track]["state_matches"] is False and out["tracks"][track]["batches"] == 0
    code, out, _err = _run(tmp_path, capsys, "status")
    assert code == 0 and out["tracks"][track]["state_matches"] is False
    for flags in ((), ("--execute",)):
        code, _out, _err = _run(tmp_path, capsys, "run", *flags, clock=MONDAY + timedelta(days=7))
        assert code == 3, "状态比记录新:不按记录重发,也不接着记新的一批"
    assert state.read_text(encoding="utf-8") == before
    assert not list((root / track).glob("*.jsonl")) and not mirror.exists(), "没有写出任何记录"


def test_empty_data_dir_still_verifies_clean_and_creates_nothing(tmp_path, capsys):
    code, out, _err = _run(tmp_path, capsys, "verify")
    assert (code, out["result"]) == (0, "ok")
    assert all(info["state_matches"] and info["batches"] == 0 for info in out["tracks"].values())
    assert _files(tmp_path) == []


def test_classification_that_cannot_be_read_blocks_promotion_but_not_rollback(tmp_path, capsys, monkeypatch):
    """Review R1-11:分类文件读不出(这里换成一个目录)时,本批不晋升任何候选,回退检验照做,任务不中断。"""
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path, decisions={})
    (tmp_path / "valuation_profile.json").mkdir()
    code, out, err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["profile"]) == (0, "evaluated", "unreadable") and "读不懂" in err
    assert out["tests"] == 0 and out["skipped"] == {"profile_pending": 1}
    code, out, _err = _run(tmp_path, capsys, "verify")
    assert code == 0


def test_build_up_floor_from_the_profile_reaches_the_batch(tmp_path, capsys, monkeypatch):
    """Review R1-7:正式分类里的募集结束日 → 建仓期结束日 → 这一批的样本下限,并记进批次记录。"""
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path)
    path = tmp_path / "valuation_profile.json"
    payload = profile_store.read_payload(path)
    payload["funds"][CODE]["facts"] = {"issue_end": "2026-09-01"}          # 建仓期到 2026-11-30:只剩 15 个样本
    profile_store.write_payload(payload, path)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["result"], out["tests"]) == (0, "evaluated", 0)
    assert out["skipped"] == {"not_enough_samples": 1}
    body = next(vc._track_log(tmp_path, "live").iter_records(kinds=("batch",)))["body"]
    assert body["sample_floors"] == {CODE: "2026-11-30"}


def test_share_classes_of_one_portfolio_are_counted_once_in_the_summary(tmp_path, capsys, monkeypatch):
    """方案 4.1:同一组合的各份额不是几份独立的证据——各判各的,汇总里另报去重后的组合数,并记进批次记录。"""
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    _seed_lab(tmp_path, extra={"100002": 25, "100003": 25})
    path = tmp_path / "valuation_profile.json"
    payload = profile_store.read_payload(path)
    same = {"company_id": "8", "full_name": "同一只基金"}
    payload["funds"][CODE]["facts"] = same
    payload["funds"]["100002"]["facts"] = same
    profile_store.write_payload(payload, path)
    code, out, _err = _run(tmp_path, capsys, "run", "--execute")
    assert (code, out["tests"], out["funds_tested"], out["portfolios_tested"]) == (0, 3, 3, 2)
    body = next(vc._track_log(tmp_path, "live").iter_records(kinds=("batch",)))["body"]
    assert body["share_groups"] == {"8|同一只基金": [CODE, "100002"]}


def test_overseas_tracking_qualification_uses_one_current_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "valuation_profile.json"
    assert vc._allowed_families(tmp_path) == ({}, {}, set(), "missing")
    cases = {
        "990901": ("hk", "tracking"), "990902": ("us", "tracking"), "990903": ("qdii", "tracking"),
        "990904": ("cn", "tracking"), "990905": ("unknown", "tracking"), "990906": ("us", "pending"),
        "990907": ("us", "combination"), "990908": ("hk", "tracking"),
    }
    _seed_profile(tmp_path, {code: decision for code, (_, decision) in cases.items()})
    payload = profile_store.read_payload(path)
    for code, (region, _) in cases.items():
        payload["funds"][code]["result"]["dims"]["region"] = region
    payload["funds"]["990908"]["result"]["rules"] = "older"
    profile_store.write_payload(payload, path)
    reads = []
    read = profile_store.read_payload

    def counted(*args, **kwargs):
        reads.append(args)
        return read(*args, **kwargs)

    monkeypatch.setattr(profile_store, "read_payload", counted)
    allowed, floors, tracking, status = vc._allowed_families(tmp_path)
    assert reads == [(path,)] and status == "ok" and not floors
    assert tracking == {"990901", "990902", "990903"}
    assert allowed["990904"] == "tracking" and allowed["990907"] == "combination"
    assert allowed["990908"] == allowed["990906"] == ""
    path.write_text("{", encoding="utf-8")
    assert vc._allowed_families(tmp_path) == ({}, {}, set(), "unreadable")


def test_overseas_extension_cutoffs_and_replay_across_interrupted_publish(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    monkeypatch.setattr(vc.trading_calendar, "is_trading_day", lambda day: day.weekday() < 5)
    code, ext = "990911", "lab_ov_combo_ext"
    clock = datetime(2027, 1, 25, 0, 20, tzinfo=timezone.utc)
    # 先留下不含扩展资格字段的旧格式批次，后续从这批的投影开始。
    previous_code = "990912"
    _seed_lab(tmp_path, extra={previous_code: 20}, decisions={previous_code: "combination"})
    assert _run(tmp_path, capsys, "run", "--execute")[0] == 0
    _seed_profile(tmp_path, {code: "tracking"})
    path = tmp_path / "valuation_profile.json"
    payload = profile_store.read_payload(path)
    payload["funds"][code]["result"]["dims"]["region"] = "qdii"
    profile_store.write_payload(payload, path)
    ledger = vc._lab_store(tmp_path, "hk").ledger()
    midnight = clock.replace(hour=16, minute=0) - timedelta(days=1)
    days = _weekdays_before(clock.date(), 24)
    assert days[0].isoformat() == "2026-12-22"
    # 较早的净值也在评价前才配对。另有一个缺对照、一个排除、一个恰在零点。
    pairs = [("fund_pair", {"code": code, "date": day.isoformat(), "status": "eligible",
                            "baseline": {} if i == 20 else {"diff_display": .5},
                            "errors": {ext: .1}, "excluded": {ext: "excluded"} if i == 21 else {}})
             for i, day in enumerate(days)]
    ledger.append(pairs[:-1], now=midnight - timedelta(seconds=1))
    ledger.append(pairs[-1:], now=midnight)
    publish = vc._publish

    def interrupted(*args):
        raise OSError("interrupted")

    monkeypatch.setattr(vc, "_publish", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        _run(tmp_path, capsys, "run", "--execute", clock=clock)
    monkeypatch.setattr(vc, "_publish", publish)
    champion_state.reset_cache()
    _, out, _ = _run(tmp_path, capsys, "run", "--execute", clock=clock)
    assert out["result"] == "already_evaluated" and out["state_republished"]
    old, new = vc._batches(vc._track_log(tmp_path, "live"))
    assert old["tests"][0]["code"] == previous_code and "tracking_extension_from" not in old["tests"][0]
    (test,) = new["tests"]
    assert test["tracking_extension_from"] == "2026-12-23"
    assert test["window"] == ["2026-12-23", days[-2].isoformat()] and test["champion"] == ""
    state = champion_state.read_payload(vc._state_path(tmp_path, "live"))
    assert state == vc._projection([old, new])
    assert state["funds"][previous_code] == old["funds_after"][previous_code]
    assert state["funds"][code]["champion"] == ext and state["funds"][code]["tries"] == {ext: ["2027-01-25"]}


def test_mutual_overseas_promotion_respects_the_registered_family(tmp_path, monkeypatch, capsys):
    from core import mutual_identity
    from core.candidate_lab import universe

    monkeypatch.setenv(vc.SWITCH_ENV, "auto")
    monkeypatch.setattr(vc.trading_calendar, "is_trading_day", lambda day: day.weekday() < 5)
    clock = datetime(2027, 2, 1, 0, 20, tzinfo=timezone.utc)
    monkeypatch.setattr(mutual_identity, "today_bjt", lambda: clock.date())
    unit, ext = "lab_ov_track_unit", "lab_ov_combo_ext"
    families = {"968997": "tracking", "968998": "combination"}
    user = tmp_path / "users" / "example"
    user.mkdir(parents=True)
    (user / "funds.json").write_text(json.dumps({"funds": [
        {"code": code, "name": "示例互认", "shares": "1", "cost": "1"} for code in families]}))
    _seed_profile(tmp_path, families)
    path = tmp_path / "valuation_profile.json"
    payload = profile_store.read_payload(path)
    cache = {}
    for code, family in families.items():
        cache[code] = {
            "strategy": {"anchor": "usNDX", "algo_id": "INDEX", "anchor_source": "manual",
                         "fx_hedged": True, "mutual_family": family},
            "actual": {"date": "2027-01-28", "official_source": "hk_mutual", "nav": "1.01"},
        }
        row = payload["funds"][code]
        row["facts"]["mutual_family"] = family
        row["result"].update(dims={"region": "us"}, reasons=["mutual_registration"])
    profile_store.write_payload(payload, path)
    (tmp_path / "quant_engine_cache.json").write_text(json.dumps(cache))
    ledger = vc._lab_store(tmp_path, "us").ledger()
    ledger.append([("fund_pair", {
        "code": code, "date": day.isoformat(), "status": "eligible", "errors": {unit: .2, ext: .01},
        "baseline": {"diff_display": .5, **universe.registration(code, cache[code])},
    }) for code in families for day in _weekdays_before(clock.date(), 20)], now=clock - timedelta(days=1))
    assert _run(tmp_path, capsys, "run", "--execute", clock=clock)[0] == 0
    (batch,) = vc._batches(vc._track_log(tmp_path, "live"))
    assert [(t["code"], t["challenger"]) for t in batch["tests"]] == [("968997", unit), ("968998", ext)]
    assert ["968997", ext, "family_not_allowed"] in batch["skipped"]
    assert {d["code"]: d["to"] for d in batch["decisions"]} == {"968997": unit, "968998": ext}
