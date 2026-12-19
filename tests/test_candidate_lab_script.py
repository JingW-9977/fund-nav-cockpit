"""scripts/candidate_lab.py 的整条流程:回填 → 收盘采样 → 每晚配对与重学 → 核对。

全部在临时目录里跑,取数函数换成假的;真实网络与真实 data/ 都不碰。
"""
import argparse
import hashlib
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.candidate_lab import universe
from core.candidate_lab.chainlog import ChainError
from core.candidate_lab.store import JobBusy, LabStore

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_BEIJING = timezone(timedelta(hours=8))
TARGET = date(2026, 11, 18)
ETF = "sh510300"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cl = _load("candidate_lab")


class Clock:
    """每调用一次前进一秒的假时钟。"""

    def __init__(self, *beijing):
        self.moment = datetime(*beijing, tzinfo=_BEIJING)

    def set(self, *beijing):
        self.moment = datetime(*beijing, tzinfo=_BEIJING)

    def __call__(self):
        self.moment += timedelta(seconds=1)
        return self.moment.astimezone(timezone.utc)


def _rate(code, day, scale=1.5):
    raw = int(hashlib.sha256(f"{code}:{day}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return round((raw - 0.5) * 2 * scale, 4)


def _history_days():
    return universe.trading_days_before(TARGET, 170)[::-1]


def _fund_rate(code, day):
    if code == "100002":
        return round(0.01 + 0.5 * _rate("sh511010", day, 0.05), 2)
    return round(0.9 * _rate(ETF, day), 2)


def _args(data_dir, **extra):
    return argparse.Namespace(data_dir=str(data_dir), execute=extra.pop("execute", False),
                              no_network=extra.pop("no_network", False), pages=extra.pop("pages", 8),
                              replay=extra.pop("replay", False))


def _records(data_dir):
    return list(LabStore(data_dir).ledger().iter_records())


def _kinds(data_dir):
    counts = {}
    for row in _records(data_dir):
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    return counts


def _write_cache(data_dir, *, paired_day=None, official=None, revised=None, anchors=None):
    def entry(code, strategy):
        history = []
        if paired_day and code in official:
            value = official[code]
            history.append({"date": paired_day, "official": value, "est_raw": value + 0.2, "est_display": value + 0.2,
                            "diff": 0.2, "diff_display": 0.2, "source": "拟合", "display_source": "拟合",
                            "display_status": "recorded", "display_policy_version": "display_policy_v4"})
        window = {"20261117": _fund_rate(code, "2026-11-17")}
        if history:
            window[paired_day.replace("-", "")] = official[code] if revised is None else revised.get(code, official[code])
        return {"strategy": strategy, "error_history": history,
                "actual": {"date": "2026-11-17", "rate": _fund_rate(code, "2026-11-17"), "official_window": window}}

    cache = {
        "_version": 3,
        "100001": entry("100001", {"algo_id": "INDEX", "anchor": (anchors or {}).get("100001", ETF),
                                   "desc": "沪深300ETF拟合"}),
        "100002": entry("100002", {"algo_id": "BOND", "anchor": "NONE", "desc": "固收类"}),
        "100003": entry("100003", {"algo_id": "INDEX", "anchor": "usNDX", "desc": "纳指"}),
    }
    (data_dir / "quant_engine_cache.json").write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    (data_dir / "users" / "u1").mkdir(parents=True)
    (data_dir / "users" / "u1" / "funds.json").write_text(json.dumps({"funds": [
        {"code": "100001", "name": "测试沪深300ETF联接A", "shares": "100.00"},
        {"code": "100002", "name": "测试纯债债券A"},
        {"code": "100003", "name": "测试纳斯达克100指数(QDII)A"},
    ]}, ensure_ascii=False), encoding="utf-8")
    _write_cache(data_dir)
    days = _history_days()
    calls = {"kline": 0, "lsjz": 0, "quotes": 0}

    def fake_kline(session, qt_code, count):
        calls["kline"] += 1
        return {day: _rate(qt_code, day, 0.05 if qt_code.startswith("sh511") else 1.5) for day in days[-count:]}

    def fake_lsjz(session, fund_code, page):
        calls["lsjz"] += 1
        if fund_code == ETF[2:]:
            return [{"FSRQ": "2026-11-17", "DWJZ": "4.0000", "JZZZL": "0.10"}]
        newest_first = days[::-1]
        chunk = newest_first[(page - 1) * 20: page * 20]
        return [{"FSRQ": day, "DWJZ": "1.0000", "JZZZL": f"{_fund_rate(fund_code, day):.2f}"} for day in chunk]

    def fake_quotes(session, codes):
        calls["quotes"] += 1
        quotes = {}
        for code in codes:
            prev = 100.0
            price = round(prev * (1 + _rate(code, TARGET.isoformat(), 1.0) / 100), 4)
            quote = {"price": price, "change_pct": round((price / prev - 1) * 100, 2), "date": "20261118",
                     "time": "1500", "volume": 1000.0, "prev_close": prev, "sec_type": "ZS"}
            if code == ETF:
                quote.update(sec_type="ETF", iopv=4.08, ref_nav=4.0)
            quotes[code] = quote
        return quotes, {"started_at": "x", "finished_at": "y", "requests": 1, "failed_requests": 0,
                        "codes": len(codes), "received": len(quotes)}

    monkeypatch.setattr(cl, "fetch_kline_rates", fake_kline)
    monkeypatch.setattr(cl, "fetch_lsjz_page", fake_lsjz)
    monkeypatch.setattr(cl, "fetch_quotes", fake_quotes)
    monkeypatch.setattr(cl.time, "sleep", lambda seconds: None)
    monkeypatch.setenv(cl.SWITCH_ENV, cl.SWITCH_RECORD)
    return argparse.Namespace(data_dir=data_dir, calls=calls, clock=Clock(2026, 11, 17, 22, 0))


def _official():
    return {"100001": 3.5, "100002": 0.02}


def test_etf_basis_guard_survives_restart_and_only_excludes_tracking(lab, monkeypatch):
    """相邻收盘批次跨进程衔接，原预测、组合评分与旧账重放均保留。"""
    from core.valuation import champion, champion_display as cd, candidates, display_switch

    root = lab.data_dir
    clock = lab.clock
    monkeypatch.setattr(cd, "DATA_DIR", root)
    monkeypatch.setattr(display_switch, "SWITCH_FILE", root / "valuation_display_switch.json")
    display_switch.change("100001", mode="pin", lab="cn", candidate="lab_track_beta",
                          since="2026-11-17", updated_at="t", execute=True)
    choice = cd.choice_for("100001")
    call = cl.fetch_quotes

    def quotes(session, codes):
        result, meta = call(session, codes)
        result[ETF].update(price=3.84, prev_close=3.84, change_pct=0.0, iopv=3.84, ref_nav=4.0)
        return result, meta

    monkeypatch.setattr(cl, "fetch_quotes", quotes)
    old_quote = dict(price=4.0, date="20261117", time="1501", volume=1000, sec_type="ETF",
                     problem="", change_pct=0.0, prev_close=4.0)
    previous = {"target_date": "2026-11-17", "session": "cn:2026-11-17",
                "contract_digest": cl.contract.contract_digest(), "quotes": {ETF: old_quote}}
    clock.set(2026, 11, 17, 15, 5)
    LabStore(root).ledger().append([("batch", previous)], now=clock())
    clock.set(2026, 11, 17, 22, 0)
    assert cl.cmd_backfill(_args(root, execute=True), clock=clock) == 0

    def shown(h, m, pick=choice):
        cd.reset_cache()
        return cd.display_value(
            "100001", pick, anchor=ETF, target_compact="20261118",
            prices={ETF: dict(price=3.84, change_pct=0.0, date="20261118", time="1000", volume=500,
                              etf_prev_close=3.84, iopv=3.84, ref_nav=4.0)},
            now=datetime(2026, 11, 18, h, m, tzinfo=_BEIJING), quote_is_live=candidates.quote_is_live,
            overseas_source=False)

    blocked = (None, cl.capture.ETF_BASIS_GUARD, None)
    assert shown(10, 0) == blocked
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(root, execute=True), clock=clock) == 0
    assert shown(15, 10) == shown(16, 0) == blocked
    combo = cl.contract.CANDIDATE_BY_NAME["lab_combo_core"]
    pick = cd.Choice("cn", combo.name, combo.family, combo.formula_version, 1, "pin")
    assert shown(16, 1, pick)[0] is not None
    _write_cache(root, paired_day="2026-11-18", official=_official())
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(root, execute=True), clock=clock) == 0
    records = _records(root)
    pair, = [row["body"] for row in records if row["kind"] == "fund_pair" and row["body"]["code"] == "100001"]
    assert pair["status"] == "eligible" and pair["base_check"] == "ok"
    assert pair["errors"]["lab_track_unit"] == -7.5
    assert pair["excluded"] == dict.fromkeys(("lab_track_unit", "lab_track_beta"), blocked[1])
    samples = champion.samples_from_records(records, before_ts="2026-11-20")
    assert set(samples["100001"][0].errors) == {"lab_combo_core", "lab_combo_ext"}
    assert cl.cmd_verify(_args(root, replay=True)) == 0
    cd.reset_cache()


