"""按基金代码的展示开关(v1.15.2):主服务只读、读不懂即全关;写入只走脚本,缺省试运行。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.valuation import display_switch as ds

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "valuation_display_switch.py"


def _payload(codes, seq=1):
    return {"schema": 1, "seq": seq, "updated_at": "2026-12-16T01:02:03Z", "codes": codes}


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    ds.reset_cache()


@pytest.fixture(autouse=True)
def _fresh_cache():
    ds.reset_cache()
    yield
    ds.reset_cache()


def test_missing_file_means_every_switch_is_off(tmp_path):
    path = tmp_path / "switch.json"
    assert ds.load(path) == {} and ds.active_for("005962", path) is None
    assert not path.exists() and not list(tmp_path.iterdir())          # 只读,不建文件也不建锁


def test_entries_are_read_and_only_champion_and_pin_are_active(tmp_path):
    path = tmp_path / "switch.json"
    _write(path, _payload({
        "005962": {"mode": "champion", "segment": 1, "since": "2026-12-16", "note": "首批"},
        "161725": {"mode": "pin", "segment": 2, "since": "2026-12-17", "lab": "cn", "candidate": "lab_combo_core"},
        "000001": {"mode": "off", "segment": 3, "since": "2026-12-18"},
    }))
    assert ds.active_for("005962", path) == ds.SwitchEntry("005962", "champion", 1, "2026-12-16", note="首批")
    pinned = ds.active_for("161725", path)
    assert (pinned.mode, pinned.lab, pinned.candidate, pinned.segment) == ("pin", "cn", "lab_combo_core", 2)
    assert ds.active_for("000001", path) is None and ds.entry_for("000001", path).segment == 3
    assert ds.active_for("999999", path) is None
    assert set(ds.active_entries(path)) == {"005962", "161725"}


@pytest.mark.parametrize("payload", [
    "not json",
    [],
    {"schema": 2, "seq": 1, "updated_at": "", "codes": {}},
    {"schema": 1, "seq": 1, "updated_at": "", "codes": {}, "extra": 1},
    {"schema": 1, "seq": True, "updated_at": "", "codes": {}},
    _payload({"5962": {"mode": "champion", "segment": 1, "since": "2026-12-16"}}),
    _payload({"005962": {"mode": "auto", "segment": 1, "since": "2026-12-16"}}),
    _payload({"005962": {"mode": "champion", "segment": 0, "since": "2026-12-16"}}),
    _payload({"005962": {"mode": "champion", "segment": True, "since": "2026-12-16"}}),
    _payload({"005962": {"mode": "champion", "segment": 1, "since": "20261216"}}),
    _payload({"005962": {"mode": "champion", "segment": 1, "since": "2026-12-16", "lab": "cn"}}),
    _payload({"005962": {"mode": "pin", "segment": 1, "since": "2026-12-16", "lab": "cn", "candidate": "fit"}}),
    _payload({"005962": {"mode": "pin", "segment": 1, "since": "2026-12-16", "lab": "jp", "candidate": "lab_combo_core"}}),
    _payload({"005962": {"mode": "pin", "segment": 1, "since": "2026-12-16", "lab": "cn", "candidate": "lab_ov_combo_core"}}),
    _payload({"005962": {"mode": "champion", "segment": 1, "since": "2026-12-16", "who": "x"}}),
    _payload({"005962": {"mode": "champion", "segment": 1, "since": "2026-12-16", "note": "x" * 201}}),
])
def test_unreadable_file_turns_everything_off_and_is_logged(tmp_path, caplog, payload):
    """一处不认识,整份不要:不按猜的开关展示,也不留下「能读的那一半」。"""
    path = tmp_path / "switch.json"
    good = {"161725": {"mode": "champion", "segment": 1, "since": "2026-12-16"}}
    if isinstance(payload, dict) and isinstance(payload.get("codes"), dict):
        payload = {**payload, "codes": {**good, **payload["codes"]}}
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    ds.reset_cache()
    with caplog.at_level("ERROR"):
        assert ds.load(path) == {}
    assert "展示开关文件读不懂" in caplog.text
    with pytest.raises(ds.SwitchFormatError):
        ds.read_payload(path)


def test_cache_follows_the_file_and_a_repaired_file_is_picked_up(tmp_path):
    path = tmp_path / "switch.json"
    _write(path, _payload({"005962": {"mode": "champion", "segment": 1, "since": "2026-12-16"}}))
    first = ds.load(path)
    assert ds.load(path) is first                                       # 文件没变不重读
    path.write_text("{broken", encoding="utf-8")
    assert ds.load(path) == {}
    path.write_text(json.dumps(_payload({"005962": {"mode": "off", "segment": 2, "since": "2026-12-17"}}, seq=2)),
                    encoding="utf-8")
    assert ds.entry_for("005962", path).mode == "off"
    path.unlink()
    assert ds.load(path) == {}


def test_with_change_opens_a_new_segment_only_when_something_changes():
    base = ds.empty_payload()
    one = ds.with_change(base, "005962", mode="champion", since="2026-12-16", updated_at="t1")
    assert one["codes"]["005962"] == {"mode": "champion", "segment": 1, "since": "2026-12-16", "note": ""}
    assert one["seq"] == 1 and base == ds.empty_payload()               # 不动传入的那份
    assert ds.with_change(one, "005962", mode="champion", since="2026-12-20", updated_at="t2") is one
    two = ds.with_change(one, "005962", mode="pin", lab="cn", candidate="lab_track_beta",
                         since="2026-12-17", updated_at="t2")
    assert two["codes"]["005962"]["segment"] == 2 and two["seq"] == 2
    assert ds.with_change(two, "005962", mode="pin", lab="cn", candidate="lab_track_beta",
                          since="2026-12-18", updated_at="t3") is two
    three = ds.with_change(two, "005962", mode="pin", lab="cn", candidate="lab_combo_ext",
                           since="2026-12-18", updated_at="t3")
    assert three["codes"]["005962"]["segment"] == 3                     # 换了锁定的候选也是新的一段
    off = ds.with_change(three, "005962", mode="off", since="2026-12-19", updated_at="t4")
    assert off["codes"]["005962"] == {"mode": "off", "segment": 4, "since": "2026-12-19", "note": ""}
    again = ds.with_change(off, "005962", mode="champion", since="2026-12-20", updated_at="t5")
    assert again["codes"]["005962"]["segment"] == 5                     # 关掉再开,不回到旧的段
    assert ds.with_change(base, "000001", mode="off", since="2026-12-16", updated_at="t1") is base


def test_no_estimate_mode_is_engaged_but_hands_nothing_to_a_candidate(tmp_path):
    """「不估」档(v1.15.2,合同 3.5):开关在起作用,但不交给任何候选;关掉、再设都各开一段。"""
    path = tmp_path / "switch.json"
    ds.change("019280", mode="none", since="2026-12-16", updated_at="t1", execute=True, path=path)
    ds.change("005962", mode="champion", since="2026-12-16", updated_at="t1", execute=True, path=path)
    ds.change("000001", mode="champion", since="2026-12-16", updated_at="t1", execute=True, path=path)
    ds.change("000001", mode="off", since="2026-12-17", updated_at="t2", execute=True, path=path)
    entry = ds.entry_for("019280", path)
    assert (entry.mode, entry.segment, entry.no_estimate, entry.active, entry.engaged) == ("none", 1, True, False, True)
    assert set(ds.active_entries(path)) == {"005962"}
    assert set(ds.engaged_entries(path)) == {"005962", "019280"}
    assert ds.active_for("019280", path) is None
    with pytest.raises(ds.SwitchInputError):
        ds.change("019280", mode="none", lab="cn", candidate="lab_track_beta", since="2026-12-17",
                  updated_at="t3", path=path)
    ds.change("019280", mode="pin", lab="cn", candidate="lab_constant", since="2026-12-18", updated_at="t4",
              execute=True, path=path)
    assert ds.entry_for("019280", path).segment == 2


def test_with_change_refuses_bad_requests_without_blaming_the_file():
    base = ds.empty_payload()
    for kwargs in (
        {"mode": "pin"},
        {"mode": "pin", "lab": "cn", "candidate": "fit"},
        {"mode": "pin", "lab": "us", "candidate": "lab_combo_core"},
        {"mode": "champion", "lab": "cn", "candidate": "lab_combo_core"},
        {"mode": "auto"},
        {"mode": "champion", "note": "x" * 201},
    ):
        with pytest.raises(ds.SwitchInputError):
            ds.with_change(base, "005962", since="2026-12-16", updated_at="t", **kwargs)
    with pytest.raises(ds.SwitchInputError):
        ds.with_change(base, "5962", mode="champion", since="2026-12-16", updated_at="t")


def test_change_is_a_dry_run_unless_executed(tmp_path):
    path = tmp_path / "data" / "switch.json"
    before, after, changed = ds.change("005962", mode="champion", since="2026-12-16", updated_at="t", path=path)
    assert (before, changed) == (None, True) and after["segment"] == 1
    assert not path.parent.exists()                                      # 试运行不写文件、不建锁
    ds.change("005962", mode="champion", since="2026-12-16", updated_at="t", execute=True, path=path)
    assert ds.active_for("005962", path).segment == 1
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    _b, _a, changed = ds.change("005962", mode="champion", since="2026-12-17", updated_at="t2", execute=True, path=path)
    assert changed is False and ds.read_payload(path)["seq"] == 1       # 没变化不重写
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ds.SwitchFormatError):
        ds.change("005962", mode="off", since="2026-12-18", updated_at="t3", execute=True, path=path)
    assert path.read_text(encoding="utf-8") == "{broken"                # 坏文件不覆盖


def _run(*args, cwd=ROOT):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, cwd=cwd, env=env)


def test_script_defaults_to_dry_run_and_writes_only_with_execute(tmp_path):
    path = tmp_path / "switch.json"
    dry = _run("--file", str(path), "set", "005962", "--mode", "pin", "--lab", "cn", "--candidate", "lab_combo_core")
    out = json.loads(dry.stdout)
    assert dry.returncode == 0 and out["changed"] is True and out["written"] is False and not path.exists()
    real = _run("--file", str(path), "set", "005962", "--mode", "pin", "--lab", "cn", "--candidate", "lab_combo_core",
                "--note", "试点", "--execute")
    out = json.loads(real.stdout)
    assert real.returncode == 0 and out["written"] is True and out["after"]["segment"] == 1
    listed = json.loads(_run("--file", str(path), "list").stdout)
    assert listed["active"] == 1 and listed["codes"]["005962"]["candidate"] == "lab_combo_core"
    off = json.loads(_run("--file", str(path), "set", "005962", "--mode", "off", "--execute").stdout)
    assert off["after"] == {"mode": "off", "segment": 2, "since": off["after"]["since"], "note": ""}
    assert json.loads(_run("--file", str(path), "list").stdout)["active"] == 0


def test_script_exit_codes(tmp_path):
    path = tmp_path / "switch.json"
    assert _run("--file", str(path), "set", "5962", "--mode", "champion").returncode == 2
    assert _run("--file", str(path), "set", "005962", "--mode", "pin").returncode == 2
    assert _run("--file", str(path), "set", "005962", "--mode", "champion", "--lab", "cn").returncode == 2
    assert _run("--file", str(path), "set", "005962", "--mode", "pin", "--lab", "cn", "--candidate", "fit").returncode == 2
    path.write_text("{broken", encoding="utf-8")
    broken = _run("--file", str(path), "set", "005962", "--mode", "champion", "--execute")
    assert broken.returncode == 3 and "没有改动" in broken.stderr and path.read_text(encoding="utf-8") == "{broken"
    assert _run("--file", str(path), "list").returncode == 3
