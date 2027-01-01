"""v1.15.5:`scripts/official_stream_days.py` 只读汇总官净流影子的逐披露日结果。"""
import hashlib
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "official_stream_days.py"
spec = importlib.util.spec_from_file_location("official_stream_days", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

DATA = {
    "schema": 1,
    "days": {
        "2026-11-11": {"codes": {"000001": "mm-m", "000002": "mm--"}, "late": [2, 300.0, 200.0]},
        "2026-11-12": {"codes": {"000001": "mm-m", "006787": "kk-u"}, "lag": 3, "regress": 1},
        "2026-11-13": {"codes": {"000001": "mm-m", "000002": "bm--"}},
        "2026-11-16": {"codes": {"000001": "mmmm", "000002": "sm--", "bad": "x", "000003": "mm?m"}},
        "2026-11-17": {"codes": {"000001": "mp-m"}},
    },
    "unpredicted": [{"kind": "pair", "code": "006787", "date": "20261112", "reason": "lag_timeout"}],
}


def _file(tmp_path, data=DATA):
    path = tmp_path / "official_stream_shadow.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_retraction_report_preserves_raw_exceptions_and_distinguishes_missing(tmp_path, capsys):
    day, booked, code = "2026-11-11", "2026-11-12", "990812"
    orig = dict(nav_date=day, nav="2.0000", base_nav="2.0000", booked_date=day)
    cancel = dict(nav_date=day, revision_of=day, replaces=orig, booked_date=booked)
    final = dict(nav_date=booked, nav="2.1000", base_nav="2.0000", booked_date=booked)
    decision = dict(kind="ledger", id=2, code=code, events=[cancel, final])
    data = {"days": {booked: {"codes": {code: "mx-m"}, "retractions": {
        "1": {"code": code, "events": [orig]}, "2": decision}}},
        "decisions": [decision], "mismatches": [decision]}
    path = _file(tmp_path, data)
    ledger = tmp_path / "official.json"
    ledger.write_text(json.dumps({"funds": {code: {"events": [{**final, "booked_date": "2026-11-13"}]}}}))
    argv = ["--file", str(path)]
    assert mod.main([*argv, "--json"]) == 0
    before = json.loads(capsys.readouterr().out)
    assert mod.main([*argv, "--ledger", str(ledger), "--json"]) == 0
    after = json.loads(capsys.readouterr().out)
    row, = after.pop("retractions")
    assert before == after and before["exceptions_total"] == 1
    assert row["comparison"] == {"original": "缺对应记录", "withdrawal": "缺对应记录", "final": "入账跨日"}
    assert len(row["shadow"]["withdrawal"]) == 1
    assert mod.main([*argv, "--ledger", str(ledger)]) == 0
    assert "净值日 2026-11-11" in capsys.readouterr().out
    assert mod.main([*argv, "--ledger", str(tmp_path / "missing.json")]) == 2


def test_report_follows_a_second_withdrawal_to_the_final_day():
    a, b, c = "2026-11-11", "2026-11-12", "2026-11-13"
    events = [dict(nav_date=a, booked_date=a, nav="2", base_nav="2")]
    for prior, day in ((a, b), (b, c)):
        events.extend([dict(nav_date=prior, revision_of=prior, replaces=events[-1], booked_date=day),
                       dict(nav_date=day, booked_date=day, nav="2", base_nav="2")])
    row, = mod.retraction_details({"days": {}}, {"funds": {"990812": {"events": events}}}, {b})
    assert [event["nav_date"] for event in row["official"]["final"]] == [c]


def test_summary_counts_exceptions_and_streak(tmp_path, capsys):
    path = _file(tmp_path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert mod.main(["--file", str(path), "--json", "--last", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    days = {row["day"]: row for row in out["days"]}
    assert days["2026-11-11"]["kinds"] == {"净值": {"对上": 2}, "入账": {"对上": 2}, "配对": {"对上": 1}}
    assert days["2026-11-11"]["late"] == {"n": 2, "avg_s": 150.0, "max_s": 200.0}
    assert days["2026-11-12"]["bad"] == ["006787 净值:漏记", "006787 入账:漏记", "006787 配对:无预测"]
    assert (days["2026-11-12"]["lag"], days["2026-11-12"]["regress"]) == (3, 1)
    assert days["2026-11-13"]["kinds"]["净值"] == {"对上": 1, "基线": 1} and days["2026-11-13"]["bad"] == []
    assert [days[d]["verified"] for d in sorted(days)] == [2, 1, 1, 2, 1], "只数净值那一位是「对上」的基金"
    assert [days[d]["settled"] for d in sorted(days)] == [0, 0, 0, 1, 0]
    assert days["2026-11-16"]["funds"] == 4 and days["2026-11-16"]["kinds"]["净值"] == {"对上": 2, "被取代": 1}
    assert days["2026-11-17"]["open"] == ["000001 入账:待确认"]
    assert out["clean_streak"] == 0, "最近一个披露日还有待确认项"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before and list(tmp_path.iterdir()) == [path]


def test_streak_counts_back_from_the_latest_day(tmp_path, capsys):
    data = {"days": {k: v for k, v in DATA["days"].items() if k != "2026-11-17"}}
    assert mod.main(["--file", str(_file(tmp_path, data)), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clean_streak"] == 2     # 11-16、11-13;11-12 有例外
    assert mod.main(["--file", str(_file(tmp_path, data)), "--last", "2"]) == 0
    text = capsys.readouterr().out
    assert "2026-11-16" in text and "2026-11-12" not in text and "连续没有例外" in text


def test_days_without_any_verified_disclosure_do_not_count(tmp_path, capsys):
    """Review P2:只有旧响应活动、只有基线核对或什么结果都没有的日子不是披露日 —— 不计入连续天数,也不打断。"""
    idle = {f"2026-12-{d:02d}": {"lag": 2, "regress": 1} for d in range(1, 11)}
    assert mod.main(["--file", str(_file(tmp_path, {"days": idle})), "--json", "--last", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["clean_streak"] == 0 and all(row["verified"] == 0 and row["funds"] == 0 for row in out["days"])

    mixed = {"days": {
        "2026-12-01": {"codes": {"000001": "mm-m"}},
        "2026-12-02": {"codes": {"000001": "mm-m"}},
        "2026-12-03": {"lag": 4},                                   # 没有任何结果
        "2026-12-04": {"codes": {"000001": "b---", "000002": "s---"}},   # 只有基线核对 / 被取代
        "2026-12-05": {"codes": {}},
    }}
    assert mod.main(["--file", str(_file(tmp_path, mixed)), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clean_streak"] == 2
    mixed["days"]["2026-12-04"]["codes"]["000003"] = "k---"          # 没有披露的日子里出现例外仍然打断
    assert mod.main(["--file", str(_file(tmp_path, mixed)), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clean_streak"] == 0
    assert mod.main(["--file", str(_file(tmp_path, {"days": idle}))]) == 0
    text = capsys.readouterr().out
    assert "没有新净值被核验,不计入披露日" in text and "披露日:0 个(共列出 10 天,其中有新净值被核验的 0 天)" in text


def test_a_day_with_only_old_orders_settling_is_not_a_disclosure_day(tmp_path, capsys):
    """第二轮 Review P2:周五净值核验成功,周六只有旧订单结算对上(入账 / 配对同理)—— 披露日是 1 个,不是 2 个。"""
    data = {"days": {
        "2026-11-13": {"codes": {"000001": "mm-m", "000002": "mm-m"}},
        "2026-11-14": {"codes": {"000001": "--m-", "000003": "-m-m"}},    # 结算对上;只有入账 / 配对对上
    }}
    assert mod.main(["--file", str(_file(tmp_path, data)), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    saturday = out["days"][1]
    assert out["clean_streak"] == 1 and (saturday["verified"], saturday["settled"]) == (0, 1)
    assert saturday["kinds"] == {"入账": {"对上": 1}, "结算": {"对上": 1}, "配对": {"对上": 1}}
    assert mod.main(["--file", str(_file(tmp_path, data))]) == 0
    text = capsys.readouterr().out
    assert "没有新净值被核验,不计入披露日(结算对上 1 只)" in text and "其中有新净值被核验的 1 天" in text


def test_text_output_lists_exceptions_and_unpredicted(tmp_path, capsys):
    assert mod.main(["--file", str(_file(tmp_path))]) == 0
    text = capsys.readouterr().out
    assert "例外(3): 006787 净值:漏记;006787 入账:漏记;006787 配对:无预测" in text
    assert "拿到旧净值 3 次,上游回退 1 次" in text and "006787 净值日 20261112 原因 lag_timeout" in text


def test_missing_or_old_file_exits_2(tmp_path, capsys):
    assert mod.main(["--file", str(tmp_path / "nope.json")]) == 2
    assert mod.main(["--file", str(_file(tmp_path, {"schema": 1, "decisions": []}))]) == 2
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    assert mod.main(["--file", str(path)]) == 2
    assert capsys.readouterr().out == ""


STALE = {"days": {
    "2026-12-01": {"codes": {"000001": "mm-m"}},
    # 同一天同一只基金另有真不一致:扣除后仍是例外
    "2026-12-02": {"codes": {"000001": "mm-x", "000002": "mm-m"}, "codes_adj": {"000001": "mm-x"}, "stale_slot": 1},
    "2026-12-03": {"codes": {"000001": "mm-x", "000002": "mm-m"}, "codes_adj": {"000001": "mm-s"}, "stale_slot": 1},
    "2026-12-04": {"codes": {"000001": "mm-x", "000002": "mm-x"},
                   "codes_adj": {"000001": "mm-s", "000002": "mm-s"}, "stale_slot": 3},
}}


def test_stale_slot_counts_raw_and_adjusted(tmp_path, capsys):
    """配对旧槽自动归类:原始例外数与原始连续天数照旧,另给每天归类了几条、扣除后的例外数与连续天数。"""
    path = _file(tmp_path, STALE)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert mod.main(["--file", str(path), "--json", "--last", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    rows = {row["day"]: row for row in out["days"]}
    assert [rows[d]["exceptions"] for d in sorted(rows)] == [0, 1, 1, 2], "原始例外数不变"
    assert [len(rows[d]["bad"]) for d in sorted(rows)] == [0, 1, 1, 2]
    assert [rows[d]["stale_slot"] for d in sorted(rows)] == [0, 1, 1, 3]
    assert [rows[d]["exceptions_adjusted"] for d in sorted(rows)] == [0, 1, 0, 0]
    assert rows["2026-12-02"]["bad_adjusted"] == ["000001 配对:不一致"]
    assert rows["2026-12-04"]["kinds"]["配对"] == {"不一致": 2}, "结果分类照原始标记"
    assert (out["clean_streak"], out["clean_streak_adjusted"]) == (0, 2)
    assert (out["exceptions_total"], out["stale_slot_total"], out["exceptions_adjusted_total"]) == (4, 5, 1)
    assert out["streak_since"] == "" and out["mode_boundaries"] == []
    assert mod.main(["--file", str(path), "--last", "0"]) == 0
    text = capsys.readouterr().out
    assert "例外(2): 000001 配对:不一致;000002 配对:不一致" in text and "配对旧槽自动归类 3 条" in text
    assert "扣除配对旧槽后例外(0)" in text and "扣除配对旧槽后例外(1)" not in text
    assert "最近连续没有例外、也没有待确认项的披露日:0 个" in text
    assert "例外合计 4 项,其中配对旧槽自动归类 5 条;扣除后例外 1 项,扣除后最近连续披露日:2 个" in text
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_files_without_classification_are_unchanged(tmp_path, capsys):
    """旧文件(没有扣除后的标记 / 归类计数 / 边界):扣除后与原始相同,原有字段与数值不变。"""
    assert mod.main(["--file", str(_file(tmp_path)), "--json", "--last", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["clean_streak"] == out["clean_streak_adjusted"] == 0
    for row in out["days"]:
        assert row["bad_adjusted"] == row["bad"] and row["stale_slot"] == 0
        assert row["open_adjusted"] == row["open"] and row["verified_adjusted"] == row["verified"]
        assert {"day", "funds", "verified", "settled", "kinds", "open", "bad", "late", "lag", "regress"} <= set(row)
    assert mod.main(["--file", str(_file(tmp_path)), "--last", "0"]) == 0
    text = capsys.readouterr().out
    assert "扣除配对旧槽后" not in text and "模式切换边界" not in text


def test_streak_does_not_cross_a_mode_boundary(tmp_path, capsys):
    """写权模式运行过之后影子重新取了基线:连续天数(原始与扣除后)只从最近一次边界的起算日往后数。"""
    days = {f"2026-12-0{d}": {"codes": {"000001": "mm-m"}} for d in range(1, 7)}
    days["2026-12-06"] = {"codes": {"000001": "mm-x"}, "codes_adj": {"000001": "mm-s"}, "stale_slot": 1}
    data = {"days": days, "mode_boundaries": [
        {"at": 1.0, "day": "2026-12-02", "from_day": "2026-12-02", "reason": "write_period", "writer_gen": 1},
        {"at": 2.0, "day": "2026-12-04", "from_day": "2026-12-05", "reason": "write_period", "writer_gen": 2},
        "junk", {"day": "2026-12-09"},
    ]}
    assert mod.main(["--file", str(_file(tmp_path, data)), "--json", "--last", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["streak_since"] == "2026-12-05" and len(out["mode_boundaries"]) == 2
    assert (out["clean_streak"], out["clean_streak_adjusted"]) == (0, 2)
    assert mod.main(["--file", str(_file(tmp_path, {"days": days})), "--json", "--last", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["clean_streak_adjusted"] == 6, "没有边界时照常往前数"
    assert mod.main(["--file", str(_file(tmp_path, data)), "--last", "0"]) == 0
    text = capsys.readouterr().out
    assert "模式切换边界 2026-12-04(原因 write_period,写者代次 2),连续披露日从 2026-12-05 起重新累计" in text
    assert "扣除后最近连续披露日:2 个" in text


def test_adjusted_pending_is_recomputed_from_adjusted_marks(tmp_path, capsys):
    """Review P1-6:原始 `m--x`(不一致盖住了之后的待确认)、扣除后 `m--p` —— 扣除后那一天仍有待确认项,不算通过;
    扣除后的待确认名单只从扣除后的标记重算,原始口径的名单与连续天数不变。"""
    one = {"days": {"2026-12-02": {"codes": {"000001": "m--x"}, "codes_adj": {"000001": "m--p"}, "stale_slot": 1}}}
    assert mod.main(["--file", str(_file(tmp_path, one)), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    row = out["days"][0]
    assert (row["open"], row["bad"]) == ([], ["000001 配对:不一致"]), "原始口径照旧"
    assert (row["open_adjusted"], row["bad_adjusted"]) == (["000001 配对:待确认"], [])
    assert (row["verified"], row["verified_adjusted"]) == (1, 1)
    assert (out["clean_streak"], out["clean_streak_adjusted"]) == (0, 0)
    assert mod.main(["--file", str(_file(tmp_path, one))]) == 0
    text = capsys.readouterr().out
    assert "扣除配对旧槽后待确认(1): 000001 配对:待确认" in text and "扣除配对旧槽后例外(0)" in text
    assert "扣除后最近连续披露日:0 个" in text

    two = {"days": {"2026-12-01": {"codes": {"000001": "mm-m"}}, **one["days"]}}
    assert mod.main(["--file", str(_file(tmp_path, two)), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["clean_streak"], out["clean_streak_adjusted"]) == (0, 0), "最近一天扣除后仍待确认:不往前数"
    two["days"]["2026-12-02"]["codes_adj"]["000001"] = "m--m"              # 后来那条待确认对上了
    assert mod.main(["--file", str(_file(tmp_path, two)), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["clean_streak"], out["clean_streak_adjusted"]) == (0, 2)


def test_adjusted_view_uses_adjusted_marks_alone(tmp_path, capsys):
    """扣除后的核验只数也只看扣除后的标记;扣除后标记认不出时退回原始标记;只出现在扣除后标记里的基金也算。"""
    data = {"days": {
        "2026-12-01": {"codes": {"000001": "mm-m"}},
        "2026-12-02": {"codes": {"000001": "mm-x", "000002": "mm-m"},
                       "codes_adj": {"000001": "pm-s", "000002": "bad"}, "stale_slot": 1},
        "2026-12-03": {"codes": {"000001": "mm-x"}, "codes_adj": {"000001": "mm-s", "000003": "--p-"}, "stale_slot": 1},
    }}
    assert mod.main(["--file", str(_file(tmp_path, data)), "--json", "--last", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    rows = {row["day"]: row for row in out["days"]}
    assert (rows["2026-12-02"]["verified"], rows["2026-12-02"]["verified_adjusted"]) == (2, 1)
    assert rows["2026-12-02"]["open_adjusted"] == ["000001 净值:待确认"] and rows["2026-12-02"]["open"] == []
    assert rows["2026-12-03"]["open_adjusted"] == ["000003 结算:待确认"] and rows["2026-12-03"]["funds"] == 1
    assert (out["clean_streak"], out["clean_streak_adjusted"]) == (0, 0)
    del data["days"]["2026-12-03"]["codes_adj"]["000003"]
    assert mod.main(["--file", str(_file(tmp_path, data)), "--json", "--last", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["clean_streak_adjusted"] == 1, "12-02 扣除后有待确认,打断"