def test_full_pipeline_backfill_capture_pair_and_retrain(lab, capsys):
    data_dir, clock = lab.data_dir, lab.clock

    # 回填:试运行不写任何文件
    assert cl.cmd_backfill(_args(data_dir), clock=clock) == 0
    assert not (data_dir / "candidate_lab").exists() and lab.calls["kline"] == 0
    assert cl.cmd_backfill(_args(data_dir, execute=True), clock=clock) == 0
    store = LabStore(data_dir)
    nav_history, factor_history = store.load_nav_history(), store.load_factor_history()
    assert set(nav_history) == {"100001", "100002"} and len(nav_history["100001"]) == 160
    assert ETF in factor_history and "sh000300" in factor_history
    snapshot, note = store.load_snapshot()
    assert note == "current" and snapshot["generation"] == 1 and set(snapshot["funds"]) == {"100001", "100002"}
    assert _kinds(data_dir) == {"snapshot": 1}

    # 收盘采样:北京 15:05
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    rows = _records(data_dir)
    assert [row["kind"] for row in rows] == ["snapshot", "batch", "fund_prediction", "fund_prediction"]
    batch, equity, bond = rows[1]["body"], rows[2]["body"], rows[3]["body"]
    assert batch["target_date"] == "2026-11-18" and batch["params"]["generation"] == 1 and batch["params"]["usable"]
    assert batch["funds"] == 2 and batch["eligible_funds"] == 2
    assert equity["code"] == "100001" and equity["status"] == "eligible" and equity["anchor_input"] == "iopv"
    assert set(equity["preds"]) == {"lab_track_unit", "lab_track_beta", "lab_combo_core", "lab_combo_ext"}
    assert equity["preds"]["lab_track_unit"] == 2.0
    assert bond["code"] == "100002" and set(bond["preds"]) == {"lab_fi_median", "lab_fi_mean", "lab_fi_few"}
    assert rows[1]["ts"] == rows[2]["ts"] == rows[3]["ts"]              # 同一批次同一个冻结时间

    # 同一天再跑一次:不重复记
    clock.set(2026, 11, 18, 15, 12)
    quote_calls = lab.calls["quotes"]
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    assert len(_records(data_dir)) == 4 and lab.calls["quotes"] == quote_calls
    assert '"result": "already_captured"' in capsys.readouterr().out

    # 当晚:官方净值已经经生产配对链落账
    _write_cache(data_dir, paired_day="2026-11-18", official=_official())
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    kinds = _kinds(data_dir)
    assert kinds == {"snapshot": 2, "batch": 1, "fund_prediction": 2, "nav_obs": 1, "fund_pair": 2}
    pairs = {row["body"]["code"]: row["body"] for row in _records(data_dir) if row["kind"] == "fund_pair"}
    assert pairs["100001"]["status"] == "eligible" and pairs["100001"]["base_check"] == "ok"
    assert pairs["100001"]["errors"]["lab_track_unit"] == round(2.0 - 3.5, 4)
    assert pairs["100001"]["baseline"]["diff_display"] == 0.2
    assert pairs["100002"]["base_check"] == "not_applicable" and pairs["100002"]["status"] == "eligible"
    assert store.load_snapshot()[0]["generation"] == 2
    assert store.load_snapshot()[0]["train_cutoff"] == "2026-11-18"
    assert store.load_nav_history()["100001"]["2026-11-18"] == 3.5
    assert store.load_factor_history()[ETF]["2026-11-18"] == cl.capture.quote_rate(batch["quotes"][ETF])

    # 同一晚重跑:没有新的配对,参数没变就不发新快照
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    assert _kinds(data_dir) == kinds and store.load_snapshot()[0]["generation"] == 2

    capsys.readouterr()
    assert cl.cmd_verify(_args(data_dir, replay=True)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["result"] == "ok" and report["ledger"]["records"] == 8
    assert report["snapshots"] == {"generations": 2, "current": 2} and report["orphans"] == []
    assert report["histories"] == {"funds": 2, "factors": len(store.load_factor_history())}
    assert report["replay"] == {"checked": 2, "mismatched": [], "mismatch_count": 0}
    assert cl.cmd_status(_args(data_dir)) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["last_batch"] == "2026-11-18" and status["records"] == kinds and status["switch"] == "record"


def test_domestic_nightly_upgrades_legacy_history_once_without_replaying_old_labels(lab):
    store, clock = LabStore(lab.data_dir), lab.clock
    old_day, mutual = "2026-11-09", "968996"
    store.ledger().append([("nav_obs", {"rows": [[mutual, old_day, 0.4, cl.pairing.LABEL_WINDOW, None]]})],
                          now=clock())
    # 旧版训练文件已补过分红，记录层仍保留当时的旧值。
    original = {mutual: {old_day: 0.8}, "100001": {old_day: 0.2}}
    store.save_nav_history(original, clock())
    assert store.load_nav_checkpoint() == (original, None)
    args = _args(lab.data_dir, no_network=True)
    assert cl.cmd_nightly(args, clock=clock) == 0
    assert store.load_nav_checkpoint() == (original, None)
    args.execute = True
    assert cl.cmd_nightly(args, clock=clock) == 0
    history, cursor = store.load_nav_checkpoint()
    observations = [row for row in _records(lab.data_dir) if row["kind"] == "nav_obs"]
    assert len(observations) == 2 and cursor == observations[-1]["seq"]
    assert history[mutual] == original[mutual]
    assert history["100001"] == {old_day: 0.2, "2026-11-17": _fund_rate("100001", "2026-11-17")}
    assert cl.cmd_nightly(args, clock=clock) == 0
    assert LabStore(lab.data_dir).load_nav_checkpoint() == (history, cursor)
    assert _kinds(lab.data_dir)["nav_obs"] == 2


def test_switch_off_and_dry_run_write_nothing(lab, monkeypatch, capsys):
    data_dir, clock = lab.data_dir, lab.clock
    monkeypatch.delenv(cl.SWITCH_ENV)
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "dry_run" and out["switch"] == "off" and out["funds"] == 2
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "dry_run"
    assert lab.calls["kline"] == 0 and lab.calls["lsjz"] == 0          # 试运行不联网
    monkeypatch.setenv(cl.SWITCH_ENV, "1")                               # 只有 record 才算开
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    monkeypatch.setenv(cl.SWITCH_ENV, cl.SWITCH_RECORD)
    clock.set(2026, 11, 18, 15, 6)
    assert cl.cmd_capture(_args(data_dir), clock=clock) == 0             # 开关开着但没加 --execute
    assert not (data_dir / "candidate_lab").exists()
    assert not (data_dir / "candidate_lab_head.json").exists()


def test_capture_only_runs_inside_the_window_on_trading_days(lab, capsys):
    data_dir, clock = lab.data_dir, lab.clock
    for moment, expected in (((2026, 11, 18, 15, 1), "outside_window"), ((2026, 11, 18, 15, 30), "outside_window"),
                             ((2026, 11, 21, 15, 5), "not_trading_day"), ((2026, 10, 1, 15, 5), "not_trading_day")):
        clock.set(*moment)
        assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
        assert json.loads(capsys.readouterr().out)["result"] == expected
    assert lab.calls["quotes"] == 0 and not (data_dir / "candidate_lab").exists()


def test_capture_refuses_when_quotes_are_mostly_missing_or_arrive_late(lab, monkeypatch):
    data_dir, clock = lab.data_dir, lab.clock
    clock.set(2026, 11, 18, 15, 5)
    good_quotes = cl.fetch_quotes
    monkeypatch.setattr(cl, "fetch_quotes", lambda session, codes: ({}, {"received": 0, "codes": len(codes)}))
    with pytest.raises(cl.InputError, match="合格的收盘报价只有 0 /"):
        cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    assert _kinds(data_dir) == {}

    def slow_quotes(session, codes):
        quotes, meta = good_quotes(session, codes)
        clock.set(2026, 11, 18, 15, 30)
        return quotes, meta

    clock.set(2026, 11, 18, 15, 29)
    monkeypatch.setattr(cl, "fetch_quotes", slow_quotes)
    with pytest.raises(cl.InputError, match="已出采样窗口"):
        cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    assert _kinds(data_dir) == {}


def test_capture_without_snapshot_records_only_the_unit_control(lab):
    data_dir, clock = lab.data_dir, lab.clock
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    rows = _records(data_dir)
    assert rows[0]["body"]["params"] == {"usable": False, "reason": "no_snapshot:missing", "generation": 0}
    equity = rows[1]["body"]
    assert equity["preds"] == {"lab_track_unit": 2.0} and equity["status"] == "diagnostic"   # 没回填:准入事实未知
    assert equity["reasons"] == ["daily_disclosure_unknown", "possible_build_up"]


def test_nightly_without_network_leaves_base_check_unavailable(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    _write_cache(data_dir, paired_day="2026-11-18", official=_official())
    clock.set(2026, 11, 18, 23, 50)
    lsjz_calls = lab.calls["lsjz"]
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    assert lab.calls["lsjz"] == lsjz_calls
    pair = next(row["body"] for row in _records(data_dir) if row["kind"] == "fund_pair" and row["body"]["code"] == "100001")
    assert pair["base_check"] == "unavailable"
    assert pair["excluded"] == {"lab_track_unit": "base_check_unavailable", "lab_track_beta": "base_check_unavailable"}


def test_nightly_registers_a_gap_for_a_missed_trading_day(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 19, 23, 50)                                      # 11-19 没有采样
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    gaps = [row["body"] for row in _records(data_dir) if row["kind"] == "gap"]
    assert gaps == [{"schema": 1, "date": "2026-11-19", "reason": "no_capture_batch"}]
    clock.set(2026, 11, 19, 23, 55)
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    assert sum(1 for row in _records(data_dir) if row["kind"] == "gap") == 1


def test_funds_added_after_backfill_get_their_history_topped_up(lab, capsys):
    """回填之后才加进来的老基金:每晚补历史净值和新锚的日线,不用等 60 个交易日。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    funds_path = data_dir / "users" / "u1" / "funds.json"
    funds = json.loads(funds_path.read_text(encoding="utf-8"))
    funds["funds"].append({"code": "100008", "name": "测试中证500ETF联接A"})
    funds_path.write_text(json.dumps(funds, ensure_ascii=False), encoding="utf-8")
    cache_path = data_dir / "quant_engine_cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache["100008"] = {"strategy": {"algo_id": "INDEX", "anchor": "sh510500"}, "error_history": []}
    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    store = LabStore(data_dir)
    assert "100008" not in store.load_nav_history() and "sh510500" not in store.load_factor_history()

    capsys.readouterr()
    clock.set(2026, 11, 17, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    assert json.loads(capsys.readouterr().out)["topped_up_funds"] == []          # 不联网时不补
    assert "100008" not in store.load_snapshot()[0]["funds"]

    clock.set(2026, 11, 17, 23, 55)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    assert json.loads(capsys.readouterr().out)["topped_up_funds"] == ["100008"]
    assert len(store.load_nav_history()["100008"]) == 160
    assert len(store.load_factor_history()["sh510500"]) >= 150
    assert set(store.load_snapshot()[0]["funds"]["100008"]) == {"lab_track_beta", "lab_combo_core", "lab_combo_ext"}

    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    row = next(r["body"] for r in _records(data_dir) if r["kind"] == "fund_prediction" and r["body"]["code"] == "100008")
    assert row["status"] == "eligible" and len(row["preds"]) == 4


def test_half_written_batch_is_set_aside_and_the_day_is_captured_again(lab, capsys):
    """上次采样只落盘了批次那一条、链头没更新:不能当成「当天已采过」,要另存拿掉后重新采。"""
    from core.candidate_lab.chainlog import record_hash

    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    ledger = LabStore(data_dir).ledger()
    head = ledger.read_head()
    body = {"schema": 1, "target_date": "2026-11-18", "funds": 2}
    row = {"seq": head["seq"] + 1, "prev": head["hash"], "ts": "2026-11-18T07:05:00.000000Z", "kind": "batch", "body": body}
    row["hash"] = record_hash(row["seq"], row["prev"], row["ts"], row["kind"], body)
    with (ledger.directory / head["segment"]).open("ab") as handle:
        handle.write(json.dumps(row).encode("utf-8") + b"\n")
    capsys.readouterr()
    clock.set(2026, 11, 18, 15, 12)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    captured = capsys.readouterr()
    assert "没提交的内容已另存" in captured.err and '"result": "captured"' in captured.out
    assert [r["kind"] for r in _records(data_dir)] == ["snapshot", "batch", "fund_prediction", "fund_prediction"]
    assert len(ledger.orphans()) == 1 and LabStore(data_dir).ledger().verify()["records"] == 4


def test_ledger_tail_rewritten_with_a_fresh_hash_blocks_capture_and_backfill(lab):
    """最后一条被等长改写并重算了它自己的校验值、两份链头都没动:任何写入口都要在写之前发现。"""
    from core.candidate_lab.chainlog import record_hash

    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    ledger = LabStore(data_dir).ledger()
    segment = ledger.segments()[0]
    row = json.loads(segment.read_bytes())
    row["body"]["trained_funds"] = 9 if row["body"]["trained_funds"] != 9 else 8
    row["hash"] = record_hash(row["seq"], row["prev"], row["ts"], row["kind"], row["body"])
    forged = json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    assert len(forged) == segment.stat().st_size
    segment.write_bytes(forged)
    clock.set(2026, 11, 18, 15, 5)
    with pytest.raises(ChainError):
        cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    with pytest.raises(ChainError):
        cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 23, 50)
    with pytest.raises(ChainError):
        cl.cmd_nightly(_args(data_dir, execute=True), clock=clock)
    assert segment.read_bytes() == forged and ledger.orphans() == []


def test_quotes_that_have_not_reached_the_close_do_not_use_up_the_day(lab, monkeypatch, capsys):
    """15:05 行情还停在 14:59:这次不写;15:12 行情到了收盘,照常采。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    good_quotes = cl.fetch_quotes

    def early_quotes(session, codes):
        quotes, meta = good_quotes(session, codes)
        return {code: dict(quote, time="1459") for code, quote in quotes.items()}, meta

    monkeypatch.setattr(cl, "fetch_quotes", early_quotes)
    clock.set(2026, 11, 18, 15, 5)
    with pytest.raises(cl.InputError, match="合格的收盘报价只有 0 /"):
        cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    assert _kinds(data_dir) == {"snapshot": 1}
    monkeypatch.setattr(cl, "fetch_quotes", good_quotes)
    capsys.readouterr()
    clock.set(2026, 11, 18, 15, 12)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    assert '"result": "captured"' in capsys.readouterr().out
    assert _kinds(data_dir) == {"snapshot": 1, "batch": 1, "fund_prediction": 2}


def test_fund_removed_after_capture_is_still_paired_and_watched_for_revisions(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    funds_path = data_dir / "users" / "u1" / "funds.json"
    funds = json.loads(funds_path.read_text(encoding="utf-8"))
    funds["funds"] = [row for row in funds["funds"] if row["code"] != "100001"]      # 采样之后移出账户
    funds_path.write_text(json.dumps(funds, ensure_ascii=False), encoding="utf-8")
    _write_cache(data_dir, paired_day="2026-11-18", official=_official())
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    pairs = {r["body"]["code"]: r["body"] for r in _records(data_dir) if r["kind"] == "fund_pair"}
    assert pairs["100001"]["status"] == "eligible" and pairs["100001"]["official"] == 3.5
    assert "100001" not in LabStore(data_dir).load_snapshot()[0]["funds"]            # 不再给它学新参数
    # 第二天官方值被修订:生产配对链不改写,官方窗口变了
    _write_cache(data_dir, paired_day="2026-11-18", official=_official(), revised={"100001": 3.6})
    clock.set(2026, 11, 19, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    revisions = [r["body"] for r in _records(data_dir) if r["kind"] == "pair_revision"]
    assert revisions == [{"schema": 1, "code": "100001", "date": "2026-11-18", "old": 3.5, "new": 3.6,
                          "label_source": "official_window"}]


def test_empty_universe_does_not_stop_pairing_of_frozen_predictions(lab, capsys):
    """最后一只参评基金也被移走之后:每晚任务照常给已冻结的预测配对,采样报「没有基金」而不是失败。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    (data_dir / "users" / "u1" / "funds.json").write_text(json.dumps({"funds": []}), encoding="utf-8")
    _write_cache(data_dir, paired_day="2026-11-18", official=_official())
    capsys.readouterr()
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["records"]["fund_pair"] == 2 and summary["trained_funds"] == 0
    assert summary["snapshot"] == "nothing_trained" and summary["kline_requests"] == 0
    pairs = {r["body"]["code"]: r["body"]["status"] for r in _records(data_dir) if r["kind"] == "fund_pair"}
    assert pairs == {"100001": "eligible", "100002": "eligible"}
    clock.set(2026, 11, 19, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "no_funds"
    assert sum(1 for r in _records(data_dir) if r["kind"] == "batch") == 1


def test_training_refuses_to_continue_on_a_fallback_or_swapped_snapshot(lab):
    """当前参数快照损坏、只能回退到上一代,而上一代又被换过:不能在这个现场上继续训练、发布新一代。"""
    import gzip

    from core.candidate_lab import contract

    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    _write_cache(data_dir, paired_day="2026-11-18", official=_official())
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0          # 发布第 2 代
    store = LabStore(data_dir)
    first, second = store.params_dir / "gen-000001.json.gz", store.params_dir / "gen-000002.json.gz"
    swapped = json.loads(gzip.decompress(first.read_bytes()))
    swapped["funds"]["100001"]["lab_combo_core"]["weights"] = {ETF: 0.35}
    swapped["digest"] = contract.digest({key: value for key, value in swapped.items() if key != "digest"})
    first.write_bytes(gzip.compress(json.dumps(swapped).encode("utf-8")))           # 第 1 代被换掉(自身摘要自洽)
    second.write_bytes(b"broken")                                                   # 第 2 代损坏
    assert store.load_snapshot()[1].startswith("fallback_previous:")
    records_before = len(_records(data_dir))
    clock.set(2026, 11, 19, 23, 50)
    with pytest.raises(cl.StoreError):
        cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock)
    with pytest.raises(cl.StoreError):
        cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    assert store.generations_on_disk() == [1, 2] and len(_records(data_dir)) == records_before
    assert cl.main(["--data-dir", str(data_dir), "verify"]) == cl.EXIT_STORE         # 巡检同样报不一致


def test_registered_snapshots_without_a_pointer_block_training(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    (LabStore(data_dir).params_dir / "current.json").unlink()
    clock.set(2026, 11, 18, 23, 50)
    records_before = len(_records(data_dir))
    with pytest.raises(cl.StoreError, match="当前参数指针"):
        cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock)
    assert len(_records(data_dir)) == records_before                              # 对不上的现场上什么都不追加


def test_params_of_the_old_anchor_are_not_used_after_an_anchor_change(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    _write_cache(data_dir, anchors={"100001": "sh000905"})                           # 回填之后换了锚
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    equity = next(r["body"] for r in _records(data_dir) if r["kind"] == "fund_prediction" and r["body"]["code"] == "100001")
    assert equity["anchor"] == "sh000905" and set(equity["preds"]) == {"lab_track_unit"}
    assert set(equity["skipped"].values()) == {"params_anchor_mismatch"}
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True), clock=clock) == 0           # 当晚按新锚重新训练
    params = LabStore(data_dir).load_snapshot()[0]["funds"]["100001"]
    assert {spec["anchor"] for spec in params.values()} == {"sh000905"}


def test_snapshot_published_but_not_registered_is_ignored_until_the_next_job_registers_it(lab, capsys):
    """上次任务在「发布参数快照」和「登记进账本」之间中断:采样不用它;下一次每晚任务先补登记。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    current = store.load_snapshot()[0]
    body = {key: current[key] for key in ("train_cutoff", "funds", "rejected", "inputs")}
    orphan = store.publish_snapshot(body, clock())                                   # 第 2 代只发布、没登记
    assert orphan["generation"] == 2
    with pytest.raises(cl.StoreError, match="没登记过的参数快照"):
        cl.cmd_verify(_args(data_dir))
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0
    batch = next(r["body"] for r in _records(data_dir) if r["kind"] == "batch")
    assert batch["params"]["reason"] == "snapshot_not_registered" and not batch["params"]["usable"]
    clock.set(2026, 11, 18, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    registrations = [r["body"] for r in _records(data_dir) if r["kind"] == "snapshot"]
    assert [(r["generation"], r.get("source")) for r in registrations][:2] == [(1, "backfill"), (2, "late_registration")]
    capsys.readouterr()
    assert cl.cmd_verify(_args(data_dir, replay=True)) == 0


def _snapshot_body(store):
    current = store.load_snapshot()[0]
    return {key: current[key] for key in ("train_cutoff", "funds", "rejected", "inputs")}


def test_generation_file_written_before_the_pointer_switched_is_set_aside(lab, capsys):
    """发布的提交点是指针的切换:代次文件落盘了、指针还没切过去,这份参数没有发布过,训练前另存出去。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    pointer = (store.params_dir / "current.json").read_bytes()
    store.publish_snapshot(_snapshot_body(store), clock())                          # 第 2 代落盘并切了指针
    (store.params_dir / "current.json").write_bytes(pointer)                         # 模拟:指针还没切过去
    assert store.generations_on_disk() == [1, 2]
    with pytest.raises(cl.StoreError, match="没登记过的参数快照"):
        cl.cmd_verify(_args(data_dir))
    capsys.readouterr()
    clock.set(2026, 11, 17, 23, 50)
    assert cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock) == 0
    assert "第 2 代参数文件没有发布完" in capsys.readouterr().err
    assert store.generations_on_disk() == [1] and len(list(store.params_dir.glob("orphan-gen-000002-*.json.gz"))) == 1
    assert cl.cmd_verify(_args(data_dir)) == 0


def test_first_generation_file_without_a_pointer_is_set_aside_before_anything_is_appended(lab, capsys):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    gen1 = (store.params_dir / "gen-000001.json.gz").read_bytes()
    # 另起一个空的现场:只有第 1 代的文件,没有指针,记录层里也没有登记
    fresh = lab.data_dir.parent / "fresh"
    (fresh / "users" / "u1").mkdir(parents=True)
    (fresh / "users" / "u1" / "funds.json").write_bytes((data_dir / "users" / "u1" / "funds.json").read_bytes())
    (fresh / "quant_engine_cache.json").write_bytes((data_dir / "quant_engine_cache.json").read_bytes())
    fresh_store = LabStore(fresh)
    fresh_store.save_nav_history(store.load_nav_history(), clock())
    fresh_store.save_factor_history(store.load_factor_history(), clock())
    fresh_store.params_dir.mkdir(parents=True)
    (fresh_store.params_dir / "gen-000001.json.gz").write_bytes(gen1)
    capsys.readouterr()
    clock.set(2026, 11, 17, 23, 50)
    assert cl.cmd_nightly(_args(fresh, execute=True, no_network=True), clock=clock) == 0
    assert "第 1 代参数文件没有发布完" in capsys.readouterr().err
    assert fresh_store.generations_on_disk() == [1] and fresh_store.load_snapshot()[1] == "current"
    kinds = [row["kind"] for row in fresh_store.ledger().iter_records()]
    assert kinds.count("snapshot") == 1 and cl.cmd_verify(_args(fresh)) == 0


def test_pointer_moved_back_to_an_earlier_registered_generation_blocks_training(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    pointer = (store.params_dir / "current.json").read_bytes()
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    _write_cache(data_dir, paired_day="2026-11-18", official=_official())
    clock.set(2026, 11, 18, 23, 50)
    cl.cmd_nightly(_args(data_dir, execute=True), clock=clock)                       # 登记第 2 代
    (store.params_dir / "current.json").write_bytes(pointer)                         # 指针被改回第 1 代
    records_before = len(_records(data_dir))
    clock.set(2026, 11, 19, 23, 50)
    with pytest.raises(cl.StoreError, match="当前参数指针与最后登记的参数快照不一致"):
        cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock)
    assert len(_records(data_dir)) == records_before and store.generations_on_disk() == [1, 2]


def test_late_registration_only_accepts_the_generation_right_after_the_last_registered_one(lab):
    """记录层里一代都没登记过,磁盘上的指针却指着第 2 代:不能直接补登记。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    store.publish_snapshot(_snapshot_body(store), clock())                          # 第 2 代:发布了、没登记
    fresh = lab.data_dir.parent / "fresh"
    (fresh / "users" / "u1").mkdir(parents=True)
    (fresh / "users" / "u1" / "funds.json").write_bytes((data_dir / "users" / "u1" / "funds.json").read_bytes())
    (fresh / "quant_engine_cache.json").write_bytes((data_dir / "quant_engine_cache.json").read_bytes())
    fresh_store = LabStore(fresh)
    fresh_store.params_dir.mkdir(parents=True)
    for name in ("gen-000001.json.gz", "gen-000002.json.gz", "current.json"):
        (fresh_store.params_dir / name).write_bytes((store.params_dir / name).read_bytes())
    clock.set(2026, 11, 17, 23, 50)
    with pytest.raises(cl.StoreError, match="不是紧接着最后登记的那一代"):
        cl.cmd_nightly(_args(fresh, execute=True, no_network=True), clock=clock)
    assert list(fresh_store.ledger().iter_records()) == []


def _scene_with_both_unfinished_publishes(lab):
    """第 1 代已登记;第 2 代发布了、还没登记(等补登记);第 3 代文件落盘、指针没切过去(等另存)。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    store.publish_snapshot(_snapshot_body(store), clock())
    pointer = (store.params_dir / "current.json").read_bytes()
    store.publish_snapshot(_snapshot_body(store), clock())
    (store.params_dir / "current.json").write_bytes(pointer)
    assert store.generations_on_disk() == [1, 2, 3] and store.current_pointer()["generation"] == 2
    return store


def _scene_fingerprint(store):
    """账本的链头与条数、params 目录里每个文件的名字与内容:关口失败前后必须一模一样。"""
    ledger = store.ledger()
    files = {path.name: path.read_bytes() for path in sorted(store.params_dir.iterdir())}
    return ledger.read_head(), len(list(ledger.iter_records())), files


def _rewrite_generation(store, generation, change):
    """改一代参数文件的内容并让它自身的摘要自洽,返回改后的快照。"""
    import gzip

    from core.candidate_lab import contract

    path = store.params_dir / f"gen-{generation:06d}.json.gz"
    snapshot = json.loads(gzip.decompress(path.read_bytes()))
    change(snapshot)
    snapshot["digest"] = contract.digest({key: value for key, value in snapshot.items() if key != "digest"})
    path.write_bytes(gzip.compress(json.dumps(snapshot).encode("utf-8")))
    return snapshot


def test_both_unfinished_publishes_are_tidied_once_the_whole_scene_checks_out(lab, capsys):
    store = _scene_with_both_unfinished_publishes(lab)
    capsys.readouterr()
    lab.clock.set(2026, 11, 17, 23, 50)
    assert cl.cmd_nightly(_args(lab.data_dir, execute=True, no_network=True), clock=lab.clock) == 0
    log = capsys.readouterr().err
    assert "第 3 代参数文件没有发布完" in log and "第 2 代参数快照上次发布后没来得及登记,已补登记" in log
    assert store.generations_on_disk() == [1, 2]
    assert len(list(store.params_dir.glob("orphan-gen-000003-*.json.gz"))) == 1
    registrations = [(r["body"]["generation"], r["body"].get("source"))
                     for r in _records(lab.data_dir) if r["kind"] == "snapshot"]
    assert registrations == [(1, "backfill"), (2, "late_registration")]
    assert cl.cmd_verify(_args(lab.data_dir)) == 0


@pytest.mark.parametrize("damage", ["missing", "unreadable", "swapped"])
def test_failed_training_gate_leaves_the_ledger_and_snapshot_files_untouched(lab, damage):
    """有一代等着补登记、有一代等着另存,而更早登记过的一代坏了:关口报错,而且什么都没动。

    先补登记再报错的话,失败的任务也改了账本,采样就会开始用那份刚补登记的参数。
    """
    store = _scene_with_both_unfinished_publishes(lab)
    first = store.params_dir / "gen-000001.json.gz"
    if damage == "missing":
        first.unlink()
    elif damage == "unreadable":
        first.write_bytes(b"broken")
    else:
        _rewrite_generation(store, 1, lambda snapshot: snapshot.update(train_cutoff="2026-11-16"))
    before = _scene_fingerprint(store)
    lab.clock.set(2026, 11, 17, 23, 50)
    with pytest.raises(cl.StoreError):
        cl.cmd_nightly(_args(lab.data_dir, execute=True, no_network=True), clock=lab.clock)
    with pytest.raises(cl.StoreError):
        cl.cmd_backfill(_args(lab.data_dir, execute=True), clock=lab.clock)
    assert _scene_fingerprint(store) == before
    assert sorted(cl._registered_snapshots(store.ledger())) == [1]
    lab.clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(lab.data_dir, execute=True), clock=lab.clock) == 0
    batch = next(r["body"] for r in _records(lab.data_dir) if r["kind"] == "batch")
    assert batch["params"]["reason"] == "snapshot_not_registered" and not batch["params"]["usable"]


def test_late_registration_is_not_written_when_an_earlier_generation_was_never_registered(lab):
    """记录层只登记过第 2 代,磁盘上却还有第 1 代,指针指着没登记的第 3 代:不能先补登记第 3 代再报错。"""
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    second = store.publish_snapshot(_snapshot_body(store), clock())
    store.publish_snapshot(_snapshot_body(store), clock())                          # 第 3 代:发布了、没登记
    fresh = lab.data_dir.parent / "fresh"
    (fresh / "users" / "u1").mkdir(parents=True)
    (fresh / "users" / "u1" / "funds.json").write_bytes((data_dir / "users" / "u1" / "funds.json").read_bytes())
    (fresh / "quant_engine_cache.json").write_bytes((data_dir / "quant_engine_cache.json").read_bytes())
    fresh_store = LabStore(fresh)
    fresh_store.params_dir.mkdir(parents=True)
    for name in ("gen-000001.json.gz", "gen-000002.json.gz", "gen-000003.json.gz", "current.json"):
        (fresh_store.params_dir / name).write_bytes((store.params_dir / name).read_bytes())
    fresh_store.ledger().append([cl._snapshot_record(second)], now=clock())
    before = _scene_fingerprint(fresh_store)
    clock.set(2026, 11, 17, 23, 50)
    with pytest.raises(cl.StoreError, match="没登记过的参数快照"):
        cl.cmd_nightly(_args(fresh, execute=True, no_network=True), clock=clock)
    assert _scene_fingerprint(fresh_store) == before
    assert sorted(cl._registered_snapshots(fresh_store.ledger())) == [2]


def test_malformed_snapshot_waiting_for_registration_is_refused_before_anything_changes(lab):
    """等着补登记的那一代缺了登记要用的字段(自身摘要、指针都自洽):按结构不对拒绝,不另存、不追加。"""
    store = _scene_with_both_unfinished_publishes(lab)
    snapshot = _rewrite_generation(store, 2, lambda snapshot: snapshot.pop("contract_digest"))
    (store.params_dir / "current.json").write_text(json.dumps(
        {"generation": 2, "digest": snapshot["digest"], "created_at": snapshot["created_at"]}), encoding="utf-8")
    before = _scene_fingerprint(store)
    lab.clock.set(2026, 11, 17, 23, 50)
    with pytest.raises(cl.StoreError, match="结构不对"):
        cl.cmd_nightly(_args(lab.data_dir, execute=True, no_network=True), clock=lab.clock)
    assert _scene_fingerprint(store) == before


def test_verify_fails_on_any_damaged_or_swapped_registered_snapshot(lab, capsys):
    """巡检要核对全部登记过的参数快照,不只是被预测引用过的那些。"""
    import gzip

    from core.candidate_lab import contract

    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)                      # 第 1 代:还没有任何预测引用它
    store = LabStore(data_dir)
    path = store.params_dir / "gen-000001.json.gz"
    original = path.read_bytes()
    path.write_bytes(b"no")
    with pytest.raises(cl.StoreError):
        cl.cmd_verify(_args(data_dir, replay=True))
    assert cl.main(["--data-dir", str(data_dir), "verify", "--replay"]) == cl.EXIT_STORE

    snapshot = json.loads(gzip.decompress(original))                                 # 内容、自身摘要、当前指针一起换掉
    snapshot["funds"]["100001"]["lab_track_beta"]["beta"] = 1.5
    snapshot["digest"] = contract.digest({key: value for key, value in snapshot.items() if key != "digest"})
    path.write_bytes(gzip.compress(json.dumps(snapshot).encode("utf-8")))
    pointer = store.params_dir / "current.json"
    pointer_before = pointer.read_bytes()
    pointer.write_text(json.dumps({"generation": 1, "digest": snapshot["digest"], "created_at": snapshot["created_at"]}),
                       encoding="utf-8")
    assert store.load_snapshot()[1] == "current"                                     # 自己看自己是一致的
    with pytest.raises(cl.StoreError, match="登记的摘要不一致"):
        cl.cmd_verify(_args(data_dir))
    clock.set(2026, 11, 18, 15, 5)
    assert cl.cmd_capture(_args(data_dir, execute=True), clock=clock) == 0           # 采样也不用这份被换掉的参数
    batch = next(r["body"] for r in _records(data_dir) if r["kind"] == "batch")
    assert batch["params"]["reason"] == "snapshot_not_registered"
    clock.set(2026, 11, 18, 23, 50)
    with pytest.raises(cl.StoreError, match="登记的摘要不一致"):                      # 每晚任务也拒绝在它上面继续
        cl.cmd_nightly(_args(data_dir, execute=True, no_network=True), clock=clock)

    path.write_bytes(original)
    pointer.write_bytes(pointer_before)
    pointer.unlink()                                                                 # 指针不见了
    with pytest.raises(cl.StoreError, match="当前参数指针"):
        cl.cmd_verify(_args(data_dir))
    pointer.write_bytes(pointer_before)
    capsys.readouterr()
    assert cl.cmd_verify(_args(data_dir)) == 0


def test_replay_detects_params_or_records_that_no_longer_reproduce_the_prediction(lab, capsys):
    """按记录重放:行情 + 所用代次的参数必须算出记下来的同一组预测;参数文件被换掉会被发现。"""
    import gzip

    from core.candidate_lab import contract

    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    capsys.readouterr()
    assert cl.cmd_verify(_args(data_dir, replay=True)) == 0
    assert json.loads(capsys.readouterr().out)["replay"]["checked"] == 2

    path = LabStore(data_dir).params_dir / "gen-000001.json.gz"
    original = path.read_bytes()
    snapshot = json.loads(gzip.decompress(original))
    snapshot["funds"]["100001"]["lab_track_beta"]["beta"] = 1.5
    path.write_bytes(gzip.compress(json.dumps(snapshot).encode("utf-8")))
    with pytest.raises(cl.StoreError):                               # 摘要对不上:直接拒绝
        cl.cmd_verify(_args(data_dir, replay=True))

    body = {key: value for key, value in snapshot.items() if key != "digest"}
    snapshot["digest"] = contract.digest(body)                       # 连摘要一起改:与批次里记的摘要不一致
    path.write_bytes(gzip.compress(json.dumps(snapshot).encode("utf-8")))
    with pytest.raises(cl.StoreError, match="登记的摘要不一致"):
        cl.cmd_verify(_args(data_dir, replay=True))
    path.write_bytes(original)
    capsys.readouterr()
    assert cl.cmd_verify(_args(data_dir, replay=True)) == 0

    def drifted(batch, fund, funds):
        return {"anchor_input": fund["anchor_input"], "anchor_rate": fund["anchor_rate"], "preds": {}, "skipped": {}}

    capsys.readouterr()
    lab_capture = cl.capture.recompute
    cl.capture.recompute = drifted                                   # 模拟:算法代码与记录时不再一致
    try:
        assert cl.cmd_verify(_args(data_dir, replay=True)) == cl.EXIT_STORE
    finally:
        cl.capture.recompute = lab_capture
    report = json.loads(capsys.readouterr().out)
    assert report["result"] == "replay_mismatch" and report["replay"]["mismatch_count"] == 2


def test_tampered_ledger_stops_every_write(lab):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    clock.set(2026, 11, 18, 15, 5)
    cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    segment = LabStore(data_dir).ledger().segments()[0]
    before = segment.read_bytes().replace(b'"lab_track_unit":2.0', b'"lab_track_unit":2.5')
    segment.write_bytes(before)
    clock.set(2026, 11, 18, 23, 50)
    with pytest.raises(ChainError):
        cl.cmd_nightly(_args(data_dir, execute=True), clock=clock)
    with pytest.raises(ChainError):
        cl.cmd_verify(_args(data_dir))
    assert segment.read_bytes() == before                                 # 不截断、不重建
    assert LabStore(data_dir).load_snapshot()[0]["generation"] == 1


def test_backfill_aborts_without_writing_when_too_many_sources_fail(lab, monkeypatch):
    data_dir, clock = lab.data_dir, lab.clock

    def broken(session, fund_code, page):
        raise cl.InputError("HTTP 500")

    monkeypatch.setattr(cl, "fetch_lsjz_page", broken)
    with pytest.raises(cl.InputError, match="回填失败过多"):
        cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    store = LabStore(data_dir)
    assert store.load_nav_history() == {} and store.load_factor_history() == {}
    assert store.load_snapshot() == (None, "missing") and _kinds(data_dir) == {}


def test_rerunning_backfill_with_unchanged_history_does_not_publish_a_new_generation(lab, capsys):
    data_dir, clock = lab.data_dir, lab.clock
    cl.cmd_backfill(_args(data_dir, execute=True), clock=clock)
    capsys.readouterr()
    assert cl.cmd_backfill(_args(data_dir, execute=True), clock=clock) == 0
    assert json.loads(capsys.readouterr().out)["snapshot"] == "unchanged"
    assert LabStore(data_dir).generations_on_disk() == [1] and _kinds(data_dir) == {"snapshot": 1}


def test_backfill_respects_existing_exclusions_without_changing_history(lab, monkeypatch):
    assert cl.cmd_backfill(_args(lab.data_dir, execute=True), clock=lab.clock) == 0
    store = LabStore(lab.data_dir)
    history = store.load_factor_history()
    code, day = next((c, d) for c, rows in history.items() for d, value in rows.items() if value is not None)
    state = cl.second_source.empty_state()
    state["excluded"][code] = {day: {"primary": 1.0, "secondary": 2.0}}
    store.save_second_source(state, lab.clock())
    monkeypatch.setenv(cl.SECOND_SOURCE_ENV, cl.SECOND_SOURCE_CHECK)
    from core.candidate_lab import nightly
    original = nightly.train
    inputs = []

    def capture_training(*args):
        inputs.append(args[-2][code][day])
        return original(*args)

    monkeypatch.setattr(nightly, "train", capture_training)
    assert cl.cmd_backfill(_args(lab.data_dir, execute=True), clock=lab.clock) == 0
    assert inputs == [None]
    assert store.load_factor_history()[code][day] == history[code][day]


def test_backfill_keeps_values_that_are_already_stored(lab):
    data_dir, clock = lab.data_dir, lab.clock
    store = LabStore(data_dir)
    store.save_nav_history({"100001": {"2026-11-17": 9.99}}, clock())
    assert cl.cmd_backfill(_args(data_dir, execute=True, pages=2), clock=clock) == 0
    history = store.load_nav_history()["100001"]
    assert history["2026-11-17"] == 9.99 and len(history) == 40


def test_a_running_job_makes_the_next_one_exit_busy(lab):
    data_dir, clock = lab.data_dir, lab.clock
    clock.set(2026, 11, 18, 15, 5)
    with LabStore(data_dir).job_lock():
        with pytest.raises(JobBusy):
            cl.cmd_capture(_args(data_dir, execute=True), clock=clock)
    assert _kinds(data_dir) == {}


@pytest.mark.parametrize("error, code", [
    (cl.InputError("x"), cl.EXIT_INPUT), (NotImplementedError("calendar"), cl.EXIT_INPUT),
    (ChainError("x"), cl.EXIT_STORE), (cl.StoreError("x"), cl.EXIT_STORE), (JobBusy("x"), cl.EXIT_BUSY),
])
def test_main_maps_failures_to_exit_codes(lab, monkeypatch, capsys, error, code):
    def boom(args):
        raise error

    monkeypatch.setattr(cl, "cmd_status", boom)
    assert cl.main(["--data-dir", str(lab.data_dir), "status"]) == code
    assert "candidate_lab:" in capsys.readouterr().err


def test_main_runs_read_only_commands_against_an_empty_store(lab, capsys):
    assert cl.main(["--data-dir", str(lab.data_dir), "verify"]) == 0
    assert json.loads(capsys.readouterr().out)["ledger"]["records"] == 0
    assert cl.main(["--data-dir", str(lab.data_dir), "status"]) == 0
    assert not (lab.data_dir / "candidate_lab").exists()


def test_bars_that_skip_a_trading_day_are_not_written_and_remove_what_was_written(lab, monkeypatch):
    """日线里某一天的上一行不是上一个交易日(中间停牌):这一天的「涨跌」是几天的累计,不写;以前写过的拿掉。"""
    data_dir, clock = lab.data_dir, lab.clock
    store = LabStore(data_dir)
    fake = cl.fetch_kline_rates
    days = sorted(fake(None, "sh000300", 60))
    gap_day, kept_day = days[-5], days[-6]

    def with_a_gap(session, qt_code, count):
        rates = fake(session, qt_code, count)
        if qt_code == "sh000300":
            rates[gap_day] = None
        return rates

    monkeypatch.setattr(cl, "fetch_kline_rates", with_a_gap)
    store.save_factor_history({"sh000300": {gap_day: 9.99, kept_day: 8.88}}, clock())     # 以前的版本写进去的
    assert cl.cmd_backfill(_args(data_dir, execute=True), clock=clock) == 0
    history = store.load_factor_history()
    assert history["sh000300"][gap_day] is None and history["sh000300"][kept_day] == 8.88   # 能用的日子仍然不覆盖
    assert len(history["sh000300"]) > 100 and history[ETF][gap_day] is not None
    # 每晚补缺口走的是同一个并入函数
    rows = {gap_day: 1.0}
    cl.merge_kline_rates(rows, {gap_day: None, kept_day: 0.3})
    assert rows == {gap_day: None, kept_day: 0.3}


def test_backfill_marks_unusable_days_even_for_a_code_with_no_usable_bar(lab, monkeypatch):
    """日线一天能用的都没有:这个因子算回填失败,但日线说明不能用的日子照样标成空,旧值不留。"""
    data_dir, clock = lab.data_dir, lab.clock
    store = LabStore(data_dir)
    fake = cl.fetch_kline_rates
    days = sorted(fake(None, "sh000300", 60))
    monkeypatch.setattr(cl, "fetch_kline_rates",
                        lambda s, code, count: dict.fromkeys(fake(s, code, count)) if code == "sh000300" else fake(s, code, count))
    store.save_factor_history({"sh000300": {days[-3]: 9.99}}, clock())
    assert cl.cmd_backfill(_args(data_dir, execute=True), clock=clock) == 0
    assert store.load_factor_history()["sh000300"][days[-3]] is None
